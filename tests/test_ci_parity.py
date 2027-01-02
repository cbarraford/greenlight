"""CI runs what the Makefile runs: a check in `make lint`, `typecheck-py` or `test-ui` can't be missing from tests.yml."""
from contextlib import contextmanager
import fnmatch
import http.server
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest
import test_uitest
import tryout
from _gl.quick_http import QuickHTTPServer

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/tests.yml").read_text()
NATIVE_SHARDS = [f"macos-swift (native-ui-{s})" for s in ("floors", "settings", "multi")]
ACTION_SETUP_PY = (ROOT / ".github/actions/setup-py-ci/action.yml").read_text()
MAKEFILE = (ROOT / "Makefile").read_text()


def recipe(target):
    """A Makefile target's commands, as CI spells them ($(PY) is python3)."""
    m = re.search(rf"^{re.escape(target)}:.*\n((?:\t.*\n)+)", MAKEFILE, re.M)
    assert m, f"no recipe for `{target}` in the Makefile"
    return [row.strip().replace("$(PY)", "python3") for row in m.group(1).splitlines()]


def job(name):
    m = re.search(rf"^  {re.escape(name)}:\n((?:(?:    .*)?\n)+)", WORKFLOW, re.M)
    assert m, f"no job `{name}` in tests.yml"
    return m.group(1)


def commands(name):
    """The commands every run of a job runs: a step with its own `if:` doesn't count."""
    steps = re.split(r"^      - ", job(name), flags=re.M)[1:]
    return {row.strip().removeprefix("run: ") for step in steps if not re.search(r"^(?:        )?if:", step, re.M)
            for row in step.splitlines()}


def shellchecked(cmd):
    """The scripts a shellcheck command covers, its globs expanded."""
    return {p.relative_to(ROOT).as_posix() for arg in cmd.split()[3:] for p in ROOT.glob(arg)}


def test_python_job_runs_every_make_lint_check():
    lint, ci = recipe("lint"), commands("python-and-lint")
    parity = {f"python3 scripts/{name}.py check" for name in ("tokens", "icons", "contracts", "web_build")}
    assert parity <= set(lint)  # web_build.py took over diffjs.py: it checks app/diff.js in both pages
    shell = [cmd for cmd in lint if cmd.startswith("shellcheck -S warning ")]
    assert len(shell) == 1
    missing = [cmd for cmd in [*lint, *recipe("typecheck-py")] if cmd not in ci and cmd not in shell]
    assert not missing, f"`make` checks python-and-lint doesn't run: {missing}"
    ci_shell = next(cmd for cmd in ci if cmd.startswith("shellcheck -S warning "))
    assert shellchecked(shell[0]) and shellchecked(shell[0]) <= shellchecked(ci_shell)


def test_native_shards_run_every_make_test_ui_suite():
    suites = [cmd.removeprefix("python3 ") for cmd in recipe("test-ui")]
    assert "tests/test_uitest_relaunch.py" in suites
    sharded = [s for row in re.findall(r"^ +suites: (.+)$", job("macos-native-ui"), re.M) for s in row.split()]
    parts = [f"tests/test_uitest.py:{part}" for part in test_uitest.PARTS]
    assert sorted(sharded) == sorted([*parts, *(s for s in suites if s != "tests/test_uitest.py")])  # each in one shard, once
    # A change to a suite alone must start the job.
    paths = re.search(r"^ +(app_paths=\(.+?\))$", job("changes"), re.M | re.S)
    assert paths
    out = subprocess.run(["bash", "-c", f'set -f; {paths.group(1)}; printf "%s\\n" "${{app_paths[@]}}"'],
                         capture_output=True, text=True, check=True).stdout.split()
    assert all(any(fnmatch.fnmatch(s, p) for p in out) for s in suites)
    assert all((ROOT / p).exists() for p in out if "*" not in p)  # a renamed file can't drop out of the filter


def test_green_native_shards_stand_in_for_make_test_ui():
    name = re.search(r"^    name: (.+)$", job("macos-native-ui"), re.M)
    shards = re.findall(r"^ +- name: (\S+)\n +suites:", job("macos-native-ui"), re.M)
    assert name
    checks = {name.group(1).replace("${{ matrix.name }}", s) for s in shards}
    assert len(checks) == len(shards) > 1
    assert "test-ui" in tryout.ci_reusable_gates(checks)
    for missing in checks:  # one shard ran only part of the suite
        assert "test-ui" not in tryout.ci_reusable_gates(checks - {missing})


