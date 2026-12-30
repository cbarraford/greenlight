#!/usr/bin/env python3
"""Mac test-host policy, sensors, server-side job queue, and outbound pull worker for Greenlight.

Lets a personal Mac act as a second test host without enabling inbound SSH (Remote Login):
the Mac connects outbound over its existing SSH route to the Greenlight host, heartbeats its
live policy/power/screen/window state, pulls eligible jobs, runs them via `tryout.exec_local`,
and uploads results and artifacts back.

    tryout_worker.py run --server HOST [--id ID] [--remote-home P] [--remote-code P] [--policy F]
    tryout_worker.py status [--policy F] [--json]
    tryout_worker.py policy [--enable | --disable] [--gui-start HH:MM] [--gui-end HH:MM] [--policy F]
    tryout_worker.py wake-schedule [--json]

Stdlib only, Python 3.10+. Never runs `sudo` or modifies `pmset`.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timedelta
import hashlib
import io
import json
import math
import os
import platform
import plistlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gl import ssh_util, state_io  # noqa: E402
import diag  # noqa: E402

WORKER_PREFIX = "worker:"
WORKER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}\Z")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)\Z")

DEFAULT_GUI_START = "03:00"
DEFAULT_GUI_END = "08:30"
DEFAULT_REMOTE_ROOT = "~/.greenlight-tryout"
DEFAULT_REMOTE_HOME = "~/.greenlight"
DEFAULT_REMOTE_CODE = "~/.claude/skills/greenlight"
REMOTE_PATH_EXPORT = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH; '

WORKER_HEARTBEAT_SECS = 10.0
WORKER_STALE_SECS = 45.0
WORKER_CLAIM_TIMEOUT = 30.0
WORKER_LEASE_GRACE = 15.0
MAX_CLOCK_SKEW_SECS = 60.0
MIN_GUI_HEADROOM_SECS = 60.0
UNPLUG_GRACE_SECS = 15.0
SLEEP_JUMP_SECS = 30.0
MAX_SOURCE_BYTES = 256 * 1024 * 1024
MAX_ARTIFACT_BYTES = 200 * 1024 * 1024
MAX_TAR_MEMBERS = 50000
MAX_SYMLINK_HOPS = 40

WAKE_PMSET_CMD = "sudo pmset repeat wakeorpoweron MTWRFSU 02:58:00"
WAKE_CANCEL_CMD = "sudo pmset repeat cancel"
WAKE_CHECK_CMD = "pmset -g sched"

# Gates proven never to open a visible macOS window or take keyboard focus:
# - lint, test-py, test-js: pure CLI / headless Chromium
# - typecheck: mypy + swiftc CLI compiler only
# - test-webkit: headless Playwright WebKit (tests/js_harness.cjs defaults to headless)
# - test-ios: xcodegen + simctl clone + xcodebuild -destination id=<udid> test (headless CoreSimulator)
# Explicitly NOT windowless (kept off a personal Mac outside 03:00-08:30 local unlocked):
# - test-swift: --unittest creates visible NSWindows via orderFront(nil) (CoreOfflineTests.swift)
#   and orderBack(nil) (CoreTests.swift, VoiceTests.swift)
# - test-ui: launches --uitest app windows and calls focus/bringForward/activateApp
# - bughunt-fuzz, macos-test, macos-snap: launch macOS app windows
# - screenshots (--screenshots): launches --uitest app windows via uitest.py start
WINDOWLESS_GATES = frozenset({"lint", "test-py", "test-js", "typecheck", "test-webkit", "test-ios", "test-ios-push"})
INDEPENDENT_WINDOWLESS_MAC_GATES = frozenset({"test-ios", "test-ios-push", "test-webkit"})
IOS_GATES = frozenset({"test-ios", "test-ios-push"})
GUI_GATES = frozenset({"test-ui", "bughunt-fuzz", "macos-test", "macos-snap"})


# ---- Validation & pure policy helpers ----


def safe_float(val: Any, default: float | None = None) -> float | None:
    if isinstance(val, bool) or not isinstance(val, int | float):
        return default
    out = float(val)
    return out if math.isfinite(out) else default


def safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        return default
    return val


def is_worker_host(host: str) -> bool:
    return (host or "").strip().startswith(WORKER_PREFIX)


def validate_worker_id(wid: str) -> str:
    clean = (wid or "").strip()
    if not WORKER_ID_RE.fullmatch(clean):
        raise ValueError(f"invalid worker id: {wid!r}")
    return clean


def worker_id_of(host: str) -> str:
    h = (host or "").strip()
    if not h.startswith(WORKER_PREFIX):
        raise ValueError(f"not a worker host: {host!r}")
    return validate_worker_id(h[len(WORKER_PREFIX):])


def validate_job_id(jid: str) -> str:
    clean = (jid or "").strip()
    if not JOB_ID_RE.fullmatch(clean):
        raise ValueError(f"invalid job id: {jid!r}")
    return clean


def default_worker_id() -> str:
    raw = socket.gethostname().split(".")[0].lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", raw).strip(".-_")[:40]
    return cleaned if cleaned and WORKER_ID_RE.fullmatch(cleaned) else "mac-worker"


def needs_window(gates: list[str] | set[str] | tuple[str, ...], want_screenshots: bool = False, want_fuzz: bool = False) -> bool:
    """Fail-closed check: True if any gate is not proven windowless or if screenshots/fuzz are requested."""
    return bool(want_screenshots or want_fuzz or any(g not in WINDOWLESS_GATES for g in gates))


def pool_for_gates(gates: list[str] | set[str] | tuple[str, ...], want_screenshots: bool = False, want_fuzz: bool = False) -> str:
    """Resource pool ('gui', 'ios', or 'cpu') for a gate set; distinct from desktop-window policy (`needs_window`)."""
    if want_screenshots or want_fuzz or any(g in GUI_GATES for g in gates):
        return "gui"
    if IOS_GATES.intersection(gates):
        return "ios"
    return "cpu"


def job_pool(meta: dict[str, Any]) -> str:
    """Infer the tryout pool ('gui', 'ios', 'cpu', or '') targeted by a server job spec."""
    raw_gates = meta.get("gates")
    gates = [str(g) for g in raw_gates if isinstance(g, str)] if isinstance(raw_gates, list) else []
    want_shots = meta.get("want_screenshots") is True
    want_fuzz = meta.get("want_fuzz") is True
    if gates or want_shots or want_fuzz:
        return pool_for_gates(gates, want_screenshots=want_shots, want_fuzz=want_fuzz)
    explicit = meta.get("pool")
    return explicit if explicit in ("cpu", "ios", "gui") else ""


def parse_hhmm(raw: str | None, default: tuple[int, int]) -> tuple[int, int]:
    m = _HHMM_RE.fullmatch((raw or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else default


def gui_window_state(
    now: datetime | None = None,
    start_hm: tuple[int, int] = (3, 0),
    end_hm: tuple[int, int] = (8, 30),
) -> dict[str, Any]:
    """Whether `now` (local time) falls inside `[start_hm, end_hm)` and seconds left until `end_hm`."""
    dt = now if now is not None else datetime.now().astimezone()
    start_m = start_hm[0] * 60 + start_hm[1]
    end_m = end_hm[0] * 60 + end_hm[1]
    cur_m = dt.hour * 60 + dt.minute + dt.second / 60.0
    if start_m == end_m:
        return {"in_window": False, "secs_remaining": 0.0, "end_ts": None}
    if start_m < end_m:
        if not (start_m <= cur_m < end_m):
            return {"in_window": False, "secs_remaining": 0.0, "end_ts": None}
        end_dt = dt.replace(hour=end_hm[0], minute=end_hm[1], second=0, microsecond=0)
    else:
        if not (cur_m >= start_m or cur_m < end_m):
            return {"in_window": False, "secs_remaining": 0.0, "end_ts": None}
        end_dt = dt.replace(hour=end_hm[0], minute=end_hm[1], second=0, microsecond=0)
        if cur_m >= start_m:
            end_dt += timedelta(days=1)
    rem = max(0.0, (end_dt - dt).total_seconds())
    return {"in_window": rem > 0.0, "secs_remaining": round(rem, 2), "end_ts": end_dt.timestamp()}


def parse_ac_power(pmset_out: str) -> bool:
    """Fail-closed AC power check from `pmset -g batt` stdout."""
    text = pmset_out or ""
    if "Battery Power" in text:
        return False
    return "AC Power" in text


def parse_screen_locked(ioreg_bytes: bytes, *, expected_uid: int | None = None) -> bool:
    """Fail-closed screen-lock check from `ioreg -n Root -d1 -a` XML plist output."""
    if not ioreg_bytes:
        return True
    try:
        doc = plistlib.loads(ioreg_bytes)
    except Exception:  # noqa: BLE001 - xml.parsers.expat.ExpatError is not a ValueError
        return True
    if not isinstance(doc, dict):
        return True
    users = doc.get("IOConsoleUsers")
    if not isinstance(users, list) or not users:
        return True
    console_sessions = [u for u in users if isinstance(u, dict) and u.get("kCGSSessionOnConsoleKey") is True]
    if not console_sessions:
        return True
    if expected_uid is not None:
        uid_sessions = [u for u in console_sessions if "kCGSSessionUserIDKey" not in u or u.get("kCGSSessionUserIDKey") == expected_uid]
        if not uid_sessions:
            return True
        console_sessions = uid_sessions
    return any(u.get("CGSSessionScreenIsLocked") is not False and bool(u.get("CGSSessionScreenIsLocked", False)) for u in console_sessions)


def wake_schedule_info() -> dict[str, Any]:
    """One-time macOS admin command to wake the Mac before 03:00 (never executed automatically)."""
    return {
        "ok": True,
        "apply_command": WAKE_PMSET_CMD,
        "check_command": WAKE_CHECK_CMD,
        "cancel_command": WAKE_CANCEL_CMD,
        "note": (
            "Run `pmset -g sched` first to inspect any existing repeating schedule: `pmset repeat` replaces "
            "the current repeating schedule and `pmset repeat cancel` clears all repeating events. "
            "Waking at 02:58 while plugged in gives the worker two minutes to reconnect before the 03:00-08:30 "
            "app UI test window. Greenlight never runs sudo or pmset changes itself."
        ),
    }


# ---- Local policy file & Mac sensors ----


def policy_path(override: Path | None = None) -> Path:
    if override is not None:
        return override
    if env := os.environ.get("GREENLIGHT_TRYOUT_POLICY", "").strip():
        return Path(env).expanduser()
    return Path(DEFAULT_REMOTE_ROOT).expanduser() / "host-policy.json"


def load_policy(path: Path | None = None) -> dict[str, Any]:
    p = policy_path(path)
    raw = state_io.read_json(p, {})
    doc = raw if isinstance(raw, dict) else {}
    return {
        "enabled": doc.get("enabled") is True,
        "gui_start": str(doc.get("gui_start") or DEFAULT_GUI_START),
        "gui_end": str(doc.get("gui_end") or DEFAULT_GUI_END),
        "updated_at": doc.get("updated_at"),
    }


def save_policy(updates: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    p = policy_path(path)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with state_io.file_lock(p.parent / f".{p.name}.lock"):
        cur = load_policy(p)
        if "enabled" in updates:
            if not isinstance(updates["enabled"], bool):
                raise ValueError("policy enabled must be a boolean")
            cur["enabled"] = updates["enabled"]
        if "gui_start" in updates:
            hm = parse_hhmm(str(updates["gui_start"]), (3, 0))
            cur["gui_start"] = f"{hm[0]:02d}:{hm[1]:02d}"
        if "gui_end" in updates:
            hm = parse_hhmm(str(updates["gui_end"]), (8, 30))
            cur["gui_end"] = f"{hm[0]:02d}:{hm[1]:02d}"
        cur["updated_at"] = int(time.time())
        state_io.write_json_atomic(p, cur, indent=2, mode=0o600)
        return cur


def _read_mac_power() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        p = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return p.returncode == 0 and parse_ac_power(p.stdout)


def _read_mac_screen_locked() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        p = subprocess.run(["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True
    return True if p.returncode != 0 else parse_screen_locked(p.stdout, expected_uid=os.getuid())


def _local_pool_counts(root: Path) -> dict[str, int]:
    locks = root / "locks"
    gui = Path(DEFAULT_REMOTE_ROOT).expanduser() / "locks" / "gui"
    counts = {"flat": 0, "cpu": 0, "ios": 0, "gui": 0}
    for key, base in (("flat", locks), ("cpu", locks / "cpu"), ("ios", locks / "ios"), ("gui", gui)):
        with contextlib.suppress(OSError):
            if not base.is_dir():
                continue
            for d in sorted(base.glob("slot-*.lock")):
                if not state_io.reclaim_slot_if_dead(d):
                    counts[key] += 1
    return counts


def local_ram_gb() -> float | None:
    """This Mac's memory in GiB; None off a Mac or when it can't be read."""
    if sys.platform != "darwin":
        return None
    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
        p = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3)
        if p.returncode == 0 and p.stdout.strip().isdigit():
            return round(int(p.stdout.strip()) / (1 << 30), 2) or None
    return None


def local_sensors(
    root_dir: Path | None = None,
    policy_file: Path | None = None,
    *,
    now: datetime | None = None,
    min_free_gb: float = 5.0,
    ac_power_fn: Callable[[], bool] | None = None,
    screen_locked_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Snapshot this Mac's policy, power, screen lock, local 03:00-08:30 window, disk, tools, and pool occupancy."""
    root = root_dir or Path(DEFAULT_REMOTE_ROOT).expanduser()
    pol = load_policy(policy_file)
    start_hm = parse_hhmm(pol["gui_start"], (3, 0))
    end_hm = parse_hhmm(pol["gui_end"], (8, 30))
    win = gui_window_state(now, start_hm=start_hm, end_hm=end_hm)
    ac_ok = (ac_power_fn or _read_mac_power)()
    locked = (screen_locked_fn or _read_mac_screen_locked)()
    try:
        usage = shutil.disk_usage(str(root if root.exists() else Path.home()))
        free_gb = round(usage.free / (1 << 30), 2)
    except OSError:
        free_gb = 0.0
    tools = {
        k: bool(shutil.which(k))
        for k in ("swiftc", "xcodebuild", "xcodegen", "node", "uv", "python3", "git", "tmux", "caffeinate")
    }
    return {
        "ok": True,
        "os": platform.system(),
        "arch": platform.machine(),
        "ram_gb": local_ram_gb(),
        "cpus": os.cpu_count() or 1,
        "enabled": pol["enabled"],
        "gui_start": pol["gui_start"],
        "gui_end": pol["gui_end"],
        "ac_power": bool(ac_ok),
        "screen_locked": bool(locked),
        "in_gui_window": bool(win["in_window"]),
        "gui_secs_remaining": float(win["secs_remaining"]),
        "gui_end_ts": win["end_ts"],
        "free_gb": free_gb,
        "min_free_gb": min_free_gb,
        "disk_ok": free_gb >= min_free_gb,
        "tools": tools,
        "pools": _local_pool_counts(root),
        "client_ts": time.time(),
    }


