"""CI runs what the Makefile runs: a check in `make lint`, `typecheck-py` or `test-ui` can't be missing from tests.yml."""
from contextlib import contextmanager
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
    shared = re.search(r"^ +(shared=\(.+\))$", job("changes"), re.M)
    assert shared
    out = subprocess.run(["bash", "-c", f'{shared.group(1)}; printf "%s\\n" "${{shared[@]}}"'],
                         capture_output=True, text=True, check=True).stdout
    assert set(suites) <= set(out.split())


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


def test_gate_requires_both_jobs():
    gate = job("ci-gate")
    needs = re.search(r"^    needs: \[(.+)\]$", gate, re.M)
    assert needs and {"python-and-lint", "macos-native-ui"} <= set(needs.group(1).split(", "))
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
        "GITHUB_RUN_ID": "1001",
        "GITHUB_RUN_NUMBER": "101",
        "GITHUB_REF_NAME": "main",
        "GITHUB_API_URL": api_url,
        "GH_TOKEN": "test-token" if api_url else "",
        **dict.fromkeys(("APP", "NATIVE", "PERF"), "true"),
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


def test_gate_handles_chained_cancellations_and_many_doc_pushes_after_replacement():
    script = textwrap.dedent(job("ci-gate").split("        run: |\n", 1)[1])
    # Run 102 cancelled, run 103 succeeded, followed by 20 newer doc-only (skipped) runs (newest-first, like GitHub API).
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