def _swiftc_inputs(args_str):
    """Non-flag path inputs to swiftc (fails closed on headers, quoted paths, or extra files)."""
    inputs = []
    tokens = iter(shlex.split(args_str))
    for tok in tokens:
        if tok == "-o":
            next(tokens, None)
        elif not tok.startswith("-"):
            inputs.append(tok)
    return inputs


def test_the_cached_swift_binary_is_keyed_on_all_it_is_built_from():
    native = job("macos-native-ui")
    compiled = re.search(r"^ +run: swiftc (.+)$", native, re.M)
    key = re.search(r"^ +key: greenlight-ci-(.+)$", native, re.M)
    assert compiled and key
    inputs = _swiftc_inputs(compiled.group(1))
    assert inputs and all(f"'{a}'" in key.group(1) for a in inputs)
    assert "'.github/workflows/tests.yml'" in key.group(1)  # the flags
    assert "env.MAC_IMAGE" in key.group(1)  # the toolchain
    # Fail closed on non-.swift inputs and quoted paths.
    assert _swiftc_inputs('-Onone -import-objc-header app/Bridge.h "app/Sources/App.swift" -o out') == [
        "app/Bridge.h",
        "app/Sources/App.swift",
    ]


def test_cached_tmux_keeps_homebrew_link_state_and_recovery():
    swift = job("macos-swift")
    assert "/opt/homebrew/bin/tmux" in swift
    assert "/opt/homebrew/var/homebrew/linked/tmux" in swift
    assert "rm -f /opt/homebrew/bin/tmux" in swift
    assert "brew link --overwrite tmux" in swift


@pytest.mark.parametrize("start, fixed_by, runner, calls", [
    ("ok", "", "github-hosted", []),  # a good cached copy
    ("missing", "install", "github-hosted", ["install tmux"]),
    ("broken", "reinstall", "github-hosted", ["install tmux", "reinstall tmux"]),  # a cached copy that lacks a dependency
    ("missing", "link", "github-hosted", ["install tmux", "reinstall tmux", "link --overwrite tmux"]),
    ("missing", "", "github-hosted", ["install tmux", "reinstall tmux", "link --overwrite tmux"]),  # nothing helps: fails
    ("missing", "", "self-hosted", []),  # never installs on our own Mac
])
def test_the_tmux_step_repairs_a_bad_cached_copy(tmp_path, start, fixed_by, runner, calls):
    step = textwrap.dedent(job("macos-swift").split("        name: Ensure tmux\n        run: |\n", 1)[1].split("\n      - ", 1)[0])
    brew_bin, log = tmp_path / "homebrew/bin", tmp_path / "calls"
    brew_bin.mkdir(parents=True)
    step = step.replace("/opt/homebrew", str(tmp_path / "homebrew"))
    assert "/opt/" not in step  # the real step deletes Homebrew's tmux: never run it on this machine
    log.write_text("")
    tmux = brew_bin / "tmux"
    good = "#!/bin/bash\necho tmux 3.7b\n"
    if start != "missing":
        tmux.write_text(good if start == "ok" else "#!/bin/bash\nexit 134\n")
        tmux.chmod(0o755)
    brew = brew_bin / "brew"
    brew.write_text(f'''#!/bin/bash
echo "$*" >> "{log}"
[ "$1" = "{fixed_by}" ] || exit 0
printf '{good.encode("unicode_escape").decode()}' > "{tmux}"
chmod 755 "{tmux}"
''')
    brew.chmod(0o755)
    tools = tmp_path / "tools"  # not /usr/bin: a system tmux there would hide the missing one
    tools.mkdir()
    for tool in ("rm", "chmod"):
        (tools / tool).symlink_to(shutil.which(tool))
    env = {"PATH": f"{brew_bin}:{tools}", "RUNNER_ENVIRONMENT": runner}
    p = subprocess.run([shutil.which("bash"), "-e", "-c", step], env=env, capture_output=True, text=True)
    assert log.read_text().splitlines() == calls
    assert (p.returncode == 0) is (start == "ok" or bool(fixed_by)), p.stdout + p.stderr


