"""Exercise the actual Actions filter and required gate without a GitHub runner."""
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

from test_ci_parity import _fake_github_api, _superseded_routes

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml").read_text()
FILTER = dedent(WORKFLOW.split("      - id: filter", 1)[1].split("run: |\n", 1)[1].split("\n      - id: route", 1)[0])
GATE = dedent(WORKFLOW.split("      - name: Verify all required checks passed", 1)[1].split("run: |\n", 1)[1])


def test_native_ci(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GREENLIGHT_HOME": str(tmp_path / "gl"),
           "GITHUB_OUTPUT": str(tmp_path / "outputs"), "GITHUB_EVENT_NAME": "pull_request",
           "GITHUB_RUN_ATTEMPT": "1", "CHANGES": "success", "PY": "success"}
    perf = {"scripts/audit.py", "scripts/dash.py", "scripts/tryout.py", "scripts/run_py_tests.py", "app/dashboard.html",
            "app/terminal.html", "tests/perf_baseline.json", "tests/bench_panes.py"}  # what runs the benchmark gate
    iphone = {"ios/Greenlight/App.swift", "scripts/ios.py", "scripts/phone_api.py", "scripts/away.py", "tests/ios_fixture.py",
              ".github/workflows/tests.yml", "app/Sources/Tokens.swift", "app/Sources/LiveWebSocket.swift", "tests/chief_standin.py"}
    perf |= {"scripts/ios.py", "scripts/phone_api.py", "scripts/away.py", ".github/workflows/tests.yml"}
    env["GITHUB_REPOSITORY"] = "cbarraford/greenlight"
    iphone_ci_script = str(Path(__file__).resolve().parents[1] / "scripts/iphone_ci.py")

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
        *((path, path.startswith("app/") or path == ".github/workflows/tests.yml") for path in sorted(iphone)),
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
        subprocess.run(["python3", iphone_ci_script, "--cwd", str(tmp_path)], env=env, cwd=tmp_path, check=True)
        subprocess.run(["bash", "-ec", FILTER], env=env, cwd=tmp_path, check=True)
        got = dict(line.split("=", 1) for line in out.read_text().splitlines())
        assert got["iphone"] == str(name in iphone).lower(), name
        assert got["perf"] == str(name in perf).lower(), name
        assert (got["app"], got["native"], got["page"]) == (str(app).lower(),) * 3, name
        # By default main still runs every desktop job; only the iPhone matrix is PR/nightly.
        out.write_text("")
        push_env = {**env, "GITHUB_EVENT_NAME": "push"}
        subprocess.run(["python3", iphone_ci_script, "--cwd", str(tmp_path)], env=push_env, cwd=tmp_path, check=True)
        subprocess.run(["bash", "-ec", FILTER], env=push_env, cwd=tmp_path, check=True)
        got_push = dict(line.split("=", 1) for line in out.read_text().splitlines())
        assert got_push == {"iphone": "false", "iphone_matrix": "[]", "app": "true", "native": "true", "page": "true", "perf": "true"}, name
        ran = "success" if app else "skipped"
        iphone_ran = "success" if name in iphone else "skipped"
        env.update(
            IPHONE=str(name in iphone).lower(),
            IPHONE_MATRIX=got["iphone_matrix"],
            IPHONE_HOSTED_MATRIX=got["iphone_matrix"],
            IPHONE_SELF_MATRIX="[]",
            IPHONE_BUILD=iphone_ran,
            IPHONE_UI=iphone_ran,
            IPHONE_SELF="skipped",
        )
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

    # The proposal for the final dashboard deletion leaves the required checks intact.
    out.write_text("")
    subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/ci_matrix.py")],
                   cwd=tmp_path, env=dict(env, GREENLIGHT_HOME=str(tmp_path / "gl"),
                                          GREENLIGHT_ME="ci"), check=True)
    assert out.read_text() == "shadow=floors,multi/board,chief,live,pair-and-answer,remaining,widgets\n"

    # Each job's `if:` (and the gate) reads its own flag: an older main push may skip its Mac jobs but never the page tests.
    flags = {"JS": "PAGE", "SWIFT": "APP", "NATIVE_UI": "NATIVE"}
    for name, flag in (("js-playwright", "page"), ("macos-swift", "app"), ("macos-native-ui", "native"), ("perf-gate", "perf"), ("iphone-build", "iphone")):
        section = WORKFLOW.split(f"\n  {name}:\n", 1)[1].split("    steps:\n", 1)[0]
        if_block = section.split("    if:", 1)[1].split("    runs-on:", 1)[0]
        assert f"needs.changes.outputs.{flag} == 'true'" in if_block and if_block.count("needs.changes.outputs.") == 1, name
        # Mac selectors check mac_routes for an empty value before decoding it.
        expected = 3 if name in ("macos-swift", "macos-native-ui") else 1
        assert section.count("needs.changes.outputs.") == expected, name
        assert f"{flag.upper()}: ${{{{ needs.changes.outputs.{flag} }}}}" in WORKFLOW
    iphone_section = WORKFLOW.split("\n  iphone:\n", 1)[1].split("    steps: &iphone-test-steps\n", 1)[0]
    iphone_if = iphone_section.split("    if:", 1)[1].split("    runs-on:", 1)[0]
    assert "needs.changes.outputs.iphone == 'true'" in iphone_if and iphone_if.count("needs.changes.outputs.") == 2
    assert "fromJSON(needs.iphone-test-route.outputs.iphone_hosted_matrix || needs.changes.outputs.iphone_matrix)" in iphone_section
    assert iphone_section.count("needs.changes.outputs.") == 3
    assert iphone_section.count("needs.iphone-test-route.outputs.iphone_hosted_matrix") == 2
    iphone_self_section = WORKFLOW.split("\n  iphone-self:\n", 1)[1].split("    steps: *iphone-test-steps", 1)[0]
    iphone_self_if = iphone_self_section.split("    if:", 1)[1].split("    runs-on:", 1)[0]
    assert "needs.changes.outputs.iphone == 'true'" in iphone_self_if and iphone_self_if.count("needs.changes.outputs.") == 1
    assert "fromJSON(needs.iphone-test-route.outputs.iphone_self_matrix || '[]')" in iphone_self_section
    assert iphone_self_section.count("needs.changes.outputs.") == 1
    assert iphone_self_section.count("needs.iphone-test-route.outputs.iphone_self_matrix") == 3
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
    import iphone_ci

    assert "SCHEDULE_MAC: ${{ vars.CI_SCHEDULE_MAC == 'true' }}" in WORKFLOW
    iphone_build = WORKFLOW.split("\n  iphone-build:\n")[1].split("    steps:")[0]
    iphone = WORKFLOW.split("\n  iphone:\n")[1].split("    steps:")[0]
    assert "needs.python-and-lint.result == 'success'" in iphone_build
    assert "max-parallel: 2" in iphone
    assert "needs.iphone-build.result == 'success'" in iphone
    assert iphone_ci.ALL_UI_SHARDS.index("remaining") < iphone_ci.ALL_UI_SHARDS.index("board")
    iphone_ci_script = str(Path(__file__).resolve().parents[1] / "scripts/iphone_ci.py")
    output = tmp_path / "result"
    for event, cron, attempt, enabled, desktop, ios in [
        ("push", "", "1", "false", "true", "false"),
        ("push", "", "", "true", "false", "false"),
        ("push", "", "1", "true", "false", "false"),
        ("push", "", "2", "true", "true", "false"),
        ("schedule", "17 5 * * *", "1", "true", "true", "true"),
        ("schedule", "17 2,8,11,14,17,20,23 * * *", "1", "true", "true", "false"),
    ]:
        output.write_text("")
        env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), GREENLIGHT_HOME=str(tmp_path / "gl"), GITHUB_EVENT_NAME=event, GITHUB_RUN_ATTEMPT=attempt, CRON=cron,
                   GITHUB_OUTPUT=str(output), GITHUB_REPOSITORY="cbarraford/greenlight", SCHEDULE_MAC=enabled)
        subprocess.run(["python3", iphone_ci_script, "--cwd", str(tmp_path)], env=env, cwd=tmp_path, check=True)
        subprocess.run(["bash", "-euc", FILTER], env=env, cwd=tmp_path, check=True)
        linux = "false" if event == "schedule" else "true"
        got = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert {k: got[k] for k in ("app", "native", "page", "perf", "iphone")} == dict(
            app=desktop, native=desktop, page=linux, perf=linux, iphone=ios)
        env.update(CHANGES="success", APP=desktop, NATIVE=desktop, PAGE=linux, PERF=linux, IPHONE=ios,
                   IPHONE_MATRIX=got["iphone_matrix"],
                   IPHONE_HOSTED_MATRIX=got["iphone_matrix"],
                   IPHONE_SELF_MATRIX="[]",
                   PY="success" if linux == "true" else "skipped",
                   IPHONE_BUILD="success" if ios == "true" else "skipped",
                   IPHONE_UI="success" if ios == "true" else "skipped",
                   IPHONE_SELF="skipped",
                   SWIFT="success" if desktop == "true" else "skipped")
        env.update(NATIVE_UI=env["SWIFT"], JS=env["PY"], PERF_GATE=env["PY"])
        subprocess.run(["bash", "-euc", GATE], env=env, cwd=tmp_path, check=True)
        if ios == "true":
            assert subprocess.run(["bash", "-euc", GATE], env=dict(env, IPHONE_UI="skipped"), cwd=tmp_path).returncode != 0
            assert subprocess.run(["bash", "-euc", GATE], env=dict(env, IPHONE_BUILD="skipped"), cwd=tmp_path).returncode != 0
            subprocess.run(["bash", "-euc", GATE], env=dict(env, IPHONE_HOSTED_MATRIX="[]", IPHONE_SELF_MATRIX=got["iphone_matrix"], IPHONE_UI="skipped", IPHONE_SELF="success"), cwd=tmp_path, check=True)
            assert subprocess.run(["bash", "-euc", GATE], env=dict(env, IPHONE_SELF="failure"), cwd=tmp_path).returncode != 0
        env["PY"] = "failure"
        assert subprocess.run(["bash", "-euc", GATE], env=env, cwd=tmp_path).returncode != 0


