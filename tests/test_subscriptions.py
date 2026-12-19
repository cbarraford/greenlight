"""Subscriptions end to end: a second login's sessions are read and resumed, its macOS Keychain item is found, the
default directory launches as the CLI's own default, and a config.json mistake is one line."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import ade_basement as ab
import ade_common
import agent_sessions
import chat_norm
import chief_perms
import cleanup
import dash
import greenlight
import harness
import harness_limits
import last_agent
import subscriptions
import usage

ROOT = Path(__file__).resolve().parent.parent
QUESTION = "The parser works.\n\nShould I store the timeout in milliseconds or seconds?"
OLD, NEW, CX = ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333")


@pytest.fixture
def logins(gl_home, tmp_path, monkeypatch):
    """~/.claude and ~/.codex as Work, a second directory each as Personal."""
    home = tmp_path.resolve() / "user"
    for d in (".claude", ".claude-two", ".codex", ".codex-two"):
        (home / d).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {
        "claude": {"subscriptions": [{"id": "work", "config_dir": "~/.claude"}, {"id": "personal", "config_dir": "~/.claude-two"}]},
        "codex": {"subscriptions": [{"id": "work", "home": "~/.codex"}, {"id": "personal", "home": "~/.codex-two"}]},
    })
    (gl_home / "imported.json").write_text("{}")
    return home


def _stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))


def claude_session(root, path, sid, said, at):
    d = root / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(path))
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    f.write_text("".join(json.dumps(row) + "\n" for row in (
        {"type": "user", "timestamp": _stamp(at), "message": {"role": "user", "content": "go"}},
        {"type": "assistant", "timestamp": _stamp(at), "message": {"role": "assistant", "content": [{"type": "text", "text": said}]}})))
    os.utime(f, (at, at))
    return f


def test_a_second_claude_login_s_sessions_are_read_and_resumed_there(logins, tmp_path, monkeypatch):
    """A workspace that moved from Work to Personal: every reader takes Personal's newer session, and its directory goes along."""
    w, now = tmp_path.resolve() / "w", time.time()
    w.mkdir()
    old = claude_session(logins / ".claude", w, OLD, "Work's old reply.", now - 600)
    new = claude_session(logins / ".claude-two", w, NEW, QUESTION, now)
    assert ade_common.claude_projects() == [logins / ".claude" / "projects", logins / ".claude-two" / "projects"]
    assert ade_common.claude_turn(str(w)) == (None, QUESTION)
    assert dash.transcript_files(str(w)) == [(new, "claude"), (old, "claude")]
    assert cleanup.last_turn_ms(str(w)) == int(now) * 1000
    sub = new.with_suffix("") / "subagents" / "workflows" / "run" / "a.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(json.dumps({"type": "assistant", "timestamp": _stamp(now + 60)}) + "\n")
    assert cleanup.last_turn_ms(str(w)) == int(now + 60) * 1000, "a second login's workflow agents count too"

    puck = {"path": str(w), "agent": {"type": "claude", "state": "done"}}
    agent_sessions.add_sessions([puck], [(str(w), None)])
    assert (puck["agent"]["session_id"], puck["agent"]["session_home"]) == (NEW, str(logins / ".claude-two"))
    assert str(logins / ".claude-two" / "projects") in chief_perms.profile([])["permissions"]["additionalDirectories"]

    last_agent.note({str(w): ("claude", "mc-gone", int(now * 1000))}, force=True)
    assert dash.tree_session(str(w))["session"]["home"] == str(logins / ".claude-two"), "the sidebar card's Connect"
    # the closed agent's row, in the page and the sidebar: `claude --continue` runs where that session is
    monkeypatch.setattr(dash, "created", lambda path: None)
    row = {"path": str(w)}
    dash.add_resume([row], [(str(w), None)], frame=SimpleNamespace(tmux=([], None, True)))
    assert (row["resume"]["harness"], row["resume"]["home"]) == ("claude", str(logins / ".claude-two"))

    os.utime(old, (now + 100, now + 100))  # back on Work, the CLI's default login: asked for, never by name
    puck = {"path": str(w), "agent": {"type": "claude", "state": "done"}}
    agent_sessions.add_sessions([puck], [(str(w), None)])
    assert puck["agent"]["session_id"] == OLD and puck["agent"]["session_home"] == "~"
    dash.add_resume([row], [(str(w), None)], frame=SimpleNamespace(tmux=([], None, True)))
    assert row["resume"]["home"] == "~"
    del greenlight.CONFIG["harnesses"]["claude"]["subscriptions"]  # one login: the command stays plain, and no tmux session is asked
    dash.add_resume([row], [(str(w), None)], frame=SimpleNamespace(tmux=([], None, True)))
    assert row["resume"]["harness"] == "claude" and "home" not in row["resume"]
    monkeypatch.setattr(ab, "tmux", lambda *a: pytest.fail("asked tmux"))
    assert ab.session_home("mc-tab1", "claude") is None


