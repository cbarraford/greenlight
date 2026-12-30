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


def test_opts_parsing_and_opt_out(gl_home):
    assert sr.opts({})["enabled"] is True  # on by default since 2026-12-07 (the tmux server ran out of fds); false turns it off
    assert sr.opts({"orchestrator": {"reap_sessions": "yes"}})["enabled"] is False  # unknown: off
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
    assert sr.has_background_tasks(200, "claude", procs=claude_busy, listeners=set())[0] is True

    # Idle codex with codex-code-mode helper (0 children) -> safe
    codex_procs = _idle_procs(300, 302, "codex", {303: {"ppid": 302, "state": "Sl", "comm": "codex-code-mode", "argv": ["codex-code-mode"]}})
    assert sr.has_background_tasks(300, "codex", procs=codex_procs, listeners=set()) == (False, "")
    # Linux npm install: node wrapper -> native codex -> codex-code-mode (#612) -> safe; real work under it still blocks
    native = "/usr/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex"
    npm_procs = _idle_procs(300, 302, "codex", {
        302: {"ppid": 301, "state": "Sl+", "comm": "MainThread", "argv": ["node", "/usr/bin/codex", "--dangerously-bypass-approvals-and-sandbox"]},
        303: {"ppid": 302, "state": "Sl+", "comm": "codex", "argv": [native, "--dangerously-bypass-approvals-and-sandbox"]},
        304: {"ppid": 303, "state": "Sl", "comm": "codex-code-mode", "argv": [native + "-code-mode", "codex-code-mode-host"]},
    })
    assert sr.has_background_tasks(300, "codex", procs=npm_procs, listeners=set()) == (False, "")
    assert sr.has_background_tasks(300, None, procs=npm_procs, listeners=set()) == (False, "")
    # the hop stops at the native binary: a helper in the package that listens or runs work still blocks
    assert sr.has_background_tasks(300, "codex", procs=npm_procs, listeners={304}) == (True, "listening network port")
    busy = {**npm_procs, 305: {"ppid": 304, "state": "S", "comm": "bash", "argv": ["bash"]}}
    assert sr.has_background_tasks(300, "codex", procs=busy, listeners=set())[0] is True
    npm_procs[305] = {"ppid": 303, "state": "S", "comm": "pytest", "argv": ["pytest", "-q"]}
    assert sr.has_background_tasks(300, "codex", procs=npm_procs, listeners=set()) == (True, "background process running (pytest)")
    # a nested agent the agent runs itself is work, not the agent (no hop without the node wrapper and the package path)
    for kind, agent, nested in (("claude", "claude", ["claude", "-p", "review"]), (None, "claude", ["codex", "exec", "x"]),
                                ("codex", "codex", ["codex", "exec", "x"])):
        nest = _idle_procs(300, 302, agent, {303: {"ppid": 302, "state": "S", "comm": nested[0], "argv": nested}})
        assert sr.has_background_tasks(300, kind, procs=nest, listeners=set()) == (True, f"background process running ({nested[0]})")
    # a self-parented entry (a /proc snapshot racing pid reuse) can't loop
    loop = {300: {"ppid": 1, "state": "Ss", "comm": "zsh", "argv": ["-zsh"], "sid": 300},
            302: {"ppid": 302, "state": "Sl+", "comm": "node", "argv": ["node", "/usr/bin/codex"], "sid": 300}}
    assert sr.has_background_tasks(302, "codex", procs=loop, listeners=set()) == (False, "")

    # Idle claude with MCP server child (0 children) -> safe
    mcp_procs = _idle_procs(200, 202, "claude", {203: {"ppid": 202, "state": "Sl", "comm": "node", "argv": ["node", "mcp-server.js"]}})
    assert sr.has_background_tasks(200, "claude", procs=mcp_procs, listeners=set()) == (False, "")

    # Child process holding a listening TCP port (dev server) -> BLOCKED
    server_procs = _idle_procs(200, 202, "claude", {203: {"ppid": 202, "state": "Sl", "comm": "node", "argv": ["node", "mcp-server.js"]}})
    assert sr.has_background_tasks(200, "claude", procs=server_procs, listeners={203}) == (True, "listening network port")

    # Wrapper shell running a sibling background job beside the agent -> BLOCKED
    sibling = _idle_procs(100, 102, "agy", {109: {"ppid": 100, "state": "S", "comm": "sleep", "argv": ["sleep", "999"]}})
    assert sr.has_background_tasks(100, "agy", procs=sibling, listeners=set())[0] is True

    # Missing PID / unreadable process table / unavailable listeners -> fail closed
    assert sr.has_background_tasks(999, "agy", procs=agy_procs, listeners=set())[0] is True
    assert sr.has_background_tasks(0, "agy", procs=agy_procs, listeners=set())[0] is True
    assert sr.has_background_tasks(100, "agy", procs=agy_procs, listeners=None) == (True, "listening ports unavailable")


def test_screen_safety_blocks_working_background_tasks_drafts_and_questions(monkeypatch):
    screens = {"%1": IDLE_AGY_SCREEN}
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: screens[a[4]])
    assert sr.screen_safe_to_close("%1", "devbox", "agy") == (True, "")

    screens["%1"] = IDLE_CLAUDE_SCREEN
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude") == (True, "")

    # Working spinner / Claude braille title
    assert sr.screen_safe_to_close("%1", "⠋ Working", "claude")[0] is False
    screens["%1"] = "✶ Thinking… (4s · esc to interrupt)\n❯ \n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude")[0] is False

    # Background task footer on screen
    screens["%1"] = "Finished initial pass.\n1 background task running\n❯ \n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude")[0] is False

    # Permission prompt & unsent user draft
    screens["%1"] = "Do you want to proceed?\n❯ 1. Yes\n  2. No\n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude")[0] is False
    screens["%1"] = "Done.\n─" * 1 + "\n❯ wait also check tests\n"
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude")[0] is False

    # Direct question above agy status bar is now caught immediately by ade_common.screen_state -> waiting_for_user
    screens["%1"] = "\n".join([
        "Should I reset the branch before rebasing?",
        "─" * 40, ">", "─" * 40, "[Gemini 4 Neon] 3% | 📁 ws",
    ])
    assert sr.screen_safe_to_close("%1", "devbox", "agy") == (False, "agent state not done")
    # Non-interrogative trailing question with ? and confirmation prompts without ? above agy status bar
    screens["%1"] = "\n".join([
        "Ready to reset the branch before rebasing?",
        "─" * 40, ">", "─" * 40, "[Gemini 4 Neon] 3% | 📁 ws",
    ])
    assert sr.screen_safe_to_close("%1", "devbox", "agy") == (False, "waiting on question")
    screens["%1"] = "\n".join([
        "Please confirm how you want to proceed before I reset the worktree.",
        "─" * 40, ">", "─" * 40, "[Gemini 4 Neon] 3% | 📁 ws",
    ])
    assert sr.screen_safe_to_close("%1", "devbox", "agy") == (False, "waiting on question")
    screens["%1"] = "\n".join([
        "Let me know whether you want to keep those uncommitted changes.",
        "─" * 40, ">", "─" * 40, "[Gemini 4 Neon] 3% | 📁 ws",
    ])
    assert sr.screen_safe_to_close("%1", "devbox", "agy") == (False, "waiting on question")

    # Screen capture failure -> fail closed
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: (_ for _ in ()).throw(RuntimeError("gone")))
    assert sr.screen_safe_to_close("%1", "devbox", "agy") == (False, "screen unreadable")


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
        if args[0] == "display-message":
            sess = args[3].lstrip("=").rstrip(":")
            p = next(x for x in live_state["panes"] if x["session"] == sess)
            return f"{p['handle']}\t{p['pid']}\t{p['attached']}\t{p['windows']}\t{p['panes']}\t{p['dead']}\n"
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

    # Opt-out guard: apply_if_enabled is a no-op when turned off, runs when on (the default)
    ran = []
    monkeypatch.setattr(sr, "apply", lambda cfg=None: ran.append(cfg) or [])
    assert sr.apply_if_enabled({"orchestrator": {"reap_sessions": False}}) == [] and ran == []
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


