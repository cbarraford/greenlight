"""ade_basement.revive: the agents a dead tmux server took with it come back under their own session names, once."""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement as ab  # noqa: E402
import harness  # noqa: E402
import greenlight  # noqa: E402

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


def test_live_records_running_agents_and_claude_session_ids(home, monkeypatch):
    monkeypatch.setattr(ab, "tmux", lambda *args: (_ for _ in ()).throw(RuntimeError("unknown variable: GREENLIGHT_SUBSCRIPTION")))
    (home / "claude-sessions").mkdir()
    for pid, s, sid, at in ((1, "mc-aaaa0001", "old-sid", 1), (2, "mc-aaaa0001", "new-sid", 2), (3, "other", "x", 3)):
        (home / "claude-sessions" / f"{pid}.json").write_text(json.dumps(
            {"sessionId": sid, "kind": "interactive", "tmux": f"{s}:@1.%1", "updatedAt": at}))
    pm = ab._path_map(["/w"])
    ps = [pane("mc-aaaa0001", "/w/sub", "claude"), pane("mc-aaaa0002", "/w", "zsh", "%2"),  # a quit agent: its shell
          pane("mc-aaaa0003", "/elsewhere", "claude", "%3"), pane("gl-x", "/w", "claude", "%4")]  # not a worktree; not ours
    assert ab._live(ps, pm, {}) == {"mc-aaaa0001": {"path": "/w", "cwd": "/w/sub", "harness": "claude", "sid": "new-sid"}}


def test_session_records_follow_a_moved_claude_folder(tmp_path):
    """Where CLAUDE_CONFIG_DIR says, else ~/.claude: with no record found, a revived Claude gets --continue, which can pick another session."""
    code = "import sys; sys.path.insert(0, sys.argv[1]); import ade_basement; print(ade_basement.CLAUDE_SESSIONS)"
    for moved, want in ((str(tmp_path / "work"), tmp_path / "work" / "sessions"), ("", Path.home() / ".claude" / "sessions")):
        env = {**os.environ, "CLAUDE_CONFIG_DIR": moved, "GREENLIGHT_HOME": str(tmp_path / "gl")}
        out = subprocess.run([sys.executable, "-c", code, str(ROOT / "scripts")], env=env, capture_output=True, text=True, check=True).stdout
        assert out.strip() == str(want)


def test_configured_claude_launch_and_revive_keep_subscription_and_sid(home, monkeypatch, tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    config = tmp_path / "claude-a"
    (config / "sessions").mkdir(parents=True)
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"claude": {"subscriptions": [
        {"id": "a", "config_dir": str(config)},
    ]}})
    spawned = []
    monkeypatch.setattr(ab, "_spawn", lambda *args, **kw: spawned.append((args, kw)))
    monkeypatch.setattr(ab, "tmux", lambda *args: "%1" if args[0] == "display-message" else "")
    ab.launch(str(worktree), "claude", "hi")
    assert spawned[0][1]["extra_env"] == {"CLAUDE_CONFIG_DIR": str(config), "GREENLIGHT_SUBSCRIPTION": "a"}
    session = spawned[0][0][0]
    (config / "sessions" / "1.json").write_text(json.dumps({
        "sessionId": "exact-sid", "kind": "interactive", "tmux": f"{session}:@1.%1", "updatedAt": 1,
    }))
    monkeypatch.setattr(ab, "tmux", lambda *args: "GREENLIGHT_SUBSCRIPTION=a" if args[0] == "show-environment" else "")
    live = ab._live([pane(session, str(worktree), "claude")], ab._path_map([str(worktree)]), {})
    assert live[session]["sid"] == "exact-sid" and live[session]["subscription"] == "a"
    assert ab._revive_order({session: live[session]})[0][1] == live[session]


def test_live_mixed_providers_and_removed_profile(home, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {
        "claude": {"subscriptions": [{"id": "personal", "config_dir": str(home)}]},
        "codex": {"subscriptions": [{"id": "team", "home": str(home / "team")}]},
    })
    profiles = {"mc-aaaa0001": "personal", "mc-aaaa0002": "team", "mc-aaaa0003": "removed"}
    monkeypatch.setattr(ab, "tmux", lambda cmd, flag, name, var: f"{var}={profiles[name]}")
    (home / "sessions").mkdir()
    (home / "sessions" / "1.json").write_text(json.dumps({
        "sessionId": "exact-sid", "kind": "interactive", "tmux": "mc-aaaa0001:@1.%2",
    }))
    panes = [pane("mc-aaaa0002", "/b", "codex"), pane("mc-aaaa0001", "/a", "claude", "%2"),
             pane("mc-aaaa0003", "/c", "claude", "%3")]
    live = ab._live(panes, ab._path_map(["/a", "/b", "/c"]), {})
    assert {s: a["subscription"] for s, a in live.items()} == profiles
    assert {s: a["sid"] for s, a in live.items() if "sid" in a} == {"mc-aaaa0001": "exact-sid"}


