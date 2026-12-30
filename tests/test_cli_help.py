"""Regression tests ensuring user-facing CLI scripts handle --help/-h without side effects."""
import json
import os
import runpy
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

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
    ("chat.py", ["compact", "-h"], "chat.py"),
    ("importers.py", ["preview", "--help"], "importers.py"),
    ("importers.py", ["apply", "-h"], "importers.py"),
    ("importers.py", ["detect", "--help"], "importers.py"),
    ("lifestage.py", ["scenarios", "--help"], "lifestage.py"),
    ("lifestage.py", ["selftest", "-h"], "lifestage.py"),
    ("lifestage.py", ["reviewed", "--help"], "lifestage.py"),
    ("conflict_radar.py", ["show", "--help"], "conflict_radar.py"),
    ("conflict_radar.py", ["show", "-h"], "conflict_radar.py"),
    ("external.py", ["--json", "--help"], "external.py"),
    ("usage.py", ["--force", "--help"], "usage.py"),
    ("decisions.py", ["list", "--help"], "decisions.py"),
    ("autonomy.py", ["settings", "--help"], "autonomy.py"),
    ("host_metrics.py", ["--fresh", "--help"], "host_metrics.py"),
)


def _make_isolated_env(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    gl_home = tmp_path / "gl_home"
    gl_home.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    invoked = tmp_path / "invoked.log"
    for name in TRAP_BINS:
        tool = stub_bin / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*" >> "{invoked}"\nexit 1\n')
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    env = {
        "PATH": str(stub_bin),
        "HOME": str(fake_home),
        "GREENLIGHT_HOME": str(gl_home),
        "GREENLIGHT_DEV_HOME": str(tmp_path / "dev_home"),
        "LANG": os.environ.get("LANG", "C"),
    }
    return env, gl_home, invoked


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
    assert marker in proc.stdout, f"{script} {args} missing usage marker {marker!r} in stdout={proc.stdout!r}"
    assert list(gl_home.rglob("*")) == [], f"{script} {args} created state in GREENLIGHT_HOME: {list(gl_home.rglob('*'))}"
    assert not invoked.exists(), f"{script} {args} invoked external CLI(s): {invoked.read_text()}"


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_chat_help_does_not_launch_agent_or_block_on_stdin(tmp_path: Path, flag: str) -> None:
    """setup-8: chat.py --help/-h must never read stdin, create chat/, or invoke the configured agent binary."""
    env, gl_home, invoked = _make_isolated_env(tmp_path)
    fake_claude = tmp_path / "bin" / "claude"
    (gl_home / "config.json").write_text(json.dumps({"harnesses": {"claude": {"bin": str(fake_claude)}}}))
    r_fd, w_fd = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "chat.py"), flag],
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
            pytest.fail(f"chat.py {flag} hung waiting on stdin")
    finally:
        os.close(r_fd)
        os.close(w_fd)
    assert proc.returncode == 0, f"chat.py {flag} exited {proc.returncode}: out={out!r} err={err!r}"
    assert "chat.py" in out
    assert not (gl_home / "chat").exists(), "chat.py --help must not create $GREENLIGHT_HOME/chat"
    assert not invoked.exists(), f"chat.py {flag} invoked agent CLI: {invoked.read_text()}"


def test_in_process_help_helpers_and_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import autonomy
    import chat
    import conflict_radar
    import decisions
    import host_metrics
    import importers
    import lifestage
    from chat_core import fast_entry

    assert fast_entry.wants_help(["--help"])
    assert fast_entry.wants_help(["-h"])
    assert fast_entry.wants_help(["send", "--help"])
    assert not fast_entry.wants_help(["send", "--name", "--help"])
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

    assert importers._wants_help(["--help"])
    assert importers._wants_help(["preview", "-h"])
    assert not importers._wants_help(["preview", "--path", "--help"])
    assert not importers._wants_help(["detect"])

    assert lifestage._wants_help(["--help"])
    assert lifestage._wants_help(["selftest", "--help"])
    assert not lifestage._wants_help(["selftest", "--", "pytest", "--help"])
    assert lifestage._wants_help(["scenarios", "-h"])
    assert not lifestage._wants_help(["scenarios", "--set", "--help"])
    assert not lifestage._wants_help([])
    assert lifestage._wants_help(["--json", "--help"])
    monkeypatch.setattr(sys, "argv", ["lifestage.py", "--help"])
    lifestage.main()
    assert "lifestage.py" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["conflict_radar.py", "--help"])
    conflict_radar.main()
    assert "conflict_radar.py" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["decisions.py", "-h"])
    decisions.main()
    assert "decisions.py" in capsys.readouterr().out

    assert autonomy._wants_help(["--help"])
    assert autonomy._wants_help(["propose", "--help"])
    assert not autonomy._wants_help(["propose", "--kind", "merge", "text", "-h"])
    assert autonomy._wants_help(["settings", "--help"])
    assert not autonomy._wants_help(["set", "--auto", "merge", "on", "--repo", "--help"])
    assert not autonomy._wants_help([])
    monkeypatch.setattr(sys, "argv", ["autonomy.py", "--help"])
    autonomy.main()
    assert "autonomy.py" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["host_metrics.py", "--help"])
    assert host_metrics.main() == 0
    assert "host_metrics.py" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("script", "marker"),
    [
        ("chat.py", "chat.py"),
        ("conflict_radar.py", "conflict_radar.py"),
        ("decisions.py", "decisions.py"),
        ("external.py", "external.py"),
        ("host_metrics.py", "host_metrics.py"),
        ("importers.py", "importers.py"),
        ("lifestage.py", "lifestage.py"),
        ("usage.py", "usage.py"),
    ],
)
def test_main_guard_help_in_process(
    script: str, marker: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover each script's __main__ --help fast-exit guard in-process."""
    monkeypatch.setattr(sys, "argv", [script, "--help"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPTS / script), run_name="__main__")
    assert exc.value.code == 0
    assert marker in capsys.readouterr().out
