#!/usr/bin/env python3
"""Mac test-host policy, sensors, server-side job queue, and outbound pull worker for Greenlight.

Lets a personal Mac act as a second tryout host without enabling inbound SSH (Remote Login):
the Mac connects outbound over its existing SSH route to the Greenlight host, heartbeats its
live policy/power/screen/window state, pulls eligible jobs, runs them via `tryout.exec_local`,
and uploads results and artifacts back.

    tryout_worker.py run --server HOST [--id ID] [--remote-home P] [--remote-code P] [--policy F]
    tryout_worker.py status [--policy F] [--json]
    tryout_worker.py policy [--enable | --disable] [--gui-start HH:MM] [--gui-end HH:MM] [--policy F]
    tryout_worker.py wake-schedule [--json]
    tryout_worker.py install-agent --server HOST [--id ID] [--remote-home P] [--remote-code P]
    tryout_worker.py uninstall-agent

Stdlib only, Python 3.10+. Never runs `sudo` or modifies `pmset`.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timedelta
import io
import json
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
MIN_GUI_HEADROOM_SECS = 60.0
UNPLUG_GRACE_SECS = 15.0
SLEEP_JUMP_SECS = 30.0

WAKE_PMSET_CMD = "sudo pmset repeat wakeorpoweron MTWRFSU 02:58:00"
WAKE_CANCEL_CMD = "sudo pmset repeat cancel"
WAKE_CHECK_CMD = "pmset -g sched"
LAUNCHAGENT_LABEL = "dev.greenlight.tryout-worker"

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
WINDOWLESS_GATES = frozenset({"lint", "test-py", "test-js", "typecheck", "test-webkit", "test-ios"})
INDEPENDENT_WINDOWLESS_MAC_GATES = frozenset({"test-ios", "test-webkit"})


# ---- Validation & pure policy helpers ----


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
        inside = start_m <= cur_m < end_m
        if not inside:
            return {"in_window": False, "secs_remaining": 0.0, "end_ts": None}
        end_dt = dt.replace(hour=end_hm[0], minute=end_hm[1], second=0, microsecond=0)
    else:
        inside = cur_m >= start_m or cur_m < end_m
        if not inside:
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


def parse_screen_locked(ioreg_bytes: bytes) -> bool:
    """Fail-closed screen-lock check from `ioreg -n Root -d1 -a` XML plist output."""
    if not ioreg_bytes:
        return True
    try:
        doc = plistlib.loads(ioreg_bytes)
    except (plistlib.InvalidFileException, ValueError, TypeError):
        return True
    if not isinstance(doc, dict):
        return True
    users = doc.get("IOConsoleUsers")
    if not isinstance(users, list) or not users:
        return True
    console_sessions = [u for u in users if isinstance(u, dict) and u.get("kCGSSessionOnConsoleKey") is True]
    if not console_sessions:
        return True
    return any(bool(u.get("CGSSessionScreenIsLocked", False)) for u in console_sessions)


def wake_schedule_info() -> dict[str, Any]:
    """One-time macOS admin command to wake the Mac before 03:00 (never executed automatically)."""
    return {
        "ok": True,
        "apply_command": WAKE_PMSET_CMD,
        "check_command": WAKE_CHECK_CMD,
        "cancel_command": WAKE_CANCEL_CMD,
        "note": (
            "Run the apply command once in Terminal on your Mac so macOS wakes at 02:58 while plugged in, "
            "giving the worker two minutes to reconnect before the 03:00-08:30 app UI test window. "
            "Greenlight never runs sudo or pmset changes itself."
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
        "enabled": bool(doc.get("enabled", False)),
        "gui_start": str(doc.get("gui_start") or DEFAULT_GUI_START),
        "gui_end": str(doc.get("gui_end") or DEFAULT_GUI_END),
        "updated_at": doc.get("updated_at"),
    }


def save_policy(updates: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    p = policy_path(path)
    cur = load_policy(p)
    if "enabled" in updates:
        cur["enabled"] = bool(updates["enabled"])
    if "gui_start" in updates:
        hm = parse_hhmm(str(updates["gui_start"]), (3, 0))
        cur["gui_start"] = f"{hm[0]:02d}:{hm[1]:02d}"
    if "gui_end" in updates:
        hm = parse_hhmm(str(updates["gui_end"]), (8, 30))
        cur["gui_end"] = f"{hm[0]:02d}:{hm[1]:02d}"
    cur["updated_at"] = int(time.time())
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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
    return True if p.returncode != 0 else parse_screen_locked(p.stdout)


def _local_pool_counts(root: Path) -> dict[str, int]:
    locks = root / "locks"
    gui = Path(DEFAULT_REMOTE_ROOT).expanduser() / "locks" / "gui"
    counts = {"flat": 0, "cpu": 0, "ios": 0, "gui": 0}
    for key, base in (("flat", locks), ("cpu", locks / "cpu"), ("ios", locks / "ios"), ("gui", gui)):
        if not base.is_dir():
            continue
        for d in sorted(base.glob("slot-*.lock")):
            if not state_io.reclaim_slot_if_dead(d):
                counts[key] += 1
    return counts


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
    usage = shutil.disk_usage(str(root if root.exists() else Path.home()))
    free_gb = round(usage.free / (1 << 30), 2)
    tools = {
        k: bool(shutil.which(k))
        for k in ("swiftc", "xcodebuild", "xcodegen", "node", "uv", "python3", "git", "tmux", "caffeinate")
    }
    return {
        "ok": True,
        "os": platform.system(),
        "arch": platform.machine(),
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


def _pool_busy_flags(
    status: dict[str, Any],
    pool: str,
    max_slots: int,
    pending_jobs: int = 0,
) -> tuple[bool, bool]:
    cap = max(1, int(max_slots))
    raw_pools = status.get("pools")
    pools: dict[str, Any] = raw_pools if isinstance(raw_pools, dict) else {}
    flat = int(pools.get("flat") or 0)
    cpu = int(pools.get("cpu") or 0)
    ios_n = int(pools.get("ios") or 0)
    gui = int(pools.get("gui") or 0)
    active_jobs = int(status.get("active_jobs") or 0)
    total = max(flat + cpu + ios_n + gui, active_jobs) + max(0, pending_jobs)
    if pool in ("cpu", "ios", "gui"):
        pool_n = int(pools.get(pool) or 0) + flat + max(0, pending_jobs)
        return pool_n >= cap, total > 0
    return total >= cap, total > 0


def evaluate_worker_eligibility(
    status: dict[str, Any] | None,
    *,
    now: float | None = None,
    pool: str = "",
    needs_window_flag: bool = False,
    max_slots: int = 1,
    pending_jobs: int = 0,
    stale_secs: float = WORKER_STALE_SECS,
    min_gui_headroom: float = MIN_GUI_HEADROOM_SECS,
) -> dict[str, Any]:
    """Decide if a pull worker is reachable, eligible for this job kind, and busy."""
    cur = time.time() if now is None else float(now)
    if not isinstance(status, dict):
        return {"reachable": False, "eligible": False, "busy": True, "any_busy": True, "reason": "no_heartbeat"}
    srv_ts = float(status.get("server_ts") or 0.0)
    age = cur - srv_ts
    if srv_ts <= 0 or age > stale_secs:
        return {"reachable": False, "eligible": False, "busy": True, "any_busy": True, "reason": "stale", "age_secs": round(max(0.0, age), 1)}
    busy, any_busy = _pool_busy_flags(status, pool, max_slots, pending_jobs=pending_jobs)
    base = {"reachable": True, "busy": busy, "any_busy": any_busy, "age_secs": round(max(0.0, age), 1)}
    if status.get("enabled") is not True:
        return {**base, "eligible": False, "reason": "disabled"}
    if status.get("ac_power") is not True:
        return {**base, "eligible": False, "reason": "on_battery"}
    if status.get("disk_ok") is False:
        return {**base, "eligible": False, "reason": "low_disk"}
    if needs_window_flag:
        if status.get("in_gui_window") is not True:
            return {**base, "eligible": False, "reason": "daytime_windowless_only"}
        end_ts = status.get("gui_end_ts")
        rem = (float(end_ts) - cur) if isinstance(end_ts, int | float) else float(status.get("gui_secs_remaining") or 0.0)
        if rem < min_gui_headroom:
            return {**base, "eligible": False, "reason": "window_ending"}
        if status.get("screen_locked") is not False:
            return {**base, "eligible": False, "reason": "screen_locked"}
    return {**base, "eligible": True, "reason": "ok"}


# ---- Safe tar packing / extraction ----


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


def _tar_member_safe(member: tarfile.TarInfo, dest_real: Path) -> Path | None:
    if member.name.startswith("/") or ".." in Path(member.name).parts:
        return None
    target = (dest_real / member.name).resolve()
    if not target.is_relative_to(dest_real):
        return None
    if member.issym():
        link = Path(member.linkname)
        if link.is_absolute():
            return None
        resolved = (target.parent / link).resolve()
        if not resolved.is_relative_to(dest_real):
            return None
        return target
    if member.isfile() or member.isdir():
        return target
    return None


def safe_extract_tar(tar_bytes: bytes, dest_dir: Path) -> list[str]:
    """Extract gzipped tar bytes into `dest_dir`, rejecting absolute paths, traversal, and escaping symlinks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_real = dest_dir.resolve()
    extracted: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        for m in tf.getmembers():
            target = _tar_member_safe(m, dest_real)
            if target is None:
                continue
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif m.issym():
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    target.unlink()
                target.symlink_to(m.linkname)
                extracted.append(m.name)
            elif m.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(m)
                if src is not None:
                    with src:
                        target.write_bytes(src.read())
                    if m.mode & 0o111:
                        target.chmod((m.mode & 0o777) | 0o600)
                    extracted.append(m.name)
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


