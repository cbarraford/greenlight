"""Tests for scripts/pane_log.py: timestamped tmux pipe-pane recorder, rotation, parser, and live tmux hooks."""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import ROOT
from pty_client import PtyClient

import pane_log
import session_reaper


def test_valid_session_rejects_unsafe_names():
    assert pane_log.valid_session("mc-abc123") == "mc-abc123"
    assert pane_log.valid_session("sess_1.test") == "sess_1.test"
    for bad in ("", ".", "..", ".hidden", "-evil", "a..b", "a/b", "a b", "s;rm", "x" * 200):
        with pytest.raises(ValueError):
            pane_log.valid_session(bad)


def test_parse_chunks_preserves_timestamps_strips_ansi_and_collapses_spinners():
    chunks = [
        (1000, "\x1b]0;✳ Claude\x07\x1b[32mStarting build\x1b[0m\r\n"),
        (2000, "⠋ Thinking…\r⠙ Thinking…\r⠹ Done thinking\r\n"),
        (5000, "● Bash(pytest -q)\r\n"),
        (6000, "abc\x08d\r\n"),
        (7000, "same spinner"),
        (7500, "\nsame spinner\n"),  # rapid duplicate within 2s collapses
        (9000, "final line"),
    ]
    lines = pane_log.parse_chunks(chunks, "mc-s1", gen=0)
    assert [(x["text"], x["ts"]) for x in lines] == [
        ("Starting build", 1000),
        ("⠹ Done thinking", 2000),
        ("● Bash(pytest -q)", 5000),
        ("abd", 6000),
        ("same spinner", 7500),
        ("final line", 9000),
    ]
    assert [x["id"] for x in lines[:-1]] == [f"mc-s1.g0:{i}" for i in range(5)]
    assert lines[-1]["id"] == "mc-s1.g0:tail" and lines[-1].get("partial") is True
    assert pane_log.detect_tool(lines) == ("Bash", "pytest -q")


def test_partial_line_split_crlf_split_escapes_and_tui_redraws():
    # Unfinished trailing line gets :tail, then becomes committed :0 once newline arrives
    p1 = pane_log.parse_chunks([(1000, "Running tests")], "mc-p", gen=0)
    assert len(p1) == 1 and p1[0]["id"] == "mc-p.g0:tail" and p1[0].get("partial") is True
    p2 = pane_log.parse_chunks([(1000, "Running tests"), (2000, " ... 42 passed\r\n")], "mc-p", gen=0)
    assert len(p2) == 1 and p2[0]["id"] == "mc-p.g0:0" and p2[0]["text"] == "Running tests ... 42 passed"
    assert not p2[0].get("partial")

    # Split \r\n and split ANSI/OSC escapes across chunks never erase lines or leak control text
    split_chunks = [
        (1000, "important line\r"),
        (1100, "\nnext \x1b[38;2;120"),
        (1200, ";200;80mgreen\x1b[0m \x1b]0;secret"),
        (1300, " title\x07end\r\n"),
        (1400, "left\x1b[40Gright\x1b[2Ctail\r\n"),
    ]
    lines = pane_log.parse_chunks(split_chunks, "mc-sp", gen=0)
    assert [x["text"] for x in lines] == ["important line", "next green end", "left right tail"]

    # Ink/ratatui multi-line cursor-up redraws overwrite recent frame lines instead of spamming
    ink_chunks = [(1000, "⠋ Thinking (1s)\n> prompt")] + [
        (1000 + k * 500, f"\x1b[2K\x1b[1A\x1b[2K\x1b[G⠙ Thinking ({k}s)\n> prompt") for k in range(2, 8)
    ]
    ink_lines = pane_log.parse_chunks(ink_chunks, "mc-ink", gen=0)
    assert [x["text"] for x in ink_lines] == ["⠙ Thinking (7s)", "> prompt"]
    assert ink_lines[0]["id"] == "mc-ink.g0:0" and ink_lines[1]["id"] == "mc-ink.g0:tail"


def test_detect_tool_handles_codex_and_empty():
    assert pane_log.detect_tool([{"text": "• Ran make test-py"}]) == ("Shell", "make test-py")
    assert pane_log.detect_tool([{"text": "plain output"}]) == ("", "")


def test_record_permissions_utf8_and_bounded_rotation(tmp_path):
    log_dir = tmp_path / "pane-logs"
    r_fd, w_fd = os.pipe()
    # Feed multi-byte UTF-8 split across writes and enough bytes to trigger rotation (> 4096 half cap).
    payload = b"hello \xe2\x9c\x93\n" + (b"line-" + b"x" * 180 + b"\n") * 40

    def _writer():
        for i in range(0, len(payload), 7):
            os.write(w_fd, payload[i : i + 7])
        os.close(w_fd)

    import threading

    th = threading.Thread(target=_writer)
    th.start()
    try:
        written = pane_log.record(session="mc-rot1", cwd="/w/proj", max_bytes=8192, log_dir=log_dir, in_fd=r_fd)
    finally:
        os.close(r_fd)
        th.join(timeout=5)

    assert written > 0
    assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
    cur = log_dir / "mc-rot1.jsonl"
    prev = log_dir / "mc-rot1.jsonl.1"
    assert cur.is_file() and prev.is_file(), "rotation created .jsonl.1"
    assert stat.S_IMODE(cur.stat().st_mode) == 0o600
    assert stat.S_IMODE(prev.stat().st_mode) == 0o600
    assert cur.stat().st_size + prev.stat().st_size <= 8192 + 4096

    # Reading spans .jsonl.1 (gen N) + .jsonl (gen N+1) with distinct stable generation IDs.
    res = pane_log.read_session("mc-rot1", limit=500, log_dir=log_dir)
    gens = {pane_log.CURSOR_RE.fullmatch(e["id"]).group(2) for e in res["entries"]}
    assert len(gens) == 2
    assert res["source"] == "pane" and res["last_output_ts"] > 0