def test_changes_filter_skips_stale_main_push_only_when_newer_run_scheduled_mac_jobs(tmp_path):
    changes_job = job("changes")
    # Keep changes's native shard list in exact parity with macos-native-ui's matrix.
    matrix_shards = {
        f"macos-swift (native-ui-{s})"
        for s in re.findall(r"^ +- name: (\S+)\n +suites:", job("macos-native-ui"), re.M)
    }
    m = re.search(r"native_shards = (\{[^}]+\})", changes_job)
    assert m and set(re.findall(r'"([^"]+)"', m.group(1))) == matrix_shards

    flt = textwrap.dedent(WORKFLOW.split("      - id: filter", 1)[1].split("run: |\n", 1)[1].split("\n  python-and-lint:", 1)[0])
    work = tmp_path / "work"
    work.mkdir()
    base_env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=work, env=base_env, capture_output=True, text=True, check=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "--allow-empty", "-qm", "base")
    sha_a = git("rev-parse", "HEAD")
    (work / "app/Sources").mkdir(parents=True)
    (work / "app/Sources/App.swift").write_text("v1\n")
    git("add", ".")
    git("commit", "-qm", "B touches app and native")
    sha_b = git("rev-parse", "HEAD")

    def run_filter(runs_payload, jobs_by_run=None, *, attempt="1", runs_status=200, error_runs=()):
        routes = {
            "/repos/cbarraford/greenlight/actions/workflows/tests.yml/runs?branch=main&event=push&per_page=100": (
                runs_status,
                runs_payload,
            ),
        }
        for rid, jobs in (jobs_by_run or {}).items():
            routes[f"/repos/cbarraford/greenlight/actions/runs/{rid}/jobs?per_page=100"] = (200, {"jobs": jobs})
        for rid in error_runs:
            routes[f"/repos/cbarraford/greenlight/actions/runs/{rid}/jobs?per_page=100"] = (500, {"message": "boom"})
        out = tmp_path / "out"
        out.write_text("")
        with _fake_github_api(routes) as api_url:
            env = {**base_env, "GITHUB_OUTPUT": str(out), "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": attempt,
                   "GITHUB_REF_NAME": "main", "GITHUB_REPOSITORY": "cbarraford/greenlight", "GITHUB_RUN_NUMBER": "101",
                   "GITHUB_API_URL": api_url, "GH_TOKEN": "test-token", "GITHUB_SHA": sha_b, "BEFORE": sha_a}
            subprocess.run(["bash", "-ec", flt], cwd=work, env=env, check=True)
        return dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)

    chg_ok = {"name": "changes", "status": "completed", "conclusion": "success"}
    chg_fail = {"name": "changes", "status": "completed", "conclusion": "failure"}
    chg_running = {"name": "changes", "status": "in_progress", "conclusion": None}

    # [skip ci] (no newer run), API 500, cancelled Mac jobs, failed/in-progress changes, skipped or action_required Swift: keep both true.
    for payload, jobs, status in [
        ({"workflow_runs": []}, {}, 200),
        ({"message": "boom"}, {}, 500),
        ({"workflow_runs": [{"id": 2002, "run_number": 102, "conclusion": "cancelled"}]},
         {2002: [chg_ok, {"name": "macos-swift (swift)", "conclusion": "cancelled"}]}, 200),
        ({"workflow_runs": [{"id": 2002, "run_number": 102, "conclusion": "failure"}]}, {2002: [chg_fail]}, 200),
        ({"workflow_runs": [{"id": 2002, "run_number": 102, "conclusion": None}]},
         {2002: [chg_running, {"name": "macos-swift (swift)", "conclusion": None}]}, 200),
        ({"workflow_runs": [{"id": 2002, "run_number": 102, "conclusion": "success"}]},
         {2002: [chg_ok, {"name": "macos-swift (swift)", "conclusion": "skipped"}]}, 200),
        ({"workflow_runs": [{"id": 2002, "run_number": 102, "conclusion": "action_required"}]},
         {2002: [chg_ok, {"name": "macos-swift (swift)", "conclusion": "action_required"}]}, 200),
    ]:
        res = run_filter(payload, jobs, runs_status=status)
        assert res["app"] == "true" and res["native"] == "true", (payload, jobs, res)

    # Newer run with completed changes + queued Swift (e.g. multi-commit push): attempt 1 skips Swift only; attempt 2 runs both.
    swift_payload = {"workflow_runs": [{"id": 2002, "run_number": 102, "conclusion": None}]}
    swift_jobs = {2002: [chg_ok, {"name": "macos-swift (swift)", "conclusion": None}]}
    r1 = run_filter(swift_payload, swift_jobs, attempt="1")
    assert r1["app"] == "false" and r1["native"] == "true"
    r2 = run_filter(swift_payload, swift_jobs, attempt="2")
    assert r2["app"] == "true" and r2["native"] == "true"

    # Partial API failure on run 103 must not discard Swift coverage already confirmed on run 102 (including partially-cancelled runs).
    partial_err_payload = {"workflow_runs": [{"id": 2003, "run_number": 103, "conclusion": None},
                                             {"id": 2002, "run_number": 102, "conclusion": "cancelled"}]}
    partial_err_jobs = {2002: [chg_ok, {"name": "macos-swift (swift)", "conclusion": "success"},
                               {"name": NATIVE_SHARDS[0], "conclusion": "cancelled"}]}
    r_err = run_filter(partial_err_payload, partial_err_jobs, error_runs=(2003,))
    assert r_err["app"] == "false" and r_err["native"] == "true"

    # 26 intervening docs-only pushes before a newer Swift run must still find the replacement without truncating at 25.
    backlog_runs = [{"id": 2028, "run_number": 128, "conclusion": None}] + [
        {"id": 2002 + i, "run_number": 102 + i, "conclusion": "success"} for i in range(26)
    ]
    backlog_jobs = {2002 + i: [chg_ok, {"name": "macos-swift (swift)", "conclusion": "skipped"}] for i in range(26)}
    backlog_jobs[2028] = [chg_ok, {"name": "macos-swift (swift)", "conclusion": None}]
    r_backlog = run_filter({"workflow_runs": backlog_runs}, backlog_jobs)
    assert r_backlog["app"] == "false" and r_backlog["native"] == "true"

    # Partial native shards (only one) keeps native=true; full coverage across runs skips both app and native.
    partial_jobs = {2002: [chg_ok, {"name": "macos-swift (swift)", "conclusion": None},
                           {"name": NATIVE_SHARDS[0], "conclusion": None}]}
    r_partial = run_filter(swift_payload, partial_jobs, attempt="1")
    assert r_partial["app"] == "false" and r_partial["native"] == "true"

    chained_payload = {"workflow_runs": [{"id": 2003, "run_number": 103, "conclusion": None},
                                         {"id": 2002, "run_number": 102, "conclusion": None}]}
    chained_jobs = {
        2002: [chg_ok, {"name": "macos-swift (swift)", "conclusion": "cancelled"},
               {"name": "macos-swift (native-ui-multi)", "conclusion": "success"}],
        2003: [chg_ok, {"name": "macos-swift (swift)", "conclusion": None},
               *({"name": n, "conclusion": None} for n in NATIVE_SHARDS[:2])],
    }
    r_both = run_filter(chained_payload, chained_jobs, attempt="1")
    assert r_both["app"] == "false" and r_both["native"] == "false"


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
    assert any(line.startswith("uv python install -q --no-bin 3.14") for line in calls_after_314)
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
