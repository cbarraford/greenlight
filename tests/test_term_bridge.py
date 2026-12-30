"""Unit and real-tmux integration tests for scripts/term_bridge.py and standby session filtering."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ade_basement  # noqa: E402
import term_bridge  # noqa: E402


def test_live_session_attaches_read_write_with_our_options_and_no_run_file(tmp_path):
    bridge = object.__new__(term_bridge.TermBridge)
    bridge.tmux_bin = "/usr/bin/tmux"
    bridge.socket = "greenlight"
    bridge.env = {"SHELL": "/bin/sh"}
    bridge.pool = SimpleNamespace(has_session=lambda _session: True, opts_argv=[";", "set", "-g", "status", "off"],
                                  claim=lambda *_a: pytest.fail("a live session is never a pooled claim"))
    bridge.tmux_mark = term_bridge.DEFAULT_TMUX_MARK
    bridge.run_mark = term_bridge.DEFAULT_RUN_MARK
    bridge._write_run_file = lambda _run: pytest.fail("a live session's run is ignored by -A: no temp file")
    argv, warm, marks, run_file = bridge._build_launch_argv("mc-agent", str(tmp_path), "echo ignored")
    new = argv.index("new-session")
    assert argv[:5] == ["/usr/bin/tmux", "-L", "greenlight", "-f", "/dev/null"] and "status" in argv[:new]
    assert argv[new:new + 4] == ["new-session", "-A", "-s", "mc-agent"] and "attach" not in argv and "-r" not in argv
    assert warm is False and marks == [bridge.run_mark.encode(), bridge.tmux_mark.encode()]
    assert run_file is None and argv[-1].endswith("/dev/null/live")


def _read_event(proc: subprocess.Popen[bytes], timeout: float = 5.0) -> dict[str, Any] | None:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        rem = max(0.01, end - time.monotonic())
        if select.select([fd], [], [], rem)[0]:
            line = proc.stdout.readline()
            if not line:
                return None
            return json.loads(line.decode("utf-8"))
    return None


def _send_cmd(proc: subprocess.Popen[bytes], obj: dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write((json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8"))
    proc.stdin.flush()


def _tmux_sessions(sock: str) -> list[str]:
    r = subprocess.run(
        ["tmux", "-L", sock, "list-sessions", "-F", "#{session_name}"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return r.stdout.splitlines() if r.returncode == 0 else []


def test_validation_env_and_tmux_cmd_splitting(tmp_path):
    assert term_bridge.valid_session("mc-abc_123") == "mc-abc_123"
    assert term_bridge.valid_session("gl-warm-1") is None
    assert term_bridge.valid_session("mc-bad;rm") is None
    assert term_bridge.valid_session(123) is None

    assert term_bridge.valid_pane_id("0:12") == "0:12"
    assert term_bridge.valid_pane_id("bad id") is None

    assert term_bridge.valid_socket("greenlight") == "greenlight"
    for bad in ("", "-bad", ".bad", "a..b", "a/b"):
        with pytest.raises(ValueError):
            term_bridge.valid_socket(bad)

    assert term_bridge.clamp_size(120, 40) == (120, 40)
    assert term_bridge.clamp_size(2, 1) == (10, 2)
    assert term_bridge.clamp_size(True, "bad") == (80, 24)

    assert term_bridge.resolve_cwd(str(tmp_path)) == str(tmp_path)
    assert term_bridge.resolve_cwd(f"{tmp_path}/") == str(tmp_path)
    assert term_bridge.resolve_cwd("/nonexistent/gl/dir") == os.path.expanduser("~")
    assert term_bridge.resolve_cwd(f"{tmp_path}/../etc") == os.path.expanduser("~")

    assert term_bridge.sanitize_text("a\x00b\ud800c") == "ab?c"
    assert term_bridge.sanitize_text(123) == ""
    assert term_bridge.default_shell({"SHELL": "/usr/bin/fish"}) == "/usr/bin/fish"
    assert term_bridge.default_shell({}) in ("/bin/zsh", "/bin/sh")
    assert term_bridge._run_shell_cmd("/usr/bin/fish", "$1", "echo hi").startswith("exec /bin/sh -c ")
    assert term_bridge._run_shell_cmd("/bin/zsh", "$1", "echo hi").startswith("exec env DISABLE_AUTO_UPDATE=true /bin/zsh -lic ")

    env = term_bridge.build_env({"PATH": "/usr/bin:/bin", "GREENLIGHT_RUN": "leaked-run-id", "GREENLIGHT_SESSION": "mc-outer", "TMUX": "outer-client"})
    assert "GREENLIGHT_RUN" not in env and "GREENLIGHT_SESSION" not in env and "TMUX" not in env
    assert env["TERM"] == "xterm-256color"
    assert env["COLORTERM"] == "truecolor"
    assert env["TERM_PROGRAM"] == "Greenlight"
    assert env["LANG"] == "en_US.UTF-8"
    assert "/opt/homebrew/bin" in env["PATH"].split(":")
    # diag.install's bins.ensure_path appends the same folders: the terminal still puts them before /usr/bin, once each
    env = term_bridge.build_env({"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"})
    parts = env["PATH"].split(":")
    assert parts.index("/opt/homebrew/bin") < parts.index("/usr/bin") and parts.count("/opt/homebrew/bin") == 1
    # custom user prefixes (venv, pyenv, mise) stay ahead of FAST_PATH_DIRS, while empty PATH keeps /usr/bin
    env = term_bridge.build_env({"PATH": "/my/venv/bin:/usr/bin:/bin:/opt/homebrew/bin"})
    parts = env["PATH"].split(":")
    assert parts[0] == "/my/venv/bin" and parts.index("/opt/homebrew/bin") < parts.index("/usr/bin")
    assert "/usr/bin" in term_bridge.build_env({"PATH": ""})["PATH"].split(":")

    toks = term_bridge._split_tmux_cmds(["set -g status off", "bind -n WheelUpPane 'send -M'", "   ", "unclosed 'quote"])
    assert toks == [";", "set", "-g", "status", "off", ";", "bind", "-n", "WheelUpPane", "send -M"]


def test_term_bridge_honours_bins_tmux(gl_home, tmp_path, monkeypatch):
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    try:
        fake_tmux = tmp_path / "custom-tmux"
        fake_tmux.write_text("#!/bin/sh\nexit 0\n")
        fake_tmux.chmod(0o755)
        (gl_home / "config.json").write_text(json.dumps({"bins": {"tmux": str(fake_tmux)}}))
        b = term_bridge.TermBridge(in_fd=r_in, out_fd=w_out)
        assert b.tmux_bin == str(fake_tmux)
        b.sel.close()

        # a directory override is rejected (tmux disabled)
        bad_dir = tmp_path / "not-tmux"
        bad_dir.mkdir()
        (gl_home / "config.json").write_text(json.dumps({"bins": {"tmux": str(bad_dir)}}))
        b2 = term_bridge.TermBridge(in_fd=r_in, out_fd=w_out)
        assert b2.tmux_bin is None
        b2.sel.close()
    finally:
        for fd in (r_in, w_in, r_out, w_out):
            os.close(fd)


def test_ade_basement_panes_ignores_warm_standby_sessions(monkeypatch):
    sample = "\n".join(
        [
            "%1\tgl-warm-123-abcd\t/w/a\tzsh\t100\tzsh",
            "%2\tmc-real1\t/w/a\t✳ Claude\t101\tclaude",
        ]
    )
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: sample)
    got = ade_basement.panes(cmd=True)
    assert [p["session"] for p in got] == ["mc-real1"]


def test_standby_claims_session_ready_before_warm_client_exits(tmp_path, monkeypatch):
    """A ready tmux session is claimable even while its creating client is finishing."""
    class _FinishingProc:
        def __init__(self) -> None:
            self.rc: int | None = None
            self.killed = False
            self.terminated = False

        def wait(self, timeout: float) -> int:
            if self.rc is not None:
                return self.rc
            raise subprocess.TimeoutExpired("tmux", timeout)

        def poll(self) -> int | None:
            return self.rc

        def kill(self) -> None:
            self.killed = True
            self.rc = -9

        def terminate(self) -> None:
            self.terminated = True
            self.rc = -15

    # Pre-assigned warm_session == session: single rename-session (no respawn) and retired proc reaped cleanly.
    pool = term_bridge.StandbyPool("/usr/bin/tmux", "gl-test", {})
    name = "gl-warm-123-deadbeef"
    proc = _FinishingProc()
    pool.warm_name = name
    pool.warm_cwd = str(tmp_path)
    pool.warm_session = "mc-claimed"
    pool.warm_proc = proc  # type: ignore[assignment]
    quick_calls: list[list[str]] = []
    monkeypatch.setattr(pool, "has_session", lambda session: session == name)
    monkeypatch.setattr(pool, "_run_quick", lambda args, timeout=3.0: (quick_calls.append(args), 0)[1])

    # Mismatched pre-assigned session leaves standby untouched and returns False.
    assert pool.claim(str(tmp_path), "mc-other") is False
    assert pool.warm_name == name and pool.warm_session == "mc-claimed" and quick_calls == []

    assert pool.claim(str(tmp_path), "mc-claimed") is True
    assert pool._retired == [(proc, "")] and proc in pool._retired_at
    assert quick_calls == [["rename-session", "-t", f"={name}", "mc-claimed"]]
    proc.rc = 0
    pool.tick()
    assert pool._retired == [] and not pool._retired_at and len(quick_calls) == 1

    # Legacy warm_session == "": single atomic command configures/respawns private `={name}` before renaming.
    proc_hung = _FinishingProc()
    pool.warm_name = name
    pool.warm_cwd = str(tmp_path)
    pool.warm_session = ""
    pool.warm_proc = proc_hung  # type: ignore[assignment]
    pool.warm_at = time.monotonic() - term_bridge.WARM_DEADLINE - 1.0
    quick_calls.clear()
    assert pool.claim(str(tmp_path), "mc-claimed-hung") is True
    assert pool._retired == [(proc_hung, "")]
    pool.tick()
    assert proc_hung.killed and pool._retired == [] and not pool._retired_at
    assert len(quick_calls) == 1
    assert quick_calls[0][:5] == ["set-environment", "-t", f"={name}", "GREENLIGHT_SESSION", "mc-claimed-hung"]
    assert "GREENLIGHT_SESSION=mc-claimed-hung" in quick_calls[0] and "GREENLIGHT_TMUX_SOCKET=gl-test" in quick_calls[0]
    assert quick_calls[0][-4:] == ["rename-session", "-t", f"={name}", "mc-claimed-hung"]

    # If the client finishes before rename completes, claim() does not append a dead proc to _retired.
    proc_done = _FinishingProc()
    pool.warm_name = name
    pool.warm_cwd = str(tmp_path)
    pool.warm_session = "mc-claimed-fast"
    pool.warm_proc = proc_done  # type: ignore[assignment]
    pool.warm_at = time.monotonic()

    def _finish_during_rename(args: list[str], timeout: float = 3.0) -> int:
        quick_calls.append(args)
        proc_done.rc = 0
        return 0

    quick_calls.clear()
    monkeypatch.setattr(pool, "_run_quick", _finish_during_rename)
    assert pool.claim(str(tmp_path), "mc-claimed-fast") is True
    assert pool._retired == [] and not pool._retired_at

    # Cleanup with a still-running claimed-and-retired proc (empty session name) terminates it without kill-session.
    proc_clean = _FinishingProc()
    pool._retired.append((proc_clean, ""))  # type: ignore[arg-type]
    pool._retired_at[proc_clean] = time.monotonic()  # type: ignore[index]
    quick_calls.clear()
    monkeypatch.setattr(pool, "_run_quick", lambda args, timeout=3.0: (quick_calls.append(args), 0)[1])
    pool.cleanup()
    assert proc_clean.terminated and pool._retired == [] and not pool._retired_at and quick_calls == []

    # Claim fails (pre-assigned or legacy): retired proc is SIGKILLed, only private `={name}` is killed, never `={session}`.
    proc2 = _FinishingProc()
    pool.warm_name = name
    pool.warm_cwd = str(tmp_path)
    pool.warm_session = "mc-claimed"
    pool.warm_proc = proc2  # type: ignore[assignment]
    pool.warm_at = time.monotonic()
    quick_calls.clear()
    monkeypatch.setattr(pool, "_run_quick", lambda args, timeout=3.0: (quick_calls.append(args), 1)[1])

    assert pool.claim(str(tmp_path), "mc-claimed") is False
    assert proc2.killed and pool._retired == [(proc2, "")]
    assert quick_calls == [
        ["rename-session", "-t", f"={name}", "mc-claimed"],
        ["kill-session", "-t", f"={name}"],
    ]
    pool.tick()
    assert pool._retired == [] and not pool._retired_at and len(quick_calls) == 2

    # Legacy claim failure: only private `={name}` is cleaned up, never `={session}`.
    proc3 = _FinishingProc()
    pool.warm_name = name
    pool.warm_cwd = str(tmp_path)
    pool.warm_session = ""
    pool.warm_proc = proc3  # type: ignore[assignment]
    pool.warm_at = time.monotonic()
    quick_calls.clear()
    monkeypatch.setattr(pool, "_run_quick", lambda args, timeout=3.0: (quick_calls.append(args), 1)[1])
    assert pool.claim(str(tmp_path), "mc-env-fail") is False
    assert proc3.killed and pool._retired == [(proc3, "")]
    assert len(quick_calls) == 2 and quick_calls[0][0] == "set-environment"
    assert quick_calls[1] == ["kill-session", "-t", f"={name}"]
    pool.tick()
    assert pool._retired == [] and not pool._retired_at


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_standby_claim_with_real_tmux_and_lingering_warm_proc(tmp_path):
    """Real tmux end-to-end: claim fails while session is absent and succeeds once created even if warm_proc lingers."""
    sock = f"gl-tb-race-{os.getpid()}"
    env = term_bridge.build_env({"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SHELL": "/bin/sh"})
    tmux_bin = shutil.which("tmux", path=env["PATH"])
    assert tmux_bin
    pool = term_bridge.StandbyPool(tmux_bin, sock, env)
    lingering = subprocess.Popen(["/bin/sh", "-c", "exec sleep 30"])
    try:
        # 1. Session does not exist yet + warm_proc still running -> claim returns False and keeps warm state
        missing_name = f"gl-warm-{os.getpid()}-00000001"
        pool.warm_name = missing_name
        pool.warm_cwd = str(tmp_path)
        pool.warm_proc = lingering
        assert pool.claim(str(tmp_path), "mc-miss") is False
        assert pool.warm_name == missing_name and pool.warm_proc is lingering and not pool._retired

        # 2. Session already exists on tmux server while warm_proc is still exiting -> claim renames & retires proc
        ready_name = f"gl-warm-{os.getpid()}-00000002"
        subprocess.run(
            [tmux_bin, "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", ready_name, "-c", str(tmp_path)],
            check=True,
            env=env,
        )
        pool.warm_name = ready_name
        pool.warm_cwd = str(tmp_path)
        pool.warm_proc = lingering
        assert pool.claim(str(tmp_path), "mc-ready") is True
        sessions = _tmux_sessions(sock)
        assert "mc-ready" in sessions and ready_name not in sessions
        assert pool._retired == [(lingering, "")]

        # Reaping the finished warm_proc on tick() leaves the claimed mc-ready session intact
        lingering.terminate()
        lingering.wait(timeout=3)
        pool.tick()
        assert pool._retired == []
        assert "mc-ready" in _tmux_sessions(sock)
    finally:
        if lingering.poll() is None:
            lingering.kill()
            lingering.wait(timeout=3)
        pool.cleanup()
        subprocess.run([tmux_bin, "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_term_bridge_multiplex_standby_claim_run_and_cleanup(tmp_path):
    sock = f"gl-tb-test-{os.getpid()}"
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    run_tmp = tmp_path / "run-tmp"
    run_tmp.mkdir()
    env = os.environ.copy()
    env.update(
        GREENLIGHT_HOME=str(tmp_path / "gl-home"),
        GREENLIGHT_TMUX_SOCKET=sock,
        TMPDIR=str(run_tmp),
        SHELL="/bin/sh",
        PS1="$ ",
        ENV="/dev/null",
    )
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/term_bridge.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=env,
    )
    try:
        ready = _read_event(proc)
        assert ready and ready["e"] == "ready" and ready["tmux"] is True
        assert ready["max_input"] == term_bridge.MAX_INPUT

        _send_cmd(proc, {"op": "config", "tmux_opts": ["set -g status off", "set -g mouse on"], "hooks": []})
        _send_cmd(proc, {"op": "ping"})
        assert _read_event(proc) == {"e": "pong"}

        # 1. Cold open + input/output + resize
        _send_cmd(proc, {"op": "open", "id": "0:1", "session": "mc-tb1", "cwd": str(ws1), "cols": 90, "rows": 30})
        got_mark = False
        opened_warm = None
        while opened_warm is None:
            ev = _read_event(proc)
            assert ev is not None
            if ev.get("e") == "out" and ev.get("mark"):
                assert term_bridge.DEFAULT_TMUX_MARK.encode() in base64.b64decode(ev["d"])
                got_mark = True
            elif ev.get("e") == "opened" and ev.get("id") == "0:1":
                opened_warm = ev["warm"]
        assert got_mark and opened_warm is False

        _send_cmd(proc, {"op": "size", "id": "0:1", "cols": 100, "rows": 35})
        time.sleep(0.15)
        _send_cmd(proc, {"op": "in", "id": "0:1", "d": base64.b64encode(b"echo BRIDGE_OK_1\r").decode()})
        buf = b""
        deadline = time.monotonic() + 4.0
        while b"BRIDGE_OK_1" not in buf and time.monotonic() < deadline:
            ev = _read_event(proc, timeout=1.0)
            if ev and ev.get("e") == "out" and ev.get("id") == "0:1":
                buf += base64.b64decode(ev["d"])
        assert b"BRIDGE_OK_1" in buf

        # 2. Wait briefly for standby replenishment in ws1, then claim it on open!
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if any(s.startswith("gl-warm-") for s in _tmux_sessions(sock)):
                break
            time.sleep(0.05)
        assert any(s.startswith("gl-warm-") for s in _tmux_sessions(sock))

        t0 = time.monotonic()
        _send_cmd(proc, {"op": "open", "id": "0:2", "session": "mc-tb2", "cwd": str(ws1), "cols": 80, "rows": 24})
        warm_hit = None
        while warm_hit is None:
            ev = _read_event(proc)
            assert ev is not None
            if ev.get("e") == "opened" and ev.get("id") == "0:2":
                warm_hit = ev["warm"]
        dt = time.monotonic() - t0
        assert warm_hit is True and dt < 0.5, f"expected warm standby claim under 0.5s, got warm={warm_hit}, dt={dt:.3f}s"

        # 3. Switching warm cwd replaces old standby (still at most 1 gl-warm-* session)
        _send_cmd(proc, {"op": "warm", "cwd": str(ws2)})
        time.sleep(0.25)
        warms = [s for s in _tmux_sessions(sock) if s.startswith("gl-warm-")]
        assert len(warms) <= 1

        # 4. Long `run` executes whole command, emits runMark, leaves no temp files
        out_file = tmp_path / "run_out.txt"
        marker = "LONG_RUN_" + ("x" * 1200)
        run_cmd = f"printf %s {marker} > {out_file}"
        _send_cmd(proc, {"op": "open", "id": "0:3", "session": "mc-tb3", "cwd": str(ws2), "cols": 80, "rows": 24, "run": run_cmd})
        saw_run_mark = False
        deadline = time.monotonic() + 5.0
        while (not saw_run_mark or not out_file.is_file()) and time.monotonic() < deadline:
            ev = _read_event(proc, timeout=0.5)
            if ev and ev.get("e") == "out" and ev.get("id") == "0:3" and ev.get("mark"):
                if term_bridge.DEFAULT_RUN_MARK.encode() in base64.b64decode(ev["d"]):
                    saw_run_mark = True
        assert saw_run_mark and out_file.read_text() == marker
        # Verify the temporary greenlight-run.* file was removed after execution
        deadline = time.monotonic() + 2.0
        while list(run_tmp.glob("greenlight-run.*")) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not list(run_tmp.glob("greenlight-run.*")), "run temp file leaked"

        # 5. Close with kill=True kills session; close with kill=False keeps session alive
        _send_cmd(proc, {"op": "close", "id": "0:3", "session": "mc-tb3", "kill": True})
        _send_cmd(proc, {"op": "close", "id": "0:2", "session": "mc-tb2", "kill": False})
        _send_cmd(proc, {"op": "ping"})
        while True:
            ev = _read_event(proc)
            assert ev is not None
            if ev.get("e") == "pong":
                break
        sess_now = _tmux_sessions(sock)
        assert "mc-tb3" not in sess_now and "mc-tb2" in sess_now and "mc-tb1" in sess_now

        # 6. Bridge shutdown cleans up gl-warm-* while preserving real mc-* user sessions
        assert proc.stdin is not None
        proc.stdin.close()
        proc.wait(timeout=5)
        after = _tmux_sessions(sock)
        assert "mc-tb1" in after and "mc-tb2" in after
        assert not any(s.startswith("gl-warm-") for s in after), f"leaked standby sessions: {after}"
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
        subprocess.run(["tmux", "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_stale_select_event_surrogates_backpressure_and_spawn_failure(tmp_path, monkeypatch):
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    try:
        bridge = term_bridge.TermBridge(socket=f"gl-adv-{os.getpid()}", in_fd=r_in, out_fd=w_out)
        bridge.tmux_bin = None
        bridge.pool.tmux_bin = None

        # 1. Stale select() event for an old PaneProc must NOT drop a newly reopened pane with same id
        class _DummyProc:
            pid = 999999

            def poll(self) -> int | None:
                return 0

            def wait(self, timeout: float = 0.0) -> int:
                return 0

        old_pane = term_bridge.PaneProc("0:1", "mc-1", -1, _DummyProc())  # type: ignore[arg-type]
        new_pane = term_bridge.PaneProc("0:1", "mc-1", 999, _DummyProc())  # type: ignore[arg-type]
        bridge.panes["0:1"] = new_pane
        fake_key = type("K", (), {"data": old_pane})()
        bridge._dispatch_event(fake_key, term_bridge.selectors.EVENT_READ | term_bridge.selectors.EVENT_WRITE)  # type: ignore[arg-type]
        assert bridge.panes.get("0:1") is new_pane, "stale PaneProc event must not kill reopened pane"
        bridge.panes.pop("0:1", None)

        # 2. Lone surrogate + NUL byte in run/config do not crash bridge or leak temp files
        bad_tmp = tmp_path / "no-such-dir"
        bridge.env["TMPDIR"] = str(bad_tmp)
        path = bridge._write_run_file("ok\x00\ud800text")
        assert path and os.path.isfile(path)
        assert Path(path).read_text(encoding="utf-8") == "ok?text"
        os.unlink(path)

        # 3. _spawn_pty failure unlinks tmp_file and does NOT emit run_mark before spawn
        bridge.tmux_bin = "/bin/true"
        bridge.pool.tmux_bin = "/bin/true"
        created: list[str] = []
        orig_write = bridge._write_run_file

        def _track_write(run: str) -> str | None:
            p = orig_write(run)
            if p:
                created.append(p)
            return p

        monkeypatch.setattr(bridge.pool, "has_session", lambda _s: False)
        monkeypatch.setattr(bridge, "_write_run_file", _track_write)
        monkeypatch.setattr(bridge, "_spawn_pty", lambda *a, **kw: (_ for _ in ()).throw(OSError("boom")))
        bridge._handle_open({"op": "open", "id": "0:9", "session": "mc-fail", "cwd": str(tmp_path), "run": "echo hi"})
        out_raw = os.read(r_out, 8192).decode()
        assert '"e":"exit","id":"0:9","code":127' in out_raw
        assert "greenlight-run" not in out_raw, "run_mark must not emit before _spawn_pty succeeds"
        assert created and not os.path.exists(created[0]), "tmp_file must be unlinked on _spawn_pty failure"

        # 4. Oversized line without newline is dropped cleanly, subsequent message still works
        bridge._in_buf.extend(b"x" * (term_bridge.MAX_IN_BUF + 16))
        os.write(w_in, b"tail\n" + json.dumps({"op": "ping"}).encode() + b"\n")
        bridge._read_stdin()
        assert '"e":"pong"' in os.read(r_out, 4096).decode()

        # 5. Output backpressure toggles _paused_read cleanly (with and without an active pane)
        p_r, p_w = os.pipe()
        try:
            live_pane = term_bridge.PaneProc("0:2", "mc-2", p_r, _DummyProc())  # type: ignore[arg-type]
            bridge.panes["0:2"] = live_pane
            bridge.sel.register(p_r, term_bridge.selectors.EVENT_READ, live_pane)
            bridge._out_buf.extend(b"a" * term_bridge.OUT_HIGH_WATER)
            with monkeypatch.context() as mp:
                mp.setattr(os, "write", lambda _fd, _buf: (_ for _ in ()).throw(BlockingIOError()))
                bridge._flush_out()
            assert bridge._paused_read is True and bridge._out_registered is True
            bridge._out_buf.clear()
            bridge._flush_out()
            assert bridge._paused_read is False and bridge._out_registered is False
            bridge.sel.unregister(p_r)
            bridge.panes.pop("0:2", None)
        finally:
            os.close(p_r)
            os.close(p_w)

        # 6. _handle_message exception is caught in _read_stdin without crashing bridge; wake dispatch drains
        monkeypatch.setattr(bridge, "_handle_message", lambda _m: (_ for _ in ()).throw(RuntimeError("boom")))
        os.write(w_in, json.dumps({"op": "ping"}).encode() + b"\n")
        bridge._read_stdin()
        wake_r, wake_w = os.pipe()
        try:
            bridge.wake_fd = wake_r
            os.write(wake_w, b"x")
            bridge._dispatch_event(type("K", (), {"data": "wake"})(), term_bridge.selectors.EVENT_READ)  # type: ignore[arg-type]
            bridge._dispatch_event(type("K", (), {"data": "stdout"})(), term_bridge.selectors.EVENT_WRITE)  # type: ignore[arg-type]
            bridge.wake_fd = None
        finally:
            os.close(wake_r)
            os.close(wake_w)

        # 7. PaneProc.terminate_group / kill_group / stop and _reap_exiting reap children cleanly
        sleeper = subprocess.Popen(["/bin/sh", "-c", "sleep 30"], preexec_fn=os.setsid)
        m_fd, s_fd = os.openpty()
        os.close(s_fd)
        p_sleep = term_bridge.PaneProc("0:3", "mc-3", m_fd, sleeper)
        p_sleep.stop()
        assert sleeper.poll() is not None

        sleeper2 = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM HUP; sleep 30"], preexec_fn=os.setsid)
        m2, s2 = os.openpty()
        os.close(s2)
        p_sleep2 = term_bridge.PaneProc("0:4", "mc-4", m2, sleeper2)
        p_sleep2.close_master()
        bridge._reaping.append((p_sleep2, time.monotonic() - 1.0))
        bridge._reap_exiting()
        sleeper2.wait(timeout=3)
        bridge._reap_exiting()
        assert not bridge._reaping

        # 8. StandbyPool failed warm_proc reap, claim rc != 0 / timeout, and retired proc cleanup
        fake_pool = term_bridge.StandbyPool("/bin/true", f"gl-fake-{os.getpid()}", bridge.env)
        killed: list[str] = []
        monkeypatch.setattr(fake_pool, "has_session", lambda _s: True)
        monkeypatch.setattr(fake_pool, "kill_session", killed.append)

        class _FailProc:
            def __init__(self, rc: int | None) -> None:
                self._rc = rc

            def poll(self) -> int | None:
                return self._rc

            def wait(self, timeout: float = 0.0) -> int:
                if self._rc is None:
                    raise subprocess.TimeoutExpired(["tmux"], timeout)
                return self._rc

            def terminate(self) -> None:
                self._rc = 0

            def kill(self) -> None:
                self._rc = -9

        fake_pool.warm_name = "gl-warm-1-aaaa"
        fake_pool.warm_cwd = str(tmp_path)
        fake_pool.warm_proc = _FailProc(1)  # type: ignore[assignment]
        fake_pool._reap_proc()
        assert fake_pool.warm_name is None and "gl-warm-1-aaaa" in killed

        fake_pool.warm_name = "gl-warm-1-bbbb"
        fake_pool.warm_cwd = str(tmp_path)
        fake_pool.warm_proc = _FailProc(None)  # type: ignore[assignment]
        with monkeypatch.context() as mp:
            mp.setattr(fake_pool, "has_session", lambda _s: False)
            assert fake_pool.claim(str(tmp_path), "mc-x") is False
        assert fake_pool.warm_name == "gl-warm-1-bbbb" and not fake_pool._retired and "gl-warm-1-bbbb" not in killed
        fake_pool.warm_proc = _FailProc(1)  # type: ignore[assignment]
        assert fake_pool.claim(str(tmp_path), "mc-x") is False
        assert fake_pool.warm_name is None and "gl-warm-1-bbbb" in killed

        ret_proc = subprocess.Popen(["/bin/sh", "-c", "sleep 30"])
        fake_pool._retired.append((ret_proc, "gl-warm-1-cccc"))
        fake_pool.cleanup()
        assert ret_proc.poll() is not None and "gl-warm-1-cccc" in killed
        bridge.shutdown()
    finally:
        for fd in (r_in, w_in, r_out, w_out):
            with contextlib.suppress(OSError):
                os.close(fd)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_standby_sweep_stale_claim_collision_and_pipe_hook(tmp_path):
    sock = f"gl-tb-pool-{os.getpid()}"
    env = term_bridge.build_env({"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SHELL": "/bin/sh"})
    tmux_bin = shutil.which("tmux", path=env["PATH"])
    assert tmux_bin
    pool = term_bridge.StandbyPool(tmux_bin, sock, env)
    pipe_marker = tmp_path / "pipe_attached.txt"
    try:
        # 1. Dead-PID gl-warm-* session is swept on startup while mc-* survives
        subprocess.run([tmux_bin, "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "gl-warm-99999999-dead"], check=True)
        subprocess.run([tmux_bin, "-L", sock, "new-session", "-d", "-s", "mc-keep1"], check=True)
        pool.sweep_stale()
        now = _tmux_sessions(sock)
        assert "gl-warm-99999999-dead" not in now and "mc-keep1" in now

        # 2. Failed claim (duplicate session name) kills gl-warm-* instead of leaking it
        pool.set_size(100, 30)
        pool.warm(str(tmp_path))
        assert pool.warm_proc is not None
        pool.warm_proc.wait(timeout=5)
        pool.tick()
        assert pool.claim(str(tmp_path), "mc-keep1") is False
        assert not any(s.startswith("gl-warm-") for s in _tmux_sessions(sock))

        # 3. Rapid warm(ws1) -> warm(ws2) retires first proc cleanly and leaves at most 1 gl-warm-*
        ws1 = tmp_path / "w1"
        ws2 = tmp_path / "w2"
        ws1.mkdir()
        ws2.mkdir()
        pool.warm(str(ws1))
        pool.warm(str(ws2))
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            pool.tick()
            if not pool._retired and pool.warm_proc is None:
                break
            time.sleep(0.05)
        warms = [s for s in _tmux_sessions(sock) if s.startswith("gl-warm-")]
        assert len(warms) == 1 and not pool._retired

        # 4. Real App.paneRecorderHooks pattern skips gl-warm-* and attaches pipe-pane on client-attached after claim
        hook_val = f'if -F "#{{||:#{{pane_pipe}},#{{m:gl-warm-*,#{{session_name}}}}}}" "" "pipe-pane -O \'cat >> {pipe_marker}\'"'
        pool.set_opts(
            ["set -g status off"],
            [f"set-hook -g 'after-new-session[1]' {shlex.quote(hook_val)}", f"set-hook -g 'client-attached[1]' {shlex.quote(hook_val)}"],
        )
        pool.warm(str(ws1))
        assert pool.warm_proc is not None
        pool.warm_proc.wait(timeout=5)
        pool.tick()
        assert not pipe_marker.exists(), "pipe-pane must NOT attach to gl-warm-* standby"
        assert pool.claim(str(ws1), "mc-hooked") is True
        # Attach briefly via a PTY so client-attached[1] fires on renamed mc-hooked
        m_fd, s_fd = os.openpty()
        att = subprocess.Popen([tmux_bin, "-L", sock, "attach-session", "-t", "=mc-hooked"], stdin=s_fd, stdout=s_fd, stderr=s_fd, env=env)
        os.close(s_fd)
        try:
            deadline = time.monotonic() + 3.0
            while not pipe_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert pipe_marker.exists(), "client-attached[1] must attach pipe-pane after standby rename-session"
        finally:
            os.close(m_fd)
            att.terminate()
            att.wait(timeout=3)
    finally:
        pool.cleanup()
        subprocess.run(["tmux", "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_app_swift_wires_term_bridge_and_skips_warm_in_pane_hooks():
    src = "\n".join(
        (ROOT / f"app/Sources/{name}").read_text()
        for name in ("App.swift", "TermBridgePool.swift", "LocalTmux.swift", "BridgeContract.swift", "TerminalBridge.swift")
    )
    assert "final class TermBridgePool" in src
    assert 'case "focusWs":' in src
    hook_body = re.search(r"static func paneRecorderHooks\([^)]*\) -> \[String\] \{.*?\n    \}\n", src, re.S)
    assert hook_body and "gl-warm-*" in hook_body.group(0) and "hostPaths(for: targetHost)" in hook_body.group(0)
    assert "static func isBase64(" in src
    assert "func retireAll(primaryHost:" in src
    assert "ptyPendingIn" in src


def test_standby_pool_and_bridge_edge_paths(tmp_path):
    # No-tmux StandbyPool no-ops cleanly
    no_tmux = term_bridge.StandbyPool(None, "gl-no-tmux", term_bridge.build_env())
    assert no_tmux._run_quick(["list-sessions"]) == 127
    assert no_tmux.has_session("mc-x") is False
    no_tmux.warm(str(tmp_path))
    assert no_tmux.claim(str(tmp_path), "mc-x") is False
    no_tmux.cleanup()

    # In-process TermBridge edge handling (no tmux, bad payloads, kill op, config marks, live run)
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    try:
        bridge = term_bridge.TermBridge(socket=f"gl-edge-{os.getpid()}", in_fd=r_in, out_fd=w_out)
        bridge.tmux_bin = None
        bridge.pool.tmux_bin = None

        # Invalid payloads are ignored without crashing
        bridge._handle_message({"op": "open", "id": "bad id", "session": "mc-1"})
        bridge._handle_message({"op": "in", "id": "0:99", "d": "not-base64!!!"})
        bridge._handle_message({"op": "size", "id": "0:99", "cols": 80, "rows": 24})
        bridge._handle_message({"op": "close", "id": "0:99", "session": "mc-1", "kill": False})
        bridge._handle_message({"op": "kill", "session": "mc-1"})
        bridge._handle_message({"op": "config", "tmux_opts": ["set -g status off"], "hooks": [], "tmux_mark": "TM", "run_mark": "RM"})
        assert bridge.tmux_mark == "TM" and bridge.run_mark == "RM"

        # No-tmux launch argv (plain login shell and `run` path)
        argv_plain, warm, marks_plain, tmp_plain = bridge._build_launch_argv("mc-1", str(tmp_path), "")
        assert warm is False and argv_plain[-1] == "-l" and marks_plain == [] and tmp_plain is None
        argv_run, warm2, marks_run, tmp_run = bridge._build_launch_argv("mc-1", str(tmp_path), "echo hi")
        assert warm2 is False and argv_run[:2] == ["/bin/sh", "-c"] and marks_run == [b"RM"] and tmp_run is None

        # Read invalid JSON + ping via _read_stdin
        os.write(w_in, b"\nnot-json\n[]\n" + json.dumps({"op": "ping"}).encode() + b"\n")
        bridge._read_stdin()
        raw = os.read(r_out, 4096).decode()
        assert '"e":"pong"' in raw
        bridge.shutdown()
    finally:
        for fd in (r_in, w_in, r_out, w_out):
            with contextlib.suppress(OSError):
                os.close(fd)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_term_bridge_kill_op_live_reattach_and_sigterm(tmp_path):
    sock = f"gl-tb-sig-{os.getpid()}"
    env = os.environ.copy()
    env.update(GREENLIGHT_HOME=str(tmp_path / "gl-home"), GREENLIGHT_TMUX_SOCKET=sock, SHELL="/bin/sh", PS1="$ ", ENV="/dev/null")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/term_bridge.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=env,
    )
    try:
        ready = _read_event(proc)
        assert ready and ready["e"] == "ready"
        _send_cmd(proc, {"op": "open", "id": "0:1", "session": "mc-sig1", "cwd": str(tmp_path), "cols": 80, "rows": 24})
        while True:
            ev = _read_event(proc)
            assert ev is not None
            if ev.get("e") == "out" and not ev.get("mark"):
                break
        assert "mc-sig1" in _tmux_sessions(sock)
        # Reattaching a live session with `run` emits runMark without running again
        sentinel = tmp_path / "should_not_exist"
        _send_cmd(proc, {"op": "open", "id": "0:1", "session": "mc-sig1", "cwd": str(tmp_path), "cols": 80, "rows": 24, "run": f"touch {sentinel}"})
        while True:
            ev = _read_event(proc)
            assert ev is not None
            if ev.get("e") == "opened":
                break
        time.sleep(0.2)
        assert not sentinel.exists()
        # Explicit kill op ends the session
        _send_cmd(proc, {"op": "kill", "session": "mc-sig1"})
        _send_cmd(proc, {"op": "ping"})
        while True:
            ev = _read_event(proc)
            assert ev is not None
            if ev.get("e") == "pong":
                break
        assert "mc-sig1" not in _tmux_sessions(sock)
        proc.terminate()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        subprocess.run(["tmux", "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_update_pane_events_during_backpressure_and_cleanup_sigkill_fallback(tmp_path, monkeypatch):
    # BUG-INFRA-1: _update_pane_events registers EVENT_WRITE even when pane was unregistered by read backpressure
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    p_r, p_w = os.pipe()
    try:
        bridge = term_bridge.TermBridge(socket=f"gl-bp-{os.getpid()}", in_fd=r_in, out_fd=w_out)
        bridge.tmux_bin = None
        bridge.pool.tmux_bin = None

        class _Proc:
            pid = 999999

            def poll(self) -> int | None:
                return 0

            def wait(self, timeout: float = 0.0) -> int:
                return 0

        pane = term_bridge.PaneProc("0:1", "mc-1", p_w, _Proc())  # type: ignore[arg-type]
        bridge.panes["0:1"] = pane
        bridge.sel.register(p_w, term_bridge.selectors.EVENT_READ, pane)

        # Backpressure pauses reads and unregisters pane (write_buf is empty)
        bridge._set_read_pause(True)
        with pytest.raises(KeyError):
            bridge.sel.get_key(p_w)

        # Incoming stdin hits BlockingIOError -> write_buf stays buffered and EVENT_WRITE MUST be registered
        with monkeypatch.context() as mp:
            mp.setattr(os, "write", lambda _fd, _buf: (_ for _ in ()).throw(BlockingIOError()))
            bridge._handle_in({"op": "in", "id": "0:1", "d": base64.b64encode(b"hello").decode()})
        assert bytes(pane.write_buf) == b"hello"
        key = bridge.sel.get_key(p_w)
        assert key.events == term_bridge.selectors.EVENT_WRITE

        # Partial write followed by BlockingIOError keeps remainder + EVENT_WRITE; draining completely unregisters while still read-paused
        writes = iter([2])
        def _partial_then_block(_fd: int, _buf: Any) -> int:
            try:
                return next(writes)
            except StopIteration:
                raise BlockingIOError() from None
        with monkeypatch.context() as mp:
            mp.setattr(os, "write", _partial_then_block)
            bridge._flush_pane_write(pane)
        assert bytes(pane.write_buf) == b"llo"
        assert bridge.sel.get_key(p_w).events == term_bridge.selectors.EVENT_WRITE

        bridge._flush_pane_write(pane)
        assert bytes(pane.write_buf) == b""
        assert os.read(p_r, 16) == b"llo"
        with pytest.raises(KeyError):
            bridge.sel.get_key(p_w)

        # OSError during _flush_pane_write drops the pane and emits exit
        pane.write_buf.extend(b"boom")
        real_write = os.write
        def _fail_pane_write(fd: int, buf: Any) -> int:
            if fd == p_w:
                raise OSError("EIO")
            return real_write(fd, buf)
        with monkeypatch.context() as mp:
            mp.setattr(os, "write", _fail_pane_write)
            bridge._flush_pane_write(pane)
        assert "0:1" not in bridge.panes
        assert '"e":"exit","id":"0:1"' in os.read(r_out, 4096).decode()

        # _read_stdin EOF and OSError set _stop; _flush_out OSError sets _stop
        bridge._stop = False
        with monkeypatch.context() as mp:
            mp.setattr(os, "read", lambda _fd, _n: (_ for _ in ()).throw(BlockingIOError()))
            bridge._read_stdin()
        assert bridge._stop is False
        with monkeypatch.context() as mp:
            mp.setattr(os, "read", lambda _fd, _n: b"")
            bridge._read_stdin()
        assert bridge._stop is True

        bridge._stop = False
        with monkeypatch.context() as mp:
            mp.setattr(os, "read", lambda _fd, _n: (_ for _ in ()).throw(OSError("EBADF")))
            bridge._read_stdin()
        assert bridge._stop is True

        bridge._stop = False
        bridge._out_buf.extend(b"payload")
        with monkeypatch.context() as mp:
            mp.setattr(os, "write", lambda _fd, _buf: (_ for _ in ()).throw(OSError("EPIPE")))
            bridge._flush_out()
        assert bridge._stop is True

        # BUG-INFRA-16: StandbyPool.cleanup() falls back to kill() when warm_proc.wait() times out
        killed_flag = {"term": 0, "kill": 0, "waits": 0}

        class _StubbornProc:
            def poll(self) -> int | None:
                return None

            def terminate(self) -> None:
                killed_flag["term"] += 1

            def kill(self) -> None:
                killed_flag["kill"] += 1

            def wait(self, timeout: float = 0.0) -> int:
                killed_flag["waits"] += 1
                if killed_flag["waits"] == 1:
                    raise subprocess.TimeoutExpired(["tmux"], timeout)
                return -9

        pool = term_bridge.StandbyPool("/bin/true", f"gl-clean-{os.getpid()}", bridge.env)
        monkeypatch.setattr(pool, "kill_session", lambda _s: None)
        pool.warm_name = "gl-warm-1-stubborn"
        pool.warm_proc = _StubbornProc()  # type: ignore[assignment]
        pool.cleanup()
        assert killed_flag == {"term": 1, "kill": 1, "waits": 2}
        assert pool.warm_proc is None and pool.warm_name is None

        bridge.shutdown()
    finally:
        for fd in (r_in, w_in, r_out, w_out, p_r, p_w):
            with contextlib.suppress(OSError):
                os.close(fd)




@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_standby_clients_blocked_on_the_socket_lock_never_pile_up(tmp_path, monkeypatch):
    """2026-12-07: standby `start-server ; new-session gl-warm-*` clients hung on tmux's socket lock and piled up, one per
    workspace switch: such a client ignores SIGTERM, so retiring it with terminate() left it running for good."""
    import fcntl

    sock = f"gl-tb-hung-{os.getpid()}"
    env = term_bridge.build_env({"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SHELL": "/bin/sh"})
    tmux_bin = shutil.which("tmux", path=env["PATH"])
    assert tmux_bin
    sock_dir = Path(env.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"  # noqa: S108 - where the pool's tmux looks
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    pool = term_bridge.StandbyPool(tmux_bin, sock, env)
    ws1, ws2 = tmp_path / "w1", tmp_path / "w2"
    ws1.mkdir()
    ws2.mkdir()
    with open(sock_dir / f"{sock}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # what a server stuck starting holds: every new start-capable client waits on it
        try:
            pool.warm(str(ws1))
            first = pool.warm_proc
            assert first is not None
            time.sleep(0.5)
            assert first.poll() is None  # blocked on the lock
            pool.warm(str(ws2))  # a workspace switch retires it
            second = pool.warm_proc
            assert second is not None and second is not first
            deadline = time.monotonic() + 3.0
            while (first.poll() is None or pool._retired) and time.monotonic() < deadline:
                pool.tick()
                time.sleep(0.05)
            assert first.poll() is not None and not pool._retired  # SIGKILL: gone, not left waiting forever
            monkeypatch.setattr(term_bridge, "WARM_DEADLINE", 0.2)  # the one still warming is cut off too
            time.sleep(0.3)
            pool.tick()
            assert second.poll() is not None and pool.warm_proc is None and pool.warm_name is None
        finally:
            pool.cleanup()
            with contextlib.suppress(FileNotFoundError):
                os.unlink(sock_dir / f"{sock}.lock")
    subprocess.run([tmux_bin, "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert not [ln for ln in subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout.splitlines()
                if f"-L {sock} " in ln]


def test_a_deaf_server_gets_a_plain_shell_that_says_why_and_no_tmux(monkeypatch, tmp_path):
    import tmux_server

    def deaf(*a, **k):
        raise tmux_server.Deaf("a tmux server holds -L gl-x but isn't answering")
    monkeypatch.setattr(tmux_server, "ensure", deaf)
    bridge = term_bridge.TermBridge.__new__(term_bridge.TermBridge)
    bridge.tmux_bin, bridge.socket, bridge.env = "/usr/bin/tmux", "gl-x", {"SHELL": "/bin/sh"}
    bridge.pool = SimpleNamespace(has_session=lambda s: False, claim=lambda c, s: False, opts_argv=[])
    bridge.run_mark = bridge.tmux_mark = "m"
    bridge._write_run_file = lambda _run: pytest.fail("a deaf server's run is never handed on")
    argv, attached, marks, tmp = bridge._build_launch_argv("mc-x", str(tmp_path), "echo brief")
    assert argv[:2] == ["/bin/sh", "-c"] and "isn't answering" in argv[4] and not attached and tmp is None
    assert marks == [] and "echo brief" not in " ".join(argv)  # no tmux or run mark: the page never takes it as delivered
    assert "/usr/bin/tmux" not in argv and not any("new-session" in a or "start-server" in a for a in argv)
    out = subprocess.run(argv[:4] + [argv[4], "/bin/true"], capture_output=True, text=True, timeout=10).stdout
    assert out == "greenlight: a tmux server holds -L gl-x but isn't answering\n"
    deaf_env = bridge._pane_env("mc-x", argv)
    assert deaf_env["GREENLIGHT_SESSION"] == "mc-x" and deaf_env["GREENLIGHT_TMUX_SOCKET"] == "gl-x"
    tmux_env = bridge._pane_env("mc-x", ["/usr/bin/tmux", "-L", "gl-x", "attach-session"])
    assert "GREENLIGHT_SESSION" not in tmux_env and tmux_env["GREENLIGHT_TMUX_SOCKET"] == "gl-x"
    pool = term_bridge.StandbyPool("/usr/bin/tmux", "gl-x", {})
    pool.warm(str(tmp_path))
    assert pool.warm_proc is None and pool.warm_name is None  # nothing warmed on it either


def _pane_cwd(sock: str, session: str, want: str, timeout: float = 5.0) -> str:
    """The pane's shell's cwd (polled: the shell needs a moment to cd), realpath'd as tmp dirs sit under a symlink."""
    got, end = "", time.monotonic() + timeout
    while time.monotonic() < end:
        r = subprocess.run(["tmux", "-L", sock, "display", "-p", "-t", f"{session}:", "#{pane_current_path}"],
                           capture_output=True, text=True, timeout=5)
        got = os.path.realpath(r.stdout.strip()) if r.stdout.strip() else ""
        if got == want:
            break
        time.sleep(0.1)
    return got