def test_superseded_never_marks_all_sessions_and_respects_resumed_primary(gl_home, tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    now_s = 1_800_000_000
    old_p = _pane("mc-11111111", "%1", str(ws), pid=100, created=now_s - 3600)
    new_p = _pane("mc-22222222", "%2", str(ws), pid=200, created=now_s - 300)

    # Stale last_recs pointing to old_p (used BEFORE new_p was created): new_p is primary, old_p is superseded
    stale_recs = {str(ws): {"session": "mc-11111111", "harness": "agy", "used": (now_s - 3500) * 1000}}
    assert sr._is_superseded(old_p, str(ws), [old_p, new_p], stale_recs) is True
    assert sr._is_superseded(new_p, str(ws), [old_p, new_p], stale_recs) is False

    # Resumed old_p (used AFTER new_p was created): old_p is primary, new_p is superseded — never both
    resumed_recs = {str(ws): {"session": "mc-11111111", "harness": "agy", "used": (now_s - 60) * 1000}}
    assert sr._is_superseded(old_p, str(ws), [old_p, new_p], resumed_recs) is False
    assert sr._is_superseded(new_p, str(ws), [old_p, new_p], resumed_recs) is True

    # Single pane is never superseded
    assert sr._is_superseded(old_p, str(ws), [old_p], {}) is False


def test_edge_cases_wrapped_cmd_osc_inbox_pings_idle_ages_and_toctou(gl_home, tmp_path, monkeypatch, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    log_dir = gl_home / "pane-logs"
    now_ms = 1_800_000_000_000.0
    now_s = int(now_ms / 1000)

    # Wrapped harness (cmd="node" / version string "2.1.104", plain title) still passes screen_safe_to_close via `kind`
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: IDLE_CLAUDE_SCREEN)
    assert sr.screen_safe_to_close("%1", "devbox", "claude") == (True, "")
    assert sr.screen_safe_to_close("%1", "devbox", None, allow_shell=True) == (True, "")
    assert sr.screen_safe_to_close("%1", "devbox", None, allow_shell=False) == (False, "not an agent pane")
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "just some text without a prompt\n")
    assert sr.screen_safe_to_close("%1", "devbox", "agy")[0] is False
    assert sr._prompt_index([], "agy") == -1
    assert sr._looks_like_question([">"], 0) is False

    # Version binary comm (`2.1.104`) and `mcp serve` helper in process tree
    ver_procs = _idle_procs(100, 102, "2.1.104", {103: {"ppid": 102, "state": "Sl", "comm": "claude", "argv": ["claude", "mcp", "serve"]}})
    assert sr.has_background_tasks(100, "claude", procs=ver_procs, listeners=set()) == (False, "")
    # Wrapper shell running non-agent program directly -> blocked
    bad_wrap = {100: {"ppid": 1, "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
                101: {"ppid": 100, "state": "S", "comm": "vim", "argv": ["vim", "a.py"]}}
    assert sr.has_background_tasks(100, "claude", procs=bad_wrap, listeners=set())[0] is True
    # Bare shell with no children: safe for kind=None (orphan shell), blocked when expecting agent
    bare = {100: {"ppid": 1, "state": "Ss", "comm": "zsh", "argv": ["zsh"]}}
    assert sr.has_background_tasks(100, None, procs=bare, listeners=set()) == (False, "")
    assert sr.has_background_tasks(100, "agy", procs=bare, listeners=set())[0] is True
    monkeypatch.setattr(sr, "read_procs", lambda: (_ for _ in ()).throw(OSError("no proc")))
    assert sr.has_background_tasks(100, "agy", listeners=set()) == (True, "process table unavailable")

    # Wrapped shell cmd="zsh" with known kind still respects OSC working status
    p_wrap = _pane("mc-11111111", "%1", str(ws), cmd="zsh", pid=100, created=now_s - 20_000)
    osc_work = {"mc-11111111": {"status": {"state": "working", "app": "agy"}}}
    ev = sr.evaluate_pane(
        p_wrap, owner=str(ws), kind="agy", superseded=False, cfg=sr.opts({"orchestrator": {"reap_sessions": True}}),
        osc_states=osc_work, procs=_idle_procs(100, 102, "agy"), listeners=set(),
        last_rows={}, open_pings={}, now_ms=now_ms, log_dir=log_dir,
    )
    assert ev["verdict"] == "keep" and "OSC status is working" in ev["reason"]

    # Workspace inbox ping blocks sole idle session and superseded session referencing pane, not unrelated superseded
    last_rows = {str(ws): {"id": str(ws), "path": str(ws), "card": "ws-card", "next": {"owner": "agent"}, "agent": {"terminal": "%2"}}}
    assert sr._workspace_blocks(str(ws), p_wrap, last_rows, {"@stuck:ws-card:1": {}}, superseded=False) == "open inbox question"
    assert sr._workspace_blocks(str(ws), p_wrap, last_rows, {"@stuck:ws-card:1": {}}, superseded=True) is None
    assert sr._workspace_blocks(None, p_wrap, last_rows, {"@stuck:ws-card:1": {}}, superseded=False) is None

    # Idle age branches: orphan without timestamps, idle without transcript/log, non-transcript idle, superseded fallbacks
    assert sr.deleted_cwd("") is False
    assert sr._idle_age_minutes(_pane("mc-00000001", at=0, created=0), None, None, "orphan", now_ms, log_dir=log_dir)[0] is None
    monkeypatch.setattr(sr, "_last_turn_ms", lambda _p: None)
    assert sr._idle_age_minutes(_pane("mc-00000002", at=0, created=0), "agy", str(ws), "idle", now_ms, log_dir=log_dir)[0] is None
    assert sr._idle_age_minutes(_pane("mc-00000003", at=now_s - 600, created=0), "opencode", str(ws), "idle", now_ms, log_dir=log_dir)[0] == 10.0
    assert sr._idle_age_minutes(_pane("mc-00000004", at=0, created=0), "opencode", str(ws), "idle", now_ms, log_dir=log_dir)[0] is None
    # Superseded with keepalive-only log uses earliest recorded chunk (NEVER session birth time `created_ms`)
    (log_dir / "mc-00000005.jsonl").parent.mkdir(parents=True, exist_ok=True)
    (log_dir / "mc-00000005.jsonl").write_text(
        json.dumps({"ts": int(now_ms - 1800_000), "d": "\x1b[?2004h\x1b[>4;2m"}) + "\n"
        + json.dumps({"ts": int(now_ms - 1000), "d": "\x1b[?2004h\x1b[>4;2m"}) + "\n"
    )
    age_ka, _ = sr._idle_age_minutes(_pane("mc-00000005", at=now_s - 1, created=now_s - 20_000), "agy", str(ws), "superseded", now_ms, log_dir=log_dir)
    assert age_ka == 30.0
    # Late-attached keepalive-only log (started 1m ago) on a 4h-old session reports 1m, NOT 240m
    (log_dir / "mc-0000005b.jsonl").write_text(json.dumps({"ts": int(now_ms - 60_000), "d": "\x1b[?2004h\x1b[>4;2m"}) + "\n")
    age_late, _ = sr._idle_age_minutes(_pane("mc-0000005b", at=now_s - 1, created=now_s - 20_000), "agy", str(ws), "superseded", now_ms, log_dir=log_dir)
    assert age_late == 1.0
    # Recent non-keepalive OSC chunk (1m ago) also bounds idle age to 1m
    (log_dir / "mc-0000005c.jsonl").write_text(
        json.dumps({"ts": int(now_ms - 1800_000), "d": "\x1b[?2004h\x1b[>4;2m"}) + "\n"
        + json.dumps({"ts": int(now_ms - 60_000), "d": "\x1b]7501;state=done:app=agy\x1b\\"}) + "\n"
    )
    age_osc, _ = sr._idle_age_minutes(_pane("mc-0000005c", at=now_s - 1, created=now_s - 20_000), "agy", str(ws), "orphan", now_ms, log_dir=log_dir)
    assert age_osc == 1.0
    # Superseded without log uses turn_ms, then at_ms, else None
    monkeypatch.setattr(sr, "_last_turn_ms", lambda _p: now_ms - 1200_000)
    assert sr._idle_age_minutes(_pane("mc-00000006", at=now_s - 1, created=0), "agy", str(ws), "superseded", now_ms, log_dir=log_dir)[0] == 20.0
    monkeypatch.setattr(sr, "_last_turn_ms", lambda _p: None)
    assert sr._idle_age_minutes(_pane("mc-00000007", at=now_s - 900, created=0), "agy", str(ws), "superseded", now_ms, log_dir=log_dir)[0] == 15.0
    assert sr._idle_age_minutes(_pane("mc-00000008", at=0, created=0), "agy", str(ws), "superseded", now_ms, log_dir=log_dir)[0] is None

    # Disabled threshold and unknown worktree
    assert sr._pane_category(_pane("mc-11111111", cwd=str(ws)), None, None, False, sr.opts({}))[2] == "not an agent pane in a known worktree"
    assert "disabled" in sr._pane_category(
        _pane("mc-11111111", cwd=str(ws)), str(ws), "agy", False, sr.opts({"orchestrator": {"reap_sessions": {"idle_minutes": None}}})
    )[2]

    # _toctou_recheck failure modes (exited, pane changed, multi-pane, sibling exited, new visible output, OSC working, bg task, screen)
    base_row = {"session": "mc-11111111", "handle": "%1", "pid": 100, "owner": str(ws), "cwd": str(ws), "harness": "agy", "category": "superseded"}
    monkeypatch.setattr(sr, "list_panes", list)
    assert sr._toctou_recheck(base_row) == "session already exited"
    p_live = _pane("mc-11111111", "%1", str(ws), pid=100)
    monkeypatch.setattr(sr, "list_panes", lambda: [{**p_live, "pid": 999}])
    assert sr._toctou_recheck(base_row) == "pane changed since scan"
    monkeypatch.setattr(sr, "list_panes", lambda: [{**p_live, "panes": 2}])
    assert "windows/panes" in (sr._toctou_recheck(base_row) or "")
    monkeypatch.setattr(sr, "list_panes", lambda: [p_live])
    assert "sibling" in (sr._toctou_recheck(base_row) or "")
    p_sib = _pane("mc-22222222", "%2", str(ws), pid=200, created=now_s - 10)
    monkeypatch.setattr(sr, "read_procs", lambda: {**_idle_procs(100, 102, "agy"), **_idle_procs(200, 202, "agy")})
    monkeypatch.setattr(sr, "_workspace_paths", lambda _ps: [str(ws)])
    monkeypatch.setattr(sr, "list_panes", lambda: [p_live, p_sib])
    _write_log(log_dir, "mc-22222222", int(now_ms - 1000))
    _write_log(log_dir, "mc-11111111", int(now_ms + 5000))
    assert "new visible output" in (sr._toctou_recheck(base_row, log_dir=log_dir, scan_now_ms=now_ms) or "") or "primary" in (sr._toctou_recheck(base_row, log_dir=log_dir, scan_now_ms=now_ms) or "")
    _write_log(log_dir, "mc-11111111", int(now_ms - 5000))
    osc.save_session_state("mc-11111111", {"status": {"state": "working", "app": "agy"}}, home=gl_home)
    assert "OSC status became working" in (sr._toctou_recheck(base_row, log_dir=log_dir, scan_now_ms=now_ms) or "")
    osc.remove_session_state("mc-11111111", home=gl_home)
    monkeypatch.setattr(sr, "has_background_tasks", lambda *a, **kw: (True, "background process running (pytest)"))
    assert "recheck" in (sr._toctou_recheck(base_row, log_dir=log_dir, scan_now_ms=now_ms) or "")
    monkeypatch.setattr(sr, "has_background_tasks", lambda *a, **kw: (False, ""))
    monkeypatch.setattr(sr, "screen_safe_to_close", lambda *a, **kw: (False, "unsent draft"))
    assert "unsent draft" in (sr._toctou_recheck(base_row, log_dir=log_dir, scan_now_ms=now_ms) or "")

    # _read_procs_ps (preserving macOS paths with spaces + tty) & listening_pids (lsof -b -w + ss + /proc fallback)
    class _CP:
        def __init__(self, rc, out, err=""):
            self.returncode, self.stdout, self.stderr = rc, out, err

    ps_out = iter([
        _CP(0, "  10 /bin/zsh -l\n  11 /opt/My App/Tools/claude --resume\n"),
        _CP(0, "10 1 Ss ttys001 /bin/zsh\n11 10 Sl+ ttys001 /opt/My App/Tools/claude\n"),
    ])
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **kw: next(ps_out))
    parsed = sr._read_procs_ps()
    assert parsed[11]["ppid"] == 10 and parsed[11]["comm"] == "claude" and parsed[11]["tty"] == "ttys001"
    assert parsed[11]["argv"] == ["/opt/My App/Tools/claude", "--resume"]

    lsof_cmds: list[list[str]] = []
    def _fake_net(cmd, **_kw):
        lsof_cmds.append(cmd)
        if cmd[0].endswith("lsof"):
            return _CP(0, "p123\nn*:3000\np456\n")
        return _CP(0, 'LISTEN 0 128 127.0.0.1:8080 0.0.0.0:* users:(("node",pid=789,fd=9))\n')
    monkeypatch.setattr(sr.subprocess, "run", _fake_net)
    assert sr.listening_pids() == {123, 456}
    assert "-b" in lsof_cmds[0] and "-w" in lsof_cmds[0]
    monkeypatch.setattr(sr.platform, "system", lambda: "Linux")  # the ss / /proc fallbacks are Linux-only
    monkeypatch.setattr(sr.subprocess, "run", lambda cmd, **_kw: _CP(2, "") if cmd[0].endswith("lsof") else _CP(0, 'users:(("node",pid=789,fd=9))\n'))
    assert sr.listening_pids() == {789}
    monkeypatch.setattr(sr, "_listening_pids_proc", lambda: None)
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **kw: _CP(2, ""))
    assert sr.listening_pids() is None

    # CLI human-readable output & threshold flags + cleanup precheck count
    monkeypatch.setattr(sr, "scan", lambda _cfg=None: [
        {"session": "mc-aaaaaaaa", "handle": "%1", "harness": "agy", "owner": str(ws), "cwd": str(ws), "verdict": "candidate", "reason": "idle 300m"},
        {"session": "mc-bbbbbbbb", "handle": "%2", "harness": None, "owner": None, "cwd": "/tmp", "verdict": "keep", "reason": "attached"},
    ])
    monkeypatch.setattr(sys, "argv", ["session_reaper.py", "scan", "--superseded-minutes", "10", "--idle-minutes", "120", "--orphan-minutes", "5"])
    sr.main()
    out = capsys.readouterr().out
    assert "WOULD CLOSE (1)" in out and "KEPT (1)" in out

    # Negative / non-finite CLI flags are rejected loudly
    import pytest as _pytest
    for bad in ("-5", "nan", "inf"):
        monkeypatch.setattr(sys, "argv", ["session_reaper.py", "scan", "--idle-minutes", bad])
        with _pytest.raises(SystemExit):
            sr.main()

    # cleanup.reap_candidates_count honors opt-out and counts candidates
    monkeypatch.setitem(greenlight.CONFIG, "orchestrator", {"reap_sessions": False})
    assert cleanup.reap_candidates_count() == 0
    monkeypatch.setitem(greenlight.CONFIG, "orchestrator", {"reap_sessions": True})
    assert cleanup.reap_candidates_count() == 1


