"""ade_basement.revive: the agents a dead tmux server took with it come back under their own session names, once."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement as ab  # noqa: E402
import harness  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def home(gl_home, monkeypatch):
    (gl_home / "imported.json").write_text("{}")
    monkeypatch.setattr(ab, "CLAUDE_SESSIONS", gl_home / "claude-sessions")
    monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
    return gl_home


def pane(session, cwd, cmd, handle="%1"):
    return {"handle": handle, "session": session, "cwd": cwd, "title": "", "at": "0", "cmd": cmd, "created": "0"}


def test_continue_commands_match_the_page():
    """harness.CONTINUE is terminal.html's RESUME, the Basement button's same command."""
    page = (ROOT / "app" / "terminal.html").read_text()
    js = re.search(r"^const RESUME = (\{.*?\});", page, re.M).group(1)
    want = {k: v.split()[1:] for k, v in json.loads(re.sub(r"(\w+):", r'"\1":', js)).items()}
    assert want == harness.CONTINUE


def test_revive_command_keeps_launch_args_and_prefers_the_session_id():
    base = harness.interactive("claude", None, cwd="/w")
    assert harness.revive("claude", "/w") == [*base, "--continue"]
    assert harness.revive("claude", "/w", "abc-123") == [*base, "--resume", "abc-123"]
    codex = harness.interactive("codex", None, cwd="/w")
    assert harness.revive("codex", "/w") == [codex[0], "resume", "--last", *codex[1:]]  # a subcommand: before the flags
    assert harness.revive("codex", "/w", "abc-123")[:3] == [codex[0], "resume", "abc-123"]


def test_live_records_running_agents_and_claude_session_ids(home):
    (home / "claude-sessions").mkdir()
    for pid, s, sid, at in ((1, "mc-aaaa0001", "old-sid", 1), (2, "mc-aaaa0001", "new-sid", 2), (3, "other", "x", 3)):
        (home / "claude-sessions" / f"{pid}.json").write_text(json.dumps(
            {"sessionId": sid, "kind": "interactive", "tmux": f"{s}:@1.%1", "updatedAt": at}))
    pm = ab._path_map(["/w"])
    ps = [pane("mc-aaaa0001", "/w/sub", "claude"), pane("mc-aaaa0002", "/w", "zsh", "%2"),  # a quit agent: its shell
          pane("mc-aaaa0003", "/elsewhere", "claude", "%3"), pane("gl-x", "/w", "claude", "%4")]  # not a worktree; not ours
    assert ab._live(ps, pm, {}) == {"mc-aaaa0001": {"path": "/w", "cwd": "/w/sub", "harness": "claude", "sid": "new-sid"}}


def test_note_live_never_overwrites_a_newer_server(home, monkeypatch):
    monkeypatch.setattr(ab, "_live", lambda ps, pm, recs: {"mc-aaaa0001": {"path": "/w", "harness": "claude"}})
    ab._note_live(100, [], {}, {})
    assert json.loads(ab._revive_file().read_text())["server"] == 100
    ab._save_json_0600(ab._revive_file(), {"server": 200, "agents": {}})
    ab._note_live(100, [], {}, {})  # a scan that listed the old server's panes, finishing late
    assert json.loads(ab._revive_file().read_text()) == {"server": 200, "agents": {}}
    ab._note_live(None, [], {}, {})  # no server: the last one's record stands
    assert json.loads(ab._revive_file().read_text())["server"] == 200


def test_revive_once_per_server_and_never_beside_an_agent(home, monkeypatch, tmp_path):
    w1, w2, w3 = (tmp_path / n for n in ("w1", "w2", "w3"))
    for w in (w1, w2, w3):
        w.mkdir()
    (w1 / "sub").mkdir()
    ab._save_json_0600(ab._revive_file(), {"server": 100, "agents": {
        "mc-aaaa0001": {"path": str(w1), "cwd": str(w1 / "sub"), "harness": "claude", "sid": "sid-1"},  # launch()'s
        "mc-aaaa0002": {"path": str(w2), "harness": "codex"},  # a worker the tick already sent there
        "mc-tab0003xyz": {"path": str(w3), "cwd": "/etc", "harness": "claude"},  # a tab you opened, reopened as a bare shell
        "mc-aaaa0004": {"path": str(tmp_path / "gone"), "harness": "claude"},
        "bad name": {"path": str(w1), "harness": "claude"}}})
    starts = iter([200, 200])
    monkeypatch.setattr(ab, "_server_start", lambda: next(starts, 200))
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [pane("mc-bbbb0001", str(w2), "codex"), pane("mc-tab0003xyz", str(w3), "-zsh", "%3")])
    spawned, events = [], []
    monkeypatch.setattr(ab, "_spawn", lambda s, path, agent, argv, respawn=False: spawned.append((s, path, argv, respawn)))
    monkeypatch.setattr(ab.diag, "event", lambda kind, **f: events.append(f["did"]))
    assert ab.revive() == 200
    assert spawned == [("mc-aaaa0001", str(w1 / "sub"), harness.revive("claude", str(w1 / "sub"), "sid-1"), False),  # where it ran
                       ("mc-tab0003xyz", str(w3), [harness.binary("claude"), "--continue"], True)]  # bare: no launch perms
    assert sorted(events) == ["busy", "gone", "gone", "respawn", "start"]
    assert json.loads(ab._revive_file().read_text()) == {"server": 200, "agents": {}}
    assert ab.revive() == 200 and len(spawned) == 2  # once: the same server never revives again


def test_revive_skips_a_reopened_tab_in_use(home, monkeypatch, tmp_path):
    ab._save_json_0600(ab._revive_file(), {"server": 100, "agents": {"mc-aaaa0001": {"path": str(tmp_path), "harness": "claude"}}})
    monkeypatch.setattr(ab, "_server_start", lambda: 200)
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [pane("mc-aaaa0001", "/tmp", "vim")])
    monkeypatch.setattr(ab, "_spawn", lambda *a, **k: pytest.fail("revived over your vim"))
    ab.revive()


def test_revive_refreshes_last_agent_within_refresh_window_so_scan_sees_working(home, monkeypatch, tmp_path):
    """When the prior last_agent record for the reused (harness, session) is 15-59s old (past _is_fresh_rec's 15s,
    under REFRESH_MS's 60s), revive() still forces a fresh timestamp so the triggering worktrees() scan sees a
    starting bare-shell pane as working instead of agents=[] (preventing a duplicate orchestrator dispatch)."""
    w = (tmp_path / "w").resolve()
    w.mkdir()
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    ab.REPOS.write_text(json.dumps([str(w)]))
    s = "mc-aaaa0001"
    prior_ms = int(time.time() * 1000) - 30_000
    ab.last_agent.note({str(w): ("codex", s, prior_ms)})
    ab._save_json_0600(ab._revive_file(), {"server": 100, "agents": {s: {"path": str(w), "cwd": str(w), "harness": "codex"}}})
    spawned = []
    monkeypatch.setattr(ab, "_server_start", lambda: 200)
    monkeypatch.setattr(ab, "_spawn", lambda sess, path, agent, argv, respawn=False: spawned.append((sess, path, agent)))
    # Before spawn, no panes exist; right after spawn, the pane is still running its startup shell (`zsh`)
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [pane(s, str(w), "zsh")] if spawned else [])
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    before_ms = int(time.time() * 1000)
    ws = ab.worktrees()
    assert spawned == [(s, str(w), "codex")]
    assert ab.last_agent.load()[str(w)]["used"] >= before_ms
    assert len(ws) == 1
    assert [(a["agentType"], a["state"], a["session"]) for a in ws[0]["agents"]] == [("codex", "working", s)]


def test_revive_skips_busy_agent_through_symlink(home, monkeypatch, tmp_path):
    """_revive_one() resolves symlinked worktree paths like _owner_of(), so an already-running agent under the
    symlink/realpath alias (e.g. /var vs /private/var) blocks a duplicate spawn in both directions."""
    real_root = tmp_path / "real"
    real_w = real_root / "w"
    real_sub = real_w / "sub"
    real_sub.mkdir(parents=True)
    link_root = tmp_path / "link"
    link_root.symlink_to(real_root)
    link_w = link_root / "w"
    monkeypatch.setattr(ab, "_spawn", lambda *a, **k: pytest.fail("spawned beside symlink-matched running agent"))
    assert ab._revive_one("mc-aaaa0001", {"path": str(link_w), "harness": "claude"},
                          [pane("mc-bbbb0001", str(real_sub), "claude")]) == "busy"
    assert ab._revive_one("mc-aaaa0002", {"path": str(real_w), "harness": "codex"},
                          [pane("mc-bbbb0002", str(link_w / "sub"), "codex")]) == "busy"


def _wait_cmd(session, want, secs=20):
    end = time.time() + secs
    while time.time() < end:
        got = [p["cmd"] for p in ab.panes() if p["session"] == session]
        if got == [want]:
            return
        time.sleep(0.2)
    pytest.fail(f"{session} runs {got}, not {want}")


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_real_tmux_server_death(home, monkeypatch, tmp_path):
    """A real tmux server on a scratch socket: an agent recorded, the server killed, back in its own session both ways
    (nothing open; the app's tab reopened first as a bare shell), immediately visible as working in worktrees() even
    when its prior last_agent record is 30s old, and never twice."""
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-revive-{os.getpid()}")
    monkeypatch.setenv("SHELL", "/bin/sh")  # never the developer's own rc files
    w = tmp_path.resolve() / "w"
    w.mkdir()
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    ab.REPOS.write_text(json.dumps([str(w)]))
    # `sleep` stands in for claude: a copied binary can't run on macOS, and a script shows as its shell
    monkeypatch.setitem(ab.last_agent.CMDS, "claude", {"sleep"})
    monkeypatch.setattr(ab.harness, "revive", lambda name, cwd, sid=None, launched=True: ["sleep", "301"])
    kill = lambda: subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)  # noqa: E731
    s = "mc-aaaa0001"
    try:
        for reopened in (False, True):
            ab.tmux("new-session", "-d", "-s", s, "-c", str(w), "exec sleep 300")  # dash runs a -c command in a child
            _wait_cmd(s, "sleep")
            ab.last_agent.note({str(w): ("claude", s, int(time.time() * 1000) - 30_000)}, force=True)  # 30s old: inside REFRESH_MS
            ab.worktrees()  # a scan records it through the real _pane_kind + last_agent path
            assert json.loads(ab._revive_file().read_text())["agents"] == {s: {"path": str(w), "cwd": str(w), "harness": "claude"}}
            kill()
            time.sleep(1.1)  # a new server's start (s) must differ
            if reopened:
                ab.tmux("new-session", "-d", "-s", s, "-c", str(w))  # the app's `new-session -A`, first
            before_ms = int(time.time() * 1000)
            ws = ab.worktrees()  # the first scan under the new server brings it back and immediately reports it working
            assert ab.last_agent.load()[str(w)]["used"] >= before_ms
            assert [(a["agentType"], a["state"], a["session"]) for a in ws[0]["agents"]] == [("claude", "working", s)]
            _wait_cmd(s, "sleep")
            assert [p["session"] for p in ab.panes()] == [s]
            ab.worktrees()
            assert [p["session"] for p in ab.panes()] == [s]
            kill()
            time.sleep(1.1)
    finally:
        kill()