def test_record_refuses_symlinks(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "pane-logs"
    link.symlink_to(real)
    r_fd, w_fd = os.pipe()
    os.close(w_fd)
    try:
        with pytest.raises(OSError):
            pane_log.record(session="mc-sym", log_dir=link, in_fd=r_fd)
    finally:
        os.close(r_fd)


def test_pagination_and_workspace_lookup(tmp_path):
    log_dir = tmp_path / "pane-logs"
    log_dir.mkdir(mode=0o700)
    f = log_dir / "mc-ws1.jsonl"
    rows = [{"ts": 1000, "meta": {"session": "mc-ws1", "cwd": "/w/app", "gen": 0}}]
    rows.extend({"ts": 2000 + i * 1000, "d": f"out {i}\n"} for i in range(15))
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))

    # Matches workspace path and nested subdirectory via meta header (even with no live tmux panes).
    assert pane_log.workspace_sessions("/w/app", live_panes=[], log_dir=log_dir) == ["mc-ws1"]
    assert pane_log.workspace_sessions("/w/other", live_panes=[], log_dir=log_dir) == []
    # Live pane cd from /w/app into /w/other/sub does NOT leak /w/app's log into /w/other.
    assert pane_log.workspace_sessions("/w/other", live_panes=[{"session": "mc-ws1", "cwd": "/w/other/sub"}], log_dir=log_dir) == []
    # Nested worktree ownership assigns child worktree logs only to the child worktree.
    child_f = log_dir / "mc-child.jsonl"
    child_f.write_text(json.dumps({"ts": 1000, "meta": {"session": "mc-child", "cwd": "/w/app/.worktrees/feat", "gen": 0}}) + "\n" + json.dumps({"ts": 2000, "d": "child\n"}) + "\n")
    wts = ["/w/app", "/w/app/.worktrees/feat"]
    assert pane_log.workspace_sessions("/w/app", live_panes=[], log_dir=log_dir, worktree_paths=wts) == ["mc-ws1"]
    assert pane_log.workspace_sessions("/w/app/.worktrees/feat", live_panes=[], log_dir=log_dir, worktree_paths=wts) == ["mc-child"]

    # Empty meta-only pane log returns None from read_workspace and last_output_ts=None from read_session.
    (log_dir / "mc-empty.jsonl").write_text(json.dumps({"ts": 9999, "meta": {"session": "mc-empty", "cwd": "/w/empty", "gen": 0}}) + "\n")
    assert pane_log.read_session("mc-empty", log_dir=log_dir)["last_output_ts"] is None
    assert pane_log.read_workspace("/w/empty", live_panes=[], log_dir=log_dir) is None

    # Multi-session pagination pages seamlessly from newer session into older session.
    older_f = log_dir / "mc-ws0.jsonl"
    older_f.write_text(
        json.dumps({"ts": 500, "meta": {"session": "mc-ws0", "cwd": "/w/app", "gen": 0}}) + "\n"
        + "".join(json.dumps({"ts": 600 + i * 10, "d": f"old {i}\n"}) + "\n" for i in range(3))
    )
    os.utime(older_f, (1000, 1000))
    os.utime(f, (2000, 2000))

    p1 = pane_log.read_workspace("/w/app", live_panes=[], limit=5, log_dir=log_dir, worktree_paths=wts)
    assert [e["text"] for e in p1["entries"]] == [f"out {i}" for i in range(10, 15)]
    assert p1["more"] == "mc-ws1.g0:10"

    p2 = pane_log.read_workspace("/w/app", live_panes=[], before=p1["more"], limit=5, log_dir=log_dir, worktree_paths=wts)
    assert [e["text"] for e in p2["entries"]] == [f"out {i}" for i in range(5, 10)]
    assert p2["more"] == "mc-ws1.g0:5"

    p3 = pane_log.read_workspace("/w/app", live_panes=[], before=p2["more"], limit=10, log_dir=log_dir, worktree_paths=wts)
    assert [e["text"] for e in p3["entries"]] == ["old 0", "old 1", "old 2"] + [f"out {i}" for i in range(5)]
    assert p3["more"] is None


def test_prune_stale_removes_old_and_excess_sessions(tmp_path):
    log_dir = tmp_path / "pane-logs"
    log_dir.mkdir(mode=0o700)
    now = 1_000_000.0
    for name, age in (("mc-old", 10 * 86400), ("mc-keep", 10 * 86400), ("mc-new1", 10), ("mc-new2", 20), ("mc-new3", 30)):
        p = log_dir / f"{name}.jsonl"
        p.write_text("{}\n")
        os.utime(p, (now - age, now - age))
    removed = pane_log.prune_stale(log_dir, keep={"mc-keep"}, max_age=7 * 86400, max_sessions=2, now=now)
    assert removed >= 2
    remaining = sorted(p.stem for p in log_dir.glob("*.jsonl"))
    assert "mc-keep" in remaining and "mc-old" not in remaining and "mc-new1" in remaining

    # Locked (live) sessions are never pruned even if older than max_age, and duplicate recorders exit cleanly.
    locked_p = log_dir / "mc-locked.jsonl"
    locked_p.write_text("{}\n")
    os.utime(locked_p, (now - 30 * 86400, now - 30 * 86400))
    lock_fd = pane_log._acquire_session_lock(log_dir, "mc-locked")
    assert lock_fd is not None
    try:
        assert pane_log._acquire_session_lock(log_dir, "mc-locked") is None
        r_fd, w_fd = os.pipe()
        os.close(w_fd)
        try:
            assert pane_log.record(session="mc-locked", log_dir=log_dir, in_fd=r_fd) == 0
        finally:
            os.close(r_fd)
        pane_log.prune_stale(log_dir, max_age=7 * 86400, max_sessions=1, now=now)
        assert locked_p.is_file(), "locked live session must not be pruned"
    finally:
        os.close(lock_fd)


