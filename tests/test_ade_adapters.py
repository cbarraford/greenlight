"""Comprehensive unit tests for ade_cmux, ade_herdr, ade_basement, and ade_t3."""
import json
import os
import sqlite3
import stat
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest

import ade_basement
import ade_cmux
import ade_herdr
import ade_t3
import greenlight


def _fake_git_info(path: str) -> dict:
    return {
        "path": path,
        "repo": Path(path).name or "widgets",
        "repoId": "/r/widgets",
        "projectId": "git:gitlab.com/acme/widgets",
        "branch": "feat/x",
        "isMainWorktree": path.endswith("/widgets"),
    }


# ---------------------------------------------------------------------------
# ade_cmux
# ---------------------------------------------------------------------------

def test_cmux_subprocess_wrapper_and_error():
    ok = subprocess.CompletedProcess(["cmux"], 0, stdout='{"ok": true}', stderr="")
    with mock.patch.object(ade_cmux.subprocess, "run", return_value=ok) as m:
        assert ade_cmux.cmux("list-windows") == {"ok": True}
        assert "--json" in m.call_args.args[0]
    raw = subprocess.CompletedProcess(["cmux"], 0, stdout="plain", stderr="")
    with mock.patch.object(ade_cmux.subprocess, "run", return_value=raw):
        assert ade_cmux.cmux("send", js=False) == "plain"
    bad = subprocess.CompletedProcess(["cmux"], 1, stdout="", stderr="socket closed")
    with mock.patch.object(ade_cmux.subprocess, "run", return_value=bad), pytest.raises(RuntimeError, match="socket closed"):
        ade_cmux.cmux("list-windows")


def test_cmux_sessions_worktrees_and_repos(tmp_path):
    hooks_dir = tmp_path / "cmuxterm"
    hooks_dir.mkdir()
    (hooks_dir / "broken-hook-sessions.json").write_text("{not json")
    (hooks_dir / "claude-hook-sessions.json").write_text(json.dumps({
        "activeSessionsBySurface": {"surf-1": {"sessionId": "s1"}},
        "sessions": {
            "s1": {
                "sessionId": "s1",
                "surfaceId": "surf-1",
                "workspaceId": "ws-1",
                "agentLifecycle": "needsInput",
                "launchCommand": {"launcher": "codex"},
                "lastBody": "Pick A or B",
                "updatedAt": 1700000,
            },
            "s-dead": {"sessionId": "s-dead", "surfaceId": "surf-2", "workspaceId": "ws-1"},
        },
    }))

    def fake_cmux(*args, js=True):
        if args == ("list-windows",):
            return [{"id": "win-1"}]
        if args[:2] == ("workspace", "list"):
            return {"workspaces": [{"id": "ws-1", "title": "feat-1", "current_directory": "/w/feat-1", "description": "Merge !9", "pinned": True}]}
        return {}

    with (
        mock.patch.object(ade_cmux, "HOOKS", hooks_dir),
        mock.patch.object(ade_cmux, "cmux", side_effect=fake_cmux),
        mock.patch.object(ade_cmux, "git_info", side_effect=_fake_git_info),
    ):
        sess = ade_cmux.sessions()
        assert list(sess.keys()) == ["surf-1"]

        wts = ade_cmux.worktrees()
        assert len(wts) == 1 and wts[0]["comment"] == "Merge !9"
        assert wts[0]["agents"][0]["state"] == "waiting"

        repos = ade_cmux.repos()
        assert repos["repos"][0]["id"] == "/r/widgets"

    for dead_op in ("call", "terminals", "read", "send", "launch", "create", "set_goal", "remove"):
        assert not hasattr(ade_cmux, dead_op)


# ---------------------------------------------------------------------------
# ade_herdr
# ---------------------------------------------------------------------------

def test_herdr_subprocess_wrapper_and_session_flag():
    ok = subprocess.CompletedProcess(["herdr"], 0, stdout='{"result": {"panes": []}}', stderr="")
    with (
        mock.patch.dict(os.environ, {"GREENLIGHT_HERDR_SESSION": "sess-9"}),
        mock.patch.object(ade_herdr.subprocess, "run", return_value=ok) as m,
    ):
        assert ade_herdr.herdr("pane", "list") == {"panes": []}
        assert m.call_args.args[0][:3] == ["herdr", "--session", "sess-9"]
    bad = subprocess.CompletedProcess(["herdr"], 1, stdout="", stderr="boom")
    with mock.patch.object(ade_herdr.subprocess, "run", return_value=bad), pytest.raises(RuntimeError, match="boom"):
        ade_herdr.herdr("pane", "list")


def test_herdr_worktrees_and_repos(tmp_path):
    def fake_herdr(*args, js=True):
        if args[:2] == ("agent", "list"):
            return {"agents": [{"pane_id": "p:1", "workspace_id": "w1", "agent": "claude", "agent_status": "working"}]}
        if args[:2] == ("pane", "list"):
            return {"panes": [{"pane_id": "p:1", "workspace_id": "w1", "cwd": "/w/feat-1"}, {"pane_id": "p:2", "workspace_id": "w2", "cwd": "/w/widgets"}]}
        if args[:2] == ("workspace", "list"):
            return {"workspaces": [
                {"workspace_id": "w1", "label": "feat-1", "worktree": {"checkout_path": "/w/feat-1"}},
                {"workspace_id": "w2", "label": "widgets", "worktree": None},
            ]}
        return {}

    goals_file = tmp_path / "goals.json"
    goals_file.write_text(json.dumps({"/w/feat-1": "Goal 1"}))
    with (
        mock.patch.object(ade_herdr, "herdr", side_effect=fake_herdr),
        mock.patch.object(ade_herdr, "git_info", side_effect=_fake_git_info),
        mock.patch("ade_common.GOALS", goals_file),
    ):
        wts = ade_herdr.worktrees()
        assert wts[0]["comment"] == "Goal 1" and wts[0]["agents"][0]["state"] == "working"
        assert wts[1]["path"] == "/w/widgets"
        assert ade_herdr.repos()["repos"][0]["id"] == "/r/widgets"

    for dead_op in ("call", "terminals", "read", "send", "launch", "create", "set_goal", "remove"):
        assert not hasattr(ade_herdr, dead_op)


# ---------------------------------------------------------------------------
# ade_basement
# ---------------------------------------------------------------------------

def test_basement_full_lifecycle(tmp_path):
    repos_file = tmp_path / "repos.json"
    briefs_dir = tmp_path / "briefs"
    goals_file = tmp_path / "goals.json"

    pane_row = "\t".join(["%1", "mc-a", "/w/feat-1/sub", "✳ Claude", "1700000"])
    pane_row2 = "\t".join(["%2", "mc-b", "/w/widgets", "⠋ Working", "1700001"])

    def fake_tmux(*args):
        if args[:2] == ("list-panes", "-a"):
            return f"{pane_row}\n{pane_row2}\n"
        if args[0] == "capture-pane":
            return "Pick one\n❯ 1. Yes\n  2. No\n"
        if args[0] == "display-message":
            return "%9\n"
        return ""

    tmux_calls = []
    def tracking_tmux(*args):
        tmux_calls.append(args)
        return fake_tmux(*args)

    with (
        mock.patch.object(ade_basement, "REPOS", repos_file),
        mock.patch.object(ade_basement, "BRIEFS", briefs_dir),
        mock.patch("ade_common.GOALS", goals_file),
        mock.patch.object(ade_basement, "tmux", side_effect=tracking_tmux),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets\nworktree /w/feat-1\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
        mock.patch.object(ade_basement.worktrunk, "create", return_value="/w/new-wt") as m_create,
        mock.patch.object(ade_basement, "main_checkout", side_effect=lambda r: r),  # /r/widgets is a fake repo
        mock.patch.object(ade_basement.worktrunk, "remove") as m_rm,
        mock.patch.object(ade_basement.subprocess, "run", return_value=subprocess.CompletedProcess(["tmux"], 0, stdout="", stderr="")),
        mock.patch.object(ade_basement.time, "sleep"),
    ):
        assert ade_basement.saved() == []
        ade_basement.remember("/r/widgets")
        ade_basement.remember("/r/widgets")
        assert ade_basement.saved() == ["/r/widgets"]

        ade_basement.call("worktree", "set", "--worktree", "/w/feat-1", "--comment", "Ship it")
        wts = ade_basement.call("worktree", "ps")["worktrees"]
        by_path = {w["path"]: w for w in wts}
        assert by_path["/w/feat-1"]["comment"] == "Ship it"
        assert by_path["/w/feat-1"]["agents"][0]["state"] == "waiting"
        assert by_path["/w/widgets"]["agents"][0]["state"] == "working"

        terms = ade_basement.call("terminal", "list")["terminals"]
        assert len(terms) == 2 and terms[0]["worktreeId"] == "/w/feat-1"
        assert terms[0]["tabId"] == "basement" and terms[0]["leafId"] == "%1" and terms[0]["session"] == "mc-a"

        rd = ade_basement.call("terminal", "read", "--terminal", "%1", "--limit", "30")
        assert rd["terminal"]["handle"] == "%1" and rd["terminal"]["draft"] == ""

        ade_basement.call("terminal", "send", "--terminal", "%1", "--text", "hello\nworld", "--enter")
        ade_basement.call("terminal", "send", "--terminal", "%1", "--text", "2")
        assert any(c[0] == "paste-buffer" for c in tmux_calls)
        assert any(c[:2] == ("send-keys", "-t") and "-l" in c for c in tmux_calls)

        real_isdir = os.path.isdir
        with mock.patch.object(ade_basement.os.path, "isdir", side_effect=lambda p: p == "/w/feat-1" or real_isdir(p)):
            launched = ade_basement.call("agent", "launch", "--worktree", "/w/feat-1", "--agent", "claude", "--prompt", "a\nb")
            assert launched["terminal"]["handle"] == "%9" and launched["terminal"]["session"].startswith("mc-")
            assert len(list(briefs_dir.glob("*.md"))) == 1
            # a prompt's own pick (dash.prompt_agent): orca-style --model/--effort reach the agent's command line
            ade_basement.call("agent", "launch", "--worktree", "/w/feat-1", "--agent", "codex", "--prompt", "go", "--model", "gpt-5.5", "--effort", "low")
            started = next(a for c in reversed(tmux_calls) if "new-session" in c for a in c if "codex" in a and "$SHELL" in a)
            assert "-m gpt-5.5 -c model_reasoning_effort=low -- go" in started, started

        created = ade_basement.call("worktree", "create", "--repo", "id:/r/widgets", "--name", "new-wt", "--comment", "Goal")
        assert created == {"worktree": {"id": "/w/new-wt", "path": "/w/new-wt"}}
        m_create.assert_called_once_with("/r/widgets", "new-wt", None)

        removed = ade_basement.call("worktree", "rm", "--worktree", "/w/feat-1", "--force")
        assert removed == {"removed": "/w/feat-1"}
        m_rm.assert_called_once_with("/r/widgets", "/w/feat-1", force=True)

        assert ade_basement.call("repo", "list")["repos"][0]["id"] == "/r/widgets"
        with pytest.raises(RuntimeError, match="no native equivalent"):
            ade_basement.call("bad", "cmd")