def server_read_status(tryout_dir: Path, worker_id: str) -> dict[str, Any] | None:
    p = worker_dir(tryout_dir, worker_id) / "status.json"
    raw = state_io.read_json(p, None)
    return raw if isinstance(raw, dict) else None


def server_pending_count(tryout_dir: Path, worker_id: str) -> int:
    jobs_base = worker_dir(tryout_dir, worker_id) / "jobs"
    if not jobs_base.is_dir():
        return 0
    count = 0
    for d in jobs_base.iterdir():
        if not d.is_dir():
            continue
        meta = state_io.read_json(d / "job.json", {})
        if isinstance(meta, dict) and meta.get("status") in ("pending", "claimed") and not (d / "cancel").exists():
            count += 1
    return count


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
        srv_ts = float(st.get("server_ts") or 0.0)
        if srv_ts > 0 and (cur - srv_ts) <= stale_secs and st.get("enabled") is True:
            found.append(f"{WORKER_PREFIX}{entry.name}")
    return found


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
    jobs_base = wdir / "jobs"
    claimable: list[str] = []
    cancelled: list[str] = []
    if jobs_base.is_dir():
        for d in sorted(jobs_base.iterdir()):
            if not d.is_dir() or not JOB_ID_RE.fullmatch(d.name):
                continue
            meta = state_io.read_json(d / "job.json", {})
            if not isinstance(meta, dict):
                continue
            st = meta.get("status")
            if (d / "cancel").exists():
                if st in ("pending", "claimed"):
                    cancelled.append(d.name)
                continue
            if st == "pending":
                want_win = bool(meta.get("needs_window"))
                elig = evaluate_worker_eligibility(record, now=cur, needs_window_flag=want_win)
                if elig["eligible"]:
                    claimable.append(d.name)
    return {"ok": True, "server_ts": cur, "claimable": claimable, "cancelled": cancelled}


