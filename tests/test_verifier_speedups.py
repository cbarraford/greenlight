"""Tests for verifier throughput speedups across tryout.py, run_py_tests.py, verify_grade.py,
orchestrate.py, greenlight.py, microtick.py, uitest.py, prompts/verify.md, and lifecycles/greenlight.md."""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return p.stdout.strip()


def _init_git_repo(tmp_path: Path, files: dict[str, str], branch_files: dict[str, str] | None = None) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Tester")
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feat")
    for rel, body in (branch_files or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    if branch_files:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "feat change")
    return repo, _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    import greenlight
    import lifestage
    import microtick
    import orchestrate
    import run_py_tests
    import tryout
    import uitest
    import verify_grade

    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(lifestage, "STATE", home)
    monkeypatch.setattr(lifestage, "CHECKS", home / "checks")
    monkeypatch.setattr(orchestrate, "_gate_deadline", None)
    monkeypatch.setattr(microtick, "_cfg_cache", None)
    return home, tryout, run_py_tests, verify_grade, orchestrate, greenlight, microtick, uitest


# ---- 1. SHA/tree-keyed gate cache & CI reuse ----

def test_tryout_gate_cache_hit_invalidation_and_no_cache(isolated, tmp_path):
    _, tryout, *_ = isolated
    repo, _ = _init_git_repo(tmp_path, {"README.md": "hi\n"}, {"scripts/a.py": "x = 1\n"})

    calls: list[str] = []

    def fake_gate(cwd, name, argv, **kw):
        calls.append(name)
        return {"name": name, "ok": True, "rc": 0, "secs": 0.25, "detail": "ok"}

    with mock.patch.object(tryout, "_run_gate_cmd", side_effect=fake_gate):
        b1 = tryout.run_tryout(cwd=repo, host="local", base="main", gates_override=["lint", "test-py"], out_dir=str(tmp_path / "o1"))
        assert b1["ok"] and sorted(calls) == ["lint", "test-py"]

        # Second run on identical tree hits persistent cache (0 gate executions).
        calls.clear()
        b2 = tryout.run_tryout(cwd=repo, host="local", base="main", gates_override=["lint", "test-py"], out_dir=str(tmp_path / "o2"))
        assert b2["ok"] and calls == [] and b2["telemetry"]["gates_cached"] == 2
        assert all(g.get("cached") for g in b2["gates"])

        # --no-cache forces re-execution.
        b3 = tryout.run_tryout(cwd=repo, host="local", base="main", gates_override=["lint"], use_cache=False, out_dir=str(tmp_path / "o3"))
        assert b3["ok"] and calls == ["lint"]

        # Editing a file changes the tree hash and invalidates cache.
        calls.clear()
        (repo / "scripts" / "a.py").write_text("x = 2\n")
        b4 = tryout.run_tryout(cwd=repo, host="local", base="main", gates_override=["lint"], out_dir=str(tmp_path / "o4"))
        assert b4["ok"] and calls == ["lint"]

    # Failing gates are never cached.
    fail_calls: list[str] = []

    def fake_fail(cwd, name, argv, **kw):
        fail_calls.append(name)
        return {"name": name, "ok": False, "rc": 1, "secs": 0.1, "detail": "boom"}

    with mock.patch.object(tryout, "_run_gate_cmd", side_effect=fake_fail):
        tryout.run_tryout(cwd=repo, host="local", base="main", gates_override=["test-py"], out_dir=str(tmp_path / "o5"))
        tryout.run_tryout(cwd=repo, host="local", base="main", gates_override=["test-py"], out_dir=str(tmp_path / "o6"))
    assert fail_calls == ["test-py", "test-py"]

    # Old cache files are pruned.
    cdir = tryout._gate_cache_dir()
    stale = cdir / "gate-old.json"
    stale.write_text("{}")
    old_ts = time.time() - (tryout.GATE_CACHE_PRUNE_DAYS + 2) * 86400
    os.utime(stale, (old_ts, old_ts))
    tryout._prune_gate_cache(cdir)
    assert not stale.exists()


def test_tryout_ci_reuse_clean_only_and_custom_map(isolated, tmp_path):
    _, tryout, *_ = isolated
    repo, sha = _init_git_repo(tmp_path, {"README.md": "hi\n"}, {"scripts/a.py": "x = 1\n"})
    _git(repo, "remote", "add", "origin", "https://github.com/acme/greenlight.git")
    assert tryout._github_repo_slug(repo) == "acme/greenlight"
    _git(repo, "remote", "set-url", "origin", "git" + "@" + "github.com:acme/greenlight.git")
    assert tryout._github_repo_slug(repo) == "acme/greenlight"

    ci_payload = json.dumps({
        "check_runs": [
            {"id": 10, "name": "python-and-lint", "status": "completed", "conclusion": "success"},
            {"id": 11, "name": "js-playwright (chromium)", "status": "completed", "conclusion": "success"},
            {"id": 12, "name": "js-playwright (webkit)", "status": "completed", "conclusion": "success"},
            {"id": 13, "name": "js-playwright (webkit)", "status": "completed", "conclusion": "failure"},
            {"id": 14, "name": "macos-swift", "status": "completed", "conclusion": "failure"},
            {"id": 15, "name": "pending-job", "status": "in_progress", "conclusion": None},
        ]
    })
    # Only GitHub Actions' own checks on this very commit count: these don't say whose they are.
    with mock.patch.object(tryout.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch.object(tryout, "_is_clean_worktree", return_value=True), \
         mock.patch.object(tryout, "_github_repo_slug", return_value="acme/greenlight"), \
         mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["gh"], 0, ci_payload, "")) as asked:
        assert tryout.fetch_green_ci_checks(repo, sha) == set() and asked.call_count == 1
    proven = [{**c, "app": {"slug": "github-actions"}, "head_sha": sha} for c in json.loads(ci_payload)["check_runs"]]
    with mock.patch.object(tryout.shutil, "which", return_value="/usr/bin/gh"), \
         mock.patch("subprocess.run", side_effect=[
             subprocess.CompletedProcess(["git"], 0, f"{sha}\n", ""),  # rev-parse HEAD
             subprocess.CompletedProcess(["git"], 0, "", ""),  # status --porcelain (clean)
             subprocess.CompletedProcess(["git"], 0, "https://github.com/acme/greenlight.git\n", ""),
             subprocess.CompletedProcess(["gh"], 0, json.dumps({"check_runs": proven}), ""),
         ]):
        green = tryout.fetch_green_ci_checks(repo, sha)
    # Newer failed webkit run (#13) must override older green run (#12).
    assert green == {"python-and-lint", "js-playwright (chromium)"}

    reusable = tryout.ci_reusable_gates(green | {"CustomCheck"}, {"ci_check_map": {"customcheck": ["test-webkit"]}})
    assert reusable["lint"] == "python-and-lint"
    assert reusable["test-py"] == "python-and-lint"
    assert reusable["test-js"] == "js-playwright (chromium)"
    assert reusable["test-webkit"] == "CustomCheck"
    assert "typecheck" not in reusable

    # run_tryout with reuse_ci=True skips gates covered by green CI.
    with mock.patch.object(tryout, "fetch_green_ci_checks", return_value={"python-and-lint"}), \
         mock.patch.object(tryout, "_run_gate_cmd", side_effect=AssertionError("should not execute CI-reused gates")):
        b = tryout.run_tryout(
            cwd=repo, host="local", base="main", gates_override=["lint", "test-py"],
            use_cache=False, reuse_ci=True, out_dir=str(tmp_path / "ci-out"),
        )
    assert b["ok"] and b["telemetry"]["gates_reused_ci"] == 2 and all(g.get("reused_ci") for g in b["gates"])

    # Dirty worktree must never reuse CI results.
    (repo / "scripts" / "a.py").write_text("x = 999\n")
    assert tryout.fetch_green_ci_checks(repo, sha) == set()