def _wait_until(pred, timeout: float = 5.0, interval: float = 0.04):
    deadline = time.monotonic() + timeout
    while True:
        val = pred()
        if val:
            return val
        if time.monotonic() >= deadline:
            return val
        time.sleep(interval)


def test_sigterm_wakes_idle_recorder_and_valid_socket(tmp_path):
    for bad in ("", ".", "..", ".hidden", "-flag", "a..b", "a;b"):
        with pytest.raises(ValueError):
            pane_log.valid_socket(bad)
    assert pane_log.valid_socket("greenlight") == "greenlight"

    # Subprocess blocked on idle stdin pipe must exit promptly on SIGTERM (PEP 475 check)
    gl_home = tmp_path / "sig-home"
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "pane_log.py"), "record", "--session", "mc-sig1", "--cwd", str(tmp_path)],
        stdin=subprocess.PIPE,
        env={**os.environ, "GREENLIGHT_HOME": str(gl_home)},
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write(b"before term\n")
        proc.stdin.flush()
        assert _wait_until(lambda: any(e["text"] == "before term" for e in pane_log.read_session("mc-sig1", log_dir=gl_home / "pane-logs")["entries"]))
        proc.terminate()
        rc = proc.wait(timeout=3)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        if proc.stdin:
            proc.stdin.close()
    res = pane_log.read_session("mc-sig1", log_dir=gl_home / "pane-logs")
    assert [e["text"] for e in res["entries"]] == ["before term"]


def test_pipe_command_and_app_swift_hooks():
    cmd = pane_log.pipe_command("/opt/gl", "/tmp/gl-home", "greenlight")
    assert "[ -f /opt/gl/scripts/pane_log.py ]" in cmd
    assert "--pane #{pane_id}" in cmd
    with pytest.raises(ValueError):
        pane_log.pipe_command("/opt/gl", "/tmp/gl-home", "bad;sock")
    swift = (ROOT / "app/Sources/App.swift").read_text()
    assert "func paneRecorderHooks()" in swift
    assert "after-new-session[1]" in swift
    assert "client-attached[1]" in swift
    assert "#{pane_pipe}" in swift
    assert "pane_log.py" in swift


def test_csi_cursor_moves_resuming_log_and_corrupt_jsonl(tmp_path):
    assert pane_log.default_log_dir(tmp_path) == tmp_path / "pane-logs"
    # CSI row jumps (H/B/E) split lines; G / 2K overwrite current line; consecutive blanks collapse
    chunks = [
        (1000, "row1\x1b[2;1Hrow2\x1b[2Krow2-fixed\n\n\n\nrow3\x1b[1Goverwritten\n"),
    ]
    lines = pane_log.parse_chunks(chunks, "mc-csi", gen=2)
    assert [x["text"] for x in lines] == ["row1", "row2-fixed", "", "overwritten"]
    assert lines[0]["id"] == "mc-csi.g2:0"

    # Malformed lines, non-dict JSON, and missing files are tolerated cleanly
    log_dir = tmp_path / "pane-logs"
    log_dir.mkdir(mode=0o700)
    f = log_dir / "mc-corrupt.jsonl"
    f.write_text('not-json\n[]\n{"ts": 1000, "meta": {"session": "mc-corrupt", "cwd": "/w/c", "gen": 0}}\n{"ts": 2000, "d": "ok\\n"}\n')
    res = pane_log.read_session("mc-corrupt", log_dir=log_dir)
    assert [e["text"] for e in res["entries"]] == ["ok"]
    assert pane_log.read_session("mc-missing", log_dir=log_dir)["entries"] == []

    # Resuming an existing non-empty session log appends without resetting generation
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"resumed line\n")
    os.close(w_fd)
    try:
        pane_log.record(session="mc-corrupt", cwd="/w/c", log_dir=log_dir, in_fd=r_fd)
    finally:
        os.close(r_fd)
    res2 = pane_log.read_session("mc-corrupt", log_dir=log_dir)
    assert [e["text"] for e in res2["entries"]] == ["ok", "resumed line"]


