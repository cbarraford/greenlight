"""Tests for scripts/tmux_server.py: the guard (only the Mac's real socket, never in tests), the LaunchAgent it writes,
and that ensure() never touches a live server. launchctl is faked: nothing here loads a real job."""
import contextlib
import plistlib
import os
import resource
import shutil
import signal
import subprocess
import time
from unittest import mock

import pytest

import tmux_server as ts

REAL_HOLDERS = ts.holders
REAL_SCRUB = ts.scrub


@pytest.fixture(autouse=True)
def _no_real_holders(monkeypatch):
    """The faked tests name the real socket: never let a live server on this machine (or its lsof) decide them."""
    monkeypatch.setattr(ts, "holders", lambda socket: [])
    monkeypatch.setattr(ts, "scrub", lambda tmux, socket: None)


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
    assert p["EnvironmentVariables"] == {"PATH": "/x/bin:/usr/bin", "GREENLIGHT_HOME": "/custom/gl",
                                         "GREENLIGHT_TMUX_SOCKET": "greenlight"}  # allowlisted keys + socket bound unconditionally
    assert "KeepAlive" not in p  # `-D` against a live server exits 1: KeepAlive would respawn it forever
    p2 = ts.plist("/opt/homebrew/bin/tmux", "greenlight", {"PATH": "/x/bin:/usr/bin", "GREENLIGHT_TMUX_SOCKET": "other-sock"})
    assert p2["EnvironmentVariables"] == {"PATH": "/x/bin:/usr/bin", "GREENLIGHT_TMUX_SOCKET": "greenlight"}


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


def test_status_says_launchd_only_for_the_jobs_own_pid(monkeypatch):
    monkeypatch.setattr(ts, "server_pid", lambda t, s: 50)
    monkeypatch.setattr(ts, "launchd_pid", lambda: 50)
    assert ts.status("greenlight", "/bin/tmux") == {"running": True, "pid": 50, "launchd": True, "servers": 1}
    monkeypatch.setattr(ts, "launchd_pid", lambda: None)  # an app's pane started it (its parent gone or not): not launchd
    assert ts.status("greenlight", "/bin/tmux")["launchd"] is False
    monkeypatch.setattr(ts, "server_pid", lambda t, s: None)
    assert ts.status("greenlight", "/bin/tmux") == {"running": False, "servers": 0}
    monkeypatch.setattr(ts, "server_pid", lambda t, s: 50)
    monkeypatch.setattr(ts, "holders", lambda s: [50, 61])  # a second server took the path
    assert ts.status("greenlight", "/bin/tmux")["servers"] == 2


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


def test_launchd_pid_reads_the_jobs_running_pid(monkeypatch):
    out = {"v": "gui/501/dev.greenlight.tmux = {\n\tstate = running\n\tpid = 4242\n\tparent pid = 1\n}\n"}
    monkeypatch.setattr(ts, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out["v"], ""))
    assert ts.launchd_pid() == 4242  # never `parent pid`
    out["v"] = "gui/501/dev.greenlight.tmux = {\n\tstate = not running\n}\n"
    assert ts.launchd_pid() is None

    def boom(*a, **k):
        raise FileNotFoundError("launchctl")
    monkeypatch.setattr(ts, "_run", boom)
    assert ts.launchd_pid() is None



def test_server_pid_reads_display_and_fails_closed(monkeypatch, tmp_path):
    assert ts._run("true").returncode == 0
    res = {"v": subprocess.CompletedProcess([], 0, "123\n", "")}

    def run(*a, **k):
        if isinstance(res["v"], Exception):
            raise res["v"]
        return res["v"]
    monkeypatch.setattr(ts, "_run", run)
    assert ts.server_pid("/bin/tmux", "gl-x") == 123
    res["v"] = subprocess.CompletedProcess([], 1, "", "no server running")
    assert ts.server_pid("/bin/tmux", "gl-x") is None
    res["v"] = subprocess.TimeoutExpired("tmux", 5)
    assert ts.server_pid("/bin/tmux", "gl-x") is None
    assert ts.start("/bin/tmux", "gl-x", {}, agents=tmp_path) is None  # launchctl itself failing: as before, no server