def test_revive_keeps_two_subscription_sessions_in_same_folder(home):
    agents = {f"mc-aaaa000{i}": {"path": "/w", "cwd": "/w", "harness": "claude", "subscription": sub}
              for i, sub in ((1, "a"), (2, "b"))}
    assert [a["subscription"] for _, a in ab._revive_order(agents)] == ["a", "b"]


@pytest.mark.parametrize("error", [RuntimeError("lookup failed"), subprocess.TimeoutExpired("tmux", 20)])
def test_incomplete_profile_scan_keeps_last_record(home, monkeypatch, error):
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"claude": {"subscriptions": [{"id": "a", "config_dir": str(home)}]}})
    monkeypatch.setattr(ab, "_server_start", lambda: 100)
    session = "mc-aaaa0001"
    record = {"server": 100, "agents": {session: {"path": "/w", "harness": "claude", "subscription": "a"}}}
    ab._save_json_0600(ab._revive_file(), record)
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {})  # the live profile was removed from Settings

    def lookup(cmd, flag, name, var):
        if name == session:
            raise error
        return f"{var}=b"

    monkeypatch.setattr(ab, "tmux", lookup)
    other = "mc-aaaa0002"
    ab._note_live(100, [pane(session, "/w", "claude"), pane(other, "/b", "codex", "%2")], ab._path_map(["/w", "/b"]), {})
    record["agents"][other] = {"path": "/b", "cwd": "/b", "harness": "codex", "subscription": "b"}
    assert json.loads(ab._revive_file().read_text()) == record
    assert ab.session_subscription(session) is None


@pytest.mark.parametrize("invalid", [{"subscription": []}, {"subscription": ""}, {"harness": {}}])
def test_malformed_profile_cannot_block_other_revivals(home, invalid):
    good = {"path": "/w", "harness": "claude", "subscription": "a"}
    agents = {"mc-aaaa0001": {**good, **invalid}, "mc-aaaa0002": good}
    ordered = dict(ab._revive_order(agents))
    assert ordered["mc-aaaa0002"] == good
    assert ab._revive_one("mc-aaaa0001", ordered["mc-aaaa0001"], []) == "gone"


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_respawn_keeps_profile_visible_to_next_scan(home, monkeypatch):
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-profile-{os.getpid()}")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"claude": {"subscriptions": [{"id": "a", "config_dir": str(home)}]}})
    session = "mc-aaaa0001"
    try:
        ab.tmux("new-session", "-d", "-s", session, "-c", str(home))
        ab._spawn(session, str(home), "claude", ["sleep", "60"], respawn=True,
                  extra_env={"GREENLIGHT_SUBSCRIPTION": "a", "CLAUDE_CONFIG_DIR": str(home)})
        assert ab.session_subscription(session) == "a"
        live = ab._live([pane(session, str(home), "claude")], ab._path_map([str(home)]), {})
        assert live[session]["subscription"] == "a"
        with pytest.raises(RuntimeError, match="another subscription"):
            ab._spawn(session, str(home), "claude", ["sleep", "60"], respawn=True)
        assert ab.session_subscription(session, strict=True) == "a"
    finally:
        subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)


def test_note_live_never_overwrites_a_newer_or_dead_server(home, monkeypatch):
    live_agents = {"mc-aaaa0001": {"path": "/w", "harness": "claude"}}
    monkeypatch.setattr(ab, "_live", lambda ps, pm, recs: live_agents)
    server = [100]
    monkeypatch.setattr(ab, "_server_start", lambda: server[0])
    ab._note_live(100, [], {}, {})
    assert json.loads(ab._revive_file().read_text()) == {"server": 100, "agents": live_agents}
    # Mid-scan server death or restart: empty panes must not wipe server 100's agents
    live_agents = {}
    server[0] = None
    ab._note_live(100, [], {}, {})
    assert json.loads(ab._revive_file().read_text()) == {"server": 100, "agents": {"mc-aaaa0001": {"path": "/w", "harness": "claude"}}}
    server[0] = 200
    ab._note_live(100, [], {}, {})
    assert json.loads(ab._revive_file().read_text()) == {"server": 100, "agents": {"mc-aaaa0001": {"path": "/w", "harness": "claude"}}}
    # Same live server with user-closed agents: clears agents to {}
    server[0] = 100
    ab._note_live(100, [], {}, {})
    assert json.loads(ab._revive_file().read_text()) == {"server": 100, "agents": {}}
    # Newer server record already on disk: late scan from server 100 never overwrites it (server 200 runs now)
    live_agents = {"mc-aaaa0001": {"path": "/w", "harness": "claude"}}
    ab._save_json_0600(ab._revive_file(), {"server": 200, "agents": {}})
    server[0] = 200
    ab._note_live(100, [], {}, {})  # a scan that listed the old server's panes, finishing late
    assert json.loads(ab._revive_file().read_text()) == {"server": 200, "agents": {}}
    # The same record while server 100 runs: a clock that went back across a reboot. Recorded, never skipped for good
    server[0] = 100
    assert ab.revive() == 100  # nothing to revive: the record has no agents
    ab._note_live(100, [], {}, {})
    assert json.loads(ab._revive_file().read_text()) == {"server": 100, "agents": live_agents}
    ab._save_json_0600(ab._revive_file(), {"server": 200, "agents": {}})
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
    monkeypatch.setattr(ab, "_spawn", lambda s, path, agent, argv, respawn=False, **k: spawned.append((s, path, argv, respawn)))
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
    monkeypatch.setattr(ab, "_spawn", lambda sess, path, agent, argv, respawn=False, **k: spawned.append((sess, path, agent)))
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