def test_resolve_pane_validation_and_cli_commands(tmp_path, monkeypatch, capsys):
    with pytest.raises(ValueError):
        pane_log._resolve_pane("bad", "greenlight")
    with pytest.raises(ValueError):
        pane_log._resolve_pane("%1", "bad;sock")

    # Mocked tmux display-message success & failure
    class _P:
        def __init__(self, rc, out):
            self.returncode, self.stdout = rc, out

    monkeypatch.setattr(pane_log.subprocess, "run", lambda *a, **kw: _P(0, "mc-p1\t/w/p1\n"))
    assert pane_log._resolve_pane("%1", "greenlight") == ("mc-p1", "/w/p1")
    monkeypatch.setattr(pane_log.subprocess, "run", lambda *a, **kw: _P(1, ""))
    with pytest.raises(RuntimeError):
        pane_log._resolve_pane("%1", "greenlight")
    assert pane_log.attach("mc-p1", socket="bad;sock") is False

    # CLI: read, workspace, and usage error
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    log_dir = tmp_path / "pane-logs"
    log_dir.mkdir(mode=0o700)
    (log_dir / "mc-cli.jsonl").write_text(
        json.dumps({"ts": 1000, "meta": {"session": "mc-cli", "cwd": "/w/cli", "gen": 0}}) + "\n"
        + json.dumps({"ts": 2000, "d": "cli output\n"}) + "\n"
    )
    monkeypatch.setattr(sys, "argv", ["pane_log.py", "read", "mc-cli", "--limit", "10"])
    pane_log.main()
    out = json.loads(capsys.readouterr().out)
    assert [e["text"] for e in out["entries"]] == ["cli output"]

    monkeypatch.setattr(sys, "argv", ["pane_log.py", "workspace", "/w/cli"])
    pane_log.main()
    out_ws = json.loads(capsys.readouterr().out)
    assert out_ws["session"] == "mc-cli" and [e["text"] for e in out_ws["entries"]] == ["cli output"]

    monkeypatch.setattr(sys, "argv", ["pane_log.py", "unknown"])
    with pytest.raises(SystemExit):
        pane_log.main()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_live_tmux_hooks_record_across_detach_reattach_and_remote_noop(tmp_path):
    sock = f"gl-plog-test-{os.getpid()}"
    gl_home = tmp_path / "home"
    script = str(ROOT / "scripts" / "pane_log.py")
    pipe_shell = f"[ -f {shlex.quote(script)} ] && GREENLIGHT_HOME={shlex.quote(str(gl_home))} exec {shlex.quote(sys.executable)} {shlex.quote(script)} record --pane #{{pane_id}} --socket {shlex.quote(sock)}"
    tmux_dq = lambda s: '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    hook_val = 'if -F "#{pane_pipe}" "" ' + tmux_dq("pipe-pane -O " + tmux_dq(pipe_shell))
    cmd = (
        f"exec tmux -L {sock} -f /dev/null start-server \\; set -g status off "
        f"\\; set-hook -g 'after-new-session[1]' {shlex.quote(hook_val)} "
        f"\\; set-hook -g 'client-attached[1]' {shlex.quote(hook_val)} "
        f"\\; new-session -A -s mc-live1 -c {shlex.quote(str(tmp_path))} 'PS1=\"$ \" exec /bin/sh -i'"
    )

    clients = []

    def _open_pane():
        client = PtyClient(cmd)
        clients.append(client)
        # The pipe can be up before the interactive client takes input.
        client.read(30, until=b"$")  # not "$ ": tmux can draw the space by moving the cursor
        assert _wait_until(
            lambda: subprocess.run(
                ["tmux", "-L", sock, "display-message", "-p", "-t", "=mc-live1:", "#{pane_pipe}"],
                capture_output=True, text=True, timeout=10,
            ).stdout.strip() == "1"
        )
        return client

    try:
        first = _open_pane()
        os.write(first.fd, b"printf 'BEFORE_VIEW_LINE\\n'\r")
        assert _wait_until(
            lambda: any(e["text"] == "BEFORE_VIEW_LINE" for e in pane_log.read_session("mc-live1", log_dir=gl_home / "pane-logs")["entries"])
        )
        subprocess.run(["tmux", "-L", sock, "detach-client", "-s", "mc-live1"], capture_output=True, timeout=10)
        first.close()

        # Reattach: #{pane_pipe} must stay 1 (not toggle off) and keep recording.
        second = _open_pane()
        pipe_flag = subprocess.run(["tmux", "-L", sock, "display-message", "-p", "-t", "=mc-live1:", "#{pane_pipe}"], capture_output=True, text=True, timeout=10).stdout.strip()
        assert pipe_flag == "1", "reattach kept pipe-pane active"
        os.write(second.fd, b"printf 'AFTER_REATTACH_LINE\\n'\r")
        assert _wait_until(
            lambda: any(e["text"] == "AFTER_REATTACH_LINE" for e in pane_log.read_session("mc-live1", log_dir=gl_home / "pane-logs")["entries"])
        )
        second.close()

        res = pane_log.read_workspace(str(tmp_path), live_panes=[], log_dir=gl_home / "pane-logs")
        assert res is not None and res["source"] == "pane"
        texts = [e["text"] for e in res["entries"]]
        i1 = texts.index("BEFORE_VIEW_LINE")
        i2 = texts.index("AFTER_REATTACH_LINE")
        assert res["entries"][i2]["ts"] > res["entries"][i1]["ts"], "timestamps advance across time"

        # Detached session via attach(): idempotent on repeated calls.
        subprocess.run(["tmux", "-L", sock, "new-session", "-d", "-s", "mc-det1", "-c", str(tmp_path), "/bin/sh"], check=True, timeout=10)
        old_home = os.environ.get("GREENLIGHT_HOME")
        os.environ["GREENLIGHT_HOME"] = str(gl_home)
        try:
            assert pane_log.attach("mc-det1", cwd=str(tmp_path), socket=sock)
            assert pane_log.attach("mc-det1", cwd=str(tmp_path), socket=sock)  # idempotent
            pipe_flag2 = subprocess.run(["tmux", "-L", sock, "display-message", "-p", "-t", "=mc-det1:", "#{pane_pipe}"], capture_output=True, text=True, timeout=10).stdout.strip()
            assert pipe_flag2 == "1"
            subprocess.run(["tmux", "-L", sock, "send-keys", "-t", "=mc-det1:", "printf 'DETACHED_OK\\n'", "Enter"], check=True, timeout=10)
            assert _wait_until(
                lambda: any("DETACHED_OK" in e["text"] for e in pane_log.read_session("mc-det1", log_dir=gl_home / "pane-logs")["entries"])
            )
        finally:
            if old_home is None:
                os.environ.pop("GREENLIGHT_HOME", None)
            else:
                os.environ["GREENLIGHT_HOME"] = old_home
    finally:
        for client in clients:
            client.close()
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=10)

    # Remote-host safety: missing pane_log.py no-ops cleanly without breaking the pane.
    sock_noop = f"gl-plog-noop-{os.getpid()}"
    missing_shell = pane_log.pipe_command(str(tmp_path / "nope"), str(gl_home), sock_noop)
    hook_noop = 'if -F "#{pane_pipe}" "" ' + pane_log.tmux_quote("pipe-pane -O " + pane_log.tmux_quote(missing_shell))
    try:
        subprocess.run(
            ["tmux", "-L", sock_noop, "-f", "/dev/null", "start-server", ";", "set-hook", "-g", "after-new-session[1]", hook_noop, ";", "new-session", "-d", "-s", "mc-noop", "-c", str(tmp_path), "/bin/sh"],
            check=True,
            timeout=10,
        )
        subprocess.run(["tmux", "-L", sock_noop, "send-keys", "-t", "=mc-noop:", "echo STILL_ALIVE", "Enter"], check=True, timeout=10)
        assert _wait_until(
            lambda: re.search(
                r"STILL_ALIVE",
                subprocess.run(["tmux", "-L", sock_noop, "capture-pane", "-p", "-t", "=mc-noop:"], capture_output=True, text=True, timeout=10).stdout,
            )
        )
    finally:
        subprocess.run(["tmux", "-L", sock_noop, "kill-server"], capture_output=True, timeout=10)

    # Exact App.swift hook shape with ~/ ("$HOME"/...), $, and # in paths against live tmux.
    fake_home = tmp_path / "home"
    code_dir = fake_home / "gl$code#1"
    (code_dir / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "pane_log.py", code_dir / "scripts" / "pane_log.py")
    shutil.copy2(ROOT / "scripts" / "diag.py", code_dir / "scripts" / "diag.py")
    sock_swift = f"gl-swift-{os.getpid()}"
    sp_code = '"$HOME"/' + shlex.quote("gl$code#1")
    sp_home = '"$HOME"/' + shlex.quote(".gl#home$1")
    script_esc = pane_log.tmux_format_escape(f"{sp_code}/scripts/pane_log.py")
    home_esc = pane_log.tmux_format_escape(sp_home)
    sock_esc = pane_log.tmux_format_escape(shlex.quote(sock_swift))
    swift_pipe = f"[ -f {script_esc} ] && GREENLIGHT_HOME={home_esc} exec {shlex.quote(sys.executable)} {script_esc} record --pane #{{pane_id}} --socket {sock_esc}"
    swift_hook = 'if -F "#{pane_pipe}" "" ' + pane_log.tmux_quote("pipe-pane -O " + pane_log.tmux_quote(swift_pipe))
    swift_cmd = f"tmux -L {shlex.quote(sock_swift)} -f /dev/null start-server \\; set-hook -g 'after-new-session[1]' {shlex.quote(swift_hook)} \\; new-session -d -s mc-sw1 -c {shlex.quote(str(tmp_path))} /bin/sh"
    env_sw = {**os.environ, "HOME": str(fake_home)}
    try:
        subprocess.run(["sh", "-c", swift_cmd], env=env_sw, check=True, timeout=10)
        subprocess.run(["tmux", "-L", sock_swift, "send-keys", "-t", "=mc-sw1:", "printf 'SWIFT_HOOK_OK\\n'", "Enter"], env=env_sw, check=True, timeout=10)
        assert _wait_until(
            lambda: any("SWIFT_HOOK_OK" in e["text"] for e in pane_log.read_session("mc-sw1", log_dir=fake_home / ".gl#home$1" / "pane-logs")["entries"])
        )
    finally:
        subprocess.run(["tmux", "-L", sock_swift, "kill-server"], env=env_sw, capture_output=True, timeout=10)


