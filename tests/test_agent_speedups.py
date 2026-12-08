"""Tests for agent throughput speedups: precheck stuck-fork filter, missing-worktree launch guard,
parallel live_threads, parallel local_gates, and ephemeral worker briefs."""
import contextlib
import io
import json
import shlex
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import ade_basement
import audit
import diag
import greenlight
import local_gates
import orchestrate
import peers
import ws_state

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


# ---------------------------------------------------------------------------
# ade_basement.launch missing-worktree & cd shell guard
# ---------------------------------------------------------------------------

def test_basement_launch_refuses_missing_local_worktree_before_outside(gl_home, tmp_path, monkeypatch):
    missing = str(tmp_path / "deleted-worktree")
    called = []
    monkeypatch.setattr(peers, "hint", lambda p: " (on mini)")
    monkeypatch.setattr(ade_basement, "outside", lambda *a, **k: called.append("outside") or "claude")
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: called.append("tmux") or "%1")
    with pytest.raises(RuntimeError, match=r"worktree not found: no native workspace at .* \(on mini\)"):
        ade_basement.launch(missing, "claude", "do work")
    assert called == [], "missing worktree must fail before outside() or tmux"


def test_basement_launch_guards_shell_cd_for_existing_and_dash_paths(gl_home, tmp_path, monkeypatch):
    ws = tmp_path / "-weird worktree"
    ws.mkdir()
    tmux_calls = []
    monkeypatch.setattr(ade_basement, "outside", lambda *a, **k: None)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: tmux_calls.append(a) or "%7\n")
    out = ade_basement.launch(str(ws), "claude", "fix")
    assert out["terminal"]["handle"] == "%7"
    new_sess = next(c for c in tmux_calls if c and c[0] == "new-session")
    shell_arg = next(x for x in new_sess if "$SHELL -lic" in x)
    tokens = shlex.split(shell_arg.split("; exec $SHELL -l")[0])
    inner_cmd = tokens[tokens.index("-lic") + 1]
    assert inner_cmd.startswith(f"cd -- {shlex.quote(str(ws.resolve()))} || exit 1; ")


# ---------------------------------------------------------------------------
# greenlight precheck stuck-fork filter & ws_state.would_reset
# ---------------------------------------------------------------------------

def _agent_row(
    name="ws-a",
    sha="aaa111",
    step="threads",
    owner="agent",
    branch="feat/a",
    goal="ship it",
    iid=10,
    target="main",
    threads=1,
    threads_fp="fp-1",
    failed_jobs=None,
    project="acme/repo",
    forge="gitlab",
):
    return {
        "name": name,
        "id": f"id-{name}",
        "path": f"/tmp/{name}",
        "project": project,
        "forge": forge,
        "branch": branch,
        "goal": goal,
        "mr": {
            "iid": iid,
            "sha": sha,
            "target_branch": target,
            "threads": threads,
            "threads_fingerprint": threads_fp,
            "failed_jobs": failed_jobs or [],
        },
        "next": {"owner": owner, "step": step, "action": "Resolve MR Threads"},
    }


def _seed_held_card(row, **overrides):
    key = ws_state.keyed([dict(row)], migrate=False)[0]["card"]
    card = ws_state.load(key)
    card["last_stage"] = ws_state.stage_of(row)
    card["branch"] = row["branch"]
    card["project"] = row["project"]
    card["forge"] = row["forge"]
    card["target_branch"] = row["mr"]["target_branch"]
    card["goal_source"] = row["goal"]
    card["situation_source"] = json.dumps(ws_state._situation_of(row))
    card["forks"][orchestrate.sig(row)] = {
        "choice": orchestrate.FORK[-1],
        "done": True,
        "ping_key": f"@stuck:{row['name']}",
        "ts": 1000,
    }
    card.update(overrides)
    ws_state.save(card)
    return key