@pytest.mark.parametrize("receipt", ["match", "other", "missing", "pane_timeout"])
@pytest.mark.parametrize("configured", [False, True], ids=["default", "subscription"])
def test_basement_launch_timeout_checks_exact_session_and_workspace(tmp_path, monkeypatch, receipt, configured):
    directory = str((tmp_path / "work").resolve())
    profiles = [{"id": "work", "config_dir": directory}]
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"claude": {"subscriptions": profiles}} if configured else {})
    expected_env = {"CLAUDE_CONFIG_DIR": directory, "GREENLIGHT_SUBSCRIPTION": "work"} if configured else {}
    starts = []
    # Use the real harness arguments and a generated path. No user brief or live session is needed.
    brief = f"Recover the interrupted job in {tmp_path}"

    def spawn(s, path, agent, argv, *, extra_env, unset_env):
        assert extra_env == expected_env
        assert unset_env == [], "only a login at the CLI's own default directory unsets its variable"
        starts.append(s)
        assert argv[-1] == brief
        if receipt != "pane_timeout":
            raise subprocess.TimeoutExpired(argv, timeout=20)

    def tmux(*args):
        if args[0] == "show-environment":
            assert args[1:] == ("-t", "=" + starts[0], "GREENLIGHT_WORKSPACE")
            if receipt == "missing":
                raise RuntimeError("no such session")
            # A workspace with the same path prefix must never count as a successful launch.
            workspace = tmp_path if receipt == "match" else tmp_path.with_name(tmp_path.name + "-other")
            return f"GREENLIGHT_WORKSPACE={workspace}\n"
        if args[:3] == ("capture-pane", "-p", "-t"):
            assert args[3] == "%7"
            return "⠋ Working\n"
        if args == ("display-message", "-p", "-t", "%7", "#{pane_tty} #{pane_pid}"):  # did the agent's shell start: can't tell here
            return ""
        assert args == ("display-message", "-p", "-t", "=" + starts[0] + ":", "#{pane_id}")
        if receipt == "pane_timeout":
            raise subprocess.TimeoutExpired("tmux", timeout=20)
        return "%7\n"

    monkeypatch.setattr(ade_basement, "outside", lambda path: None)
    monkeypatch.setattr(ade_basement, "_spawn", spawn)
    monkeypatch.setattr(ade_basement, "tmux", tmux)
    monkeypatch.setattr(ade_basement, "RUN_STARTS", tmp_path / "run-starts.json")
    monkeypatch.setattr(ade_basement.last_agent, "note", lambda *a, **kw: None)
    if receipt in ("match", "pane_timeout"):
        terminal = ade_basement.launch(str(tmp_path), "claude", brief)["terminal"]
        assert terminal == {"handle": "%7" if receipt == "match" else "", "session": starts[0]}
    else:
        with pytest.raises(RuntimeError, match="timed out, launch unconfirmed") as exc:
            ade_basement.launch(str(tmp_path), "claude", brief)
        assert brief not in str(exc.value) and str(tmp_path) not in str(exc.value)
        assert exc.value.__suppress_context__  # a traceback must not print the command that timed out
    assert len(starts) == 1


def test_basement_working_clock_keeps_its_start(tmp_path):
    """tmux's window_activity moves while an agent works: stateStartedAt stays when it started working, and restarts on a
    new state (a done turn reads its own, newer time)."""
    rows = {"t": ("⠋ Working", "1700000")}

    def fake_tmux(*args):
        return "\t".join(["%2", "mc-b", "/w/widgets", *rows["t"]]) + "\n" if args[:2] == ("list-panes", "-a") else ""

    def since():
        return ade_basement.worktrees()[0]["agents"][0]["stateStartedAt"]

    with (
        mock.patch.object(ade_basement, "STARTS", tmp_path / "work-starts.json"),
        mock.patch.object(ade_basement, "REPOS", tmp_path / "repos.json"),
        mock.patch("ade_common.GOALS", tmp_path / "goals.json"),
        mock.patch("importers.first_run"),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
    ):
        assert since() == 1700000000
        rows["t"] = ("⠙ Working", "1700042")
        assert since() == 1700000000  # still working: the clock doesn't restart
        rows["t"] = ("✳ Claude", "1700050")
        assert since() == 1700050000
        rows["t"] = ("⠋ Working", "1700060")
        assert since() == 1700060000  # a new turn: a new start
        (tmp_path / "work-starts.json").write_text("[]")
        assert since() == 1700060000  # a bad file: last activity, never an error


def test_basement_working_clock_concurrent_rmw_and_hygiene(tmp_path):
    """Concurrent polls preserve earlier starts and newly added panes; fresh parent dirs get created with 0o600 files;
    corrupt 0/bool/future values and missing window_activity never pin a bogus start."""
    starts_file = tmp_path / "fresh-home" / "work-starts.json"
    rows = {"t": ("⠋ Working", "1700010")}
    mid_poll: list = []

    def fake_tmux(*args):
        if args[:2] == ("list-panes", "-a"):
            return "\t".join(["%2", "mc-b", "/w/widgets", *rows["t"]]) + "\n"
        return ""

    def fake_ext(_paths):
        if mid_poll:
            mid_poll.pop(0)()
        return {}

    with (
        mock.patch.object(ade_basement, "STARTS", starts_file),
        mock.patch.object(ade_basement, "REPOS", tmp_path / "fresh-home" / "repos.json"),
        mock.patch("ade_common.GOALS", tmp_path / "fresh-home" / "goals.json"),
        mock.patch("importers.first_run"),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
        mock.patch.object(ade_basement.external, "by_worktree_safe", side_effect=fake_ext),
    ):
        # 1. Missing parent dir is created and work-starts.json is written with 0o600 permissions
        assert ade_basement.worktrees()[0]["agents"][0]["stateStartedAt"] == 1700010000
        assert starts_file.exists()
        assert stat.S_IMODE(starts_file.stat().st_mode) == 0o600
        assert not list(starts_file.parent.glob("*.tmp"))

        # 2. Concurrent writer records an earlier start for %2 AND a newly-working sibling %3 while this poll is in flight
        starts_file.unlink()
        mid_poll.append(lambda: starts_file.write_text(json.dumps({"mc-b:%2": 1700000000, "mc-c:%3": 1700005000})))
        got = ade_basement.worktrees()[0]["agents"][0]["stateStartedAt"]
        assert got == 1700000000  # earlier concurrent start wins in both return value and disk
        saved = json.loads(starts_file.read_text())
        assert saved == {"mc-b:%2": 1700000000, "mc-c:%3": 1700005000}

        # 3. Once %3 was already present at poll start and isn't in tmux, it is pruned cleanly
        assert ade_basement.worktrees()[0]["agents"][0]["stateStartedAt"] == 1700000000
        assert json.loads(starts_file.read_text()) == {"mc-b:%2": 1700000000}

        # 4. Corrupt values (bool, 0, negative, future) are ignored and replaced with real activity time
        for bad in (True, False, 0, -5, 9999999000):
            starts_file.write_text(json.dumps({"mc-b:%2": bad}))
            assert ade_basement.worktrees()[0]["agents"][0]["stateStartedAt"] == 1700010000
            assert json.loads(starts_file.read_text()) == {"mc-b:%2": 1700010000}

        # 5. Missing window_activity on first poll does not pin 0 once activity arrives
        starts_file.unlink()
        rows["t"] = ("⠋ Working", "")
        assert ade_basement.worktrees()[0]["agents"][0]["stateStartedAt"] == 0
        assert not starts_file.exists() or json.loads(starts_file.read_text()) == {}
        rows["t"] = ("⠙ Working", "1700025")
        assert ade_basement.worktrees()[0]["agents"][0]["stateStartedAt"] == 1700025000
        assert json.loads(starts_file.read_text()) == {"mc-b:%2": 1700025000}


def test_basement_run_clock_persists_across_waiting_flickers_and_resets_after_idle(tmp_path):
    """Total run elapsed clock (runStartedAt) survives working↔waiting pauses, window_activity redraws while waiting,
    and brief done flickers (<30s), ignores stale hours-old activity on new runs, and resets after genuine idle."""
    run_file = tmp_path / "run-starts.json"
    now = [1_700_000_000.0]
    pane = {"title": "⠋ Working", "at": "1700000000", "tail": ""}

    def fake_tmux(*args):
        if args[:2] == ("list-panes", "-a"):
            return "\t".join(["%2", "mc-b", "/w/widgets", pane["title"], pane["at"], "claude"]) + "\n"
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
        mock.patch.object(ade_basement.time, "time", side_effect=lambda: now[0]),
    ):
        # 1. Starts working: runStartedAt anchored at T0
        ag = agent()
        assert ag["state"] == "working" and ag["runStartedAt"] == 1_700_000_000_000

        # 2. Transitions to waiting while terminal keeps redrawing (at advances) -> runStartedAt stays T0, stateStartedAt moves
        now[0] = 1_700_000_045.0
        pane.update(title="✳ Claude", at="1700000045", tail="Do you want to proceed?\n❯ 1. Yes\n  2. No\n")
        ag = agent()
        assert ag["state"] == "waiting" and ag["runStartedAt"] == 1_700_000_000_000 and ag["stateStartedAt"] == 1_700_000_045_000
        now[0] = 1_700_000_060.0
        pane["at"] = "1700000060"
        ag = agent()
        assert ag["state"] == "waiting" and ag["runStartedAt"] == 1_700_000_000_000 and ag["stateStartedAt"] == 1_700_000_060_000

        # 3. Resumes working after user answers -> runStartedAt STILL T0
        now[0] = 1_700_000_070.0
        pane.update(title="⠙ Working", at="1700000070", tail="")
        ag = agent()
        assert ag["state"] == "working" and ag["runStartedAt"] == 1_700_000_000_000

        # 4. Brief done flicker (10s < 30s grace) -> next working poll preserves T0
        now[0] = 1_700_000_080.0
        pane.update(title="✳ Claude", at="1700000080", tail="❯ \n")
        ag = agent()
        assert ag["state"] == "done" and ag["runStartedAt"] is None
        assert "mc-b:%2" in json.loads(run_file.read_text())
        now[0] = 1_700_000_085.0
        pane.update(title="⠋ Working", at="1700000085", tail="")
        ag = agent()
        assert ag["state"] == "working" and ag["runStartedAt"] == 1_700_000_000_000

        # 5. Genuine idle (>= 30s grace) prunes run-starts.json
        now[0] = 1_700_000_090.0
        pane.update(title="✳ Claude", at="1700000090", tail="❯ \n")
        assert agent()["runStartedAt"] is None
        now[0] = 1_700_000_125.0  # 40s after last active (1_700_000_085)
        pane["at"] = "1700000125"
        assert agent()["runStartedAt"] is None
        assert json.loads(run_file.read_text()) == {}

        # 6. New run after idle with hours-old stale window_activity pins now_ms, not the stale activity
        now[0] = 1_700_003_600.0
        pane.update(title="⠋ Working", at="1700000125", tail="")
        ag = agent()
        assert ag["state"] == "working" and ag["runStartedAt"] == 1_700_003_600_000