def test_record_releases_lock_and_restores_sigterm_on_open_or_rotate_error(tmp_path, monkeypatch):
    import signal
    from unittest import mock

    # BUG-INFRA-2a: exception in _open_session_log still closes and releases lock_fd
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "mc-sym.jsonl").symlink_to(tmp_path / "outside.jsonl")
    r_fd, w_fd = os.pipe()
    os.close(w_fd)
    try:
        with pytest.raises(OSError):
            pane_log.record(session="mc-sym", log_dir=log_dir, in_fd=r_fd)
        # Lock must be released so a subsequent acquisition succeeds
        lock_fd = pane_log._acquire_session_lock(log_dir, "mc-sym")
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        os.close(r_fd)

    # BUG-INFRA-2b: if _rotate_session_log closes fh then raises OSError, finally does not raise ValueError and closes lock_fd + restores SIGTERM
    def failing_rotate(fh, *_a, **_kw):
        fh.close()
        raise OSError("simulated rotate failure")

    r2, w2 = os.pipe()
    os.write(w2, (b"a" * 3000) + b"\n" + (b"b" * 3000) + b"\n")
    os.close(w2)
    orig_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        with mock.patch.object(pane_log, "_rotate_session_log", side_effect=failing_rotate), pytest.raises(OSError, match="simulated rotate failure"):
            pane_log.record(session="mc-rotfail", max_bytes=8192, log_dir=log_dir, in_fd=r2)
        assert signal.getsignal(signal.SIGTERM) == orig_sigterm
        lock_fd = pane_log._acquire_session_lock(log_dir, "mc-rotfail")
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        os.close(r2)

    # If fh.flush() raises OSError in finally, fh.close() must still run so the FD is not leaked
    class _FailFlush:
        def __init__(self):
            self.closed = False
            self.close_calls = 0

        def write(self, _s):
            return len(_s)

        def flush(self):
            raise OSError("ENOSPC")

        def close(self):
            self.close_calls += 1
            self.closed = True

    fake_fh = _FailFlush()
    r3, w3 = os.pipe()
    os.write(w3, b"hello\n")
    os.close(w3)
    try:
        with (
            mock.patch.object(pane_log, "_open_session_log", return_value=(fake_fh, 1, 0, False)),
            pytest.raises(OSError, match="ENOSPC"),
        ):
            pane_log.record(session="mc-flushfail", log_dir=log_dir, in_fd=r3)
        assert fake_fh.closed is True and fake_fh.close_calls == 1
    finally:
        os.close(r3)


