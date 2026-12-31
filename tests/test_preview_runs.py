"""Exercise the real drawer handler, detached worker and isolated web service."""
import inspect
import json
import shutil
import sys
import time

import pytest

from _gl import capture_job
import dash
import preview_runs
import trust
import web_env
from conftest import SERVE_FOLDER


def _call(path, action="status", **extra):
    return dash.tree_preview(str(path), json.dumps(dict(action=action, **extra)))


def _wait(path, phase=None):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        run = _call(path)["run"]
        if not run["active"] or run["phase"] == phase:
            return run
        time.sleep(0.1)
    raise AssertionError(run)


def _project(path, delay):
    config = {"start": SERVE_FOLDER,
              "health_url": "http://127.0.0.1:{port}/index.html", "settle_ms": delay, "ready_timeout": 25}
    (path / ".greenlight.json").write_text(json.dumps({"web": config}))
    trust.allow(str(path))  # approve fixture repo config (web is now trust-gated)
    (path / "index.html").write_text("<h1>Preview</h1>")


@pytest.fixture(autouse=True)
def _posix_shell(monkeypatch):
    # Avoid slow interactive zsh login profiles in pane._wrap_rc_cmd on macOS CI runners.
    monkeypatch.setenv("SHELL", "/bin/sh")


@pytest.mark.skipif(not shutil.which("tmux"), reason="managed preview needs tmux")
def test_reattach_scope_and_evidence(gl_home, tmp_path):
    path = tmp_path / "web"
    path.mkdir()
    _project(path, 5000)
    try:
        opened = _call(path, "open")
        assert opened.get("port"), opened
        assert not _call(path)["run"]
        assert not web_env.stop(path, owner="stale")["killed"]
        (path / "index.html").unlink()  # Hold the real readiness probe without depending on a browser install.
        first = _call(path, "verify")["run"]["id"]
        assert _call(path, "verify")["run"]["id"] == first
        assert _call(path)["run"]["id"] == first
        assert _wait(path, "Waiting for preview")["active"]
        assert "Waiting for preview" in _call(path, "log", id=first)["detail"]
        assert not _call(path, "cancel", id="wrong")["run"].get("canceling")
        assert _call(path, "cancel", id=first)["run"]["canceling"]
        assert _wait(path)["phase"] == "Canceled"
        assert "Canceled" in _call(path, id=first)["detail"]
        (path / "index.html").write_text("<h1>Preview</h1>")
        assert web_env.status(path)["health"]["ok"]
        if web_env._browser_path() and web_env._playwright_available(path) and shutil.which("lsof"):
            matrix = _call(path, "verify")["run"]["id"]
            assert _wait(path, "Checking routes")["active"]
            assert "Checking routes" in _call(path, "log", id=matrix)["detail"]
            assert _call(path, "cancel", id=matrix)["run"]["canceling"]
            assert _wait(path)["phase"] == "Canceled"
            assert web_env.status(path)["health"]["ok"]
        assert _call(path, "stop")["killed"]
        _project(path, 0)
        second = _call(path, "verify")["run"]["id"]
        assert second != first
        assert _call(path, "cancel", id=first)["run"]["id"] == second
        done = _wait(path)
        assert done["result"], done
        assert not web_env.status(path)["running"]
        evidence = _call(path, "result", id=second)
        assert evidence["history"][-1]["id"] == first
        assert json.loads(evidence["report"])["verification"] == done
        assert done["revision"] == "working"
        assert done["target"].startswith("http://127.0.0.1:")
        assert evidence["shots"] or done["error"]
    finally:
        web_env.stop(path)


def test_abandoned_run_and_unknown_id(gl_home, tmp_path):
    root = preview_runs._root(str(tmp_path))
    folder = root / ("a" * 32)
    folder.mkdir(parents=True)
    (root / "index").write_text(json.dumps([folder.name]))
    (folder / "state.json").write_text(json.dumps({"id": folder.name, "active": True}))
    status = _call(tmp_path, "log", id="../../log")
    assert "detail" not in status
    assert status["run"]["phase"] == "Interrupted"
    assert status["run"]["error"]


