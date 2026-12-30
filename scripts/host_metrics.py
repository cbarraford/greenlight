#!/usr/bin/env python3
"""host_metrics: fast, stdlib-only local CPU, RAM, swap, and disk metrics for Greenlight.

    host_metrics.py [--fresh]   print one JSON object of host resource readings + warn/critical level

Supports Linux (/proc/stat, /proc/loadavg, /proc/meminfo) and macOS (os.getloadavg,
sysctl hw.memsize, vm_stat, sysctl vm.swapusage), plus shutil.disk_usage("~").
Results are cached in-process for 10s by default (<5ms local execution).
Thresholds can be overridden via $GREENLIGHT_HOME/config.json under "host_metrics".
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

LEVEL_ORDER = {"ok": 0, "warn": 1, "critical": 2}
DEFAULT_TTL = 10.0
CPU_DELTA_MAX_AGE = 600.0

DEFAULT_THRESHOLDS: dict[str, float] = {
    "mem_warn_pct": 80.0,
    "mem_crit_pct": 92.0,
    "disk_warn_pct": 85.0,
    "disk_crit_pct": 95.0,
    "disk_warn_free_gb": 10.0,
    "disk_crit_free_gb": 3.0,
    "cpu_warn_pct": 85.0,
    "cpu_crit_pct": 95.0,
    "cpu_warn_load_ratio": 1.5,
    "cpu_crit_load_ratio": 3.0,
    "swap_warn_pct": 50.0,
    "swap_crit_pct": 80.0,
}

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_THRESH_CACHE: tuple[tuple[str, int, int, int, int] | None, dict[str, float]] = (None, {})
_MEMSIZE_BYTES: int | None = None
_GIB = float(1024 ** 3)
_MIB_KB = float(1024 ** 2)
_SWAP_UNITS = {"B": 1.0 / _GIB, "K": 1024.0 / _GIB, "M": 1.0 / 1024.0, "G": 1.0, "T": 1024.0}


def _state_dir() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def _cpu_prev_path() -> Path:
    return _state_dir() / "diag" / "cpu_prev.json"


def _num(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def load_thresholds(overrides: dict[str, Any] | None = None) -> dict[str, float]:
    """Return effective threshold dict, merging config.json['host_metrics'] and optional overrides."""
    global _THRESH_CACHE
    if overrides is None:
        cfg_path = _state_dir() / "config.json"
        try:
            st = cfg_path.stat()
            key = (str(cfg_path), *diag.stat_key(cfg_path, st))
        except OSError:
            return dict(DEFAULT_THRESHOLDS)
        with _CACHE_LOCK:
            if _THRESH_CACHE[0] == key:
                return dict(_THRESH_CACHE[1])
        raw: dict[str, Any] = {}
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                cfg = json.load(fh)
            if isinstance(cfg, dict) and isinstance(cfg.get("host_metrics"), dict):
                raw = cfg["host_metrics"]
        except (OSError, ValueError):
            raw = {}
        t = dict(DEFAULT_THRESHOLDS)
        _apply_threshold_overrides(t, raw)
        with _CACHE_LOCK:
            _THRESH_CACHE = (key, dict(t))
        return t
    t = dict(DEFAULT_THRESHOLDS)
    _apply_threshold_overrides(t, overrides)
    return t


def _apply_threshold_overrides(target: dict[str, float], raw: dict[str, Any]) -> None:
    nested_map = {
        "mem": {"warn_pct": "mem_warn_pct", "crit_pct": "mem_crit_pct"},
        "ram": {"warn_pct": "mem_warn_pct", "crit_pct": "mem_crit_pct"},
        "disk": {
            "warn_pct": "disk_warn_pct",
            "crit_pct": "disk_crit_pct",
            "warn_free_gb": "disk_warn_free_gb",
            "crit_free_gb": "disk_crit_free_gb",
        },
        "cpu": {
            "warn_pct": "cpu_warn_pct",
            "crit_pct": "cpu_crit_pct",
            "warn_load_ratio": "cpu_warn_load_ratio",
            "crit_load_ratio": "cpu_crit_load_ratio",
        },
        "swap": {"warn_pct": "swap_warn_pct", "crit_pct": "swap_crit_pct"},
    }
    for k, v in raw.items():
        if k in target:
            n = _num(v)
            if n is not None and n >= 0:
                target[k] = n
        elif k in nested_map and isinstance(v, dict):
            for sub_k, dst_k in nested_map[k].items():
                n = _num(v.get(sub_k))
                if n is not None and n >= 0:
                    target[dst_k] = n


def _worst(a: str, b: str) -> str:
    return a if LEVEL_ORDER.get(a, 0) >= LEVEL_ORDER.get(b, 0) else b


def classify_cpu(pct: float | None, load1: float | None, cores: int, thresholds: dict[str, float]) -> str:
    lvl = "ok"
    if pct is not None:
        if pct >= thresholds["cpu_crit_pct"]:
            lvl = _worst(lvl, "critical")
        elif pct >= thresholds["cpu_warn_pct"]:
            lvl = _worst(lvl, "warn")
    if load1 is not None and cores > 0:
        ratio = load1 / cores
        if ratio >= thresholds["cpu_crit_load_ratio"]:
            lvl = _worst(lvl, "critical")
        elif ratio >= thresholds["cpu_warn_load_ratio"]:
            lvl = _worst(lvl, "warn")
    return lvl


def classify_mem(pct: float, thresholds: dict[str, float]) -> str:
    if pct >= thresholds["mem_crit_pct"]:
        return "critical"
    if pct >= thresholds["mem_warn_pct"]:
        return "warn"
    return "ok"


def classify_swap(pct: float, total_gb: float, thresholds: dict[str, float]) -> str:
    if total_gb <= 0:
        return "ok"
    if pct >= thresholds["swap_crit_pct"]:
        return "critical"
    if pct >= thresholds["swap_warn_pct"]:
        return "warn"
    return "ok"


def cap_macos_swap(level: str, pressure: str | None) -> str:
    """`level`, but no worse than macOS's own memory pressure (kern.memorystatus_vm_pressure_level: 1 normal, 2 warn, 4 critical).
    macOS grows its swap files as it needs them, so nearly all of the swap being used is normal there. Unknown: `level` as it is."""
    cap = {"1": "ok", "2": "warn"}.get((pressure or "").strip(), level)
    return cap if _worst(cap, level) == level else level


def classify_disk(pct: float, free_gb: float, thresholds: dict[str, float]) -> str:
    if pct >= thresholds["disk_crit_pct"] or free_gb < thresholds["disk_crit_free_gb"]:
        return "critical"
    if pct >= thresholds["disk_warn_pct"] or free_gb < thresholds["disk_warn_free_gb"]:
        return "warn"
    return "ok"


def parse_proc_stat(text: str) -> tuple[int, int] | None:
    """Return (idle_ticks, total_ticks) from the aggregate `cpu ` line in /proc/stat."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            if len(parts) < 4:
                return None
            try:
                vals = [int(p) for p in parts]
            except ValueError:
                return None
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            return idle, sum(vals)
    return None


