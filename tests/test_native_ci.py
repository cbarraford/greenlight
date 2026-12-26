"""Exercise the actual Actions filter and required gate without a GitHub runner."""
import http.server
import json
import os
import subprocess
import threading
from pathlib import Path
from textwrap import dedent

from _gl.quick_http import QuickHTTPServer

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml").read_text()
FILTER = dedent(WORKFLOW.split("      - id: filter", 1)[1].split("run: |\n", 1)[1].split("\n  python-and-lint:", 1)[0])
GATE = dedent(WORKFLOW.split("      - name: Verify all required checks passed", 1)[1].split("run: |\n", 1)[1])


def test_native_ci(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "GITHUB_OUTPUT": str(tmp_path / "outputs"), "GITHUB_EVENT_NAME": "pull_request",
           "GITHUB_RUN_ATTEMPT": "1", "CHANGES": "success", "JS": "success", "PY": "success"}
    perf = {"scripts/audit.py", "scripts/dash.py", "scripts/tryout.py", "scripts/run_py_tests.py", "app/dashboard.html",
            "app/terminal.html", "tests/perf_baseline.json", "tests/bench_panes.py"}  # what runs the benchmark gate

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        *args], cwd=tmp_path, env=env, check=True)

    git("init", "-q")
    git("commit", "-qm", "base", "--allow-empty")
    # Delete one HTML file while another still matches the wildcard.
    for name, app, native in [
        ("README.md", False, False), ("scripts/audit.py", True, False), ("app/Tests/Unit.swift", True, False),
        ("scripts/dash.py", True, True), ("app/Sources/App.swift", True, True), ("tests/test_uitest_l1.py", True, True),
        ("tests/perf_baseline.json", False, False), ("tests/bench_panes.py", False, False),
        ("tests/answer_probe.js", True, True), ("tests/ssh_loopback.py", True, False), ("scripts/tryout.py", True, True), ("scripts/run_py_tests.py", True, True),
        ("app/dashboard.html", True, True), ("app/terminal.html", True, True), ("app/dashboard.html", True, True),
    ]:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True, parents=True)
        if path.exists():
            path.unlink()
        else:
            path.touch()
        git("add", name)
        git("commit", "-qm", name)
        out = Path(env["GITHUB_OUTPUT"])
        out.write_text("")
        subprocess.run(["bash", "-ec", FILTER], env=env, cwd=tmp_path, check=True)
        *rest, perf_line = out.read_text().splitlines(keepends=True)
        assert perf_line == f"perf={name in perf}\n".lower(), name
        out.write_text("".join(rest))
        assert out.read_text() == f"app={app}\nnative={native}\n".lower(), name
        env.update(APP=str(app).lower(), NATIVE=str(native).lower(), SWIFT="success" if app else "skipped",
                   PERF=str(name in perf).lower(), NATIVE_UI="success" if native else "skipped")
        for result in ("success", "failure", "cancelled", "skipped", ""):
            env["PERF_GATE"] = result
            passed = subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path).returncode == 0
            assert passed == (result == ("success" if name in perf else "skipped")), (name, "perf-gate", result)
        env["PERF_GATE"] = "success" if name in perf else "skipped"
        for result in ("success", "failure", "skipped", "cancelled"):
            env["NATIVE_UI"] = result
            passed = subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path).returncode == 0
            assert passed == (result == ("success" if native else "skipped")), (name, result)

    # Only a pending first push to main superseded by a newer push may be cancelled.
    routes = {
        "/repos/cbarraford/greenlight/actions/runs/1001/jobs?per_page=100": {
            "jobs": [{"name": "macos-swift (native-ui-core)", "conclusion": "cancelled", "steps": []}],
        },
        "/repos/cbarraford/greenlight/actions/workflows/tests.yml/runs?branch=main&event=push&per_page=100": {
            "workflow_runs": [{"id": 2002, "run_number": 102}],
        },
        "/repos/cbarraford/greenlight/actions/runs/2002/jobs?per_page=100": {
            "jobs": [{"name": "macos-swift (native-ui-core)", "conclusion": None}],
        },
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(routes[self.path]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = QuickHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        env.update(GITHUB_EVENT_NAME="push", NATIVE_UI="cancelled", GITHUB_REPOSITORY="cbarraford/greenlight",
                   GITHUB_RUN_ID="1001", GITHUB_RUN_NUMBER="101", GITHUB_REF_NAME="main",
                   GITHUB_API_URL=f"http://127.0.0.1:{srv.server_port}", GH_TOKEN="test-token")
        subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path, check=True)
        env["GITHUB_RUN_ATTEMPT"] = "2"
        assert subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path).returncode != 0
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
