"""Shared SSH ControlMaster runner, host validation, remote shell quoting, and local-host detection.

Stdlib-only leaf module (Tier 0): must not import any sibling `scripts/*.py` module.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import ipaddress
import re
import shlex
import socket
import subprocess
from pathlib import Path

HOST_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}\Z")
LOCAL_HOSTS = frozenset({"local", "localhost", "127.0.0.1", "::1"})
_LOOPBACK_RE = re.compile(r"127(?:\.\d{1,3}){3}")


def validate_host(host: str, *, context: str = "SSH") -> str:
    h = (host or "").strip()
    if not h or h.startswith("-") or not HOST_RE.fullmatch(h):
        raise ValueError(f"invalid SSH host for {context}: {host!r}")
    return h


def remote_shell_path(path_expr: str) -> str:
    """Shell-quote a remote path while preserving leading `~` expansion on the remote host."""
    if path_expr == "~":
        return '"$HOME"'
    if path_expr.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path_expr[2:])
    return shlex.quote(path_expr)


def control_path(ssh_dir: Path, prefix: str, host: str) -> Path:
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha1(host.encode()).hexdigest()[:12]
    return ssh_dir / f"{prefix}-{digest}.sock"


def ssh_base(host: str, *, control_sock: Path, context: str = "SSH") -> list[str]:
    h = validate_host(host, context=context)
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=2",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=120",
        "-o", f"ControlPath={control_sock}",
        "--",
        h,
    ]


def ssh_run(
    host: str,
    remote_cmd: str,
    *,
    control_sock: Path,
    timeout: int = 300,
    input_bytes: bytes | None = None,
    stdin: int | None = None,
    context: str = "SSH",
) -> subprocess.CompletedProcess[bytes]:
    argv = [*ssh_base(host, control_sock=control_sock, context=context), remote_cmd]
    try:
        if stdin is not None:
            return subprocess.run(argv, stdin=stdin, capture_output=True, timeout=timeout)
        return subprocess.run(argv, input=input_bytes, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, b"", b"ssh: command not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, b"", f"ssh timed out after {timeout}s".encode())


def names_this_machine(name: str, *, get_hostname=None, get_addrinfo=None) -> bool:
    bare = name.strip().lower().split("@")[-1]
    if not bare or bare in LOCAL_HOSTS or _LOOPBACK_RE.fullmatch(bare):
        return True
    gh = get_hostname or socket.gethostname
    ga = get_addrinfo or socket.getaddrinfo
    me = gh().lower()
    if me and bare.split(".")[0] in (me, me.split(".")[0]):
        return True
    with contextlib.suppress(OSError, ValueError):
        ipaddress.ip_address(bare)  # only an address can match one, and the lookup takes over a minute on some Macs
        return bare in {a[4][0] for a in ga(gh(), None)}
    return False


@functools.lru_cache(maxsize=32)
def ssh_hostname(alias: str) -> str:
    """The HostName ssh would connect to for `alias` (`ssh -G` reads config without connecting)."""
    if not alias or alias.startswith("-"):
        return ""
    try:
        p = subprocess.run(["ssh", "-G", alias], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in (p.stdout or "").splitlines() if p.returncode == 0 else []:
        k, _, v = line.partition(" ")
        if k.lower() == "hostname":
            return v.strip()
    return ""


def is_this_machine(host: str, *, names_fn=None, resolve_fn=None) -> bool:
    """True when `host` names this machine (local, loopback, own hostname/IP, or SSH alias resolving to it)."""
    nf = names_fn or names_this_machine
    if nf(host or ""):
        return True
    rf = resolve_fn or ssh_hostname
    resolved = rf((host or "").strip().split("@")[-1])
    return bool(resolved) and nf(resolved)