def _opened(proc: subprocess.Popen[bytes], pane_id: str) -> bool:
    while True:
        ev = _read_event(proc)
        assert ev is not None, f"no opened event for {pane_id}"
        if ev.get("e") == "opened" and ev.get("id") == pane_id:
            return bool(ev["warm"])


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_new_terminals_open_in_their_dir_when_the_servers_own_cwd_is_gone(tmp_path):
    """2026-12-08: the Mac's server got stuck in a removed worktree (a fork that failed out of open files skips tmux 3.7's
    chdir back), and from then on tmux ignored `-c`: every new home terminal (and warm standby) started in the dead dir
    and its shell hung. Each pane now cds itself: a cold open, a warm claim and a run all land in their dir, no restart."""
    sock = f"gl-tb-deadcwd-{os.getpid()}"
    dead, ws = tmp_path / "removed-worktree", tmp_path / "ws"
    dead.mkdir()
    ws.mkdir()
    want = os.path.realpath(ws)
    tmux = ["tmux", "-L", sock, "-f", "/dev/null"]
    subprocess.run([*tmux, "new-session", "-d", "-s", "keep"], cwd=dead, check=True, timeout=10)  # the server's cwd: dead
    dead.rmdir()
    subprocess.run([*tmux, "new-session", "-d", "-s", "raw", "-c", str(ws)], check=True, timeout=10)
    raw = _pane_cwd(sock, "raw", want, timeout=1.0)  # tmux 3.7: the dead dir; tmux that chdirs in the child: ws
    env = os.environ.copy()
    env.update(GREENLIGHT_HOME=str(tmp_path / "gl-home"), GREENLIGHT_TMUX_SOCKET=sock, SHELL="/bin/sh", PS1="$ ", ENV="/dev/null")
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/term_bridge.py")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        ready = _read_event(proc)
        assert ready and ready["e"] == "ready" and ready["tmux"] is True
        _send_cmd(proc, {"op": "open", "id": "0:1", "session": "mc-cold", "cwd": str(ws), "cols": 80, "rows": 24})
        assert _opened(proc, "0:1") is False
        assert _pane_cwd(sock, "mc-cold", want) == want

        deadline = time.monotonic() + 5.0  # the open warmed a standby in ws: claim it
        while not any(s.startswith("gl-warm-") for s in _tmux_sessions(sock)) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)
        _send_cmd(proc, {"op": "open", "id": "0:2", "session": "mc-warm", "cwd": str(ws), "cols": 80, "rows": 24})
        assert _opened(proc, "0:2") is True
        assert _pane_cwd(sock, "mc-warm", want) == want

        _send_cmd(proc, {"op": "open", "id": "0:3", "session": "mc-run", "cwd": str(ws), "cols": 80, "rows": 24,
                         "run": "pwd -P > ran.txt"})
        assert _opened(proc, "0:3") is False
        deadline = time.monotonic() + 30.0  # the shell makes the file before pwd writes to it
        while not ((ws / "ran.txt").is_file() and (ws / "ran.txt").read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (ws / "ran.txt").read_text().strip() == want
        assert _pane_cwd(sock, "mc-run", want) == want
        if sys.platform == "darwin" and shutil.which("brew"):
            assert raw != want, "this tmux honours -c with a dead server cwd: the test no longer reproduces the bug"
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
        subprocess.run([*tmux, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _open_and_wait(proc: subprocess.Popen[bytes], msg: dict[str, Any]) -> bool:
    _send_cmd(proc, {"op": "open", "cols": 80, "rows": 24, **msg})
    return _opened(proc, msg["id"])


def _pane_path(sock: str, session: str) -> str:
    deadline = time.monotonic() + 4.0
    out = ""
    while time.monotonic() < deadline:
        r = subprocess.run(["tmux", "-L", sock, "display-message", "-p", "-t", f"={session}:", "#{pane_current_path}"],
                           capture_output=True, text=True, timeout=5)
        out = r.stdout.removesuffix("\n")
        if out:
            return os.path.realpath(out)
        time.sleep(0.05)
    return out


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "csh", "tcsh", "fish"])
def test_a_pane_command_moves_into_its_folder_in_every_shell(tmp_path, shell):
    """tmux runs it in the user's own shell. csh and tcsh have no `2>`: they opened every terminal in the home folder."""
    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"no {shell} here")
    home, work = tmp_path / "home", tmp_path / "it's a folder"
    home.mkdir()
    work.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"]}
    for target, lands in ((work, work), (tmp_path / "gone", home)):
        p = subprocess.run([exe, "-c", term_bridge._in_dir(str(target), "pwd")], env=env, cwd="/", capture_output=True, text=True, timeout=30,
                           preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))  # as tmux does: with it ignored, csh loops
        assert os.path.realpath(p.stdout.strip()) == os.path.realpath(lands), p.stderr


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_panes_open_when_the_login_shell_cannot_read_sh(tmp_path):
    """tmux runs a lone command string through `$SHELL -c`: under xonsh (this stand-in refuses every -c, as it does a POSIX
    line) a pane, its run and the standby died at once and left greenlight-run files behind."""
    shell, runs, work = tmp_path / "xonsh", tmp_path / "runs", tmp_path / "it's a folder"
    runs.mkdir()
    work.mkdir()
    shell.write_text('#!/bin/sh\n[ "$1" = -l ] || { echo SyntaxError; exit 1; }\necho "login shell in $PWD"\nexec sleep 60\n')
    shell.chmod(0o755)
    sock = f"gl-tb-xonsh-{os.getpid()}"
    env = {**os.environ, "SHELL": str(shell), "TMPDIR": str(runs), "GREENLIGHT_HOME": str(tmp_path / "gl-home"), "TERM": "xterm-256color"}
    env.pop("TMUX", None)
    bridge = term_bridge.TermBridge(socket=sock, in_fd=0, out_fd=1)
    bridge.env = bridge.pool.env = env
    tmux = ["tmux", "-L", sock]

    def screen(session: str, want: str) -> str:
        end, out = time.monotonic() + 15, ""
        while want not in out and time.monotonic() < end:
            out = subprocess.run([*tmux, "capture-pane", "-p", "-J", "-t", f"={session}:"], capture_output=True, text=True, timeout=5).stdout
            time.sleep(0.05)
        return out

    try:
        subprocess.run([*tmux, "-f", "/dev/null", "new-session", "-d", "-s", "keep", "sleep", "60"], env=env, check=True, timeout=10)
        brief = runs / "greenlight-run.x"
        brief.write_text("echo brief ran")
        bridge._write_run_file = lambda _run: str(brief)
        for session, run in (("mc-plain", ""), ("mc-run", "echo brief ran")):
            argv = bridge._build_launch_argv(session, str(work), run)[0]
            argv.insert(argv.index("new-session") + 1, "-d")
            subprocess.run(argv, env=env, check=True, timeout=10)
            out = screen(session, "login shell in")
            assert "login shell in" in out and "it's a folder" in out and ("brief ran" in out) == bool(run), out
        assert list(runs.glob("greenlight-run.*")) == []
        bridge.pool.warm(str(work))
        assert bridge.pool.warm_proc is not None and bridge.pool.warm_name
        bridge.pool.warm_proc.wait(timeout=10)
        assert "it's a folder" in screen(bridge.pool.warm_name, "login shell in")
    finally:
        bridge.pool.cleanup()
        subprocess.run([*tmux, "kill-server"], capture_output=True, timeout=5)


