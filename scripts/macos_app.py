#!/usr/bin/env python3
"""Native Swift macOS desktop workbench for Greenlight: isolated worktree runs, SwiftPM/Xcode builds, entitlements, and VMs.

    macos_app.py doctor [--cwd P] [--json]                     check Xcode/swiftc, DevToolsSecurity, signing certs, VMs, disk
    macos_app.py inspect [PATH] [--json]                       discover Xcode/SwiftPM macOS targets, bundle ID, isolation state
    macos_app.py build [--cwd P] [--scheme S] [--mac H]        isolated DerivedData / SwiftPM scratch build, compact diagnostics
    macos_app.py test [--cwd P] [--scheme S] [--mac H]         run macOS XCTest / Swift Testing with .xcresult or swift test output
    macos_app.py run [--cwd P] [--scheme S] [--mac H]          launch isolated worktree app in background (`open -n -g`), check crashes
    macos_app.py stop [PATH] [--json]                          terminate only this worktree copy's running PIDs
    macos_app.py snap [--cwd P] [--variants light,dark]        capture non-focus-stealing window screenshots + HTML evidence pack
    macos_app.py audit-entitlements [PATH] [--base REF]        flag sandbox/hardened-runtime weakenings in .entitlements files
    macos_app.py verify-release <APP_PATH> [--json]            check codesign --deep --strict, spctl Gatekeeper, lipo archs, stapler
    macos_app.py vm-test [--cwd P] [--check | --cmd CMD]       Tier-2 ephemeral Tart/Lume macOS VM runner for HID/TCC tests
    macos_app.py cleanup [PATH] [--prune] [--json]             stop copy, lsregister -u, wipe isolated prefs/DerivedData/data

Stdlib only. Works natively on macOS and transparently offloads to a Mac via `ios_bridge.py` when run on Linux.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import ios  # noqa: E402

LSREGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
_SIGN_ID_RE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"([^"]+)"')
_RISKY_ENTITLEMENTS = {
    "com.apple.security.cs.disable-library-validation": "Disables library validation (weakens Hardened Runtime)",
    "com.apple.security.cs.allow-unsigned-executable-memory": "Allows unsigned executable memory (weakens Hardened Runtime)",
    "com.apple.security.cs.allow-dyld-environment-variables": "Allows DYLD environment injection",
    "com.apple.security.cs.debugger": "Grants debugger entitlement in app bundle",
}


def macos_root() -> Path:
    return ios.gl_home() / "macos"


def state_file() -> Path:
    return macos_root() / "workspaces.json"


def data_dir(ws_path: str | Path) -> Path:
    return macos_root() / "data" / ios.workspace_slug(ws_path)


def derived_dir(ws_path: str | Path) -> Path:
    return macos_root() / "derived" / ios.workspace_slug(ws_path)


def scratch_dir(ws_path: str | Path) -> Path:
    return macos_root() / "spm-build" / ios.workspace_slug(ws_path)


def verify_macos_dir(ws_path: str | Path) -> Path:
    return ios.gl_home() / "verify" / "macos" / ios.workspace_slug(ws_path)


_ISOLATED_BID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.gl\.[A-Za-z0-9-]{1,64}\Z")


def isolated_bundle_id(base_bundle_id: str, ws_path: str | Path) -> str:
    """Derive a deterministic, LaunchServices-safe per-worktree bundle identifier."""
    raw = (base_bundle_id or "dev.greenlight.app").strip()
    parts = [re.sub(r"[^A-Za-z0-9-]+", "-", seg).strip("-") for seg in raw.split(".")]
    base = ".".join(p for p in parts if p) or "dev.greenlight.app"
    slug = re.sub(r"[^A-Za-z0-9-]+", "-", ios.workspace_slug(ws_path)).strip("-") or "ws"
    suffix = f".gl.{slug}"
    base = base[: 128 - len(suffix)].rstrip("._-") or "app"
    return f"{base}{suffix}"


@contextlib.contextmanager
def _state_lock():
    f = macos_root() / "workspaces.lock"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load_workspaces() -> dict[str, dict[str, Any]]:
    raw = ios._load_json(state_file(), {})
    return raw if isinstance(raw, dict) else {}


def save_workspace_record(ws_path: str | Path, updates: dict[str, Any]) -> dict[str, Any]:
    key = ios.canonical_ws_path(ws_path)
    with _state_lock():
        data = load_workspaces()
        rec = dict(data.get(key) or {})
        rec.update(updates)
        rec.setdefault("path", key)
        rec.setdefault("slug", ios.workspace_slug(key))
        rec["updated_at"] = int(time.time())
        data[key] = rec
        ios._save_json_atomic(state_file(), data)
        return rec


def drop_workspace_record(ws_path: str | Path) -> dict[str, Any] | None:
    key = ios.canonical_ws_path(ws_path)
    with _state_lock():
        data = load_workspaces()
        rec = data.pop(key, None)
        if rec is not None:
            ios._save_json_atomic(state_file(), data)
        return rec


def load_macos_config(ws_path: str | Path) -> dict[str, Any]:
    """Merge global config.json (`ios`/`macos`), main checkout `.greenlight.json`, and worktree `.greenlight.json`."""
    root = Path(ws_path).resolve()
    merged: dict[str, Any] = {}
    global_cfg = ios._load_json(ios.gl_home() / "config.json", {})
    if isinstance(global_cfg, dict):
        for key in ("ios", "macos"):
            if isinstance(global_cfg.get(key), dict):
                merged.update(global_cfg[key])
    main = ios._git_main_checkout(root)
    if main and main.resolve() != root:
        mcfg = ios._read_greenlight_json(main)
        for key in ("ios", "macos"):
            if isinstance(mcfg.get(key), dict):
                merged.update(mcfg[key])
    lcfg = ios._read_greenlight_json(root)
    for key in ("ios", "macos"):
        if isinstance(lcfg.get(key), dict):
            merged.update(lcfg[key])
    if env_host := (os.environ.get("GREENLIGHT_MACOS_HOST") or os.environ.get("GREENLIGHT_IOS_HOST") or "").strip():
        merged["mac_host"] = env_host
    return merged


def is_macos_project(ws_path: str | Path) -> bool:
    root = Path(ws_path)
    if not root.is_dir():
        return False
    cfg = ios._read_greenlight_json(root)
    if isinstance(cfg.get("macos"), dict):
        return True
    yml = root / "project.yml"
    if yml.is_file() and re.search(r"\bplatform:\s*macOS\b|\bmacOS\s*:", yml.read_text(errors="ignore")[:8192]):
        return True
    pkg = root / "Package.swift"
    if pkg.is_file() and re.search(r"\.macOS\s*\(", pkg.read_text(errors="ignore")[:8192]):
        return True
    return bool((root / "app" / "build.sh").is_file() and (root / "app" / "Sources").is_dir())


def workspace_env(ws_path: str | Path) -> dict[str, str]:
    """Isolation env vars injected into a macOS desktop workspace's agent pane."""
    key = ios.canonical_ws_path(ws_path)
    rec = load_workspaces().get(key)
    if isinstance(rec, dict) and rec.get("bundle_id"):
        return {
            "GREENLIGHT_APP_HOME": str(rec.get("app_home") or data_dir(key)),
            "GREENLIGHT_MACOS_BUNDLE_ID": str(rec["bundle_id"]),
            "GREENLIGHT_DERIVED_DATA": str(rec.get("derived_data") or derived_dir(key)),
        }
    if not is_macos_project(key):
        return {}
    info = inspect_project(key)
    return {
        "GREENLIGHT_APP_HOME": str(data_dir(key)),
        "GREENLIGHT_MACOS_BUNDLE_ID": isolated_bundle_id(info.get("bundle_id") or "", key),
        "GREENLIGHT_DERIVED_DATA": str(derived_dir(key)),
    }


