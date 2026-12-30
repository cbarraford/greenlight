"""Regression tests ensuring user-facing CLI scripts handle --help/-h without side effects."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
_COV_ENV_KEYS = ("COVERAGE_PROCESS_START", "COVERAGE_FILE", "PYTHONPATH")

TRAP_BINS = (
    "claude",
    "codex",
    "gemini",
    "agy",
    "opencode",
    "pi",
    "orca",
    "cmux",
    "herdr",
    "t3",
    "tmux",
    "ps",
    "lsof",
    "sysctl",
    "vm_stat",
    "git",
    "glab",
    "gh",
)

HELP_SCRIPTS = (
    ("chat.py", "chat.py"),
    ("importers.py", "importers.py"),
    ("usage.py", "usage.py"),
    ("lifestage.py", "lifestage.py"),
    ("conflict_radar.py", "conflict_radar.py"),
    ("external.py", "external.py"),
    ("decisions.py", "decisions.py"),
    ("autonomy.py", "autonomy.py"),
    ("host_metrics.py", "host_metrics.py"),
)

SUBCOMMAND_HELP_CASES = (
    ("chat.py", ["send", "--help"], "chat.py"),
    ("chat.py", ["send", "--verbose", "-h"], "chat.py"),
    ("chat.py", ["--verbose", "--help"], "chat.py"),
    ("chat.py", ["compact", "-h"], "chat.py"),
    ("chat.py", ["compact", "--model", "claude", "--help"], "chat.py"),
    ("chat.py", ["compact", "--name", "--help"], "chat.py"),
    ("chat.py", ["compact", "--name", "-h"], "chat.py"),
    ("chat.py", ["new", "--help", "-h"], "chat.py"),
    ("chat.py", ["new", "--model", "--help"], "chat.py"),
    ("chat.py", ["new", "--model", "-h"], "chat.py"),
    ("chat.py", ["stop", "--model", "--help"], "chat.py"),
    ("chat.py", ["stop", "--model", "-h"], "chat.py"),
    ("chat.py", ["bg", "--model", "--help"], "chat.py"),
    ("chat.py", ["bg", "--model", "-h"], "chat.py"),
    ("chat.py", ["bgstop", "--model", "--help"], "chat.py"),
    ("chat.py", ["bgstop", "--model", "-h"], "chat.py"),
    ("chat.py", ["follow", "--model", "--help"], "chat.py"),
    ("chat.py", ["allow", "list", "--help"], "chat.py"),
    ("chat.py", ["allow", "rm", "--help"], "chat.py"),
    ("chat.py", ["allow", "--model", "--help"], "chat.py"),
    ("importers.py", ["preview", "--help"], "importers.py"),
    ("importers.py", ["apply", "-h"], "importers.py"),
    ("importers.py", ["detect", "--help"], "importers.py"),
    ("importers.py", ["detect", "--path", "--help"], "importers.py"),
    ("importers.py", ["detect", "--from", "-h"], "importers.py"),
    ("lifestage.py", ["scenarios", "--help"], "scenarios"),
    ("lifestage.py", ["scenarios", "--min", "3", "--help"], "lifestage.py"),
    ("lifestage.py", ["selftest", "-h"], "lifestage.py"),
    ("lifestage.py", ["reviewed", "--help"], "reviewed"),
    ("lifestage.py", ["reviewed", "owner/repo", "42", "abcdef1", "main", "1234567", "--help"], "lifestage.py"),
    ("conflict_radar.py", ["show", "--help"], "conflict_radar.py"),
    ("conflict_radar.py", ["show", "-h"], "conflict_radar.py"),
    ("external.py", ["--json", "--help"], "external.py"),
    ("usage.py", ["--force", "--help"], "usage.py"),
    ("decisions.py", ["list", "--help"], "decisions.py"),
    ("autonomy.py", ["settings", "--help"], "autonomy.py"),
    ("autonomy.py", ["settings", "--kind", "--help"], "autonomy.py"),
    ("autonomy.py", ["propose", "--kind", "merge", "--help"], "autonomy.py"),
    ("autonomy.py", ["propose", "--auto", "merge", "--help"], "autonomy.py"),
    ("autonomy.py", ["propose", "--auto", "merge", "-h"], "autonomy.py"),
    ("autonomy.py", ["propose", "--auto", "merge", "on", "-h"], "autonomy.py"),
    ("autonomy.py", ["gate", "--kind", "merge", "--help"], "autonomy.py"),
    ("autonomy.py", ["gate", "--auto", "merge", "--help"], "autonomy.py"),
    ("autonomy.py", ["gate", "--auto", "merge", "-h"], "autonomy.py"),
    ("autonomy.py", ["gate", "--auto", "merge", "on", "-h"], "autonomy.py"),
    ("autonomy.py", ["set", "--auto", "merge", "on", "--kind", "--help"], "autonomy.py"),
    ("autonomy.py", ["set", "--auto", "merge", "on", "--kind", "-h"], "autonomy.py"),
    ("autonomy.py", ["promotions", "--run", "--kind", "--help"], "autonomy.py"),
    ("autonomy.py", ["undo", "audit123", "--help"], "autonomy.py"),
    ("autonomy.py", ["undo", "audit123", "-h"], "autonomy.py"),
    ("autonomy.py", ["undo", "audit123", "--kind", "--help"], "autonomy.py"),
    ("autonomy.py", ["undo", "audit123", "--kind", "-h"], "autonomy.py"),
    ("autonomy.py", ["--kind", "merge", "propose", "-h"], "autonomy.py"),
    ("host_metrics.py", ["--fresh", "--help"], "host_metrics.py"),
)


def _make_isolated_env(tmp_path: Path, *, real_path: bool = False) -> tuple[dict[str, str], Path, Path]:
    gl_home = tmp_path / "gl_home"
    gl_home.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    invoked = tmp_path / "invoked.log"
    quoted_invoked = shlex.quote(str(invoked))
    for name in TRAP_BINS:
        tool = stub_bin / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*" >> {quoted_invoked}\nexit 1\n')
        tool.chmod(0o700)
    env = {
        "PATH": os.environ.get("PATH", "") if real_path else str(stub_bin),
        "HOME": str(fake_home),
        "GREENLIGHT_HOME": str(gl_home),
        "GREENLIGHT_DEV_HOME": str(tmp_path / "dev_home"),
        "LANG": os.environ.get("LANG", "C"),
    }
    for key in _COV_ENV_KEYS:
        if val := os.environ.get(key):
            env[key] = val
    return env, gl_home, invoked


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "init"], cwd=repo_dir, check=True)


@pytest.mark.parametrize(("script", "marker"), HELP_SCRIPTS)
@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_cli_help_flag_prints_usage_without_side_effects(tmp_path: Path, script: str, marker: str, flag: str) -> None:
    env, gl_home, invoked = _make_isolated_env(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / script), flag],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"{script} {flag} exited {proc.returncode}: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stderr == "", f"{script} {flag} wrote unexpected stderr: {proc.stderr!r}"
    assert marker in proc.stdout, f"{script} {flag} missing usage marker {marker!r} in stdout={proc.stdout!r}"
    assert not proc.stdout.lstrip().startswith("{"), f"{script} {flag} emitted JSON instead of usage: {proc.stdout!r}"
    assert not proc.stdout.lstrip().startswith("["), f"{script} {flag} emitted JSON list instead of usage: {proc.stdout!r}"
    assert list(gl_home.rglob("*")) == [], f"{script} {flag} created state in GREENLIGHT_HOME: {list(gl_home.rglob('*'))}"
    assert not invoked.exists(), f"{script} {flag} invoked external CLI(s): {invoked.read_text()}"


@pytest.mark.parametrize(("script", "args", "marker"), SUBCOMMAND_HELP_CASES)
def test_cli_subcommand_help_prints_usage_without_side_effects(
    tmp_path: Path, script: str, args: list[str], marker: str
) -> None:
    env, gl_home, invoked = _make_isolated_env(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"{script} {args} exited {proc.returncode}: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stderr == "", f"{script} {args} wrote unexpected stderr: {proc.stderr!r}"
    assert marker in proc.stdout, f"{script} {args} missing usage marker {marker!r} in stdout={proc.stdout!r}"
    assert list(gl_home.rglob("*")) == [], f"{script} {args} created state in GREENLIGHT_HOME: {list(gl_home.rglob('*'))}"
    assert not invoked.exists(), f"{script} {args} invoked external CLI(s): {invoked.read_text()}"


@pytest.mark.parametrize("args", [["--help"], ["-h"], ["--verbose", "--help"], ["send", "--verbose", "-h"]])
def test_chat_help_does_not_launch_agent_or_block_on_stdin(tmp_path: Path, args: list[str]) -> None:
    """setup-8: chat.py --help/-h must never read stdin, create chat/, or invoke the configured agent binary."""
    env, gl_home, invoked = _make_isolated_env(tmp_path)
    fake_claude = tmp_path / "bin" / "claude"
    (gl_home / "config.json").write_text(json.dumps({"harnesses": {"claude": {"bin": str(fake_claude)}}}))
    r_fd, w_fd = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "chat.py"), *args],
            stdin=r_fd,  # keep write end open so any stdin.read() would block
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            pytest.fail(f"chat.py {args} hung waiting on stdin")
    finally:
        os.close(r_fd)
        os.close(w_fd)
    assert proc.returncode == 0, f"chat.py {args} exited {proc.returncode}: out={out!r} err={err!r}"
    assert err == "", f"chat.py {args} wrote unexpected stderr: {err!r}"
    assert "chat.py" in out
    assert not (gl_home / "chat").exists(), "chat.py --help must not create $GREENLIGHT_HOME/chat"
    assert not invoked.exists(), f"chat.py {args} invoked agent CLI: {invoked.read_text()}"


@pytest.mark.parametrize(
    "args",
    [
        ["new", "--help", "-h"],
        ["new", "--model", "--help"],
        ["new", "--model", "-h"],
        ["stop", "--model", "--help"],
        ["stop", "--model", "-h"],
        ["compact", "--name", "--help"],
        ["compact", "--name", "-h"],
    ],
)
def test_chat_help_with_unsupported_options_preserves_existing_state(tmp_path: Path, args: list[str]) -> None:
    env, gl_home, invoked = _make_isolated_env(tmp_path)
    chat_dir = gl_home / "chat"
    chat_dir.mkdir()
    sentinel = chat_dir / "session"
    sentinel.write_text("keep-me")
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "chat.py"), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"chat.py {args} exited {proc.returncode}: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stderr == ""
    assert "chat.py" in proc.stdout
    assert sentinel.read_text() == "keep-me"
    assert not (chat_dir / "conversation.gen").exists()
    assert not (chat_dir / "last.stop").exists()
    assert not invoked.exists()


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_autonomy_set_unsupported_flag_help_preserves_existing_settings(tmp_path: Path, flag: str) -> None:
    env, gl_home, _ = _make_isolated_env(tmp_path)
    settings_path = gl_home / "autonomy.json"
    original = json.dumps({"auto": []})
    settings_path.write_text(original)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "autonomy.py"), "set", "--auto", "merge", "on", "--kind", flag],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""
    assert "autonomy.py" in proc.stdout
    assert settings_path.read_text() == original


def test_lifestage_selftest_passes_help_to_child_command(tmp_path: Path) -> None:
    env, _, _ = _make_isolated_env(tmp_path, real_path=True)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "lifestage.py"),
            "selftest",
            "--",
            sys.executable,
            "-c",
            "import sys; print('CHILD_ARGS', sys.argv[1:])",
            "--help",
        ],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "CHILD_ARGS ['--help']" in proc.stdout
    assert "A change goes through five stages" not in proc.stdout


def test_lifestage_scenarios_set_preserves_literal_help_flag(tmp_path: Path) -> None:
    env, _, _ = _make_isolated_env(tmp_path, real_path=True)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "lifestage.py"), "scenarios", "--set", "--help"],
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    data = json.loads(proc.stdout)
    assert data["items"] == ["--help"]


@pytest.mark.parametrize(
    "argv",
    [
        ["propose", "--kind", "merge", "Fix", "-h", "flag", "handling"],
        ["--kind", "merge", "propose", "Fix", "-h", "flag", "handling"],
    ],
)
def test_autonomy_propose_preserves_dash_h_in_text(tmp_path: Path, argv: list[str]) -> None:
    env, _, _ = _make_isolated_env(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "autonomy.py"), *argv],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    # Propose returns JSON (null when no matching history), never usage text.
    json.loads(proc.stdout)


def test_importers_preview_preserves_literal_help_path(tmp_path: Path) -> None:
    env, _, _ = _make_isolated_env(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "importers.py"), "preview", "--from", "folder", "--path", "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    data = json.loads(proc.stdout)
    assert isinstance(data, dict)


def test_chat_help_in_process_and_value_flag_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import chat
    from chat_core import fast_entry

    assert fast_entry.wants_help(["--help"])
    assert fast_entry.wants_help(["-h"])
    assert fast_entry.wants_help(["send", "--help"])
    assert fast_entry.wants_help(["compact", "--model", "claude", "--help"])
    assert fast_entry.wants_help(["compact", "--name", "--help"])
    assert fast_entry.wants_help(["new", "--model", "--help"])
    assert fast_entry.wants_help(["new", "--model", "-h"])
    assert fast_entry.wants_help(["stop", "--model", "--help"])
    assert fast_entry.wants_help(["allow", "rm", "--help"])
    assert fast_entry.wants_help(["allow", "--model", "--help"])
    assert not fast_entry.wants_help(["send", "--name", "--help"])
    assert not fast_entry.wants_help(["compact", "--only", "--help"])
    assert not fast_entry.wants_help(["_run", "tid123", "send", "--help"])
    assert not fast_entry.wants_help(["_warm", "/tmp/-h"])
    assert not fast_entry.wants_help([])
    assert fast_entry.maybe_run_fast(str(SCRIPTS / "chat.py"), ["--help"]) is None

    chat_dir = tmp_path / "chat_never_created"
    monkeypatch.setattr(chat, "DIR", str(chat_dir))
    monkeypatch.setattr(sys, "argv", ["chat.py", "--help"])
    chat.main()
    assert "chat.py" in capsys.readouterr().out
    assert not chat_dir.exists()
    chat.dispatch(["-h"])
    assert "chat.py" in capsys.readouterr().out
    assert not chat_dir.exists()

    seen: list[str | None] = []
    monkeypatch.setattr(chat, "_ensure_chat_dir", lambda: None)
    monkeypatch.setattr(chat, "send_turn", lambda _args, opt: seen.append(opt("--name")))
    chat.dispatch(["send", "--name", "--help"])
    assert seen == ["--help"]
    assert capsys.readouterr().out == ""


def test_autonomy_help_in_process(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import autonomy

    assert autonomy._wants_help(["--help"])
    assert autonomy._wants_help(["propose", "--help"])
    assert autonomy._wants_help(["propose", "--kind", "merge", "--help"])
    assert autonomy._wants_help(["--kind", "merge", "propose", "-h"])
    assert autonomy._wants_help(["undo", "audit123", "--help"])
    assert autonomy._wants_help(["undo", "audit123", "-h"])
    assert autonomy._wants_help(["undo", "audit123", "--kind", "--help"])
    assert autonomy._wants_help(["undo", "audit123", "--kind", "-h"])
    assert autonomy._wants_help(["set", "--auto", "merge", "on", "--kind", "--help"])
    assert autonomy._wants_help(["set", "--auto", "merge", "on", "--kind", "-h"])
    assert autonomy._wants_help(["set", "--auto", "merge", "on", "--kind", "--help", "--kind", "foo"])
    assert autonomy._wants_help(["--kind", "propose", "set", "--auto", "merge", "on", "--kind", "-h"])
    assert autonomy._wants_help(["propose", "--auto", "merge", "--help"])
    assert autonomy._wants_help(["propose", "--auto", "merge", "-h"])
    assert autonomy._wants_help(["propose", "--auto", "merge", "on", "-h"])
    assert autonomy._wants_help(["gate", "--auto", "merge", "--help"])
    assert autonomy._wants_help(["gate", "--auto", "merge", "-h"])
    assert autonomy._wants_help(["gate", "--auto", "merge", "on", "-h"])
    assert autonomy._wants_help(["settings", "--kind", "--help"])
    assert autonomy._wants_help(["--kind", "--help"])
    assert autonomy._wants_help(["-h"])
    assert not autonomy._wants_help(["propose", "--kind", "merge", "text", "-h"])
    assert not autonomy._wants_help(["--kind", "merge", "propose", "text", "-h"])
    assert not autonomy._wants_help(["--auto", "merge", "on", "propose", "Fix", "-h", "flag"])
    assert not autonomy._wants_help(["set", "--auto", "merge", "on", "--repo", "--help"])
    assert not autonomy._wants_help(["propose", "--kind", "--help"])
    assert not autonomy._wants_help(["settings", "--json"])
    assert not autonomy._wants_help(["--json"])
    assert not autonomy._wants_help([])
    monkeypatch.setattr(sys, "argv", ["autonomy.py", "--help"])
    autonomy.main()
    assert "autonomy.py" in capsys.readouterr().out


def test_lifestage_and_importers_help_in_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import importers
    import lifestage

    assert importers._wants_help(["--help"])
    assert importers._wants_help(["preview", "-h"])
    assert importers._wants_help(["detect", "--path", "--help"])
    assert importers._wants_help(["detect", "--from", "-h"])
    assert not importers._wants_help(["preview", "--path", "--help"])
    assert not importers._wants_help(["detect"])
    assert not importers._wants_help([])

    assert lifestage._wants_help(["--help"])
    assert lifestage._wants_help(["selftest", "--help"])
    assert not lifestage._wants_help(["selftest", "--", "pytest", "--help"])
    assert not lifestage._wants_help(["selftest", "pytest", "--help"])
    assert lifestage._wants_help(["scenarios", "-h"])
    assert not lifestage._wants_help(["scenarios", "--set", "--help"])
    assert lifestage._wants_help(["reviewed", "owner/repo", "1", "abc", "main", "def", "--help"])
    assert not lifestage._wants_help([])
    assert lifestage._wants_help(["--json", "--help"])
    monkeypatch.setattr(sys, "argv", ["lifestage.py", "--help"])
    lifestage.main()
    assert "lifestage.py" in capsys.readouterr().out


def test_remaining_scripts_help_in_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import conflict_radar
    import decisions
    import host_metrics

    monkeypatch.setattr(sys, "argv", ["conflict_radar.py", "--help"])
    conflict_radar.main()
    assert "conflict_radar.py" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["decisions.py", "-h"])
    decisions.main()
    assert "decisions.py" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["host_metrics.py", "--help"])
    assert host_metrics.main() == 0
    assert "host_metrics.py" in capsys.readouterr().out
