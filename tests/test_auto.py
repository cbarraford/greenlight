"""Tests for scripts/auto.py: cron matching, precheck/fallback execution, process tree kill, and launchd plist."""
import io
import json
import os
import plistlib
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

import auto


def _parse_time(s: str) -> time.struct_time:
    return time.strptime(s, "%Y-%m-%d %H:%M")


def test_cron_due_matching():
    # 2026-10-23 is a Friday (dow 5)
    assert auto.due("*/30 * * * *", _parse_time("2026-10-23 03:30"))
    assert not auto.due("*/30 * * * *", _parse_time("2026-10-23 03:31"))
    assert auto.due("30 7 * * 1", _parse_time("2026-10-26 07:30"))
    assert not auto.due("30 7 * * 1", _parse_time("2026-10-23 07:30"))
    assert auto.due("0 9 * * 1-5", _parse_time("2026-10-23 09:00"))
    assert not auto.due("0 9 * * 1-5", _parse_time("2026-10-24 09:00"))
    assert auto.due("0 0 * * 7", _parse_time("2026-10-25 00:00"))
    assert auto.due("0 0 * * 0", _parse_time("2026-10-25 00:00"))
    assert auto.due("0 0 1 * 5", _parse_time("2026-10-23 00:00"))  # dom and dow both set: either matches, like cron
    assert auto.due("15,45 8-10 * 10 *", _parse_time("2026-10-23 09:45"))
    assert not auto.due("15,45 8-10 * 10 *", _parse_time("2026-10-23 11:45"))


def test_execute_precheck_skip_and_claude_fallback(signed_in_agents, gl_home, monkeypatch):
    # a run: precheck skip, then claude hitting its limit falls back to codex
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi", "precheck": "exit 1"}})
    auto.execute("x")

    calls = []

    def fake_agent(a, engine, log):
        calls.append(engine)
        if engine == "claude":
            return ("You've hit your usage limit", 1, {})
        return ("done", 0, {})

    monkeypatch.setattr(auto, "agent", fake_agent)
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi", "precheck": "true"}})
    auto.execute("x")

    runs = [json.loads(line) for line in (auto.DIR / "runs.jsonl").read_text().splitlines()]
    assert [r["status"] for r in runs] == ["skipped", "ok"]
    assert runs[1]["engine"] == "codex"
    assert calls == ["claude", "codex"], runs
    assert not auto.alive("x")


def test_a_run_s_summary_starts_at_a_line_or_a_word():
    assert auto.tail(" all of it \n", 20) == "all of it"
    assert auto.tail("first line is cut\ndispatch failed\n4 new cards", 32) == "dispatch failed\n4 new cards"
    assert auto.tail("the reason, a long line that matters\nok", 24) == "…line that matters\nok"


def test_execute_precheck_failure_is_failed_not_skipped(gl_home, monkeypatch):
    # exit 1 is "nothing to do"; any other code means the precheck broke (greenlight.py precheck's 2: its scan died)
    pings = []
    monkeypatch.setattr(auto, "ping", lambda text, **kw: pings.append((text, kw)))
    monkeypatch.setattr(auto, "agent", lambda *a: (_ for _ in ()).throw(AssertionError("no agent after a failed precheck")))
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi", "precheck": "echo 'scan failed (GitLab login expired): invalid_grant'; exit 2"}})
    auto.execute("x")
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi", "precheck": "exit 3"}})
    auto.execute("x")
    runs = [json.loads(line) for line in (auto.DIR / "runs.jsonl").read_text().splitlines()]
    assert [(r["status"], r["summary"]) for r in runs] == [
        ("failed", "scan failed (GitLab login expired): invalid_grant"), ("failed", "precheck exited 3")]
    assert (len(pings) == 2 and "invalid_grant" in pings[0][0]
            and pings[0][1].get("kind") == "automation-failed"
            and pings[0][1].get("key") == "@auto-fail:x"
            and pings[0][1].get("dedupe") is False
            and pings[0][1].get("meta", {}).get("valid_while", {}).get("automation") == "x")


def test_execute_auto_fail_skipped_keeps_open_and_ok_resolves(gl_home, monkeypatch):
    pings, resolved = [], []
    open_keys = set()

    def fake_ping(text, **kw):
        pings.append((text, kw))
        if kw.get("key"):
            open_keys.add(kw["key"])

    def fake_resolve(key, why):
        resolved.append((key, why))
        open_keys.discard(key)

    monkeypatch.setattr(auto, "ping", fake_ping)
    monkeypatch.setattr(auto, "resolve", fake_resolve)
    monkeypatch.setattr(auto, "pinged", lambda: {k: 1 for k in open_keys})
    monkeypatch.setattr(auto, "_run_candidates", lambda a, log: {"status": "ok", "engine": "claude", "summary": "done"})

    # 1. Fail -> pings with @auto-fail:x and dedupe=False
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi", "precheck": "exit 2"}})
    auto.execute("x")
    assert "@auto-fail:x" in open_keys and len(pings) == 1 and pings[0][1].get("dedupe") is False

    # 2. Skipped (precheck exit 1) -> does NOT resolve failure ping
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi", "precheck": "exit 1"}})
    auto.execute("x")
    assert "@auto-fail:x" in open_keys and resolved == []

    # 3. Succeeds (ok) -> resolves @auto-fail:x
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi"}})
    auto.execute("x")
    assert "@auto-fail:x" not in open_keys and resolved == [("@auto-fail:x", "automation x succeeded")]

    # 4. Repeat failure after recovery -> sends fresh alert with dedupe=False
    auto.save({"x": {"schedule": "* * * * *", "prompt": "hi", "precheck": "exit 3"}})
    auto.execute("x")
    assert "@auto-fail:x" in open_keys and len(pings) == 2 and pings[1][1].get("dedupe") is False


def test_automation_uses_same_harness_fallback_after_model_quota(signed_in_agents, gl_home, monkeypatch):
    monkeypatch.setitem(auto.CONFIG, "model_fallbacks", {"auto": ["gemini-3.8-flash-medium"]})
    auto.save({"job": {"schedule": "* * * * *", "prompt": "check", "model": "gemini-4-neon-high"}})
    models = []

    def run(cmd, **_):
        model = cmd[cmd.index("--model") + 1]
        models.append(model)
        result = ({"status": "ERROR", "response": "You have exhausted your daily quota on this model."}
                  if model == "gemini-4-neon-high" else {"status": "SUCCESS", "response": "finished"})
        return auto.subprocess.CompletedProcess(cmd, 0, json.dumps({"event": "result", "result": result}), "")

    monkeypatch.setattr(auto.harness, "binary", lambda h: h)
    monkeypatch.setattr(auto, "_run_isolated", run)
    auto.execute("job")
    record = json.loads((auto.DIR / "runs.jsonl").read_text())
    assert models == ["gemini-4-neon-high", "gemini-3.8-flash-medium"]
    assert (record["status"], record["model"]) == ("ok", models[-1])


def test_automation_uses_second_codex_subscription_before_other_provider(signed_in_agents, gl_home, monkeypatch):
    import io

    monkeypatch.setitem(auto.CONFIG, "agents", ["codex", "claude"])
    monkeypatch.setitem(auto.CONFIG, "harnesses", {"codex": {"subscriptions": [
        {"id": "a", "home": str(gl_home / "codex-a")},
        {"id": "b", "home": str(gl_home / "codex-b")},
    ]}})
    monkeypatch.setattr(auto.harness, "binary", lambda name: name)
    seen = []

    def run(cmd, **kw):
        seen.append((cmd[0], kw["env"].get("CODEX_HOME")))
        if kw["env"].get("CODEX_HOME", "").endswith("codex-a"):
            return auto.subprocess.CompletedProcess(cmd, 1, "You've hit your usage limit", "")
        return auto.subprocess.CompletedProcess(cmd, 0, "done", "")

    monkeypatch.setattr(auto, "_run_isolated", run)
    result = auto._run_candidates({"prompt": "check", "provider": "codex"}, io.StringIO())
    assert result["status"] == "ok" and result["engine"] == "codex" and result["subscription"] == "b"
    assert seen == [("codex", str(gl_home / "codex-a")), ("codex", str(gl_home / "codex-b"))]