def test_a_second_codex_login_s_rollouts_are_read(logins, tmp_path):
    w, day = tmp_path.resolve() / "w", logins / ".codex-two" / "sessions" / time.strftime("%Y/%m/%d")
    w.mkdir()
    day.mkdir(parents=True)
    rollout = day / f"rollout-2026-12-12T00-00-00-{CX}.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": CX, "cwd": str(w)}}) + "\n" + json.dumps(
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"total_tokens": 1200}, "model_context_window": 9000,
                                                                         "total_token_usage": {"input_tokens": 1000, "output_tokens": 200}}}}) + "\n")
    assert dash.transcript_files(str(w)) == [(rollout, "codex")]
    puck = {"path": str(w), "agent": {"type": "codex", "state": "done"}}
    agent_sessions.add_sessions([puck], [(str(w), None)])
    assert (puck["agent"]["session_id"], puck["agent"]["session_home"]) == (CX, str(logins / ".codex-two"))
    assert chat_norm.codex_usage(CX) == (1200, 9000)
    assert chat_norm.codex_base(CX) == (1000, 200)
    assert str(logins / ".codex-two" / "sessions") in chief_perms.profile([])["permissions"]["additionalDirectories"]


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_real_tmux_scan_quotes_the_second_login_s_question(logins, tmp_path, monkeypatch):
    """A real session launched under Personal: the scan gives its closing question, as it would for the default login."""
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-subs-{os.getpid()}")
    monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setitem(ab.last_agent.CMDS, "claude", {"sleep"})  # `sleep` stands in for claude, as in test_revive.py
    monkeypatch.setattr(ab.harness, "interactive", lambda *a, **kw: ["sleep", "300"])
    monkeypatch.setattr(ab, "state", lambda *a, **kw: "done")
    w = tmp_path.resolve() / "w"
    subprocess.run(["git", "init", "-q", str(w)], check=True)
    ab.REPOS.write_text(json.dumps([str(w)]))
    try:
        launched = ab.launch(str(w), "claude", "go", subscription="personal")["terminal"]["session"]
        assert ab.tmux("show-environment", "-t", launched, "CLAUDE_CONFIG_DIR").strip() == f"CLAUDE_CONFIG_DIR={logins / '.claude-two'}"
        claude_session(logins / ".claude-two", w, NEW, QUESTION, time.time() + 5)
        deadline, said = time.monotonic() + 10, None
        while not said and time.monotonic() < deadline:
            ab.last_agent.note({str(w): ("claude", launched, int(time.time() * 1000) - 600_000)}, force=True)  # past its starting window
            said = next((a.get("said") for ws in ab.worktrees() for a in ws["agents"]), None)
            time.sleep(0.2)
        assert said == QUESTION
        # Work's own agent answered in this workspace since: it never speaks for Personal's pane
        claude_session(logins / ".claude", w, OLD, "Work's newer reply.", time.time() + 60)
        assert [a.get("said") for ws in ab.worktrees() for a in ws["agents"]] == [QUESTION]
        picker = {"type": "tool_use", "id": "q", "name": "AskUserQuestion", "input": {"questions": [{"question": "Drop the old table?"}]}}
        f = claude_session(logins / ".claude", w, OLD, "", time.time())
        f.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [picker]}}) + "\n")
        os.utime(f, (time.time() + 60,) * 2)
        assert ade_common.claude_ask(str(w), ["Drop the old table?"])["text"] == "Drop the old table?"
        pane = next(p for p in ab.panes(cmd=True) if p["session"] == launched)
        with monkeypatch.context() as m:
            m.setattr(ab, "screen", lambda handle: ["Drop the old table?"])
            m.setattr(ab, "_state", lambda *a, **kw: ("waiting", False))
            assert ab._pane_agent_status(pane, str(w), {str(w): {"harness": "claude", "session": launched, "used": 0}}, int(time.time() * 1000))[:3] == (
                "claude", "waiting", None), "nor does its picker"
        # a login since removed from config.json: its pane still reads its own directory, never another login's
        listed = greenlight.CONFIG["harnesses"]["claude"]["subscriptions"]
        greenlight.CONFIG["harnesses"]["claude"]["subscriptions"] = [listed[0], {"id": "third", "config_dir": "~/.claude-3"}]
        assert ab._claude_home(launched) == str(logins / ".claude-two")
        # config.json broken while agents run: the listing goes on, and the record for revival stands
        greenlight.CONFIG["harnesses"]["claude"]["subscriptions"] = "x"
        before = ab._revive_file().read_text()
        with pytest.raises(subscriptions.ConfigError):  # _note_live's caller keeps the last record
            ab._live([{"session": "mc-tab9", "cwd": str(w), "cmd": "sleep", "title": "✳ Claude Code"}], ab._path_map([str(w)]), {})
        assert [ws["path"] for ws in ab.worktrees()] == [str(w)] and ab._revive_file().read_text() == before and launched in before
    finally:
        subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_real_tmux_tabs_you_opened_belong_to_their_login(logins, tmp_path, monkeypatch):
    """Tabs with no launch marker: Claude's own record says whose each is, Codex's comes from Connect (terminal.html inLogin)."""
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-subt-{os.getpid()}")
    monkeypatch.setattr(ab, "CLAUDE_SESSIONS", logins / ".claude" / "sessions")
    for kind in ("claude", "codex"):
        monkeypatch.setitem(ab.last_agent.CMDS, kind, {"sleep"})
    capped = []
    monkeypatch.setattr(harness, "note_screen_limit", lambda target, *a, **kw: capped.append(target))
    w = tmp_path.resolve() / "w"
    w.mkdir()

    def record(root, session, sid, at):
        (root / "sessions").mkdir(exist_ok=True)
        (root / "sessions" / f"{session}-{at}.json").write_text(json.dumps(
            {"sessionId": sid, "kind": "interactive", "tmux": f"{session}:@1.%1", "updatedAt": at}))

    def live(session, title):
        info = ab._live([{"session": session, "cwd": str(w), "cmd": "sleep", "title": title}], ab._path_map([str(w)]), {})[session]
        return info.get("subscription"), info.get("sid")

    try:
        for s in ("mc-tab1", "mc-tab2", "mc-tab3"):
            ab.tmux("new-session", "-d", "-s", s, "-c", str(w), "exec sleep 300")
        assert ab.session_home("mc-tab1", "claude") is None, "nothing tells"
        record(logins / ".claude", "mc-tab1", OLD, 1000)
        record(logins / ".claude-two", "mc-tab2", NEW, 1000)
        assert live("mc-tab1", "✳ Claude Code") == ("work", OLD) and live("mc-tab2", "✳ Claude Code") == ("personal", NEW)
        record(logins / ".claude", "mc-tab2", CX, 2000)  # quit there, and a plain `claude` since: Work's again
        assert live("mc-tab2", "✳ Claude Code") == ("work", CX)
        # revived under Personal, quit, and Work's since: the revival is no longer what tells, for either harness
        monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
        ab.tmux("new-session", "-d", "-s", "mc-tab4", "-c", str(w), "exec sh")
        ab._spawn("mc-tab4", str(w), "codex", ["sleep", "300"], respawn=True,
                  extra_env={**subscriptions.environment("codex", "personal"), "GREENLIGHT_SUBSCRIPTION": "personal"})
        assert ab.session_home("mc-tab4", "codex") == str(logins / ".codex-two")
        # launched as Codex under Personal, quit, and a plain `claude` in the shell it left: Work's, whatever Codex's marker says
        ab.tmux("new-session", "-d", "-s", "mc-0a1b2c3d", "-c", str(w), "-e", f"CODEX_HOME={logins / '.codex-two'}",
                "-e", "GREENLIGHT_SUBSCRIPTION=personal", "exec sleep 300")
        record(logins / ".claude", "mc-0a1b2c3d", OLD, 1000)
        assert ab.session_home("mc-0a1b2c3d", "claude") == str(logins / ".claude")
        assert ab.session_home("mc-0a1b2c3d", "codex") == str(logins / ".codex-two")
        assert live("mc-0a1b2c3d", "✳ Claude Code") == ("work", OLD), "its session ID too, read from Work's directory"
        assert ab.session_subscription("mc-0a1b2c3d", "claude") is None and ab.session_subscription("mc-0a1b2c3d", "codex") == "personal"
        with monkeypatch.context() as m:
            m.setattr(ab, "panes", lambda: [{"session": "mc-0a1b2c3d", "cwd": str(w), "cmd": "sleep", "title": "✳ Claude Code",
                                             "handle": "%9", "at": 0}])
            assert [t.get("subscription") for t in ab.terminals([str(w)])] == [None], "a limit there caps no Personal login"
        record(logins / ".claude", "mc-tab4", OLD, 2500)
        assert live("mc-tab4", "✳ Claude Code") == ("work", OLD)
        ab.tmux("set-environment", "-t", "mc-tab4", "CODEX_HOME", "")  # Connect, to Work's
        assert ab.session_home("mc-tab4", "codex") == str(logins / ".codex")
        assert ade_common.claude_turn(str(w), login=ab._claude_home("mc-gone")) == (None, ""), "tmux can't say: nobody else's reply"
        record(logins / ".claude-two", "mc-tab2", NEW, 3000)
        greenlight.note_limit("claude", ["You've hit your limit"], session="mc-tab2")
        ab.tmux("set-environment", "-t", "mc-tab3", "CODEX_HOME", str(logins / ".codex-two"))
        greenlight.note_limit("codex", ["You've hit your usage limit"], session="mc-tab3")
        ab.tmux("set-environment", "-t", "mc-tab3", "-u", "CODEX_HOME")
        greenlight.note_limit("codex", ["You've hit your usage limit"], session="mc-tab3")
        assert capped == ["claude#personal", "codex#personal", "codex#work"]
    finally:
        subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)


