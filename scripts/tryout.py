#!/usr/bin/env python3
"""Remote & local try-out runner for Greenlight: executes diff-driven test gates, UI screenshots,
short fuzz soaks, and graded verification dossiers on a Mac server (e.g. `mini`) or locally.

    tryout.py doctor [--host HOST] [--json]                     check host health, RAM, disk, WindowServer, and tools
    tryout.py status [--host HOST] [--json]                     check slot lock state, mirrors, and disk usage
    tryout.py gc [--host HOST] [--max-age-hours 24] [--json]    prune stale mirrors, artifacts, and dead locks
    tryout.py plan [--cwd P] [--base origin/main] [--json]      classify diff, list required gates/tiers/scenarios
    tryout.py run [--cwd P] [--host HOST] [--tier auto|...]     run try-out gates, pull artifacts, optionally grade & record
                  [--base origin/main] [--fuzz] [--screenshots] [--compare-base] [--grade] [--record project#iid]

Stdlib only, Python 3.10+. Reuses SSH ControlMaster multiplexing and atomic slot locks so an 8 GB Mac mini
queues concurrent PRs cleanly instead of thrashing memory or filling disk.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import lifestage  # noqa: E402
import verify_grade  # noqa: E402

_HOST_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}\Z")
REMOTE_PATH_EXPORT = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH; '
DEFAULT_REMOTE_ROOT = "~/.greenlight-tryout"
DEFAULT_MAX_SLOTS = 1
DEFAULT_MIN_FREE_GB = 5.0
DEFAULT_GC_HOURS = 24.0
DEFAULT_SLOT_WAIT_SECS = 600
SYNC_EXCLUDES = (
    ".git", "DerivedData", ".build", "Pods", "node_modules", ".swiftpm", "Carthage",
    "*.xcresult", ".DS_Store", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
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
    "bughunt-fuzz": ["make", "bughunt"],
}
MAC_ONLY_GATES = frozenset({"typecheck", "test-swift", "test-ui", "test-webkit", "bughunt-fuzz", "macos-test", "macos-snap"})


def gl_home() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def tryout_root() -> Path:
    return gl_home() / "tryout"


_LOOPBACK_RE = re.compile(r"127(?:\.\d{1,3}){3}")


def _is_this_machine(host: str) -> bool:
    bare = (host or "").strip().lower().split("@")[-1]
    if not bare or bare in ("local", "localhost", "::1") or _LOOPBACK_RE.fullmatch(bare):
        return True
    me = platform.node().lower()
    return bool(me) and bare.split(".")[0] in (me, me.split(".")[0])


def _resolve_host(host: str, cfg: dict[str, Any], needs_mac: bool) -> str:
    chosen = validate_host(host or (cfg["host"] if needs_mac else "local"))
    return "local" if chosen != "local" and _is_this_machine(chosen) else chosen


def validate_host(host: str) -> str:
    h = (host or "").strip()
    if h in ("", "local"):
        return "local"
    if h.startswith("-") or not _HOST_RE.fullmatch(h):
        raise ValueError(f"invalid tryout SSH host: {host!r}")
    return h


def load_config(cwd: str | Path = ".") -> dict[str, Any]:
    """Merged tryout config from $GREENLIGHT_HOME/config.json['tryout'], repo .greenlight-tryout.json, and env."""
    cfg: dict[str, Any] = {
        "host": "",
        "remote_root": DEFAULT_REMOTE_ROOT,
        "max_slots": DEFAULT_MAX_SLOTS,
        "min_free_gb": DEFAULT_MIN_FREE_GB,
        "gc_hours": DEFAULT_GC_HOURS,
        "slot_wait_secs": DEFAULT_SLOT_WAIT_SECS,
    }
    for path in (gl_home() / "config.json", Path(cwd).resolve() / ".greenlight-tryout.json"):
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        sec = raw.get("tryout") if path.name == "config.json" and isinstance(raw, dict) else raw
        if isinstance(sec, dict):
            cfg.update({k: v for k, v in sec.items() if v is not None})
    if os.environ.get("GREENLIGHT_TRYOUT_HOST"):
        cfg["host"] = os.environ["GREENLIGHT_TRYOUT_HOST"].strip()
    return cfg


def workspace_slug(ws_path: str | Path) -> str:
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
    digest = hashlib.sha1(host.encode()).hexdigest()[:12]
    return _ssh_dir() / f"tryout-{digest}.sock"


def _ssh_base(host: str) -> list[str]:
    h = validate_host(host)
    if h == "local":
        raise ValueError("_ssh_base requires a remote host")
    return [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
        "-o", "ControlMaster=auto", "-o", "ControlPersist=120",
        "-o", f"ControlPath={_control_path(h)}", "--", h,
    ]


def _ssh_run(host: str, remote_cmd: str, timeout: int = 300, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    argv = [*_ssh_base(host), remote_cmd]
    try:
        return subprocess.run(argv, input=input_bytes, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, b"", b"ssh: command not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, b"", f"ssh timed out after {timeout}s".encode())


def _remote_shell_path(expr: str) -> str:
    if expr == "~":
        return '"$HOME"'
    if expr.startswith("~/"):
        return '"$HOME"/' + shlex.quote(expr[2:])
    return shlex.quote(expr)


# ---- Atomic slot locking (queues concurrent jobs on an 8 GB Mac mini) ----

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextlib.contextmanager
def acquire_slot(lock_dir: Path, max_slots: int = DEFAULT_MAX_SLOTS, wait_secs: int = DEFAULT_SLOT_WAIT_SECS, label: str = ""):
    """Acquire one of `max_slots` atomic lock directories, reclaiming dead PIDs automatically."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(1, wait_secs)
    held: Path | None = None
    while held is None:
        for slot in range(1, max(1, max_slots) + 1):
            d = lock_dir / f"slot-{slot}.lock"
            try:
                d.mkdir()
                (d / "meta.json").write_text(json.dumps({"pid": os.getpid(), "ts": int(time.time()), "label": label[:80]}))
                held = d
                break
            except FileExistsError:
                _reclaim_if_dead(d)
        if held is not None:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f"all {max_slots} tryout slot(s) busy in {lock_dir} after {wait_secs}s")
        time.sleep(2.0)
    try:
        yield held
    finally:
        shutil.rmtree(held, ignore_errors=True)


