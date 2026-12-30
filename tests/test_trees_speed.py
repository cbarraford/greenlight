"""Regression tests for speed-1: batched tmux/git calls and cached bins.configured()."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)


def test_bins_configured_caches_and_invalidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bins

    gl = tmp_path / "gl"
    gl.mkdir()
    cfg = gl / "config.json"
    cfg.write_text(json.dumps({"bins": {"tmux": "/opt/bin/tmux"}}))
    monkeypatch.setenv("GREENLIGHT_HOME", str(gl))

    parses = 0
    orig_loads = json.loads

    def counted_loads(s: object, *args: object, **kwargs: object) -> object:
        nonlocal parses
        parses += 1
        return orig_loads(s, *args, **kwargs)  # type: ignore[arg-type]

    with mock.patch.object(bins.json, "loads", side_effect=counted_loads):
        for _ in range(15):
            assert bins.configured("tmux") == "/opt/bin/tmux"
            assert bins.configured("git") is None
        assert parses == 1

        # Updating config.json invalidates the cache immediately.
        cfg.write_text(json.dumps({"bins": {"tmux": "/opt/bin/tmux-v2", "git": "/opt/bin/git"}}))
        assert bins.configured("tmux") == "/opt/bin/tmux-v2"
        assert bins.configured("git") == "/opt/bin/git"
        assert parses == 2

        # Removing config.json clears the override cleanly.
        cfg.unlink()
        assert bins.configured("tmux") is None


def _compile_fake_claude(root: Path) -> Path:
    fake = root / "fakebin" / "claude"
    fake.parent.mkdir(parents=True, exist_ok=True)
    cc = shutil.which("cc")
    if cc:
        src = root / "fake_claude.c"
        src.write_text("#include <unistd.h>\nint main(void){sleep(120);return 0;}\n")
        subprocess.run([cc, "-o", str(fake), str(src)], check=True, capture_output=True)
        return fake
    pytest.skip("needs cc to spawn a fake claude binary")


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_ade_basement_batches_show_environment_and_capture_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ade_basement
    import greenlight

    root = tmp_path.resolve()
    gl = root / "gl"
    gl.mkdir()
    (gl / "imported.json").write_text("{}")
    sub_a = root / "claude-a"
    sub_b = root / "claude-b"
    (sub_a / "sessions").mkdir(parents=True)
    (sub_b / "sessions").mkdir(parents=True)
    cfg = gl / "config.json"
    cfg.write_text(json.dumps({
        "agents": ["claude"],
        "harnesses": {
            "claude": {
                "subscriptions": [
                    {"id": "work", "label": "Work", "config_dir": str(sub_a)},
                    {"id": "personal", "label": "Personal", "config_dir": str(sub_b)},
                ]
            }
        },
    }))

    # Real git repo + 5 linked worktrees
    main_repo = root / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main_repo)], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Test"], check=True)
    (main_repo / "a.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(main_repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "commit", "-q", "-m", "init"], check=True)
    wts: list[Path] = []
    for i in range(5):
        wt = root / f"wt-{i}"
        subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", f"b-{i}", str(wt)], check=True)
        wts.append(wt)
    (gl / "repos.json").write_text(json.dumps([str(main_repo)]))

    fake_claude = _compile_fake_claude(root)
    sock = f"gl-test-batch-{os.getpid()}"
    monkeypatch.setenv("GREENLIGHT_HOME", str(gl))
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", json.loads(cfg.read_text())["harnesses"])

    sessions = [f"mc-{i + 1:08x}" for i in range(5)]
    try:
        # 3 sessions with subscription "work", 1 with "personal", 1 with unset CLAUDE_CONFIG_DIR (-VAR)
        for i, (sess, wt) in enumerate(zip(sessions, wts, strict=True)):
            env_args = (
                ["-e", "GREENLIGHT_SUBSCRIPTION=work", "-e", f"CLAUDE_CONFIG_DIR={sub_a}"]
                if i < 3
                else ["-e", "GREENLIGHT_SUBSCRIPTION=personal", "-e", f"CLAUDE_CONFIG_DIR={sub_b}"]
                if i == 3
                else ["-e", "GREENLIGHT_SUBSCRIPTION=work"]
            )
            subprocess.run(
                ["tmux", "-u", "-L", sock, "new-session", "-d", "-s", sess, "-c", str(wt), *env_args, str(fake_claude)],
                check=True,
            )
            if i == 4:
                subprocess.run(["tmux", "-u", "-L", sock, "set-environment", "-t", sess, "-r", "CLAUDE_CONFIG_DIR"], check=True)
        time.sleep(0.2)

        recs = {str(wt): {"harness": "claude", "session": sess, "used": int(time.time() * 1000)}
                for wt, sess in zip(wts, sessions, strict=True)}
        (gl / "last-agent.json").write_text(json.dumps(recs))

        # Baseline individual expectations before counting batched run
        expected_subs = {s: ade_basement.session_subscription(s, "claude", strict=True) for s in sessions}
        assert expected_subs[sessions[0]] == "work"
        assert expected_subs[sessions[3]] == "personal"
        assert expected_subs[sessions[4]] == "work"  # -CLAUDE_CONFIG_DIR counts as present (default dir)

        tmux_cmds: list[list[str]] = []
        cfg_parses = 0
        orig_run = subprocess.run
        orig_loads = json.loads

        def counted_run(cmd: object, *a: object, **kw: object) -> subprocess.CompletedProcess[object]:
            if isinstance(cmd, list | tuple) and cmd and Path(str(cmd[0])).name == "tmux":
                tmux_cmds.append([str(x) for x in cmd])
            return orig_run(cmd, *a, **kw)  # type: ignore[call-overload]

        def counted_loads(s: object, *a: object, **kw: object) -> object:
            nonlocal cfg_parses
            if sys._getframe(1).f_code.co_filename.endswith("bins.py"):
                cfg_parses += 1
            return orig_loads(s, *a, **kw)  # type: ignore[arg-type]

        import bins
        bins._CONF_CACHE = None
        with mock.patch.object(subprocess, "run", side_effect=counted_run), \
             mock.patch.object(bins.json, "loads", side_effect=counted_loads):
            listing = ade_basement.display_listing()

        assert len(listing["worktrees"]) == 6  # main + 5 linked
        show_env_calls = sum(1 for c in tmux_cmds if "show-environment" in c)
        capture_calls = sum(1 for c in tmux_cmds if "capture-pane" in c)
        assert show_env_calls <= 1, f"expected <=1 batched show-environment call, got {show_env_calls}"
        assert capture_calls <= 1, f"expected <=1 batched capture-pane call, got {capture_calls}"
        assert cfg_parses <= 1, f"expected <=1 bins config.json parse, got {cfg_parses}"

        # Direct _live() call also batches and matches expected subscriptions exactly.
        tmux_cmds.clear()
        ps = ade_basement.panes()
        pm = ade_basement._path_map([str(w) for w in wts])
        with mock.patch.object(subprocess, "run", side_effect=counted_run):
            live = ade_basement._live(ps, pm, recs)
        assert {s: live[s].get("subscription") for s in sessions} == expected_subs
        assert sum(1 for c in tmux_cmds if "show-environment" in c) <= 1

        # Mid-scan vanished session in _live() falls back cleanly so live sessions still resolve.
        ghost_pane = {"handle": "%999", "session": "mc-deadbeef", "cwd": str(wts[0]), "title": "", "at": "1", "cmd": "claude", "created": "1", "pid": "1"}
        live_with_ghost = ade_basement._live([*ps, ghost_pane], pm, recs)
        assert live_with_ghost["mc-deadbeef"].get("unreadable") is True
        for s in sessions:
            assert live_with_ghost[s].get("subscription") == expected_subs[s]
    finally:
        subprocess.run(["tmux", "-u", "-L", sock, "kill-server"], capture_output=True)


def test_trees_batches_git_upstream_sha_per_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dash
    from dash_rpc import trees as trees_mod

    root = tmp_path.resolve()
    gl = root / "gl"
    gl.mkdir()
    (gl / "imported.json").write_text("{}")
    (gl / "config.json").write_text(json.dumps({"agents": ["claude"]}))
    (gl / "autorun.json").write_text(json.dumps({"repo": {"ci": 0}}))

    remote = root / "remote.git"
    main_repo = root / "repo"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(main_repo)], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Test"], check=True)
    (main_repo / "f.txt").write_text("init\n")
    subprocess.run(["git", "-C", str(main_repo), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "push", "-q", "-u", "origin", "main"], check=True)
    head_sha = subprocess.run(
        ["git", "-C", str(main_repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    wts: list[tuple[Path, str, bool]] = []
    # 4 pushed branches, 1 unpushed branch (no upstream), 1 detached HEAD
    for i in range(5):
        branch = f"feat-{i}"
        wt = root / f"wt-{i}"
        subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", branch, str(wt)], check=True)
        pushed = i < 4
        if pushed:
            subprocess.run(["git", "-C", str(wt), "push", "-q", "-u", "origin", branch], check=True)
        wts.append((wt, branch, pushed))
    wt_det = root / "wt-detached"
    subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "--detach", str(wt_det), "HEAD"], check=True)
    wts.append((wt_det, "", False))

    rows = []
    listing = [{"path": str(main_repo), "repo": "repo", "repoId": str(main_repo), "displayName": "repo",
                "branch": "refs/heads/main", "isMainWorktree": True, "agents": []}]
    for i, (wt, branch, _pushed) in enumerate(wts):
        listing.append({
            "path": str(wt), "repo": "repo", "repoId": str(main_repo), "displayName": wt.name,
            "branch": f"refs/heads/{branch}" if branch else "", "isMainWorktree": False, "agents": [],
        })
        rows.append({
            "id": str(wt), "name": wt.name, "path": str(wt), "project": "acme/repo", "forge": "github",
            "branch": branch, "goal": "Fix CI",
            "mr": {"iid": i + 1, "ref": f"#{i + 1}", "forge": "github", "state": "opened", "role": "author",
                   "sha": head_sha, "target_branch": "main", "pipeline": "failed"},
            "next": {"step": "ci", "owner": "agent", "action": "fix CI"},
            "agent": {"state": "done", "type": "claude", "last": ""},
        })

    (gl / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": rows}))
    monkeypatch.setenv("GREENLIGHT_HOME", str(gl))
    monkeypatch.setattr(dash.greenlight, "STATE", gl)
    monkeypatch.setattr(trees_mod, "mark_external", lambda _rows: None)
    trees_mod._UPSTREAM_SHA_CACHE.clear()

    git_cmds: list[list[str]] = []
    orig_run = subprocess.run

    def counted_run(cmd: object, *a: object, **kw: object) -> subprocess.CompletedProcess[object]:
        if isinstance(cmd, list | tuple) and cmd and Path(str(cmd[0])).name == "git":
            git_cmds.append([str(x) for x in cmd])
        return orig_run(cmd, *a, **kw)  # type: ignore[call-overload]

    # Cold run: 1 batched git call for all 6 worktrees (not 6 serial git rev-parse calls)
    with mock.patch.object(subprocess, "run", side_effect=counted_run):
        result = trees_mod.trees(listings={"native": listing})

    by_path = {t["path"]: t for t in result}
    for wt, _branch, pushed in wts:
        if pushed:
            assert by_path[str(wt)].get("pushed") == head_sha
        else:
            assert by_path[str(wt)].get("pushed") is None

    upstream_git = [c for c in git_cmds if "rev-parse" in c and "@{u}" in c or "for-each-ref" in c]
    assert len(upstream_git) <= 1, f"expected <=1 upstream git call for 6 worktrees in 1 repo, got {len(upstream_git)}: {upstream_git}"

    # Warm run: 0 upstream git calls (all served from cache)
    git_cmds.clear()
    with mock.patch.object(subprocess, "run", side_effect=counted_run):
        result2 = trees_mod.trees(listings={"native": listing})
    by_path2 = {t["path"]: t for t in result2}
    for wt, _branch, pushed in wts:
        assert by_path2[str(wt)].get("pushed") == (head_sha if pushed else None)
    upstream_git_warm = [c for c in git_cmds if "rev-parse" in c and "@{u}" in c or "for-each-ref" in c]
    assert len(upstream_git_warm) == 0, f"expected 0 warm upstream git calls, got {upstream_git_warm}"

    # Push a new commit on wt-0 AND push upstream for previously unpushed wt-4 -> cache invalidates cleanly
    (wts[0][0] / "f.txt").write_text("updated\n")
    subprocess.run(["git", "-C", str(wts[0][0]), "commit", "-q", "-am", "update"], check=True)
    subprocess.run(["git", "-C", str(wts[0][0]), "push", "-q"], check=True)
    new_sha = subprocess.run(
        ["git", "-C", str(wts[0][0]), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(["git", "-C", str(wts[4][0]), "push", "-q", "-u", "origin", "feat-4"], check=True)

    result3 = trees_mod.trees(listings={"native": listing})
    by_path3 = {t["path"]: t for t in result3}
    assert by_path3[str(wts[0][0])]["pushed"] == new_sha
    assert by_path3[str(wts[4][0])]["pushed"] == head_sha