def test_precheck_held_stuck_agent_answers_and_non_mutation(gl_home):
    row = _agent_row()
    # 1. Fresh agent row without a fork is actionable; caller dict is not mutated
    assert greenlight._actionable_precheck_counts([row]) == (1, 0)
    assert "card" not in row

    # 2. Unanswered stuck fork holds the row
    _seed_held_card(row)
    assert greenlight._actionable_precheck_counts([row]) == (0, 1)

    # 3. Answering "leave it" (choice == 1) keeps the row held
    (gl_home / "decisions.jsonl").write_text(
        json.dumps({"key": f"@stuck:{row['name']}", "ts": 1000, "answered": 1020, "choice": 1}) + "\n"
    )
    assert greenlight._actionable_precheck_counts([row]) == (0, 1)

    # 4. A greenlight-owned row alongside the held agent row still wakes the run
    gl_row = _agent_row(name="ws-gl", owner="greenlight", step="merge")
    assert greenlight._actionable_precheck_counts([row, gl_row]) == (1, 1)

    # 5. Answering "dispatch again" (choice == 0) wakes the row
    (gl_home / "decisions.jsonl").write_text(
        json.dumps({"key": f"@stuck:{row['name']}", "ts": 1000, "answered": 1050, "choice": 0}) + "\n"
    )
    assert greenlight._actionable_precheck_counts([row]) == (1, 0)



def test_an_open_stuck_question_makes_the_row_the_users(gl_home):
    # a full-send (Steward) member too: the tick won't dispatch it, so it must not sit as an agent row nothing moves
    row, free = _agent_row(), _agent_row(name="ws-free")
    _seed_held_card(row, steward={"mode": "watch"})
    greenlight.asking_holds([row, free])
    assert row["next"]["owner"] == "me" and row["next"]["asked"] == f"@stuck:{row['name']}", row["next"]
    assert row["next"]["action"].startswith("waiting on your answer") and free["next"]["owner"] == "agent"
    row = _agent_row()  # "leave it": still yours, said as what you chose
    (gl_home / "decisions.jsonl").write_text(json.dumps({"key": f"@stuck:{row['name']}", "ts": 1000, "answered": 1020, "choice": 1}) + "\n")
    greenlight.asking_holds([row])
    assert row["next"]["owner"] == "me" and row["next"]["action"].startswith("you left it")
    row = _agent_row()  # "dispatch again": the agent's
    (gl_home / "decisions.jsonl").write_text(json.dumps({"key": f"@stuck:{row['name']}", "ts": 1000, "answered": 1050, "choice": 0}) + "\n")
    greenlight.asking_holds([row])
    assert row["next"]["owner"] == "agent"


@pytest.mark.parametrize(
    "label,mutated_row",
    [
        ("new_sha", _agent_row(sha="bbb222")),
        ("new_threads_count", _agent_row(threads=2)),
        ("new_threads_fp", _agent_row(threads_fp="fp-2")),
        ("new_failed_jobs", _agent_row(step="ci_green", failed_jobs=[{"stage": "test", "name": "job2"}])),
        ("goal_changed", _agent_row(goal="new goal")),
        ("branch_changed", _agent_row(branch="feat/b")),
        ("target_changed", _agent_row(target="release")),
        ("mr_iid_changed", _agent_row(iid=11)),
        ("project_changed", _agent_row(project="acme/other")),
        ("forge_changed", _agent_row(forge="github")),
    ],
)
def test_precheck_wakes_when_observe_would_reset(gl_home, label, mutated_row):
    base = _agent_row(
        step="ci_green" if label == "new_failed_jobs" else "threads",
        failed_jobs=[{"stage": "test", "name": "job1"}] if label == "new_failed_jobs" else [],
    )
    _seed_held_card(base)
    assert greenlight._actionable_precheck_counts([base]) == (0, 1)
    assert greenlight._actionable_precheck_counts([mutated_row]) == (1, 0), label