def test_failed_capture_keeps_log_and_retry(gl_home, tmp_path, monkeypatch):
    # No remote host and no app running. Only exercise the missing-bridge path on Linux.
    if sys.platform == "darwin":
        pytest.skip("missing-bridge case is Linux only")
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    first = _call(tmp_path, "snap", platform="macos")["run"]
    done = _wait(tmp_path)
    assert done["phase"] == "Failed" and done["error"]
    assert done["revision_verified"] is False
    assert done["error"] in _call(tmp_path, "log", id=first["id"])["detail"]
    retry = _call(tmp_path, "snap", platform="macos")
    assert retry["run"]["id"] != first["id"]
    assert retry["history"][0] == done
    assert _wait(tmp_path)["phase"] == "Failed"

def test_remote_capture_lease_and_scoped_cancel(tmp_path):
    # Exercise the exact program sent over SSH, with a real long-running child.
    folder = tmp_path / "run"
    program = inspect.getsource(capture_job.capture) + inspect.getsource(capture_job.save_capture) + "\nsave_capture()"
    started = folder / "started-child"
    cmd = [sys.executable, "-c", "import time, pathlib, sys; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)", str(started)]
    assert capture_job.remote_poll(folder, False, program, cmd)["active"]
    for _ in range(100):
        if started.exists():
            break
        time.sleep(0.05)
    assert started.exists()
    assert capture_job.remote_poll(folder, False, program, cmd)["active"]
    assert capture_job.remote_poll(folder, True, program, cmd)["active"]
    for _ in range(100):
        result = capture_job.remote_poll(folder, False, program, cmd)
        if not result.get("active"):
            break
        time.sleep(0.05)
    assert result == {"ok": False, "canceled": True}
    assert capture_job.remote_poll(folder, False, program, cmd) == result
    assert capture_job.capture(folder, cmd)["canceled"]


def test_capture_process_result_and_failure(tmp_path):
    assert capture_job.capture(tmp_path, [sys.executable, "-c", 'print(42)']) == 42
    failed = capture_job.capture(tmp_path, [sys.executable, "-c", 'raise ValueError("capture failed")'])
    assert "capture failed" in failed["error"]


def test_capture_interrupts_running_process(tmp_path):
    import threading

    # A child asks for cancellation after it has actually started.
    started = tmp_path / "started"
    cmd = [sys.executable, "-c", "import time,pathlib,sys;pathlib.Path(sys.argv[1]).touch();time.sleep(10)", str(started)]

    def cancel():
        for _ in range(100):
            if started.exists():
                break
            time.sleep(0.05)
        (tmp_path / "cancel").touch()

    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        assert capture_job.capture(tmp_path, cmd)["canceled"]
        assert started.exists()
    finally:
        thread.join()


def test_missing_web_command_keeps_failure(gl_home, tmp_path):
    (tmp_path / ".greenlight.json").write_text('{"web":{}}')
    assert not _call(tmp_path, "open")["ok"]
    first = _call(tmp_path, "verify")["run"]
    assert "no start command" in _wait(tmp_path)["error"]
    assert "no start command" in _call(tmp_path, "result", id=first["id"])["detail"]
    (tmp_path / "cancel").touch()
    assert preview_runs._web(str(tmp_path), tmp_path, {})["canceled"]


def test_invalid_bridge_fails_closed(gl_home, tmp_path):
    root = preview_runs._root(str(tmp_path))
    rid = "0" * 32
    folder = root / rid
    folder.mkdir(parents=True)
    run = dict(id=rid, platform="ios", remote=True, host="-invalid", active=True)
    (folder / "state.json").write_text(json.dumps(run))
    with pytest.raises(ValueError):
        preview_runs.worker(str(tmp_path), rid)
    failed = preview_runs._read(folder)
    assert failed["phase"] == "Failed" and not failed["active"]


def test_recover_remote_id_before_new_start(gl_home, tmp_path):
    # Stop before any transport with an invalid host. The recovery path must still
    # reuse the original ID, even when another window tries a new capture.
    root = preview_runs._root(str(tmp_path))
    rid = "1" * 32
    folder = root / rid
    folder.mkdir(parents=True)
    run = dict(id=rid, platform="macos", target="old", remote=True, remote_path="/old",
               host="-invalid", active=True, phase="Capturing")
    (folder / "state.json").write_text(json.dumps(run))
    (root / "index").write_text(json.dumps([rid]))
    overlap = _call(tmp_path, "snap", platform="macos")
    assert not overlap["ok"] and overlap["run"]["id"] == rid
    assert "Another target" in overlap["error"]
    assert _wait(tmp_path)["phase"] == "Failed"
    assert json.loads((root / "index").read_text()) == [rid]