def test_ensure_starts_one_and_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(ts, "wanted", lambda s: True)
    monkeypatch.setattr(ts, "LOCK", str(tmp_path / "lock"))
    monkeypatch.setattr(ts, "server_pid", lambda t, s: None)
    events = []
    monkeypatch.setattr(ts.diag, "event", lambda kind, **kw: events.append(kw))
    monkeypatch.setattr(ts, "start", lambda t, s, e: 77)
    assert ts.ensure("greenlight", "/bin/tmux") is True and events == [{"did": "start"}]
    monkeypatch.setattr(ts, "start", lambda t, s, e: None)
    assert ts.ensure("greenlight", "/bin/tmux") is False and events[-1] == {"did": "fail"}


def test_start_gives_up_when_no_server_answers_in_time(monkeypatch, tmp_path):
    monkeypatch.setattr(ts, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(ts, "server_pid", lambda t, s: None)
    assert ts.start("/bin/tmux", "gl-x", {}, agents=tmp_path, wait=0) is None


def test_plist_raises_the_open_file_limit():
    assert ts.plist("/bin/tmux", "greenlight", {})["SoftResourceLimits"] == {"NumberOfFiles": ts.NOFILE}
    assert ts.NOFILE > 256  # launchd\x27s default ran out at ~110 sessions: every new client then got \x27server exited unexpectedly\x27


def test_fds_counts_numbered_descriptors_against_the_limit_the_server_started_with(monkeypatch, tmp_path):
    lsof = ("COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
            "tmux 9 me cwd DIR 1,1 0 2 /\ntmux 9 me txt REG 1,1 0 3 /bin/tmux\n"
            "tmux 9 me 0r CHR 3,2 0 4 /dev/null\ntmux 9 me 5u unix 0x1 0t0 sock\ntmux 9 me 6u CHR 15,1 0t0 5 /dev/ptmx\n")
    out = {"lsof": lsof, "ps": "  01:40:00\n", "launchctl": "\tmaxfiles    256            unlimited\n"}
    monkeypatch.setattr(ts, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out[a[0]], ""))
    f = tmp_path / f"{ts.LABEL}.plist"
    assert ts.fds(9, agents=tmp_path) == {"n": 3, "limit": 256}  # no LaunchAgent: launchd\x27s default
    f.write_bytes(plistlib.dumps(ts.plist("/bin/tmux", "greenlight", {})))
    old = ts.time.time() - 7200
    os.utime(f, (old, old))  # written before the server started (100 min ago): it runs with the new limit
    assert ts.fds(9, agents=tmp_path) == {"n": 3, "limit": ts.NOFILE}
    os.utime(f, None)  # rewritten after: the running server still has the old one until it restarts
    assert ts.fds(9, agents=tmp_path)["limit"] == 256
    monkeypatch.setattr(ts, "_run", lambda *a, **k: (_ for _ in ()).throw(OSError("no lsof")))
    assert ts.fds(9, agents=tmp_path) is None


