"""Coding agents running outside Greenlight's own tmux server, by the worktree they run in (#195 passive coexistence).

While someone still uses another ADE (Orca, T3, cmux, herdr, Rex) or a plain terminal (Ghostty, iTerm, VS Code, …)
alongside the native engine, greenlight must not dispatch into, or delete, a worktree where an agent of theirs is
live. No per-ADE driver: an agent is a process (claude, codex, agy, gemini, opencode, pi) whose working directory is
inside the worktree, and it is ours when it descends from a pane of `tmux -L greenlight`.

    python3 external.py [--json] [--all]   every agent outside Greenlight's panes (--all: its own too, with `pane`)

Linux reads /proc; macOS asks `ps` and `lsof`. Read-only, stdlib only, cached for a few seconds (a scan asks often).
A scan that fails fails closed (cleanup: strict; native rows: by_worktree_safe). An agent idle at its prompt is told
from one at work by its terminal's last output (`out_at`, quiet()); one with no terminal counts as at work. Known gap: an app that runs its
agents inside one server process whose cwd isn't the worktree (the Codex desktop app's app-server) isn't seen.
"""
import contextlib
import contextvars
import ctypes
import errno
import functools
import json
import os
import platform
import re
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from stat import S_ISCHR

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bins

AGENTS = ("claude", "codex", "agy", "gemini", "opencode", "pi")
ALIASES = {"claude-code": "claude"}  # not "antigravity": that's the editor, open for days in a folder; its CLI is agy
TTL = 5.0
PS_SNAP_TTL = 1.0  # short-TTL process/tmux snapshot shared across external._proc_mac, ade_basement._kids, and trees.ports
FAIL_BACKOFF = 5.0  # after a failed scan, don't retry for this long (orchestrate sets TTL 0 but keeps this)
_CACHE: dict = {"at": 0.0, "val": None, "failed": 0.0}
_LOCK = threading.Lock()  # one scan at a time: cleanup's worker threads share it
_PS_LOCK = threading.Lock()
_PS_SNAP: dict = {"at": 0.0, "procs": None, "kids": None, "pairs": None}
_TMUX_LOCK = threading.Lock()
_TMUX_SNAP: dict = {"at": 0.0, "sock": None, "roots": None}
_SCOPE: contextvars.ContextVar[dict | None] = contextvars.ContextVar("external_snap_scope", default=None)