def test_reuse_of_split_mac_checks_follows_the_suite(isolated):
    _, tryout, *_ = isolated
    native_ui, swift = "macos-swift (native-ui)", "macos-swift (swift)"
    shards = [f"macos-swift (native-ui-{name})" for name in ("floors", "settings", "multi")]

    assert tryout.ci_reusable_gates({native_ui}) == {"test-ui": native_ui}
    assert tryout.ci_reusable_gates(set(shards)) == {"test-ui": " + ".join(shards)}
    for missing in shards:
        assert "test-ui" not in tryout.ci_reusable_gates(set(shards) - {missing})
    assert tryout.ci_reusable_gates({swift}) == {"typecheck": swift, "test-swift": swift}
    assert tryout.ci_reusable_gates({"macos-swift"})["test-ui"] == "macos-swift"

    # Custom ci_check_map keys stay literal even when they contain " + ".
    cfg = {"ci_check_map": {"Build + Test": ["test-ui"]}}
    assert tryout.ci_reusable_gates({"Build + Test"}, cfg) == {"test-ui": "Build + Test"}
    assert tryout.ci_reusable_gates({"build + test", "Build + Test"}, cfg) == {"test-ui": "Build + Test"}
    assert "test-ui" not in tryout.ci_reusable_gates({"Build", "Test"}, cfg)


# ---- 2. Unthrottled local execution (tryout.py & run_py_tests.py) ----

@pytest.mark.parametrize("name", ["test_tmux_scroll.py", "test_home_migration.py", "test_repo_config.py"])
def test_split_suites_collect_every_case_exactly_once(name):
    import run_py_tests as rpt

    suite = ROOT / "tests" / name

    def collected(jobs):
        ids = []
        for _, cmd in jobs:
            result = subprocess.run([*cmd, "--collect-only"], cwd=ROOT,
                                    capture_output=True, text=True, timeout=60, check=True)
            ids.extend(line for line in result.stdout.splitlines() if f"{name}::" in line)
        return sorted(ids)

    serial = rpt._suite_commands([], [suite], 1, False)
    parallel = rpt._suite_commands([], [suite], 2, False)
    assert len(serial) == 1 and "-k" not in serial[0][1]
    assert len(parallel) == len(rpt.OWN_JOBS[name]) > 1
    expected = collected(serial)
    if name == "test_tmux_scroll.py":
        assert any("[vim]" in case for case in expected) and any("[nano]" in case for case in expected)
    assert any("[" not in case for case in expected)
    assert collected(parallel) == expected
    covered = rpt._suite_commands([], [suite], 2, True)
    assert all("--parallel-mode" in cmd for _, cmd in covered)
    assert [cmd[-2:] for _, cmd in covered] == [cmd[-2:] for _, cmd in parallel]


def test_a_slow_suite_never_shares_a_batch():
    """Batches are packed by file size, so a small file of slow CLI runs could push a full one past JOB_TIMEOUT."""
    import run_py_tests as rpt

    suites = [p for p in sorted((ROOT / "tests").glob("test_*.py")) if not rpt.is_ui_suite(p.name)]
    split = {name: list(rpt.OWN_JOBS[name])
             for name in ("test_home_migration.py", "test_tmux_scroll.py", "test_repo_config.py")}
    for workers in (1, 2, 4):
        jobs = [cmd for _, cmd in rpt._suite_commands([], suites, workers, True)]
        own = {name: exprs if workers > 1 else [None] for name, exprs in split.items()}
        for name, exprs in own.items():
            path = ROOT / "tests" / name
            mine = [i for i, cmd in enumerate(jobs) if str(path) in cmd]
            assert [jobs[i][jobs[i].index("-k") + 1] if "-k" in jobs[i] else None for i in mine] == exprs, (workers, name)
            assert max(mine) < sum(map(len, own.values())), "it starts first"
            assert not any(str(other) in jobs[i] for i in mine for other in suites if other != path)
        assert all(sum(str(p) in cmd for cmd in jobs) == 1 for p in suites if p.name not in own), "the rest run once"
        size = [sum(p.stat().st_size for p in suites if str(p) in cmd) for cmd in jobs]
        assert max(size) < sum(size) / workers / 2, "a batch as big as a worker's whole share runs past JOB_TIMEOUT on two workers"


