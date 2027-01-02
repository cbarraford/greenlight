#!/usr/bin/env python3
"""Remote & local try-out runner for Greenlight: executes diff-driven test gates, UI screenshots,
short fuzz soaks, and graded verification dossiers on a Mac server (e.g. `mini`) or locally.

    tryout.py doctor [--host HOST] [--json]                     check host health, RAM, disk, WindowServer, and tools
    tryout.py status [--host HOST] [--json]                     check slot lock state, mirrors, and disk usage
    tryout.py gc [--host HOST] [--max-age-hours 24] [--json]    prune stale mirrors, artifacts, and dead locks
    tryout.py plan [--cwd P] [--base REF] [--json]              classify diff, list required gates/tiers/scenarios
    tryout.py run [--cwd P] [--host HOST] [--tier auto|...]     run try-out gates, pull artifacts, optionally grade & record
                  [--base REF] [--fuzz] [--screenshots] [--compare-base] [--grade] [--record project#iid]

Stdlib only, Python 3.10+. Reuses SSH ControlMaster multiplexing and atomic slot locks so an 8 GB Mac mini
queues concurrent PRs cleanly instead of thrashing memory or filling disk.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import platform
import re
import shlex
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gl import repo_config, ssh_util, state_io  # noqa: E402
import diag  # noqa: E402
import lifestage  # noqa: E402
import trust  # noqa: E402
import tryout_worker  # noqa: E402
import verify_grade  # noqa: E402
import worktree_trust  # noqa: E402

WINDOWLESS_GATES = tryout_worker.WINDOWLESS_GATES
needs_window = tryout_worker.needs_window

_HOST_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}\Z")
REMOTE_PATH_EXPORT = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH; '
DEFAULT_REMOTE_ROOT = "~/.greenlight-tryout"
# The desktop belongs to the runner account, even when clients store mirrors under different roots.
REMOTE_GUI_DIR = DEFAULT_REMOTE_ROOT + "/locks/gui"
DEFAULT_MAX_SLOTS = 1
DEFAULT_MIN_FREE_GB = 5.0
DEFAULT_GC_HOURS = 24.0
DEFAULT_SLOT_WAIT_SECS = 600
GUI_WAIT_SECS = 30 * 60  # The single desktop serves CI first, then local suites in arrival order.
# Hang guards for nightly coverage UI suites (measured: core 759 s passing, >900 s / ~1080 s projected; _l1 227 s).
CI_UI_SECS = {"": 1500, "_l1": 600, "_palette": 300, "_relaunch": 300}
SYNC_EXCLUDES = (
    ".git", "DerivedData", ".build", "Pods", "node_modules", ".swiftpm", "Carthage",
    "*.xcresult", ".DS_Store", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    "target", "vendor", ".venv", "venv", ".gradle", ".terraform", "bin", "obj", "cmake-build-*",
)
# Mapping of gate name -> argv executed inside the checkout (no shell=True)
GATE_CMDS: dict[str, list[str]] = {
    "lint": ["make", "lint"],
    "test-py": ["make", "test-py"],
    "test-js": ["make", "test-js"],
    "test-webkit": ["make", "test-webkit"],
    "typecheck": ["make", "typecheck"],
    "test-swift": ["make", "test-swift"],
    "test-ui": ["make", "test-ui"],
    "test-ios": ["make", "test-ios"],
    "test-ios-push": ["python3", "tests/ios_fixture.py", "--preboot", "--only", "GreenlightUITests/Notifications"],
    "bughunt-fuzz": ["make", "bughunt"],
}
DEFAULT_GATE_SECS = 600
GATE_SECS = {
    # Successful slow-host runs took 522, 580, 533 and 596 seconds respectively.
    "typecheck": 800, "test-swift": 900, "test-webkit": 810, "test-ui": 900,
    "test-ios-push": 3900,  # the full Notifications class registers for a push token and restarts SpringBoard
    "test-ios": 3900,  # past ios.py's own limit on xcodebuild, so a stuck run still leaves its log
    "bughunt-fuzz": 1500,  # full UI fuzz runs take ~500-900 s; 600 s cut off passing runs
}
MAX_GATE_SECS = 4 * 3600  # the most a checkout can ask for one gate
IOS_WAIT_SECS = (GATE_SECS["test-ios"] + 300) * 3  # up to three whole suites (and their cleanup) ahead in its queue
UITEST_BUILD_SECS = 600
UITEST_START_SECS = 180
MAC_ONLY_GATES = frozenset({"typecheck", "test-swift", "test-ui", "test-ios", "test-ios-push", "test-webkit", "bughunt-fuzz", "macos-test", "macos-snap"})
PARALLEL_LOCAL_GATES = frozenset({"lint", "test-py", "test-js"})
CPU_REMOTE_GATES = frozenset({"typecheck", "test-swift"})
# A simulator needs no desktop, and a suite this long would starve the pre-push typecheck of the CPU slot.
IOS_REMOTE_GATES = tryout_worker.IOS_GATES
# Gates that drive the real app on the desktop. test-webkit is headless Playwright: it needs a Mac, not the desktop.
GUI_REMOTE_GATES = tryout_worker.GUI_GATES
GATE_CACHE_PRUNE_DAYS = 14
# Tuple keys list the shards of one suite: they stand in for its gate only when every shard is green.
CI_CHECK_GATE_MAP: dict[str | tuple[str, ...], tuple[str, ...]] = {
    ("iphone (pair-and-answer)", "iphone (board)", "iphone (chief)", "iphone (live)", "iphone (remaining)", "iphone (widgets)"): ("test-ios-ci",),
    "python-and-lint": ("lint", "test-py"),
    "js-playwright (chromium)": ("test-js",),
    "js-playwright (webkit)": ("test-webkit",),
    "macos-swift": ("typecheck", "test-swift", "test-ui"),
    "macos-swift (native-ui)": ("test-ui",),
    ("macos-swift (native-ui-floors)", "macos-swift (native-ui-settings)", "macos-swift (native-ui-multi)"): ("test-ui",),
    "macos-swift (swift)": ("typecheck", "test-swift"),
}


def default_local_max_slots() -> int:
    """Default local tryout slot count: 1 on macOS, up to 4 on multi-core non-macOS hosts."""
    if sys.platform == "darwin":
        return DEFAULT_MAX_SLOTS
    return min(4, max(1, (os.cpu_count() or 4) // 8))


def gl_home() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def tryout_root() -> Path:
    return gl_home() / "tryout"


def _is_this_machine(host: str) -> bool:
    import macos_app  # one definition: names, addresses and SSH aliases that point back here

    return macos_app.is_this_machine(host)


def configured_hosts(cfg: dict[str, Any]) -> list[str]:
    """Ordered, deduplicated remote hosts from config (`tryout.host`, `tryout.hosts`, and fresh pull workers)."""
    raw_list: list[str] = []
    primary = str(cfg.get("host") or "").strip()
    if primary:
        raw_list.append(primary)
    extra = cfg.get("hosts")
    if isinstance(extra, list):
        raw_list.extend(str(item).strip() for item in extra if str(item).strip())
    if cfg.get("allow_workers", True):
        raw_list.extend(tryout_worker.discover_workers(tryout_root()))
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw_list:
        h = validate_host(entry)
        if h != "local" and h not in seen:
            seen.add(h)
            out.append(h)
    return out


def _resolve_host(host: str, cfg: dict[str, Any], needs_mac: bool) -> str:
    if host:
        chosen = validate_host(host)
    elif needs_mac:
        hosts = [h for h in configured_hosts(cfg) if not tryout_worker.is_worker_host(h)]
        chosen = hosts[0] if hosts else "local"
    else:
        chosen = "local"
    return "local" if chosen != "local" and not tryout_worker.is_worker_host(chosen) and _is_this_machine(chosen) else chosen


def host_max_slots(cfg: dict[str, Any], host: str, pool: str = "") -> int:
    """How many jobs of one kind `host` runs at once: its own `tryout.host_slots` entry, else `tryout.max_slots`. A Mac has one desktop."""
    if pool == "gui":
        return 1
    per_host = cfg.get("host_slots")
    own = tryout_worker.safe_int(per_host.get(host)) if isinstance(per_host, dict) else 0
    return own if own > 0 else int(cfg.get("max_slots") or DEFAULT_MAX_SLOTS)


def host_heavy_slots(cfg: dict[str, Any], host: str) -> int:
    slots = cfg.get("heavy_slots")
    if not isinstance(slots, dict):
        return 0
    if host == "local" and host not in slots:
        host = next((h for h in slots if not tryout_worker.is_worker_host(h) and _is_this_machine(h)), host)
    return max(0, tryout_worker.safe_int(slots.get(host)))


def _small_mac_slots() -> int:
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            size = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=3))
            return int(0 < size <= 8 * (1 << 30))
    return 0


def validate_host(host: str) -> str:
    h = (host or "").strip()
    if h in ("", "local"):
        return "local"
    if tryout_worker.is_worker_host(h):
        return f"{tryout_worker.WORKER_PREFIX}{tryout_worker.worker_id_of(h)}"
    if h.startswith("-") or not _HOST_RE.fullmatch(h):
        raise ValueError(f"invalid tryout SSH host: {host!r}")
    return h


# Keys a repo's .greenlight-tryout.json may supply as defaults (never SSH/host/pool/CI-reuse policy).
REPO_CONFIG_KEYS = frozenset({"gate_secs", "min_free_gb", "slot_wait_secs"})


def _repo_tryout_path(root: Path) -> Path | None:
    """Return `.greenlight-tryout.json` for `root`, skipping untrusted PR/review checkouts.

    An untrusted linked worktree falls back to its trusted main checkout's `.greenlight-tryout.json`;
    an untrusted standalone/main checkout supplies no repo tryout config at all.
    """
    cand = root / ".greenlight-tryout.json"
    if not os.path.lexists(cand) and not (root / ".git").is_file():
        return None
    if not worktree_trust.is_untrusted_checkout(str(root)):
        return cand if os.path.lexists(cand) else None
    main = trust.main_of(root)
    if not main:
        return None
    main_p = Path(main)
    if main_p == root or worktree_trust.is_untrusted_checkout(str(main_p)):
        return None
    main_cand = main_p / ".greenlight-tryout.json"
    return main_cand if os.path.lexists(main_cand) else None


def _sanitize_gate_secs(raw: Any) -> dict[str, int]:
    """Keep positive int gate timeouts clamped to MAX_GATE_SECS."""
    if not isinstance(raw, dict):
        return {}
    return {
        k: min(v, MAX_GATE_SECS)
        for k, v in raw.items()
        if isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool) and v > 0
    }


def _read_repo_tryout_config(root: Path) -> dict[str, Any]:
    """Read validated allowlisted keys from a repo's `.greenlight-tryout.json` (no symlinks/FIFOs, <= 16 KiB)."""
    path = _repo_tryout_path(root)
    if path is None or path.is_symlink():
        return {}
    _, data, err = repo_config.open_regular_bytes(path, repo_config.CAP)
    if err or data is None:
        return {}
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    if not isinstance(raw, dict) or repo_config.too_deep(raw):
        return {}
    allowed = {k: v for k, v in raw.items() if k in REPO_CONFIG_KEYS}
    out: dict[str, Any] = {}
    clean_gates = _sanitize_gate_secs(allowed.get("gate_secs"))
    if clean_gates:
        out["gate_secs"] = clean_gates
    min_free = allowed.get("min_free_gb")
    if (
        isinstance(min_free, int | float)
        and not isinstance(min_free, bool)
        and (isinstance(min_free, int) or math.isfinite(min_free))
        and 0 < min_free <= 1024
    ):
        out["min_free_gb"] = float(min_free)
    slot_wait = allowed.get("slot_wait_secs")
    if isinstance(slot_wait, int) and not isinstance(slot_wait, bool) and 1 <= slot_wait <= MAX_GATE_SECS:
        out["slot_wait_secs"] = slot_wait
    return out


def _effective_gate_secs(cfg: dict[str, Any]) -> dict[str, int]:
    """Validated per-gate timeouts derived from `cfg` for forwarding to remote/worker execution."""
    return {
        k: eff
        for k in _sanitize_gate_secs(cfg.get("gate_secs"))
        if (eff := gate_secs(cfg, k)) > 0
    }


def _parse_env_gate_secs() -> dict[str, int] | None:
    """Parse `GREENLIGHT_TRYOUT_GATE_SECS` when forwarded from a trusted host (fail closed to `{}` if malformed)."""
    if "GREENLIGHT_TRYOUT_GATE_SECS" not in os.environ:
        return None
    try:
        parsed = json.loads(os.environ["GREENLIGHT_TRYOUT_GATE_SECS"])
    except (ValueError, RecursionError):
        return {}
    return _sanitize_gate_secs(parsed)


def load_config(cwd: str | Path = ".", *, strict: bool = False) -> dict[str, Any]:
    """Merged tryout config: built-ins < repo `.greenlight-tryout.json` (allowlisted keys only) <
    `$GREENLIGHT_HOME/config.json['tryout']` < env (`GREENLIGHT_TRYOUT_HOST`)."""
    cfg: dict[str, Any] = {
        "host": "",
        "hosts": [],
        "windowless_hosts": [],  # any of the hosts above with no desktop to open the app on
        "allow_workers": True,
        "remote_root": DEFAULT_REMOTE_ROOT,
        "max_slots": DEFAULT_MAX_SLOTS,
        "host_slots": {},
        "local_max_slots": default_local_max_slots(),
        "min_free_gb": DEFAULT_MIN_FREE_GB,
        "gc_hours": DEFAULT_GC_HOURS,
        "reuse_ci": True,
        "fail_fast": True,
        "split_pools": True,
        "ci_check_map": {},
    }
    cfg.update(_read_repo_tryout_config(Path(cwd).resolve()))
    try:
        raw = json.loads((gl_home() / "config.json").read_text())
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError):
        if strict:
            raise
        raw = None
    sec = raw.get("tryout") if isinstance(raw, dict) else None
    if strict and (not isinstance(raw, dict) or ("tryout" in raw and not isinstance(sec, dict))):
        raise ValueError("invalid tryout configuration")
    if isinstance(sec, dict):
        repo_gates = cfg.get("gate_secs")
        user_gates = sec.get("gate_secs")
        cfg.update({k: v for k, v in sec.items() if v is not None})
        if isinstance(repo_gates, dict) and isinstance(user_gates, dict):
            cfg["gate_secs"] = {**repo_gates, **user_gates}
    if strict and (not isinstance(cfg["host"], str) or not isinstance(cfg["hosts"], list)
                   or any(not isinstance(h, str) for h in cfg["hosts"])):
        raise ValueError("expected tryout.host to be a string and tryout.hosts a list of strings")
    env_host = os.environ.get("GREENLIGHT_TRYOUT_HOST", "").strip()
    if env_host:
        cfg["host"] = env_host
    return cfg


def gate_secs(cfg: dict[str, Any], gate: str) -> int:
    """A gate's own limit (0: the runner's default). A checkout whose suite needs longer says so in its .greenlight-tryout.json:
    {"gate_secs": {"test-ios": 11100}}. It can't ask for less than the default, nor for more than MAX_GATE_SECS."""
    asked, default = cfg.get("gate_secs"), GATE_SECS.get(gate, 0)
    secs = asked.get(gate) if isinstance(asked, dict) else None
    if not isinstance(secs, int) or isinstance(secs, bool) or secs <= (default or DEFAULT_GATE_SECS):
        return default
    return min(secs, MAX_GATE_SECS)


def ios_queue_secs(cfg: dict[str, Any]) -> int:
    """Up to three whole suites (and their cleanup) ahead in its queue, each as long as this checkout's."""
    return max(IOS_WAIT_SECS, (gate_secs(cfg, "test-ios") + 300) * 3)


def workspace_slug(ws_path: str | Path) -> str:
    """Tryout's own slug (names its remote and output folders): not apple_common's, on purpose, so those names stay put."""
    p = Path(os.path.realpath(str(ws_path)))
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", p.name).strip("-")[:32] or "ws"
    h = hashlib.sha1(str(p).encode()).hexdigest()[:8]
    return f"{base}-{h}"


def _git_head(cwd: str | Path) -> str:
    p = subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=15)
    return p.stdout.strip() if p.returncode == 0 else ""


def _ssh_dir() -> Path:
    d = tryout_root() / "ssh"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def _control_path(host: str) -> Path:
    return ssh_util.control_path(_ssh_dir(), "tryout", host)


def _ssh_base(host: str) -> list[str]:
    h = validate_host(host)
    if h == "local":
        raise ValueError("_ssh_base requires a remote host")
    return ssh_util.ssh_base(h, control_sock=_control_path(h), context="tryout")


def _ssh_run(host: str, remote_cmd: str, timeout: int = 300, input_bytes: bytes | None = None,
             stdin: int | None = None) -> subprocess.CompletedProcess[bytes]:
    h = validate_host(host)
    if h == "local":
        raise ValueError("_ssh_base requires a remote host")
    return ssh_util.ssh_run(h, remote_cmd, control_sock=_control_path(h), timeout=timeout, input_bytes=input_bytes,
                            stdin=stdin, context="tryout")


def _remote_shell_path(expr: str) -> str:
    return ssh_util.remote_shell_path(expr)


# ---- Atomic slot locking (queues concurrent jobs on an 8 GB Mac mini) ----

def gui_waiters(folder: Path) -> list[dict[str, Any]]:
    waiting: list[dict[str, Any]] = []
    for ticket in sorted(folder.glob("wait-*.json")):
        meta = state_io.read_json(ticket, {})
        if not isinstance(meta, dict) or not isinstance(meta.get("pid"), int):
            continue
        if not state_io.pid_alive(meta["pid"]):
            ticket.unlink(missing_ok=True)
            continue
        waiting.append(meta)
    # CI goes ahead of every tryout: a merge waits on the desktop, a tryout's agent can wait one more suite.
    waiting.sort(key=lambda w: (not w.get("first"), w.get("number", 0)))
    return [{**w, "position": i} for i, w in enumerate(waiting, 1)]


@contextlib.contextmanager
def _gui_slot(folder: Path, label: str, wait: float, first: bool = False, cancel_event: threading.Event | None = None, slots: int = 1):
    folder.mkdir(parents=True, exist_ok=True)
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError(f"{folder.name} slot wait cancelled")
    deadline = time.monotonic() + wait
    slot = folder / "slot-1.lock"
    with state_io.file_lock(folder / "queue.lock"):
        waiting = gui_waiters(folder)
        active = state_io.read_json(slot / "meta.json", {})
        if label and (any(w["label"] == label for w in waiting)
                      or (active.get("label") == label and state_io.pid_alive(active.get("pid", 0)))):
            raise TimeoutError(f"duplicate {folder.name} reservation")
        number = max([time.time_ns()] + [w["number"] + 1 for w in waiting if isinstance(w.get("number"), int)])
        ticket = folder / f"wait-{number:020}.json"
        state_io.write_json_atomic(ticket, {"number": number, "pid": os.getpid(), "label": label, **({"first": True} if first else {})})
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise TimeoutError(f"{folder.name} slot wait cancelled")
            queue = gui_waiters(folder)
            if queue and queue[0]["number"] == number:
                for index in range(1, slots + 1):
                    slot = folder / f"slot-{index}.lock"
                    with state_io.try_acquire_slot_dir(slot, label=label) as held:
                        if held:
                            ticket.unlink(missing_ok=True)
                            yield slot
                            return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{folder.name} slot busy")
            if cancel_event is not None:
                if cancel_event.wait(min(remaining, 0.25)):
                    raise TimeoutError(f"{folder.name} slot wait cancelled")
            else:
                time.sleep(min(remaining, 1))
    finally:
        ticket.unlink(missing_ok=True)


@contextlib.contextmanager
def acquire_slot(
    lock_dir: Path, max_slots: int = DEFAULT_MAX_SLOTS, wait_secs: float = DEFAULT_SLOT_WAIT_SECS,
    label: str = "", first: bool = False, cancel_event: threading.Event | None = None,
):
    """Acquire one of `max_slots` atomic lock directories, reclaiming dead PIDs automatically.

    The desktop and the iPhone slot are first come, first served; `first` (the desktop only) queues ahead of every
    waiter without it, and the slot's holder still finishes."""
    stack = contextlib.ExitStack()
    try:  # only the wait is "busy": a TimeoutError from the caller's body passes through as itself
        if lock_dir.name in ("gui", "ios"):
            held = stack.enter_context(_gui_slot(lock_dir, label, wait_secs, first and lock_dir.name == "gui", cancel_event=cancel_event))
        else:
            held = stack.enter_context(state_io.acquire_slot(lock_dir, max_slots=max_slots, wait_secs=wait_secs, label=label, cancel_event=cancel_event))
    except TimeoutError as e:
        raise TimeoutError(f"all {max_slots} tryout slot(s) busy in {lock_dir} after {wait_secs}s") from e
    with stack:
        yield held


def _reclaim_if_dead(slot_dir: Path) -> bool:
    return state_io.reclaim_slot_if_dead(slot_dir)


# ---- Local host inspection, GC, and gate execution ----