def replay_ps_error(exc: Exception) -> Exception:
    """Return a fresh copy of a cached process-lookup exception so concurrent callers never share one traceback."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return subprocess.TimeoutExpired(exc.cmd, exc.timeout)
    if isinstance(exc, subprocess.CalledProcessError):
        return subprocess.CalledProcessError(exc.returncode, exc.cmd)
    if isinstance(exc, subprocess.SubprocessError):
        return subprocess.SubprocessError(str(exc))
    if isinstance(exc, OSError):
        return OSError(exc.errno, exc.strerror) if exc.errno is not None else OSError(str(exc))
    if isinstance(exc, ValueError):
        return ValueError(str(exc))
    return OSError(str(exc))


@contextlib.contextmanager
def snapshot_scope():
    """Share one fresh ps + tmux snapshot across concurrent calls (e.g. tree_info's ports() + outside_agent())."""
    if (existing := _SCOPE.get()) is not None:
        yield existing
        return
    box: dict = {"ps_lock": threading.Lock(), "ps": None, "ps_err": None, "tmux_lock": threading.Lock(), "tmux": None}
    tok = _SCOPE.set(box)
    try:
        yield box
    finally:
        _SCOPE.reset(tok)


def clear_ps_cache() -> None:
    """Reset the short-TTL process-table and tmux-roots snapshots."""
    with _PS_LOCK:
        _PS_SNAP.update(at=0.0, procs=None, kids=None, pairs=None)
    with _TMUX_LOCK:
        _TMUX_SNAP.update(at=0.0, sock=None, roots=None)


PACKAGES = {"claude": ("/@anthropic-ai/claude-code/", "/@anthropic-ai/claude-agent-sdk/"),  # the SDK: T3 Code's Claude
            "codex": ("/@openai/codex/",), "gemini": ("/@google/gemini-cli/",)}
# servers that never edit a folder: `claude mcp serve` too (`claude mcp add` is a one-shot config command). Not
# `codex app-server`: T3 and the VS Code extension run one per session in the worktree (an editor's idle one is held
# until the 6 h hold hands it to the user)
SERVERS = {"mcp-server", "mcp"}  # not `serve`: an ADE may run `opencode serve` per worktree, and it runs the sessions there
APP_RE = re.compile(r"\.app/Contents/(?:MacOS|Frameworks)/")  # an app's own executable or helpers (an agent CLI it ships in Resources counts)
FRAMEWORK_PYTHON = "/Python.app/Contents/MacOS/Python"  # what ps shows for python.org's and Homebrew's python3: a launcher, not an app
LAUNCHERS = ("node", "bun", "deno", "python", "python3", "env")
LAUNCHER_ARGS = {"run", "-r", "--require", "--import", "--loader"}  # `bun run x.js`, `node --require hook.js x.js`: not the script


def agent_of(argv):
    """The agent an argv runs (its program, or the script a node/python/bun runs), else None. A desktop app named
    like one (Claude.app, Codex.app, Antigravity and its helpers) isn't: the CLI agents it starts are counted."""
    if not argv or any(a.startswith("--type=") for a in argv):
        return None
    if APP_RE.search(argv[0]) and not argv[0].endswith(FRAMEWORK_PYTHON):  # an app; but one running an agent's package as node (ELECTRON_RUN_AS_NODE) runs that agent
        return next((k for a in argv[1:3] for k, pkgs in PACKAGES.items() if any(p in a for p in pkgs)), None)
    skip = False
    for i, a in enumerate(argv[:8]):
        if skip:
            skip = False
            continue  # the value of a launcher's --require
        if i and a in LAUNCHER_ARGS:
            skip = a.startswith("-")
            continue
        if a.startswith("-") or ("=" in a and not a.startswith("/")):
            continue  # a flag, or env's VAR=value
        b = os.path.basename(a).lower().removesuffix(".js").removesuffix(".mjs")
        b = ALIASES.get(b, b)
        kind = b if b in AGENTS else next((k for k, pkgs in PACKAGES.items() if any(p in a for p in pkgs)), None)
        if kind:
            rest = argv[i + 1:]
            words = [w for w in rest[:4] if not w.startswith("-")]
            if words[:1] and words[0] in SERVERS or words[:2] == ["mcp", "serve"]:
                return None  # a server that never edits a folder
            listen = next((rest[j + 1] if w == "--listen" and j + 1 < len(rest) else w.partition("=")[2]
                           for j, w in enumerate(rest) if w.startswith("--listen")), "stdio://")
            if words[:1] == ["app-server"] and ("daemon" in words or not listen.startswith("stdio")):
                return None  # codex's machine-wide app-server daemon, not a session's (those talk over stdio)
            return kind
        if b not in LAUNCHERS:
            return None  # some other program, or a launcher's script that isn't an agent's ("vim codex.md" isn't one): an argument naming an agent ("vim codex.md") isn't one
    return None


def _boot_linux():
    with open("/proc/stat") as f:
        return next((int(x.split()[1]) for x in f if x.startswith("btime ")), 0)


def _tty_linux(nr):
    """/dev/pts/N for /proc stat's tty_nr when the controlling terminal is a pty (majors 136-143), else None."""
    major, minor = nr >> 8 & 0xfff, nr & 0xff | nr >> 12 & 0xfff00
    return f"/dev/pts/{(major - 136) * 256 + minor}" if 136 <= major <= 143 else None


def _proc_linux():
    out, boot, hz = {}, _boot_linux(), os.sysconf("SC_CLK_TCK")
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            raw = (d / "cmdline").read_bytes().split(b"\0")
            stat = (d / "stat").read_text()
            f = stat[stat.rindex(")") + 2:].split()  # after "(comm)": state, ppid, …, starttime (ticks since boot) at 19
            ppid, tty = int(f[1]), _tty_linux(int(f[4]))
        except (OSError, ValueError, IndexError):
            continue  # exited mid-read: one odd entry never blanks the table
        argv = [a.decode(errors="replace") for a in raw if a]
        out[int(d.name)] = {"ppid": ppid, "argv": argv, "start": boot + int(f[19]) // hz if len(f) > 19 and f[19].isdigit() else None,
                             "tty": tty}
    return out


def _cwd_linux(pid):
    """The agent's cwd; None when it exited, or when it's another user's (their /proc cwd is closed to us: a known
    limit). Our own agent's cwd we can't read is a failed scan, never "nothing here"."""
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except FileNotFoundError:
        return None
    except OSError:
        try:
            mine = os.stat(f"/proc/{pid}").st_uid == os.getuid()
        except OSError:
            return None  # gone
        if mine:
            raise
        return None


def etime_secs(t):
    """ps's etime ([[dd-]hh:]mm:ss) in seconds, else None."""
    days, _, rest = t.rpartition("-")
    try:
        parts = [int(x) for x in rest.split(":")]
        return (int(days) if days else 0) * 86400 + sum(v * 60 ** i for i, v in enumerate(reversed(parts)))
    except ValueError:
        return None


def _ps(fields):
    p = subprocess.run(["ps", "-axww", "-o", fields], capture_output=True, text=True, errors="replace", timeout=10)
    if p.returncode:
        raise OSError(f"ps exited {p.returncode}")
    return p.stdout.splitlines()


def _tty_names():
    """{device number: /dev/tty… path} for the terminals in /dev. ps's `tty=` column looks each process's name up
    itself, which costs ~0.25 s and runs one ps at a time across the system (a burst of N scans took N times as long);
    `tdev=` and one stat of /dev's few hundred tty entries per scan give the same names. Only tty* names, as `tty=`'s
    "ttys004" was: a console or a vanished pty is None (no out_at: at work)."""
    out: dict[int, str] = {}
    with os.scandir("/dev") as it:
        for e in it:
            if e.name.startswith("tty"):
                try:
                    st = e.stat()
                except OSError:
                    continue  # a pty closed mid-walk
                if S_ISCHR(st.st_mode):
                    out.setdefault(st.st_rdev, f"/dev/{e.name}")
    return out


def _tty_of(tdev, names):
    """ps's tdev ("16/4", major/minor; "??": none) as its /dev path, else None."""
    major, sep, minor = tdev.partition("/")
    if not (sep and major.isdigit() and minor.isdigit()):
        return None
    return names.get(os.makedev(int(major), int(minor)))


_CTL_KERN = 1
_KERN_ARGMAX = 8
_KERN_PROCARGS2 = 49
_PROC_PIDVNODEPATHINFO = 9
_PROC_PIDT_SHORTBSDINFO = 13
_VNODE_PATH_SIZE = 2352
_VNODE_CWD_OFF = 152
_MAXPATHLEN = 1024
_MAX_ARG_BUF = 1048576
_NODEV = 0xFFFFFFFF
_SZOMB = 5
_NATIVE_FAIL = object()
_MAC_NATIVE: tuple | None = None
_MAC_NATIVE_LOCK = threading.Lock()


class _ProcBsdShortInfo(ctypes.Structure):
    """XNU struct proc_bsdshortinfo (64 bytes, NO_CHECK_SAME_USER in proc_pidinfo)."""

    _fields_ = [
        ("pbsi_pid", ctypes.c_uint32),
        ("pbsi_ppid", ctypes.c_uint32),
        ("pbsi_pgid", ctypes.c_uint32),
        ("pbsi_status", ctypes.c_uint32),
        ("pbsi_comm", ctypes.c_char * 16),
        ("pbsi_flags", ctypes.c_uint32),
        ("pbsi_uid", ctypes.c_uint32),
        ("pbsi_gid", ctypes.c_uint32),
        ("pbsi_ruid", ctypes.c_uint32),
        ("pbsi_rgid", ctypes.c_uint32),
        ("pbsi_svuid", ctypes.c_uint32),
        ("pbsi_svgid", ctypes.c_uint32),
        ("pbsi_rfu", ctypes.c_uint32),
    ]


def _init_mac_native():
    global _MAC_NATIVE
    if sys.platform != "darwin":
        return None
    if _MAC_NATIVE is not None:
        return _MAC_NATIVE
    with _MAC_NATIVE_LOCK:
        if _MAC_NATIVE is not None:
            return _MAC_NATIVE
        from _gl.proc import _PROC_PIDTBSDINFO, _init_darwin_proc  # noqa: PLC0415

        _, bsd_cls = _init_darwin_proc()
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.proc_listallpids.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
        lib.sysctl.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
        ]
        lib.sysctl.restype = ctypes.c_int
        argmax = ctypes.c_int(0)
        sz = ctypes.c_size_t(ctypes.sizeof(argmax))
        mib = (ctypes.c_int * 2)(_CTL_KERN, _KERN_ARGMAX)
        buf_size = 262144
        if lib.sysctl(mib, 2, ctypes.byref(argmax), ctypes.byref(sz), None, 0) == 0 and argmax.value > 0:
            buf_size = max(65536, min(int(argmax.value), _MAX_ARG_BUF))
        _MAC_NATIVE = (lib, bsd_cls, _PROC_PIDTBSDINFO, buf_size)
        return _MAC_NATIVE