def inspect_project(ws_path: str | Path = ".") -> dict[str, Any]:
    """Inspect a native Swift macOS (or multiplatform) desktop repository."""
    root = Path(ios.canonical_ws_path(ws_path))
    base = ios.inspect_project(root)
    cfg = load_macos_config(root)
    has_xcode = bool(base["workspace"] or base["project"] or base["generator"])
    has_spm = bool(base["package_swift"])
    build_system = "xcodebuild" if has_xcode else "swiftpm" if has_spm else "custom"
    base_bid = str(cfg.get("bundle_id") or base.get("bundle_id") or f"dev.greenlight.{root.name.lower()}")
    rec = load_workspaces().get(str(root)) or {}
    dd = rec.get("derived_data") or str(derived_dir(root))
    return {
        "path": str(root),
        "slug": ios.workspace_slug(root),
        "is_macos": is_macos_project(root),
        "build_system": build_system,
        "workspace": base["workspace"],
        "project": base["project"],
        "package_swift": base["package_swift"],
        "generator": base["generator"],
        "schemes": base["schemes"],
        "scheme": str(cfg.get("scheme") or base["scheme"]),
        "bundle_id": base_bid,
        "isolated_bundle_id": rec.get("bundle_id") or isolated_bundle_id(base_bid, root),
        "app_home": rec.get("app_home") or str(data_dir(root)),
        "derived_data": dd,
        "spm_cache": str(Path(dd) / "SourcePackages"),
        "mac_host": str(cfg.get("mac_host") or ""),
        "app_path": rec.get("app_path") or "",
        "config": cfg,
    }


# ---- Doctor


def doctor(ws_path: str | Path = ".") -> dict[str, Any]:
    """Check macOS desktop development readiness: swiftc/Xcode, DevToolsSecurity, signing certs, VM tools, disk."""
    checks: list[dict[str, Any]] = []
    cfg = load_macos_config(ws_path)
    if sys.platform == "darwin":
        sel = ios._run(["xcode-select", "-p"], timeout=10)
        dev_dir = sel.stdout.strip()
        checks.append({
            "name": "xcode_select",
            "ok": sel.returncode == 0,
            "state": "xcode" if ".app/Contents/Developer" in dev_dir else "clt" if sel.returncode == 0 else "missing",
            **({} if sel.returncode == 0 else {"fix": "xcode-select --install"}),
        })
        sw = ios._run(["swiftc", "--version"], timeout=10)
        checks.append({
            "name": "swiftc",
            "ok": sw.returncode == 0,
            "version": sw.stdout.splitlines()[0].strip() if sw.returncode == 0 and sw.stdout.strip() else "",
        })
        dts = ios._run(["DevToolsSecurity", "-status"], timeout=10)
        enabled = "enabled" in (dts.stdout + dts.stderr).lower()
        checks.append({
            "name": "devtools_security",
            "ok": True if enabled else None,
            "state": "enabled" if enabled else "disabled",
            **({} if enabled else {"fix": "sudo DevToolsSecurity -enable"}),
        })
        sec = ios._run(["security", "find-identity", "-v", "-p", "codesigning"], timeout=10)
        ids = [m.group(2) for line in sec.stdout.splitlines() if (m := _SIGN_ID_RE.match(line))]
        dev_certs = [i for i in ids if "Apple Development" in i or "Mac Developer" in i]
        dist_certs = [i for i in ids if "Developer ID Application" in i]
        checks.append({
            "name": "signing_certs",
            "ok": True if dev_certs else None,
            "dev_count": len(dev_certs),
            "dist_count": len(dist_certs),
            "state": "stable" if dev_certs else "adhoc_only",
            **({} if dev_certs else {"fix": "Create an Apple Development cert in Xcode -> Settings -> Accounts to avoid Keychain/TCC prompt loops"}),
        })
        vm_tool = next((t for t in ("tart", "lume") if shutil.which(t)), "")
        checks.append({
            "name": "vm_runner",
            "ok": True if vm_tool else None,
            "tool": vm_tool or "none",
            **({} if vm_tool else {"fix": "brew install cirruslabs/cli/tart (optional: for isolated Tier-2 HID/TCC VM tests)"}),
        })
    if sys.platform != "darwin" or resolve_mac_host(ws_path):
        mac_host = resolve_mac_host(ws_path) if sys.platform == "darwin" else str(cfg.get("mac_host") or "").strip()
        if mac_host:
            import ios_bridge

            st = ios_bridge.status(mac_host, ws_path, script="macos_app.py")
            checks.append({"name": "mac_bridge", "ok": bool(st.get("ok")), "state": "reachable" if st.get("ok") else "unreachable"})
        else:
            checks.append({
                "name": "mac_bridge",
                "ok": None,
                "state": "unconfigured",
                "fix": 'Set `"macos": {"mac_host": "<ssh-host>"}` in ~/.greenlight/config.json or GREENLIGHT_MACOS_HOST',
            })
    with contextlib.suppress(OSError):
        free_gb = round(shutil.disk_usage(ios.gl_home() if ios.gl_home().exists() else Path.home()).free / 1e9, 1)
        checks.append({"name": "disk_space", "ok": free_gb >= ios.MIN_DISK_GB, "free_gb": free_gb, "min_gb": ios.MIN_DISK_GB})
    return {"ok": all(c.get("ok") is not False for c in checks), "platform": "macos" if sys.platform == "darwin" else sys.platform, "checks": checks}