def local_doctor(min_free_gb: float = DEFAULT_MIN_FREE_GB, root_dir: Path | None = None) -> dict[str, Any]:
    """Inspect this machine's readiness to run try-out gates and UI tests."""
    root = root_dir or Path(DEFAULT_REMOTE_ROOT).expanduser()
    usage = shutil.disk_usage(str(root if root.exists() else Path.home()))
    free_gb = round(usage.free / (1 << 30), 2)
    is_mac = sys.platform == "darwin"
    tools = {}
    for name in ("swiftc", "xcodebuild", "node", "uv", "python3", "git", "tmux", "claude", "codex", "caffeinate"):
        tools[name] = shutil.which(name) or ""
    ram_gb: float | None = None
    ws_active: bool | None = None
    if is_mac:
        p = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5)
        if p.returncode == 0 and p.stdout.strip().isdigit():
            ram_gb = round(int(p.stdout.strip()) / (1 << 30), 2)
        ps = subprocess.run(["pgrep", "-x", "WindowServer"], capture_output=True, text=True, timeout=5)
        ws_active = ps.returncode == 0
    disk_ok = free_gb >= min_free_gb
    mac_ready = (not is_mac) or (bool(tools["swiftc"]) and bool(ws_active))
    ok = disk_ok and bool(tools["python3"]) and bool(tools["git"]) and mac_ready
    return {
        "ok": ok,
        "os": platform.system(),
        "arch": platform.machine(),
        "ram_gb": ram_gb,
        "cpus": os.cpu_count() or 1,
        "free_gb": free_gb,
        "min_free_gb": min_free_gb,
        "disk_ok": disk_ok,
        "window_server": ws_active,
        "tools": {k: bool(v) for k, v in tools.items()},
        "status": local_status(root),
    }


def _dir_size_mb(p: Path) -> float:
    total = 0
    if not p.exists():
        return 0.0
    for dp, _, names in os.walk(p):
        for n in names:
            with contextlib.suppress(OSError):
                total += (Path(dp) / n).stat().st_size
    return round(total / (1 << 20), 2)


def _scan_lock_dirs(locks: Path, gui: Path | None = None) -> list[tuple[str, Path]]:
    """Return (pool_name, slot_dir) pairs across flat `locks/` and split `locks/{cpu,ios,gui}/` pools (gui: the shared desktop's)."""
    out: list[tuple[str, Path]] = []
    for pool, base in (("", locks), ("cpu", locks / "cpu"), ("ios", locks / "ios"), ("gui", gui or locks / "gui")):
        if base.is_dir():
            out.extend((pool, d) for d in sorted(base.glob("slot-*.lock")))
    return out


def local_status(root_dir: Path | None = None, gui: Path | None = None) -> dict[str, Any]:
    """Inspect local/remote tryout root: active slots (flat + cpu/ios/gui pools), mirror count, and disk usage.
    gui: the desktop's lock folder when the root is a custom one, which never holds it."""
    root = root_dir or Path(DEFAULT_REMOTE_ROOT).expanduser()
    locks = root / "locks"
    gui = gui or locks / "gui"
    active: list[dict[str, Any]] = []
    pools: dict[str, list[dict[str, Any]]] = {"cpu": [], "ios": [], "gui": []}
    for pool, d in _scan_lock_dirs(locks, gui):
        if _reclaim_if_dead(d):
            continue
        try:
            meta = json.loads((d / "meta.json").read_text())
        except (OSError, ValueError):
            meta = {}
        entry = {"slot": f"{pool}/{d.name}" if pool else d.name, **({"pool": pool} if pool else {}), **meta}
        active.append(entry)
        if pool in pools:
            pools[pool].append(entry)
    mirrors = sorted(p.name for p in (root / "mirrors").iterdir() if p.is_dir()) if (root / "mirrors").is_dir() else []
    usage = shutil.disk_usage(str(root if root.exists() else Path.home()))
    return {
        "root": str(root),
        "busy": bool(active),
        "active_slots": active,
        "gui_queue": gui_waiters(gui),
        "pools": pools,
        "mirrors": mirrors,
        "usage_mb": _dir_size_mb(root),
        "free_gb": round(usage.free / (1 << 30), 2),
    }


def local_gc(
    root_dir: Path | None = None,
    max_age_hours: float = DEFAULT_GC_HOURS,
    *,
    uitest_tmp_root: Path | None = None,
) -> dict[str, Any]:
    """Prune stale mirrors, old run outputs, dead slot locks under `root_dir`, and stale `gl-uitest-*` tempdirs."""
    root = root_dir or Path(DEFAULT_REMOTE_ROOT).expanduser()
    cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
    removed: list[str] = []
    reclaimed_dead = 0
    for _, d in _scan_lock_dirs(root / "locks"):
        if _reclaim_if_dead(d):
            reclaimed_dead += 1
    for sub in ("mirrors", "runs", "base-shots"):
        base = root / sub
        if not base.is_dir():
            continue
        for entry in list(base.iterdir()):
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True) if entry.is_dir() else entry.unlink(missing_ok=True)
                    removed.append(f"{sub}/{entry.name}")
            except OSError:
                continue
    with contextlib.suppress(OSError):
        import uitest  # noqa: PLC0415

        pruned_uitest = uitest.prune_stale_uitest_roots(
            tmp_root=uitest_tmp_root,
            max_age_secs=max(0.0, max_age_hours) * 3600.0,
        )
        removed.extend(f"tmp/{name}" for name in pruned_uitest)
    usage = shutil.disk_usage(str(root if root.exists() else Path.home()))
    return {"ok": True, "removed": removed, "reclaimed_locks": reclaimed_dead, "free_gb": round(usage.free / (1 << 30), 2)}


def _read_tail_file(fh: Any, max_bytes: int = 65536) -> str:
    try:
        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - max_bytes))
        return fh.read().decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return ""


def _stop_group(p: subprocess.Popen) -> None:
    # SIGTERM first: the runner stops its jobs and says where each was, node closes its browsers (Playwright runs
    # them in groups of their own, which a SIGKILL of this group never reaches); SIGKILL what's left after 5 s
    from run_py_tests import _stop_group as stop

    stop(p)


def _run_proc_with_cancel(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    cancel_event: threading.Event,
    t0: float | None = None,
    tail_bytes: int | None = None,
) -> tuple[int, str, str, bool, bool]:
    """Run `cmd` in its own process group with polling cancellation and optional bounded tail reads.

    Redirect to temp files instead of PIPE so >64KB output never deadlocks while polling, and post-kill wait
    stays bounded. Returns `(rc, stdout, stderr, timed_out, aborted)`.
    """
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        p = subprocess.Popen(cmd, cwd=str(cwd), stdout=out_f, stderr=err_f, env=env, start_new_session=True)
        base_t = time.monotonic() if t0 is None else t0
        deadline = (base_t + max(1, timeout)) if timeout is not None else None
        aborted = False
        timed_out = False
        while p.poll() is None:
            if cancel_event.is_set():
                aborted = True
                _stop_group(p)
                break
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                _stop_group(p)
                break
            cancel_event.wait(0.05)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=5)
        if aborted:
            return 130, "", "", False, True
        if tail_bytes is not None:
            out_s = _read_tail_file(out_f, max_bytes=tail_bytes)
            err_s = _read_tail_file(err_f, max_bytes=tail_bytes)
            if timed_out:
                for file in (out_f, err_f):
                    file.seek(0)
                    for line in file:
                        if verify_grade.TEST_FAILURE.search(line.decode(errors="replace")):
                            out_s = line[:512].decode(errors="replace") + "\n" + out_s
                            break
        else:
            out_f.seek(0)
            err_f.seek(0)
            out_s = out_f.read().decode("utf-8", errors="replace")
            err_s = err_f.read().decode("utf-8", errors="replace")
        rc = p.returncode if p.returncode is not None else (124 if timed_out else -1)
        return rc, out_s, err_s, timed_out, False


def _run_gate_cancellable(cwd: Path, name: str, argv: list[str], env: dict[str, str],
                          timeout: int, cancel_event: threading.Event, t0: float) -> dict[str, Any]:
    if cancel_event.is_set():
        return {"name": name, "ok": False, "rc": 130, "secs": 0.0, "aborted": True, "detail": "aborted (fail-fast)"}
    try:
        rc, out_txt, err_txt, timed_out, aborted = _run_proc_with_cancel(
            argv, cwd=cwd, env=env, timeout=timeout, cancel_event=cancel_event, t0=t0, tail_bytes=65536,
        )
    except OSError as e:
        return {"name": name, "ok": False, "rc": 127, "secs": round(time.monotonic() - t0, 2), "detail": str(e)[:240]}
    secs = round(time.monotonic() - t0, 2)
    if aborted:
        return {"name": name, "ok": False, "rc": 130, "secs": secs, "aborted": True, "detail": "aborted (fail-fast)"}
    return _gate_result(name, rc, secs, out_txt, err_txt, timed_out, timeout)


def _ios_json_failed_tests(out: str) -> list[str]:
    """Extract failing test names from `tests/ios_fixture.py`'s JSON summary on stdout, if present."""
    start = re.search(r"(?m)^\{", out or "")
    if not start:
        return []
    try:
        parsed, _ = json.JSONDecoder().raw_decode(out, start.start())
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    raw_tests = parsed.get("tests")
    failures = raw_tests.get("failures") if isinstance(raw_tests, dict) else None
    if not isinstance(failures, list):
        return []
    names: list[str] = []
    for item in failures:
        if isinstance(item, dict) and (t := str(item.get("test") or "").strip()) and t not in names:
            names.append(t)
    return names[:10]


def _gate_result(name, rc, secs, out, err, timed_out, timeout):
    tail = "\n".join((err or out or "").strip().splitlines()[-8:])
    result = {"name": name, "ok": rc == 0 and not timed_out, "rc": rc, "secs": secs,
              "detail": "ok" if not rc else tail[-240:] or f"exit {rc}"}
    if timed_out:
        result.update(rc=124, timed_out=True, detail=f"timed out after {timeout}s\n{tail[-200:]}")
    if not result["ok"]:
        failure = verify_grade.TEST_FAILURE.search(out) or verify_grade.TEST_FAILURE.search(err)
        if failure:
            result.update(test_failed=True, detail=failure.string[failure.start():][:240].strip())
        if name in IOS_REMOTE_GATES and (failed_tests := _ios_json_failed_tests(out)):  # its names, whatever words the first failure has
            result.update(test_failed=True, failed_tests=failed_tests, detail=f"{', '.join(failed_tests[:6])}: {result['detail']}"[:240])
    return result


def _run_gate_cmd(
    cwd: Path, name: str, argv: list[str], timeout: int = DEFAULT_GATE_SECS,
    cancel_event: threading.Event | None = None, extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    env = dict(os.environ)
    env["PATH"] = f"{Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
    if not shutil.which("uv", path=env["PATH"]):
        env["PY"] = sys.executable
    if extra_env:
        env.update(extra_env)
    if cancel_event is not None:
        return _run_gate_cancellable(cwd, name, argv, env, timeout, cancel_event, t0)
    from run_py_tests import run_in_group  # a timed-out gate takes its whole tree (runner, browsers) with it

    try:
        rc, out, err, timed_out = run_in_group(argv, timeout=timeout, cwd=str(cwd), env=env)
        secs = round(time.monotonic() - t0, 2)
        return _gate_result(name, rc, secs, out, err, timed_out, timeout)
    except OSError as e:
        return {"name": name, "ok": False, "rc": 127, "secs": round(time.monotonic() - t0, 2), "detail": str(e)[:240]}


def _swift_gate_env(bin_dir: Path, slot_dir: Path, gate_list: list[str], want_screenshots: bool) -> dict[str, str]:
    """Warm persistent per-pool Swift module cache and per-run UITEST_BINARY outside out_dir (only when a producer gate runs)."""
    swift_gates = {"typecheck", "test-swift", "test-ui"}
    if sys.platform != "darwin" or not (want_screenshots or any(g in swift_gates for g in gate_list)):
        return {}
    cache_root = slot_dir.parent / "swift-module-cache" / (slot_dir.name or "default")
    env: dict[str, str] = {"GREENLIGHT_SWIFT_MODULE_CACHE": str(cache_root)}
    has_producer = "typecheck" in gate_list or "test-swift" in gate_list
    needs_bin = want_screenshots or "test-swift" in gate_list or "test-ui" in gate_list
    if has_producer and needs_bin:
        env["UITEST_BINARY"] = str(bin_dir / "Greenlight-test")
    if "typecheck" in gate_list and "UITEST_BINARY" in env:
        env["GREENLIGHT_SWIFT_EMIT_BIN"] = "1"
    return env


def _finite_budget(budget_secs: float | None) -> float | None:
    if budget_secs is None:
        return None
    val = float(budget_secs)
    return val if math.isfinite(val) else None


def _cancelled(ev: threading.Event | None) -> bool:
    return ev is not None and ev.is_set()


def _run_group_with_cancel(
    cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None,
    timeout: int | None = None, cancel_event: threading.Event | None = None,
) -> tuple[int, str, str, bool, bool]:
    """Run `cmd` in its own process group; returns `(rc, stdout, stderr, timed_out, cancelled)`."""
    if _cancelled(cancel_event):
        return 130, "", "", False, True
    if cancel_event is None:
        from run_py_tests import run_in_group

        rc, out, err, timed_out = run_in_group(cmd, timeout=timeout, cwd=str(cwd), env=env)
        return rc, out, err, timed_out, False
    return _run_proc_with_cancel(cmd, cwd=cwd, env=env, timeout=timeout, cancel_event=cancel_event)


def _run_shot_cmd(
    cmd: list[str], cwd: Path, deadline: float | None, default_to: int,
    cancel_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str] | None:
    if _cancelled(cancel_event):
        return None
    to = _remaining_timeout(deadline, default_to)
    if to is not None and to <= 0:
        return None
    if cancel_event is None:
        return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=to)
    rc, out_s, err_s, timed_out, aborted = _run_group_with_cancel(cmd, cwd=cwd, timeout=to, cancel_event=cancel_event)
    if aborted:
        return None
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, to or 0)
    return subprocess.CompletedProcess(cmd, rc, out_s, err_s)


# Center has its first snapshot. `ui` is dashboard.html's top-level const, never window.ui (a ReferenceError before the
# page loads is a failed eval: the wait goes on).
CENTER_SNAP_JS = "Boolean(ui.snap)"
# brand/DESIGN.md §13's dashboard matrix: (theme, Increase Contrast, width, height), all with the chat pane out: the
# page fills the window then, so a shot's width is the page's (beside the chat, a 900 window's page is ~580).
SHOT_MATRIX = (
    ("light", False, 1280, 820), ("dark", False, 1280, 820), ("light", True, 1280, 820), ("dark", True, 1280, 820),
    ("light", False, 900, 820), ("dark", False, 900, 820), ("light", False, 480, 760), ("dark", False, 480, 760),
)


def _shot_state_js(theme: str, contrast: bool) -> str:
    """Set one shot's whole look on the dashboard: its theme and, for an Increase Contrast shot, the page's own
    `prefers-contrast: more` token rules copied out of their media query (JS can't flip the system setting); any
    earlier shot's copy is removed first. Returns how many contrast rules it applied, or -1 for a plain shot on a Mac
    with Increase Contrast on (the page's own rules apply then: it would be a contrast shot)."""
    return (
        "(() => { const r = document.documentElement; "
        "for (const p of [...r.style]) if (p.startsWith('--mc-')) r.style.removeProperty(p); "
        f"r.dataset.appearance = {json.dumps(theme)}; "
        "document.getElementById('gl-shot-contrast')?.remove(); "
        f"if (!{json.dumps(contrast)}) return matchMedia('(prefers-contrast: more)').matches ? -1 : 0; "
        "const css = []; "
        "for (const s of document.styleSheets) for (const m of s.cssRules) "
        "if (m.media && /prefers-contrast:\\s*more/.test(m.media.mediaText) && !/prefers-color-scheme/.test(m.media.mediaText)) "
        "for (const x of m.cssRules) css.push(x.cssText); "
        "const st = document.createElement('style'); st.id = 'gl-shot-contrast'; st.textContent = css.join('\\n'); "
        "const tok = document.getElementById('ds-tokens'); if (tok) tok.after(st); else document.head.append(st); "
        "return css.length; })()"
    )


def _reply(p: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """A uitest command's JSON reply, {} when it failed (its CLI exits 0 on an app's `ok: false`: read `ok` too)."""
    try:
        res = json.loads(p.stdout or "{}") if p.returncode == 0 else {}
    except ValueError:
        return {}
    return res if isinstance(res, dict) else {}


def _shot_gap(r1: subprocess.CompletedProcess[str], r2: subprocess.CompletedProcess[str], w: int, contrast: bool) -> str:
    """Why a shot's resize (r1) and look (r2) don't prove its name, or "" when they do."""
    got = _reply(r1).get("width")
    if got != w:  # the window's minimum clamped it: that shot would be another width's
        return f"the window stayed {got} wide"
    look = _reply(r2)
    n = look.get("result")
    if look.get("ok") is not True or type(n) is not int:  # the last shot's look would still be on
        return "its look wasn't set"
    if n < 0:
        return "the Mac has Increase Contrast on (a plain shot would be a contrast one)"
    if contrast and n == 0:  # no contrast rules applied: it would be the plain shot again
        return "no Increase Contrast rules applied"
    return ""


def _shot_cmd(
    cmd: list[str], cwd: Path, deadline: float | None, default_to: int,
    cancel_event: threading.Event | None,
) -> subprocess.CompletedProcess[str] | None:
    if cancel_event is not None:
        return _run_shot_cmd(cmd, cwd, deadline, default_to, cancel_event=cancel_event)
    return _run_shot_cmd(cmd, cwd, deadline, default_to)


def _wait_cancelled(cancel_event: threading.Event | None, secs: float) -> bool:
    if cancel_event is not None:
        return cancel_event.wait(secs)
    time.sleep(secs)
    return False


def _record_shot_stop(cancel_event: threading.Event | None, tel: dict[str, Any], unp: list[str], budget_msg: str) -> None:
    if _cancelled(cancel_event):
        unp.append("screenshots cancelled")
    else:
        tel["budget_exceeded"] = True
        unp.append(budget_msg)


def _capture_theme_shots(
    prefix: list[str], sock: str, cwd: Path, shot_dir: Path, deadline: float | None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any], list[str]]:
    shots: list[str] = []
    tel: dict[str, Any] = {"screenshots_complete": False}
    unp: list[str] = []
    for old in shot_dir.glob("dashboard-*.png"):  # a rerun's files are no proof of this run's shots (--compare-base globs them)
        old.unlink()
    if _cancelled(cancel_event):
        return shots, tel, ["screenshots cancelled"]
    # Center's first snapshot first: a shot of its "Connecting" page proves nothing about the loaded one
    first = _shot_cmd([*prefix, "wait", "--socket", sock, "--target", "dashboard", CENTER_SNAP_JS,
                       "--timeout", "30"], cwd, deadline, 40, cancel_event)
    if first is None:
        _record_shot_stop(cancel_event, tel, unp, "screenshots skipped (tryout budget exhausted)")
        return shots, tel, unp
    if first.returncode != 0:
        return shots, tel, ["screenshots skipped: Center never got its first snapshot"]
    chat_out = False
    for theme, contrast, w, h in SHOT_MATRIX:
        if _cancelled(cancel_event):
            unp.append("screenshots cancelled")
            break
        name = f"{theme}{'-contrast' if contrast else ''}-{w}x{h}"
        out_png = shot_dir / f"dashboard-{name}.png"
        try:
            if not chat_out:  # once, before the first shot: the session ends after (no toggle back)
                t = _shot_cmd([*prefix, "action", "--socket", sock, "toggleChat"], cwd, deadline, 20, cancel_event)
                if t is None:
                    _record_shot_stop(cancel_event, tel, unp, "screenshots truncated (tryout budget exhausted)")
                    break
                if _reply(t).get("chatShown") is not False:
                    unp.append("screenshots skipped: the chat pane wouldn't go out (a shot would be the page beside it)")
                    break
                chat_out = True
            r1 = _shot_cmd(
                [*prefix, "action", "--socket", sock, "resize", "--window", "dashboard", "--width", str(w), "--height", str(h)],
                cwd, deadline, 20, cancel_event)
            r2 = None if r1 is None else _shot_cmd(
                [*prefix, "eval", "--socket", sock, "--target", "dashboard", _shot_state_js(theme, contrast)],
                cwd, deadline, 20, cancel_event)
            if r1 is None or r2 is None:
                _record_shot_stop(cancel_event, tel, unp, "screenshots truncated (tryout budget exhausted)")
                break
            if gap := _shot_gap(r1, r2, w, contrast):
                unp.append(f"screenshot {name}: {gap}")
                continue
            if _wait_cancelled(cancel_event, 0.25):
                unp.append("screenshots cancelled")
                break
            cap = _shot_cmd(
                [*prefix, "screenshot", "--socket", sock, "--window", "dashboard", "--out", str(out_png)],
                cwd, deadline, 30, cancel_event)
            if cap is None:
                _record_shot_stop(cancel_event, tel, unp, "screenshots truncated (tryout budget exhausted)")
                break
            if _reply(cap).get("ok") is True and out_png.is_file():
                shots.append(str(out_png))
            else:
                unp.append(f"screenshot {name}: the capture failed")
        except subprocess.TimeoutExpired:
            if deadline is not None:
                tel["budget_exceeded"] = True
            unp.append(f"screenshots timed out on {name}")
            break
    tel["screenshots_complete"] = (not _cancelled(cancel_event) and not tel.get("budget_exceeded") and not unp and len(shots) == len(SHOT_MATRIX))
    return shots, tel, unp


@contextlib.contextmanager
def _unwind_on_kill():
    """SIGTERM/SIGHUP unwind through `finally` instead of dying on the spot; once (a second can't cut that short);
    the old handlers come back after. Off the main thread it's a no-op."""
    prev: dict[int, Any] = {}

    def once(signum, _frame):
        for caught in prev:
            signal.signal(caught, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        with contextlib.suppress(ValueError):
            prev[sig] = signal.signal(sig, once)
    try:
        yield
    finally:
        for num, h in prev.items():
            signal.signal(num, h)


def _stop_when_client_goes() -> None:
    """SIGTERM this run once its stdin closes: ssh signals nothing here when the side that asked for the run is killed,
    gives up or drops off, and the run would keep its place in the test Mac's queue (2026-12-28). Only for a client that
    holds stdin open (`_remote_command`); neither the flag nor that stdin reaches a gate."""
    if os.environ.pop("GREENLIGHT_TRYOUT_HELD_STDIN", "") != "1":
        return
    held = os.dup(0)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)

    def watch() -> None:
        while os.read(held, 4096):
            pass
        signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGTERM)  # the main thread's own wait has to wake

    threading.Thread(target=watch, daemon=True).start()