def test_revive_aborts_before_spawn_when_home_cannot_write(home, monkeypatch, tmp_path):
    """When .revive.lock already exists (as after _note_live) and GREENLIGHT_HOME is read-only or full, revive()
    propagates OSError before spawning so worktrees() aborts cleanly instead of re-spawning on every scan."""
    import errno

    w = (tmp_path / "w").resolve()
    w.mkdir()
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    ab.REPOS.write_text(json.dumps([str(w)]))
    s = "mc-aaaa0001"
    saved = {"server": 100, "agents": {s: {"path": str(w), "cwd": str(w), "harness": "claude"}}}
    (ab._revive_file().with_name(ab._revive_file().name + ".lock")).write_text("")  # already exists once _note_live ran
    ab._write_json_0600(ab._revive_file(), saved)
    spawned = []
    monkeypatch.setattr(ab, "_server_start", lambda: 200)
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [])
    monkeypatch.setattr(ab, "_spawn", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})

    # 1. Full disk (ENOSPC) on temp-file creation: open(".revive.lock", "a") succeeds, _write_json_0600 raises
    real_open = os.open

    def enospc_open(path, flags, mode=0o777):
        if str(path).endswith(".tmp"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", enospc_open)
    with pytest.raises(OSError):
        ab.revive()
    assert spawned == []
    assert json.loads(ab._revive_file().read_text()) == saved
    ab.worktrees()
    ab.worktrees()
    assert spawned == []
    assert json.loads(ab._revive_file().read_text()) == saved
    monkeypatch.setattr(os, "open", real_open)

    # 2. Read-only GREENLIGHT_HOME (0500) with writable .revive.lock (skip chmod check only if root)
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        home.chmod(0o500)
        try:
            with pytest.raises(OSError):
                ab.revive()
            ab.worktrees()
            ab.worktrees()
            assert spawned == []
            assert json.loads(ab._revive_file().read_text()) == saved
        finally:
            home.chmod(0o700)

    # Once writable again, worktrees() revives exactly once
    ab.worktrees()
    assert len(spawned) == 1
    assert json.loads(ab._revive_file().read_text()) == {"server": 200, "agents": {}}
    ab.worktrees()
    assert len(spawned) == 1


def test_worktrees_mid_scan_server_death_preserves_revive_record(home, monkeypatch, tmp_path):
    """If tmux dies (or dies and restarts) between revive() and panes() inside worktrees(), _note_live() must not
    overwrite revive.<socket>.json with empty agents; if the same server stays alive with no agents, it does clear."""
    w = (tmp_path / "w").resolve()
    w.mkdir()
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    ab.REPOS.write_text(json.dumps([str(w)]))
    s = "mc-aaaa0001"
    saved = {"server": 100, "agents": {s: {"path": str(w), "cwd": str(w), "harness": "claude"}}}
    ab._write_json_0600(ab._revive_file(), saved)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})

    # Server 100 is alive for revive(), then dies before panes() returns []
    server = [100]
    monkeypatch.setattr(ab, "_server_start", lambda: server[0])

    def panes_after_death(cmd=False):
        server[0] = None
        return []

    monkeypatch.setattr(ab, "panes", panes_after_death)
    ab.worktrees()
    assert json.loads(ab._revive_file().read_text()) == saved

    # Server 100 is alive for revive(), then dies and restarts as server 200 with a bare shell before panes()
    server[0] = 100

    def panes_after_restart(cmd=False):
        server[0] = 200
        return [pane(s, str(w), "zsh")]

    monkeypatch.setattr(ab, "panes", panes_after_restart)
    ab.worktrees()
    assert json.loads(ab._revive_file().read_text()) == saved

    # Next scan on server 200 revives the preserved agent
    spawned = []
    monkeypatch.setattr(ab, "_spawn", lambda sess, path, agent, argv, respawn=False, **k: spawned.append((sess, respawn)))
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [pane(s, str(w), "zsh")])
    ab.worktrees()
    assert spawned == [(s, True)]

    # Live server 200 where user legitimately closed all agents (e.g. only gl-warm-* standby remains): clears agents
    ab._write_json_0600(ab._revive_file(), {"server": 200, "agents": {s: {"path": str(w), "cwd": str(w), "harness": "claude"}}})
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [])
    ab.worktrees()
    assert json.loads(ab._revive_file().read_text()) == {"server": 200, "agents": {}}