# ---- Eligibility evaluation (used by server-side select_remote_host & doctor) ----


def _active_job_count(status: dict[str, Any]) -> int:
    raw_active = status.get("active_jobs")
    if isinstance(raw_active, list):
        return len(raw_active)
    return max(0, safe_int(raw_active, 0))


def _pool_busy_flags(
    status: dict[str, Any],
    pool: str,
    max_slots: int,
    *,
    job_load: dict[str, int] | None = None,
) -> tuple[bool, bool, int]:
    cap = max(1, safe_int(max_slots, 1))
    raw_pools = status.get("pools")
    pools: dict[str, Any] = raw_pools if isinstance(raw_pools, dict) else {}
    flat = max(0, safe_int(pools.get("flat"), 0))
    cpu = max(0, safe_int(pools.get("cpu"), 0))
    ios_n = max(0, safe_int(pools.get("ios"), 0))
    gui = max(0, safe_int(pools.get("gui"), 0))
    active_jobs = _active_job_count(status)
    load_in = job_load or {}
    pend_total = max(0, safe_int(load_in.get("pending_total"), 0))
    pend_pool = max(0, safe_int(load_in.get("pending_pool"), 0))
    claim_total = max(0, safe_int(load_in.get("claimed_total"), 0))
    claim_pool = max(0, safe_int(load_in.get("claimed_pool"), 0))
    total = max(flat + cpu + ios_n + gui, active_jobs, claim_total) + pend_total
    if pool in ("cpu", "ios", "gui"):
        pool_n = max(max(0, safe_int(pools.get(pool), 0)) + flat, claim_pool) + pend_pool
        overall_busy = max(active_jobs, claim_total) + pend_total >= cap
        busy = pool_n >= cap or overall_busy
        # When overall worker concurrency is full, report total load so a saturated worker never reads active=0.
        load = max(pool_n, total) if overall_busy else pool_n
        return busy, total > 0, load
    return total >= cap, total > 0, total