def server_enqueue_job(
    tryout_dir: Path,
    worker_id: str,
    job_spec: dict[str, Any],
    source_tar: bytes,
) -> dict[str, Any]:
    jid = validate_job_id(str(job_spec.get("job_id") or ""))
    jdir = job_dir(tryout_dir, worker_id, jid)
    jdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (jdir / "source.tar.gz").write_bytes(source_tar)
    meta = {**job_spec, "job_id": jid, "worker_id": validate_worker_id(worker_id), "status": "pending", "enqueued_at": time.time()}
    state_io.write_json_atomic(jdir / "job.json", meta, indent=2, mode=0o600)
    return meta


def server_claim_job(tryout_dir: Path, worker_id: str, job_id: str, *, now: float | None = None) -> dict[str, Any]:
    cur = time.time() if now is None else float(now)
    jdir = job_dir(tryout_dir, worker_id, job_id)
    lock = jdir / "claim.lock"
    if not (jdir / "job.json").is_file():
        return {"ok": False, "error": "job not found"}
    with state_io.file_lock(lock):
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


def server_store_artifacts(tryout_dir: Path, worker_id: str, job_id: str, tar_bytes: bytes) -> dict[str, Any]:
    jdir = job_dir(tryout_dir, worker_id, job_id)
    if not (jdir / "job.json").is_file():
        return {"ok": False, "error": "job not found"}
    tmp = jdir / f".artifacts.{os.getpid()}.tmp"
    tmp.write_bytes(tar_bytes)
    os.chmod(tmp, 0o600)
    os.replace(tmp, jdir / "artifacts.tar.gz")
    return {"ok": True, "bytes": len(tar_bytes)}


