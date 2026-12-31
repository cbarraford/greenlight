#!/usr/bin/env python3
"""Native Swift iOS workbench for Greenlight: worktree-isolated builds, simulators, UI verification, and devices.

    ios.py doctor [--json]                                  check Xcode, Simulator runtimes, signing, disk, and bridge
    ios.py inspect [PATH] [--json]                          discover workspace/project/schemes/bundle ID/.greenlight.json
    ios.py new <AppName> [--dir P] [--bundle-id B] [--git]  scaffold an agent-proof native SwiftUI + XcodeGen app
    ios.py bootstrap [PATH] [--force] [--json]              copy gitignored config files and run xcodegen/tuist
    ios.py sim <ensure|list|boot|shutdown|erase|delete|env|prune>
    ios.py build [--cwd P] [--scheme S] [--mac H] [--json]  isolated DerivedData + shared SPM cache, compact errors
    ios.py test [--cwd P] [--scheme S] [--mac H] [--json]   run tests on cloned simulator and parse .xcresult
    ios.py run [--cwd P] [--scheme S] [--mac H] [--json]    build, install, launch on cloned simulator, check crashes
    ios.py ui <screenshot|open-url|push|appearance|status-bar|privacy|location|terminate|logs> ...
    ios.py snap [--cwd P] [--variants light,dark] [--json]  capture light/dark screenshots + HTML visual evidence pack
    ios.py crashes [--cwd P] [--bundle-id B] [--json]       extract recent .ips simulator crash reports for this app
    ios.py device <list|deploy> [--cwd P] [--device ID]     list physical iOS devices and deploy a worktree via devicectl
    ios.py cleanup [PATH] [--prune] [--json]                reclaim cloned simulator + DerivedData (+ orphaned ones)

Stdlib only. Works natively on macOS and transparently offloads to a Mac via `ios_bridge.py` when run on Linux.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import html
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gl import apple_common, repo_config, state_io  # noqa: E402
import diag  # noqa: E402
import trust  # noqa: E402

DEFAULT_DEVICE = "iPhone 16"
DEFAULT_MIN_IOS = "17.0"
MIN_DISK_GB = 20.0
SUITE_SECS = 3600  # one xcodebuild test run; a longer suite asks for more with --suite-secs
SIM_PREFIX = "gl-"
BASE_SIM_PREFIX = "Greenlight-Base-"
SKIP_DIRS = frozenset({".git", "DerivedData", ".build", "Pods", "node_modules", ".swiftpm", "Carthage"})

_ERR_RE = re.compile(r"^(.+?):(\d+):(?:(\d+):)?\s*(error|warning):\s*(.+)$")
_TEST_FAIL_RE = re.compile(
    r"Test Case '-\[([^\]]+)\]' failed|Test case '([^']+)' failed|\*\* TEST FAILED \*\*"
)
_XCTEST_ASSERT_RE = re.compile(r"^(.+?):(\d+):\s*error:\s*(?:-\[([^\]]+)\]\s*:\s*)?(.+)$")
_TEST_SUMMARY_RE = re.compile(
    r"Executed\s+(\d+)\s+tests?,\s+with\s+(?:(\d+)\s+tests?\s+skipped\s+and\s+)?(\d+)\s+failures?\s+\(\d+\s+unexpected\)\s+in\s+([\d.]+)"
)
_XCTEST_SUITE_RE = re.compile(r"^Test Suite '(.+)' (?:passed|failed) at ")
_SWIFT_TESTING_PASS_RE = re.compile(r"Test run with\s+(\d+)\s+tests?\s+(?:in\s+\d+\s+suites?\s+)?(passed|failed)\s+after\s+([\d.]+)\s+seconds")
_SWIFT_TESTING_FAIL_RE = re.compile(r"^\S+\s+Test (?!run with )(.+?)(?: with \d+ test cases?)? failed after ")
_SWIFT_TESTING_ISSUE_RE = re.compile(r"^\S+\s+Test (.+?) recorded an issue (?:with .+ )?at ([^:]+):(\d+):\d+: (.+)$")
_SCHEME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,80}\Z")
_APP_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,40}\Z")
_BUNDLE_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,40}\Z")
_SIGN_ID_RE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"([^"]+)"')
_YAML_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_.-]+)\s*:\s*(.*)$")


def gl_home() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def ios_root() -> Path:
    return gl_home() / "ios"


def state_file() -> Path:
    return ios_root() / "workspaces.json"


def derived_dir(ws_path: str | Path) -> Path:
    return ios_root() / "derived" / workspace_slug(ws_path)


def logs_dir() -> Path:
    return ios_root() / "logs"


def verify_ios_dir(ws_path: str | Path) -> Path:
    return gl_home() / "verify" / "ios" / workspace_slug(ws_path)


def crash_reports_dir() -> Path:
    return Path.home() / "Library" / "Logs" / "DiagnosticReports"


canonical_ws_path = apple_common.canonical_ws_path
workspace_slug = apple_common.workspace_slug  # one copy: the store's record slug must match the folder names prune keeps


def _run(
    argv: list[str],
    cwd: str | Path | None = None,
    timeout: int = 300,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: command not found")
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else e.stdout or ""  # bytes, whatever `text` says
        return subprocess.CompletedProcess(argv, 124, out, f"{argv[0]} timed out after {timeout}s")


def _load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text()) if path.is_file() else default
    except (OSError, ValueError):
        return default


def _save_json_atomic(path: Path, data: Any) -> None:
    state_io.write_json_atomic(path, data, indent=2, trailing_newline=True)


_STORE = apple_common.WorkspaceStore(lambda: ios_root())


@contextlib.contextmanager
def _state_lock():
    with _STORE.lock():
        yield


def load_workspaces() -> dict[str, dict[str, Any]]:
    return _STORE.load()


def save_workspace_record(ws_path: str | Path, updates: dict[str, Any]) -> dict[str, Any]:
    return _STORE.save_record(ws_path, updates)


def drop_workspace_record(ws_path: str | Path) -> dict[str, Any] | None:
    return _STORE.drop_record(ws_path)


def workspace_env(ws_path: str | Path) -> dict[str, str]:
    """Environment variables to inject into an iOS workspace's agent pane when isolation state exists."""
    key = canonical_ws_path(ws_path)
    rec = load_workspaces().get(key)
    out: dict[str, str] = {}
    if isinstance(rec, dict) and rec.get("sim_udid"):
        out["GREENLIGHT_SIM_UDID"] = str(rec["sim_udid"])
    if isinstance(rec, dict) and rec.get("derived_data"):
        out["GREENLIGHT_DERIVED_DATA"] = str(rec["derived_data"])
    elif is_ios_project(ws_path):
        out["GREENLIGHT_DERIVED_DATA"] = str(derived_dir(key))
    return out


# ---- Configuration & project discovery


def _git_main_checkout(path: Path) -> Path | None:
    p = _run(["git", "-C", str(path), "worktree", "list", "--porcelain"], timeout=15)
    if p.returncode != 0:
        return None
    for line in p.stdout.splitlines():
        if line.startswith("worktree "):
            return Path(line.split(" ", 1)[1].strip())
    return None


_BRIDGE_SAFE_KEYS = frozenset({"workspace", "project", "scheme", "bundle_id", "deployment_target", "device"})


def _is_bridged_mirror(root: Path) -> bool:
    """True when running inside a `.git`-less remote Mac mirror invoked by ios_bridge."""
    return "GREENLIGHT_BRIDGE_REPO_CONFIG" in os.environ and not trust._has_git_marker(root)


def _filter_bridge_config(data: Any) -> dict[str, dict[str, str]]:
    """Keep only allowlisted non-empty string keys from the `ios` and `macos` sections of a config mapping."""
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for sec in ("ios", "macos"):
        obj = data.get(sec)
        if isinstance(obj, dict):
            clean = {k: v.strip() for k, v in obj.items() if k in _BRIDGE_SAFE_KEYS and isinstance(v, str) and v.strip()}
            if clean:
                out[sec] = clean
    return out