def _reclaim_if_dead(slot_dir: Path) -> bool:
    meta = slot_dir / "meta.json"
    try:
        info = json.loads(meta.read_text()) if meta.exists() else {}
        pid = int(info.get("pid") or 0)
    except (OSError, ValueError):
        pid = 0
    if pid and not _pid_alive(pid):
        shutil.rmtree(slot_dir, ignore_errors=True)
        return True
    # Also reclaim orphaned empty lock dir older than 30s (crashed between mkdir and meta write)
    try:
        if not meta.exists() and (time.time() - slot_dir.stat().st_mtime) > 30:
            shutil.rmtree(slot_dir, ignore_errors=True)
            return True
    except OSError:
        pass
    return False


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


def local_status(root_dir: Path | None = None) -> dict[str, Any]:
    """Inspect local/remote tryout root: active slots, mirror count, and disk usage."""
    root = root_dir or Path(DEFAULT_REMOTE_ROOT).expanduser()
    locks = root / "locks"
    active: list[dict[str, Any]] = []
    if locks.is_dir():
        for d in sorted(locks.glob("slot-*.lock")):
            if _reclaim_if_dead(d):
                continue
            try:
                meta = json.loads((d / "meta.json").read_text())
            except (OSError, ValueError):
                meta = {}
            active.append({"slot": d.name, **meta})
    mirrors = sorted(p.name for p in (root / "mirrors").iterdir() if p.is_dir()) if (root / "mirrors").is_dir() else []
    usage = shutil.disk_usage(str(root if root.exists() else Path.home()))
    return {
        "root": str(root),
        "busy": bool(active),
        "active_slots": active,
        "mirrors": mirrors,
        "usage_mb": _dir_size_mb(root),
        "free_gb": round(usage.free / (1 << 30), 2),
    }


def local_gc(root_dir: Path | None = None, max_age_hours: float = DEFAULT_GC_HOURS) -> dict[str, Any]:
    """Prune stale mirrors, old run outputs, and dead slot locks under `root_dir`."""
    root = root_dir or Path(DEFAULT_REMOTE_ROOT).expanduser()
    cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
    removed: list[str] = []
    reclaimed_dead = 0
    if (root / "locks").is_dir():
        for d in (root / "locks").glob("slot-*.lock"):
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
    usage = shutil.disk_usage(str(root if root.exists() else Path.home()))
    return {"ok": True, "removed": removed, "reclaimed_locks": reclaimed_dead, "free_gb": round(usage.free / (1 << 30), 2)}