def test_attach_respects_code_dir_and_has_nonempty_file_handles_oserror(tmp_path):
    from unittest import mock

    # BUG-INFRA-4: code_dir passed to attach() is the repo root, not scripts/
    fake_repo = tmp_path / "myrepo"
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "scripts" / "pane_log.py").write_text("# stub\n")

    cmds: list[list[str]] = []

    def fake_run(cmd, **_kw):
        cmds.append(list(cmd))
        out = "0\n" if "display-message" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    with mock.patch.object(pane_log.subprocess, "run", side_effect=fake_run):
        assert pane_log.attach("mc-cdir", cwd=str(tmp_path), socket="gl-sock", code_dir=fake_repo) is True
    assert any("pipe-pane" in c and str(fake_repo / "scripts" / "pane_log.py") in c[-1] for c in cmds), cmds

    # BUG-INFRA-11: _has_nonempty_file catches OSError (e.g., vanished file between is_file and stat)
    p = tmp_path / "vanish.jsonl.1"
    p.write_text("data\n")
    assert pane_log._has_nonempty_file(p) is True
    with mock.patch.object(Path, "stat", side_effect=FileNotFoundError("vanished")):
        assert pane_log._has_nonempty_file(p) is False


def test_record_skips_pure_keepalives_and_last_visible_output_ts(tmp_path):
    log_dir = tmp_path / "pane-logs"
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"hello world\r\n")
    os.close(w_fd)
    try:
        assert pane_log.record(session="mc-ka01", cwd="/w/proj", log_dir=log_dir, in_fd=r_fd) > 0
    finally:
        os.close(r_fd)

    # Pure CSI mode-set keepalives (agy re-arming bracketed paste + modifyOtherKeys) are not written
    r2, w2 = os.pipe()
    os.write(w2, b"\x1b[?2004h\x1b[>4;2m")
    os.close(w2)
    try:
        assert pane_log.record(session="mc-ka01", cwd="/w/proj", log_dir=log_dir, in_fd=r2) == 0
    finally:
        os.close(r2)
    lines = (log_dir / "mc-ka01.jsonl").read_text().splitlines()
    assert len(lines) == 2  # meta header + "hello world\r\n" only

    # OSC status events still update sidecar even when mixed with or followed by keepalives
    r3, w3 = os.pipe()
    os.write(w3, b"\x1b]7501;state=done:app=agy\x1b\\")
    os.close(w3)
    try:
        pane_log.record(session="mc-ka01", cwd="/w/proj", log_dir=log_dir, in_fd=r3)
    finally:
        os.close(r3)
    import osc
    assert (osc.load_session_state("mc-ka01", home=tmp_path) or {}).get("status", {}).get("state") == "done"

    # last_visible_output_ts ignores pre-existing keepalive noise and falls back to .jsonl.1 when needed
    (log_dir / "mc-old1.jsonl.1").write_text(
        json.dumps({"ts": 1000, "meta": {"session": "mc-old1", "gen": 0}}) + "\n"
        + json.dumps({"ts": 5000, "d": "Finished task.\r\n"}) + "\n"
    )
    (log_dir / "mc-old1.jsonl").write_text(
        json.dumps({"ts": 6000, "meta": {"session": "mc-old1", "gen": 1}}) + "\n"
        + json.dumps({"ts": 99_000, "d": "\x1b[?2004h\x1b[>4;2m"}) + "\n"
    )
    assert pane_log.last_visible_output_ts("mc-old1", log_dir=log_dir) == (5000, True)
    assert pane_log.last_visible_output_ts("mc-none", log_dir=log_dir) == (None, False)

    # Non-finite JSON floats (NaN/Infinity) are skipped instead of crashing, and log_activity_summary bounds keepalive-only logs
    (log_dir / "mc-nan1.jsonl").write_text(
        '{"ts": NaN, "d": "bad"}\n{"ts": Infinity, "d": "bad2"}\n'
        'not valid json\n{"ts": true, "d": "bool ts"}\n'
        + json.dumps({"ts": 10_000, "d": "\x1b[?2004h\x1b[>4;2m"}) + "\n"
        + json.dumps({"ts": 20_000, "d": "\x1b]7501;state=done:app=agy\x1b\\"}) + "\n"
    )
    summary = pane_log.log_activity_summary("mc-nan1", log_dir=log_dir)
    assert summary == {"vis_ts": None, "non_ka_ts": 20_000, "earliest_ts": 10_000, "has_log": True}

    # Standalone SGR colors and alt-screen toggles are NOT dropped as keepalives (#7.9)
    for keep_seq in (b"\x1b[31m", b"\x1b[0m", b"\x1b[?1049h", b"\x1b[?1049l", b"\x1b[?47h"):
        rk, wk = os.pipe()
        os.write(wk, keep_seq)
        os.close(wk)
        try:
            assert pane_log.record(session="mc-sgr1", cwd="/w/proj", log_dir=log_dir, in_fd=rk) > 0
        finally:
            os.close(rk)

    # Meta-only log -> (None, False); keepalive-only across both .jsonl + .jsonl.1 -> (None, True) with earliest from .jsonl.1
    (log_dir / "mc-meta.jsonl").write_text(json.dumps({"ts": 1000, "meta": {"session": "mc-meta", "gen": 0}}) + "\n")
    assert pane_log.last_visible_output_ts("mc-meta", log_dir=log_dir) == (None, False)
    (log_dir / "mc-kaonly.jsonl.1").write_text(json.dumps({"ts": 1000, "d": "\x1b[?2004h"}) + "\n")
    (log_dir / "mc-kaonly.jsonl").write_text(json.dumps({"ts": 9000, "d": "\x1b[>4;2m"}) + "\n")
    assert pane_log.last_visible_output_ts("mc-kaonly", log_dir=log_dir) == (None, True)
    assert pane_log.log_activity_summary("mc-kaonly", log_dir=log_dir)["earliest_ts"] == 1000

    # Split OSC escape across chunks does NOT falsely register continuation payload as visible output (#7.9)
    (log_dir / "mc-split.jsonl").write_text(
        json.dumps({"ts": 1000, "d": "Real output\n"}) + "\n"
        + json.dumps({"ts": 5000, "d": "\x1b]7501;state="}) + "\n"
        + json.dumps({"ts": 6000, "d": "working\x1b\\"}) + "\n"
        + json.dumps({"ts": 7000, "d": "   \r\n"}) + "\n"
    )
    assert pane_log.last_visible_output_ts("mc-split", log_dir=log_dir) == (1000, True)

    # Backward-block scan across >64 KiB boundary finds earlier visible output and respects cross-block split escapes (#6.7)
    ka_line = json.dumps({"ts": 80_000, "d": "\x1b[?2004h\x1b[>4;2m"}) + "\n"
    big_lines = [json.dumps({"ts": 2000, "d": "Early visible text\n"}) + "\n", "[1, 2, 3]\n"]
    big_lines.extend([ka_line] * 1800)  # > 90 KiB of keepalives
    (log_dir / "mc-big1.jsonl").write_text("".join(big_lines))
    assert pane_log.last_visible_output_ts("mc-big1", log_dir=log_dir) == (2000, True)

    # Split OSC escape straddling a 64 KiB block boundary triggers _preceding_chunks_from_fd lookbehind
    pad = [json.dumps({"ts": 1000, "d": "Before boundary\n"}) + "\n"] + [ka_line] * 200
    prefix_bytes = "".join(pad).encode("utf-8")
    osc_start = json.dumps({"ts": 50_000, "d": "\x1b]7501;state="}) + "\n"
    osc_end = json.dumps({"ts": 51_000, "d": "working\x1b\\"}) + "\n"
    tail_pad = [ka_line] * 1150  # ~64 KiB so osc_end sits near the start of the final 64 KiB block
    assert len(prefix_bytes) > 4096
    (log_dir / "mc-xblk.jsonl").write_text("".join(pad) + osc_start + osc_end + "".join(tail_pad))
    assert pane_log.last_visible_output_ts("mc-xblk", log_dir=log_dir) == (1000, True)

    # Single chunk line larger than 64 KiB block size is reassembled cleanly
    (log_dir / "mc-huge.jsonl").write_text(
        json.dumps({"ts": 3000, "d": "A" * 70_000}) + "\n"
    )
    assert pane_log.last_visible_output_ts("mc-huge", log_dir=log_dir) == (3000, True)

    # Symlink and non-regular (directory) log paths are refused with OSError (fail closed, #7.5/#7.9)
    real_target = tmp_path / "outside.jsonl"
    real_target.write_text(json.dumps({"ts": 5000, "d": "hi\n"}) + "\n")
    (log_dir / "mc-sym1.jsonl").symlink_to(real_target)
    with pytest.raises(OSError):
        pane_log.last_visible_output_ts("mc-sym1", log_dir=log_dir)
    (log_dir / "mc-dir1.jsonl").mkdir()
    with pytest.raises(OSError):
        pane_log.last_visible_output_ts("mc-dir1", log_dir=log_dir)