def test_kill_process_tree_and_process_start(gl_home):
    root, phase = 12345, 12346
    (auto.STATE / f"orchestrator-phase-{root}.pid").write_text(str(phase))
    signals = []
    with (
        mock.patch.object(auto.os, "killpg", side_effect=lambda group, sig: signals.append((group, sig))),
        mock.patch.object(auto.subprocess, "run", side_effect=auto.subprocess.TimeoutExpired("ps", 5)),
    ):
        auto.kill_process_tree(root)
    assert [group for group, sig in signals if sig == auto.signal.SIGKILL] == [root]  # stale marker cannot authorize killing an unverified group

    (auto.STATE / f"orchestrator-phase-{root}.pid").write_text(
        json.dumps({"phase": phase, "phase_start": "phase-birth", "root_start": "tick-birth", "nonce": "current-tick"})
    )
    signals.clear()
    with (
        mock.patch.object(auto.os, "killpg", side_effect=lambda group, sig: signals.append((group, sig))),
        mock.patch.object(auto.os, "getpgid", return_value=phase),
        mock.patch.object(auto.subprocess, "run", side_effect=auto.subprocess.TimeoutExpired("ps", 5)),
        mock.patch.object(auto, "process_start", side_effect=lambda pid: {root: "tick-birth", phase: "phase-birth"}.get(pid)),
    ):
        auto.kill_process_tree(root, nonce="current-tick")
    assert [group for group, sig in signals if sig == auto.signal.SIGKILL] == [phase, root]

    with (
        mock.patch.object(auto.Path, "read_text", side_effect=OSError("no procfs")),
        mock.patch("_gl.proc.darwin_process_start", return_value=None) as native,
        mock.patch.object(auto.subprocess, "run", return_value=type("PS", (), {"stdout": "Fri Nov 20 21:00:00 2026\n"})()),
    ):
        # A real process can own this fixture PID on a Mac. Exercise both paths deterministically.
        assert auto.process_start(phase) == "Fri Nov 20 21:00:00 2026"
        native.return_value = "phase-birth"
        assert auto.process_start(phase) == "phase-birth"


def test_launchd_plist_format():
    # the macOS timer's plist parses and runs `tick`
    pl = plistlib.loads(auto.PLIST.format(exe="/py", path="/a.py", env_path="/bin", home="").encode())
    assert pl["ProgramArguments"] == ["/py", "/a.py", "tick"]
    assert pl["StartInterval"] == 60


def test_model_picks_the_provider(gl_home, monkeypatch):
    # an automation with only a --model runs on the harness that model names; a harness prefix is dropped for it
    monkeypatch.setitem(auto.CONFIG, "agents", ["claude", "codex"])
    assert auto.provider({"model": "gpt-6-luna"}) == "codex" and auto.provider({"model": "gemini-4-neon-low"}) == "agy"
    assert auto.provider({"model": "agy:claude-opus-5-5-high"}) == "agy" and auto.provider({}) == "claude"
    assert auto.provider({"provider": "codex", "model": "claude-opus-5-5"}) == "codex"  # an explicit provider wins
    assert auto.own_model({"model": "agy:claude-opus-5-5-high"}, "agy") == "claude-opus-5-5-high"
    assert auto.own_model({"model": "mystery-1"}, "codex") == "mystery-1" and auto.own_model({}, "codex") is None
    seen = []
    def argv(engine, text, model=None, **kw):
        seen.append((engine, model))
        raise ValueError("stop")
    monkeypatch.setattr(auto.harness, "argv", argv)
    auto.agent({"prompt": "p", "model": "agy:claude-opus-5-5-high"}, "agy", io_log := __import__("io").StringIO())
    auto.agent({"prompt": "p", "model": "agy:claude-opus-5-5-high"}, "claude", io_log)  # a fallback harness: its own default
    assert seen == [("agy", "claude-opus-5-5-high"), ("claude", False)], seen


def test_reply_parses_stream_json_and_preserves_plain_lines():
    raw = "\n".join([
        "plain stderr note",
        json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "id": "t1", "input": {"command": "pytest"}}]}}),
        json.dumps({"type": "result", "is_error": False, "result": "All green", "usage": {"input_tokens": 12, "output_tokens": 5}}),
    ])
    text, tokens, failed = auto.reply("claude", raw)
    assert "plain stderr note" in text and "All green" in text
    assert tokens.get("in_tokens") == 12 and tokens.get("out_tokens") == 5
    assert not failed


def test_orchestrator_success_and_timeout(gl_home):
    import subprocess

    log_path = gl_home / "orch.log"
    fake_proc = mock.MagicMock()
    fake_proc.pid = 42424
    fake_proc.returncode = 0
    fake_proc.communicate.return_value = ("tick done\n", None)
    with mock.patch.object(auto.subprocess, "Popen", return_value=fake_proc), log_path.open("w") as fh:
        out, code = auto.orchestrator({"timeout": 1}, fh)
    assert code == 0 and "tick done" in out

    slow_proc = mock.MagicMock()
    slow_proc.pid = 42425
    slow_proc.poll.return_value = None
    slow_proc.communicate.side_effect = [
        subprocess.TimeoutExpired("orchestrate", 60),
        subprocess.TimeoutExpired("orchestrate", 5, output=b"partial"),
    ]
    with (
        mock.patch.object(auto.subprocess, "Popen", return_value=slow_proc),
        mock.patch.object(auto, "kill_process_tree") as m_kill,
        log_path.open("w") as fh,
    ):
        out, code = auto.orchestrator({"timeout": 1}, fh)
    assert code == 124 and "partial" in out and "[timed out]" in out
    m_kill.assert_called_once()
    slow_proc.kill.assert_called_once()


def test_spawn_tick_alive_and_auto_candidates(gl_home, monkeypatch, capsys):
    import os

    # alive(): invalid name, non-positive pid, live pid (self), dead/non-numeric pid
    assert not auto.alive("../bad")
    assert not auto.alive("missing")
    auto.DIR.mkdir(parents=True, exist_ok=True)
    (auto.DIR / "zero.pid").write_text("0")
    assert not auto.alive("zero")
    (auto.DIR / "neg.pid").write_text("-5")
    assert not auto.alive("neg")
    (auto.DIR / "bad.pid").write_text("not-a-pid")
    assert not auto.alive("bad")
    (auto.DIR / "me.pid").write_text(str(os.getpid()))
    assert auto.alive("me")
    with mock.patch.object(auto.os, "kill", side_effect=ProcessLookupError):
        assert not auto.alive("me")

    # The automation chain honors its provider, excludes Pi without bypass and skips capped models.
    monkeypatch.setitem(auto.CONFIG, "agents", ["claude", "codex", "pi"])
    monkeypatch.setitem(auto.CONFIG, "harnesses", {"pi": {"bypass": False}})
    chain = auto._auto_chain({"model": "claude-opus-5-5", "effort": "high"})
    assert chain == [("claude", "claude-opus-5-5", "high"), ("codex", None, "high")]
    with mock.patch.object(auto.harness, "is_capped", side_effect=lambda h, *_a, **_kw: "cooldown" if h == "claude" else None):
        cands = auto.harness.available_fallbacks(chain)
    assert cands == chain[1:]  # capped Claude is skipped, and Pi still requires bypass
    monkeypatch.setitem(auto.CONFIG, "harnesses", {"pi": {"bypass": True}})
    with mock.patch.object(auto.harness, "is_capped", return_value=None):
        cands2 = auto.harness.available_fallbacks(auto._auto_chain({"provider": "agy", "model": "claude-opus-5-5"}))
    assert cands2[0][0] == "agy" and "pi" in [h for h, _, _ in cands2]

    # spawn & tick
    auto.save({
        "due-job": {"schedule": "* * * * *", "prompt": "check", "enabled": True},
        "off-job": {"schedule": "* * * * *", "prompt": "skip", "enabled": False},
        "bad name!": {"schedule": "* * * * *", "prompt": "ignored", "enabled": True},
    })
    with mock.patch.object(auto.subprocess, "Popen") as m_popen, mock.patch.object(auto, "alive", return_value=False), \
            mock.patch.object(auto, "poll_microticks", return_value=True):  # its own Popen: test_micro_ticks covers it
        auto.tick(now=1700000000)
    assert m_popen.call_count == 1
    assert (auto.DIR / "last_tick").exists()
    assert "due-job: started" in capsys.readouterr().out

    with mock.patch.object(auto, "alive", return_value=True):
        auto.spawn("due-job")
    assert "still running, skipped" in capsys.readouterr().out


def test_cli_says_when_theres_nothing_to_show_and_what_a_command_takes(gl_home, monkeypatch, capsys):
    def cli(*args):
        monkeypatch.setattr("sys.argv", ["auto.py", *args])
        auto.main()
        return capsys.readouterr().out

    assert "auto.py add" in cli("list") and cli("runs") == "no runs yet\n" and cli("runs", "x") == "no runs of x yet\n"
    assert "auto.py install" in cli("--help")
    for cmd in ("add", "edit", "show", "run", "rm"):
        with pytest.raises(SystemExit, match=f"usage: auto.py {cmd} <name>"):
            cli(cmd)