def parse_proc_loadavg(text: str) -> float | None:
    parts = text.strip().split()
    if not parts:
        return None
    try:
        return round(float(parts[0]), 2)
    except ValueError:
        return None


def parse_proc_meminfo(text: str) -> tuple[dict[str, float] | None, dict[str, float] | None]:
    """Parse Linux /proc/meminfo into (mem_raw, swap_raw) dicts with used_gb/total_gb/pct."""
    vals: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        toks = rest.strip().split()
        if not toks:
            continue
        try:
            vals[key.strip()] = int(toks[0])
        except ValueError:
            continue
    mem_raw: dict[str, float] | None = None
    total_kb = vals.get("MemTotal", 0)
    if total_kb > 0:
        avail_kb = vals.get("MemAvailable")
        if avail_kb is None:
            avail_kb = vals.get("MemFree", 0) + vals.get("Buffers", 0) + vals.get("Cached", 0)
        used_kb = max(0, min(total_kb, total_kb - avail_kb))
        mem_raw = {
            "used_gb": round(used_kb / _MIB_KB, 1),
            "total_gb": round(total_kb / _MIB_KB, 1),
            "pct": round(used_kb * 100.0 / total_kb, 1),
        }
    swap_raw: dict[str, float] | None = None
    if "SwapTotal" in vals:
        st_kb = max(0, vals["SwapTotal"])
        if st_kb > 0:
            sf_kb = max(0, min(st_kb, vals.get("SwapFree", st_kb)))
            su_kb = st_kb - sf_kb
            swap_raw = {
                "used_gb": round(su_kb / _MIB_KB, 1),
                "total_gb": round(st_kb / _MIB_KB, 1),
                "pct": round(su_kb * 100.0 / st_kb, 1),
            }
        else:
            swap_raw = {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}
    return mem_raw, swap_raw