def test_record_survives_its_folder_being_deleted(tmp_path):
    log_dir = tmp_path / "pane-logs"
    log_file = log_dir / "mc-gone1.jsonl"
    r_fd, w_fd = os.pipe()
    errors: list[BaseException] = []

    def _writer():
        try:
            os.write(w_fd, b"first\n")
            deadline = time.monotonic() + 5.0
            while not (log_file.exists() and log_file.stat().st_size > 0):
                if time.monotonic() > deadline:
                    raise TimeoutError("pane_log.record did not create initial log file")
                time.sleep(0.02)
            shutil.rmtree(log_dir)
            for _ in range(12):
                os.write(w_fd, b"x" * 900 + b"\n")
                time.sleep(0.05)
            os.write(w_fd, b"the end\n")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            os.close(w_fd)

    th = threading.Thread(target=_writer)
    th.start()
    try:
        pane_log.record(session="mc-gone1", cwd="/w/proj", max_bytes=8192, log_dir=log_dir, in_fd=r_fd)
    finally:
        os.close(r_fd)
        th.join(timeout=5)
    assert not th.is_alive() and not errors
    assert "the end" in log_file.read_text()


def test_a_half_written_line_does_not_swallow_the_next_chunk(tmp_path):
    log_dir = tmp_path / "pane-logs"
    log_dir.mkdir()
    (log_dir / "mc-half.jsonl").write_text(json.dumps({"ts": 1, "d": "before\r\n"}) + '\n{"ts": 2, "d": "cut o')
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"after\r\n")
    os.close(w_fd)
    try:
        pane_log.record(session="mc-half", cwd="/w/proj", log_dir=log_dir, in_fd=r_fd)
    finally:
        os.close(r_fd)
    text = "\n".join(e["text"] for e in pane_log.read_session("mc-half", log_dir=log_dir)["entries"])
    assert "before" in text and "after" in text


def test_a_long_clipboard_copy_cut_by_a_read_stays_out_of_the_log():
    copy = "\x1b]52;c;" + "QUJD" * 400
    for cut in (copy, copy + "\x1b"):
        assert pane_log._split_incomplete_esc("shown" + cut) == ("shown", cut)
    done = copy + "\x07later"
    assert pane_log._split_incomplete_esc(done) == (done, "")


def _full_disk(monkeypatch, refusals, no=errno.ENOSPC):
    """The log's next `refusals` writes fail as on a full disk; the first of them after a partial write. Returns the naps taken."""
    real, naps, left = os.write, [], [refusals]
    monkeypatch.setattr(pane_log.time, "sleep", naps.append)

    def write(fd, data):
        if not left[0]:
            return real(fd, data)
        if left[0] == refusals and len(data) > 5:
            left[0] -= 1
            return real(fd, bytes(data)[:5])  # what still fitted
        left[0] -= 1
        raise OSError(no, "full")

    monkeypatch.setattr(pane_log.os, "write", write)
    return naps