def test_revive_rechecks_server_start_inside_lock(home, monkeypatch, tmp_path):
    """A scan waiting on _revive_lock() refreshes _server_start() after acquiring it so it never treats a sibling
    scan's newly revived server as dead using a stale pre-lock timestamp."""
    s = "mc-aaaa0001"
    w = str(tmp_path)
    ab._write_json_0600(ab._revive_file(), {"server": 100, "agents": {s: {"path": w, "harness": "claude"}}})
    new_rec = {"server": 200, "agents": {s: {"path": w, "harness": "claude"}}}
    starts = iter([None, 200])
    monkeypatch.setattr(ab, "_server_start", lambda: next(starts))

    @ab.contextlib.contextmanager
    def sibling_revived_while_waiting():
        ab._write_json_0600(ab._revive_file(), new_rec)
        yield

    monkeypatch.setattr(ab, "_revive_lock", sibling_revived_while_waiting)
    monkeypatch.setattr(ab, "_spawn", lambda *a, **k: pytest.fail("stale pre-lock start triggered duplicate revive"))
    assert ab.revive() == 200
    assert json.loads(ab._revive_file().read_text()) == new_rec


def _wait_cmd(session, want, secs=20):
    end = time.time() + secs
    while time.time() < end:
        got = [p["cmd"] for p in ab.panes() if p["session"] == session]
        if got == [want]:
            return
        time.sleep(0.2)
    pytest.fail(f"{session} runs {got}, not {want}")


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_a_pane_still_starting_is_in_the_folder_it_was_started_in(home, monkeypatch, tmp_path):
    """Between fork and exec tmux gives a new pane no folder, or its server's: the scan after a revive missed the agent."""
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-panecwd-{os.getpid()}")
    w = tmp_path.resolve() / "w"
    w.mkdir()

    def cwd_of(session, want):
        end = time.time() + 10
        while (got := {p["session"]: p["cwd"] for p in ab.panes()}.get(session)) != want and time.time() < end:
            time.sleep(0.05)
        return got

    def shows(session, fmt, want):
        end = time.time() + 10
        while (got := ab.tmux("display-message", "-p", "-t", session, fmt).strip()) != want and time.time() < end:
            time.sleep(0.05)
        assert got == want, f"{session}: {fmt}"

    def start(session, command):
        ab.tmux("new-session", "-d", "-s", session, "-c", str(w), command)

    try:
        start("moved", "cd / && exec sleep 300")
        assert cwd_of("moved", "/") == "/", "a running pane: where it is now"
        start("client", f"cd / && TMUX= exec tmux -L {ab.TMUX_SOCKET} attach -t moved")
        shows("client", "#{pane_current_command} #{alternate_on}", "tmux 1")
        assert cwd_of("client", "/") == "/", "a tmux client of its own: where it is now"
        start("waits", "cd / && echo && exec tmux wait-for never")
        shows("waits", "#{pane_current_command} #{cursor_y}", "tmux 1")
        assert cwd_of("waits", "/") == "/", "a tmux command of its own: where it is now"
        ab.tmux("set-option", "-g", "remain-on-exit", "on")
        start("dead", "exit 0")
        shows("dead", "#{pane_dead} #{pane_current_path}", "1")
        assert cwd_of("dead", "") == "", "a dead pane is nowhere"
        if sys.platform == "linux" and shutil.which("bash"):  # macOS reads the name from the executable, not argv[0]
            start("forked", "cd / && exec bash -c 'exec -a tmux sleep 300'")
            shows("forked", "#{pane_current_command} #{pane_current_path}", "tmux /")
            assert cwd_of("forked", str(w)) == str(w), "not exec'd yet: the server's folder"
        if sys.platform == "linux" and os.geteuid():  # PR_SET_DUMPABLE 0 hides a live process's folder, except from root
            hide = "import ctypes, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); time.sleep(300)"
            start("none", f"exec {shlex.quote(sys.executable)} -c {shlex.quote(hide)}")
            shows("none", "#{pane_dead} #{pane_current_path}", "0")
            assert cwd_of("none", str(w)) == str(w), "no folder yet"
    finally:
        subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)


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
            assert [(a["agentType"], a["state"], a["session"]) for a in ws[0]["agents"]] == [("claude", "working", s)], ab.panes()
            _wait_cmd(s, "sleep")
            assert [p["session"] for p in ab.panes()] == [s]
            ab.worktrees()
            assert [p["session"] for p in ab.panes()] == [s]
            kill()
            time.sleep(1.1)
    finally:
        kill()


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_real_tmux_mid_scan_death_and_readonly_home(home, monkeypatch, tmp_path):
    """Real tmux: a kill-server between revive() and panes() preserves revive.<socket>.json, a read-only HOME with
    an existing .revive.lock prevents any spawns across scans, and restoring write access revives once."""
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-revive-race-{os.getpid()}")
    monkeypatch.setenv("SHELL", "/bin/sh")
    w = tmp_path.resolve() / "w"
    w.mkdir()
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    ab.REPOS.write_text(json.dumps([str(w)]))
    monkeypatch.setitem(ab.last_agent.CMDS, "claude", {"sleep"})
    monkeypatch.setattr(ab.harness, "revive", lambda name, cwd, sid=None, launched=True: ["sleep", "301"])
    kill = lambda: subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)  # noqa: E731
    s = "mc-aaaa0001"
    try:
        ab.tmux("new-session", "-d", "-s", s, "-c", str(w), "exec sleep 300")
        _wait_cmd(s, "sleep")
        ab.last_agent.note({str(w): ("claude", s, int(time.time() * 1000))}, force=True)
        ab.worktrees()
        recorded = json.loads(ab._revive_file().read_text())
        assert recorded["agents"] == {s: {"path": str(w), "cwd": str(w), "harness": "claude"}}
        assert (ab._revive_file().with_name(ab._revive_file().name + ".lock")).exists()

        # Kill the real tmux server mid-scan right before panes() runs
        orig_panes = ab.panes
        killed_once = [False]

        def kill_then_panes(cmd=False):
            if not killed_once[0]:
                killed_once[0] = True
                kill()
            return orig_panes(cmd=cmd)

        monkeypatch.setattr(ab, "panes", kill_then_panes)
        ab.worktrees()
        monkeypatch.setattr(ab, "panes", orig_panes)
        assert json.loads(ab._revive_file().read_text()) == recorded

        time.sleep(1.1)
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            home.chmod(0o500)
            try:
                ab.worktrees()
                ab.worktrees()
                assert ab.panes() == []
                assert json.loads(ab._revive_file().read_text()) == recorded
            finally:
                home.chmod(0o700)

        ab.worktrees()
        _wait_cmd(s, "sleep")
        assert [p["session"] for p in ab.panes()] == [s]
    finally:
        kill()