def test_local_slots_default_jobs_batching_and_multislot_lock(isolated, tmp_path, monkeypatch):
    _, tryout, rpt, *_ = isolated

    # tryout local_max_slots scales on Linux and stays 1 on Darwin.
    with mock.patch.object(tryout.sys, "platform", "linux"), mock.patch.object(tryout.os, "cpu_count", return_value=48):
        assert tryout.default_local_max_slots() == 4
    with mock.patch.object(tryout.sys, "platform", "linux"), mock.patch.object(tryout.os, "cpu_count", return_value=16):
        assert tryout.default_local_max_slots() == 2
    with mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch.object(tryout.os, "cpu_count", return_value=16):
        assert tryout.default_local_max_slots() == 1

    # run_py_tests.default_jobs scales up to 16 on multi-core non-CI Linux, capped at 4 on CI/Darwin.
    monkeypatch.delenv("GREENLIGHT_TEST_JOBS", raising=False)
    monkeypatch.delenv("CI", raising=False)
    with mock.patch.object(rpt.sys, "platform", "linux"), mock.patch.object(rpt.os, "cpu_count", return_value=48):
        assert rpt.default_jobs() == 16
    with mock.patch.object(rpt.sys, "platform", "darwin"), mock.patch.object(rpt.os, "cpu_count", return_value=16):
        assert rpt.default_jobs() == 4
    monkeypatch.setenv("CI", "true")
    with mock.patch.object(rpt.sys, "platform", "linux"), mock.patch.object(rpt.os, "cpu_count", return_value=48):
        assert rpt.default_jobs() == 4
    monkeypatch.delenv("CI", raising=False)

    # _batch_pytest_files packs files into balanced chunks <= workers.
    files = []
    for i, size in enumerate((1000, 800, 600, 400, 300, 200)):
        f = tmp_path / f"test_{i}.py"
        f.write_text("x" * size)
        files.append(f)
    batches = rpt._batch_pytest_files(files, workers=3)
    assert len(batches) == 3 and sorted(p for b in batches for p in b) == sorted(files)
    assert rpt._pytest_batch_label([files[0]], 1, 1).startswith("pytest ")
    assert "pytest [1/3]" in rpt._pytest_batch_label(batches[0], 1, 3)

    # default_lock_slots: browser suites, Darwin, CI, low-RAM stay 1; high-core high-RAM Linux > 1.
    monkeypatch.delenv("GREENLIGHT_TEST_LOCK_SLOTS", raising=False)
    with mock.patch.object(rpt.sys, "platform", "linux"), \
         mock.patch.object(rpt.os, "cpu_count", return_value=48), \
         mock.patch.object(rpt, "_host_ram_gb", return_value=128.0):
        assert rpt.default_lock_slots("make test-py") == 4
        assert rpt.default_lock_slots("page tests (webkit)") == 1
        assert rpt.default_lock_slots("page tests (chromium)") == 1
        assert rpt.default_lock_slots("js coverage") == 1
    with mock.patch.object(rpt.sys, "platform", "linux"), \
         mock.patch.object(rpt.os, "cpu_count", return_value=16), \
         mock.patch.object(rpt, "_host_ram_gb", return_value=8.0):
        assert rpt.default_lock_slots("make test-py") == 1
    with mock.patch.object(rpt.sys, "platform", "darwin"):
        assert rpt.default_lock_slots("make test-py") == 1
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_SLOTS", "3")
    assert rpt.default_lock_slots("make test-py") == 3
    monkeypatch.delenv("GREENLIGHT_TEST_LOCK_SLOTS", raising=False)

    # _batch_pytest_files isolates files that mutate os.environ['GREENLIGHT_HOME'] at top level.
    mutator = tmp_path / "test_mutator.py"
    mutator.write_text("import os\nos.environ['GREENLIGHT_HOME'] = '/tmp/x'\ndef test_ok(): pass\n")
    batches_iso = rpt._batch_pytest_files([*files, mutator], workers=2)
    assert [mutator] in batches_iso

    # High-core Linux browser lock uses separate lock path from test-py slot 0 so parallel gates don't serialize.
    with mock.patch.object(rpt.sys, "platform", "linux"), \
         mock.patch.object(rpt.os, "cpu_count", return_value=48), \
         mock.patch.object(rpt, "_host_ram_gb", return_value=128.0):
        assert rpt._lock_path(0, browser=True).name != rpt._lock_path(0, browser=False).name

    # Real >200KB stdout in _run_gate_cancellable does not deadlock pipe buffers.
    bigrepo = tmp_path / "bigrepo"
    bigrepo.mkdir()
    big_out = [sys.executable, "-c", "print('A' * 250000)"]
    with mock.patch.dict(tryout.GATE_CMDS, {"lint": big_out, "test-py": big_out}):
        b_big = tryout.exec_local(bigrepo, tmp_path / "bigout", ["lint", "test-py"], "python", tmp_path / "locks-big", min_free_gb=0.01)
    assert b_big["ok"] and len(b_big["gates"]) == 2

    # Multi-slot host_test_lock allows 2 concurrent runs when slots=2, and queues a 3rd.
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(tmp_path / "multi.lock"))
    monkeypatch.delenv(rpt.LOCK_ENV, raising=False)
    child_code = (
        f"import sys, time; sys.path.insert(0, {str(SCRIPTS)!r}); import run_py_tests\n"
        "with run_py_tests.host_test_lock('slot-holder', slots=2):\n"
        " print('held', flush=True); time.sleep(0.8)\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("CI", rpt.LOCK_ENV)}
    p1 = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, text=True, env=env)
    assert p1.stdout and p1.stdout.readline().strip() == "held"
    t0 = time.monotonic()
    with rpt.host_test_lock("second-concurrent", slots=2):
        acquired_in = time.monotonic() - t0
    p1.wait(5)
    assert acquired_in < 0.4, f"2nd slot should acquire immediately without waiting, took {acquired_in:.2f}s"


# ---- 3. Hybrid parallelism, parallel local gates, fail-fast & Swift build dedupe ----