def test_sweeps_require_a_complete_desktop_pass_on_the_same_commit(tmp_path):
    from test_ci_parity import NATIVE_SHARDS

    output = tmp_path / "out"
    iphone_ci_script = str(Path(__file__).resolve().parents[1] / "scripts/iphone_ci.py")
    repo = "/repos/cbarraford/greenlight/actions"
    query = f"{repo}/workflows/tests.yml/runs?branch=main&event=schedule&head_sha=abc&per_page=8"
    names = ["macos-swift (swift)", *NATIVE_SHARDS]
    runs = [{"id": n, "head_sha": "def" if n == 4 else "abc"} for n in (5, 4, 3, 2, 1)]

    def jobs(results):
        return 200, {"jobs": [dict(name=n, conclusion=c) for n, c in zip(names, results)]}

    def sweep(results, *, attempt="1", cron="17 2,8,11,14,17,20,23 * * *", status=200):
        routes = {query: (status, {"workflow_runs": runs})}
        for n in (5, 4, 3, 2, 1):
            routes[f"{repo}/runs/{n}/jobs?per_page=100"] = jobs(results if n == 2 else ["skipped" if n == 3 else "success"] * 4)
        with _fake_github_api(routes) as url:
            env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), GREENLIGHT_HOME=str(tmp_path / "gl"), GITHUB_EVENT_NAME="schedule", GITHUB_RUN_ATTEMPT=attempt,
                       GITHUB_REPOSITORY="cbarraford/greenlight", GITHUB_SHA="abc", GITHUB_RUN_ID="5", GITHUB_RUN_NUMBER="5",
                       GH_TOKEN="test", GITHUB_REF_NAME="main", GITHUB_API_URL=url, GITHUB_OUTPUT=str(output), CRON=cron)
            output.write_text("")
            subprocess.run(["python3", iphone_ci_script, "--cwd", str(tmp_path)], env=env, cwd=tmp_path, check=True)
            subprocess.run(["bash", "-euc", FILTER], env=env, cwd=tmp_path, check=True)
            flags = dict(line.split("=", 1) for line in output.read_text().splitlines())
            return flags["app"], flags["native"], flags["iphone"]

    passed = ["success"] * 4
    full = ("true", "true", "false")
    assert sweep(passed) == ("false", "false", "false")
    assert sweep(passed, attempt="2") == full
    assert sweep(passed, status=503) == full
    assert sweep(passed, cron="17 5 * * *") == ("true", "true", "true")
    assert sweep(passed[:-1]) == full
    for result in ("failure", "cancelled", None):
        assert sweep([result, *passed[1:]]) == full