# ---- Remote Mac delegation helper


LOCAL_HOSTS = frozenset({"local", "localhost", "127.0.0.1", "::1"})
_LOOPBACK_RE = re.compile(r"127(?:\.\d{1,3}){3}")


def _names_this_machine(name: str) -> bool:
    bare = name.strip().lower().split("@")[-1]
    if not bare or bare in LOCAL_HOSTS or _LOOPBACK_RE.fullmatch(bare):
        return True
    me = socket.gethostname().lower()
    if me and bare.split(".")[0] in (me, me.split(".")[0]):
        return True
    with contextlib.suppress(OSError, UnicodeError):
        return bare in {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None)}
    return False


@functools.lru_cache(maxsize=32)
def _ssh_hostname(alias: str) -> str:
    """The HostName ssh would connect to for `alias` (`ssh -G` only reads config, it never connects)."""
    if alias.startswith("-"):
        return ""
    p = ios._run(["ssh", "-G", alias], timeout=5)
    for line in (p.stdout or "").splitlines() if p.returncode == 0 else []:
        k, _, v = line.partition(" ")
        if k.lower() == "hostname":
            return v.strip()
    return ""


def is_this_machine(host: str) -> bool:
    """True when `host` names this machine: `local`, localhost, our own hostname or address, or an SSH alias
    whose HostName is one of those (the test Mac's `mini` alias seen from the mini itself)."""
    if _names_this_machine(host or ""):
        return True
    resolved = _ssh_hostname((host or "").strip().split("@")[-1])
    return bool(resolved) and _names_this_machine(resolved)


def _desktop_host_setting(ws_path: str | Path) -> str:
    """mac_host from `macos` sections and GREENLIGHT_MACOS_HOST only: an iOS-only Mac host doesn't take desktop work."""
    if env := (os.environ.get("GREENLIGHT_MACOS_HOST") or "").strip():
        return env
    root = Path(ws_path).resolve()
    layers = [ios._load_json(ios.gl_home() / "config.json", {})]
    main = ios._git_main_checkout(root)
    if main and main.resolve() != root:
        layers.append(ios._read_greenlight_json(main))
    layers.append(ios._read_greenlight_json(root))
    host = ""
    for layer in layers:
        sec = layer.get("macos") if isinstance(layer, dict) else None
        if isinstance(sec, dict) and sec.get("mac_host"):
            host = str(sec["mac_host"]).strip()
    return host


def resolve_mac_host(ws_path: str | Path, mac_host: str = "") -> str:
    """The SSH host macOS work goes to, or "" to run here.

    `--mac` wins, then GREENLIGHT_MACOS_HOST, then config `macos.mac_host`. A configured host is used even on a
    Mac, so agents on a laptop launch the app on the test Mac (e.g. `mini`), not on the owner's desktop. On a Mac
    only the `macos` setting counts (an `ios.mac_host` build box keeps desktop work here); elsewhere either does.
    """
    if not (host := mac_host.strip()):
        host = _desktop_host_setting(ws_path) if sys.platform == "darwin" else str(load_macos_config(ws_path).get("mac_host") or "")
    host = host.strip()
    return "" if is_this_machine(host) else host


def _maybe_delegate_mac(cmd: str, ws_path: str | Path, mac_host: str, extra_args: list[str], sync: bool = True) -> dict[str, Any] | None:
    host = resolve_mac_host(ws_path, mac_host)
    if not host:
        if sys.platform != "darwin":
            raise RuntimeError(
                "macOS desktop build/run commands require macOS or a configured Mac bridge "
                '(`--mac <ssh-host>`, `GREENLIGHT_MACOS_HOST`, or `"macos": {"mac_host": "..."}`).'
            )
        return None
    import ios_bridge

    return ios_bridge.run_remote(host, ws_path, [cmd, *extra_args], sync=sync, script="macos_app.py")


# ---- Build & Test (Xcode + SwiftPM)


def build_app(
    ws_path: str | Path = ".",
    scheme: str = "",
    configuration: str = "Debug",
    isolate_bundle: bool = True,
    mac_host: str = "",
) -> dict[str, Any]:
    """Build a native Swift macOS app or SwiftPM package with worktree-isolated outputs and compact diagnostics."""
    extra = [
        *(["--scheme", scheme] if scheme else []),
        *(["--configuration", configuration] if configuration != "Debug" else []),
        *(["--no-isolate-bundle"] if not isolate_bundle else []),
    ]
    if remote := _maybe_delegate_mac("build", ws_path, mac_host, extra):
        return remote
    root = Path(ws_path).resolve()
    with diag.span("macos", op="build"):
        info = inspect_project(root)
        if not info["workspace"] and not info["project"] and info["generator"]:
            ios.bootstrap_worktree(root)
            info = inspect_project(root)
        t0 = time.monotonic()
        if info["build_system"] == "swiftpm":
            cfg_flag = "release" if configuration.lower() == "release" else "debug"
            save_workspace_record(root, {"derived_data": str(info["derived_data"]), "app_home": str(info["app_home"]), "scheme": info["scheme"]})
            argv = ["swift", "build", "-c", cfg_flag, "--scratch-path", str(scratch_dir(root))]
            p = ios._run(argv, cwd=root, timeout=900)
            secs = round(time.monotonic() - t0, 2)
            combined = p.stdout + ("\n" + p.stderr if p.stderr else "")
            parsed = ios.parse_xcodebuild_output(combined)
            parsed["succeeded"] = p.returncode == 0
            log_path = ios._save_log("macos-build", root, combined)
            return {
                "ok": p.returncode == 0,
                "rc": p.returncode,
                "secs": secs,
                "build_system": "swiftpm",
                "scheme": info["scheme"],
                "scratch_path": str(scratch_dir(root)),
                "log": log_path,
                **parsed,
            }
        chosen_scheme = scheme.strip() or info["scheme"]
        if not ios._SCHEME_NAME_RE.fullmatch(chosen_scheme):
            raise ValueError(f"invalid scheme name: {chosen_scheme!r}")
        argv = ["xcodebuild"]
        if info.get("workspace"):
            argv.extend(["-workspace", str(info["workspace"])])
        elif info.get("project"):
            argv.extend(["-project", str(info["project"])])
        iso_bid = info["isolated_bundle_id"] if isolate_bundle else info["bundle_id"]
        argv.extend([
            "-scheme", chosen_scheme,
            "-configuration", configuration,
            "-destination", "platform=macOS",
            "-derivedDataPath", str(info["derived_data"]),
            "-clonedSourcePackagesDirPath", str(info["spm_cache"]),
        ])
        if isolate_bundle and iso_bid:
            argv.append(f"PRODUCT_BUNDLE_IDENTIFIER={iso_bid}")
        argv.append("build")
        save_workspace_record(root, {"bundle_id": iso_bid, "derived_data": str(info["derived_data"]), "app_home": str(info["app_home"]), "scheme": chosen_scheme})
        p = ios._run(argv, cwd=root, timeout=900)
        secs = round(time.monotonic() - t0, 2)
        combined = p.stdout + ("\n" + p.stderr if p.stderr else "")
        parsed = ios.parse_xcodebuild_output(combined)
        log_path = ios._save_log("macos-build", root, combined)
        return {
            "ok": p.returncode == 0,
            "rc": p.returncode,
            "secs": secs,
            "build_system": "xcodebuild",
            "scheme": chosen_scheme,
            "bundle_id": iso_bid,
            "derived_data": info["derived_data"],
            "log": log_path,
            **parsed,
        }


