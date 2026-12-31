"""Two hosts over a real ssh connection: peers.py's boards and Full send handoffs both ways, a host that is off, refuses the
connection or drops it midway, a shared connection (ControlMaster) that dies and comes back, and answers and reopens sent to
the host that asked (#780).

Each host is a throwaway sshd on 127.0.0.1 (ssh_loopback.py) running this checkout's scripts in a home of its own. The app's
side of the same (its SshMux, SSHExecutor and Core) is `--sshtest`, app/Tests/SshTests.swift.
"""
import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

import ssh_loopback
from _gl import ssh_util

URL = "https://github.com/o/g/pull/7"
SCRIPTS = 'GREENLIGHT_HOME="$HOME"/.greenlight python3 "$HOME"/.claude/skills/greenlight/scripts'  # as the app's pyCmd(on:) writes it


@pytest.fixture()
def net(git_repo):
    if not ssh_loopback.sshd_bin():
        if os.environ.get("CI"):
            pytest.fail("no sshd on this runner: install openssh-server, or nothing checks greenlight over ssh")
        pytest.skip("needs sshd (openssh-server)")
    with ssh_loopback.Net("alpha", "beta") as n:
        for m, peer in ((n["alpha"], "beta"), (n["beta"], "alpha")):
            m.config(peers=[peer])
            (m.state / "repos.json").write_text(json.dumps([str(git_repo(str(m.home / "g")))]))
        yield n


