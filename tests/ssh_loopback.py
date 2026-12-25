"""Throwaway machines behind a real sshd on 127.0.0.1, for tests of what greenlight does over ssh (#780).

Each `Machine` is an unprivileged sshd on its own loopback port with a home, a hostname and a greenlight checkout of its own.
Nothing here can reach a real host or your own greenlight state:
  - the `ssh` tests call (`Net.ssh`) reads only this net's config, whose catch-all entry refuses every other host name;
  - every command an sshd here is asked for runs through its `shell` (ForceCommand): an empty environment, in the throwaway HOME.
    sshd starts that through the account's login shell, which gets the same HOME, so it reads no startup file of yours;
  - `exec` gives the command it runs a throwaway HOME too.

    ssh_loopback.py exec <command…>       runs it beside one machine, `alpha` (Greenlight-ci --sshtest), and exits with its code
    ssh_loopback.py ctl <root> <machine> <action>    ACTIONS below, for a test in another process
"""
import contextlib
import json
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACTIONS = ("start", "stop", "drop", "freeze", "thaw", "refuse", "allow", "lose-reply", "cut-reply")
SBIN = os.pathsep.join(("/usr/sbin", "/usr/local/sbin", "/opt/homebrew/sbin", "/sbin"))

# Every command runs here, whatever the client asked: none of the account's own environment, HOME or PATH comes along.
SHELL_SRC = """#!/bin/sh
cmd=${SSH_ORIGINAL_COMMAND:-true}
cd %(home)s || exit 1  # sshd starts in the account's real home
cat .startup-prints 2>/dev/null  # what a .bashrc that prints does to every command
ps -o pgid= -p $$ >> %(root)s/groups  # what close() ends: a command outlives its dropped connection
if [ -e %(root)s/lose-reply ]; then  # the command runs, then the connection goes before its reply does
  rm -f %(root)s/lose-reply
  %(env)s /bin/sh -c "$cmd" >/dev/null 2>&1
  exec %(python)s %(me)s ctl %(net)s %(name)s drop
fi
if [ -e %(root)s/cut-reply ]; then  # the whole reply gets out, and still the connection goes before the exit code does
  rm -f %(root)s/cut-reply
  %(env)s /bin/sh -c "$cmd"
  sleep 0.5
  exec %(python)s %(me)s ctl %(net)s %(name)s drop
fi
exec %(env)s /bin/sh -c "$cmd"
"""
# Answers one-shot and stream-json turns, so a chat turn over ssh needs no agent signed in
CLAUDE_SRC = """import json, os, sys, time
def emit(prompt):
    end = time.time() + 30
    while "wait for ~/go" in prompt and not os.path.exists(os.path.expanduser("~/go")) and time.time() < end:
        time.sleep(0.05)
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Loopback reply."}]}}), flush=True)
    print(json.dumps({"type": "result", "is_error": False, "result": "Loopback reply.", "duration_ms": 10}), flush=True)
if "--input-format" in sys.argv:
    for line in sys.stdin:
        if line.strip():
            emit(line)
else:
    emit(sys.stdin.read())
"""


def sshd_bin() -> str | None:
    return shutil.which("sshd", path=os.environ.get("PATH", "") + os.pathsep + SBIN)


def _script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def _keygen(path: Path) -> str:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "loopback", "-f", str(path)], check=True, stdin=subprocess.DEVNULL)
    return " ".join(path.with_suffix(".pub").read_text().split()[:2])


def _free_port() -> int:
    """Below both systems' ephemeral ranges, so no outgoing connection takes it while its machine is off."""
    for _ in range(200):
        port = random.randint(20000, 32000)  # noqa: S311 - a port, not a secret
        with socket.socket() as s, contextlib.suppress(OSError):
            s.bind(("127.0.0.1", port))
            return port
    raise RuntimeError("no free loopback port")


def _wait(what: str, ok, secs: float = 15) -> None:
    end = time.monotonic() + secs
    while not ok():
        if time.monotonic() > end:
            raise TimeoutError(what)
        time.sleep(0.02)