def test_open_from_a_pane_starts_in_its_live_folder(tmp_path):
    """A new tab/split (`from`: the active pane's session) starts where that pane's shell has cd'd to; an unknown session,
    a folder that's gone, or none falls back to the workspace's own folder, including the next standby."""
    sock = f"gl-tb-from-{os.getpid()}"
    ws = tmp_path / "ws"
    sub = ws / "deep" / "er"
    sub.mkdir(parents=True)
    env = os.environ.copy()
    env.update(GREENLIGHT_HOME=str(tmp_path / "gl-home"), GREENLIGHT_TMUX_SOCKET=sock, SHELL="/bin/sh", PS1="$ ", ENV="/dev/null")
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/term_bridge.py")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        assert (_read_event(proc) or {}).get("tmux") is True
        _send_cmd(proc, {"op": "config", "tmux_opts": ["set -g status off"], "hooks": []})
        _open_and_wait(proc, {"id": "0:1", "session": "mc-src", "cwd": str(ws)})
        assert _pane_path(sock, "mc-src") == os.path.realpath(ws)
        _send_cmd(proc, {"op": "in", "id": "0:1", "d": base64.b64encode(f"cd {shlex.quote(str(sub))}\r".encode()).decode()})
        deadline = time.monotonic() + 4.0
        while _pane_path(sock, "mc-src") != os.path.realpath(sub) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _pane_path(sock, "mc-src") == os.path.realpath(sub)

        _send_cmd(proc, {"op": "warm", "cwd": str(ws), "from": "mc-src"})
        want = os.path.realpath(sub)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            warm = [s for s in _tmux_sessions(sock) if s.startswith("gl-warm-")]
            if len(warm) == 1 and _pane_cwd(sock, warm[0], want, timeout=0.2) == want:
                break
            time.sleep(0.05)
        # A background open (no focus hint) must leave that shell ready for the active tab.
        assert not _open_and_wait(proc, {"id": "0:7", "session": "mc-background", "cwd": str(ws)})
        # The next focus hint can arrive before tmux can report the new shell's directory.
        _send_cmd(proc, {"op": "warm", "cwd": str(ws), "from": "mc-notready"})
        assert _open_and_wait(proc, {"id": "0:2", "session": "mc-new", "cwd": str(ws), "from": "mc-src"}), "warm hit after cd"
        assert _pane_path(sock, "mc-new") == os.path.realpath(sub), "a new pane starts in the active pane's live folder"
        spaced = ws / "trailing "
        spaced.mkdir()
        _send_cmd(proc, {"op": "in", "id": "0:1", "d": base64.b64encode(f"cd {shlex.quote(str(spaced))}\r".encode()).decode()})
        deadline = time.monotonic() + 4.0
        while _pane_path(sock, "mc-src") != os.path.realpath(spaced) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _pane_path(sock, "mc-src") == os.path.realpath(spaced)
        assert not _open_and_wait(proc, {"id": "0:6", "session": "mc-spaced", "cwd": str(ws), "from": "mc-src"}), "source moved since warm"
        assert _pane_path(sock, "mc-spaced") == os.path.realpath(spaced), "a folder ending in a space stays intact"
        _send_cmd(proc, {"op": "in", "id": "0:1", "d": base64.b64encode(f"cd {shlex.quote(str(sub))}\r".encode()).decode()})
        deadline = time.monotonic() + 4.0
        while _pane_path(sock, "mc-src") != os.path.realpath(sub) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _pane_path(sock, "mc-src") == os.path.realpath(sub)
        _open_and_wait(proc, {"id": "0:3", "session": "mc-other", "cwd": str(ws), "from": "mc-nothere"})
        assert _pane_path(sock, "mc-other") == os.path.realpath(ws), "no such session on this host: the workspace's folder"
        _open_and_wait(proc, {"id": "0:4", "session": "mc-bad", "cwd": str(ws), "from": "x; rm -rf /"})
        assert _pane_path(sock, "mc-bad") == os.path.realpath(ws), "an invalid from is ignored"
        sub.rmdir()  # the source pane's folder is deleted under it (Linux tmux says "<path> (deleted)")
        _open_and_wait(proc, {"id": "0:5", "session": "mc-gone", "cwd": str(ws), "from": "mc-src"})
        assert _pane_path(sock, "mc-gone") == os.path.realpath(ws), "a folder that's gone: the workspace's, not ~"
        deadline = time.monotonic() + 3.0
        while not any(s.startswith("gl-warm-") for s in _tmux_sessions(sock)) and time.monotonic() < deadline:
            time.sleep(0.05)
        warm = [s for s in _tmux_sessions(sock) if s.startswith("gl-warm-")]
        assert warm and _pane_path(sock, warm[0]) == os.path.realpath(ws), "a missing source folder also returns the standby to the workspace"
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
        subprocess.run(["tmux", "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_pane_cwd_without_tmux_or_session_is_empty():
    pool = term_bridge.StandbyPool(None, "gl-none", {})
    assert pool.pane_cwd("mc-x") == "" and pool.pane_cwd("") == ""


def test_large_paste_paused_reader_and_overflow(monkeypatch):
    bridge = object.__new__(term_bridge.TermBridge)
    pane = SimpleNamespace(master_fd=42, pane_id="p", write_buf=bytearray())
    bridge.panes = {"p": pane}
    events, written = [], bytearray()
    monkeypatch.setattr(bridge, "send", events.append)
    monkeypatch.setattr(bridge, "_update_pane_events", lambda _p: None)

    def enqueue(data):
        frame = {"id": "p", "d": base64.b64encode(data).decode()}
        assert len(json.dumps(frame)) < term_bridge.MAX_IN_BUF
        bridge._handle_in(frame)

    def paused(_fd, _buf):
        raise BlockingIOError

    def resume(_fd, buf):
        written.extend(buf[:8191])
        return min(len(buf), 8191)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", paused)
        paste = b"\x1b[200~" + "界".encode() * 400000 + b"\x1b[201~"
        enqueue(b"")
        enqueue(paste)
        enqueue(b"x")
        enqueue(paste)
        assert not events
        enqueue(b"a" * term_bridge.MAX_INPUT)
        enqueue(b"b" * (term_bridge.MAX_INPUT + 1))
        assert events == [{"e": "input_rejected", "id": "p"}] * 2
        patch.setattr(os, "write", resume)
        bridge._flush_pane_write(pane)
    assert not pane.write_buf
    assert written == paste + b"x" + paste


def test_pause_stops_one_pane_and_loses_nothing():
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    a_r, a_w = os.pipe()
    b_r, b_w = os.pipe()
    try:
        bridge = term_bridge.TermBridge(socket=f"gl-pause-{os.getpid()}", in_fd=r_in, out_fd=w_out)
        for name, fd in (("0:1", a_r), ("0:2", b_r)):
            os.set_blocking(fd, False)
            bridge.panes[name] = term_bridge.PaneProc(name, "mc-1", fd, SimpleNamespace(pid=999999))  # type: ignore[arg-type]
            bridge._update_pane_events(bridge.panes[name])

        def readable() -> set[str]:
            return {k.data.pane_id for k, _ in bridge.sel.select(timeout=0) if isinstance(k.data, term_bridge.PaneProc)}

        os.write(a_w, b"one")
        os.write(b_w, b"two")
        bridge._handle_message({"op": "pause", "id": "0:1", "on": True})
        assert readable() == {"0:2"}
        # The shared output buffer filling and draining must not start a paused pane again
        bridge._set_read_pause(True)
        bridge._set_read_pause(False)
        assert readable() == {"0:2"}
        bridge._handle_message({"op": "pause", "id": "0:1", "on": False})
        assert readable() == {"0:1", "0:2"}
        bridge._handle_message({"op": "pause", "id": "gone", "on": True})
        bridge._read_pane(bridge.panes["0:1"])
        assert json.loads(os.read(r_out, 65536))["d"] == base64.b64encode(b"one").decode()
    finally:
        for fd in (r_in, w_in, r_out, w_out, a_r, a_w, b_r, b_w):
            os.close(fd)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_term_bridge_configures_tmux_opts_once_per_server_pid(tmp_path):
    """#201: StandbyPool.ensure_opts_prefix leaves cold sockets untouched (returns inline prefix),
    configures server-global tmux opts once per live server PID, skips repeating opts on subsequent panes,
    and re-applies if opts change or the server restarts."""
    sock = f"gl-tb-opts-once-{os.getpid()}"
    tmux_bin = shutil.which("tmux")
    env = term_bridge.build_env({"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SHELL": "/bin/sh"})
    pool = term_bridge.StandbyPool(tmux_bin, sock, env)
    pool.set_opts(["set -g status off", "set -g mouse on"], [])
    try:
        # Cold socket (0 sessions): returns inline start-server + opts prefix without leaving an empty server behind
        cold_prefix = pool.ensure_opts_prefix()
        assert cold_prefix[0] == "start-server" and "mouse" in cold_prefix
        assert pool._opts_server_pid is None

        # Start one real session; now ensure_opts_prefix configures server once and returns []
        subprocess.run([tmux_bin, "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "mc-seed", "/bin/sh"], check=True, timeout=5)
        prefix1 = pool.ensure_opts_prefix()
        assert prefix1 == []
        pid1 = pool._opts_server_pid
        assert pid1 and pid1 > 0
        out = subprocess.run([tmux_bin, "-L", sock, "show-option", "-gv", "mouse"], capture_output=True, text=True, timeout=5)
        assert out.stdout.strip() == "on"

        # Second call reuses the live PID/inode cache without re-running start-server/opts
        prefix2 = pool.ensure_opts_prefix()
        assert prefix2 == [] and pool._opts_server_pid == pid1

        # Changing options invalidates cache and applies the new option
        pool.set_opts(["set -g status off", "set -g mouse off"], [])
        assert pool._opts_server_pid is None
        assert pool.ensure_opts_prefix() == []
        out2 = subprocess.run([tmux_bin, "-L", sock, "show-option", "-gv", "mouse"], capture_output=True, text=True, timeout=5)
        assert out2.stdout.strip() == "off"

        # Killing the server invalidates the live PID check so the next cold pane falls back to inline prefix
        subprocess.run([tmux_bin, "-L", sock, "kill-server"], capture_output=True, timeout=5)
        deadline = time.monotonic() + 2.0
        while pool._opts_live() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pool._opts_live() is False
        assert pool.ensure_opts_prefix()[0] == "start-server"

        # Restart with a live session: new server PID is configured once and OSC 6973 FRESH_MARK stays in sync
        subprocess.run([tmux_bin, "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "mc-seed2", "/bin/sh"], check=True, timeout=5)
        assert pool.ensure_opts_prefix() == []
        assert pool._opts_server_pid and pool._opts_server_pid != pid1

        bridge = object.__new__(term_bridge.TermBridge)
        bridge.tmux_bin = tmux_bin
        bridge.socket = sock
        bridge.env = env
        bridge.pool = pool
        bridge.tmux_mark = term_bridge.DEFAULT_TMUX_MARK
        bridge.run_mark = term_bridge.DEFAULT_RUN_MARK
        bridge.fresh_mark = term_bridge.DEFAULT_FRESH_MARK
        argv_fresh, _, marks_fresh, _ = bridge._build_launch_argv("mc-fresh-1", str(tmp_path), "")
        assert "start-server" not in argv_fresh
        assert term_bridge.DEFAULT_TMUX_MARK.encode() in marks_fresh[0]
        assert term_bridge.DEFAULT_FRESH_MARK.encode() in marks_fresh[0]
        subprocess.run([tmux_bin, "-L", sock, "new-session", "-d", "-s", "mc-fresh-1", "/bin/sh"], check=True, timeout=5)
        _, _, marks_live, _ = bridge._build_launch_argv("mc-fresh-1", str(tmp_path), "")
        assert term_bridge.DEFAULT_TMUX_MARK.encode() in marks_live[0]
        assert term_bridge.DEFAULT_FRESH_MARK.encode() not in marks_live[0]
    finally:
        subprocess.run([tmux_bin, "-L", sock, "kill-server"], capture_output=True, timeout=5)


def test_ensure_opts_prefix_edge_cases(tmp_path, monkeypatch):
    # No tmux binary: falls back to inline prefix; empty opts_argv returns []
    pool_none = term_bridge.StandbyPool(None, "gl-none", {})
    pool_none.set_opts(["set -g status off"], [])
    assert pool_none.ensure_opts_prefix()[0] == "start-server"
    pool_empty = term_bridge.StandbyPool("/usr/bin/tmux", "gl-empty", {})
    assert pool_empty.ensure_opts_prefix() == []

    # Inode mismatch invalidates live cache
    sock_file = tmp_path / "sock"
    sock_file.write_text("x")
    pool = term_bridge.StandbyPool("/usr/bin/tmux", "gl-edge", {})
    pool.set_opts(["set -g status off"], [])
    pool._opts_server_pid = os.getpid()
    pool._opts_socket_path = str(sock_file)
    pool._opts_socket_ino = sock_file.stat().st_ino + 1
    assert pool._opts_live() is False and pool._opts_server_pid is None

    # Probe timeout kills proc and falls back to inline prefix
    killed = []

    class HangProbe:
        returncode = None

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(["tmux"], timeout or 1)

        def kill(self):
            killed.append("probe")

        def wait(self, timeout=None):
            return -9

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: HangProbe())
    assert pool.ensure_opts_prefix()[0] == "start-server" and killed == ["probe"]

    # Apply timeout kills apply_proc and falls back to inline prefix
    calls = {"n": 0}

    class OkProbe:
        returncode = 0

        def communicate(self, timeout=None):
            return f"{os.getpid()}\t{sock_file}\n".encode(), b""

    class HangApply:
        returncode = None

        def wait(self, timeout=None):
            if self.returncode is None:
                self.returncode = -9
                raise subprocess.TimeoutExpired(["tmux"], timeout or 1)
            return -9

        def kill(self):
            killed.append("apply")

    def fake_popen(*a, **k):
        calls["n"] += 1
        return OkProbe() if calls["n"] == 1 else HangApply()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    assert pool.ensure_opts_prefix()[0] == "start-server" and killed == ["probe", "apply"]

    # OSError falls back cleanly
    def fail_popen(*a, **k):
        raise OSError("boom")

    monkeypatch.setattr(subprocess, "Popen", fail_popen)
    assert pool.ensure_opts_prefix()[0] == "start-server"

    # Config fresh_mark override
    bridge = object.__new__(term_bridge.TermBridge)
    bridge.pool = pool
    bridge.tmux_mark = term_bridge.DEFAULT_TMUX_MARK
    bridge.run_mark = term_bridge.DEFAULT_RUN_MARK
    bridge.fresh_mark = term_bridge.DEFAULT_FRESH_MARK
    bridge._handle_config({"tmux_opts": ["set -g status off"], "hooks": [], "fresh_mark": "FM"})
    assert bridge.fresh_mark == "FM"


def _tmux_show_env(sock: str, target: str | None = None) -> dict[str, str]:
    args = ["tmux", "-L", sock, "show-environment"]
    if target is None:
        args.append("-g")
    else:
        args.extend(["-t", f"={target}"])
    r = subprocess.run(args, capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        return {}
    return dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln and not ln.startswith("-"))


def _read_until(proc: subprocess.Popen[bytes], pane_id: str, needle: bytes, timeout: float = 5.0) -> bytes:
    buf = b""
    deadline = time.monotonic() + timeout
    while needle not in buf and time.monotonic() < deadline:
        ev = _read_event(proc, timeout=min(0.5, max(0.05, deadline - time.monotonic())))
        if ev and ev.get("e") == "out" and ev.get("id") == pane_id:
            buf += base64.b64decode(ev["d"])
    return buf


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_term_bridge_sets_session_and_socket_env_on_cold_warm_and_run_panes(tmp_path):
    """Cold, warm-claimed, and `run` panes all receive GREENLIGHT_SESSION and GREENLIGHT_TMUX_SOCKET
    even when the tmux server started without GREENLIGHT_TMUX_SOCKET (as launchd does)."""
    sock = f"gl-tb-env-{os.getpid()}"
    ws = tmp_path / "ws"
    ws.mkdir()
    gl_home = tmp_path / "gl-home"
    gl_home.mkdir()
    tmux_bin = shutil.which("tmux")
    assert tmux_bin
    # Start tmux server without GREENLIGHT_TMUX_SOCKET or GREENLIGHT_SESSION (like launchd / bare server).
    bare_env = {k: v for k, v in os.environ.items() if k not in ("GREENLIGHT_TMUX_SOCKET", "GREENLIGHT_SESSION", "TMUX")}
    bare_env.update(SHELL="/bin/sh", PS1="$ ", ENV="/dev/null")
    bridge_env = {**bare_env, "GREENLIGHT_HOME": str(gl_home), "GREENLIGHT_TMUX_SOCKET": sock, "GREENLIGHT_SESSION": "mc-outer"}
    proc: subprocess.Popen[bytes] | None = None
    try:
        subprocess.run(
            [tmux_bin, "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "seed", "/bin/sh"],
            check=True,
            env=bare_env,
            timeout=5,
        )
        g_before = _tmux_show_env(sock)
        assert "GREENLIGHT_TMUX_SOCKET" not in g_before and "GREENLIGHT_SESSION" not in g_before

        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/term_bridge.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=bridge_env,
        )
        ready = _read_event(proc)
        assert ready and ready["e"] == "ready" and ready["tmux"] is True
        _send_cmd(proc, {"op": "config", "tmux_opts": ["set -g status off"], "hooks": []})

        # 1. Cold open
        assert _open_and_wait(proc, {"id": "0:1", "session": "mc-cold1", "cwd": str(ws)}) is False
        time.sleep(0.15)
        probe = b"printf 'S=<%s> T=<%s>\\n' \"$GREENLIGHT_SESSION\" \"$GREENLIGHT_TMUX_SOCKET\"\r"
        _send_cmd(proc, {"op": "in", "id": "0:1", "d": base64.b64encode(probe).decode()})
        cold_want = f"S=<mc-cold1> T=<{sock}>".encode()
        assert cold_want in _read_until(proc, "0:1", cold_want)
        cold_env = _tmux_show_env(sock, "mc-cold1")
        assert cold_env.get("GREENLIGHT_SESSION") == "mc-cold1"
        assert cold_env.get("GREENLIGHT_TMUX_SOCKET") == sock
        assert "GREENLIGHT_SESSION" not in _tmux_show_env(sock)

        # 2. Wait for standby replenishment (legacy unnamed warm), then warm-claim it
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if any(s.startswith("gl-warm-") for s in _tmux_sessions(sock)):
                break
            time.sleep(0.05)
        assert any(s.startswith("gl-warm-") for s in _tmux_sessions(sock))
        assert _open_and_wait(proc, {"id": "0:2", "session": "mc-warm2", "cwd": str(ws), "next_session": "mc-pre3"}) is True
        time.sleep(0.15)
        _send_cmd(proc, {"op": "in", "id": "0:2", "d": base64.b64encode(probe).decode()})
        warm_want = f"S=<mc-warm2> T=<{sock}>".encode()
        assert warm_want in _read_until(proc, "0:2", warm_want)
        warm_env = _tmux_show_env(sock, "mc-warm2")
        assert warm_env.get("GREENLIGHT_SESSION") == "mc-warm2"
        assert warm_env.get("GREENLIGHT_TMUX_SOCKET") == sock

        # 2b. Pre-assigned standby (next_session="mc-pre3") claims with ZERO respawn (same login shell PID)
        deadline = time.monotonic() + 4.0
        warm_name = ""
        while time.monotonic() < deadline:
            warms = [s for s in _tmux_sessions(sock) if s.startswith("gl-warm-")]
            if warms:
                warm_name = warms[0]
                break
            time.sleep(0.05)
        assert warm_name
        pre_pid = subprocess.run(
            [tmux_bin, "-L", sock, "display-message", "-p", "-t", f"={warm_name}:", "#{pane_pid}"],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip()
        assert pre_pid.isdigit()
        assert _open_and_wait(proc, {"id": "0:2b", "session": "mc-pre3", "cwd": str(ws), "next_session": "mc-pre4"}) is True
        post_pid = subprocess.run(
            [tmux_bin, "-L", sock, "display-message", "-p", "-t", "=mc-pre3:", "#{pane_pid}"],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip()
        assert post_pid == pre_pid, "pre-assigned warm claim must preserve the pre-warmed shell PID without respawning"
        time.sleep(0.15)
        _send_cmd(proc, {"op": "in", "id": "0:2b", "d": base64.b64encode(probe).decode()})
        pre_want = f"S=<mc-pre3> T=<{sock}>".encode()
        assert pre_want in _read_until(proc, "0:2b", pre_want)
        pre_env = _tmux_show_env(sock, "mc-pre3")
        assert pre_env.get("GREENLIGHT_SESSION") == "mc-pre3"
        assert pre_env.get("GREENLIGHT_TMUX_SOCKET") == sock

        # 2c. Explicit `op: "warm"` with `next_session` (focusWs wire path) replaces prior standby and claims with zero respawn
        _send_cmd(proc, {"op": "warm", "cwd": str(ws), "next_session": "mc-warm-exp"})
        deadline = time.monotonic() + 4.0
        exp_warm = ""
        while time.monotonic() < deadline:
            for cand in [s for s in _tmux_sessions(sock) if s.startswith("gl-warm-")]:
                if _tmux_show_env(sock, cand).get("GREENLIGHT_SESSION") == "mc-warm-exp":
                    exp_warm = cand
                    break
            if exp_warm:
                break
            time.sleep(0.05)
        assert exp_warm
        exp_pre_pid = subprocess.run(
            [tmux_bin, "-L", sock, "display-message", "-p", "-t", f"={exp_warm}:", "#{pane_pid}"],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip()
        assert exp_pre_pid.isdigit()
        assert _open_and_wait(proc, {"id": "0:2c", "session": "mc-warm-exp", "cwd": str(ws)}) is True
        exp_post_pid = subprocess.run(
            [tmux_bin, "-L", sock, "display-message", "-p", "-t", "=mc-warm-exp:", "#{pane_pid}"],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip()
        assert exp_post_pid == exp_pre_pid
        time.sleep(0.15)
        _send_cmd(proc, {"op": "in", "id": "0:2c", "d": base64.b64encode(probe).decode()})
        exp_want = f"S=<mc-warm-exp> T=<{sock}>".encode()
        assert exp_want in _read_until(proc, "0:2c", exp_want)
        exp_env = _tmux_show_env(sock, "mc-warm-exp")
        assert exp_env.get("GREENLIGHT_SESSION") == "mc-warm-exp"
        assert exp_env.get("GREENLIGHT_TMUX_SOCKET") == sock

        # 3. Cold open with `run` command
        run_out = ws / "run_env.txt"
        run_cmd = f"printf 'S=<%s> T=<%s>' \"$GREENLIGHT_SESSION\" \"$GREENLIGHT_TMUX_SOCKET\" > {shlex.quote(str(run_out))}"
        assert _open_and_wait(proc, {"id": "0:3", "session": "mc-run3", "cwd": str(ws), "run": run_cmd}) is False
        deadline = time.monotonic() + 5.0
        while not (run_out.is_file() and run_out.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert run_out.read_text() == f"S=<mc-run3> T=<{sock}>"
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
        subprocess.run([tmux_bin, "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)


def test_term_bridge_no_tmux_fallback_sets_session_and_socket_env(tmp_path):
    """When tmux is unavailable, both plain shell and `run` fallback panes receive GREENLIGHT_SESSION and GREENLIGHT_TMUX_SOCKET."""
    sock = f"gl-tb-notmux-{os.getpid()}"
    ws = tmp_path / "ws"
    ws.mkdir()
    gl_home = tmp_path / "gl-home"
    gl_home.mkdir()
    not_tmux = tmp_path / "not-tmux-dir"
    not_tmux.mkdir()
    (gl_home / "config.json").write_text(json.dumps({"bins": {"tmux": str(not_tmux)}}))
    env = {k: v for k, v in os.environ.items() if k not in ("GREENLIGHT_SESSION", "TMUX")}
    env.update(GREENLIGHT_HOME=str(gl_home), GREENLIGHT_TMUX_SOCKET=sock, SHELL="/bin/sh", PS1="$ ", ENV="/dev/null")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/term_bridge.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        env=env,
    )
    try:
        ready = _read_event(proc)
        assert ready and ready["e"] == "ready" and ready["tmux"] is False

        # 1. Plain shell without tmux
        assert _open_and_wait(proc, {"id": "0:1", "session": "mc-plain1", "cwd": str(ws)}) is False
        time.sleep(0.15)
        probe = b"printf 'S=<%s> T=<%s>\\n' \"$GREENLIGHT_SESSION\" \"$GREENLIGHT_TMUX_SOCKET\"\r"
        _send_cmd(proc, {"op": "in", "id": "0:1", "d": base64.b64encode(probe).decode()})
        want = f"S=<mc-plain1> T=<{sock}>".encode()
        assert want in _read_until(proc, "0:1", want)

        # 2. `run` without tmux
        run_out = ws / "notmux_run.txt"
        run_cmd = f"printf 'S=<%s> T=<%s>' \"$GREENLIGHT_SESSION\" \"$GREENLIGHT_TMUX_SOCKET\" > {shlex.quote(str(run_out))}"
        assert _open_and_wait(proc, {"id": "0:2", "session": "mc-plain2", "cwd": str(ws), "run": run_cmd}) is False
        deadline = time.monotonic() + 5.0
        while not (run_out.is_file() and run_out.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert run_out.read_text() == f"S=<mc-plain2> T=<{sock}>"
    finally:
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")
def test_standby_claim_collision_preserves_live_session_and_cold_bridge_never_leaks_global(tmp_path):
    """Real tmux: claiming into an existing live session name never respawns or kills that session,
    and a cold tmux server started by term_bridge.py never leaks outer GREENLIGHT_SESSION into -g."""
    sock = f"gl-tb-collide-{os.getpid()}"
    ws = tmp_path / "ws"
    ws.mkdir()
    gl_home = tmp_path / "gl-home"
    gl_home.mkdir()
    tmux_bin = shutil.which("tmux")
    assert tmux_bin
    env = {k: v for k, v in os.environ.items() if k not in ("GREENLIGHT_TMUX_SOCKET", "GREENLIGHT_SESSION", "TMUX")}
    env.update(GREENLIGHT_HOME=str(gl_home), GREENLIGHT_TMUX_SOCKET=sock, GREENLIGHT_SESSION="mc-outer",
               SHELL="/bin/sh", PS1="$ ", ENV="/dev/null")
    proc: subprocess.Popen[bytes] | None = None
    try:
        # 1. Cold server started directly by term_bridge.py must never leak GREENLIGHT_SESSION into -g.
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/term_bridge.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env,
        )
        ready = _read_event(proc)
        assert ready and ready["e"] == "ready" and ready["tmux"] is True
        # Open with `run` so automatic standby replenishment never calls tmux_server.scrub() before we inspect -g.
        assert _open_and_wait(proc, {"id": "0:1", "session": "mc-cold-only", "cwd": str(ws), "run": "sleep 5"}) is False
        deadline = time.monotonic() + 5.0
        while "mc-cold-only" not in _tmux_sessions(sock) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert "mc-cold-only" in _tmux_sessions(sock)
        g_res = subprocess.run([tmux_bin, "-L", sock, "show-environment", "-g"], capture_output=True, text=True, timeout=5)
        assert g_res.returncode == 0
        g_env = dict(ln.split("=", 1) for ln in g_res.stdout.splitlines() if "=" in ln and not ln.startswith("-"))
        assert g_env.get("GREENLIGHT_TMUX_SOCKET") == sock and "GREENLIGHT_SESSION" not in g_env

        # 2. Existing live session survives colliding StandbyPool.claim() untouched (both legacy and pre-assigned).
        subprocess.run(
            [tmux_bin, "-L", sock, "new-session", "-d", "-s", "mc-live", "-e", "SENTINEL=keep", "/bin/sh", "-c", "sleep 30"],
            check=True, timeout=5,
        )
        live_pid = subprocess.run(
            [tmux_bin, "-L", sock, "display-message", "-p", "-t", "=mc-live:", "#{pane_pid}"],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip()
        assert live_pid.isdigit()
        pool = term_bridge.StandbyPool(tmux_bin, sock, term_bridge.build_env(env))
        for target_session in ("", "mc-live"):
            pool.warm(str(ws), target_session=target_session)
            assert pool.warm_proc is not None and pool.warm_name
            pool.warm_proc.wait(timeout=5)
            warm_name = pool.warm_name
            assert pool.claim(str(ws), "mc-live") is False
            assert warm_name not in _tmux_sessions(sock)
            assert "mc-live" in _tmux_sessions(sock)
            after_pid = subprocess.run(
                [tmux_bin, "-L", sock, "display-message", "-p", "-t", "=mc-live:", "#{pane_pid}"],
                capture_output=True, text=True, check=True, timeout=5,
            ).stdout.strip()
            assert after_pid == live_pid
            assert _tmux_show_env(sock, "mc-live").get("SENTINEL") == "keep"
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
        subprocess.run([tmux_bin, "-L", sock, "kill-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