def test_basement_run_clock_concurrent_flicker_launch_and_hygiene(tmp_path):
    """launch() seeds run-starts.json end-to-end; concurrent flicker, slow-poll launches, stale done polls,
    closed-pane pruning, corrupt entries (incl. future active), and external agent runStartedAt all behave safely."""
    run_file = tmp_path / "fresh" / "run-starts.json"
    wt_dir = tmp_path / "widgets"
    wt_dir.mkdir()
    wt_path = str(wt_dir)
    now = [1_700_000_000.0]
    pane = {"handle": "%2", "session": "mc-b", "title": "⠋ Working", "at": "1700000000", "tail": ""}
    mid_poll: list = []
    mid_loop: list = []
    ext_map: dict = {}
    spawned = [False]

    def fake_tmux(*args):
        if args[0] in ("new-session", "respawn-pane"):
            spawned[0] = True
            return ""
        if args[:2] == ("list-panes", "-a"):
            if not spawned[0]:
                return ""
            return "\t".join([pane["handle"], pane["session"], wt_path, pane["title"], pane["at"], "claude"]) + "\n"
        if args[0] == "capture-pane":
            return pane["tail"]
        if args[0] == "display-message":
            return f"{pane['handle']}\n"
        return ""

    def fake_ext(_paths):
        if mid_poll:
            mid_poll.pop(0)()
        return ext_map

    def fake_git_info(path):
        if mid_loop and path == wt_path:
            mid_loop.pop(0)()
        return {"repoId": "/r/widgets", "repo": "widgets", "projectId": "git:github.com/acme/widgets",
                "branch": "refs/heads/main", "isMainWorktree": True, "path": path}

    with (
        mock.patch.object(ade_basement, "STARTS", tmp_path / "fresh" / "work-starts.json"),
        mock.patch.object(ade_basement, "RUN_STARTS", run_file),
        mock.patch.object(ade_basement, "REPOS", tmp_path / "fresh" / "repos.json"),
        mock.patch.object(ade_basement, "BRIEFS", tmp_path / "fresh" / "briefs"),
        mock.patch("ade_common.GOALS", tmp_path / "fresh" / "goals.json"),
        mock.patch("importers.first_run"),
        mock.patch.object(ade_basement, "outside", return_value=None),
        mock.patch.object(ade_basement.last_agent, "note"),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement, "git", return_value=f"worktree {wt_path}\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=fake_git_info),
        mock.patch.object(ade_basement.external, "by_worktree_safe", side_effect=fake_ext),
        mock.patch.object(ade_basement.time, "time", side_effect=lambda: now[0]),
    ):
        # 1. End-to-end launch() seeds run-starts.json with 0o600; first poll at T0 + 20s preserves launch T0
        launched = ade_basement.launch(wt_path, "claude", "fix it")
        pane["session"] = launched["terminal"]["session"]
        pane["handle"] = launched["terminal"]["handle"]
        key = f"{pane['session']}:{pane['handle']}"
        assert stat.S_IMODE(run_file.stat().st_mode) == 0o600
        assert json.loads(run_file.read_text())[key] == {
            "start": 1_700_000_000_000, "active": 1_700_000_000_000, "state": "working",
        }
        now[0] = 1_700_000_020.0
        pane["at"] = "1700000020"
        assert ade_basement.worktrees()[0]["agents"][0]["runStartedAt"] == 1_700_000_000_000

        # 2. Concurrent flicker wipes run-starts.json while this active poll is in flight -> restored from before
        now[0] = 1_700_000_030.0
        mid_poll.append(lambda: run_file.write_text("{}"))
        assert ade_basement.worktrees()[0]["agents"][0]["runStartedAt"] == 1_700_000_000_000
        assert json.loads(run_file.read_text())[key]["start"] == 1_700_000_000_000

        # 3. Slow worktrees() loop (>5s) preserves a concurrent launch() written after now_ms was snapshotted
        now[0] = 1_700_000_040.0
        # fake_ext runs after now_ms is snapshotted (worktrees() now reuses git_info across repo discovery and rows)
        def slow_launch():
            now[0] = 1_700_000_047.0  # +7s (> 5s tolerance past poll's initial now_ms)
            ade_basement._note_run_start("mc-new:%9", 1_700_000_047_000)
        mid_poll.append(slow_launch)
        ade_basement.worktrees()
        disk = json.loads(run_file.read_text())
        assert disk["mc-new:%9"] == {"start": 1_700_000_047_000, "active": 1_700_000_047_000, "state": "working"}

        # 4. Closed pane already present at poll start and absent from tmux is pruned cleanly
        ade_basement.worktrees()
        assert "mc-new:%9" not in json.loads(run_file.read_text())

        # 5. Stale concurrent "done" poll must not downgrade a newer active record written mid-poll
        now[0] = 1_700_000_050.0
        pane.update(title="✳ Claude", at="1700000050", tail="❯ \n")
        def concurrent_restart():
            now[0] = 1_700_000_052.0
            ade_basement._note_run_start(key, 1_700_000_052_000)
        mid_poll.append(concurrent_restart)
        ade_basement.worktrees()
        assert json.loads(run_file.read_text())[key] == {
            "start": 1_700_000_052_000, "active": 1_700_000_052_000, "state": "working",
        }

        # 6. Corrupt entries (incl. future active on a done record) are rejected/pruned and replaced
        assert not ade_basement._valid_run_rec(
            {"start": 1_700_000_000_000, "active": 1_900_000_000_000, "state": "done"},
            now_ms=1_700_000_030_000,
        )
        run_file.write_text(json.dumps({key: {"start": 1_700_000_000_000, "active": 1_900_000_000_000, "state": "done"}}))
        now[0] = 1_700_000_060.0
        pane.update(title="✳ Claude", at="1700000060", tail="❯ \n")
        assert ade_basement.worktrees()[0]["agents"][0]["runStartedAt"] is None
        assert json.loads(run_file.read_text()) == {}

        pane.update(title="⠋ Working", at="1700000060", tail="")
        for bad in (
            {key: {"start": True, "active": 1_700_000_060_000, "state": "working"}},
            {key: {"start": 1_900_000_000_000, "active": 1_900_000_000_000, "state": "working"}},
            {key: {"start": 1_700_000_000_000, "active": 1_900_000_000_000, "state": "working"}},
            {key: {"start": 1_700_000_060_000, "active": 1_700_000_050_000, "state": "working"}},
            {key: {"start": 1_700_000_000_000, "active": 1_700_000_010_000, "state": "bogus"}},
            "not-a-dict",
        ):
            run_file.write_text(json.dumps(bad))
            assert ade_basement.worktrees()[0]["agents"][0]["runStartedAt"] == 1_700_000_060_000

        # 7. External agent runStartedAt: set when working, None when quiet/done
        ext_map[wt_path] = [
            {"agent": "claude", "pid": 111, "start": 1_700_000_010, "active": True},
            {"agent": "codex", "pid": 222, "start": 1_700_000_005, "active": False},
        ]
        with mock.patch.object(ade_basement.external, "quiet", side_effect=lambda e, _s: not e["active"]):
            ext_ags = [a for a in ade_basement.worktrees()[0]["agents"] if a.get("external")]
        assert ext_ags == [
            {"state": "working", "agentType": "claude", "external": True, "pid": 111, "updatedAt": 0,
             "stateStartedAt": 1_700_000_010_000, "runStartedAt": 1_700_000_010_000},
            {"state": "done", "agentType": "codex", "external": True, "pid": 222, "updatedAt": 0,
             "stateStartedAt": 1_700_000_005_000, "runStartedAt": None},
        ]


def test_basement_detects_codex_and_agy_panes(tmp_path):
    rows = "\n".join([
        "\t".join(["%1", "mc-a", "/w/feat-1", "my-codex-task", "1700001", "codex"]),
        "\t".join(["%2", "mc-b", "/w/widgets", "my-agy-task", "1700002", "agy"]),
        "\t".join(["%3", "mc-c", "/w/widgets", "zsh", "1700003", "zsh"]),
    ])

    def fake_tmux(*args):
        if args[:2] == ("list-panes", "-a"):
            return rows
        if args[0] == "capture-pane":
            return "Working (5s · esc to interrupt)\n" if "%1" in args else "▸ 1. Continue\n  2. Stop\n"
        return ""

    with (
        mock.patch.object(ade_basement, "REPOS", tmp_path / "repos.json"),
        mock.patch("ade_common.GOALS", tmp_path / "goals.json"),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets\nworktree /w/feat-1\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
    ):
        wts = {w["path"]: w for w in ade_basement.call("worktree", "ps")["worktrees"]}
        assert wts["/w/feat-1"]["agents"][0]["agentType"] == "codex" and wts["/w/feat-1"]["agents"][0]["state"] == "working"
        assert wts["/w/widgets"]["agents"][0]["agentType"] == "agy" and wts["/w/widgets"]["agents"][0]["state"] == "waiting"
        terms = {t["handle"]: t for t in ade_basement.call("terminal", "list")["terminals"]}
        assert terms["%1"]["agentIdentity"] == "codex" and terms["%2"]["agentIdentity"] == "agy" and terms["%3"]["agentIdentity"] is None
        ps = ade_basement.pane_states()
        assert ps["mc-a"] == {"state": "working", "title": "⌬ my-codex-task"}
        assert ps["mc-b"] == {"state": "waiting", "title": "◈ my-agy-task"}
        assert "mc-c" not in ps


def test_basement_hides_claude_agent_worktrees(tmp_path):
    """Claude Code's `.claude/worktrees/agent-…` checkouts aren't workspaces (#127)."""
    porcelain = "\n".join([
        "worktree /w/widgets", "HEAD abc", "branch refs/heads/main", "",
        "worktree /w/widgets/.claude/worktrees/agent-a1b2", "HEAD def", "detached", "",
        "worktree /w/feat-1", "HEAD 123", "branch refs/heads/feat-1", "",
        "worktree /w/not.claude/worktrees-x", "HEAD 456", "branch refs/heads/x", "",
    ])
    row = "\t".join(["%1", "mc-a", "/w/widgets/.claude/worktrees/agent-a1b2/src", "⠋ Working", "1700001"])

    def fake_tmux(*args):
        return row if args[:2] == ("list-panes", "-a") else ""

    with (
        mock.patch.object(ade_basement, "REPOS", tmp_path / "repos.json"),
        mock.patch("ade_common.GOALS", tmp_path / "goals.json"),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement, "git", return_value=porcelain),
        mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
    ):
        wts = {w["path"]: w for w in ade_basement.call("worktree", "ps")["worktrees"]}
        assert sorted(wts) == ["/w/feat-1", "/w/not.claude/worktrees-x", "/w/widgets"]
        # a pane inside a hidden agent checkout counts toward the checkout that holds it
        assert wts["/w/widgets"]["agents"][0]["state"] == "working"
    assert ade_basement.agent_worktree("/r/.claude/worktrees/agent-1")
    assert not ade_basement.agent_worktree("/r/claude/worktrees/agent-1")
    assert not ade_basement.agent_worktree("/r/.claude/worktreesX")


