"""Unit tests for test/coverage harness scripts: run_py_tests.py, js_coverage.py, swift_coverage.py, coverage_summary.py."""
import contextlib
import json
import os
import random
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import coverage_summary  # noqa: E402
import js_coverage  # noqa: E402
import run_js_tests  # noqa: E402
import run_py_tests  # noqa: E402
import swift_coverage  # noqa: E402


def test_parse_coverage_xml_emit_thresholds_and_prepare_cov_env(tmp_path):
    xml = tmp_path / "cov.xml"
    xml.write_text(
        '<coverage line-rate="0.85" branch-rate="0.75" lines-covered="17" lines-valid="20" branches-covered="6" branches-valid="8">'
        '<packages><package><classes>'
        '<class filename="foo.py"><lines>'
        '<line number="1" hits="1"/><line number="2" hits="0"/><line number="3" hits="2"/>'
        '</lines></class>'
        '</classes></package></packages></coverage>'
    )
    parsed = run_py_tests.parse_coverage_xml(xml)
    assert parsed["line_pct"] == 85.0 and parsed["branch_pct"] == 75.0
    assert parsed["files"]["foo.py"] == {"covered": 2, "total": 3, "pct": 66.67}

    env = run_py_tests._prepare_cov_env(tmp_path / "covdir")
    assert (tmp_path / "covdir" / "site" / "sitecustomize.py").is_file()
    assert str(tmp_path / "covdir" / "site") in env["PYTHONPATH"]
    assert env["COVERAGE_FILE"].endswith(".coverage")

    out_json = tmp_path / "summary.json"
    with mock.patch.object(run_py_tests.subprocess, "run", return_value=subprocess.CompletedProcess(["cov"], 0)):
        errs_ok = run_py_tests._emit_coverage(xml, env, json_path=out_json, fail_under=80.0, min_file=60.0)
        assert errs_ok == []
        assert json.loads(out_json.read_text())["line_pct"] == 85.0

        errs_fail = run_py_tests._emit_coverage(xml, env, fail_under=90.0, min_file=70.0)
        assert len(errs_fail) == 2


def test_js_probes_use_v8_offsets_after_astral_characters_and_crlf():
    source = "// 🧭\r\n  a()\r\n  b('🚀')\r\nc()"
    probes = js_coverage._line_probes(source)
    assert probes == [(1, 9, 12), (2, 16, 23), (3, 25, 28)]
    ranges = [
        {"startOffset": 0, "endOffset": 28, "count": 9},
        {"startOffset": 9, "endOffset": 23, "count": 2},
        {"startOffset": 16, "endOffset": 23, "count": 0},
        {"startOffset": 25, "endOffset": 27, "count": 0},  # only part of the line
    ]
    hits = {}
    js_coverage._apply_v8_ranges(probes, [{"ranges": ranges}], hits, 20)
    assert hits == {21: 2, 22: 0, 23: 9}


def test_js_range_sweep_matches_full_search_including_ties_and_overlaps():
    rng = random.Random(4539)
    probes = [(i, i * 10 + 2, i * 10 + 7) for i in range(80)]
    hits, expected = {}, {}
    for _ in range(6):
        ranges = [(rng.randrange(800), rng.randrange(1, 85), rng.randrange(5)) for _ in range(300)]
        # Same-width overlaps prefer the later start. The last duplicate wins.
        ranges.extend([(2, 7, 1), (0, 7, 2), (2, 7, 3), (2, 0, 4)])
        entries = [{"startOffset": a, "endOffset": a + width, "count": c} for a, width, c in ranges]
        js_coverage._apply_v8_ranges(probes, [{"ranges": entries[:99]}, {"ranges": entries[99:]}], hits, 5)
        for i, first, last in probes:
            matches = [(width, -a, -order, c) for order, (a, width, c) in enumerate(ranges)
                       if a <= first and a + width >= last]
            if matches:
                expected[i + 5] = max(expected.get(i + 5, 0), min(matches)[-1])
        assert hits == expected


