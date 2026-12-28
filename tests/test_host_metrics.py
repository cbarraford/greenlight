"""Unit and integration tests for scripts/host_metrics.py, dash.py, and term_bridge.py metrics."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_BOOT_HOME = tempfile.mkdtemp(prefix="gl-host-metrics-")
os.environ["GREENLIGHT_HOME"] = _BOOT_HOME

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dash  # noqa: E402
import host_metrics  # noqa: E402
import term_bridge  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    host_metrics.clear_cache()
    return tmp_path


def test_parse_proc_stat_and_loadavg() -> None:
    sample = "cpu  100 20 30 500 50 5 5 0 0 0\ncpu0 50 10 15 250 25 2 2 0 0 0\n"
    assert host_metrics.parse_proc_stat(sample) == (550, 710)
    assert host_metrics.parse_proc_stat("cpu  10 20 30 40\n") == (40, 100)
    assert host_metrics.parse_proc_stat("cpu  10 20\n") is None
    assert host_metrics.parse_proc_stat("cpu  bad 20 30 40\n") is None
    assert host_metrics.parse_proc_stat("intr 1234\n") is None

    assert host_metrics.parse_proc_loadavg("1.234 0.98 0.50 1/200 12345\n") == 1.23
    assert host_metrics.parse_proc_loadavg("") is None
    assert host_metrics.parse_proc_loadavg("nanx 0 0") is None


def test_parse_proc_meminfo_variants() -> None:
    text = "\n".join([
        "MemTotal:       33554432 kB",
        "MemFree:         2097152 kB",
        "MemAvailable:    6291456 kB",
        "SwapTotal:       8388608 kB",
        "SwapFree:        4194304 kB",
        "BrokenLineWithoutColon",
        "BadVal:          notanint kB",
        "EmptyVal:",
    ])
    mem, swap = host_metrics.parse_proc_meminfo(text)
    assert mem == {"used_gb": 26.0, "total_gb": 32.0, "pct": 81.2}
    assert swap == {"used_gb": 4.0, "total_gb": 8.0, "pct": 50.0}

    # Fallback without MemAvailable + zero SwapTotal
    fallback = "MemTotal: 16777216 kB\nMemFree: 2097152 kB\nBuffers: 1048576 kB\nCached: 5242880 kB\nSwapTotal: 0 kB\n"
    mem2, swap2 = host_metrics.parse_proc_meminfo(fallback)
    assert mem2 == {"used_gb": 8.0, "total_gb": 16.0, "pct": 50.0}
    assert swap2 == {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}


def test_parse_macos_vm_stat_and_swap() -> None:
    vm_out = "\n".join([
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)",
        "Pages free:                               10000.",
        "Pages active:                             800000.",
        "Pages inactive:                           200000.",
        "Pages wired down:                         400000.",
        "Pages occupied by compressor:             200000.",
    ])
    total_bytes = 32 * (1024 ** 3)
    mem = host_metrics.parse_vm_stat(vm_out, total_bytes)
    # 1_400_000 * 16384 = 22_937_600_000 bytes (~21.4 GiB, ~66.8%)
    assert mem is not None
    assert mem["total_gb"] == 32.0
    assert 21.0 <= mem["used_gb"] <= 22.0
    assert 66.0 <= mem["pct"] <= 68.0

    assert host_metrics.parse_vm_stat(vm_out, 0) is None
    assert host_metrics.parse_vm_stat("header only\n", total_bytes) is None

    sw = host_metrics.parse_macos_swap("total = 4096.00M  used = 1024.00M  free = 3072.00M  (encrypted)")
    assert sw == {"used_gb": 1.0, "total_gb": 4.0, "pct": 25.0}
    sw_zero = host_metrics.parse_macos_swap("total = 0.00M  used = 0.00M  free = 0.00M")
    assert sw_zero == {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}
    assert host_metrics.parse_macos_swap("malformed") is None


def test_threshold_classification_and_config_overrides(tmp_path: Path) -> None:
    t = host_metrics.load_thresholds()
    assert host_metrics.classify_mem(79.9, t) == "ok"
    assert host_metrics.classify_mem(80.0, t) == "warn"
    assert host_metrics.classify_mem(92.0, t) == "critical"

    assert host_metrics.classify_disk(50.0, 20.0, t) == "ok"
    assert host_metrics.classify_disk(85.0, 50.0, t) == "warn"
    assert host_metrics.classify_disk(40.0, 9.5, t) == "warn"
    assert host_metrics.classify_disk(95.0, 50.0, t) == "critical"
    assert host_metrics.classify_disk(40.0, 2.5, t) == "critical"

    assert host_metrics.classify_cpu(40.0, 2.0, 8, t) == "ok"
    assert host_metrics.classify_cpu(86.0, 2.0, 8, t) == "warn"
    assert host_metrics.classify_cpu(20.0, 12.0, 8, t) == "warn"  # 12/8 = 1.5
    assert host_metrics.classify_cpu(96.0, 2.0, 8, t) == "critical"
    assert host_metrics.classify_cpu(None, 24.0, 8, t) == "critical"  # 24/8 = 3.0

    assert host_metrics.classify_swap(90.0, 0.0, t) == "ok"
    assert host_metrics.classify_swap(49.0, 8.0, t) == "ok"
    assert host_metrics.classify_swap(50.0, 8.0, t) == "warn"
    assert host_metrics.classify_swap(80.0, 8.0, t) == "critical"

    # macOS: a full swap file alone is no alarm, its own memory pressure decides how bad it can be
    assert [host_metrics.cap_macos_swap("critical", p) for p in ("1\n", "2\n", "4\n", None)] == ["ok", "warn", "critical", "critical"]
    assert host_metrics.cap_macos_swap("ok", "2") == "ok"
    assert host_metrics.cap_macos_swap("warn", "4") == "warn"

    # Config file overrides (flat + nested + invalid ignored)
    cfg = {
        "host_metrics": {
            "mem_warn_pct": 60,
            "mem_crit_pct": True,  # ignored (bool)
            "disk": {"warn_free_gb": 25.0, "crit_pct": 90.0},
            "cpu": {"warn_pct": -5},  # ignored (negative)
        }
    }
    (tmp_path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    t2 = host_metrics.load_thresholds()
    assert t2["mem_warn_pct"] == 60.0
    assert t2["mem_crit_pct"] == 92.0
    assert t2["disk_warn_free_gb"] == 25.0
    assert t2["disk_crit_pct"] == 90.0
    assert t2["cpu_warn_pct"] == 85.0


def test_linux_cpu_delta_file_mode_and_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stat_samples = iter([
        "cpu  100 0 100 800 0 0 0 0\n",
        "cpu  160 0 120 820 0 0 0 0\n",  # d_total=100, d_idle=20 -> 80.0%
        "cpu  10 0 10 10 0 0 0 0\n",     # counter reset -> None
    ])

    real_open = open

    def fake_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file) == "/proc/stat":
            import io
            return io.StringIO(next(stat_samples))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)
    assert host_metrics._linux_cpu_pct(1000.0) is None  # first sample seeds cpu_prev.json
    prev_path = tmp_path / "diag" / "cpu_prev.json"
    assert prev_path.is_file()
    assert stat.S_IMODE(prev_path.stat().st_mode) == 0o600

    assert host_metrics._linux_cpu_pct(1010.0) == 80.0
    assert host_metrics._linux_cpu_pct(1020.0) is None  # counter reset

    # Stale sample (> CPU_DELTA_MAX_AGE) returns None
    prev_path.write_text(json.dumps({"idle": 10, "total": 30, "ts": 100.0}), encoding="utf-8")
    stat_samples2 = iter(["cpu  50 0 50 100 0 0 0 0\n"])
    monkeypatch.setattr(
        "builtins.open",
        lambda file, *a, **kw: __import__("io").StringIO(next(stat_samples2)) if str(file) == "/proc/stat" else real_open(file, *a, **kw),
    )
    assert host_metrics._linux_cpu_pct(2000.0) is None


def test_a_macs_full_swap_is_no_alarm_without_memory_pressure(monkeypatch: pytest.MonkeyPatch) -> None:
    pressure = ["1\n"]
    cmds = {"vm.swapusage": lambda: "total = 9216.00M  used = 7929.69M  free = 1286.31M", "kern.memorystatus_vm_pressure_level": lambda: pressure[0]}
    monkeypatch.setattr(host_metrics, "_run_cmd", lambda argv, timeout=1.0: cmds.get(argv[-1], lambda: None)())
    t = host_metrics.load_thresholds()
    swap = host_metrics._collect_mem_swap("Darwin", t)[1]
    assert swap and swap["pct"] == 86.0 and swap["level"] == "ok"
    pressure[0] = "4\n"
    swap = host_metrics._collect_mem_swap("Darwin", t)[1]
    assert swap and swap["level"] == "critical"


def test_collect_cache_and_darwin_path(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def fake_cmd(argv: list[str], timeout: float = 1.0) -> str | None:
        calls["n"] += 1
        if argv == ["sysctl", "-n", "hw.memsize"]:
            return str(16 * (1024 ** 3))
        if argv == ["vm_stat"]:
            return (
                "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                "Pages active: 700000.\n"
                "Pages wired down: 200000.\n"
                "Pages occupied by compressor: 100000.\n"
            )
        if argv == ["sysctl", "-n", "vm.swapusage"]:
            return "total = 2048.00M  used = 1536.00M  free = 512.00M"
        return None

    monkeypatch.setattr(host_metrics.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(host_metrics, "_run_cmd", fake_cmd)
    monkeypatch.setattr(host_metrics.os, "getloadavg", lambda: (1.5, 1.2, 1.0))
    monkeypatch.setattr(host_metrics.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(
        host_metrics.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=500 * (1024 ** 3), free=100 * (1024 ** 3)),
    )

    first = host_metrics.collect(ttl=60.0)
    assert first["level"] == "critical"  # mem = 1000000 * 16384 / 16GiB = 95.4%
    assert "ram" in first["reasons"]
    assert "swap" in first["reasons"]  # swap 75% -> warn
    assert first["cpu"]["pct"] is None
    assert first["cpu"]["load1"] == 1.5
    assert first["disk"]["level"] == "ok"
    count_after_first = calls["n"]

    second = host_metrics.collect(ttl=60.0)
    assert second == first
    assert calls["n"] == count_after_first  # served from cache

    host_metrics.collect(ttl=60.0, force=True)
    assert calls["n"] > count_after_first


def test_error_resilience_when_collectors_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_metrics.platform, "system", lambda: "Linux")

    def boom_open(*_a: Any, **_kw: Any) -> Any:
        raise OSError("no proc")

    monkeypatch.setattr("builtins.open", boom_open)
    monkeypatch.setattr(host_metrics.shutil, "disk_usage", lambda _p: (_ for _ in ()).throw(OSError("no disk")))
    res = host_metrics.collect(force=True)
    assert res["level"] == "ok"
    assert res["reasons"] == []
    assert "cpu" not in res and "mem" not in res and "disk" not in res


def test_cli_dash_and_term_bridge_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # CLI main()
    monkeypatch.setattr(sys, "argv", ["host_metrics.py", "--fresh"])
    assert host_metrics.main() == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert cli_data["level"] in ("ok", "warn", "critical")
    assert isinstance(cli_data["ts"], int)

    # dash.host_metrics_now() normal + error safety
    hm = dash.host_metrics_now()
    assert isinstance(hm, dict) and hm["level"] in ("ok", "warn", "critical")
    monkeypatch.setattr(dash.host_metrics, "collect", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert dash.host_metrics_now() is None

    # dash.snapshot() includes hostMetrics when scan_error early-returns
    monkeypatch.setattr(dash.greenlight, "STATE", tmp_path)
    (tmp_path / "scan_error.json").write_text(json.dumps({"ts": int(time.time()) + 10, "msg": "err", "fix": "fix"}), encoding="utf-8")
    sample = {"level": "warn", "reasons": ["ram"], "ts": 123, "mem": {"used_gb": 26.0, "total_gb": 32.0, "pct": 81.2, "level": "warn"}}
    monkeypatch.setattr(dash, "host_metrics_now", lambda: sample)
    monkeypatch.setattr(dash, "usage_now", lambda since=0: [])
    snap = dash.snapshot()
    assert snap["hostMetrics"] == sample

    # term_bridge {"op": "metrics"} emits {"e": "metrics", "metrics": ...}
    sent: list[dict[str, Any]] = []
    bridge = object.__new__(term_bridge.TermBridge)
    bridge.send = sent.append  # type: ignore[method-assign]
    monkeypatch.setattr(term_bridge.host_metrics, "collect", lambda: sample)
    bridge._handle_message({"op": "metrics"})
    assert sent == [{"e": "metrics", "metrics": sample}]


def test_run_cmd_handles_missing_binary() -> None:
    assert host_metrics._run_cmd(["definitely-nonexistent-binary-gl-xyz"]) is None
    res = subprocess.run([sys.executable, str(ROOT / "scripts" / "host_metrics.py"), "--fresh"], capture_output=True, text=True, check=True)
    parsed = json.loads(res.stdout)
    assert parsed["level"] in ("ok", "warn", "critical")
    assert "disk" in parsed


def test_commands_print_numbers_with_a_point_in_any_language(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS's sysctl writes swap as 13312,00M on a German or French Mac, which read as no swap at all."""
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    assert host_metrics._run_cmd(["/bin/sh", "-c", 'printf %s "$LC_ALL"']) == "C"
    if sys.platform == "darwin":
        assert host_metrics.parse_macos_swap(host_metrics._run_cmd(["sysctl", "-n", "vm.swapusage"]) or "") is not None