def test_app(
    ws_path: str | Path = ".",
    scheme: str = "",
    only: str = "",
    mac_host: str = "",
) -> dict[str, Any]:
    """Run macOS tests via `swift test` (SwiftPM) or `xcodebuild test -destination platform=macOS`."""
    extra = [*(["--scheme", scheme] if scheme else []), *(["--only", only] if only else [])]
    if remote := _maybe_delegate_mac("test", ws_path, mac_host, extra):
        return remote
    root = Path(ws_path).resolve()
    with diag.span("macos", op="test"):
        info = inspect_project(root)
        if not info["workspace"] and not info["project"] and info["generator"]:
            ios.bootstrap_worktree(root)
            info = inspect_project(root)
        t0 = time.monotonic()
        if info["build_system"] == "swiftpm":
            save_workspace_record(root, {"derived_data": str(info["derived_data"]), "app_home": str(info["app_home"]), "scheme": info["scheme"]})
            argv = ["swift", "test", "--scratch-path", str(scratch_dir(root))]
            if only:
                argv.extend(["--filter", only])
            p = ios._run(argv, cwd=root, timeout=1200)
            secs = round(time.monotonic() - t0, 2)
            combined = p.stdout + ("\n" + p.stderr if p.stderr else "")
            log_path = ios._save_log("macos-test", root, combined)
            return {
                "ok": p.returncode == 0,
                "rc": p.returncode,
                "secs": secs,
                "build_system": "swiftpm",
                "scheme": info["scheme"],
                "log": log_path,
                "build_errors": ios.parse_xcodebuild_output(combined)["errors"],
                "tests": ios.parse_xctest_output(combined),
            }
        chosen_scheme = scheme.strip() or info["scheme"]
        result_bundle = ios.logs_dir() / f"{ios.workspace_slug(root)}-macos-{int(time.time())}.xcresult"
        result_bundle.parent.mkdir(parents=True, exist_ok=True)
        argv = ["xcodebuild"]
        if info.get("workspace"):
            argv.extend(["-workspace", str(info["workspace"])])
        elif info.get("project"):
            argv.extend(["-project", str(info["project"])])
        argv.extend([
            "-scheme", chosen_scheme,
            "-destination", "platform=macOS",
            "-derivedDataPath", str(info["derived_data"]),
            "-clonedSourcePackagesDirPath", str(info["spm_cache"]),
            "-resultBundlePath", str(result_bundle),
        ])
        if only:
            argv.extend([f"-only-testing:{only}"])
        argv.append("test")
        save_workspace_record(root, {"derived_data": str(info["derived_data"]), "app_home": str(info["app_home"]), "scheme": chosen_scheme})
        p = ios._run(argv, cwd=root, timeout=1200)
        secs = round(time.monotonic() - t0, 2)
        combined = p.stdout + ("\n" + p.stderr if p.stderr else "")
        xc = ios.parse_xcresult(result_bundle)
        tests = xc or ios.parse_xctest_output(combined)
        log_path = ios._save_log("macos-test", root, combined)
        return {
            "ok": p.returncode == 0,
            "rc": p.returncode,
            "secs": secs,
            "build_system": "xcodebuild",
            "scheme": chosen_scheme,
            "result_bundle": str(result_bundle) if result_bundle.exists() else "",
            "log": log_path,
            "build_errors": ios.parse_xcodebuild_output(combined)["errors"],
            "tests": tests,
        }


# ---- Safe Background Isolated Launch & Process Lifecycle


def _find_built_mac_app(dd: Path, scheme: str) -> Path | None:
    products = dd / "Build" / "Products"
    if not products.is_dir():
        return None
    candidates = [p for p in products.glob("*/*.app") if p.is_dir() and "iphone" not in p.parent.name.lower()]
    if not candidates:
        return None
    exact = [p for p in candidates if p.stem.lower() == scheme.lower()]
    pool = exact or candidates
    pool.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return pool[0]


def _pids_for_app(app_path: str | Path) -> list[int]:
    prefix = str(app_path).rstrip("/") + "/Contents/MacOS/"
    p = ios._run(["/bin/ps", "-axo", "pid=,command="], timeout=10)
    if p.returncode != 0:
        return []
    pids: list[int] = []
    for line in p.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1].startswith(prefix):
            with contextlib.suppress(ValueError):
                pids.append(int(parts[0]))
    return pids