def test_hybrid_concurrency_parallel_local_gates_and_fail_fast(isolated, tmp_path):
    _, tryout, _, _, _, _, _, uitest = isolated
    repo = tmp_path / "repo"
    repo.mkdir()

    # Hybrid local+remote runs concurrently (proves both threads hit the barrier together).
    barrier = threading.Barrier(2, timeout=5)
    fake_plan = {
        "tier": "full", "tiers": ["python", "swift"], "needs_mac": True, "ux_required": True,
        "required_gates": ["lint", "typecheck"], "required_dimensions": ["goal_fit"],
        "cwd": str(repo), "sha": "abc1234567", "base": "origin/main", "host": "mini",
        "files": ["scripts/a.py", "app/Sources/A.swift"], "scenarios": [],
    }

    def fake_loc(*a, **kw):
        barrier.wait()
        return {"ok": True, "gates": [{"name": "lint", "ok": True}], "defects": [], "unproven": [], "screenshots": [], "telemetry": {}}

    def fake_rem(*a, **kw):
        barrier.wait()
        return {"ok": True, "gates": [{"name": "typecheck", "ok": True}], "defects": [], "unproven": [], "screenshots": [], "telemetry": {}}

    with mock.patch.object(tryout, "make_plan", return_value=fake_plan), \
         mock.patch.object(tryout, "exec_local", side_effect=fake_loc), \
         mock.patch.object(tryout, "_run_remote_tryout", side_effect=fake_rem):
        b = tryout.run_tryout(cwd=repo, host="mini", use_cache=False, out_dir=str(tmp_path / "hyb"))
    assert b["ok"] and b["runner"] == "local+mini" and len(b["gates"]) == 2

    # Parallel local gates (lint + test-py) execute concurrently and fail-fast aborts sibling.
    gate_barrier = threading.Barrier(2, timeout=5)

    def par_gate(cwd, name, argv, **kw):
        gate_barrier.wait()
        return {"name": name, "ok": True, "rc": 0, "secs": 0.1, "detail": "ok"}

    with mock.patch.object(tryout, "_run_gate_cmd", side_effect=par_gate):
        b_par = tryout.exec_local(repo, tmp_path / "par", ["lint", "test-py"], "python", tmp_path / "locks", min_free_gb=0.01)
    assert b_par["ok"] and [g["name"] for g in b_par["gates"]] == ["lint", "test-py"]

    # Real fail-fast cancellation kills slow sibling process group immediately.
    fast_fail = [sys.executable, "-c", "import sys; sys.exit(2)"]
    slow_ok = [sys.executable, "-c", "import time; time.sleep(30)"]
    with mock.patch.dict(tryout.GATE_CMDS, {"lint": fast_fail, "test-py": slow_ok}):
        t0 = time.monotonic()
        b_ff = tryout.exec_local(repo, tmp_path / "ff", ["lint", "test-py"], "python", tmp_path / "locks", min_free_gb=0.01, fail_fast=True)
        elapsed = time.monotonic() - t0
    assert not b_ff["ok"] and elapsed < 5.0
    assert "test-py" in (b_ff["telemetry"].get("skipped_fail_fast") or [])

    # Serial fail-fast skips subsequent gates; fail_fast=False runs all gates.
    ran_ff: list[str] = []

    def fail_first(cwd, name, argv, **kw):
        ran_ff.append(name)
        return {"name": name, "ok": name != "typecheck", "rc": 1 if name == "typecheck" else 0, "secs": 0.1, "detail": "err"}

    with mock.patch.object(tryout.sys, "platform", "darwin"), \
         mock.patch.object(tryout, "_run_gate_cmd", side_effect=fail_first):
        b_sff = tryout.exec_local(repo, tmp_path / "sff", ["typecheck", "test-swift"], "swift", tmp_path / "locks", min_free_gb=0.01, fail_fast=True)
        assert not b_sff["ok"] and ran_ff == ["typecheck"] and b_sff["telemetry"]["skipped_fail_fast"] == ["test-swift"]
        ran_ff.clear()
        b_noff = tryout.exec_local(repo, tmp_path / "noff", ["typecheck", "test-swift"], "swift", tmp_path / "locks", min_free_gb=0.01, fail_fast=False)
        assert not b_noff["ok"] and ran_ff == ["typecheck", "test-swift"]

    # Swift build dedupe env + uitest.py warm module cache + UITEST_BINARY only when producer gate runs.
    with mock.patch.object(tryout.sys, "platform", "darwin"):
        senv = tryout._swift_gate_env(tmp_path / "bin", tmp_path / "locks" / "cpu", ["typecheck", "test-swift"], False)
        assert senv["GREENLIGHT_SWIFT_EMIT_BIN"] == "1"
        assert senv["UITEST_BINARY"].endswith("Greenlight-test")
        assert "swift-module-cache" in senv["GREENLIGHT_SWIFT_MODULE_CACHE"]
        # test-ui alone (no producer gate) must NOT export a non-existent UITEST_BINARY.
        senv_ui = tryout._swift_gate_env(tmp_path / "bin", tmp_path / "locks" / "gui", ["test-ui"], True)
        assert "UITEST_BINARY" not in senv_ui and "GREENLIGHT_SWIFT_MODULE_CACHE" in senv_ui
    with mock.patch.object(tryout.sys, "platform", "linux"):
        assert tryout._swift_gate_env(tmp_path / "bin", tmp_path / "locks", ["typecheck"], False) == {}

    # Cached Mac gates + want_screenshots still splits loc_gates locally and runs remote screenshots in parallel.
    fake_ui_plan = {
        "tier": "web", "tiers": ["python", "web"], "needs_mac": True, "ux_required": True,
        "required_gates": ["lint", "test-webkit"], "required_dimensions": ["goal_fit", "ux_craft"],
        "cwd": str(repo), "sha": "abc1234567", "base": "origin/main", "host": "mini",
        "files": ["scripts/a.py", "app/dashboard.html"], "scenarios": [], "pure_docs": False, "file_count": 2,
    }
    with mock.patch.object(tryout, "make_plan", return_value=fake_ui_plan), \
         mock.patch.object(tryout, "_resolve_cached_gates", return_value=({"test-webkit": {"name": "test-webkit", "ok": True, "cached": True}}, ["lint"])), \
         mock.patch.object(tryout, "exec_local", return_value={"ok": True, "gates": [{"name": "lint", "ok": True}], "defects": [], "unproven": [], "screenshots": [], "telemetry": {}}) as m_loc2, \
         mock.patch.object(tryout, "_run_remote_tryout", return_value={"ok": True, "gates": [], "defects": [], "unproven": [], "screenshots": ["/tmp/s.png"], "telemetry": {}}) as m_rem2:
        b_hyb2 = tryout.run_tryout(cwd=repo, host="mini", want_screenshots=True, out_dir=str(tmp_path / "hyb2"))
    assert b_hyb2["ok"] and m_loc2.called and m_rem2.called and m_rem2.call_args.args[3] == []

    # uitest._swift_module_cache respects GREENLIGHT_SWIFT_MODULE_CACHE.
    custom_mc = tmp_path / "modcache"
    with mock.patch.dict(os.environ, {"GREENLIGHT_SWIFT_MODULE_CACHE": str(custom_mc)}):
        assert uitest._swift_module_cache() == custom_mc and custom_mc.is_dir()


# ---- 4. Split CPU/GUI slot pools & multi-host pool selection ----