def test_execute_orchestrator_permissions_and_cli(gl_home, monkeypatch, capsys):
    monkeypatch.setattr(auto._paths, "own_home", lambda: True)  # this temporary home plays the account's own
    import stat
    import sys

    auto.save({"orch": {"schedule": "* * * * *", "kind": "orchestrator", "enabled": True}})
    pings = []
    with (
        mock.patch.object(auto, "orchestrator", return_value=("failed hard", 1)),
        mock.patch.object(auto, "ping", side_effect=lambda msg, **kw: pings.append((msg, kw))),
    ):
        auto.execute("orch")
    runs = [json.loads(ln) for ln in (auto.DIR / "runs.jsonl").read_text().splitlines()]
    assert runs[-1]["status"] == "failed" and runs[-1]["engine"] == "orchestrator"
    assert len(pings) == 1 and pings[0][1]["kind"] == "automation-failed"
    # SEC-11: 0700 on auto/ and 0600 on auto/<name>/*.log
    assert stat.S_IMODE(auto.DIR.stat().st_mode) == 0o700
    logs = list((auto.DIR / "orch").glob("*.log"))
    assert logs and stat.S_IMODE(logs[0].stat().st_mode) == 0o600

    def run_cli(*args):
        monkeypatch.setattr(sys, "argv", ["auto.py", *args])
        auto.main()
        return capsys.readouterr().out

    out = run_cli("add", "nightly", "--schedule", "0 2 * * *", "--prompt", "run audit", "--enabled")
    assert '"nightly"' in out
    assert "run audit" in run_cli("show", "nightly")
    assert "nightly" in run_cli("list")
    # BUG-CORE-11: trailing flag with no value must not raise IndexError
    run_cli("edit", "nightly", "--disabled", "--orchestrator", "--model")
    assert auto.load()["nightly"]["kind"] == "orchestrator" and auto.load()["nightly"]["enabled"] is False
    run_cli("edit", "nightly", "--agentic", "--prompt", "back to agent")
    assert "kind" not in auto.load()["nightly"]

    with mock.patch.object(auto, "spawn") as m_spawn:
        run_cli("run", "nightly")
        m_spawn.assert_called_once_with("nightly")

    # BUG-CORE-8: runs CLI tolerates blank and corrupt JSON lines
    (auto.DIR / "runs.jsonl").write_text(
        "\n{bad json\n"
        + json.dumps({"ts": 1700000000, "name": "nightly", "status": "ok", "engine": "claude", "secs": 4, "summary": "done"})
        + "\n   \n"
    )
    assert "nightly" in run_cli("runs", "nightly")
    assert "removed nightly" in run_cli("rm", "nightly")
    assert "nightly" not in auto.load()

    with (
        mock.patch.object(auto.Path, "home", return_value=gl_home),
        mock.patch.object(auto.subprocess, "run") as m_run,
        mock.patch.object(auto.sys, "platform", "darwin"),
    ):
        assert "launch agent loaded" in run_cli("install")
        assert (gl_home / "Library/LaunchAgents/greenlight-auto.plist").is_file()
        assert m_run.call_count == 2
        tmux_plist = gl_home / "Library/LaunchAgents/dev.greenlight.tmux.plist"
        tmux_plist.write_text("x")
        m_run.reset_mock()
        m_run.return_value = auto.subprocess.CompletedProcess([], 113, "", "")
        out = run_cli("uninstall")
        assert "greenlight-auto launch agent removed" in out
        assert "dev.greenlight.tmux launch agent removed" in out
        assert not (gl_home / "Library/LaunchAgents/greenlight-auto.plist").exists()
        assert not tmux_plist.exists()
        out2 = run_cli("uninstall")
        assert "greenlight-auto launch agent not installed" in out2 and "dev.greenlight.tmux" not in out2

    with (
        mock.patch.object(auto.Path, "home", return_value=gl_home),
        mock.patch.object(auto.subprocess, "run") as m_run,
        mock.patch.object(auto.sys, "platform", "linux"),
    ):
        unit_dir = gl_home / ".config/systemd/user"
        # Fresh install failing without systemd leaves no unit files behind (both OSError and CalledProcessError).
        for err in (FileNotFoundError("systemctl"), auto.subprocess.CalledProcessError(1, "systemctl")):
            m_run.side_effect = err
            with pytest.raises(SystemExit, match="needs systemd"):
                run_cli("install")
            assert not list(unit_dir.glob("greenlight-auto.*"))
        m_run.side_effect = None
        m_run.reset_mock()
        assert "greenlight-auto.timer enabled" in run_cli("install")
        assert (gl_home / ".config/systemd/user/greenlight-auto.service").is_file()
        assert (gl_home / ".config/systemd/user/greenlight-auto.timer").is_file()
        assert m_run.call_count == 2
        svc = unit_dir / "greenlight-auto.service"
        tmr = unit_dir / "greenlight-auto.timer"
        # Failed reinstall (daemon-reload succeeds, enable fails) restores pre-existing unit files and reloads them.
        svc.write_text("# custom existing service\n")
        tmr.write_text("# custom existing timer\n")
        m_run.reset_mock()
        m_run.side_effect = [None, auto.subprocess.CalledProcessError(1, "systemctl"), None]
        with pytest.raises(SystemExit, match="needs systemd"):
            run_cli("install")
        assert svc.read_text() == "# custom existing service\n"
        assert tmr.read_text() == "# custom existing timer\n"
        assert [c.args[0] for c in m_run.call_args_list] == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "greenlight-auto.timer"],
            ["systemctl", "--user", "daemon-reload"],
        ]
        # Uninstall without systemd still removes existing unit files and suppresses daemon-reload OSError.
        m_run.side_effect = FileNotFoundError("systemctl")
        assert "greenlight-auto.timer removed" in run_cli("uninstall")
        assert not list(unit_dir.glob("greenlight-auto.*"))
        assert "not installed" in run_cli("uninstall")