def stop_app(ws_path: str | Path = ".", mac_host: str = "") -> dict[str, Any]:
    """Terminate only this worktree's isolated macOS app copy (SIGTERM, then SIGKILL).

    With a remote host it stops the copy there, and on a Mac also any copy still running here (one launched
    before the host was configured)."""
    if host := resolve_mac_host(ws_path, mac_host):
        if remote := _maybe_delegate_mac("stop", ws_path, host, [], sync=False):
            if sys.platform == "darwin":
                here = stop_app(ws_path, mac_host="local")
                remote = {**remote, "stopped_here": here.get("stopped", [])}
            return remote
    root = ios.canonical_ws_path(ws_path)
    rec = load_workspaces().get(root) or {}
    app_path = rec.get("app_path") or ""
    if not app_path:
        return {"ok": True, "stopped": [], "path": root}
    pids = _pids_for_app(app_path)
    stopped = list(pids)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive = _pids_for_app(app_path)
        if not alive:
            break
        for pid in alive:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        end = time.monotonic() + 3.0
        while _pids_for_app(app_path) and time.monotonic() < end:
            time.sleep(0.1)
    return {"ok": True, "stopped": stopped, "app_path": app_path, "path": root}


def run_app(
    ws_path: str | Path = ".",
    scheme: str = "",
    launch_args: list[str] | None = None,
    mac_host: str = "",
) -> dict[str, Any]:
    """Build and launch the macOS desktop app isolated in the background (`open -n -g`) so focus is never stolen."""
    extra = [
        *(["--scheme", scheme] if scheme else []),
        *[f"--launch-arg={a}" for a in (launch_args or [])],
    ]
    if remote := _maybe_delegate_mac("run", ws_path, mac_host, extra):
        return remote
    root = Path(ios.canonical_ws_path(ws_path))
    built = build_app(root, scheme=scheme, isolate_bundle=True, mac_host="local")
    if not built["ok"]:
        return built
    if built.get("build_system") == "swiftpm":
        return {**built, "ok": False, "error": "swiftpm packages have no .app bundle; run tests or build an Xcode macOS app target"}
    app_path = _find_built_mac_app(Path(built["derived_data"]), built["scheme"])
    if not app_path:
        return {**built, "ok": False, "error": f"built macOS .app not found under {built['derived_data']}/Build/Products"}
    actual_bid = ios._bundle_id_from_app(app_path)
    expected_bid = str(built.get("bundle_id") or "")
    bid = actual_bid or expected_bid
    if not _ISOLATED_BID_RE.fullmatch(bid):
        return {
            **built,
            "ok": False,
            "error": f"built .app bundle ID {bid!r} is not worktree-isolated (expected *.gl.<slug>; check hardcoded CFBundleIdentifier in Info.plist)",
        }
    home_dir = data_dir(root)
    home_dir.mkdir(parents=True, exist_ok=True)
    stop_app(root, mac_host="local")
    env = {
        **os.environ,
        "GREENLIGHT_APP_HOME": str(home_dir),
        "GREENLIGHT_ISOLATED": "1",
        "GREENLIGHT_MACOS_BUNDLE_ID": bid,
    }
    argv = ["/usr/bin/open", "-n", "-g", str(app_path), "--args", "--uitest", *(launch_args or [])]
    launched = ios._run(argv, cwd=root, timeout=30, env=env)
    if launched.returncode != 0:
        return {**built, "ok": False, "error": f"open -n -g failed: {(launched.stderr or launched.stdout).strip()[:300]}"}
    save_workspace_record(
        root,
        {
            "bundle_id": bid,
            "app_path": str(app_path),
            "app_home": str(home_dir),
            "derived_data": str(built["derived_data"]),
            "scheme": built["scheme"],
        },
    )
    crashes = ios.find_crashes(root, bundle_id=bid, since_mins=2)["crashes"]
    return {
        "ok": True,
        "scheme": built["scheme"],
        "app_path": str(app_path),
        "bundle_id": bid,
        "app_home": str(home_dir),
        "background": True,
        "pids": _pids_for_app(app_path),
        "crashes": crashes,
    }


# ---- PID-scoped Accessibility UI Driving (`gl-sim`) & Window Capture


def ui_action(
    subcmd: str,
    ws_path: str | Path = ".",
    args: dict[str, Any] | None = None,
    mac_host: str = "",
) -> dict[str, Any]:
    """Inspect or drive the worktree's isolated macOS app strictly by PID via `gl-sim` (zero global HID)."""
    a = args or {}
    if resolve_mac_host(ws_path, mac_host) or sys.platform != "darwin":
        extra = [subcmd]
        for k, v in a.items():
            if v is not None and v != "":
                extra.extend([f"--{k.replace('_', '-')}", str(v)])
        if remote := _maybe_delegate_mac("ui", ws_path, mac_host, extra):
            return remote
    if subcmd == "ax-check":
        return ios.run_gl_sim(["check"])
    root = ios.canonical_ws_path(ws_path)
    rec = load_workspaces().get(root) or {}
    pids = _pids_for_app(rec.get("app_path") or "") if rec.get("app_path") else []
    if not pids:
        return {"ok": False, "error": "isolated macOS app is not running; run `macos_app.py run` first"}
    target = ["--pid", str(pids[0])]
    if subcmd == "tree":
        return ios.run_gl_sim(["tree", *target, "--max-depth", str(a.get("max_depth") or "10")])
    elem_args = [*(["--id", str(a["id"])] if a.get("id") else []), *(["--label", str(a["label"])] if a.get("label") else [])]
    if not elem_args:
        raise ValueError(f"{subcmd} requires --id or --label")
    if subcmd == "press":
        return ios.run_gl_sim(["press", *target, *elem_args])
    if subcmd == "set-value":
        return ios.run_gl_sim(["set-value", *target, *elem_args, "--text", str(a.get("text") or "")])
    raise ValueError(f"unknown macos ui subcommand: {subcmd}")


def _window_id_for_pid(pid: int) -> int | None:
    """Resolve an onscreen window ID for `pid` via bundled `gl-sim window-id` (CoreGraphics, no pyobjc)."""
    res = ios.run_gl_sim(["window-id", "--pid", str(pid)])
    wid = res.get("window_id")
    return int(wid) if res.get("ok") and isinstance(wid, int) else None