def test_revive_rechecks_the_tab_right_before_spawning(home, monkeypatch, tmp_path):
    """The reopened tab is checked again just before respawn-pane -k: you may have started using it during the earlier
    agents' process checks, and the scan's snapshot still shows its bare shell."""
    s = "mc-aaaa0001"
    ab._save_json_0600(ab._revive_file(), {"server": 100, "agents": {s: {"path": str(tmp_path), "harness": "claude"}}})
    monkeypatch.setattr(ab, "_server_start", lambda: 200)
    calls = []

    def panes(cmd=False):  # revive()'s snapshot: a bare shell; every later read: you typed `vim notes` in it
        calls.append(1)
        return [pane(s, str(tmp_path), "-zsh" if len(calls) == 1 else "vim")]

    monkeypatch.setattr(ab, "panes", panes)
    monkeypatch.setattr(ab, "_spawn", lambda *a, **k: pytest.fail("respawned over the tab you started using"))
    events = []
    monkeypatch.setattr(ab.diag, "event", lambda kind, **f: events.append(f["did"]))
    ab.revive()
    assert events == ["busy"] and len(calls) >= 2


def test_revive_takes_the_tab_the_app_reopened_mid_revive(home, monkeypatch, tmp_path):
    """The app's `new-session -A` takes the name between revive's checks and its new-session: tmux says duplicate session,
    and the agent goes into that bare shell instead of being lost with did=fail."""
    s = "mc-aaaa0001"
    ab._save_json_0600(ab._revive_file(), {"server": 100, "agents": {s: {"path": str(tmp_path), "harness": "claude"}}})
    monkeypatch.setattr(ab, "_server_start", lambda: 200)
    app_tab = []
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [pane(s, str(tmp_path), "zsh")] if app_tab else [])
    spawned = []

    def spawn(sess, path, agent, argv, respawn=False, env_path=None):
        if not respawn and not spawned:
            app_tab.append(1)  # the app won the race
            spawned.append(("new", sess))
            raise RuntimeError(f"tmux new-session: duplicate session: {sess}")
        spawned.append(("respawn" if respawn else "new", sess))

    monkeypatch.setattr(ab, "_spawn", spawn)
    events = []
    monkeypatch.setattr(ab.diag, "event", lambda kind, **f: events.append(f["did"]))
    ab.revive()
    assert spawned == [("new", s), ("respawn", s)] and events == ["respawn"]