def _bridge_repo_config(root: Path) -> dict[str, dict[str, str]]:
    """Allowlisted build/run keys forwarded from the originating host's approved repo config for a `.git`-less mirror."""
    if not _is_bridged_mirror(root):
        return {}
    raw = os.environ.get("GREENLIGHT_BRIDGE_REPO_CONFIG", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return _filter_bridge_config(data)


def _read_greenlight_json(root: Path, main: Path | None = None) -> dict[str, Any]:
    """The repo's main-checkout config files (.greenlight/config.json over the legacy .greenlight.json), {} for none:
    _gl/repo_config.py. Detection reads this, never your global config, so a global ios section marks no repo."""
    root_p = Path(root).resolve()
    if _is_bridged_mirror(root_p):
        return _bridge_repo_config(root_p)
    target = trust.section_trust_root(root_p, main if main is not None else _git_main_checkout(root_p))
    return (repo_config.read_repo(target) or {}) if target is not None else {}


def _load_ios_config(root: Path, main: Path | None, *, warn_untrusted: bool = False) -> dict[str, Any]:
    bridged = _is_bridged_mirror(root)
    merged = trust.repo_section(
        "ios", root, main,
        warn_untrusted=warn_untrusted and not bridged,
        repo_override=_bridge_repo_config(root) if bridged else None,
    )
    if env_host := os.environ.get("GREENLIGHT_IOS_HOST", "").strip():
        merged["mac_host"] = env_host
    return merged


def load_ios_config(ws_path: str | Path, *, warn_untrusted: bool = False) -> dict[str, Any]:
    """The `ios` section as it applies (trust.repo_section): the main checkout's approved files (never a linked
    worktree's branch), your config.json `ios` (only what you set), your per-repo override, then GREENLIGHT_IOS_HOST."""
    root = Path(ws_path).resolve()
    return _load_ios_config(root, _git_main_checkout(root), warn_untrusted=warn_untrusted)


def _parse_project_yml(path: Path) -> dict[str, Any]:
    """Lightweight stdlib parser for XcodeGen project.yml (name, bundleIdPrefix, targets, deploymentTarget)."""
    info: dict[str, Any] = {"targets": [], "bundle_id": "", "deployment_target": ""}
    try:
        lines = path.read_text(errors="ignore").splitlines()
    except OSError:
        return info
    section = ""
    current_target = ""
    bundle_prefix = ""
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _YAML_KEY_RE.match(line)
        if not m:
            continue
        indent, key, val = len(m.group(1)), m.group(2), m.group(3).strip().strip("\"'")
        if indent == 0:
            section = key
            current_target = ""
            if key == "name" and val:
                info["name"] = val
        elif indent == 2 and section == "options" and key == "bundleIdPrefix" and val:
            bundle_prefix = val
        elif section == "options" and val and ((indent == 2 and key == "deploymentTarget") or (indent == 4 and key == "iOS")):
            info["deployment_target"] = val
        elif indent == 2 and section == "targets":
            current_target = key
            info["targets"].append(key)
        elif key == "PRODUCT_BUNDLE_IDENTIFIER" and val and not info["bundle_id"] and current_target:
            info["bundle_id"] = val
    if "$" in info["bundle_id"]:  # a build setting, known only to Xcode: `bundle_id` in .greenlight.json says it
        info["bundle_id"] = ""
    elif not info["bundle_id"] and bundle_prefix and info.get("name"):
        info["bundle_id"] = f"{bundle_prefix.rstrip('.')}.{info['name']}"
    return info


def _find_xcode_containers(root: Path) -> dict[str, Any]:
    workspaces: list[str] = []
    projects: list[str] = []
    test_plans: list[str] = []
    schemes: list[str] = []
    generator = ""
    for dirpath, dirs, files in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        depth = 0 if str(rel) == "." else len(rel.parts)
        for d in sorted(dirs):
            full_rel = str((rel / d) if depth else Path(d))
            if d.endswith(".xcworkspace") and not str(rel).endswith(".xcodeproj"):
                workspaces.append(full_rel)
            elif d.endswith(".xcodeproj"):
                projects.append(full_rel)
                sdir = Path(dirpath) / d / "xcshareddata" / "xcschemes"
                if sdir.is_dir():
                    schemes.extend(sorted(p.stem for p in sdir.glob("*.xcscheme")))
        for f in sorted(files):
            if f.endswith(".xctestplan"):
                test_plans.append(str((rel / f) if depth else Path(f)))
            elif f == "project.yml" and depth <= 1 and not generator:
                generator = "xcodegen"
            elif f == "Project.swift" and depth <= 1 and not generator:
                generator = "tuist"
        if depth >= 2:
            dirs[:] = []
        else:
            dirs[:] = [
                d for d in dirs
                if d not in SKIP_DIRS and not d.startswith(".") and not d.endswith((".xcodeproj", ".xcworkspace"))
            ]
    return {
        "workspaces": workspaces,
        "projects": projects,
        "test_plans": test_plans,
        "schemes": list(dict.fromkeys(schemes)),
        "generator": generator,
    }


_CACHE_LOCK = threading.Lock()
_XCODEBUILD_LIST_CACHE: dict[tuple[str, str], tuple[tuple[int, ...], list[str]]] = {}


def clear_caches() -> None:
    """Clear in-process stat-keyed iOS project discovery caches."""
    with _CACHE_LOCK:
        _XCODEBUILD_LIST_CACHE.clear()




def _xcode_container_stamp(cpath: Path) -> tuple[int, ...] | None:
    parts: list[int] = []
    for probe in (cpath, cpath / "project.pbxproj", cpath / "contents.xcworkspacedata", cpath / "xcshareddata" / "xcschemes"):
        try:
            st = probe.stat()
            parts.extend(diag.stat_key(probe, st))
        except OSError:
            parts.extend((0, 0, 0, 0))
    return tuple(parts) if any(parts) else None


def _xcodebuild_list(root: Path, workspace: str | None, project: str | None) -> list[str]:
    if sys.platform != "darwin":
        return []
    argv = ["xcodebuild", "-list", "-json"]
    target_rel = workspace or project
    if workspace:
        argv.extend(["-workspace", workspace])
    elif project:
        argv.extend(["-project", project])
    else:
        return []
    use_cache = target_rel is not None
    ckey = (str(root), target_rel or "")
    stamp = _xcode_container_stamp(root / target_rel) if (use_cache and target_rel) else None
    if use_cache and stamp is not None:
        with _CACHE_LOCK:
            hit = _XCODEBUILD_LIST_CACHE.get(ckey)
            if hit and hit[0] == stamp:
                return list(hit[1])
    p = _run(argv, cwd=root, timeout=30)
    if p.returncode != 0:
        return []
    try:
        doc = json.loads(p.stdout)
    except ValueError:
        return []
    container = doc.get("workspace") or doc.get("project") or {}
    raw = container.get("schemes") or []
    res = [str(s) for s in raw if isinstance(s, str)]
    if use_cache and stamp is not None:
        with _CACHE_LOCK:
            if len(_XCODEBUILD_LIST_CACHE) >= 64:
                _XCODEBUILD_LIST_CACHE.clear()
            _XCODEBUILD_LIST_CACHE[ckey] = (stamp, list(res))
    return res


def _is_macos_only_yml(root: Path) -> bool:
    yml = root / "project.yml"
    if not yml.is_file():
        return False
    text = yml.read_text(errors="ignore")[:8192]
    has_mac = bool(re.search(r"\bplatform:\s*macOS\b|\bmacOS\s*:", text))
    has_ios = bool(re.search(r"\bplatform:\s*\[?[^\n]*iOS|\biOS\s*:", text))
    return has_mac and not has_ios


def is_ios_project(ws_path: str | Path) -> bool:
    root = Path(ws_path)
    if not root.is_dir():
        return False
    gl_cfg = _read_greenlight_json(root)
    if isinstance(gl_cfg.get("ios"), dict):
        return True
    if isinstance(gl_cfg.get("macos"), dict) and not isinstance(gl_cfg.get("ios"), dict):
        return False
    if _is_macos_only_yml(root):
        return False
    found = _find_xcode_containers(root)
    if found["workspaces"] or found["projects"] or found["generator"]:
        return True
    pkg = root / "Package.swift"
    if pkg.is_file():
        return bool(re.search(r"\.iOS\s*\(", pkg.read_text(errors="ignore")[:8192]))
    return False


def _is_ios_from_parts(root: Path, gl_cfg: dict[str, Any], found: dict[str, Any], pkg: Path) -> bool:
    if not root.is_dir():
        return False
    if isinstance(gl_cfg.get("ios"), dict):
        return True
    if isinstance(gl_cfg.get("macos"), dict) and not isinstance(gl_cfg.get("ios"), dict):
        return False
    if _is_macos_only_yml(root):
        return False
    if found["workspaces"] or found["projects"] or found["generator"]:
        return True
    if pkg.is_file():
        return bool(re.search(r"\.iOS\s*\(", pkg.read_text(errors="ignore")[:8192]))
    return False


def inspect_project(ws_path: str | Path = ".", *, include_all_schemes: bool = True) -> dict[str, Any]:
    """Discover native Swift iOS project structure, schemes, bundle ID, config overrides, and isolation state."""
    root = Path(canonical_ws_path(ws_path))
    main = _git_main_checkout(root)
    gl_cfg = _read_greenlight_json(root, main)
    cfg = _load_ios_config(root, main)
    found = _find_xcode_containers(root)
    workspace = cfg.get("workspace") or (found["workspaces"][0] if found["workspaces"] else None)
    project = cfg.get("project") or (found["projects"][0] if found["projects"] else None)
    pkg = root / "Package.swift"
    has_spm = pkg.is_file()
    yml_info = _parse_project_yml(root / "project.yml") if (root / "project.yml").is_file() else {}
    live_schemes = _xcodebuild_list(root, workspace, project) if (include_all_schemes or not cfg.get("scheme")) else []
    schemes = list(dict.fromkeys([
        *([cfg["scheme"]] if cfg.get("scheme") else []),
        *live_schemes,
        *found["schemes"],
        *(yml_info.get("targets") or []),
    ]))
    scheme = cfg.get("scheme") or (schemes[0] if schemes else (yml_info.get("name") or root.name))
    bundle_id = cfg.get("bundle_id") or yml_info.get("bundle_id") or ""
    rec = load_workspaces().get(str(root)) or {}
    dd = rec.get("derived_data") or str(derived_dir(root))
    return {
        "path": str(root),
        "slug": workspace_slug(root),
        "is_ios": _is_ios_from_parts(root, gl_cfg, found, pkg),
        "workspace": workspace,
        "project": project,
        "package_swift": str(pkg.relative_to(root)) if has_spm else None,
        "generator": found["generator"] or None,
        "schemes": schemes,
        "scheme": scheme,
        "test_plans": found["test_plans"],
        "bundle_id": bundle_id,
        "deployment_target": cfg.get("deployment_target") or yml_info.get("deployment_target") or DEFAULT_MIN_IOS,
        "device": cfg.get("device") or DEFAULT_DEVICE,
        "mac_host": cfg.get("mac_host") or "",
        "derived_data": dd,
        "spm_cache": str(Path(dd) / "SourcePackages"),
        "sim_udid": rec.get("sim_udid") or "",
        "sim_name": rec.get("sim_name") or "",
        "config": cfg,
    }


# ---- Doctor (Xcode, Simulator runtimes, signing, disk, bridge)


def _check_mac_xcode() -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    sel = _run(["xcode-select", "-p"], timeout=10)
    dev_dir = sel.stdout.strip()
    is_full = sel.returncode == 0 and ".app/Contents/Developer" in dev_dir
    checks.append({
        "name": "xcode_select",
        "ok": is_full,
        "state": "xcode" if is_full else "clt_only" if sel.returncode == 0 else "missing",
        **({} if is_full else {"fix": "sudo xcode-select -s /Applications/Xcode.app/Contents/Developer"}),
    })
    xb = _run(["xcodebuild", "-version"], timeout=15)
    ver = xb.stdout.splitlines()[0].strip() if xb.returncode == 0 and xb.stdout.strip() else ""
    license_bad = "license" in (xb.stderr + xb.stdout).lower()
    checks.append({
        "name": "xcodebuild",
        "ok": xb.returncode == 0 and not license_bad,
        "version": ver,
        **({"fix": "sudo xcodebuild -license accept"} if license_bad else {}),
    })
    rt = _run(["xcrun", "simctl", "list", "runtimes", "-j"], timeout=20)
    ios_runtimes: list[str] = []
    if rt.returncode == 0:
        with contextlib.suppress(ValueError):
            ios_runtimes.extend(
                str(item.get("name"))
                for item in json.loads(rt.stdout).get("runtimes") or []
                if item.get("isAvailable") and "iOS" in str(item.get("name", ""))
            )
    checks.append({
        "name": "ios_runtimes",
        "ok": bool(ios_runtimes),
        "count": len(ios_runtimes),
        "runtimes": ios_runtimes,
        **({} if ios_runtimes else {"fix": "xcodebuild -downloadPlatform iOS"}),
    })
    return checks


def _check_mac_signing_and_tools() -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    sec = _run(["security", "find-identity", "-v", "-p", "codesigning"], timeout=10)
    identities = [m.group(2) for line in sec.stdout.splitlines() if (m := _SIGN_ID_RE.match(line))]
    apple_dev = [i for i in identities if "Apple Development" in i or "iPhone Developer" in i]
    checks.append({
        "name": "signing_identity",
        "ok": True if apple_dev else None,
        "count": len(apple_dev),
        "state": "ready" if apple_dev else "simulator_only",
        **({} if apple_dev else {"fix": "Xcode -> Settings -> Accounts -> Manage Certificates -> Apple Development"}),
    })
    checks.extend(
        {"name": f"tool_{tool}", "ok": True if shutil.which(tool) else None, "installed": bool(shutil.which(tool))}
        for tool in ("xcodegen", "tuist", "xcbeautify", "fastlane")
    )
    return checks


def doctor(ws_path: str | Path = ".") -> dict[str, Any]:
    """Diagnose iOS toolchain readiness on macOS, or Mac bridge readiness on Linux."""
    checks: list[dict[str, Any]] = []
    platform_name = "macos" if sys.platform == "darwin" else sys.platform
    cfg = load_ios_config(ws_path)
    if sys.platform == "darwin":
        checks.extend(_check_mac_xcode())
        checks.extend(_check_mac_signing_and_tools())
    else:
        mac_host = str(cfg.get("mac_host") or "").strip()
        if mac_host:
            import ios_bridge

            bridge = ios_bridge.status(mac_host)
            checks.append({
                "name": "ios_mac_bridge",
                "ok": bool(bridge.get("ok")),
                "state": "reachable" if bridge.get("ok") else "unreachable",
                "xcode_ok": bridge.get("xcode_ok"),
                **({} if bridge.get("ok") else {"fix": f"Check SSH access to `{mac_host}` and Xcode on that Mac"}),
            })
        else:
            checks.append({
                "name": "ios_mac_bridge",
                "ok": None,
                "state": "unconfigured",
                "fix": 'Set `"ios": {"mac_host": "<ssh-host>"}` in ~/.greenlight/config.json or .greenlight.json (or GREENLIGHT_IOS_HOST)',
            })
    with contextlib.suppress(OSError):
        free_gb = round(shutil.disk_usage(gl_home() if gl_home().exists() else Path.home()).free / 1e9, 1)
        checks.append({
            "name": "disk_space",
            "ok": free_gb >= MIN_DISK_GB,
            "free_gb": free_gb,
            "min_gb": MIN_DISK_GB,
            **({} if free_gb >= MIN_DISK_GB else {"fix": "Run `ios.py cleanup --prune` or clear ~/Library/Developer/Xcode/DerivedData"}),
        })
    return {"ok": all(c.get("ok") is not False for c in checks), "platform": platform_name, "checks": checks}


# ---- Scaffolding (`ios.py new`)


def _scaffold_project_yml(app_name: str, bundle_id: str, min_ios: str, platform: str) -> str:
    prefix = bundle_id.rsplit(".", 1)[0] if "." in bundle_id else "com.example"
    plat_block = (
        f'    iOS: "{min_ios}"\n    macOS: "14.0"'
        if platform == "multiplatform"
        else '    macOS: "14.0"'
        if platform == "macos"
        else f'    iOS: "{min_ios}"'
    )
    target_plat = "[iOS, macOS]" if platform == "multiplatform" else "macOS" if platform == "macos" else "iOS"
    dep_target = f"{app_name}_${{platform}}" if platform == "multiplatform" else app_name
    ent_block = (
        f"        CODE_SIGN_ENTITLEMENTS: {app_name}.entitlements\n"
        if platform == "macos"
        else f"      configs:\n        Debug:\n          \"CODE_SIGN_ENTITLEMENTS[sdk=macosx*]\": {app_name}.entitlements\n        Release:\n          \"CODE_SIGN_ENTITLEMENTS[sdk=macosx*]\": {app_name}.entitlements\n"
        if platform == "multiplatform"
        else ""
    )
    return f"""name: {app_name}
options:
  bundleIdPrefix: {prefix}
  deploymentTarget:
{plat_block}
  xcodeVersion: "16.0"
settings:
  base:
    SWIFT_VERSION: "6.0"
    GENERATE_INFOPLIST_FILE: YES
    DEVELOPMENT_TEAM: ""
targets:
  {app_name}:
    type: application
    platform: {target_plat}
    sources:
      - path: Sources
    settings:
      base:
        PRODUCT_NAME: {app_name}
        PRODUCT_BUNDLE_IDENTIFIER: {bundle_id}
        INFOPLIST_KEY_UIApplicationSceneManifest_Generation: YES
        INFOPLIST_KEY_UILaunchScreen_Generation: YES
        INFOPLIST_KEY_UISupportedInterfaceOrientations_iPhone: UIInterfaceOrientationPortrait
{ent_block}  {app_name}Tests:
    type: bundle.unit-test
    platform: {target_plat}
    sources:
      - path: Tests
    dependencies:
      - target: {dep_target}
  {app_name}UITests:
    type: bundle.ui-testing
    platform: {target_plat}
    sources:
      - path: UITests
    dependencies:
      - target: {dep_target}
"""


def _scaffold_macos_extras(app_name: str) -> dict[str, str]:
    isolation_swift = """import Foundation

/// Worktree-safe preferences and data directory: routes away from UserDefaults.standard under --uitest / GREENLIGHT_ISOLATED.
enum AppIsolation {
    static let isIsolated = ProcessInfo.processInfo.arguments.contains("--uitest")
        || ProcessInfo.processInfo.environment["GREENLIGHT_ISOLATED"] == "1"

    static let defaults: UserDefaults = {
        if let suite = ProcessInfo.processInfo.environment["GREENLIGHT_MACOS_BUNDLE_ID"], !suite.isEmpty {
            return UserDefaults(suiteName: suite) ?? .standard
        }
        return .standard
    }()

    static let appHome: URL = {
        if let raw = ProcessInfo.processInfo.environment["GREENLIGHT_APP_HOME"], !raw.isEmpty {
            return URL(fileURLWithPath: raw, isDirectory: true)
        }
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
    }()
}
"""
    return {
        "Sources/AppIsolation.swift": isolation_swift,
        f"{app_name}.entitlements": plistlib.dumps({"com.apple.security.app-sandbox": True}).decode(),
    }


def _scaffold_files(app_name: str, bundle_id: str, min_ios: str, platform: str = "ios") -> dict[str, str]:
    app_swift = f"import SwiftUI\n\n@main\nstruct {app_name}App: App {{\n    var body: some Scene {{\n        WindowGroup {{ ContentView() }}\n    }}\n}}\n"
    content_swift = f"""import SwiftUI

struct ContentView: View {{
    @State private var count = 0

    var body: some View {{
        NavigationStack {{
            VStack(spacing: 16) {{
                Text("{app_name}").font(.largeTitle.bold()).accessibilityIdentifier("app-title")
                Text("Count: \\(count)").font(.title2.monospacedDigit()).accessibilityIdentifier("counter-label")
                Button("Increment") {{ count += 1 }}.buttonStyle(.borderedProminent).accessibilityIdentifier("increment-button")
            }}
            .padding()
            .navigationTitle("{app_name}")
        }}
    }}
}}

#Preview {{ ContentView() }}
"""
    unit_tests = f"import XCTest\n@testable import {app_name}\n\nfinal class {app_name}Tests: XCTestCase {{\n    func testSanity() {{ XCTAssertEqual(1 + 1, 2) }}\n}}\n"
    ui_tests = f"""import XCTest

final class {app_name}UITests: XCTestCase {{
    @MainActor
    func testLaunchAndIncrement() {{
        let app = XCUIApplication()
        app.launch()
        XCTAssertTrue(app.staticTexts["app-title"].waitForExistence(timeout: 5))
        #if os(macOS)
        app.buttons["increment-button"].click()
        #else
        app.buttons["increment-button"].tap()
        #endif
        XCTAssertEqual(app.staticTexts["counter-label"].label, "Count: 1")
    }}
}}
"""
    gitignore = "*.xcodeproj/\n*.xcworkspace/xcuserdata/\nxcuserdata/\nDerivedData/\n.build/\n*.xcresult\nSecrets.xcconfig\n.DS_Store\n"
    gl_cfg: dict[str, Any] = {"name": app_name}
    if platform in ("ios", "multiplatform"):
        ios_scheme = f"{app_name}_iOS" if platform == "multiplatform" else app_name
        gl_cfg["ios"] = {"scheme": ios_scheme, "bundle_id": bundle_id, "device": DEFAULT_DEVICE, "deployment_target": min_ios, "copy_files": []}
    if platform in ("macos", "multiplatform"):
        mac_scheme = f"{app_name}_macOS" if platform == "multiplatform" else app_name
        gl_cfg["macos"] = {"scheme": mac_scheme, "bundle_id": bundle_id}
    files = {
        "project.yml": _scaffold_project_yml(app_name, bundle_id, min_ios, platform),
        f"Sources/{app_name}App.swift": app_swift,
        "Sources/ContentView.swift": content_swift,
        f"Tests/{app_name}Tests.swift": unit_tests,
        f"UITests/{app_name}UITests.swift": ui_tests,
        ".gitignore": gitignore,
        ".greenlight.json": json.dumps(gl_cfg, indent=2) + "\n",
    }
    if platform in ("macos", "multiplatform"):
        files.update(_scaffold_macos_extras(app_name))
    return files


def scaffold_app(
    app_name: str,
    dest_dir: str | Path | None = None,
    bundle_id: str = "",
    min_ios: str = DEFAULT_MIN_IOS,
    init_git: bool = False,
    register: bool = False,
    platform: str = "ios",
) -> dict[str, Any]:
    """Create a fresh agent-proof native SwiftUI + XcodeGen project (`ios`, `macos`, or `multiplatform`)."""
    if not _APP_NAME_RE.fullmatch(app_name):
        raise ValueError(f"invalid iOS app name {app_name!r}: start with a letter, letters/digits only (<=41 chars)")
    if platform not in ("ios", "macos", "multiplatform"):
        raise ValueError(f"invalid platform {platform!r}: expected ios, macos, or multiplatform")
    bid = bundle_id.strip() or f"com.example.{app_name.lower()}"
    target = Path(dest_dir).expanduser().resolve() if dest_dir else (Path.cwd() / app_name).resolve()
    if target.exists() and any(target.iterdir()):
        raise RuntimeError(f"target directory {target} already exists and is not empty")
    files = _scaffold_files(app_name, bid, min_ios, platform=platform)
    written: list[str] = []
    for rel, content in files.items():
        fp = target / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        written.append(rel)
    if init_git:
        _run(["git", "-C", str(target), "init", "-b", "main"], timeout=15)
        _run(["git", "-C", str(target), "add", "."], timeout=15)
    registered = False
    if register:
        with contextlib.suppress(Exception):
            import ade_basement

            ade_basement.register(str(target))
            registered = True
    generated = False
    if shutil.which("xcodegen"):
        p = _run(["xcodegen", "generate"], cwd=target, timeout=60)
        generated = p.returncode == 0
    return {
        "ok": True,
        "app_name": app_name,
        "platform": platform,
        "bundle_id": bid,
        "path": str(target),
        "files": written,
        "git_initialized": init_git,
        "registered": registered,
        "xcodeproj_generated": generated,
    }


# ---- Worktree bootstrap


def _safe_rel_path(rel: str) -> Path:
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"unsafe copy_files path: {rel!r}")
    return p