def test_precheck_wakes_on_pending_dispatch_steward_and_corrupt_state(gl_home):
    # Pending dispatch wakes
    r1 = _agent_row(name="ws-pending")
    _seed_held_card(r1, dispatches=[{"sig": "threads@aaa111", "pending": True, "ts": 1000}])
    assert greenlight._actionable_precheck_counts([r1]) == (1, 0)

    # Steward mode wakes
    r2 = _agent_row(name="ws-steward")
    _seed_held_card(r2, steward={"mode": "watch"})
    assert greenlight._actionable_precheck_counts([r2]) == (1, 0)

    # Corrupt forks / ts=None / non-dict decision record fail open per row without crashing
    r_bad = _agent_row(name="ws-bad")
    _seed_held_card(r_bad)
    key = ws_state.keyed([dict(r_bad)], migrate=False)[0]["card"]
    c = ws_state.load(key)
    c["forks"][orchestrate.sig(r_bad)]["ts"] = None
    ws_state.save(c)
    (gl_home / "decisions.jsonl").write_text('"not-a-dict"\n123\n')

    r_good = _agent_row(name="ws-good")
    _seed_held_card(r_good)
    assert greenlight._actionable_precheck_counts([r_bad, r_good]) == (1, 1)

    # Non-dict forks / corrupt situation_source fail open cleanly
    c["forks"] = ["broken"]
    c["situation_source"] = "{not-json"
    ws_state.save(c)
    assert greenlight._actionable_precheck_counts([r_bad, r_good]) == (1, 1)


# ---------------------------------------------------------------------------
# audit.live_threads parallel batch, validation, and cancellation
# ---------------------------------------------------------------------------

def test_live_threads_fetches_batch_in_parallel(monkeypatch):
    barrier = threading.Barrier(4, timeout=5)

    def fake_snap(project, iid, forge, tid):
        barrier.wait()
        return {"text": f"body-{tid}", "ids": ["1"]}

    monkeypatch.setattr(audit, "live_thread_snapshot", fake_snap)
    got = audit.live_threads("acme/repo", 1, "gitlab", ["t1", "t2", "t3", "t4", "t2"])
    assert list(got.keys()) == ["t1", "t2", "t3", "t4"]
    assert got == {"t1": "body-t1", "t2": "body-t2", "t3": "body-t3", "t4": "body-t4"}


def test_live_threads_edge_cases_validation_and_error(monkeypatch):
    calls = []
    monkeypatch.setattr(audit, "live_thread_snapshot", lambda p, i, f, tid: calls.append(tid) or {"text": f"x-{tid}", "ids": ["1"]})
    assert audit.live_threads("acme/repo", 1, "gitlab", []) == {}
    assert audit.live_threads("acme/repo", 1, "gitlab", ["only"]) == {"only": "x-only"}
    assert calls == ["only"]

    for bad in ([""], [None], [123], ["ok", ""]):
        calls.clear()
        with pytest.raises(ValueError, match="nonempty thread_id"):
            audit.live_threads("acme/repo", 1, "gitlab", bad)
        assert calls == [], "invalid thread_id must fail before submitting any fetch"

    def failing_snap(project, iid, forge, tid):
        if tid == "bad":
            raise RuntimeError("boom")
        return {"text": tid, "ids": ["1"]}

    monkeypatch.setattr(audit, "live_thread_snapshot", failing_snap)
    with pytest.raises(RuntimeError, match="boom"):
        audit.live_threads("acme/repo", 1, "gitlab", ["t1", "bad", "t3"])


# ---------------------------------------------------------------------------
# local_gates parallel execution, budget, short-circuit, edit attribution, diag
# ---------------------------------------------------------------------------

def _make_git_branch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    git("init", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "Test")
    (repo / "a.py").write_text("x = 1\n")
    git("add", "a.py")
    git("commit", "-m", "init")
    git("checkout", "-b", "feat")
    (repo / "a.py").write_text("x = 2\n")
    git("add", "a.py")
    git("commit", "-m", "edit")
    return repo