def test_revive_resumes_one_continue_per_folder_and_harness(home, monkeypatch, tmp_path):
    """Two codex agents in one worktree have no session id: both would run `codex resume --last` and land on the same
    conversation. Only the one last_agent saw last comes back (did=dup for the other); Claudes with ids all come back."""
    w = tmp_path.resolve()
    ab._save_json_0600(ab._revive_file(), {"server": 100, "agents": {
        "mc-aaaa0001": {"path": str(w), "harness": "codex"},  # an older worker, idle
        "mc-aaaa0002": {"path": str(w), "cwd": str(w), "harness": "codex"},  # the newest one
        "mc-aaaa0003": {"path": str(w), "harness": "claude", "sid": "sid-3"},
        "mc-aaaa0004": {"path": str(w), "harness": "claude", "sid": "sid-4"}}})
    ab.last_agent.note({str(w): ("codex", "mc-aaaa0002", int(time.time() * 1000))}, force=True)
    monkeypatch.setattr(ab, "_server_start", lambda: 200)
    monkeypatch.setattr(ab, "panes", lambda cmd=False: [])
    spawned, events = [], []
    monkeypatch.setattr(ab, "_spawn", lambda sess, path, agent, argv, respawn=False, **k: spawned.append(sess))
    monkeypatch.setattr(ab.diag, "event", lambda kind, **f: events.append((f["did"], f.get("harness"))))
    ab.revive()
    assert spawned == ["mc-aaaa0002", "mc-aaaa0003", "mc-aaaa0004"]
    assert sorted(events) == [("dup", "codex"), ("start", "claude"), ("start", "claude"), ("start", "codex")]


def test_spawn_takes_the_worktrees_isolation_env_from_a_subfolder(home, monkeypatch, tmp_path):
    """An agent revived in a folder inside its worktree runs there, with the worktree's isolation env (keyed by the
    worktree, not the folder)."""
    import web_env

    w = tmp_path.resolve()
    (w / "sub").mkdir()
    asked, argv = [], []
    monkeypatch.setattr(web_env, "workspace_env", lambda p: asked.append(p) or {"GREENLIGHT_WEB_PORT": "4100"})
    monkeypatch.setattr(ab, "tmux", lambda *a: argv.append(a) or "")
    ab._spawn("mc-aaaa0001", str(w / "sub"), "claude", ["claude"], respawn=True, env_path=str(w))
    assert asked == [str(w)]
    assert argv[-1][:5] == ("respawn-pane", "-k", "-t", "=mc-aaaa0001:", "-c") and argv[-1][5] == str(w / "sub")
    assert "GREENLIGHT_WEB_PORT=4100" in argv[-1]


def test_tmux_read_racing_a_dying_server_is_no_server(monkeypatch):
    """A list-panes that lands while the server exits ("server exited unexpectedly") reads as no server, like "no server
    running", so a scan racing a crash lists nothing instead of failing; a write still raises."""
    monkeypatch.setattr(ab.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "server exited unexpectedly\n"))
    assert ab.tmux("list-panes", "-a") == ""
    with pytest.raises(RuntimeError, match="server exited"):
        ab.tmux("kill-session", "-t", "x")


@pytest.mark.parametrize("kind", ["codex", "agy"])
def test_revive_exact_per_process_after_loss(home, tmp_path, monkeypatch, kind):
    """Two actual open session files in different processes in one working directory."""
    from contextlib import ExitStack

    cwd = str(tmp_path)
    server = [100]
    monkeypatch.setattr(ab, "_server_start", lambda: server[0])
    monkeypatch.setattr(ab, "panes", list)
    spawned = []
    monkeypatch.setattr(ab, "_spawn", lambda s, cwd, kind, argv, **kw: spawned.append((s, argv)))
    ps = []
    with ExitStack() as stack:
        for i in range(2):
            sid = f"conversation-{i}"
            if kind == "codex":
                f = tmp_path / f"rollout-{sid}.jsonl"
                f.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": cwd, "source": "cli", "id": sid}}))
            else:
                f = tmp_path / "presence" / f"{sid}.lock"
                f.parent.mkdir(exist_ok=True)
                f.touch()
            child = stack.enter_context(subprocess.Popen(["sleep", "30"], stdout=stack.enter_context(f.open("a"))))
            stack.callback(child.terminate)
            ps.append({**pane(f"mc-tab{i}", cwd, kind, f"%{i}"), "pid": str(child.pid)})
        ab._note_live(100, ps, ab._path_map([cwd]), {})
        rec = json.loads(ab._revive_file().read_text())
        assert [a["sid"] for a in rec["agents"].values()] == ["conversation-0", "conversation-1"]
    rec["agents"]["mc-dup"] = rec["agents"]["mc-tab0"]
    rec["agents"]["mc-missing"] = {"path": cwd, "harness": kind}
    rec["agents"]["mc-invalid"] = {"path": cwd, "harness": kind, "sid": "--bad"}
    ab._write_json_0600(ab._revive_file(), rec)
    server[0] = 200
    ab.revive()
    ab.revive()
    assert spawned == [(f"mc-tab{i}", harness.resume_cmd(kind, f"conversation-{i}")) for i in range(2)]


