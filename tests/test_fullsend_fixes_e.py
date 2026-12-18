"""Focused unit tests for Cluster E fullsend overnight fixes (ade_basement + ws_state)."""

import os
import shutil
import subprocess
import threading
import time
from unittest import mock

import pytest

import ade_basement
import ws_state


# ---------------------------------------------------------------------------
# Fix 1: _LAUNCH_GRACE_SECS = 60 & serialized _live_working_agent check in launch()
# ---------------------------------------------------------------------------


def test_launch_grace_covers_agy_cold_start(tmp_path):
    """A freshly launched agy pane is treated as working for 60s even before its spinner renders."""
    assert ade_basement._LAUNCH_GRACE_SECS == 60
    wt = tmp_path / "wt"
    wt.mkdir()
    now = 1_700_000_100.0

    def pane_at(age_s):
        return {
            "handle": "%42",
            "session": "mc-1234abcd",
            "cwd": str(wt),
            "title": "devbox",
            "at": str(int(now)),
            "cmd": "agy",
            "created": str(int(now - age_s)),
            "pid": "999",
        }

    for age in (21, 30, 59):
        with (
            mock.patch.object(ade_basement.time, "time", return_value=now),
            mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
            mock.patch.object(ade_basement, "panes", return_value=[pane_at(age)]),
            mock.patch.object(ade_basement, "_session_launched", return_value=True),
            mock.patch.object(ade_basement, "screen", return_value=[]),
        ):
            assert ade_basement._live_working_agent(str(wt)) == ("agy", "%42")

    with (
        mock.patch.object(ade_basement.time, "time", return_value=now),
        mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
        mock.patch.object(ade_basement, "panes", return_value=[pane_at(61)]),
        mock.patch.object(ade_basement, "_session_launched", return_value=True),
        mock.patch.object(ade_basement, "screen", return_value=[]),
    ):
        assert ade_basement._live_working_agent(str(wt)) is None

    # Freshly spawned mc-* agent pane still inside login shell (cmd="zsh", GREENLIGHT_LAUNCH set)
    shell_pane = pane_at(2) | {"cmd": "zsh", "title": ""}
    with (
        mock.patch.object(ade_basement.time, "time", return_value=now),
        mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
        mock.patch.object(ade_basement, "panes", return_value=[shell_pane]),
        mock.patch.object(ade_basement, "_session_launched", return_value=True),
    ):
        assert ade_basement._live_working_agent(str(wt)) == ("agent", "%42")

    # Non-agent pane.py mc-* pane or exited agent (even with stale agent/braille title glyph) must NOT block launches.
    for stale_title in ("", "✳ Claude Code", "⠋ Working"):
        with (
            mock.patch.object(ade_basement.time, "time", return_value=now),
            mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
            mock.patch.object(ade_basement, "panes", return_value=[shell_pane | {"title": stale_title}]),
            mock.patch.object(ade_basement, "_session_launched", return_value=False),
        ):
            assert ade_basement._live_working_agent(str(wt)) is None

    # Real screen_state path: rate_limited, logged_out, and finished-idle prompts inside grace must NOT block handoffs.
    for real_lines in (
        ["You've hit your limit · resets 5pm"],
        ["Please run /login"],
        ["All tests passed.", "❯ "],
    ):
        with (
            mock.patch.object(ade_basement.time, "time", return_value=now),
            mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
            mock.patch.object(ade_basement, "panes", return_value=[pane_at(10) | {"cmd": "claude", "title": "✳ Claude"}]),
            mock.patch.object(ade_basement, "_session_launched", return_value=True),
            mock.patch.object(ade_basement, "screen", return_value=real_lines),
        ):
            assert ade_basement._live_working_agent(str(wt)) is None, real_lines

    # A waiting menu picker detected by _state() inside grace must NOT block as working.
    with (
        mock.patch.object(ade_basement.time, "time", return_value=now),
        mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
        mock.patch.object(ade_basement, "panes", return_value=[pane_at(10) | {"cmd": "claude", "title": "✳ Claude"}]),
        mock.patch.object(ade_basement, "_session_launched", return_value=True),
        mock.patch.object(ade_basement, "screen", return_value=["Choose:", "❯ 1. Yes", "  2. No"]),
    ):
        assert ade_basement._live_working_agent(str(wt)) is None