def test_js_coverage_aggregation_lcov_and_cli(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    dash_src = "function a() {\n  return 1;\n}\nfunction b() {\n  return 2;\n}\na();\n"
    (app_dir / "dashboard.html").write_text(f"<html>\n<body>\n<script>\n{dash_src}</script>\n</body>\n</html>\n")
    (app_dir / "terminal.html").write_text("<html><script>const x = 1;</script></html>")
    (app_dir / "stage.html").write_text("<html><script>const y = 2;</script></html>")

    cov_dir = tmp_path / "v8"
    cov_dir.mkdir()
    b_start = dash_src.index("function b()")
    b_end = dash_src.index("a();")
    (cov_dir / "v8-1-1.json").write_text(json.dumps([{
        "url": "file:///tmp/x/dashboard.html",
        "source": dash_src,
        "functions": [
            {"functionName": "", "ranges": [{"startOffset": 0, "endOffset": len(dash_src), "count": 1}]},
            {"functionName": "b", "ranges": [{"startOffset": b_start, "endOffset": b_end, "count": 0}]},
        ],
    }]))
    summary = js_coverage.aggregate_v8_coverage(cov_dir, root=tmp_path)
    dash = summary["files"]["app/dashboard.html"]
    assert dash["covered"] == 3 and dash["total"] == 5 and dash["pct"] == 60.0
    assert dash["missed_lines"] == [7, 8]

    lcov_path = tmp_path / "js.info"
    js_coverage.write_lcov(summary, lcov_path)
    text = lcov_path.read_text()
    assert "SF:app/dashboard.html" in text and "LF:5" in text and "LH:3" in text
    assert js_coverage._format_ranges([1, 2, 3, 7, 9, 10]) == "1-3, 7, 9-10"
    assert js_coverage._format_ranges(list(range(0, 40, 2)), limit=3).endswith("more)")

    # Test discover_node_path + main() success & fail-under paths with mocked subprocess
    monkeypatch.setenv("NODE_PATH", "/fake/nm")
    assert js_coverage.discover_node_path() == "/fake/nm"

    fake_summary = {
        "line_pct": 90.0,
        "lines_covered": 90,
        "lines_valid": 100,
        "files": {"app/dashboard.html": {"covered": 90, "total": 100, "pct": 90.0, "missed_lines": [10], "hits": {10: 0}}},
    }
    out_json = tmp_path / "js.json"
    out_lcov = tmp_path / "js2.info"
    with (
        mock.patch.object(js_coverage.shutil, "which", return_value="/usr/bin/node"),
        mock.patch.object(run_js_tests, "run_jobs", return_value=[]),
        mock.patch.object(js_coverage, "aggregate_v8_coverage", return_value=fake_summary),
    ):
        assert js_coverage.main(["--json", str(out_json), "--lcov", str(out_lcov), "--fail-under", "80", "--min-file", "80"]) == 0
        assert json.loads(out_json.read_text())["line_pct"] == 90.0
        assert out_lcov.is_file()
        assert js_coverage.main(["--fail-under", "95", "--min-file", "95"]) == 1

    with mock.patch.object(js_coverage.shutil, "which", return_value=None):
        assert js_coverage.main([]) == 1


def test_swift_sample_on_stall(capsys):
    with mock.patch.object(swift_coverage.subprocess, "Popen") as popen, mock.patch.object(swift_coverage.subprocess, "run") as run:
        proc = popen.return_value.__enter__.return_value
        proc.wait.side_effect = [subprocess.TimeoutExpired("swift", 240), 1]
        run.return_value.stdout = (
            "Path: /var/tmp/private/Greenlight-cov\n"
            "Call graph:\n"
            "    756 Thread_1 DispatchQueue_1: com.apple.main-thread (serial)\n"
            "    + 756 AudioHardwareCreateAggregateDevice  (in CoreAudio) + 120  [0x19234abcd]  (/tmp/private/My File.swift:9)\n"
            "    +   756 pinAudio  (in Greenlight-cov) + 44  [0x100001234]  /opt/First Last/file.swift:12\n"
            "Total number in stack:\n"
            "Sort by top of stack\n"
            "    __psynch_mutexwait  (in libsystem_kernel.dylib)        756\n"
            "Binary Images: hidden /var/tmp/private/bin"
        )
        assert not swift_coverage._run_step("Swift --unittest", ["swift"], {"RUNNER_ENVIRONMENT": "github-hosted"})
        out = capsys.readouterr().out
        assert "AudioHardwareCreateAggregateDevice (in CoreAudio)" in out
        assert "pinAudio (in Greenlight-cov)" in out
        assert "__psynch_mutexwait (in libsystem_kernel.dylib) 756" in out
        for forbidden in ("private", "hidden", "0x19234abcd", "My File", "First", "Last", "file.swift"):
            assert forbidden not in out
        # A large top-of-stack section must never starve the Call graph section within the output budget.
        many_leaves = "\n".join(f"    leaf_symbol_{i:03d}  (in libsystem_kernel.dylib)        {i + 5}" for i in range(100))
        oversized = (
            "Call graph:\n"
            "    756 Thread_1 DispatchQueue_1: com.apple.main-thread\n"
            "    + 756 duplexDevice  (in Greenlight-cov) + 8  [0x1000]  /tmp/secret/AudioCore.swift:161\n"
            "Sort by top of stack\n"
            f"{many_leaves}\n"
            "Binary Images:\n"
        )
        bounded = swift_coverage._format_sample_summary(oversized, limit=2000)
        assert len(bounded) <= 2000
        assert "Sort by top of stack" in bounded and "Call graph:" in bounded and "duplexDevice (in Greenlight-cov)" in bounded
        assert "secret" not in bounded
        assert swift_coverage._format_sample_summary("nothing useful") == "No sample available"
        proc.wait.side_effect = [0]
        assert swift_coverage._run_step("Swift --unittest", ["swift"], {"RUNNER_ENVIRONMENT": "github-hosted"})
        assert run.call_count == 1


def test_swift_coverage_parser_stub_and_cli(tmp_path, monkeypatch):
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    sample = {
        "data": [{
            "files": [
                {"filename": "/repo/app/Sources/Config.swift", "summary": {"lines": {"covered": 80, "count": 100}}},
                {"filename": "/repo/app/Sources/Views.swift", "summary": {"lines": {"covered": 40, "count": 100}}},
                {"filename": "/repo/app/Sources/SelfTest.swift", "summary": {"lines": {"covered": 100, "count": 100}}},
            ]
        }]
    }
    parsed = swift_coverage.parse_llvm_cov_export(sample)
    assert "app/Sources/SelfTest.swift" not in parsed["files"]
    assert parsed["core_logic_pct"] == 80.0
    assert parsed["line_pct"] == 60.0

    stub_env = swift_coverage._setup_stub_home(tmp_path)
    assert (tmp_path / "bin" / "claude").is_file()
    assert stub_env["GREENLIGHT_HOME"] == str(tmp_path / "home")
    assert stub_env["GREENLIGHT_ME"] == "ci"
    assert stub_env["GREENLIGHT_USAGE"] == "off"
    assert run_py_tests.is_ui_suite("test_uitest_relaunch.py")
    runs = swift_coverage._build_runs(tmp_path / "binary", tmp_path, stub_env, False, True)
    assert [label.split()[-1] for label, _, _ in runs] == ["--unittest", "--vimtest", "--attachtest", "--sshtest", "--uitest"]
    _, ssh_cmd, env = runs[3]  # beside its loopback machine: alone the binary refuses to start
    assert Path(ssh_cmd[1]).is_file() and ssh_cmd[1:] == [str(ROOT / "tests/ssh_loopback.py"), "exec", str(tmp_path / "binary"), "--sshtest"]
    assert env["LLVM_PROFILE_FILE"] == str(tmp_path / "ssh-%p.profraw") and env["GREENLIGHT_HOME"] == str(tmp_path / "home")
    _, ui_cmd, env = runs[-1]
    assert Path(ui_cmd[-2]).name == "tryout.py" and ui_cmd[-1] == "_ci-ui"
    assert env["UITEST_BINARY"] == str(tmp_path / "binary")
    assert env["LLVM_PROFILE_FILE"] == str(tmp_path / "ui-%p.profraw")

    # Non-darwin returns 0 skip
    monkeypatch.setattr(swift_coverage.sys, "platform", "linux")
    assert swift_coverage.main([]) == 0

    # Darwin full mocked pipeline
    monkeypatch.setattr(swift_coverage.sys, "platform", "darwin")
    out_json = tmp_path / "sw.json"
    out_lcov = tmp_path / "sw.info"

    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen_cmds.append([str(x) for x in cmd])
        s = " ".join(str(x) for x in cmd)
        if "-summary-only" in s:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(sample), stderr="")
        if "-format=lcov" in s:
            return subprocess.CompletedProcess(cmd, 0, stdout="SF:app/Sources/Config.swift\nend_of_record\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        mock.patch.object(swift_coverage, "_find_tool", side_effect=lambda name: ["xcrun", name]),
        mock.patch.object(swift_coverage, "_arch_prefix", return_value=[]),
        mock.patch.object(swift_coverage.shutil, "which", return_value="/usr/bin/tmux"),
        mock.patch.object(swift_coverage.subprocess, "run", side_effect=fake_run),
    ):
        assert swift_coverage.main(["--include-ui", "--json", str(out_json), "--lcov", str(out_lcov), "--fail-under", "50", "--fail-under-logic", "75"]) == 0
        assert any(any(arg.startswith("-j") for arg in c) for c in seen_cmds if "swiftc" in c)
        assert any(c[:2] == ["tmux", "-L"] and c[-1] == "kill-server" for c in seen_cmds)
        assert json.loads(out_json.read_text())["core_logic_pct"] == 80.0
        assert out_lcov.is_file()
        build = next(c for c in seen_cmds if "swiftc" in c)
        assert {"-profile-coverage-mapping", "-warnings-as-errors", "-strict-concurrency=targeted"} <= set(build)

        # The totals reach the job summary beside their floors, also when one is missed.
        job = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(job))
        assert swift_coverage.main(["--fail-under-logic", "80.5"]) == 1
        assert "| Core logic | 80.00% (80/100) | 80.5% |\n| All Swift | 60.00% (120/200) | none |\n" in job.read_text()
        monkeypatch.delenv("GITHUB_STEP_SUMMARY")
        assert swift_coverage.main(["--skip-attach", "--fail-under", "90", "--fail-under-logic", "90"]) == 1