AGY_CONVERSATION = "fc0c5a24-8263-4d90-be9b-937c0dbadf4f"


@pytest.mark.parametrize("path, hidden", [
    (f"/h/.gemini/antigravity-cli/worktrees/{AGY_CONVERSATION}/swarm-fixer-bf1c1c27", True),
    (f"/h/.gemini/antigravity-cli/worktrees/{AGY_CONVERSATION}/subagent-Shell-Command-Runner-self-ce6796ce", True),
    (f"/h/.gemini/antigravity/worktrees/{AGY_CONVERSATION}/swarm-fixer-bf1c1c27/scripts", True),
    (f"/h/.gemini/antigravity-cli/brain/{AGY_CONVERSATION}/.system_generated/worktrees/fixer", True),
    ("/h/.gemini/antigravity-cli/worktrees/my-feature", False),  # no conversation id: a checkout you made there
    (f"/h/worktrees/{AGY_CONVERSATION}/swarm-fixer-bf1c1c27", False),  # not agy's folder
    (f"/h/.gemini/antigravity-backup/worktrees/{AGY_CONVERSATION}/feature", False),
    ("/projects/.system_generated/worktrees/release", False),
    (f"/projects/brain/{AGY_CONVERSATION}/.system_generated/worktrees/release", False),
    ("/h/.worktrees/widgets/swarm-fixer-bf1c1c27", False),  # a name alone never hides a workspace
    ("/h/.worktrees/widgets/hide-swarm-workspaces", False),
    ("/h/.codex/worktrees/a1b2/widgets", False),  # `codex --worktree`: a session you started
])
def test_agent_worktree_knows_each_harness_folder(path, hidden):
    assert ade_basement.agent_worktree(path) is hidden


def test_agent_worktree_follows_agy_home(tmp_path, monkeypatch):
    home, link = tmp_path / "agy-data", tmp_path / "agy-link"
    home.mkdir()
    link.symlink_to(home)
    worker = home / "worktrees" / AGY_CONVERSATION / "swarm-fixer-bf1c1c27"
    monkeypatch.delenv("AGY_HOME", raising=False)
    assert not ade_basement.agent_worktree(str(worker))
    for value in (home, link):  # AGY_HOME may be the real folder or a link to it
        monkeypatch.setenv("AGY_HOME", str(value))
        assert ade_basement.agent_worktree(str(worker))
        assert ade_basement.agent_worktree(str(link / worker.relative_to(home)))  # a stored path may keep the link
        assert not ade_basement.agent_worktree(str(home / "worktrees/my-feature"))
    nested = tmp_path / "worktrees" / AGY_CONVERSATION  # a data folder that itself sits where a worker could
    for data in (nested, nested / "agy", tmp_path / "brain" / AGY_CONVERSATION / ".system_generated"):
        monkeypatch.setenv("AGY_HOME", str(data))
        assert ade_basement.agent_worktree(str(data / "worktrees" / AGY_CONVERSATION / "swarm-fixer-bf1c1c27"))
        assert not ade_basement.agent_worktree(str(nested / "my-feature"))


def test_swarm_checkouts_stay_hidden_and_their_parent_stays_tracked(gl_home, tmp_path, monkeypatch):
    """Real git worktrees where agy's /swarm puts them (#772): no listing has them, and the workspace that started
    the swarm is still listed with its agent, and can be removed without touching a worker's checkout."""
    import session_reaper

    def run(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], check=True, capture_output=True)

    root = tmp_path.resolve()
    repo, parent, own = root / "widgets", root / "feat-1", root / "swarm-dashboard"
    workers = [root / ".gemini/antigravity-cli/worktrees" / AGY_CONVERSATION / f"swarm-{n}" for n in ("fixer-bf1c1c27", "author-354a4b2e")]
    run("init", "-qb", "main", str(repo))
    run("-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init")
    for path in (parent, own, *workers):
        run("-C", str(repo), "worktree", "add", "-qb", path.name, str(path))
    pane = {"handle": "%1", "session": "mc-0a1b2c3d", "cwd": str(parent), "title": "agy", "at": "1700001", "cmd": "agy", "pid": 1}
    monkeypatch.setattr(ade_basement, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ade_basement, "revive", lambda: None)
    monkeypatch.setattr(ade_basement, "panes", lambda: [dict(pane)])
    monkeypatch.setattr(ade_basement, "_pane_agent_status", lambda *a: ("agy", "working", None, False, False))
    monkeypatch.setattr(ade_basement, "_note_live", lambda *a: {})
    monkeypatch.setattr(ade_basement, "_pane_kind", lambda *a: "agy")
    monkeypatch.setattr(ade_basement.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setattr(ade_basement, "outside", lambda *a, **k: None)
    monkeypatch.setattr(ade_basement, "_close_panes", lambda *a: None)
    monkeypatch.setattr(ade_basement.worktrunk, "run", mock.Mock(side_effect=ade_basement.worktrunk._WtMissing("no wt")))
    shown = {str(repo), str(parent), str(own)}

    scan = {w["path"]: w for w in ade_basement.worktrees()}  # the scan, dispatch and cleanup
    board = {w["path"]: w for w in ade_basement.display_listing()["worktrees"]}  # the board and the sidebar
    assert set(scan) == set(board) == set(session_reaper._workspace_paths([pane])) == shown
    for rows in (scan, board):
        assert [(a["agentType"], a["state"]) for a in rows[str(parent)]["agents"]] == [("agy", "working")]
    assert [t["worktreeId"] for t in ade_basement.terminals()] == [str(parent)]
    assert ade_basement.show(str(workers[0])) is None and ade_basement.show(str(parent))["agents"]

    ade_basement.remove(str(parent))
    assert not parent.exists() and all((w / ".git").exists() for w in workers)
    assert {w["path"] for w in ade_basement.worktrees()} == shown - {str(parent)}


def test_basement_tmux_no_server_vs_error():
    no_srv = subprocess.CompletedProcess(["tmux"], 1, stdout="", stderr="no server running on /tmp/tmux")
    with mock.patch.object(ade_basement.subprocess, "run", return_value=no_srv):
        assert ade_basement.tmux("list-panes") == ""
        with pytest.raises(RuntimeError, match="no server running"):
            ade_basement.tmux("send-keys", "-t", "%1", "hi")
    err = subprocess.CompletedProcess(["tmux"], 1, stdout="", stderr="bad target")
    with mock.patch.object(ade_basement.subprocess, "run", return_value=err), pytest.raises(RuntimeError, match="bad target"):
        ade_basement.tmux("list-panes")


def test_basement_pane_states():
    rows = "\n".join([
        "\t".join(["%1", "mc-work", "/w/a", "⠋ Fixing tests", "1700001"]),
        "\t".join(["%2", "mc-wait", "/w/b", "✳ Ask", "1700002"]),
        "\t".join(["%3", "mc-done", "/w/c", "✳ Shipped", "1700003"]),
        "\t".join(["%4", "mc-shell", "/w/d", "zsh", "1700004"]),
        "\t".join(["%5", "mc-multi", "/w/e", "✳ Multi", "1700005"]),
        "\t".join(["%6", "mc-multi", "/w/e", "⠋ Busy", "1700006"]),
    ])
    screens = {
        "%2": "Which one?\n❯ 1. Yes\n  2. No\n",
        "%3": "✻ Churned for 3s · done\n❯ \n",
        "%5": "❯ \n",
    }

    def fake_tmux(*args):
        if args[:2] == ("list-panes", "-a"):
            return rows + "\n"
        if args[0] == "capture-pane":
            return screens[args[-1]]
        return ""

    with mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux):
        got = ade_basement.pane_states()
    assert got == {
        "mc-work": {"state": "working", "title": "⠋ Fixing tests"},
        "mc-wait": {"state": "waiting", "title": "✳ Ask"},
        "mc-done": {"state": "done", "title": "✳ Shipped"},
        "mc-multi": {"state": "working", "title": "⠋ Busy"},
    }


def test_basement_detects_gemini_node_panes_and_ignores_plain_node(tmp_path):
    """Gemini CLI 0.74.1 runs under `node` with status-glyph titles; plain `node` panes stay non-agents."""
    trust_screen = "\n".join([
        " ╭──────────────────────────────────────────────────────────────────────────╮",
        " │ Do you trust the files in this folder?                                   │",
        " │ ● 1. Trust folder (repo)                                                 │",
        " │   2. Don't trust                                                         │",
        " ╰──────────────────────────────────────────────────────────────────────────╯",
    ])
    signin_screen = "\n".join([
        "╭────────────────────────────────────────────────────────────────────────────╮",
        "│ ? Get started                                                              │",
        "│ How would you like to authenticate for this project?                       │",
        "│ ● 1. Sign in with Google                                                   │",
        "│   2. Use Gemini API Key                                                    │",
        "│ (Use Enter to select)                                                      │",
        "│ Terms of Services and Privacy Notice for Gemini CLI                        │",
        "│ https://geminicli.com/docs/resources/tos-privacy/                          │",
        "╰────────────────────────────────────────────────────────────────────────────╯",
    ])
    idle_screen = "╭──────────────────────────────╮\n│ > Type your message          │\n╰──────────────────────────────╯\n"

    assert ade_basement.state("◇  Ready (repo)", trust_screen.splitlines(), "node") == "waiting"
    assert ade_basement.state("◇  Ready (repo)", signin_screen.splitlines(), "node") == "waiting"
    assert ade_basement.state("◇  Ready (repo)", idle_screen.splitlines(), "node") == "done"
    assert ade_basement.state("◇  Ready (repo (copy))", idle_screen.splitlines(), "node") == "done"
    assert ade_basement.state("✦  Working… (repo)", [], "node") == "working"
    assert ade_basement.state("✦  Analyzing tests (repo (copy))", [], "node") == "working"
    assert ade_basement.state("⏲  Working… (repo)", [], "node") == "working"
    assert ade_basement.state("✋  Action Required (repo)", [], "node") == "waiting"
    assert ade_basement.state("Gemini CLI (repo)", trust_screen.splitlines(), "node") == "waiting"

    # Precedence: screen-detected rate_limited / logged_out / waiting_for_user override working/action titles,
    # while Action Required (✋) overrides a stale working screen.
    rate_limited_screen = [
        "✕ [API Error: You have exhausted your daily quota on this model.]",
        "│ > Type your message │",
    ]
    logged_out_screen = [
        "API Error: 401 OAuth access token has been revoked",
        "│ > Type your message │",
    ]
    question_screen = [
        "Should I proceed with the migration?",
        "│ > Type your message │",
    ]
    working_screen = ["⠋ Analyzing files (esc to cancel)"]
    for title in ("✦  Working… (repo)", "⏲  Working… (repo)", "✋  Action Required (repo)"):
        assert ade_basement.state(title, rate_limited_screen, "node") == "done", title
        assert ade_basement.state(title, logged_out_screen, "node") == "done", title
    for title in ("✦  Working… (repo)", "⏲  Working… (repo)"):
        assert ade_basement.state(title, question_screen, "node") == "waiting", title
    assert ade_basement.state("✋  Action Required (repo)", working_screen, "node") == "waiting"

    # Non-agent node panes, unrelated glyph titles, and exited bare shells with stale Gemini titles
    assert ade_basement.state("node", ["listening on :3000"], "node") is None
    assert ade_basement.state("vite", ["VITE v5 ready"], "node") is None
    assert ade_basement.state("◇ Dashboard", ["listening on :3000"], "node") is None
    assert ade_basement.state("✦ Build", ["compiling..."], "node") is None
    assert ade_basement.state("✦  Working… (repo)", ["user@host repo % "], "zsh") is None
    assert ade_basement.state("✋  Action Required (repo)", ["user@host repo % "], "-bash") is None

    rows = "\n".join([
        "\t".join(["%1", "mc-gem-trust", "/w/feat-1", "◇  Ready (feat-1)", "1700001", "node"]),
        "\t".join(["%2", "mc-gem-auth", "/w/widgets", "◇  Ready (widgets)", "1700002", "node"]),
        "\t".join(["%3", "mc-gem-work", "/w/widgets", "✦  Working… (widgets)", "1700003", "node"]),
        "\t".join(["%4", "mc-vite", "/w/widgets", "vite", "1700004", "node"]),
    ])
    screens = {"%1": trust_screen, "%2": signin_screen, "%3": ""}

    def fake_tmux(*args):
        if args[:2] == ("list-panes", "-a"):
            return rows
        if args[0] == "capture-pane":
            return screens.get(args[-1], "")
        return ""

    with (
        mock.patch.object(ade_basement, "REPOS", tmp_path / "repos.json"),
        mock.patch("ade_common.GOALS", tmp_path / "goals.json"),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets\nworktree /w/feat-1\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
    ):
        ps = ade_basement.pane_states()
        assert ps == {
            "mc-gem-trust": {"state": "waiting", "title": "◇  Ready (feat-1)"},
            "mc-gem-auth": {"state": "waiting", "title": "◇  Ready (widgets)"},
            "mc-gem-work": {"state": "working", "title": "✦  Working… (widgets)"},
        }
        wts = {w["path"]: w for w in ade_basement.call("worktree", "ps")["worktrees"]}
        feat_ag = wts["/w/feat-1"]["agents"][0]
        assert feat_ag["agentType"] == "gemini" and feat_ag["state"] == "waiting"
        assert feat_ag["asking"]["agent"] == "gemini" and feat_ag["asking"]["kind"] == "trust"
        widget_handles = {a["handle"]: (a["agentType"], a["state"]) for a in wts["/w/widgets"]["agents"]}
        assert widget_handles == {"%2": ("gemini", "waiting"), "%3": ("gemini", "working")}