def test_launch_refuses_when_live_working_agent_present(tmp_path, monkeypatch):
    """ade_basement.launch() checks _live_working_agent() under the lock and refuses without spawning."""
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(ade_basement, "HOME", tmp_path / "gl")
    monkeypatch.setattr(ade_basement, "outside", lambda path: None)
    monkeypatch.setattr(ade_basement, "_live_working_agent", lambda path: ("agy", "%42"))
    spawned = []
    monkeypatch.setattr(ade_basement, "_spawn", lambda *a, **kw: spawned.append(a))

    with pytest.raises(RuntimeError, match=r"agy is already working in .* \(%42\): no second agent beside it"):
        ade_basement.launch(str(wt), "agy", "second prompt")
    assert spawned == []


def test_launch_serializes_concurrent_callers_per_worktree(tmp_path, monkeypatch):
    """Two concurrent launch() calls for the same worktree serialize so the second sees the first's pane."""
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(ade_basement, "HOME", tmp_path / "gl")
    monkeypatch.setattr(ade_basement, "RUN_STARTS", tmp_path / "gl" / "run-starts.json")
    monkeypatch.setattr(ade_basement, "outside", lambda path: None)
    monkeypatch.setattr(ade_basement, "_wait_trust_prompt", lambda *a, **kw: None)
    monkeypatch.setattr(ade_basement.last_agent, "note", lambda *a, **kw: None)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "%7\n")

    active_pane = {"pane": None}
    in_spawn = threading.Event()
    release_spawn = threading.Event()
    spawn_count = 0

    def fake_live(_path):
        return active_pane["pane"]

    def fake_spawn(s, path, agent, argv, **kw):
        nonlocal spawn_count
        spawn_count += 1
        in_spawn.set()
        release_spawn.wait(timeout=5)
        active_pane["pane"] = (agent, "%7")

    monkeypatch.setattr(ade_basement, "_live_working_agent", fake_live)
    monkeypatch.setattr(ade_basement, "_spawn", fake_spawn)

    results: list[object] = []
    errors: list[Exception] = []

    def worker(prompt):
        try:
            results.append(ade_basement.launch(str(wt), "agy", prompt))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("first",))
    t2 = threading.Thread(target=worker, args=("second",))
    t1.start()
    assert in_spawn.wait(timeout=5)
    t2.start()
    time.sleep(0.05)  # let t2 block on _launch_lock(wt)
    release_spawn.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert spawn_count == 1
    assert len(results) == 1
    assert len(errors) == 1 and "already working" in str(errors[0])
    # Uses a single shared launch.lock file (no per-worktree lock leak).
    assert [p.name for p in (tmp_path / "gl" / "locks").glob("*.lock")] == ["launch.lock"]


# ---------------------------------------------------------------------------
# Fix 2: Strip GREENLIGHT_RUN from spawned tmux / agent environments
# ---------------------------------------------------------------------------


def test_tmux_strips_greenlight_run_from_child_env(monkeypatch):
    """ade_basement.tmux() passes a child env without GREENLIGHT_RUN while preserving other vars."""
    monkeypatch.setenv("GREENLIGHT_RUN", "deadbeef")
    monkeypatch.setenv("GREENLIGHT_TEST_KEEP", "yes")
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ade_basement.subprocess, "run", fake_run)
    ade_basement.tmux("list-panes", "-a")
    assert seen["env"] is not None
    assert "GREENLIGHT_RUN" not in seen["env"]
    assert seen["env"].get("GREENLIGHT_TEST_KEEP") == "yes"