def test_gate_requires_both_jobs():
    gate = job("ci-gate")
    needs = re.search(r"^    needs: \[(.+)\]$", gate, re.M)
    assert needs and {"python-and-lint", "macos-native-ui"} <= set(needs.group(1).split(", "))
    assert "iphone" in needs.group(1).split(", ")
    assert "iphone-self" in needs.group(1).split(", ")
    assert "iphone-build" in needs.group(1).split(", ")
    assert "continue-on-error" not in WORKFLOW


@contextmanager
def _fake_github_api(routes):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status, payload = routes.get(self.path, (404, {"message": f"unexpected path {self.path}"}))
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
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
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _gate_env(api_url="", **overrides):
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_REPOSITORY": "cbarraford/greenlight",
        "IPHONE": "false", "IPHONE_MATRIX": "[]", "IPHONE_HOSTED_MATRIX": "[]", "IPHONE_SELF_MATRIX": "[]",
        "IPHONE_BUILD": "skipped", "IPHONE_UI": "skipped", "IPHONE_SELF": "skipped",
        "GITHUB_RUN_ID": "1001",
        "GITHUB_RUN_NUMBER": "101",
        "GITHUB_REF_NAME": "main",
        "GITHUB_API_URL": api_url,
        "GH_TOKEN": "test-token" if api_url else "",
        **dict.fromkeys(("APP", "NATIVE", "PAGE", "PERF"), "true"),
        **dict.fromkeys(("CHANGES", "PY", "JS", "PERF_GATE", "SWIFT", "NATIVE_UI"), "success"),
    }
    env.update(overrides)
    return env


def _superseded_routes(job_names, *, cur_steps=(), newer_runs=((2002, 102, None),)):
    routes = {
        "/repos/cbarraford/greenlight/actions/runs/1001/jobs?per_page=100": (
            200,
            {"jobs": [{"name": n, "conclusion": "cancelled", "steps": list(cur_steps)} for n in job_names]},
        ),
        "/repos/cbarraford/greenlight/actions/workflows/tests.yml/runs?branch=main&event=push&per_page=100": (
            200,
            {"workflow_runs": [{"id": rid, "run_number": rnum} for rid, rnum, _ in newer_runs]},
        ),
    }
    for rid, _, conclusion in newer_runs:
        routes[f"/repos/cbarraford/greenlight/actions/runs/{rid}/jobs?per_page=100"] = (
            200,
            {"jobs": [{"name": n, "conclusion": conclusion} for n in job_names]},
        )
    return routes


@pytest.mark.parametrize("mac_job, job_names", [
    ("SWIFT", ["macos-swift (swift)"]),
    ("NATIVE_UI", NATIVE_SHARDS),
])
@pytest.mark.parametrize("event, attempt, result, passes", [
    ("pull_request", "1", "success", True), ("push", "1", "success", True),
    ("push", "1", "cancelled", True),  # a newer main push replaced it while it waited
    ("push", "2", "cancelled", False), ("pull_request", "1", "cancelled", False),
    ("push", "1", "failure", False), ("push", "1", "skipped", False),
])
def test_gate_excuses_only_a_mac_job_a_newer_main_push_replaced(mac_job, job_names, event, attempt, result, passes):
    script = textwrap.dedent(job("ci-gate").split("        run: |\n", 1)[1])
    with _fake_github_api(_superseded_routes(job_names)) as api_url:
        env = _gate_env(api_url, GITHUB_EVENT_NAME=event, GITHUB_RUN_ATTEMPT=attempt, **{mac_job: result})
        p = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert (p.returncode == 0) is passes, p.stdout + p.stderr