def test_codex_rollout_ignores_children_and_ambiguous_ids(home, tmp_path):
    files = [tmp_path / f"rollout-{i}.jsonl" for i in range(3)]
    for i, f in enumerate(files):
        f.write_text(json.dumps({"payload": {"source": "cli" if i else {"subagent": {}}, "id": str(i)}}))
    def scan():
        agents = {"s": {"harness": "codex"}}
        ab._identify_writers(agents, {"s": os.getpid()})
        return agents["s"]

    with files[0].open("a"), files[1].open():
        assert "sid" not in scan()
        with files[1].open("a"):
            assert scan()["sid"] == "1"
            with files[2].open("a"):
                assert scan()["sid"] is None


def test_codex_pane_command_preserves_older_clients(tmp_path):
    cli = tmp_path / "codex"
    cmd = [str(cli), "resume", "example"]
    for option in ("--old", "--no-daemon"):
        cli.write_text(f"#!/bin/sh\ntest \"$1\" = --help && echo '  {option}  Run locally'\n")
        cli.chmod(0o700)
        expected = [cmd[0], option, *cmd[1:]] if option == "--no-daemon" else cmd
        assert ab._pane_argv("codex", cmd) == expected
        assert ab._pane_argv("agy", cmd) == cmd


def test_retain_only_the_same_writer_after_a_failed_listing(home, monkeypatch):
    monkeypatch.setattr(ab, "_server_start", lambda: 10)
    p = {**pane("mc-demo", str(home), "agy"), "pid": str(os.getpid())}
    pm = ab._path_map([str(home)])
    lock = home / "presence" / "exact.lock"
    lock.parent.mkdir()
    with lock.open("w"):
        assert ab._note_live(10, [p], pm, {})["mc-demo"]["sid"] == "exact"
    monkeypatch.setattr(ab, "_writers", lambda pids: (_ for _ in ()).throw(OSError()))
    assert ab._note_live(10, [p], pm, {})["mc-demo"]["sid"] == "exact"
    p["pid"] = "99999999"
    assert "sid" not in ab._note_live(10, [p], pm, {})["mc-demo"]


def test_revive_reserves_only_valid_ids_and_effective_folders(home):
    a = {"path": str(home), "harness": "codex"}
    first, second = ({**a, "cwd": str(home / sub)} for sub in ("gone1", "gone2"))
    bad = {**a, "sid": "--bad"}
    assert ab._revive_order({"bad": bad, "one": first, "two": second}) == [
        ("bad", bad), ("one", first), ("two", None)]
    assert ab._revive_one("mc-demo", bad, []) == "invalid"


def test_lsof_writers_filter_readers_and_reset_access_per_file():
    lines = ["p10", "f1", "ar", "n/read", "f2", "au", "n/both", "f3", "n/unknown", "p20", "f1", "aw", "n/write"]
    assert list(ab._lsof_writers(lines)) == [(10, Path("/both")), (20, Path("/write"))]


def test_discovery_distinguishes_invalid_ambiguous_and_switched_writers(home, monkeypatch):
    monkeypatch.setattr(ab, "_server_start", lambda: 10)
    p = {**pane("mc-demo", str(home), "codex"), "pid": str(os.getpid())}
    pm = ab._path_map([str(home)])

    def scan():
        return ab._note_live(10, [p], pm, {})["mc-demo"]

    first, second = home / "rollout-a.jsonl", home / "rollout-b.jsonl"
    for sid in ("--bad", "first"):
        first.write_text(json.dumps({"payload": {"source": "cli", "id": sid}}))
        with first.open("a"):
            if sid == "--bad":
                assert ab._revive_one("mc-demo", scan(), []) == "invalid"
            else:
                assert scan()["sid"] == sid
    assert scan()["sid"] is None
    second.write_text(json.dumps({"payload": {"source": "cli", "id": "second"}}))
    with second.open("a"):
        assert scan()["sid"] == "second"
        with first.open("a"):
            assert scan()["sid"] is None
    monkeypatch.setattr(ab, "_writers", lambda pids: (_ for _ in ()).throw(OSError()))
    assert ab._revive_one("mc-demo", scan(), []) == "invalid"


