#!/usr/bin/env python3
"""Remote Mac bridge for Greenlight iOS and macOS commands: sync a Linux worktree to a Mac over SSH and run scripts there.

    ios_bridge.py status <mac_host> [--json]                  check SSH reachability, remote greenlight path, and Mac Xcode
    ios_bridge.py sync <mac_host> [PATH] [--json]             sync worktree files to ~/.greenlight-ios/mirrors/<slug> on Mac
    ios_bridge.py exec [--script S] <mac_host> [PATH] -- ...  sync, run ios.py/macos_app.py on Mac, and pull back artifacts

Stdlib only. Uses SSH ControlMaster multiplexing (under $GREENLIGHT_HOME/ios/ssh) and prefers rsync with an atomic tar-over-SSH fallback.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gl import ssh_util, state_io  # noqa: E402
import diag  # noqa: E402
import ios  # noqa: E402
import trust  # noqa: E402
import tryout  # noqa: E402

_HOST_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}\Z")
REMOTE_MIRROR_BASE = "~/.greenlight-ios/mirrors"
DEFAULT_REMOTE_CODE = "~/.claude/skills/greenlight"
REMOTE_PATH_EXPORT = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH; '
SYNC_EXCLUDES = (".git", "DerivedData", ".build", "Pods", "node_modules", ".swiftpm", "Carthage", "*.xcresult", ".DS_Store")
_ALLOWED_SCRIPTS = frozenset({"ios.py", "macos_app.py"})
_POSITIONAL_PATH_CMDS = frozenset({"inspect", "bootstrap", "cleanup", "stop", "audit-entitlements"})
_NO_CWD_CMDS = frozenset({"verify-release", "new"})
_NO_SYNC_CMDS = frozenset({"doctor", "crashes", "verify-release", "cleanup", "stop"})


def validate_host(mac_host: str) -> str:
    return ssh_util.validate_host(mac_host, context="iOS Mac bridge")


def _ssh_dir() -> Path:
    d = ios.ios_root() / "ssh"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def _control_path(mac_host: str) -> Path:
    return ssh_util.control_path(_ssh_dir(), "ios", mac_host)


@contextlib.contextmanager
def _sync_lock(ws_path: str | Path):
    lock_file = _ssh_dir() / f"sync-{ios.workspace_slug(ws_path)}.lock"
    with state_io.file_lock(lock_file):
        yield


def _ssh_base(mac_host: str) -> list[str]:
    host = validate_host(mac_host)
    return ssh_util.ssh_base(host, control_sock=_control_path(host), context="iOS Mac bridge")


def _ssh_run(
    mac_host: str,
    remote_cmd: str,
    timeout: int = 300,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return ssh_util.ssh_run(
        mac_host,
        remote_cmd,
        control_sock=_control_path(validate_host(mac_host)),
        timeout=timeout,
        input_bytes=input_bytes,
        context="iOS Mac bridge",
    )


def _remote_shell_path(path_expr: str) -> str:
    return ssh_util.remote_shell_path(path_expr)


def remote_code_dir(ws_path: str | Path = ".", script: str = "ios.py") -> str:
    if env_code := os.environ.get("GREENLIGHT_IOS_MAC_CODE", "").strip():
        return env_code
    if script == "macos_app.py":
        import macos_app

        cfg = macos_app.load_macos_config(ws_path)
    else:
        cfg = ios.load_ios_config(ws_path)
    return str(cfg.get("mac_code") or DEFAULT_REMOTE_CODE).strip()


def _approved_bridge_config(ws_path: Path) -> dict[str, dict[str, str]]:
    """Extract allowlisted build/run keys from the originating checkout's approved main repo config."""
    trust_root = trust.section_trust_root(ws_path, ios._git_main_checkout(ws_path))
    if trust_root is None:
        return {}
    snap, ok = trust.trusted(trust_root)
    if not (snap and ok):
        return {}
    out: dict[str, dict[str, str]] = {}
    for sec in ("ios", "macos"):
        raw = snap["config"].get(sec)
        if isinstance(raw, dict):
            clean = {k: v.strip() for k, v in raw.items() if k in ios._BRIDGE_SAFE_KEYS and isinstance(v, str) and v.strip()}
            if clean:
                out[sec] = clean
    return out


def mirror_path_expr(ws_path: str | Path) -> str:
    return f"{REMOTE_MIRROR_BASE}/{ios.workspace_slug(ws_path)}"


_tar_bytes = tryout._tar_bytes


def _collect_sync_files(root: Path) -> list[Path]:
    return tryout._collect_sync_files(root, SYNC_EXCLUDES)


