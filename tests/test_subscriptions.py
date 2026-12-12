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

    os.utime(old, (now + 100, now + 100))  # back on Work, the default login: nothing to add to its resume command
    puck = {"path": str(w), "agent": {"type": "claude", "state": "done"}}
    agent_sessions.add_sessions([puck], [(str(w), None)])
    assert puck["agent"]["session_id"] == OLD and "session_home" not in puck["agent"]
    dash.add_resume([row], [(str(w), None)], frame=SimpleNamespace(tmux=([], None, True)))
    assert row["resume"]["harness"] == "claude" and "home" not in row["resume"]
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(logins / ".claude-two"))  # Personal is this shell's own: Work has to be asked for, never by name
    dash.add_resume([row], [(str(w), None)], frame=SimpleNamespace(tmux=([], None, True)))
    assert row["resume"]["home"] == "~"
    os.utime(new, (now + 200, now + 200))  # Personal again, the shell's own: named all the same, since a tab's shell may not inherit it
    dash.add_resume([row], [(str(w), None)], frame=SimpleNamespace(tmux=([], None, True)))
    assert row["resume"]["home"] == str(logins / ".claude-two")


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
        # a tab Connect resumed has no launch marker, only the login's directory (terminal.html inLogin): its limits and revival are Personal's
        ab.tmux("new-session", "-d", "-s", "mc-tab1", "-c", str(w), "exec sleep 300")
        assert ab.session_login("mc-tab1", "claude") is None
        ab.tmux("set-environment", "-t", "mc-tab1", "CLAUDE_CONFIG_DIR", str(logins / ".claude-two"))
        assert ab._live([{"session": "mc-tab1", "cwd": str(w), "cmd": "sleep", "title": "✳ Claude Code"}], ab._path_map([str(w)]),
                        {})["mc-tab1"]["subscription"] == "personal"
        capped = []
        monkeypatch.setattr(harness, "note_screen_limit", lambda target, *a, **kw: capped.append(target))
        greenlight.note_limit("claude", ["You've hit your limit"], session="mc-tab1")
        assert capped == ["claude#personal"]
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
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", two)
    assert usage.claude()["windows"] and sent.pop() == "personal-login", "the inherited login's own item"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert [usage.fetch(f"claude#{s}")["state"] for s in ("work", "personal")] == ["ok", "ok"]
    assert sent == ["work-login", "personal-login"]
    del want[usage.claude_service(two)]
    fake.write_text(re.sub(r"items = .*", f"items = {want!r}", fake.read_text()))
    assert usage.fetch("claude#personal")["state"] == "out", "never the default login's item"


def test_the_default_directory_runs_as_the_cli_s_own_default(logins, tmp_path, monkeypatch):
    """CLAUDE_CONFIG_DIR=~/.claude opens Claude's first-run setup, so that login gets an empty variable, also over an inherited one."""
    (logins / "link").symlink_to(logins / ".claude-two")
    greenlight.CONFIG["harnesses"]["claude"]["subscriptions"].append({"id": "link", "config_dir": str(logins / "link")})
    assert subscriptions.environment("claude", "work") == {"CLAUDE_CONFIG_DIR": ""}
    assert subscriptions.environment("codex", "work") == {"CODEX_HOME": ""}
    assert subscriptions.environment("claude", "link") == {"CLAUDE_CONFIG_DIR": str(logins / "link")}
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\ncat >/dev/null\necho "ran in [$CLAUDE_CONFIG_DIR]"\n')
    fake.chmod(0o755)
    greenlight.CONFIG["harnesses"]["claude"]["bin"] = str(fake)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited/other")
    assert harness.ask("hi", fallbacks=[]).strip() == "ran in []"
    spawned = []
    monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
    monkeypatch.setattr(ab, "tmux", lambda *a: spawned.append(a) or "")
    ab.launch(str(tmp_path), "claude", "hi", subscription="work")
    assert "CLAUDE_CONFIG_DIR=" in next(a for a in spawned if a[0] == "new-session")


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
    for args, text in ((["send", "--model", "claude-sonnet-5-5"], "hi"), (["compact"], "")):
        p = subprocess.run([sys.executable, str(ROOT / "scripts" / "chat.py"), *args], env=env, input=text, capture_output=True, text=True, timeout=60)
        done = [e for line in p.stdout.splitlines() if (e := json.loads(line)).get("e") == "done"]
        assert len(done) == 1 and done[0]["ok"] is False and says in done[0]["text"], (p.stdout, p.stderr)


def test_readers_outlive_a_malformed_list(logins, tmp_path):
    greenlight.CONFIG["harnesses"]["claude"]["subscriptions"] = "x"
    w = tmp_path.resolve() / "w"
    f = claude_session(logins / ".claude", w, OLD, QUESTION, time.time())
    assert dash.transcript_files(str(w)) == [(f, "claude")]
    (logins / "loop").symlink_to(logins / "loop")
    for bad in ({"subscriptions": [{"id": "loop", "config_dir": str(logins / "loop")}]}, "x"):
        greenlight.CONFIG["harnesses"]["claude"] = bad
        assert dash.transcript_files(str(w)) == [(f, "claude")], bad