def server_finish_job(tryout_dir: Path, worker_id: str, job_id: str, result: dict[str, Any]) -> dict[str, Any]:
    jdir = job_dir(tryout_dir, worker_id, job_id)
    if not (jdir / "job.json").is_file():
        return {"ok": False, "error": "job not found"}
    state_io.write_json_atomic(jdir / "result.json", result, indent=2, mode=0o600)
    meta = state_io.read_json(jdir / "job.json", {})
    if isinstance(meta, dict):
        meta["status"] = "reroute" if result.get("reroute_reason") else "done"
        meta["finished_at"] = time.time()
        state_io.write_json_atomic(jdir / "job.json", meta, indent=2, mode=0o600)
    (jdir / "source.tar.gz").unlink(missing_ok=True)
    return {"ok": True}


def server_cancel_job(tryout_dir: Path, worker_id: str, job_id: str, reason: str = "cancelled") -> None:
    jdir = job_dir(tryout_dir, worker_id, job_id)
    if not jdir.is_dir():
        return
    (jdir / "cancel").write_text(f"{reason}\n")
    meta = state_io.read_json(jdir / "job.json", {})
    if isinstance(meta, dict) and meta.get("status") in ("pending", "claimed"):
        meta["status"] = "cancelled"
        meta["cancel_reason"] = reason
        state_io.write_json_atomic(jdir / "job.json", meta, indent=2, mode=0o600)
    (jdir / "source.tar.gz").unlink(missing_ok=True)