def sync_to_mac(mac_host: str, ws_path: str | Path = ".") -> dict[str, Any]:
    """Sync `ws_path` to the Mac's mirror directory using rsync (preferred) or atomic tar-over-SSH."""
    host = validate_host(mac_host)
    root = Path(ios.canonical_ws_path(ws_path))
    if not root.is_dir():
        raise RuntimeError(f"worktree directory does not exist: {root}")
    mirror = mirror_path_expr(root)
    mirror_sh = _remote_shell_path(mirror)
    t0 = time.monotonic()
    with _sync_lock(root), diag.span("ios_bridge", op="sync"):
        mk = _ssh_run(host, f"mkdir -p {mirror_sh} && cd {mirror_sh} && pwd", timeout=30)
        lines = mk.stdout.decode(errors="replace").strip().splitlines()
        if mk.returncode != 0 or not lines:
            return {"ok": False, "error": (mk.stderr or mk.stdout).decode(errors="replace").strip()[:300] or "failed to create remote mirror"}
        resolved_remote = lines[-1]
        if shutil.which("rsync"):
            sock = _control_path(host)
            ssh_cmd = f"ssh -o BatchMode=yes -o ConnectTimeout=10 -o ControlMaster=auto -o ControlPersist=120 -o ControlPath={shlex.quote(str(sock))}"
            argv = ["rsync", "-az", "--delete", "--protect-args", "-e", ssh_cmd]
            for ex in SYNC_EXCLUDES:
                argv.extend(["--exclude", ex])
            argv.extend([f"{root}/", f"{host}:{resolved_remote}/"])
            p = ios._run(argv, timeout=300)
            if p.returncode == 0:
                return {"ok": True, "method": "rsync", "remote_path": resolved_remote, "secs": round(time.monotonic() - t0, 2)}
        files = _collect_sync_files(root)
        payload = _tar_bytes(root, files)
        stage_sh = _remote_shell_path(f"{mirror}.stage.{os.getpid()}")
        old_sh = _remote_shell_path(f"{mirror}.old.{os.getpid()}")
        unpack_cmd = (
            f"rm -rf {stage_sh} {old_sh} && mkdir -p {stage_sh} && tar -xzf - -C {stage_sh} "
            f"&& (mv {mirror_sh} {old_sh} 2>/dev/null || true) && mv {stage_sh} {mirror_sh} && rm -rf {old_sh}"
        )
        unpack = _ssh_run(host, unpack_cmd, timeout=300, input_bytes=payload)
        if unpack.returncode != 0:
            return {"ok": False, "error": (unpack.stderr or unpack.stdout).decode(errors="replace").strip()[:300]}
        return {"ok": True, "method": "tar", "files": len(files), "remote_path": resolved_remote, "secs": round(time.monotonic() - t0, 2)}


def _pull_file(mac_host: str, remote_path: str, local_path: Path) -> bool:
    if not remote_path or not remote_path.startswith("/"):
        return False
    p = _ssh_run(mac_host, f"cat -- {shlex.quote(remote_path)}", timeout=60)
    if p.returncode != 0:
        return False
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(p.stdout)
    return True




def _pull_files_batch(mac_host: str, pairs: list[tuple[str, Path]]) -> dict[str, bool]:
    """Pull multiple remote files in a single SSH tar round-trip (falls back per-file if tar fails)."""
    valid = [(rp, lp) for rp, lp in pairs if rp and rp.startswith("/")]
    if len(valid) <= 1:
        return {rp: _pull_file(mac_host, rp, lp) for rp, lp in valid}
    by_dir: dict[str, list[tuple[str, Path]]] = {}
    for rp, lp in valid:
        by_dir.setdefault(os.path.dirname(rp), []).append((rp, lp))
    if len(by_dir) != 1:
        return {rp: _pull_file(mac_host, rp, lp) for rp, lp in valid}
    parent_dir, items = next(iter(by_dir.items()))
    names = [os.path.basename(rp) for rp, _ in items]
    cmd = f"tar -C {shlex.quote(parent_dir)} -chf - -- " + " ".join(shlex.quote(n) for n in names)
    p = _ssh_run(mac_host, cmd, timeout=90)
    if p.returncode != 0 or not p.stdout:
        return {rp: _pull_file(mac_host, rp, lp) for rp, lp in valid}
    by_name = {os.path.basename(rp): (rp, lp) for rp, lp in items}
    ok_map: dict[str, bool] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(p.stdout), mode="r:") as tf:
            for member in tf.getmembers():
                base = os.path.basename(member.name)
                if not member.isfile() or base not in by_name:
                    continue
                rp, lp = by_name[base]
                ef = tf.extractfile(member)
                if ef is not None:
                    with ef:
                        lp.parent.mkdir(parents=True, exist_ok=True)
                        lp.write_bytes(ef.read())
                    ok_map[rp] = True
    except (tarfile.TarError, OSError, EOFError):
        return {rp: _pull_file(mac_host, rp, lp) for rp, lp in valid}
    return {rp: ok_map.get(rp, False) for rp, _ in valid}