class Machine:
    """One loopback machine. Its state is files under `root`, so another process can drive it too (`ctl`)."""

    def __init__(self, net: "Net", name: str):
        self.net, self.name, self.root = net, name, net.root / name
        self.home = self.root / "home"
        self.state = self.home / ".greenlight"
        self.log = self.root / "sshd.log"
        self.pidfile = self.root / "pid"
        self.proc: subprocess.Popen | None = None

    def create(self, client_key: str) -> None:
        self.state.mkdir(parents=True)
        (self.state / "imported.json").write_text("{}")  # never the first-run import of this machine's real ADEs
        self.host_key = _keygen(self.root / "host_key")
        (self.root / "client.pub").write_text(client_key + "\n")
        self.allow()
        skill = self.home / ".claude/skills/greenlight"
        skill.parent.mkdir(parents=True)
        skill.symlink_to(ROOT)
        # PATH's first folder on both sides of the wire (peers.REMOTE_PATH puts it there): this python under the machine's own
        # hostname, an agent that answers, and nothing that could call a forge or list this account's real worktrees
        bin_ = self.home / ".local/bin"
        _script(bin_ / "python3", f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(self.root / 'site'))} exec {shlex.quote(sys.executable)} \"$@\"\n")
        (self.root / "site").mkdir()
        (self.root / "site/sitecustomize.py").write_text(f"import socket\nsocket.gethostname = lambda: {self.name + '-box'!r}\n")
        for tool in ("gh", "glab", "orca", "wt", "codex", "agy", "gemini"):
            _script(bin_ / tool, "#!/bin/sh\necho 'not on a loopback machine' >&2\nexit 1\n")
        _script(bin_ / "claude", f"#!{sys.executable}\n{CLAUDE_SRC}")
        (bin_ / "ssh").symlink_to(self.net.ssh)
        self.config(harnesses={"claude": {"bin": str(bin_ / "claude")}}, ade="native")
        env = {"HOME": self.home, "PATH": f"{bin_}:/usr/bin:/bin:/usr/sbin:/sbin", "SHELL": "/bin/sh", "LANG": "en_US.UTF-8",
               "GREENLIGHT_HOME": self.state, "GREENLIGHT_ME": "octo", "GREENLIGHT_ADE": "native", "GREENLIGHT_USAGE": "off",
               "GREENLIGHT_NO_MICROTICK": "1", "GREENLIGHT_WARM_CHIEF": "0", "GREENLIGHT_TMUX_SOCKET": f"{self.net.root.name}-{self.name}"}
        # TERM is the client's, and only on a pty, as sshd has it: tmux won't open there without it. Off one, macOS's sh makes up "dumb"
        quoted = " ".join(["env", "-i", '${SSH_TTY:+"TERM=$TERM"}', *(f"{k}={shlex.quote(str(v))}" for k, v in env.items())])
        _script(self.root / "shell", SHELL_SRC % {
            "env": quoted, "home": shlex.quote(str(self.home)), "root": shlex.quote(str(self.root)), "net": shlex.quote(str(self.net.root)), "name": self.name,
            "python": shlex.quote(sys.executable), "me": shlex.quote(str(Path(__file__).resolve()))})

    def boot(self) -> None:
        """The first start(), on a port of its own: another one when something else got there first."""
        for left in reversed(range(5)):
            port = _free_port()
            (self.root / "port").write_text(str(port))
            (self.root / "host_key.known").write_text(f"[127.0.0.1]:{port} {self.host_key}\n")
            self.configure()
            try:
                return self.start()
            except RuntimeError:
                if not left:
                    raise

    def configure(self) -> None:
        conf = self.root / "sshd_config"
        lines = [f"ListenAddress 127.0.0.1:{(self.root / 'port').read_text()}", f"HostKey {self.root / 'host_key'}",
                 f"AuthorizedKeysFile {self.root / 'authorized_keys'}", f"ForceCommand {self.root / 'shell'}", "PidFile none", "UsePAM no",
                 "StrictModes no", "PasswordAuthentication no", "KbdInteractiveAuthentication no", "AllowTcpForwarding no",
                 f"SetEnv HOME={self.home} ZDOTDIR={self.home}"]
        # OpenSSH 9.8+ shuts out an address whose sessions crash or fail to sign in, which is what these tests do; older ones reject the line
        conf.write_text("\n".join([*lines, "PerSourcePenalties no", ""]))
        if subprocess.run([sshd_bin() or "sshd", "-t", "-f", str(conf)], capture_output=True).returncode:
            conf.write_text("\n".join([*lines, ""]))

    def config(self, **kv) -> None:
        f = self.state / "config.json"
        f.write_text(json.dumps({**(json.loads(f.read_text()) if f.exists() else {}), **kv}))

    # -- the machine and its network

    def start(self) -> None:
        before = self.log.read_text().count("Server listening on") if self.log.exists() else 0
        with self.log.open("ab") as log:
            self.proc = subprocess.Popen([sshd_bin() or "sshd", "-D", "-e", "-f", str(self.root / "sshd_config")],
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.pidfile.write_text(str(self.proc.pid))

        def up() -> bool:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError(f"sshd exited {self.proc.returncode}: {self.log.read_text()[-800:]}")
            return self.log.read_text().count("Server listening on") > before  # its own word: another process may hold the port
        _wait(f"{self.name}'s sshd to listen", up)

    def _listening(self) -> bool:
        with socket.socket() as s:
            return (self.root / "port").exists() and s.connect_ex(("127.0.0.1", int((self.root / "port").read_text()))) == 0

    def _sshds(self) -> list[int]:
        """This machine's sshd, then its connections' (not the commands they run)."""
        if not self.pidfile.exists():
            return []
        rows = [ln.split(None, 2) for ln in subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True).stdout.splitlines()]
        found = [int(self.pidfile.read_text())]
        for p in found:  # grows as it goes: a connection's sshd can have one of its own
            found += [int(r[0]) for r in rows if len(r) == 3 and int(r[1]) == p and "sshd" in r[2]]
        return found

    def _signal(self, pids: list[int], sig: signal.Signals) -> None:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)

    def stop(self) -> None:
        """Off: its connections die and new ones are refused, until start()."""
        self._signal(self._sshds(), signal.SIGKILL)
        self.pidfile.unlink(missing_ok=True)
        if self.proc:
            self.proc.wait(10)
            self.proc = None
        _wait(f"{self.name}'s port to close", lambda: not self._listening())

    def drop(self) -> None:
        """Every open connection dies, as a roam or a lost network leaves it; the machine still takes new ones."""
        self._signal(self._sshds()[1:], signal.SIGKILL)
        self.thaw()

    def freeze(self) -> None:
        """Connected, and never answers."""
        self._signal(self._sshds(), signal.SIGSTOP)

    def thaw(self) -> None:
        self._signal(self._sshds(), signal.SIGCONT)

    def refuse(self) -> None:
        """Reachable, and won't have our key."""
        (self.root / "authorized_keys").write_text("")

    def allow(self) -> None:
        shutil.copy(self.root / "client.pub", self.root / "authorized_keys")

    def lose_reply(self) -> None:
        """The next command runs to its end, then its connection drops before a byte of the reply gets out."""
        (self.root / "lose-reply").touch()

    def cut_reply(self) -> None:
        """The next command's whole reply arrives, and the connection drops before its exit code does."""
        (self.root / "cut-reply").touch()

    def end_commands(self) -> None:
        """Whatever the commands run here left running: one whose connection dropped goes on, as it would on a real host."""
        f = self.root / "groups"
        for pgid in {int(ln) for ln in f.read_text().split()} if f.exists() else ():
            if pgid != os.getpgrp():  # sh() runs one in our own group
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)

    def logins(self) -> int:
        """Connections that signed in so far: commands sharing one through a ControlMaster count once."""
        return len(re.findall(r"^Accepted publickey", self.log.read_text(), re.M)) if self.log.exists() else 0

    # -- what a test does on it

    def sh(self, cmd: str, timeout: float = 60, **kw) -> subprocess.CompletedProcess[str]:
        """`cmd` at the machine's own keyboard: the same shell, home and environment as over ssh, with no ssh."""
        return subprocess.run([str(self.root / "shell")], env={"SSH_ORIGINAL_COMMAND": cmd}, capture_output=True, text=True, timeout=timeout,
                              cwd=self.home, stdin=None if "input" in kw else subprocess.DEVNULL, **kw)

    def script(self, name: str, *args: str, **kw) -> subprocess.CompletedProcess[str]:
        return self.sh(shlex.join(["python3", f"{self.home}/.claude/skills/greenlight/scripts/{name}", *args]), **kw)

    def py(self, code: str, *args: str) -> str:
        """`code` with the checkout's modules, on the machine: its stdout."""
        p = self.sh(f"cd ~/.claude/skills/greenlight/scripts && {shlex.join(['python3', '-c', code, *args])}")
        assert p.returncode == 0, p.stderr
        return p.stdout.strip()