def test_keychain_item_is_the_one_the_claude_cli_uses(logins, tmp_path, monkeypatch):
    """The names Claude Code 2.1.346 asked `security` for on macOS, then a read through a stand-in `security` on PATH."""
    assert usage.claude_service("/tmp/kc/link") == "Claude Code-credentials-0ef20760"  # a link, as written: not its target's
    assert usage.claude_service("/tmp/kc/café") == "Claude Code-credentials-8ca033ee"  # NFD on disk, hashed as NFC
    assert usage.claude_service(str(logins / ".claude")) == "Claude Code-credentials"
    two = str(logins / ".claude-two")
    want = {usage.claude_service(two): "personal-login", "Claude Code-credentials": "work-login"}
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "security"
    fake.write_text(f"#!{sys.executable}\nimport json, sys\nitems = {want!r}\nname = sys.argv[sys.argv.index('-s') + 1]\n"
                    "if name not in items: sys.exit(44)\nprint(json.dumps({'claudeAiOauth': {'accessToken': items[name]}}))\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setattr(usage.sys, "platform", "darwin")
    sent = []

    def get(url, headers, body=None):
        sent.append(headers["Authorization"].removeprefix("Bearer "))
        return {"five_hour": {"utilization": 12, "resets_at": None}}

    monkeypatch.setattr(usage, "_get", get)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/kc/real/")
    asked = []
    with monkeypatch.context() as m, pytest.raises(usage.SignedOut):
        m.setattr(usage, "_keychain", asked.append)
        usage.claude()
    assert asked == ["Claude Code-credentials-b7a390fa"], "an inherited path is hashed as written, its trailing slash too"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", two)
    assert usage.claude()["windows"] and sent.pop() == "personal-login", "the inherited login's own item"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert [usage.fetch(f"claude#{s}")["state"] for s in ("work", "personal")] == ["ok", "ok"]
    assert sent == ["work-login", "personal-login"]
    del want[usage.claude_service(two)]
    fake.write_text(re.sub(r"items = .*", f"items = {want!r}", fake.read_text()))
    assert usage.fetch("claude#personal")["state"] == "out", "never the default login's item"


def test_the_default_directory_runs_as_the_cli_s_own_default(logins, tmp_path, monkeypatch):
    """CLAUDE_CONFIG_DIR=~/.claude opens Claude's first-run setup, and Claude counts the variable as moved when it's set at all,
    even empty: that login runs with it unset, also over an inherited one."""
    (logins / "link").symlink_to(logins / ".claude-two")
    greenlight.CONFIG["harnesses"]["claude"]["subscriptions"].append({"id": "link", "config_dir": str(logins / "link")})
    assert subscriptions.environment("claude", "work") == {} and subscriptions.unset("claude", "work") == ["CLAUDE_CONFIG_DIR"]
    assert subscriptions.environment("codex", "work") == {} and subscriptions.unset("codex", "work") == ["CODEX_HOME"]
    assert subscriptions.environment("claude", "link") == {"CLAUDE_CONFIG_DIR": str(logins / "link")}
    assert subscriptions.unset("claude", "link") == []
    inherited = {"CLAUDE_CONFIG_DIR": "/inherited/other", "KEEP": "1"}
    assert subscriptions.child_env(inherited, "claude", "work") == {"KEEP": "1"}
    assert subscriptions.child_env(inherited, "claude", "link") == {"CLAUDE_CONFIG_DIR": str(logins / "link"), "KEEP": "1"}
    assert inherited == {"CLAUDE_CONFIG_DIR": "/inherited/other", "KEEP": "1"}, "the base is left alone"
    with monkeypatch.context() as m:
        m.setitem(greenlight.CONFIG, "harnesses", {})
        assert subscriptions.unset("claude") == [] and subscriptions.child_env(inherited, "claude") == inherited, "no list: inherits as before"
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\ncat >/dev/null\necho "ran in [${CLAUDE_CONFIG_DIR-unset}]"\n')
    fake.chmod(0o755)
    greenlight.CONFIG["harnesses"]["claude"]["bin"] = str(fake)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited/other")
    assert harness.ask("hi", fallbacks=[]).strip() == "ran in [unset]"
    spawned = []
    monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
    monkeypatch.setattr(ab, "tmux", lambda *a: spawned.append(a) or "")
    ab.launch(str(tmp_path), "claude", "hi", subscription="work")
    new_session = next(a for a in spawned if a[0] == "new-session")
    assert not any(str(a).startswith("CLAUDE_CONFIG_DIR=") for a in new_session), "no -e for the default directory"
    assert any("unset CLAUDE_CONFIG_DIR; cd -- " in str(a) for a in new_session)
    assert ("set-environment", "-r", "-t", f"={new_session[3]}", "CLAUDE_CONFIG_DIR") in {tuple(new_session[i:i + 5]) for i in range(len(new_session))}
    spawned.clear()
    ab.launch(str(tmp_path), "claude", "hi", subscription="link")
    new_session = next(a for a in spawned if a[0] == "new-session")
    assert f"CLAUDE_CONFIG_DIR={logins / 'link'}" in new_session and not any("unset " in str(a) for a in new_session)


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_real_tmux_a_default_directory_login_runs_with_the_variable_unset(logins, tmp_path, monkeypatch):
    """A tab launched or revived under the login at ~/.codex: no CODEX_HOME reaches the agent, even one tmux inherited, and
    the session still says whose it is."""
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-subu-{os.getpid()}")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("CODEX_HOME", "/inherited/other")  # the tmux server's global environment starts with it
    w = tmp_path.resolve() / "w"
    w.mkdir()

    def seen(name):
        deadline = time.time() + 10
        while time.time() < deadline and not (w / name).exists():
            time.sleep(0.05)
        return (w / name).read_text().strip()

    def probe(name):
        return ["sh", "-c", f'echo "[${{CODEX_HOME-unset}}]" > {name}; exec sleep 300']

    try:
        work = {"GREENLIGHT_SUBSCRIPTION": "work", **subscriptions.environment("codex", "work")}
        ab._spawn("mc-0a1b2c3d", str(w), "codex", probe("launched"), extra_env=work, unset_env=subscriptions.unset("codex", "work"))
        assert seen("launched") == "[unset]"
        assert ab._session_var("mc-0a1b2c3d", "CODEX_HOME", True) == ""
        assert ab.session_subscription("mc-0a1b2c3d", "codex") == "work"
        assert ab.session_home("mc-0a1b2c3d", "codex") == str(logins / ".codex")
        ab.tmux("new-session", "-d", "-s", "mc-tab5", "-c", str(w), "exec sleep 300")
        assert ab._session_var("mc-tab5", "CODEX_HOME", True) is None and ab.session_home("mc-tab5", "codex") is None
        ab._spawn("mc-tab5", str(w), "codex", probe("revived"), respawn=True, extra_env=work,
                  unset_env=subscriptions.unset("codex", "work"))
        assert seen("revived") == "[unset]"
        assert ab.session_home("mc-tab5", "codex") == str(logins / ".codex"), "removed in the session: the default directory"
        personal = {"GREENLIGHT_SUBSCRIPTION": "personal", **subscriptions.environment("codex", "personal")}
        ab._spawn("mc-0e0f0a0b", str(w), "codex", probe("second"), extra_env=personal, unset_env=subscriptions.unset("codex", "personal"))
        assert seen("second") == f"[{logins / '.codex-two'}]"
        assert ab.session_home("mc-0e0f0a0b", "codex") == str(logins / ".codex-two")
    finally:
        subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)


