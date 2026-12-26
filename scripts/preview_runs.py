"""Durable Basement verification runs. Only the detached worker writes its run's result."""
from __future__ import annotations

import fcntl
import inspect
import json
import re
import shlex
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag
import ios
import ios_bridge
from _gl import capture_job
import macos_app
import web_env


def _root(path: str) -> Path:
    return ios.gl_home() / "verify" / "runs" / ios.workspace_slug(ios.canonical_ws_path(path))


def _read(folder: Path) -> dict:
    return json.loads((folder / "state.json").read_text())


def _phase(folder: Path, run: dict, phase: str, **fields) -> None:
    run.update(fields, phase=phase)
    with (folder / "log").open("a") as log:
        print(phase, fields.get("target", ""), fields.get("error", ""), file=log)
    ios._save_json_atomic(folder / "state.json", run)


def _host(path: str, platform: str) -> str:
    if platform == "macos":
        return macos_app.resolve_mac_host(path)
    if platform == "ios" and sys.platform != "darwin":
        return ios.load_ios_config(path).get("mac_host", "")
    return ""


def _spawn(path: str, folder: Path, lease: int) -> None:
    with (folder / "log").open("a") as log:
        subprocess.Popen([sys.executable, "-u", __file__, path, folder.name], pass_fds=(lease,),
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)


def _launch(path: str, root: Path, platform: str, target: str, lease: int, previous: list[str]) -> dict:
    rid = uuid.uuid4().hex
    folder = root / rid
    folder.mkdir()
    host = _host(path, platform)
    run = dict(id=rid, platform=platform, action="Verify routes" if platform == "web" else "Capture",
               host=host or socket.gethostname(), remote=bool(host), target=target, active=True, revision=web_env._web_revision(path))
    _phase(folder, run, "Starting")
    ios._save_json_atomic(root / "index", [rid, *previous[:9]])
    _spawn(path, folder, lease)
    return run


def _detail(folder: Path, action: str) -> dict:
    if action == "log":
        with (folder / "log").open("rb") as stream:
            stream.seek(max(0, (folder / "log").stat().st_size - 32000))
            return {"detail": stream.read().decode(errors="replace"), "detail_id": folder.name}
    result = json.loads((folder / "result.json").read_text())
    summary = result["verification"].get("error") or result.get("summary") or result["verification"]["phase"]
    return {"detail": str(summary)[:1000], "detail_id": folder.name, "screenshots": result.get("screenshots", []),
            "evidence": result.get("evidence"), "report": json.dumps(result, indent=2)[:32000]}


def _recover(path: str, folder: Path, current: dict, lease: int) -> bool:
    if current.get("remote_path"):
        # The Mac owns this ID already. Reattach without syncing or allocating another run.
        _spawn(path, folder, lease)
        return True
    error = "Worker exited without a result"
    if current.get("temporary_session"):
        (folder / "cancel").touch()
        cleanup: dict = {}
        _cleanup(path, {"session": current["temporary_session"]}, cleanup)
        if cleanup.get("cleanup_error"):
            error += " · " + cleanup["cleanup_error"]
    _phase(folder, current, "Interrupted", active=False, error=error)
    return False


def request(path: str, action: str, platform: str, target: str, rid: str = "") -> dict:
    """Serialize admission across windows. The worker inherits the lease, never a client connection."""
    path = ios.canonical_ws_path(path)
    root = _root(path)
    root.mkdir(parents=True, exist_ok=True)
    with (root / "lock").open("a") as lock, (root / "lease").open("a") as lease:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ids = json.loads((root / "index").read_text()) if (root / "index").exists() else []
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            live = False
        except BlockingIOError:
            live = True
        current = _read(root / ids[0]) if ids else {}
        if action in ("snap", "verify") and live and not current.get("active"):
            # The final state is durable before the interpreter releases its inherited lease.
            fcntl.flock(lease, fcntl.LOCK_EX)
            live = False
        if current.get("active") and not live:
            live = _recover(path, root / ids[0], current, lease.fileno())
        if action in ("snap", "verify") and live and platform != "web":
            host = _host(path, platform) or socket.gethostname()
            if (current["platform"], current["host"], current["target"]) != (platform, host, target):
                return {"ok": False, "error": "Another target is being verified", "run": current}
        if action in ("snap", "verify") and not live:
            current = _launch(path, root, platform, target, lease.fileno(), ids)
            ids = [current["id"], *ids[:9]]
        if action == "cancel" and current.get("active") and current["id"] == rid and current["phase"] != "Stopping temporary preview":
            (root / rid / "cancel").touch()
        if current.get("active") and (root / current["id"] / "cancel").exists():
            current["canceling"] = True
        out: dict = {"run": current or None, "history": [_read(root / i) for i in ids[1:]]}
        if action in ("log", "result", "status") and rid in ids and re.fullmatch("[a-f0-9]{32}", rid):
            out.update(_detail(root / rid, "result" if action == "result" else "log"))
        return out