def _run_project_generator(root: Path, force: bool) -> tuple[list[str], list[str], list[str]]:
    generated: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    if not force and any(root.glob("*.xcodeproj")):
        return generated, skipped, errors
    specs = (("project.yml", "xcodegen", ["xcodegen", "generate"], 120), ("Project.swift", "tuist", ["tuist", "generate", "--no-open"], 180))
    for marker, tool, argv, timeout in specs:
        if not (root / marker).is_file():
            continue
        if not shutil.which(tool):
            skipped.append(f"{tool} (not installed)")
        else:
            p = _run(argv, cwd=root, timeout=timeout)
            if p.returncode == 0:
                generated.append(tool)
            else:
                errors.append(f"{tool}: {(p.stderr or p.stdout).strip()[:300]}")
        break
    return generated, skipped, errors


def _has_symlink_component(root: Path, rel: Path) -> bool:
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def bootstrap_worktree(ws_path: str | Path = ".", force: bool = False) -> dict[str, Any]:
    """Copy configured gitignored files from main checkout and run xcodegen/tuist when needed."""
    root = Path(canonical_ws_path(ws_path))
    cfg = load_ios_config(root)
    copied: list[str] = []
    skipped: list[str] = []
    main = _git_main_checkout(root)
    copy_files = cfg.get("copy_files") or []
    if main and main.resolve() != root and isinstance(copy_files, list):
        main_real = main.resolve()
        for raw in copy_files:
            if not isinstance(raw, str) or not raw.strip():
                continue
            rel = _safe_rel_path(raw.strip())
            src = (main_real / rel).resolve()
            dst = root / rel
            if _has_symlink_component(root, rel) or not dst.parent.resolve().is_relative_to(root):
                raise ValueError(f"refusing symlink destination in copy_files: {rel}")
            if not src.is_relative_to(main_real) or not src.is_file() or (dst.exists() and not force):
                skipped.append(str(rel))
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(str(rel))
    generated, gen_skipped, errors = _run_project_generator(root, force)
    skipped.extend(gen_skipped)
    return {"ok": not errors, "path": str(root), "copied": copied, "generated": generated, "skipped": skipped, "errors": errors}


# ---- Per-worktree cloned Simulator management


def _simctl_devices(device_set: str = "", *, available_only: bool = True, cold: bool = False) -> list[dict[str, Any]]:
    """`cold`: the caller's simulator may be on its first boot, which can hold up even this for over a minute."""
    argv = ["xcrun", "simctl", *(["--set", device_set] if device_set else []), "list", "devices", "-j"]
    timeout = 30 if device_set else 20
    p = _run(argv, timeout=120 if cold else timeout)
    if p.returncode != 0:
        raise RuntimeError(f"simctl list devices failed: {(p.stderr or p.stdout).strip()[:300]}")
    try:
        parsed = json.loads(p.stdout)
    except ValueError as e:
        raise RuntimeError(f"simctl returned invalid JSON: {e}") from None
    raw = parsed.get("devices") if isinstance(parsed, dict) else None
    if not isinstance(raw, dict):
        return []
    out: list[dict[str, Any]] = []
    for runtime, items in raw.items():
        if "iOS" not in str(runtime) or not isinstance(items, list):
            continue
        out.extend({**d, "runtime": runtime} for d in items if isinstance(d, dict) and (not available_only or d.get("isAvailable", True)))
    return out


def _pick_base_device(devices: list[dict[str, Any]], preferred: str) -> dict[str, Any] | None:
    non_gl = [d for d in devices if not str(d.get("name", "")).startswith(SIM_PREFIX)]
    if not non_gl:
        return None
    unbooted = [d for d in non_gl if d.get("state") != "Booted"]
    pool = unbooted or non_gl
    base_name = f"{BASE_SIM_PREFIX}{preferred}"
    for pred in (
        lambda d: d.get("name") == base_name,
        lambda d: d.get("name") == preferred,
        lambda d: preferred.lower() in str(d.get("name", "")).lower(),
        lambda d: "iphone" in str(d.get("name", "")).lower(),
    ):
        matches = [d for d in pool if pred(d)]
        if matches:
            matches.sort(key=lambda d: str(d.get("runtime", "")), reverse=True)
            return matches[0]
    return pool[0]