def test_split_remote_pools_and_multi_host_selection(isolated, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _, tryout, *_ = isolated
    repo = tmp_path / "repo"
    repo.mkdir()
    locks = tmp_path / "tryout-root" / "locks"

    # Split pools acquire locks/cpu then locks/gui separately (never nested) and skip gui on cpu failure.
    seen_pools: list[str] = []
    real_acquire = tryout.acquire_slot

    def spy_acquire(lock_dir, *a, **kw):
        seen_pools.append(lock_dir.name)
        return real_acquire(lock_dir, *a, **kw)

    with mock.patch.object(tryout.sys, "platform", "darwin"), \
         mock.patch.object(tryout, "acquire_slot", side_effect=spy_acquire), \
         mock.patch.object(tryout, "_run_gate_cmd", side_effect=lambda cwd, g, argv, **kw: {"name": g, "ok": True, "rc": 0, "secs": 0.1, "detail": "ok"}):
        b = tryout.exec_local(
            repo, tmp_path / "sp1", ["typecheck", "test-swift", "test-ui"], "swift",
            locks, min_free_gb=0.01, split_pools=True,
        )
    assert b["ok"] and seen_pools == ["cpu", "gui"] and b["telemetry"]["split_pools"] is True

    # Status and GC inspect cpu/gui pools and reclaim dead PIDs inside them.
    dead_cpu = locks / "cpu" / "slot-1.lock"
    dead_cpu.mkdir(parents=True)
    (dead_cpu / "meta.json").write_text(json.dumps({"pid": 999999, "ts": 1, "label": "dead-cpu"}))
    live_gui = locks / "gui" / "slot-1.lock"
    live_gui.mkdir(parents=True)
    (live_gui / "meta.json").write_text(json.dumps({"pid": os.getpid(), "ts": int(time.time()), "label": "live-gui"}))
    st = tryout.local_status(tmp_path / "tryout-root")
    assert st["busy"] and len(st["pools"]["gui"]) == 1 and not dead_cpu.exists()

    # configured_hosts & select_remote_host pick first reachable free host.
    cfg = {"host": "mini-1", "hosts": ["mini-1", "mini-2", "mini-3"], "remote_root": "~/.gl"}
    assert tryout.configured_hosts(cfg) == ["mini-1", "mini-2", "mini-3"]
    probes = {
        "mini-1": {"host": "mini-1", "reachable": True, "busy": True},
        "mini-2": {"host": "mini-2", "reachable": False, "busy": True},
        "mini-3": {"host": "mini-3", "reachable": True, "busy": False},
    }
    with mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *a: probes[h]), \
         mock.patch.object(tryout, "_is_this_machine", return_value=False):
        assert tryout.select_remote_host(["mini-1", "mini-2", "mini-3"], cfg, pool="gui") == "mini-3"
        # When all reachable hosts are busy, fall back to first reachable.
        probes["mini-3"]["busy"] = True
        assert tryout.select_remote_host(["mini-1", "mini-2", "mini-3"], cfg, pool="gui") == "mini-1"


# ---- 5. Pre-bake in orchestrate.py, pure docs fast-track & immediate verify microtick ----