def _parse_procargs2(raw: bytes) -> tuple[str, list[str]]:
    if len(raw) < 4:
        return "", []
    argc = struct.unpack_from("=i", raw, 0)[0]
    end_exec = raw.find(b"\x00", 4)
    if end_exec < 0:
        return "", []
    exec_path = raw[4:end_exec].decode("utf-8", errors="replace")
    if argc <= 0:
        return exec_path, []
    i, n = end_exec, len(raw)
    while i < n and raw[i] == 0:
        i += 1
    argv: list[str] = []
    for _ in range(min(argc, 4096)):
        if i >= n:
            break
        j = raw.find(b"\x00", i)
        if j < 0:
            argv.append(raw[i:].decode("utf-8", errors="replace"))
            break
        argv.append(raw[i:j].decode("utf-8", errors="replace"))
        i = j + 1
    return exec_path, argv


def _fmt_etime(secs: int) -> str:
    up = max(0, secs)
    days, rem = divmod(up, 86400)
    hours, rem = divmod(rem, 3600)
    mins, sec = divmod(rem, 60)
    return f"{days}-{hours:02d}:{mins:02d}:{sec:02d}" if days else f"{hours:02d}:{mins:02d}:{sec:02d}"


def _mac_all_pids(lib) -> list[int]:
    n = lib.proc_listallpids(None, 0)
    if n <= 0:
        return []
    cap = max(n + 256, 2048)
    for _ in range(2):
        arr = (ctypes.c_int * cap)()
        got = lib.proc_listallpids(arr, ctypes.sizeof(arr))
        if got <= 0:
            return []
        if got < cap:
            return [arr[i] for i in range(got) if arr[i] > 0]
        cap *= 2
    return []