def ensure_simulator(ws_path: str | Path = ".", device: str = "", *, info: dict[str, Any] | None = None, cold: bool = False) -> dict[str, Any]:
    """Ensure this worktree has a dedicated cloned Simulator (`gl-<slug>`), serialized across concurrent worktrees."""
    root = Path(canonical_ws_path(ws_path))
    norm = str(root)
    info = inspect_project(root) if info is None else info
    preferred = device.strip() or info["device"] or DEFAULT_DEVICE
    dd = derived_dir(root)
    with _state_lock():
        devices = _simctl_devices(cold=cold)
        by_udid = {d.get("udid"): d for d in devices if d.get("udid")}
        data = load_workspaces()
        rec = data.get(norm) or {}
        if rec.get("sim_udid") and rec["sim_udid"] in by_udid:
            existing = by_udid[rec["sim_udid"]]
            return {
                "ok": True, "udid": existing["udid"], "name": existing.get("name") or rec.get("sim_name") or "",
                "state": existing.get("state") or "Unknown", "runtime": existing.get("runtime") or "",
                "derived_data": str(dd), "spm_cache": str(dd / "SourcePackages"), "reused": True,
            }
        sim_name = f"{SIM_PREFIX}{workspace_slug(root)}"
        named = next((d for d in devices if d.get("name") == sim_name), None)
        if named:
            udid, runtime, state = str(named["udid"]), str(named.get("runtime") or ""), str(named.get("state") or "Shutdown")
        else:
            base = _pick_base_device(devices, preferred)
            if not base:
                raise RuntimeError("No available iOS Simulator found. Run `xcodebuild -downloadPlatform iOS`.")
            if base.get("state") == "Booted":
                _run(["xcrun", "simctl", "shutdown", str(base["udid"])], timeout=30)
            p = _run(["xcrun", "simctl", "clone", str(base["udid"]), sim_name], timeout=60)
            if p.returncode != 0:
                raise RuntimeError(f"simctl clone failed: {(p.stderr or p.stdout).strip()[:300]}")
            udid, runtime, state = p.stdout.strip().splitlines()[-1].strip(), str(base.get("runtime") or ""), "Shutdown"
        data[norm] = {
            **rec, "path": norm, "slug": workspace_slug(norm), "updated_at": int(time.time()),
            "sim_udid": udid, "sim_name": sim_name, "runtime": runtime, "derived_data": str(dd),
            "bundle_id": info.get("bundle_id") or "", "scheme": info.get("scheme") or "",
        }
        _save_json_atomic(state_file(), data)
    return {
        "ok": True, "udid": udid, "name": sim_name, "state": state, "runtime": runtime,
        "derived_data": str(dd), "spm_cache": str(dd / "SourcePackages"), "reused": bool(named),
    }


def boot_simulator(udid: str, *, cold: bool = False) -> dict[str, Any]:
    p = _run(["xcrun", "simctl", "boot", udid], timeout=60)
    if p.returncode != 0 and "Unable to boot device in current state: Booted" not in (p.stderr + p.stdout):
        raise RuntimeError(f"simctl boot failed: {(p.stderr or p.stdout).strip()[:300]}")
    # A first boot can take over two minutes. Let it finish: interrupting it starts it over.
    wait = _run(["xcrun", "simctl", "bootstatus", udid, "-b"], timeout=420 if cold else 120)
    if wait.returncode != 0:
        raise RuntimeError(f"simctl bootstatus failed: {(wait.stderr or wait.stdout).strip()[:300]}")
    return {"ok": True, "udid": udid, "state": "Booted"}


def sim_action(action: str, ws_path: str | Path = ".", device: str = "", mac_host: str = "", *, cold: bool = False) -> dict[str, Any]:
    """Execute a simulator lifecycle action for `ws_path`: ensure, list, boot, shutdown, erase, delete, env, prune."""
    if action not in ("ensure", "list", "boot", "shutdown", "erase", "delete", "env", "prune"):
        raise ValueError(f"unknown sim action: {action}")
    if action in ("ensure", "boot", "shutdown", "erase", "delete") and (mac_host or sys.platform != "darwin"):
        extra = [action, *(["--device", device] if device else []), *(["--cold"] if cold else [])]
        if remote := _maybe_delegate_mac("sim", ws_path, mac_host, extra):
            return remote
    if action == "list":
        return {"ok": True, "workspaces": load_workspaces(), "simulators": _simctl_devices(cold=cold) if sys.platform == "darwin" else []}
    if action == "prune":
        return prune_orphans()
    if action == "env":
        env = workspace_env(ws_path)
        if not env.get("GREENLIGHT_SIM_UDID") and sys.platform == "darwin":
            ensured = ensure_simulator(ws_path, device=device, cold=cold)
            env = {"GREENLIGHT_SIM_UDID": ensured["udid"], "GREENLIGHT_DERIVED_DATA": ensured["derived_data"]}
        return {"ok": True, "env": env}
    if action == "ensure":
        return ensure_simulator(ws_path, device=device, cold=cold)
    if action == "delete":
        return cleanup_workspace(ws_path)
    if action == "shutdown":
        rec = load_workspaces().get(canonical_ws_path(ws_path)) or {}
        udid = str(rec.get("sim_udid") or "")
        if not udid:
            return {"ok": True, "udid": "", "state": "Shutdown"}
        p = _run(["xcrun", "simctl", "shutdown", udid], timeout=30)
        ok = p.returncode == 0 or "current state: Shutdown" in (p.stderr + p.stdout)
        return {"ok": ok, "udid": udid, "state": "Shutdown", **({} if ok else {"error": (p.stderr or p.stdout).strip()[:300]})}
    ensured = ensure_simulator(ws_path, device=device, cold=cold)
    udid = ensured["udid"]
    if action == "boot":
        return boot_simulator(udid, cold=cold)
    _run(["xcrun", "simctl", "shutdown", udid], timeout=30)
    p = _run(["xcrun", "simctl", "erase", udid], timeout=60)
    return {"ok": p.returncode == 0, "udid": udid, **({} if p.returncode == 0 else {"error": (p.stderr or p.stdout).strip()[:300]})}


# ---- Cleanup & orphan pruning


def cleanup_workspace(ws_path: str | Path, mac_host: str = "") -> dict[str, Any]:
    """Best-effort reclamation of a worktree's cloned simulator, DerivedData, remote mirror, and state record."""
    root = canonical_ws_path(ws_path)
    cfg = load_ios_config(root) if Path(root).is_dir() else (_load_json(gl_home() / "config.json", {}).get("ios") or {})
    host = mac_host.strip() or (str(cfg.get("mac_host") or "").strip() if isinstance(cfg, dict) else "")
    if sys.platform != "darwin" and host:
        with contextlib.suppress(Exception):
            import ios_bridge

            ios_bridge.run_remote(host, root, ["cleanup"], sync=False, pull_artifacts=False)
            ios_bridge.cleanup_mirror(host, root)
    rec = drop_workspace_record(root)
    removed_sim = False
    removed_derived = False
    udid = (rec or {}).get("sim_udid") or ""
    if udid and sys.platform == "darwin":
        _run(["xcrun", "simctl", "shutdown", udid], timeout=20)
        p = _run(["xcrun", "simctl", "delete", udid], timeout=30)
        removed_sim = p.returncode == 0
    if sys.platform == "darwin":
        sim_names = {f"{SIM_PREFIX}{workspace_slug(root)}", str((rec or {}).get("sim_name") or "")} - {""}
        _delete_clones(sim_names.__contains__)
    dd = Path((rec or {}).get("derived_data") or derived_dir(root))
    if dd.is_dir():
        shutil.rmtree(dd, ignore_errors=True)
        removed_derived = not dd.exists()
    return {
        "ok": True, "path": root, "sim_udid": udid,
        "removed_sim": removed_sim, "removed_derived": removed_derived, "had_record": rec is not None,
    }


def _delete_clones(dead: Callable[[str], bool]) -> list[str]:
    """Delete the clones xcodebuild spread a simulator's tests over, for each simulator that's `dead`. It does so itself, unless it was killed."""
    clones = "xcrun", "simctl", "--set", "testing"  # Xcode keeps them apart from the other simulators
    removed: list[str] = []
    with contextlib.suppress(RuntimeError):
        for dev in _simctl_devices("testing", available_only=False):
            name, udid = str(dev.get("name") or ""), str(dev.get("udid") or "")
            if udid and name.startswith("Clone ") and dead(name.partition(" of ")[2]):
                _run([*clones, "shutdown", udid], timeout=20)
                if _run([*clones, "delete", udid], timeout=30).returncode == 0:
                    removed.append(name)
    return removed


def _prune_simctl_orphans(live_slugs: set[str]) -> list[str]:
    removed: list[str] = []
    if sys.platform != "darwin":
        return removed

    def is_orphan(name: str) -> bool:
        return name.startswith(SIM_PREFIX) and name[len(SIM_PREFIX):] not in live_slugs

    with contextlib.suppress(RuntimeError):
        for dev in _simctl_devices():
            name = str(dev.get("name") or "")
            if is_orphan(name):
                udid = str(dev["udid"])
                _run(["xcrun", "simctl", "shutdown", udid], timeout=20)
                if _run(["xcrun", "simctl", "delete", udid], timeout=30).returncode == 0:
                    removed.append(name)
    return removed + _delete_clones(is_orphan)


def prune_orphans() -> dict[str, Any]:
    """Remove cloned simulators and DerivedData dirs whose worktree path no longer exists (serialized)."""
    removed_records: list[str] = []
    removed_dirs: list[str] = []
    with _state_lock():
        workspaces = load_workspaces()
        live_slugs: set[str] = set()
        stale: list[tuple[str, dict[str, Any]]] = []
        for ws_path, rec in list(workspaces.items()):
            if Path(ws_path).is_dir():
                # Keep the stored slug and the one the folders are named by: a record saved under #478
                # stored "ws-<hash>" while its folders are "workspace-<hash>".
                live_slugs.update({str(rec.get("slug") or ""), workspace_slug(ws_path)} - {""})
            else:
                stale.append((ws_path, rec))
                workspaces.pop(ws_path, None)
                removed_records.append(ws_path)
        if stale:
            _save_json_atomic(state_file(), workspaces)
        for ws_path, rec in stale:
            udid = str(rec.get("sim_udid") or "")
            if udid and sys.platform == "darwin":
                _run(["xcrun", "simctl", "shutdown", udid], timeout=20)
                _run(["xcrun", "simctl", "delete", udid], timeout=30)
            dd = Path(rec.get("derived_data") or derived_dir(ws_path))
            if dd.is_dir():
                shutil.rmtree(dd, ignore_errors=True)
        derived_root = ios_root() / "derived"
        if derived_root.is_dir():
            for d in sorted(derived_root.iterdir()):
                if d.is_dir() and d.name not in live_slugs:
                    shutil.rmtree(d, ignore_errors=True)
                    removed_dirs.append(d.name)
        removed_sims = _prune_simctl_orphans(live_slugs)
    return {"ok": True, "removed_records": removed_records, "removed_sims": removed_sims, "removed_derived": removed_dirs}


# ---- Compact xcodebuild & xcresult parsers


def parse_xcodebuild_output(text: str) -> dict[str, Any]:
    """Distill raw xcodebuild output into deduplicated compiler errors, warnings, and summary."""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    seen_err: set[tuple[str, int, str]] = set()
    seen_warn: set[tuple[str, int, str]] = set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        m = _ERR_RE.match(line)
        if m:
            fpath, lno, col, level, msg = m.group(1), int(m.group(2)), int(m.group(3) or 0), m.group(4), m.group(5).strip()
            key = (fpath, lno, msg)
            item = {"file": fpath, "line": lno, "col": col, "message": msg}
            if level == "error" and key not in seen_err:
                seen_err.add(key)
                errors.append(item)
            elif level == "warning" and key not in seen_warn:
                seen_warn.add(key)
                warnings.append(item)
        elif line.startswith(("xcodebuild: error:", "ld: error:", "error:")):
            key = ("", 0, line)
            if key not in seen_err:
                seen_err.add(key)
                errors.append({"file": "", "line": 0, "col": 0, "message": line})
    succeeded = (
        "** BUILD SUCCEEDED **" in text
        or "** TEST BUILD SUCCEEDED **" in text
        or "** TEST SUCCEEDED **" in text
    )
    failed = (
        "** BUILD FAILED **" in text
        or "** TEST BUILD FAILED **" in text
        or "** TEST FAILED **" in text
        or bool(errors)
    )
    return {
        "succeeded": succeeded and not failed,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors[:50],
        "warnings": warnings[:30],
    }


def xctest_seconds(text: str) -> dict[str, float]:
    """Keep only XCTest identifiers and durations, never assertion messages."""
    pattern = r"Test Case '-\[([\w.]+ [\w]+)\]' (?:passed|failed) \(([0-9]+(?:\.[0-9]+)?) seconds\)"
    return {name: float(seconds) for name, seconds in re.findall(pattern, text)}


