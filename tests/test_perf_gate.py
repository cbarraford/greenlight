"""scripts/perf_gate.py: the benchmarks' operation counts against tests/perf_baseline.json, through the real benchmarks."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import bench_dashboard
import perf_gate


def _baseline(tmp_path, monkeypatch, **change):
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps({**json.loads(perf_gate.BASELINE.read_text()), **change}))
    monkeypatch.setattr(perf_gate, "BASELINE", path)
    return path


def test_update_then_gate_catches_extra_work(tmp_path, monkeypatch, capsys):
    """Save a baseline from the real benchmarks, pass against it, then fail once a refresh does more."""
    monkeypatch.setattr(perf_gate, "BASELINE", tmp_path / "baseline.json")
    monkeypatch.setattr(perf_gate, "CASES", {k: perf_gate.CASES[k] for k in ("one workspace's details", "1000 panes to worktrees")})
    monkeypatch.setenv("CI", "true")
    assert perf_gate.main(["--update"]) == 0
    assert perf_gate.main(["--no-browser", "--json", str(tmp_path / "now.json")]) == 0
    assert json.loads((tmp_path / "now.json").read_text()).keys() == perf_gate.CASES.keys()

    # Twice the rows: the work a refresh does when it stops sharing some of it.
    monkeypatch.setitem(perf_gate.CASES, "one workspace's details", ("bench_dashboard.py", "--detail", "--rows", "600"))
    capsys.readouterr()
    assert perf_gate.main(["--no-browser"]) == 1
    err = capsys.readouterr().err
    assert "PERF FAIL: one workspace's details: lines" in err and "--update" in err


def test_chief_counts_ignore_inherited_memory(tmp_path, monkeypatch):
    args = perf_gate.CASES["Chief's board note, 1000 rows"]
    monkeypatch.delenv("GREENLIGHT_MEMORY", raising=False)
    files = perf_gate.measure(args)["files"]
    for i in range(25):
        (tmp_path / f"note-{i}.md").write_text("A synthetic note.")
    monkeypatch.setenv("GREENLIGHT_MEMORY", str(tmp_path))
    assert perf_gate.measure(args)["files"] == files


def test_counts_do_not_depend_on_how_deep_the_temp_folder_is(tmp_path, monkeypatch):
    args = perf_gate.CASES["one workspace's details"]
    here = perf_gate.measure(args)
    deep = tmp_path / "a/b/c/d/e/f/g/h"
    deep.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(deep))
    assert perf_gate.measure(args)["files"] == here["files"]


def test_counts_do_not_depend_on_how_long_path_is(tmp_path, monkeypatch):
    args = perf_gate.CASES["one workspace's details"]
    base_path = os.environ.get("PATH", "")
    if not perf_gate.bins._lookup("tmux"):
        stub = tmp_path / "tbin" / "tmux"
        stub.parent.mkdir()
        stub.write_text("#!/bin/sh\nexit 1\n")
        stub.chmod(0o755)
        base_path = os.pathsep.join(filter(None, (base_path, str(stub.parent))))
        monkeypatch.setenv("PATH", base_path)
    here = perf_gate.measure(args)
    extra = [str(tmp_path / f"bin{i}") for i in range(25)]
    monkeypatch.setenv("PATH", os.pathsep.join([*extra, base_path]))
    assert perf_gate.measure(args)["files"] == here["files"]


def test_measure_path_normalization_edge_cases(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["PATH"] = kw["env"].get("PATH")
        return subprocess.CompletedProcess(cmd, 0, '{"warm_counts": {"lines": 1}}', "")

    monkeypatch.setattr(perf_gate.subprocess, "run", fake_run)
    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.setattr(perf_gate.bins, "_lookup", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    perf_gate.measure(("bench_panes.py",))
    assert seen["PATH"] == "/usr/bin"

    monkeypatch.setenv("PATH", "/custom/bin")
    monkeypatch.setattr(perf_gate.bins, "_lookup", lambda name: None)
    perf_gate.measure(("bench_panes.py",))
    assert seen["PATH"] == "/custom/bin"


def test_committed_baseline_covers_every_case():
    saved = json.loads(perf_gate.BASELINE.read_text())
    assert saved["cases"].keys() == perf_gate.CASES.keys()
    assert all(counts["lines"] > 0 for counts in saved["cases"].values())


def test_limits_and_cases_that_come_or_go():
    old = {"a": {"git": 8, "files": 100, "lines": 1000}, "gone": {"lines": 5}}
    assert perf_gate.compare(old, {"a": {"git": 8, "files": 115, "lines": 1100}, "gone": {"lines": 1}}) == []
    errs = perf_gate.compare(old, {"a": {"git": 9, "files": 116, "lines": 1101, "new": 1}})
    assert errs == ["a: files 100 -> 116 (limit 115)", "a: git 8 -> 9 (limit 8)", "a: lines 1000 -> 1101 (limit 1100)",
                    "a: new is only in the run", "gone: lines is only in the baseline"]


def test_another_python_skips_lines_and_fails_only_in_ci(tmp_path, monkeypatch, capsys):
    path = _baseline(tmp_path, monkeypatch, python="3.0")
    counts = {c: {**n, "lines": n["lines"] * 9} for c, n in json.loads(path.read_text())["cases"].items()}
    monkeypatch.setattr(perf_gate, "run_all", lambda browser: (counts, []))
    monkeypatch.delenv("CI", raising=False)
    assert perf_gate.main([]) == 0
    assert "lines not compared" in capsys.readouterr().out
    monkeypatch.setenv("CI", "true")
    assert perf_gate.main([]) == 1
    assert "Save a new baseline" in capsys.readouterr().err


def test_failed_runs_fail_the_gate_and_never_save(tmp_path, monkeypatch, capsys):
    path = _baseline(tmp_path, monkeypatch, python=perf_gate.PYTHON)
    before = path.read_text()
    monkeypatch.setattr(perf_gate, "CASES", {"broken": ("bench_dashboard.py", "--rows", "0")})
    monkeypatch.setattr(perf_gate, "browser_check", lambda: "retained DOM growth >= 25%")
    assert perf_gate.main([]) == 1
    err = capsys.readouterr().err
    assert "rows and runs must be positive" in err and "browser memory: retained DOM growth" in err
    assert perf_gate.main(["--update"]) == 1 and path.read_text() == before

    monkeypatch.setattr(perf_gate.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, '{"warm_counts": {"lines": 0}}', ""))
    with pytest.raises(RuntimeError, match="counted no work"):
        perf_gate.measure(("bench_panes.py",))


def test_browser_check_passes_its_verdict_on(tmp_path, monkeypatch):
    fake = tmp_path / "node"
    fake.write_text('#!/bin/sh\n[ "$BROWSER $NODE_PATH ${1##*/}" = "chromium /pw perf_memory.cjs" ] || exit 9\n'
                    '[ -z "$FAIL" ] || { echo grew >&2; exit 1; }\n')
    fake.chmod(0o755)
    monkeypatch.setenv("NODE_PATH", "/pw")
    monkeypatch.setattr(perf_gate.shutil, "which", lambda name: str(fake))
    assert perf_gate.browser_check() is None
    monkeypatch.setenv("FAIL", "1")
    assert perf_gate.browser_check() == "grew"
    monkeypatch.setattr(perf_gate.shutil, "which", lambda name: None)
    assert "--no-browser" in perf_gate.browser_check()


def test_count_lines_sees_a_loop_that_calls_nothing(tmp_path, monkeypatch):
    """Quadratic work with no function call or stat still counts; code outside scripts/ doesn't, and the old tracer is back."""
    monkeypatch.setattr(bench_dashboard, "__file__", str(tmp_path / "tests" / "bench_dashboard.py"))
    space = {}
    source = "def pairs(n):\n    k = 0\n    for a in range(n):\n        for b in range(n):\n            k += a == b\n    return k\n"
    exec(compile(source, str(tmp_path / "scripts" / "loops.py"), "exec"), space)
    tracer = sys.gettrace()
    ten, twenty = (bench_dashboard.count_lines(lambda n=n: space["pairs"](n)) for n in (10, 20))
    assert 3 < twenty / ten < 5
    assert bench_dashboard.count_lines(lambda: [Path(".") for _ in range(50)]) == 0
    assert sys.gettrace() is tracer