def _server_ts_fresh(status: dict[str, Any], cur: float, stale_secs: float) -> tuple[bool, float]:
    srv_ts = safe_float(status.get("server_ts"), None)
    if srv_ts is None or srv_ts <= 0:
        return False, 0.0
    if srv_ts > cur + MAX_CLOCK_SKEW_SECS:
        return False, 0.0
    age = max(0.0, cur - srv_ts)
    return age <= stale_secs, age


def default_worker_max_slots() -> int:
    """Default worker concurrency: 2 on >=16 GiB / >=8-core Macs so fast cpu gates run beside long iOS suites."""
    if sys.platform == "darwin" and (os.cpu_count() or 1) >= 8:
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            mem = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=3))
            if mem >= 16 * (1 << 30):
                return 2
    return 1


def evaluate_worker_eligibility(
    status: dict[str, Any] | None,
    *,
    now: float | None = None,
    pool: str = "",
    needs_window_flag: bool = False,
    max_slots: int = 1,
    job_load: dict[str, int] | None = None,
    stale_secs: float = WORKER_STALE_SECS,
    min_gui_headroom: float = MIN_GUI_HEADROOM_SECS,
) -> dict[str, Any]:
    """Decide if a pull worker is reachable, eligible for this job kind, and busy."""
    cur = time.time() if now is None else float(now)
    if not isinstance(status, dict):
        return {"reachable": False, "eligible": False, "busy": True, "any_busy": True, "reason": "no_heartbeat"}
    fresh, age = _server_ts_fresh(status, cur, stale_secs)
    if not fresh:
        return {"reachable": False, "eligible": False, "busy": True, "any_busy": True, "reason": "stale", "age_secs": round(age, 1)}
    worker_cap = safe_int(status.get("max_slots"), 0)
    eff_slots = min(max(1, safe_int(max_slots, 1)), worker_cap) if worker_cap > 0 else max(1, safe_int(max_slots, 1))
    busy, any_busy, pool_load = _pool_busy_flags(status, pool, eff_slots, job_load=job_load)
    end_ts = safe_float(status.get("gui_end_ts"), None)
    rem = (end_ts - cur) if end_ts is not None else (safe_float(status.get("gui_secs_remaining"), 0.0) or 0.0)
    windowed_ok = status.get("in_gui_window") is True and rem >= min_gui_headroom and status.get("screen_locked") is False
    base = {"reachable": True, "busy": busy, "any_busy": any_busy, "active": pool_load,
            "windowed_ok": windowed_ok, "age_secs": round(age, 1)}
    if status.get("enabled") is not True:
        return {**base, "eligible": False, "reason": "disabled"}
    if status.get("ac_power") is not True:
        return {**base, "eligible": False, "reason": "on_battery"}
    if status.get("disk_ok") is False:
        return {**base, "eligible": False, "reason": "low_disk"}
    if needs_window_flag:
        if status.get("in_gui_window") is not True:
            return {**base, "eligible": False, "reason": "daytime_windowless_only"}
        if rem < min_gui_headroom:
            return {**base, "eligible": False, "reason": "window_ending"}
        if status.get("screen_locked") is not False:
            return {**base, "eligible": False, "reason": "screen_locked"}
    return {**base, "eligible": True, "reason": "ok"}


# ---- Safe tar packing / validation / extraction ----


def pack_dir_tar(src_dir: Path) -> bytes:
    buf = io.BytesIO()
    root = src_dir.resolve()
    with tarfile.open(fileobj=buf, mode="w:gz", dereference=False) as tf:
        for dp, _, names in os.walk(root):
            for n in sorted(names):
                fp = Path(dp) / n
                if fp.is_file() and not fp.is_symlink():
                    tf.add(fp, arcname=str(fp.relative_to(root)), recursive=False)
    return buf.getvalue()


def _validate_tar_member(member: tarfile.TarInfo, dest_real: Path, *, allow_symlinks: bool) -> Path:
    name = member.name
    if not name or name.startswith("/") or "\x00" in name or ".." in Path(name).parts:
        raise ValueError(f"unsafe tar member path: {name!r}")
    target = Path(os.path.normpath(str(dest_real / name)))
    if not target.is_relative_to(dest_real):
        raise ValueError(f"tar member escapes destination: {name!r}")
    if member.issym():
        if not allow_symlinks:
            raise ValueError(f"symlinks disallowed in archive: {name!r}")
        link = Path(member.linkname)
        if link.is_absolute() or "\x00" in member.linkname:
            raise ValueError(f"unsafe symlink target: {member.linkname!r}")
        return target
    if member.isfile() or member.isdir():
        return target
    raise ValueError(f"unsupported tar member type: {name!r}")


def _resolve_within(dest_real: Path, start: Path) -> Path:
    """Resolve `start` component-by-component in POSIX order, rejecting escapes outside `dest_real` and cycles."""
    queue = list(start.relative_to(dest_real).parts)
    cur = dest_real
    hops = 0
    while queue:
        part = queue.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if cur == dest_real:
                raise ValueError(f"symlink escapes destination: {start.name}")
            cur = cur.parent
            continue
        nxt = cur / part
        if nxt.is_symlink():
            hops += 1
            if hops > MAX_SYMLINK_HOPS:
                raise ValueError(f"symlink cycle or excessive depth: {start.name}")
            raw = Path(os.readlink(nxt))
            if raw.is_absolute():
                raise ValueError(f"absolute symlink target: {start.name}")
            queue = [*raw.parts, *queue]
        else:
            cur = nxt
    if not cur.is_relative_to(dest_real):
        raise ValueError(f"symlink escapes destination: {start.name}")
    return cur


def _verify_symlink_graph(dest_real: Path, symlinks: list[Path]) -> None:
    """Resolve every extracted symlink component-by-component, rejecting escapes outside `dest_real` and cycles."""
    for link_path in symlinks:
        _resolve_within(dest_real, link_path)


def validate_tar_bytes(
    tar_bytes: bytes,
    *,
    allow_symlinks: bool = False,
    max_bytes: int = MAX_ARTIFACT_BYTES,
    max_members: int = MAX_TAR_MEMBERS,
) -> list[str]:
    """Validate gzipped tar bytes completely without extracting to disk."""
    if not tar_bytes or len(tar_bytes) > max_bytes:
        raise ValueError("archive empty or exceeds size limit")
    dummy_root = Path("/tmp/validate-root")  # noqa: S108 - purely lexical path validation
    names: list[str] = []
    total_size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            members = tf.getmembers()
            if len(members) > max_members:
                raise ValueError("archive exceeds member count limit")
            for m in members:
                _validate_tar_member(m, dummy_root, allow_symlinks=allow_symlinks)
                if m.isfile():
                    total_size += max(0, int(m.size))
                    if total_size > max_bytes:
                        raise ValueError("archive uncompressed size exceeds limit")
                    src = tf.extractfile(m)
                    if src is None:
                        raise ValueError(f"unreadable tar member: {m.name}")
                    with src:
                        while chunk := src.read(65536):
                            if not chunk:
                                break
                    names.append(m.name)
    except (tarfile.TarError, EOFError, OSError) as e:
        raise ValueError(f"corrupt archive: {type(e).__name__}") from e
    return names


def _extract_tar_member(
    tf: tarfile.TarFile,
    m: tarfile.TarInfo,
    dest_real: Path,
    *,
    allow_symlinks: bool,
    remaining_bytes: int,
) -> tuple[Path | None, bool, int]:
    """Extract one validated tar member; returns `(created_path, is_symlink, bytes_written)`."""
    target = _validate_tar_member(m, dest_real, allow_symlinks=allow_symlinks)
    if m.isdir():
        _resolve_within(dest_real, target)
        target.mkdir(parents=True, exist_ok=True)
        return None, False, 0
    _resolve_within(dest_real, target.parent)
    target.parent.mkdir(parents=True, exist_ok=True)
    if m.issym():
        if target.exists() or target.is_symlink():
            target.unlink()
        target.symlink_to(m.linkname)
        return target, True, 0
    size = max(0, int(m.size))
    if size > remaining_bytes:
        raise ValueError("archive uncompressed size exceeds limit")
    if target.is_symlink():
        raise ValueError(f"refusing to overwrite symlink with file: {m.name}")
    src = tf.extractfile(m)
    if src is None:
        raise ValueError(f"unreadable tar member: {m.name}")
    with src:
        data = src.read()
    if len(data) != m.size:
        raise ValueError(f"truncated tar member: {m.name}")
    target.write_bytes(data)
    if m.mode & 0o111:
        target.chmod((m.mode & 0o777) | 0o600)
    return target, False, size