class Net:
    """Machines that can ssh to each other by name, and to nothing else."""

    def __init__(self, *names: str, root: Path | None = None):
        # /tmp, not TMPDIR: a ControlPath under a Mac's or pytest's long temp folder passes the ~104-byte socket limit
        self.root = root or Path(tempfile.mkdtemp(prefix="gl-ssh-", dir="/tmp")).resolve()  # noqa: S108 - mkdtemp: private to this account; resolved: a Mac's /tmp is a link, and git lists real paths
        self.ssh = self.root / "bin/ssh"
        self.known = self.root / "known_hosts"
        self.machines = {n: Machine(self, n) for n in names or (d.parent.name for d in self.root.glob("*/port"))}

    def __getitem__(self, name: str) -> Machine:
        return self.machines[name]

    def __enter__(self) -> "Net":
        try:
            real = shutil.which("ssh")
            if not (real and sshd_bin()):
                raise RuntimeError("needs ssh and sshd (OpenSSH) on this machine")
            key = _keygen(self.root / "id")
            _script(self.ssh, f"#!/bin/sh\nexec {shlex.quote(real)} -F {shlex.quote(str(self.root / 'ssh_config'))} \"$@\"\n")
            for m in self.machines.values():  # each is listening before the next one picks a port
                m.create(key)
                m.boot()
            self.known.write_text("".join((m.root / "host_key.known").read_text() for m in self.machines.values()))
            hosts = [f"Host {n}\n  HostName 127.0.0.1\n  Port {(m.root / 'port').read_text()}\n  ProxyCommand none\n" for n, m in self.machines.items()]
            (self.root / "ssh_config").write_text("".join(hosts) + (  # ssh keeps the first value it reads: a name above never takes the refusal
                f"Host *\n  ProxyCommand /usr/bin/false\n  IdentityFile {self.root / 'id'}\n  IdentitiesOnly yes\n  IdentityAgent none\n"
                f"  UserKnownHostsFile {self.known}\n  GlobalKnownHostsFile /dev/null\n  StrictHostKeyChecking yes\n"))
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        for m in self.machines.values():
            m.stop()
            m.end_commands()
        shutil.rmtree(self.root, ignore_errors=True)


