"""Tests for agent throughput speedups: precheck stuck-fork filter, missing-worktree launch guard,
parallel live_threads, parallel local_gates, and ephemeral worker briefs."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

_BOOT = tempfile.mkdtemp(prefix="gl-speedups-boot-")
os.environ["GREENLIGHT_HOME"] = _BOOT

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ade_basement  # noqa: E402
import audit  # noqa: E402
import greenlight  # noqa: E402
import local_gates  # noqa: E402
import orchestrate  # noqa: E402
import ws_state  # noqa: E402

PY = sys.executable


@pytest.fixture
def gl_home(tmp_path, monkeypatch):
    home = tmp_path / "gl"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "state")
    monkeypatch.setattr(local_gates, "CACHE", home / "checks")
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "BRIEFS", home / "briefs")
    return home


def test_basement_launch_refuses_missing_local_worktree(gl_home, tmp_path, monkeypatch):
    missing = str(tmp_path / "deleted-worktree")
    called = []
    monkeypatch.setattr(ade_basement, "outside", lambda *a, **k: None)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: called.append(a) or "%1")
    with pytest.raises(RuntimeError, match="worktree not found: no native workspace at"):
        ade_basement.launch(missing, "claude", "do work")
    assert called == [], "tmux must never be spawned for a nonexistent worktree"


def test_basement_launch_guards_shell_cd_for_existing_worktree(gl_home, tmp_path, monkeypatch):
    ws = tmp_path / "my worktree"
    ws.mkdir()
    tmux_calls = []
    monkeypatch.setattr(ade_basement, "outside", lambda *a, **k: None)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: tmux_calls.append(a) or "%7\n")
    out = ade_basement.launch(str(ws), "claude", "fix")
    assert out["terminal"]["handle"] == "%7"
    new_sess = next(c for c in tmux_calls if c and c[0] == "new-session")
    shell_arg = next(x for x in new_sess if "$SHELL -lic" in x)
    assert "cd " in shell_arg and "|| exit 1;" in shell_arg


def _agent_row(name="ws-a", sha="aaa111", step="threads", owner="agent"):
    return {
        "name": name,
        "id": f"id-{name}",
        "path": f"/tmp/{name}",
        "project": "acme/repo",
        "mr": {"iid": 10, "sha": sha, "target_branch": "main"},
        "next": {"owner": owner, "step": step, "action": "Resolve MR Threads"},
    }


def test_precheck_skips_held_stuck_agent_until_answered_or_new_sha(gl_home):
    row = _agent_row()
    ws_state.keyed([row], migrate=False)
    # 1. Fresh agent row without a fork is actionable
    assert greenlight._actionable_precheck_counts([row]) == (1, 0)

    # 2. Once orchestrate recorded an unanswered "ask the user" fork at this step@sha, precheck skips it
    card = ws_state.load(row["card"])
    card["forks"][orchestrate.sig(row)] = {
        "choice": orchestrate.FORK[-1],
        "done": True,
        "ping_key": f"@stuck:{row['name']}",
        "ts": 1000,
    }
    ws_state.save(card)
    assert greenlight._actionable_precheck_counts([row]) == (0, 1)

    # 3. A new commit SHA changes sig(row), making it actionable again
    moved = _agent_row(sha="bbb222")
    assert greenlight._actionable_precheck_counts([moved]) == (1, 0)

    # 4. A greenlight-owned row alongside the held agent row still wakes the run
    gl_row = _agent_row(name="ws-gl", owner="greenlight", step="merge")
    assert greenlight._actionable_precheck_counts([row, gl_row]) == (1, 1)

    # 5. Once the user answers the stuck ping, the original row becomes actionable again
    (gl_home / "decisions.jsonl").write_text(
        json.dumps({"key": f"@stuck:{row['name']}", "ts": 1000, "answered": 1050, "choice": 0}) + "\n"
    )
    assert greenlight._actionable_precheck_counts([row]) == (1, 0)


def test_live_threads_fetches_batch_in_parallel(monkeypatch):
    def fake_snap(project, iid, forge, tid):
        time.sleep(0.15)
        return {"text": f"body-{tid}", "ids": ["1"]}

    monkeypatch.setattr(audit, "live_thread_snapshot", fake_snap)
    t0 = time.monotonic()
    got = audit.live_threads("acme/repo", 1, "gitlab", ["t1", "t2", "t3", "t4", "t2"])
    elapsed = time.monotonic() - t0
    assert got == {"t1": "body-t1", "t2": "body-t2", "t3": "body-t3", "t4": "body-t4"}
    assert elapsed < 0.45, f"expected parallel thread fetch, took {elapsed:.2f}s"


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


def test_local_gates_parallel_runs_concurrently_and_detects_failure(gl_home, tmp_path):
    repo = _make_git_branch(tmp_path)
    g1 = {"name": "slow1", "cmd": f"{PY} -c \"import time; time.sleep(0.35)\"", "globs": [], "timeout": 10, "on": ["push"]}
    g2 = {"name": "slow2", "cmd": f"{PY} -c \"import time; time.sleep(0.35)\"", "globs": [], "timeout": 10, "on": ["push"]}
    t0 = time.monotonic()
    res = local_gates.run(str(repo), target="main", gates=[g1, g2], parallel=True)
    elapsed = time.monotonic() - t0
    assert res["ok"] and [r["name"] for r in res["ran"]] == ["slow1", "slow2"]
    assert elapsed < 0.65, f"expected parallel execution, took {elapsed:.2f}s"

    # Cached replay on unchanged tree
    res2 = local_gates.run(str(repo), target="main", gates=[g1, g2], parallel=True)
    assert res2["ok"] and all(r["cached"] for r in res2["ran"])

    # Failure reporting keeps declared order
    gfail = {"name": "boom", "cmd": f"{PY} -c \"import sys; sys.exit(2)\"", "globs": [], "timeout": 10, "on": ["push"]}
    res3 = local_gates.run(str(repo), target="main", gates=[g1, gfail], parallel=True)
    assert not res3["ok"] and res3["failed"]["name"] == "boom" and res3["failed"]["rc"] == 2

    # CLI --parallel flag accepted
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = local_gates.main(["run", "--parallel", "--path", str(repo), "--project", "acme/none", "--target", "main"])
    assert rc == 0


def test_worker_briefs_and_prompts_enforce_ephemeral_self_review_and_batch_post():
    rules = orchestrate._brief_rules({"stages": []})
    assert "audit.py gate post" in rules
    assert "git diff" in rules
    assert "never sit in `sleep`/`watch`/`poll`" in rules
    for name in ("threads.md", "ci.md", "conflicts.md"):
        txt = (ROOT / "prompts" / name).read_text()
        assert "do not poll or sleep" in txt
        assert "self-review" in txt or "review your own" in txt