@pytest.mark.parametrize(("subs", "says"), [
    ("x", "must be a non-empty list"), ([], "must be a non-empty list"), ([{"id": "default", "config_dir": "~/.c"}], "needs an id"),
    ([{"id": "a", "config_dir": "rel"}], "needs an absolute or ~/ config_dir"), ([{"id": "a", "config_dir": "~/\0"}], "needs an absolute or ~/ config_dir"),
    ([{"id": "a", "config_dir": "~/.c"}, {"id": "a", "config_dir": "~/.d"}], "duplicate id: a"),
])
def test_a_malformed_list_is_one_line_not_a_traceback(tmp_path, subs, says):
    home = tmp_path / "gl"
    home.mkdir()
    (home / "imported.json").write_text("{}")
    (home / "config.json").write_text(json.dumps({"agents": ["claude"], "harnesses": {"claude": {"subscriptions": subs}}}))
    env = {**os.environ, "GREENLIGHT_HOME": str(home), "GREENLIGHT_USAGE": "on", "HOME": str(tmp_path), "CHAT_DIR": str(home / "chat")}
    for args in (["harness.py", "limits"], ["usage.py"]):
        p = subprocess.run([sys.executable, str(ROOT / "scripts" / args[0]), *args[1:]], env=env, capture_output=True, text=True, timeout=60)
        assert p.returncode == 1 and p.stderr.startswith("config.json: ") and says in p.stderr and p.stderr.count("\n") == 1, p.stderr
    for args, text in ((["send", "--model", "claude-sonnet-5-5"], "hi"), (["compact"], ""),
                       (["send", "--model", "claude-sonnet-5-5", "--approve", "a1"], "yes")):
        p = subprocess.run([sys.executable, str(ROOT / "scripts" / "chat.py"), *args], env=env, input=text, capture_output=True, text=True, timeout=60)
        done = [e for line in p.stdout.splitlines() if (e := json.loads(line)).get("e") == "done"]
        assert len(done) == 1 and done[0]["ok"] is False and says in done[0]["text"], (p.stdout, p.stderr)