def test_spawn_unsets_greenlight_run_in_shell_and_session(tmp_path, monkeypatch):
    """_spawn() strips GREENLIGHT_RUN via env -u and tmux set-environment -u for both new and respawn."""
    wt = tmp_path / "wt"
    wt.mkdir()
    calls = []
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: calls.append(a) or "")
    monkeypatch.setattr(ade_basement, "tmux_bin", lambda: "/opt/homebrew/bin/tmux")
    monkeypatch.setattr(ade_basement, "session_subscription", lambda *a, **kw: None)

    ade_basement._spawn("mc-aaaabbbb", str(wt), "agy", ["agy", "go"])
    new_cmd = calls[-1]
    assert any("env -u GREENLIGHT_RUN $SHELL -lic " in str(a) for a in new_cmd)
    assert any("/opt/homebrew/bin/tmux -L " in str(a) and "-u GREENLIGHT_LAUNCH" in str(a) for a in new_cmd)
    assert "GREENLIGHT_LAUNCH=1" in new_cmd
    assert ("set-environment", "-u", "-t", "=mc-aaaabbbb", "GREENLIGHT_RUN") in {
        tuple(new_cmd[i:i + 5]) for i in range(len(new_cmd))
    }

    ade_basement._spawn("mc-aaaabbbb", str(wt), "agy", ["agy", "go"], respawn=True)
    respawn_cmd = calls[-1]
    assert any("env -u GREENLIGHT_RUN $SHELL -lic " in str(a) for a in respawn_cmd)
    assert ("set-environment", "-t", "=mc-aaaabbbb", "GREENLIGHT_LAUNCH", "1") in {
        tuple(respawn_cmd[i:i + 5]) for i in range(len(respawn_cmd))
    }
    assert ("set-environment", "-u", "-t", "=mc-aaaabbbb", "GREENLIGHT_RUN") in {
        tuple(respawn_cmd[i:i + 5]) for i in range(len(respawn_cmd))
    }


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_real_tmux_spawn_does_not_inherit_greenlight_run(tmp_path, monkeypatch):
    """A real tmux session spawned while GREENLIGHT_RUN is set never leaks it into the agent process."""
    sock = f"gl-runstrip-{os.getpid()}"
    wt = tmp_path.resolve() / "wt"
    wt.mkdir()
    out_file = wt / "env.txt"
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setattr(ade_basement, "HOME", tmp_path / "gl")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("GREENLIGHT_RUN", "parent123")
    try:
        ade_basement._spawn(
            "mc-11223344",
            str(wt),
            "agy",
            ["sh", "-c", f'printf "[%s]" "${{GREENLIGHT_RUN-UNSET}}" > {out_file}; exec sleep 30'],
        )
        deadline = time.time() + 10
        while time.time() < deadline and not out_file.exists():
            time.sleep(0.05)
        assert out_file.exists()
        assert out_file.read_text() == "[UNSET]"
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=5)


# ---------------------------------------------------------------------------
# Fix 3: ws_state.record_flow() preserves active working intervals across state_since resets
# ---------------------------------------------------------------------------


def test_record_flow_does_not_rewrite_active_working_as_other_on_brief_pause(tmp_path, monkeypatch):
    """When an actively working agent's state_since resets after a brief tmux pause, prior work stays 'working'."""
    monkeypatch.setattr(ws_state, "STATE", tmp_path)
    card = ws_state.blank("agy-card")
    row = {
        "name": "agy-card",
        "_fs_generation": "gen-1",
        "mr": {"iid": 10, "sha": "abc123"},
        "agent": {"state": "working", "state_since": 1000 * 1000},
    }
    assert ws_state.record_flow(card, row, "working", 1000)

    # 30 minutes later, tmux activity briefly paused and resumed at t=2780, resetting state_since.
    row["agent"] = {"state": "working", "state_since": 2780 * 1000}
    assert ws_state.record_flow(card, row, "working", 2800)

    flow = card["flow"]
    assert flow["seconds"] == {"working": 1800}
    assert "other" not in flow["seconds"]
    assert flow["windows"] == [[1000, "working"]]


def test_record_flow_pending_launch_still_splits_pre_start_gap_then_protects_active_work(tmp_path, monkeypatch):
    """A _flow_launch before the agent starts still credits pre-start gap to 'other', but later resets stay 'working'."""
    monkeypatch.setattr(ws_state, "STATE", tmp_path)
    card = ws_state.blank("verify-card")
    base = {"name": "verify-card", "_fs_generation": "gen-2", "mr": {"iid": 11, "sha": "def456"}}

    # Launch recorded at t=100 while agent is still 'done' -> launch_pending.
    ws_state.record_flow(card, {**base, "_flow_launch": "verify", "agent": {"state": "done"}}, "working", 100)
    # Agent actually starts working at t=190, observed at t=200 -> [100, 190] is 'other', [190, 200] is 'working'.
    ws_state.record_flow(card, {**base, "agent": {"state": "working", "state_since": 190 * 1000}}, "working", 200)
    assert card["flow"]["seconds"] == {"other": 90, "working": 10}
    assert card["flow"]["windows"] == [[100, "other"], [190, "working"]]

    # 25 minutes into active work, brief pause resets state_since to t=1690, observed at t=1700.
    ws_state.record_flow(card, {**base, "agent": {"state": "working", "state_since": 1690 * 1000}}, "working", 1700)
    assert card["flow"]["seconds"] == {"other": 90, "working": 1510}
    assert card["flow"]["windows"] == [[100, "other"], [190, "working"]]