def snap_windows(
    ws_path: str | Path = ".",
    variants: list[str] | None = None,
    name: str = "window",
    out_dir: str | Path | None = None,
    mac_host: str = "",
) -> dict[str, Any]:
    """Capture background window screenshots of the isolated macOS app without stealing focus."""
    chosen = [v.strip().lower() for v in (variants or ["current"]) if v.strip()]
    extra = ["--variants", ",".join(chosen), "--name", name]
    if remote := _maybe_delegate_mac("snap", ws_path, mac_host, extra):
        return remote
    root = Path(ios.canonical_ws_path(ws_path))
    info = inspect_project(root)
    rec = load_workspaces().get(str(root)) or {}
    app_path = rec.get("app_path") or ""
    pids = _pids_for_app(app_path) if app_path else []
    if not pids:
        return {"ok": False, "error": "isolated macOS app is not running; run `macos_app.py run` first"}
    wid = _window_id_for_pid(pids[0])
    if wid is None:
        return {"ok": False, "error": f"no capturable window found for PID {pids[0]}"}
    dest = Path(out_dir).expanduser().resolve() if out_dir else verify_macos_dir(root)
    dest.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-") or "window"
    bid = str(rec.get("bundle_id") or "")
    shots: list[dict[str, str]] = []
    for variant in chosen:
        safe_var = re.sub(r"[^A-Za-z0-9._-]+", "-", variant).strip(".-") or "current"
        if safe_var in ("light", "dark") and _ISOLATED_BID_RE.fullmatch(bid):
            if safe_var == "dark":
                ios._run(["/usr/bin/defaults", "write", bid, "AppleInterfaceStyle", "Dark"], timeout=10)
            else:
                ios._run(["/usr/bin/defaults", "delete", bid, "AppleInterfaceStyle"], timeout=10)
        shot_path = (dest / f"{safe_name}-{safe_var}.png").resolve()
        if not shot_path.is_relative_to(dest.resolve()):
            raise ValueError(f"unsafe screenshot path for variant {variant!r}")
        p = ios._run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(wid), str(shot_path)], timeout=20)
        if p.returncode != 0:
            return {"ok": False, "error": (p.stderr or p.stdout).strip()[:300], "shots": shots}
        shots.append({"label": f"{name} ({safe_var})", "variant": safe_var, "path": str(shot_path)})
    ev = ios.render_evidence_html(
        f"macOS Visual Evidence: {info['scheme']}",
        shots,
        {"ts": int(time.time()), "device": "macOS Desktop", "scheme": info["scheme"]},
        dest / "evidence.html",
    )
    return {"ok": True, "window_id": wid, "shots": shots, "evidence": str(ev)}


# ---- Entitlements Safety Audit & Gatekeeper / Release Verification


def _audit_entitlement_file(root: Path, fp: Path, base_ref: str) -> list[dict[str, Any]]:
    rel = str(fp.relative_to(root))
    findings: list[dict[str, Any]] = []
    try:
        data = plistlib.loads(fp.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError) as e:
        return [{"severity": "blocker", "file": rel, "key": "", "message": f"invalid plist: {e}"}]
    if not isinstance(data, dict):
        return findings
    if data.get("com.apple.security.app-sandbox") is False:
        findings.append({"severity": "major", "file": rel, "key": "com.apple.security.app-sandbox", "message": "App Sandbox is explicitly disabled"})
    findings.extend(
        {"severity": "major", "file": rel, "key": k, "message": msg}
        for k, msg in _RISKY_ENTITLEMENTS.items()
        if data.get(k) is True
    )
    findings.extend(
        {"severity": "minor", "file": rel, "key": k, "message": "Temporary sandbox exception enabled"}
        for k, v in data.items()
        if k.startswith("com.apple.security.temporary-exception.") and v
    )
    if base_ref:
        prev_p = ios._run(["git", "-C", str(root), "show", f"{base_ref}:{rel}"], timeout=15)
        if prev_p.returncode == 0 and prev_p.stdout:
            with contextlib.suppress(plistlib.InvalidFileException, ValueError):
                prev = plistlib.loads(prev_p.stdout.encode())
                if isinstance(prev, dict) and prev.get("com.apple.security.app-sandbox") is True and data.get("com.apple.security.app-sandbox") is not True:
                    findings.append({
                        "severity": "blocker",
                        "file": rel,
                        "key": "com.apple.security.app-sandbox",
                        "message": f"App Sandbox was removed/disabled compared to {base_ref}",
                    })
    return findings


def audit_entitlements(ws_path: str | Path = ".", base_ref: str = "") -> dict[str, Any]:
    """Audit .entitlements plists (and optional diff vs base_ref) for sandbox / Hardened Runtime weakenings."""
    root = Path(ws_path).resolve()
    findings: list[dict[str, Any]] = []
    files: list[str] = []
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ios.SKIP_DIRS and not d.startswith(".")]
        for n in sorted(names):
            if n.endswith(".entitlements"):
                fp = Path(dirpath) / n
                files.append(str(fp.relative_to(root)))
                findings.extend(_audit_entitlement_file(root, fp, base_ref))
    blockers = [f for f in findings if f["severity"] in ("blocker", "major")]
    return {"ok": not blockers, "files": files, "findings": findings}


def verify_release(app_path: str | Path, mac_host: str = "") -> dict[str, Any]:
    """Verify codesign (--deep --strict), Gatekeeper (spctl), binary architectures (lipo), and notarization staple."""
    # The bundle is a path on this machine (nothing is synced): on a Mac only an explicit --mac sends it away.
    target = mac_host.strip() or ("local" if sys.platform == "darwin" else "")
    if remote := _maybe_delegate_mac("verify-release", ".", target, [str(app_path)], sync=False):
        return remote
    bundle = Path(app_path).expanduser().resolve()
    if not bundle.is_dir() or not (bundle / "Contents" / "Info.plist").is_file():
        return {"ok": False, "error": f"not a valid macOS .app bundle: {bundle}"}
    cs = ios._run(["/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", str(bundle)], timeout=60)
    gk = ios._run(["/usr/sbin/spctl", "--assess", "--type", "execute", "--verbose=2", str(bundle)], timeout=60)
    st = ios._run(["/usr/bin/xcrun", "stapler", "validate", str(bundle)], timeout=30)
    archs: list[str] = []
    macos_dir = bundle / "Contents" / "MacOS"
    bins = [p for p in macos_dir.iterdir() if p.is_file()] if macos_dir.is_dir() else []
    if bins:
        lp = ios._run(["/usr/bin/lipo", "-archs", str(bins[0])], timeout=15)
        if lp.returncode == 0:
            archs = lp.stdout.strip().split()
    return {
        "ok": cs.returncode == 0 and gk.returncode == 0,
        "app_path": str(bundle),
        "codesign_ok": cs.returncode == 0,
        "codesign_detail": (cs.stderr or cs.stdout).strip()[:300],
        "gatekeeper_ok": gk.returncode == 0,
        "gatekeeper_detail": (gk.stderr or gk.stdout).strip()[:300],
        "stapled": st.returncode == 0,
        "archs": archs,
        "universal": "arm64" in archs and "x86_64" in archs,
    }