def test_readers_outlive_a_malformed_list(logins, tmp_path):
    greenlight.CONFIG["harnesses"]["claude"]["subscriptions"] = "x"
    w = tmp_path.resolve() / "w"
    f = claude_session(logins / ".claude", w, OLD, QUESTION, time.time())
    assert dash.transcript_files(str(w)) == [(f, "claude")]
    (logins / ".claude-two" / "projects").symlink_to(logins / ".claude" / "projects")
    greenlight.CONFIG["harnesses"]["claude"]["subscriptions"] = [{"id": "personal", "config_dir": "~/.claude-two"}]
    assert dash.transcript_files(str(w)) == [(f, "claude")], "logins that share one folder list a session once"
    (logins / "loop").symlink_to(logins / "loop")
    for bad in ({"subscriptions": [{"id": "loop", "config_dir": str(logins / "loop")}]}, "x"):
        greenlight.CONFIG["harnesses"]["claude"] = bad
        if isinstance(bad, dict):
            assert subscriptions.legacy_subscription("claude") is None
        assert dash.transcript_files(str(w)) == [(f, "claude")], bad


@pytest.fixture
def two_other_logins(logins, monkeypatch):
    """Two Claude logins, neither in ~/.claude: an unkeyed `claude -p` (decide, bughunt) runs on neither."""
    (logins / ".claude-three").mkdir()
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {
        "claude": {"subscriptions": [{"id": "work", "config_dir": "~/.claude-two"}, {"id": "personal", "config_dir": "~/.claude-three"}]}})
    return logins