def safe_extract_tar(
    tar_bytes: bytes,
    dest_dir: Path,
    *,
    allow_symlinks: bool = True,
    max_bytes: int = MAX_SOURCE_BYTES,
    max_members: int = MAX_TAR_MEMBERS,
) -> list[str]:
    """Extract gzipped tar bytes into `dest_dir`, failing closed on traversal, escaping/chained symlinks, or truncation."""
    if not tar_bytes or len(tar_bytes) > max_bytes:
        raise ValueError("archive empty or exceeds size limit")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_real = dest_dir.resolve()
    extracted: list[str] = []
    symlinks: list[Path] = []
    created: list[Path] = []
    remaining = max_bytes
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            members = tf.getmembers()
            if len(members) > max_members:
                raise ValueError("archive exceeds member count limit")
            for m in members:
                path, is_sym, written = _extract_tar_member(
                    tf, m, dest_real, allow_symlinks=allow_symlinks, remaining_bytes=remaining,
                )
                remaining -= written
                if path is not None:
                    created.append(path)
                    extracted.append(m.name)
                    if is_sym:
                        symlinks.append(path)
        if symlinks:
            _verify_symlink_graph(dest_real, symlinks)
    except Exception:
        for p in reversed(created):
            with contextlib.suppress(OSError):
                if p.is_symlink() or p.is_file():
                    p.unlink()
        raise
    return extracted


# ---- Server-side worker queue & status storage (runs on greenlight host) ----


def workers_root(tryout_dir: Path) -> Path:
    return tryout_dir / "workers"


def worker_dir(tryout_dir: Path, worker_id: str) -> Path:
    wid = validate_worker_id(worker_id)
    base = workers_root(tryout_dir).resolve()
    d = (base / wid).resolve()
    if not d.is_relative_to(base):
        raise ValueError(f"invalid worker dir: {worker_id!r}")
    return d


def job_dir(tryout_dir: Path, worker_id: str, job_id: str) -> Path:
    jid = validate_job_id(job_id)
    wdir = worker_dir(tryout_dir, worker_id)
    jobs_base = (wdir / "jobs").resolve()
    d = (jobs_base / jid).resolve()
    if not d.is_relative_to(jobs_base):
        raise ValueError(f"invalid job dir: {job_id!r}")
    return d


def _job_lock(jdir: Path) -> Path:
    return jdir / "job.lock"


def server_read_status(tryout_dir: Path, worker_id: str) -> dict[str, Any] | None:
    p = worker_dir(tryout_dir, worker_id) / "status.json"
    raw = state_io.read_json(p, None)
    return raw if isinstance(raw, dict) else None


def server_job_load(tryout_dir: Path, worker_id: str, pool: str = "") -> dict[str, int]:
    """Count non-cancelled server jobs split into queued (`pending`) and in-flight (`claimed`), overall and for `pool`."""
    counts = {"pending_total": 0, "pending_pool": 0, "claimed_total": 0, "claimed_pool": 0}
    jobs_base = worker_dir(tryout_dir, worker_id) / "jobs"
    if not jobs_base.is_dir():
        return counts
    for d in jobs_base.iterdir():
        if not d.is_dir() or (d / "cancel").exists():
            continue
        meta = state_io.read_json(d / "job.json", {})
        if not isinstance(meta, dict):
            continue
        st = meta.get("status")
        if st not in ("pending", "claimed"):
            continue
        jp = job_pool(meta)
        in_pool = pool not in ("cpu", "ios", "gui") or jp in ("", pool)
        if st == "pending":
            counts["pending_total"] += 1
            if in_pool:
                counts["pending_pool"] += 1
        else:
            counts["claimed_total"] += 1
            if in_pool:
                counts["claimed_pool"] += 1
    return counts


def discover_workers(tryout_dir: Path, *, now: float | None = None, stale_secs: float = WORKER_STALE_SECS) -> list[str]:
    """Return `worker:<id>` names for all workers with a fresh, enabled heartbeat."""
    base = workers_root(tryout_dir)
    if not base.is_dir():
        return []
    cur = time.time() if now is None else float(now)
    found: list[str] = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir() or not WORKER_ID_RE.fullmatch(entry.name):
            continue
        st = server_read_status(tryout_dir, entry.name)
        if not st:
            continue
        fresh, _ = _server_ts_fresh(st, cur, stale_secs)
        if fresh and st.get("enabled") is True:
            found.append(f"{WORKER_PREFIX}{entry.name}")
    return found


def _collect_heartbeat_jobs(
    jobs_base: Path,
    record: dict[str, Any],
    cur: float,
    active_ids: set[str] | None,
) -> tuple[list[str], list[str]]:
    claimable: list[str] = []
    cancelled: list[str] = []
    if not jobs_base.is_dir():
        return claimable, cancelled
    claimed_count = 0
    pending_entries: list[tuple[str, dict[str, Any]]] = []
    for d in sorted(jobs_base.iterdir()):
        if not d.is_dir() or not JOB_ID_RE.fullmatch(d.name):
            continue
        meta = state_io.read_json(d / "job.json", {})
        if not isinstance(meta, dict):
            continue
        st = meta.get("status")
        cancel_file = d / "cancel"
        if cancel_file.exists():
            if not (d / "result.json").exists():
                in_active = active_ids is not None and d.name in active_ids
                with contextlib.suppress(OSError):
                    recent = (cur - cancel_file.stat().st_mtime) <= 300.0
                    if in_active or (st in ("pending", "claimed", "cancelled") and recent and not (d / "cancel_ack").exists()):
                        cancelled.append(d.name)
            continue
        if st == "claimed":
            claimed_count += 1
        elif st == "pending":
            pending_entries.append((d.name, meta))
    max_slots = max(1, safe_int(record.get("max_slots"), 1))
    in_flight = max(claimed_count, len(active_ids) if active_ids is not None else _active_job_count(record))
    capacity = max(0, max_slots - in_flight)
    for jid, meta in pending_entries:
        if len(claimable) >= capacity:
            break
        want_win = bool(meta.get("needs_window"))
        elig = evaluate_worker_eligibility(record, now=cur, needs_window_flag=want_win, max_slots=max_slots)
        if elig["eligible"] and not elig["busy"]:
            claimable.append(jid)
    return claimable, cancelled