def test_docs_fasttrack_and_prebake_orchestration(signed_in_agents, isolated, tmp_path, monkeypatch):
    home, tryout, _, vg, orch, gl, microtick, _ = isolated
    import ws_state

    # Pure docs diff classifier: docs only vs config/code/prompts/workflows/.github/.githooks/.rst/uppercase.
    assert vg.is_pure_docs_diff(["README.md", "docs/guide.md", "CHANGELOG.txt", "docs/api.rst", "README.MD"]) is True
    assert vg.classify_diff(["docs/api.rst", "README.MD"])["tier"] == "docs"
    assert vg.is_pure_docs_diff([]) is False
    assert vg.is_pure_docs_diff(["README.md", ".github/workflows/tests.yml"]) is False
    assert vg.is_pure_docs_diff([".github/PULL_REQUEST_TEMPLATE.md"]) is False
    assert vg.is_pure_docs_diff([".githooks/README.md"]) is False
    assert vg.is_pure_docs_diff(["pyproject.toml"]) is False
    assert vg.is_pure_docs_diff(["prompts/verify.md"]) is False
    assert vg.is_pure_docs_diff(["brand/DESIGN.md"]) is False
    assert vg.is_pure_docs_diff(["scripts/tryout.py"]) is False
    for p in ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", "AGENTS.override.md", "GEMINI.md", "SKILL.md", "pkg/agents.md", ".greenlight/lifecycle.md",
              ".claude/skills/harness/SKILL.md", ".agents/skills/x/notes.md", "docs/.cursor/rules.md", "examples/lifecycles/release-train.md", "pkg/prompts/verify.md", "skills/review/instructions.md", ".claude.md"):
        assert vg.is_pure_docs_diff([p]) is vg.is_pure_docs_diff(["README.md", p]) is vg.is_tests_only_diff(["tests/test_a.py", p]) is False, p
    assert vg.is_pure_docs_diff(["docs/agents.rst", "docs/skills.md", "docs/v1.2/claude-setup.md", "SECURITY.md"]) is True

    # Truncated >60-file diff must NOT fast-track as pure docs.
    gb_trunc = vg.grade_bundle({
        "tier": "docs",
        "diff_files": [f"docs/f{i}.md" for i in range(60)],
        "file_count": 61,
        "gates": [{"name": "lint", "ok": True, "secs": 1.0}],
    })
    assert gb_trunc["provider"] != "docs-fasttrack"

    # External repo with Makefile containing `lint:` only (no `test-py:`) does NOT support tryout pre-bake.
    ext_repo = tmp_path / "ext-repo"
    ext_repo.mkdir()
    (ext_repo / "Makefile").write_text("lint:\n\t@true\n")
    assert orch._repo_supports_tryout(ext_repo, ["lint", "test-py"]) is False
    assert orch._repo_supports_tryout(ext_repo, ["lint"]) is True

    # grade_bundle fast-tracks pure docs bundle without calling decide.batch.
    gb = vg.grade_bundle({
        "tier": "docs",
        "diff_files": ["README.md"],
        "gates": [{"name": "lint", "ok": True, "secs": 1.0}],
    })
    assert gb["verdict"] == "pass" and gb["provider"] == "docs-fasttrack" and not gb["uncalibrated"]

    # Real git repo with Makefile (supports tryout).
    docs_repo, docs_sha = _init_git_repo(
        tmp_path / "docs-case",
        {"Makefile": "lint:\n\t@true\n", "README.md": "v1\n"},
        {"README.md": "v2\n"},
    )
    monkeypatch.setitem(gl.CONFIG, "agents", ["claude"])
    r_docs = {
        "id": "wt-docs", "name": "wt-docs", "card": "wt-docs", "path": str(docs_repo),
        "project": "acme/repo", "forge": "github", "branch": "feat", "linked_mr": 7, "goal": "Update README",
        "mr": {"iid": 7, "sha": docs_sha, "target_branch": "main", "state": "opened", "role": "author",
               "title": "Update README", "web_url": "https://x/7", "source_branch": "feat", "verify": None},
        "next": {"step": "verified", "owner": "agent", "action": "Verify changes"},
    }
    ws_state.observe(r_docs)
    live = {"worktreeId": "wt-docs", "branch": "feat", "linkedPR": 7, "comment": "", "agents": []}
    launched: list[tuple[str, str]] = []
    fake_docs_bundle = {
        "ok": True, "tier": "docs", "runner": "local", "sha": docs_sha,
        "gates": [{"name": "lint", "ok": True, "secs": 0.1, "cached": True}],
        "screenshots": [], "defects": [], "unproven": [], "telemetry": {}, "bundle_path": str(tmp_path / "b.json"),
    }
    with mock.patch.object(orch, "live_worktree", return_value=live), \
         mock.patch.object(orch, "current_mr_state", side_effect=orch.scanned_mr_state), \
         mock.patch.object(gl, "orca", return_value={"worktrees": []}), \
         mock.patch.object(gl, "note"), \
         mock.patch.object(orch, "local_gate_failure", return_value=None), \
         mock.patch.object(tryout, "run_tryout", return_value=fake_docs_bundle), \
         mock.patch.object(orch, "launch", side_effect=lambda a, w, p, **kw: launched.append((a, p))):
        out = orch.act_one(r_docs, "wt-docs", {"do": "dispatch", "sig": orch.sig(r_docs)}, {})
    assert out == ["auto-verified wt-docs (docs fast-track): pass"] and launched == []
    assert gl.verify_status("acme/repo", 7, docs_sha)["verdict"] == "pass"

    # A tests-only diff does too, on its own tier's gates; without one of them, or beside code, a verifier still runs.
    py_gates = [{"name": g, "ok": True, "secs": 0.1} for g in ("lint", "test-py")]
    # The run's own `tests_only` decides (20): it's False when the repo has no target for a gate these tests need.
    for iid, files, gates, only, fast in ((17, ["tests/test_x.py"], py_gates, True, True), (18, ["tests/test_x.py"], py_gates[:1], True, False),
                                          (19, ["tests/test_x.py", "scripts/x.py"], py_gates, False, False),
                                          (20, ["tests/test_x.py"], py_gates, False, False)):
        ws = f"wt-tests-{iid}"
        t_repo, t_sha = _init_git_repo(tmp_path / ws, {"Makefile": "lint:\n\t@true\ntest-py:\n\t@true\n", "README.md": "v1\n"},
                                       {f: "a = 1\n" for f in files})
        r_t = {**r_docs, "id": ws, "name": ws, "card": ws, "path": str(t_repo), "linked_mr": iid,
               "mr": {**r_docs["mr"], "iid": iid, "sha": t_sha}}
        ws_state.observe(r_t)
        bundle = {**fake_docs_bundle, "tier": "python", "sha": t_sha, "gates": gates, "required_gates": ["lint", "test-py"],
                  "tests_only": only}
        launched.clear()
        with mock.patch.object(orch, "live_worktree", return_value={**live, "worktreeId": ws, "linkedPR": iid}), \
             mock.patch.object(orch, "current_mr_state", side_effect=orch.scanned_mr_state), \
             mock.patch.object(gl, "orca", return_value={"worktrees": []}), \
             mock.patch.object(gl, "note"), \
             mock.patch.object(orch, "local_gate_failure", return_value=None), \
             mock.patch.object(tryout, "run_tryout", return_value=bundle), \
             mock.patch.object(orch, "launch", side_effect=lambda a, w, p, **kw: launched.append((a, p))):
            out = orch.act_one(r_t, ws, {"do": "dispatch", "sig": orch.sig(r_t)}, {})
        assert (out == [f"auto-verified {ws} (tests fast-track): pass"]) is fast and bool(launched) is not fast, (iid, out)
        assert (gl.verify_status("acme/repo", iid, t_sha) or {}).get("verdict") == ("pass" if fast else None)
    launched.clear()

    # Code diff where pre-bake hard gate fails -> routes to builder at zero verifier cost.
    code_repo, code_sha = _init_git_repo(
        tmp_path / "code-case",
        {"Makefile": "lint:\n\t@true\ntest-py:\n\t@true\n", "scripts/x.py": "a = 1\n"},
        {"scripts/x.py": "a = 2\n"},
    )
    r_code = {
        **r_docs, "id": "wt-code", "name": "wt-code", "card": "wt-code", "path": str(code_repo), "linked_mr": 8,
        "mr": {**r_docs["mr"], "iid": 8, "sha": code_sha, "verify": None},
    }
    ws_state.observe(r_code)
    live_code = {**live, "worktreeId": "wt-code", "linkedPR": 8}
    fail_bundle = {
        "ok": False, "tier": "python", "runner": "local", "sha": code_sha,
        "gates": [{"name": "test-py", "ok": False, "rc": 1, "detail": "AssertionError"}],
        "defects": ["hard gate `test-py` failed: AssertionError"], "unproven": [], "screenshots": [],
        "bundle_path": str(tmp_path / "fail-bundle.json"),
    }
    with mock.patch.object(orch, "live_worktree", return_value=live_code), \
         mock.patch.object(orch, "current_mr_state", side_effect=orch.scanned_mr_state), \
         mock.patch.object(gl, "orca", return_value={"worktrees": []}), \
         mock.patch.object(gl, "note"), \
         mock.patch.object(orch, "local_gate_failure", return_value=None), \
         mock.patch.object(tryout, "run_tryout", return_value=fail_bundle), \
         mock.patch.object(orch, "launch", side_effect=lambda a, w, p, **kw: launched.append((a, p))):
        out_fail = orch.act_one(r_code, "wt-code", {"do": "dispatch", "sig": orch.sig(r_code)}, {})
    assert any("fix tryout gate test-py (no verifier)" in line for line in out_fail)
    assert launched and "Failed hard gate: test-py" in launched[0][1]

    # Code diff where pre-bake passes -> passes bundle.json & screenshots in verifier brief.
    launched.clear()
    pass_bundle = {
        "ok": True, "tier": "web", "runner": "local+mini", "sha": code_sha,
        "gates": [{"name": "lint", "ok": True, "reused_ci": True}, {"name": "test-webkit", "ok": True, "secs": 4.2}],
        "screenshots": ["/tmp/shot-dark.png"], "defects": [], "unproven": [],
        "bundle_path": str(tmp_path / "pass-bundle.json"),
    }
    r_code2 = {**r_code, "id": "wt-code2", "name": "wt-code2", "card": "wt-code2", "linked_mr": 9, "mr": {**r_code["mr"], "iid": 9}}
    ws_state.observe(r_code2)
    live_code2 = {**live, "worktreeId": "wt-code2", "linkedPR": 9}
    with mock.patch.object(orch, "live_worktree", return_value=live_code2), \
         mock.patch.object(orch, "current_mr_state", side_effect=orch.scanned_mr_state), \
         mock.patch.object(gl, "orca", return_value={"worktrees": []}), \
         mock.patch.object(gl, "note"), \
         mock.patch.object(orch, "local_gate_failure", return_value=None), \
         mock.patch.object(tryout, "run_tryout", return_value=pass_bundle), \
         mock.patch.object(orch, "launch", side_effect=lambda a, w, p, **kw: launched.append((a, p))):
        out_pass = orch.act_one(r_code2, "wt-code2", {"do": "dispatch", "sig": orch.sig(r_code2)}, {})
    assert any(line.startswith("dispatched ") for line in out_pass) and launched
    verifier_prompt = launched[0][1]
    assert "pass-bundle.json" in verifier_prompt and "/tmp/shot-dark.png" in verifier_prompt
    assert "reused CI" in verifier_prompt and "Skip re-running hard gates" in verifier_prompt

    # Budget-clipped timeout in pre-bake must NOT bounce a healthy PR to builder-fix (verifier runs instead).
    launched.clear()
    r_code3 = {**r_code, "id": "wt-code3", "name": "wt-code3", "card": "wt-code3", "linked_mr": 10, "mr": {**r_code["mr"], "iid": 10}}
    ws_state.observe(r_code3)
    live_code3 = {**live, "worktreeId": "wt-code3", "linkedPR": 10}
    timeout_bundle = {
        "ok": False, "tier": "python", "runner": "local", "sha": code_sha,
        "gates": [{"name": "test-py", "ok": False, "rc": 124, "timed_out": True, "budget_clipped": True, "detail": "timed out after 30s"}],
        "defects": ["hard gate `test-py` failed: timed out after 30s"], "unproven": [], "screenshots": [],
        "telemetry": {"budget_exceeded": True}, "bundle_path": str(tmp_path / "to-bundle.json"),
    }
    with mock.patch.object(orch, "live_worktree", return_value=live_code3), \
         mock.patch.object(orch, "current_mr_state", side_effect=orch.scanned_mr_state), \
         mock.patch.object(gl, "orca", return_value={"worktrees": []}), \
         mock.patch.object(gl, "note"), \
         mock.patch.object(orch, "local_gate_failure", return_value=None), \
         mock.patch.object(tryout, "run_tryout", return_value=timeout_bundle), \
         mock.patch.object(orch, "launch", side_effect=lambda a, w, p, **kw: launched.append((a, p))):
        out_to = orch.act_one(r_code3, "wt-code3", {"do": "dispatch", "sig": orch.sig(r_code3)}, {})
    assert any(line.startswith("dispatched ") for line in out_to) and not any("fix tryout gate" in line for line in out_to)

    # Budget exhaustion marks bundle ok=False; errored bundle never attaches as _tryout_prebake; mixed bundle excludes clipped gate.
    assert orch.as_tryout_builder_fix(r_code, {
        "gates": [
            {"name": "lint", "ok": False, "rc": 124, "timed_out": True, "budget_clipped": True, "detail": "timed out"},
            {"name": "test-py", "ok": False, "rc": 1, "detail": "AssertionError"},
        ],
    })[1] == ["test-py"]
    err_bundle = {"ok": False, "error": "ssh timed out", "gates": [], "telemetry": {}, "bundle_path": str(tmp_path / "err.json")}
    launched.clear()
    r_code4 = {**r_code, "id": "wt-code4", "name": "wt-code4", "card": "wt-code4", "linked_mr": 11, "mr": {**r_code["mr"], "iid": 11}}
    ws_state.observe(r_code4)
    live_code4 = {**live, "worktreeId": "wt-code4", "linkedPR": 11}
    with mock.patch.object(orch, "live_worktree", return_value=live_code4), \
         mock.patch.object(orch, "current_mr_state", side_effect=orch.scanned_mr_state), \
         mock.patch.object(gl, "orca", return_value={"worktrees": []}), \
         mock.patch.object(gl, "note"), \
         mock.patch.object(orch, "local_gate_failure", return_value=None), \
         mock.patch.object(tryout, "run_tryout", return_value=err_bundle), \
         mock.patch.object(orch, "launch", side_effect=lambda a, w, p, **kw: launched.append((a, p))):
        orch.act_one(r_code4, "wt-code4", {"do": "dispatch", "sig": orch.sig(r_code4)}, {})
    assert launched and "err.json" not in launched[0][1]

    # _probe_host_slot("local", ...) detects an active lock in tryout_root()/locks.
    loc_lock = tryout.tryout_root() / "locks" / "slot-1.lock"
    loc_lock.mkdir(parents=True)
    (loc_lock / "meta.json").write_text(json.dumps({"pid": os.getpid(), "ts": int(time.time()), "label": "local-busy"}))
    assert tryout._probe_host_slot("local", str(tmp_path / "other-root"), "", 1)["busy"] is True
    (loc_lock / "meta.json").unlink()
    loc_lock.rmdir()