def test_holders_reads_lsof_for_the_socket_path_only(monkeypatch):
    uid = os.getuid()
    out = (f"p10\nf6\nn/private/tmp/tmux-{uid}/greenlight\nf7\nn/private/tmp/tmux-{uid}/greenlight\n"
           f"p11\nf3\nn->0xabc\np12\nf6\nn/tmp/tmux-{uid}/greenlight type=STREAM (LISTEN)\n"  # a client; Linux's suffix
           f"p13\nf6\nn/tmp/tmux-{uid}/greenlight-2\n")  # another socket
    monkeypatch.setattr(ts, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    assert REAL_HOLDERS("greenlight") == [10, 12]

    def boom(*a, **k):
        raise FileNotFoundError("lsof")
    monkeypatch.setattr(ts, "_run", boom)
    assert REAL_HOLDERS("greenlight") == []  # can't say: start as before, or a fresh boot couldn't launch


def test_raise_nofile_raises_the_soft_limit_and_never_lowers_it():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))
        ts.raise_nofile(128)
        assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == 128
        ts.raise_nofile(100)
        assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == 128
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.fixture
def scratch_server(monkeypatch):
    """A real tmux server on a scratch socket (never -L greenlight), killed after."""
    tmux = shutil.which("tmux")
    if not tmux or not shutil.which("lsof"):
        pytest.skip("needs tmux and lsof")
    sock = f"gl-deaf-{os.getpid()}"
    monkeypatch.setattr(ts, "holders", REAL_HOLDERS)
    subprocess.run([tmux, "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "agent"], check=True, timeout=10)
    pid = ts.server_pid(tmux, sock)
    path = subprocess.run([tmux, "-L", sock, "display", "-p", "#{socket_path}"], capture_output=True, text=True).stdout.strip()
    yield tmux, sock, pid, path
    for p in set(REAL_HOLDERS(sock)) | {pid}:  # the scratch servers only: every holder of this test's own socket
        with contextlib.suppress(ProcessLookupError):
            os.kill(p, signal.SIGKILL)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def test_ensure_refuses_to_start_a_second_server_while_one_holds_the_socket(scratch_server, monkeypatch):
    """2026-12-07: the server stopped answering on its path and a start-capable client put a second server there,
    orphaning the first with every agent in it. Here the path is gone (as when tmux recreates it), the server lives."""
    import ade_basement

    tmux, sock, pid, path = scratch_server
    assert REAL_HOLDERS(sock) == [pid] and ts.status(sock, tmux) == {"running": True, "pid": pid, "launchd": False, "servers": 1}
    os.unlink(path)
    events = []
    monkeypatch.setattr(ts.diag, "event", lambda kind, **kw: events.append((kind, kw)))
    with pytest.raises(ts.Deaf):
        ts.ensure(sock, tmux)
    assert events == [("tmux_server", {"did": "deaf", "n": 1})]
    assert ts.status(sock, tmux) == {"running": False, "servers": 1}  # doctor's tmux_servers fails on it
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setattr(ade_basement, "tmux_bin", lambda: tmux)
    with pytest.raises(RuntimeError, match="not starting a second one"):
        ade_basement.tmux("new-session", "-d", "-s", "launch")  # a launch: refused, never a second server
    assert REAL_HOLDERS(sock) == [pid] and not os.path.exists(path)
    rc = subprocess.run([ts.sys.executable, ts.__file__, "ensure"], env={**os.environ, "GREENLIGHT_TMUX_SOCKET": sock},
                        capture_output=True, text=True, timeout=30)
    assert rc.returncode == 3 and "not starting a second one" in rc.stderr  # the app's pane opens a plain shell on it


def test_ensure_starts_nothing_and_says_nothing_with_no_server_at_all(monkeypatch, tmp_path):
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("needs tmux")
    monkeypatch.setattr(ts, "holders", REAL_HOLDERS)
    sock = f"gl-none-{os.getpid()}-{int(time.time())}"
    assert ts.ensure(sock, tmux) is False  # not wanted (a test socket), and nothing holds it: the caller starts it as before


def test_a_busy_server_is_not_deaf(scratch_server, monkeypatch):
    """A stalled server still takes connections: a client waits on it and never starts another, so launches go on."""
    tmux, sock, pid, _path = scratch_server
    monkeypatch.setattr(ts, "ANSWER_SECS", 0.5)
    os.kill(pid, signal.SIGSTOP)
    try:
        assert ts.ensure(sock, tmux) is False  # no Deaf
        assert REAL_HOLDERS(sock) == [pid]
    finally:
        os.kill(pid, signal.SIGCONT)


def test_a_server_a_launch_starts_gets_the_raised_open_file_limit(tmp_path):
    """However it starts: here ade_basement's new-session from a process with a low limit (an app's is 256)."""
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("needs tmux")
    sock = f"gl-nofile-{os.getpid()}"
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    want = ts.NOFILE if hard == resource.RLIM_INFINITY else min(ts.NOFILE, hard)
    code = ("import resource, ade_basement; h = resource.getrlimit(resource.RLIMIT_NOFILE)[1]; "
            "resource.setrlimit(resource.RLIMIT_NOFILE, (64, h)); ade_basement.tmux('new-session', '-d', '-s', 'a')")
    env = {**os.environ, "GREENLIGHT_TMUX_SOCKET": sock, "GREENLIGHT_HOME": str(tmp_path),
           "PYTHONPATH": os.path.dirname(ts.__file__)}
    try:
        subprocess.run([ts.sys.executable, "-c", code], env=env, check=True, timeout=30, capture_output=True)
        out = tmp_path / "nofile"  # tmux 3.4 prints nothing from a run-shell with no attached client: write a file
        subprocess.run([tmux, "-L", sock, "run-shell", f"ulimit -n > {out}.tmp && mv {out}.tmp {out}"], check=True, timeout=10)
        end = time.monotonic() + 10  # run-shell can return before its shell has run (Linux CI): wait for the whole file
        while not out.exists() and time.monotonic() < end:
            time.sleep(0.05)
        assert out.read_text().strip() == str(want)
    finally:
        subprocess.run([tmux, "-L", sock, "kill-server"], capture_output=True, timeout=10)


LEAK = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli", "CLAUDE_CODE_CHILD_SESSION": "1", "CODEX_THREAD_ID": "t",
        "AI_AGENT": "claude-code", "GREENLIGHT_REQUEST": "nobody is watching; don't ask", "GREENLIGHT_RUN": "r1",
        "GREENLIGHT_SESSION": "mc-outer", "GIT_EDITOR": "true"}
USERS = {"CLAUDE_CONFIG_DIR": "/srv/claude", "CLAUDE_CODE_USE_BEDROCK": "1", "CODEX_HOME": "/srv/codex", "GREENLIGHT_HOME": "/srv/gl"}


def _globals(tmux, sock):
    out = subprocess.run([tmux, "-L", sock, "show-environment", "-g"], capture_output=True, text=True, timeout=10, check=True).stdout
    return dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)