def _record_bytes(data, session, log_dir, **kw):
    """record() fed from a file: a busy machine's pipes hold as little as 4 KB, and filling one before the read hangs."""
    src = log_dir.parent / f"{session}.in"
    src.write_bytes(data)
    with open(src, "rb") as f:
        return pane_log.record(session=session, log_dir=log_dir, in_fd=f.fileno(), **kw)


@pytest.mark.parametrize("no", [errno.ENOSPC, errno.EDQUOT])
def test_record_waits_out_a_full_disk_and_loses_nothing(tmp_path, monkeypatch, no):
    """#1062: a disk that is full for a moment ended the recording until someone opened the pane again."""
    d = tmp_path / "logs"
    _record_bytes(b"before\n", "mc-full", d)
    naps = _full_disk(monkeypatch, 4, no)
    _record_bytes(b"during\n" * 2000, "mc-full", d)  # past the stream's own buffer
    assert len(naps) == 3, naps
    recs = [json.loads(line) for line in (d / "mc-full.jsonl").read_text().splitlines()]  # every line whole
    assert "".join(x.get("d", "") for x in recs) == "before\n" + "during\n" * 2000


@pytest.mark.parametrize("refused", ["write", "create"])
def test_record_gives_up_on_a_disk_that_stays_full(tmp_path, monkeypatch, refused):
    clock, d = [1000.0], tmp_path / "logs"
    if refused == "write":
        _record_bytes(b"before\n", "mc-stuck", d)  # a log to close afterwards
        _full_disk(monkeypatch, 10**9)
    else:
        _no_new_files(monkeypatch, "mc-stuck.jsonl", 10**9)
    monkeypatch.setattr(pane_log.time, "monotonic", lambda: clock[0])
    limit = pane_log.DISK_FULL_WAIT_SECS

    def nap(secs):
        clock[0] += secs
        assert clock[0] - 1000 <= limit + 2, "waited past the limit"  # else a lost limit would hang the suite

    monkeypatch.setattr(pane_log.time, "sleep", nap)
    with pytest.raises(OSError) as e:
        _record_bytes(b"hello\n", "mc-stuck", d)
    assert e.value.errno == errno.ENOSPC and clock[0] - 1000 >= limit
    # a rotation can wait three times: to create the file, for its header, for the chunk
    assert 3 * limit < 60 * session_reaper.DEFAULT_THRESHOLDS["superseded_minutes"]


def test_each_full_disk_gets_its_own_wait(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(pane_log.time, "monotonic", lambda: clock[0])
    log = pane_log._open_append(tmp_path / "x.jsonl")
    for text in ("one\n", "two\n"):
        with monkeypatch.context() as m:
            naps = _full_disk(m, 3)
            log.write(text)
            log.flush()
        assert naps, "never waited"
        clock[0] += 2 * pane_log.DISK_FULL_WAIT_SECS
    log.close()
    assert (tmp_path / "x.jsonl").read_text() == "one\ntwo\n"


def _no_new_files(monkeypatch, name, refusals):
    """Creating `name` fails `refusals` times, as with no inode left. Returns the naps taken."""
    real, left, naps = os.open, [refusals], []

    def refuse(path, flags, *a, **kw):
        if left[0] and str(path).endswith(name) and flags & os.O_CREAT and not os.path.exists(path):
            left[0] -= 1
            raise OSError(errno.ENOSPC, "full")
        return real(path, flags, *a, **kw)

    monkeypatch.setattr(pane_log.os, "open", refuse)
    monkeypatch.setattr(pane_log.time, "sleep", naps.append)
    return naps


@pytest.mark.parametrize("name", ["mc-rot.jsonl", "mc-rot.lock"])
def test_record_waits_when_a_full_disk_refuses_a_new_file(tmp_path, monkeypatch, name):
    d = tmp_path / "logs"
    lines = [f"line {i} {'x' * 90}" for i in range(45)]
    if name.endswith(".jsonl"):  # the log is there already: the refused one is the rotation's
        _record_bytes(b"old\n", "mc-rot", d)
    naps = _no_new_files(monkeypatch, name, 2)
    _record_bytes(("\n".join(lines) + "\n").encode(), "mc-rot", d, max_bytes=8192)
    assert len(naps) == 2, naps
    got = "".join(json.loads(x).get("d", "") for p in ("mc-rot.jsonl.1", "mc-rot.jsonl") if (d / p).exists()
                  for x in (d / p).read_text().splitlines())
    assert [x for x in got.splitlines() if x != "old"] == lines


def test_stopping_mid_rotation_with_half_a_character_left_ends_quietly(tmp_path, monkeypatch):
    d = tmp_path / "logs"
    _record_bytes(b"x" * 3000 + b"\n", "mc-stop", d)
    _no_new_files(monkeypatch, "mc-stop.jsonl", 10**9)

    def stopped(_secs):
        raise pane_log._StopRecord()

    monkeypatch.setattr(pane_log.time, "sleep", stopped)
    assert _record_bytes(b"y" * 1500 + "é".encode()[:1], "mc-stop", d, max_bytes=8192) == 0


def test_stopping_a_recorder_that_waits_for_disk_space_is_immediate(tmp_path, monkeypatch):
    log = pane_log._open_append(tmp_path / "x.jsonl")
    _full_disk(monkeypatch, 10**9)
    naps = []

    def stopped(secs):
        naps.append(secs)
        raise pane_log._StopRecord()

    monkeypatch.setattr(pane_log.time, "sleep", stopped)
    log.write("hello\n")
    with pytest.raises(pane_log._StopRecord):
        log.flush()
    for step in (log.flush, log.close):
        with pytest.raises(OSError):
            step()
    assert len(naps) == 1 and log.closed