def _rendezvous_cmd(mine: Path, peer: Path) -> str:
    code = (
        "import pathlib, sys, time; "
        f"pathlib.Path({str(mine)!r}).write_text('ok'); "
        f"end = time.monotonic() + 5; "
        f"p = pathlib.Path({str(peer)!r}); "
        "exec('while not p.exists():\\n if time.monotonic() > end: sys.exit(1)\\n time.sleep(0.01)')"
    )
    return f"{PY} -c {shlex.quote(code)}"


def test_local_gates_parallel_rendezvous_cache_diag_and_declared_order(gl_home, tmp_path):
    repo = _make_git_branch(tmp_path)
    f1, f2 = tmp_path / "r1.ready", tmp_path / "r2.ready"
    g1 = {"name": "sync1", "cmd": _rendezvous_cmd(f1, f2), "globs": [], "timeout": 10, "on": ["push"]}
    g2 = {"name": "sync2", "cmd": _rendezvous_cmd(f2, f1), "globs": [], "timeout": 10, "on": ["push"]}
    res = local_gates.run(str(repo), target="main", gates=[g1, g2], parallel=True)
    assert res["ok"] and [r["name"] for r in res["ran"]] == ["sync1", "sync2"]

    # Cached replay on unchanged tree
    res2 = local_gates.run(str(repo), target="main", gates=[g1, g2], parallel=True)
    assert res2["ok"] and all(r["cached"] for r in res2["ran"])

    # Diag records numeric secs and gate_secs with no dropped fields so diag.spans() sees parallel gates
    events = [e for e in diag.read() if e.get("kind") == "local_gate"]
    assert len(events) == 4
    assert all(isinstance(e.get("secs"), (int, float)) for e in events)
    assert all(isinstance(e.get("gate_secs"), (int, float)) for e in events)
    assert all(not e.get("dropped") for e in events)
    assert "local_gate" in diag.spans(events)

    # Declared-order failure when two uncached gates fail out of completion order
    g_slow_fail = {"name": "first_fail", "cmd": f"{PY} -c \"import sys, time; time.sleep(0.15); sys.exit(3)\"", "globs": [], "timeout": 10, "on": ["push"]}
    g_fast_fail = {"name": "second_fail", "cmd": f"{PY} -c \"import sys; sys.exit(2)\"", "globs": [], "timeout": 10, "on": ["push"]}
    res3 = local_gates.run(str(repo), target="main", gates=[g_slow_fail, g_fast_fail], parallel=True)
    assert not res3["ok"] and res3["failed"]["name"] == "first_fail" and res3["failed"]["rc"] == 3


def test_local_gates_parallel_cached_failure_short_circuits(gl_home, tmp_path):
    repo = _make_git_branch(tmp_path)
    marker = tmp_path / "should_not_run"
    g_fail = {"name": "cached_fail", "cmd": f"{PY} -c \"import sys; sys.exit(2)\"", "globs": [], "timeout": 10, "on": ["verify"]}
    g_after = {"name": "after", "cmd": f"{PY} -c \"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran')\"", "globs": [], "timeout": 10, "on": ["verify"]}
    # Seed cached failure in verify phase
    first = local_gates.run(str(repo), phase="verify", target="main", gates=[g_fail])
    assert not first["ok"]
    # Parallel run must short-circuit at the cached failure and never execute g_after
    second = local_gates.run(str(repo), phase="verify", target="main", gates=[g_fail, g_after], parallel=True)
    assert not second["ok"]
    assert [r["name"] for r in second["ran"]] == ["cached_fail"] and second["ran"][0]["cached"]
    assert not marker.exists()