def test_review_hardening_guards(gl_home, tmp_path, monkeypatch):
    """Regression tests for every confirmed finding from the three independent reviews."""
    import fcntl as _fcntl

    real_ws = tmp_path / "real-ws"
    real_ws.mkdir()
    link_ws = tmp_path / "link-ws"
    link_ws.symlink_to(real_ws)
    log_dir = gl_home / "pane-logs"
    now_ms = 1_800_000_000_000.0
    now_s = int(now_ms / 1000)

    # 1) Orphan pane running a wrapped/versioned agent (`kind=None` from tmux) is inferred from procs and blocked on question
    p_wrap_orphan = _pane("mc-11111111", "%1", "/repo/.git/wt/trash/old-1 (deleted)", title="devbox", cmd="zsh", pid=100, created=now_s - 7200)
    _write_log(log_dir, "mc-11111111", int(now_ms - 60 * 60_000))
    monkeypatch.setattr(sr, "list_panes", lambda: [p_wrap_orphan])
    monkeypatch.setattr(sr, "_workspace_paths", lambda _ps: [])
    monkeypatch.setattr(sr, "read_procs", lambda: _idle_procs(100, 102, "2.1.104"))
    monkeypatch.setattr(sr, "listening_pids", set)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "Please confirm before I force-push.\n❯ \n")
    rows_o = {r["session"]: r for r in sr.scan(now_ms=now_ms, log_dir=log_dir)}
    assert rows_o["mc-11111111"]["harness"] == "claude"
    assert rows_o["mc-11111111"]["verdict"] == "keep" and rows_o["mc-11111111"]["reason"] == "waiting on question"

    # 2) Exited Claude pane (stale `✳` title, bare zsh) and user tab `mc-mx...` do NOT supersede the sole live agent
    p_live = _pane("mc-22222222", "%2", str(real_ws), title="devbox", cmd="agy", pid=200, created=now_s - 3600)
    p_exited = _pane("mc-33333333", "%3", str(real_ws), title="✳ Claude", cmd="zsh", pid=300, created=now_s - 300)
    p_user = _pane("mc-mxuser000001", "%4", str(real_ws), title="devbox", cmd="agy", pid=400, created=now_s - 100)
    _write_log(log_dir, "mc-22222222", int(now_ms - 30 * 60_000))
    procs_2 = {
        **_idle_procs(200, 202, "agy"),
        300: {"ppid": 1, "sid": 300, "tty": "tty:3", "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
        **_idle_procs(400, 402, "agy"),
    }
    monkeypatch.setattr(sr, "list_panes", lambda: [p_live, p_exited, p_user])
    monkeypatch.setattr(sr, "_workspace_paths", lambda _ps: [str(real_ws)])
    monkeypatch.setattr(sr, "read_procs", lambda: procs_2)
    monkeypatch.setattr(sr, "_last_turn_ms", lambda _p: now_ms - 30 * 60_000)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: IDLE_AGY_SCREEN)
    rows_2 = {r["session"]: r for r in sr.scan(now_ms=now_ms, log_dir=log_dir)}
    assert rows_2["mc-22222222"]["category"] == "idle" and rows_2["mc-22222222"]["verdict"] == "keep"

    # 3) Deleted subdirectory inside a live open worktree is NOT misclassified as orphan
    p_sub = _pane("mc-44444444", "%5", f"{real_ws}/removed-sub (deleted)", title="devbox", cmd="agy", pid=200, created=now_s - 3600)
    _write_log(log_dir, "mc-44444444", int(now_ms - 30 * 60_000))
    monkeypatch.setattr(sr, "list_panes", lambda: [p_sub])
    rows_sub = {r["session"]: r for r in sr.scan(now_ms=now_ms, log_dir=log_dir)}
    assert rows_sub["mc-44444444"]["category"] == "idle" and rows_sub["mc-44444444"]["owner"] == str(real_ws)
    assert rows_sub["mc-44444444"]["verdict"] == "keep"

    # 4) Reparented non-helper peer blocks reaping, while idle reparented zsh wrapper subshell (matching wrapper argv) is allowed
    rep_procs = {
        **_idle_procs(100, 102, "agy"),
        100: {"ppid": 1, "sid": 100, "tty": "tty:99", "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
        999: {"ppid": 1, "sid": 100, "tty": "tty:99", "state": "S", "comm": "node", "argv": ["node", "dev-server.js"]},
    }
    assert sr.has_background_tasks(100, "agy", procs=rep_procs, listeners=set()) == (True, "background process running (node)")
    rep_zsh_idle = {
        **_idle_procs(100, 102, "agy"),
        100: {"ppid": 1, "sid": 100, "tty": "tty:99", "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
        101: {"ppid": 100, "sid": 100, "tty": "tty:99", "state": "S", "comm": "zsh", "argv": ["/usr/bin/zsh", "-lic", "agy"]},
        998: {"ppid": 1, "sid": 100, "tty": "tty:99", "state": "S", "comm": "zsh", "argv": ["/usr/bin/zsh", "-lic", "agy"]},
    }
    assert sr.has_background_tasks(100, "agy", procs=rep_zsh_idle, listeners=set()) == (False, "")
    assert sr.has_background_tasks(100, "agy", procs=rep_zsh_idle, listeners=None) == (True, "listening ports unavailable")
    mcp_helper = _idle_procs(100, 102, "claude", {103: {"ppid": 102, "state": "Sl", "comm": "node", "argv": ["node", "mcp-server.js"]}})
    assert sr.has_background_tasks(100, "claude", procs=mcp_helper, listeners=None) == (True, "listening ports unavailable")

    # 5) _is_mcp_server rejects test runners / grep matching mcp_server in args
    pytest_mcp = _idle_procs(100, 102, "claude", {103: {"ppid": 102, "state": "S", "comm": "pytest", "argv": ["pytest", "tests/test_mcp_server.py"]}})
    assert sr.has_background_tasks(100, "claude", procs=pytest_mcp, listeners=set())[0] is True
    py_mod_pytest = _idle_procs(100, 102, "claude", {103: {"ppid": 102, "state": "S", "comm": "python3", "argv": ["python3", "-m", "pytest", "test_mcp_server.py"]}})
    assert sr.has_background_tasks(100, "claude", procs=py_mod_pytest, listeners=set())[0] is True

    # 6) Tall terminal with 20 trailing blank rows below timerless Claude spinner still blocks reaping
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "✶ Skedaddling…\n❯ \n" + "\n" * 20)
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude") == (False, "agent state not done")

    # 7) _workspace_blocks matches @watchdog:{card}, @watchdog:{rid}, @drift:{card}:, and symlinked real_ws vs link_ws
    (gl_home / "last.json").write_text(json.dumps({
        "rows": [{"id": "rid-1", "path": str(real_ws), "card": "my-card", "next": {"owner": "agent"}, "agent": {"terminal": "%2"}}],
    }))
    lr = sr._load_last_rows()
    assert sr._workspace_blocks(str(link_ws), p_live, lr, {"@watchdog:my-card": {}}, superseded=False) == "open inbox question"
    assert sr._workspace_blocks(str(link_ws), p_live, lr, {"@watchdog:rid-1": {}}, superseded=False) == "open inbox question"
    assert sr._workspace_blocks(str(link_ws), p_live, lr, {"@drift:my-card:abc": {}}, superseded=False) == "open inbox question"

    # 8) _toctou_recheck rejects plain-shell sibling & catches newly arrived inbox ping, and apply() honors flock
    p_shell = _pane("mc-55555555", "%6", str(real_ws), title="zsh", cmd="zsh", pid=300)
    monkeypatch.setattr(sr, "list_panes", lambda: [p_live, p_shell])
    monkeypatch.setattr(sr, "read_procs", lambda: procs_2)
    row_sup = {"session": "mc-22222222", "handle": "%2", "pid": 200, "owner": str(link_ws), "cwd": str(real_ws), "harness": "agy", "category": "superseded"}
    assert "sibling" in (sr._toctou_recheck(row_sup, log_dir=log_dir, scan_now_ms=now_ms) or "")

    # Active lock makes apply() a safe no-op
    lock_file = gl_home / "session_reaper.lock"
    with lock_file.open("w") as fh:
        _fcntl.flock(fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        try:
            assert sr.apply(now_ms=now_ms, log_dir=log_dir) == []
        finally:
            _fcntl.flock(fh, _fcntl.LOCK_UN)


def test_real_tmux_end_to_end_reap_and_protections(gl_home, tmp_path, monkeypatch):
    """Exercise real tmux sessions, real /proc inspection, real TCP listener protection, and real kill-session."""
    import os
    import shutil
    import subprocess
    import time

    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return
    sock_name = f"gl-test-reaper-{os.getpid()}"
    ws = tmp_path / "repo"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(ws)], check=True)
    gone_dir = tmp_path / "deleted-wt"
    gone_dir.mkdir()
    log_dir = gl_home / "pane-logs"
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock_name)
    monkeypatch.setattr(ade_basement, "saved", lambda: [str(ws)])

    def _tmux(*args):
        return subprocess.run([tmux_bin, "-L", sock_name, *args], capture_output=True, text=True, check=True).stdout

    try:
        # 1) Orphan session whose cwd will be removed -> should be closed by real apply()
        _tmux("new-session", "-d", "-s", "mc-dead0001", "-c", str(gone_dir), "sh")
        # 2) Orphan session running a real child process (`sleep 60`) -> must be KEPT by real /proc check
        _tmux("new-session", "-d", "-s", "mc-dead0002", "-c", str(gone_dir), "sh", "-c", "sleep 60")
        # 3) User-named session in deleted dir -> must be KEPT (non-8hex)
        _tmux("new-session", "-d", "-s", "mc-mxuser999999", "-c", str(gone_dir), "sh")
        # 4) Session in real git repo holding a listening TCP port (if lsof available)
        listener_script = tmp_path / "listen.py"
        listener_script.write_text(
            "import socket, time\ns = socket.socket()\ns.bind(('127.0.0.1', 0))\ns.listen(1)\ntime.sleep(60)\n"
        )
        _tmux("new-session", "-d", "-s", "mc-dead0003", "-c", str(gone_dir), sys.executable, str(listener_script))
        # 5) Orphan session with a reparented background job (`sleep 60 &` in same session/tty) -> must be KEPT
        _tmux("new-session", "-d", "-s", "mc-dead0004", "-c", str(gone_dir), "sh", "-c", "sleep 60 & exec sh")
        # new-session returns before the pane has moved into its folder: delete it too soon and the pane lands in $HOME
        end = time.time() + 10
        while time.time() < end and any(p["cwd"] != str(gone_dir) for p in sr.list_panes()):
            time.sleep(0.05)
        assert {p["cwd"] for p in sr.list_panes()} == {str(gone_dir)}, sr.list_panes()
        gone_dir.rmdir()
        time.sleep(0.3)

        panes = sr.list_panes()
        names = {p["session"] for p in panes}
        assert {"mc-dead0001", "mc-dead0002", "mc-dead0003", "mc-dead0004", "mc-mxuser999999"} <= names
        assert str(ws) in sr._workspace_paths(panes)

        # Backdate visible log timestamps so age threshold (15m) is exceeded
        now_ms = time.time() * 1000
        for s in ("mc-dead0001", "mc-dead0002", "mc-dead0003", "mc-dead0004"):
            _write_log(log_dir, s, int(now_ms - 60 * 60_000))

        # Apply against the real isolated tmux server
        rows = {r["session"]: r for r in sr.apply(now_ms=now_ms, log_dir=log_dir)}
        assert rows["mc-dead0001"]["verdict"] == "candidate" and rows["mc-dead0001"]["closed"] is True
        assert rows["mc-dead0002"]["verdict"] == "keep" and "background" in rows["mc-dead0002"]["reason"]
        assert rows["mc-dead0003"]["verdict"] == "keep"
        assert rows["mc-dead0004"]["verdict"] == "keep" and "background" in rows["mc-dead0004"]["reason"]
        assert rows["mc-mxuser999999"]["verdict"] == "keep" and "Greenlight-launched" in rows["mc-mxuser999999"]["reason"]

        remaining = {p["session"] for p in sr.list_panes()}
        assert "mc-dead0001" not in remaining
        assert {"mc-dead0002", "mc-dead0003", "mc-dead0004", "mc-mxuser999999"} <= remaining

        # Verify diag reap event + reap_scan/reap_apply spans recorded with zero dropped fields (privacy contract)
        diag_path = gl_home / "diag" / "events.jsonl"
        all_evs = [json.loads(line) for line in diag_path.read_text().splitlines()]
        reap_events = [e for e in all_evs if e.get("kind") == "reap"]
        assert len(reap_events) == 1
        assert reap_events[0].get("dropped") is None and reap_events[0]["did"] == "orphan" and reap_events[0]["ok"] is True
        assert "sess_h" in reap_events[0] and "ws_h" in reap_events[0]
        scan_spans = [e for e in all_evs if e.get("kind") == "reap_scan"]
        apply_spans = [e for e in all_evs if e.get("kind") == "reap_apply"]
        assert scan_spans and apply_spans
        assert all(e.get("dropped") is None and e.get("ok") is True for e in scan_spans + apply_spans)
    finally:
        subprocess.run([tmux_bin, "-L", sock_name, "kill-server"], capture_output=True)


