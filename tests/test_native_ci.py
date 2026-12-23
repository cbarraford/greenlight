"""Exercise the actual Actions filter and required gate without a GitHub runner."""
import os
import subprocess
from pathlib import Path
from textwrap import dedent

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml").read_text()
FILTER = dedent(WORKFLOW.split("      - id: filter", 1)[1].split("run: |\n", 1)[1].split("\n  python-and-lint:", 1)[0])
GATE = dedent(WORKFLOW.split("      - name: Verify all required checks passed", 1)[1].split("run: |\n", 1)[1])


def test_native_ci(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "GITHUB_OUTPUT": str(tmp_path / "outputs"), "GITHUB_EVENT_NAME": "pull_request",
           "GITHUB_RUN_ATTEMPT": "1", "CHANGES": "success", "JS": "success", "PY": "success"}

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        *args], cwd=tmp_path, env=env, check=True)

    git("init", "-q")
    git("commit", "-qm", "base", "--allow-empty")
    # Delete one HTML file while another still matches the wildcard.
    for name, app, native in [
        ("README.md", False, False), ("scripts/audit.py", True, False), ("app/Tests/Unit.swift", True, False),
        ("scripts/dash.py", True, True), ("app/Sources/App.swift", True, True), ("tests/test_uitest_l1.py", True, True),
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
        assert out.read_text() == f"app={app}\nnative={native}\n".lower(), name
        env.update(APP=str(app).lower(), NATIVE=str(native).lower(), SWIFT="success" if app else "skipped")
        for result in ("success", "failure", "skipped", "cancelled"):
            env["NATIVE_UI"] = result
            passed = subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path).returncode == 0
            assert passed == (result == ("success" if native else "skipped")), (name, result)

    # Only a superseded first push to main may be cancelled.
    env.update(GITHUB_EVENT_NAME="push", NATIVE_UI="cancelled")
    subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path, check=True)
    env["GITHUB_RUN_ATTEMPT"] = "2"
    assert subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path).returncode != 0