@pytest.mark.parametrize("mac_job, job_names", [
    ("SWIFT", ["macos-swift (swift)"]),
    ("NATIVE_UI", NATIVE_SHARDS),
])
@pytest.mark.parametrize("scenario", [
    "older_push_only", "newer_push_skipped", "newer_push_cancelled", "newer_push_action_required",
    "started_before_cancel", "api_error", "missing_context",
])
def test_gate_rejects_unverified_main_push_cancellations(mac_job, job_names, scenario):
    script = textwrap.dedent(job("ci-gate").split("        run: |\n", 1)[1])
    if scenario == "older_push_only":
        routes = _superseded_routes(job_names, newer_runs=((2000, 100, "success"),))
    elif scenario == "newer_push_skipped":
        routes = _superseded_routes(job_names, newer_runs=((2002, 102, "skipped"),))
    elif scenario == "newer_push_cancelled":
        routes = _superseded_routes(job_names, newer_runs=((2002, 102, "cancelled"),))
    elif scenario == "newer_push_action_required":
        routes = _superseded_routes(job_names, newer_runs=((2002, 102, "action_required"),))
    elif scenario == "started_before_cancel":
        routes = _superseded_routes(job_names, cur_steps=[{"name": "Set up job"}])
    else:
        routes = {"/repos/cbarraford/greenlight/actions/runs/1001/jobs?per_page=100": (500, {"message": "boom"})}
    with _fake_github_api(routes) as api_url:
        env = _gate_env("" if scenario == "missing_context" else api_url, **{mac_job: "cancelled"})
        p = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert p.returncode != 0, p.stdout + p.stderr


def test_gate_finds_the_replacement_behind_a_cancelled_run_and_many_that_skipped_the_mac_jobs():
    script = textwrap.dedent(job("ci-gate").split("        run: |\n", 1)[1])
    # Run 102 cancelled, run 103 succeeded, then 20 newer runs skipped their Mac jobs (newest first, like GitHub's API).
    newer = [(2023 - i, 123 - i, "skipped") for i in range(20)] + [(2003, 103, "success"), (2002, 102, "cancelled")]
    with _fake_github_api(_superseded_routes(["macos-swift (swift)"], newer_runs=newer)) as api_url:
        p = subprocess.run(["bash", "-e", "-c", script], env=_gate_env(api_url, SWIFT="cancelled"),
                           capture_output=True, text=True)
    assert p.returncode == 0 and "#103" in p.stdout, p.stdout + p.stderr


def test_gate_rejects_partial_native_shard_supersession_and_app_false_cancel():
    script = textwrap.dedent(job("ci-gate").split("        run: |\n", 1)[1])
    routes = _superseded_routes(NATIVE_SHARDS)
    routes["/repos/cbarraford/greenlight/actions/runs/2002/jobs?per_page=100"] = (
        200,
        {"jobs": [{"name": NATIVE_SHARDS[0], "conclusion": None}]},
    )
    with _fake_github_api(routes) as api_url:
        p = subprocess.run(["bash", "-e", "-c", script], env=_gate_env(api_url, NATIVE_UI="cancelled"),
                           capture_output=True, text=True)
        assert p.returncode != 0, p.stdout + p.stderr
        p2 = subprocess.run(["bash", "-e", "-c", script], env=_gate_env(api_url, APP="false", SWIFT="cancelled"),
                            capture_output=True, text=True)
        assert p2.returncode != 0, p2.stdout + p2.stderr


def test_superseded_mac_job_names_match_workflow_definitions():
    swift_name = re.search(r"^    name: (.+)$", job("macos-swift"), re.M)
    native_name = re.search(r"^    name: (.+)$", job("macos-native-ui"), re.M)
    shards = re.findall(r"^ +- name: (\S+)\n +suites:", job("macos-native-ui"), re.M)
    assert swift_name and native_name and shards
    prefix = native_name.group(1).split("${{", 1)[0]
    named = {k: set(re.findall(r'"([^"]+)"', v)) for k, v in re.findall(r"^ +(swift|native) = (\{[^}]+\})$", job("changes"), re.M)}
    assert named == {"swift": {swift_name.group(1)}, "native": {f"{prefix}{s})" for s in shards}}
    assert f'"{swift_name.group(1)}"' in job("ci-gate") and f'"{prefix}"' in job("ci-gate")