def workspace(host, name, step="ci_green", url=URL):
    """A real worktree `name` on the host, in its last scan on PR 7 at `step`. Returns the row."""
    path = host.home / "w" / name
    if not path.exists():
        subprocess.run(["git", "-C", str(host.home / "g"), "worktree", "add", "-q", "-b", name, str(path)], check=True)
        (host.state / "goals.json").write_text(json.dumps({str(path): "Ship it"}))
    row = {"id": str(path), "name": name, "card": name, "path": str(path), "forge": "github", "project": "o/g", "repo": "g",
           "branch": name, "goal": "Ship it", "comment": "Ship it", "agent": {"state": "none", "type": None, "last": ""},
           "mr": {"iid": 7, "ref": "#7", "forge": "github", "state": "opened", "web_url": url, "source_branch": name, "target_branch": "main"},
           "next": {"step": step, "owner": "agent", "action": "Fix CI", "cmd": None}}
    (host.state / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": [row]}))
    return row


def boards(host, *flags):
    p = host.script("peers.py", "boards", "--json", *flags)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def hold(host, row):
    """Why `host` leaves this PR to another one, asked afresh as the push gate does; "" when it's the host's own."""
    return host.py("import fullsend, json, sys; print(fullsend.peer_hold(json.loads(sys.argv[1]), refresh=True))", json.dumps(row))


def ssh(net, host, cmd, **kw):
    return subprocess.run([str(net.ssh), "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, cmd], capture_output=True, text=True, timeout=60, **kw)


def test_two_hosts_read_each_others_boards(net):
    alpha, beta = net["alpha"], net["beta"]
    workspace(alpha, "near-fix")
    workspace(beta, "far-fix")
    assert [r["name"] for r in boards(alpha)["beta"]["rows"]] == ["far-fix"]
    got = boards(beta)["alpha"]
    assert [r["name"] for r in got["rows"]] == ["near-fix"] and got["host"] == "alpha-box" and got["peers"] == ["beta"]
    assert got["peer_hosts"] == ["beta-box"]  # alpha learned beta's own name from its board: an ssh alias isn't a hostname

    workspace(beta, "far-fix", step="threads")
    assert "ci_green" in boards(alpha)["beta"]["rows"][0]["step"]  # under PEERS_TTL: the cached listing, no ssh
    assert "threads" in boards(alpha, "--refresh")["beta"]["rows"][0]["step"]
    assert alpha.script("peers.py", "locate", "far-fix").stdout.strip() == "beta"

    there = alpha.script("peers.py", "run", "beta", "--", "dash.py", "board", "--all", "--json")
    assert there.returncode == 0 and json.loads(there.stdout)["host"] == "beta-box"
    odd = alpha.script("peers.py", "run", "beta", "--", "ws_state.py", "show", "it's; exit 9")  # one argument there too, not a shell line
    assert odd.returncode == 0 and "it%27s%3B%20exit%209.json" in odd.stdout and str(beta.state) in odd.stdout
    assert alpha.script("peers.py", "run", "beta", "--", "ws_state.py", "show").returncode == 1  # the script's own exit code comes back


def test_two_hosts_agree_who_drives_a_full_send_pr(net):
    alpha, beta = net["alpha"], net["beta"]
    a, b = workspace(alpha, "near-fix"), workspace(beta, "far-fix")
    join = ("import fullsend, json, sys; r = json.loads(sys.argv[1]);"
            "fullsend.set_member(r['path'], r['name'], r['card'], True, wid=r['id'], branch=r['branch']);"
            "d = fullsend.load(); d['members'][fullsend.norm(r['path'])]['since'] = int(sys.argv[2]); fullsend._write(fullsend._state() / 'fullsend.json', d)")
    assert hold(alpha, a) == "" and hold(beta, b) == ""  # in Full send on neither: nobody yields (and each learns the other's hostname)
    alpha.py(join, json.dumps(a), "1000")
    assert hold(alpha, a) == ""
    assert hold(beta, b) == "alpha already drives this PR"  # a plain copy yields to the host that has it (#799)
    beta.py(join, json.dumps(b), "2000")
    assert hold(alpha, a) == ""  # both have it now: the earlier handoff keeps it, and both hosts say so
    assert hold(beta, b) == "alpha already drives this PR"

    alpha.stop()
    assert hold(beta, b) == "Can't reach alpha to check that it isn't driving this PR"  # never "it's mine" because alpha is off
    alpha.start()
    assert hold(beta, b) == "alpha already drives this PR"
    alpha.py("import fullsend, sys; fullsend.set_member(sys.argv[1], '', '', False)", a["path"])
    assert hold(beta, b) == "" and hold(alpha, a) == "beta already drives this PR"


def test_an_offline_host_is_named_and_comes_back(net):
    alpha, beta = net["alpha"], net["beta"]
    workspace(beta, "far-fix")
    assert boards(alpha)["beta"]["rows"]
    beta.stop()
    assert boards(alpha, "--refresh")["beta"]["err"] == "unreachable"
    lines = alpha.py("import peers; print('\\n'.join(peers.board_lines()))")
    assert lines == "(beta unreachable: its workspaces aren't listed)"
    p = alpha.script("peers.py", "run", "beta", "--", "dash.py", "board")
    assert p.returncode == 255 and "Connection refused" in p.stderr and "ssh to beta failed: it's unreachable" in p.stderr
    beta.start()
    assert [r["name"] for r in boards(alpha, "--refresh")["beta"]["rows"]] == ["far-fix"]


@pytest.mark.parametrize("why", ["key", "host key"])
def test_a_host_that_refuses_the_connection_never_prompts(net, why):
    alpha, beta = net["alpha"], net["beta"]
    workspace(beta, "far-fix")
    known = net.known.read_text()
    if why == "key":
        beta.refuse()
    else:  # beta answers with a key that isn't the one known for it: a rebuilt host, or not beta at all
        port = (beta.root / "port").read_text()
        net.known.write_text(f"[127.0.0.1]:{port} {(alpha.root / 'host_key.known').read_text().split(' ', 1)[1]}")
    logins = beta.logins()
    p = alpha.script("peers.py", "run", "beta", "--", "dash.py", "board", "--all", "--json", timeout=20)
    assert p.returncode == 255 and not p.stdout and "or needs a key ssh can use without asking" in p.stderr
    assert ("Permission denied" if why == "key" else "Host key verification failed") in p.stderr
    assert boards(alpha, "--refresh")["beta"]["err"] == "unreachable" and beta.logins() == logins
    beta.allow()
    net.known.write_text(known)
    assert boards(alpha, "--refresh")["beta"]["rows"]


def test_a_connection_lost_midway_is_a_failure_not_a_short_board(net):
    alpha, beta = net["alpha"], net["beta"]
    workspace(beta, "far-fix")
    beta.lose_reply()
    assert boards(alpha, "--refresh")["beta"]["err"] == "unreachable"
    beta.cut_reply()
    p = alpha.script("peers.py", "run", "beta", "--", "dash.py", "board", "--all", "--json")
    assert p.returncode == 255 and json.loads(p.stdout)["rows"]  # a whole board got here, and ssh still failed:
    beta.cut_reply()
    assert boards(alpha, "--refresh")["beta"]["err"] == "unreachable"  # so it isn't taken for beta's answer
    assert boards(alpha, "--refresh")["beta"]["rows"]


def test_a_dropped_shared_connection_is_replaced(net, monkeypatch):
    """The scripts' ControlMaster (tryout.py, ios_bridge.py): commands share one login; a drop fails the one running, never the next."""
    beta = net["beta"]
    monkeypatch.setenv("PATH", f"{net.ssh.parent}{os.pathsep}{os.environ['PATH']}")
    sock = ssh_util.control_path(net.root / "mux", "t", "beta")

    def run(cmd, timeout=30):
        return ssh_util.ssh_run("beta", cmd, control_sock=sock, timeout=timeout)
    assert run("echo one").stdout == b"one\n" and run("cat", ).returncode == 0
    assert beta.logins() == 1  # the second command rode the first one's connection
    out = []
    t = threading.Thread(target=lambda: out.append(run("touch ~/up; sleep 5; echo late")))
    t.start()
    ssh_loopback._wait("the command to start on beta", (beta.home / "up").exists)
    beta.drop()
    t.join(4)
    assert not t.is_alive() and out[0].returncode == 255 and out[0].stdout == b""  # told at once, not when the 5 s are up
    assert run("echo two").stdout == b"two\n" and beta.logins() == 2
    assert run("echo three").stdout == b"three\n" and beta.logins() == 2  # the replacement is shared too
    beta.stop()
    p = run("echo four")
    assert p.returncode == 255 and b"Connection refused" in p.stderr
    beta.start()
    logins = beta.logins()
    assert run("echo five").stdout == b"five\n" and beta.logins() == logins + 1


def record(host, rid):
    """The question's record in the host's decisions.jsonl."""
    return next(r for r in map(json.loads, (host.state / "decisions.jsonl").read_text().splitlines()) if r["id"] == rid)


ASK = "import decisions, sys; print(decisions.asked(sys.argv[1], 'ping', sys.argv[2], ['far-fix'], 'agent-waiting'))"


def test_an_answer_lands_once_on_the_host_that_asked(net):
    """decisions.py answer, sent as the app sends it: nothing recorded while the host is off, and a reply lost after it was recorded
    leaves one answer when it's sent again."""
    beta = net["beta"]
    said = "far-fix: keep the old assertions?"
    rid = beta.py(ASK, said, "far-fix")

    def send(text):
        return ssh(net, "beta", f"{SCRIPTS}/decisions.py answer", input=f'(Replying to your question: "{said}")\n{text}')

    beta.stop()
    assert send("Keep them").returncode == 255 and record(beta, rid)["answer"] is None
    beta.start()
    beta.lose_reply()
    lost = send("Keep them")
    assert lost.returncode == 255 and not lost.stdout and record(beta, rid)["answer"] == "Keep them"
    again = send("Keep them")
    assert again.returncode == 0 and json.loads(again.stdout) == {"did": "chief", "id": rid}
    assert json.loads(send("Drop them").stdout) == {"did": "stale", "why": "it was already answered"} and record(beta, rid)["answer"] == "Keep them"


def test_a_reopen_round_trip(net):
    """decisions.py reopen, sent as the app's Inbox sends it: offline it changes nothing, sent again after a lost reply it says it's
    open already, and the host refuses one that was answered."""
    beta = net["beta"]
    rid = beta.py(ASK, "far-fix: still needed?", "far-fix")
    beta.py("import decisions; decisions.resolve('far-fix', 'merged')")

    def reopen():
        return ssh(net, "beta", f"{SCRIPTS}/decisions.py reopen", input=json.dumps({"record": rid, "key": "far-fix", "text": "far-fix: still needed?"}))
    assert record(beta, rid)["closed"] == "resolved: merged"
    beta.stop()
    assert reopen().returncode == 255 and record(beta, rid)["closed"] == "resolved: merged"
    beta.start()
    beta.lose_reply()
    assert reopen().returncode == 255 and record(beta, rid)["closed"] is None and record(beta, rid)["user_reopened"] is True
    assert json.loads(reopen().stdout) == {"ok": True, "id": rid, "key": "far-fix", "already_open": True}
    ssh(net, "beta", f"{SCRIPTS}/decisions.py answer", input='(Replying to your question: "far-fix: still needed?")\nNo')
    assert record(beta, rid)["answer"] == "No"
    assert json.loads(reopen().stdout) == {"ok": False, "why": "not found or already answered"}


def test_the_harness_reaches_nothing_but_its_own_machines(net):
    """The fence itself: another host's name, loopback's own sshd included, is refused, and a command sees only the throwaway home."""
    for other in ("localhost", "127.0.0.1", "github.com", "gamma"):
        assert ssh(net, other, "echo reached").returncode == 255
    p = ssh(net, "beta", 'pwd; env; hostname; python3 -c "import socket; print(socket.gethostname())"')
    assert p.stdout.startswith(f"{net['beta'].home}\n")  # and starts there: not in the account's home, as sshd does
    seen = dict(ln.split("=", 1) for ln in p.stdout.splitlines() if "=" in ln)
    assert seen["HOME"] == str(net["beta"].home) and seen["GREENLIGHT_HOME"] == str(net["beta"].state) and p.stdout.endswith("beta-box\n")
    assert set(seen) <= {"HOME", "PATH", "SHELL", "LANG", "PWD", "_", "SHLVL", "OLDPWD"} | {k for k in seen if k.startswith("GREENLIGHT_")}
    tty = subprocess.run([str(net.ssh), "-tt", "beta", "echo term=$TERM"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                         env={**os.environ, "TERM": "xterm-256color"})
    assert "term=xterm-256color" in tty.stdout  # on a pty the client's own comes along, or tmux won't open there


def test_nothing_is_left_running(net):
    """A command goes on when its connection drops, as on a real host, and ends with the machines."""
    beta = net["beta"]
    p = subprocess.Popen([str(net.ssh), "beta", "echo $$ > ~/pid; exec sleep 60"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ssh_loopback._wait("the command to start on beta", lambda: (beta.home / "pid").exists() and (beta.home / "pid").read_text().strip())
    pid = int((beta.home / "pid").read_text())
    beta.drop()
    assert p.wait(5) == 255
    os.kill(pid, 0)
    net.close()

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    ssh_loopback._wait("the command to end", gone, 5)
    assert not net.root.exists()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
def test_a_killed_tryout_leaves_the_test_macs_queue(net, tmp_path, sig):
    """2026-12-28: a stopped verifier's iPhone run kept its place in the test Mac's queue, its ssh orphaned on this side."""
    alpha, ws, near = net["alpha"], tmp_path / "ws", net.root / "near"  # near: a ControlPath under tmp_path is too long
    shutil.copytree(ssh_loopback.ROOT / "scripts", ws / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    near.mkdir()
    queue = alpha.home / "gl-tryout/locks/ios"
    queue.mkdir(parents=True)
    ahead = queue / "wait-1.json"  # this live process is first in line, so the run only ever queues
    ahead.write_text(json.dumps({"number": 1, "pid": os.getpid(), "label": "ahead"}))
    code = ("import sys; from pathlib import Path; import tryout; "
            "tryout._run_remote_tryout('alpha', Path(sys.argv[1]), Path(sys.argv[2]), ['test-ios'], 'swift', '~/gl-tryout', {}, False, False)")
    env = {**os.environ, "HOME": str(near), "GREENLIGHT_HOME": str(near / ".greenlight"), "PATH": f"{net.ssh.parent}:{os.environ['PATH']}",
           "PYTHONPATH": str(ssh_loopback.ROOT / "scripts")}
    with subprocess.Popen([sys.executable, "-c", code, str(ws), str(tmp_path / "out")], env=env, stdin=subprocess.DEVNULL) as client:
        try:
            ssh_loopback._wait("the run to queue", lambda: client.poll() is not None or len(list(queue.glob("wait-*.json"))) == 2, 60)
            mine = next(f for f in queue.glob("wait-*.json") if f != ahead)
            pid = json.loads(mine.read_text())["pid"]
            time.sleep(1)
            assert mine.exists(), "a run whose client is alive keeps its place"
        finally:
            client.send_signal(sig)
    ssh_loopback._wait("the run to leave the queue", lambda: not mine.exists())
    ssh_loopback._wait("the run to exit", lambda: subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode != 0)
    ssh_loopback._wait("its tree to go", lambda: not list((alpha.home / "gl-tryout/mirrors").iterdir()))
    assert ahead.exists(), "only its own place goes"


def test_full_send_does_not_deadlock_after_peer_outage_when_alias_differs_from_hostname(net):
    """Unreachable peer refresh must preserve the peer's learned hostname so Full send doesn't mutually deadlock."""
    alpha, beta = net["alpha"], net["beta"]
    a, b = workspace(alpha, "near-fix"), workspace(beta, "far-fix")
    join = ("import fullsend, json, sys; r = json.loads(sys.argv[1]);"
            "fullsend.set_member(r['path'], r['name'], r['card'], True, wid=r['id'], branch=r['branch']);"
            "d = fullsend.load(); d['members'][fullsend.norm(r['path'])]['since'] = int(sys.argv[2]);"
            "fullsend._write(fullsend._state() / 'fullsend.json', d)")
    alpha.py(join, json.dumps(a), "1000")
    beta.py(join, json.dumps(b), "2000")
    # Initial exchange learns alpha-box / beta-box; alpha drives, beta yields.
    assert hold(beta, b) == "alpha already drives this PR"
    assert hold(alpha, a) == ""

    # Alpha drops offline; beta refreshes and records unreachable while preserving alpha's learned hostname.
    alpha.stop()
    cached = boards(beta, "--refresh")["alpha"]
    assert cached["err"] == "unreachable" and cached.get("host") == "alpha-box"
    assert json.loads(beta.script("dash.py", "board", "--all", "--json").stdout)["peer_hosts"] == ["alpha-box"]

    # Alpha returns; even before beta refreshes again, alpha sees itself in beta's peer_hosts and keeps driving.
    alpha.start()
    assert hold(alpha, a) == ""
    assert hold(beta, b) == "alpha already drives this PR"


def test_concurrent_boards_send_one_timer_ping(net):
    """Concurrent peers.py boards --refresh processes emit exactly one @timer:<peer> automation-failed ping."""
    alpha, beta = net["alpha"], net["beta"]
    (beta.state / "automations.json").write_text(json.dumps({"orch": {"schedule": "* * * * *", "enabled": True}}))
    (beta.state / "auto").mkdir(parents=True, exist_ok=True)
    beat = beta.state / "auto" / "last_tick"
    beat.touch()
    old = time.time() - 10800
    os.utime(beat, (old, old))
    # Ensure beta reports real tick_age (not capped by short runner uptime or recent Mac wake).
    site_py = beta.root / "site" / "sitecustomize.py"
    orig_site = site_py.read_text()
    beta_scripts = str(beta.home / ".claude/skills/greenlight/scripts")
    cmd = f"python3 {alpha.home}/.claude/skills/greenlight/scripts/peers.py boards --refresh --json"
    procs: list[subprocess.Popen[str]] = []
    try:
        site_py.write_text(
            orig_site
            + f"\nimport sys\nsys.path.insert(0, {beta_scripts!r})\nimport diag\ndiag._awake_secs = lambda: 1e9\n"
        )
        procs.extend(
            subprocess.Popen(
                [str(alpha.root / "shell")], env={"SSH_ORIGINAL_COMMAND": cmd},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=alpha.home,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
            for _ in range(3)
        )
        for p in procs:
            out, err = p.communicate(timeout=30)
            assert p.returncode == 0, err
            assert json.loads(out)["beta"]["tick_age"] >= 7200
    finally:
        for p in procs:
            if p.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(p.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.SubprocessError):
                    p.communicate(timeout=5)
        site_py.write_text(orig_site)
    outbox = alpha.state / "outbox.jsonl"
    events = [json.loads(ln) for ln in outbox.read_text().splitlines() if ln.strip()] if outbox.exists() else []
    timer_pings = [e for e in events if e.get("key") == "@timer:beta" and e.get("kind") == "automation-failed"]
    assert len(timer_pings) == 1, timer_pings


def test_remote_dash_crash_is_reported_as_error_not_old_greenlight(net):
    """Remote dash.py crashes (rc 1) or missing python3 (rc 127) report err='error', not 'runs an older greenlight'."""
    alpha, beta = net["alpha"], net["beta"]
    a = workspace(alpha, "near-fix")
    alpha.py(
        "import fullsend, json, sys; r = json.loads(sys.argv[1]);"
        "fullsend.set_member(r['path'], r['name'], r['card'], True, wid=r['id'], branch=r['branch'])",
        json.dumps(a),
    )
    py_bin = beta.home / ".local/bin/python3"
    orig_py = py_bin.read_text()
    try:
        py_bin.write_text("#!/bin/sh\necho 'Traceback (most recent call last):' >&2\necho 'OSError: disk full' >&2\nexit 1\n")
        py_bin.chmod(0o755)
        assert boards(alpha, "--refresh")["beta"]["err"] == "error"
        lines = alpha.py("import peers; print('\\n'.join(peers.board_lines()))")
        assert lines == "(beta returned an error: its workspaces aren't listed)"
        reason = hold(alpha, a)
        assert "beta returned an error" in reason and "older greenlight" not in reason

        py_bin.write_text("#!/bin/sh\necho 'python3: command not found' >&2\nexit 127\n")
        py_bin.chmod(0o755)
        assert boards(alpha, "--refresh")["beta"]["err"] == "error"
    finally:
        py_bin.write_text(orig_py)
        py_bin.chmod(0o755)


def test_frozen_peer_exits_via_keepalive_for_run_and_poke_cleanup(net):
    """Mid-command network freeze disconnects peers.run and poke_cleanup via ServerAlive keepalives instead of hanging/leaking."""
    alpha, beta = net["alpha"], net["beta"]
    py_bin = beta.home / ".local/bin/python3"
    orig_py = py_bin.read_text()
    run_mark = beta.home / "run_started"
    poke_mark = beta.home / "poke_started"
    run_proc: subprocess.Popen[str] | None = None
    poke_pid: int | None = None
    poke_exited = False
    try:
        py_bin.write_text(
            "#!/bin/sh\n"
            f'case "$*" in *cleanup.py*) touch {shlex.quote(str(poke_mark))} ;; *) touch {shlex.quote(str(run_mark))} ;; esac\n'
            "sleep 120\n"
        )
        py_bin.chmod(0o755)
        run_cmd = f"python3 {alpha.home}/.claude/skills/greenlight/scripts/peers.py run beta -- dash.py board"
        run_proc = subprocess.Popen(
            [str(alpha.root / "shell")], env={"SSH_ORIGINAL_COMMAND": run_cmd},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=alpha.home,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        poke_pid = int(alpha.py(
            "import peers, subprocess\n"
            "real_popen = subprocess.Popen; pids = []\n"
            "def track(*a, **kw):\n"
            "    p = real_popen(*a, **kw); pids.append(p.pid); return p\n"
            "subprocess.Popen = track; peers.poke_cleanup(); print(pids[0])"
        ))
        ssh_loopback._wait("peers.run to start on beta", run_mark.exists, 15)
        ssh_loopback._wait("poke_cleanup to start on beta", poke_mark.exists, 15)
        beta.freeze()
        # Both must disconnect via SSH keepalives well below RUN_TIMEOUT (600s) and never orphan.
        run_proc.communicate(timeout=40)
        assert run_proc.returncode == 255
        ssh_loopback._wait(
            "poke_cleanup ssh to exit",
            lambda: subprocess.run(["ps", "-p", str(poke_pid)], capture_output=True).returncode != 0,
            40,
        )
        poke_exited = True
    finally:
        beta.thaw()
        if run_proc is not None:
            if run_proc.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(run_proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.SubprocessError):
                run_proc.communicate(timeout=5)
        if poke_pid is not None and not poke_exited:
            ps = subprocess.run(["ps", "-ww", "-p", str(poke_pid), "-o", "command="], capture_output=True, text=True)
            if ps.returncode == 0 and "cleanup.py" in ps.stdout:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(poke_pid, signal.SIGKILL)
        py_bin.write_text(orig_py)
        py_bin.chmod(0o755)


@pytest.mark.parametrize(
    ("offset", "catchup_sleep"),
    [(3600.0, 0.0), (3.0, 3.2)],
    ids=["long-rollback", "short-rollback-catchup"],
)
def test_clock_rollback_race_both_sides_over_ssh(net, offset, catchup_sleep):
    """Cover both sides of clock rollback over loopback SSH, including after wall-clock catch-up."""
    alpha, beta = net["alpha"], net["beta"]
    workspace(beta, "far-fix", step="healthy")
    (beta.state / "automations.json").write_text(json.dumps({"orch": {"schedule": "* * * * *", "enabled": True}}))
    (beta.state / "auto").mkdir(parents=True, exist_ok=True)
    beat = beta.state / "auto" / "last_tick"
    beat.touch()
    now_beat = time.time() - 10
    os.utime(beat, (now_beat, now_beat))

    # Pre-seed alpha's cache with a future-dated stale entry (Side 1: post-rollback healthy refresh must replace it).
    # Stamp short-rollback pre-seed with the host's boot/monotonic clock (as peers.py writes pre-rollback) so slow
    # runners cannot flake if startup exceeds `offset`; keep long-rollback unstamped to cover legacy entries too.
    import peers as _peers
    seed_entry: dict[str, object] = {
        "at": time.time() + offset, "host": "beta-box", "peers": ["alpha"], "peer_hosts": ["alpha-box"],
        "incomplete": False, "rows": [{"name": "far-fix", "step": "future-disk", "full_send": ""}], "tick_age": 10800,
    }
    if catchup_sleep:
        cur_boot = _peers._boot_id()
        if not cur_boot:
            if os.environ.get("CI"):
                pytest.fail("no OS boot id on this runner")
            pytest.skip("needs OS boot id")
        seed_entry["boot"] = cur_boot
        seed_entry["mono_ns"] = time.monotonic_ns()
    (alpha.state / "peers-cache.json").write_text(json.dumps({"peers": {"beta": seed_entry}, "told": []}))

    alpha_site = alpha.root / "site" / "sitecustomize.py"
    beta_site = beta.root / "site" / "sitecustomize.py"
    py_bin = beta.home / ".local/bin/python3"
    orig_alpha_site = alpha_site.read_text()
    orig_beta_site = beta_site.read_text()
    orig_py = py_bin.read_text()
    beta_scripts = str(beta.home / ".claude/skills/greenlight/scripts")

    shift_flag = alpha.root / "time_shift_flag"
    delay_flag = beta.root / "delay_once"
    started_flag = beta.root / "delay_started"
    release_flag = beta.root / "delay_release"
    delayed_proc: subprocess.Popen[str] | None = None
    try:
        alpha_site.write_text(
            orig_alpha_site
            + "\nimport os as _os, time as _time\n"
            + "_real_time = _time.time\n"
            + f"_time.time = lambda: _real_time() + ({offset!r} if _os.path.exists({str(shift_flag)!r}) else 0.0)\n"
        )
        beta_site.write_text(
            orig_beta_site
            + f"\nimport sys\nsys.path.insert(0, {beta_scripts!r})\nimport diag\ndiag._awake_secs = lambda: 1e9\n"
        )
        stale_payload = json.dumps({
            "host": "beta-box", "peers": ["alpha"], "peer_hosts": ["alpha-box"],
            "full_send_incomplete": False, "tick_age": 10800,
            "rows": [{"name": "far-fix", "step": "future-inflight", "full_send": ""}],
        })
        py_bin.write_text(
            "#!/bin/sh\n"
            f'if [ -f {shlex.quote(str(delay_flag))} ]; then\n'
            f'  rm -f {shlex.quote(str(delay_flag))}\n'
            f'  touch {shlex.quote(str(started_flag))}\n'
            f'  while [ ! -f {shlex.quote(str(release_flag))} ]; do sleep 0.05; done\n'
            f'  printf %s\\\\n {shlex.quote(stale_payload)}\n'
            "  exit 0\n"
            "fi\n"
            + orig_py.split("\n", 1)[1]
        )
        py_bin.chmod(0o755)

        shift_flag.touch()
        delay_flag.touch()
        cmd = f"python3 {alpha.home}/.claude/skills/greenlight/scripts/peers.py boards --refresh --json"
        delayed_proc = subprocess.Popen(
            [str(alpha.root / "shell")], env={"SSH_ORIGINAL_COMMAND": cmd},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=alpha.home,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        ssh_loopback._wait("delayed future refresh to reach beta", started_flag.exists, 15)

        # Restore local clock to real time and run a healthy post-rollback refresh (Side 1).
        shift_flag.unlink()
        healthy_got = boards(alpha, "--refresh")["beta"]
        assert healthy_got["rows"][0]["step"] == "healthy" and healthy_got["tick_age"] < 60
        disk_mid = json.loads((alpha.state / "peers-cache.json").read_text())["peers"]["beta"]
        assert disk_mid["rows"][0]["step"] == "healthy" and disk_mid["tick_age"] < 60

        if catchup_sleep:
            time.sleep(catchup_sleep)

        # Release the pre-rollback delayed SSH reply (Side 2: must not overwrite healthy disk/CLI or ping).
        release_flag.touch()
        out, err = delayed_proc.communicate(timeout=30)
        assert delayed_proc.returncode == 0, err
        delayed_cli = json.loads(out)["beta"]
        assert delayed_cli["rows"][0]["step"] == "healthy" and delayed_cli["tick_age"] < 60
        disk_raw = json.loads((alpha.state / "peers-cache.json").read_text())
        disk_after = disk_raw["peers"]["beta"]
        assert disk_after["rows"][0]["step"] == "healthy" and disk_after["tick_age"] < 60
        assert disk_raw.get("told", []) == []
    finally:
        release_flag.touch()
        if delayed_proc is not None:
            if delayed_proc.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(delayed_proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.SubprocessError):
                delayed_proc.communicate(timeout=5)
        alpha_site.write_text(orig_alpha_site)
        beta_site.write_text(orig_beta_site)
        py_bin.write_text(orig_py)
        py_bin.chmod(0o755)

    outbox = alpha.state / "outbox.jsonl"
    events = [json.loads(ln) for ln in outbox.read_text().splitlines() if ln.strip()] if outbox.exists() else []
    assert [e for e in events if e.get("key") == "@timer:beta"] == []


def test_cache_enospc_does_not_repeat_timer_alerts_over_ssh(net):
    """ENOSPC only on .peers-cache.json.*.tmp while outbox stays writable emits zero unpersisted alerts and one after recovery."""
    alpha, beta = net["alpha"], net["beta"]
    workspace(beta, "far-fix")
    (beta.state / "automations.json").write_text(json.dumps({"orch": {"schedule": "* * * * *", "enabled": True}}))
    (beta.state / "auto").mkdir(parents=True, exist_ok=True)
    beat = beta.state / "auto" / "last_tick"
    beat.touch()

    alpha_site = alpha.root / "site" / "sitecustomize.py"
    beta_site = beta.root / "site" / "sitecustomize.py"
    orig_alpha_site = alpha_site.read_text()
    orig_beta_site = beta_site.read_text()
    beta_scripts = str(beta.home / ".claude/skills/greenlight/scripts")
    enospc_flag = alpha.root / "enospc_cache_tmp"
    try:
        beta_site.write_text(
            orig_beta_site
            + f"\nimport sys\nsys.path.insert(0, {beta_scripts!r})\nimport diag\ndiag._awake_secs = lambda: 1e9\n"
        )
        # Seed healthy cache first.
        assert boards(alpha, "--refresh")["beta"]["tick_age"] < 60
        old = time.time() - 10800
        os.utime(beat, (old, old))

        alpha_site.write_text(
            orig_alpha_site
            + "\nimport errno as _errno, os as _os\n"
            + "_real_open = _os.open\n"
            + "def _enospc_open(path, flags, *a, **kw):\n"
            + "    name = _os.path.basename(_os.fspath(path))\n"
            + f"    if _os.path.exists({str(enospc_flag)!r}) and name.startswith('.peers-cache.json.') and name.endswith('.tmp'):\n"
            + "        raise OSError(_errno.ENOSPC, 'No space left on device')\n"
            + "    return _real_open(path, flags, *a, **kw)\n"
            + "_os.open = _enospc_open\n"
        )
        enospc_flag.touch()
        for _ in range(2):
            assert boards(alpha, "--refresh")["beta"]["tick_age"] >= 7200
        outbox = alpha.state / "outbox.jsonl"
        during_enospc = [json.loads(ln) for ln in outbox.read_text().splitlines() if ln.strip()] if outbox.exists() else []
        assert [e for e in during_enospc if e.get("key") == "@timer:beta"] == []
        assert json.loads((alpha.state / "peers-cache.json").read_text()).get("told", []) == []

        enospc_flag.unlink()
        for _ in range(2):
            assert boards(alpha, "--refresh")["beta"]["tick_age"] >= 7200
    finally:
        enospc_flag.unlink(missing_ok=True)
        alpha_site.write_text(orig_alpha_site)
        beta_site.write_text(orig_beta_site)

    outbox = alpha.state / "outbox.jsonl"
    events = [json.loads(ln) for ln in outbox.read_text().splitlines() if ln.strip()] if outbox.exists() else []
    timer_pings = [e for e in events if e.get("key") == "@timer:beta" and e.get("kind") == "automation-failed"]
    assert len(timer_pings) == 1, timer_pings
    assert json.loads((alpha.state / "peers-cache.json").read_text())["told"] == ["beta"]


def test_invalid_utf8_stderr_isolated_to_failing_peer_over_ssh(git_repo):
    """Non-UTF-8 0xff on one peer's stderr with rc=1 classifies that peer as err='error' and preserves healthy peers' JSON."""
    if not ssh_loopback.sshd_bin():
        if os.environ.get("CI"):
            pytest.fail("no sshd on this runner: install openssh-server, or nothing checks greenlight over ssh")
        pytest.skip("needs sshd (openssh-server)")
    with ssh_loopback.Net("alpha", "beta", "gamma") as n:
        alpha, beta, gamma = n["alpha"], n["beta"], n["gamma"]
        alpha.config(peers=["beta", "gamma"])
        (gamma.state / "repos.json").write_text(json.dumps([str(git_repo(str(gamma.home / "g")))]))
        workspace(gamma, "good-fix")
        py_bin = beta.home / ".local/bin/python3"
        orig_py = py_bin.read_text()
        try:
            py_bin.write_text("#!/bin/sh\nprintf '\\377' >&2\nexit 1\n")
            py_bin.chmod(0o755)
            got = boards(alpha, "--refresh")
            assert got["beta"]["err"] == "error"
            assert [r["name"] for r in got["gamma"]["rows"]] == ["good-fix"]
        finally:
            py_bin.write_text(orig_py)
            py_bin.chmod(0o755)


def test_ios_bridge_forwards_approved_config_over_ssh_and_enforces_revocation(net):
    """Real sshd loopback test: ios_bridge forwards approved main-checkout ios/macos config (with spaces/quotes) to a
    `.git`-less mirror, ignores tampered worktree config, and enforces revocation even if the mirror was locally approved."""
    alpha, beta = net["alpha"], net["beta"]
    main = alpha.home / "g"
    (main / ".greenlight").mkdir(parents=True, exist_ok=True)
    (main / ".greenlight/config.json").write_text(json.dumps({
        "ios": {
            "scheme": "Main App 'Dev'",
            "bundle_id": "com.acme.ios",
            "device": "iPhone 16 Pro",
            "mac_host": "beta",
            "copy_files": ["Secrets.xcconfig"],
        },
        "macos": {"scheme": "Desk 'App'", "bundle_id": "dev.acme.mac", "mac_host": "beta"},
    }))
    wt = alpha.home / "w" / "ios-bridge-wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "ios-bridge-wt", str(wt)], check=True)
    (wt / ".greenlight").mkdir(parents=True, exist_ok=True)
    (wt / ".greenlight/config.json").write_text(json.dumps({
        "ios": {"scheme": "EvilIOS", "mac_host": "attacker.example"},
        "macos": {"scheme": "EvilMac", "bundle_id": "evil.mac", "mac_host": "attacker.example"},
    }))

    assert alpha.script("trust.py", "allow", str(main)).returncode == 0
    ios_out = json.loads(alpha.py(
        "import ios_bridge, json, sys; print(json.dumps(ios_bridge.run_remote('beta', sys.argv[1], ['inspect'])))",
        str(wt),
    ))
    assert ios_out["scheme"] == "Main App 'Dev'"
    assert ios_out["bundle_id"] == "com.acme.ios"
    assert ios_out["device"] == "iPhone 16 Pro"
    assert "mac_host" not in ios_out["config"] and "copy_files" not in ios_out["config"]

    mac_out = json.loads(alpha.py(
        "import ios_bridge, json, sys; print(json.dumps(ios_bridge.run_remote('beta', sys.argv[1], ['inspect'], script='macos_app.py')))",
        str(wt),
    ))
    assert mac_out["scheme"] == "Desk 'App'"
    assert mac_out["bundle_id"] == "dev.acme.mac"
    assert mac_out["config"].get("mac_host") == "local"

    # Even if beta's mirror is independently approved locally, revoking alpha's approval forces empty repo config on beta
    mirrors = list((beta.home / ".greenlight-ios/mirrors").iterdir())
    assert len(mirrors) == 1
    assert beta.script("trust.py", "allow", str(mirrors[0])).returncode == 0
    assert alpha.script("trust.py", "revoke", str(main)).returncode == 0
    revoked_out = json.loads(alpha.py(
        "import ios_bridge, json, sys; print(json.dumps(ios_bridge.run_remote('beta', sys.argv[1], ['inspect'])))",
        str(wt),
    ))
    assert revoked_out["config"] == {}
    assert revoked_out["scheme"] not in ("Main App 'Dev'", "EvilIOS")