def server_gc_workers(tryout_dir: Path, max_age_hours: float = 24.0) -> list[str]:
    base = workers_root(tryout_dir)
    if not base.is_dir():
        return []
    cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
    removed: list[str] = []
    for wdir in sorted(base.iterdir()):
        jobs_base = wdir / "jobs"
        if not jobs_base.is_dir():
            continue
        for jdir in list(jobs_base.iterdir()):
            with contextlib.suppress(OSError):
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

    def check_once(self) -> str:
        if self.cancel_check is not None and self.cancel_check():
            return "cancelled"
        s = self.sensors_fn()
        if s.get("enabled") is not True:
            return "disabled"
        if s.get("ac_power") is not True:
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
        while not self.stop_event.wait(self.poll_secs):
            now_wall = time.time()
            now_mono = time.monotonic()
            # A wall-clock jump far beyond monotonic elapsed time indicates macOS slept.
            if (now_wall - last_wall) - (now_mono - last_mono) > self.sleep_jump_secs:
                self._trip("host_dropped")
                return
            last_wall, last_mono = now_wall, now_mono
            if why := self.check_once():
                self._trip(why)
                return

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
    tel["gates_passed"] = sum(1 for g in gates if g.get("ok"))
    tel["gates_failed"] = sum(1 for g in gates if not g.get("ok"))
    return {
        "ok": bool(first.get("ok", True)) and bool(second.get("ok", True)) and not defects,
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
    if early := guard.check_once():
        return None, early
    guard.start()
    try:
        res = exec_fn(**exec_kwargs, cancel_event=guard.cancel_event)
    finally:
        guard.stop()
    return res, guard.reason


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
    """Run one pulled job on this Mac, enforcing windowless vs 03:00-08:30 windowed rules.

    - Windowless gates finish even past 08:30 (only aborted if switch disabled, unplugged, slept, or cancelled).
    - Windowed gates and screenshots stop cleanly at 08:30 (or screen lock / switch off / unplug) and return
      `reroute_reason` + unfinished work so the greenlight host reruns them on the fallback host.
    """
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
    common = {
        "cwd": cwd,
        "out_dir": out_dir,
        "tier": tier,
        "slot_dir": locks,
        "max_slots": int(job.get("max_slots") or 1),
        "min_free_gb": float(job.get("min_free_gb") or 5.0),
        "gc_hours": float(job.get("gc_hours") or 24.0),
        "runner_label": runner_label,
        "fail_fast": bool(job.get("fail_fast", True)),
        "split_pools": bool(job.get("split_pools", True)),
        "slot_wait_secs": job.get("slot_wait_secs"),
        "budget_secs": job.get("budget_secs"),
    }
    wl_gates = [g for g in gates if g in WINDOWLESS_GATES]
    win_gates = [g for g in gates if g not in WINDOWLESS_GATES]

    wl_bundle: dict[str, Any] | None = None
    if wl_gates:
        wl_bundle, wl_why = _run_phase_with_guard(
            runner_fn, is_windowed=False, sensors_fn=read_sensors, cancel_check=cancel_check,
            poll_secs=poll_secs, unplug_grace_secs=unplug_grace_secs,
            exec_kwargs={**common, "gates": wl_gates, "want_fuzz": False, "want_screenshots": False},
        )
        if wl_why:
            rem_wl = _unfinished_gates(wl_gates, wl_bundle)
            out = _merge_phase_bundles(wl_bundle, None, tier, runner_label)
            return {**out, "ok": False, "reroute_reason": wl_why,
                    "reroute_gates": [*rem_wl, *win_gates],
                    "reroute_screenshots": want_shots, "reroute_fuzz": want_fuzz}
        if common["fail_fast"] and wl_bundle and not wl_bundle.get("ok"):
            return wl_bundle

    if not win_gates and not want_shots:
        return wl_bundle or _merge_phase_bundles(None, None, tier, runner_label)

    win_bundle, win_why = _run_phase_with_guard(
        runner_fn, is_windowed=True, sensors_fn=read_sensors, cancel_check=cancel_check,
        poll_secs=poll_secs, unplug_grace_secs=unplug_grace_secs,
        exec_kwargs={**common, "gates": win_gates, "want_fuzz": False, "want_screenshots": want_shots},
    )
    merged = _merge_phase_bundles(wl_bundle, win_bundle, tier, runner_label)
    if win_why:
        rem_win = _unfinished_gates(win_gates, win_bundle)
        shots_done = bool((win_bundle or {}).get("screenshots"))
        return {**merged, "ok": False, "reroute_reason": win_why,
                "reroute_gates": rem_win,
                "reroute_screenshots": want_shots and not shots_done,
                "reroute_fuzz": want_fuzz and ("bughunt-fuzz" in rem_win)}
    return merged


# ---- Outbound SSH client loop (runs on the Mac, zero inbound SSH) ----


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
    ) -> None:
        self.server = ssh_util.validate_host(server, context="tryout worker")
        self.worker_id = validate_worker_id(worker_id)
        self.remote_home = remote_home
        self.remote_code = remote_code
        self.local_root = (local_root or Path(DEFAULT_REMOTE_ROOT).expanduser()).resolve()
        self.policy_file = policy_file
        self.heartbeat_secs = max(1.0, float(heartbeat_secs))
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self._cancelled_lock = threading.Lock()
        self._cancelled_jobs: set[str] = set()
        self._active_lock = threading.Lock()
        self._active_jobs: set[str] = set()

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
            st["active_jobs"] = len(self._active_jobs)
        return st

    def send_heartbeat(self, *, force_disabled: bool = False) -> dict[str, Any]:
        payload = json.dumps(self._current_status(force_disabled=force_disabled)).encode()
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

    def _run_job(self, job_id: str) -> None:
        with self._active_lock:
            self._active_jobs.add(job_id)
        mirror = self.local_root / "mirrors" / f"w-{job_id}"
        out_dir = self.local_root / "runs" / f"w-{job_id}"
        caff: subprocess.Popen[bytes] | None = None
        try:
            cl = self._ssh("claim", ["--id", self.worker_id, "--job", job_id], timeout=20)
            if cl.returncode != 0:
                return
            claimed = json.loads(cl.stdout.decode(errors="replace").strip() or "{}")
            if not claimed.get("ok") or not isinstance(claimed.get("job"), dict):
                return
            job = claimed["job"]
            src = self._ssh("fetch", ["--id", self.worker_id, "--job", job_id], timeout=180)
            if src.returncode != 0 or not src.stdout:
                return
            safe_extract_tar(src.stdout, mirror)
            out_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform == "darwin" and shutil.which("caffeinate"):
                with contextlib.suppress(OSError):
                    caff = subprocess.Popen(["/usr/bin/caffeinate", "-dimsu", "-w", str(os.getpid())])
            result = execute_worker_job(
                mirror, out_dir, job, slot_dir=self.local_root / "locks",
                policy_file=self.policy_file, cancel_check=lambda: self._is_cancelled(job_id),
            )
            shots_dir = out_dir / "screenshots"
            if shots_dir.is_dir() and any(shots_dir.iterdir()):
                art = pack_dir_tar(out_dir)
                self._ssh("upload-artifacts", ["--id", self.worker_id, "--job", job_id], input_bytes=art, timeout=180)
            self._ssh("finish", ["--id", self.worker_id, "--job", job_id], input_bytes=json.dumps(result).encode(), timeout=30)
            diag.event("tryout", op="worker_job", result="reroute" if result.get("reroute_reason") else ("ok" if result.get("ok") else "fail"))
        except Exception as e:  # noqa: BLE001 - worker loop must survive bad jobs cleanly
            diag.event("tryout", op="worker_job", **diag.failure(e))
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
                                if jid in self._active_jobs:
                                    continue
                            t = threading.Thread(target=self._run_job, args=(jid,), daemon=True)
                            t.start()
                            workers.append(t)
                    workers = [t for t in workers if t.is_alive()]
                    self.wake_event.wait(self.heartbeat_secs)
                    self.wake_event.clear()
            finally:
                for t in workers:
                    t.join(timeout=10.0)
                with contextlib.suppress(Exception):
                    self.send_heartbeat(force_disabled=True)
        return 0


