"""Tests for scripts/session_reaper.py: safe reaping of superseded, long-idle, and orphaned agent sessions."""
from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import ade_basement
import cleanup
import greenlight
import osc
import session_reaper as sr


def _pane(
    session="mc-11111111",
    handle="%10",
    cwd="/w/feat",
    title="devbox",
    at=1000,
    cmd="agy",
    pid=100,
    attached=0,
    windows=1,
    panes=1,
    dead=0,
    created=1000,
):
    return {
        "handle": handle, "session": session, "cwd": cwd, "title": title,
        "at": at, "cmd": cmd, "pid": pid, "attached": attached,
        "windows": windows, "panes": panes, "dead": dead, "created": created,
    }


def _idle_procs(pane_pid=100, agent_pid=102, agent_comm="agy", extra=None):
    procs = {
        pane_pid: {"ppid": 1, "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
        pane_pid + 1: {"ppid": pane_pid, "state": "S", "comm": "zsh", "argv": ["zsh", "-lic", agent_comm]},
        agent_pid: {"ppid": pane_pid + 1, "state": "Sl+", "comm": agent_comm, "argv": [agent_comm]},
    }
    if extra:
        procs.update(extra)
    return procs


IDLE_AGY_SCREEN = "\n".join([
    "All checks passed and PR #12 is ready.",
    "─" * 60,
    ">",
    "─" * 60,
    "[Gemini 4 Neon ⚡high] ░░░░░░░░░░ 5% | 📁 feat",
])

IDLE_CLAUDE_SCREEN = "\n".join([
    "Done. Updated tests and pushed the fix.",
    "─" * 60,
    "❯ ",
    "─" * 60,
])


def test_opts_parsing_and_opt_in(gl_home):
    assert sr.opts({})["enabled"] is False
    assert sr.opts({"orchestrator": {"reap_sessions": False}})["enabled"] is False
    o_true = sr.opts({"orchestrator": {"reap_sessions": True}})
    assert o_true["enabled"] is True and o_true["superseded_minutes"] == 15.0 and o_true["idle_minutes"] == 240.0
    o_dict = sr.opts({"orchestrator": {"reap_sessions": {"superseded_minutes": 10, "idle_minutes": None, "orphan_minutes": 0}}})
    assert o_dict == {"enabled": True, "superseded_minutes": 10.0, "idle_minutes": None, "orphan_minutes": None}
    assert sr.opts({"orchestrator": {"reap_sessions": {"enabled": False, "idle_minutes": 60}}})["enabled"] is False


def test_background_task_detection_respects_idle_helpers_and_catches_real_jobs():
    # Idle agy with zombie child + loopback IPC socket on agy itself -> safe
    agy_procs = _idle_procs(100, 102, "agy", {103: {"ppid": 102, "state": "ZN", "comm": "zsh", "argv": []}})
    assert sr.has_background_tasks(100, "agy", procs=agy_procs, listeners={102}) == (False, "")

    # Idle claude with persistent Bash-tool shell (0 live children) + loopback socket on claude -> safe
    claude_procs = _idle_procs(200, 202, "claude", {203: {"ppid": 202, "state": "Ss", "comm": "bash", "argv": ["bash"]}})
    assert sr.has_background_tasks(200, "claude", procs=claude_procs, listeners={202}) == (False, "")

    # Claude persistent shell running a background command (`pytest`) -> BLOCKED
    claude_busy = _idle_procs(
        200, 202, "claude",
        {
            203: {"ppid": 202, "state": "Ss", "comm": "bash", "argv": ["bash"]},
            204: {"ppid": 203, "state": "S", "comm": "pytest", "argv": ["pytest", "-q"]},
        },
    )
    assert sr.has_background_tasks(200, "claude", procs=claude_busy)[0] is True

    # Idle codex with codex-code-mode helper (0 children) -> safe
    codex_procs = _idle_procs(300, 302, "codex", {303: {"ppid": 302, "state": "Sl", "comm": "codex-code-mode", "argv": ["codex-code-mode"]}})
    assert sr.has_background_tasks(300, "codex", procs=codex_procs) == (False, "")

    # Idle claude with MCP server child (0 children) -> safe
    mcp_procs = _idle_procs(200, 202, "claude", {203: {"ppid": 202, "state": "Sl", "comm": "node", "argv": ["node", "mcp-server.js"]}})
    assert sr.has_background_tasks(200, "claude", procs=mcp_procs) == (False, "")

    # Child process holding a listening TCP port (dev server) -> BLOCKED
    server_procs = _idle_procs(200, 202, "claude", {203: {"ppid": 202, "state": "Sl", "comm": "node", "argv": ["node", "mcp-server.js"]}})
    assert sr.has_background_tasks(200, "claude", procs=server_procs, listeners={203}) == (True, "listening network port")

    # Wrapper shell running a sibling background job beside the agent -> BLOCKED
    sibling = _idle_procs(100, 102, "agy", {109: {"ppid": 100, "state": "S", "comm": "sleep", "argv": ["sleep", "999"]}})
    assert sr.has_background_tasks(100, "agy", procs=sibling)[0] is True

    # Missing PID / unreadable process table -> fail closed
    assert sr.has_background_tasks(999, "agy", procs=agy_procs)[0] is True
    assert sr.has_background_tasks(0, "agy", procs=agy_procs)[0] is True


def test_screen_safety_blocks_working_background_tasks_drafts_and_questions(monkeypatch):
    screens = {"%1": IDLE_AGY_SCREEN}
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: screens[a[4]])
    assert sr.screen_safe_to_close("%1", "devbox", "agy", "agy") == (True, "")

    screens["%1"] = IDLE_CLAUDE_SCREEN
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude", "claude") == (True, "")

    # Working spinner / Claude braille title
    assert sr.screen_safe_to_close("%1", "⠋ Working", "claude", "claude")[0] is False
    screens["%1"] = "✶ Thinking… (4s · esc to interrupt)\n❯ \n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude", "claude")[0] is False

    # Background task footer on screen
    screens["%1"] = "Finished initial pass.\n1 background task running\n❯ \n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude", "claude")[0] is False

    # Permission prompt & unsent user draft
    screens["%1"] = "Do you want to proceed?\n❯ 1. Yes\n  2. No\n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude", "claude")[0] is False
    screens["%1"] = "Done.\n─" * 1 + "\n❯ wait also check tests\n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude", "claude")[0] is False

    # Trailing question with ? and confirmation prompt without ? above agy status bar
    screens["%1"] = "\n".join([
        "Should I reset the branch before rebasing?",
        "─" * 40, ">", "─" * 40, "[Gemini 4 Neon] 3% | 📁 ws",
    ])
    assert sr.screen_safe_to_close("%1", "devbox", "agy", "agy") == (False, "waiting on question")
    screens["%1"] = "\n".join([
        "Please confirm how you want to proceed before I reset the worktree.",
        "─" * 40, ">", "─" * 40, "[Gemini 4 Neon] 3% | 📁 ws",
    ])
    assert sr.screen_safe_to_close("%1", "devbox", "agy", "agy") == (False, "waiting on question")
    screens["%1"] = "\n".join([
        "Let me know whether you want to keep those uncommitted changes.",
        "─" * 40, ">", "─" * 40, "[Gemini 4 Neon] 3% | 📁 ws",
    ])
    assert sr.screen_safe_to_close("%1", "devbox", "agy", "agy") == (False, "waiting on question")

    # Screen capture failure -> fail closed
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: (_ for _ in ()).throw(RuntimeError("gone")))
    assert sr.screen_safe_to_close("%1", "devbox", "agy", "agy") == (False, "screen unreadable")