# ---------------------------------------------------------------------------
# ade_t3
# ---------------------------------------------------------------------------

def test_t3_projects_sqlite_worktrees_and_repos(tmp_path):
    ud = tmp_path / "userdata"
    ud.mkdir()
    db_path = ud / "statev2.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("create table projection_projects (project_id text, title text, workspace_root text, deleted_at text)")
    conn.execute("insert into projection_projects values ('p1', 'feat-1', '/w/feat-1', null)")
    conn.execute("insert into projection_projects values ('p-del', 'old', '/w/old', '2026-01-01')")
    conn.commit()
    conn.close()

    def fake_t3(*args, stdin=None):
        if args[:2] == ("thread", "list"):
            return json.dumps([
                {"threadId": "th-1", "status": "running", "updatedAt": "2026-10-27T20:55:40.176Z", "providerInstanceId": "claudeAgent"},
            ])
        if args[:2] == ("thread", "show"):
            return json.dumps({
                "thread": {"threadId": "th-1", "status": "waiting", "updatedAt": "2026-10-27T20:55:40.176Z", "providerInstanceId": "claudeAgent"},
                "messages": [{"role": "user", "text": "check ci"}, {"role": "assistant", "text": "CI passed"}],
            })
        return ""

    goals_file = tmp_path / "goals.json"
    goals_file.write_text(json.dumps({"/w/feat-1": "Merge !3"}))
    with (
        mock.patch.object(ade_t3, "HOME", tmp_path),
        mock.patch.object(ade_t3, "t3", side_effect=fake_t3),
        mock.patch.object(ade_t3, "git_info", side_effect=_fake_git_info),
        mock.patch("ade_common.GOALS", goals_file),
    ):
        assert ade_t3.projects() == [("p1", "feat-1", "/w/feat-1")]

        wts = ade_t3.worktrees()
        assert len(wts) == 1 and wts[0]["comment"] == "Merge !3"
        assert wts[0]["agents"][0]["state"] == "waiting"
        assert wts[0]["agents"][0]["lastAssistantMessage"] == "CI passed"
        assert wts[0]["agents"][0]["agentType"] == "claude"

        assert ade_t3.repos()["repos"][0]["id"] == "/r/widgets"

    for dead_op in ("call", "terminals", "read", "send", "launch", "create", "set_goal", "remove"):
        assert not hasattr(ade_t3, dead_op)


def test_t3_subprocess_wrapper_error():
    ok = subprocess.CompletedProcess(["t3"], 0, stdout="ok", stderr="")
    with mock.patch.object(ade_t3.subprocess, "run", return_value=ok):
        assert ade_t3.t3("thread", "list") == "ok"
    bad = subprocess.CompletedProcess(["t3"], 1, stdout="", stderr="server down")
    with mock.patch.object(ade_t3.subprocess, "run", return_value=bad), pytest.raises(RuntimeError, match="server down"):
        ade_t3.t3("thread", "list")


def test_basement_worktrees_detects_wrapped_and_fresh_harnesses(gl_home):
    import last_agent

    now_ms = int(ade_basement.time.time() * 1000)
    last_agent.note({"/w/fresh": ("codex", "mc-fresh", now_ms), "/w/node-cx": ("codex", "mc-node", now_ms - 60_000)})
    pane_rows = [
        {"handle": "%1", "session": "mc-1", "cwd": "/w/feat-1/sub", "title": "⠋ Working", "at": "1700001", "cmd": "claude"},
        {"handle": "%2", "session": "mc-fresh", "cwd": "/w/fresh", "title": "zsh", "at": "1700002", "cmd": "zsh"},
        {"handle": "%3", "session": "mc-node", "cwd": "/w/node-cx", "title": "codex", "at": "1700003", "cmd": "node"},
        {"handle": "%4", "session": "mc-gem", "cwd": "/w/gem", "title": "gemini", "at": "1700004", "cmd": "gemini"},
        {"handle": "%5", "session": "mc-oc", "cwd": "/w/oc", "title": "opencode", "at": "1700005", "cmd": "opencode"},
        {"handle": "%6", "session": "mc-pi", "cwd": "/w/pi", "title": "pi", "at": "1700006", "cmd": "pi"},
    ]
    screens = {"%3": ["Working (5s · esc to interrupt)"], "%4": ["▸ 1. Allow", "  2. Deny"]}
    porcelain = "\n".join(f"worktree {p}" for p in ("/w/feat-1", "/w/fresh", "/w/node-cx", "/w/gem", "/w/oc", "/w/pi"))
    with (
        mock.patch.object(ade_basement, "saved", return_value=["/w"]),
        mock.patch.object(ade_basement, "git", return_value=porcelain),
        mock.patch.object(ade_basement, "git_info", side_effect=lambda p: {"repoId": "/w", "repo": "w", "path": p, "branch": "feat", "isMainWorktree": False}),
        mock.patch.object(ade_basement, "panes", return_value=pane_rows),
        mock.patch.object(ade_basement, "screen", side_effect=lambda h: screens.get(h, [])),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
    ):
        by_id = {w["id"]: w for w in ade_basement.worktrees()}
    assert by_id["/w/feat-1"]["agents"][0]["agentType"] == "claude" and by_id["/w/feat-1"]["agents"][0]["state"] == "working"
    assert by_id["/w/feat-1"]["agents"][0]["paneKey"] == "basement:%1"
    assert by_id["/w/fresh"]["agents"][0]["agentType"] == "codex" and by_id["/w/fresh"]["agents"][0]["state"] == "working"
    assert by_id["/w/node-cx"]["agents"][0]["agentType"] == "codex" and by_id["/w/node-cx"]["agents"][0]["state"] == "working"
    assert by_id["/w/gem"]["agents"][0]["agentType"] == "gemini" and by_id["/w/gem"]["agents"][0]["state"] == "waiting"
    assert by_id["/w/oc"]["agents"][0]["agentType"] == "opencode" and by_id["/w/pi"]["agents"][0]["agentType"] == "pi"
    with (
        mock.patch.object(ade_basement, "panes", return_value=pane_rows),
        mock.patch.object(ade_basement, "screen", side_effect=lambda h: screens.get(h, [])),
    ):
        ps = ade_basement.pane_states()
    assert ps["mc-fresh"] == {"state": "working", "title": "⌬ zsh"}
    assert ps["mc-node"] == {"state": "working", "title": "⌬ codex"}
    assert ps["mc-gem"] == {"state": "waiting", "title": "gemini"}


def test_basement_symlinked_cwd_and_failed_create_does_not_mutate_repos(tmp_path, gl_home):
    import last_agent

    real_root = tmp_path / "real"
    real_wt = real_root / "feat-1"
    (real_wt / "sub").mkdir(parents=True)
    link_root = tmp_path / "link"
    link_root.symlink_to(real_root)
    now_ms = int(ade_basement.time.time() * 1000)
    last_agent.note({str(real_wt): ("codex", "mc-sym", now_ms - 60_000)})

    pane = {"handle": "%4", "session": "mc-sym", "cwd": str(link_root / "feat-1" / "sub"),
            "title": "codex", "at": "1700001", "cmd": "node"}
    with (
        mock.patch.object(ade_basement, "saved", return_value=[str(real_root)]),
        mock.patch.object(ade_basement, "git", return_value=f"worktree {real_wt}\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=lambda p: {
            "repoId": str(real_root), "repo": "widgets", "path": p, "branch": "feat-1", "isMainWorktree": False,
        }),
        mock.patch.object(ade_basement, "panes", return_value=[pane]),
        mock.patch.object(ade_basement, "screen", return_value=["Working (3s · esc to interrupt)"]),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
    ):
        wts = ade_basement.worktrees()
        terms = ade_basement.terminals()
    assert wts[0]["agents"][0]["agentType"] == "codex" and wts[0]["agents"][0]["paneKey"] == "basement:%4"
    assert terms == [{
        "handle": "%4", "title": "codex", "lastOutputAt": 1700001000,
        "agentIdentity": "codex", "worktreeId": str(real_wt),
        "tabId": "basement", "leafId": "%4", "session": "mc-sym",
    }]

    # Reverse direction: worktree registered via symlink path while pane cwd is realpath
    assert ade_basement._owner_of(str(real_wt / "sub"), [str(link_root / "feat-1")]) == str(link_root / "feat-1")

    # Failed worktrunk.create must not pollute repos.json
    repos_file = gl_home / "repos.json"
    with (
        mock.patch.object(ade_basement, "REPOS", repos_file),
        mock.patch.object(ade_basement, "main_checkout", return_value="/r/new-repo"),
        mock.patch.object(ade_basement.worktrunk, "create", side_effect=RuntimeError("branch exists")),
        pytest.raises(RuntimeError, match="branch exists"),
    ):
        ade_basement.create("/r/new-repo", "feat-dup")
    assert not repos_file.exists() and ade_basement.saved() == []