def parse_xctest_output(text: str) -> dict[str, Any]:
    """Parse XCTest and Swift Testing stdout/stderr into structured pass/fail counts and failures."""
    executed = 0
    skipped = 0
    reported = 0  # what the summaries say: XCTest counts failed assertions, not tests
    duration = 0.0
    suite = ""
    failures: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    failed_tests: set[str] = set()

    def add(test: str, file: str, line: int, message: str) -> None:
        if (file, line, message) not in seen:
            seen.add((file, line, message))
            failures.append({"test": test, "file": file, "line": line, "message": message})

    for line in (text or "").splitlines():
        if m := _XCTEST_SUITE_RE.match(line):
            suite = m.group(1)
        elif m := _TEST_SUMMARY_RE.search(line):
            if suite in ("", "All tests", "Selected tests"):  # every nested suite repeats its share
                executed += int(m.group(1))
                skipped += int(m.group(2) or 0)
                reported += int(m.group(3))
                duration += float(m.group(4))
        elif m := _SWIFT_TESTING_PASS_RE.search(line):
            executed += int(m.group(1))
            reported += m.group(2) == "failed"
            duration += float(m.group(3))
        elif m := _SWIFT_TESTING_ISSUE_RE.match(line):
            add(m.group(1), m.group(2), int(m.group(3)), m.group(4).strip())
        elif m := _XCTEST_ASSERT_RE.match(line.strip()):
            add(m.group(3) or "", m.group(1), int(m.group(2)), m.group(4).strip())
        elif m := _TEST_FAIL_RE.search(line) or _SWIFT_TESTING_FAIL_RE.match(line):
            if name := next(filter(None, m.groups()), ""):
                failed_tests.add(name)
                if not any(f["test"] == name for f in failures):
                    add(name, "", 0, line.strip())
    failed = len(failed_tests) or reported
    return {
        "executed": executed,
        "passed": max(0, executed - failed - skipped),
        "failed": failed,
        "skipped": skipped,
        "duration_secs": round(duration, 2),
        "failures": failures[:50],
    }


_SUITE_SETUP_RE = re.compile(r"\bsuite\s+set\s*up\b", re.I)


def _node_failure_message(node: dict[str, Any]) -> str:
    msgs: list[str] = []
    raw_children = node.get("children")
    children: list[Any] = raw_children if isinstance(raw_children, list) else []
    for child in children:
        if isinstance(child, dict) and str(child.get("nodeType") or "").lower() == "failure message":
            if text := str(child.get("name") or child.get("details") or "").strip():
                msgs.append(text)
    return "; ".join(msgs[:3]) if msgs else str(node.get("details") or "").strip()


def _collect_suite_setup_nodes(
    nodes: list[Any], parent_suite: str, out: list[dict[str, Any]]
) -> tuple[bool, bool]:
    """Walk xcresult testNodes; return `(has_failed_case, has_suite_setup_failure)`."""
    any_failed_case = False
    any_setup_fail = False
    for node in nodes:
        if not isinstance(node, dict):
            continue
        ntype = str(node.get("nodeType") or "").lower()
        name = str(node.get("name") or "")
        ident = str(node.get("nodeIdentifier") or "")
        res = str(node.get("result") or "").lower()
        raw_children = node.get("children")
        children: list[Any] = raw_children if isinstance(raw_children, list) else []
        next_suite = name if (ntype == "test suite" or "bundle" in ntype) else parent_suite
        if _SUITE_SETUP_RE.search(name) or _SUITE_SETUP_RE.search(ident):
            msg = _node_failure_message(node)
            if res == "failed" or msg:
                label = ident or (f"{parent_suite}/{name}" if parent_suite and name else name or "Suite Set Up")
                out.append({"test": label, "file": "", "line": 0, "message": msg or "Suite Set Up failed"})
                any_setup_fail = True
            continue
        child_failed_case, child_setup_fail = _collect_suite_setup_nodes(children, next_suite, out)
        any_failed_case = any_failed_case or child_failed_case or (ntype == "test case" and res == "failed")
        any_setup_fail = any_setup_fail or child_setup_fail
        if ntype == "test suite" and res == "failed" and not child_failed_case and not child_setup_fail:
            msg = _node_failure_message(node) or "Test Suite failed during set up (unexecuted tests dropped)"
            out.append({"test": f"{name}/Suite Set Up" if name else "Suite Set Up", "file": "", "line": 0, "message": msg})
            any_setup_fail = True
    return any_failed_case, any_setup_fail


def _xcresult_suite_setup_failures(bp: Path) -> list[dict[str, Any]]:
    p = _run(["xcrun", "xcresulttool", "get", "test-results", "tests", "--path", str(bp)], timeout=30)
    if p.returncode != 0:
        return []
    try:
        doc = json.loads(p.stdout)
    except ValueError:
        return []
    if not isinstance(doc, dict) or not isinstance(doc.get("testNodes"), list):
        return []
    found: list[dict[str, Any]] = []
    _collect_suite_setup_nodes(doc["testNodes"], "", found)
    return found