def test_clean_env_drops_a_runs_variables_and_keeps_the_users():
    base = {**LEAK, **USERS, "PATH": "/usr/bin"}
    assert ts.clean_env(base) == {**USERS, "PATH": "/usr/bin"}
    assert base["CLAUDECODE"] == "1"  # a copy
    assert ts.clean_env({"GIT_EDITOR": "vim"}) == {"GIT_EDITOR": "vim"}


@pytest.mark.parametrize("how", ["ade_basement", "term_bridge"])
def test_a_server_started_inside_a_headless_agent_gives_panes_none_of_it(how, tmp_path):
    """2026-12-21: an automation's `claude -p` started the server, so every Claude opened in it hid /design as if headless."""
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("needs tmux")
    sock = f"gl-leak-{how}-{os.getpid()}"
    code = {"ade_basement": "import ade_basement; ade_basement.tmux('new-session', '-d', '-s', 'a')",
            "term_bridge": "import subprocess, sys, term_bridge; subprocess.run([sys.argv[1], '-L', sys.argv[2], '-f', '/dev/null', "
                           "'new-session', '-d', '-s', 'a'], env=term_bridge.build_env(), check=True)"}[how]
    env = {**os.environ, **USERS, **LEAK, "GREENLIGHT_TMUX_SOCKET": sock, "GREENLIGHT_HOME": str(tmp_path),
           "PYTHONPATH": os.path.dirname(ts.__file__)}
    try:
        subprocess.run([ts.sys.executable, "-c", code, tmux, sock], env=env, check=True, timeout=30, capture_output=True)
        got = _globals(tmux, sock)
        assert not set(LEAK) & set(got)
        assert got["CLAUDE_CONFIG_DIR"] == "/srv/claude" and got["CLAUDE_CODE_USE_BEDROCK"] == "1"
    finally:
        subprocess.run([tmux, "-L", sock, "kill-server"], capture_output=True, timeout=10)