def _build_uitest_binary(
    prefix: list[str], cwd: Path, run_env: dict[str, str], deadline: float | None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, dict[str, Any], str | None]:
    """Ensure the --uitest test binary is built under its own timeout before launching the app."""
    bin_path = run_env.get("UITEST_BINARY", "")
    if bin_path and Path(bin_path).is_file() and os.access(bin_path, os.X_OK):
        return bin_path, {}, None
    build_to = _remaining_timeout(deadline, UITEST_BUILD_SECS)
    if build_to is not None and build_to <= 0:
        return "", {"budget_exceeded": True}, "screenshots skipped (tryout budget exhausted)"
    rc, out, err, timed_out, aborted = _run_group_with_cancel(
        [*prefix, "build"], cwd=cwd, env=run_env, timeout=build_to, cancel_event=cancel_event,
    )
    if aborted:
        return "", {"screenshots_complete": False}, "screenshots cancelled"
    if timed_out:
        tel = {"budget_exceeded": True} if deadline is not None else {}
        return "", tel, f"uitest build timeout: timed out after {build_to or 0}s"
    if rc == 2 and "invalid choice: 'build'" in (err or ""):
        return "", {}, None  # older branch without `uitest.py build`: let `start` build as before
    if rc != 0:
        return "", {}, f"uitest build failed: {(err or out).strip()[:160]}"
    try:
        built = str(json.loads(out).get("binary") or "")
    except (ValueError, AttributeError):
        return "", {}, "uitest build returned invalid JSON"
    if not built:
        return "", {}, "uitest build returned no binary"
    return built, {}, None


@_unwind_on_kill()  # once `start` returns, the app and its tmux server outlive it: only the `stop` below ends them
def _capture_uitest_shots(
    cwd: Path, out_dir: Path, extra_env: dict[str, str] | None = None, deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any], list[str]]:
    """Capture isolated light/dark screenshots via scripts/uitest.py when running on macOS."""
    shots: list[str] = []
    unproven: list[str] = []
    telemetry: dict[str, Any] = {}
    if cancel_event is not None and cancel_event.is_set():
        return shots, telemetry, ["screenshots cancelled"]
    if sys.platform != "darwin":
        return shots, telemetry, ["macOS --uitest screenshots require Darwin host"]
    uitest_py = cwd / "scripts" / "uitest.py"
    if not uitest_py.is_file():
        return shots, telemetry, []
    shot_dir = out_dir / "screenshots"
    shot_dir.mkdir(parents=True, exist_ok=True)
    py = shutil.which("uv")
    prefix = [py, "run", "--no-project", "python", str(uitest_py)] if py else [sys.executable, str(uitest_py)]
    started = shot_dir / ".uitest-start.json"  # `start` writes its session here before it exits: see _stop_shot_app
    started.unlink(missing_ok=True)
    run_env = {**os.environ, **(extra_env or {}), "GREENLIGHT_UITEST_START_OUT": str(started)}
    sock = ""
    try:
        bin_path, build_tel, build_err = _build_uitest_binary(prefix, cwd, run_env, deadline, cancel_event)
        telemetry.update(build_tel)
        if build_err:
            unproven.append(build_err)
            return shots, telemetry, unproven
        start_cmd = [*prefix, "start", "--fixture", "default"]
        if bin_path:
            start_cmd.extend(["--binary", bin_path])
        start_to = _remaining_timeout(deadline, UITEST_START_SECS if bin_path else UITEST_BUILD_SECS + UITEST_START_SECS)  # no path: it builds too
        if start_to is not None and start_to <= 0:
            telemetry["budget_exceeded"] = True
            unproven.append("screenshots skipped (tryout budget exhausted)")
            return shots, telemetry, unproven
        rc, out, err, timed_out, aborted = _run_group_with_cancel(  # its timeout SIGTERMs `start`, which then stops the app and tmux server it began
            start_cmd, cwd=cwd, env=run_env, timeout=start_to, cancel_event=cancel_event,
        )
        if aborted:
            telemetry["screenshots_complete"] = False
            unproven.append("screenshots cancelled")
            return shots, telemetry, unproven
        if timed_out:
            if deadline is not None:
                telemetry["budget_exceeded"] = True
            unproven.append(f"uitest start timeout: timed out after {start_to or 0}s")
            return shots, telemetry, unproven
        if rc != 0:
            unproven.append(f"uitest start failed: {(err or out).strip()[:160]}")
            return shots, telemetry, unproven
        sock = str(json.loads(out).get("socket") or "")
        if not sock:
            unproven.append("uitest start returned no socket")
            return shots, telemetry, unproven
        t_shots, t_tel, t_unp = _capture_theme_shots(prefix, sock, cwd, shot_dir, deadline, cancel_event=cancel_event)
        shots.extend(t_shots)
        telemetry.update(t_tel)
        unproven.extend(t_unp)
        if not _cancelled(cancel_event):
            state_p = _shot_cmd([*prefix, "state", "--socket", sock], cwd, deadline, 20, cancel_event)
            if state_p is not None and state_p.returncode == 0:
                with contextlib.suppress(ValueError):
                    telemetry["page_errors"] = len(json.loads(state_p.stdout).get("jsErrors") or [])
    except subprocess.TimeoutExpired as e:
        if deadline is not None:
            telemetry["budget_exceeded"] = True
        unproven.append(f"uitest screenshot timeout: {str(e)[:140]}")
    except Exception as e:  # noqa: BLE001
        unproven.append(f"uitest screenshot error: {type(e).__name__}: {str(e)[:140]}")
    finally:
        unproven.extend(_stop_shot_app(prefix, sock, cwd, started))
    return shots, telemetry, unproven


# Exceeds uitest._stop_cli worst-case ps budget (5s + 10s _tree + 4*5s reap + 5s prune ps = 40s) plus quit/wait/tmux/defaults (~35s).
UITEST_STOP_TIMEOUT_SECS = 75


def _stop_shot_app(prefix: list[str], sock: str, cwd: Path, started: Path) -> list[str]:
    """`uitest.py stop` the screenshot app, with kills held off (a kill now would cut it short; `_unwind_on_kill`
    restores them). A failed stop may leave the app and its tmux server running: say so. With no `sock` (a kill or
    a timeout after `start` left the app running but before its stdout was read), the session `start` wrote to
    `started` is the one to stop, unless its tempdir is gone (a killed `start` cut it itself)."""
    for sig in (signal.SIGTERM, signal.SIGHUP):
        with contextlib.suppress(ValueError):
            signal.signal(sig, signal.SIG_IGN)
    try:
        if not sock:
            with contextlib.suppress(OSError, ValueError, AttributeError):
                sock = str(json.loads(started.read_text()).get("socket") or "")
            if not sock or not Path(sock).parent.is_dir():
                return []
        sp = subprocess.run([*prefix, "stop", "--socket", sock], cwd=str(cwd), capture_output=True, text=True,
                            timeout=UITEST_STOP_TIMEOUT_SECS,
                            start_new_session=True)  # a kill sent to our group (make, a cancelled CI step) can't cut it
    except (OSError, subprocess.SubprocessError) as e:
        return [f"uitest stop failed: {type(e).__name__}"]
    finally:
        started.unlink(missing_ok=True)
    return [f"uitest stop failed ({sp.returncode}): {(sp.stderr or sp.stdout).strip()[:120]}"] if sp.returncode else []


def _remaining_timeout(deadline: float | None, default_to: int | None) -> int | None:
    if deadline is None:
        return max(1, default_to) if default_to is not None else None
    rem = deadline - time.monotonic()
    if rem <= 0:
        return 0
    rem_secs = max(1, math.ceil(rem))
    return min(rem_secs, max(1, default_to)) if default_to is not None else rem_secs


def _invoke_gate(cwd: Path, g: str, argv: list[str], cancel_event: threading.Event | None,
                 extra_env: dict[str, str] | None, gate_timeout: int | None = None,
                 deadline: float | None = None, *, cfg_override: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg_override if cfg_override is not None else load_config(cwd)
    eff_to = _remaining_timeout(deadline, gate_timeout or gate_secs(cfg, g) or None)
    if eff_to is not None and eff_to <= 0:
        return {"name": g, "ok": False, "rc": 124, "secs": 0.0, "timed_out": True, "budget_clipped": True, "detail": "skipped (budget exceeded)"}
    kw: dict[str, Any] = {}
    if cancel_event is not None:
        kw["cancel_event"] = cancel_event
    if extra_env:
        kw["extra_env"] = extra_env
    if eff_to is not None:
        kw["timeout"] = eff_to
    res = _run_gate_cmd(cwd, g, argv, **kw)
    if deadline is not None and res.get("timed_out"):
        res = {**res, "budget_clipped": True}
    return res


def _run_parallel_gates(
    cwd: Path, gates: list[str], fail_fast: bool, extra_env: dict[str, str] | None,
    gate_timeout: int | None = None, deadline: float | None = None,
    cancel_event: threading.Event | None = None, *, cfg_override: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], bool]:
    """Run independent read-only local gates concurrently, cancelling siblings on fail-fast failure."""
    cancel = cancel_event if cancel_event is not None and not fail_fast else threading.Event()
    stop_bridge = threading.Event()
    if cancel_event is not None and cancel is not cancel_event:
        def _bridge() -> None:
            while not stop_bridge.is_set():
                if cancel_event.wait(0.05):
                    cancel.set()
                    return
        threading.Thread(target=_bridge, daemon=True).start()
    by_name: dict[str, dict[str, Any]] = {}
    failed = False
    try:
        with ThreadPoolExecutor(max_workers=len(gates)) as ex:
            try:
                futs = {
                    ex.submit(_invoke_gate, cwd, g, GATE_CMDS[g], cancel, extra_env, gate_timeout, deadline, cfg_override=cfg_override): g
                    for g in gates
                }
                for fut in as_completed(futs):
                    res = fut.result()
                    by_name[futs[fut]] = res
                    if not res.get("ok") and not res.get("aborted"):
                        failed = True
                        if fail_fast:
                            cancel.set()
            except BaseException:  # a kill (_unwind_on_kill): the executor's exit waits for every gate, so stop them first
                cancel.set()
                raise
    finally:
        stop_bridge.set()
    results, defects, aborted = [], [], []
    for g in gates:
        res = by_name[g]
        if res.get("aborted"):
            aborted.append(g)
            continue
        results.append(res)
        if not res["ok"] and not verify_grade.infrastructure_reason(res):
            defects.append(f"hard gate `{g}` failed: {res['detail']}")
    return results, defects, aborted, failed


def _run_gate_batch(
    cwd: Path, gate_list: list[str], fail_fast: bool = True, extra_env: dict[str, str] | None = None,
    gate_timeout: int | None = None, deadline: float | None = None,
    cancel_event: threading.Event | None = None, *, cfg_override: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], bool]:
    """Run a list of gates: parallel read-only local gates concurrently, remaining gates serially with fail-fast."""
    runnable: list[str] = []
    unproven: list[str] = []
    for g in gate_list:
        if g in MAC_ONLY_GATES and sys.platform != "darwin":
            unproven.append(f"gate `{g}` requires macOS (ran on {platform.system()})")
        elif g not in GATE_CMDS:
            unproven.append(f"unknown gate `{g}` skipped")
        else:
            runnable.append(g)
    par = [g for g in runnable if g in PARALLEL_LOCAL_GATES]
    ser = [g for g in runnable if g not in PARALLEL_LOCAL_GATES]
    results: list[dict[str, Any]] = []
    defects: list[str] = []
    skipped: list[str] = []
    had_fail = False
    if len(par) >= 2:
        p_res, p_def, p_ab, had_fail = _run_parallel_gates(
            cwd, par, fail_fast, extra_env, gate_timeout=gate_timeout, deadline=deadline,
            cancel_event=cancel_event, cfg_override=cfg_override,
        )
        results.extend(p_res)
        defects.extend(p_def)
        skipped.extend(p_ab)
        if (fail_fast and had_fail) or (cancel_event is not None and cancel_event.is_set()):
            skipped.extend(ser)
            return results, defects, unproven, skipped, had_fail
    else:
        ser = runnable
    for idx, g in enumerate(ser):
        res = _invoke_gate(
            cwd, g, GATE_CMDS[g], cancel_event, extra_env, gate_timeout=gate_timeout,
            deadline=deadline, cfg_override=cfg_override,
        )
        if res.get("aborted"):
            skipped.extend(ser[idx:])
            break
        results.append(res)
        if not res["ok"]:
            if not verify_grade.infrastructure_reason(res):
                defects.append(f"hard gate `{g}` failed: {res['detail']}")
            had_fail = True
            if fail_fast:
                skipped.extend(ser[idx + 1 :])
                break
    return results, defects, unproven, skipped, had_fail


def _capture_shots_budgeted(
    cwd: Path, out_dir: Path, extra_env: dict[str, str] | None, deadline: float | None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any], list[str]]:
    if _cancelled(cancel_event):
        return [], {"screenshots_complete": False}, ["screenshots cancelled"]
    rem = _remaining_timeout(deadline, None)
    if rem is not None and rem < 15:
        return [], {"budget_exceeded": True, "screenshots_complete": False}, ["screenshots skipped (tryout budget exhausted)"]
    return _capture_uitest_shots(cwd, out_dir, extra_env=extra_env, deadline=deadline, cancel_event=cancel_event)


class SlotTimeout(TimeoutError):
    """No slot came free. It carries how long the run queued, so the wait survives the thread it is raised in."""

    def __init__(self, message: str, wait_secs: float, *, partial: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.wait_secs = round(wait_secs, 1)
        self.partial = partial


_waited = threading.local()  # secs: how long this thread's exec_local has queued for slots (its pools run one after another)


@contextlib.contextmanager
def _try_acquire_slot(
    slot_dir: Path, max_slots: int, wait_secs: int, label: str, deadline: float | None,
    cancel_event: threading.Event | None = None, *, reserve_heavy: bool = True,
) -> Iterator[bool]:
    with contextlib.ExitStack() as stack:
        t0, acquired = time.monotonic(), True
        try:
            cap = getattr(_waited, "heavy_slots", 0) if reserve_heavy else 0
            heavy = Path(REMOTE_GUI_DIR).expanduser().with_name("heavy")
            # Acquire heavy before cpu/ios so a queued job never holds its pool slot while blocked on heavy.
            # Lock order DAG: flat < gui < heavy < {cpu, ios} (deadlock-free with _ci_ui's gui < heavy).
            heavy_first = bool(cap) and slot_dir.name in ("cpu", "ios")
            if heavy_first:
                stack.enter_context(_gui_slot(heavy, "", wait_secs, cancel_event=cancel_event, slots=cap))
            left = max(0.0, wait_secs - (time.monotonic() - t0)) if heavy_first else wait_secs
            stack.enter_context(acquire_slot(slot_dir, max_slots=max_slots, wait_secs=left, label=label, cancel_event=cancel_event))
            if cap and not heavy_first:
                left = max(0.0, wait_secs - (time.monotonic() - t0))
                stack.enter_context(_gui_slot(heavy, "", left, cancel_event=cancel_event, slots=cap))
        except TimeoutError as e:
            if not (_cancelled(cancel_event) or deadline is not None or slot_dir.name in ("gui", "ios")):  # after other pools: keep what they passed
                raise SlotTimeout(str(e), getattr(_waited, "secs", 0.0) + time.monotonic() - t0) from e
            acquired = False
        _waited.secs = getattr(_waited, "secs", 0.0) + time.monotonic() - t0
        yield acquired


def _run_pool_phase(
    pool_dir: Path, batch: list[str], cwd: Path, max_slots: int, slot_wait_secs: int,
    fail_fast: bool, extra_env: dict[str, str] | None, gate_timeout: int | None, deadline: float | None,
    cancel_event: threading.Event | None = None, *, cfg_override: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], bool, bool]:
    if _cancelled(cancel_event):
        return [], [], [], list(batch), False, False
    rem_wait = _remaining_timeout(deadline, slot_wait_secs)
    if rem_wait is not None and rem_wait <= 0:
        return [], [], ["tryout budget exhausted before pool slot acquisition"], list(batch), True, True
    with _try_acquire_slot(pool_dir, max_slots=max_slots, wait_secs=rem_wait or max(1, slot_wait_secs),
                           label=cwd.name, deadline=deadline, cancel_event=cancel_event) as acquired:
        if not acquired:
            if _cancelled(cancel_event):
                return [], [], [], list(batch), False, False
            return [], [], ["tryout slot busy within budget"], list(batch), True, True
        r, d, u, sk, failed = _run_gate_batch(
            cwd, batch, fail_fast=fail_fast, extra_env=extra_env, gate_timeout=gate_timeout,
            deadline=deadline, cancel_event=cancel_event, cfg_override=cfg_override,
        )
    return r, d, u, sk, failed, False


def _run_gui_pool(
    gui_gates: list[str], want_screenshots: bool, cwd: Path, out_dir: Path,
    slot_wait_secs: int, fail_fast: bool, extra_env: dict[str, str] | None,
    gate_timeout: int | None, deadline: float | None,
    cancel_event: threading.Event | None = None, *, cfg_override: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], list[str], dict[str, Any]]:
    if _cancelled(cancel_event):
        return [], [], [], list(gui_gates), [], {}
    rem_wait = _remaining_timeout(deadline, slot_wait_secs)
    if rem_wait is not None and rem_wait <= 0:
        return [], [], ["tryout budget exhausted before gui pool"], list(gui_gates), [], {"budget_exceeded": True}
    results: list[dict[str, Any]] = []
    defects: list[str] = []
    unproven: list[str] = []
    skipped: list[str] = []
    shots: list[str] = []
    tel: dict[str, Any] = {}
    aborted = False
    label = os.environ.get("GREENLIGHT_GUI_ASSIGNMENT") or cwd.name
    folder = Path(REMOTE_GUI_DIR).expanduser()
    with _try_acquire_slot(folder, max_slots=1, wait_secs=rem_wait or max(1, slot_wait_secs),
                           label=label, deadline=deadline, cancel_event=cancel_event) as acquired:
        if not acquired:
            if _cancelled(cancel_event):
                return [], [], [], list(gui_gates), [], {}
            diag.event("tryout", op="gui_busy")
            return [], [], ["gui slot busy within budget"], list(gui_gates), [], {"budget_exceeded": True, "gui_busy": True}
        if gui_gates:
            r, d, u, sk, failed = _run_gate_batch(
                cwd, gui_gates, fail_fast=fail_fast, extra_env=extra_env, gate_timeout=gate_timeout,
                deadline=deadline, cancel_event=cancel_event, cfg_override=cfg_override,
            )
            results.extend(r)
            defects.extend(d)
            unproven.extend(u)
            skipped.extend(sk)
            aborted = (fail_fast and failed) or _cancelled(cancel_event)
        if want_screenshots and not aborted:
            s_paths, s_tel, s_unp = _capture_shots_budgeted(cwd, out_dir, extra_env, deadline, cancel_event=cancel_event)
            shots.extend(s_paths)
            tel.update(s_tel)
            unproven.extend(s_unp)
    return results, defects, unproven, skipped, shots, tel


def _exec_split_pools(
    cwd: Path, out_dir: Path, gate_list: list[str], slot_dir: Path, max_slots: int,
    want_screenshots: bool, fail_fast: bool, extra_env: dict[str, str] | None,
    slot_wait_secs: int = DEFAULT_SLOT_WAIT_SECS, gate_timeout: int | None = None,
    deadline: float | None = None, *, gui_wait_secs: int = GUI_WAIT_SECS, ios_wait_secs: int = IOS_WAIT_SECS,
    cancel_event: threading.Event | None = None, cfg_override: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], list[str], dict[str, Any]]:
    """Run CPU gates (`typecheck`, `test-swift`), the iPhone suite and desktop gates (`test-ui`, `bughunt-fuzz`, shots) under separate pools."""
    cpu_gates = [g for g in gate_list if g in CPU_REMOTE_GATES]
    ios_gates = [g for g in gate_list if g in IOS_REMOTE_GATES]
    gui_gates = [g for g in gate_list if g in GUI_REMOTE_GATES]
    other_gates = [g for g in gate_list if g not in CPU_REMOTE_GATES | IOS_REMOTE_GATES | GUI_REMOTE_GATES]
    results: list[dict[str, Any]] = []
    defects: list[str] = []
    unproven: list[str] = []
    skipped: list[str] = []
    shots: list[str] = []
    tel: dict[str, Any] = {"split_pools": True}
    aborted = False
    for pool_dir, batch, wait in ((slot_dir, other_gates, slot_wait_secs), (slot_dir / "cpu", cpu_gates, slot_wait_secs),
                                  (slot_dir / "ios", ios_gates, ios_wait_secs)):
        stopped = aborted or _cancelled(cancel_event)
        if not batch or stopped:
            if stopped:
                skipped.extend(batch)
            continue
        r, d, u, sk, failed, over = _run_pool_phase(
            pool_dir, batch, cwd, max_slots, wait, fail_fast, extra_env, gate_timeout, deadline,
            cancel_event=cancel_event, cfg_override=cfg_override,
        )
        results.extend(r)
        defects.extend(d)
        unproven.extend(u)
        skipped.extend(sk)
        if over:
            tel["budget_exceeded"] = True
        if over or (fail_fast and failed) or _cancelled(cancel_event):
            aborted = True
    if aborted or _cancelled(cancel_event):
        skipped.extend(gui_gates)
    elif gui_gates or want_screenshots:
        gr, gd, gu, gsk, gsh, gtel = _run_gui_pool(
            gui_gates, want_screenshots, cwd, out_dir, gui_wait_secs, fail_fast, extra_env, gate_timeout, deadline,
            cancel_event=cancel_event, cfg_override=cfg_override,
        )
        results.extend(gr)
        defects.extend(gd)
        unproven.extend(gu)
        skipped.extend(gsk)
        shots.extend(gsh)
        tel.update(gtel)
    return results, defects, unproven, skipped, shots, tel


