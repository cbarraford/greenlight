"""Tests for scripts/tmux_server.py: the guard (only the Mac's real socket, never in tests), the LaunchAgent it writes,
and that ensure() never touches a live server. launchctl is faked: nothing here loads a real job."""
import plistlib
import os
import subprocess
from unittest import mock

import tmux_server as ts


def test_wanted_only_the_real_socket_on_the_mac_outside_tests(monkeypatch):
    monkeypatch.delenv("GREENLIGHT_NO_MICROTICK", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(ts.sys, "platform", "darwin")
    assert ts.wanted("greenlight")
    assert not ts.wanted("gl-test-123")  # a test's own socket never gets a LaunchAgent
    monkeypatch.setattr(ts.sys, "platform", "linux")
    assert not ts.wanted("greenlight")
    monkeypatch.setattr(ts.sys, "platform", "darwin")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    assert not ts.wanted("greenlight")


def test_plist_runs_tmux_in_the_foreground_with_the_callers_path_and_no_keepalive():
    p = ts.plist("/opt/homebrew/bin/tmux", "greenlight", {"PATH": "/x/bin:/usr/bin", "HOME": "/h", "SECRET_TOKEN": "s",
                                                           "GREENLIGHT_HOME": "/custom/gl"})
    assert p["ProgramArguments"] == ["/opt/homebrew/bin/tmux", "-L", "greenlight", "-f", "/dev/null", "-D"]
    assert p["EnvironmentVariables"] == {"PATH": "/x/bin:/usr/bin", "GREENLIGHT_HOME": "/custom/gl"}  # only allowlisted keys
    assert "KeepAlive" not in p  # `-D` against a live server exits 1: KeepAlive would respawn it forever


def test_ensure_never_touches_a_live_server(monkeypatch):
    monkeypatch.setattr(ts, "wanted", lambda s: True)
    monkeypatch.setattr(ts, "server_pid", lambda t, s: 4242)
    with mock.patch.object(ts, "start") as start:
        assert ts.ensure("greenlight", "/bin/tmux") is False
    start.assert_not_called()


def test_start_writes_the_agent_bootstraps_and_kickstarts_without_kill(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(ts, "_run", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    pids = iter([None, 777])
    monkeypatch.setattr(ts, "server_pid", lambda t, s: next(pids))
    monkeypatch.setattr(ts.time, "sleep", lambda s: None)
    assert ts.start("/bin/tmux", "greenlight", {"PATH": "/usr/bin"}, agents=tmp_path) == 777
    f = tmp_path / f"{ts.LABEL}.plist"
    assert plistlib.loads(f.read_bytes())["ProgramArguments"][-1] == "-D"
    verbs = [c[1] for c in calls if c[0] == "launchctl"]
    assert verbs == ["print", "bootout", "bootstrap", "kickstart"]
    assert all("-k" not in c for c in calls)  # kickstart -k would kill a running server
    calls.clear()
    pids = iter([777])
    ts.start("/bin/tmux", "greenlight", {"PATH": "/usr/bin"}, agents=tmp_path)
    assert [c[1] for c in calls if c[0] == "launchctl"] == ["print", "bootstrap", "kickstart"]  # unchanged plist: no bootout


def test_start_gives_up_when_launchctl_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(ts, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 1 if "kickstart" in a else 0, "", ""))
    assert ts.start("/bin/tmux", "greenlight", {}, agents=tmp_path) is None


def test_status_reports_whether_the_server_is_its_own_responsible_process(monkeypatch):
    monkeypatch.setattr(ts, "server_pid", lambda t, s: 50)
    monkeypatch.setattr(ts, "responsible", lambda pid: 50)
    assert ts.status("greenlight", "/bin/tmux") == {"running": True, "pid": 50, "launchd": True}
    monkeypatch.setattr(ts, "responsible", lambda pid: 9)  # an app is responsible: a Force Quit of it ends the server
    assert ts.status("greenlight", "/bin/tmux")["launchd"] is False
    monkeypatch.setattr(ts, "server_pid", lambda t, s: None)
    assert ts.status("greenlight", "/bin/tmux") == {"running": False}


def test_ensure_rechecks_under_the_lock_so_a_racing_caller_never_restarts_the_server(monkeypatch, tmp_path):
    monkeypatch.setattr(ts, "wanted", lambda s: True)
    monkeypatch.setattr(ts, "LOCK", str(tmp_path / "lock"))
    pids = iter([None, 4242])  # none before the lock; the other caller's server by the time it's held
    monkeypatch.setattr(ts, "server_pid", lambda t, s: next(pids))
    with mock.patch.object(ts, "start") as start:
        assert ts.ensure("greenlight", "/bin/tmux") is False
    start.assert_not_called()


def test_start_never_boots_out_a_running_job_whose_server_is_only_slow(monkeypatch, tmp_path):
    calls = []
    out = lambda a: "state = running\n\tpid = 4242\n" if a[1] == "print" else ""  # noqa: E731
    monkeypatch.setattr(ts, "_run", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, out(a), ""))
    assert ts.start("/bin/tmux", "greenlight", {"PATH": "/other"}, agents=tmp_path) is None
    assert [c[1] for c in calls] == ["print"]  # no bootout, no rewrite, no kickstart
    assert not (tmp_path / f"{ts.LABEL}.plist").exists()


def test_the_lock_is_one_path_whatever_tmpdir_says():
    lock = f"/tmp/greenlight-tmux-server-{os.getuid()}.lock"
    assert lock == ts.LOCK