def test_an_unkeyed_success_clears_no_login_s_cap(two_other_logins):
    """decide's `claude -p` succeeding under the inherited login proves nothing about Work, which stays capped."""
    harness.record_limit("claude#work", "You've hit your 5-hour limit")
    assert harness.is_capped("claude#work") == "cooldown"
    harness.clear_limit("claude", "claude-haiku-5-5", started=time.time() + 1)
    assert harness.is_capped("claude#work") == "cooldown"
    harness.clear_limit("claude")  # a clear on request still clears every login
    assert harness.is_capped("claude#work") is None


def test_an_unkeyed_run_s_own_limit_holds_it_back(two_other_logins):
    """decide's precheck reads the limit its own run recorded; routing's "every login" answer doesn't take it."""
    harness.record_limit("claude", "You've hit your 5-hour limit", model="claude-haiku-5-5")
    assert harness.is_capped("claude", "claude-haiku-5-5", inherited=True) == "cooldown"
    assert harness.is_capped("claude", "claude-haiku-5-5") is None
    assert harness.is_capped("claude#work", "claude-haiku-5-5") is None
    harness.clear_limit("claude", "claude-haiku-5-5", started=time.time() + 1)
    assert harness.is_capped("claude", "claude-haiku-5-5", inherited=True) is None