def test_question_footers_opencode_drafts_and_prompt_border_shadows(monkeypatch):
    screens = {"%1": ""}
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: screens[a[4]])

    # Claude question above timing/completion footer -> blocked (#7.1)
    screens["%1"] = "\n".join([
        "Should I also update the migration script?",
        "✻ Churned for 36s · done 12:52 PM",
        "─" * 40,
        "❯ ",
        "─" * 40,
    ])
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude") == (False, "waiting on question")

    # Question followed by bullet options -> blocked (#7.1)
    screens["%1"] = "\n".join([
        "Which approach do you prefer?",
        "- Option A: keep existing schema",
        "- Option B: migrate in place",
        "─" * 40,
        "❯ ",
    ])
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude") == (False, "waiting on question")

    # opencode unsent draft above bare ┃ -> blocked (#7.7)
    screens["%1"] = "Done.\n┃ please also fix the auth check\n┃\n"
    assert sr.screen_safe_to_close("%1", "devbox", "opencode") == (False, "unsent draft")

    # opencode idle composer with mode footer / placeholder -> allowed
    screens["%1"] = "Done fixing tests.\n┃\n┃ Build  claude-sonnet-4\n"
    assert sr.screen_safe_to_close("%1", "devbox", "opencode") == (True, "")
    screens["%1"] = "Done fixing tests.\n┃ Ask anything...\n┃\n"
    assert sr.screen_safe_to_close("%1", "devbox", "opencode") == (True, "")

    # Non-opencode bare `│` border below prompt must NOT shadow prompt or pass without a prompt (#6.10)
    assert sr._prompt_index(["Done.", "╭────╮", "│ >  │", "│", "╰────╯"], "gemini") == 2
    screens["%1"] = "Ready to deploy?\n╭────╮\n│ >  │\n│\n╰────╯\n"
    assert sr.screen_safe_to_close("%1", "devbox", "gemini") == (False, "waiting on question")
    screens["%1"] = "Done.\n│\n"
    assert sr.screen_safe_to_close("%1", "devbox", "gemini") == (False, "no idle prompt at bottom of screen")

    # Dim ghost suggestion on Claude prompt line does not falsely fail ade_basement.state()
    screens["%1"] = 'Done.\n' + "─" * 20 + '\n❯ \x1b[2mTry "run tests"\x1b[0m\n'
    assert sr.screen_safe_to_close("%1", "✳ Claude", "claude") == (True, "")

    # Bannerless Claude first-run theme picker with SGR-dim footer/subtitle is a setup prompt, not an unsent draft
    screens["%1"] = "\n".join([
        " \x1b[2m\x1b[37mTo change this later, run /theme\x1b[0m",
        " ❯   Dark mode (ANSI colors only)",
        " \x1b[2m\x1b[37m↑/↓ to navigate · enter to continue · ctrl+t to disable highlighting\x1b[0m",
    ])
    assert sr.screen_safe_to_close("%1", "host.local", "claude") == (False, "waiting on prompt")