def _pull_result_artifacts(mac_host: str, ws_path: Path, res: dict[str, Any], script: str = "ios.py") -> dict[str, Any]:
    """Pull remote screenshots/evidence files back into the local verify/{ios,macos} dir and rewrite paths locally."""
    is_mac = script == "macos_app.py"
    if is_mac:
        import macos_app

        dest = macos_app.verify_macos_dir(ws_path)
    else:
        dest = ios.verify_ios_dir(ws_path)
    out = dict(res)
    if isinstance(out.get("shots"), list) and out["shots"]:
        valid_shots = [s for s in out["shots"] if isinstance(s, dict) and s.get("path")]
        pairs = [(str(s["path"]), dest / Path(str(s["path"])).name) for s in valid_shots]
        pulled_ok = _pull_files_batch(mac_host, pairs)
        pulled_shots: list[dict[str, str]] = [
            {**s, "path": str(local_img)}
            for s, (rp, local_img) in zip(valid_shots, pairs)
            if pulled_ok.get(rp)
        ]
        if not pulled_shots:
            return {**out, "ok": False, "error": f"failed to pull screenshots from {mac_host}"}
        out["shots"] = pulled_shots
        scheme = str(out.get("scheme") or "")
        device = "macOS Desktop" if is_mac else str(out.get("device") or "")
        if not scheme or not device:
            info = ios.inspect_project(ws_path)
            scheme = scheme or info["scheme"]
            device = device or info["device"]
        title = f"macOS Visual Evidence: {scheme}" if is_mac else f"iOS Visual Evidence: {scheme}"
        ev = ios.render_evidence_html(title, pulled_shots, {"ts": int(time.time()), "device": device, "scheme": scheme}, dest / "evidence.html")
        out["evidence"] = str(ev)
    elif isinstance(out.get("path"), str) and out["path"].endswith(".png"):
        local_img = dest / Path(out["path"]).name
        if not _pull_file(mac_host, out["path"], local_img):
            return {**out, "ok": False, "error": f"failed to pull screenshot from {mac_host}"}
        out["path"] = str(local_img)
    return out


def status(mac_host: str, ws_path: str | Path = ".", script: str = "ios.py") -> dict[str, Any]:
    """Check SSH reachability, Darwin platform, remote greenlight checkout, and remote doctor status."""
    if script not in _ALLOWED_SCRIPTS:
        raise ValueError(f"unsupported bridge script: {script!r}")
    host = validate_host(mac_host)
    code_sh = _remote_shell_path(remote_code_dir(ws_path, script=script))
    pin = "GREENLIGHT_MACOS_HOST=local " if script == "macos_app.py" else ""
    cmd = f"{REMOTE_PATH_EXPORT}uname -s && test -f {code_sh}/scripts/{script} && ({pin}python3 {code_sh}/scripts/{script} doctor --json || true)"
    with diag.span("ios_bridge", op="status"):
        p = _ssh_run(host, cmd, timeout=30)
    stdout = p.stdout.decode(errors="replace")
    stderr = p.stderr.decode(errors="replace")
    lines = stdout.splitlines()
    os_name = lines[0].strip() if lines else ""
    doc_raw = "\n".join(lines[1:]).strip()
    doc: dict[str, Any] = {}
    if doc_raw:
        with contextlib.suppress(ValueError):
            doc = json.loads(doc_raw)
    ok = p.returncode == 0 and os_name == "Darwin"
    return {
        "ok": ok,
        "host": host,
        "os": os_name,
        "xcode_ok": bool(doc.get("ok")) if doc else False,
        "doctor": doc or None,
        **({} if ok else {"error": (stderr or stdout).strip()[:300] or f"remote check failed (rc={p.returncode})"}),
    }


def _build_remote_cmd(
    code_sh: str,
    script: str,
    ios_args: list[str],
    cwd_sh: str,
    bridge_cfg: dict[str, dict[str, str]] | None = None,
) -> str:
    sub = ios_args[0] if ios_args else ""
    quoted = [shlex.quote(str(a)) for a in ios_args]
    if sub in _NO_CWD_CMDS:
        body = " ".join(quoted)
    elif sub in _POSITIONAL_PATH_CMDS:
        has_pos = any(not a.startswith("-") for a in ios_args[1:])
        body = " ".join(quoted if has_pos else [quoted[0], cwd_sh, *quoted[1:]])
    else:
        body = f"{' '.join(quoted)} --cwd {cwd_sh}"
    # The remote Mac runs it there: its own config's mac_host must not send it on again.
    pin = "GREENLIGHT_MACOS_HOST=local " if script == "macos_app.py" else ""
    if bridge_cfg is not None:
        pin += f"GREENLIGHT_BRIDGE_REPO_CONFIG={shlex.quote(json.dumps(bridge_cfg, separators=(',', ':')))} "
    return f"{REMOTE_PATH_EXPORT}{pin}python3 {code_sh}/scripts/{script} {body} --json"