def test_changes_filter_skips_a_late_main_push_only_when_newer_runs_scheduled_the_same_mac_jobs(tmp_path):
    flt = textwrap.dedent(WORKFLOW.split("      - id: filter", 1)[1].split("run: |\n", 1)[1].split("\n      - id: route", 1)[0])

    def run_filter(jobs_by_run, *, attempt="1", runs_status=200, error_runs=()):
        # Newest first, like GitHub's API. Run N has id 2000+N; this push is run 101.
        numbers = sorted({*jobs_by_run, *error_runs}, reverse=True)
        repo = "/repos/cbarraford/greenlight/actions"
        routes = {f"{repo}/workflows/tests.yml/runs?branch=main&event=push&per_page=100":
                  (runs_status, {"workflow_runs": [{"id": 2000 + n, "run_number": n} for n in numbers]})}
        for n, jobs in jobs_by_run.items():
            listed = [{"name": name, "conclusion": conclusion} for name, conclusion in jobs.items()]
            routes[f"{repo}/runs/{2000 + n}/jobs?per_page=100"] = (200, {"jobs": listed})
        for n in error_runs:
            routes[f"{repo}/runs/{2000 + n}/jobs?per_page=100"] = (500, {"message": "boom"})
        out = tmp_path / "out"
        out.write_text("")
        with _fake_github_api(routes) as api_url:
            env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GITHUB_OUTPUT": str(out),
                   "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": attempt, "GITHUB_REF_NAME": "main",
                   "GITHUB_REPOSITORY": "cbarraford/greenlight", "GITHUB_RUN_NUMBER": "101",
                   "GITHUB_API_URL": api_url, "GH_TOKEN": "test-token"}
            subprocess.run(["bash", "-ec", flt], cwd=tmp_path, env=env, check=True)
        return dict(line.split("=", 1) for line in out.read_text().splitlines())

    every = {"app": "true", "native": "true", "page": "true", "perf": "true"}
    no_mac = {**every, "app": "false", "native": "false"}
    swift, (floors, settings, multi) = "macos-swift (swift)", NATIVE_SHARDS
    ok = {"changes": "success"}
    waiting = {**ok, **dict.fromkeys([swift, *NATIVE_SHARDS])}

    # No newer run ([skip ci]), an older one, or a newer one that scheduled no Mac job: this push runs them all.
    for jobs_by_run in (
        {}, {100: waiting}, {102: {"changes": None}}, {102: {**waiting, "changes": "failure"}},
        {102: {**ok, swift: "skipped", "macos-swift (native-ui-${{ matrix.name }})": "skipped"}},
    ):
        assert run_filter(jobs_by_run) == every, jobs_by_run
    # One that scheduled only some: this push must not replace those, and runs the rest.
    for conclusion in ("cancelled", "action_required"):
        assert run_filter({102: {**waiting, swift: conclusion}}) == {**every, "native": "false"}, conclusion
    assert run_filter({102: {**ok, swift: None, floors: None, settings: None}}) == {**every, "app": "false"}
    assert run_filter({102: waiting}, runs_status=500) == every
    assert run_filter({}, error_runs=(102,)) == every

    # A newer run scheduled them all: this push skips its own. A rerun of it still runs everything.
    for conclusion in (None, "success", "failure", "timed_out"):
        assert run_filter({102: {**ok, **dict.fromkeys([swift, *NATIVE_SHARDS], conclusion)}}) == no_mac, conclusion
    assert run_filter({102: waiting}, attempt="2") == every

    # Several newer runs may cover them between them, past an unreadable run or a long backlog.
    assert run_filter({102: {**waiting, swift: "cancelled", floors: "cancelled", settings: "cancelled"}, 104: {**waiting, multi: "cancelled"}}, error_runs=(103,)) == no_mac
    backlog = {n: {**ok, swift: "skipped"} for n in range(102, 132)}
    assert run_filter({**backlog, 132: waiting}) == no_mac