def test_greenlight_scan_and_orchestrate_recognize_basement_agent(gl_home):
    import dash
    import decide
    import greenlight
    import last_agent
    import orchestrate
    import ws_state

    now_ms = int(ade_basement.time.time() * 1000)
    last_agent.note({"/w/login-fix": ("codex", "mc-login", now_ms - 60_000)})
    ade_basement.ade_common.set_goal("/w/login-fix", "Fix login")
    ade_basement.ade_common.set_goal("/w/claude-wt", "Fix auth")

    pane_rows = [
        {"handle": "%7", "session": "mc-login", "cwd": "/w/login-fix", "title": "codex", "at": "1700001", "cmd": "node"},
        {"handle": "%8", "session": "mc-claude", "cwd": "/w/claude-wt", "title": "✳ Claude", "at": "1700002", "cmd": "claude"},
    ]
    screens = {
        "%7": "Working (4s · esc to interrupt)\n",
        "%8": "Pick one\n❯ 1. Yes\n  2. No\n",
    }

    def fake_tmux(*args):
        if args[0] == "capture-pane":
            handle = args[args.index("-t") + 1]
            return screens[handle]
        return ""

    calls = []

    def real_basement_orca(*args, **kw):
        calls.append(args)
        if args[:2] == ("agent", "launch"):
            raise AssertionError("must not dispatch a duplicate agent while Basement agent is running")
        return ade_basement.call(*args)

    def fake_git_info(path):
        return {
            "path": path, "repo": "widgets", "repoId": "/w", "projectId": "github:acme/widgets",
            "branch": Path(path).name, "isMainWorktree": False,
        }

    with (
        mock.patch.object(greenlight, "orca", side_effect=real_basement_orca),
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]),
        mock.patch.object(greenlight, "gh", return_value=[]),
        mock.patch.object(greenlight, "upstream_gone", return_value=False),
        mock.patch.object(ade_basement, "saved", return_value=["/w"]),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/login-fix\nworktree /w/claude-wt\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=fake_git_info),
        mock.patch.object(ade_basement, "panes", return_value=pane_rows),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
    ):
        res = greenlight.scan(save=False)
        rows_by_name = {r["name"]: r for r in res["rows"]}
        row = rows_by_name["login-fix"]
        assert row["agent"]["state"] == "working" and row["agent"]["type"] == "codex"
        assert row["agent"]["pane_key"] == "basement:%7"
        assert row["next"]["owner"] == "working"

        # Positive screen-reading path: greenlight.screen matches paneKey via real ade_basement.terminals() and reads terminal
        calls.clear()
        terms = ade_basement.terminals()
        seen = greenlight.screen(row, {row["id"]: terms})
        assert seen is not None and seen["state"] == "working"
        assert any(c[:2] == ("terminal", "read") and "%7" in c for c in calls)

        # dash.waiting_term finds the terminal for both Claude and node-wrapped Codex waiting panes
        wt_claude = dash.waiting_term("claude-wt")
        assert not isinstance(wt_claude, str) and wt_claude[2] == "%8"
        screens["%7"] = "Pick one\n▸ 1. Apply\n  2. Skip\n"
        wt_codex = dash.waiting_term("login-fix")
        assert not isinstance(wt_codex, str) and wt_codex[2] == "%7"

        # Restore working screen for blocking checks
        screens["%7"] = "Working (4s · esc to interrupt)\n"
        card = ws_state.load(row["card"])
        assert orchestrate.plan([row], {row["card"]: card}, judge=False) == []

        # TOCTOU race: stale scan rows still block dispatch via live_worktree
        stale_none = {**row, "next": {"step": "freeform", "owner": "agent", "action": "work toward goal: Fix login"},
                      "agent": {"state": "none", "type": None, "pane_key": None, "last": ""}}
        out = orchestrate.act_one(stale_none, stale_none["name"], {"do": "dispatch", "sig": orchestrate.sig(stale_none)}, {row["card"]: card})
        assert any("agent started or is waiting" in line for line in out), out

        stale_done = {**stale_none, "agent": {"state": "done", "type": "codex", "pane_key": "basement:%7", "last": ""}}
        out2 = orchestrate.act_one(stale_done, stale_done["name"], {"do": "dispatch", "sig": orchestrate.sig(stale_done)}, {row["card"]: card})
        assert any("agent started or is waiting" in line for line in out2), out2
        assert not any(c[:2] == ("agent", "launch") for c in calls)

        # merge_agent_blocks: blocks when working, unblocks when screen shows idle finished prompt
        live = orchestrate.live_worktree(row)
        assert orchestrate.merge_agent_blocks(live, row) is True
        screens["%7"] = "Done.\n› \n"
        with mock.patch.object(decide, "choice", return_value={"choice": "finished", "confidence": 0.92, "probs": {"finished": 0.92}, "provider": "test"}):
            assert orchestrate.merge_agent_blocks(live, row) is False

        # active_agent_blocks(rate_limit_handoff=True): unblocks when screen shows rate limit
        screens["%7"] = "You've hit your usage limit. Try again later.\n"
        assert orchestrate.active_agent_blocks(live, row, rate_limit_handoff=True) is False


def test_basement_panes_carry_their_session_start():
    """A pane's session start (#{session_created}) rides along: redraws move `at`, never `created`; old 5/6-field rows still parse."""
    rows = ["\t".join(["%9", "mc-old", "/w/a", "✳ Claude", "1700009", "claude", "1600000"]),
            "\t".join(["%1", "mc-a", "/w/a", "✳ Claude", "1700000"])]
    with mock.patch.object(ade_basement, "tmux", return_value="\n".join(rows) + "\n"):
        got = {p["handle"]: p for p in ade_basement.panes()}
    assert got["%9"]["created"] == "1600000" and got["%9"]["at"] == "1700009"
    assert got["%1"]["created"] == "" and got["%1"]["cmd"] == ""


def test_scan_counts_a_claude_waiting_on_its_background_shells_as_working(gl_home):
    """A turn that ended on running background shells ("· 2 shells" under the box) is working everywhere: worktree ps,
    the scan row and its primary pane (over a newer idle agent in the same worktree), the step's owner, the merge block,
    and the `shells` flag cleanup skips on (tests/test_cleanup.py drives that). Once the shells end, the scrollback's
    "2 shells still running" row doesn't keep it working."""
    import decide
    import greenlight
    import orchestrate

    ade_basement.ade_common.set_goal("/w/widgets-fix", "Fix widgets")
    rule, done = "─" * 100, "11:52 AM"
    shells = "\n".join(["⏺ Waiting on the test loop and the coverage rerun.", f"✻ Cooked for 14s · done {done} · 2 shells still running",
                        rule, "❯ ", rule, "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 🖥 dev-host1 | 📁 widgets-fix | ✏️ +3 -0",
                        "  -- INSERT -- ⏵⏵ bypass permissions on · PR #12 · 2 shells · ← 1 agent"]) + "\n"
    ended = shells.replace(" · 2 shells · ", " · ")
    screens = {"%8": shells, "%9": "✻ Churned for 3s · done 9:01 AM\n" + rule + "\n❯ \n" + rule + "\n"}
    panes = [  # the idle one printed last
        {"handle": "%8", "session": "mc-shells", "cwd": "/w/widgets-fix", "title": "✳ Widgets fix", "at": "1700001", "cmd": "claude"},
        {"handle": "%9", "session": "mc-idle", "cwd": "/w/widgets-fix", "title": "✳ Review", "at": "1700009", "cmd": "claude"},
    ]
    calls = []

    def basement(*args, **kw):
        calls.append(args)
        if args[:2] in (("agent", "launch"), ("terminal", "send")):
            raise AssertionError("never types into or dispatches over an agent waiting on its shells")
        return ade_basement.call(*args)

    def git_info(path):
        return {"path": path, "repo": "widgets", "repoId": "/w", "projectId": "github:acme/widgets", "branch": "widgets-fix",
                "isMainWorktree": False}

    finished = {"choice": "finished", "confidence": 0.92, "probs": {"finished": 0.92}, "provider": "test"}
    with (
        mock.patch.object(greenlight, "orca", side_effect=basement),
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]),
        mock.patch.object(greenlight, "gh", return_value=[]),
        mock.patch.object(greenlight, "upstream_gone", return_value=False),
        mock.patch.object(ade_basement, "saved", return_value=["/w"]),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets-fix\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=git_info),
        mock.patch.object(ade_basement, "panes", return_value=panes),
        mock.patch.object(ade_basement, "tmux", side_effect=lambda *a: screens[a[a.index("-t") + 1]] if a[0] == "capture-pane" else ""),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
        mock.patch.object(decide, "choice", return_value=finished),  # a model that reads the idle prompt as finished
    ):
        ags = {a["handle"]: a for a in ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]}
        assert (ags["%8"]["state"], ags["%8"].get("shells"), ags["%9"]["state"], ags["%9"].get("shells")) == ("working", True, "done", None)
        row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
        assert (row["agent"]["state"], row["agent"]["pane_key"], row["next"]["owner"]) == ("working", "basement:%8", "working")
        live = orchestrate.live_worktree(row)
        assert orchestrate.merge_agent_blocks(live, row) is True

        # a stale OSC 7501 "done" sidecar cannot demote a pane with live background shells to {"state": "done", "shells": True}
        with mock.patch.object(ade_basement.osc, "load_all_states", return_value={"mc-shells": {"status": {"state": "done", "app": "claude"}}}):
            ags = {a["handle"]: a for a in ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]}
            assert (ags["%8"]["state"], ags["%8"].get("shells")) == ("working", True)
            assert ade_basement.pane_states()["mc-shells"]["state"] == "working"

        screens["%8"] = ended  # the shells ended: the "2 shells still running" row stays in the scrollback
        ags = {a["handle"]: a for a in ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]}
        assert (ags["%8"]["state"], ags["%8"].get("shells")) == ("done", None)
        row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
        assert row["agent"]["state"] == "done" and row["agent"]["pane_key"] == "basement:%9"

        # a 40-column pane (Claude v2.1.336, captured): the mode line is cut before its chip, the turn's row wraps
        narrow = ["⏺ Waiting.", f"✻ Baked for 4s · done {done} · 1 shell", "  still running", "─" * 40, "❯\xa0", "─" * 40,
                  "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 5% | 🖥…", "  -- INSERT -- ⏵⏵ bypass permissions"]
        screens["%8"] = "\n".join(narrow) + "\n"
        ags = {a["handle"]: a for a in ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]}
        assert (ags["%8"]["state"], ags["%8"].get("shells")) == ("working", True)
        row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
        assert (row["agent"]["state"], row["agent"]["pane_key"], row["next"]["owner"]) == ("working", "basement:%8", "working")
        screens["%8"] = "\n".join([narrow[0], f"✻ Baked for 4s · done {done}", *narrow[3:]]) + "\n"  # ended: the row redrawn bare
        ags = {a["handle"]: a for a in ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]}
        assert (ags["%8"]["state"], ags["%8"].get("shells")) == ("done", None)

        # /plan in a 32-column pane: Claude redraws the turn's row without its suffix and the cut takes the chip whole, so
        # nothing on screen says shells. The pane's processes do: Claude's Bash call shell (a real child of this test)
        bare = ["⏺ Waiting.", f"✻ Baked for 4s · done {done}", "❯ /plan", "  ⎿  Enabled plan mode", "─" * 32, "❯\xa0",
                "─" * 32, "  [Opus 5.5 ⚡high] ░░░░░░░…", "  ⏸ plan mode on (shift+tab…"]
        screens["%8"] = "\n".join(bare) + "\n"
        assert not ade_basement.bg_shells(bare)
        sh = subprocess.Popen(["/bin/sh", "-c", "sleep 30; : /tmp/.claude/shell-snapshots/snapshot-zsh-1.sh"])
        try:
            pid = str(os.getpid())
            tmux = mock.patch.object(ade_basement, "tmux", side_effect=lambda *a: (
                screens[a[a.index("-t") + 1]] if a[0] == "capture-pane" else pid if a[-1] == "#{pane_pid}" and a[3] == "%8" else ""))
            with tmux:
                for _ in range(50):  # ps lists the child once it has exec'd
                    ade_basement._KIDS = (0.0, {})
                    if ade_basement._live_shells("%8"):
                        break
                    time.sleep(0.05)
                ags = {a["handle"]: a for a in ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]}
                assert (ags["%8"]["state"], ags["%8"].get("shells"), ags["%9"]["state"]) == ("working", True, "done")
                row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
                assert (row["agent"]["state"], row["agent"].get("shells"), row["next"]["owner"]) == ("working", True, "working")
                live = orchestrate.live_worktree(row)
                assert orchestrate.merge_agent_blocks(live, row) is True  # its screen alone reads an idle box
                stale = {**row, "agent": {**row["agent"], "state": "done"}}  # a tick's scan from before: no dispatch over it
                assert orchestrate.active_agent_blocks(live, stale) is True
                with mock.patch.object(ade_basement.ade_common, "BG_SHELLS_MAX_H", 0):  # a server left running: capped
                    assert not ade_basement._live_shells("%8")
                # pane pid from panes() avoids per-pane tmux display-message; external.TTL = 0 forces a fresh ps snapshot
                panes[0]["pid"], panes[1]["pid"] = pid, "1"
                server_wide = ("display-message", "-p", "#{start_time}")  # revive's one call per listing (#397), never per pane
                with mock.patch.object(ade_basement, "tmux", side_effect=lambda *a: screens[a[a.index("-t") + 1]] if a[0] == "capture-pane" else "" if a == server_wide else (_ for _ in ()).throw(AssertionError(a))):
                    assert ade_basement.call("worktree", "ps")["worktrees"][0]["agents"][0]["shells"] is True
                sh.kill()
                sh.wait()
                with mock.patch.object(ade_basement.external, "TTL", 0):  # fresh re-check (orchestrate.py) never serves stale _KIDS
                    ags = {a["handle"]: a for a in ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]}
                assert (ags["%8"]["state"], ags["%8"].get("shells")) == ("done", None)  # the shell ended
        finally:
            sh.kill()
            sh.wait()
    assert not any(c[:2] in (("agent", "launch"), ("terminal", "send")) for c in calls)