def _sysctl_procargs2(lib, mib, argbuf, buf_size: int, pid: int) -> tuple[bytes | None, int]:
    mib[2] = pid
    asz = ctypes.c_size_t(buf_size)
    ctypes.set_errno(0)
    if lib.sysctl(mib, 3, argbuf, ctypes.byref(asz), None, 0) == 0 and asz.value >= 4:
        return memoryview(argbuf)[:asz.value].tobytes(), 0
    err = ctypes.get_errno()
    if err == errno.ENOMEM and buf_size < _MAX_ARG_BUF:
        big = ctypes.create_string_buffer(_MAX_ARG_BUF)
        asz = ctypes.c_size_t(_MAX_ARG_BUF)
        ctypes.set_errno(0)
        if lib.sysctl(mib, 3, big, ctypes.byref(asz), None, 0) == 0 and asz.value >= 4:
            return memoryview(big)[:asz.value].tobytes(), 0
        err = ctypes.get_errno()
    return None, err


def _mac_proc_argv(lib, mib, argbuf, buf_size: int, pid: int, info, me: int) -> tuple[list[str], str] | None | object:
    uid = int(info.pbi_uid)
    name = (info.pbi_name or info.pbi_comm).decode("utf-8", errors="replace")
    if uid != me:
        return ([f"({name})"] if name else []), name
    if int(info.pbi_status) == _SZOMB or int(info.pbi_ruid) != uid or int(info.pbi_svuid) != uid:
        tag = f"({name})" if name else ""
        return ([tag] if tag else []), tag
    raw, err = _sysctl_procargs2(lib, mib, argbuf, buf_size, pid)
    if raw is None:
        return None if (err == errno.ESRCH or not _alive(pid)) else _NATIVE_FAIL
    exec_path, argv = _parse_procargs2(raw)
    if not argv:
        if not exec_path:
            return _NATIVE_FAIL
        argv = [exec_path]
    elif exec_path and APP_RE.search(exec_path) and not APP_RE.search(argv[0]):
        argv = [exec_path, *argv[1:]]
    return argv, " ".join(argv)


def _mac_proc_short(lib, pid: int, short, short_sz: int, me: int) -> tuple[int, str] | None | object:
    """Classify a live PID whose PROC_PIDTBSDINFO failed: None if gone, (ppid, comm) if other-UID, else _NATIVE_FAIL."""
    ctypes.set_errno(0)
    if lib.proc_pidinfo(pid, _PROC_PIDT_SHORTBSDINFO, 0, ctypes.byref(short), short_sz) != short_sz:
        return None if (ctypes.get_errno() == errno.ESRCH or not _alive(pid)) else _NATIVE_FAIL
    if int(short.pbsi_uid) == me:
        return _NATIVE_FAIL
    return int(short.pbsi_ppid), short.pbsi_comm.decode("utf-8", errors="replace")