def _make_fake_setup_python(bin_dir, *, managed_py, log_file, with_flock=True):
    bin_dir.mkdir(parents=True, exist_ok=True)
    real_exe = os.path.realpath(sys.executable)
    managed_py.parent.mkdir(parents=True, exist_ok=True)
    managed_py.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        set -euo pipefail
        if [ "${{1:-}}" = "-m" ] && [ "${{2:-}}" = "venv" ]; then
          vdir="$3"
          mkdir -p "$vdir/bin"
          printf 'managed-3.14\\n' > "$vdir/python-source"
          cat > "$vdir/bin/pip" <<'PIP'
        #!/bin/bash
        printf 'managed-pip %s\\n' "$*" >> "{log_file}"
        PIP
          chmod 755 "$vdir/bin/pip"
          exit 0
        fi
        exec "{real_exe}" "$@"
    """))
    managed_py.chmod(0o755)

    py = bin_dir / "python3"
    py.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        set -euo pipefail
        if [ "${{1:-}}" = "-c" ]; then
          exec "{real_exe}" "$@"
        fi
        if [ "${{1:-}}" = "-m" ] && [ "${{2:-}}" = "venv" ]; then
          vdir="$3"
          mkdir -p "$vdir/bin"
          printf 'system-py\\n' > "$vdir/python-source"
          cat > "$vdir/bin/pip" <<'PIP'
        #!/bin/bash
        printf 'sys-pip %s\\n' "$*" >> "{log_file}"
        case "$*" in
          *uv==*)
            cat > "$(dirname "$0")/uv" <<'UV'
        #!/bin/bash
        set -euo pipefail
        printf 'uv %s\\n' "$*" >> "{log_file}"
        if [ "${{1:-}}" = "python" ] && [ "${{2:-}}" = "find" ]; then
          printf '%s\\n' "{managed_py}"
        fi
        UV
            chmod 755 "$(dirname "$0")/uv"
            ;;
        esac
        PIP
          chmod 755 "$vdir/bin/pip"
          exit 0
        fi
        exec "{real_exe}" "$@"
    """))
    py.chmod(0o755)
    if with_flock and shutil.which("flock") is None:
        # Portable flock stub on macOS (which lacks flock(1)); Linux exercises the real flock -x 9 path.
        flock = bin_dir / "flock"
        flock.write_text("#!/bin/bash\nexit 0\n")
        flock.chmod(0o755)
    return py


def test_setup_py_ci_uv_python_cache_isolation_reuse_and_cleanup(tmp_path):
    script = textwrap.dedent(ACTION_SETUP_PY.split("      run: |\n", 1)[1])
    home = tmp_path / "home"
    home.mkdir()
    log_file = tmp_path / "calls.log"
    managed_py = tmp_path / "uv-python/3.14/bin/python3"
    py = _make_fake_setup_python(tmp_path / "sys-bin", managed_py=managed_py, log_file=log_file, with_flock=True)

    def run_action(*, bin_dir=py.parent, python_ver="", runner_env="self-hosted", path_override=None):
        gh_path = tmp_path / f"gh_path_{python_ver or 'sys'}_{runner_env or 'hosted'}_{bin_dir.name}"
        gh_path.write_text("")
        env = {
            "PATH": path_override if path_override is not None else f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(home),
            "RUNNER_ENVIRONMENT": runner_env,
            "RUNNER_TEMP": str(tmp_path / "temp"),
            "GITHUB_PATH": str(gh_path),
            "MINIMAL": "false",
            "WITH_WORKTRUNK": "false",
            "PYTHON": python_ver,
        }
        subprocess.run(["bash", "-ec", script], cwd=ROOT, env=env, check=True)
        return Path(gh_path.read_text().strip())

    # 1. Empty PYTHON uses runner python3; PYTHON=3.14 bootstraps uv, isolates cache key, and cleans up .uv venv.
    venv_sys = run_action(python_ver="")
    assert (venv_sys.parent / "python-source").read_text().strip() == "system-py"
    sys_calls = log_file.read_text().splitlines()
    assert len(sys_calls) == 1 and sys_calls[0].startswith("sys-pip ")

    venv_314 = run_action(python_ver="3.14")
    assert venv_314 != venv_sys
    assert (venv_314.parent / "python-source").read_text().strip() == "managed-3.14"
    assert not (venv_314.parent.parent / f"{venv_314.parent.name}.uv").exists()
    calls_after_314 = log_file.read_text().splitlines()
    assert any(line.startswith("uv python install -q --no-bin --upgrade 3.14") for line in calls_after_314)
    assert any(line.startswith("uv python find --managed-python --no-project 3.14") for line in calls_after_314)
    assert any(line.startswith("managed-pip ") for line in calls_after_314)

    # 2. Repeat calls for each version hit cache with zero new pip/uv calls.
    assert run_action(python_ver="") == venv_sys
    assert run_action(python_ver="3.14") == venv_314
    assert log_file.read_text().splitlines() == calls_after_314

    # 3. Non-self-hosted runners and self-hosted hosts lacking flock fall back to RUNNER_TEMP/venv and clean up .uv.
    venv_hosted = run_action(python_ver="3.14", runner_env="github-hosted")
    assert venv_hosted == tmp_path / "temp/venv/bin"
    assert (venv_hosted.parent / "python-source").read_text().strip() == "managed-3.14"
    assert not (tmp_path / "temp/venv.uv").exists()

    no_flock_bin = tmp_path / "no-flock-bin"
    _make_fake_setup_python(no_flock_bin, managed_py=managed_py, log_file=log_file, with_flock=False)
    for tool in ("bash", "cat", "chmod", "dirname", "mkdir", "rm", "touch"):
        found = shutil.which(tool)
        assert found, f"missing POSIX tool {tool}"
        (no_flock_bin / tool).symlink_to(found)
    venv_no_flock = run_action(bin_dir=no_flock_bin, python_ver="3.14", runner_env="self-hosted",
                               path_override=str(no_flock_bin))
    assert venv_no_flock == tmp_path / "temp/venv/bin"
    assert not (tmp_path / "temp/venv.uv").exists()