def test_an_unkeyed_run_is_the_login_in_the_default_directory(logins):
    """With ~/.claude listed (Work), the unkeyed run is Work: its limit caps Work, its success clears Work, not Personal."""
    harness.record_limit("claude", "You've hit your 5-hour limit")
    assert harness.is_capped("claude#work") == "cooldown"
    assert harness.is_capped("claude", inherited=True) == "cooldown"
    harness.record_limit("claude#personal", "You've hit your 5-hour limit")
    harness.clear_limit("claude", started=time.time() + 1)
    assert harness.is_capped("claude#work") is None
    assert harness.is_capped("claude#personal") == "cooldown"


def test_bughunt_skips_a_harness_whose_own_login_is_capped(two_other_logins, monkeypatch):
    """bughunt runs `claude` on no listed login: its own run's limit holds it back, though both listed logins are free."""
    import bughunt

    monkeypatch.setattr(harness, "unavailable", lambda *a, **kw: None)  # installed and signed in
    monkeypatch.setattr(harness, "installed", lambda *a, **kw: True)
    assert [e[0] for e in bughunt.agent_candidates(["claude"], "bughunt")] == ["claude"]
    harness.record_limit("claude", "You've hit your 5-hour limit")
    assert harness.is_capped("claude") is None, "routing's answer: a listed login is free"
    assert bughunt.agent_candidates(["claude"], "bughunt") == []
    assert bughunt._probe_agent_auth("claude") == (False, "capped (cooldown)")
    harness.clear_limit("claude")
    for login in ("claude#work", "claude#personal"):  # every listed login out, bughunt's own free: it runs, and doctor agrees
        harness.record_limit(login, "You've hit your 5-hour limit")
    assert harness.is_capped("claude") == "cooldown"
    assert [e[0] for e in bughunt.agent_candidates(["claude"], "bughunt")] == ["claude"]
    assert bughunt._probe_agent_auth("claude") == (True, "installed+auth")


def test_an_unkeyed_run_is_the_login_whose_directory_it_inherits(logins, monkeypatch):
    """A worker on Personal runs the push gate: decide's `claude -p` inherits Personal's directory, so its limit and its
    success are Personal's, never Work's (the CLI's default directory)."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(logins / ".claude-two"))
    harness.record_limit("claude#work", "You've hit your 5-hour limit")
    harness.clear_limit("claude", started=time.time() + 1)
    assert harness.is_capped("claude#work") == "cooldown"
    harness.record_limit("claude", "You've hit your 5-hour limit")
    assert harness.is_capped("claude#personal") == "cooldown" and harness.is_capped("claude", inherited=True) == "cooldown"
    harness.clear_limit("claude", started=time.time() + 1)
    assert harness.is_capped("claude#personal") is None and harness.is_capped("claude#work") == "cooldown"


def test_an_unkeyed_run_in_an_unlisted_directory_keeps_its_own_limit(logins, monkeypatch):
    """Work is ~/.claude, so the bare key is Work's pre-profile record. A run inheriting a directory no login lists
    neither caps Work nor is cleared by Work's success, and Work's old record doesn't hold that run back."""
    (logins / ".claude-unlisted").mkdir()
    unlisted = str(logins / ".claude-unlisted")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", unlisted)
    harness.record_limit("claude", "You've hit your 5-hour limit")
    assert harness.is_capped("claude", inherited=True) == "cooldown"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert harness.is_capped("claude#work") is None and harness.is_capped("claude#personal") is None
    harness.clear_limit("claude#work", started=time.time() + 1)
    harness.clear_limit("claude", started=time.time() + 1)  # Work's own unkeyed success, in ~/.claude
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", unlisted)
    assert harness.is_capped("claude", inherited=True) == "cooldown"
    harness.clear_limit("claude", started=time.time() + 1)  # its own success lifts it
    assert harness.is_capped("claude", inherited=True) is None
    harness_limits._save_limits({"claude": {"until": int(time.time()) + 600, "at": time.time(), "reason": "rate_limit"}})
    assert harness.is_capped("claude", inherited=True) is None, "Work's pre-profile record is Work's"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert harness.is_capped("claude#work") == "cooldown"


def test_unkeyed_runs_in_two_unlisted_directories_keep_their_own_limits(two_other_logins, monkeypatch):
    """No login is ~/.claude: a run there (the bare name) and one in another unlisted directory are still two."""
    (two_other_logins / ".claude-unlisted").mkdir()
    harness.record_limit("claude", "You've hit your 5-hour limit")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(two_other_logins / ".claude-unlisted"))
    assert harness.is_capped("claude", inherited=True) is None
    harness.record_limit("claude", "You've hit your 5-hour limit")
    harness.clear_limit("claude", started=time.time() + 1)
    assert harness.is_capped("claude", inherited=True) is None
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(two_other_logins / ".claude"))  # the default directory, named
    assert harness.is_capped("claude", inherited=True) == "cooldown"