def _read_mac_native():
    """Fast macOS process snapshot via libproc + sysctl(KERN_PROCARGS2) (~11 ms, zero `ps` forks)."""
    try:
        native = _init_mac_native()
        if native is None:
            return None
        lib, bsd_cls, bsd_flavor, buf_size = native
        all_pids = _mac_all_pids(lib)
        if not all_pids:
            return None
        ttys = _tty_names()
        info, short = bsd_cls(), _ProcBsdShortInfo()
        sz, short_sz = ctypes.sizeof(info), ctypes.sizeof(short)
        argbuf = ctypes.create_string_buffer(buf_size)
        mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, 0)
        me, now = os.getuid(), int(time.time())
        procs: dict[int, dict] = {}
        kids: dict[int, list[tuple[int, str, str]]] = {}
        pairs: list[tuple[int, int]] = []
        for pid in all_pids:
            ctypes.set_errno(0)
            if lib.proc_pidinfo(pid, bsd_flavor, 0, ctypes.byref(info), sz) != sz:
                if ctypes.get_errno() == errno.ESRCH or not _alive(pid):
                    continue
                other = _mac_proc_short(lib, pid, short, short_sz, me)
                if other is _NATIVE_FAIL:
                    return None
                if isinstance(other, tuple):
                    ppid, name = other
                    procs[pid] = {"ppid": ppid, "argv": [f"({name})"] if name else [], "start": None, "other": True, "tty": None}
                    kids.setdefault(ppid, []).append((pid, _fmt_etime(0), name))
                    pairs.append((pid, ppid))
                continue
            res = _mac_proc_argv(lib, mib, argbuf, buf_size, pid, info, me)
            if res is _NATIVE_FAIL:
                return None
            if not isinstance(res, tuple):
                continue
            argv, raw_args = res
            ppid, uid = int(info.pbi_ppid), int(info.pbi_uid)
            start = int(info.pbi_start_tvsec) or None
            tdev = int(info.e_tdev)
            procs[pid] = {"ppid": ppid, "argv": argv, "start": start, "other": uid != me,
                          "tty": None if tdev == _NODEV else ttys.get(tdev)}
            kids.setdefault(ppid, []).append((pid, _fmt_etime(now - start if start else 0), raw_args))
            pairs.append((pid, ppid))
        if os.getpid() not in procs:
            return None
        return procs, kids, pairs
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def _read_ps_mac_subproc():
    """Fallback macOS `ps` reader when libproc/sysctl is unavailable."""
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_args = ex.submit(_ps, "pid=,args=")
        f_stat = ex.submit(_ps, "pid=,ppid=,etime=,uid=,tdev=,comm=")
        args_lines, stat_lines = f_args.result(), f_stat.result()
    ttys = _tty_names()  # after ps: every terminal it listed is in /dev by now
    args = {int(p[0]): p[1] if len(p) > 1 else "" for line in args_lines if (p := line.strip().split(None, 1)) and p[0].isdigit()}
    procs: dict[int, dict] = {}
    kids: dict[int, list[tuple[int, str, str]]] = {}
    pairs: list[tuple[int, int]] = []
    now = int(time.time())
    me = str(os.getuid())
    for line in stat_lines:
        parts = line.split(None, 5)
        if len(parts) >= 5 and parts[0].isdigit() and parts[1].isdigit():
            pid, ppid = int(parts[0]), int(parts[1])
            comm, up = parts[5] if len(parts) > 5 else "", etime_secs(parts[2])
            raw_args = args.get(pid, "")
            rest = raw_args[len(comm):] if comm and raw_args.startswith(comm) else " ".join(raw_args.split()[1:])
            procs[pid] = {"ppid": ppid, "argv": [comm, *rest.split()] if comm else rest.split(),
                          "start": now - up if up is not None else None, "other": parts[3] != me,
                          "tty": _tty_of(parts[4], ttys)}
            kids.setdefault(ppid, []).append((pid, parts[2], raw_args or comm))
            pairs.append((pid, ppid))
    return procs, kids, pairs


def _read_ps_mac():
    """Build (procs, kids, pairs) on macOS via libproc+sysctl, falling back to `ps` if unavailable."""
    if (native := _read_mac_native()) is not None:
        return native
    return _read_ps_mac_subproc()


def _proc_mac():
    """ps has no NUL-split argv: the program is `comm` (its whole path, spaces and all: ~/Library/Application Support/…),
    the arguments are what follows it in `args`."""
    return _read_ps_mac()[0]