def test_iphone_catch_all_keeps_the_full_hour():
    assert "timeout-minutes: ${{ matrix.shard == 'remaining' && 60 || 45 }}" in job("iphone")


def test_only_the_chat_shards_wait_longer_for_a_screen():
    import iphone_ci

    longer = {name: str(cfg["show_secs"]) for name, cfg in iphone_ci.SHARDS.items() if cfg["show_secs"] != 15}
    assert longer == {"chief": "30", "live": "30"}
    assert "SHOW_SECS: ${{ matrix.show_secs || 15 }}" in job("iphone") and '--show-secs "$SHOW_SECS"' in job("iphone")


def test_iphone_build_cache_and_artifact_handoff():
    # The shared iOS build cache key must cover ios/**, all three Mac-shared Swift files, scripts/ios.py, and tests.yml.
    build_job = job("iphone-build")
    for src in (
        "ios/**",
        "app/Sources/Tokens.swift",
        "app/Sources/LiveWebSocket.swift",
        "app/Sources/GeminiLive.swift",
        "scripts/ios.py",
        ".github/workflows/tests.yml",
    ):
        assert f"'{src}'" in build_job
    # Partial reruns skip iphone-build; shards must download via iphone-build's job output, not github.run_attempt.
    assert "artifact: ${{ steps.xcode.outputs.artifact }}" in build_job
    assert "name: ${{ steps.xcode.outputs.artifact }}" in build_job
    assert "if: failure()" in build_job and "~/.greenlight/ios/logs" in build_job
    iphone_job = job("iphone")
    for section in (build_job, iphone_job):
        upload = section.split("- name: Upload failure diagnostics", 1)[1]
        assert "if: failure() && runner.environment == 'github-hosted'" in upload
    assert "xcode_ver: ${{ steps.xcode.outputs.xcode_ver }}" in build_job
    assert "BUILD_XCODE: ${{ needs.iphone-build.outputs.xcode_ver }}" in iphone_job
    assert "name: ${{ needs.iphone-build.outputs.artifact }}" in iphone_job
    download_block = iphone_job.split("- name: Download built iPhone test products", 1)[1].split("- name: Run the tests", 1)[0]
    assert "github.run_attempt" not in download_block


@pytest.mark.parametrize("build_result", ["success", "failure", "skipped"])
@pytest.mark.parametrize("hosted_result", ["success", "failure", "skipped", "cancelled", ""])
@pytest.mark.parametrize("self_result", ["success", "failure", "skipped", "cancelled", ""])
@pytest.mark.parametrize("split_mode", ["hosted_only", "self_only", "split"])
def test_required_iphone_matrix_must_pass(build_result, hosted_result, self_result, split_mode):
    gate = job("ci-gate")
    assert "iphone-test-route" in gate.split("needs:", 1)[1].splitlines()[0]
    assert "IPHONE_BUILD: ${{ needs.iphone-build.result }}" in gate
    assert "IPHONE_UI: ${{ needs.iphone.result }}" in gate
    assert "IPHONE_SELF: ${{ needs.iphone-self.result }}" in gate
    assert "IPHONE_MATRIX: ${{ needs.changes.outputs.iphone_matrix }}" in gate
    assert "IPHONE_HOSTED_MATRIX: ${{ needs.iphone-test-route.outputs.iphone_hosted_matrix || needs.changes.outputs.iphone_matrix }}" in gate
    assert "IPHONE_SELF_MATRIX: ${{ needs.iphone-test-route.outputs.iphone_self_matrix || '[]' }}" in gate
    assert "if: needs.changes.outputs.iphone == 'true'" in job("iphone-build")
    assert "if: needs.changes.outputs.iphone == 'true'" in job("iphone")
    assert "needs.changes.outputs.iphone == 'true'" in job("iphone-self")
    script = textwrap.dedent(gate.split("        run: |\n", 1)[1])
    full_m = '[{"shard":"remaining"},{"shard":"board"}]'
    hosted_m, self_m, want = {
        "hosted_only": (full_m, "[]", ("success", "skipped")),
        "self_only": ("[]", full_m, ("skipped", "success")),
        "split": ('[{"shard":"board"}]', '[{"shard":"remaining"}]', ("success", "success")),
    }[split_mode]
    env = _gate_env(
        GITHUB_EVENT_NAME="pull_request",
        IPHONE="true",
        IPHONE_MATRIX=full_m,
        IPHONE_HOSTED_MATRIX=hosted_m,
        IPHONE_SELF_MATRIX=self_m,
        IPHONE_BUILD=build_result,
        IPHONE_UI=hosted_result,
        IPHONE_SELF=self_result,
    )
    p = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert (p.returncode == 0) is (build_result == "success" and (hosted_result, self_result) == want), p.stdout + p.stderr