def _summary_failures(doc: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    failures: list[dict[str, Any]] = []
    suite_setup: list[dict[str, Any]] = []
    raw_failures = doc.get("testFailures")
    items: list[Any] = raw_failures if isinstance(raw_failures, list) else []
    for f in items:
        if not isinstance(f, dict):
            continue
        tname = str(f.get("testName") or "")
        tident = str(f.get("testIdentifierString") or "")
        is_setup = bool(_SUITE_SETUP_RE.search(tname) or _SUITE_SETUP_RE.search(tident))
        label = (tident or tname) if is_setup else (tname or tident)
        entry = {"test": label, "file": "", "line": 0, "message": str(f.get("message") or f.get("failureText") or "")}
        failures.append(entry)
        if is_setup:
            suite_setup.append(entry)
    return failures, suite_setup


def parse_xcresult(bundle_path: str | Path) -> dict[str, Any] | None:
    """Read structured test summary from an .xcresult bundle via xcresulttool when available."""
    bp = Path(bundle_path)
    if not bp.exists() or sys.platform != "darwin":
        return None
    p = _run(["xcrun", "xcresulttool", "get", "test-results", "summary", "--path", str(bp)], timeout=30)
    if p.returncode != 0:
        return None
    try:
        doc = json.loads(p.stdout)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    failures, suite_setup_failures = _summary_failures(doc)
    result = str(doc.get("result") or "")
    executed = int(doc.get("totalTestCount") or 0)
    passed = int(doc.get("passedTests") or 0)
    failed = int(doc.get("failedTests") or 0)
    skipped = int(doc.get("skippedTests") or 0)
    if result.lower() != "passed" or failed > 0 or failures or executed == 0:
        seen_setup = {entry["test"].lower() for entry in suite_setup_failures}
        for entry in _xcresult_suite_setup_failures(bp):
            if entry["test"].lower() not in seen_setup:
                seen_setup.add(entry["test"].lower())
                suite_setup_failures.append(entry)
                failures.append(entry)
    if result.lower() == "failed" and failed == 0 and not suite_setup_failures:
        diag_entry = {
            "test": "Suite Set Up",
            "file": "",
            "line": 0,
            "message": "xcresult reported Failed with failedTests=0 (suite set-up failure or unexecuted tests dropped)",
        }
        suite_setup_failures.append(diag_entry)
        failures.append(diag_entry)
    return {
        "result": result,
        "executed": executed,
        "passed": passed,
        "failed": max(failed, len(suite_setup_failures)),
        "skipped": skipped,
        "suite_setup_failures": suite_setup_failures[:50],
        "unexecuted_suites_dropped": bool(suite_setup_failures),
        "failures": failures[:50],
    }


def _save_log(prefix: str, ws_path: Path, text: str) -> str:
    logs_dir().mkdir(parents=True, exist_ok=True)
    log_path = logs_dir() / f"{workspace_slug(ws_path)}-{prefix}-{int(time.time())}.log"
    log_path.write_text(text)
    return str(log_path)


def _xcodebuild_base_argv(
    info: dict[str, Any], scheme: str, destination: str, configuration: str = "Debug", derived_data: str = ""
) -> list[str]:
    if not _SCHEME_NAME_RE.fullmatch(scheme):
        raise ValueError(f"invalid scheme name: {scheme!r}")
    dd = derived_data or str(info["derived_data"])
    spm = str(Path(dd) / "SourcePackages") if derived_data else str(info["spm_cache"])
    argv = ["xcodebuild"]
    if info.get("workspace"):
        argv.extend(["-workspace", str(info["workspace"])])
    elif info.get("project"):
        argv.extend(["-project", str(info["project"])])
    argv.extend([
        "-scheme", scheme,
        "-configuration", configuration,
        "-destination", destination,
        "-derivedDataPath", dd,
        "-clonedSourcePackagesDirPath", spm,
    ])
    return argv


# ---- Build, Test, Run


def _maybe_delegate_mac(cmd: str, ws_path: str | Path, mac_host: str, extra_args: list[str], secs: int = 1200) -> dict[str, Any] | None:
    cfg = load_ios_config(ws_path, warn_untrusted=not mac_host.strip())
    host = mac_host.strip() or str(cfg.get("mac_host") or "").strip()
    if sys.platform == "darwin" and not mac_host.strip():
        return None
    if not host:
        if sys.platform != "darwin":
            raise RuntimeError(
                "Xcode commands require macOS or a configured Mac bridge "
                '(`--mac <ssh-host>`, `GREENLIGHT_IOS_HOST`, or `"ios": {"mac_host": "..."}` in config.json).'
            )
        return None
    import ios_bridge

    return ios_bridge.run_remote(host, ws_path, [cmd, *extra_args], secs=secs)


def build_app(
    ws_path: str | Path = ".",
    scheme: str = "",
    device: str = "",
    configuration: str = "Debug",
    mac_host: str = "",
) -> dict[str, Any]:
    """Build the native Swift iOS app in worktree-isolated DerivedData with compact compiler diagnostics."""
    extra = [
        *(["--scheme", scheme] if scheme else []),
        *(["--device", device] if device else []),
        *(["--configuration", configuration] if configuration != "Debug" else []),
    ]
    if remote := _maybe_delegate_mac("build", ws_path, mac_host, extra):
        return remote
    root = Path(ws_path).resolve()
    with diag.span("ios", op="build"):
        info = inspect_project(root)
        if not info["workspace"] and not info["project"] and info["generator"]:
            bootstrap_worktree(root)
            info = inspect_project(root)
        chosen_scheme = scheme.strip() or str(info["scheme"])
        sim = ensure_simulator(root, device=device, info=info)
        argv = [*_xcodebuild_base_argv(info, chosen_scheme, f"id={sim['udid']}", configuration), "build"]
        t0 = time.monotonic()
        p = _run(argv, cwd=root, timeout=900)
        secs = round(time.monotonic() - t0, 2)
        combined = p.stdout + ("\n" + p.stderr if p.stderr else "")
        parsed = parse_xcodebuild_output(combined)
        log_path = _save_log("build", root, combined)
        return {
            "ok": p.returncode == 0,
            "rc": p.returncode,
            "secs": secs,
            "scheme": chosen_scheme,
            "sim_udid": sim["udid"],
            "derived_data": info["derived_data"],
            "log": log_path,
            **parsed,
        }


def build_for_testing(
    ws_path: str | Path = ".",
    scheme: str = "",
    configuration: str = "Debug",
    derived_data: str = "",
    mac_host: str = "",
) -> dict[str, Any]:
    """Compile the iOS app and test bundles once for simulator testing without booting a simulator."""
    extra = [
        *(["--scheme", scheme] if scheme else []),
        *(["--configuration", configuration] if configuration != "Debug" else []),
        *(["--derived-data", derived_data] if derived_data else []),
    ]
    if remote := _maybe_delegate_mac("build-for-testing", ws_path, mac_host, extra):
        return remote
    root = Path(ws_path).resolve()
    with diag.span("ios", op="build"):
        info = inspect_project(root)
        if not info["workspace"] and not info["project"] and info["generator"]:
            bootstrap_worktree(root)
            info = inspect_project(root)
        chosen_scheme = scheme.strip() or str(info["scheme"])
        custom_dd = str(Path(derived_data).expanduser().resolve()) if derived_data.strip() else ""
        dd = custom_dd or str(info["derived_data"])
        argv = [
            *_xcodebuild_base_argv(info, chosen_scheme, "generic/platform=iOS Simulator", configuration, derived_data=custom_dd),
            "build-for-testing",
        ]
        t0 = time.monotonic()
        p = _run(argv, cwd=root, timeout=900)
        secs = round(time.monotonic() - t0, 2)
        combined = p.stdout + ("\n" + p.stderr if p.stderr else "")
        parsed = parse_xcodebuild_output(combined)
        log_path = _save_log("build-for-testing", root, combined)
        products = Path(dd) / "Build" / "Products"
        xctestruns = sorted(products.glob("*.xctestrun"), key=lambda x: x.stat().st_mtime, reverse=True) if products.is_dir() else []
        xctestrun = str(xctestruns[0]) if xctestruns else ""
        return {
            "ok": p.returncode == 0 and bool(xctestrun),
            "rc": p.returncode,
            "secs": secs,
            "scheme": chosen_scheme,
            "derived_data": dd,
            "products_dir": str(products),
            "xctestrun": xctestrun,
            "log": log_path,
            **parsed,
        }


def _test_xcodebuild_argv(
    info: dict[str, Any],
    scheme: str,
    udid: str,
    result_bundle: Path,
    *,
    test_plan: str = "",
    only: str = "",
    skip: str = "",
    each_test_secs: int = 0,
    workers: int = 1,
    xctestrun: str = "",
) -> list[str]:
    if xctestrun:
        run_path = Path(xctestrun).expanduser().resolve()
        if not run_path.is_file():
            raise ValueError(f"xctestrun file not found: {xctestrun!r}")
        argv = ["xcodebuild", "-xctestrun", str(run_path), "-destination", f"id={udid}"]
    else:
        argv = _xcodebuild_base_argv(info, scheme, f"id={udid}")
    argv.extend(["-resultBundlePath", str(result_bundle), "-collect-test-diagnostics", "never"])
    if test_plan:
        argv.extend(["-testPlan", test_plan])
    if only:
        argv.extend(f"-only-testing:{t}" for t in only.split(","))
    if each_test_secs:  # a test stuck this long fails by name, and the run goes on with the next
        argv.extend(["-test-timeouts-enabled", "YES", "-default-test-execution-time-allowance", str(each_test_secs),
                     "-maximum-test-execution-time-allowance", str(each_test_secs)])
    if skip:
        argv.extend(f"-skip-testing:{t}" for t in skip.split(","))
    if workers > 1:  # xcodebuild clones the simulator, and hands each clone a test class at a time
        argv.extend(["-parallel-testing-enabled", "YES", "-parallel-testing-worker-count", str(workers)])
    argv.append("test-without-building" if xctestrun else "test")
    return argv


def test_app(
    ws_path: str | Path = ".",
    scheme: str = "",
    device: str = "",
    test_plan: str = "",
    only: str = "",
    mac_host: str = "",
    each_test_secs: int = 0,
    workers: int = 1,
    suite_secs: int = SUITE_SECS,
    skip: str = "",
    cold: bool = False,
    xctestrun: str = "",
) -> dict[str, Any]:
    """Run XCTest / Swift Testing on the worktree's cloned Simulator, or on `workers` clones of it at once, and parse .xcresult."""
    if workers < 1:
        raise ValueError("--workers must be at least 1")
    if suite_secs < 1:
        raise ValueError("--suite-secs must be at least 1")
    extra = [
        *(["--scheme", scheme] if scheme else []),
        *(["--device", device] if device else []),
        *(["--test-plan", test_plan] if test_plan else []),
        *(["--only", only] if only else []),
        *(["--each-test-secs", str(each_test_secs)] if each_test_secs else []),
        *(["--suite-secs", str(suite_secs)] if suite_secs != SUITE_SECS else []),
        *(["--skip", skip] if skip else []),
        *(["--cold"] if cold else []),
        *(["--workers", str(workers)] if workers > 1 else []),
        *(["--xctestrun", xctestrun] if xctestrun else []),
    ]
    if remote := _maybe_delegate_mac("test", ws_path, mac_host, extra, secs=max(1200, suite_secs + 600)):
        return remote
    root = Path(ws_path).resolve()
    with diag.span("ios", op="test"):
        info = inspect_project(root)
        if not xctestrun and not info["workspace"] and not info["project"] and info["generator"]:
            bootstrap_worktree(root)
            info = inspect_project(root)
        chosen_scheme = scheme.strip() or str(info["scheme"])
        sim = ensure_simulator(root, device=device, info=info, cold=cold)
        result_bundle = logs_dir() / f"{workspace_slug(root)}-{int(time.time())}.xcresult"
        result_bundle.parent.mkdir(parents=True, exist_ok=True)
        argv = _test_xcodebuild_argv(
            info, chosen_scheme, sim["udid"], result_bundle,
            test_plan=test_plan, only=only, skip=skip, each_test_secs=each_test_secs, workers=workers, xctestrun=xctestrun,
        )
        t0 = time.monotonic()
        p = _run(argv, cwd=root, timeout=suite_secs)
        secs = round(time.monotonic() - t0, 2)
        combined = p.stdout + ("\n" + p.stderr if p.stderr else "")
        build_info = parse_xcodebuild_output(combined)
        xc = parse_xcresult(result_bundle)
        tests = xc or parse_xctest_output(combined)
        tests["case_seconds"] = xctest_seconds(combined)
        log_path = _save_log("test", root, combined)
        suite_setup_failures = tests.get("suite_setup_failures") or []
        ok = (
            p.returncode == 0
            and not suite_setup_failures
            and str(tests.get("result") or "").lower() != "failed"
            and int(tests.get("failed") or 0) == 0
        )
        error = ""
        if suite_setup_failures:
            names = ", ".join(str(f.get("test") or "Suite Set Up") for f in suite_setup_failures[:5])
            error = (
                f"XCTest Suite Set Up failed ({names}); unexecuted tests in the failed suite were dropped "
                f"from totalTestCount with skipped={tests.get('skipped', 0)}."
            )
        return {
            "ok": ok,
            "rc": p.returncode,
            "secs": secs,
            "scheme": chosen_scheme,
            "sim_udid": sim["udid"],
            "result_bundle": str(result_bundle) if result_bundle.exists() else "",
            "log": log_path,
            "build_errors": build_info["errors"],
            "tests": tests,
            **({"error": error} if error else {}),
        }


def _find_built_app(dd: Path, scheme: str) -> Path | None:
    products = dd / "Build" / "Products"
    if not products.is_dir():
        return None
    candidates = [p for p in products.glob("*iphonesimulator/*.app") if p.is_dir()]
    if not candidates:
        return None
    exact = [p for p in candidates if p.stem.lower() == scheme.lower()]
    pool = exact or candidates
    pool.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return pool[0]


def _bundle_id_from_app(app_path: Path) -> str:
    for plist in (app_path / "Contents" / "Info.plist", app_path / "Info.plist"):
        if not plist.is_file():
            continue
        with contextlib.suppress(OSError, plistlib.InvalidFileException, ValueError):
            data = plistlib.loads(plist.read_bytes())
            if bid := str(data.get("CFBundleIdentifier") or ""):
                return bid
    return ""


def run_app(
    ws_path: str | Path = ".",
    scheme: str = "",
    device: str = "",
    launch_args: list[str] | None = None,
    mac_host: str = "",
) -> dict[str, Any]:
    """Build, boot the cloned simulator, install the built .app, launch it, and check for immediate crashes."""
    extra = [
        *(["--scheme", scheme] if scheme else []),
        *(["--device", device] if device else []),
        *[f"--launch-arg={a}" for a in (launch_args or [])],
    ]
    if remote := _maybe_delegate_mac("run", ws_path, mac_host, extra):
        return remote
    root = Path(ws_path).resolve()
    built = build_app(root, scheme=scheme, device=device)
    if not built["ok"]:
        return built
    app_path = _find_built_app(Path(built["derived_data"]), built["scheme"])
    if not app_path:
        return {**built, "ok": False, "error": f"built .app not found under {built['derived_data']}/Build/Products"}
    bundle_id = _bundle_id_from_app(app_path) or inspect_project(root).get("bundle_id") or ""
    if not bundle_id:
        return {**built, "ok": False, "error": f"could not determine CFBundleIdentifier from {app_path}"}
    udid = built["sim_udid"]
    boot_simulator(udid)
    inst = _run(["xcrun", "simctl", "install", udid, str(app_path)], timeout=60)
    if inst.returncode != 0:
        return {**built, "ok": False, "error": f"simctl install failed: {(inst.stderr or inst.stdout).strip()[:300]}"}
    launch_argv = ["xcrun", "simctl", "launch", udid, bundle_id, *(launch_args or [])]
    launched = _run(launch_argv, timeout=30)
    if launched.returncode != 0:
        return {**built, "ok": False, "error": f"simctl launch failed: {(launched.stderr or launched.stdout).strip()[:300]}"}
    save_workspace_record(root, {"bundle_id": bundle_id, "app_path": str(app_path)})
    recent_crashes = find_crashes(root, bundle_id=bundle_id, since_mins=2)
    return {
        "ok": True,
        "scheme": built["scheme"],
        "sim_udid": udid,
        "app_path": str(app_path),
        "bundle_id": bundle_id,
        "launch_output": launched.stdout.strip(),
        "crashes": recent_crashes["crashes"],
    }


# ---- Native Accessibility helper (`gl-sim`) & Simulator UI driving


_SYSTEM_APPS_DIR = Path("/Applications")


def gl_sim_bin() -> Path | None:
    """Locate bundled `gl-sim` AX helper, or compile app/Tools/gl-sim.swift on macOS into $GREENLIGHT_HOME/bin/gl-sim."""
    for apps in (Path.home() / "Applications", _SYSTEM_APPS_DIR):  # your own build, then a downloaded app
        bundled = apps / "Greenlight.app" / "Contents" / "Helpers" / "gl-sim"
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return bundled
    src = Path(__file__).resolve().parent.parent / "app" / "Tools" / "gl-sim.swift"
    cached = gl_home() / "bin" / "gl-sim"
    sig_file = gl_home() / "bin" / "gl-sim.sha1"
    if cached.is_file() and os.access(cached, os.X_OK):
        if not src.is_file():
            return cached
        want = hashlib.sha1(src.read_bytes()).hexdigest()[:16]
        if sig_file.is_file() and sig_file.read_text().strip() == want:
            return cached
    if sys.platform != "darwin" or not src.is_file() or not shutil.which("swiftc"):
        return None
    cached.parent.mkdir(parents=True, exist_ok=True)
    with _state_lock():
        tmp_bin = cached.with_name(f".gl-sim.{os.getpid()}.tmp")
        p = _run(["swiftc", "-O", str(src), "-o", str(tmp_bin)], timeout=120)
        if p.returncode != 0:
            tmp_bin.unlink(missing_ok=True)
            return None
        os.replace(tmp_bin, cached)
        sig_file.write_text(hashlib.sha1(src.read_bytes()).hexdigest()[:16])
    return cached


def run_gl_sim(args: list[str]) -> dict[str, Any]:
    """Execute the bundled Swift `gl-sim` Accessibility helper and parse its JSON response."""
    exe = gl_sim_bin()
    if not exe:
        return {"ok": False, "error": "gl-sim Accessibility helper unavailable (build Greenlight.app or install Command Line Tools swiftc on macOS)"}
    p = _run([str(exe), *args], timeout=30)
    raw = (p.stdout or "").strip()
    try:
        doc = json.loads(raw) if raw else {"ok": False, "error": (p.stderr or "").strip()[:300] or f"gl-sim exited {p.returncode}"}
    except ValueError:
        doc = {"ok": False, "error": (p.stderr or raw)[:300]}
    return doc if isinstance(doc, dict) else {"ok": False, "error": "unexpected gl-sim output"}


def _ui_ax_action(subcmd: str, sim_name: str, a: dict[str, Any]) -> dict[str, Any]:
    if subcmd == "ax-check":
        return run_gl_sim(["check"])
    target = ["--sim-name", sim_name]
    if subcmd == "tree":
        depth = str(a.get("max_depth") or "10")
        return run_gl_sim(["tree", *target, "--max-depth", depth])
    elem_args = [*(["--id", str(a["id"])] if a.get("id") else []), *(["--label", str(a["label"])] if a.get("label") else [])]
    if not elem_args:
        raise ValueError(f"{subcmd} requires --id or --label")
    if subcmd == "tap":
        return run_gl_sim(["press", *target, *elem_args])
    return run_gl_sim(["set-value", *target, *elem_args, "--text", str(a.get("text") or "")])


def _ui_simctl_basic(subcmd: str, root: Path, udid: str, a: dict[str, Any]) -> dict[str, Any] | None:
    if subcmd == "screenshot":
        out = Path(a["out"]).expanduser().resolve() if a.get("out") else (verify_ios_dir(root) / f"shot-{int(time.time())}.png")
        out.parent.mkdir(parents=True, exist_ok=True)
        p = _run(["xcrun", "simctl", "io", udid, "screenshot", str(out)], timeout=30)
        return {"ok": p.returncode == 0, "udid": udid, "path": str(out), **({} if p.returncode == 0 else {"error": (p.stderr or p.stdout).strip()[:300]})}
    if subcmd == "open-url":
        p = _run(["xcrun", "simctl", "openurl", udid, str(a["url"])], timeout=20)
        return {"ok": p.returncode == 0, "udid": udid, "url": str(a["url"]), **({} if p.returncode == 0 else {"error": (p.stderr or p.stdout).strip()[:300]})}
    if subcmd == "appearance":
        mode = str(a["mode"]).lower()
        if mode not in ("light", "dark"):
            raise ValueError("appearance mode must be 'light' or 'dark'")
        p = _run(["xcrun", "simctl", "ui", udid, "appearance", mode], timeout=20)
        return {"ok": p.returncode == 0, "udid": udid, "appearance": mode}
    if subcmd == "status-bar":
        argv = ["xcrun", "simctl", "status_bar", udid, "clear"] if a.get("clear") else [
            "xcrun", "simctl", "status_bar", udid, "override", "--time", str(a.get("time") or "9:41"),
            "--batteryState", "charged", "--batteryLevel", "100", "--wifiBars", "3", "--cellularBars", "4",
        ]
        return {"ok": _run(argv, timeout=20).returncode == 0, "udid": udid}
    if subcmd == "location":
        coords = f"{a['lat']},{a['lon']}"
        return {"ok": _run(["xcrun", "simctl", "location", udid, "set", coords], timeout=20).returncode == 0, "udid": udid, "location": coords}
    return None


def _ui_simctl_app(subcmd: str, info: dict[str, Any], udid: str, bundle_id: str, a: dict[str, Any]) -> dict[str, Any]:
    if subcmd == "privacy":
        act, svc = str(a["action"]), str(a["service"])
        if act not in ("grant", "revoke", "reset"):
            raise ValueError("privacy action must be grant, revoke, or reset")
        p = _run(["xcrun", "simctl", "privacy", udid, act, svc, *([bundle_id] if bundle_id else [])], timeout=20)
        return {"ok": p.returncode == 0, "udid": udid, "action": act, "service": svc}
    if subcmd in ("push", "terminate"):
        if not bundle_id:
            raise ValueError(f"{subcmd} requires --bundle-id (or bundle_id in .greenlight.json)")
        argv = ["xcrun", "simctl", subcmd, udid, bundle_id, *([str(a["payload"])] if subcmd == "push" else [])]
        return {"ok": _run(argv, timeout=20).returncode == 0, "udid": udid, "bundle_id": bundle_id}
    if subcmd == "logs":
        proc = str(a.get("process") or info.get("scheme") or "")
        argv = ["xcrun", "simctl", "spawn", udid, "log", "show", "--style", "compact", "--last", str(a.get("last") or "2m")]
        if proc:
            argv.extend(["--predicate", f'process == "{proc}"'])
        p = _run(argv, timeout=30)
        return {"ok": p.returncode == 0, "udid": udid, "lines": p.stdout.splitlines()[-200:]}
    raise ValueError(f"unknown ui subcommand: {subcmd}")


def _serialize_ui_args(subcmd: str, a: dict[str, Any]) -> list[str]:
    extra = [subcmd]
    for k, v in a.items():
        if k == "out":
            continue
        flag = f"--{k.replace('_', '-')}"
        if isinstance(v, bool):
            if v:
                extra.append(flag)
        elif v is not None and v != "":
            extra.extend([flag, str(v)])
    return extra


def ui_action(
    subcmd: str,
    ws_path: str | Path = ".",
    args: dict[str, Any] | None = None,
    mac_host: str = "",
    *,
    sim: dict[str, Any] | None = None,
    info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Drive the worktree's cloned simulator via simctl or gl-sim AX helper."""
    a = args or {}
    if mac_host or sys.platform != "darwin":
        if remote := _maybe_delegate_mac("ui", ws_path, mac_host, _serialize_ui_args(subcmd, a)):
            return remote
    if subcmd == "ax-check":
        return _ui_ax_action(subcmd, "", a)
    root = Path(canonical_ws_path(ws_path))
    sim = ensure_simulator(root, info=info) if sim is None else sim
    udid = sim["udid"]
    if subcmd in ("tree", "tap", "type"):
        _run(["/usr/bin/open", "-g", "-a", "Simulator", "--args", "-CurrentDeviceUDID", udid], timeout=15)
        return _ui_ax_action(subcmd, str(sim.get("name") or ""), a)
    if (basic := _ui_simctl_basic(subcmd, root, udid, a)) is not None:
        return basic
    info = inspect_project(root) if info is None else info
    bundle_id = str(a.get("bundle_id") or info.get("bundle_id") or "")
    return _ui_simctl_app(subcmd, info, udid, bundle_id, a)


def render_evidence_html(title: str, shots: list[dict[str, str]], meta: dict[str, Any], out_path: Path) -> Path:
    """Write a standalone light/dark visual verification gallery HTML page for `greenlight.py verify --evidence`."""
    e = html.escape
    cards = []
    for s in shots:
        rel = os.path.relpath(s["path"], out_path.parent) if os.path.isabs(s["path"]) else s["path"]
        cards.append(
            f"<figure><img src='{e(rel)}' alt='{e(s['label'])}'><figcaption>"
            f"<strong>{e(s['label'])}</strong><span>{e(s.get('variant', ''))}</span></figcaption></figure>"
        )
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(meta.get("ts") or time.time()))
    subtitle = f"{when} · {meta.get('device', '')} · {meta.get('scheme', '')}"
    page = f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{e(title)}</title><style>
:root{{--bg:#f9f9f9;--fg:#1e1e1e;--mut:#636363;--line:#dadada;--card:#fff}}
@media (prefers-color-scheme:dark){{:root{{--bg:#1e1e1e;--fg:#eeeeee;--mut:#bebebe;--line:#494949;--card:#282828}}}}
body{{margin:0;padding:24px;background:var(--bg);color:var(--fg);font:13px/1.5 -apple-system,system-ui,sans-serif}}
main{{max-width:1100px;margin:auto}}h1{{margin:0 0 4px;font-size:18px}}.meta{{color:var(--mut);margin-bottom:18px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px}}
figure{{margin:0;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}}
img{{width:100%;height:auto;border-radius:6px;display:block;border:1px solid var(--line)}}
figcaption{{display:flex;justify-content:space-between;margin-top:8px;font-size:12px;color:var(--mut)}}
figcaption strong{{color:var(--fg)}}
</style></head><body><main>
<h1>{e(title)}</h1><div class=meta>{e(subtitle)}</div>
<div class=grid>{''.join(cards)}</div>
</main></body></html>"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page)
    return out_path


def snap_matrix(
    ws_path: str | Path = ".",
    variants: list[str] | None = None,
    name: str = "screen",
    out_dir: str | Path | None = None,
    status_bar: bool = True,
    mac_host: str = "",
) -> dict[str, Any]:
    """Capture screenshots across appearance variants (default light + dark) and emit an HTML evidence gallery."""
    chosen = [v.strip().lower() for v in (variants or ["light", "dark"]) if v.strip()]
    extra = [
        "--variants", ",".join(chosen),
        "--name", name,
        *(["--no-status-bar"] if not status_bar else []),
    ]
    if remote := _maybe_delegate_mac("snap", ws_path, mac_host, extra):
        if remote.get("ok") and out_dir is None:
            import hook_relay  # noqa: PLC0415

            hook_relay.artifact_ready(ws_path)
        return remote
    root = Path(ws_path).resolve()
    info = inspect_project(root)
    sim = ensure_simulator(root, info=info)
    boot_simulator(sim["udid"])
    dest = Path(out_dir).expanduser().resolve() if out_dir else verify_ios_dir(root)
    dest.mkdir(parents=True, exist_ok=True)
    if status_bar:
        ui_action("status-bar", root, {}, sim=sim, info=info)
    shots: list[dict[str, str]] = []
    for variant in chosen:
        safe_var = re.sub(r"[^A-Za-z0-9._-]+", "-", variant).strip(".-") or "default"
        if safe_var in ("light", "dark"):
            ui_action("appearance", root, {"mode": safe_var}, sim=sim, info=info)
            time.sleep(0.3)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-") or "screen"
        shot_path = (dest / f"{safe_name}-{safe_var}.png").resolve()
        if not shot_path.is_relative_to(dest.resolve()):
            raise ValueError(f"unsafe screenshot path for variant {variant!r}")
        res = ui_action("screenshot", root, {"out": str(shot_path)}, sim=sim, info=info)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or f"screenshot failed for {safe_var}", "shots": shots}
        shots.append({"label": f"{name} ({safe_var})", "variant": safe_var, "path": str(shot_path)})
    html_path = render_evidence_html(
        f"iOS Visual Evidence: {info['scheme']}",
        shots,
        {"ts": int(time.time()), "device": info["device"], "scheme": info["scheme"]},
        dest / "evidence.html",
    )
    if out_dir is None:
        import hook_relay  # noqa: PLC0415

        hook_relay.artifact_ready(root)
    return {"ok": True, "udid": sim["udid"], "shots": shots, "evidence": str(html_path)}


# ---- Crash report extraction


def _parse_ips_file(path: Path, *, target_bid: str = "", target_proc: str = "") -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            first = fh.readline()
            if not first:
                return None
            header = json.loads(first)
            if not isinstance(header, dict):
                return None
            hdr_bid = str(header.get("bundleID") or "")
            hdr_app = str(header.get("app_name") or "")
            if target_bid and hdr_bid and hdr_bid != target_bid:
                return None
            if not target_bid and target_proc and hdr_app and hdr_app.lower() != target_proc.lower():
                return None
            rest = fh.read()
    except (OSError, ValueError):
        return None
    if not rest:
        return None
    try:
        body = json.loads(rest)
    except ValueError:
        return None
    exc = body.get("exception") or {}
    fault = body.get("faultingThread")
    threads = body.get("threads") or []
    frames: list[str] = []
    if isinstance(fault, int) and 0 <= fault < len(threads):
        for fr in (threads[fault].get("frames") or [])[:12]:
            sym = fr.get("symbol") or f"+{fr.get('imageOffset', 0)}"
            frames.append(f"img[{fr.get('imageIndex', '?')}]:{sym}")
    return {
        "file": path.name,
        "app_name": str(header.get("app_name") or body.get("procName") or ""),
        "bundle_id": str(header.get("bundleID") or (body.get("bundleInfo") or {}).get("CFBundleIdentifier") or ""),
        "timestamp": str(header.get("timestamp") or ""),
        "exception": str(exc.get("type") or ""),
        "signal": str(exc.get("signal") or ""),
        "frames": frames,
    }


def find_crashes(ws_path: str | Path = ".", bundle_id: str = "", since_mins: int = 60, mac_host: str = "") -> dict[str, Any]:
    """Find recent .ips crash reports matching this iOS workspace's bundle ID (strict when set, else scheme)."""
    if mac_host or sys.platform != "darwin":
        cfg = load_ios_config(ws_path)
        host = mac_host.strip() or str(cfg.get("mac_host") or "").strip()
        if host:
            extra = [*(["--bundle-id", bundle_id] if bundle_id else []), "--since-mins", str(since_mins)]
            if remote := _maybe_delegate_mac("crashes", ws_path, host, extra):
                return remote
    target_bid = bundle_id.strip()
    target_proc = ""
    if not target_bid:
        root = Path(canonical_ws_path(ws_path))
        info = inspect_project(root)
        target_bid = str(info.get("bundle_id") or "")
        target_proc = str(info.get("scheme") or "")
    cdir = crash_reports_dir()
    cutoff = time.time() - max(1, since_mins) * 60
    matches: list[dict[str, Any]] = []
    if cdir.is_dir():
        recent: list[tuple[float, Path]] = []
        with contextlib.suppress(OSError), os.scandir(cdir) as it:
            for ent in it:
                if not ent.name.endswith(".ips"):
                    continue
                with contextlib.suppress(OSError):
                    mt = ent.stat().st_mtime
                    if mt >= cutoff:
                        recent.append((mt, Path(ent.path)))
        recent.sort(key=lambda x: x[0], reverse=True)
        for _, p in recent:
            parsed = _parse_ips_file(p, target_bid=target_bid, target_proc=target_proc)
            if not parsed:
                continue
            matched = parsed["bundle_id"] == target_bid if target_bid else bool(target_proc and parsed["app_name"].lower() == target_proc.lower())
            if matched:
                matches.append(parsed)
    return {"ok": True, "bundle_id": target_bid, "count": len(matches), "crashes": matches[:20]}


# ---- Physical device discovery & deploy (`xcrun devicectl`)


def list_devices(mac_host: str = "", ws_path: str | Path = ".") -> dict[str, Any]:
    """List paired physical iOS devices via `xcrun devicectl`."""
    if remote := _maybe_delegate_mac("device", ws_path, mac_host, ["list"]):
        return remote
    out_file = logs_dir() / f"devicectl-{os.getpid()}.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        p = _run(["xcrun", "devicectl", "list", "devices", "--json-output", str(out_file)], timeout=30)
        if p.returncode != 0:
            return {"ok": False, "error": (p.stderr or p.stdout).strip()[:300], "devices": []}
        doc = _load_json(out_file, {})
    finally:
        out_file.unlink(missing_ok=True)
    raw = (doc.get("result") or {}).get("devices") or []
    devices = []
    for d in raw:
        hw = d.get("hardwareProperties") or {}
        if hw.get("platform") not in ("iOS", "iPadOS", None):
            continue
        dp = d.get("deviceProperties") or {}
        conn = d.get("connectionProperties") or {}
        devices.append({
            "id": str(d.get("identifier") or ""),
            "udid": str(hw.get("udid") or ""),
            "name": str(dp.get("name") or ""),
            "model": str(hw.get("marketingName") or hw.get("productType") or ""),
            "os": str(dp.get("osVersionNumber") or ""),
            "transport": str(conn.get("transportType") or ""),
            "state": str(conn.get("tunnelState") or ""),
        })
    return {"ok": True, "devices": devices}


def deploy_device(
    ws_path: str | Path = ".",
    device_id: str = "",
    scheme: str = "",
    bundle_suffix: str = "",
    mac_host: str = "",
) -> dict[str, Any]:
    """Build for physical iOS device and install+launch via `xcrun devicectl`."""
    extra = [
        "deploy",
        *(["--device", device_id] if device_id else []),
        *(["--scheme", scheme] if scheme else []),
        *(["--bundle-suffix", bundle_suffix] if bundle_suffix else []),
    ]
    if remote := _maybe_delegate_mac("device", ws_path, mac_host, extra):
        return remote
    root = Path(canonical_ws_path(ws_path))
    info = inspect_project(root)
    chosen_scheme = scheme.strip() or str(info["scheme"])
    target_id = device_id.strip()
    hw_udid = ""
    found = list_devices(ws_path=root)
    if not target_id:
        if not found.get("ok") or not found.get("devices"):
            return {"ok": False, "error": found.get("error") or "No physical iOS device paired/connected."}
        target_id = found["devices"][0]["id"]
        hw_udid = found["devices"][0].get("udid") or ""
    else:
        hit = next((d for d in (found.get("devices") or []) if target_id in (d.get("id"), d.get("udid"))), None)
        hw_udid = (hit or {}).get("udid") or ""
    argv = ["xcodebuild"]
    if info.get("workspace"):
        argv.extend(["-workspace", str(info["workspace"])])
    elif info.get("project"):
        argv.extend(["-project", str(info["project"])])
    dest_spec = f"id={hw_udid}" if hw_udid else "generic/platform=iOS"
    argv.extend([
        "-scheme", chosen_scheme,
        "-configuration", "Debug",
        "-destination", dest_spec,
        "-derivedDataPath", str(info["derived_data"]),
        "-clonedSourcePackagesDirPath", str(info["spm_cache"]),
        "-allowProvisioningUpdates",
    ])
    if bundle_suffix:
        if not _BUNDLE_SUFFIX_RE.fullmatch(bundle_suffix):
            raise ValueError(f"invalid bundle suffix: {bundle_suffix!r}")
        base_bid = str(info.get("bundle_id") or "")
        if base_bid:
            argv.append(f"PRODUCT_BUNDLE_IDENTIFIER={base_bid}.{bundle_suffix}")
    argv.append("build")
    p = _run(argv, cwd=root, timeout=900)
    if p.returncode != 0:
        return {"ok": False, "rc": p.returncode, **parse_xcodebuild_output(p.stdout + "\n" + p.stderr)}
    products = Path(info["derived_data"]) / "Build" / "Products"
    apps = sorted(products.glob("*iphoneos/*.app"), key=lambda x: x.stat().st_mtime, reverse=True) if products.is_dir() else []
    if not apps:
        return {"ok": False, "error": "built device .app not found under Build/Products/*iphoneos"}
    app_path = apps[0]
    bid = _bundle_id_from_app(app_path) or str(info.get("bundle_id") or "")
    inst = _run(["xcrun", "devicectl", "device", "install", "app", "--device", target_id, str(app_path)], timeout=120)
    if inst.returncode != 0:
        return {"ok": False, "error": f"devicectl install failed: {(inst.stderr or inst.stdout).strip()[:300]}"}
    launch = _run(["xcrun", "devicectl", "device", "process", "launch", "--device", target_id, bid], timeout=60)
    return {
        "ok": launch.returncode == 0,
        "device_id": target_id,
        "app_path": str(app_path),
        "bundle_id": bid,
        **({} if launch.returncode == 0 else {"error": (launch.stderr or launch.stdout).strip()[:300]}),
    }


# ---- CLI


def _add_ui_device_parsers(sub: Any) -> None:
    p_ui = sub.add_parser("ui")
    p_ui.add_argument("subcmd", choices=("screenshot", "open-url", "push", "appearance", "status-bar", "privacy", "location", "terminate", "logs", "ax-check", "tree", "tap", "type"))
    for flag, default in (
        ("--cwd", "."), ("--out", ""), ("--url", ""), ("--mode", ""), ("--time", "9:41"), ("--action", ""),
        ("--service", ""), ("--lat", ""), ("--lon", ""), ("--payload", ""), ("--bundle-id", ""), ("--last", "2m"),
        ("--process", ""), ("--id", ""), ("--label", ""), ("--text", ""), ("--max-depth", "10"), ("--mac", ""),
    ):
        p_ui.add_argument(flag, default=default)
    p_ui.add_argument("--clear", action="store_true")
    p_ui.add_argument("--json", action="store_true")

    p_snap = sub.add_parser("snap")
    for flag, default in (("--cwd", "."), ("--variants", "light,dark"), ("--name", "screen"), ("--mac", "")):
        p_snap.add_argument(flag, default=default)
    p_snap.add_argument("--out", default=None)
    p_snap.add_argument("--no-status-bar", action="store_true")
    p_snap.add_argument("--json", action="store_true")

    p_cr = sub.add_parser("crashes")
    p_cr.add_argument("--cwd", default=".")
    p_cr.add_argument("--bundle-id", default="")
    p_cr.add_argument("--since-mins", type=int, default=60)
    p_cr.add_argument("--json", action="store_true")

    p_dev = sub.add_parser("device")
    p_dev.add_argument("action", choices=("list", "deploy"))
    for flag, default in (("--cwd", "."), ("--device", ""), ("--scheme", ""), ("--bundle-suffix", ""), ("--mac", "")):
        p_dev.add_argument(flag, default=default)
    p_dev.add_argument("--json", action="store_true")

    p_cln = sub.add_parser("cleanup")
    p_cln.add_argument("path", nargs="?", default=".")
    p_cln.add_argument("--prune", action="store_true")
    p_cln.add_argument("--json", action="store_true")


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ios.py", description="Greenlight native Swift iOS workbench")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--cwd", default=".")
    p_doc.add_argument("--json", action="store_true")

    p_ins = sub.add_parser("inspect")
    p_ins.add_argument("path", nargs="?", default=".")
    p_ins.add_argument("--json", action="store_true")

    p_new = sub.add_parser("new")
    p_new.add_argument("app_name")
    p_new.add_argument("--dir", dest="dest_dir", default=None)
    p_new.add_argument("--bundle-id", default="")
    p_new.add_argument("--min-ios", default=DEFAULT_MIN_IOS)
    p_new.add_argument("--platform", choices=("ios", "macos", "multiplatform"), default="ios")
    p_new.add_argument("--git", action="store_true")
    p_new.add_argument("--register", action="store_true")
    p_new.add_argument("--json", action="store_true")

    p_boot = sub.add_parser("bootstrap")
    p_boot.add_argument("path", nargs="?", default=".")
    p_boot.add_argument("--force", action="store_true")
    p_boot.add_argument("--json", action="store_true")

    p_sim = sub.add_parser("sim")
    p_sim.add_argument("action", choices=("ensure", "list", "boot", "shutdown", "erase", "delete", "env", "prune"))
    p_sim.add_argument("--cwd", default=".")
    p_sim.add_argument("--device", default="")
    p_sim.add_argument("--mac", default="")
    p_sim.add_argument("--cold", action="store_true", help="allow for a simulator's slow first boot")
    p_sim.add_argument("--json", action="store_true")

    for name, extra in (
        ("build", (("--device", ""), ("--configuration", "Debug"))),
        ("build-for-testing", (("--configuration", "Debug"), ("--derived-data", ""))),
        ("test", (("--device", ""), ("--test-plan", ""), ("--only", ""), ("--skip", ""), ("--xctestrun", ""))),
        ("run", (("--device", ""),)),
    ):
        p = sub.add_parser(name)
        for flag, default in (("--cwd", "."), ("--scheme", ""), ("--mac", ""), *extra):
            p.add_argument(flag, default=default)
        if name == "run":
            p.add_argument("--launch-arg", action="append", default=[])
        if name == "test":
            p.add_argument("--each-test-secs", type=int, default=0)
            p.add_argument("--suite-secs", type=int, default=SUITE_SECS)
            p.add_argument("--workers", type=int, default=1)
            p.add_argument("--cold", action="store_true", help="allow for a simulator's slow first boot")
        p.add_argument("--json", action="store_true")

    _add_ui_device_parsers(sub)
    return ap


def _dispatch(a: argparse.Namespace) -> dict[str, Any]:
    ui_keys = ("out", "url", "mode", "clear", "time", "action", "service", "lat", "lon", "payload", "bundle_id", "last", "process", "id", "label", "text", "max_depth")
    handlers = {
        "doctor": lambda: doctor(a.cwd),
        "inspect": lambda: inspect_project(a.path),
        "new": lambda: scaffold_app(a.app_name, a.dest_dir, a.bundle_id, a.min_ios, a.git, a.register, platform=a.platform),
        "bootstrap": lambda: bootstrap_worktree(a.path, force=a.force),
        "sim": lambda: sim_action(a.action, a.cwd, device=a.device, mac_host=a.mac, cold=a.cold),
        "build": lambda: build_app(a.cwd, scheme=a.scheme, device=a.device, configuration=a.configuration, mac_host=a.mac),
        "build-for-testing": lambda: build_for_testing(a.cwd, scheme=a.scheme, configuration=a.configuration, derived_data=a.derived_data, mac_host=a.mac),
        "test": lambda: test_app(a.cwd, scheme=a.scheme, device=a.device, test_plan=a.test_plan, only=a.only, skip=a.skip, mac_host=a.mac, each_test_secs=a.each_test_secs, suite_secs=a.suite_secs, workers=a.workers, cold=a.cold, xctestrun=a.xctestrun),
        "run": lambda: run_app(a.cwd, scheme=a.scheme, device=a.device, launch_args=a.launch_arg, mac_host=a.mac),
        "ui": lambda: ui_action(a.subcmd, a.cwd, {k: getattr(a, k) for k in ui_keys}, mac_host=a.mac),
        "snap": lambda: snap_matrix(a.cwd, variants=a.variants.split(","), name=a.name, out_dir=a.out, status_bar=not a.no_status_bar, mac_host=a.mac),
        "crashes": lambda: find_crashes(a.cwd, bundle_id=a.bundle_id, since_mins=a.since_mins),
        "device": lambda: list_devices(mac_host=a.mac, ws_path=a.cwd) if a.action == "list" else deploy_device(a.cwd, device_id=a.device, scheme=a.scheme, bundle_suffix=a.bundle_suffix, mac_host=a.mac),
        "cleanup": lambda: prune_orphans() if a.prune else cleanup_workspace(a.path),
    }
    return handlers[a.cmd]()


def _print_human(cmd: str, res: dict[str, Any]) -> None:
    if cmd == "sim" and "env" in res:
        for k, v in sorted(res["env"].items()):
            print(f"export {k}={v}")
        return
    if cmd in ("build", "build-for-testing"):
        status = "ok" if res.get("ok") else "FAIL"
        print(f"{status}: {cmd} {res.get('scheme', '')} in {res.get('secs', 0)}s ({res.get('error_count', 0)} errors, {res.get('warning_count', 0)} warnings)")
        for err in res.get("errors") or []:
            loc = f"{err['file']}:{err['line']}: " if err.get("file") else ""
            print(f"  error: {loc}{err['message']}")
        return
    if cmd == "test":
        tests = res.get("tests") or {}
        status = "ok" if res.get("ok") else "FAIL"
        print(f"{status}: test {res.get('scheme', '')} in {res.get('secs', 0)}s ({tests.get('passed', 0)} passed, {tests.get('failed', 0)} failed)")
        if res.get("error"):
            print(f"  error: {res['error']}")
        for f in tests.get("failures") or []:
            print(f"  fail: {f.get('test') or f.get('file')}: {f.get('message')}")
        return
    print(json.dumps(res, indent=2))


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    a = ap.parse_args(argv)
    try:
        res = _dispatch(a)
    except (RuntimeError, ValueError, OSError) as e:
        err = {"ok": False, "error": str(e)}
        print(json.dumps(err, indent=2) if a.json else f"ios: {e}", file=sys.stderr if not a.json else sys.stdout)
        return 1
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        _print_human(a.cmd, res)
    return 0 if res.get("ok", True) is not False else 1


if __name__ == "__main__":
    diag.install("ios")
    sys.exit(main())