def test_shell_and_mcp_classification_and_proc_fallbacks(tmp_path, monkeypatch):
    # Non-interactive shell scripts/commands under agent or in orphan pane -> BLOCKED (#7.3)
    for bad_argv in (
        ["bash", "-c", "while read x; do :; done"],
        ["sh", "./deploy.sh"],
        ["bash", "-s"],
        ["bash", "--rcfile", "/tmp/init.sh"],
        ["zsh", "-lic", "sleep 60"],
    ):
        procs = _idle_procs(100, 102, "claude", {103: {"ppid": 102, "state": "S", "comm": bad_argv[0], "argv": bad_argv}})
        assert sr.has_background_tasks(100, "claude", procs=procs, listeners=set())[0] is True
        orphan_p = {100: {"ppid": 1, "state": "Ss", "comm": bad_argv[0], "argv": bad_argv}}
        assert sr.has_background_tasks(100, None, procs=orphan_p, listeners=set())[0] is True

    # EACCES child (cmdline_ok=False) -> never treated as idle helper (#7.6)
    eacces_procs = _idle_procs(100, 102, "claude", {103: {"ppid": 102, "state": "S", "comm": "bash", "argv": ["bash"], "cmdline_ok": False}})
    assert sr.has_background_tasks(100, "claude", procs=eacces_procs, listeners=set())[0] is True

    # Interactive shells -> allowed
    for ok_argv in (["bash"], ["-zsh"], ["bash", "-l"], ["bash", "--norc", "--noprofile"]):
        procs = _idle_procs(100, 102, "claude", {103: {"ppid": 102, "state": "Ss", "comm": "bash", "argv": ok_argv}})
        assert sr.has_background_tasks(100, "claude", procs=procs, listeners=set()) == (False, "")

    # _is_mcp_server strict entrypoint/subcommand matching (#7.3)
    for ok_mcp in (
        ["node", "mcp-server.js"],
        ["node", "/usr/lib/node_modules/@modelcontextprotocol/server-fs/dist/index.js"],
        ["npx", "-y", "@modelcontextprotocol/server-github"],
        ["python3", "-m", "mcp_server_git"],
        ["node", "-r", "hook.js", "mcp-server.js"],
        ["claude", "mcp", "serve"],
        ["codex", "mcp-server"],
        ["2.1.104", "mcp", "serve"],
    ):
        assert sr._is_mcp_server({"comm": ok_mcp[0], "argv": ok_mcp}) is True, ok_mcp
    for not_mcp in (
        ["pytest", "tests/test_mcp_server.py"],
        ["python3", "-m", "pytest", "tests/test_mcp_server.py"],
        ["python3", "test_mcp_server.py"],
        ["node", "/opt/mcp-server/scripts/deploy.js"],
        ["grep", "mcp-server", "README.md"],
    ):
        assert sr._is_mcp_server({"comm": not_mcp[0], "argv": not_mcp}) is False, not_mcp

    # _agent_kind_of_proc excludes `claude mcp serve` and `2.1.104 mcp serve` (#6.10)
    assert sr._agent_kind_of_proc({"comm": "claude", "argv": ["claude", "mcp", "serve"]}) is None
    assert sr._agent_kind_of_proc({"comm": "2.1.104", "argv": ["/opt/claude/2.1.104", "mcp", "serve"]}) is None
    assert sr._agent_kind_of_proc({"comm": "claude-code", "argv": ["claude-code"]}) == "claude"
    assert sr._agent_kind_of_proc({"comm": "claude", "argv": ["claude"], "cmdline_ok": False}) == "claude"

    # _listening_pids_proc resolves TCP_LISTEN inodes from synthetic /proc tree (#7.4)
    fake_proc = tmp_path / "proc"
    (fake_proc / "net").mkdir(parents=True)
    (fake_proc / "net" / "tcp").write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 99999 1\n"
    )
    (fake_proc / "4242" / "fd").mkdir(parents=True)
    (fake_proc / "4242" / "fd" / "3").symlink_to("socket:[99999]")
    assert sr._listening_pids_proc(fake_proc) == {4242}

    # listening_pids: lsof rc==1 with stderr error does NOT return empty set (#7.4)
    class _CP:
        def __init__(self, rc, out, err=""):
            self.returncode, self.stdout, self.stderr = rc, out, err

    monkeypatch.setattr(sr, "_listening_pids_ss", lambda: None)
    monkeypatch.setattr(sr, "_listening_pids_proc", lambda: None)
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **kw: _CP(1, "", "lsof: WARNING: permission denied"))
    assert sr.listening_pids() is None
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **kw: _CP(1, "", ""))
    assert sr.listening_pids() == set()

    # _read_procs_ps edge cases: prefix boundary, missing args_map, non-zero exit, TimeoutExpired (#6.4)
    ps_seq = iter([
        _CP(0, "  10 /opt/App/node_extra --flag\n"),
        _CP(0, "10 1 Ss ?? /opt/App/node\n  11 10 S ttys002 /bin/sh\n"),
    ])
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **kw: next(ps_seq))
    p_edge = sr._read_procs_ps()
    assert p_edge[10]["argv"] == ["/opt/App/node_extra", "--flag"]
    assert p_edge[11]["argv"] == ["sh"] and p_edge[11]["tty"] == "ttys002"

    import pytest as _pytest
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **kw: _CP(1, ""))
    with _pytest.raises(OSError):
        sr._read_procs_ps()

    import subprocess as _sp
    monkeypatch.setattr(sr, "read_procs", lambda: (_ for _ in ()).throw(_sp.TimeoutExpired(["ps"], 10)))
    assert sr.has_background_tasks(100, "claude", listeners=set()) == (True, "process table unavailable")

    # opts() guards non-dict orchestrator & _workspace_paths deduplicates cwds (#6.10)
    assert sr.opts({"orchestrator": "bad"})["enabled"] is True  # no reap_sessions key: the default
    git_calls: list[str] = []
    monkeypatch.setattr(ade_basement, "saved", list)
    monkeypatch.setattr(sr.ade_common, "git_info", lambda c: git_calls.append(c) or {"repoId": ""})
    d1 = tmp_path / "dup"
    d1.mkdir()
    sr._workspace_paths([_pane(cwd=str(d1)), _pane(handle="%11", cwd=str(d1))])
    assert git_calls == [str(d1)]