def parse_vm_stat(text: str, total_bytes: int) -> dict[str, float] | None:
    """Parse macOS `vm_stat` output + total bytes into used_gb/total_gb/pct."""
    if total_bytes <= 0:
        return None
    m = re.search(r"page size of\s+(\d+)\s+bytes", text)
    page_size = int(m.group(1)) if m else 4096
    pages: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        cleaned = v.strip().rstrip(".")
        if cleaned.isdigit():
            pages[k.strip().lower()] = int(cleaned)
    used_pages = (
        pages.get("pages active", 0)
        + pages.get("pages wired down", 0)
        + pages.get("pages occupied by compressor", 0)
    )
    if used_pages <= 0 and not pages:
        return None
    used_bytes = max(0, min(total_bytes, used_pages * page_size))
    return {
        "used_gb": round(used_bytes / _GIB, 1),
        "total_gb": round(total_bytes / _GIB, 1),
        "pct": round(used_bytes * 100.0 / total_bytes, 1),
    }


def parse_macos_swap(text: str) -> dict[str, float] | None:
    """Parse macOS `sysctl -n vm.swapusage` output into used_gb/total_gb/pct."""
    tm = re.search(r"total\s*=\s*([\d.]+)\s*([BKMGT])", text, re.I)
    um = re.search(r"used\s*=\s*([\d.]+)\s*([BKMGT])", text, re.I)
    if not tm or not um:
        return None
    total_gb = float(tm.group(1)) * _SWAP_UNITS[tm.group(2).upper()]
    used_gb = float(um.group(1)) * _SWAP_UNITS[um.group(2).upper()]
    if total_gb <= 0:
        return {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}
    used_gb = max(0.0, min(total_gb, used_gb))
    return {
        "used_gb": round(used_gb, 1),
        "total_gb": round(total_gb, 1),
        "pct": round(used_gb * 100.0 / total_gb, 1),
    }


def _read_cpu_prev(path: Path) -> tuple[int, int, float] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            return None
        idle, total, ts = d.get("idle"), d.get("total"), d.get("ts")
        if (
            isinstance(idle, int)
            and not isinstance(idle, bool)
            and isinstance(total, int)
            and not isinstance(total, bool)
            and isinstance(ts, (int, float))
            and not isinstance(ts, bool)
        ):
            return idle, total, float(ts)
    except (OSError, ValueError):
        return None
    return None


def _write_cpu_prev(path: Path, idle: int, total: int, now: float) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"idle": idle, "total": total, "ts": now}, fh)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        pass


def _linux_cpu_pct(now: float) -> float | None:
    try:
        with open("/proc/stat", encoding="utf-8") as fh:
            sample = parse_proc_stat(fh.read())
    except OSError:
        return None
    if sample is None:
        return None
    idle, total = sample
    prev_path = _cpu_prev_path()
    prev = _read_cpu_prev(prev_path)
    _write_cpu_prev(prev_path, idle, total, now)
    if prev is None:
        return None
    p_idle, p_total, p_ts = prev
    dt = now - p_ts
    d_total = total - p_total
    d_idle = idle - p_idle
    if d_total <= 0 or d_idle < 0 or dt <= 0 or dt > CPU_DELTA_MAX_AGE:
        return None
    busy = max(0.0, min(1.0, 1.0 - (d_idle / d_total)))
    return round(busy * 100.0, 1)


def _run_cmd(argv: list[str], timeout: float = 1.0) -> str | None:
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "LC_ALL": "C"},  # sysctl writes 13312,00M where the comma is the decimal point
        )
        return res.stdout if res.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None




def _collect_cpu(system: str, now: float, thresholds: dict[str, float]) -> dict[str, Any] | None:
    cores = os.cpu_count() or 1
    load1: float | None = None
    pct: float | None = None
    if system == "Linux":
        try:
            with open("/proc/loadavg", encoding="utf-8") as fh:
                load1 = parse_proc_loadavg(fh.read())
        except OSError:
            load1 = None
        pct = _linux_cpu_pct(now)
    else:
        try:
            load1 = round(os.getloadavg()[0], 2)
        except OSError:
            load1 = None
    if load1 is None and pct is None:
        return None
    return {
        "pct": pct,
        "load1": load1,
        "cores": cores,
        "level": classify_cpu(pct, load1, cores, thresholds),
    }