def test_cleanup_failure_keeps_runner_evidence(gl_home, tmp_path):
    service = {"session": "mc-check"}
    web_env.save_record(tmp_path, service)
    web_env._rc_file(tmp_path).with_suffix(".keep").mkdir(parents=True)
    result = {"ok": True, "evidence": "test.html", "summary": "matrix completed"}
    preview_runs._cleanup(str(tmp_path), service, result)
    assert "cleanup failed" in result["cleanup_error"]
    assert result["evidence"] == "test.html" and result["summary"] == "matrix completed"


@pytest.mark.skipif(not shutil.which("tmux"), reason="managed preview needs tmux")
def test_open_adopts_temporary_service(gl_home, tmp_path):
    _project(tmp_path, 0)
    (tmp_path / "index.html").unlink()
    try:
        rid = _call(tmp_path, "verify")["run"]["id"]
        assert _wait(tmp_path, "Waiting for preview")["active"]
        (tmp_path / "index.html").write_text("ready")
        assert _call(tmp_path, "open")["port"]
        _call(tmp_path, "cancel", id=rid)
        assert not _wait(tmp_path)["active"]
        assert web_env.status(tmp_path)["health"]["ok"]
    finally:
        web_env.stop(tmp_path)


def test_immediate_retry_while_completed_worker_exits(gl_home, tmp_path):
    import fcntl
    import threading

    (tmp_path / ".greenlight.json").write_text('{"web":{}}')
    root = preview_runs._root(str(tmp_path))
    rid = "9" * 32
    folder = root / rid
    folder.mkdir(parents=True)
    (folder / "state.json").write_text(json.dumps(dict(id=rid, phase="Canceled", active=False)))
    (root / "index").write_text(json.dumps([rid]))
    # Interpreter shutdown (including coverage flush) can outlast the terminal update.
    with (root / "lease").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        timer = threading.Timer(0.5, fcntl.flock, args=(lease, fcntl.LOCK_UN))
        timer.start()
        try:
            retry = preview_runs.request(str(tmp_path), "verify", "web", "Chromium")
        finally:
            timer.join()
    assert retry["run"]["id"] != rid
    assert retry["history"][0]["id"] == rid
    assert _wait(tmp_path)["result"]


@pytest.mark.skipif(not shutil.which("tmux"), reason="managed preview needs tmux")
def test_failed_open_and_worker_loss_release_temporary_preview(gl_home, tmp_path):
    _project(tmp_path, 0)
    (tmp_path / "index.html").unlink()
    try:
        service = web_env.start(tmp_path, wait=False)
        assert service["ok"]
        assert not web_env.start(tmp_path, claim=True, timeout=0.5)["ok"]
        root = preview_runs._root(str(tmp_path))
        rid = "2" * 32
        folder = root / rid
        folder.mkdir(parents=True)
        (folder / "state.json").write_text(json.dumps(dict(id=rid, active=True, temporary_session=service["session"])))
        (root / "index").write_text(json.dumps([rid]))
        assert _call(tmp_path)["run"]["phase"] == "Interrupted"
        assert (folder / "cancel").exists()
        assert not web_env.status(tmp_path)["running"]
    finally:
        web_env.stop(tmp_path)


@pytest.mark.skipif(not shutil.which("tmux"), reason="managed preview needs tmux")
def test_slow_open_returns_run_started_in_another_window(gl_home, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    _project(tmp_path, 0)
    index = tmp_path / "index.html"
    index.unlink()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            opened = pool.submit(_call, tmp_path, "open")
            for _ in range(100):
                if web_env.inspect_project(tmp_path)["running"]:
                    break
                time.sleep(0.05)
            assert not opened.done()
            rid = _call(tmp_path, "verify")["run"]["id"]
            index.write_text("ready")
            response = opened.result(timeout=15)
            assert response["port"] and response["run"]["id"] == rid
            _call(tmp_path, "cancel", id=rid)
            _wait(tmp_path)
    finally:
        web_env.stop(tmp_path)