def test_tick_removes_pid_files_of_killed_runs(gl_home):
    import fcntl
    dead = subprocess.Popen(["true"])
    dead.wait()
    (gl_home / "auto").mkdir(exist_ok=True)
    gone = [gl_home / "auto" / "nightly.pid", gl_home / f"orchestrator-phase-{dead.pid}.pid"]
    kept = [
        gl_home / "auto" / "live.pid",
        gl_home / "auto" / "locked.pid",
        gl_home / "auto" / "huge.pid",
        gl_home / f"orchestrator-phase-{os.getpid()}.pid",  # that tick's next phase writes to it
    ]
    for f, val in zip(gone + kept, (str(dead.pid), json.dumps({"phase": dead.pid}), str(os.getpid()), str(dead.pid), str(10**30), json.dumps({"phase": dead.pid})), strict=True):
        f.write_text(val)
    with (gl_home / "auto" / "locked.lock").open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        auto.tick()
    assert not any(f.exists() for f in gone) and all(f.exists() for f in kept)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_install_keeps_greenlight_home_and_ignores_a_broken_automations_file(platform, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(auto._paths, "own_home", lambda: True)  # this temporary home plays the account's own
    state = tmp_path / "my state & more"
    state.mkdir()
    (state / "automations.json").write_text("{")
    monkeypatch.setenv("GREENLIGHT_HOME", str(state))
    monkeypatch.setattr(auto.Path, "home", classmethod(lambda cls: tmp_path / "user"))
    monkeypatch.setattr(auto.sys, "platform", platform)
    monkeypatch.setattr(auto.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    linger_dir = tmp_path / "linger"
    monkeypatch.setattr(auto, "LINGER_DIR", linger_dir)
    monkeypatch.setattr(auto.getpass, "getuser", lambda: "alice")
    monkeypatch.setattr(auto.sys, "argv", ["auto.py", "install"])
    auto.main()
    if platform == "darwin":
        pl = plistlib.loads((tmp_path / "user/Library/LaunchAgents/greenlight-auto.plist").read_bytes())
        assert pl["EnvironmentVariables"] == {"PATH": os.environ["PATH"], "GREENLIGHT_HOME": str(state)}
    else:
        assert f'"GREENLIGHT_HOME={state}"' in (tmp_path / "user/.config/systemd/user/greenlight-auto.service").read_text()
        assert "loginctl enable-linger" in capsys.readouterr().out
        linger_dir.mkdir()
        (linger_dir / "alice").write_text("")
        auto.main()
        assert "loginctl enable-linger" not in capsys.readouterr().out


@pytest.mark.parametrize("script", ["auto.py", "phone_api.py"])
def test_a_temporary_home_never_reaches_the_real_service_manager(script, tmp_path):
    """The service manager is the account's, whatever HOME says: verifying an uninstall in a temporary HOME turned the host's
    real timer off (#870)."""
    home, state, bin_, log = (tmp_path / d for d in ("home", "state", "bin", "calls"))
    for d in (home, state, bin_):
        d.mkdir()
    (state / "config.json").write_text(json.dumps({"phone": {"enabled": True}}))
    for tool in ("systemctl", "launchctl"):
        (bin_ / tool).write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n')
        (bin_ / tool).chmod(0o755)
    env = {**os.environ, "HOME": str(home), "GREENLIGHT_HOME": str(state), "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"}

    def run(*args):
        p = subprocess.run([sys.executable, str(Path(auto.__file__).with_name(script)), *args], env=env, capture_output=True, text=True, timeout=60, check=False)
        assert not log.exists(), log.read_text()
        assert p.returncode == 0 and "isn't this account's home" in p.stdout, p
        return [f for f in home.rglob("greenlight-*") if f.is_file()]
    assert not run("uninstall")  # nothing there: still says why the real one is left alone
    assert run("install")
    if script == "auto.py":
        assert run("install", "--if-missing")
    assert not run("uninstall")


def test_install_if_missing_and_custom_home(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(auto._paths, "own_home", lambda: True)  # this temporary home plays the account's own
    monkeypatch.delenv("GREENLIGHT_HOME", raising=False)
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    default_gl = fake_home / ".greenlight"
    custom_gl = tmp_path / "custom-gl"
    default_gl.mkdir()
    custom_gl.mkdir()
    ok_cp = auto.subprocess.CompletedProcess([], 0)
    inactive_cp = auto.subprocess.CompletedProcess([], 3)

    def run_for(state_dir, *argv):
        monkeypatch.setitem(auto.__dict__, "STATE", state_dir)
        monkeypatch.setitem(auto.__dict__, "FILE", state_dir / "automations.json")
        monkeypatch.setitem(auto.__dict__, "DIR", state_dir / "auto")
        with mock.patch.object(auto.sys, "argv", ["auto.py", *argv]):
            auto.main()
        return capsys.readouterr().out

    # macOS: rollback on failed load, loaded vs unloaded existing plist, binary/corrupt plist, explicit default home, uninstall clears last_tick
    with (
        mock.patch.object(auto.Path, "home", return_value=fake_home),
        mock.patch.object(auto.subprocess, "run", return_value=ok_cp) as m_run,
        mock.patch.object(auto.sys, "platform", "darwin"),
    ):
        plist_path = fake_home / "Library/LaunchAgents/greenlight-auto.plist"
        # Failed launchctl load rolls back the newly written plist so Retry really installs and loads it
        m_run.side_effect = [ok_cp, auto.subprocess.CalledProcessError(1, "launchctl")]
        with pytest.raises(SystemExit, match="Couldn't load"):
            run_for(default_gl, "install", "--if-missing")
        assert not plist_path.exists()
        m_run.side_effect = None
        m_run.reset_mock()
        assert "launch agent loaded" in run_for(default_gl, "install", "--if-missing")
        pl = plistlib.loads(plist_path.read_bytes())
        assert "GREENLIGHT_HOME" not in pl["EnvironmentVariables"]
        assert m_run.call_count == 2
        # Existing loaded plist is preserved without calling load again
        orig = plist_path.read_text() + "<!-- custom -->\n"
        plist_path.write_text(orig)
        m_run.reset_mock()
        assert "already installed" in run_for(default_gl, "install", "--if-missing")
        assert plist_path.read_text() == orig and [c.args[0] for c in m_run.call_args_list] == [["launchctl", "list", "greenlight-auto"]]
        # Existing unloaded plist is preserved and loaded (not overwritten)
        m_run.reset_mock()
        m_run.side_effect = [inactive_cp, ok_cp]
        assert "launch agent loaded" in run_for(default_gl, "install", "--if-missing")
        assert plist_path.read_text() == orig
        assert [c.args[0] for c in m_run.call_args_list] == [["launchctl", "list", "greenlight-auto"], ["launchctl", "load", "-w", str(plist_path)]]
        m_run.side_effect = None
        # Different state folder refuses to overwrite the existing default timer
        m_run.reset_mock()
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(custom_gl, "install", "--if-missing")
        assert plist_path.read_text() == orig and m_run.call_count == 0
        # Binary plist with custom home is detected (conflict for default home); explicit default home matches default; corrupt plist fails closed
        plist_path.write_bytes(plistlib.dumps({"Label": "greenlight-auto", "EnvironmentVariables": {"GREENLIGHT_HOME": str(custom_gl)}}, fmt=plistlib.FMT_BINARY))
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(default_gl, "install", "--if-missing")
        plist_path.write_bytes(plistlib.dumps({"Label": "greenlight-auto", "EnvironmentVariables": {"GREENLIGHT_HOME": str(default_gl)}}))
        assert "already installed" in run_for(default_gl, "install", "--if-missing")
        plist_path.write_bytes(b"not a plist")
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(default_gl, "install", "--if-missing")
        # Plain reinstall failure after unload restores the old plist and reloads it
        old_plist = plistlib.dumps({"Label": "greenlight-auto", "EnvironmentVariables": {"GREENLIGHT_HOME": str(custom_gl)}})
        plist_path.write_bytes(old_plist)
        m_run.reset_mock()
        m_run.side_effect = [ok_cp, auto.subprocess.CalledProcessError(1, "launchctl"), ok_cp]
        with pytest.raises(SystemExit, match="Couldn't load"):
            run_for(default_gl, "install")
        assert plist_path.read_bytes() == old_plist
        assert [c.args[0] for c in m_run.call_args_list] == [
            ["launchctl", "unload", str(plist_path)],
            ["launchctl", "load", "-w", str(plist_path)],
            ["launchctl", "load", "-w", str(plist_path)],
        ]
        m_run.side_effect = None
        # Cross-home uninstall clears the removed unit's last_tick without touching the invoking home's
        (default_gl / "auto").mkdir(exist_ok=True)
        (custom_gl / "auto").mkdir(exist_ok=True)
        (default_gl / "auto/last_tick").write_text("1")
        (custom_gl / "auto/last_tick").write_text("1")
        assert "removed" in run_for(default_gl, "uninstall")
        assert not (custom_gl / "auto/last_tick").exists()
        assert (default_gl / "auto/last_tick").exists()
        (default_gl / "auto/last_tick").unlink()
        # Fresh install with a custom state folder writes GREENLIGHT_HOME into the plist
        assert "launch agent loaded" in run_for(custom_gl, "install", "--if-missing")
        pl2 = plistlib.loads(plist_path.read_bytes())
        assert pl2["EnvironmentVariables"]["GREENLIGHT_HOME"] == str(custom_gl.absolute())
        assert "already installed" in run_for(custom_gl, "install", "--if-missing")

    # Linux: custom GREENLIGHT_HOME, inactive timer re-enable, partial unit preservation, unquoted/multi-var/EnvironmentFile parsing, uninstall & cron
    with (
        mock.patch.object(auto.Path, "home", return_value=fake_home),
        mock.patch.object(auto.subprocess, "run", return_value=ok_cp) as m_run,
        mock.patch.object(auto.sys, "platform", "linux"),
        mock.patch.object(auto, "LINGER_DIR", tmp_path / "linger"),
    ):
        unit_dir = fake_home / ".config/systemd/user"
        svc, tmr = unit_dir / "greenlight-auto.service", unit_dir / "greenlight-auto.timer"
        assert "greenlight-auto.timer enabled" in run_for(custom_gl, "install", "--if-missing")
        assert f'"GREENLIGHT_HOME={custom_gl.absolute()}"' in svc.read_text()
        m_run.reset_mock()
        assert "already installed" in run_for(custom_gl, "install", "--if-missing")
        assert [c.args[0] for c in m_run.call_args_list] == [["systemctl", "--user", "is-active", "--quiet", "greenlight-auto.timer"]]
        # Disabled/inactive timer with matching units is re-enabled without overwriting unit files
        custom_svc = svc.read_text() + "# keep-svc\n"
        custom_tmr = tmr.read_text() + "# keep-tmr\n"
        svc.write_text(custom_svc)
        tmr.write_text(custom_tmr)
        m_run.reset_mock()
        m_run.side_effect = [inactive_cp, ok_cp, ok_cp]
        assert "greenlight-auto.timer enabled" in run_for(custom_gl, "install", "--if-missing")
        assert svc.read_text() == custom_svc and tmr.read_text() == custom_tmr
        m_run.side_effect = None
        # Partial install: existing conflicting svc without timer is rejected and preserved
        tmr.unlink()
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(default_gl, "install", "--if-missing")
        assert svc.read_text() == custom_svc and not tmr.exists()
        # Partial install rollback does not write a preserved read-only svc and cleanly unlinks newly created timer
        svc.chmod(0o444)
        try:
            m_run.side_effect = auto.subprocess.CalledProcessError(1, "systemctl")
            with pytest.raises(SystemExit, match="needs systemd"):
                run_for(custom_gl, "install", "--if-missing")
            assert svc.read_text() == custom_svc and not tmr.exists()
        finally:
            svc.chmod(0o644)
            m_run.side_effect = None
        # Partial install: matching svc without timer preserves svc and writes only timer
        assert "greenlight-auto.timer enabled" in run_for(custom_gl, "install", "--if-missing")
        assert svc.read_text() == custom_svc and tmr.is_file()
        # Partial install: existing timer without svc preserves timer and writes only svc
        svc.unlink()
        tmr.write_text(custom_tmr)
        assert "greenlight-auto.timer enabled" in run_for(custom_gl, "install", "--if-missing")
        assert tmr.read_text() == custom_tmr and svc.is_file()
        # Unquoted, multi-var, explicit-default, non-UTF-8, and EnvironmentFile systemd parsing
        svc.write_text(f"[Service]\nEnvironment=GREENLIGHT_HOME={custom_gl}\nExecStart=/bin/true\n")
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(default_gl, "install", "--if-missing")
        svc.write_text(f'[Service]\nEnvironment="PATH=/bin" "GREENLIGHT_HOME={custom_gl}"\nExecStart=/bin/true\n')
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(default_gl, "install", "--if-missing")
        svc.write_text(f"[Service]\nEnvironment=GREENLIGHT_HOME={default_gl}\nExecStart=/bin/true\n")
        assert "already installed" in run_for(default_gl, "install", "--if-missing")
        svc.write_bytes(b"\xff\xfe")
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(default_gl, "install", "--if-missing")
        svc.write_text("[Service]\nEnvironmentFile=/etc/default/greenlight\nExecStart=/bin/true\n")
        with pytest.raises(SystemExit, match="another state folder"):
            run_for(default_gl, "install", "--if-missing")
        # Cross-home uninstall clears the removed unit's last_tick; a fresh cron last_tick satisfies --if-missing without systemd
        svc.write_text(f"[Service]\nEnvironment=GREENLIGHT_HOME={custom_gl}\nExecStart=/bin/true\n")
        (default_gl / "auto").mkdir(exist_ok=True)
        (custom_gl / "auto").mkdir(exist_ok=True)
        (default_gl / "auto/last_tick").write_text("1")
        (custom_gl / "auto/last_tick").write_text("1")
        assert "removed" in run_for(default_gl, "uninstall")
        assert not (custom_gl / "auto/last_tick").exists()
        assert (default_gl / "auto/last_tick").exists()
        m_run.side_effect = FileNotFoundError("systemctl")
        assert "already ticking" in run_for(default_gl, "install", "--if-missing")


def test_a_minute_the_timer_steps_over_still_runs(gl_home):
    """launchd counts 60 s from start to start, so the ticks drift and one minute in a few days gets none."""
    auto.save({"daily": {"schedule": "0 9 * * *", "prompt": "check", "enabled": True}})
    nine = int(time.mktime((2026, 10, 23, 9, 0, 0, 0, 0, -1)))

    def started(*ticks):
        (gl_home / "auto" / "last_tick").unlink(missing_ok=True)
        with mock.patch.object(auto, "spawn") as spawn, mock.patch.object(auto, "poll_microticks", return_value=True), \
                mock.patch.object(auto, "deploy_copy"):
            for t in ticks:
                auto.tick(now=nine + t)
        return spawn.call_count
    assert started(-1, 60) == 1  # 08:59:59, then 09:01:00: 09:00 got no tick
    assert started(-60, 0, 60) == 1  # the usual case
    assert started(-30, 1, 118) == 1
    assert started(1, 40) == 2  # a second tick in one minute (by hand) starts what's due, so one just switched on runs
    assert started(5) == 1  # the very first tick
    assert started(-60, 4 * 60 + 59) == 1  # a busy machine held it back for five minutes
    assert started(-3600, 1800) == 0  # asleep from 08:00 to 09:30: not started late
    assert started(7200, 0) == 1  # the clock was set back


def test_automations_added_together_are_all_kept(gl_home):
    """Each command reads the file, changes it and writes it back: without a lock the last one wins."""
    env = {**os.environ, "GREENLIGHT_HOME": str(gl_home)}
    script = Path(auto.__file__)
    # every reader is slow, so the commands overlap on any machine
    slow = "import time, auto; load = auto.load; auto.load = lambda: (load(), time.sleep(.3))[0]; auto.main()"
    names = [f"job{i}" for i in range(4)]
    procs = [subprocess.Popen([sys.executable, "-c", slow, "add", n, "--schedule", "0 9 * * *", "--prompt", "x"],
                              cwd=script.parent, env=env, stdout=subprocess.DEVNULL) for n in names]
    assert [p.wait(timeout=60) for p in procs] == [0] * len(names)
    assert sorted(json.loads((gl_home / "automations.json").read_text())) == names


def test_automation_falls_back_when_claude_never_ran(signed_in_agents, gl_home, tmp_path, monkeypatch):
    import io

    claude = tmp_path / "claude"
    codex = tmp_path / "codex"
    codex.write_text("#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n"
                     "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'auto codex ok'}}))\n"
                     "print(json.dumps({'type': 'turn.completed'}))\n")
    codex.chmod(0o755)
    monkeypatch.setitem(auto.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setitem(auto.CONFIG, "harnesses", {
        "claude": {"bin": str(claude), "bypass": True},
        "codex": {"bin": str(codex), "bypass": True},
    })

    def run_case(body):
        claude.write_text("#!/bin/sh\n" + body + "\n")
        claude.chmod(0o755)
        return auto._run_candidates({"prompt": "check", "provider": "claude", "cwd": str(tmp_path)}, io.StringIO())

    for body in (
        'echo "error: unknown option \'--include-partial-messages\'" >&2; exit 1',
        "echo 'TypeError: undefined is not a function' >&2; exit 1",
        "echo 'env: node: No such file or directory' >&2; exit 127",
    ):
        rec = run_case(body)
        assert rec["status"] == "ok" and rec["engine"] == "codex", (body, rec)

    for body in ("echo 'API Error: 500'; exit 1", "echo 'partial work'; exit 127", "kill -TERM $$"):
        rec = run_case(body)
        assert rec["status"] == "failed" and rec["engine"] == "claude", (body, rec)

    # A run that did some work and then failed keeps its error in the summary, which is only the end of the output
    step = json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "true", "description": "Check another repository for changes"}}]}})
    rec = run_case(f"for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo '{step}'; done; echo 'Error: connection timed out' >&2; exit 1")
    assert rec["status"] == "failed" and rec["summary"].endswith("Error: connection timed out"), rec
    # a JSON log line on stderr is no rate limit: the run had started, so nothing else may repeat it
    rec = run_case(f"echo '{step}'; echo '{{\"level\": \"debug\", \"message\": \"retry succeeded after HTTP 429\"}}' >&2; exit 1")
    assert rec["status"] == "failed" and rec["engine"] == "claude", rec
    # a run that worked keeps its reply there, whatever it warned about on stderr
    done = json.dumps({"type": "result", "is_error": False, "result": "all clear"})
    rec = run_case(f"echo '{done}'; echo 'npm warn deprecated' >&2")
    assert rec["status"] == "ok" and rec["engine"] == "claude" and rec["summary"].endswith("all clear"), rec

    # A timeout keeps both streams, and a final JSON line without a trailing newline stays parseable
    partial_json = json.dumps({"type": "result", "is_error": False, "result": "partial reply", "usage": {"input_tokens": 7, "output_tokens": 3}})
    monkeypatch.setattr(auto, "_run_isolated", lambda *a, **kw: (_ for _ in ()).throw(
        subprocess.TimeoutExpired(a[0], 1, output=partial_json.encode(), stderr=b"stderr warning")))
    out, code, toks = auto.agent({"prompt": "check", "provider": "claude", "cwd": str(tmp_path)}, "claude", io.StringIO())
    assert code == 124 and "partial reply" in out and "stderr warning" in out and toks.get("in_tokens") == 7, (out, code, toks)