def _web(path: str, folder: Path, run: dict) -> dict:
    if (folder / "cancel").exists():
        return {"ok": False, "canceled": True}
    service = web_env.start(path, wait=False)
    if not service.get("ok"):
        return service
    result: dict = {}
    cancel = folder / "cancel"
    try:
        url = service["url"]
        _phase(folder, run, "Waiting for preview", target=url,
               temporary_session=None if service.get("already_running") else service["session"])
        health = web_env.wait_healthy(url, web_env.inspect_project(path)["ready_timeout"],
                                     alive=lambda: not cancel.exists() and web_env._pane_alive(service["pane_id"]))
        if cancel.exists():
            result = {"ok": False, "canceled": True}
            return result
        if not health["ok"]:
            result = web_env.explain(health, path, url)
            return result
        _phase(folder, run, "Checking routes")
        result = web_env.snap(path, managed=True, out_dir=folder, cancel_file=cancel)
        if result.get("grade_file"):
            bundle = json.loads(Path(result["grade_file"]).read_text())
            run["revision"] = bundle.get("sha") or bundle["web"]["revision"]
            run["revision_verified"] = bundle["revision_verified"]
            run["target"] = bundle["web"]["run_target"]
        return result
    finally:
        if not service.get("already_running"):
            _phase(folder, run, "Stopping temporary preview")
            _cleanup(path, service, result)


def _cleanup(path: str, service: dict, result: dict) -> None:
    try:
        cleanup = web_env.stop(path, owner=service["session"])
        if cleanup.get("compose_down") is not False and cleanup.get("ok"):
            return
        message = "Temporary preview cleanup failed"
    except Exception as exc:
        message = f"Temporary preview cleanup failed: {str(exc)[:300]}"
    result["cleanup_error"] = message
    result["canceled"] = False


def _remote_capture(path: str, folder: Path, run: dict, script: str) -> dict:
    host = ios_bridge.validate_host(run["host"])
    if not run.get("remote_path"):
        synced = ios_bridge.sync_to_mac(host, path)
        if not synced.get("ok"):
            return synced
        _phase(folder, run, "Capturing", remote_path=synced["remote_path"], code=ios_bridge.remote_code_dir(path, script))
    code = ios_bridge._remote_shell_path(run["code"])
    cwd = shlex.quote(run["remote_path"])
    poll = inspect.getsource(capture_job.remote_poll) + """
import json, sys
from pathlib import Path
folder = Path.home() / ".greenlight" / "verify" / "capture" / sys.argv[1]
print(json.dumps(remote_poll(folder, sys.argv[2] == "cancel", sys.stdin.read(), sys.argv[3:])))
"""
    program = inspect.getsource(capture_job.capture) + inspect.getsource(capture_job.save_capture) + "\nsave_capture()"
    while True:
        op = "cancel" if (folder / "cancel").exists() else "status"
        cmd = (f"{ios_bridge.REMOTE_PATH_EXPORT}GREENLIGHT_MACOS_HOST=local python3 -c {shlex.quote(poll)} "
               f"{run['id']} {op} python3 {code}/scripts/{script} snap --cwd {cwd} --name {run['id']} --json")
        reply = ios_bridge._ssh_run(host, cmd, timeout=12, input_bytes=program.encode())
        try:
            result = json.loads(reply.stdout)
        except ValueError:
            error = reply.stderr.decode(errors="replace")[:300] or "No response from capture host"
            _phase(folder, run, "Capturing · status unknown", error=error)
            time.sleep(4)
            continue
        if not result.get("active"):
            return ios_bridge._pull_result_artifacts(host, Path(path), result, script) if result.get("ok") else result
        if run.get("error"):
            _phase(folder, run, "Capturing", error="")
        time.sleep(0.7)


def _apple(path: str, folder: Path, run: dict) -> dict:
    script = "ios.py" if run["platform"] == "ios" else "macos_app.py"
    _phase(folder, run, "Capturing", revision_verified=False)
    if run["remote"]:
        result = _remote_capture(path, folder, run, script)
    else:
        result = capture_job.capture(folder, [sys.executable, str(Path(__file__).with_name(script)), "snap",
                                               "--cwd", path, "--out", str(folder), "--json"])
    if result.get("ok"):
        shots = result["shots"]
        result["screenshots"] = [s["path"] for s in shots]
        result["evidence"] = str(ios.render_evidence_html(run["action"], shots, {"device": run["target"], "scheme": run["host"]},
                                                         folder / "evidence.html"))
    return result


def worker(path: str, rid: str) -> None:
    folder = _root(path) / rid
    run = _read(folder)
    try:
        with diag.span("preview_run"):
            result = _web(path, folder, run) if run["platform"] == "web" else _apple(path, folder, run)
        if result.get("canceled"):
            _phase(folder, run, "Canceled", active=False)
            return
        error = "" if result.get("ok") else result.get("error") or " · ".join(result.get("unproven") or []) or result.get("summary") or "Check failed"
        if result.get("cleanup_error"):
            error = " · ".join(filter(None, [error, result["cleanup_error"]]))
        phase = "Finished" if result.get("ok") and not error else "Failed"
        final = dict(active=False, result=True, error=str(error))
        ios._save_json_atomic(folder / "result.json", {"verification": dict(run, phase=phase, **final), **result})
        _phase(folder, run, phase, **final)
    except Exception as exc:
        _phase(folder, run, "Failed", active=False, error=str(exc)[:500])
        raise


if __name__ == "__main__":
    diag.install("preview_runs")
    worker(sys.argv[1], sys.argv[2])