def _exec(cmd: list[str]) -> int:
    def _stop(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, _stop)  # a gate's timeout: `with` still stops the sshd
    with Net("alpha") as net:
        ctl = net.root / "bin/ctl"
        _script(ctl, f"#!/bin/sh\nexec {shlex.join([sys.executable, str(Path(__file__).resolve()), 'ctl', str(net.root), 'alpha'])} \"$@\"\n")
        near = net.root / "near"  # the command's own home, so a path that isn't on alpha isn't this account's either
        near.mkdir()
        env = {**os.environ, "HOME": str(near), "CFFIXED_USER_HOME": str(near), "GREENLIGHT_HOST": "alpha", "GREENLIGHT_HOME": "~/.greenlight", "GREENLIGHT_CODE": "~/.claude/skills/greenlight",
               "GREENLIGHT_SSH_BIN": str(net.ssh), "GREENLIGHT_SSHTEST_CTL": str(ctl), "GREENLIGHT_SSHTEST_LOG": str(net["alpha"].log)}
        with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True, errors="replace") as p:
            fails = []
            for line in p.stdout or ():
                print(line, end="", flush=True)
                fails += [line] if line.startswith("FAIL ") else []
        rc = p.returncode
        if rc:  # the failed checks last: a try-out gate keeps only the end of stderr
            print(f"--- alpha's sshd log\n{net['alpha'].log.read_text()[-3000:]}\n{''.join(fails)}", file=sys.stderr)
        return rc


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "exec":
        return _exec(argv[1:])
    if len(argv) == 4 and argv[0] == "ctl" and argv[3] in ACTIONS:
        getattr(Net(root=Path(argv[1]))[argv[2]], argv[3].replace("-", "_"))()
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