def test_primary_recency_fail_closed_state_files_and_toctou_final_check(gl_home, tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    log_dir = gl_home / "pane-logs"
    now_ms = 1_800_000_000_000.0
    now_s = int(now_ms / 1000)

    # 1) _primary_session: idle Claude redraw in last_agent.json must NOT supersede newer visibly-active opencode (#6.6)
    p_claude_old = _pane("mc-11111111", "%1", str(ws), title="✳ Claude", cmd="claude", pid=100, created=now_s - 7200)
    p_open_new = _pane("mc-22222222", "%2", str(ws), title="devbox", cmd="opencode", pid=200, created=now_s - 1800)
    recs_redraw = {str(ws): {"session": "mc-11111111", "harness": "claude", "used": int(now_ms - 1000)}}
    vis_map = {"mc-11111111": int(now_ms - 6000_000), "mc-22222222": int(now_ms - 1200_000)}
    assert sr._primary_session(str(ws), [p_claude_old, p_open_new], recs_redraw, vis_by_session=vis_map) == "mc-22222222"

    # Idle >240m newer session must NOT supersede older session visibly active 20m ago (#6.6)
    p_old_act = _pane("mc-33333333", "%3", str(ws), pid=300, created=now_s - 24_000)
    p_new_idle = _pane("mc-44444444", "%4", str(ws), pid=400, created=now_s - 18_000)
    vis_map2 = {"mc-33333333": int(now_ms - 20 * 60_000), "mc-44444444": int(now_ms - 290 * 60_000)}
    assert sr._primary_session(str(ws), [p_old_act, p_new_idle], {}, vis_by_session=vis_map2) == "mc-33333333"

    # 2) _workspace_blocks: row["name"], missing-row owner ping, @rereview:, refs_pane=True on superseded, and fail closed (#6.1, #7.5)
    last_rows = {str(ws): {"id": "rid-9", "name": "feat-x", "path": str(ws), "card": "c9", "next": {"owner": "agent"}, "agent": {"terminal": "%1"}}}
    assert sr._workspace_blocks(str(ws), p_claude_old, last_rows, {"feat-x": {}}, superseded=False) == "open inbox question"
    assert sr._workspace_blocks(str(ws), p_claude_old, last_rows, {"@rereview:c9:1": {}}, superseded=True) == "open inbox question"
    assert sr._workspace_blocks(str(ws), p_claude_old, {}, {str(ws): {}}, superseded=False) == "open inbox question"
    assert sr._workspace_blocks(str(ws), p_claude_old, None, {}, superseded=False) == "workspace state unreadable"
    assert sr._workspace_blocks(str(ws), p_claude_old, {}, None, superseded=False) == "inbox pings unreadable"

    # Corrupt & symlinked last.json / pinged.json / pane-log fail closed (#7.5)
    (gl_home / "last.json").write_text("{broken json")
    assert sr._load_last_rows() is None
    (gl_home / "last.json").unlink()
    target = tmp_path / "other.json"
    target.write_text('{"rows": []}')
    (gl_home / "last.json").symlink_to(target)
    assert sr._load_last_rows() is None
    (gl_home / "last.json").unlink()

    (gl_home / "pinged.json").write_text("{broken")
    assert sr._load_open_pings() is None
    (gl_home / "pinged.json").unlink()

    log_dir.mkdir(parents=True, exist_ok=True)
    real_log = tmp_path / "real.jsonl"
    real_log.write_text(json.dumps({"ts": int(now_ms - 3600_000), "d": "ok\n"}) + "\n")
    (log_dir / "mc-55555555.jsonl").symlink_to(real_log)
    age_sym, err_sym = sr._idle_age_minutes(_pane("mc-55555555"), "agy", str(ws), "orphan", now_ms, log_dir=log_dir)
    assert age_sym is None and "unreadable" in err_sym

    # 3) Lazy _last_turn_ms: NOT called for superseded pane with vis_ts (#6.2)
    turn_calls: list[str] = []
    monkeypatch.setattr(sr, "_last_turn_ms", lambda p: turn_calls.append(p) or now_ms)
    _write_log(log_dir, "mc-66666666", int(now_ms - 30 * 60_000))
    assert sr._idle_age_minutes(_pane("mc-66666666"), "claude", str(ws), "superseded", now_ms, log_dir=log_dir)[0] == 30.0
    assert turn_calls == []

    # 4) Orphan where Claude exited to bare interactive shell (stale ✳ title) + macOS non-existent dir reaps cleanly (#6.3, #6.10)
    gone_mac = str(tmp_path / "gone-mac-wt")
    p_exited_orphan = _pane("mc-77777777", "%7", gone_mac, title="✳ Claude", cmd="zsh", pid=700, created=now_s - 7200)
    _write_log(log_dir, "mc-77777777", int(now_ms - 60 * 60_000))
    monkeypatch.setattr(sr, "list_panes", lambda: [p_exited_orphan])
    monkeypatch.setattr(sr, "_workspace_paths", lambda _ps: [])
    monkeypatch.setattr(sr, "read_procs", lambda: {700: {"ppid": 1, "sid": 700, "tty": "tty:7", "state": "Ss", "comm": "zsh", "argv": ["-zsh"]}})
    monkeypatch.setattr(sr, "listening_pids", set)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "$ \n")
    rows_ex = {r["session"]: r for r in sr.scan(now_ms=now_ms, log_dir=log_dir)}
    assert rows_ex["mc-77777777"]["category"] == "orphan" and rows_ex["mc-77777777"]["harness"] is None
    assert rows_ex["mc-77777777"]["verdict"] == "candidate"

    # 5) _toctou_recheck catches user attaching DURING slow checks via final tmux display-message (#7.5)
    p_final = _pane("mc-88888888", "%8", gone_mac, title="zsh", cmd="zsh", pid=800, created=now_s - 7200)
    _write_log(log_dir, "mc-88888888", int(now_ms - 60 * 60_000))
    monkeypatch.setattr(sr, "list_panes", lambda: [p_final])
    monkeypatch.setattr(sr, "read_procs", lambda: {800: {"ppid": 1, "sid": 800, "tty": "tty:8", "state": "Ss", "comm": "zsh", "argv": ["-zsh"]}})
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "$ \n" if a[0] == "capture-pane" else "%8\t800\t1\t1\t1\t0\n")
    row_f = {"session": "mc-88888888", "handle": "%8", "pid": 800, "owner": None, "cwd": gone_mac, "harness": None, "category": "orphan"}
    assert sr._toctou_recheck(row_f, log_dir=log_dir, scan_now_ms=now_ms) == "session became attached since scan"

    # apply() records error cleanly when kill-session raises (#6.9)
    def _fail_kill(*a):
        if a[0] == "capture-pane":
            return "$ \n"
        if a[0] == "display-message":
            return "%8\t800\t0\t1\t1\t0\n"
        if a[0] == "kill-session":
            raise RuntimeError("tmux busy")
        return ""

    monkeypatch.setattr(ade_basement, "tmux", _fail_kill)
    res_fail = sr.apply(now_ms=now_ms, log_dir=log_dir)
    assert res_fail[0]["closed"] is False and "tmux busy" in res_fail[0]["error"]
    assert stat.S_IMODE((gl_home / "session_reaper.lock").stat().st_mode) == 0o600