def _run_gate_cmd(cwd: Path, name: str, argv: list[str], timeout: int = 600) -> dict[str, Any]:
    t0 = time.monotonic()
    env = dict(os.environ)
    env["PATH"] = f"{Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
    if not shutil.which("uv", path=env["PATH"]):
        env["PY"] = sys.executable
    try:
        p = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env)
        secs = round(time.monotonic() - t0, 2)
        tail = "\n".join((p.stderr or p.stdout or "").strip().splitlines()[-8:])
        return {"name": name, "ok": p.returncode == 0, "rc": p.returncode, "secs": secs,
                "detail": "ok" if p.returncode == 0 else (tail[:240] or f"exit {p.returncode}")}
    except subprocess.TimeoutExpired:
        return {"name": name, "ok": False, "rc": 124, "secs": round(time.monotonic() - t0, 2), "detail": f"timed out after {timeout}s"}
    except OSError as e:
        return {"name": name, "ok": False, "rc": 127, "secs": round(time.monotonic() - t0, 2), "detail": str(e)[:240]}


def _capture_uitest_shots(cwd: Path, out_dir: Path) -> tuple[list[str], dict[str, Any], list[str]]:
    """Capture isolated light/dark screenshots via scripts/uitest.py when running on macOS."""
    shots: list[str] = []
    unproven: list[str] = []
    telemetry: dict[str, Any] = {}
    if sys.platform != "darwin":
        return shots, telemetry, ["macOS --uitest screenshots require Darwin host"]
    uitest_py = cwd / "scripts" / "uitest.py"
    if not uitest_py.is_file():
        return shots, telemetry, []
    shot_dir = out_dir / "screenshots"
    shot_dir.mkdir(parents=True, exist_ok=True)
    py = shutil.which("uv")
    prefix = [py, "run", "--no-project", "python", str(uitest_py)] if py else [sys.executable, str(uitest_py)]
    sock = ""
    try:
        st = subprocess.run([*prefix, "start", "--fixture", "default"], cwd=str(cwd), capture_output=True, text=True, timeout=180)
        if st.returncode != 0:
            return shots, telemetry, [f"uitest start failed: {(st.stderr or st.stdout).strip()[:160]}"]
        info = json.loads(st.stdout)
        sock = str(info.get("socket") or "")
        if not sock:
            return shots, telemetry, ["uitest start returned no socket"]
        for theme, w, h in (("light", 1280, 820), ("dark", 1280, 820), ("dark", 480, 760)):
            subprocess.run([*prefix, "action", "--socket", sock, "resize", "--width", str(w), "--height", str(h)],
                           cwd=str(cwd), capture_output=True, text=True, timeout=20)
            js_theme = (
                "(() => { const r = document.documentElement; "
                "for (const p of [...r.style]) if (p.startsWith('--mc-')) r.style.removeProperty(p); "
                f"r.dataset.appearance = {json.dumps(theme)}; return r.dataset.appearance; }})()"
            )
            subprocess.run([*prefix, "eval", "--socket", sock, "--target", "dashboard", js_theme],
                           cwd=str(cwd), capture_output=True, text=True, timeout=20)
            time.sleep(0.25)
            out_png = shot_dir / f"dashboard-{theme}-{w}x{h}.png"
            cap = subprocess.run([*prefix, "screenshot", "--socket", sock, "--window", "dashboard", "--out", str(out_png)],
                                 cwd=str(cwd), capture_output=True, text=True, timeout=30)
            if cap.returncode == 0 and out_png.is_file():
                shots.append(str(out_png))
        state_p = subprocess.run([*prefix, "state", "--socket", sock], cwd=str(cwd), capture_output=True, text=True, timeout=20)
        if state_p.returncode == 0:
            with contextlib.suppress(ValueError):
                st_j = json.loads(state_p.stdout)
                telemetry["page_errors"] = len(st_j.get("jsErrors") or [])
    except Exception as e:  # noqa: BLE001
        unproven.append(f"uitest screenshot error: {type(e).__name__}: {str(e)[:140]}")
    finally:
        if sock:
            with contextlib.suppress(Exception):
                subprocess.run([*prefix, "stop", "--socket", sock], cwd=str(cwd), capture_output=True, text=True, timeout=20)
    return shots, telemetry, unproven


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
) -> dict[str, Any]:
    """Execute requested try-out gates on the current machine under an atomic slot lock."""
    out_dir.mkdir(parents=True, exist_ok=True)
    local_gc(slot_dir.parent, max_age_hours=gc_hours)
    usage = shutil.disk_usage(str(out_dir))
    free_gb = round(usage.free / (1 << 30), 2)
    if free_gb < min_free_gb:
        return {"ok": False, "error": f"insufficient disk space on {runner_label}: {free_gb} GB free < {min_free_gb} GB"}

    gate_list = list(gates)
    if want_fuzz and "bughunt-fuzz" not in gate_list and sys.platform == "darwin":
        gate_list.append("bughunt-fuzz")

    results: list[dict[str, Any]] = []
    unproven: list[str] = []
    defects: list[str] = []
    shots: list[str] = []
    telemetry: dict[str, Any] = {"runner_os": platform.system(), "free_gb": free_gb}
    t0 = time.monotonic()

    with acquire_slot(slot_dir, max_slots=max_slots, label=cwd.name):
        for g in gate_list:
            if g in MAC_ONLY_GATES and sys.platform != "darwin":
                unproven.append(f"gate `{g}` requires macOS (ran on {platform.system()})")
                continue
            argv = GATE_CMDS.get(g)
            if not argv:
                unproven.append(f"unknown gate `{g}` skipped")
                continue
            res = _run_gate_cmd(cwd, g, argv)
            results.append(res)
            if not res["ok"]:
                defects.append(f"hard gate `{g}` failed: {res['detail']}")
        if want_screenshots:
            s_paths, s_tel, s_unp = _capture_uitest_shots(cwd, out_dir)
            shots.extend(s_paths)
            telemetry.update(s_tel)
            unproven.extend(s_unp)

    telemetry["duration_secs"] = round(time.monotonic() - t0, 2)
    telemetry["gates_passed"] = sum(1 for r in results if r["ok"])
    telemetry["gates_failed"] = sum(1 for r in results if not r["ok"])
    bundle = {
        "ok": all(r["ok"] for r in results) and not defects,
        "tier": tier,
        "runner": runner_label,
        "gates": results,
        "screenshots": shots,
        "defects": defects,
        "unproven": unproven,
        "telemetry": telemetry,
        "ts": int(time.time()),
    }
    (out_dir / "bundle.json").write_text(json.dumps(bundle, indent=2))
    return bundle