def test_timed_out_agent_and_precheck_kill_child_writers_and_keep_partial_output(signed_in_agents, gl_home, tmp_path, monkeypatch):
    """Issue #1052: timed-out agent and shell precheck kill their owned process group before clearing the live marker."""
    import io

    # 1. Timed-out agent: spawns a delayed child writer in its process group, prints partial JSON + stderr, then hangs
    agent_sentinel = tmp_path / "agent-late.txt"
    partial_json = json.dumps({"type": "result", "is_error": False, "result": "partial agent work",
                               "usage": {"input_tokens": 11, "output_tokens": 4}})
    fake_claude = tmp_path / "claude"
    fake_claude.write_text(
        "#!/bin/sh\n"
        f"printf '%s' '{partial_json}'\n"
        "printf 'agent stderr note\\n' >&2\n"
        f'(sleep 0.5; echo late > "{agent_sentinel}") &\n'
        "sleep 10\n"
    )
    fake_claude.chmod(0o755)
    monkeypatch.setitem(auto.CONFIG, "agents", ["claude"])
    monkeypatch.setitem(auto.CONFIG, "harnesses", {"claude": {"bin": str(fake_claude), "bypass": True}})
    monkeypatch.setattr(auto, "AGENT_TIMEOUT_UNIT", 0.25)

    out, code, toks = auto.agent({"prompt": "check", "provider": "claude", "cwd": str(tmp_path), "timeout": 1}, "claude", io.StringIO())
    assert code == 124 and "partial agent work" in out and "agent stderr note" in out and "[timed out]" in out
    assert toks.get("in_tokens") == 11 and toks.get("out_tokens") == 4

    auto.save({"agent-job": {"schedule": "* * * * *", "prompt": "check", "provider": "claude", "cwd": str(tmp_path), "timeout": 1}})
    auto.execute("agent-job")
    assert not auto.alive("agent-job") and not (auto.DIR / "agent-job.pid").exists()
    rec = json.loads((auto.DIR / "runs.jsonl").read_text().splitlines()[-1])
    assert rec["status"] == "failed" and rec["engine"] == "claude" and rec.get("in_tokens") == 11
    assert "[timed out]" in Path(rec["log"]).read_text() and "partial agent work" in Path(rec["log"]).read_text()

    # 2. Timed-out shell precheck: spawns a delayed child writer, prints partial output, then hangs
    precheck_sentinel = tmp_path / "precheck-late.txt"
    monkeypatch.setattr(auto, "PRECHECK_TIMEOUT", 0.25)
    monkeypatch.setattr(auto, "agent", lambda *a: (_ for _ in ()).throw(AssertionError("agent must not run after precheck timeout")))
    auto.save({"precheck-job": {
        "schedule": "* * * * *",
        "prompt": "check",
        "cwd": str(tmp_path),
        "precheck": f'printf "checking %s\\n" partial; printf "err %s\\n" partial >&2; (sleep 0.5; echo late > "{precheck_sentinel}") & sleep 10',
    }})
    auto.execute("precheck-job")
    assert not auto.alive("precheck-job") and not (auto.DIR / "precheck-job.pid").exists()
    rec2 = json.loads((auto.DIR / "runs.jsonl").read_text().splitlines()[-1])
    assert rec2["status"] == "failed" and rec2["summary"] == "precheck timed out"
    precheck_log = Path(rec2["log"]).read_text()
    assert "checking partial" in precheck_log and "err partial" in precheck_log and "[timed out]" in precheck_log

    # Wait past both delayed writers' windows: neither sentinel may appear after failure
    time.sleep(0.8)
    assert not agent_sentinel.exists(), "timed-out agent child wrote after failure"
    assert not precheck_sentinel.exists(), "timed-out precheck child wrote after failure"