def test_ci_gate_rejects_dropped_iphone_shard_coverage():
    gate = job("ci-gate")
    script = textwrap.dedent(gate.split("        run: |\n", 1)[1])
    full_m = '[{"shard":"remaining"},{"shard":"board"}]'
    # Hosted matrix has only 'board' while self-hosted output fell back to '[]': gate must fail.
    env = _gate_env(
        GITHUB_EVENT_NAME="pull_request",
        IPHONE="true",
        IPHONE_MATRIX=full_m,
        IPHONE_HOSTED_MATRIX='[{"shard":"board"}]',
        IPHONE_SELF_MATRIX="[]",
        IPHONE_BUILD="success",
        IPHONE_UI="success",
        IPHONE_SELF="skipped",
    )
    p = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert p.returncode != 0, "gate must reject missing self-hosted shards when hosted only ran a subset"
    assert "do not cover selected shards" in p.stderr


@pytest.mark.parametrize(
    ("overrides", "err_substring"),
    [
        ({"IPHONE_MATRIX": ""}, "Missing IPHONE_MATRIX"),
        ({"IPHONE_HOSTED_MATRIX": ""}, "Missing IPHONE_HOSTED_MATRIX"),
        ({"IPHONE_SELF_MATRIX": ""}, "Missing IPHONE_SELF_MATRIX"),
        ({"IPHONE_MATRIX": "[{}]"}, "Invalid IPHONE_MATRIX"),
        ({"IPHONE_HOSTED_MATRIX": "{}"}, "Invalid IPHONE_HOSTED_MATRIX"),
        ({"IPHONE_SELF_MATRIX": "[1]"}, "Invalid IPHONE_SELF_MATRIX"),
        ({"IPHONE_MATRIX": "not-json"}, ""),
        (
            {
                "IPHONE_MATRIX": "[]",
                "IPHONE_HOSTED_MATRIX": "[]",
                "IPHONE_SELF_MATRIX": "[]",
                "IPHONE_UI": "skipped",
                "IPHONE_SELF": "skipped",
            },
            "IPHONE=true with empty IPHONE_MATRIX",
        ),
    ],
)
def test_ci_gate_rejects_invalid_or_empty_iphone_matrices(overrides, err_substring):
    gate = job("ci-gate")
    script = textwrap.dedent(gate.split("        run: |\n", 1)[1])
    full_m = '[{"shard":"remaining"},{"shard":"board"}]'
    env = _gate_env(
        **{
            "GITHUB_EVENT_NAME": "pull_request",
            "IPHONE": "true",
            "IPHONE_MATRIX": full_m,
            "IPHONE_HOSTED_MATRIX": full_m,
            "IPHONE_SELF_MATRIX": "[]",
            "IPHONE_BUILD": "success",
            "IPHONE_UI": "success",
            "IPHONE_SELF": "skipped",
            **overrides,
        }
    )
    p = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert p.returncode != 0, f"gate must reject {overrides}: {p.stdout}{p.stderr}"
    if err_substring:
        assert err_substring in p.stderr, p.stderr