def exec_local(
    cwd: Path,
    out_dir: Path,
    gates: list[str],
    tier: str,
    slot_dir: Path,
    max_slots: int = DEFAULT_MAX_SLOTS,
    min_free_gb: float = DEFAULT_MIN_FREE_GB,
    want_fuzz: bool = False,
    want_screenshots: bool = False,
    gc_hours: float = DEFAULT_GC_HOURS,
    runner_label: str = "local",
    fail_fast: bool = True,
    split_pools: bool = False,
    slot_wait_secs: int | None = None,
    gate_timeout: int | None = None,
    budget_secs: float | None = None,
    cancel_event: threading.Event | None = None,
    heavy_slots: int = 0,
    gate_secs_override: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Execute requested try-out gates on the current machine under atomic slot lock(s)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    local_gc(slot_dir.parent, max_age_hours=gc_hours)
    usage = shutil.disk_usage(str(out_dir))
    free_gb = round(usage.free / (1 << 30), 2)
    if free_gb < min_free_gb:
        return {"ok": False, "error": f"insufficient disk space on {runner_label}: {free_gb} GB free < {min_free_gb} GB"}

    eff_cfg = {"gate_secs": _sanitize_gate_secs(gate_secs_override)} if gate_secs_override is not None else load_config(cwd)
    gui_wait = GUI_WAIT_SECS if slot_wait_secs is None else slot_wait_secs
    ios_wait = ios_queue_secs(eff_cfg) if slot_wait_secs is None else slot_wait_secs
    default_wait = slot_wait_secs is None
    if slot_wait_secs is None:
        slot_wait_secs = DEFAULT_SLOT_WAIT_SECS
    gate_list = list(gates)
    if want_fuzz and "bughunt-fuzz" not in gate_list:
        gate_list.append("bughunt-fuzz")

    telemetry: dict[str, Any] = {"runner_os": platform.system(), "free_gb": free_gb}
    t0 = time.monotonic()
    _waited.secs = 0.0
    _waited.heavy_slots = heavy_slots or _small_mac_slots()
    if default_wait and _waited.heavy_slots:
        slot_wait_secs = gui_wait = ios_wait // 3
    eff_budget = _finite_budget(budget_secs)
    deadline: float | None = (t0 + max(1.0, eff_budget)) if eff_budget is not None else None

    # Keep any compiled Swift test binary in a per-run temp dir outside out_dir (never tarred over SSH, never stale).
    with tempfile.TemporaryDirectory(prefix="gl-tryout-bin-") as bin_tmp:
        swift_env = _swift_gate_env(Path(bin_tmp), slot_dir, gate_list, want_screenshots)
        if split_pools:
            results, defects, unproven, skipped, shots, extra_tel = _exec_split_pools(
                cwd, out_dir, gate_list, slot_dir, max_slots, want_screenshots, fail_fast,
                swift_env or None, slot_wait_secs=slot_wait_secs, gui_wait_secs=gui_wait, ios_wait_secs=ios_wait,
                gate_timeout=gate_timeout, deadline=deadline, cancel_event=cancel_event, cfg_override=eff_cfg,
            )
            telemetry.update(extra_tel)
        else:
            results, defects, unproven, skipped, shots = [], [], [], [], []
            rem_wait = _remaining_timeout(deadline, slot_wait_secs)
            if rem_wait is not None and rem_wait <= 0:
                unproven.append("tryout budget exhausted before slot acquisition")
                skipped.extend(gate_list)
                telemetry["budget_exceeded"] = True
            else:
                with _try_acquire_slot(slot_dir, max_slots=max_slots, wait_secs=rem_wait or max(1, slot_wait_secs),
                                       label=cwd.name, deadline=deadline, cancel_event=cancel_event,
                                       reserve_heavy=not (want_screenshots or GUI_REMOTE_GATES.intersection(gate_list))) as acquired:
                    if not acquired:
                        skipped.extend(gate_list)
                        if not _cancelled(cancel_event):
                            unproven.append("tryout slot busy within budget")
                            telemetry["budget_exceeded"] = True
                    elif want_screenshots or GUI_REMOTE_GATES.intersection(gate_list):
                        # Flat runs retain their host capacity limit and also reserve the shared desktop.
                        results, defects, unproven, skipped, shots, extra_tel = _run_gui_pool(
                            gate_list, want_screenshots, cwd, out_dir, gui_wait, fail_fast,
                            swift_env or None, gate_timeout, deadline, cancel_event=cancel_event, cfg_override=eff_cfg,
                        )
                        telemetry.update(extra_tel)
                    else:
                        results, defects, unproven, skipped, _ = _run_gate_batch(
                            cwd, gate_list, fail_fast=fail_fast, extra_env=swift_env or None,
                            gate_timeout=gate_timeout, deadline=deadline, cancel_event=cancel_event, cfg_override=eff_cfg,
                        )

    telemetry["duration_secs"] = round(time.monotonic() - t0, 2)
    telemetry["wait_secs"] = round(_waited.secs, 1)
    telemetry["gates_passed"] = sum(1 for r in results if r["ok"])
    telemetry["gates_failed"] = sum(1 for r in results if not r["ok"])
    if skipped:
        telemetry["skipped_fail_fast"] = skipped
    bundle = {
        "ok": all(r["ok"] for r in results) and not defects and not telemetry.get("budget_exceeded"),
        "tier": tier,
        "runner": runner_label,
        "gates": results,
        "screenshots": shots,
        "defects": defects,
        "unproven": unproven,
        "telemetry": telemetry,
        "ts": int(time.time()),
    }
    state_io.write_json_atomic(out_dir / "bundle.json", bundle, indent=2)
    return bundle


# ---- Remote SSH sync, doctor, GC, and artifact pull ----

def _sync_file(root: Path, rel: Path) -> bool:
    """Copy regular files and relative links to files or directories in this checkout."""
    path = root / rel
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISLNK(mode):
            return stat.S_ISREG(mode)
        if path.readlink().is_absolute():
            return False
        target = path.resolve(strict=True)
        return target.is_relative_to(root) and (target.is_file() or target.is_dir())
    except (OSError, RuntimeError):  # A missing target or symlink loop leaves the mirror incomplete.
        return False


def _collect_sync_files(root: Path, excludes: tuple[str, ...] = SYNC_EXCLUDES) -> list[Path]:
    p = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                       capture_output=True, text=True, timeout=30)
    if p.returncode == 0 and p.stdout:
        return [Path(r) for r in p.stdout.split("\0") if r and _sync_file(root, Path(r))]
    out: list[Path] = []
    for dp, dirs, names in os.walk(root):
        rel = Path(dp).relative_to(root)
        dirs[:] = [d for d in dirs if d not in excludes and not d.endswith(".xcresult")]
        for n in names:
            if n == ".DS_Store":
                continue
            fp = Path(dp) / n
            if fp.is_file() and not fp.is_symlink():
                out.append(rel / n if str(rel) != "." else Path(n))
    return sorted(out)


def _tar_bytes(root: Path, files: list[Path]) -> bytes:
    buf = io.BytesIO()
    # Git owns the file list. Never walk a directory link or pull in ignored children.
    with tarfile.open(fileobj=buf, mode="w:gz", dereference=False) as tf:
        for rel in files:
            if _sync_file(root, rel):
                tf.add(root / rel, arcname=str(rel), recursive=False)
    return buf.getvalue()


def sync_to_remote(host: str, ws_path: str | Path, run_id: str, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    """Unpack a worktree snapshot into its own `<remote_root>/mirrors/<run_id>` on `host` (tar over SSH).

    Every run gets a fresh tree and nothing else ever writes to it: a second run of the same workspace used to swap
    a shared mirror out from under the first, and the first's `make` then spawned node in a deleted cwd (ENOENT uv_cwd).
    """
    h = validate_host(host)
    root = Path(os.path.realpath(str(ws_path)))
    if not root.is_dir():
        raise RuntimeError(f"worktree directory does not exist: {root}")
    tree_sh = _remote_shell_path(f"{remote_root}/mirrors/{run_id}")
    t0 = time.monotonic()
    with diag.span("tryout", op="sync"):
        files = _collect_sync_files(root)
        tracked = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "-z"],
                                 capture_output=True, text=True, timeout=30)
        complete = tracked.returncode == 0 and {Path(f) for f in tracked.stdout.split("\0") if f} <= set(files)
        # ponytail: a full tar each run (~1 s on the LAN); rsync never ran (mini's openrsync rejects --protect-args)
        up = _ssh_run(h, f"mkdir -p {tree_sh} && tar -xzf - -C {tree_sh} && cd {tree_sh} && pwd", timeout=300,
                      input_bytes=_tar_bytes(root, files))
        lines = up.stdout.decode(errors="replace").strip().splitlines()
        if up.returncode != 0 or not lines:
            return {"ok": False, "error": (up.stderr or up.stdout).decode(errors="replace").strip()[:300] or "remote unpack failed"}
        return {"ok": True, "method": "tar", "files": len(files), "remote_path": lines[-1],
                "complete": complete, "secs": round(time.monotonic() - t0, 2)}


def _run_id(root: Path) -> str:
    return f"{workspace_slug(root)}-{int(time.time())}-{secrets.token_hex(3)}"


def _pull_dir_tar(host: str, remote_dir: str, local_dir: Path) -> bool:
    """Pull a remote directory cleanly into `local_dir` via tar-over-SSH, validating member paths."""
    local_dir.mkdir(parents=True, exist_ok=True)
    p = _ssh_run(host, f"tar -czf - -C {shlex.quote(remote_dir)} .", timeout=180)
    if p.returncode != 0 or not p.stdout:
        return False
    dest_real = local_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(p.stdout), mode="r:gz") as tf:
        for m in tf.getmembers():
            if not (m.isfile() or m.isdir()):
                continue
            target = (dest_real / m.name).resolve()
            if not target.is_relative_to(dest_real):
                continue
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with tf.extractfile(m) as src:  # type: ignore[union-attr]
                    if src is not None:
                        target.write_bytes(src.read())
    return True


def _remote_inline_py(host: str, script_body: str, timeout: int = 30) -> dict[str, Any]:
    cmd = f"{REMOTE_PATH_EXPORT}python3 -c {shlex.quote(script_body)}"
    p = _ssh_run(host, cmd, timeout=timeout)
    raw = p.stdout.decode(errors="replace").strip()
    err = p.stderr.decode(errors="replace").strip()
    try:
        data = json.loads(raw) if raw else {"ok": False, "error": err[:300] or f"exit {p.returncode}"}
    except ValueError:
        data = {"ok": False, "error": (err or raw)[:300] or "non-JSON response from remote"}
    if isinstance(data, dict):
        data.setdefault("host", host)
        return data
    return {"ok": False, "host": host, "error": "unexpected remote JSON shape"}


def _worker_doctor(host: str, min_free_gb: float = DEFAULT_MIN_FREE_GB) -> dict[str, Any]:
    wid = tryout_worker.worker_id_of(host)
    st = tryout_worker.server_read_status(tryout_root(), wid)
    load = tryout_worker.server_job_load(tryout_root(), wid)
    wl = tryout_worker.evaluate_worker_eligibility(st, needs_window_flag=False, job_load=load)
    gui = tryout_worker.evaluate_worker_eligibility(st, needs_window_flag=True, job_load=load)
    if not st:
        return {"ok": False, "host": host, "worker": True, "reachable": False, "reason": "no_heartbeat"}
    free_gb = tryout_worker.safe_float(st.get("free_gb"), 0.0) or 0.0
    raw_tools = st.get("tools")
    tools: dict[str, Any] = raw_tools if isinstance(raw_tools, dict) else {}
    disk_ok = free_gb >= min_free_gb
    ok = wl["reachable"] and wl["eligible"] and disk_ok and bool(tools.get("python3")) and bool(tools.get("git"))
    return {
        "ok": ok,
        "host": host,
        "worker": True,
        "os": st.get("os"),
        "arch": st.get("arch"),
        "cpus": st.get("cpus"),
        "free_gb": free_gb,
        "min_free_gb": min_free_gb,
        "disk_ok": disk_ok,
        "tools": tools,
        "enabled": st.get("enabled"),
        "ac_power": st.get("ac_power"),
        "screen_locked": st.get("screen_locked"),
        "in_gui_window": st.get("in_gui_window"),
        "windowless_eligible": wl["eligible"],
        "windowed_eligible": gui["eligible"],
        "windowed_reason": gui["reason"],
        "busy": wl["busy"],
        "age_secs": wl.get("age_secs"),
    }


def _worker_status(host: str) -> dict[str, Any]:
    wid = tryout_worker.worker_id_of(host)
    st = tryout_worker.server_read_status(tryout_root(), wid)
    load = tryout_worker.server_job_load(tryout_root(), wid)
    pending = load["pending_total"] + load["claimed_total"]
    wl = tryout_worker.evaluate_worker_eligibility(st, needs_window_flag=False, job_load=load)
    gui = tryout_worker.evaluate_worker_eligibility(st, needs_window_flag=True, job_load=load)
    return {
        "ok": wl["reachable"],
        "host": host,
        "worker": True,
        "busy": wl["busy"],
        "pending_jobs": pending,
        "windowless": wl,
        "windowed": gui,
        "status": st,
    }