def test_timed_out_precheck_bounds_reaping_and_preserves_detached_service(gl_home, tmp_path, monkeypatch):
    """An intentionally detached service in its own session survives a timeout without hanging reaping."""
    import contextlib
    import signal

    detached_pid_file = tmp_path / "detached.pid"
    detached_ok = tmp_path / "detached.ok"
    in_group_late = tmp_path / "in-group-late.txt"
    helper = tmp_path / "spawn_detached.py"
    detached_cmd = f'sleep 0.6; printf alive > "{detached_ok}"; sleep 5'
    helper.write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"detached = subprocess.Popen(['/bin/sh', '-c', {detached_cmd!r}], start_new_session=True)\n"
        f"Path({str(detached_pid_file)!r}).write_text(str(detached.pid))\n"
        "sys.stdout.write('partial before timeout\\n'); sys.stdout.flush()\n"
        "time.sleep(10)\n"
    )
    monkeypatch.setattr(auto, "PRECHECK_TIMEOUT", 0.45)
    monkeypatch.setattr(auto, "_KILL_DRAIN_TIMEOUT", 0.2)
    monkeypatch.setattr(auto, "_KILL_REAP_TIMEOUT", 0.5)
    auto.save({"detached-job": {
        "schedule": "* * * * *",
        "prompt": "check",
        "cwd": str(tmp_path),
        "precheck": f'({sys.executable} "{helper}") & (sleep 0.85; echo late > "{in_group_late}") & sleep 10',
    }})
    t0 = time.monotonic()
    try:
        auto.execute("detached-job")
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"reaping hung on detached service holding pipes ({elapsed:.2f}s)"
        assert not auto.alive("detached-job") and not (auto.DIR / "detached-job.pid").exists()
        rec = json.loads((auto.DIR / "runs.jsonl").read_text().splitlines()[-1])
        assert rec["status"] == "failed" and rec["summary"] == "precheck timed out"
        assert "partial before timeout" in Path(rec["log"]).read_text()
        deadline = time.monotonic() + 2.0
        while not detached_ok.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert detached_ok.exists() and detached_ok.read_text() == "alive"
        time.sleep(0.3)
        assert not in_group_late.exists()
    finally:
        if detached_pid_file.exists():
            with contextlib.suppress(OSError, ValueError):
                os.killpg(int(detached_pid_file.read_text()), signal.SIGKILL)


def _late_writer(tmp_path, delay=1.5):
    """(script, started, late): a command that says it runs, then writes `late` `delay` s later."""
    started, late = tmp_path / "started", tmp_path / "late"
    return f'echo $$ > "{started}"; sleep {delay}; echo late > "{late}"', started, late


def _assert_stopped(started, late):
    assert started.exists(), "the writer never started: this proves nothing"
    pid = int(started.read_text())
    with pytest.raises((ProcessLookupError, PermissionError)):  # gone when the run returns (EPERM: all zombies, on macOS)
        os.killpg(pid, 0)
    time.sleep(1.8)
    assert not late.exists(), "a timed-out run's child wrote after it failed"


@pytest.mark.parametrize("own", ["group", "session"])
def test_timed_out_agent_stops_tool_commands_in_their_own_session(signed_in_agents, tmp_path, monkeypatch, own):
    """Claude, Codex and agy start each tool command in a new session, which a kill of the agent's group misses."""
    script, started, late = _late_writer(tmp_path)
    fake = tmp_path / "claude"
    kw = "process_group=0" if own == "group" else "start_new_session=True"
    fake.write_text(f"#!{sys.executable}\nimport subprocess\nsubprocess.run(['/bin/sh', '-c', {script!r}], {kw}, "
                    "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n")
    fake.chmod(0o755)
    monkeypatch.setitem(auto.CONFIG, "harnesses", {"claude": {"bin": str(fake), "bypass": True}})
    monkeypatch.setattr(auto, "AGENT_TIMEOUT_UNIT", 1)
    _, code, _ = auto.agent({"prompt": "check", "provider": "claude", "cwd": str(tmp_path), "timeout": 1}, "claude", io.StringIO())
    assert code == 124
    _assert_stopped(started, late)


def test_timed_out_precheck_stops_a_child_in_its_own_group(tmp_path):
    """`timeout` and `set -m` put a command in a new group of the same session; its closed pipes end the drain at once."""
    script, started, late = _late_writer(tmp_path)
    helper = tmp_path / "own_group.py"
    helper.write_text(f"import os\nos.setpgid(0, 0)\nos.execv('/bin/sh', ['/bin/sh', '-c', {script!r}])\n")
    with pytest.raises(subprocess.TimeoutExpired):
        auto._run_isolated(f'"{sys.executable}" "{helper}" >/dev/null 2>&1; echo done', shell=True, timeout=0.8)
    _assert_stopped(started, late)


def test_timed_out_run_is_gone_before_it_returns(tmp_path, monkeypatch):
    """The live marker clears next, so returning waits for the killed groups to go, but not for ever."""
    real, probes = auto._signal_group, []

    def slow_to_die(group, sig):
        if sig:
            return real(group, sig)
        probes.append(group)
        return stuck or len(probes) < 4

    monkeypatch.setattr(auto, "_signal_group", slow_to_die)
    monkeypatch.setattr(auto, "_KILL_REAP_TIMEOUT", 0.5)
    for stuck in (False, True):
        probes.clear()
        with pytest.raises(subprocess.TimeoutExpired):
            t0 = time.monotonic()
            auto._run_isolated(["sleep", "30"], timeout=0.1)
        assert len(probes) >= 4 and time.monotonic() - t0 < 10


@pytest.fixture
def interruptible():
    """A shell's background job starts with SIGINT ignored, and Python then never raises KeyboardInterrupt."""
    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, old)