def test_ensure_scrubs_a_live_server_that_already_leaks(scratch_server, monkeypatch):
    tmux, sock, pid, _path = scratch_server
    for k, v in {**LEAK, **USERS}.items():
        subprocess.run([tmux, "-L", sock, "set-environment", "-g", k, v], check=True, timeout=10)
    leaked = len(ts.run_vars(_globals(tmux, sock)))  # LEAK, and what this test run itself runs under
    events = []
    monkeypatch.setattr(ts, "scrub", REAL_SCRUB)
    monkeypatch.setattr(ts.diag, "event", lambda kind, **kw: events.append((kind, kw)))
    assert ts.ensure(sock, tmux) is False
    got = _globals(tmux, sock)
    assert not set(LEAK) & set(got) and USERS.items() <= got.items()
    assert ts.server_pid(tmux, sock) == pid  # the same server, its sessions untouched
    assert events == [("tmux_server", {"did": "scrub", "n": leaked})]
    ts.ensure(sock, tmux)
    assert len(events) == 1  # nothing left: no write, no event


def test_scrub_never_fails_a_launch(monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("tmux", 5)

    monkeypatch.setattr(ts, "_run", boom)
    REAL_SCRUB("/bin/tmux", "gl-none")


def _fake_launchctl(monkeypatch, *, print_res, bootout_res=None):
    """Intercept only `launchctl` through `_run`, letting real `tmux` commands execute untouched."""
    real_run = ts._run
    calls = []

    def run(*a, **k):
        if a and a[0] == "launchctl":
            calls.append(a)
            res = print_res if a[1] == "print" else bootout_res
            if isinstance(res, Exception):
                raise res
            return res if res is not None else subprocess.CompletedProcess(a, 0, "", "")
        return real_run(*a, **k)

    monkeypatch.setattr(ts, "_run", run)
    return calls


def test_uninstall_real_tmux_idle_and_busy_and_pid_mismatch(monkeypatch, tmp_path):
    """Exercise real `tmux -D` (idle and busy) with only `launchctl` faked, plus server-PID mismatch."""
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("needs tmux")
    sock = f"gl-uninst-{os.getpid()}"
    srv = subprocess.Popen([tmux, "-L", sock, "-f", "/dev/null", "-D"])
    try:
        end = time.monotonic() + 5
        while ts.server_pid(tmux, sock) != srv.pid and time.monotonic() < end:
            time.sleep(0.05)
        assert ts.server_pid(tmux, sock) == srv.pid

        # 1) Mismatched server PID (another server owns the socket): fail closed, never bootout.
        f = tmp_path / f"{ts.LABEL}.plist"
        f.write_text("x")
        calls = _fake_launchctl(monkeypatch, print_res=subprocess.CompletedProcess([], 0, f"state = running\n\tpid = {srv.pid + 1}\n", ""))
        said = ts.uninstall(tmp_path, socket=sock)
        assert not f.exists() and not any("bootout" in c for c in calls) and "still run" in said

        # 2) Busy real tmux server (one live session): remove plist, skip bootout, report manual command.
        subprocess.run([tmux, "-L", sock, "new-session", "-d", "-s", "agent"], check=True, timeout=10)
        f.write_text("x")
        calls = _fake_launchctl(monkeypatch, print_res=subprocess.CompletedProcess([], 0, f"state = running\n\tpid = {srv.pid}\n", ""))
        said = ts.uninstall(tmp_path, socket=sock)
        assert not f.exists() and not any("bootout" in c for c in calls) and "still run" in said and "launchctl bootout" in said

        # 3) Idle real tmux -D server (session killed, server stays alive): bootout runs and reports removed.
        subprocess.run([tmux, "-L", sock, "kill-session", "-t", "agent"], check=True, timeout=10)
        f.write_text("x")
        calls = _fake_launchctl(monkeypatch, print_res=subprocess.CompletedProcess([], 0, f"state = running\n\tpid = {srv.pid}\n", ""))
        said = ts.uninstall(tmp_path, socket=sock)
        assert not f.exists() and any("bootout" in c for c in calls) and said == f"{ts.LABEL} launch agent removed"
    finally:
        srv.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            srv.wait(timeout=5)
        if srv.poll() is None:
            srv.kill()


@pytest.mark.parametrize("had", [True, False])
@pytest.mark.parametrize("print_res", [
    subprocess.TimeoutExpired("launchctl", 10),
    OSError("transient"),
    subprocess.CompletedProcess([], 5, "", "input/output error"),
    subprocess.CompletedProcess([], 0, "state = running\n", ""),
    subprocess.CompletedProcess([], 0, "unexpected format\n", ""),
    subprocess.CompletedProcess([], 0),
])
def test_uninstall_fails_closed_when_launchctl_print_is_ambiguous(monkeypatch, tmp_path, had, print_res):
    f = tmp_path / f"{ts.LABEL}.plist"
    if had:
        f.write_text("x")
    calls = _fake_launchctl(monkeypatch, print_res=print_res)
    said = ts.uninstall(tmp_path, socket="gl-unused")
    assert not f.exists() and not any("bootout" in c for c in calls) and "may still run" in said and "launchctl bootout" in said
    assert ("launch agent removed" in said) is had


@pytest.mark.parametrize("tmux_err", [
    subprocess.CompletedProcess([], 1, "", "error"),
    subprocess.CompletedProcess([], 0),
    subprocess.TimeoutExpired("tmux", 5),
    OSError("no tmux"),
])
def test_uninstall_fails_closed_when_tmux_list_sessions_fails(monkeypatch, tmp_path, tmux_err):
    f = tmp_path / f"{ts.LABEL}.plist"
    f.write_text("x")
    calls = []

    def run(*a, **k):
        calls.append(a)
        if a[0] == "launchctl" and a[1] == "print":
            return subprocess.CompletedProcess(a, 0, "state = running\n\tpid = 42\n", "")
        if "display" in a:
            return subprocess.CompletedProcess(a, 0, "42\n", "")
        if isinstance(tmux_err, Exception):
            raise tmux_err
        return tmux_err

    monkeypatch.setattr(ts, "_run", run)
    said = ts.uninstall(tmp_path, socket="gl-unused")
    assert not f.exists() and not any("bootout" in c for c in calls) and "may still run" in said


@pytest.mark.parametrize(("had", "print_res", "bootout_res", "verbs", "want"), [
    (False, subprocess.CompletedProcess([], 113, "", "not found"), None, ["print"], ""),
    (True, subprocess.CompletedProcess([], 113, "", "not found"), None, ["print"], f"{ts.LABEL} launch agent removed"),
    (False, subprocess.CompletedProcess([], 0, "state = not running\n", ""), None, ["print", "bootout"], f"{ts.LABEL} launch agent removed"),
    (False, subprocess.CompletedProcess([], 0, "state = not running\n", ""), subprocess.CompletedProcess([], 3, "", ""), ["print", "bootout"], f"{ts.LABEL} launch agent removed"),
    (False, subprocess.CompletedProcess([], 0, "state = not running\n", ""), subprocess.CompletedProcess([], 113, "", ""), ["print", "bootout"], f"{ts.LABEL} launch agent removed"),
    (False, subprocess.CompletedProcess([], 0, "state = not running\n", ""), subprocess.CompletedProcess([], 5, "", "EIO"), ["print", "bootout"], "could not be unloaded"),
    (False, subprocess.CompletedProcess([], 0, "state = not running\n", ""), subprocess.TimeoutExpired("launchctl", 10), ["print", "bootout"], "could not be unloaded"),
    (False, subprocess.CompletedProcess([], 0, "state = not running\n", ""), OSError("fail"), ["print", "bootout"], "could not be unloaded"),
])
def test_uninstall_outcomes(monkeypatch, tmp_path, had, print_res, bootout_res, verbs, want):
    f = tmp_path / f"{ts.LABEL}.plist"
    if had:
        f.write_text("x")
    calls = _fake_launchctl(monkeypatch, print_res=print_res, bootout_res=bootout_res)
    said = ts.uninstall(tmp_path, socket="gl-unused")
    assert not f.exists() and [c[1] for c in calls] == verbs
    if want == "":
        assert said == ""
    else:
        assert want in said
    if want == "could not be unloaded":
        assert "launchctl bootout" in said