def server_heartbeat(
    tryout_dir: Path,
    worker_id: str,
    payload: dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Record a worker's heartbeat and return pending claimable job IDs + cancelled job IDs."""
    cur = time.time() if now is None else float(now)
    wdir = worker_dir(tryout_dir, worker_id)
    wdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {**payload, "worker_id": validate_worker_id(worker_id), "server_ts": cur}
    state_io.write_json_atomic(wdir / "status.json", record, indent=2, mode=0o600)
    raw_active = payload.get("active_jobs")
    active_ids = {str(j) for j in raw_active if isinstance(j, str) and JOB_ID_RE.fullmatch(j)} if isinstance(raw_active, list) else None
    claimable, cancelled = _collect_heartbeat_jobs(wdir / "jobs", record, cur, active_ids)
    return {"ok": True, "server_ts": cur, "claimable": claimable, "cancelled": cancelled}


def server_enqueue_job(
    tryout_dir: Path,
    worker_id: str,
    job_spec: dict[str, Any],
    source_tar: bytes,
) -> dict[str, Any]:
    wid = validate_worker_id(worker_id)
    jid = validate_job_id(str(job_spec.get("job_id") or ""))
    with contextlib.suppress(OSError):
        gc_h = safe_float(job_spec.get("gc_hours"), 24.0) or 24.0
        server_gc_workers(tryout_dir, max_age_hours=gc_h, worker_id=wid)
    jdir = job_dir(tryout_dir, wid, jid)
    jdir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    jdir.mkdir(mode=0o700, parents=False, exist_ok=False)
    (jdir / "source.tar.gz").write_bytes(source_tar)
    meta = {**job_spec, "job_id": jid, "worker_id": wid, "status": "pending", "enqueued_at": time.time()}
    state_io.write_json_atomic(jdir / "job.json", meta, indent=2, mode=0o600)
    return meta


def server_claim_job(tryout_dir: Path, worker_id: str, job_id: str, *, now: float | None = None) -> dict[str, Any]:
    cur = time.time() if now is None else float(now)
    jdir = job_dir(tryout_dir, worker_id, job_id)
    if not (jdir / "job.json").is_file():
        return {"ok": False, "error": "job not found"}
    with state_io.file_lock(_job_lock(jdir)):
        if (jdir / "cancel").exists():
            return {"ok": False, "error": "job cancelled"}
        meta = state_io.read_json(jdir / "job.json", {})
        if not isinstance(meta, dict) or meta.get("status") != "pending":
            return {"ok": False, "error": f"job not pending ({meta.get('status') if isinstance(meta, dict) else 'invalid'})"}
        meta["status"] = "claimed"
        meta["claimed_at"] = cur
        state_io.write_json_atomic(jdir / "job.json", meta, indent=2, mode=0o600)
    return {"ok": True, "job": meta}


def server_fetch_source(tryout_dir: Path, worker_id: str, job_id: str) -> bytes:
    p = job_dir(tryout_dir, worker_id, job_id) / "source.tar.gz"
    if not p.is_file():
        raise FileNotFoundError(f"job source not found: {job_id}")
    return p.read_bytes()


def server_store_artifacts(
    tryout_dir: Path,
    worker_id: str,
    job_id: str,
    tar_bytes: bytes,
    *,
    expected_sha256: str = "",
) -> dict[str, Any]:
    jdir = job_dir(tryout_dir, worker_id, job_id)
    if not (jdir / "job.json").is_file():
        return {"ok": False, "error": "job not found"}
    digest = hashlib.sha256(tar_bytes).hexdigest()
    if expected_sha256 and digest != expected_sha256.strip().lower():
        return {"ok": False, "error": "sha256_mismatch"}
    try:
        validate_tar_bytes(tar_bytes, allow_symlinks=False, max_bytes=MAX_ARTIFACT_BYTES)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    with state_io.file_lock(_job_lock(jdir)):
        meta = state_io.read_json(jdir / "job.json", {})
        if isinstance(meta, dict) and meta.get("status") in ("done", "cancelled"):
            return {"ok": False, "error": f"job already {meta.get('status')}"}
        tmp = jdir / f".artifacts.{os.getpid()}.tmp"
        tmp.write_bytes(tar_bytes)
        os.chmod(tmp, 0o600)
        os.replace(tmp, jdir / "artifacts.tar.gz")
    return {"ok": True, "bytes": len(tar_bytes), "sha256": digest}


def server_finish_job(tryout_dir: Path, worker_id: str, job_id: str, result: dict[str, Any]) -> dict[str, Any]:
    jdir = job_dir(tryout_dir, worker_id, job_id)
    if not (jdir / "job.json").is_file():
        return {"ok": False, "error": "job not found"}
    with state_io.file_lock(_job_lock(jdir)):
        meta = state_io.read_json(jdir / "job.json", {})
        if not isinstance(meta, dict):
            return {"ok": False, "error": "invalid job metadata"}
        st = meta.get("status")
        if st == "done":
            return {"ok": False, "error": "job already done"}
        if st == "cancelled" or (jdir / "cancel").exists():
            (jdir / "cancel_ack").write_text("1\n")
            (jdir / "source.tar.gz").unlink(missing_ok=True)
            return {"ok": False, "error": "job cancelled"}
        state_io.write_json_atomic(jdir / "result.json", result, indent=2, mode=0o600)
        meta["status"] = "reroute" if result.get("reroute_reason") else "done"
        meta["finished_at"] = time.time()
        state_io.write_json_atomic(jdir / "job.json", meta, indent=2, mode=0o600)
        (jdir / "source.tar.gz").unlink(missing_ok=True)
    return {"ok": True}


def server_cancel_job(tryout_dir: Path, worker_id: str, job_id: str, reason: str = "cancelled") -> None:
    jdir = job_dir(tryout_dir, worker_id, job_id)
    if not jdir.is_dir():
        return
    with state_io.file_lock(_job_lock(jdir)):
        meta = state_io.read_json(jdir / "job.json", {})
        if isinstance(meta, dict) and meta.get("status") == "done":
            return
        (jdir / "cancel").write_text(f"{reason}\n")
        if isinstance(meta, dict) and meta.get("status") in ("pending", "claimed"):
            meta["status"] = "cancelled"
            meta["cancel_reason"] = reason
            state_io.write_json_atomic(jdir / "job.json", meta, indent=2, mode=0o600)
        (jdir / "source.tar.gz").unlink(missing_ok=True)


def server_gc_workers(tryout_dir: Path, max_age_hours: float = 24.0, *, worker_id: str | None = None) -> list[str]:
    base = workers_root(tryout_dir)
    if not base.is_dir():
        return []
    now = time.time()
    cutoff = now - max(0.0, max_age_hours) * 3600.0
    if worker_id is not None:
        wdirs = [worker_dir(tryout_dir, worker_id)]
    else:
        wdirs = [d for d in sorted(base.iterdir()) if d.is_dir() and WORKER_ID_RE.fullmatch(d.name)]
    removed: list[str] = []
    for wdir in wdirs:
        jobs_base = wdir / "jobs"
        if not jobs_base.is_dir():
            continue
        st = server_read_status(tryout_dir, wdir.name)
        raw_act = (st or {}).get("active_jobs")
        active_ids = set(raw_act) if isinstance(raw_act, list) else set()
        for jdir in list(jobs_base.iterdir()):
            if not jdir.is_dir():
                continue
            with contextlib.suppress(OSError):
                meta = state_io.read_json(jdir / "job.json", {})
                status = meta.get("status") if isinstance(meta, dict) else ""
                if status in ("pending", "claimed") and (jdir.name in active_ids or not (jdir / "cancel").exists()):
                    continue
                if jdir.stat().st_mtime < cutoff:
                    shutil.rmtree(jdir, ignore_errors=True)
                    removed.append(f"workers/{wdir.name}/jobs/{jdir.name}")
    return removed


# ---- Worker-side policy-enforced job execution (runs on the Mac) ----


class _PolicyGuard:
    """Watches local policy, AC power, screen lock, 08:30 GUI cutoff, server cancel, and sleep clock jumps."""

    def __init__(
        self,
        *,
        is_windowed: bool,
        sensors_fn: Callable[[], dict[str, Any]],
        cancel_check: Callable[[], bool] | None = None,
        poll_secs: float = 0.5,
        unplug_grace_secs: float = UNPLUG_GRACE_SECS,
        sleep_jump_secs: float = SLEEP_JUMP_SECS,
    ) -> None:
        self.is_windowed = is_windowed
        self.sensors_fn = sensors_fn
        self.cancel_check = cancel_check
        self.poll_secs = max(0.05, poll_secs)
        self.unplug_grace_secs = unplug_grace_secs
        self.sleep_jump_secs = sleep_jump_secs
        self.cancel_event = threading.Event()
        self.stop_event = threading.Event()
        self.reason = ""
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._unplugged_since: float | None = None

    def _trip(self, reason: str) -> None:
        with self._lock:
            if not self.reason:
                self.reason = reason
        self.cancel_event.set()

    def check_once(self, *, initial: bool = False) -> str:
        try:
            if self.cancel_check is not None and self.cancel_check():
                return "cancelled"
            s = self.sensors_fn()
            if not isinstance(s, dict):
                return "sensor_error"
        except Exception:  # noqa: BLE001 - fail closed on sensor read failures
            return "sensor_error"
        if s.get("enabled") is not True:
            return "disabled"
        if s.get("ac_power") is not True:
            if initial or self.unplug_grace_secs <= 0:
                return "unplugged"
            now_m = time.monotonic()
            if self._unplugged_since is None:
                self._unplugged_since = now_m
            if (now_m - self._unplugged_since) >= self.unplug_grace_secs:
                return "unplugged"
        else:
            self._unplugged_since = None
        if self.is_windowed:
            if s.get("in_gui_window") is not True:
                return "window_ended"
            if s.get("screen_locked") is not False:
                return "screen_locked"
        return ""

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        last_wall = time.time()
        last_mono = time.monotonic()
        try:
            while not self.stop_event.wait(self.poll_secs):
                now_wall = time.time()
                now_mono = time.monotonic()
                if (now_wall - last_wall) - (now_mono - last_mono) > self.sleep_jump_secs:
                    self._trip("host_dropped")
                    return
                last_wall, last_mono = now_wall, now_mono
                if why := self.check_once(initial=False):
                    self._trip(why)
                    return
        except Exception:  # noqa: BLE001 - guard thread must fail closed instead of dying silently
            self._trip("sensor_error")

    def stop(self) -> None:
        self.stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _merge_phase_bundles(first: dict[str, Any] | None, second: dict[str, Any] | None, tier: str, runner: str) -> dict[str, Any]:
    if first is None and second is None:
        return {"ok": True, "tier": tier, "runner": runner, "gates": [], "screenshots": [],
                "defects": [], "unproven": [], "telemetry": {}, "ts": int(time.time())}
    if first is None:
        return dict(second or {})
    if second is None:
        return dict(first)
    gates = [*(first.get("gates") or ()), *(second.get("gates") or ())]
    defects = [*(first.get("defects") or ()), *(second.get("defects") or ())]
    unproven = [*(first.get("unproven") or ()), *(second.get("unproven") or ())]
    shots = [*(first.get("screenshots") or ()), *(second.get("screenshots") or ())]
    tel = {**(first.get("telemetry") or {}), **(second.get("telemetry") or {})}
    import tryout  # noqa: PLC0415 - as run_job's: tryout imports this module

    tel["wait_secs"] = round(tryout._wait_secs(first) + tryout._wait_secs(second), 1)
    tel["gates_passed"] = sum(1 for g in gates if g.get("ok"))
    tel["gates_failed"] = sum(1 for g in gates if not g.get("ok"))
    return {
        "ok": bool(first.get("ok", True)) and bool(second.get("ok", True)) and not defects and not tel.get("budget_exceeded"),
        "tier": tier,
        "runner": runner,
        "gates": gates,
        "screenshots": shots,
        "defects": defects,
        "unproven": unproven,
        "telemetry": tel,
        "ts": int(time.time()),
    }


def _unfinished_gates(requested: list[str], bundle: dict[str, Any] | None) -> list[str]:
    done = {str(g.get("name") or "") for g in ((bundle or {}).get("gates") or ()) if isinstance(g, dict) and not g.get("aborted")}
    return [g for g in requested if g not in done]


def _has_real_gate_failure(bundle: dict[str, Any] | None) -> bool:
    return any(isinstance(g, dict) and not g.get("ok") and not g.get("aborted") for g in ((bundle or {}).get("gates") or ()))


def _shots_complete(bundle: dict[str, Any] | None) -> bool:
    if not isinstance(bundle, dict):
        return False
    tel = bundle.get("telemetry")
    if isinstance(tel, dict) and "screenshots_complete" in tel:
        return tel.get("screenshots_complete") is True
    unp = [str(u) for u in (bundle.get("unproven") or ())]
    if any("screenshots cancelled" in u or "screenshots truncated" in u or "screenshots skipped" in u for u in unp):
        return False
    return bool(bundle.get("screenshots"))


def _run_phase_with_guard(
    exec_fn: Callable[..., dict[str, Any]],
    *,
    is_windowed: bool,
    sensors_fn: Callable[[], dict[str, Any]],
    cancel_check: Callable[[], bool] | None,
    poll_secs: float,
    unplug_grace_secs: float,
    exec_kwargs: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    guard = _PolicyGuard(
        is_windowed=is_windowed,
        sensors_fn=sensors_fn,
        cancel_check=cancel_check,
        poll_secs=poll_secs,
        unplug_grace_secs=unplug_grace_secs,
    )
    if early := guard.check_once(initial=True):
        return None, early
    guard.start()
    try:
        res = exec_fn(**exec_kwargs, cancel_event=guard.cancel_event)
    finally:
        guard.stop()
    return res, guard.reason


def _remaining_budget(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _slot_timeout_partial(
    wl_bundle: dict[str, Any],
    *,
    tier: str,
    runner_label: str,
    wl_gates: list[str],
    win_gates: list[str],
    want_shots: bool,
    want_fuzz: bool,
    total_wait: float,
    exc: Exception,
) -> dict[str, Any]:
    """Build a partial reroutable bundle preserving phase-1 gates when phase 2 hits `SlotTimeout`."""
    out = _merge_phase_bundles(wl_bundle, None, tier, runner_label)
    gates_kept = list(out.get("gates") or ())
    rem_all = [*_unfinished_gates(wl_gates, wl_bundle), *win_gates]
    tel = {
        **(out.get("telemetry") or {}),
        "wait_secs": round(total_wait, 1),
        "worker_reason": "worker_error",
        "gates_passed": sum(1 for g in gates_kept if isinstance(g, dict) and g.get("ok")),
        "gates_failed": sum(1 for g in gates_kept if isinstance(g, dict) and not g.get("ok")),
    }
    return {
        **out,
        "ok": False,
        "unproven": [*(out.get("unproven") or ()), f"worker execution error: {type(exc).__name__}"],
        "telemetry": tel,
        "reroute_reason": "worker_error",
        "reroute_gates": rem_all,
        "reroute_screenshots": want_shots,
        "reroute_fuzz": want_fuzz and ("bughunt-fuzz" in rem_all),
    }


def execute_worker_job(
    cwd: Path,
    out_dir: Path,
    job: dict[str, Any],
    *,
    slot_dir: Path | None = None,
    policy_file: Path | None = None,
    cancel_check: Callable[[], bool] | None = None,
    sensors_fn: Callable[[], dict[str, Any]] | None = None,
    exec_fn: Callable[..., dict[str, Any]] | None = None,
    poll_secs: float = 0.5,
    unplug_grace_secs: float = UNPLUG_GRACE_SECS,
) -> dict[str, Any]:
    """Run one pulled job on this Mac, enforcing windowless vs 03:00-08:30 windowed rules."""
    import tryout  # noqa: PLC0415

    runner_fn = exec_fn or tryout.exec_local
    read_sensors = sensors_fn or (lambda: local_sensors(policy_file=policy_file))
    gates = [str(g) for g in (job.get("gates") or ()) if str(g).strip()]
    want_shots = bool(job.get("want_screenshots"))
    want_fuzz = bool(job.get("want_fuzz"))
    if want_fuzz and "bughunt-fuzz" not in gates:
        gates.append("bughunt-fuzz")
    tier = str(job.get("tier") or "auto")
    runner_label = str(job.get("runner_label") or f"{WORKER_PREFIX}{job.get('worker_id') or default_worker_id()}")
    locks = slot_dir or (Path(DEFAULT_REMOTE_ROOT).expanduser() / "locks")
    raw_budget = safe_float(job.get("budget_secs"), None)
    deadline = (time.monotonic() + max(1.0, raw_budget)) if (raw_budget is not None and raw_budget > 0) else None
    common: dict[str, Any] = {
        "cwd": cwd, "out_dir": out_dir, "tier": tier, "slot_dir": locks,
        "max_slots": max(1, safe_int(job.get("max_slots"), 1)),
        "heavy_slots": max(0, safe_int(job.get("heavy_slots"))),
        "min_free_gb": safe_float(job.get("min_free_gb"), 5.0) or 5.0,
        "gc_hours": safe_float(job.get("gc_hours"), 24.0) or 24.0,
        "runner_label": runner_label,
        "fail_fast": bool(job.get("fail_fast", True)),
        "split_pools": bool(job.get("split_pools", True)),
        "slot_wait_secs": job.get("slot_wait_secs"),
    }
    if "gate_secs" in job:
        raw_gs = job.get("gate_secs")
        common["gate_secs_override"] = raw_gs if isinstance(raw_gs, dict) else {}
    wl_gates = [g for g in gates if g in WINDOWLESS_GATES]
    win_gates = [g for g in gates if g not in WINDOWLESS_GATES]

    wl_bundle: dict[str, Any] | None = None
    if wl_gates:
        rem_b = _remaining_budget(deadline)
        wl_bundle, wl_why = _run_phase_with_guard(
            runner_fn, is_windowed=False, sensors_fn=read_sensors, cancel_check=cancel_check,
            poll_secs=poll_secs, unplug_grace_secs=unplug_grace_secs,
            exec_kwargs={**common, "gates": wl_gates, "want_fuzz": False, "want_screenshots": False, "budget_secs": rem_b},
        )
        if common["fail_fast"] and _has_real_gate_failure(wl_bundle):
            return wl_bundle or _merge_phase_bundles(None, None, tier, runner_label)
        if wl_why:
            rem_wl = _unfinished_gates(wl_gates, wl_bundle)
            out = _merge_phase_bundles(wl_bundle, None, tier, runner_label)
            rem_all = [*rem_wl, *win_gates]
            if not rem_all and not want_shots and not want_fuzz:
                return out
            return {**out, "ok": False, "reroute_reason": wl_why,
                    "reroute_gates": rem_all, "reroute_screenshots": want_shots, "reroute_fuzz": want_fuzz}
        if common["fail_fast"] and wl_bundle and not wl_bundle.get("ok"):
            return wl_bundle

    if not win_gates and not want_shots:
        return wl_bundle or _merge_phase_bundles(None, None, tier, runner_label)

    rem_b = _remaining_budget(deadline)
    if deadline is not None and (rem_b is None or rem_b <= 0.5):
        out = _merge_phase_bundles(wl_bundle, None, tier, runner_label)
        tel = {**(out.get("telemetry") or {}), "budget_exceeded": True}
        unp = [*(out.get("unproven") or ()), "tryout budget exhausted before windowed phase"]
        return {**out, "ok": False, "unproven": unp, "telemetry": tel}

    try:
        win_bundle, win_why = _run_phase_with_guard(
            runner_fn, is_windowed=True, sensors_fn=read_sensors, cancel_check=cancel_check,
            poll_secs=poll_secs, unplug_grace_secs=unplug_grace_secs,
            exec_kwargs={**common, "gates": win_gates, "want_fuzz": False, "want_screenshots": want_shots, "budget_secs": rem_b},
        )
    except tryout.SlotTimeout as e:  # the first phase queued too; keep its passed gates for failover
        total_wait = tryout._wait_secs(wl_bundle or {}) + e.wait_secs
        partial = (
            _slot_timeout_partial(
                wl_bundle,
                tier=tier,
                runner_label=runner_label,
                wl_gates=wl_gates,
                win_gates=win_gates,
                want_shots=want_shots,
                want_fuzz=want_fuzz,
                total_wait=total_wait,
                exc=e,
            )
            if wl_bundle is not None
            else None
        )
        raise tryout.SlotTimeout(str(e), total_wait, partial=partial) from e
    merged = _merge_phase_bundles(wl_bundle, win_bundle, tier, runner_label)
    if win_why:
        rem_win = _unfinished_gates(win_gates, win_bundle)
        rem_shots = want_shots and not _shots_complete(win_bundle)
        rem_fuzz = want_fuzz and ("bughunt-fuzz" in rem_win)
        if not rem_win and not rem_shots and not rem_fuzz:
            return merged
        if rem_shots:
            merged["screenshots"] = []
        return {**merged, "ok": False, "reroute_reason": win_why,
                "reroute_gates": rem_win, "reroute_screenshots": rem_shots, "reroute_fuzz": rem_fuzz}
    return merged


# ---- Outbound SSH client loop (runs on the Mac, zero inbound SSH) ----


def _recoverable_job_error(job: dict[str, Any], worker_id: str, reason: str, detail: str) -> dict[str, Any]:
    gates = [str(g) for g in (job.get("gates") or ()) if str(g).strip()]
    want_shots = bool(job.get("want_screenshots"))
    want_fuzz = bool(job.get("want_fuzz"))
    return {
        "ok": False,
        "tier": str(job.get("tier") or "auto"),
        "runner": str(job.get("runner_label") or f"{WORKER_PREFIX}{worker_id}"),
        "gates": [],
        "screenshots": [],
        "defects": [],
        "unproven": [detail],
        "telemetry": {"worker_reason": reason},
        "reroute_reason": reason,
        "reroute_gates": gates,
        "reroute_screenshots": want_shots,
        "reroute_fuzz": want_fuzz,
        "ts": int(time.time()),
    }


class WorkerClient:
    """Outbound pull-worker loop connecting from this Mac to the Greenlight host over existing SSH."""

    def __init__(
        self,
        server: str,
        worker_id: str,
        *,
        remote_home: str = DEFAULT_REMOTE_HOME,
        remote_code: str = DEFAULT_REMOTE_CODE,
        local_root: Path | None = None,
        policy_file: Path | None = None,
        heartbeat_secs: float = WORKER_HEARTBEAT_SECS,
        max_slots: int = 1,
    ) -> None:
        self.server = ssh_util.validate_host(server, context="tryout worker")
        self.worker_id = validate_worker_id(worker_id)
        self.remote_home = remote_home
        self.remote_code = remote_code
        self.local_root = (local_root or Path(DEFAULT_REMOTE_ROOT).expanduser()).resolve()
        self.policy_file = policy_file
        self.heartbeat_secs = max(1.0, float(heartbeat_secs))
        self.max_slots = max(1, int(max_slots))
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self._cancelled_lock = threading.Lock()
        self._cancelled_jobs: set[str] = set()
        self._active_lock = threading.Lock()
        self._active_jobs: set[str] = set()
        self._overnight_caff: subprocess.Popen[bytes] | None = None

    def _control_sock(self) -> Path:
        return ssh_util.control_path(self.local_root / "ssh", "worker", self.server)

    def _remote_worker_cmd(self, subcmd: str, extra_args: list[str]) -> str:
        home_sh = ssh_util.remote_shell_path(self.remote_home)
        code_sh = ssh_util.remote_shell_path(self.remote_code)
        args_s = " ".join(shlex.quote(a) for a in extra_args)
        return f"{REMOTE_PATH_EXPORT}GREENLIGHT_HOME={home_sh} python3 {code_sh}/scripts/tryout.py _worker {subcmd} {args_s}"

    def _ssh(self, subcmd: str, extra_args: list[str], *, input_bytes: bytes | None = None, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
        return ssh_util.ssh_run(
            self.server,
            self._remote_worker_cmd(subcmd, extra_args),
            control_sock=self._control_sock(),
            timeout=timeout,
            input_bytes=input_bytes,
            context="tryout worker",
        )

    def _current_status(self, *, force_disabled: bool = False) -> dict[str, Any]:
        st = local_sensors(root_dir=self.local_root, policy_file=self.policy_file)
        if force_disabled:
            st["enabled"] = False
        with self._active_lock:
            st["active_jobs"] = sorted(self._active_jobs)
        st["max_slots"] = self.max_slots
        return st

    def _sync_overnight_caffeinate(self, status: dict[str, Any]) -> None:
        want = (
            sys.platform == "darwin"
            and status.get("enabled") is True
            and status.get("ac_power") is True
            and status.get("in_gui_window") is True
            and bool(shutil.which("caffeinate"))
        )
        if want:
            if self._overnight_caff is None or self._overnight_caff.poll() is not None:
                with contextlib.suppress(OSError):
                    self._overnight_caff = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
        elif self._overnight_caff is not None:
            with contextlib.suppress(OSError):
                self._overnight_caff.terminate()
                self._overnight_caff.wait(timeout=2)
            self._overnight_caff = None

    def send_heartbeat(self, *, force_disabled: bool = False) -> dict[str, Any]:
        st = self._current_status(force_disabled=force_disabled)
        if not force_disabled:
            self._sync_overnight_caffeinate(st)
        payload = json.dumps(st).encode()
        p = self._ssh("heartbeat", ["--id", self.worker_id], input_bytes=payload, timeout=20)
        if p.returncode != 0:
            return {"ok": False, "rc": p.returncode}
        try:
            doc = json.loads(p.stdout.decode(errors="replace").strip() or "{}")
        except ValueError:
            return {"ok": False}
        if isinstance(doc, dict):
            with self._cancelled_lock:
                self._cancelled_jobs.update(str(j) for j in (doc.get("cancelled") or ()) if str(j))
            return doc
        return {"ok": False}

    def _is_cancelled(self, job_id: str) -> bool:
        with self._cancelled_lock:
            return job_id in self._cancelled_jobs or self.stop_event.is_set()

    def _upload_artifacts_verified(self, job_id: str, out_dir: Path) -> bool:
        art = pack_dir_tar(out_dir)
        digest = hashlib.sha256(art).hexdigest()
        for attempt in range(3):
            p = self._ssh(
                "upload-artifacts",
                ["--id", self.worker_id, "--job", job_id, "--sha256", digest],
                input_bytes=art,
                timeout=180,
            )
            if p.returncode == 0:
                try:
                    doc = json.loads(p.stdout.decode(errors="replace").strip() or "{}")
                except ValueError:
                    doc = {}
                if isinstance(doc, dict) and doc.get("ok") is True and doc.get("sha256") == digest:
                    return True
            if attempt < 2 and not self.stop_event.is_set():
                time.sleep(0.5 * (attempt + 1))
        return False

    def _send_finish_with_retry(self, job_id: str, result: dict[str, Any]) -> bool:
        body = json.dumps(result).encode()
        for attempt in range(3):
            p = self._ssh("finish", ["--id", self.worker_id, "--job", job_id], input_bytes=body, timeout=30)
            if p.returncode == 0:
                return True
            with contextlib.suppress(ValueError):
                doc = json.loads(p.stdout.decode(errors="replace").strip() or "{}")
                if isinstance(doc, dict) and doc.get("error") in ("job cancelled", "job already done"):
                    return True
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
        return False

    def _run_job(self, job_id: str) -> None:
        mirror = self.local_root / "mirrors" / f"w-{job_id}"
        out_dir = self.local_root / "runs" / f"w-{job_id}"
        caff: subprocess.Popen[bytes] | None = None
        claimed_job: dict[str, Any] | None = None
        try:
            cl = self._ssh("claim", ["--id", self.worker_id, "--job", job_id], timeout=20)
            if cl.returncode != 0:
                return
            claimed = json.loads(cl.stdout.decode(errors="replace").strip() or "{}")
            if not claimed.get("ok") or not isinstance(claimed.get("job"), dict):
                return
            claimed_job = claimed["job"]
            src = self._ssh("fetch", ["--id", self.worker_id, "--job", job_id], timeout=180)
            if src.returncode != 0 or not src.stdout or len(src.stdout) > MAX_SOURCE_BYTES:
                err_res = _recoverable_job_error(claimed_job, self.worker_id, "worker_fetch_failed", "worker failed to fetch job source")
                self._send_finish_with_retry(job_id, err_res)
                return
            safe_extract_tar(src.stdout, mirror, allow_symlinks=True, max_bytes=MAX_SOURCE_BYTES)
            out_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform == "darwin" and shutil.which("caffeinate"):
                caff_flags = "-dimsu" if claimed_job.get("needs_window") else "-ims"
                with contextlib.suppress(OSError):
                    caff = subprocess.Popen(["/usr/bin/caffeinate", caff_flags, "-w", str(os.getpid())])
            result = execute_worker_job(
                mirror, out_dir, claimed_job, slot_dir=self.local_root / "locks",
                policy_file=self.policy_file, cancel_check=lambda: self._is_cancelled(job_id),
            )
            shots_dir = out_dir / "screenshots"
            has_shots = shots_dir.is_dir() and any(shots_dir.iterdir())
            if has_shots and not self._upload_artifacts_verified(job_id, out_dir):
                result = {
                    **result,
                    "ok": False,
                    "screenshots": [],
                    "unproven": [*(result.get("unproven") or ()), "worker artifact upload failed"],
                    "reroute_reason": result.get("reroute_reason") or "artifact_upload_failed",
                    "reroute_screenshots": True,
                }
            self._send_finish_with_retry(job_id, result)
            diag.event("tryout", op="worker_job", result="reroute" if result.get("reroute_reason") else ("ok" if result.get("ok") else "fail"))
        except Exception as e:  # noqa: BLE001 - worker loop must survive bad jobs cleanly
            diag.event("tryout", op="worker_job", **diag.failure(e))
            if claimed_job is not None:
                partial = getattr(e, "partial", None)
                if isinstance(partial, dict):
                    err_res = dict(partial)
                else:
                    err_res = _recoverable_job_error(claimed_job, self.worker_id, "worker_error", f"worker execution error: {type(e).__name__}")
                    err_res["telemetry"]["wait_secs"] = getattr(e, "wait_secs", 0.0)  # tryout.SlotTimeout: no slot came free
                with contextlib.suppress(Exception):
                    self._send_finish_with_retry(job_id, err_res)
        finally:
            if caff is not None:
                with contextlib.suppress(OSError):
                    caff.terminate()
                    caff.wait(timeout=2)
            shutil.rmtree(mirror, ignore_errors=True)
            shutil.rmtree(out_dir, ignore_errors=True)
            with self._active_lock:
                self._active_jobs.discard(job_id)
            with self._cancelled_lock:
                self._cancelled_jobs.discard(job_id)

    def _install_signals(self) -> None:
        def on_stop(_sig: int, _frame: Any) -> None:
            self.stop_event.set()
            self.wake_event.set()

        def on_wake(_sig: int, _frame: Any) -> None:
            self.wake_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError):
                signal.signal(sig, on_stop)
        if hasattr(signal, "SIGUSR1"):
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGUSR1, on_wake)

    def run_forever(self) -> int:
        self.local_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._install_signals()
        workers: list[threading.Thread] = []
        with state_io.file_lock(self.local_root / "worker.lock"):
            try:
                while not self.stop_event.is_set():
                    hb = self.send_heartbeat()
                    claimable = hb.get("claimable") if isinstance(hb, dict) else None
                    if isinstance(claimable, list):
                        for jid in claimable:
                            if not isinstance(jid, str) or not JOB_ID_RE.fullmatch(jid):
                                continue
                            with self._active_lock:
                                if jid in self._active_jobs or len(self._active_jobs) >= self.max_slots:
                                    continue
                                self._active_jobs.add(jid)
                            t = threading.Thread(target=self._run_job, args=(jid,), daemon=False)
                            t.start()
                            workers.append(t)
                    workers = [t for t in workers if t.is_alive()]
                    self.wake_event.wait(self.heartbeat_secs)
                    self.wake_event.clear()
            finally:
                self.stop_event.set()
                if self._overnight_caff is not None:
                    with contextlib.suppress(OSError):
                        self._overnight_caff.terminate()
                        self._overnight_caff.wait(timeout=2)
                    self._overnight_caff = None
                for t in workers:
                    t.join(timeout=25.0)
                with contextlib.suppress(Exception):
                    self.send_heartbeat(force_disabled=True)
        return 0


# ---- CLI ----


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tryout_worker.py", description="Greenlight Mac pull-worker for tryout jobs")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run the outbound pull-worker loop")
    p_run.add_argument("--server", required=True, help="SSH host alias of the Greenlight host")
    p_run.add_argument("--id", dest="worker_id", default=default_worker_id(), help="Worker identifier")
    p_run.add_argument("--remote-home", default=DEFAULT_REMOTE_HOME)
    p_run.add_argument("--remote-code", default=DEFAULT_REMOTE_CODE)
    p_run.add_argument("--policy", default="", help="Override local host-policy.json path")
    p_run.add_argument("--heartbeat-secs", type=float, default=WORKER_HEARTBEAT_SECS)
    p_run.add_argument("--max-slots", type=int, default=0, help="Concurrent jobs (0: auto by RAM/CPUs)")

    p_st = sub.add_parser("status", help="Inspect this Mac's policy, power, screen lock, and GUI window state")
    p_st.add_argument("--policy", default="")
    p_st.add_argument("--json", action="store_true")

    p_pol = sub.add_parser("policy", help="Read or update local host-policy.json")
    g = p_pol.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    p_pol.add_argument("--gui-start", default="")
    p_pol.add_argument("--gui-end", default="")
    p_pol.add_argument("--policy", default="")

    p_wk = sub.add_parser("wake-schedule", help="Print the one-time sudo pmset command for 03:00 wake")
    p_wk.add_argument("--json", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    a = _build_parser().parse_args(argv)
    try:
        if a.cmd == "run":
            pol = Path(a.policy).expanduser() if a.policy else None
            slots = a.max_slots if a.max_slots > 0 else default_worker_max_slots()
            client = WorkerClient(
                a.server, a.worker_id, remote_home=a.remote_home, remote_code=a.remote_code,
                policy_file=pol, heartbeat_secs=a.heartbeat_secs, max_slots=slots,
            )
            return client.run_forever()
        if a.cmd == "status":
            pol = Path(a.policy).expanduser() if a.policy else None
            print(json.dumps(local_sensors(policy_file=pol), indent=2))
            return 0
        if a.cmd == "policy":
            pol = Path(a.policy).expanduser() if a.policy else None
            upd: dict[str, Any] = {}
            if a.enable:
                upd["enabled"] = True
            elif a.disable:
                upd["enabled"] = False
            if a.gui_start:
                upd["gui_start"] = a.gui_start
            if a.gui_end:
                upd["gui_end"] = a.gui_end
            res = save_policy(upd, pol) if upd else load_policy(pol)
            print(json.dumps(res, indent=2))
            return 0
        info = wake_schedule_info()
        if a.json:
            print(json.dumps(info, indent=2))
        else:
            print(f"Apply once on your Mac:\n  {info['apply_command']}\n\nCheck:\n  {info['check_command']}\n\nRemove:\n  {info['cancel_command']}\n\n{info['note']}")
        return 0
    except (ValueError, RuntimeError, OSError) as e:
        print(json.dumps({"ok": False, "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    diag.install("tryout_worker")
    sys.exit(main())