def test_cli_apply_and_cleanup_greenlight_precheck_paths(gl_home, monkeypatch, capsys):
    import pytest as _pytest

    # session_reaper.main() CLI apply output (both closed and failed)
    monkeypatch.setattr(sr, "apply", lambda _cfg: [
        {"session": "mc-aaaaaaaa", "handle": "%1", "harness": "agy", "owner": "/w/a", "cwd": "/w/a", "verdict": "candidate", "reason": "idle", "closed": True},
        {"session": "mc-bbbbbbbb", "handle": "%2", "harness": None, "owner": None, "cwd": "/gone", "verdict": "candidate", "reason": "orphan", "closed": False, "error": "attached"},
    ])
    monkeypatch.setattr(sys, "argv", ["session_reaper.py", "apply"])
    sr.main()
    out = capsys.readouterr().out
    assert "CLOSED (2)" in out and "✓ mc-aaaaaaaa" in out and "✗ mc-bbbbbbbb" in out and "attached" in out

    # cleanup.reap_candidates_count & _reap_open_sessions swallow errors safely (#5)
    monkeypatch.setattr(sr, "count_if_enabled", lambda: (_ for _ in ()).throw(RuntimeError("boom-scan")))
    assert cleanup.reap_candidates_count() == 0
    assert "boom-scan" in capsys.readouterr().err
    monkeypatch.setattr(sr, "apply_if_enabled", lambda: (_ for _ in ()).throw(RuntimeError("boom-apply")))
    assert cleanup._reap_open_sessions() == []
    assert "boom-apply" in capsys.readouterr().err

    # cleanup.main() precheck exits 0 and prints session count when only sessions are closeable (#5)
    monkeypatch.setattr(cleanup, "scan", list)
    monkeypatch.setattr(cleanup, "reap_candidates_count", lambda: 2)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "precheck"])
    with _pytest.raises(SystemExit) as ex_c:
        cleanup.main()
    assert ex_c.value.code == 0
    assert "2 session(s) to close" in capsys.readouterr().out

    # greenlight.precheck_cli() exits 0 and prints session count when only sessions are closeable (#5)
    import adopt
    monkeypatch.setattr(adopt, "plan", lambda *_a, **_kw: {"create": []})
    monkeypatch.setattr(greenlight, "keep", lambda _res: False)
    monkeypatch.setattr(sr, "count_if_enabled", lambda: 3)
    with _pytest.raises(SystemExit) as ex_g:
        greenlight.precheck_cli({"rows": [], "ts": 0})
    assert ex_g.value.code == 0
    assert "3 session(s) to close" in capsys.readouterr().out


# A real Codex 0.177.3 idle screen (captured in a scratch tmux, path replaced), bottom rows: #612
IDLE_CODEX_SCREEN = "\n".join([
    "  >_ OpenAI Codex (v0.177.3)",
    "     /tmp/ws",
    "─" * 80,
    "› Ask Codex to do anything",
    "─" * 80,
    "  GPT-6.3-Astra persistent · Context 100% left · master",
    "  ← for agents · ? for shortcuts",
])


def test_idle_codex_status_line_is_footer(monkeypatch):
    lines = IDLE_CODEX_SCREEN.splitlines()
    assert sr._prompt_index(lines, "codex") == 3
    used = [*lines[:-2], "  GPT-6.3-Astra medium · Context 3% used · host · ws · br",
            "  ← for agents · ? for shortcuts                       ⚠ 4 warnings · f2 to view"]
    assert sr._prompt_index(used, "codex") == 3
    assert sr._prompt_index(used, None) == 3
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: IDLE_CODEX_SCREEN)
    assert sr.screen_safe_to_close("%1", "codex", "codex") == (True, "")
    # prose or a draft that quotes the status words isn't footer: a question under a bare prompt, an opencode draft
    assert sr._prompt_index([">", "Should we also match Context 3% used here?"], None) == -1
    assert sr._is_footer_line("┃ check why Context 3% used · fails", "opencode") is False
    # a typed draft in the box still keeps the session
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: IDLE_CODEX_SCREEN.replace("Ask Codex to do anything", "fix the flaky test"))
    assert sr.screen_safe_to_close("%1", "codex", "codex")[0] is False


def test_codex_idle_helpers_node_repl_and_code_mode_host():
    procs = {
        100: {"ppid": 1, "sid": 100, "tty": "ttys001", "state": "S", "comm": "zsh", "argv": ["zsh", "-c", "codex"]},
        101: {"ppid": 100, "sid": 100, "tty": "ttys001", "state": "S", "comm": "codex", "argv": ["codex"]},
        102: {"ppid": 101, "sid": 100, "tty": "ttys001", "state": "S", "comm": "node_repl",
              "argv": ["/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl"]},
        103: {"ppid": 101, "sid": 100, "tty": "ttys001", "state": "S", "comm": "codex-code-mode-host",
              "argv": ["/opt/homebrew/bin/codex-code-mode-host"]},
    }
    assert sr.has_background_tasks(100, "codex", procs=procs, listeners=set()) == (False, "")