def _flag_value(tokens: list[str], flag: str) -> str:
    return tokens[tokens.index(flag) + 1]


def _cobertura_xml(total: int, lowest: int) -> str:
    lines = "".join(f'<line number="{i + 1}" hits="{1 if i < lowest else 0}"/>' for i in range(100))
    return (
        f'<coverage line-rate="{total / 100:.4f}" branch-rate="0.805" lines-covered="{total * 10}" lines-valid="1000" '
        f'branches-covered="805" branches-valid="1000"><packages><package><classes>'
        f'<class filename="scripts/sample.py"><lines>{lines}</lines></class></classes></package></packages></coverage>'
    )


def test_make_python_coverage_matches_pr_gate(tmp_path):
    make = subprocess.check_output(["make", "-n", "coverage", "coverage-all"], cwd=ROOT, text=True)
    assert "scripts/coverage_summary.py --python-only" in make
    assert any(line.endswith("scripts/coverage_summary.py") for line in make.splitlines())

    wf_lines = [ln.strip() for ln in (ROOT / ".github/workflows/tests.yml").read_text().splitlines() if "scripts/run_py_tests.py" in ln]
    assert len(wf_lines) == 1
    wf_tokens = shlex.split(wf_lines[0])
    pr_floors = (_flag_value(wf_tokens, "--fail-under"), _flag_value(wf_tokens, "--min-file"))
    assert pr_floors == ("85", "80")

    with mock.patch.object(run_py_tests, "main", side_effect=[0, 1, KeyboardInterrupt()]) as py_main:
        assert [coverage_summary.main(["--python-only"]) for _ in range(3)] == [0, 1, 130]
    argv = py_main.call_args_list[0].args[0]
    assert _flag_value(argv, "--coverage") == str(ROOT / "coverage.xml")
    assert (_flag_value(argv, "--fail-under"), _flag_value(argv, "--min-file")) == pr_floors

    # --python-only runs run_py_tests in-process so SIGTERM stops worker trees and exits 143 cleanly.
    slow, jobpid = tmp_path / "slow", tmp_path / "job.pid"
    slow.mkdir()
    (slow / "test_slow.py").write_text(
        f"import os, time; from pathlib import Path\nPath({str(jobpid)!r}).write_text(str(os.getpid()))\ntime.sleep(60)\n"
    )
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT / 'scripts')!r}); import coverage_summary, run_py_tests; "
        f"run_py_tests._collect_suites = lambda *a, **kw: ([run_py_tests.Path({str(slow / 'test_slow.py')!r})], [], []); "
        f"sys.exit(coverage_summary.main(['--python-only']))"
    )
    runner = subprocess.Popen(
        [sys.executable, "-c", code], env={**os.environ, run_py_tests.LOCK_ENV: "held"},
        start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        job = _pid_in(jobpid)
        runner.send_signal(signal.SIGTERM)
        _, err = runner.communicate(timeout=15)
        assert runner.returncode == 143, (runner.returncode, err)
        assert _gone(job), "worker outlived SIGTERM to coverage_summary --python-only"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(runner.pid, signal.SIGKILL)


@pytest.mark.parametrize("total,lowest,rc,reason", [
    (86, 82, 0, ""), (85, 80, 0, ""), (84, 80, 1, "line coverage"), (85, 79, 1, "per-file floor"),
])
def test_coverage_summary_cli(monkeypatch, capsys, total, lowest, rc, reason):
    seen: list[tuple[list[str], Path]] = []

    def fake_cov_tool(cmd, **kw):
        if "xml" in cmd and "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_text(_cobertura_xml(total, lowest))
        return subprocess.CompletedProcess(cmd, 0)

    def fake_summary_run(cmd, cwd=None):
        seen.append((list(cmd), cwd))
        script = Path(cmd[1]).name
        if script == "run_py_tests.py":
            with (
                mock.patch.object(run_py_tests, "_collect_suites", return_value=([], [], [])),
                mock.patch.object(run_py_tests, "run_jobs", return_value=[]),
                mock.patch.object(run_py_tests, "host_test_lock", return_value=contextlib.nullcontext()),
                mock.patch.object(run_py_tests.subprocess, "run", side_effect=fake_cov_tool),
            ):
                return subprocess.CompletedProcess(cmd, run_py_tests.main(cmd[2:]))
        payload = (
            {"line_pct": 91.2, "lines_covered": 2900, "lines_valid": 3178}
            if script == "js_coverage.py" else
            {"core_logic_pct": 52.4, "core_logic_covered": 2486, "core_logic_valid": 4744,
             "line_pct": 39.4, "lines_covered": 6234, "lines_valid": 15818}
        )
        Path(_flag_value(cmd, "--json")).write_text(json.dumps(payload))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(coverage_summary.sys, "platform", "darwin")
    with mock.patch.object(coverage_summary.subprocess, "run", side_effect=fake_summary_run):
        assert coverage_summary.main(["--include-ui"]) == rc
    captured = capsys.readouterr()
    assert "UNIFIED COVERAGE SUMMARY" in captured.out
    assert f"{total:.2f}% line" in captured.out and "91.20% line" in captured.out and "52.40% line" in captured.out
    assert ("COVERAGE FAIL:" in captured.err) == (rc == 1) and (not reason or reason in captured.err)
    assert all(cwd == ROOT for _, cwd in seen) and Path(seen[0][0][1]) == ROOT / "scripts/run_py_tests.py"
    assert (_flag_value(seen[0][0], "--fail-under"), _flag_value(seen[0][0], "--min-file")) == ("85", "80")


def test_host_test_lock_queues_a_second_run_and_lets_children_through(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(tmp_path / "test-run.lock"))
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    monkeypatch.delenv("CI", raising=False)
    holder = subprocess.Popen([sys.executable, "-c", (
        f"import sys, time; sys.path.insert(0, {str(Path(run_py_tests.__file__).parent)!r}); import run_py_tests\n"
        "with run_py_tests.host_test_lock('first run'):\n print('held', flush=True); time.sleep(1.5)\n")],
        stdout=subprocess.PIPE, text=True, env={k: v for k, v in os.environ.items() if k != "CI"})
    assert holder.stdout.readline().strip() == "held"
    t0 = time.monotonic()
    with run_py_tests.host_test_lock("second run"):
        waited = time.monotonic() - t0
        assert os.environ[run_py_tests.LOCK_ENV] == "held"
        with run_py_tests.host_test_lock("a test that runs a runner"):  # inherits the marker: no deadlock on its parent
            pass
    holder.wait(5)
    assert waited > 0.5, "the second run went ahead while the first held the lock"
    assert "waiting for another test run on this host (pid" in capsys.readouterr().err
    assert run_py_tests.LOCK_ENV not in os.environ
    monkeypatch.setenv("CI", "true")
    with run_py_tests.host_test_lock("ci"):
        assert run_py_tests.LOCK_ENV not in os.environ  # CI jobs never queue on each other


def test_js_discovery_requires_suites(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
    monkeypatch.setattr(js_coverage, "ROOT", tmp_path)
    tests = tmp_path / "tests"
    args = ["--tests-dir", str(tests), "--node", sys.executable]
    with mock.patch.object(run_js_tests, "run_jobs", return_value=[]) as run:
        for directory in (tests, tmp_path):
            assert run_js_tests.main(["--tests-dir", str(directory)]) == 1
            assert "no test_*.cjs" in capsys.readouterr().err
        assert js_coverage._run_js_suites("node", "", tmp_path)
        run.assert_not_called()
    tests.mkdir()
    (tests / "test_one.cjs").write_text("1 + 1")
    assert run_js_tests.main(args) == 0
    (tests / "test_terminal.cjs").write_text("")
    labels = [label for label, _, _ in run_js_tests.js_jobs("node", tests)]
    assert labels == [str(tests / "test_one.cjs"), *(f"{tests}/test_terminal.cjs [{i}/3]" for i in range(1, 4))]


@pytest.mark.parametrize("rc", [0, 1])
@pytest.mark.parametrize("gh", ["true", "false"])
def test_closed_stdout_preserves_suite_result(tmp_path, rc, gh):
    # js_jobs runs the largest file first.
    (tmp_path / "test_first.cjs").write_text("print('first passed')\n" * 5)
    (tmp_path / "test_next.cjs").write_text(f"from pathlib import Path\nPath(__file__).with_suffix('.ran').touch()\nraise SystemExit({rc})")
    env = dict(os.environ, GREENLIGHT_HOME=str(tmp_path), GITHUB_ACTIONS=gh)
    env[run_py_tests.LOCK_ENV] = "held"
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb") as pipe:
        result = subprocess.run(
            [sys.executable, run_js_tests.__file__, "--node", sys.executable, "--tests-dir", tmp_path, "--jobs", "1"],
            env=env, stdout=pipe, stderr=subprocess.PIPE, text=True, timeout=30,
        )
    assert result.returncode == rc, result.stderr
    assert (tmp_path / "test_next.ran").exists()
    assert "BrokenPipeError" not in result.stderr
    assert "Traceback" not in result.stderr and "Exception ignored" not in result.stderr
    if rc:
        assert "FAILED 1" in result.stderr and "test_next.cjs" in result.stderr
        if gh == "false":
            assert "FAIL " in result.stderr


def test_run_js_tests_shards_long_files_and_reports_failures(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
    (tmp_path / "test_dashboard.cjs").write_text("ok\n" * 50)
    (tmp_path / "test_small.cjs").write_text("fail\n")
    node = tmp_path / "node"
    node.write_text(f"#!{sys.executable}\nimport os, sys\nprint('shard', os.environ.get('SHARD', '-'))\n"
                    "if 'fail' in open(sys.argv[1]).read():\n"
                    "    print('FAIL keyboard navigation')\n    print('ok later test\\n'*15)\n    sys.exit(1)\n")
    node.chmod(0o755)
    jobs = run_js_tests.js_jobs(str(node), tmp_path)
    assert [j[0].removeprefix(f"{tmp_path}/") for j in jobs] == ["test_dashboard.cjs [1/3]", "test_dashboard.cjs [2/3]",
                                                       "test_dashboard.cjs [3/3]", "test_small.cjs"]
    assert [j[2].get("SHARD") for j in jobs] == ["0/3", "1/3", "2/3", None]
    assert run_js_tests.main(["--jobs", "3", "--node", str(node), "--tests-dir", str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert "shard 2/3" in out.out and "FAIL " in out.err and "test_small.cjs" in out.err
    assert "keyboard navigation" in out.err.strip().splitlines()[-1][-240:]
    (tmp_path / "test_small.cjs").write_text("ok\n")
    assert run_js_tests.main(["--jobs", "2", "--node", str(node), "--tests-dir", str(tmp_path)]) == 0
    monkeypatch.setenv("GREENLIGHT_TEST_JOBS", "7")
    assert run_py_tests.default_jobs() == 7


def test_host_test_lock_runs_unqueued_when_it_cannot_open_the_lock(tmp_path, monkeypatch, capsys):
    (tmp_path / "a-file").write_text("")  # its "folder" is a file: no lock can be made there
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(tmp_path / "a-file" / "test-run.lock"))
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    monkeypatch.delenv("CI", raising=False)
    with run_py_tests.host_test_lock("sandboxed"):
        pass
    assert "no host test lock" in capsys.readouterr().err


def _gone(pid, wait=5.0):
    """The process has exited (a zombie counts: nothing reaps an orphan's zombie at once in some containers)."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not st or st.startswith("Z"):
            return True
        time.sleep(0.1)
    return False


def _pid_in(path, wait=20.0):
    """The pid a job wrote to `path`, once it's there in full."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError):
            if (text := path.read_text().strip()).isdigit():
                return int(text)
        time.sleep(0.1)
    raise AssertionError(f"no pid in {path}")


def test_run_jobs_ctrl_c_starts_no_queued_job_and_failures_show_their_tail(tmp_path, monkeypatch, capsys):
    def job(marks, n, code=""):  # each job records its pid as it starts
        mark = marks / str(n)
        write = f"open({str(mark) + '.tmp'!r}, 'w').write(str(os.getpid())); os.replace({str(mark) + '.tmp'!r}, {str(mark)!r})"
        return f"job{n}", [sys.executable, "-c", f"import os; {write}; {code}"], dict(os.environ)

    tmp_path.joinpath("first").mkdir()
    assert run_py_tests.run_jobs([job(tmp_path / "first", 1, "print('boom detail'); raise SystemExit(3)")], 1, False) == ["job1"]
    err = capsys.readouterr().err
    assert "FAIL job1:" in err and "boom detail" in err
    real_report = run_py_tests._report
    # at once: job3 starts just as the run stops (the start race); running: job3 is mid-run (Ctrl-C must stay one line)
    for when in ("at once", "running"):
        marks = tmp_path / when.replace(" ", "-")
        marks.mkdir()

        t0 = []

        def interrupt(*a, marks=marks, when=when, t0=t0):
            real_report(*a)
            if when == "running":
                _pid_in(marks / "3")
            t0.append(time.monotonic())  # from the interrupt: job3's start on a slow host doesn't count
            raise KeyboardInterrupt

        monkeypatch.setattr(run_py_tests, "_report", interrupt)
        with pytest.raises(KeyboardInterrupt):  # job2 is quick; the rest would sleep 8 s each
            run_py_tests.run_jobs([job(marks, 2)] + [job(marks, n, "import time; time.sleep(8)") for n in range(3, 8)], 1, False)
        assert time.monotonic() - t0[0] < 5, f"{when}: the run waited out a job"
        assert capsys.readouterr().err == "", when  # Ctrl-C: no tails, no summary; cli() prints its one line
        time.sleep(0.5)
        started = sorted(p.name for p in marks.iterdir() if not p.name.endswith(".tmp"))
        assert len(started) <= 2, (when, started)  # job2, and job3 at most: nothing queued starts
        for name in started:  # and none of them is still running: not even one that slipped in at the stop
            assert _gone(int((marks / name).read_text())), f"{when}: job{name} outlived the stop"


def test_a_group_kill_of_the_runner_takes_its_jobs(tmp_path):
    """local_gates' kill, a closed terminal, kill -9 of the group: the jobs share the runner's group, so they go too."""
    slow = tmp_path / "slow"
    slow.mkdir()
    jobpid = tmp_path / "job.pid"
    (slow / "test_slow.py").write_text(f"import os, time\nopen({str(jobpid)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    env = {**os.environ, run_py_tests.LOCK_ENV: "held"}
    runner = subprocess.Popen([sys.executable, str(Path(run_py_tests.__file__)), "--tests-dir", str(slow), "--jobs", "1"],
                              env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid = _pid_in(jobpid)
    os.killpg(runner.pid, 9)
    runner.wait(10)
    if not _gone(pid):
        os.kill(pid, 9)
        raise AssertionError("the job outlived a SIGKILL of its runner's group")


def test_lock_refuses_a_planted_hard_link(tmp_path, monkeypatch, capsys):
    """Someone links one of your files at the lock's path: the holder would truncate it. It runs unqueued instead."""
    mine = tmp_path / "zshrc"
    mine.write_text("keep me\n")
    os.link(mine, tmp_path / "test-run.lock")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(tmp_path / "test-run.lock"))
    with run_py_tests.host_test_lock("t"):
        pass
    assert "no host test lock" in capsys.readouterr().err and mine.read_text() == "keep me\n"
    fds = len(os.listdir("/dev/fd"))
    with pytest.raises(PermissionError):  # a refused file's descriptor is closed
        run_py_tests._open_lock(tmp_path / "test-run.lock")

    def denied(*a):  # a sandbox that lets it open the file but not change its mode
        raise PermissionError("fchmod denied")

    monkeypatch.setattr(run_py_tests.os, "fchmod", denied)
    with pytest.raises(PermissionError):  # and so is one that fails after the checks
        run_py_tests._open_lock(tmp_path / "clean.lock")
    assert len(os.listdir("/dev/fd")) == fds


def test_sigterm_to_the_runner_alone_exits_promptly(tmp_path):
    """kill -TERM <runner pid> alone: the runner stops its job and what the job started, says where it was, and exits."""
    slow = tmp_path / "slow"
    slow.mkdir()
    jobpid = tmp_path / "job.pid"
    (slow / "test_slow.py").write_text(
        f"import os, subprocess, time\nsubprocess.Popen(['sleep', '25'])\nopen({str(jobpid)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    runner = subprocess.Popen([sys.executable, str(Path(run_py_tests.__file__)), "--tests-dir", str(slow), "--jobs", "1"],
                              env={**os.environ, run_py_tests.LOCK_ENV: "held"}, start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        job = _pid_in(jobpid)
        t0 = time.monotonic()
        runner.send_signal(15)
        _, err = runner.communicate(timeout=15)
        assert runner.returncode == 143 and time.monotonic() - t0 < 10, (runner.returncode, err)
        assert "STOPPED " in err and "test_slow.py:" in err
        assert err.rstrip().splitlines()[-1].startswith("stopped while running:")  # last: a gate's detail keeps it
        assert _gone(job), "the job outlived the runner's SIGTERM"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(runner.pid, 9)  # the orphaned `sleep 25`


def test_tree_retries_an_interrupted_process_listing_once():
    interrupted = subprocess.CompletedProcess(["ps"], -signal.SIGTERM, stdout="")
    complete = subprocess.CompletedProcess(["ps"], 0, stdout="42 1\n43 42\n44 43\n")
    with mock.patch.object(subprocess, "run", side_effect=[interrupted, complete]):
        assert run_py_tests._tree(42) == [42, 43, 44]
    with mock.patch.object(subprocess, "run", side_effect=[interrupted, interrupted]):
        assert run_py_tests._tree(42) == [42]


def test_a_timed_out_job_takes_what_it_started(tmp_path, monkeypatch):
    kid = tmp_path / "kid.pid"
    code = (f"import subprocess, time; p = subprocess.Popen(['sleep', '30']); open({str(kid)!r}, 'w').write(str(p.pid)); "
            "time.sleep(30)")
    monkeypatch.setattr(run_py_tests, "JOB_TIMEOUT", 6)  # time enough to start python and its child on a loaded host
    assert run_py_tests.run_jobs([("hang", [sys.executable, "-c", code], dict(os.environ))], 1, False) == ["hang"]
    assert _gone(_pid_in(kid)), "the hung job's child outlived its timeout"


def test_a_stopped_jobs_children_get_the_grace_too(tmp_path):
    """The job exits on SIGTERM at once; its child needs 0.4 s to clean up, and must get it before any SIGKILL."""
    mark = tmp_path / "cleaned"
    kid = (f"import signal, sys, time\ndef h(*a):\n time.sleep(0.4); open({str(mark)!r}, 'w').write('ok'); sys.exit(0)\n"
           "signal.signal(signal.SIGTERM, h)\nprint('ready', flush=True)\ntime.sleep(30)")
    job = subprocess.Popen([sys.executable, "-c", f"import subprocess, sys, time; k = subprocess.Popen([sys.executable, '-c', {kid!r}], "
                            "stdout=subprocess.PIPE); k.stdout.readline(); print('up', flush=True); time.sleep(30)"],
                           stdout=subprocess.PIPE)
    assert job.stdout.readline().strip() == b"up"  # the child's handler is in place
    run_py_tests._stop_trees([job])
    time.sleep(0.2)
    assert mark.is_file(), "the child was killed before its cleanup ran"


def test_lock_file_is_private_and_holds_one_line(tmp_path, monkeypatch, capsys):
    lock = tmp_path / "test-run.lock"
    lock.write_text("pid 1: an old run\n")
    lock.chmod(0o644)  # as an older version left it: another user could open it and hold it
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(lock))
    for label in ("one", "two"):
        with run_py_tests.host_test_lock(label):
            pass
    assert lock.stat().st_mode & 0o777 == 0o600
    assert lock.read_bytes() == f"pid {os.getpid()}: two\n".encode()  # no NULs from a truncate without O_APPEND


def test_lock_trouble_while_queued_runs_unqueued(tmp_path, monkeypatch, capsys):
    """The slot is busy; reopening it to wait fails (a planted link, no fds left): run unqueued, don't crash."""
    import fcntl

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(tmp_path / "test-run.lock"))
    holder = run_py_tests._open_lock(tmp_path / "test-run.lock")
    fcntl.flock(holder, fcntl.LOCK_EX)  # another run holds the only slot
    real_open, calls = run_py_tests._open_lock, []

    def flaky(path):
        calls.append(path)
        if len(calls) > 1:
            raise PermissionError("swapped while waiting")
        return real_open(path)

    monkeypatch.setattr(run_py_tests, "_open_lock", flaky)
    ran = []
    with run_py_tests.host_test_lock("t"):
        ran.append(1)
    holder.close()
    assert ran and "no host test lock" in capsys.readouterr().err


def test_a_script_suites_temp_folders_go_when_the_run_ends(tmp_path):
    (tmp_path / "test_s.py").write_text(
        f"import pathlib, tempfile\nd = tempfile.mkdtemp()\npathlib.Path({str(tmp_path / 'made')!r}).write_text(d)\nassert pathlib.Path(d).is_dir()\n")
    assert run_py_tests.main(["--tests-dir", str(tmp_path), "--jobs", "1"]) == 0
    assert not Path((tmp_path / "made").read_text()).exists()