# ---- Tier-2 Disposable macOS VM Test Runner (Tart / Lume)


def vm_test(
    ws_path: str | Path = ".",
    cmd: str = "",
    base_image: str = "greenlight-macos-base",
    check_only: bool = False,
    mac_host: str = "",
) -> dict[str, Any]:
    """Check or run Tier-2 OS-level HID/TCC tests inside a disposable Tart/Lume macOS VM."""
    extra = [
        *(["--check"] if check_only else []),
        *(["--cmd", cmd] if cmd else []),
        *(["--base-image", base_image] if base_image != "greenlight-macos-base" else []),
    ]
    if remote := _maybe_delegate_mac("vm-test", ws_path, mac_host, extra):
        return remote
    root = Path(ws_path).resolve()
    runner = next((t for t in ("tart", "lume") if shutil.which(t)), "")
    vm_script = Path(__file__).resolve().parent / "vm_test.sh"
    if check_only or not cmd:
        images: list[str] = []
        if runner == "tart":
            p = ios._run(["tart", "list", "--format", "json"], timeout=15)
            if p.returncode == 0:
                with contextlib.suppress(ValueError):
                    images = [str(x.get("Name") or "") for x in json.loads(p.stdout) if isinstance(x, dict)]
        elif runner == "lume":
            p = ios._run(["lume", "ls"], timeout=15)
            if p.returncode == 0:
                images = [line.split()[0] for line in p.stdout.splitlines()[1:] if line.strip()]
        has_base = base_image in images
        return {
            "ok": bool(runner and has_base),
            "runner": runner or "none",
            "base_image": base_image,
            "base_image_ready": has_base,
            "vm_script": str(vm_script) if vm_script.is_file() else "",
            **({} if runner else {"fix": "brew install cirruslabs/cli/tart"}),
        }
    if not runner:
        return {"ok": False, "error": "No macOS VM runner installed (install `tart` or `lume`)"}
    if not vm_script.is_file():
        return {"ok": False, "error": f"VM runner script not found at {vm_script}"}
    env = {**os.environ, "GREENLIGHT_VM_IMAGE": base_image}
    p = ios._run(["/bin/bash", str(vm_script), "--run", cmd], cwd=root, timeout=1800, env=env)
    return {
        "ok": p.returncode == 0,
        "rc": p.returncode,
        "runner": runner,
        "base_image": base_image,
        "output": (p.stdout + ("\n" + p.stderr if p.stderr else ""))[-4000:],
    }


# ---- Cleanup & Orphan Pruning


def _wipe_isolated_prefs(bid: str) -> bool:
    if not _ISOLATED_BID_RE.fullmatch(bid) or ".." in bid:
        return False
    ios._run(["/usr/bin/defaults", "delete", bid], timeout=15)
    lib = (Path.home() / "Library").resolve()
    removed = False
    for rel in (
        f"Preferences/{bid}.plist",
        f"WebKit/{bid}",
        f"Caches/{bid}",
        f"HTTPStorages/{bid}",
        f"Saved Application State/{bid}.savedState",
    ):
        target = (lib / rel).resolve()
        if not target.is_relative_to(lib):
            continue
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed = True
        elif target.is_file():
            target.unlink(missing_ok=True)
            removed = True
    return removed


def cleanup_workspace(ws_path: str | Path, mac_host: str = "") -> dict[str, Any]:
    """Stop isolated macOS app copy, unregister from LaunchServices, and wipe its isolated prefs/DerivedData/data."""
    root = ios.canonical_ws_path(ws_path)
    env_host = (os.environ.get("GREENLIGHT_MACOS_HOST") or os.environ.get("GREENLIGHT_IOS_HOST") or "").strip()
    cfg = load_macos_config(root) if Path(root).is_dir() else (ios._load_json(ios.gl_home() / "config.json", {}).get("macos") or {})
    host = mac_host.strip() or env_host or (str(cfg.get("mac_host") or "").strip() if isinstance(cfg, dict) else "")
    if host and not is_this_machine(host):
        with contextlib.suppress(Exception):
            import ios_bridge

            ios_bridge.run_remote(host, root, ["cleanup"], sync=False, pull_artifacts=False, script="macos_app.py")
            ios_bridge.cleanup_mirror(host, root)
    stop_app(root, mac_host="local")  # any copy launched here before the host was configured
    rec = drop_workspace_record(root)
    bid = str((rec or {}).get("bundle_id") or "")
    app_path = str((rec or {}).get("app_path") or "")
    unregistered = False
    removed_prefs = False
    if sys.platform == "darwin":
        if app_path and Path(app_path).is_dir() and Path(LSREGISTER).is_file():
            p = ios._run([LSREGISTER, "-u", app_path], timeout=20)
            unregistered = p.returncode == 0
        removed_prefs = _wipe_isolated_prefs(bid)
    removed_dirs: list[str] = []
    for d in (
        Path((rec or {}).get("app_home") or data_dir(root)),
        Path((rec or {}).get("derived_data") or derived_dir(root)),
        scratch_dir(root),
    ):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            removed_dirs.append(str(d))
    return {
        "ok": True, "path": root, "bundle_id": bid,
        "unregistered": unregistered, "removed_prefs": removed_prefs, "removed_dirs": removed_dirs, "had_record": rec is not None,
    }


