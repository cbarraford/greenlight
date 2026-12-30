"""Unit & contract tests for scripts/fuzz_backend.py."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import fuzz_backend

REQUIRED_KEYS = frozenset({
    "oracle",
    "track",
    "fixture",
    "title",
    "summary",
    "details",
    "where",
    "reproducible",
    "repro_cmd",
})


def _assert_valid_finding(f: dict[str, Any]) -> None:
    assert set(f.keys()) == REQUIRED_KEYS
    assert f["oracle"] in fuzz_backend.VALID_ORACLES
    assert f["track"] == "backend_fuzz"
    assert isinstance(f["fixture"], str) and f["fixture"]
    assert isinstance(f["title"], str) and 0 < len(f["title"]) <= 140
    assert isinstance(f["summary"], str) and len(f["summary"]) <= 400
    assert isinstance(f["details"], str) and len(f["details"]) <= 4000
    assert isinstance(f["where"], str) and len(f["where"]) <= 160
    assert isinstance(f["reproducible"], bool)
    assert isinstance(f["repro_cmd"], str) and "fuzz_backend.py" in f["repro_cmd"]
    # Never leak the real user home path into repro_cmd
    real_home = str(Path.home())
    assert real_home not in f["repro_cmd"]


def test_make_finding_contract_and_oracle_normalization():
    f = fuzz_backend.make_finding(
        oracle="unknown_oracle",
        fixture="parsers",
        title="t" * 200,
        summary="s" * 500,
        details="d" * 5000,
        where="w" * 200,
        reproducible=True,
        repro_cmd="python3 scripts/fuzz_backend.py --seed 1 --suite parsers",
    )
    _assert_valid_finding(f)
    assert f["oracle"] == "python_exception"
    assert len(f["title"]) == 140
    assert len(f["summary"]) == 400
    assert len(f["details"]) == 4000
    assert len(f["where"]) == 160


def test_run_all_contract_isolation_and_no_tmux_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    canary_home = tmp_path / "canary-gl-home"
    canary_home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(canary_home))
    orig_sock = "gl-canary-sock"
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", orig_sock)

    findings = fuzz_backend.run_all(seed=17)
    assert isinstance(findings, list)
    for f in findings:
        _assert_valid_finding(f)

    # Environment restored and canary home completely untouched
    assert os.environ.get("GREENLIGHT_HOME") == str(canary_home)
    assert os.environ.get("GREENLIGHT_TMUX_SOCKET") == orig_sock
    assert list(canary_home.iterdir()) == []

    # Private fuzz tmux server must be torn down cleanly
    fuzz_sock = f"gl-fuzz-{os.getpid()}-{17 % 100000}"
    if shutil.which("tmux"):
        assert fuzz_backend._list_tmux_sessions(fuzz_sock) == []


def test_deterministic_suites_are_repeatable(gl_home: Path):
    _ = gl_home
    det_suites = ["parsers", "agent_state", "cli_security", "workbench"]
    run1 = fuzz_backend.run_all(seed=99, suites=det_suites)
    run2 = fuzz_backend.run_all(seed=99, suites=det_suites)
    assert run1 == run2
    for f in run1:
        _assert_valid_finding(f)


def test_synthetic_exception_detection_and_dedup(monkeypatch: pytest.MonkeyPatch):
    def boom(_x: int) -> None:
        raise RuntimeError("synthetic failure")

    cases = [
        ("fake.py:boom", boom, (1,)),
        ("fake.py:boom", boom, (2,)),  # same where + exc type -> deduplicated
    ]
    hits = fuzz_backend._run_probe_cases(cases, "parsers", seed=5, suite="parsers")
    assert len(hits) == 1
    _assert_valid_finding(hits[0])
    assert hits[0]["oracle"] == "python_exception"
    assert hits[0]["reproducible"] is True
    assert "synthetic failure" in hits[0]["summary"]

    # run_all isolates crashing suites and deduplicates identical findings across suites
    dup_finding = fuzz_backend.make_finding(
        oracle="security",
        fixture="dup",
        title="Dup hit",
        summary="same",
        details="d",
        where="scripts/fake.py:1",
        reproducible=True,
        repro_cmd="python3 scripts/fuzz_backend.py --seed 5 --suite a",
    )
    fake_suites = {
        "a": lambda _seed: [dict(dup_finding)],
        "b": lambda _seed: [dict(dup_finding)],
        "c": lambda _seed: (_ for _ in ()).throw(ValueError("suite blew up")),
    }
    monkeypatch.setattr(fuzz_backend, "SUITES", fake_suites)
    out = fuzz_backend.run_all(seed=5)
    assert len(out) == 2
    assert {f["oracle"] for f in out} == {"security", "harness_error"}
    harness_hit = next(f for f in out if f["oracle"] == "harness_error")
    assert harness_hit["reproducible"] is False
    for f in out:
        _assert_valid_finding(f)


def test_synthetic_security_detection_dwim_and_adopt(monkeypatch: pytest.MonkeyPatch):
    import adopt
    import dwim

    # 1. DWIM destructive action guard violation -> oracle="security"
    monkeypatch.setattr(dwim, "plan", lambda _o: {"kind": "act", "actions": [{"op": "merge"}]})
    dwim_hits = fuzz_backend._check_dwim_destructive_invariant(seed=11)
    assert len(dwim_hits) == 1
    _assert_valid_finding(dwim_hits[0])
    assert dwim_hits[0]["oracle"] == "security"

    # 2. adopt._valid_branch accepting option-injection -> oracle="security"
    monkeypatch.setattr(adopt, "_valid_branch", lambda _b: True)
    with fuzz_backend.isolated_env(11) as (home, _):
        sec_hits = fuzz_backend._fuzz_branch_and_tar_security(home, seed=11)
    assert any(h["oracle"] == "security" and "adopt._valid_branch" in h["title"] for h in sec_hits)


def test_isolated_env_leaves_no_module_pinned_to_a_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Modules that work their paths out from GREENLIGHT_HOME must follow it again afterwards, whichever test runs next."""
    import autonomy
    import ws_state

    for name in ("before", "after"):
        monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / name))
        assert autonomy.STATE == ws_state.STATE == tmp_path / name
        with fuzz_backend.isolated_env(5) as (home, _):
            assert autonomy.STATE == ws_state.STATE == home