def test_question_over_background_shells_keeps_its_answer_through_the_dashboard(gl_home):
    """A Claude turn that ends on a question while its background shell runs: worktree ps says working (shells), the scan's
    screen reading says waiting_for_user. The dashboard's snapshot and the sidebar keep the question and its Answer, the
    answer reaches the pane, and the next turn (shells no longer the only work) reads working again."""
    import dash
    import decide
    import greenlight

    ade_basement.ade_common.set_goal("/w/widgets-fix", "Fix widgets")
    rule = "─" * 100
    asked = "\n".join(["⏺ The check is still going. Two ways on:", "", "  1. Keep it running", "  2. Stop it now", "",
                       "  Should I keep the background check running or stop it now?",
                       "✻ Cooked for 4s · done 11:52 AM · 1 shell still running", rule,
                       "❯ \x1b[2mkeep it running\x1b[0m", rule,  # Claude's dim reply suggestion, not a draft
                       "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 📁 widgets-fix",
                       "  -- INSERT -- ⏵⏵ bypass permissions on · 1 shell"]) + "\n"
    screens = {"%8": asked}
    panes = [{"handle": "%8", "session": "mc-q", "cwd": "/w/widgets-fix", "title": "✳ Widgets fix", "at": "1700001", "cmd": "claude"}]
    sent = []

    def basement(*args, **kw):
        if args[:2] == ("terminal", "send"):
            sent.append(args)
            return {"ok": True}
        return ade_basement.call(*args)

    def git_info(path):
        return {"path": path, "repo": "widgets", "repoId": "/w", "projectId": "github:acme/widgets", "branch": "widgets-fix",
                "isMainWorktree": False}

    waiting = {"choice": "waiting_for_user", "confidence": 0.85, "probs": {"waiting_for_user": 0.85}, "provider": "test"}
    with (
        mock.patch.object(greenlight, "orca", side_effect=basement),
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]),
        mock.patch.object(greenlight, "gh", return_value=[]),
        mock.patch.object(greenlight, "upstream_gone", return_value=False),
        mock.patch.object(ade_basement, "saved", return_value=["/w"]),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets-fix\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=git_info),
        mock.patch.object(ade_basement, "panes", return_value=panes),
        mock.patch.object(ade_basement, "tmux", side_effect=lambda *a: screens[a[a.index("-t") + 1]] if a[0] == "capture-pane" else ""),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
        mock.patch.object(decide, "choice", return_value=waiting),  # the model's reading of the question at the idle prompt
        mock.patch.object(dash.blocking, "cached", return_value={}),
        mock.patch.object(dash.placement, "machines", return_value={}),
    ):
        ag = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"][0]
        assert (ag["state"], ag.get("shells")) == ("working", True)
        row = next(r for r in greenlight.scan()["rows"] if r["name"] == "widgets-fix")
        assert (row["agent"]["state"], row["next"]["owner"]) == ("waiting", "me")
        puck = next(p for p in dash.snapshot()["pucks"] if p["name"] == "widgets-fix")
        assert (puck["agent"]["state"], puck["state"]) == ("waiting", "needs")  # the page's asking(p): its Answer stays
        tree = next(t for t in dash.trees() if t["name"] == "widgets-fix")
        assert (tree["agent"], tree["state"]) == ("waiting", "needs")
        assert next(r for r in dash._board_rows()[0] if r["name"] == "widgets-fix")["agent"]["state"] == "waiting"
        asked_out = dash.ask_user("widgets-fix")
        assert "error" not in asked_out and asked_out["kind"] == "prompt" and asked_out["options"] == [], asked_out
        assert dash.answer("widgets-fix", "stop it") == {"ok": True, "since": ag.get("stateStartedAt")}
        assert dash.answer("widgets-fix", "1") == {"ok": True, "since": ag.get("stateStartedAt")}  # a list in its reply isn't a picker
        assert [c[-3:] for c in sent] == [("--text", "stop it", "--enter"), ("--text", "1", "--enter")]  # never Esc or a bare digit

        # the pane printed since the scan (an answer typed there, its turn, a new end on the same shell): the scan's
        # question is stale, so no hold and no click from the page types into it until the next scan reads it again
        panes[0]["at"] = str(int(time.time()) + 60)
        assert next(p for p in dash.snapshot()["pucks"] if p["name"] == "widgets-fix")["agent"]["state"] == "working"
        assert next(t for t in dash.trees() if t["name"] == "widgets-fix")["agent"] == "working"
        assert dash.answer("widgets-fix", "1") == {"error": "its agent isn't waiting on you any more"}
        panes[0]["at"] = "1700001"

        screens["%8"] = asked.replace("✻ Cooked for 4s · done 11:52 AM · 1 shell still running", "✶ Stopping… (2s · esc to interrupt)")
        panes[0]["title"] = "⠂ Widgets fix"  # its next turn: working on its own, not on the shell alone
        ag = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"][0]
        assert (ag["state"], ag.get("shells")) == ("working", None)
        puck = next(p for p in dash.snapshot()["pucks"] if p["name"] == "widgets-fix")
        assert puck["agent"]["state"] == "working"  # the scan's question is answered: no hold over a real turn
        assert dash.answer("widgets-fix", "again") == {"error": "its agent isn't waiting on you any more"}


def test_basement_tmux_target_gone_classification():
    """Missing pane/session/window (and no-server on targeted reads) raises TargetGone; untargeted list-panes returns ''."""
    for stderr in ("can't find pane: %99", "can't find session: mc-gone", "can't find window: 3", "session not found: mc-gone"):
        err = subprocess.CompletedProcess(["tmux"], 1, stdout="", stderr=stderr)
        with mock.patch.object(ade_basement.subprocess, "run", return_value=err):
            with pytest.raises(ade_basement.TargetGone):
                ade_basement.tmux("capture-pane", "-p", "-t", "%99")
            assert ade_basement.screen("%99") is None
            with pytest.raises(RuntimeError) as exc_info:
                ade_basement.tmux("send-keys", "-t", "%99", "hi")
            assert type(exc_info.value) is RuntimeError
    for stderr in ("no server running on /tmp/tmux", "error connecting to /tmp/tmux",
                   "no current target", "no sessions", "No Current Target"):
        no_srv = subprocess.CompletedProcess(["tmux"], 1, stdout="", stderr=stderr)
        with mock.patch.object(ade_basement.subprocess, "run", return_value=no_srv):
            assert ade_basement.tmux("list-panes", "-a") == ""
            assert ade_basement.tmux("display-message", "-p", "#{start_time}") == ""
            assert ade_basement.panes() == []
            assert ade_basement.screen("%99") is None
            for targeted in (("capture-pane", "-p", "-t", "%99"), ("display-message", "-p", "-t", "=mc-x:", "#{pane_id}"),
                             ("list-panes", "-t", "=mc-x"), ("list-panes", "-t=mc-x")):
                with pytest.raises(ade_basement.TargetGone):
                    ade_basement.tmux(*targeted)
            with pytest.raises(RuntimeError) as exc_info:
                ade_basement.tmux("send-keys", "-t", "%99", "hi")
            assert type(exc_info.value) is RuntimeError
    assert ade_basement.is_target_gone(RuntimeError("tmux capture-pane: no current target"))
    assert ade_basement.is_target_gone(RuntimeError("tmux list-panes: no sessions"))
    bad = subprocess.CompletedProcess(["tmux"], 1, stdout="", stderr="unknown flag -Z")
    with mock.patch.object(ade_basement.subprocess, "run", return_value=bad):
        with pytest.raises(RuntimeError) as exc_info:
            ade_basement.screen("%99")
        assert not isinstance(exc_info.value, ade_basement.TargetGone)