# ---- Optional non-sudo user LaunchAgent plist helper ----


def launchagent_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHAGENT_LABEL}.plist"


def build_launchagent_plist(
    server: str,
    worker_id: str,
    *,
    remote_home: str = DEFAULT_REMOTE_HOME,
    remote_code: str = DEFAULT_REMOTE_CODE,
    script_path: Path | None = None,
    python_exe: str | None = None,
) -> dict[str, Any]:
    script = str(script_path or Path(__file__).resolve())
    py = python_exe or sys.executable
    log_dir = Path(DEFAULT_REMOTE_ROOT).expanduser() / "logs"
    return {
        "Label": LAUNCHAGENT_LABEL,
        "ProgramArguments": [
            py, script, "run",
            "--server", ssh_util.validate_host(server, context="tryout worker"),
            "--id", validate_worker_id(worker_id),
            "--remote-home", remote_home,
            "--remote-code", remote_code,
        ],
        "EnvironmentVariables": {
            "PATH": f"{Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / "worker.out.log"),
        "StandardErrorPath": str(log_dir / "worker.err.log"),
    }


def install_launchagent(server: str, worker_id: str, remote_home: str, remote_code: str) -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"ok": False, "error": "LaunchAgent installation is macOS-only"}
    plist_data = build_launchagent_plist(server, worker_id, remote_home=remote_home, remote_code=remote_code)
    p = launchagent_plist_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    (Path(DEFAULT_REMOTE_ROOT).expanduser() / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    with p.open("wb") as fh:
        plistlib.dump(plist_data, fh)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHAGENT_LABEL}"], capture_output=True, timeout=15)
    boot = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(p)], capture_output=True, text=True, timeout=15)
    return {"ok": boot.returncode == 0, "plist": str(p), "error": (boot.stderr or boot.stdout).strip()[:240] if boot.returncode else ""}