def prune_orphans() -> dict[str, Any]:
    """Remove macOS worktree isolation records and build/data folders for deleted worktrees (serialized)."""
    removed_records: list[str] = []
    removed_dirs: list[str] = []
    with _state_lock():
        workspaces = load_workspaces()
        live_slugs: set[str] = set()
        stale: list[tuple[str, dict[str, Any]]] = []
        for ws_path, rec in list(workspaces.items()):
            if Path(ws_path).is_dir():
                live_slugs.add(str(rec.get("slug") or ios.workspace_slug(ws_path)))
            else:
                stale.append((ws_path, rec))
                workspaces.pop(ws_path, None)
                removed_records.append(ws_path)
        if stale:
            ios._save_json_atomic(state_file(), workspaces)
        for ws_path, rec in stale:
            bid = str(rec.get("bundle_id") or "")
            if sys.platform == "darwin" and bid:
                _wipe_isolated_prefs(bid)
            for d in (Path(rec.get("app_home") or data_dir(ws_path)), Path(rec.get("derived_data") or derived_dir(ws_path)), scratch_dir(ws_path)):
                if d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
        for sub in ("data", "derived", "spm-build"):
            parent = macos_root() / sub
            if not parent.is_dir():
                continue
            for d in sorted(parent.iterdir()):
                if d.is_dir() and d.name not in live_slugs:
                    shutil.rmtree(d, ignore_errors=True)
                    removed_dirs.append(f"{sub}/{d.name}")
    return {"ok": True, "removed_records": removed_records, "removed_dirs": removed_dirs}


# ---- CLI


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="macos_app.py", description="Greenlight native Swift macOS desktop workbench")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--cwd", default=".")
    p_doc.add_argument("--json", action="store_true")

    p_ins = sub.add_parser("inspect")
    p_ins.add_argument("path", nargs="?", default=".")
    p_ins.add_argument("--json", action="store_true")

    p_bld = sub.add_parser("build")
    p_bld.add_argument("--cwd", default=".")
    p_bld.add_argument("--scheme", default="")
    p_bld.add_argument("--configuration", default="Debug")
    p_bld.add_argument("--no-isolate-bundle", action="store_true")
    p_bld.add_argument("--mac", default="")
    p_bld.add_argument("--json", action="store_true")

    p_tst = sub.add_parser("test")
    p_tst.add_argument("--cwd", default=".")
    p_tst.add_argument("--scheme", default="")
    p_tst.add_argument("--only", default="")
    p_tst.add_argument("--mac", default="")
    p_tst.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run")
    p_run.add_argument("--cwd", default=".")
    p_run.add_argument("--scheme", default="")
    p_run.add_argument("--launch-arg", action="append", default=[])
    p_run.add_argument("--mac", default="")
    p_run.add_argument("--json", action="store_true")

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("path", nargs="?", default=".")
    p_stop.add_argument("--mac", default="")
    p_stop.add_argument("--json", action="store_true")

    p_snap = sub.add_parser("snap")
    p_snap.add_argument("--cwd", default=".")
    p_snap.add_argument("--variants", default="current")
    p_snap.add_argument("--name", default="window")
    p_snap.add_argument("--out", default=None)
    p_snap.add_argument("--mac", default="")
    p_snap.add_argument("--json", action="store_true")

    p_ui = sub.add_parser("ui")
    p_ui.add_argument("subcmd", choices=("ax-check", "tree", "press", "set-value"))
    p_ui.add_argument("--cwd", default=".")
    p_ui.add_argument("--id", default="")
    p_ui.add_argument("--label", default="")
    p_ui.add_argument("--text", default="")
    p_ui.add_argument("--max-depth", default="10")
    p_ui.add_argument("--mac", default="")
    p_ui.add_argument("--json", action="store_true")

    p_ent = sub.add_parser("audit-entitlements")
    p_ent.add_argument("path", nargs="?", default=".")
    p_ent.add_argument("--base", default="")
    p_ent.add_argument("--json", action="store_true")

    p_rel = sub.add_parser("verify-release")
    p_rel.add_argument("app_path")
    p_rel.add_argument("--cwd", default=".")
    p_rel.add_argument("--mac", default="")
    p_rel.add_argument("--json", action="store_true")

    p_vm = sub.add_parser("vm-test")
    p_vm.add_argument("--cwd", default=".")
    p_vm.add_argument("--check", action="store_true")
    p_vm.add_argument("--cmd", dest="vm_cmd", default="")
    p_vm.add_argument("--base-image", default="greenlight-macos-base")
    p_vm.add_argument("--mac", default="")
    p_vm.add_argument("--json", action="store_true")

    p_cln = sub.add_parser("cleanup")
    p_cln.add_argument("path", nargs="?", default=".")
    p_cln.add_argument("--prune", action="store_true")
    p_cln.add_argument("--mac", default="")
    p_cln.add_argument("--json", action="store_true")

    return ap


def _dispatch(a: argparse.Namespace) -> dict[str, Any]:
    handlers = {
        "doctor": lambda: doctor(a.cwd),
        "inspect": lambda: inspect_project(a.path),
        "build": lambda: build_app(a.cwd, scheme=a.scheme, configuration=a.configuration, isolate_bundle=not a.no_isolate_bundle, mac_host=a.mac),
        "test": lambda: test_app(a.cwd, scheme=a.scheme, only=a.only, mac_host=a.mac),
        "run": lambda: run_app(a.cwd, scheme=a.scheme, launch_args=a.launch_arg, mac_host=a.mac),
        "stop": lambda: stop_app(a.path, mac_host=a.mac),
        "snap": lambda: snap_windows(a.cwd, variants=a.variants.split(","), name=a.name, out_dir=a.out, mac_host=a.mac),
        "ui": lambda: ui_action(a.subcmd, a.cwd, {k: getattr(a, k) for k in ("id", "label", "text", "max_depth")}, mac_host=a.mac),
        "audit-entitlements": lambda: audit_entitlements(a.path, base_ref=a.base),
        "verify-release": lambda: verify_release(a.app_path, mac_host=a.mac),
        "vm-test": lambda: vm_test(a.cwd, cmd=a.vm_cmd, base_image=a.base_image, check_only=a.check, mac_host=a.mac),
        "cleanup": lambda: prune_orphans() if a.prune else cleanup_workspace(a.path, mac_host=a.mac),
    }
    return handlers[a.cmd]()


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    a = ap.parse_args(argv)
    try:
        res = _dispatch(a)
    except (RuntimeError, ValueError, OSError) as e:
        err = {"ok": False, "error": str(e)}
        print(json.dumps(err, indent=2) if a.json else f"macos_app: {e}", file=sys.stderr if not a.json else sys.stdout)
        return 1
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok", True) is not False else 1


if __name__ == "__main__":
    diag.install("macos_app")
    sys.exit(main())