def test_synthetic_process_leak_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    class _FakeProc:
        def __init__(self) -> None:
            self.stdin = _FakeWriter()
            self.stdout = None
            self.stderr = _FakeReader()
            self._rc = 0

        def poll(self) -> int:
            return self._rc

        def wait(self, timeout: float = 5.0) -> int:
            _ = timeout
            return self._rc

        def kill(self) -> None:
            pass

    class _FakeWriter:
        def write(self, _b: bytes) -> int:
            return len(_b)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeReader:
        def read(self) -> bytes:
            return b""

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setattr(fuzz_backend, "_read_bridge_lines", lambda _p, timeout_s=4.0: [{"e": "pong"}])
    monkeypatch.setattr(fuzz_backend, "_list_tmux_sessions", lambda _s: ["gl-warm-12345-abcd"])

    hits = fuzz_backend._fuzz_term_bridge_protocol(tmp_path, "gl-fuzz-fake", seed=3)
    assert len(hits) == 1
    _assert_valid_finding(hits[0])
    assert hits[0]["oracle"] == "process_leak"
    assert "gl-warm-12345-abcd" in hits[0]["summary"]


def test_tmux_suite_skips_gracefully_without_tmux(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert fuzz_backend.fuzz_tmux_bridge(seed=1) == []


def test_cli_json_output_and_exit_codes(tmp_path: Path):
    env = {**os.environ, "GREENLIGHT_HOME": str(tmp_path / "cli-home")}
    # agent_state suite runs cleanly (exit 0, valid JSON list)
    p_clean = subprocess.run(
        [sys.executable, str(fuzz_backend.SCRIPTS_DIR / "fuzz_backend.py"), "--seed", "7", "--suite", "agent_state", "--json"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    data_clean = json.loads(p_clean.stdout)
    assert isinstance(data_clean, list)
    assert p_clean.returncode == (1 if data_clean else 0)
    for item in data_clean:
        _assert_valid_finding(item)

    # parsers suite returns valid JSON array and consistent exit code
    p_parse = subprocess.run(
        [sys.executable, str(fuzz_backend.SCRIPTS_DIR / "fuzz_backend.py"), "--seed", "7", "--suite", "parsers", "--json"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    data_parse = json.loads(p_parse.stdout)
    assert isinstance(data_parse, list)
    assert p_parse.returncode == (1 if data_parse else 0)
    for item in data_parse:
        _assert_valid_finding(item)


def test_main_in_process_and_synthetic_guard_findings(gl_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    import ade_common
    import update

    _ = gl_home
    rc = fuzz_backend.main(["--seed", "3", "--suite", "agent_state"])
    out = capsys.readouterr().out
    assert rc == 0 and "fuzz_backend: seed=3" in out

    # Synthetic ANSI escape leak in ade_common.plain
    monkeypatch.setattr(ade_common, "plain", lambda ln, ghost=True: ln)
    hits_ansi = fuzz_backend._fuzz_ade_common(fuzz_backend.random.Random(1), seed=3)
    assert any("ANSI" in h["title"] for h in hits_ansi)

    # Synthetic tar-traversal bypass in update._members_ok
    monkeypatch.setattr(update, "_members_ok", lambda _tf, _dest: None)
    with fuzz_backend.isolated_env(3) as (home, _):
        hits_tar = fuzz_backend._fuzz_branch_and_tar_security(home, seed=3)
    assert any(h["oracle"] == "security" and "update._members_ok" in h["title"] for h in hits_tar)


def test_review_fixes_session_loops_and_toctou_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import pane_log
    import term_bridge

    # MEDIUM #7: pane_log accepting first payload ("-evil") must NOT skip term_bridge checks on later payloads ("../sock")
    monkeypatch.setattr(pane_log, "valid_session", lambda s: s if s == "-evil" else (_ for _ in ()).throw(ValueError("bad")))
    monkeypatch.setattr(term_bridge, "valid_session", lambda s: s if s == "../sock" else None)
    sec_hits = fuzz_backend._fuzz_secret_and_session_security(seed=9)
    wheres = {h["where"] for h in sec_hits}
    assert "scripts/pane_log.py:valid_session" in wheres, sec_hits
    assert "scripts/term_bridge.py:valid_session" in wheres, sec_hits
    for h in sec_hits:
        _assert_valid_finding(h)

    # LOW #11: _fuzz_tmux_toctou requires 2/2 confirmation passes before setting reproducible=True
    flake_home = tmp_path / "flake"
    confirm_home = tmp_path / "confirm"
    flake_home.mkdir()
    confirm_home.mkdir()
    monkeypatch.setattr(fuzz_backend, "_init_temp_git_repo", lambda _p: None)
    calls = iter([(RuntimeError("transient glitch"), "scripts/ade_basement.py:worktrees"), None])
    monkeypatch.setattr(fuzz_backend, "_run_tmux_toctou_pass", lambda *_a: next(calls))
    flake_hits = fuzz_backend._fuzz_tmux_toctou(flake_home, "gl-sock-1", seed=4)
    assert len(flake_hits) == 1
    _assert_valid_finding(flake_hits[0])
    assert flake_hits[0]["reproducible"] is False
    assert "1/2" in flake_hits[0]["details"]

    monkeypatch.setattr(
        fuzz_backend,
        "_run_tmux_toctou_pass",
        lambda *_a: (RuntimeError("consistent toctou"), "scripts/ade_basement.py:worktrees"),
    )
    confirmed_hits = fuzz_backend._fuzz_tmux_toctou(confirm_home, "gl-sock-2", seed=4)
    assert len(confirmed_hits) == 1
    _assert_valid_finding(confirmed_hits[0])
    assert confirmed_hits[0]["reproducible"] is True
    assert "2/2" in confirmed_hits[0]["details"]



BREAK = {  # a lock that no longer locks -> what the fuzzer must blame
    "import contextlib, ade_common; ade_common.locked = lambda f: contextlib.nullcontext()": "scripts/ade_common.py:set_goal",
    "import contextlib, fullsend; fullsend._lock = contextlib.nullcontext": "scripts/fullsend.py:set_member",
    "import contextlib, last_agent; last_agent._lock = contextlib.nullcontext": "scripts/last_agent.py:note",
    "import contextlib, ws_state; ws_state.lock = contextlib.nullcontext": "scripts/ws_state.py:update",
}


@pytest.mark.parametrize("broken", BREAK)
def test_state_locks_names_the_file_whose_lock_is_broken(broken: str, monkeypatch: pytest.MonkeyPatch):
    assert fuzz_backend.fuzz_state_locks(seed=2) == []
    monkeypatch.setattr(fuzz_backend, "STATE_WORKER", f"{broken}\n{fuzz_backend.STATE_WORKER}")
    hits = fuzz_backend.fuzz_state_locks(seed=2)
    assert [h["where"] for h in hits] == [BREAK[broken]], hits
    _assert_valid_finding(hits[0])
    assert "lost [" in hits[0]["summary"]


def test_state_locks_reports_a_shared_slot_a_torn_file_and_a_stuck_writer(monkeypatch: pytest.MonkeyPatch):
    worker = fuzz_backend.STATE_WORKER
    # A slot lock that lets everyone in: a second holder finds the first one's marker.
    monkeypatch.setattr(fuzz_backend, "STATE_WORKER", "import contextlib; from _gl import state_io\n"
                        f"state_io.acquire_slot = lambda *a, **k: contextlib.nullcontext()\n{worker}")
    slot = fuzz_backend.fuzz_state_locks(seed=1)
    assert slot and all("slot-in-use" in h["summary"] for h in slot), slot

    # A writer that skips the temp file: a reader catches the file half written.
    monkeypatch.setattr(fuzz_backend, "STATE_WORKER", "import time, ade_common\n"
                        "def in_place(path, goal):\n"
                        "    with ade_common.locked(ade_common._goals()), open(ade_common._goals(), 'w') as fh:\n"
                        "        fh.write('{{'); fh.flush(); time.sleep(0.05); fh.write('}}')\n"
                        f"ade_common.set_goal = in_place\n{worker}")
    assert "half-written" in fuzz_backend.fuzz_state_locks(seed=1)[0]["summary"]

    # Writers that never finish, or never get past their imports, are reported and killed, not waited for.
    monkeypatch.setattr(fuzz_backend, "STATE_TIMEOUT", 0.2)
    monkeypatch.setattr(fuzz_backend, "STATE_WORKER", "import time; time.sleep(60)")
    began = time.monotonic()
    stuck = fuzz_backend.fuzz_state_locks(seed=1)
    assert len(stuck) == 1 and "still blocked" in stuck[0]["summary"], stuck
    assert time.monotonic() - began < 30


def test_state_locks_reports_a_writer_killed_after_its_last_write_and_misplaced_values(monkeypatch: pytest.MonkeyPatch):
    worker = fuzz_backend.STATE_WORKER
    monkeypatch.setattr(fuzz_backend, "STATE_WORKER", f"{worker}; import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
    killed = fuzz_backend.fuzz_state_locks(seed=1)
    assert killed and all("exit -9" in h["summary"] for h in killed), killed

    # Every value is there, but two worktrees hold each other's.
    swap = "tag.replace('r1', 'rX').replace('r2', 'r1').replace('rX', 'r2')"
    monkeypatch.setattr(fuzz_backend, "STATE_WORKER", "import ade_common, fullsend\n"
                        "goal, member = ade_common.set_goal, fullsend.set_member\n"
                        f"ade_common.set_goal = lambda path, tag: goal(path, {swap})\n"
                        f"fullsend.set_member = lambda path, tag, *a, **k: member(path, {swap}, *a, **k)\n{worker}")
    assert [h["where"] for h in fuzz_backend.fuzz_state_locks(seed=1)] == ["scripts/ade_common.py:set_goal", "scripts/fullsend.py:set_member"]

    # Every worktree is there by name, but under another folder.
    moved = "path.replace('/wt/', '/elsewhere/')"
    monkeypatch.setattr(fuzz_backend, "STATE_WORKER", "import ade_common, fullsend, last_agent\n"
                        "goal, member, note = ade_common.set_goal, fullsend.set_member, last_agent.note\n"
                        f"ade_common.set_goal = lambda path, tag: goal({moved}, tag)\n"
                        f"fullsend.set_member = lambda path, *a, **k: member({moved}, *a, **k)\n"
                        f"last_agent.note = lambda seen: note({{{{{moved}: v for path, v in seen.items()}}}})\n{worker}")
    assert [h["where"] for h in fuzz_backend.fuzz_state_locks(seed=1)] == [
        "scripts/ade_common.py:set_goal", "scripts/fullsend.py:set_member", "scripts/last_agent.py:note"]


def test_a_journal_line_still_being_appended_is_not_torn(tmp_path: Path):
    journal = tmp_path / "decisions.jsonl"
    journal.write_text('{"key": "a"}\n{"key": "b')
    assert fuzz_backend._torn_state(tmp_path) is None
    journal.write_text('{"key": "a"}\n{"key": "b\n{"key": "c"}\n')
    assert fuzz_backend._torn_state(tmp_path) == "decisions.jsonl"
    journal.unlink()
    (tmp_path / "goals.json").write_text('{"a": ')
    assert fuzz_backend._torn_state(tmp_path) == "goals.json"


def test_a_writer_that_cannot_start_ends_the_ones_already_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    popen, begun = subprocess.Popen, []

    def third_fails(*a: Any, **k: Any) -> Any:
        if len(begun) == 2:
            raise OSError("no more processes")
        begun.append(popen(*a, **k))
        return begun[-1]

    monkeypatch.setattr(fuzz_backend.subprocess, "Popen", third_fails)
    with pytest.raises(OSError, match="no more processes"):
        fuzz_backend._run_state_pass(tmp_path / "home", 0)
    assert len(begun) == 2 and all(p.returncode is not None for p in begun)


def test_a_state_writer_left_alone_ends_by_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(fuzz_backend.SCRIPTS_DIR))
    code = "import fuzz_backend; fuzz_backend.STATE_TIMEOUT = 0.3; fuzz_backend._state_worker(0, 0)"
    left = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert left.returncode == 1 and "never reached step 0-0" in left.stderr


def test_smoke_runs_the_fast_suites_on_each_seed(gl_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    _ = gl_home
    ran: list[tuple[int, list[str] | None]] = []
    monkeypatch.setattr(fuzz_backend, "run_all", lambda seed, suites: ran.append((seed, suites)) or [])
    assert fuzz_backend.main(["--smoke", "--seed", "5"]) == 0
    assert ran == [(s, ["state_locks", "parsers", "agent_state", "invariants"]) for s in (5, 6, 7)]
    assert "findings=0" in capsys.readouterr().out