def test_basement_vanished_pane_mid_scan_and_turn_real_tmux(tmp_path):
    """Real tmux socket: a pane/session closed between list-panes and capture-pane never crashes screen(),
    _pane_agent(), worktrees(), pane_states(), or dash.turn() — it is omitted/gone while live panes survive."""
    import io
    import secrets
    import shutil
    import sys

    import dash
    import decide
    import osc
    import pane

    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        pytest.skip("tmux not installed")
    sock = f"gl-test-vanished-{os.getpid()}-{secrets.token_hex(4)}"
    wt = tmp_path / "feat-vanish"
    wt.mkdir()
    wt_s = str(wt)

    def run_tmux(*args):
        return subprocess.run([tmux_bin, "-L", sock, *args], capture_output=True, text=True, timeout=10)

    try:
        assert run_tmux("new-session", "-d", "-s", "mc-live", "-c", wt_s, "sleep", "30").returncode == 0
        assert run_tmux("new-session", "-d", "-s", "mc-dead", "-c", wt_s, "sleep", "30").returncode == 0
        live_id = run_tmux("display-message", "-p", "-t", "=mc-live:", "#{pane_id}").stdout.strip()
        dead_id = run_tmux("display-message", "-p", "-t", "=mc-dead:", "#{pane_id}").stdout.strip()
        assert live_id and dead_id

        # Simulate list-panes having seen both panes right before mc-dead closed (with a stale OSC sidecar on mc-dead)
        osc.save_session_state("mc-dead", {"status": {"state": "done", "app": "claude"}}, home=tmp_path)
        stale_panes = [
            {"handle": dead_id, "session": "mc-dead", "cwd": wt_s, "title": "✳ Done", "at": "1700000010", "cmd": "claude", "created": "1700000000"},
            {"handle": live_id, "session": "mc-live", "cwd": wt_s, "title": "⠋ Working", "at": "1700000005", "cmd": "claude", "created": "1700000000"},
        ]
        assert run_tmux("kill-session", "-t", "=mc-dead").returncode == 0

        with (
            mock.patch.object(ade_basement, "TMUX_SOCKET", sock),
            mock.patch.object(ade_basement, "HOME", tmp_path),
            mock.patch.object(ade_basement, "REPOS", tmp_path / "repos.json"),
            mock.patch.object(ade_basement, "STARTS", tmp_path / "work-starts.json"),
            mock.patch.object(ade_basement, "RUN_STARTS", tmp_path / "run-starts.json"),
            mock.patch("ade_common.GOALS", tmp_path / "goals.json"),
            mock.patch("importers.first_run"),
            mock.patch.object(ade_basement, "panes", return_value=stale_panes),
            mock.patch.object(ade_basement, "git", return_value=f"worktree {wt_s}\n"),
            mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
            mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
        ):
            assert ade_basement.screen(dead_id) is None
            assert isinstance(ade_basement.screen(live_id), list)
            with pytest.raises(ade_basement.TargetGone):
                ade_basement.read(dead_id, 60)
            assert ade_basement._pane_agent(stale_panes[0], wt_s) == (None, None, None, False)

            wts = ade_basement.worktrees()
            assert len(wts) == 1
            assert [a["session"] for a in wts[0]["agents"]] == ["mc-live"]
            assert wts[0]["lastOutputAt"] == 1700000005 * 1000

            ps = ade_basement.pane_states()
            assert "mc-dead" not in ps and ps["mc-live"]["state"] == "working"

            # Basement turn check on the vanished session returns gone without dash_error
            with mock.patch.object(decide, "choice", return_value={"provider": "local", "confidence": 0, "choice": "", "probs": {}}):
                assert dash.turn("mc-dead") == {"state": "gone", "prob": 1.0}
                assert dash.turn("mc-live")["state"] == "finished"

            buf = io.StringIO()
            with mock.patch.object(sys, "argv", ["dash.py", "turn", "mc-dead"]), \
                 mock.patch.object(sys, "stdout", buf), \
                 mock.patch.object(dash, "oops") as m_oops:
                dash.main()
            assert json.loads(buf.getvalue()) == {"session": "mc-dead", "state": "gone", "prob": 1.0}
            assert m_oops.call_count == 0

            # Closing the last session shuts down the tmux server (no server running): every targeted read treats it as gone/fail-closed
            assert run_tmux("kill-session", "-t", "=mc-live").returncode == 0
            assert ade_basement.screen(live_id) is None
            with pytest.raises(ade_basement.TargetGone):
                ade_basement.read(live_id, 60)
            assert dash.turn("mc-live") == {"state": "gone", "prob": 1.0}
            last_stale = [{"handle": live_id, "session": "mc-live", "cwd": wt_s, "title": "✳ Idle", "at": "1700000015", "cmd": "claude", "created": "1700000000"}]
            with mock.patch.object(ade_basement, "panes", return_value=last_stale):
                wts_after = ade_basement.worktrees()
                assert len(wts_after) == 1 and wts_after[0]["agents"] == [] and wts_after[0]["lastOutputAt"] is None
                assert ade_basement.pane_states() == {}
                assert pane.list_panes(home=tmp_path) == []
                assert pane.wait_pane("mc-live", want="done", timeout=1, interval=0.05, home=tmp_path) == {"matched": False, "reason": "missing", "state": "missing"}
        with mock.patch.object(ade_basement, "TMUX_SOCKET", sock):
            assert ade_basement.panes() == []
    finally:
        run_tmux("kill-server")


def test_live_processes_decide_claude_bg_shells_over_redrawn_screen(gl_home, tmp_path):
    """Where the pane's processes can be read, they decide: a redrawn/compacted screen with stale shell chips and no
    live background command reads as done, and the 2 h cap runs from the command's own start. The screen clock stays
    only as the fallback when processes cannot be read."""
    import decide
    import greenlight

    ade_basement.ade_common.set_goal("/w/widgets-fix", "Fix widgets")
    rule = "─" * 100

    def _screen(summary, done_at):
        return "\n".join([
            f"⏺ {summary}",
            f"✻ Cooked for 14s · done {done_at} · 1 shell still running",
            rule, "❯ ", rule,
            "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 🖥 dev-host1 | 📁 widgets-fix",
            "  -- INSERT -- ⏵⏵ bypass permissions on · PR #12 · 1 shell",
        ]) + "\n"

    screens = {"%8": _screen("First turn finished.", "2:40 PM")}
    panes = [{"handle": "%8", "session": "mc-shells", "cwd": "/w/widgets-fix", "title": "✳ Widgets fix",
              "at": "1700001", "cmd": "claude", "pid": "4242"}]

    def git_info(path):
        return {"path": path, "repo": "widgets", "repoId": "/w", "projectId": "github:acme/widgets",
                "branch": "widgets-fix", "isMainWorktree": False}

    finished = {"choice": "finished", "confidence": 0.92, "probs": {"finished": 0.92}, "provider": "test"}
    kids_table: dict[int, list[tuple[int, str, str]]] = {1: [(4242, "05:00", "claude")]}
    snap_cmd = "zsh -c source ~/.claude/shell-snapshots/snapshot-zsh-1.sh && eval 'sleep 99'"

    def _launches(ok):
        """A real launch() beside that pane, up to the spawn: it goes ahead, or is refused for the agent at work."""
        with (mock.patch.object(ade_basement.os.path, "isdir", return_value=True), mock.patch.object(ade_basement, "outside", return_value=None),
              mock.patch.object(ade_basement, "HOME", tmp_path), mock.patch.object(ade_basement.last_agent, "note"),
              mock.patch.object(ade_basement, "_spawn") as spawn):
            if ok:
                ade_basement.launch("/w/widgets-fix", "claude", "verify it")
            else:
                with pytest.raises(RuntimeError, match="already working"):
                    ade_basement.launch("/w/widgets-fix", "claude", "verify it")
        assert spawn.called is ok

    with (
        mock.patch.object(greenlight, "orca", side_effect=lambda *a, **_kw: ade_basement.call(*a)),
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]),
        mock.patch.object(greenlight, "gh", return_value=[]),
        mock.patch.object(greenlight, "upstream_gone", return_value=False),
        mock.patch.object(ade_basement, "saved", return_value=["/w"]),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets-fix\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=git_info),
        mock.patch.object(ade_basement, "panes", return_value=panes),
        mock.patch.object(ade_basement, "tmux", side_effect=lambda *a: screens[a[a.index("-t") + 1]] if a[0] == "capture-pane" else ""),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
        mock.patch.object(decide, "choice", return_value=finished),
    ):
        # 1. Readable process tree, no live background command: done, even when the screen compacts and redraws new rows.
        with mock.patch.object(ade_basement, "_kids", side_effect=lambda fresh=False: kids_table):
            for text, at in (("First turn finished.", "2:40 PM"), ("Compacted conversation summary.", "3:55 PM")):
                screens["%8"] = _screen(text, at)
                ags = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]
                assert (ags[0]["state"], ags[0].get("shells"), ags[0].get("shellsChecked")) == ("done", None, True)
                row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
                assert (row["agent"]["state"], row["agent"].get("shells"), row["next"]["owner"]) == ("done", None, "agent")
                _launches(True)  # and the next agent starts there: the launch reads the pane as the scan does

            # 2. A live background command younger than 2 h counts as working; once its own etime reaches 2 h, done even after redraw.
            kids_table[4242] = [(4300, "01:59:50", snap_cmd)]
            ags = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]
            assert (ags[0]["state"], ags[0].get("shells")) == ("working", True)
            row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
            assert (row["agent"]["state"], row["next"]["owner"]) == ("working", "working")

            _launches(False)
            title = panes[0]["title"]
            panes[0]["title"] = "claude"  # no ✳, and a draft in its box: the screen alone says nothing of the command
            screens["%8"] = screens["%8"].replace("❯ ", "❯ fix the flaky test")
            ags = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]
            assert (ags[0]["state"], ags[0].get("shells")) == ("working", True)
            _launches(False)
            screens["%8"] = "\n".join(["⏺ Please run /login · API Error: 401", "✻ Cooked for 14s", rule, "❯ ", rule, "  ? for shortcuts"]) + "\n"
            assert ade_basement.screen_state(screens["%8"].splitlines())["state"] == "logged_out"
            ags = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]
            assert (ags[0]["state"], ags[0].get("shells")) == ("working", True)
            panes[0]["title"] = title

            kids_table[4242] = [(4300, "02:00:05", snap_cmd)]
            screens["%8"] = _screen("Compacted again after 2h.", "4:45 PM")
            ags = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]
            assert (ags[0]["state"], ags[0].get("shells")) == ("done", None)
            row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
            assert (row["agent"]["state"], row["next"]["owner"]) == ("done", "agent")
            _launches(True)

        # 3. When the pane's processes cannot be read, the screen clock remains the fallback.
        with mock.patch.object(ade_basement, "_kids", side_effect=OSError("ps failed")):
            assert ade_basement._live_shells("%8", "4242") is None
            ags = ade_basement.call("worktree", "ps")["worktrees"][0]["agents"]
            assert (ags[0]["state"], ags[0].get("shells"), ags[0].get("shellsChecked")) == ("working", True, None)
            row = next(r for r in greenlight.scan(save=False)["rows"] if r["name"] == "widgets-fix")
            assert (row["agent"]["state"], row["next"]["owner"]) == ("working", "working")