def test_interrupted_run_stops_its_children(interruptible, tmp_path):
    script, started, late = _late_writer(tmp_path)

    def interrupt():
        deadline = time.monotonic() + 20
        while not (started.exists() and started.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        auto._run_isolated(f"({script}) & sleep 30", shell=True, timeout=60)
    _assert_stopped(started, late)


def test_interrupt_after_the_shell_exited_stops_what_it_left_running(interruptible, tmp_path):
    """communicate() reaps an exited shell while it handles the interrupt; its child still holds the pipes."""
    script, started, late = _late_writer(tmp_path)
    real = subprocess.Popen._communicate

    def interrupted(p, *args):
        deadline = time.monotonic() + 20
        while not (started.exists() and started.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)  # the shell has nothing left to do but exit; nobody has reaped it yet
        signal.raise_signal(signal.SIGINT)
        return real(p, *args)

    with mock.patch.object(subprocess.Popen, "_communicate", interrupted), pytest.raises(KeyboardInterrupt):
        auto._run_isolated(f"({script}) & exit 0", shell=True, timeout=60)
    _assert_stopped(started, late)


def test_second_interrupt_kills_and_reaps_the_run(monkeypatch):
    seen = mock.Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(auto, "_owned_groups", seen)
    with pytest.raises(KeyboardInterrupt):
        auto._run_isolated(["sleep", "30"], timeout=0.1)
    with pytest.raises(ProcessLookupError):  # not stopped, and not a zombie
        os.kill(seen.call_args.args[0], 0)


def test_interrupt_during_the_kill_waits_until_all_are_killed(interruptible, monkeypatch):
    """Interrupted between two kills, the other groups would stay stopped for ever."""
    real, killed = auto._signal_group, []

    def interrupted(group, sig):
        if sig == signal.SIGKILL:
            if not killed:
                signal.raise_signal(signal.SIGINT)
            killed.append(group)
        return real(group, sig)

    monkeypatch.setattr(auto, "_signal_group", interrupted)
    tool = "import subprocess\nsubprocess.run(['sleep', '30'], start_new_session=True)\n"
    with pytest.raises(KeyboardInterrupt):
        auto._run_isolated([sys.executable, "-c", tool], timeout=1.2, tree=True)
    assert len(killed) == 2
    for group in killed:
        with pytest.raises((ProcessLookupError, PermissionError)):
            os.killpg(group, 0)
    assert signal.SIGINT not in signal.pthread_sigmask(signal.SIG_BLOCK, ())


@pytest.mark.parametrize("tool_exits", [False, True])
def test_group_started_while_the_run_is_listed_is_stopped_too(tmp_path, monkeypatch, tool_exits):
    """A tool command in its own session runs on while `ps` reads, so one listing can miss the group it starts next. When it
    then exits and a nested agent reaps it, only the first listing knew its session."""
    writer, started, late = _late_writer(tmp_path)
    go, reaped = tmp_path / "go", tmp_path / "reaped"
    start = "Popen" if tool_exits else "run"
    tool = (f"import os, subprocess, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.01)\n"
            f"subprocess.{start}(['/bin/sh', '-c', {writer!r}], process_group=0, stdin=subprocess.DEVNULL, "
            f"stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n")
    root = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {tool!r}], start_new_session=True)\n"
    if tool_exits:
        nested = f"{root}open({str(reaped)!r}, 'w').close()\nimport time\ntime.sleep(30)\n"
        root = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {nested!r}], start_new_session=True)\n"
    real = auto._owned_groups

    def slow_listing(run, tree, known):
        groups = real(run, tree, known)
        if not go.exists():
            assert len(groups) == 2 + tool_exits, "the tool command wasn't running yet: this proves nothing"
            go.touch()
            deadline = time.monotonic() + 20
            while not (started.exists() and started.read_text().strip() and reaped.exists() == tool_exits) and time.monotonic() < deadline:
                time.sleep(0.01)
        return groups

    monkeypatch.setattr(auto, "_owned_groups", slow_listing)
    with pytest.raises(subprocess.TimeoutExpired):
        auto._run_isolated([sys.executable, "-c", root], timeout=1.5, tree=True)
    assert reaped.exists() == tool_exits
    _assert_stopped(started, late)


@pytest.mark.parametrize("same_session", [True, False])
def test_timed_out_agent_and_an_orphan_of_its_tool_command(tmp_path, same_session):
    """An orphan in a live tool command's session is still the run's; one that got a session of its own is a service, and lives on."""
    writer, started, late = _late_writer(tmp_path, delay=2)
    # the launcher exits at once, so the writer's parent is init; it sits in its own group, or its own session
    own = "process_group=0" if same_session else "start_new_session=True"
    launcher = (f"import subprocess\nsubprocess.Popen(['/bin/sh', '-c', {writer!r}], {own}, stdin=subprocess.DEVNULL, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n")
    tool = f"import subprocess, sys, time\nsubprocess.run([sys.executable, '-c', {launcher!r}])\ntime.sleep(30)\n"
    root = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {tool!r}], start_new_session=True)\n"
    with pytest.raises(subprocess.TimeoutExpired):
        auto._run_isolated([sys.executable, "-c", root], timeout=1.2, tree=True)
    if same_session:
        _assert_stopped(started, late)
        return
    assert started.exists()
    deadline = time.monotonic() + 10
    while not late.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert late.exists(), "a service the agent detached was killed"


@pytest.mark.parametrize("broken", [FileNotFoundError("ps"), subprocess.TimeoutExpired("ps", 5), "1 2\n"])
def test_run_is_killed_when_ps_cannot_list_it(monkeypatch, broken):
    ps = mock.Mock(side_effect=broken) if isinstance(broken, Exception) else mock.Mock(return_value=mock.Mock(stdout=broken))
    monkeypatch.setattr(auto.subprocess, "run", ps)
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        auto._run_isolated("sleep 30 & sleep 30", shell=True, timeout=0.1)
    assert ps.called and time.monotonic() - t0 < 4  # the pipes closed, so both sleeps are dead


def test_partial_output_outlives_a_drain_that_only_waits(monkeypatch):
    """Pipes at EOF, process not reaped yet: the drain's own timeout then carries no output, and the first one's must stay."""
    monkeypatch.setattr(auto, "_kill_run", lambda *a: None)  # stands in for a process SIGKILL can't end yet
    monkeypatch.setattr(auto, "_KILL_DRAIN_TIMEOUT", 1.0)
    with pytest.raises(subprocess.TimeoutExpired) as e:
        auto._run_isolated("echo out; echo err >&2; sleep 0.9; exec >/dev/null 2>&1; sleep 2", shell=True, timeout=0.5)
    assert auto._decode_timeout_output(e.value) == ("out\n", "err\n")


def test_precheck_output_that_is_not_text(tmp_path):
    """A timeout keeps the bytes it read; a finished command's background job isn't killed over them."""
    with pytest.raises(subprocess.TimeoutExpired) as e:
        auto._run_isolated(r"printf 'a\377b'; sleep 30", shell=True, timeout=0.5)
    assert auto._decode_timeout_output(e.value) == ("a\ufffdb", "")
    with pytest.raises(subprocess.TimeoutExpired) as e:  # pipes already closed: only the drain has the output
        auto._run_isolated(r"printf 'a\377b'; echo err >&2; exec >/dev/null 2>&1; sleep 30", shell=True, timeout=0.5)
    assert auto._decode_timeout_output(e.value) == ("a\ufffdb", "err\n")
    done = tmp_path / "done"
    with pytest.raises(UnicodeDecodeError):
        auto._run_isolated(f"(sleep 0.5; echo x > '{done}') >/dev/null 2>&1 & printf '\\377'", shell=True, timeout=30)
    deadline = time.monotonic() + 10
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert done.exists()