def _read_ps_kids():
    """Fallback ps reader for kids/pairs on non-Darwin platforms."""
    kids: dict[int, list[tuple[int, str, str]]] = {}
    pairs: list[tuple[int, int]] = []
    for line in _ps("pid=,ppid=,etime=,args="):
        if len(r := line.split(None, 3)) == 4 and r[0].isdigit() and r[1].isdigit():
            pid, ppid = int(r[0]), int(r[1])
            kids.setdefault(ppid, []).append((pid, r[2], r[3]))
            pairs.append((pid, ppid))
    return kids, pairs


def _read_ps_snapshot(mac: bool) -> dict:
    if mac:
        procs, kids, pairs = _read_ps_mac()
    else:
        procs = None
        kids, pairs = _read_ps_kids()
    return {"at": time.monotonic(), "procs": procs, "kids": kids, "pairs": pairs}


def ps_snapshot(fresh=False):
    """Short-TTL (~1s) unified process snapshot returning {procs, kids, pairs} so external, ade_basement._kids,
    and trees.ports share one ps pass in the same second."""
    mac = platform.system() == "Darwin"
    if (scope := _SCOPE.get()) is not None:
        with scope["ps_lock"]:
            if scope.get("ps_err") is not None:
                raise replay_ps_error(scope["ps_err"])
            if scope["ps"] is None:
                try:
                    scope["ps"] = _read_ps_snapshot(mac)
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    scope["ps_err"] = exc
                    raise
            return scope["ps"]
    use_cache = not fresh and TTL > 0
    with _PS_LOCK:
        now = time.monotonic()
        if use_cache and _PS_SNAP["at"] > 0 and (now - _PS_SNAP["at"]) < PS_SNAP_TTL and _PS_SNAP["kids"] is not None:
            if not mac or _PS_SNAP["procs"] is not None:
                return _PS_SNAP
        snap = _read_ps_snapshot(mac)
        _PS_SNAP.update(snap)
        return _PS_SNAP


def ps_kids(fresh=False):
    """Cached pid -> [(child_pid, etime, args)] from the unified short-TTL ps snapshot."""
    return ps_snapshot(fresh=fresh)["kids"]


def ps_pairs(fresh=False):
    """Cached [(pid, ppid)] list from the unified short-TTL ps snapshot."""
    return ps_snapshot(fresh=fresh)["pairs"]


def _cwds_mac_native(pids):
    """Fast macOS cwd lookup via proc_pidinfo(PROC_PIDVNODEPATHINFO) (~10 us/pid, zero `lsof` forks)."""
    try:
        native = _init_mac_native()
        if native is None:
            return None
        lib = native[0]
        buf = ctypes.create_string_buffer(_VNODE_PATH_SIZE)
        out: dict[int, str] = {}
        for pid in pids:
            if lib.proc_pidinfo(int(pid), _PROC_PIDVNODEPATHINFO, 0, buf, _VNODE_PATH_SIZE) == _VNODE_PATH_SIZE:
                raw = memoryview(buf)[_VNODE_CWD_OFF : _VNODE_CWD_OFF + _MAXPATHLEN].tobytes()
                nul = raw.find(b"\x00")
                path = raw[: nul if nul >= 0 else _MAXPATHLEN].decode("utf-8", errors="replace")
                if path.startswith("/"):
                    out[int(pid)] = path
        return out
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def _cwds_mac_lsof(pids):
    lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof"  # -b: never block on a hung mount
    p = subprocess.run([lsof, "-b", "-w", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, pids))],
                       capture_output=True, text=True, errors="replace", timeout=10)
    out, cur = {}, None
    for line in p.stdout.splitlines():
        if line[:1] == "p" and line[1:].isdigit():
            cur = int(line[1:])
            out[cur] = ""  # listed, but maybe no path (its folder was deleted): seen, not lost
        elif line[:1] == "n" and cur is not None:
            out[cur] = line[1:]
    return out


def _cwds_mac(pids):
    if not pids:
        return {}
    if (native := _cwds_mac_native(pids)) is not None:
        missing = [pid for pid in pids if pid not in native and _alive(pid)]
        if not missing:
            return native
        return {**native, **_cwds_mac_lsof(missing)}
    return _cwds_mac_lsof(pids)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False  # exited mid-scan: nothing to find
    except OSError:
        return True
    return True