def uninstall_launchagent() -> dict[str, Any]:
    p = launchagent_plist_path()
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCHAGENT_LABEL}"], capture_output=True, timeout=15)
    p.unlink(missing_ok=True)
    return {"ok": True, "removed": str(p)}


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

    p_in = sub.add_parser("install-agent", help="Install a user-level macOS LaunchAgent (no sudo)")
    p_in.add_argument("--server", required=True)
    p_in.add_argument("--id", dest="worker_id", default=default_worker_id())
    p_in.add_argument("--remote-home", default=DEFAULT_REMOTE_HOME)
    p_in.add_argument("--remote-code", default=DEFAULT_REMOTE_CODE)

    sub.add_parser("uninstall-agent", help="Remove the user-level macOS LaunchAgent")
    return ap


def main(argv: list[str] | None = None) -> int:
    a = _build_parser().parse_args(argv)
    try:
        if a.cmd == "run":
            pol = Path(a.policy).expanduser() if a.policy else None
            client = WorkerClient(
                a.server, a.worker_id, remote_home=a.remote_home, remote_code=a.remote_code,
                policy_file=pol, heartbeat_secs=a.heartbeat_secs,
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
        if a.cmd == "wake-schedule":
            info = wake_schedule_info()
            if a.json:
                print(json.dumps(info, indent=2))
            else:
                print(f"Apply once on your Mac:\n  {info['apply_command']}\n\nCheck:\n  {info['check_command']}\n\nRemove:\n  {info['cancel_command']}\n\n{info['note']}")
            return 0
        if a.cmd == "install-agent":
            res = install_launchagent(a.server, a.worker_id, a.remote_home, a.remote_code)
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        res = uninstall_launchagent()
        print(json.dumps(res, indent=2))
        return 0
    except (ValueError, RuntimeError, OSError) as e:
        print(json.dumps({"ok": False, "error": str(e)}, indent=2))
        return 1


if __name__ == "__main__":
    diag.install("tryout_worker")
    sys.exit(main())