def test_verify_records_immediate_microtick_and_prompts_lifecycle_contract(isolated, tmp_path, monkeypatch):
    home, _, _, _, _, gl, microtick, _ = isolated
    import dash

    ws_dir = tmp_path / "ws-verify"
    ws_dir.mkdir()
    (ws_dir / ".git").mkdir()
    (home / "last.json").write_text(json.dumps({
        "rows": [{"project": "acme/repo", "path": str(ws_dir), "mr": {"iid": 42}}]
    }))

    # verify_cli enqueues an immediately-due microtick with reason="verify".
    before = time.time()
    gl.verify_cli(["acme/repo", "42", "uncertain", "--sha", "abcdef1234", "--summary", "needs a prod key"])
    q = microtick.entries()
    assert len(q) == 1 and q[0]["reasons"] == {"verify": 1} and q[0]["due"] <= time.time() + 1.0
    assert q[0]["due"] <= before + 2.0  # immediate bypasses default 8s debounce

    # Outside pytest and when orchestrator isn't busy, spawns non-blocking microtick.py drain.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("GREENLIGHT_NO_MICROTICK", raising=False)
    with mock.patch.object(microtick, "orchestrator_busy", return_value=False), \
         mock.patch.object(gl.subprocess, "Popen") as m_popen:
        assert gl._trigger_verify_microtick("acme/repo", 42, spawn=True) is True
    assert m_popen.called and "microtick.py" in str(m_popen.call_args.args[0][1]) and "drain" in m_popen.call_args.args[0]

    # Respects config.json microticks.verify: false opt-out.
    (home / "config.json").write_text(json.dumps({"microticks": {"verify": False}}))
    monkeypatch.setattr(microtick, "_cfg_cache", None)
    assert gl._trigger_verify_microtick("acme/repo", 42, spawn=True) is False
    (home / "config.json").unlink()
    monkeypatch.setattr(microtick, "_cfg_cache", None)

    # prompts/verify.md uses only valid dash placeholders, and lifecycles/greenlight.md round-trips.
    verify_md = (ROOT / "prompts" / "verify.md").read_text()
    used = set(re.findall(r"\{(\w+)\}", verify_md))
    allowed = set(dash.COMMON + dash.KINDS["verify"])
    assert used <= allowed, f"unknown placeholders in prompts/verify.md: {used - allowed}"
    assert "pre-baked" in verify_md.lower() and "--reuse-ci" in verify_md

    gl_lc = ROOT / ".greenlight" / "lifecycle.md"
    doc = gl._parse_lifecycle(gl_lc, gl_lc.read_text(), "repo")
    md = gl.lifecycle_md("greenlight", doc)
    assert "verified" in md and "docs" in md