@pytest.mark.parametrize("operation", ["open", *(["readlink"] if sys.platform.startswith("linux") else [])])  # /proc's links: Linux only
def test_session_lookup_io_error_keeps_the_same_writer(home, monkeypatch, operation):
    f = home / "rollout-current.jsonl"
    f.write_text(json.dumps({"payload": {"source": "cli", "id": "known"}}))
    monkeypatch.setattr(ab, "_server_start", lambda: 10)
    p = {**pane("mc-active", str(home), "codex"), "pid": str(os.getpid())}
    pm = ab._path_map([str(home)])
    original = getattr(Path, operation)

    def failed(path, *args, **kwargs):
        if path == f or (operation == "readlink" and path.parent == Path(f"/proc/{os.getpid()}/fd")):
            raise PermissionError()
        return original(path, *args, **kwargs)

    with f.open("a"):
        assert ab._note_live(10, [p], pm, {})["mc-active"]["sid"] == "known"
        monkeypatch.setattr(Path, operation, failed)
        assert ab._note_live(10, [p], pm, {})["mc-active"]["sid"] == "known"


def test_restore_paused_at_codex_update_before_writer_opens(home, monkeypatch):
    p = {**pane("mc-one", str(home), "codex"), "pid": "99999997"}
    pm = ab._path_map([str(home)])
    kids = {99999997: [(99999998, "00:01", "/bin/codex --no-daemon resume original --model demo")]}
    monkeypatch.setattr(ab, "_kids", lambda: kids)
    assert "sid" not in ab._live([p], pm, {})["mc-one"]
    p["updating"] = True
    assert ab._live([p], pm, {})["mc-one"]["sid"] == "original"
    kids[99999997] = [(99999998, "00:01", "/bin/codex resume --last")]
    assert ab._live([p], pm, {})["mc-one"]["sid"] is None


@pytest.mark.parametrize(
    "exc",
    [subprocess.TimeoutExpired(["ps"], 10), OSError("ps exited 1")],
    ids=["timeout", "oserror"],
)
def test_updating_codex_reuses_kids_snapshot_and_retains_sid_on_failure(home, monkeypatch, exc):
    """_live reuses _identify_writers' ps snapshot for _updating_sid and retains prior sid on transient failures."""
    monkeypatch.setattr(ab, "_server_start", lambda: 10)
    monkeypatch.setattr(ab, "_KIDS", ab._KIDS_INIT)
    monkeypatch.setattr(ab.external, "TTL", 0)
    p = {**pane("mc-one", str(home), "codex"), "pid": "99999997", "updating": True}
    pm = ab._path_map([str(home)])
    kids = {99999997: [(99999998, "00:01", "/bin/codex --no-daemon resume original --model demo")]}
    ps_mock = mock.Mock(return_value=kids)
    monkeypatch.setattr(ab.external, "ps_kids", ps_mock)
    monkeypatch.setattr(ab, "_writers", lambda owners: [])

    # Single ps snapshot per scan even when external.TTL == 0
    saved = ab._note_live(10, [p], pm, {})
    assert saved["mc-one"]["sid"] == "original"
    assert ps_mock.call_count == 1

    # If _writers fails during an update scan, _live still reuses the kids snapshot without a second ps call
    monkeypatch.setattr(ab, "_writers", mock.Mock(side_effect=exc))
    after_writers_err = ab._note_live(10, [p], pm, {})
    assert after_writers_err["mc-one"]["sid"] == "original"
    assert ps_mock.call_count == 2

    # If _updating_sid itself has to query _kids() and hits TimeoutExpired/OSError, prior retained sid is preserved
    def fake_identify(agents, roots):
        for s in roots:
            agents[s]["pids"] = list(saved[s]["pids"])
        return None

    monkeypatch.setattr(ab, "_identify_writers", fake_identify)
    monkeypatch.setattr(ab.external, "ps_kids", mock.Mock(side_effect=exc))
    retained_after_ps = ab._note_live(10, [p], pm, {})
    assert retained_after_ps["mc-one"]["sid"] == "original"
    assert retained_after_ps["mc-one"].get("lookup_failed") is True
    on_disk = json.loads(ab._revive_file().read_text())
    assert on_disk["agents"]["mc-one"]["sid"] == "original"


@pytest.mark.parametrize("both", [True, False])
def test_partial_read_never_picks_the_other_writer(home, monkeypatch, both):
    monkeypatch.setattr(ab, "_server_start", lambda: 10)
    p = {**pane("mc-active", str(home), "codex"), "pid": str(os.getpid())}
    pm = ab._path_map([str(home)])
    first, second = home / "rollout-a.jsonl", home / "rollout-b.jsonl"
    for f in (first, second):
        f.write_text(json.dumps({"payload": {"source": "cli", "id": f.stem}}))

    def scan():
        return ab._note_live(10, [p], pm, {})["mc-active"]["sid"]

    original = Path.open

    def unreadable(path, *args, **kwargs):
        if path == second and args == ("rb",):
            raise PermissionError()
        return original(path, *args, **kwargs)

    with first.open("a") as a:
        assert scan() == first.stem
        if not both:
            a.close()
        with second.open("a"):
            if both:
                assert scan() is None
            monkeypatch.setattr(Path, "open", unreadable)
            assert scan() is None
            assert scan() is None