def _tmux_roots():
    """{pane pid: its folder} for every pane on greenlight's tmux server: what descends from one, in that folder, is ours."""
    sock = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"
    try:
        p = subprocess.run([bins.find("tmux") or "tmux", "-L", sock, "list-panes", "-a", "-F", "#{pane_pid}\t#{pane_current_path}"],
                           capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return {}  # no tmux: nothing of ours runs
    if p.returncode and not re.search(r"no server running|error connecting|No such file", p.stderr):
        raise OSError(f"tmux list-panes exited {p.returncode}")  # can't tell ours from theirs: the scan failed
    return {int(k): v for k, _, v in (x.partition("\t") for x in p.stdout.splitlines()) if k.isdigit()}


def tmux_roots(fresh=False):
    """Cached short-TTL (~1s) wrapper around _tmux_roots() shared between external.scan() and trees.ports()."""
    if (scope := _SCOPE.get()) is not None:
        with scope["tmux_lock"]:
            if scope["tmux"] is None:
                scope["tmux"] = _tmux_roots()
            return dict(scope["tmux"])
    sock = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"
    use_cache = not fresh and TTL > 0
    with _TMUX_LOCK:
        now = time.monotonic()
        if use_cache and _TMUX_SNAP["roots"] is not None and _TMUX_SNAP["sock"] == sock and (now - _TMUX_SNAP["at"]) < PS_SNAP_TTL:
            return dict(_TMUX_SNAP["roots"])
        roots = _tmux_roots()
        _TMUX_SNAP.update(at=time.monotonic(), sock=sock, roots=roots)
        return dict(roots)


def _out_at(tty):
    """When the terminal last got output (its device's mtime, epoch s; Linux keeps it to 8 s), else None."""
    try:
        return int(os.stat(tty).st_mtime) if tty else None
    except OSError:
        return None


def quiet(agent, secs):
    """True when the agent's terminal printed nothing for secs: idle at its prompt (one at work redraws its spinner
    every second). Never for one with no terminal to read (an editor's, a pipe's, a failed check): that one is at work."""
    # ponytail: a headless run that prints nothing (`claude -p` in a terminal) looks idle; read its transcript's mtime if that bites
    return bool(agent.get("out_at")) and time.time() - agent["out_at"] > secs


def scan(procs=None, roots=None, cwd_of=None, *, fresh=False):
    """[{pid, agent, cwd, start[, out_at][, pane]}] for every agent process (start: when it began, epoch s; out_at:
    its terminal's last output, when it has one). One under a Greenlight
    pane carries that pane's folder as `pane`: by_worktree, the one way callers read this, keeps it only when it works in
    another worktree than its pane's. An
    agent another agent started counts on its own only in another folder (a claude's own children aren't another
    agent; a codex it runs in another worktree is). procs/roots/cwd_of: injected by tests."""
    mac = platform.system() == "Darwin"
    get_procs = (lambda: ps_snapshot(fresh=fresh)["procs"]) if mac else _proc_linux
    if procs is None and roots is None:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_procs = ex.submit(contextvars.copy_context().run, get_procs)
            f_roots = ex.submit(contextvars.copy_context().run, tmux_roots, fresh)
            procs, roots = f_procs.result(), f_roots.result()
    else:
        if procs is None:
            procs = get_procs()
        roots = tmux_roots(fresh=fresh) if roots is None else roots
    roots = roots if isinstance(roots, dict) else dict.fromkeys(roots)  # tests: a set, no folders

    def root_of(pid):
        seen = set()
        while pid and pid not in seen and pid in procs:
            if pid in roots:
                return pid
            seen.add(pid)
            pid = procs[pid]["ppid"]
        return pid if pid in roots else None

    # another user's agents: their cwd is closed to us (lsof, /proc), a known limit; they still count as parents
    found = {pid: a for pid, p in procs.items() if not p.get("other") and (a := agent_of(p["argv"]))}
    if cwd_of is None:
        cwds = _cwds_mac(list(found)) if mac else {pid: _cwd_linux(pid) for pid in found}
        cwd_of = cwds.get

    # Under a Greenlight pane, an agent of any kind (Greenlight launches opencode, gemini and pi too) carries its pane's
    # folder as `pane`: by_worktree drops it only when it works in the pane's own worktree; one working in another
    # (`cd ../B && codex`, a nested worktree) counts there. (A pane's opencode, gemini or pi has no pane state in
    # ade_basement.agent_type: the native engine's own limit, not passive coexistence's.)
    rooted = {pid: r for pid in found if (r := root_of(pid)) is not None}
    pane = {pid: roots[r] for pid, r in rooted.items() if roots[r]}
    every = dict(found)  # for the child-of-its-parent check below, before a pane of unknown folder drops its own
    found = {pid: k for pid, k in found.items() if not (pid in rooted and not roots[rooted[pid]])}  # a pane of unknown folder: ours
    top = {pid for pid in pane if procs[pid]["ppid"] == rooted[pid]}  # the pane's own agent: in the pane's folder
    if mac and (lost := [p for p in found if p not in top and cwd_of(p) is None and _alive(p)]):
        raise OSError(f"no cwd for {len(lost)} live agent(s)")  # lsof said nothing about a live agent that may be elsewhere
    out = []
    for pid in sorted(found):
        c, parent = cwd_of(pid), procs[pid]["ppid"]
        if c and not (parent in every and cwd_of(parent) == c):  # a child in its parent's folder is the parent's own
            out.append({"pid": pid, "agent": found[pid], "cwd": c, "start": procs[pid].get("start"),
                        **({"out_at": t} if (t := _out_at(procs[pid].get("tty"))) else {}),
                        **({"pane": pane[pid]} if pid in pane else {})})

    return out


_SCAN_FN = scan


def _diag_failed(e):
    """A failed scan holds every worktree: say why in the trail (diag.py errors), once per failure."""
    try:
        import diag
        diag.event("external", op="scan", err=type(e).__name__, msg_class=diag.classify(str(e)))
    except Exception:  # noqa: BLE001 - the trail must never break the scan's fallback
        pass


class Unknown(RuntimeError):
    """The process table couldn't be read: whether an agent runs anywhere is unknown."""


def agents(fresh=False, strict=False):
    """scan(), cached for TTL seconds. When the process table can't be read: [] (listing and dispatch carry on), or,
    strict, Unknown (cleanup: a deletion must not go ahead on a scan that failed)."""
    with _LOCK:
        now = time.time()
        if not fresh and _CACHE["val"] is not None and now - _CACHE["at"] < TTL:
            return _CACHE["val"]
        if now - _CACHE["failed"] < FAIL_BACKOFF:  # it just failed: don't pile on another 10 s ps/lsof per caller
            if strict:
                raise Unknown("recent scan failed")
            return []
        try:
            val = scan(fresh=fresh) if scan is _SCAN_FN else scan()
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            _CACHE.update(at=0.0, val=None, failed=time.time())  # never cached as "none"
            _diag_failed(e)
            if strict:
                raise Unknown(f"{type(e).__name__}") from e
            return []
        _CACHE.update(at=time.time(), val=val, failed=0.0)
        return val


def by_worktree_safe(paths):
    """by_worktree, failing closed: when the process table can't be read, every path counts as having an agent of
    unknown kind (a dispatch waits a tick rather than land in a live session)."""
    try:
        return by_worktree(paths, agents(strict=True))
    except Unknown:
        return {p.rstrip("/"): [{"pid": None, "agent": None, "cwd": p, "start": None}] for p in paths if p}


@functools.lru_cache(maxsize=4096)
def real(p):
    return os.path.realpath(p)  # cleanup asks once per candidate, over every worktree: resolve each path once


def by_worktree(paths, found=None):
    """{worktree path: [agent]} for the agents whose cwd is inside one of paths (the deepest one wins: a nested
    worktree owns its own agents)."""
    given = {real(p).rstrip("/") or "/": p.rstrip("/") for p in paths if p}  # an ADE's path may go through a symlink
    deep = sorted(given, key=len, reverse=True)
    out: dict = {}
    owner_of = lambda c: next((w for w in deep if c == w or c.startswith(w + "/")), None)  # noqa: E731
    for a in agents() if found is None else found:
        owner = owner_of(real(a["cwd"]))
        if owner and not (a.get("pane") and owner_of(real(a["pane"])) == owner):  # ours, in its own pane's worktree
            out.setdefault(given[owner], []).append(a)
    return out


if __name__ == "__main__":
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print((__doc__ or "").strip())
        sys.exit(0)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import diag
    diag.install("external")
    def own(r):  # in its pane's folder: Greenlight's own (by_worktree decides it exactly, against the worktree list)
        return "pane" in r and (r["cwd"] == r["pane"] or r["cwd"].startswith(r["pane"].rstrip("/") + "/"))
    rows = [r for r in agents(fresh=True) if "--all" in sys.argv or not own(r)]  # --all: Greenlight's own pane agents too
    if "--json" in sys.argv:
        print(json.dumps(rows, indent=1))
    else:
        for r in rows:
            print(f"{r['pid']:>7}  {r['agent']:9} {r['cwd']}")