def remote_doctor(host: str, min_free_gb: float = DEFAULT_MIN_FREE_GB, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    """Check a remote Mac/Linux try-out server over SSH (or a pull worker from its heartbeat)."""
    h = validate_host(host)
    if h == "local":
        return local_doctor(min_free_gb=min_free_gb)
    if tryout_worker.is_worker_host(h):
        return _worker_doctor(h, min_free_gb=min_free_gb)
    body = (
        "import json,os,platform,shutil,subprocess,sys; from pathlib import Path;"
        f"root=Path({remote_root!r}).expanduser();"
        "u=shutil.disk_usage(str(root if root.exists() else Path.home()));"
        "free_gb=round(u.free/(1<<30),2); is_mac=sys.platform=='darwin';"
        "tools={k:bool(shutil.which(k)) for k in ('swiftc','xcodebuild','node','uv','python3','git','tmux','claude','codex','caffeinate')};"
        "ram=None; ws=None;"
        "p=subprocess.run(['sysctl','-n','hw.memsize'],capture_output=True,text=True) if is_mac else None;"
        "ram=round(int(p.stdout.strip())/(1<<30),2) if p and p.returncode==0 and p.stdout.strip().isdigit() else None;"
        "ws=(subprocess.run(['pgrep','-x','WindowServer'],capture_output=True).returncode==0) if is_mac else None;"
        f"gui=Path({REMOTE_GUI_DIR!r}).expanduser();"
        "locks=root/'locks'; busy=any(any(b.glob('slot-*.lock')) for b in (locks,locks/'cpu',locks/'ios',gui) if b.is_dir());"
        f"disk_ok=free_gb>={float(min_free_gb)};"
        "ok=disk_ok and tools['python3'] and tools['git'] and ((not is_mac) or (tools['swiftc'] and bool(ws)));"
        f"print(json.dumps({{'ok':ok,'os':platform.system(),'arch':platform.machine(),'ram_gb':ram,'cpus':os.cpu_count() or 1,'free_gb':free_gb,'min_free_gb':{float(min_free_gb)},'disk_ok':disk_ok,'window_server':ws,'tools':tools,'busy':busy}}))"
    )
    with diag.span("tryout", op="doctor"):
        return _remote_inline_py(h, body, timeout=30)


def remote_status(host: str, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    h = validate_host(host)
    if h == "local":
        st = local_status(Path(remote_root).expanduser(), Path(REMOTE_GUI_DIR).expanduser())
        workers = tryout_worker.discover_workers(tryout_root())
        if workers:
            st["workers"] = workers
        return st
    if tryout_worker.is_worker_host(h):
        return _worker_status(h)
    body = (
        "import json,os,shutil; from pathlib import Path;"
        f"root=Path({remote_root!r}).expanduser();"
        f"gui=Path({REMOTE_GUI_DIR!r}).expanduser();"
        "locks=root/'locks'; active=[]; pools={'cpu':[],'ios':[],'gui':[]}\n"
        "for pool,b in (('',locks),('cpu',locks/'cpu'),('ios',locks/'ios'),('gui',gui)):\n"
        " if not b.is_dir(): continue\n"
        " for d in sorted(b.glob('slot-*.lock')):\n"
        "  m={}\n"
        "  try: m=json.loads((d/'meta.json').read_text())\n"
        "  except Exception: pass\n"
        "  e={'slot':f'{pool}/{d.name}' if pool else d.name,**({'pool':pool} if pool else {}),**m}\n"
        "  active.append(e)\n"
        "  if pool in pools: pools[pool].append(e)\n"
        "queue=[]\n"
        "for f in sorted(gui.glob('wait-*.json')):\n"
        " try: m=json.loads(f.read_text()); os.kill(m['pid'],0); queue.append(dict(m,position=len(queue)+1))\n"
        " except (OSError,ValueError,KeyError): pass\n"
        "mirrors=sorted(p.name for p in (root/'mirrors').iterdir() if p.is_dir()) if (root/'mirrors').is_dir() else []\n"
        "u=shutil.disk_usage(str(root if root.exists() else Path.home()))\n"
        "print(json.dumps({'ok':True,'root':str(root),'busy':bool(active),'active_slots':active,'gui_queue':queue,'pools':pools,'mirrors':mirrors,'free_gb':round(u.free/(1<<30),2)}))"
    )
    return _remote_inline_py(h, body, timeout=30)


def remote_gc(host: str, max_age_hours: float = DEFAULT_GC_HOURS, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    h = validate_host(host)
    if h == "local":
        res = local_gc(Path(remote_root).expanduser(), max_age_hours=max_age_hours)
        removed_w = tryout_worker.server_gc_workers(tryout_root(), max_age_hours=max_age_hours)
        if removed_w:
            res["removed"] = [*(res.get("removed") or ()), *removed_w]
        return res
    if tryout_worker.is_worker_host(h):
        wid = tryout_worker.worker_id_of(h)
        return {"ok": True, "host": h, "removed": tryout_worker.server_gc_workers(tryout_root(), max_age_hours=max_age_hours, worker_id=wid)}
    body = (
        "import json,os,shutil,time; from pathlib import Path;"
        f"root=Path({remote_root!r}).expanduser(); cut=time.time()-{float(max_age_hours)}*3600.0; rm=[]\n"
        "for sub in ('mirrors','runs','base-shots'):\n"
        " b=root/sub\n"
        " if not b.is_dir(): continue\n"
        " for e in list(b.iterdir()):\n"
        "  try:\n"
        "   if e.stat().st_mtime<cut:\n"
        "    shutil.rmtree(e,ignore_errors=True) if e.is_dir() else e.unlink(missing_ok=True)\n"
        "    rm.append(f'{sub}/{e.name}')\n"
        "  except OSError: pass\n"
        "u=shutil.disk_usage(str(root if root.exists() else Path.home()))\n"
        "print(json.dumps({'ok':True,'removed':rm,'free_gb':round(u.free/(1<<30),2)}))"
    )
    return _remote_inline_py(h, body, timeout=60)


# ---- SHA/tree-keyed gate cache, CI check reuse, and host pool selection ----

def _gate_cache_dir() -> Path:
    return tryout_root() / "gate-cache"


def _tree_and_base(cwd: Path, base: str) -> tuple[str | None, str]:
    """Return (worktree_tree_hash_or_None, base_sha) for persistent gate caching."""
    try:
        tree = lifestage.worktree_tree(cwd)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    if not tree:
        return None, ""
    base_sha = ""
    for args in (["merge-base", base, "HEAD"], ["rev-parse", "--verify", "-q", f"{base}^{{commit}}"]):
        try:
            p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            break
        if p.returncode == 0 and p.stdout.strip():
            base_sha = p.stdout.strip()
            break
    return tree, base_sha


def _gate_cache_path(tree_hash: str, base_sha: str, gate: str) -> Path:
    cmd_s = shlex.join(GATE_CMDS.get(gate) or [gate])
    digest = hashlib.sha256("\0".join(("2", tree_hash, base_sha, gate, cmd_s)).encode()).hexdigest()[:24]
    return _gate_cache_dir() / f"gate-{digest}.json"


def gate_cache_lookup(tree_hash: str | None, base_sha: str, gate: str) -> dict[str, Any] | None:
    """Return a cached passing gate record for `(tree_hash, base_sha, gate)`, or None on miss."""
    if not tree_hash:
        return None
    f = _gate_cache_path(tree_hash, base_sha, gate)
    try:
        rec = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    if (
        not isinstance(rec, dict)
        or rec.get("tree") != tree_hash
        or rec.get("base") != base_sha
        or rec.get("gate") != gate
        or rec.get("ok") is not True
    ):
        return None
    return {"name": gate, "ok": True, "rc": 0, "secs": 0.0, "detail": "cached", "cached": True}


def _prune_gate_cache(cache_dir: Path) -> None:
    cutoff = time.time() - GATE_CACHE_PRUNE_DAYS * 86400
    for f in cache_dir.glob("gate-*.json"):
        with contextlib.suppress(OSError):
            if f.stat().st_mtime < cutoff:
                f.unlink()


def gate_cache_store(tree_hash: str | None, base_sha: str, res: dict[str, Any]) -> None:
    """Persist a passing gate result keyed by `(tree_hash, base_sha, gate)` atomically."""
    if not tree_hash or res.get("ok") is not True or res.get("cached") or res.get("reused_ci"):
        return
    gate = str(res.get("name") or "").strip()
    if not gate:
        return
    cache_dir = _gate_cache_dir()
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        _prune_gate_cache(cache_dir)
        dest = _gate_cache_path(tree_hash, base_sha, gate)
        tmp = dest.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        payload = {"tree": tree_hash, "base": base_sha, "gate": gate, "ok": True,
                   "secs": res.get("secs", 0.0), "ts": int(time.time())}
        try:
            tmp.write_text(json.dumps(payload))
            tmp.replace(dest)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    except OSError:
        pass


def _is_clean_worktree(cwd: Path, sha: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        return False
    if _git_head(cwd) != sha:
        return False
    try:
        p = subprocess.run(["git", "-C", str(cwd), "status", "--porcelain"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return p.returncode == 0 and not p.stdout.strip()


def _github_repo_slug(cwd: Path) -> str:
    try:
        p = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if p.returncode != 0:
        return ""
    url = p.stdout.strip()
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?\Z", url)
    return m.group(1) if m else ""


def _latest_check_runs(runs: list[Any]) -> dict[str, dict[str, Any]]:
    """Keep only the latest GitHub check-run per check name (by id / timestamps)."""
    latest: dict[str, tuple[tuple[int, str, str], dict[str, Any]]] = {}
    for cr in runs:
        if not isinstance(cr, dict) or not cr.get("name"):
            continue
        name = str(cr["name"])
        key = (int(cr.get("id") or 0), str(cr.get("completed_at") or ""), str(cr.get("started_at") or ""))
        prev = latest.get(name)
        if prev is None or key >= prev[0]:
            latest[name] = (key, cr)
    return {name: cr for name, (_, cr) in latest.items()}


def fetch_green_ci_checks(cwd: Path, sha: str, running: set[str] | None = None) -> set[str]:
    """Return latest completed+success GitHub check-run names for exact clean `sha`, or empty set on miss/error."""
    if not _is_clean_worktree(cwd, sha):
        return set()
    slug = _github_repo_slug(cwd)
    if not slug or not shutil.which("gh"):
        return set()
    try:
        p = subprocess.run(
            ["gh", "api", f"repos/{slug}/commits/{sha}/check-runs?filter=latest&per_page=100"],
            cwd=str(cwd), capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if p.returncode != 0 or not p.stdout.strip():
        return set()
    try:
        data = json.loads(p.stdout)
    except ValueError:
        return set()
    runs = data.get("check_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return set()
    latest = _latest_check_runs([cr for cr in runs if isinstance(cr, dict) and isinstance(cr.get("app"), dict)
                                 and cr["app"].get("slug") == "github-actions" and cr.get("head_sha") == sha])
    if running is not None:
        running.update(name for name, cr in latest.items() if cr.get("status") in ("queued", "in_progress", "pending", "waiting"))
    return {
        name for name, cr in latest.items()
        if cr.get("status") == "completed" and cr.get("conclusion") == "success"
    }


def ci_reusable_gates(green_checks: set[str], cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """Map green CI check names to `{gate: check_name}` using default + config `ci_check_map`."""
    if not green_checks:
        return {}
    mapping: dict[tuple[str, ...], tuple[str, ...]] = {
        (k,) if isinstance(k, str) else k: v for k, v in CI_CHECK_GATE_MAP.items()
    }
    extra = (cfg or {}).get("ci_check_map")
    if isinstance(extra, dict):
        for k, v in extra.items():
            if isinstance(k, str) and isinstance(v, (list, tuple)):
                mapping[(k,)] = tuple(str(g) for g in v if str(g).strip())
    low_checks = {c.lower(): c for c in green_checks}
    reusable: dict[str, str] = {}
    for check_names, mapped_gates in mapping.items():
        if not check_names:
            continue
        matched = [c if c in green_checks else low_checks.get(c.lower(), "") for c in check_names]
        if not all(matched):
            continue
        label = " + ".join(matched)
        for g in mapped_gates:
            reusable.setdefault(g, label)
    return reusable


def _host_ram(info: dict[str, Any]) -> float:
    """Numeric RAM in GiB for `ios` pool sorting; unknown ranks last."""
    val = tryout_worker.safe_float(info.get("ram_gb"), None)
    return val if val is not None and val > 0 else -1.0


def _host_active_load(info: dict[str, Any]) -> int:
    """Active + queued jobs in the probed pool; lower is preferred to spread load across Macs."""
    return max(0, tryout_worker.safe_int(info.get("active"), 0))


def _pool_lock_dirs(locks: Path, gui: Path, pool: str) -> tuple[Path, ...]:
    """Lock directories that belong to `pool` (flat `locks/` always applies to every pool)."""
    if pool in ("cpu", "ios"):
        return (locks, locks / pool)
    if pool == "gui":
        return (locks, gui)
    return (locks, locks / "cpu", locks / "ios", gui)


def _live_waiter_count(dirs: tuple[Path, ...]) -> int:
    """Count live `wait-*.json` queue tickets across `dirs`, ignoring stale/dead or malformed tickets."""
    count = 0
    for base in dirs:
        if not base.is_dir():
            continue
        for wf in base.glob("wait-*.json"):
            meta = state_io.read_json(wf, None)
            raw = meta.get("pid") if isinstance(meta, dict) else None
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 and state_io.pid_alive(raw):
                count += 1
    return count


def _probe_local_slot(remote_root: str, pool: str, cap: int, hcap: int) -> dict[str, Any]:
    roots = [tryout_root()]
    rem_p = Path(remote_root).expanduser()
    if rem_p.resolve() != roots[0].resolve():
        roots.append(rem_p)
    gui = Path(REMOTE_GUI_DIR).expanduser()  # one desktop for every root: counted once
    heavy = gui.with_name("heavy")
    live = {d: p for rt in roots for p, d in _scan_lock_dirs(rt / "locks", gui) if not _reclaim_if_dead(d)}
    active_n = sum(pool not in ("cpu", "ios", "gui") or p in ("", pool) for p in live.values())
    want_dirs = tuple(dict.fromkeys(d for rt in roots for d in _pool_lock_dirs(rt / "locks", gui, pool)))
    all_dirs = tuple(dict.fromkeys(d for rt in roots for d in _pool_lock_dirs(rt / "locks", gui, "")))
    wait_by_dir = {d: _live_waiter_count((d,)) for d in dict.fromkeys((*all_dirs, heavy))}
    wait_n = sum(wait_by_dir[d] for d in want_dirs)
    heavy_wait = wait_by_dir[heavy]
    total_wait = sum(wait_by_dir.values())
    eff_hcap = hcap or _small_mac_slots()
    heavy_live = sum(not _reclaim_if_dead(d) for d in sorted(heavy.glob("slot-*.lock"))) if heavy.is_dir() else 0
    heavy_load = heavy_live + heavy_wait
    heavy_busy = eff_hcap > 0 and heavy_live >= eff_hcap
    pool_load = active_n + wait_n
    active_load = max(pool_load, heavy_load + (wait_n if pool == "gui" else 0)) if eff_hcap > 0 else pool_load
    return {
        "host": "local", "reachable": True, "eligible": True,
        "busy": active_n >= cap or heavy_busy,
        "any_busy": bool(live) or heavy_live > 0 or total_wait > 0,
        "active": active_load, "ram_gb": tryout_worker.local_ram_gb(),
    }


def _probe_host_slot(
    host: str, remote_root: str, pool: str = "", max_slots: int = DEFAULT_MAX_SLOTS,
    needs_window_flag: bool = False, *, heavy_slots: int = 0,
) -> dict[str, Any]:
    """Quick reachability + eligibility + slot-availability probe for multi-host pool selection."""
    h = validate_host(host)
    cap = max(1, int(max_slots))
    hcap = max(0, int(heavy_slots))
    if tryout_worker.is_worker_host(h):
        wid = tryout_worker.worker_id_of(h)
        st = tryout_worker.server_read_status(tryout_root(), wid)
        load = tryout_worker.server_job_load(tryout_root(), wid, pool=pool)
        elig = tryout_worker.evaluate_worker_eligibility(
            st, pool=pool, needs_window_flag=needs_window_flag, max_slots=cap, job_load=load,
        )
        ram = tryout_worker.safe_float(st.get("ram_gb"), None) if isinstance(st, dict) else None
        return {"host": h, **elig, "ram_gb": ram if ram is not None and ram > 0 else None}
    if h == "local":
        return _probe_local_slot(remote_root, pool, cap, hcap)
    dirs_expr = {"cpu": "(locks, locks/'cpu')", "ios": "(locks, locks/'ios')", "gui": "(locks, gui)"}.get(
        pool, "(locks, locks/'cpu', locks/'ios', gui)")
    body = (
        "import json,os,shutil,subprocess,sys,time; from pathlib import Path;"
        f"root=Path({remote_root!r}).expanduser(); locks=root/'locks'; live=0; total=0; hlive=0; wlive=0; hwlive=0; twlive=0; now=time.time()\n"
        f"gui=Path({REMOTE_GUI_DIR!r}).expanduser(); heavy=gui.with_name('heavy')\n"
        f"want=set({dirs_expr})\n"
        "for base in (locks, locks/'cpu', locks/'ios', gui, heavy):\n"
        " for d in sorted(base.glob('slot-*.lock')) if base.is_dir() else []:\n"
        "  meta=d/'meta.json'; inc=0\n"
        "  try:\n"
        "   if not meta.exists():\n"
        "    if now-d.stat().st_mtime>30: shutil.rmtree(d,ignore_errors=True)\n"
        "    else: inc=1\n"
        "   else:\n"
        "    pid=int(json.loads(meta.read_text()).get('pid') or 0)\n"
        "    if pid>0: os.kill(pid,0)\n"
        "    inc=1\n"
        "  except FileNotFoundError:\n"
        "   continue\n"
        "  except ProcessLookupError:\n"
        "   shutil.rmtree(d,ignore_errors=True)\n"
        "  except Exception:\n"
        "   inc=1\n"
        "  if inc:\n"
        "   total+=1\n"
        "   if base==heavy: hlive+=1\n"
        "   elif base in want: live+=1\n"
        "for base in (locks, locks/'cpu', locks/'ios', gui, heavy):\n"
        " for wf in base.glob('wait-*.json') if base.is_dir() else []:\n"
        "  try:\n"
        "   meta=json.loads(wf.read_text())\n"
        "   pid=meta.get('pid') if isinstance(meta,dict) else None\n"
        "   if isinstance(pid,int) and not isinstance(pid,bool) and pid>0:\n"
        "    try: os.kill(pid,0); alive=True\n"
        "    except PermissionError: alive=True\n"
        "    except OSError: alive=False\n"
        "    if alive:\n"
        "     twlive+=1\n"
        "     if base==heavy: hwlive+=1\n"
        "     elif base in want: wlive+=1\n"
        "  except Exception: pass\n"
        f"hcap={hcap}; mem=0\n"
        "if sys.platform=='darwin':\n"
        " try: mem=int(subprocess.check_output(['sysctl','-n','hw.memsize'],timeout=3))\n"
        " except Exception: pass\n"
        "hcap=hcap or int(0<mem<=8*(1<<30))\n"
        f"pload=live+wlive; hload=hlive+hwlive\n"
        f"busy=live>={cap} or (hcap>0 and hlive>=hcap)\n"
        f"active=max(pload,hload+(wlive if {pool!r}=='gui' else 0)) if hcap>0 else pload\n"
        "print(json.dumps({'ok':True,'busy':busy,'any_busy':total>0 or twlive>0,'active':active,'heavy':hlive,'ram_gb':round(mem/(1<<30),2) or None}))"
    )
    res = _remote_inline_py(h, body, timeout=8)
    ok = bool(res.get("ok"))
    busy = bool(res.get("busy", True))
    ram = tryout_worker.safe_float(res.get("ram_gb"), None)
    return {
        "host": h, "reachable": ok, "eligible": True, "busy": busy,
        "any_busy": bool(res.get("any_busy", busy)),
        "active": max(0, tryout_worker.safe_int(res.get("active"), 0)),
        "ram_gb": ram if ram is not None and ram > 0 else None,
    }


def _normalize_candidates(hosts: list[str], exclude: set[str] | frozenset[str] = frozenset()) -> list[str]:
    candidates: list[str] = []
    for raw in hosts:
        if not raw:
            continue
        h = validate_host(raw)
        norm = "local" if h != "local" and not tryout_worker.is_worker_host(h) and _is_this_machine(h) else h
        if norm not in candidates and norm not in exclude:
            candidates.append(norm)
    return candidates


def _windowless_hosts(cfg: dict[str, Any]) -> list[str]:
    listed = cfg.get("windowless_hosts") or []
    names = [listed] if isinstance(listed, str) else listed if isinstance(listed, list) else []  # one name as text still counts
    return _normalize_candidates([n for x in names if (n := str(x).strip())])


def _probe_host_for_cfg(h: str, remote_root: str, pool: str, cfg: dict[str, Any], needs_window: bool) -> dict[str, Any]:
    hs = host_heavy_slots(cfg, h)
    cap = host_max_slots(cfg, h, pool)
    if hs:
        return _probe_host_slot(h, remote_root, pool, cap, needs_window, heavy_slots=hs)
    return _probe_host_slot(h, remote_root, pool, cap, needs_window)


def select_remote_host(
    hosts: list[str], cfg: dict[str, Any], pool: str = "",
    *, needs_window: bool = False, exclude: set[str] | frozenset[str] = frozenset(),
    avoid: set[str] | frozenset[str] = frozenset(),
) -> str:
    """Pick the best reachable, eligible host (idle first, then pool-free, then busy-eligible, else fallback)."""
    candidates = _normalize_candidates(hosts, exclude=exclude) or ["local"]  # held to the rule below like any other
    no_desktop = set(_windowless_hosts(cfg))
    if needs_window and no_desktop:
        candidates = [h for h in candidates if h not in no_desktop]
        if not candidates:
            return ""  # not "local": a failover would run the app here
    if len(candidates) == 1 and not tryout_worker.is_worker_host(candidates[0]):
        return candidates[0]
    remote_root = str(cfg.get("remote_root") or DEFAULT_REMOTE_ROOT)
    probes: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as ex:
        futs = {ex.submit(_probe_host_for_cfg, h, remote_root, pool, cfg, needs_window): h for h in candidates}
        for fut in as_completed(futs):
            probes[futs[fut]] = fut.result()

    def _eligible(info: dict[str, Any]) -> bool:
        return bool(info.get("reachable")) and info.get("eligible", True) is not False

    # Keep desktop Macs free for GUI/screenshot runs by preferring windowless-only hosts for windowless jobs.
    order = (
        sorted(
            candidates,
            key=lambda h: not (h in no_desktop or (tryout_worker.is_worker_host(h) and (probes.get(h) or {}).get("windowed_ok") is False)),
        )
        if not needs_window
        else candidates
    )

    avoid_set = set(_normalize_candidates(list(avoid))) if avoid else set()
    tiers = (
        lambda h, i: h not in avoid_set and _eligible(i) and not i.get("busy") and not i.get("any_busy", i.get("busy")),
        lambda h, i: h not in avoid_set and _eligible(i) and not i.get("busy"),
        lambda _h, i: _eligible(i) and not i.get("busy") and not i.get("any_busy", i.get("busy")),
        lambda _h, i: _eligible(i) and not i.get("busy"),
        lambda h, i: h not in avoid_set and _eligible(i),
        lambda _h, i: _eligible(i),
    )
    for pred in tiers:
        matches = [h for h in order if pred(h, probes.get(h) or {})]
        if matches:
            # Spread load across Macs by fewest active/queued jobs in this pool; ios breaks ties by most memory, others keep `order`.
            return min(
                matches,
                key=lambda h: (_host_active_load(probes.get(h) or {}), -_host_ram(probes.get(h) or {}) if pool == "ios" else 0.0),
            )
    for h in order:
        if not tryout_worker.is_worker_host(h):
            return h
    return ""


# ---- High-level plan & run orchestration ----

def make_plan(cwd: str | Path = ".", base: str | None = None, host: str = "", *, runnable: bool = False) -> dict[str, Any]:
    """What this diff needs. `runnable` leaves out the make targets the repo doesn't have: running one only fails, and the
    grade still asks for it (or for web_env.py's evidence). It asks make, so only for a checkout whose gates you run anyway."""
    root = Path(os.path.realpath(str(cwd)))
    cfg = load_config(root)
    try:
        resolved_base = verify_grade.resolve_base_ref(root, base)
        diff_base: str | None = resolved_base
    except ValueError:
        resolved_base = base or ""
        diff_base = base
    files = verify_grade.diff_files_git(root, base=diff_base)
    info = verify_grade.classify_diff(files)
    info["tests_only"] = info["tests_only"] and not verify_grade.deletes_files(root, resolved_base)  # green gates can't miss a deleted test
    if runnable and not {"swift", "macos"} & set(info["tiers"]):
        have = verify_grade.repo_make_targets(root)
        info["tests_only"] = info["tests_only"] and have >= set(info["required_gates"])  # no fast-track past a test nothing runs
        info["required_gates"] = [g for g in info["required_gates"] if g in have]
        info["needs_mac"] = any(g in MAC_ONLY_GATES for g in info["required_gates"])
    # A configured host takes the Mac-only gates even on a Mac: agents on a laptop must not launch the app there.
    chosen = _resolve_host(host, cfg, bool(info["needs_mac"]))
    sc = lifestage.scenarios_for({"path": str(root)})
    return {
        **info,
        "cwd": str(root),
        "sha": _git_head(root),
        "base": resolved_base,
        "host": chosen,
        "files": files[:60],
        "scenarios": (sc or {}).get("items") or [],
    }


def _compute_base_comparisons(local_out: Path, base_dir: Path) -> list[dict[str, Any]]:
    comps: list[dict[str, Any]] = []
    head_dir = local_out / "screenshots"
    if not (head_dir.is_dir() and base_dir.is_dir()):
        return comps
    for head_png in sorted(head_dir.glob("*.png")):
        base_png = base_dir / head_png.name
        if not base_png.is_file():
            continue
        pct = verify_grade.png_diff_pct(base_png, head_png)
        comps.append({"label": head_png.stem, "base": str(base_png), "head": str(head_png), "diff_pct": pct})
    return comps


def _wait_secs(bundle: dict[str, Any]) -> float:
    """How long a run queued for its slots: 0 from a host whose copy doesn't say."""
    secs = (bundle.get("telemetry") or {}).get("wait_secs")
    return float(secs) if isinstance(secs, int | float) else 0.0


def _merge_bundles(local_b: dict[str, Any], remote_b: dict[str, Any], tier: str, host: str) -> dict[str, Any]:
    gates = [*(local_b.get("gates") or ()), *(remote_b.get("gates") or ())]
    defects = [*(local_b.get("defects") or ()), *(remote_b.get("defects") or ())]
    unproven = [*(local_b.get("unproven") or ()), *(remote_b.get("unproven") or ())]
    shots = [*(local_b.get("screenshots") or ()), *(remote_b.get("screenshots") or ())]
    tel = {**(local_b.get("telemetry") or {}), **(remote_b.get("telemetry") or {})}
    tel["wait_secs"] = max(_wait_secs(local_b), _wait_secs(remote_b))  # the two ran side by side
    tel["gates_passed"] = sum(1 for g in gates if g.get("ok"))
    tel["gates_failed"] = sum(1 for g in gates if not g.get("ok"))
    return {
        "ok": bool(local_b.get("ok", True)) and bool(remote_b.get("ok", True)) and not defects,
        "tier": tier,
        "runner": f"local+{host}",
        "gates": gates,
        "screenshots": shots,
        "defects": defects,
        "unproven": unproven,
        "telemetry": tel,
        "ts": int(time.time()),
    }


def _record_tryout_result(record_target: str, sha: str, tier: str, chosen_host: str, bundle: dict[str, Any], grade_rep: dict[str, Any] | None, workspace: str = "") -> dict[str, Any]:
    proj, _, iid = record_target.partition("#")
    if not (proj and iid):
        raise ValueError(f"--record must be <project>#<iid>, got {record_target!r}")
    import greenlight
    src = grade_rep or bundle
    pin_sha = sha[:40] if re.fullmatch(r"[0-9a-f]{7,40}", sha) else "0000000"
    return greenlight.verify_record(
        proj, iid, "auto", sha=pin_sha,
        summary=str(src.get("summary") or src.get("reason") or ""),
        defects=src.get("defects") or (), unproven=src.get("unproven") or (),
        screenshots=src.get("screenshots") or (), scores=src.get("scores"),
        gates=src.get("gates"), tier=tier, runner=bundle.get("runner") or chosen_host,
        scenarios=src.get("scenarios") or (), telemetry=src.get("telemetry"),
        comparisons=src.get("comparisons") or (), provider=str(src.get("provider") or ""),
        workspace=workspace, required_gates=src.get("required_gates") or bundle.get("required_gates"),
        required_scenarios=bundle.get("required_scenarios") or (),
        revision_verified=bundle.get("revision_verified", True) is True,
        docs_fasttrack=(grade_rep or {}).get("docs_fasttrack") or False,  # grade_bundle's own, in this process
    )


def _wait_for_ci(root: Path, sha: str, pending: list[str], cfg: dict[str, Any]) -> dict[str, str]:
    wanted = {"test-ios-ci" if g == "test-ios" else g for g in pending}
    deadline = time.monotonic() + min(120, max(0, tryout_worker.safe_int(cfg.get("ci_wait_secs"), 120)))
    while True:
        running: set[str] = set()
        green = fetch_green_ci_checks(root, sha, running)
        hits = ci_reusable_gates(green, cfg)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not (wanted - hits.keys()) & ci_reusable_gates(green | running, cfg).keys():
            return hits
        time.sleep(min(15, remaining))


def _resolve_cached_gates(
    root: Path, sha: str, gates: list[str], tree_hash: str | None, base_sha: str,
    use_cache: bool, reuse_ci: bool, cfg: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Partition `gates` into `{gate: cached_or_ci_result}` and `pending_gates` still needing execution."""
    resolved: dict[str, dict[str, Any]] = {}
    pending: list[str] = []
    for g in gates:
        hit = gate_cache_lookup(tree_hash, base_sha, g) if use_cache else None
        if hit is not None:
            resolved[g] = hit
        else:
            pending.append(g)
    if reuse_ci and pending:
        hits = _wait_for_ci(root, sha, pending, cfg)
        for g in pending.copy():
            if g == "test-ios" and "test-ios-ci" in hits and "test-ios-push" not in gates:
                pending[pending.index(g)] = "test-ios-push"
            elif g in hits and g != "test-ios":
                resolved[g] = {"name": g, "ok": True, "rc": 0, "secs": 0.0,
                               "detail": f"reused green CI check ({hits[g]})", "cached": True, "reused_ci": True}
                pending.remove(g)
    return resolved, pending


def _needs_mac_runner(gates: list[str], want_screenshots: bool, want_fuzz: bool) -> bool:
    return any(g in MAC_ONLY_GATES for g in gates) or want_screenshots or want_fuzz


def _pool_for_gates(gates: list[str], want_screenshots: bool, want_fuzz: bool) -> str:
    return tryout_worker.pool_for_gates(gates, want_screenshots=want_screenshots, want_fuzz=want_fuzz)


def _pick_run_host(host: str, plan: dict[str, Any], cfg: dict[str, Any],
                   gates_override: list[str] | None, gates: list[str],
                   want_screenshots: bool, want_fuzz: bool,
                   avoid_host: str = "") -> str:
    gates_need_mac = _needs_mac_runner(gates, want_screenshots, want_fuzz)
    if host:
        return "local" if validate_host(host) == "local" else validate_host(plan["host"])
    hosts = configured_hosts(cfg)
    has_workers = any(tryout_worker.is_worker_host(h) for h in hosts)
    no_desktop = _windowless_hosts(cfg)
    if gates_need_mac and (len(hosts) > 1 or has_workers or no_desktop):
        pool = _pool_for_gates(gates, want_screenshots, want_fuzz)
        win_needed = tryout_worker.needs_window(gates, want_screenshots=want_screenshots, want_fuzz=want_fuzz)
        picked = select_remote_host(hosts, cfg, pool=pool, needs_window=win_needed, avoid={avoid_host} if avoid_host else frozenset())
        return picked or ("" if win_needed and no_desktop else "local")
    if gates_override is not None:
        return _resolve_host("", cfg, gates_need_mac)
    if gates_need_mac and plan["host"] == "local":
        return _resolve_host("", cfg, True)
    return validate_host(plan["host"])


def _drop_windowed(gates: list[str], want_screenshots: bool) -> tuple[list[str], list[str]]:
    """The gates that open no window, and a line for each thing no host can prove: the app never opens here instead."""
    rest = [g for g in gates if not tryout_worker.needs_window([g])]
    names = [f"gate `{g}`" for g in gates if g not in rest] + (["screenshots"] if want_screenshots else [])
    return rest, [f"{n} not run: no test host with a desktop could take it (see tryout.windowless_hosts)" for n in names]


def _select_windowless_split_host(
    primary_host: str, hosts: list[str], cfg: dict[str, Any], wl_gates: list[str], avoid_host: str = "",
) -> str | None:
    """When a mixed Mac run has independent windowless gates (`test-ios`, `test-webkit`), offload them to an idle second host,
    never to `avoid_host`: with only that one idle they stay on the primary."""
    if not wl_gates or len(hosts) < 2:
        return None
    others = [h for h in _normalize_candidates(hosts, exclude={primary_host, avoid_host} - {""}) if h != "local"]
    if not others:
        return None
    pool = _pool_for_gates(wl_gates, False, False)
    remote_root = str(cfg.get("remote_root") or DEFAULT_REMOTE_ROOT)
    free: list[tuple[str, dict[str, Any]]] = []
    for h in others:
        info = _probe_host_for_cfg(h, remote_root, pool, cfg, False)
        if info.get("reachable") and info.get("eligible", True) and not info.get("busy"):
            if pool != "ios":
                return h
            free.append((h, info))
    return max(free, key=lambda pair: _host_ram(pair[1]))[0] if free else None


def _merge_partial_bundles(bundles: list[dict[str, Any]], wait_secs: float) -> dict[str, Any]:
    """Merge completed/partial bundles into one failed partial bundle with recomputed gate counts."""
    gates: list[dict[str, Any]] = []
    shots: list[Any] = []
    defects: list[Any] = []
    unproven: list[Any] = []
    tel: dict[str, Any] = {}
    for b in bundles:
        gates.extend(g for g in (b.get("gates") or ()) if isinstance(g, dict))
        shots.extend(b.get("screenshots") or ())
        defects.extend(b.get("defects") or ())
        unproven.extend(b.get("unproven") or ())
        if isinstance(b.get("telemetry"), dict):
            tel.update(b["telemetry"])
    tel["wait_secs"] = round(wait_secs, 1)
    tel["gates_passed"] = sum(1 for g in gates if g.get("ok"))
    tel["gates_failed"] = sum(1 for g in gates if not g.get("ok"))
    return {
        "ok": False,
        "gates": gates,
        "screenshots": shots,
        "defects": defects,
        "unproven": unproven,
        "telemetry": tel,
    }


def _collect_parallel_bundles(f_first: Any, f_second: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Wait for two parallel bundle futures; if either raises `SlotTimeout`, combine waits with `max(...)`."""
    res: list[dict[str, Any] | None] = [None, None]
    errs: list[BaseException | None] = [None, None]
    for i, fut in enumerate((f_first, f_second)):
        try:
            res[i] = fut.result()
        except BaseException as exc:  # noqa: BLE001 - inspect both futures before re-raising
            errs[i] = exc
    for err in errs:
        if err is not None and not isinstance(err, SlotTimeout):
            raise err
    slot_errs = [err for err in errs if isinstance(err, SlotTimeout)]
    if slot_errs:
        waits = [
            err.wait_secs if isinstance(err, SlotTimeout) else _wait_secs(b or {})
            for err, b in zip(errs, res, strict=True)
        ]
        partials = [b for b in res if isinstance(b, dict)] + [
            err.partial for err in slot_errs if isinstance(err.partial, dict)
        ]
        wait = max(waits)
        merged = _merge_partial_bundles(partials, wait) if partials else None
        lead = slot_errs[0]
        raise SlotTimeout(str(lead), wait, partial=merged) from lead
    assert res[0] is not None and res[1] is not None
    return res[0], res[1]


def _execute_remote_mac(
    chosen_host: str, hosts: list[str], root: Path, local_out: Path, gates: list[str], tier: str,
    remote_root: str, cfg: dict[str, Any], want_fuzz: bool, want_screenshots: bool,
    fail_fast: bool, split_pools: bool, ssh_to: int, slot_wait: int | None,
    eff_budget: float | None, allow_failover: bool, avoid_host: str = "",
) -> dict[str, Any]:
    """Run Mac gates remotely with optional split of independent windowless gates and automatic host failover."""
    win_needed = tryout_worker.needs_window(gates, want_screenshots=want_screenshots, want_fuzz=want_fuzz)
    wl_indep = [g for g in gates if g in tryout_worker.INDEPENDENT_WINDOWLESS_MAC_GATES]
    rest = [g for g in gates if g not in tryout_worker.INDEPENDENT_WINDOWLESS_MAC_GATES]
    split_host = _select_windowless_split_host(chosen_host, hosts, cfg, wl_indep, avoid_host) if (allow_failover and win_needed and wl_indep and (rest or want_screenshots or want_fuzz)) else None
    if split_host:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_main = ex.submit(
                _run_remote_with_failover, chosen_host, hosts, root, local_out, rest, tier,
                remote_root, cfg, want_fuzz, want_screenshots, fail_fast=fail_fast, split_pools=split_pools,
                ssh_timeout=ssh_to, slot_wait_secs=slot_wait, budget_secs=eff_budget, allow_failover=allow_failover,
            )
            f_wl = ex.submit(
                _run_remote_with_failover, split_host, hosts, root, local_out / "wl", wl_indep, tier,
                remote_root, cfg, False, False, fail_fast=fail_fast, split_pools=split_pools,
                ssh_timeout=ssh_to, slot_wait_secs=slot_wait, budget_secs=eff_budget, allow_failover=allow_failover,
            )
            main_b, wl_b = _collect_parallel_bundles(f_main, f_wl)
            return _merge_bundles(main_b, wl_b, tier, f"{chosen_host}+{split_host}")
    return _run_remote_with_failover(
        chosen_host, hosts, root, local_out, gates, tier, remote_root, cfg, want_fuzz, want_screenshots,
        fail_fast=fail_fast, split_pools=split_pools, ssh_timeout=ssh_to, slot_wait_secs=slot_wait,
        budget_secs=eff_budget, allow_failover=allow_failover,
    )


def _execute_pending_gates(
    chosen_host: str, root: Path, local_out: Path, pending: list[str], tier: str,
    remote_root: str, cfg: dict[str, Any], gates_override: list[str] | None,
    want_fuzz: bool, want_screenshots: bool, fail_fast: bool,
    had_mac_gates: bool = False, budget_secs: float | None = None,
    explicit_host: bool = False, avoid_host: str = "",
) -> dict[str, Any]:
    local_slots = int(cfg.get("local_max_slots") or default_local_max_slots())
    min_free = float(cfg.get("min_free_gb") or DEFAULT_MIN_FREE_GB)
    gc_hours = float(cfg.get("gc_hours") or DEFAULT_GC_HOURS)
    split_pools = bool(cfg.get("split_pools", True))
    # Unset lets each pool use its own default. Explicit zero keeps the old fallback.
    cfg_wait = max(1, int(cfg["slot_wait_secs"] or DEFAULT_SLOT_WAIT_SECS)) if "slot_wait_secs" in cfg else None
    eff_budget = _finite_budget(budget_secs)
    has_gui = want_screenshots or want_fuzz or bool(GUI_REMOTE_GATES.intersection(pending))
    wait_cap = cfg_wait or (GUI_WAIT_SECS if has_gui else DEFAULT_SLOT_WAIT_SECS)
    slot_wait = min(wait_cap, max(1, int(eff_budget // 4))) if eff_budget is not None else cfg_wait
    gate_to = max(10, int(eff_budget)) if eff_budget is not None else None
    ssh_to = max(15, int(eff_budget)) if eff_budget is not None else 1200 + sum(gate_secs(cfg, g) for g in pending)
    if eff_budget is None and split_pools and IOS_REMOTE_GATES.intersection(pending):
        ssh_to += slot_wait or ios_queue_secs(cfg)  # its own pool's wait
    if eff_budget is None and (want_screenshots or want_fuzz or GUI_REMOTE_GATES.intersection(pending)):
        # Flat runs acquire host capacity before the desktop. Split runs may queue in two other pools.
        cpu_pool = bool(CPU_REMOTE_GATES.intersection(pending))
        other_pool = gates_override is not None and bool(set(pending) - CPU_REMOTE_GATES - IOS_REMOTE_GATES - GUI_REMOTE_GATES)
        pools = int(cpu_pool) + int(other_pool) if split_pools else 1
        ssh_to += (slot_wait or GUI_WAIT_SECS) + pools * (slot_wait or DEFAULT_SLOT_WAIT_SECS)
    if not pending and not want_screenshots and not want_fuzz:
        return {"ok": True, "tier": tier, "runner": "cache", "gates": [], "screenshots": [],
                "defects": [], "unproven": [], "telemetry": {"runner_os": platform.system()}, "ts": int(time.time())}
    if chosen_host == "local":
        bundle = exec_local(
            cwd=root, out_dir=local_out, gates=pending, tier=tier, slot_dir=tryout_root() / "locks",
            max_slots=local_slots, heavy_slots=host_heavy_slots(cfg, "local"), min_free_gb=min_free, want_fuzz=want_fuzz, want_screenshots=want_screenshots,
            gc_hours=gc_hours, runner_label="local", fail_fast=fail_fast,
            slot_wait_secs=slot_wait, gate_timeout=gate_to, budget_secs=eff_budget,
        )
        if _needs_mac_runner(pending, want_screenshots, want_fuzz) and sys.platform != "darwin" and not configured_hosts(cfg):
            bundle.setdefault("unproven", []).append("macOS verification host not configured (set tryout.host or --host <mac-host>)")
        return bundle
    hosts = configured_hosts(cfg)
    allow_failover = not explicit_host and len(hosts) > 1
    loc_gates = [g for g in pending if g not in MAC_ONLY_GATES]
    rem_gates = [g for g in pending if g in MAC_ONLY_GATES]
    split_hybrid = gates_override is None and bool(loc_gates) and (
        bool(rem_gates) or (had_mac_gates and (want_screenshots or want_fuzz))
    )
    if split_hybrid:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_loc = ex.submit(
                exec_local, cwd=root, out_dir=local_out / "local", gates=loc_gates, tier=tier,
                slot_dir=tryout_root() / "locks", max_slots=local_slots, heavy_slots=host_heavy_slots(cfg, "local"), min_free_gb=min_free,
                gc_hours=gc_hours, runner_label="local", fail_fast=fail_fast,
                slot_wait_secs=slot_wait, gate_timeout=gate_to, budget_secs=eff_budget,
            )
            f_rem = ex.submit(
                _execute_remote_mac, chosen_host, hosts, root, local_out, rem_gates, tier,
                remote_root, cfg, want_fuzz, want_screenshots, fail_fast, split_pools,
                ssh_to, slot_wait, eff_budget, allow_failover, avoid_host,
            )
            rem_b, loc_b = _collect_parallel_bundles(f_rem, f_loc)
            return _merge_bundles(loc_b, rem_b, tier, str(rem_b.get("runner") or chosen_host))
    if gates_override is None and loc_gates and not rem_gates and not want_screenshots and not want_fuzz:
        return exec_local(
            cwd=root, out_dir=local_out, gates=loc_gates, tier=tier, slot_dir=tryout_root() / "locks",
            max_slots=local_slots, heavy_slots=host_heavy_slots(cfg, "local"), min_free_gb=min_free, gc_hours=gc_hours, runner_label="local",
            fail_fast=fail_fast, slot_wait_secs=slot_wait, gate_timeout=gate_to, budget_secs=eff_budget,
        )
    return _execute_remote_mac(
        chosen_host, hosts, root, local_out, pending, tier, remote_root, cfg, want_fuzz, want_screenshots,
        fail_fast, split_pools, ssh_to, slot_wait, eff_budget, allow_failover, avoid_host,
    )


def _merge_cached_into_bundle(
    bundle: dict[str, Any], orig_gates: list[str], cached_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if not cached_map:
        return bundle
    by_name: dict[str, dict[str, Any]] = dict(cached_map)
    for r in bundle.get("gates") or ():
        if isinstance(r, dict) and r.get("name"):
            by_name[str(r["name"])] = r
    ordered = [by_name[g] for g in orig_gates if g in by_name]
    extras = [r for r in (bundle.get("gates") or ()) if isinstance(r, dict) and str(r.get("name") or "") not in orig_gates]
    all_gates = [*ordered, *extras]
    tel = dict(bundle.get("telemetry") or {})
    tel["gates_passed"] = sum(1 for r in all_gates if r.get("ok"))
    tel["gates_failed"] = sum(1 for r in all_gates if not r.get("ok"))
    tel["gates_cached"] = sum(1 for r in all_gates if r.get("cached"))
    tel["gates_reused_ci"] = sum(1 for r in all_gates if r.get("reused_ci"))
    bundle["gates"] = all_gates
    bundle["telemetry"] = tel
    return bundle


def _named_local_checks(root: Path, gates: list[str], host: str, record_target: str, base: str = "") -> list[dict[str, Any]]:
    """The trusted Local Checks to run: the ones `gates` names, or with `base` (nobody named any) all this diff calls for."""
    names = [g for g in gates if g not in GATE_CMDS]
    if not names and (not base or host not in ("", "local")):
        return []
    import audit  # noqa: PLC0415
    import local_gates  # noqa: PLC0415

    row = audit.row_for(root) or {}
    project = row.get("project") or record_target.partition("#")[0]
    info = local_gates.declared(project, root)
    if info["invalid"]:
        raise ValueError(f"invalid trusted Local Checks declaration: {local_gates.sanitize(info['invalid'][0])}")
    if not names:
        files = local_gates.touched(root, base.removeprefix("origin/"))
        return [g for g in info["gates"] if g["name"] not in gates and local_gates.applies(g, files, "verify")]
    by_name = {g["name"]: g for g in info["gates"]}
    unknown = [g for g in names if g not in by_name]
    if unknown:
        raise ValueError(f"unknown gate: {', '.join(unknown)}")
    if host and host != "local":
        raise ValueError("explicit Local Checks run on the workspace host; use --host local")
    return [by_name[g] for g in names]


def _append_local_checks(bundle, root, checks, sha, base, budget):
    import local_gates  # noqa: PLC0415

    result = local_gates.run(root, phase="verify", target=base.removeprefix("origin/"), sha=sha, gates=checks, budget=budget)
    ran = [{"name": r["name"], "ok": r["result"] == "pass", "detail": local_gates.outcome(r),
            "rc": r["rc"], "secs": r.get("secs", 0), "cached": r["cached"]} for r in result["ran"]]
    absent = [g["name"] for g in checks if not any(r["name"] == g["name"] for r in ran)]
    bundle["gates"] = [*(bundle.get("gates") or ()), *ran]
    bundle["local_checks"] = {g["name"]: result["outcomes"].get(g["name"], "out_of_scope") for g in checks}
    if bundle.get("runner") == "cache":
        bundle["runner"] = "local"
    if absent:
        bundle["unproven"] = [*(bundle.get("unproven") or ()), *[f"Local Check `{name}` did not run" for name in absent]]
    bundle["ok"] = bool(bundle.get("ok") and result["complete"] and not absent)


def _resolve_infrastructure(bundle, pending, root, sha, cfg, reuse_ci, shots=False):
    tel = bundle.get("telemetry") or {}
    if not bundle.get("ok") and (tel.get("sync_ok") is False or tel.get("ssh_rc") in (124, 255) or bundle.get("reroute_reason") in ("host_dropped", "worker_dropped_job")):
        rows = bundle.setdefault("gates", [])
        done = {g["name"] for g in rows}
        rows.extend({"name": g, "ok": False, "infrastructure": "host lost"} for g in pending if g not in done)
    gates = bundle.get("gates") or []
    gaps = [g["name"] for g in gates if verify_grade.infrastructure_reason(g)]
    if gaps and reuse_ci and not tel.get("rerouted_from") and not bundle.get("defects") and (not shots or tel.get("screenshots_complete")):
        # A Mac may have timed out after CI finished. Only an exact, green replacement counts.
        replacements, _ = _resolve_cached_gates(root, sha, gaps, None, "", False, True, {**cfg, "ci_wait_secs": 0})
        if replacements:
            bundle["gates"] = [replacements.get(g["name"], g) for g in gates]
            bundle["ok"] = (set(pending) <= {g["name"] for g in bundle["gates"] if g.get("ok")}
                            and not bundle.get("unproven") and not tel.get("budget_exceeded") and not bundle.get("error"))
    for g in bundle.get("gates") or ():
        if why := verify_grade.infrastructure_reason(g):
            bundle.setdefault("unproven", []).append(f"infrastructure: {g['name']} ({why})")


def run_tryout(
    cwd: str | Path = ".",
    host: str = "",
    base: str | None = None,
    tier_override: str = "auto",
    gates_override: list[str] | None = None,
    want_fuzz: bool = False,
    want_screenshots: bool = False,
    compare_base: bool = False,
    do_grade: bool = False,
    record_target: str = "",
    goal: str = "",
    out_dir: str = "",
    use_cache: bool = True,
    reuse_ci: bool | None = None,
    fail_fast: bool | None = None,
    budget_secs: float | None = None,
    require: bool = False,
    avoid_host: str = "",
) -> dict[str, Any]:
    """Orchestrate a full local or remote try-out run, pull artifacts, optionally grade and record."""
    root = Path(os.path.realpath(str(cwd)))
    cfg = load_config(root)
    base_unavailable = False
    try:
        plan = make_plan(root, base=base, host=host, runnable=True)
    except (ValueError, RuntimeError):
        if gates_override is None or base is not None or do_grade or record_target:
            raise
        base_unavailable = True
        sc = lifestage.scenarios_for({"path": str(root)})
        plan = {
            **verify_grade.classify_diff([]),
            "pure_docs": False,
            "tests_only": False,
            "cwd": str(root),
            "sha": _git_head(root),
            "base": "",
            "host": _resolve_host(host, cfg, any(g in MAC_ONLY_GATES for g in gates_override)),
            "files": [],
            "scenarios": (sc or {}).get("items") or [],
        }
    eff_base = str(plan.get("base") or base or "")
    tier = plan["tier"] if tier_override == "auto" else tier_override
    gates = list(gates_override) if gates_override is not None else list(plan["required_gates"])
    if want_fuzz and "bughunt-fuzz" not in gates:
        gates.append("bughunt-fuzz")
    local_checks = _named_local_checks(root, gates, host, record_target, eff_base if gates_override is None else "")
    built_in = [g for g in gates if g in GATE_CMDS]
    deadline = time.monotonic() + budget_secs if budget_secs is not None else None
    sha = plan["sha"] or "working"
    local_out = Path(out_dir).expanduser().resolve() if out_dir else (gl_home() / "verify" / "tryout" / f"{workspace_slug(root)}-{sha[:10]}")
    local_out.mkdir(parents=True, exist_ok=True)
    remote_root = str(cfg.get("remote_root") or DEFAULT_REMOTE_ROOT)
    eff_reuse_ci = bool(cfg.get("reuse_ci", True)) if reuse_ci is None else bool(reuse_ci)
    eff_fail_fast = bool(cfg.get("fail_fast", True)) if fail_fast is None else bool(fail_fast)
    tree_hash, base_sha = ("", "") if base_unavailable else _tree_and_base(root, eff_base)
    committed = lifestage.committed_tree(root, sha)
    if deadline is not None:
        cfg["ci_wait_secs"] = min(tryout_worker.safe_int(cfg.get("ci_wait_secs"), 120), int((deadline - time.monotonic()) / 3))
    cached_map, pending = _resolve_cached_gates(root, sha, built_in, tree_hash, base_sha, use_cache,
                                               eff_reuse_ci and bool(committed and tree_hash == committed), cfg)
    shots = want_screenshots
    no_desktop: list[str] = []
    chosen_host = _pick_run_host(host, plan, cfg, gates_override, pending, shots, False, avoid_host=avoid_host)
    if not chosen_host:
        pending, no_desktop = _drop_windowed(pending, shots)
        shots = False
        chosen_host = _pick_run_host(host, plan, cfg, gates_override, pending, shots, False, avoid_host=avoid_host)
    had_mac_gates = any(g in MAC_ONLY_GATES for g in gates)

    with diag.span("tryout", op="run", tier=tier, runner="local" if chosen_host == "local" else "remote") as sp:
        try:
            bundle = _execute_pending_gates(
                chosen_host, root, local_out, pending, tier, remote_root, cfg,
                gates_override, False, shots, eff_fail_fast,
                had_mac_gates=had_mac_gates, budget_secs=max(1, deadline - time.monotonic()) if deadline else None,
                explicit_host=bool(host), avoid_host=avoid_host,
            )
        except SlotTimeout as e:  # no slot came free here: the longest wait of all
            sp["wait_secs"] = e.wait_secs
            raise
        sp["wait_secs"] = _wait_secs(bundle)
    if "test-ios-push" in pending and "test-ios" in built_in and "test-ios-push" not in built_in:
        pending = ["test-ios" if g == "test-ios-push" else g for g in pending]
        for g in bundle.get("gates") or ():
            if g.get("name") == "test-ios-push":
                g.update(name="test-ios", reused_ci=True)
    _resolve_infrastructure(bundle, pending, root, sha, cfg, eff_reuse_ci and bool(committed and tree_hash == committed), shots)
    after_tree, after_base = ("", "") if base_unavailable else _tree_and_base(root, eff_base)
    unchanged = bool(tree_hash and (tree_hash, base_sha) == (after_tree, after_base) and _git_head(root) == sha)
    sync_complete = (bundle.get("telemetry") or {}).get("sync_complete") is not False
    if use_cache and unchanged and tree_hash and sync_complete:
        for res in bundle.get("gates") or ():
            if isinstance(res, dict):
                gate_cache_store(tree_hash, base_sha, res)
    bundle = _merge_cached_into_bundle(bundle, built_in, cached_map)
    if no_desktop:
        bundle["unproven"] = [*(bundle.get("unproven") or ()), *no_desktop]
    if local_checks:
        remaining = max(0.0, deadline - time.monotonic()) if deadline is not None else None
        _append_local_checks(bundle, root, local_checks, sha, eff_base, remaining)
        unchanged = unchanged and _tree_and_base(root, eff_base) == (tree_hash, base_sha) and _git_head(root) == sha
    if require:
        _require_gates(bundle, gates or [g["name"] for g in local_checks], want_screenshots=want_screenshots)
    bundle["required_gates"] = [*plan["required_gates"], *(g["name"] for g in local_checks)]

    bundle["goal"] = goal
    bundle["sha"] = sha
    bundle["revision_verified"] = bool(unchanged and tree_hash == committed and sync_complete)
    bundle["tree"] = tree_hash
    bundle["diff_files"] = plan["files"]
    if "pure_docs" in plan:
        bundle["pure_docs"] = bool(plan["pure_docs"])
    if "tests_only" in plan:
        bundle["tests_only"] = bool(plan["tests_only"])
    if "file_count" in plan:
        bundle["file_count"] = int(plan["file_count"])
    if plan["scenarios"]:
        bundle["required_scenarios"] = plan["scenarios"]
    if plan["scenarios"] and not bundle.get("scenarios"):
        bundle["scenarios"] = [{"name": s, "ok": None, "note": "pinned scenario"} for s in plan["scenarios"]]
    if compare_base:
        comps = _compute_base_comparisons(local_out, gl_home() / "verify" / "tryout" / "base-shots")
        if comps:
            bundle["comparisons"] = comps
    state_io.write_json_atomic(local_out / "bundle.json", bundle, indent=2)

    grade_rep = None
    if (bundle.get("telemetry") or {}).get("gui_busy"):
        bundle["bundle_path"] = str(local_out / "bundle.json")
        return bundle
    if do_grade or record_target:
        grade_rep = verify_grade.grade_bundle(bundle)
        state_io.write_json_atomic(local_out / "grade.json", grade_rep, indent=2)
        bundle["grade_report"] = grade_rep
    if record_target:
        bundle["recorded"] = _record_tryout_result(record_target, sha, tier, chosen_host, bundle, grade_rep, workspace=str(root))
    bundle["bundle_path"] = str(local_out / "bundle.json")
    return bundle


def _watch_gui_queue(stop, host, remote_root, row):
    """Keep dashboard reads local while the SSH runner waits on a test Mac."""
    import fullsend  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    label = workspace_slug(row["path"])
    previous = None
    while not stop.wait(10) and fullsend.generation(row) == row["generation"]:
        status = remote_status(host, remote_root)
        if stop.is_set() or not status.get("ok"):
            continue
        position = next((w["position"] for w in status.get("gui_queue", []) if w.get("label") == label), None)
        if not position and any(s.get("label") == label for s in status.get("pools", {}).get("gui", [])):
            return
        if position:
            with ws_state.lock():
                card = ws_state.load(row["card"])
                if stop.is_set() or card.get("id") != row["id"]:
                    return
                card["gui_queue"] = {"position": position, "ts": time.time(), "generation": row["generation"]}
                if position != previous:
                    ws_state.append_activity(card, f"Waiting for test Mac · Position {position}", kind="verify")
                    previous = position
                ws_state.save(card)


def _remote_command(host, cmd, timeout, root, remote_root):
    import fullsend  # noqa: PLC0415
    member = fullsend.member(str(root))
    stop = threading.Event()
    if member and member.get("generation"):
        row = {**member, "path": str(root)}
        threading.Thread(target=_watch_gui_queue, args=(stop, host, remote_root, row), daemon=True).start()
    held, ours = os.pipe()  # nothing is ever written: `ours` closes when this process ends, however it ends
    try:
        return _ssh_run(host, cmd, timeout=timeout, stdin=held)
    finally:
        os.close(held)
        os.close(ours)
        stop.set()


def _run_remote_tryout(
    host: str, root: Path, local_out: Path, gates: list[str], tier: str,
    remote_root: str, cfg: dict[str, Any], want_fuzz: bool, want_screenshots: bool,
    fail_fast: bool = True, split_pools: bool = True,
    ssh_timeout: int = 1200, slot_wait_secs: int | None = None,
    budget_secs: float | None = None,
) -> dict[str, Any]:
    t_start = time.monotonic()
    run_id = _run_id(root)
    synced = sync_to_remote(host, root, remote_root=remote_root, run_id=run_id)
    if not synced.get("ok"):
        return {"ok": False, "tier": tier, "runner": host, "gates": [], "screenshots": [],
                "defects": [], "unproven": [f"remote host {host} unreachable or sync failed: {synced.get('error', '')}"],
                "telemetry": {"sync_ok": False}}
    r_path = synced["remote_path"]
    r_out = f"{remote_root}/runs/{run_id}"
    r_locks = f"{remote_root}/locks"
    r_out_sh, r_locks_sh = _remote_shell_path(r_out), _remote_shell_path(r_locks)
    flags = [
        "_exec-local", "--cwd", shlex.quote(r_path), "--out", r_out_sh, "--slot-dir", r_locks_sh,
        "--tier", shlex.quote(tier), "--gates", shlex.quote(",".join(gates)),
        "--max-slots", str(host_max_slots(cfg, host)),
        "--min-free-gb", str(float(cfg.get("min_free_gb") or DEFAULT_MIN_FREE_GB)),
        "--gc-hours", str(float(cfg.get("gc_hours") or DEFAULT_GC_HOURS)),
        "--runner-label", shlex.quote(host),
    ]
    if want_fuzz:
        flags.append("--fuzz")
    if want_screenshots:
        flags.append("--screenshots")
    # Pass new options via env vars so older PR branches' scripts/tryout.py _exec-local ignore them cleanly instead of argparse exit 2.
    gate_secs_json = json.dumps(_effective_gate_secs(cfg), separators=(",", ":"))
    env_bits = [
        f"GREENLIGHT_GUI_ASSIGNMENT={shlex.quote(workspace_slug(root))}",
        "GREENLIGHT_TRYOUT_HELD_STDIN=1",
        f"GREENLIGHT_TRYOUT_GATE_SECS={shlex.quote(gate_secs_json)}",
    ]
    if cap := host_heavy_slots(cfg, host):
        env_bits.append(f"GREENLIGHT_TRYOUT_HEAVY_SLOTS={cap}")
    if split_pools:
        env_bits.append("GREENLIGHT_TRYOUT_SPLIT_POOLS=1")
    if not fail_fast:
        env_bits.append("GREENLIGHT_TRYOUT_FAIL_FAST=0")
    if slot_wait_secs is not None:
        env_bits.append(f"GREENLIGHT_TRYOUT_SLOT_WAIT={max(1, int(slot_wait_secs))}")
    eff_ssh_to = ssh_timeout
    if slot_wait_secs is None:
        # The remote Mac may auto-limit itself. A CPU or GUI job can then queue behind a simulator.
        eff_ssh_to += (ios_queue_secs(cfg) // 3) * min(3, len(gates) + int(want_screenshots))
    eff_budget = _finite_budget(budget_secs)
    if eff_budget is not None:
        rem_b = max(1, int(eff_budget - (time.monotonic() - t_start)))
        # Keep remote budget strictly below SSH timeout so remote finishes, flushes JSON, and cleans up before SSH kills it.
        remote_b = max(1, rem_b - 15)
        env_bits.append(f"GREENLIGHT_TRYOUT_BUDGET_SECS={remote_b}")
        eff_ssh_to = max(30, remote_b + 20)
    env_prefix = (f"export {' '.join(env_bits)}; " if env_bits else "")
    py_cmd = f"python3 {shlex.quote(r_path)}/scripts/tryout.py {' '.join(flags)}"
    # The run removes its own tree when it ends, which it does early if this side goes away (_stop_when_client_goes)
    # (`caffeinate … || py` ran every gate twice when one failed, and printed two JSON documents)
    cmd = (f"{REMOTE_PATH_EXPORT}{env_prefix}if command -v caffeinate >/dev/null 2>&1; then caffeinate -dimsu -- {py_cmd}; else {py_cmd}; fi; "
           f"rc=$?; rm -rf {shlex.quote(r_path)}; exit $rc")
    p = _remote_command(host, cmd, eff_ssh_to, root, remote_root)
    raw = p.stdout.decode(errors="replace").strip()
    err = p.stderr.decode(errors="replace").strip()
    res: dict[str, Any]
    try:
        parsed = json.loads(raw) if raw else {"ok": False, "error": err[:300] or f"remote tryout exited {p.returncode}"}
        res = parsed if isinstance(parsed, dict) else {"ok": False, "error": "unexpected remote tryout response"}
    except ValueError:
        res = {"ok": False, "error": (err or raw)[:300] or "remote tryout returned non-JSON"}
    if not isinstance(res.get("telemetry"), dict):
        res["telemetry"] = {}
    res["telemetry"]["sync_complete"] = synced.get("complete")
    res["telemetry"]["ssh_rc"] = p.returncode
    if not isinstance(res.get("gates"), list):
        res["gates"] = []
    if p.returncode == 124 and eff_budget is not None:
        res["telemetry"]["budget_exceeded"] = True
    # Pull back artifacts (screenshots + bundle.json) and rewrite local screenshot paths
    resolved_out_p = _ssh_run(host, f"cd {r_out_sh} && pwd", timeout=20)
    resolved_out = resolved_out_p.stdout.decode(errors="replace").strip().splitlines()[-1] if resolved_out_p.returncode == 0 and resolved_out_p.stdout.strip() else ""
    if resolved_out and _pull_dir_tar(host, resolved_out, local_out):
        raw_shots = res.get("screenshots")
        shot_list = raw_shots if isinstance(raw_shots, list) else []
        res["screenshots"] = [str(local_out / "screenshots" / Path(str(s)).name) for s in shot_list
                              if (local_out / "screenshots" / Path(str(s)).name).is_file()]
    if res.get("error"):
        raw_unp = res.get("unproven")
        unp_list = list(raw_unp) if isinstance(raw_unp, list) else []
        unp_list.append(f"remote tryout error on {host}: {res['error']}")
        res["unproven"] = unp_list
    res.setdefault("tier", tier)
    res.setdefault("runner", host)
    return res


ALLOWED_REROUTE_REASONS = frozenset({
    "infrastructure", "window_ended", "disabled", "unplugged", "screen_locked", "host_dropped",
    "worker_dropped_job", "worker_fetch_failed", "worker_error",
    "artifact_upload_failed", "sensor_error", "cancelled", "unknown",
})


def _unpack_worker_artifacts(jdir: Path, local_out: Path, res: dict[str, Any], *, want_screenshots: bool = False) -> None:
    raw_shots = [str(s) for s in (res.get("screenshots") or ()) if str(s)]
    art_path = jdir / "artifacts.tar.gz"
    artifact_err = False
    if art_path.is_file():
        try:
            tryout_worker.safe_extract_tar(
                art_path.read_bytes(), local_out,
                allow_symlinks=False, max_bytes=tryout_worker.MAX_ARTIFACT_BYTES,
            )
        except Exception:  # noqa: BLE001 - corrupt or unsafe artifact archive fails closed
            artifact_err = True
    unpacked = [
        str(local_out / "screenshots" / Path(s).name)
        for s in raw_shots
        if (local_out / "screenshots" / Path(s).name).is_file()
    ]
    res["screenshots"] = unpacked
    missing_shots = (bool(raw_shots) and len(unpacked) < len(raw_shots)) or artifact_err
    missing_expected = want_screenshots and not res.get("reroute_reason") and bool(res.get("ok")) and not unpacked
    if missing_shots or missing_expected:
        unp = list(res.get("unproven") or ())
        unp.append("worker screenshot artifacts missing or corrupt")
        res["unproven"] = unp
        res["ok"] = False
        if want_screenshots and not res.get("reroute_reason"):
            res["reroute_reason"] = "artifact_upload_failed"
            res["reroute_screenshots"] = True


def _worker_drop_result(
    host: str, tier: str, gates: list[str], want_screenshots: bool, want_fuzz: bool,
    reason: str, detail: str,
) -> dict[str, Any]:
    return {
        "ok": False, "tier": tier, "runner": host, "gates": [], "screenshots": [],
        "defects": [], "unproven": [detail], "telemetry": {"worker_reason": reason},
        "reroute_reason": reason, "reroute_gates": list(gates),
        "reroute_screenshots": want_screenshots, "reroute_fuzz": want_fuzz,
    }


def _poll_worker_job(
    host: str, wid: str, jid: str, tier: str, gates: list[str],
    want_screenshots: bool, want_fuzz: bool, deadline: float | None,
    *, poll_secs: float = 0.5, claim_timeout: float = tryout_worker.WORKER_CLAIM_TIMEOUT,
    stale_secs: float = tryout_worker.WORKER_STALE_SECS,
    lease_grace: float = tryout_worker.WORKER_LEASE_GRACE,
) -> dict[str, Any]:
    root = tryout_root()
    jdir = tryout_worker.job_dir(root, wid, jid)
    enqueued_m = time.monotonic()
    while True:
        res_file = jdir / "result.json"
        if res_file.is_file():
            parsed = state_io.read_json(res_file, None)
            if isinstance(parsed, dict):
                return parsed
        if deadline is not None and time.monotonic() >= deadline:
            tryout_worker.server_cancel_job(root, wid, jid, "budget_exceeded")
            return {"ok": False, "tier": tier, "runner": host, "gates": [], "screenshots": [],
                    "defects": [], "unproven": ["worker tryout budget exceeded"],
                    "telemetry": {"budget_exceeded": True}}
        meta = state_io.read_json(jdir / "job.json", {})
        status_now = tryout_worker.server_read_status(root, wid)
        now_t = time.time()
        fresh, _ = tryout_worker._server_ts_fresh(status_now or {}, now_t, stale_secs) if isinstance(status_now, dict) else (False, 0.0)
        if not fresh:
            tryout_worker.server_cancel_job(root, wid, jid, "host_dropped")
            return _worker_drop_result(host, tier, gates, want_screenshots, want_fuzz, "host_dropped", f"worker {host} dropped off mid-job")
        if isinstance(meta, dict):
            st_name = meta.get("status")
            if st_name == "pending":
                if (status_now or {}).get("enabled") is not True:
                    tryout_worker.server_cancel_job(root, wid, jid, "disabled")
                    return _worker_drop_result(host, tier, gates, want_screenshots, want_fuzz, "disabled", f"worker {host} disabled before claim")
                if (time.monotonic() - enqueued_m) >= claim_timeout:
                    tryout_worker.server_cancel_job(root, wid, jid, "host_dropped")
                    return _worker_drop_result(host, tier, gates, want_screenshots, want_fuzz, "host_dropped", f"worker {host} did not claim job within {int(claim_timeout)}s")
            elif st_name == "claimed" and isinstance(status_now, dict) and isinstance(status_now.get("active_jobs"), list):
                claimed_at = tryout_worker.safe_float(meta.get("claimed_at"), 0.0) or 0.0
                srv_ts = tryout_worker.safe_float(status_now.get("server_ts"), 0.0) or 0.0
                if claimed_at > 0 and (srv_ts - claimed_at) >= lease_grace and jid not in status_now["active_jobs"] and not res_file.is_file():
                    tryout_worker.server_cancel_job(root, wid, jid, "worker_dropped_job")
                    return _worker_drop_result(host, tier, gates, want_screenshots, want_fuzz, "worker_dropped_job", f"worker {host} stopped reporting claimed job {jid}")
        time.sleep(poll_secs)


def _claim_wait(wid: str, jid: str) -> float:
    """How long a job sat before its worker took it (this host's clock at both ends), or until now when none did."""
    meta = state_io.read_json(tryout_worker.job_dir(tryout_root(), wid, jid) / "job.json", {})
    sent = tryout_worker.safe_float(meta.get("enqueued_at")) if isinstance(meta, dict) else None
    return max(0.0, (tryout_worker.safe_float(meta.get("claimed_at")) or time.time()) - sent) if sent else 0.0


def _run_worker_tryout(
    host: str, root: Path, local_out: Path, gates: list[str], tier: str,
    cfg: dict[str, Any], want_fuzz: bool, want_screenshots: bool,
    fail_fast: bool = True, split_pools: bool = True,
    ssh_timeout: int = 1200, slot_wait_secs: int | None = None,
    budget_secs: float | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    wid = tryout_worker.worker_id_of(host)
    ws_root = Path(os.path.realpath(str(root)))
    files = _collect_sync_files(ws_root)
    tracked = subprocess.run(["git", "-C", str(ws_root), "ls-files", "--cached", "-z"], capture_output=True, text=True, timeout=30)
    complete = tracked.returncode == 0 and {Path(f) for f in tracked.stdout.split("\0") if f} <= set(files)
    tar_bytes = _tar_bytes(ws_root, files)
    jid = _run_id(ws_root)
    eff_budget = _finite_budget(budget_secs)
    if slot_wait_secs is None:
        ssh_timeout += (ios_queue_secs(cfg) // 3) * min(3, len(gates) + int(want_screenshots))
    hard_deadline = (t0 + eff_budget) if eff_budget is not None else (t0 + max(60, ssh_timeout))
    worker_budget: float | None = None
    if eff_budget is not None:
        rem_now = max(1.0, hard_deadline - time.monotonic())
        margin = min(15.0, max(1.0, eff_budget * 0.2)) if rem_now > 5.0 else 0.0
        worker_budget = max(1.0, rem_now - margin)
    spec = {
        "job_id": jid, "tier": tier, "gates": list(gates),
        "want_fuzz": want_fuzz, "want_screenshots": want_screenshots,
        "needs_window": tryout_worker.needs_window(gates, want_screenshots=want_screenshots, want_fuzz=want_fuzz),
        "fail_fast": fail_fast, "split_pools": split_pools,
        "max_slots": host_max_slots(cfg, host),
        "heavy_slots": host_heavy_slots(cfg, host),
        "min_free_gb": float(cfg.get("min_free_gb") or DEFAULT_MIN_FREE_GB),
        "gc_hours": float(cfg.get("gc_hours") or DEFAULT_GC_HOURS),
        "slot_wait_secs": slot_wait_secs, "budget_secs": worker_budget,
        "gate_secs": _effective_gate_secs(cfg),
        "runner_label": host,
    }
    tryout_worker.server_enqueue_job(tryout_root(), wid, spec, tar_bytes)
    try:
        res = _poll_worker_job(host, wid, jid, tier, gates, want_screenshots, want_fuzz, hard_deadline)
    except BaseException:
        with contextlib.suppress(Exception):
            tryout_worker.server_cancel_job(tryout_root(), wid, jid, "cancelled")
        raise
    if not isinstance(res.get("telemetry"), dict):
        res["telemetry"] = {}
    res["telemetry"]["sync_complete"] = complete
    res["telemetry"]["wait_secs"] = round(_wait_secs(res) + _claim_wait(wid, jid), 1)
    res.setdefault("tier", tier)
    res.setdefault("runner", host)
    _unpack_worker_artifacts(tryout_worker.job_dir(tryout_root(), wid, jid), local_out, res, want_screenshots=want_screenshots)
    return res


def _reroute_info(res: dict[str, Any], gates: list[str], want_screenshots: bool, want_fuzz: bool) -> tuple[str, list[str], bool, bool]:
    reason = str(res.get("reroute_reason") or "").strip()
    if reason:
        rem_g = [str(g) for g in (res.get("reroute_gates") or ()) if str(g).strip()]
        return reason, rem_g, bool(res.get("reroute_screenshots")), bool(res.get("reroute_fuzz"))
    raw_tel = res.get("telemetry")
    tel: dict[str, Any] = raw_tel if isinstance(raw_tel, dict) else {}
    if res.get("defects"):
        return "", [], False, False
    if any(verify_grade.infrastructure_reason(g) for g in res.get("gates") or ()):
        done = {g["name"] for g in res["gates"] if g.get("ok")}
        rem_g = [g for g in gates if g not in done]
        return "infrastructure", rem_g, want_screenshots and tel.get("screenshots_complete") is not True, want_fuzz and "bughunt-fuzz" in rem_g
    if not res.get("ok") and (tel.get("sync_ok") is False or tel.get("ssh_rc") in (124, 255)):
        lost = "infrastructure" if tel.get("ssh_rc") == 124 else "host_dropped"
        done = {str(g.get("name") or "") for g in (res.get("gates") or ()) if isinstance(g, dict) and not g.get("aborted")}
        rem_g = [g for g in gates if g not in done]
        shots_done = tel.get("screenshots_complete") is True
        return lost, rem_g, want_screenshots and not shots_done, want_fuzz and ("bughunt-fuzz" in rem_g)
    return "", [], False, False


def _merge_failover_bundles(
    prev: dict[str, Any], nxt: dict[str, Any], tier: str, prev_host: str, reason: str,
) -> dict[str, Any]:
    nxt_names = {str(g.get("name") or "") for g in (nxt.get("gates") or ()) if isinstance(g, dict)}
    prev_kept = [
        g for g in (prev.get("gates") or ())
        if isinstance(g, dict) and not g.get("aborted") and str(g.get("name") or "") not in nxt_names
    ]
    gates = [*prev_kept, *(nxt.get("gates") or ())]
    nxt_reran_shots = bool(prev.get("reroute_screenshots")) or bool(nxt.get("screenshots"))
    prev_shots = [] if nxt_reran_shots else list(prev.get("screenshots") or ())
    shots = [*prev_shots, *(nxt.get("screenshots") or ())]
    prev_defects = [
        d for d in (prev.get("defects") or ())
        if not any(f"`{n}`" in str(d) for n in nxt_names)
    ]
    defects = [*prev_defects, *(nxt.get("defects") or ())]
    drop_unp = ("unreachable or sync failed", "remote tryout error on", "screenshots cancelled", "dropped off mid-job", "disabled before claim",
                "did not claim job", "stopped reporting claimed job", "worker failed to fetch",
                "worker execution error", "worker artifact upload failed", "worker screenshot artifacts missing")
    prev_unp = [u for u in (prev.get("unproven") or ()) if not any(tok in str(u) for tok in drop_unp)]
    unproven = [*prev_unp, *(nxt.get("unproven") or ())]
    tel = {**(prev.get("telemetry") or {}), **(nxt.get("telemetry") or {})}
    tel["wait_secs"] = round(_wait_secs(prev) + _wait_secs(nxt), 1)
    tel["gates_passed"] = sum(1 for g in gates if g.get("ok"))
    tel["gates_failed"] = sum(1 for g in gates if not g.get("ok"))
    tel["rerouted_from"] = prev_host
    tel["reroute_reason"] = reason
    runner = f"{prev_host}->{nxt.get('runner', '')}" if prev_kept else str(nxt.get("runner") or "")
    ok = bool(nxt.get("ok")) and all(g.get("ok") for g in gates) and not defects and not tel.get("budget_exceeded")
    return {
        "ok": ok, "tier": tier, "runner": runner, "gates": gates, "screenshots": shots,
        "defects": defects, "unproven": unproven, "telemetry": tel, "ts": int(time.time()),
    }


def _run_remote_with_failover(
    chosen_host: str, hosts: list[str], root: Path, local_out: Path, gates: list[str], tier: str,
    remote_root: str, cfg: dict[str, Any], want_fuzz: bool, want_screenshots: bool,
    fail_fast: bool = True, split_pools: bool = True,
    ssh_timeout: int = 1200, slot_wait_secs: int | None = None,
    budget_secs: float | None = None, allow_failover: bool = True, *, retried: bool = False,
) -> dict[str, Any]:
    eff_budget = _finite_budget(budget_secs)
    hard_deadline = (time.monotonic() + eff_budget) if eff_budget is not None else None

    def _rem_budget() -> float | None:
        if hard_deadline is None:
            return None
        return max(0.0, hard_deadline - time.monotonic())

    def _dispatch(target: str, cur_gates: list[str], cur_fuzz: bool, cur_shots: bool, cur_budget: float | None) -> dict[str, Any]:
        if target == "local":
            local_slots = int(cfg.get("local_max_slots") or default_local_max_slots())
            min_free = float(cfg.get("min_free_gb") or DEFAULT_MIN_FREE_GB)
            gc_hours = float(cfg.get("gc_hours") or DEFAULT_GC_HOURS)
            return exec_local(
                cwd=root, out_dir=local_out, gates=cur_gates, tier=tier, slot_dir=tryout_root() / "locks",
                max_slots=local_slots, heavy_slots=host_heavy_slots(cfg, "local"), min_free_gb=min_free, want_fuzz=cur_fuzz, want_screenshots=cur_shots,
                gc_hours=gc_hours, runner_label="local", fail_fast=fail_fast, split_pools=split_pools,
                slot_wait_secs=slot_wait_secs, budget_secs=cur_budget,
            )
        if tryout_worker.is_worker_host(target):
            return _run_worker_tryout(
                target, root, local_out, cur_gates, tier, cfg, cur_fuzz, cur_shots,
                fail_fast=fail_fast, split_pools=split_pools, ssh_timeout=ssh_timeout,
                slot_wait_secs=slot_wait_secs, budget_secs=cur_budget,
            )
        return _run_remote_tryout(
            target, root, local_out, cur_gates, tier, remote_root, cfg, cur_fuzz, cur_shots,
            fail_fast=fail_fast, split_pools=split_pools, ssh_timeout=ssh_timeout,
            slot_wait_secs=slot_wait_secs, budget_secs=cur_budget,
        )

    res = _dispatch(chosen_host, gates, want_fuzz, want_screenshots, _rem_budget())
    if not allow_failover:
        return res
    reason, rem_gates, rem_shots, rem_fuzz = _reroute_info(res, gates, want_screenshots, want_fuzz)
    # Missing evidence is retried once. A job goes on to a third host only if both SSH hosts before it were lost with
    # nothing run: a worker's own `reroute_reason` can mean it was lost mid-job, also with no gates to show.
    ran_nothing = reason == "host_dropped" and not res.get("gates") and not res.get("reroute_reason")
    if retried and not ran_nothing:
        return res
    if not reason or (not rem_gates and not rem_shots and not rem_fuzz):
        return res
    rem_b = _rem_budget()
    if hard_deadline is not None and (rem_b is None or rem_b <= 1.0):
        tel = {**(res.get("telemetry") or {}), "budget_exceeded": True}
        return {**res, "ok": False, "telemetry": tel}
    tried = {chosen_host}
    rem_pool = _pool_for_gates(rem_gates, rem_shots, rem_fuzz)
    rem_win = tryout_worker.needs_window(rem_gates, want_screenshots=rem_shots, want_fuzz=rem_fuzz)
    candidates = _normalize_candidates(hosts, exclude=tried)
    if not candidates:
        return res
    fallback = select_remote_host(candidates, cfg, pool=rem_pool, needs_window=rem_win)
    lost: list[str] = []
    if not fallback and _windowless_hosts(cfg):
        rem_gates, lost = _drop_windowed(rem_gates, rem_shots)
        rem_shots = rem_fuzz = False
        fallback = select_remote_host(candidates, cfg, pool=_pool_for_gates(rem_gates, False, False)) if rem_gates else ""
    if lost:
        res = {**res, "ok": False, "unproven": [*(res.get("unproven") or ()), *lost]}
    if not fallback or fallback in tried:
        return res
    safe_reason = reason if reason in ALLOWED_REROUTE_REASONS else "unknown"
    diag.event("tryout", op="reroute", reason=safe_reason)
    try:
        # A lone desktop host is picked unprobed: if it's down too, go on, so a windowless one still gets its jobs.
        nxt = _run_remote_with_failover(
            fallback, candidates, root, local_out, rem_gates, tier, remote_root, cfg, rem_fuzz, rem_shots,
            fail_fast=fail_fast, split_pools=split_pools, ssh_timeout=ssh_timeout, slot_wait_secs=slot_wait_secs,
            budget_secs=_rem_budget(), allow_failover=ran_nothing and bool(_windowless_hosts(cfg)), retried=True,
        )
    except SlotTimeout as e:
        total_wait = _wait_secs(res) + e.wait_secs
        merged = (
            _merge_failover_bundles(res, e.partial, tier, chosen_host, safe_reason)
            if isinstance(e.partial, dict)
            else dict(res)
        )
        tel = {**(merged.get("telemetry") or {}), "wait_secs": round(total_wait, 1)}
        merged = {**merged, "ok": False, "telemetry": tel}
        raise SlotTimeout(str(e), total_wait, partial=merged) from e
    merged = _merge_failover_bundles(res, nxt, tier, chosen_host, safe_reason)
    return {**merged, "ok": False} if lost else merged


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tryout.py", description="Remote & local try-out verification runner")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("configured", help="Exit 0 for a configured remote, 3 for none, 1 on error")
    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--host", default="")
    p_doc.add_argument("--min-free-gb", type=float, default=DEFAULT_MIN_FREE_GB)
    p_doc.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status")
    p_st.add_argument("--host", default="")
    p_st.add_argument("--json", action="store_true")

    p_gc = sub.add_parser("gc")
    p_gc.add_argument("--host", default="")
    p_gc.add_argument("--max-age-hours", type=float, default=DEFAULT_GC_HOURS)
    p_gc.add_argument("--json", action="store_true")

    p_pl = sub.add_parser("plan")
    p_pl.add_argument("--cwd", default=".")
    p_pl.add_argument("--base", default=None)
    p_pl.add_argument("--host", default="")
    p_pl.add_argument("--json", action="store_true")

    profile = sub.add_parser("profile", help="Run a repository profile’s trusted verification checks")
    profile.add_argument("name")
    profile.add_argument("--cwd", default=".")
    profile.add_argument("--base", default="main")
    p_run = sub.add_parser("run")
    p_run.add_argument("--cwd", default=".")
    p_run.add_argument("--host", default="")
    p_run.add_argument("--base", default=None)
    p_run.add_argument("--tier", default="auto", choices=("auto", "python", "web", "ios", "swift", "macos", "full", "docs"))
    p_run.add_argument("--gates", default=None, help="Comma-separated gate names (overrides diff-inferred gates)")
    p_run.add_argument("--fuzz", action="store_true", help="Include short bughunt fuzz soak on macOS")
    p_run.add_argument("--screenshots", action="store_true", help="Capture light/dark --uitest screenshots on macOS")
    p_run.add_argument("--compare-base", action="store_true", help="Compute PNG diffs against cached base screenshots")
    p_run.add_argument("--grade", action="store_true", help="Run rubric grading on the evidence bundle")
    p_run.add_argument("--record", default="", help="Record graded verdict to greenlight.py verify (<project>#<iid>)")
    p_run.add_argument("--goal", default="")
    p_run.add_argument("--out", default="")
    p_run.add_argument("--reuse-ci", action=argparse.BooleanOptionalAction, default=None, help="Reuse green CI checks on exact clean HEAD SHA")
    p_run.add_argument("--no-cache", action="store_true", help="Bypass the persistent tree-keyed gate cache")
    p_run.add_argument("--fail-fast", dest="fail_fast", action="store_true", default=None, help="Abort remaining gates on first failure (default)")
    p_run.add_argument("--no-fail-fast", dest="fail_fast", action="store_false", help="Run all gates even after an earlier failure")
    p_run.add_argument("--require", action="store_true", help="Fail unless every --gates (or diff-required) gate passed and nothing went unproven")
    p_run.add_argument("--json", action="store_true")

    sub.add_parser("_ci-ui")
    p_wk = sub.add_parser("wake-schedule", help="Show the one-time sudo pmset command to wake a Mac before 03:00")
    p_wk.add_argument("--json", action="store_true")

    p_wr = sub.add_parser("_worker")
    p_wr.add_argument("action", choices=("heartbeat", "claim", "fetch", "upload-artifacts", "finish"))
    p_wr.add_argument("--id", dest="worker_id", required=True)
    p_wr.add_argument("--job", dest="job_id", default="")
    p_wr.add_argument("--sha256", dest="sha256", default="")

    p_ex = sub.add_parser("_exec-local")
    p_ex.add_argument("--cwd", required=True)
    p_ex.add_argument("--out", required=True)
    p_ex.add_argument("--slot-dir", required=True)
    p_ex.add_argument("--tier", default="python")
    p_ex.add_argument("--gates", default="lint,test-py")
    p_ex.add_argument("--max-slots", type=int, default=DEFAULT_MAX_SLOTS)
    p_ex.add_argument("--min-free-gb", type=float, default=DEFAULT_MIN_FREE_GB)
    p_ex.add_argument("--gc-hours", type=float, default=DEFAULT_GC_HOURS)
    p_ex.add_argument("--runner-label", default="local")
    p_ex.add_argument("--fuzz", action="store_true")
    p_ex.add_argument("--screenshots", action="store_true")
    p_ex.add_argument("--no-fail-fast", dest="fail_fast", action="store_false", default=True)
    p_ex.add_argument("--split-pools", action="store_true")
    return ap


def _parse_gates_override(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    gates = [g.strip() for g in raw.split(",") if g.strip()]
    if not gates:
        raise ValueError("--gates must name at least one gate")
    return gates


def _require_gates(res: dict[str, Any], gates: list[str], *, want_screenshots: bool = False) -> None:
    """`run --require`: any missing gate, unproven item, or missing screenshot fails closed."""
    if res.get("ok", True) is False:
        return
    if not gates:
        res["ok"] = False
        res["error"] = "no required gates specified"
        return
    ran = {r.get("name"): r.get("ok") for r in res.get("gates") or () if isinstance(r, dict)}
    missing = [g for g in gates if ran.get(g) is not True]
    if missing:
        res["ok"] = False
        res["error"] = f"required gates did not pass: {', '.join(missing)}"
        return
    unproven = [str(u) for u in (res.get("unproven") or ()) if u]
    if unproven:
        res["ok"] = False
        res["error"] = f"unproven items remain: {'; '.join(unproven)}"
        return
    if want_screenshots and not [s for s in (res.get("screenshots") or ()) if s]:
        res["ok"] = False
        res["error"] = "required screenshots were not captured"


@_unwind_on_kill()
def _ci_ui() -> int:
    """Keep the self-hosted runner and remote tryouts off each other's desktop; CI queues first."""
    from run_py_tests import run_in_group

    folder = Path(REMOTE_GUI_DIR).expanduser()
    print("Waiting for the native test desktop")
    with contextlib.ExitStack() as stack:
        stack.enter_context(acquire_slot(folder, wait_secs=GUI_WAIT_SECS, label=f"ci-{os.getpid()}", first=True))
        if cap := host_heavy_slots(load_config(), "local") or _small_mac_slots():
            stack.enter_context(_gui_slot(folder.with_name("heavy"), "", GUI_WAIT_SECS, first=True, slots=cap))
        for suffix, timeout in CI_UI_SECS.items():
            suite = f"tests/test_uitest{suffix}.py"
            print(f"Running {suite}")
            rc, _, _, timed_out = run_in_group([sys.executable, "-u", suite], timeout=timeout, stream=True)
            if timed_out:
                raise TimeoutError(f"{suite} exceeded {timeout}s")
            if rc:
                return rc
    return 0


def _handle_worker_cli(a: argparse.Namespace) -> int:
    root = tryout_root()
    act = a.action
    if act == "fetch":
        data = tryout_worker.server_fetch_source(root, a.worker_id, a.job_id)
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return 0
    if act == "upload-artifacts":
        data = sys.stdin.buffer.read()
        res = tryout_worker.server_store_artifacts(root, a.worker_id, a.job_id, data, expected_sha256=a.sha256)
    elif act == "heartbeat":
        payload = json.loads(sys.stdin.read() or "{}")
        res = tryout_worker.server_heartbeat(root, a.worker_id, payload if isinstance(payload, dict) else {})
    elif act == "claim":
        res = tryout_worker.server_claim_job(root, a.worker_id, a.job_id)
    else:
        payload = json.loads(sys.stdin.read() or "{}")
        res = tryout_worker.server_finish_job(root, a.worker_id, a.job_id, payload if isinstance(payload, dict) else {})
    print(json.dumps(res))
    return 0 if res.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    a = _build_parser().parse_args(argv)
    if a.cmd == "profile":
        import workbench
        return workbench.main(["check", a.name, "--cwd", a.cwd, "--base", a.base])
    try:
        if a.cmd == "configured":
            return 0 if configured_hosts(load_config(strict=True)) else 3
        if a.cmd == "_ci-ui":
            return _ci_ui()
        if a.cmd == "_worker":
            return _handle_worker_cli(a)
        if a.cmd == "wake-schedule":
            res = tryout_worker.wake_schedule_info()
        elif a.cmd in ("doctor", "status", "gc"):
            cfg = load_config(getattr(a, "cwd", "."))
            target_host = a.host or (configured_hosts(cfg)[:1] or ["local"])[0]
            if a.cmd == "doctor":
                res = remote_doctor(target_host, min_free_gb=a.min_free_gb, remote_root=cfg["remote_root"])
            elif a.cmd == "status":
                res = remote_status(target_host, remote_root=cfg["remote_root"])
            else:
                res = remote_gc(target_host, max_age_hours=a.max_age_hours, remote_root=cfg["remote_root"])
        elif a.cmd == "plan":
            res = make_plan(a.cwd, base=a.base, host=a.host, runnable=True)
        elif a.cmd == "_exec-local":
            gates = [g.strip() for g in a.gates.split(",") if g.strip()]
            env_split = os.environ.get("GREENLIGHT_TRYOUT_SPLIT_POOLS") == "1"
            env_ff = os.environ.get("GREENLIGHT_TRYOUT_FAIL_FAST") != "0"
            env_wait = None
            env_budget: float | None = None
            env_gate_secs = _parse_env_gate_secs()
            with contextlib.suppress(ValueError):
                if os.environ.get("GREENLIGHT_TRYOUT_SLOT_WAIT"):
                    env_wait = max(1, int(os.environ["GREENLIGHT_TRYOUT_SLOT_WAIT"]))
            with contextlib.suppress(ValueError):
                if os.environ.get("GREENLIGHT_TRYOUT_BUDGET_SECS"):
                    val = float(os.environ["GREENLIGHT_TRYOUT_BUDGET_SECS"])
                    if math.isfinite(val):
                        env_budget = max(1.0, val)
            with _unwind_on_kill():  # SIGTERM/SIGHUP unwinds through run_in_group/_stop_group and _stop_shot_app
                _stop_when_client_goes()
                res = exec_local(
                    Path(a.cwd), Path(a.out), gates, a.tier, Path(a.slot_dir),
                    max_slots=a.max_slots, min_free_gb=a.min_free_gb,
                    heavy_slots=max(0, int(os.environ.get("GREENLIGHT_TRYOUT_HEAVY_SLOTS") or 0)),
                    want_fuzz=a.fuzz, want_screenshots=a.screenshots,
                    gc_hours=a.gc_hours, runner_label=a.runner_label,
                    fail_fast=a.fail_fast and env_ff, split_pools=a.split_pools or env_split,
                    slot_wait_secs=env_wait, budget_secs=env_budget,
                    gate_secs_override=env_gate_secs,
                )
        else:
            gates_ov = _parse_gates_override(a.gates)
            res = run_tryout(
                cwd=a.cwd, host=a.host, base=a.base, tier_override=a.tier, gates_override=gates_ov,
                want_fuzz=a.fuzz, want_screenshots=a.screenshots, compare_base=a.compare_base,
                do_grade=a.grade, record_target=a.record, goal=a.goal, out_dir=a.out,
                use_cache=not a.no_cache, reuse_ci=a.reuse_ci, fail_fast=a.fail_fast, require=a.require,
            )
    except (ValueError, RuntimeError, TimeoutError, OSError, subprocess.SubprocessError) as e:
        if isinstance(e, SlotTimeout) and isinstance(e.partial, dict):
            res = {
                **e.partial,
                "ok": False,
                "error": str(e),
                "telemetry": {**(e.partial.get("telemetry") or {}), "wait_secs": e.wait_secs},
            }
        else:
            res = {"ok": False, "error": str(e)}
            if isinstance(e, SlotTimeout):
                res["telemetry"] = {"wait_secs": e.wait_secs}  # the caller records it
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok", True) is not False else 1


if __name__ == "__main__":
    diag.install("tryout")
    sys.exit(main())