def _write_log(log_dir: Path, session: str, visible_ts: int, keepalive_ts: int | None = None):
    log_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": visible_ts - 1000, "meta": {"session": session, "gen": 0}},
        {"ts": visible_ts, "d": "Finished task.\r\n"},
    ]
    if keepalive_ts is not None:
        rows.append({"ts": keepalive_ts, "d": "\x1b[?2004h\x1b[>4;2m"})
    (log_dir / f"{session}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_scan_classifies_superseded_idle_orphan_and_protects_user_and_active_sessions(gl_home, tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    ws_idle = tmp_path / "ws-idle"
    ws_idle.mkdir()
    ws_guard = tmp_path / "ws-guard"
    ws_guard.mkdir()
    ws_me = tmp_path / "ws-me"
    ws_me.mkdir()
    log_dir = gl_home / "pane-logs"
    now_ms = 1_800_000_000_000.0
    now_s = int(now_ms / 1000)

    panes = [
        # Superseded older agy session (idle 30m, emitting keepalives 1s ago) while newer session is active
        _pane("mc-11111111", "%1", str(ws), at=now_s - 1, pid=100, created=now_s - 3600),
        _pane("mc-22222222", "%2", str(ws), at=now_s - 1, pid=200, created=now_s - 300),
        # Sole long-idle agy session on open workspace (idle 5h, emitting keepalives 1s ago)
        _pane("mc-33333333", "%3", str(ws_idle), at=now_s - 1, pid=300, created=now_s - 20_000),
        # Orphaned session from Worktrunk-trashed worktree
        _pane("mc-44444444", "%4", "/repo/.git/wt/trash/repo.old-123 (deleted)", at=now_s - 1, pid=400, created=now_s - 7200),
        # User-opened Basement tab (non-8hex), attached session, multi-pane session, and owner=me workspace
        _pane("mc-mx36o3s0wtsoc5", "%5", str(ws_guard), at=now_s - 20_000, pid=500, created=now_s - 20_000),
        _pane("mc-55555555", "%6", str(ws_guard), at=now_s - 20_000, pid=600, attached=1, created=now_s - 20_000),
        _pane("mc-66666666", "%7", str(ws_guard), at=now_s - 20_000, pid=700, panes=2, created=now_s - 20_000),
        _pane("mc-77777777", "%8", str(ws_me), at=now_s - 20_000, pid=800, created=now_s - 20_000),
    ]
    _write_log(log_dir, "mc-11111111", int(now_ms - 30 * 60_000), keepalive_ts=int(now_ms - 1000))
    _write_log(log_dir, "mc-22222222", int(now_ms - 5_000))
    _write_log(log_dir, "mc-33333333", int(now_ms - 300 * 60_000), keepalive_ts=int(now_ms - 1000))
    _write_log(log_dir, "mc-44444444", int(now_ms - 60 * 60_000), keepalive_ts=int(now_ms - 1000))
    _write_log(log_dir, "mc-77777777", int(now_ms - 300 * 60_000))

    # Even while mc-22222222 actively writes transcripts in `ws`, superseded mc-11111111 is still reaped via its own pane log
    turns = {str(ws): now_ms - 2_000, str(ws_idle): now_ms - 300 * 60_000, str(ws_me): now_ms - 300 * 60_000}
    (gl_home / "last.json").write_text(json.dumps({
        "rows": [{"id": str(ws_me), "path": str(ws_me), "card": "ws-me", "next": {"owner": "me"}, "agent": {"terminal": "%8"}}],
    }))

    procs = {}
    for base_pid in (100, 200, 300, 400, 500, 600, 700, 800):
        procs.update(_idle_procs(base_pid, base_pid + 2, "agy"))
    screens = {f"%{i}": IDLE_AGY_SCREEN for i in range(1, 9)}
    screens["%2"] = "✶ Working (5s · esc to interrupt)\n>"

    monkeypatch.setattr(sr, "list_panes", lambda: panes)
    monkeypatch.setattr(sr, "_workspace_paths", lambda _ps: [str(ws), str(ws_idle), str(ws_guard), str(ws_me)])
    monkeypatch.setattr(sr, "read_procs", lambda: procs)
    monkeypatch.setattr(sr, "listening_pids", set)
    monkeypatch.setattr(sr, "_last_turn_ms", lambda p: turns.get(p))
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: screens[a[4]])

    rows = {r["session"]: r for r in sr.scan(now_ms=now_ms, log_dir=log_dir)}
    assert rows["mc-11111111"]["verdict"] == "candidate" and rows["mc-11111111"]["category"] == "superseded"
    assert rows["mc-22222222"]["verdict"] == "keep"
    assert rows["mc-33333333"]["verdict"] == "candidate" and rows["mc-33333333"]["category"] == "idle"
    assert rows["mc-44444444"]["verdict"] == "candidate" and rows["mc-44444444"]["category"] == "orphan"
    assert rows["mc-mx36o3s0wtsoc5"]["verdict"] == "keep" and "Greenlight-launched" in rows["mc-mx36o3s0wtsoc5"]["reason"]
    assert rows["mc-55555555"]["verdict"] == "keep" and "attached" in rows["mc-55555555"]["reason"]
    assert rows["mc-66666666"]["verdict"] == "keep" and "multi-" in rows["mc-66666666"]["reason"]
    assert rows["mc-77777777"]["verdict"] == "keep" and "waiting on user" in rows["mc-77777777"]["reason"]