def test_local_gates_parallel_budget_skips_queued_wave(gl_home, tmp_path, monkeypatch):
    repo = _make_git_branch(tmp_path)
    clock = [100.0]
    barrier = threading.Barrier(4, action=lambda: clock.__setitem__(0, 103.0), timeout=5)
    monkeypatch.setattr(local_gates.time, "monotonic", lambda: clock[0])

    def fake_exec(gate, path):
        barrier.wait()  # action advances clock to 103.0 before any wave-1 worker returns (remaining 3s < 5s)
        return {"result": "pass", "rc": 0, "secs": 0.1, "tail": ""}

    monkeypatch.setattr(local_gates, "execute", fake_exec)
    gates = [{"name": f"g{i}", "cmd": "true", "globs": [], "timeout": 5, "on": ["push"]} for i in range(6)]
    res = local_gates.run(str(repo), target="main", gates=gates, budget=6.0, parallel=True)
    assert res["ok"]
    assert [r["name"] for r in res["ran"]] == ["g0", "g1", "g2", "g3"]
    assert res["skipped"] == ["g4", "g5"]


def test_local_gates_parallel_edited_batch_attribution_and_uncached(gl_home, tmp_path, monkeypatch):
    repo = _make_git_branch(tmp_path)
    g_clean = {"name": "lint", "cmd": f"{PY} -c \"print('ok')\"", "globs": [], "timeout": 10, "on": ["push"]}
    g_dirty = {
        "name": "fmt",
        "cmd": f"{PY} -c \"import pathlib; pathlib.Path('a.py').write_text('x = 99\\n')\"",
        "globs": [],
        "timeout": 10,
        "on": ["push"],
    }
    res = local_gates.run(str(repo), target="main", gates=[g_clean, g_dirty], parallel=True)
    assert not res["ok"] and res["failed"]["edited"]
    assert "a parallel check batch (lint, fmt)" in res["failed"]["tail"]
    assert "a parallel check batch (lint, fmt)" in local_gates.failure_text(res)
    # Neither gate from the mutated batch may be cached
    assert not list(local_gates.CACHE.glob("gate-*.json"))

    # Restore tracked file and verify tracked_tree returning None triggers unreadable-worktree fail
    (repo / "a.py").write_text("x = 2\n")
    monkeypatch.setattr(local_gates, "tracked_tree", lambda p: None)
    res_none = local_gates.run(str(repo), target="main", gates=[g_clean, g_clean | {"name": "lint2"}], parallel=True)
    assert not res_none["ok"] and res_none["failed"]["edited"]
    assert "couldn't read" in res_none["failed"]["tail"]


def test_local_gates_cli_parallel_executes_matching_gates(gl_home, tmp_path):
    repo = _make_git_branch(tmp_path)
    lc = gl_home / "lifecycles"
    lc.mkdir(parents=True)
    (lc / "acme__repo.md").write_text(
        "## Local Checks\n"
        f"- `g1` — `{PY} -c \"print('one')\"` Glob: `*.py` On: `push`\n"
        f"- `g2` — `{PY} -c \"print('two')\"` Glob: `*.py` On: `push`\n"
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = local_gates.main(["run", "--parallel", "--path", str(repo), "--project", "acme/repo", "--target", "main"])
    assert rc == 0
    text = out.getvalue()
    assert "local gate g1: pass" in text and "local gate g2: pass" in text


# ---------------------------------------------------------------------------
# Worker brief rules & prompt consistency
# ---------------------------------------------------------------------------

def test_worker_briefs_and_prompts_enforce_ephemeral_self_review_and_batch_post():
    rules = orchestrate._brief_rules({"stages": []})
    assert "audit.py gate post" in rules
    assert "git diff" in rules
    assert "never sit in `sleep`/`watch`/`poll`" in rules
    assert "AskUserQuestion tool" in rules and "act on my answer" in rules and "neither tool" in rules and "ending its last message on the question" in rules  # a question the app can answer
    assert "ask_question; in plain text, ending your last message on the question" in (ROOT / "prompts" / "conflicts.md").read_text()
    for name in ("threads.md", "ci.md", "conflicts.md"):
        txt = (ROOT / "prompts" / name).read_text()
        assert "do not poll or sleep" in txt
        assert "self-review" in txt or "review your own" in txt