def test_failed_orchestrator_runs_attention_check_and_superseded_phone_push_stays_live(gl_home, monkeypatch):
    """A failed orchestrator's auto.execute() runs attention.check() itself; a second failure supersedes the ping
    and phone_push.tick() quietly hands the phone the live question id (and retracts the dead one) without a second buzz."""
    import attention
    import decisions
    import fullsend
    import greenlight
    import peers
    import phone_answers
    import phone_api
    import phone_push

    key = gl_home / "push.p8"
    subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(key)],
                   check=True, capture_output=True)
    key.chmod(0o600)
    (gl_home / "config.json").write_text(json.dumps({
        "away": {"enabled": True, "start": 0, "end": 0, "tz": "UTC", "interrupt": [], "at": 1},
        "phone": {"enabled": True, "push": {"key": str(key), "key_id": "KEY1234567", "team_id": "TEAM123456"}},
    }))
    (gl_home / "last.json").write_text(json.dumps({"rows": [{
        "id": "w1", "name": "ws1", "path": "/w/1", "project": "acme/app", "forge": "github", "branch": "b1", "goal": "",
        "next": {"owner": "agent", "step": "ci_green", "action": ""},
        "mr": {"iid": 1, "ref": "#1", "state": "opened", "target_branch": "main"},
    }]}))
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    monkeypatch.setattr(fullsend, "members", dict)
    monkeypatch.setattr(fullsend, "entry", lambda r, snapshot=None: r["id"] == "w1" or None)
    monkeypatch.setattr(peers, "read_cache", lambda: {"peers": {}})
    monkeypatch.setattr(phone_push, "_quiet", {})
    monkeypatch.setattr(phone_push, "_jwt", ("", 0.0, ""))

    sent = []
    monkeypatch.setattr(phone_push, "_curl", lambda u, h, b: (sent.append((u, h, json.loads(b))) or (200, "")))
    with phone_api._devices(write=True) as doc:
        doc["devices"] = [{"id": "phone1", "name": "iPhone", "hash": "x", "paired": time.time(), "seen": time.time()}]
    assert phone_push.register(phone_api._devices, "phone1", {"token": "ab" * 32, "topic": "com.example.app", "sandbox": True})

    auto.save({
        "orch": {"schedule": "*/10 * * * *", "kind": "orchestrator", "enabled": True},
        "weekly": {"schedule": "0 9 * * 1", "prompt": "check", "precheck": "exit 2", "enabled": True},
    })
    worked = attention._worked_file()
    worked.parent.mkdir(parents=True, exist_ok=True)
    worked.touch()
    stale = time.time() - attention.STOPPED_SECS - 600
    os.utime(worked, (stale, stale))

    # Non-orchestrator failure does not invoke attention.check().
    real_check = attention.check
    check_calls = []
    monkeypatch.setattr(attention, "check", lambda *a, **kw: (check_calls.append(1), real_check(*a, **kw))[1])
    auto.execute("weekly")
    outbox = gl_home / "outbox.jsonl"
    interrupts = [e for e in map(json.loads, outbox.read_text().splitlines()) if "interrupt" in e]
    assert check_calls == [] and interrupts == []

    # Run 1: orchestrator fails -> auto.execute() itself runs attention.check() and interrupts with "stopped".
    outcomes = iter([("tick crashed #1", 1), ("tick crashed #2", 1), ("tick ok", 0)])
    monkeypatch.setattr(auto, "orchestrator", lambda a, log: next(outcomes))
    auto.execute("orch")
    assert len(check_calls) == 1
    recs = [r for r in decisions.load() if r.get("key") == "@auto-fail:orch"]
    assert len(recs) == 1 and recs[0].get("attention", {}).get("why") == "stopped"
    q1 = recs[0]["id"]
    interrupts = [e for e in map(json.loads, outbox.read_text().splitlines()) if "interrupt" in e]
    assert [(e["interrupt"], e["why"], e["stuck"]) for e in interrupts] == [(q1, "stopped", 0)]

    phone_push.tick(phone_api._devices)
    assert len(sent) == 1 and sent[0][2]["question"] == q1 and sent[0][2]["aps"]["sound"] == "default"
    assert sent[0][1]["apns-priority"] == "10" and sent[0][1]["apns-collapse-id"] == q1

    # Run 2: orchestrator fails again -> q1 is superseded by q2; no second outbox interrupt, and phone_push
    # quietly swaps the phone's notification to live q2 (matching GET /v1/questions) and retracts dead q1.
    auto.execute("orch")
    recs = [r for r in decisions.load() if r.get("key") == "@auto-fail:orch"]
    assert len(recs) == 2 and recs[0]["closed"] == "superseded" and decisions.is_open(recs[1])
    q2 = recs[1]["id"]
    assert q2 != q1
    interrupts = [e for e in map(json.loads, outbox.read_text().splitlines()) if "interrupt" in e]
    assert len(interrupts) == 1  # no second interruption on outbox

    phone_push.tick(phone_api._devices)
    assert len(sent) == 3
    _, upd_headers, upd_body = sent[1]
    assert upd_body["question"] == q2 and "sound" not in upd_body["aps"] and upd_body["aps"]["interruption-level"] == "passive"
    assert (upd_headers["apns-push-type"], upd_headers["apns-priority"], upd_headers["apns-collapse-id"]) == ("alert", "5", q1)
    assert sent[2][2]["closed"] == [q1]
    assert q2 in [q["id"] for q in phone_answers.questions()]
    phone_push.tick(phone_api._devices)
    assert len(sent) == 3  # idempotent on the next tick

    # Run 3: orchestrator recovers -> resolves @auto-fail:orch and retracts live q2.
    auto.execute("orch")
    phone_push.tick(phone_api._devices)
    assert len(sent) == 4 and sent[3][2]["closed"] == [q2]


def test_rm_and_edit_disabled_resolve_auto_fail_ping(gl_home, monkeypatch, capsys):
    import decisions

    def run_cli(*args):
        monkeypatch.setattr(sys, "argv", ["auto.py", *args])
        auto.main()
        return capsys.readouterr()

    # 1. Failing automation removed -> resolves @auto-fail:<name> in pinged.json, decisions.jsonl, and outbox.jsonl
    auto.save({"broken_rm": {"schedule": "*/30 * * * *", "prompt": "hi", "precheck": "echo fail >&2; exit 2", "enabled": True}})
    auto.execute("broken_rm")
    assert "@auto-fail:broken_rm" in auto.pinged()
    open_rm = [r for r in decisions.load() if r.get("key") == "@auto-fail:broken_rm" and decisions.is_open(r)]
    assert len(open_rm) == 1

    run_cli("rm", "broken_rm")
    assert "@auto-fail:broken_rm" not in auto.pinged()
    recs_rm = [r for r in decisions.load() if r.get("key") == "@auto-fail:broken_rm"]
    assert len(recs_rm) == 1 and recs_rm[0]["closed"] == "resolved: automation broken_rm removed"
    outbox = [json.loads(line) for line in (gl_home / "outbox.jsonl").read_text().splitlines() if line.strip()]
    assert any(e.get("resolve") == "@auto-fail:broken_rm" for e in outbox)

    # 2. Failing automation edited without disabling -> keeps @auto-fail:<name> open
    auto.save({"broken_off": {"schedule": "*/30 * * * *", "prompt": "hi", "precheck": "echo fail >&2; exit 2", "enabled": True}})
    auto.execute("broken_off")
    assert "@auto-fail:broken_off" in auto.pinged()
    run_cli("edit", "broken_off", "--schedule", "0 * * * *")
    assert "@auto-fail:broken_off" in auto.pinged()
    assert any(r.get("key") == "@auto-fail:broken_off" and decisions.is_open(r) for r in decisions.load())

    # 3. Failing automation disabled -> resolves @auto-fail:<name>
    run_cli("edit", "broken_off", "--disabled")
    assert "@auto-fail:broken_off" not in auto.pinged()
    recs_off = [r for r in decisions.load() if r.get("key") == "@auto-fail:broken_off"]
    assert len(recs_off) == 1 and recs_off[0]["closed"] == "resolved: automation broken_off disabled"
    outbox = [json.loads(line) for line in (gl_home / "outbox.jsonl").read_text().splitlines() if line.strip()]
    assert any(e.get("resolve") == "@auto-fail:broken_off" for e in outbox)


def test_provider_validation_in_cli_and_faults(gl_home, monkeypatch, capsys):
    def run_cli(*args):
        monkeypatch.setattr(sys, "argv", ["auto.py", *args])
        auto.main()
        return capsys.readouterr()

    # add rejects unknown provider and does not write automations.json
    with pytest.raises(SystemExit, match="invalid provider 'bogus'"):
        run_cli("add", "job1", "--schedule", "*/30 * * * *", "--prompt", "hi", "--provider", "bogus")
    assert auto.load() == {}

    with pytest.raises(SystemExit, match="invalid provider 'bogus'"):
        run_cli("add", "orch1", "--schedule", "*/30 * * * *", "--orchestrator", "--provider", "bogus")
    assert auto.load() == {}

    # valid harness name and alias are accepted
    run_cli("add", "job1", "--schedule", "*/30 * * * *", "--prompt", "hi", "--provider", "claude")
    assert auto.load()["job1"]["provider"] == "claude"
    run_cli("edit", "job1", "--provider", "antigravity")
    assert auto.provider(auto.load()["job1"]) == "agy"

    # edit rejects typo and leaves existing provider intact
    before = auto.load()
    with pytest.raises(SystemExit, match="invalid provider 'claud'"):
        run_cli("edit", "job1", "--provider", "claud")
    assert auto.load() == before

    # clearing provider with empty string is allowed
    run_cli("edit", "job1", "--provider", "")
    assert auto.faults(auto.load()["job1"]) == []

    # hand-edited bogus provider is flagged as a fault in faults(), list, and run
    auto.save({"hand_bad": {"schedule": "*/30 * * * *", "prompt": "hi", "provider": "bogus", "enabled": True}})
    assert auto.faults(auto.load()["hand_bad"]) == ["provider"]
    assert "broken: check its provider" in run_cli("list").out
    with pytest.raises(SystemExit, match="hand_bad is broken: check its provider"):
        run_cli("run", "hand_bad")

    # orchestrator entries ignore provider in faults()
    assert auto.faults({"schedule": "*/30 * * * *", "kind": "orchestrator", "provider": "bogus"}) == []