def test_orphan_waiting_or_rate_limited_is_reaped_and_empty_ansi_frames_ignored(gl_home, tmp_path, monkeypatch):
    log_dir = gl_home / "pane-logs"
    now_ms = 1_800_000_000_000.0
    now_s = int(now_ms / 1000)

    # Stale orphaned pane (> idle_minutes) in deleted worktree stuck on a question / waiting OSC is a candidate
    orphan_pane = _pane("mc-44444444", "%4", "/repo/.git/wt/trash/repo.old-123 (deleted)", at=now_s - 1, pid=400, created=now_s - 7200)
    _write_log(log_dir, "mc-44444444", int(now_ms - 300 * 60_000), keepalive_ts=int(now_ms - 1000))
    procs = _idle_procs(400, 402, "agy")
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "Should I proceed?\n1. Yes\n2. No\n>")
    row = sr.evaluate_pane(
        orphan_pane, owner=None, kind="agy", superseded=False, cfg=sr.opts({}),
        osc_states={"mc-44444444": {"status": {"state": "waiting", "app": "agy"}}}, procs=procs, listeners=set(),
        last_rows={}, open_pings={}, now_ms=now_ms, log_dir=log_dir,
    )
    assert row["verdict"] == "candidate" and row["category"] == "orphan"

    # Non-stale orphaned pane (< idle_minutes) stuck on waiting OSC is still kept
    fresh_orphan = _pane("mc-44444445", "%5", "/repo/.git/wt/trash/repo.new-123 (deleted)", at=now_s - 1, pid=400, created=now_s - 7200)
    _write_log(log_dir, "mc-44444445", int(now_ms - 60 * 60_000), keepalive_ts=int(now_ms - 1000))
    row_fresh = sr.evaluate_pane(
        fresh_orphan, owner=None, kind="agy", superseded=False, cfg=sr.opts({}),
        osc_states={"mc-44444445": {"status": {"state": "waiting", "app": "agy"}}}, procs=procs, listeners=set(),
        last_rows={}, open_pings={}, now_ms=now_ms, log_dir=log_dir,
    )
    assert row_fresh["verdict"] == "keep" and row_fresh["reason"] == "waiting on question"

    # _toctou_recheck honors custom cfg["idle_minutes"] for a stale waiting orphan
    custom_cfg = {**sr.opts({}), "idle_minutes": 30.0}
    row_custom = sr.evaluate_pane(
        fresh_orphan, owner=None, kind="agy", superseded=False, cfg=custom_cfg,
        osc_states={"mc-44444445": {"status": {"state": "waiting", "app": "agy"}}}, procs=procs, listeners=set(),
        last_rows={}, open_pings={}, now_ms=now_ms, log_dir=log_dir,
    )
    assert row_custom["verdict"] == "candidate"
    monkeypatch.setattr(sr, "list_panes", lambda: [fresh_orphan])
    monkeypatch.setattr(sr, "_read_procs_safe", lambda: procs)
    monkeypatch.setattr(sr, "listening_pids", set)
    monkeypatch.setattr(sr.osc, "load_all_states", lambda _h: {"mc-44444445": {"status": {"state": "waiting", "app": "agy"}}})
    monkeypatch.setattr(sr, "_verify_live_tmux_pane", lambda _r: None)
    assert sr._toctou_recheck(row_custom, log_dir=log_dir, scan_now_ms=now_ms, cfg=custom_cfg) is None

    # Stale superseded pane (>= idle_minutes) stuck on a question is also a candidate (when workspace doesn't block)
    ws = tmp_path / "ws-sup"
    ws.mkdir()
    sup_pane = _pane("mc-44444446", "%6", str(ws), at=now_s - 1, pid=400, created=now_s - 20_000)
    _write_log(log_dir, "mc-44444446", int(now_ms - 300 * 60_000), keepalive_ts=int(now_ms - 1000))
    row_sup = sr.evaluate_pane(
        sup_pane, owner=str(ws), kind="agy", superseded=True, cfg=sr.opts({}),
        osc_states={}, procs=procs, listeners=set(), last_rows={}, open_pings={}, now_ms=now_ms, log_dir=log_dir,
    )
    assert row_sup["verdict"] == "candidate" and row_sup["category"] == "superseded"

    # An orphan actively working (OSC working or spinner) is still protected
    row_working = sr.evaluate_pane(
        orphan_pane, owner=None, kind="agy", superseded=False, cfg=sr.opts({}),
        osc_states={"mc-44444444": {"status": {"state": "working", "app": "agy"}}}, procs=procs, listeners=set(),
        last_rows={}, open_pings={}, now_ms=now_ms, log_dir=log_dir,
    )
    assert row_working["verdict"] == "keep" and "working" in row_working["reason"]

    # _activity_advanced ignores pure-ANSI non_ka_ts frames when vis_ts has not moved
    ansi_session = "mc-517fa1a8"
    log_dir.mkdir(parents=True, exist_ok=True)
    scan_ms = now_ms - 5_000
    (log_dir / f"{ansi_session}.jsonl").write_text(
        json.dumps({"ts": int(now_ms - 60 * 60_000), "d": "done\r\n"}) + "\n"
        + json.dumps({"ts": int(now_ms - 1_000), "d": "\x1b[?2026h\x1b[39m\x1b[49m\x1b[0m\x1b[57;3H\x1b[?25h\x1b[?2026l"}) + "\n"
    )
    live = {"session": ansi_session, "at": now_s}
    assert sr._activity_advanced({"category": "superseded", "owner": None, "harness": "codex"}, live, log_dir, scan_ms) is None
    # New actual visible output after scan still blocks
    with (log_dir / f"{ansi_session}.jsonl").open("a") as fh:
        fh.write(json.dumps({"ts": int(now_ms), "d": "hello"}) + "\n")
    assert sr._activity_advanced({"category": "superseded", "owner": None, "harness": "codex"}, live, log_dir, scan_ms) == (
        "new visible output appeared since scan"
    )


def test_a_dead_recorder_does_not_make_a_working_agent_idle(gl_home, monkeypatch):
    """After a full disk the pane log stops while the agent works on: tmux's activity time counts then."""
    now_ms = 1_800_000_000_000.0
    log_dir = gl_home / "pane-logs"
    a, b = ({**_pane(f"mc-{n * 8}", f"%{n}", "/w/feat", at=int(now_ms / 1000) - 60, created=1000 + int(n)), "recorded": False}
            for n in "12")
    _write_log(log_dir, a["session"], int(now_ms - 300 * 60_000))
    _write_log(log_dir, b["session"], int(now_ms - 299 * 60_000))
    b["at"] = 1000

    def age(pane, category):
        return sr._idle_age_minutes(pane, "opencode", "/w/feat", category, now_ms, log_dir=log_dir)[0]

    assert (age(a, "idle"), age(a, "superseded"), age(a, "orphan")) == (1.0, 1.0, 300.0)
    assert age({**a, "recorded": True}, "idle") == 300.0  # a redraw alone doesn't keep a recorded pane
    assert age(b, "idle") == 299.0  # quiet by both clocks
    vis, _ = sr._collect_vis_by_session({"/w/feat": [a, b]}, log_dir)
    assert sr._primary_session("/w/feat", [a, b], {}, vis_by_session=vis) == a["session"]
    assert "since scan" in (sr._activity_advanced({"category": "idle"}, a, log_dir, now_ms - 120_000) or "")


def test_list_panes_in_a_c_locale_knows_who_is_recorded(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess

    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return
    sock = f"gl-test-rec-{os.getpid()}"
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setenv("LC_ALL", "C")
    try:
        for s in ("mc-00000001", "mc-00000002"):
            subprocess.run([tmux_bin, "-L", sock, "new-session", "-d", "-s", s, "-c", str(tmp_path), "sh"], check=True)
        subprocess.run([tmux_bin, "-L", sock, "pipe-pane", "-O", "-t", "=mc-00000001:", "cat >/dev/null"], check=True)
        assert {p["session"]: p["recorded"] for p in sr.list_panes()} == {"mc-00000001": True, "mc-00000002": False}
        assert {p["session"] for p in ade_basement.panes()} == {"mc-00000001", "mc-00000002"}
    finally:
        subprocess.run([tmux_bin, "-L", sock, "kill-server"], capture_output=True)