def _collect_mem_swap(system: str, thresholds: dict[str, float]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    mem_raw: dict[str, float] | None = None
    swap_raw: dict[str, float] | None = None
    pressure: str | None = None
    if system == "Linux":
        try:
            with open("/proc/meminfo", encoding="utf-8") as fh:
                mem_raw, swap_raw = parse_proc_meminfo(fh.read())
        except OSError:
            return None, None
    elif system == "Darwin":
        global _MEMSIZE_BYTES
        with _CACHE_LOCK:
            total_bytes = _MEMSIZE_BYTES
        with ThreadPoolExecutor(max_workers=4 if total_bytes is None else 3) as ex:
            f_size = ex.submit(_run_cmd, ["sysctl", "-n", "hw.memsize"]) if total_bytes is None else None
            f_vm = ex.submit(_run_cmd, ["vm_stat"])
            f_swap = ex.submit(_run_cmd, ["sysctl", "-n", "vm.swapusage"])
            f_pressure = ex.submit(_run_cmd, ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
            vm_out = f_vm.result()
            swap_out = f_swap.result()
            pressure = f_pressure.result()
            if f_size is not None:
                size_out = f_size.result()
                if size_out:
                    try:
                        total_bytes = int(size_out.strip())
                        with _CACHE_LOCK:
                            _MEMSIZE_BYTES = total_bytes
                    except ValueError:
                        total_bytes = None
        if total_bytes and vm_out:
            mem_raw = parse_vm_stat(vm_out, total_bytes)
        if swap_out:
            swap_raw = parse_macos_swap(swap_out)
    mem = {**mem_raw, "level": classify_mem(mem_raw["pct"], thresholds)} if mem_raw else None
    if not swap_raw:
        return mem, None
    level = classify_swap(swap_raw["pct"], swap_raw["total_gb"], thresholds)
    return mem, {**swap_raw, "level": cap_macos_swap(level, pressure) if system == "Darwin" else level}


def _collect_disk(path: str, thresholds: dict[str, float]) -> dict[str, Any] | None:
    try:
        du = shutil.disk_usage(path)
    except OSError:
        return None
    if du.total <= 0:
        return None
    total_gb = round(du.total / _GIB, 1)
    free_gb = round(du.free / _GIB, 1)
    pct = round((du.total - du.free) * 100.0 / du.total, 1)
    return {
        "free_gb": free_gb,
        "total_gb": total_gb,
        "pct": pct,
        "level": classify_disk(pct, free_gb, thresholds),
    }


def clear_cache() -> None:
    """Reset the in-process TTL cache (for tests)."""
    global _THRESH_CACHE
    with _CACHE_LOCK:
        _CACHE["ts"] = 0.0
        _CACHE["data"] = None
        _THRESH_CACHE = (None, {})


def collect(
    *,
    ttl: float = DEFAULT_TTL,
    force: bool = False,
    thresholds: dict[str, Any] | None = None,
    disk_path: str | None = None,
) -> dict[str, Any]:
    """Collect local host CPU, RAM, swap, and disk metrics with optional TTL caching."""
    now = time.time()
    use_cache = not force and ttl > 0 and thresholds is None and disk_path is None
    if use_cache:
        with _CACHE_LOCK:
            cached = _CACHE.get("data")
            if isinstance(cached, dict) and (now - float(_CACHE.get("ts", 0.0))) < ttl:
                return dict(cached)
    eff = load_thresholds(thresholds)
    system = platform.system()
    cpu = _collect_cpu(system, now, eff)
    mem, swap = _collect_mem_swap(system, eff)
    disk = _collect_disk(disk_path or os.path.expanduser("~"), eff)
    overall = "ok"
    reasons: list[str] = []
    for label, comp in (("cpu", cpu), ("ram", mem), ("disk", disk), ("swap", swap)):
        if comp is None:
            continue
        lvl = str(comp.get("level") or "ok")
        overall = _worst(overall, lvl)
        if lvl in ("warn", "critical"):
            reasons.append(label)
    out: dict[str, Any] = {"level": overall, "reasons": reasons, "ts": int(now)}
    if cpu is not None:
        out["cpu"] = cpu
    if mem is not None:
        out["mem"] = mem
    if swap is not None:
        out["swap"] = swap
    if disk is not None:
        out["disk"] = disk
    if use_cache:
        with _CACHE_LOCK:
            _CACHE["ts"] = now
            _CACHE["data"] = dict(out)
    return out


def main() -> int:
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print((__doc__ or "").strip())
        return 0
    diag.install("host_metrics")
    fresh = "--fresh" in sys.argv[1:]
    print(json.dumps(collect(force=fresh)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