# ---- Remote SSH sync, doctor, GC, and artifact pull ----

def _collect_sync_files(root: Path) -> list[Path]:
    p = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                       capture_output=True, text=True, timeout=30)
    if p.returncode == 0 and p.stdout:
        return [Path(r) for r in p.stdout.split("\0") if r and (root / r).is_file() and not (root / r).is_symlink()]
    out: list[Path] = []
    for dp, dirs, names in os.walk(root):
        rel = Path(dp).relative_to(root)
        dirs[:] = [d for d in dirs if d not in SYNC_EXCLUDES and not d.endswith(".xcresult")]
        for n in names:
            if n == ".DS_Store":
                continue
            fp = Path(dp) / n
            if fp.is_file() and not fp.is_symlink():
                out.append(rel / n if str(rel) != "." else Path(n))
    return sorted(out)


def _tar_bytes(root: Path, files: list[Path]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in files:
            fp = root / rel
            if fp.is_file():
                tf.add(fp, arcname=str(rel))
    return buf.getvalue()


@contextlib.contextmanager
def _sync_lock(ws_path: Path):
    lf = _ssh_dir() / f"sync-{workspace_slug(ws_path)}.lock"
    with lf.open("a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def sync_to_remote(host: str, ws_path: str | Path, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    """Sync worktree snapshot to `<remote_root>/mirrors/<slug>` on `host` via rsync or tar-over-SSH."""
    h = validate_host(host)
    root = Path(os.path.realpath(str(ws_path)))
    if not root.is_dir():
        raise RuntimeError(f"worktree directory does not exist: {root}")
    mirror = f"{remote_root}/mirrors/{workspace_slug(root)}"
    mirror_sh = _remote_shell_path(mirror)
    t0 = time.monotonic()
    with _sync_lock(root), diag.span("tryout", op="sync"):
        mk = _ssh_run(h, f"mkdir -p {mirror_sh} && cd {mirror_sh} && pwd", timeout=30)
        lines = mk.stdout.decode(errors="replace").strip().splitlines()
        if mk.returncode != 0 or not lines:
            return {"ok": False, "error": (mk.stderr or mk.stdout).decode(errors="replace").strip()[:300] or "remote mkdir failed"}
        resolved = lines[-1]
        if shutil.which("rsync"):
            sock = _control_path(h)
            ssh_cmd = f"ssh -o BatchMode=yes -o ConnectTimeout=10 -o ControlMaster=auto -o ControlPersist=120 -o ControlPath={shlex.quote(str(sock))}"
            argv = ["rsync", "-az", "--delete", "--protect-args", "-e", ssh_cmd]
            for ex in SYNC_EXCLUDES:
                argv.extend(["--exclude", ex])
            argv.extend([f"{root}/", f"{h}:{resolved}/"])
            p = subprocess.run(argv, capture_output=True, text=True, timeout=300)
            if p.returncode == 0:
                return {"ok": True, "method": "rsync", "remote_path": resolved, "secs": round(time.monotonic() - t0, 2)}
        files = _collect_sync_files(root)
        payload = _tar_bytes(root, files)
        stage_sh = _remote_shell_path(f"{mirror}.stage.{os.getpid()}")
        old_sh = _remote_shell_path(f"{mirror}.old.{os.getpid()}")
        cmd = (f"rm -rf {stage_sh} {old_sh} && mkdir -p {stage_sh} && tar -xzf - -C {stage_sh} "
               f"&& (mv {mirror_sh} {old_sh} 2>/dev/null || true) && mv {stage_sh} {mirror_sh} && rm -rf {old_sh}")
        up = _ssh_run(h, cmd, timeout=300, input_bytes=payload)
        if up.returncode != 0:
            return {"ok": False, "error": (up.stderr or up.stdout).decode(errors="replace").strip()[:300]}
        return {"ok": True, "method": "tar", "files": len(files), "remote_path": resolved, "secs": round(time.monotonic() - t0, 2)}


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


def remote_doctor(host: str, min_free_gb: float = DEFAULT_MIN_FREE_GB, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    """Check a remote Mac/Linux try-out server over SSH without requiring greenlight to be pre-installed there."""
    h = validate_host(host)
    if h == "local":
        return local_doctor(min_free_gb=min_free_gb)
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
        "locks=root/'locks'; busy=any(locks.glob('slot-*.lock')) if locks.is_dir() else False;"
        f"disk_ok=free_gb>={float(min_free_gb)};"
        "ok=disk_ok and tools['python3'] and tools['git'] and ((not is_mac) or (tools['swiftc'] and bool(ws)));"
        f"print(json.dumps({{'ok':ok,'os':platform.system(),'arch':platform.machine(),'ram_gb':ram,'cpus':os.cpu_count() or 1,'free_gb':free_gb,'min_free_gb':{float(min_free_gb)},'disk_ok':disk_ok,'window_server':ws,'tools':tools,'busy':busy}}))"
    )
    with diag.span("tryout", op="doctor"):
        return _remote_inline_py(h, body, timeout=30)


def remote_status(host: str, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    h = validate_host(host)
    if h == "local":
        return local_status(Path(remote_root).expanduser())
    body = (
        "import json,os,shutil; from pathlib import Path;"
        f"root=Path({remote_root!r}).expanduser();"
        "locks=root/'locks'; active=[];"
        "\nfor d in sorted(locks.glob('slot-*.lock')) if locks.is_dir() else []:\n"
        " m={}\n"
        " try: m=json.loads((d/'meta.json').read_text())\n"
        " except Exception: pass\n"
        " active.append({'slot':d.name,**m})\n"
        "mirrors=sorted(p.name for p in (root/'mirrors').iterdir() if p.is_dir()) if (root/'mirrors').is_dir() else []\n"
        "u=shutil.disk_usage(str(root if root.exists() else Path.home()))\n"
        "print(json.dumps({'ok':True,'root':str(root),'busy':bool(active),'active_slots':active,'mirrors':mirrors,'free_gb':round(u.free/(1<<30),2)}))"
    )
    return _remote_inline_py(h, body, timeout=30)


def remote_gc(host: str, max_age_hours: float = DEFAULT_GC_HOURS, remote_root: str = DEFAULT_REMOTE_ROOT) -> dict[str, Any]:
    h = validate_host(host)
    if h == "local":
        return local_gc(Path(remote_root).expanduser(), max_age_hours=max_age_hours)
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


# ---- High-level plan & run orchestration ----

def make_plan(cwd: str | Path = ".", base: str = "origin/main", host: str = "") -> dict[str, Any]:
    root = Path(os.path.realpath(str(cwd)))
    cfg = load_config(root)
    files = verify_grade.diff_files_git(root, base=base)
    info = verify_grade.classify_diff(files)
    # A configured host takes the Mac-only gates even on a Mac: agents on a laptop must not launch the app there.
    chosen = _resolve_host(host, cfg, bool(info["needs_mac"]))
    sc = lifestage.scenarios_for({"path": str(root)})
    return {
        **info,
        "cwd": str(root),
        "sha": _git_head(root),
        "base": base,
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


def _merge_bundles(local_b: dict[str, Any], remote_b: dict[str, Any], tier: str, host: str) -> dict[str, Any]:
    gates = [*(local_b.get("gates") or ()), *(remote_b.get("gates") or ())]
    defects = [*(local_b.get("defects") or ()), *(remote_b.get("defects") or ())]
    unproven = [*(local_b.get("unproven") or ()), *(remote_b.get("unproven") or ())]
    shots = [*(local_b.get("screenshots") or ()), *(remote_b.get("screenshots") or ())]
    tel = {**(local_b.get("telemetry") or {}), **(remote_b.get("telemetry") or {})}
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


def _record_tryout_result(record_target: str, sha: str, tier: str, chosen_host: str, bundle: dict[str, Any], grade_rep: dict[str, Any] | None) -> dict[str, Any]:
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
    )


def run_tryout(
    cwd: str | Path = ".",
    host: str = "",
    base: str = "origin/main",
    tier_override: str = "auto",
    gates_override: list[str] | None = None,
    want_fuzz: bool = False,
    want_screenshots: bool = False,
    compare_base: bool = False,
    do_grade: bool = False,
    record_target: str = "",
    goal: str = "",
    out_dir: str = "",
) -> dict[str, Any]:
    """Orchestrate a full local or remote (`mini`) try-out run, pull artifacts, optionally grade and record."""
    root = Path(os.path.realpath(str(cwd)))
    cfg = load_config(root)
    plan = make_plan(root, base=base, host=host)
    tier = plan["tier"] if tier_override == "auto" else tier_override
    gates = gates_override if gates_override is not None else list(plan["required_gates"])
    gates_need_mac = any(g in MAC_ONLY_GATES for g in gates) or want_screenshots or want_fuzz
    if host:
        chosen_host = "local" if validate_host(host) == "local" else validate_host(plan["host"])
    elif gates_override is not None:
        chosen_host = _resolve_host("", cfg, gates_need_mac)
    elif gates_need_mac and plan["host"] == "local":
        chosen_host = _resolve_host("", cfg, True)
    else:
        chosen_host = validate_host(plan["host"])
    sha = plan["sha"] or "working"
    local_out = Path(out_dir).expanduser().resolve() if out_dir else (gl_home() / "verify" / "tryout" / f"{workspace_slug(root)}-{sha[:10]}")
    local_out.mkdir(parents=True, exist_ok=True)
    remote_root = str(cfg.get("remote_root") or DEFAULT_REMOTE_ROOT)

    with diag.span("tryout", op="run", tier=tier, runner="local" if chosen_host == "local" else "remote"):
        if chosen_host == "local":
            bundle = exec_local(
                cwd=root, out_dir=local_out, gates=gates, tier=tier,
                slot_dir=tryout_root() / "locks",
                max_slots=int(cfg.get("max_slots") or DEFAULT_MAX_SLOTS),
                min_free_gb=float(cfg.get("min_free_gb") or DEFAULT_MIN_FREE_GB),
                want_fuzz=want_fuzz, want_screenshots=want_screenshots,
                gc_hours=float(cfg.get("gc_hours") or DEFAULT_GC_HOURS), runner_label="local",
            )
            if plan["needs_mac"] and sys.platform != "darwin" and not cfg.get("host"):
                bundle.setdefault("unproven", []).append("macOS verification host not configured (set tryout.host or --host mini)")
        elif gates_override is None and any(g not in MAC_ONLY_GATES for g in gates) and any(g in MAC_ONLY_GATES for g in gates):
            loc_gates = [g for g in gates if g not in MAC_ONLY_GATES]
            rem_gates = [g for g in gates if g in MAC_ONLY_GATES]
            loc_b = exec_local(
                cwd=root, out_dir=local_out / "local", gates=loc_gates, tier=tier,
                slot_dir=tryout_root() / "locks", max_slots=int(cfg.get("max_slots") or DEFAULT_MAX_SLOTS),
                min_free_gb=float(cfg.get("min_free_gb") or DEFAULT_MIN_FREE_GB),
                gc_hours=float(cfg.get("gc_hours") or DEFAULT_GC_HOURS), runner_label="local",
            )
            rem_b = _run_remote_tryout(chosen_host, root, local_out, rem_gates, tier, remote_root, cfg, want_fuzz, want_screenshots)
            bundle = _merge_bundles(loc_b, rem_b, tier, chosen_host)
        else:
            bundle = _run_remote_tryout(chosen_host, root, local_out, gates, tier, remote_root, cfg, want_fuzz, want_screenshots)

    bundle["goal"] = goal
    bundle["sha"] = sha
    bundle["diff_files"] = plan["files"]
    if plan["scenarios"] and not bundle.get("scenarios"):
        bundle["scenarios"] = [{"name": s, "ok": None, "note": "pinned scenario"} for s in plan["scenarios"]]
    if compare_base:
        comps = _compute_base_comparisons(local_out, gl_home() / "verify" / "tryout" / "base-shots")
        if comps:
            bundle["comparisons"] = comps
    (local_out / "bundle.json").write_text(json.dumps(bundle, indent=2))

    grade_rep = None
    if do_grade or record_target:
        grade_rep = verify_grade.grade_bundle(bundle)
        (local_out / "grade.json").write_text(json.dumps(grade_rep, indent=2))
        bundle["grade_report"] = grade_rep
    if record_target:
        bundle["recorded"] = _record_tryout_result(record_target, sha, tier, chosen_host, bundle, grade_rep)
    bundle["bundle_path"] = str(local_out / "bundle.json")
    return bundle


def _run_remote_tryout(
    host: str, root: Path, local_out: Path, gates: list[str], tier: str,
    remote_root: str, cfg: dict[str, Any], want_fuzz: bool, want_screenshots: bool,
) -> dict[str, Any]:
    synced = sync_to_remote(host, root, remote_root=remote_root)
    if not synced.get("ok"):
        return {"ok": False, "tier": tier, "runner": host, "gates": [], "screenshots": [],
                "defects": [], "unproven": [f"remote host {host} unreachable or sync failed: {synced.get('error', '')}"],
                "telemetry": {"sync_ok": False}}
    r_path = synced["remote_path"]
    run_id = f"{workspace_slug(root)}-{int(time.time())}"
    r_out = f"{remote_root}/runs/{run_id}"
    r_locks = f"{remote_root}/locks"
    r_out_sh, r_locks_sh = _remote_shell_path(r_out), _remote_shell_path(r_locks)
    flags = [
        "_exec-local", "--cwd", shlex.quote(r_path), "--out", r_out_sh, "--slot-dir", r_locks_sh,
        "--tier", shlex.quote(tier), "--gates", shlex.quote(",".join(gates)),
        "--max-slots", str(int(cfg.get("max_slots") or DEFAULT_MAX_SLOTS)),
        "--min-free-gb", str(float(cfg.get("min_free_gb") or DEFAULT_MIN_FREE_GB)),
        "--gc-hours", str(float(cfg.get("gc_hours") or DEFAULT_GC_HOURS)),
        "--runner-label", shlex.quote(host),
    ]
    if want_fuzz:
        flags.append("--fuzz")
    if want_screenshots:
        flags.append("--screenshots")
    py_cmd = f"python3 {shlex.quote(r_path)}/scripts/tryout.py {' '.join(flags)}"
    cmd = f"{REMOTE_PATH_EXPORT}(command -v caffeinate >/dev/null 2>&1 && caffeinate -dimsu -- {py_cmd} || {py_cmd})"
    p = _ssh_run(host, cmd, timeout=1200)
    raw = p.stdout.decode(errors="replace").strip()
    err = p.stderr.decode(errors="replace").strip()
    res: dict[str, Any]
    try:
        parsed = json.loads(raw) if raw else {"ok": False, "error": err[:300] or f"remote tryout exited {p.returncode}"}
        res = parsed if isinstance(parsed, dict) else {"ok": False, "error": "unexpected remote tryout response"}
    except ValueError:
        res = {"ok": False, "error": (err or raw)[:300] or "remote tryout returned non-JSON"}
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


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tryout.py", description="Remote & local try-out verification runner")
    sub = ap.add_subparsers(dest="cmd", required=True)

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
    p_pl.add_argument("--base", default="origin/main")
    p_pl.add_argument("--host", default="")
    p_pl.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run")
    p_run.add_argument("--cwd", default=".")
    p_run.add_argument("--host", default="")
    p_run.add_argument("--base", default="origin/main")
    p_run.add_argument("--tier", default="auto", choices=("auto", "python", "web", "swift", "macos", "full", "docs"))
    p_run.add_argument("--gates", default="", help="Comma-separated gate names (overrides diff-inferred gates)")
    p_run.add_argument("--fuzz", action="store_true", help="Include short bughunt fuzz soak on macOS")
    p_run.add_argument("--screenshots", action="store_true", help="Capture light/dark --uitest screenshots on macOS")
    p_run.add_argument("--compare-base", action="store_true", help="Compute PNG diffs against cached base screenshots")
    p_run.add_argument("--grade", action="store_true", help="Run rubric grading on the evidence bundle")
    p_run.add_argument("--record", default="", help="Record graded verdict to greenlight.py verify (<project>#<iid>)")
    p_run.add_argument("--goal", default="")
    p_run.add_argument("--out", default="")
    p_run.add_argument("--json", action="store_true")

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
    return ap


def main(argv: list[str] | None = None) -> int:
    a = _build_parser().parse_args(argv)
    cfg = load_config(getattr(a, "cwd", "."))
    try:
        if a.cmd == "doctor":
            res = remote_doctor(a.host or cfg.get("host") or "local", min_free_gb=a.min_free_gb, remote_root=cfg["remote_root"])
        elif a.cmd == "status":
            res = remote_status(a.host or cfg.get("host") or "local", remote_root=cfg["remote_root"])
        elif a.cmd == "gc":
            res = remote_gc(a.host or cfg.get("host") or "local", max_age_hours=a.max_age_hours, remote_root=cfg["remote_root"])
        elif a.cmd == "plan":
            res = make_plan(a.cwd, base=a.base, host=a.host)
        elif a.cmd == "_exec-local":
            gates = [g.strip() for g in a.gates.split(",") if g.strip()]
            res = exec_local(
                Path(a.cwd), Path(a.out), gates, a.tier, Path(a.slot_dir),
                max_slots=a.max_slots, min_free_gb=a.min_free_gb,
                want_fuzz=a.fuzz, want_screenshots=a.screenshots,
                gc_hours=a.gc_hours, runner_label=a.runner_label,
            )
        else:
            gates_ov = [g.strip() for g in a.gates.split(",") if g.strip()] if a.gates else None
            res = run_tryout(
                cwd=a.cwd, host=a.host, base=a.base, tier_override=a.tier, gates_override=gates_ov,
                want_fuzz=a.fuzz, want_screenshots=a.screenshots, compare_base=a.compare_base,
                do_grade=a.grade, record_target=a.record, goal=a.goal, out_dir=a.out,
            )
    except (ValueError, RuntimeError, TimeoutError, OSError) as e:
        res = {"ok": False, "error": str(e)}
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok", True) is not False else 1


if __name__ == "__main__":
    diag.install("tryout")
    sys.exit(main())