def test_a_clear_on_request_lifts_an_unlisted_directory_s_limit(logins, monkeypatch):
    (logins / ".claude-unlisted").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(logins / ".claude-unlisted"))
    harness.record_limit("claude", "You've hit your 5-hour limit")
    harness.record_limit("claude", "You've hit your limit on this model", model="claude-opus-5-5")
    harness.clear_limit("claude")
    assert harness.is_capped("claude", inherited=True) is None
    assert harness.is_capped("claude", "claude-opus-5-5", inherited=True) is None
    assert harness_limits._load_limits(use_cache=False) == {}


def test_a_clear_on_request_lifts_an_unkeyed_run_s_own_limit(two_other_logins):
    harness.record_limit("claude", "You've hit your 5-hour limit")
    harness.record_limit("claude#work", "You've hit your 5-hour limit")
    harness.clear_limit("claude")
    assert harness.is_capped("claude", inherited=True) is None and harness.is_capped("claude#work") is None


def test_bughunt_moves_past_its_own_capped_login_mid_run(two_other_logins, monkeypatch):
    """A limit on bughunt's own `claude` run skips that harness's other models too, though both listed logins are free."""
    import bughunt

    ran = []
    monkeypatch.setattr(harness, "unavailable", lambda *a, **kw: None)
    monkeypatch.setattr(bughunt, "agent_candidates", lambda *a, **kw: [("claude", "claude-opus-5-5", None),
                                                                       ("claude", "claude-sonnet-5-5", None), ("codex", None, None)])
    monkeypatch.setattr(harness, "argv", lambda eng, p, **kw: ([eng, "-"], p))
    monkeypatch.setattr(harness, "trust", lambda *a, **kw: [])

    def run(cmd, **kw):
        if cmd[0] == "git":  # bughunt's own checks of the worktree
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        ran.append(cmd[0])
        out = "You've hit your 5-hour limit" if cmd[0] == "claude" else "fixed by codex"
        return subprocess.CompletedProcess(cmd, int(cmd[0] == "claude"), stdout=out, stderr="")

    monkeypatch.setattr(bughunt.subprocess, "run", run)
    out, rc, eng = bughunt.run_agent_with_fallback("fix bug", cwd=two_other_logins, agents=["claude", "codex"])
    assert (rc, eng, ran) == (0, "codex", ["claude", "codex"])


def test_an_ade_s_name_for_a_harness_routes_through_its_logins(logins):
    """Orca's `claude-code` in `agents` is Claude: each of its logins is tried, not a plain launch of the first."""
    assert subscriptions.expand_order([("claude-code", None), ("agy", "m")]) == [
        ("claude#work", None), ("claude#personal", None), ("agy", "m")]
    assert subscriptions.expand_order([("claude", None), ("claude-code", None)]) == [("claude#work", None), ("claude#personal", None)]
    greenlight.CONFIG["harnesses"] = {}
    assert subscriptions.expand_order([("claude-code", None)]) == [("claude-code", None)], "no logins listed: as routed"


def test_bughunt_reports_its_own_login_s_cap_as_a_candidate_skip(two_other_logins, monkeypatch):
    import bughunt

    events = []
    monkeypatch.setattr(bughunt.diag, "event", lambda kind, **kw: events.append((kind, kw)))
    monkeypatch.setattr(harness, "unavailable", lambda *a, **kw: None)
    harness.record_limit("claude", "You've hit your 5-hour limit")
    assert bughunt.agent_candidates(["claude"], "bughunt") == []
    assert ("candidate_skip", {"harness": "claude", "reason": "cooldown"}) in events


def test_bughunt_records_the_fallback_past_its_own_capped_login(two_other_logins, monkeypatch):
    import bughunt

    fell = []
    monkeypatch.setattr(harness, "unavailable", lambda *a, **kw: None)
    monkeypatch.setattr(harness, "emit_fallback", lambda *a: fell.append(a))
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a: fell.append(a))  # eligible()'s own
    harness.record_limit("claude", "You've hit your 5-hour limit")
    assert [e[0] for e in bughunt.agent_candidates(["claude", "codex"], "bughunt", record=True)] == ["codex"]
    assert fell == [("claude", "codex", None, "cooldown")]
    monkeypatch.setattr(harness, "unavailable", lambda name, *a, **kw: "auth" if name == "codex" else None)
    fell.clear()
    assert [e[0] for e in bughunt.agent_candidates(["claude", "codex", "agy"], "bughunt", record=True)] == ["agy"]
    assert fell == [("claude", "agy", harness.DEFAULT_AGY_MODEL, "cooldown")], "one event, from the first choice"
