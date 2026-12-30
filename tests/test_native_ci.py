"""Exercise the actual Actions filter and required gate without a GitHub runner."""
import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

from test_ci_parity import _fake_github_api, _superseded_routes

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml").read_text()
FILTER = dedent(WORKFLOW.split("      - id: filter", 1)[1].split("run: |\n", 1)[1].split("\n  python-and-lint:", 1)[0])
GATE = dedent(WORKFLOW.split("      - name: Verify all required checks passed", 1)[1].split("run: |\n", 1)[1])


def test_native_ci(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "GITHUB_OUTPUT": str(tmp_path / "outputs"), "GITHUB_EVENT_NAME": "pull_request",
           "GITHUB_RUN_ATTEMPT": "1", "CHANGES": "success", "PY": "success"}
    perf = {"scripts/audit.py", "scripts/dash.py", "scripts/tryout.py", "scripts/run_py_tests.py", "app/dashboard.html",
            "app/terminal.html", "tests/perf_baseline.json", "tests/bench_panes.py"}  # what runs the benchmark gate
    iphone = {"ios/Greenlight/App.swift", "scripts/ios.py", "scripts/phone_api.py", "scripts/away.py", "tests/ios_fixture.py", ".github/workflows/tests.yml"}
    perf |= {"scripts/ios.py", "scripts/phone_api.py", "scripts/away.py", ".github/workflows/tests.yml"}
    env["GITHUB_REPOSITORY"] = "cbarraford/greenlight"

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        *args], cwd=tmp_path, env=env, check=True)

    git("init", "-q")
    git("commit", "-qm", "base", "--allow-empty")
    # Delete one HTML file while another still matches the wildcard.
    for name, app in [
        ("README.md", False), ("scripts/audit.py", False), ("app/Tests/Unit.swift", True),
        ("scripts/dash.py", False), ("app/Sources/App.swift", True), ("tests/test_uitest_l1.py", True),
        ("tests/perf_baseline.json", False), ("tests/bench_panes.py", False), ("tests/test_dash.py", False),
        ("tests/answer_probe.js", True), ("tests/ssh_loopback.py", True), ("scripts/tryout.py", False), ("scripts/run_py_tests.py", True),
        ("tests/test_queue.cjs", True), (".github/actions/setup-playwright/action.yml", True),
        *((path, path == ".github/workflows/tests.yml") for path in sorted(iphone)),
        ("app/dashboard.html", True), ("app/terminal.html", True), ("app/dashboard.html", True),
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
        flag = f"iphone={name in iphone}\n".lower()
        assert out.read_text().endswith(flag), name
        out.write_text(out.read_text().removesuffix(flag))
        *rest, perf_line = out.read_text().splitlines(keepends=True)
        assert perf_line == f"perf={name in perf}\n".lower(), name
        out.write_text("".join(rest))
        assert out.read_text() == f"app={app}\nnative={app}\npage={app}\n".lower(), name
        # With scheduling disabled, main still runs every desktop job.
        out.write_text("")
        subprocess.run(["bash", "-ec", FILTER], env={**env, "GITHUB_EVENT_NAME": "push", "SCHEDULE_MAC": "false"}, cwd=tmp_path, check=True)
        assert out.read_text().endswith("iphone=false\n"), name
        out.write_text(out.read_text().removesuffix("iphone=false\n"))
        assert out.read_text() == "app=true\nnative=true\npage=true\nperf=true\n", name
        ran = "success" if app else "skipped"
        env.update(IPHONE=str(name in iphone).lower(), IPHONE_UI="success" if name in iphone else "skipped")
        env.update(APP=str(app).lower(), NATIVE=str(app).lower(), PAGE=str(app).lower(), PERF=str(name in perf).lower(), SWIFT=ran, NATIVE_UI=ran, JS=ran)
        for result in ("success", "failure", "cancelled", "skipped", ""):
            env["PERF_GATE"] = result
            passed = subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path).returncode == 0
            assert passed == (result == ("success" if name in perf else "skipped")), (name, "perf-gate", result)
        env["PERF_GATE"] = "success" if name in perf else "skipped"
        for job in ("JS", "SWIFT", "NATIVE_UI"):
            for result in ("success", "failure", "skipped", "cancelled"):
                passed = subprocess.run(["bash", "-ec", GATE], env={**env, job: result}, cwd=tmp_path).returncode == 0
                assert passed == (result == ran), (name, job, result)

    # Drive the real selector on the final dashboard deletion, then the workflow's filter and gate.
    out.write_text("")
    subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/ci_matrix.py")],
                   cwd=tmp_path, env=dict(env, CI_AFFECTED="ios, desktop", GREENLIGHT_HOME=str(tmp_path / "gl"),
                                          GREENLIGHT_ME="ci"), check=True)
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert outputs["skip_swift"] == "true"
    assert [r["name"] for r in json.loads(outputs["desktop"])["include"]] == ["floors", "multi"]
    out.write_text("")
    subprocess.run(["bash", "-ec", FILTER], cwd=tmp_path, env=dict(env, SKIP_SWIFT=outputs["skip_swift"]), check=True)
    assert out.read_text().startswith("app=false\nnative=true\npage=true\n")
    subprocess.run(["bash", "-ec", GATE], cwd=tmp_path, env=dict(env, APP="false", SWIFT="skipped"), check=True)

    # Each job, and the gate, reads its own flag: an older main push may skip its Mac jobs but never the page tests.
    flags = {"JS": "PAGE", "SWIFT": "APP", "NATIVE_UI": "NATIVE"}
    for name, flag in (("js-playwright", "page"), ("macos-swift", "app"), ("macos-native-ui", "native"), ("perf-gate", "perf"), ("iphone", "iphone")):
        section = WORKFLOW.split(f"\n  {name}:\n", 1)[1].split("    steps:\n", 1)[0]
        matrix = {"macos-native-ui": "desktop", "iphone": "ios"}.get(name)
        if matrix:
            assert section.count(f"fromJSON(needs.changes.outputs.{matrix})") == 1
            section = section.replace(f"fromJSON(needs.changes.outputs.{matrix})", "")
        assert f"needs.changes.outputs.{flag} == 'true'" in section and section.count("needs.changes.outputs.") == 1, name
        assert f"{flag.upper()}: ${{{{ needs.changes.outputs.{flag} }}}}" in WORKFLOW
    for job, flag in flags.items():
        for result, ok in (("skipped", True), ("success", False)):
            one = {**env, **dict.fromkeys(flags, "success"), **dict.fromkeys(flags.values(), "true"), flag: "false", job: result}
            assert (subprocess.run(["bash", "-ec", GATE], env=one, cwd=tmp_path).returncode == 0) is ok, (job, result)

    # Only a pending first push to main superseded by a newer push may be cancelled.
    routes = _superseded_routes(["macos-swift (native-ui-floors)"], newer_runs=((2002, 102, None),))
    with _fake_github_api(routes) as api_url:
        env.update(GITHUB_EVENT_NAME="push", NATIVE_UI="cancelled", GITHUB_REPOSITORY="cbarraford/greenlight",
                   GITHUB_RUN_ID="1001", GITHUB_RUN_NUMBER="101", GITHUB_REF_NAME="main",
                   GITHUB_API_URL=api_url, GH_TOKEN="test-token")
        subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path, check=True)
        env["GITHUB_RUN_ATTEMPT"] = "2"
        assert subprocess.run(["bash", "-ec", GATE], env=env, cwd=tmp_path).returncode != 0