def cleanup_mirror(mac_host: str, ws_path: str | Path) -> dict[str, Any]:
    """Remove a worktree's mirror directory on the remote Mac after remote cleanup."""
    host = validate_host(mac_host)
    mirror_sh = _remote_shell_path(mirror_path_expr(ws_path))
    p = _ssh_run(host, f"rm -rf {mirror_sh}", timeout=30)
    return {"ok": p.returncode == 0}


def run_remote(
    mac_host: str,
    ws_path: str | Path,
    ios_args: list[str],
    sync: bool = True,
    pull_artifacts: bool = True,
    script: str = "ios.py",
    secs: int = 1200,
) -> dict[str, Any]:
    """Sync worktree to Mac (if requested), execute `<script> <ios_args> --json`, and pull back visual artifacts."""
    if script not in _ALLOWED_SCRIPTS:
        raise ValueError(f"unsupported bridge script: {script!r}")
    host = validate_host(mac_host)
    root = Path(ios.canonical_ws_path(ws_path))
    sub = ios_args[0] if ios_args else ""
    should_sync = sync and sub not in _NO_SYNC_CMDS and ios_args[:2] != ["device", "list"] and ios_args[:2] != ["sim", "shutdown"]
    if should_sync:
        synced = sync_to_mac(host, root)
        if not synced.get("ok"):
            return {"ok": False, "error": f"sync to {host} failed: {synced.get('error', 'unknown')}", "bridge": host}
        remote_cwd = synced["remote_path"]
    else:
        remote_cwd = mirror_path_expr(root)
    code_sh = _remote_shell_path(remote_code_dir(root, script=script))
    cwd_sh = shlex.quote(remote_cwd) if remote_cwd.startswith("/") else _remote_shell_path(remote_cwd)
    cmd = _build_remote_cmd(code_sh, script, ios_args, cwd_sh, bridge_cfg=_approved_bridge_config(root))
    with diag.span("ios_bridge", op="exec"):
        p = _ssh_run(host, cmd, timeout=secs)
    raw = p.stdout.decode(errors="replace").strip()
    err = p.stderr.decode(errors="replace").strip()
    try:
        res = json.loads(raw) if raw else {"ok": False, "error": err[:300] or f"remote {script} exited {p.returncode}"}
    except ValueError:
        res = {"ok": False, "error": (err or raw)[:300] or f"remote {script} returned non-JSON output"}
    if not isinstance(res, dict):
        res = {"ok": False, "error": "unexpected remote response shape"}
    res["bridge"] = host
    if pull_artifacts and res.get("ok"):
        res = _pull_result_artifacts(host, root, res, script=script)
    return res


# ---- CLI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ios_bridge.py", description="Greenlight Linux <-> Mac SSH bridge for iOS/macOS builds")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status")
    p_st.add_argument("mac_host")
    p_st.add_argument("--cwd", default=".")
    p_st.add_argument("--script", choices=("ios.py", "macos_app.py"), default="ios.py")
    p_st.add_argument("--json", action="store_true")

    p_sy = sub.add_parser("sync")
    p_sy.add_argument("mac_host")
    p_sy.add_argument("path", nargs="?", default=".")
    p_sy.add_argument("--json", action="store_true")

    p_ex = sub.add_parser("exec")
    p_ex.add_argument("--no-sync", action="store_true")
    p_ex.add_argument("--script", choices=("ios.py", "macos_app.py"), default="ios.py")
    p_ex.add_argument("mac_host")
    p_ex.add_argument("path", nargs="?", default=".")
    p_ex.add_argument("ios_args", nargs=argparse.REMAINDER)

    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            res = status(a.mac_host, a.cwd, script=a.script)
        elif a.cmd == "sync":
            res = sync_to_mac(a.mac_host, a.path)
        else:
            extra = list(a.ios_args[1:] if a.ios_args[:1] == ["--"] else a.ios_args)
            if not extra:
                raise ValueError("exec requires script arguments after `--`")
            res = run_remote(a.mac_host, a.path, extra, sync=not a.no_sync, script=a.script)
    except (ValueError, RuntimeError, OSError) as e:
        res = {"ok": False, "error": str(e)}
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok", True) is not False else 1


if __name__ == "__main__":
    diag.install("ios_bridge")
    sys.exit(main())