def test_tryout_budget_deadline_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Budget edge cases: finite clamping, 1s ceil, theme-shot TimeoutExpired preservation, narrow slot TimeoutError."""
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    import tryout

    assert tryout._finite_budget(None) is None
    assert tryout._finite_budget(float("inf")) is None
    assert tryout._finite_budget(float("-inf")) is None
    assert tryout._finite_budget(float("nan")) is None
    assert tryout._finite_budget(12.5) == 12.5
    assert tryout._remaining_timeout(None, 0) == 1
    assert tryout._remaining_timeout(None, -5) == 1
    assert tryout._remaining_timeout(time.monotonic() + 0.4, 20) == 1
    assert tryout._remaining_timeout(time.monotonic() - 0.1, 20) == 0

    # _capture_theme_shots preserves earlier screenshots and marks budget_exceeded on TimeoutExpired.
    shot_dir = tmp_path / "shots"
    shot_dir.mkdir()
    calls = {"n": 0}

    def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if "screenshot" in cmd:  # the first shot lands, the second times out
            calls["n"] += 1
            out = Path(cmd[cmd.index("--out") + 1])
            if calls["n"] <= 1:
                out.write_bytes(b"png")
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            raise subprocess.TimeoutExpired(cmd, 5)
        if "resize" in cmd:  # the window takes the width asked for
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "width": int(cmd[cmd.index("--width") + 1])}), "")
        if "toggleChat" in cmd:  # the chat goes out
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "chatShown": False}), "")
        if "eval" in cmd:  # the shot's look is set (a plain shot: no contrast rules)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "result": 0}), "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(tryout.subprocess, "run", fake_run)
    monkeypatch.setattr(tryout.time, "sleep", lambda _s: None)
    shots, tel, unp = tryout._capture_theme_shots(["uitest"], "sock", tmp_path, shot_dir, deadline=time.monotonic() + 30)
    assert len(shots) == 1 and tel.get("budget_exceeded") is True and unp

    # _try_acquire_slot catches TimeoutError from acquire_slot, NOT from body inside `with`.
    @contextlib.contextmanager
    def ok_slot(*_a: object, **_kw: object):
        yield

    monkeypatch.setattr(tryout, "acquire_slot", ok_slot)
    with pytest.raises(TimeoutError, match="inner"), tryout._try_acquire_slot(tmp_path, 1, 1, "x", deadline=time.monotonic() + 10) as got:
        assert got is True
        raise TimeoutError("inner")


def test_run_proc_with_cancel_shared_by_gate_and_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shared _run_proc_with_cancel powers both _run_gate_cancellable (bounded tail) and _run_group_with_cancel."""
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    import tryout

    # 1. _run_group_with_cancel: normal exit, cancel, and timeout.
    ev = threading.Event()
    rc, out, err, timed_out, aborted = tryout._run_group_with_cancel(
        [sys.executable, "-c", "import sys; print('hello'); print('oops', file=sys.stderr)"],
        cwd=tmp_path, timeout=10, cancel_event=ev,
    )
    assert rc == 0 and out.strip() == "hello" and err.strip() == "oops" and not timed_out and not aborted

    ev_cancel = threading.Event()
    threading.Timer(0.15, ev_cancel.set).start()
    rc_c, _o, _e, to_c, ab_c = tryout._run_group_with_cancel(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path, timeout=10, cancel_event=ev_cancel,
    )
    assert rc_c == 130 and ab_c is True and to_c is False

    rc_t, _o2, _e2, to_t, ab_t = tryout._run_group_with_cancel(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path, timeout=1, cancel_event=threading.Event(),
    )
    assert to_t is True and ab_t is False and rc_t != 0

    # 2. _run_gate_cancellable: preserves bounded tail read on >200KB output and fail-fast cancellation.
    t0 = time.monotonic()
    big = tryout._run_gate_cancellable(
        tmp_path, "lint", [sys.executable, "-c", "print('X' * 200000); import sys; sys.exit(1)"],
        dict(os.environ), 10, threading.Event(), t0,
    )
    assert big["ok"] is False and big["rc"] == 1 and len(big["detail"]) <= 240

    ev_pre = threading.Event()
    ev_pre.set()
    aborted_gate = tryout._run_gate_cancellable(
        tmp_path, "lint", [sys.executable, "-c", "print('never')"], dict(os.environ), 10, ev_pre, time.monotonic(),
    )
    assert aborted_gate["aborted"] is True and aborted_gate["rc"] == 130