def test_apply_closes_candidates_enforces_toctou_and_cleanup_opt_in(gl_home, tmp_path, monkeypatch, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    log_dir = gl_home / "pane-logs"
    now_ms = 1_800_000_000_000.0
    now_s = int(now_ms / 1000)

    p_ok = _pane("mc-aaaaaaaa", "%10", str(ws), at=now_s - 1, pid=100, created=now_s - 20_000)
    p_race = _pane("mc-bbbbbbbb", "%11", "/repo/.git/wt/trash/old-1 (deleted)", at=now_s - 1, pid=200, created=now_s - 7200)
    _write_log(log_dir, "mc-aaaaaaaa", int(now_ms - 300 * 60_000))
    _write_log(log_dir, "mc-bbbbbbbb", int(now_ms - 60 * 60_000))
    osc.save_session_state("mc-aaaaaaaa", {"status": {"state": "done", "app": "agy"}}, home=gl_home)

    live_state = {"panes": [p_ok, p_race]}
    procs = {**_idle_procs(100, 102, "agy"), **_idle_procs(200, 202, "agy")}
    killed: list[tuple[str, ...]] = []

    def fake_tmux(*args):
        if args[0] == "capture-pane":
            return IDLE_AGY_SCREEN
        if args[0] == "kill-session":
            killed.append(args)
            return ""
        return ""

    list_calls = {"n": 0}

    def fake_list():
        list_calls["n"] += 1
        # Simulate mc-bbbbbbbb becoming attached between scan() and apply()'s TOCTOU recheck
        if list_calls["n"] >= 3:
            return [p_ok, {**p_race, "attached": 1}]
        return live_state["panes"]

    monkeypatch.setattr(sr, "list_panes", fake_list)
    monkeypatch.setattr(sr, "_workspace_paths", lambda _ps: [str(ws)])
    monkeypatch.setattr(sr, "read_procs", lambda: procs)
    monkeypatch.setattr(sr, "listening_pids", set)
    monkeypatch.setattr(sr, "_last_turn_ms", lambda _p: now_ms - 300 * 60_000)
    monkeypatch.setattr(ade_basement, "tmux", fake_tmux)

    res = {r["session"]: r for r in sr.apply(now_ms=now_ms, log_dir=log_dir)}
    assert res["mc-aaaaaaaa"]["closed"] is True
    assert res["mc-bbbbbbbb"]["closed"] is False and "attached" in res["mc-bbbbbbbb"]["error"]
    assert killed == [("kill-session", "-t", "=mc-aaaaaaaa")]
    assert osc.load_session_state("mc-aaaaaaaa", home=gl_home) is None
    assert (log_dir / "mc-aaaaaaaa.jsonl").is_file()  # pane log preserved
    log_file = gl_home / "log.jsonl"
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
    assert any(json.loads(line).get("reap_session") == "mc-aaaaaaaa" for line in log_file.read_text().splitlines())

    # Opt-in guard: apply_if_enabled is a no-op when disabled, runs when enabled
    ran = []
    monkeypatch.setattr(sr, "apply", lambda cfg=None: ran.append(cfg) or [])
    assert sr.apply_if_enabled({}) == [] and ran == []
    monkeypatch.setitem(greenlight.CONFIG, "orchestrator", {"reap_sessions": True})
    assert sr.apply_if_enabled() == [] and len(ran) == 1

    # cleanup._reap_open_sessions invokes session_reaper.apply_if_enabled safely
    called = []
    monkeypatch.setattr(sr, "apply_if_enabled", lambda: called.append(1) or [{"session": "mc-aaaaaaaa", "verdict": "candidate", "closed": True, "harness": "agy", "reason": "idle 300m"}])
    reaped = cleanup._reap_open_sessions()
    assert called == [1] and len(reaped) == 1
    cleanup._print_reaped(reaped)
    assert "CLOSED SESSIONS (1)" in capsys.readouterr().out

    # CLI scan --json
    monkeypatch.setattr(sr, "scan", lambda _cfg: [{"session": "mc-aaaaaaaa", "verdict": "keep", "reason": "ok"}])
    monkeypatch.setattr(sys, "argv", ["session_reaper.py", "scan", "--json"])
    sr.main()
    assert json.loads(capsys.readouterr().out)[0]["session"] == "mc-aaaaaaaa"