def test_main_and_nightly(tmp_path):
    output = tmp_path / "result"
    for event, cron, attempt, desktop, ios in [
        ("push", "", "", "false", "false"),
        ("push", "", "1", "false", "false"),
        ("push", "", "2", "true", "false"),
        ("schedule", "17 5 * * *", "1", "true", "true"),
        ("schedule", "17 2,8,11,14,17,20,23 * * *", "1", "true", "false"),
    ]:
        output.write_text("")
        env = dict(PATH=os.environ["PATH"], GITHUB_EVENT_NAME=event, GITHUB_RUN_ATTEMPT=attempt, CRON=cron,
                   GITHUB_OUTPUT=str(output), GITHUB_REPOSITORY="cbarraford/greenlight", SCHEDULE_MAC="true")
        subprocess.run(["bash", "-euc", FILTER], env=env, cwd=tmp_path, check=True)
        linux = "false" if event == "schedule" else "true"
        assert dict(line.split("=") for line in output.read_text().splitlines()) == dict(
            app=desktop, native=desktop, page=linux, perf=linux, iphone=ios)
        env.update(CHANGES="success", APP=desktop, NATIVE=desktop, PAGE=linux, PERF=linux, IPHONE=ios,
                   PY="success" if linux == "true" else "skipped", IPHONE_UI="success" if ios == "true" else "skipped",
                   SWIFT="success" if desktop == "true" else "skipped")
        env.update(NATIVE_UI=env["SWIFT"], JS=env["PY"], PERF_GATE=env["PY"])
        subprocess.run(["bash", "-euc", GATE], env=env, cwd=tmp_path, check=True)
        env["PY"] = "failure"
        assert subprocess.run(["bash", "-euc", GATE], env=env, cwd=tmp_path).returncode != 0
