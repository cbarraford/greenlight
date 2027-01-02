"""Regression, concurrency, and cache-invalidation tests for orch-perf optimizations."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest


def _git(repo: Path, *args: str) -> str:
    env = os.environ | {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("hello\n")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-q", "-m", "init")
    return path


def test_native_display_listing_reads_fresh_git_metadata_once_per_repo(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab
    import dash

    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    linked, detached = repo.parent / "feature with spaces", repo.parent / "detached"
    _git(repo, "worktree", "add", "-qb", "feat/one", str(linked))
    _git(repo, "worktree", "add", "-q", "--detach", str(detached))
    _git(repo, "worktree", "add", "-qb", "hidden", str(repo / ".claude/worktrees/agent-1"))
    monkeypatch.setattr(ab, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab, "panes", list)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(key, raising=False)

    expected = dash.live_agents()
    assert set(expected) == {str(repo), str(linked), str(detached)}
    assert expected[str(linked)][0]["projectId"] == "git:github.com/acme/widgets"
    with mock.patch.object(ab, "git", wraps=ab.git) as git, mock.patch.object(ab, "git_info", wraps=ab.git_info) as full:
        frame = dash.DisplayFrame()
        with mock.patch.object(ab, "panes", return_value=[]) as listing:
            display = dash.live_agents(frame=frame)
            assert frame.tmux == ([], ab.state, True)
            listing.assert_called_once_with()
        assert set(display) == set(expected)
        for key, (row, agent) in display.items():
            assert agent == expected[key][1]
            assert row == {k: v for k, v in expected[key][0].items() if k != "projectId"}
        git.assert_called_once_with(str(repo), "worktree", "list", "--porcelain", "-z")
        full.assert_not_called()
    _git(linked, "branch", "-m", "feat/two")
    _git(detached, "switch", "-qc", "reattached")
    _git(repo, "remote", "set-url", "origin", "https://github.com/acme/new.git")
    again = dash.live_agents(frame=dash.DisplayFrame())
    assert again[str(linked)][0]["branch"] == "refs/heads/feat/two"
    assert again[str(detached)][0]["branch"] == "refs/heads/reattached"
    assert dash.live_agents()[str(linked)][0]["projectId"] == "git:github.com/acme/new"


def test_shared_frame_preserves_running_agent_and_resume_session(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab
    import dash

    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": []}))
    repo = _init_repo(tmp_path / "repo").resolve()
    monkeypatch.setattr(ab, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setattr(dash, "host_metrics_now", lambda: None)
    monkeypatch.setattr(dash, "usage_now", lambda since=0: [])
    monkeypatch.setattr(dash, "mark_external", lambda rows: None)
    pane = ab.SEP.join(("%3", "mc-live", str(repo), "⠋ Claude Code", str(int(time.time())), "claude", "1", ""))
    listing = mock.Mock(return_value=pane + "\n")
    monkeypatch.setattr(ab, "tmux", listing)
    basement = dash._frame(True)["basement"]
    tree, = basement["trees"]
    assert tree["agentSessions"] == ["mc-live"]
    assert tree["resume"] == {"harness": "claude", "session": "mc-live"}
    listing.assert_called_once()
    assert listing.call_args.args[0] == "list-panes"
    assert "#{pane_current_command}" in listing.call_args.args[-1]


def test_display_panes_reuse_listings_and_discover_nested_repositories(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab

    repo = _init_repo(tmp_path / "main").resolve()
    linked = repo.parent / "linked"
    _git(repo, "worktree", "add", "-qb", "topic", str(linked))
    nested = _init_repo(linked / "vendor" / "other")
    child = nested / "src"
    child.mkdir()
    monkeypatch.setattr(ab, "saved", lambda: [str(repo), str(repo)])
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(key, raising=False)

    panes = [{"cwd": str(cwd)} for cwd in (repo, linked, linked, child, child)]
    expected, _ = ab._collect_repo_paths(panes)
    with (
        mock.patch.object(ab.ade_common, "git_roots", wraps=ab.ade_common.git_roots) as roots,
        mock.patch.object(ab, "git", wraps=ab.git) as git,
    ):
        paths, infos = ab._collect_repo_paths(panes, display=True)
        roots.assert_called_once_with(str(child))
        assert git.call_count == 2
    assert paths == expected == [str(repo), str(linked), str(nested)]
    assert ab._owner_of(str(child), paths) == str(nested)
    assert infos[str(nested)]["repoId"] == str(nested)
    assert infos[str(linked)]["repoId"] == str(repo)
    assert ab._collect_repo_paths(panes[:3], display=True)[0] == paths[:2]


def test_display_listing_falls_back_for_stale_paths_and_unrecognized_git_output(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab

    repo = _init_repo(tmp_path / "repo").resolve()
    linked = repo.parent / "replaced"
    _git(repo, "worktree", "add", "-qb", "old", str(linked))
    linked.rename(repo.parent / "moved")
    _init_repo(linked)
    paths, infos = ab._display_listing(str(repo))
    assert str(linked) in paths and str(linked) not in infos
    monkeypatch.setattr(ab, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab, "panes", list)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    replacement = next(w for w in ab.display_listing()["worktrees"] if w["path"] == str(linked))
    assert replacement["isMainWorktree"] and replacement["repoId"] == str(linked)
    assert replacement["branch"] == "refs/heads/main"
    original = ab.git
    for unsupported in ("", "unexpected\0"):
        monkeypatch.setattr(ab, "git", lambda root, *args, bad=unsupported: bad if "-z" in args else original(root, *args))
        assert ab._display_listing(str(repo)) == (paths, {})


def test_display_listing_ignores_crossed_pointers_into_the_same_repository(gl_home, tmp_path):
    import ade_basement as ab

    repo = _init_repo(tmp_path / "repo").resolve()
    left, right = repo.parent / "left", repo.parent / "right"
    for checkout in (left, right):
        _git(repo, "worktree", "add", "-qb", checkout.name, str(checkout))
    marker = left / ".git"
    original = marker.read_bytes()
    assert ab._linked_checkout(left, repo)
    marker.write_bytes((right / ".git").read_bytes())
    assert not ab._linked_checkout(left, repo)
    assert str(left) not in ab._display_listing(str(repo))[1]
    marker.write_bytes(b"gitdir: " + b"x" * 5000)
    assert not ab._linked_checkout(left, repo)
    marker.write_text("gitdir: ../different/.git/worktrees/left\n")
    assert not ab._linked_checkout(left, repo)
    marker.unlink()
    copy = tmp_path / "pointer"
    copy.write_bytes(original)
    marker.symlink_to(copy)
    assert not ab._linked_checkout(left, repo)


def test_display_listing_requires_a_local_git_context_and_known_branch_kind(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab

    repo = str(_init_repo(tmp_path / "root").resolve())
    with monkeypatch.context() as m:
        m.setenv("GIT_DIR", str(Path(repo) / ".git"))
        assert ab._display_listing(repo) == ([repo], {})
    monkeypatch.setattr(ab, "git", lambda *args: f"worktree {repo}\0branch refs/other/main\0\0")
    assert ab._display_listing(repo) == ([repo], {})


def test_ade_basement_show_terminals_repos_avoid_full_fleet_scan(gl_home, tmp_path, monkeypatch):
    import ade
    import ade_basement

    repo = _init_repo(tmp_path / "repo")
    wt = tmp_path / "wt-feat"
    _git(repo, "worktree", "add", "-q", "-b", "feat/x", str(wt))

    monkeypatch.setattr(ade, "get", lambda n=None: ade_basement)
    monkeypatch.setattr(ade_basement, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ade_basement, "panes", lambda: [
        {"handle": "%1", "session": "mc-11111111", "cwd": str(wt), "at": int(time.time()),
         "cmd": "agy", "pid": 100, "title": "devbox"},
    ])
    monkeypatch.setattr(ade_basement, "_pane_agent_status", lambda p, owner=None, recs=None, now_ms=None: (
        "agy", "done", False, False, False,
    ))
    monkeypatch.setattr(ade_basement.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setattr(ade_basement, "worktrees", lambda: (_ for _ in ()).throw(AssertionError("worktrees() must not be called")))

    res = ade.call("worktree", "show", "--worktree", f"id:{wt}")
    shown = res["worktree"]
    assert shown is not None
    assert os.path.realpath(shown["path"]) == os.path.realpath(str(wt))
    assert shown["branch"] == "refs/heads/feat/x"
    assert len(shown["agents"]) == 1 and shown["agents"][0]["agentType"] == "agy"

    # Missing / non-git path returns None without throwing
    not_git = tmp_path / "plain-dir"
    not_git.mkdir()
    assert ade_basement.show(str(not_git)) is None
    assert ade_basement.show(str(tmp_path / "does-not-exist")) is None

    # terminals(paths=...) and repos() do NOT call worktrees()
    terms = ade_basement.terminals(paths=[str(wt)])
    assert len(terms) == 1
    assert os.path.realpath(terms[0]["worktreeId"]) == os.path.realpath(str(wt))
    repos = ade_basement.repos()
    assert any(os.path.realpath(r["path"]) == os.path.realpath(str(repo)) for r in repos["repos"])

    # cleanup.busy_terminals() through the native backend sees the same terminal, without a fleet worktrees() scan
    import cleanup
    busy, shells = cleanup.busy_terminals()
    assert any(os.path.realpath(x) == os.path.realpath(str(wt)) for x in busy)
    assert shells == set()

    # Verify worktrees() reuses per-repo porcelain listing (0 git_info calls) and never calls git_info twice on fallback
    monkeypatch.undo()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ade_basement, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ade_basement, "panes", lambda: [
        {"handle": "%1", "session": "mc-11111111", "cwd": str(wt), "at": int(time.time()),
         "cmd": "zsh", "pid": 100, "title": "zsh"},
    ])
    monkeypatch.setattr(ade_basement.external, "by_worktree_safe", lambda paths: {})
    seen_git_info: list[str] = []
    real_git_info = ade_basement.git_info

    def _track_git_info(p):
        seen_git_info.append(os.path.realpath(p))
        return real_git_info(p)

    monkeypatch.setattr(ade_basement, "git_info", _track_git_info)
    wts = ade_basement.worktrees()
    assert len(wts) == 2
    assert seen_git_info == []

    # When fallback is forced (per-worktree config), git_info is still called once (never twice) per path
    _git(repo, "config", "extensions.worktreeConfig", "true")
    wts = ade_basement.worktrees()
    assert len(wts) == 2
    assert seen_git_info.count(os.path.realpath(str(wt))) == 1


def test_workspace_scan_limits_pane_probes_and_prunes_gone_clocks(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab
    import greenlight

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    target = repo.parent / "target"
    sibling = target / "nested"
    _git(repo, "worktree", "add", "-qb", "target", str(target))
    _git(repo, "worktree", "add", "-qb", "sibling", str(sibling))
    alias = repo.parent / "alias"
    alias.symlink_to(target, target_is_directory=True)
    now = int(time.time())
    monkeypatch.setattr(ab, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab, "panes", lambda: [
        {"handle": f"%{i}", "session": "mc-scan", "cwd": str(path), "at": now, "cmd": "agy", "title": "agy"}
        for i, path in enumerate((target, sibling, repo.parent), 1)
    ])
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    probed = []

    def status(pane, *args):
        probed.append(pane["handle"])
        return "agy", "working", False, False, False

    monkeypatch.setattr(ab, "_pane_agent_status", status)
    key = "mc-scan:%2"
    run = {"start": (now - 10) * 1000, "active": now * 1000, "state": "working"}
    stale_keys = {"mc-scan:%3", "mc-scan:%4"}  # one pane left its worktree, the other disappeared
    ab._save_starts(dict.fromkeys({key, *stale_keys}, run["start"]))
    ab._save_json_0600(ab.RUN_STARTS, dict.fromkeys({key, *stale_keys}, run))

    rows, projects, terminals = greenlight._scan_inputs(str(alias))
    assert {r["path"] for r in rows} == {str(repo), str(target)}
    assert projects == {str(repo): ("github", "acme/widgets")}
    assert [p["handle"] for p in terminals[str(target)]] == ["%1"]
    assert probed == ["%1"]
    starts, runs = ab._load_starts(), ab._load_run_starts()
    assert starts[key] == run["start"] and runs[key] == run
    assert stale_keys.isdisjoint(starts) and stale_keys.isdisjoint(runs)

    _git(repo, "config", "extensions.worktreeConfig", "false")
    rows, _, _ = greenlight._scan_inputs(str(target))
    assert {r["path"] for r in rows} == {str(repo), str(target)}

    _git(repo, "config", "extensions.worktreeConfig", "true")
    rows, _, _ = greenlight._scan_inputs(str(target))
    assert {r["path"] for r in rows} == {str(repo), str(target), str(sibling)}


def test_workspace_scan_preserves_project_with_conditional_git_config(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab
    import greenlight

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = _init_repo(tmp_path / "repo").resolve()
    target, sibling = repo.parent / "target", repo.parent / "z-sibling"
    _git(repo, "worktree", "add", "-qb", "target", str(target))
    _git(repo, "worktree", "add", "-qb", "sibling", str(sibling))
    include = repo.parent / "sibling.gitconfig"
    include.write_text("[remote \"origin\"]\n\turl = https://github.com/acme/sibling.git\n")
    _git(repo, "config", "includeIf.onbranch:sibling.path", str(include))
    _git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    monkeypatch.setattr(ab, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab, "panes", list)

    _, full, _ = greenlight._scan_inputs()
    _, scoped, _ = greenlight._scan_inputs(str(target))
    assert scoped == full == {str(repo): ("github", "acme/sibling")}

    empty_config = repo.parent / "empty.gitconfig"
    empty_config.touch()
    for config in ("", str(empty_config)):
        monkeypatch.setenv("GIT_CONFIG", config)
        assert greenlight._scan_inputs(str(target))[1] == full

    monkeypatch.delenv("GIT_CONFIG")
    broken = repo.parent / "broken.gitconfig"
    broken.write_text("[\n")
    list_repo = ab._worktree_listing
    hook_calls = 0

    def break_config_after_discovery(path, *a, **kw):
        nonlocal hook_calls
        hook_calls += 1
        result = list_repo(path, *a, **kw)
        _git(repo, "config", "includeIf.onbranch:main.path", str(broken))
        return result

    monkeypatch.setattr(ab, "_worktree_listing", break_config_after_discovery)
    assert greenlight._scan_inputs(str(target))[1] == full
    assert hook_calls == 1
    assert ab.git(str(repo), "config", "--includes", "--name-only", "--list") == ""
    assert not ab._shared_remote_config(str(repo))


def test_scan_worktrees_target_is_bounded_o1_and_matches_full_scan(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))

    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
    wts = [repo]
    for i in range(1, 15):
        wt = (tmp_path / f"wt-{i}").resolve()
        _git(repo, "worktree", "add", "-qb", f"feat-{i}", str(wt))
        wts.append(wt)
    target = wts[1]
    sibling = wts[2]

    # Unregistered nested git repo inside target (live pane must NOT be hijacked by target)
    nested_other = _init_repo(target / "vendor" / "nested-other").resolve()
    nested_sub = nested_other / "src"
    nested_sub.mkdir()

    # Second unregistered nested git repo whose ONLY pane has a deleted subdir (no live pane, not in saved())
    nested_deleted_only = _init_repo(target / "vendor" / "nested-deleted-only").resolve()

    # Registered nested git repo inside target with NO tmux pane, only an external agent
    nested_saved = _init_repo(target / "vendor" / "nested-saved").resolve()

    # Second registered repo in the fleet with active panes (live dir + deleted subdir)
    other_repo = _init_repo(tmp_path / "other-repo").resolve()
    _git(other_repo, "remote", "add", "origin", "https://github.com/acme/other.git")
    other_wt = (tmp_path / "other-wt").resolve()
    _git(other_repo, "worktree", "add", "-qb", "other-feat", str(other_wt))

    alias = tmp_path / "wt1-alias"
    alias.symlink_to(target, target_is_directory=True)

    now = int(time.time())
    pane_list = [
        {"handle": f"%{i + 1}", "session": f"mc-100000{i:02x}", "cwd": str(p), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": str(500 + i)}
        for i, p in enumerate(wts)
    ]
    pane_list.extend([
        {"handle": "%90", "session": "mc-10000090", "cwd": str(nested_sub), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "590"},
        {"handle": "%91", "session": "mc-10000091", "cwd": str(other_wt), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "591"},
        {"handle": "%92", "session": "mc-10000092", "cwd": f"{other_wt / 'gone-sub'} (deleted)", "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "592"},
        {"handle": "%93", "session": "mc-10000093", "cwd": str(tmp_path), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "593"},
    ])

    def fake_external(paths):
        # Mirror external.by_worktree_safe deepest-prefix ownership over `paths`.
        owner = ab._owner_of(str(nested_saved), paths)
        return {owner: [{"agent": "claude", "pid": 9999, "start": now - 10}]} if owner else {}

    monkeypatch.setattr(ab, "saved", lambda: [str(repo), str(other_repo), str(nested_saved)])
    monkeypatch.setattr(ab, "revive", lambda: 100)
    monkeypatch.setattr(ab.external, "by_worktree_safe", fake_external)
    monkeypatch.setattr(ab, "_pane_agent_status", lambda p, *a: ("claude", "working", False, False, False))

    # Seed clocks for sibling, other_wt, deleted-subdir pane in other_wt, non-git pane, and vanished pane
    sib_key = "mc-10000002:%3"
    other_key = "mc-10000091:%91"
    other_del_key = "mc-10000092:%92"
    left_wt_key = "mc-10000093:%93"
    gone_key = "mc-10000099:%99"
    run = {"start": (now - 30) * 1000, "active": now * 1000, "state": "working"}
    seed_starts = dict.fromkeys((sib_key, other_key, other_del_key, left_wt_key, gone_key), run["start"])
    seed_runs = dict.fromkeys((sib_key, other_key, other_del_key, left_wt_key, gone_key), run)

    # Seed revive file with target (stale sid), an exited target session, sibling, and other-repo entries
    revive_seed = {
        "server": 100,
        "agents": {
            "mc-10000001": {"path": str(target), "cwd": str(target), "harness": "claude", "sid": "sid-old"},
            "mc-100000dd": {"path": str(target), "cwd": str(target), "harness": "claude", "sid": "sid-exited"},
            "mc-10000002": {"path": str(sibling), "cwd": str(sibling), "harness": "claude", "sid": "sid-sib"},
            "mc-10000091": {"path": str(other_wt), "cwd": str(other_wt), "harness": "claude", "sid": "sid-other"},
        },
    }

    def fake_live(ps, pm, recs):
        return {
            p["session"]: {"path": ab._owner_of(p["cwd"], pm), "cwd": p["cwd"], "harness": "claude",
                           "sid": f"sid-{p['session']}"}
            for p in ps
            if ab._owner_of(p["cwd"], pm)
        }

    monkeypatch.setattr(ab, "panes", lambda: [dict(p) for p in pane_list])
    monkeypatch.setattr(ab, "session_subscription", lambda sess, name=None, *, strict=False: "work")
    monkeypatch.setattr(ab, "_live", fake_live)
    monkeypatch.setattr(ab, "_server_start", lambda: 100)

    ab._save_starts(seed_starts)
    ab._save_json_0600(ab.RUN_STARTS, seed_runs)
    ab._write_json_0600(ab._revive_file(), revive_seed)
    full_wts = ab.worktrees()
    full_terms = ab.terminals()
    expected_wts = [w for w in full_wts if w["path"] in (str(repo), str(target))]
    expected_terms = [t for t in full_terms if t["worktreeId"] == str(target)]

    # Reset clocks & revive file, then instrument scoped scan_worktrees(target)
    ab._save_starts(seed_starts)
    ab._save_json_0600(ab.RUN_STARTS, seed_runs)
    ab._write_json_0600(ab._revive_file(), revive_seed)

    git_info_calls: list[str] = []
    batch_sub_calls: list[list[tuple[str, str | None]]] = []
    linked_checkout_calls: list[tuple[str, str]] = []
    live_pane_sessions: list[list[str]] = []
    panes_calls = 0

    real_git_info = ab.git_info
    real_linked_checkout = ab._linked_checkout

    def track_git_info(p):
        git_info_calls.append(p)
        return real_git_info(p)

    def track_linked_checkout(p, r):
        linked_checkout_calls.append((p, r))
        return real_linked_checkout(p, r)

    def track_panes():
        nonlocal panes_calls
        panes_calls += 1
        return [dict(p) for p in pane_list]

    def track_batch_subs(pairs):
        batch_sub_calls.append(list(pairs))
        return {pair: "work" for pair in pairs}

    def track_live(ps, pm, recs):
        live_pane_sessions.append([p["session"] for p in ps])
        return fake_live(ps, pm, recs)

    monkeypatch.setattr(ab, "git_info", track_git_info)
    monkeypatch.setattr(ab, "_linked_checkout", track_linked_checkout)
    monkeypatch.setattr(ab, "panes", track_panes)
    monkeypatch.setattr(ab, "_batch_session_subscriptions", track_batch_subs)
    monkeypatch.setattr(ab, "_live", track_live)

    got_wts, got_terms = ab.scan_worktrees(str(target))

    # 1. Output parity with full fleet scan (same rows, live sessionId/sessionCwd, terminals; nested repos/external not hijacked)
    assert got_wts == expected_wts
    assert got_terms == expected_terms
    target_row = next(w for w in got_wts if w["path"] == str(target))
    assert [a["handle"] for a in target_row["agents"]] == ["%2"]
    assert target_row["agents"][0]["sessionId"] == "sid-mc-10000001"
    assert target_row["agents"][0]["sessionCwd"] == str(target)

    # 2. Strictly O(1) work independent of 15+ fleet worktrees (no sibling git_info, pointer checks, or subscription lookups)
    assert len(git_info_calls) <= 2, f"expected <= 2 git_info calls, got {len(git_info_calls)}: {git_info_calls}"
    assert linked_checkout_calls == [], f"expected 0 _linked_checkout calls on scoped scan, got {linked_checkout_calls}"
    assert panes_calls == 1, f"expected 1 panes() call, got {panes_calls}"
    assert batch_sub_calls == [[("mc-10000001", "claude")]], f"expected only target subscription batch, got {batch_sub_calls}"
    assert len(live_pane_sessions) == 1
    assert set(live_pane_sessions[0]) <= {"mc-10000000", "mc-10000001"}, live_pane_sessions

    # 3. Revive file merges scoped target/root sessions (updating live, pruning exited) while preserving sibling & other-repo entries
    revive_after = json.loads(ab._revive_file().read_text())
    assert revive_after["server"] == 100
    assert revive_after["agents"]["mc-10000001"]["sid"] == "sid-mc-10000001"
    assert revive_after["agents"]["mc-10000000"]["sid"] == "sid-mc-10000000"
    assert "mc-100000dd" not in revive_after["agents"]
    assert revive_after["agents"]["mc-10000002"] == revive_seed["agents"]["mc-10000002"]
    assert revive_after["agents"]["mc-10000091"] == revive_seed["agents"]["mc-10000091"]

    # After a server restart clears revive.json, scoped scan still records target's live agent
    ab._write_json_0600(ab._revive_file(), {"server": 100, "agents": {}})
    ab.scan_worktrees(str(target))
    restarted = json.loads(ab._revive_file().read_text())["agents"]
    assert restarted["mc-10000001"]["sid"] == "sid-mc-10000001"

    # 4. Clocks for live sibling, other-repo pane, AND deleted-subdir other-repo pane preserved; non-git & vanished pruned
    starts, runs = ab._load_starts(), ab._load_run_starts()
    for keep_key in (sib_key, other_key, other_del_key):
        assert starts[keep_key] == run["start"] and runs[keep_key] == run
    for drop_key in (left_wt_key, gone_key):
        assert drop_key not in starts and drop_key not in runs

    # 5. Symlink alias and pathlib.Path targets resolve identically without fleet scan
    for alt_target in (str(alias), Path(target)):
        git_info_calls.clear()
        alt_wts, alt_terms = ab.scan_worktrees(alt_target)
        assert alt_wts == expected_wts
        assert alt_terms == expected_terms
        assert len(git_info_calls) <= 2

    # 5b. Unregistered nested repo whose ONLY pane has a deleted subdir is still excluded from target
    pane_list_with_del_only = [
        *pane_list,
        {"handle": "%94", "session": "mc-10000094", "cwd": f"{nested_deleted_only / 'gone-sub'} (deleted)", "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "594"},
    ]
    monkeypatch.setattr(ab, "panes", lambda: [dict(p) for p in pane_list_with_del_only])
    del_wts, del_terms = ab.scan_worktrees(str(target))
    del_target_row = next(w for w in del_wts if w["path"] == str(target))
    assert [a["handle"] for a in del_target_row["agents"]] == ["%2"]
    assert [t["handle"] for t in del_terms] == ["%2"]
    monkeypatch.setattr(ab, "panes", track_panes)

    # 6. Missing / non-git / empty / bare-name targets and None fall back cleanly to full fleet scan (never resolve against CWD)
    plain_dir = tmp_path / "plain-dir"
    plain_dir.mkdir()
    monkeypatch.chdir(tmp_path)  # ./wt-1 exists as a git worktree in CWD; bare name must still fall back!
    for fallback_target in (None, "", "wt-1", str(plain_dir), str(tmp_path / "does-not-exist")):
        fb_wts, fb_terms = ab.scan_worktrees(fallback_target)
        assert len(fb_wts) == len(full_wts)
        assert len(fb_terms) == len(full_terms)
    monkeypatch.chdir(target)  # even when CWD itself is a worktree, "" must fall back to full fleet
    fb_empty_wts, fb_empty_terms = ab.scan_worktrees("")
    assert len(fb_empty_wts) == len(full_wts)
    assert len(fb_empty_terms) == len(full_terms)


def test_scan_worktrees_real_tmux_subprocess_budget(gl_home, tmp_path, monkeypatch):
    import secrets
    import shutil
    import ade_basement as ab

    tmux_exe = ab.tmux_bin()
    if not (os.path.isabs(tmux_exe) or shutil.which(tmux_exe)):
        pytest.skip("tmux not available")
    try:
        if subprocess.run([tmux_exe, "-V"], capture_output=True).returncode != 0:
            pytest.skip("tmux not available")
    except OSError:
        pytest.skip("tmux not available")

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))

    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
    wts = [repo]
    for i in range(1, 15):
        wt = (tmp_path / f"wt-{i}").resolve()
        _git(repo, "worktree", "add", "-qb", f"feat-{i}", str(wt))
        wts.append(wt)

    # Also add 6 unrelated repos with active panes and seeded clocks to verify multi-repo O(1) subprocesses
    other_repos = []
    for j in range(6):
        or_path = _init_repo(tmp_path / f"other-repo-{j}").resolve()
        _git(or_path, "remote", "add", "origin", f"https://github.com/acme/other-{j}.git")
        other_repos.append(or_path)

    sock = f"gl-test-speed6-{os.getpid()}-{secrets.token_hex(4)}"
    monkeypatch.setattr(ab, "TMUX_SOCKET", sock)
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", sock)
    for r in (repo, *other_repos):
        ab.remember(str(r))

    real_run = subprocess.run
    try:
        for i, wt in enumerate(wts):
            sess = f"mc-200000{i:02x}"
            real_run(
                [tmux_exe, "-L", sock, "new-session", "-d", "-s", sess, "-c", str(wt),
                 "-e", "GREENLIGHT_SUBSCRIPTION=work", "/bin/sleep", "120"],
                check=True, capture_output=True,
            )
            real_run(
                [tmux_exe, "-L", sock, "select-pane", "-t", f"={sess}:", "-T", "✳ Claude Code"],
                check=True, capture_output=True,
            )
        for j, or_path in enumerate(other_repos):
            sess = f"mc-300000{j:02x}"
            real_run(
                [tmux_exe, "-L", sock, "new-session", "-d", "-s", sess, "-c", str(or_path),
                 "-e", "GREENLIGHT_SUBSCRIPTION=work", "/bin/sleep", "120"],
                check=True, capture_output=True,
            )
            real_run(
                [tmux_exe, "-L", sock, "select-pane", "-t", f"={sess}:", "-T", "✳ Claude Code"],
                check=True, capture_output=True,
            )

        target = os.path.realpath(str(wts[1]))
        ab.scan_worktrees(target)  # warmup (first_run + external cache)

        # Seed active clocks for every other-repo pane so _partition_panes checks all of them
        now_ms = int(time.time() * 1000)
        other_keys = [f"{p['session']}:{p['handle']}" for p in ab.panes() if p["session"].startswith("mc-300000")]
        assert len(other_keys) == 6
        run = {"start": now_ms - 30_000, "active": now_ms, "state": "working"}
        ab._save_starts(dict.fromkeys(other_keys, run["start"]))
        ab._save_json_0600(ab.RUN_STARTS, dict.fromkeys(other_keys, run))

        calls: list[list[str]] = []

        def count_run(cmd, *args, **kwargs):
            calls.append(list(cmd) if isinstance(cmd, list | tuple) else [str(cmd)])
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", count_run)
        got_wts, got_terms = ab.scan_worktrees(target)
        assert {w["path"] for w in got_wts} == {str(repo), target}
        assert [t["worktreeId"] for t in got_terms] == [target]
        assert len(calls) <= 20, f"expected <= 20 subprocesses on 15 siblings + 6 other repos, got {len(calls)}: {calls}"
        # All 6 other-repo clocks must survive the scoped scan
        starts, runs = ab._load_starts(), ab._load_run_starts()
        for k in other_keys:
            assert starts[k] == run["start"] and runs[k] == run
    finally:
        real_run([tmux_exe, "-L", sock, "kill-server"], capture_output=True, check=False)


def test_scan_worktrees_clock_pruning_git_markers_ceilings_and_env_overrides(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    repo = _init_repo(tmp_path / "repo").resolve()
    target = (tmp_path / "wt-1").resolve()
    _git(repo, "worktree", "add", "-qb", "feat-1", str(target))

    # Invalid .git markers: empty .git dir, dangling gitdir: file, overlong gitdir: (>255B component), and FIFO at .git
    empty_git = (tmp_path / "empty-git").resolve()
    (empty_git / ".git").mkdir(parents=True)
    dangling_git = (tmp_path / "dangling-git").resolve()
    dangling_git.mkdir()
    (dangling_git / ".git").write_text("gitdir: /nonexistent/worktree/gitdir\n")
    overlong_git = (tmp_path / "overlong-git").resolve()
    overlong_git.mkdir()
    (overlong_git / ".git").write_text("gitdir: " + ("a" * 300) + "\n")
    fifo_git = (tmp_path / "fifo-git").resolve()
    fifo_git.mkdir()
    os.mkfifo(fifo_git / ".git")

    # Valid alternative .git layouts: symlinked .git metadata dir and relative gitdir: pointer
    sym_meta = _init_repo(tmp_path / "sym-meta").resolve()
    sym_wt = (tmp_path / "sym-wt").resolve()
    sym_wt.mkdir()
    (sym_wt / ".git").symlink_to(sym_meta / ".git", target_is_directory=True)
    rel_wt = (tmp_path / "rel-wt").resolve()
    rel_wt.mkdir()
    (rel_wt / ".git").write_text(f"gitdir: ../{sym_meta.name}/.git\n")

    # Ceiling boundary placed BETWEEN an enclosing repo and a nested subdir (both existing & deleted)
    outer_repo = _init_repo(tmp_path / "outer-repo").resolve()
    ceiling_dir = (outer_repo / "sandbox").resolve()
    under_ceiling = ceiling_dir / "work"
    under_ceiling.mkdir(parents=True)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(ceiling_dir))

    now = int(time.time())
    panes_bad = [
        {"handle": "%1", "session": "mc-40000001", "cwd": str(target), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "601"},
        {"handle": "%2", "session": "mc-40000002", "cwd": str(empty_git), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "602"},
        {"handle": "%3", "session": "mc-40000003", "cwd": str(dangling_git), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "603"},
        {"handle": "%4", "session": "mc-40000004", "cwd": str(fifo_git), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "604"},
        {"handle": "%5", "session": "mc-40000005", "cwd": str(under_ceiling), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "605"},
        {"handle": "%6", "session": "mc-40000006", "cwd": f"{under_ceiling / 'gone'} (deleted)", "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "606"},
        {"handle": "%8", "session": "mc-40000008", "cwd": str(overlong_git), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "608"},
        {"handle": "%9", "session": "mc-40000009", "cwd": str(sym_wt), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "609"},
        {"handle": "%10", "session": "mc-40000010", "cwd": str(rel_wt), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "610"},
    ]
    monkeypatch.setattr(ab, "saved", lambda: [str(repo)])
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab, "panes", lambda: [dict(p) for p in panes_bad])
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setattr(ab, "_pane_agent_status", lambda p, *a: ("claude", "working", False, False, False))

    run = {"start": (now - 30) * 1000, "active": now * 1000, "state": "working"}
    bad_keys = [f"mc-4000000{i}:%{i}" for i in (2, 3, 4, 5, 6, 8)]
    good_keys = ["mc-40000009:%9", "mc-40000010:%10"]
    all_keys = [*bad_keys, *good_keys]
    ab._save_starts(dict.fromkeys(all_keys, run["start"]))
    ab._save_json_0600(ab.RUN_STARTS, dict.fromkeys(all_keys, run))

    ab.scan_worktrees(str(target))
    starts, runs = ab._load_starts(), ab._load_run_starts()
    for k in bad_keys:
        assert k not in starts and k not in runs, f"expected stale clock {k} to be pruned"
    for k in good_keys:
        assert starts[k] == run["start"] and runs[k] == run, f"expected valid checkout clock {k} to survive"

    # Explicit GIT_DIR / GIT_WORK_TREE override bypasses GIT_CEILING_DIRECTORIES even when ascending from a deleted child
    ext_git = (tmp_path / "ext-meta.git").resolve()
    ext_wt = (tmp_path / "ext-wt").resolve()
    ext_wt.mkdir()
    _git(ext_wt, "init", "--separate-git-dir", str(ext_git))
    (ext_wt / ".git").unlink()  # only discoverable via GIT_DIR + GIT_WORK_TREE
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(ext_wt))
    monkeypatch.setenv("GIT_DIR", str(ext_git))
    monkeypatch.setenv("GIT_WORK_TREE", str(ext_wt))
    override_key = "mc-40000007:%7"
    panes_override = [
        panes_bad[0],
        {"handle": "%7", "session": "mc-40000007", "cwd": f"{ext_wt / 'gone'} (deleted)", "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "607"},
    ]
    pm = ab._path_map([str(repo), str(target)])
    _, _, skipped = ab._partition_panes(panes_override, pm, {str(repo), str(target)}, {override_key}, scoped=True)
    assert override_key in skipped


def test_scan_worktrees_real_tmux_restart_prunes_closed_and_preserves_live_siblings(gl_home, tmp_path, monkeypatch):
    """Real isolated tmux server: closing a sibling or quitting its agent to a shell before a targeted scan prunes it
    from revive.<socket>.json so a tmux restart relaunches only the target and still-live siblings."""
    import secrets
    import shutil
    import ade_basement as ab

    tmux_exe = ab.tmux_bin()
    if not (os.path.isabs(tmux_exe) or shutil.which(tmux_exe)):
        pytest.skip("tmux not available")
    try:
        if subprocess.run([tmux_exe, "-V"], capture_output=True).returncode != 0:
            pytest.skip("tmux not available")
    except OSError:
        pytest.skip("tmux not available")

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    monkeypatch.setenv("SHELL", "/bin/sh")

    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
    wt1, wt2, wt3, wt4 = ((tmp_path / name).resolve() for name in ("wt-1", "wt-2", "wt-3", "wt-4"))
    for i, wt in enumerate((wt1, wt2, wt3, wt4), 1):
        _git(repo, "worktree", "add", "-qb", f"feat-{i}", str(wt))

    sock = f"gl-test-revive-prune-{os.getpid()}-{secrets.token_hex(4)}"
    monkeypatch.setattr(ab, "TMUX_SOCKET", sock)
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", sock)
    monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setitem(ab.last_agent.CMDS, "claude", {"sleep"})
    monkeypatch.setattr(ab.harness, "revive", lambda name, cwd, sid=None, launched=True: ["sleep", "301"])
    ab.remember(str(repo))

    def _wait_cmd(session: str, want: str, secs: float = 15.0) -> None:
        end = time.time() + secs
        got: list[str] = []
        while time.time() < end:
            got = [p["cmd"] for p in ab.panes() if p["session"] == session]
            if got == [want]:
                return
            time.sleep(0.1)
        pytest.fail(f"{session} runs {got}, not {want}")

    def _kill_server() -> None:
        subprocess.run([tmux_exe, "-L", sock, "kill-server"], capture_output=True, check=False)

    s1, s2, s3, s4 = "mc-50000001", "mc-50000002", "mc-50000003", "mc-50000004"
    try:
        now_ms = int(time.time() * 1000)
        for sess, wt in ((s1, wt1), (s2, wt2), (s3, wt3), (s4, wt4)):
            ab.tmux("new-session", "-d", "-s", sess, "-c", str(wt), "exec sleep 300")
            _wait_cmd(sess, "sleep")
            ab.last_agent.note({str(wt): ("claude", sess, now_ms)}, force=True)

        # Full scan records all four running agents in revive.<socket>.json
        ab.worktrees()
        recorded = json.loads(ab._revive_file().read_text())
        assert set(recorded["agents"]) == {s1, s2, s3, s4}

        # Close wt2 completely, and quit wt4's agent back to a bare shell while keeping wt1 and wt3 live
        ab.tmux("kill-session", "-t", f"={s2}")
        # macOS /bin/sh execs bash, so tmux can see either name during startup.
        shell = "/bin/bash" if sys.platform == "darwin" else "/bin/sh"
        ab.tmux("respawn-pane", "-k", "-t", f"={s4}:", "-c", str(wt4), shell)
        _wait_cmd(s4, Path(shell).name)

        # Targeted scan on wt1 must prune closed wt2 and quit-to-shell wt4 while preserving live wt3
        got_wts, _ = ab.scan_worktrees(str(wt1))
        assert {w["path"] for w in got_wts} == {str(repo), str(wt1)}
        after_scoped = json.loads(ab._revive_file().read_text())
        assert set(after_scoped["agents"]) == {s1, s3}
        assert after_scoped["agents"][s3] == recorded["agents"][s3]

        # Restart the isolated tmux server and scan again: only wt1 and live sibling wt3 may relaunch
        _kill_server()
        time.sleep(1.1)
        ab.worktrees()
        _wait_cmd(s1, "sleep")
        _wait_cmd(s3, "sleep")
        assert {p["session"] for p in ab.panes()} == {s1, s3}
    finally:
        _kill_server()


def test_scan_worktrees_real_tmux_prunes_replaced_node_codex_sibling(gl_home, tmp_path, monkeypatch):
    """Real isolated tmux server: replacing a Codex sibling in the same session and directory with an unidentified
    `node --interactive` titled `terminal` before a targeted scan prunes it from revive.<socket>.json so a tmux
    restart does not relaunch Codex."""
    import secrets
    import shutil
    import ade_basement as ab

    tmux_exe = ab.tmux_bin()
    node_exe = shutil.which("node")
    if not node_exe or not (os.path.isabs(tmux_exe) or shutil.which(tmux_exe)):
        pytest.skip("tmux or node not available")
    try:
        if subprocess.run([tmux_exe, "-V"], capture_output=True).returncode != 0:
            pytest.skip("tmux not available")
    except OSError:
        pytest.skip("tmux not available")

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    monkeypatch.setenv("SHELL", "/bin/sh")

    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
    wt1, wt2 = (tmp_path / "wt-1").resolve(), (tmp_path / "wt-2").resolve()
    _git(repo, "worktree", "add", "-qb", "feat-1", str(wt1))
    _git(repo, "worktree", "add", "-qb", "feat-2", str(wt2))

    # Harmless stand-in Codex script run under real `node`
    fake_codex = tmp_path / "codex.js"
    fake_codex.write_text("process.stdout.write('\\x1b]2;⌬ Codex\\x07'); setInterval(() => {}, 60000);\n")

    sock = f"gl-test-revive-node-{os.getpid()}-{secrets.token_hex(4)}"
    monkeypatch.setattr(ab, "TMUX_SOCKET", sock)
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", sock)
    monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setitem(ab.last_agent.CMDS, "claude", {"sleep"})
    monkeypatch.setattr(ab.harness, "revive", lambda name, cwd, sid=None, launched=True: ["sleep", "301"])
    ab.remember(str(repo))

    def _wait_pane(session: str, pred, desc: str, secs: float = 15.0) -> dict:
        end = time.time() + secs
        last = None
        while time.time() < end:
            mine = [p for p in ab.panes() if p["session"] == session]
            last = mine
            if len(mine) == 1 and pred(mine[0]):
                return mine[0]
            time.sleep(0.1)
        pytest.fail(f"{session} never reached {desc}: {last}")

    def _kill_server() -> None:
        subprocess.run([tmux_exe, "-L", sock, "kill-server"], capture_output=True, check=False)

    s1, s2 = "mc-51000001", "mc-51000002"
    try:
        now_ms = int(time.time() * 1000)
        ab.tmux("new-session", "-d", "-s", s1, "-c", str(wt1), "exec sleep 300")
        _wait_pane(s1, lambda p: p["cmd"] == "sleep", "sleep")
        ab.last_agent.note({str(wt1): ("claude", s1, now_ms)}, force=True)

        ab.tmux("new-session", "-d", "-s", s2, "-c", str(wt2), node_exe, str(fake_codex))
        _wait_pane(s2, lambda p: p["cmd"] == "node" and "⌬" in p["title"], "codex node")

        # Full scan records both Claude (wt1) and Codex (wt2) in revive.<socket>.json
        ab.worktrees()
        recorded = json.loads(ab._revive_file().read_text())
        assert set(recorded["agents"]) == {s1, s2}
        assert recorded["agents"][s2]["harness"] == "codex"
        assert recorded["agents"][s2].get("pids")

        # Replace s2 in the same session and directory with `node --interactive` titled `terminal`
        ab.tmux("respawn-pane", "-k", "-t", f"={s2}:", "-c", str(wt2), node_exe, "--interactive")
        ab.tmux("select-pane", "-t", f"={s2}:", "-T", "terminal")
        _wait_pane(s2, lambda p: p["cmd"] == "node" and p["title"] == "terminal", "node terminal")

        # Targeted scan on wt1 must prune the replaced Codex sibling
        ab.scan_worktrees(str(wt1))
        after_scoped = json.loads(ab._revive_file().read_text())
        assert set(after_scoped["agents"]) == {s1}, after_scoped["agents"]

        # Restart tmux and scan again: only wt1 revives; replaced Codex sibling never relaunches
        _kill_server()
        time.sleep(1.1)
        ab.scan_worktrees(str(wt1))
        _wait_pane(s1, lambda p: p["cmd"] == "sleep", "revived s1")
        assert {p["session"] for p in ab.panes()} == {s1}
    finally:
        _kill_server()


def test_scan_worktrees_real_tmux_repeated_restarts_preserve_restored_siblings(gl_home, tmp_path, monkeypatch):
    """Real isolated tmux server: full scan with Claude in wt1, wt3, and another repo, restart tmux, run targeted
    scan on wt1 twice, verify all restored siblings are rebuilt in revive.<socket>.json, then restart tmux again
    and scan wt1 — every restored sibling must return on the second restart too."""
    import secrets
    import shutil
    import ade_basement as ab

    tmux_exe = ab.tmux_bin()
    if not (os.path.isabs(tmux_exe) or shutil.which(tmux_exe)):
        pytest.skip("tmux not available")
    try:
        if subprocess.run([tmux_exe, "-V"], capture_output=True).returncode != 0:
            pytest.skip("tmux not available")
    except OSError:
        pytest.skip("tmux not available")

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    monkeypatch.setenv("SHELL", "/bin/sh")

    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
    wt1, wt3 = (tmp_path / "wt-1").resolve(), (tmp_path / "wt-3").resolve()
    _git(repo, "worktree", "add", "-qb", "feat-1", str(wt1))
    _git(repo, "worktree", "add", "-qb", "feat-3", str(wt3))
    other_repo = _init_repo(tmp_path / "other-repo").resolve()
    _git(other_repo, "remote", "add", "origin", "https://github.com/acme/other.git")
    other_wt = (tmp_path / "other-wt").resolve()
    _git(other_repo, "worktree", "add", "-qb", "other-1", str(other_wt))

    sock = f"gl-test-revive-repeat-{os.getpid()}-{secrets.token_hex(4)}"
    monkeypatch.setattr(ab, "TMUX_SOCKET", sock)
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", sock)
    monkeypatch.setattr(ab, "outside", lambda path, paths=None, idle_ok=False: None)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setitem(ab.last_agent.CMDS, "claude", {"sleep"})
    monkeypatch.setattr(ab.harness, "revive", lambda name, cwd, sid=None, launched=True: ["sleep", "301"])
    ab.remember(str(repo))
    ab.remember(str(other_repo))

    def _wait_cmd(session: str, want: str, secs: float = 15.0) -> None:
        end = time.time() + secs
        got: list[str] = []
        while time.time() < end:
            got = [p["cmd"] for p in ab.panes() if p["session"] == session]
            if got == [want]:
                return
            time.sleep(0.1)
        pytest.fail(f"{session} runs {got}, not {want}")

    def _kill_server() -> None:
        subprocess.run([tmux_exe, "-L", sock, "kill-server"], capture_output=True, check=False)

    s1, s3, s_other = "mc-52000001", "mc-52000003", "mc-52000009"
    try:
        now_ms = int(time.time() * 1000)
        for sess, wt in ((s1, wt1), (s3, wt3), (s_other, other_wt)):
            ab.tmux("new-session", "-d", "-s", sess, "-c", str(wt), "exec sleep 300")
            _wait_cmd(sess, "sleep")
            ab.last_agent.note({str(wt): ("claude", sess, now_ms)}, force=True)

        # Full scan records wt1, wt3, and other_wt
        ab.worktrees()
        recorded = json.loads(ab._revive_file().read_text())
        assert set(recorded["agents"]) == {s1, s3, s_other}

        # Restart 1: run targeted scan on wt1 twice (waiting for restored agents between scans)
        _kill_server()
        time.sleep(1.1)
        got1, _ = ab.scan_worktrees(str(wt1))
        assert {w["path"] for w in got1} == {str(repo), str(wt1)}
        for sess in (s1, s3, s_other):
            _wait_cmd(sess, "sleep")
        got2, _ = ab.scan_worktrees(str(wt1))
        assert {w["path"] for w in got2} == {str(repo), str(wt1)}
        after_two = json.loads(ab._revive_file().read_text())
        assert set(after_two["agents"]) == {s1, s3, s_other}, after_two["agents"]
        assert not ab._revive_pending_file().exists()

        # Restart 2: targeted scan on wt1 must still revive wt1, wt3, and other_wt
        _kill_server()
        time.sleep(1.1)
        ab.scan_worktrees(str(wt1))
        for sess in (s1, s3, s_other):
            _wait_cmd(sess, "sleep")
        assert {p["session"] for p in ab.panes()} == {s1, s3, s_other}
    finally:
        _kill_server()


def test_scan_worktrees_revive_pruning_edge_cases(gl_home, tmp_path, monkeypatch):
    """Scoped revive merge prunes absent, quit, moved, and switched siblings while keeping live and concurrently added ones."""
    import ade_basement as ab

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))

    repo = _init_repo(tmp_path / "repo").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
    wt1 = (tmp_path / "wt-1").resolve()
    wt2 = (tmp_path / "wt-2").resolve()
    wt_nested_parent = (tmp_path / "wt-parent").resolve()
    wt_nested_target = (wt_nested_parent / "nested-target").resolve()
    for name, wt in (("feat-1", wt1), ("feat-2", wt2), ("feat-parent", wt_nested_parent), ("feat-nested", wt_nested_target)):
        _git(repo, "worktree", "add", "-qb", name, str(wt))

    other_repo = _init_repo(tmp_path / "other-repo").resolve()
    other_wt = (tmp_path / "other-wt").resolve()
    _git(other_repo, "worktree", "add", "-qb", "other", str(other_wt))
    wt2_nested = _init_repo(wt2 / "vendor" / "nested-repo").resolve()
    (wt2_nested / "src").mkdir()
    (wt2_nested / ".git" / "hooks").mkdir(exist_ok=True)
    other_nested = _init_repo(other_wt / "vendor" / "other-nested").resolve()
    (other_nested / "src").mkdir()

    now = int(time.time())
    revive_seed = {
        "server": 100,
        "agents": {
            "mc-60000001": {"path": str(wt1), "cwd": str(wt1), "harness": "claude", "sid": "sid-t"},
            "mc-60000002": {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-gone"},
            "mc-60000003": {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-quit"},
            "mc-60000004": {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-moved"},
            "mc-60000005": {"path": str(wt2), "cwd": str(wt2), "harness": "codex", "sid": "sid-braille"},
            "mc-60000006": {"path": str(wt2), "cwd": str(wt2), "harness": "gemini", "sid": "sid-switched"},
            "mc-60000007": {"path": str(other_wt), "cwd": str(other_wt), "harness": "claude", "sid": "sid-other-gone"},
            "mc-60000008": {"path": str(other_wt), "cwd": str(other_wt), "harness": "claude", "sid": "sid-other-live"},
            "mc-60000009": {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-old-same-sess"},
            "mc-60000012": {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-wt2-nested"},
            "mc-60000013": {"path": str(other_wt), "cwd": str(other_wt), "harness": "claude", "sid": "sid-other-nested"},
            "mc-60000014": {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-wt2-nested-git"},
            "mc-60000015": {"path": str(wt1), "cwd": str(wt1), "harness": "claude", "sid": "sid-moved-concurrent"},
            "mc-60000018": {"path": str(wt2), "cwd": str(wt2), "harness": "codex", "sid": "sid-node-repl"},
            "mc-60000019": {"path": str(wt2), "cwd": str(wt2), "harness": "opencode", "sid": "sid-bun-repl"},
            "mc-60000020": {"path": str(wt2), "cwd": str(wt2), "harness": "opencode", "sid": "sid-bun-opencode"},
            "mc-60000021": {"path": str(wt2), "cwd": str(wt2), "harness": "codex", "sid": "sid-codex-glyph"},
        },
    }
    concurrent_entry = {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-concurrent"}
    replaced_entry = {"path": str(wt2), "cwd": str(wt2), "harness": "codex", "sid": "sid-new-codex"}
    moved_to_sibling_entry = {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-now-in-wt2"}

    pane_list = [
        {"handle": "%1", "session": "mc-60000001", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "701"},
        # mc-60000002 vanished completely
        # mc-60000003 quit claude to zsh (stale Claude title remains)
        {"handle": "%3", "session": "mc-60000003", "cwd": str(wt2), "at": now, "cmd": "zsh", "title": "✳ Claude Code", "created": str(now - 60), "pid": "703"},
        # mc-60000004 left wt2 to tmp_path while running claude
        {"handle": "%4", "session": "mc-60000004", "cwd": str(tmp_path), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "704"},
        # mc-60000005 codex running under node with a braille spinner title AND codex process evidence stays kept
        {"handle": "%5", "session": "mc-60000005", "cwd": str(wt2), "at": now, "cmd": "node", "title": "⠋ Codex", "created": str(now - 60), "pid": "705"},
        # mc-60000006 gemini under node switched to codex (codex title glyph + node cmd)
        {"handle": "%6", "session": "mc-60000006", "cwd": str(wt2), "at": now, "cmd": "node", "title": "⌬ Codex", "created": str(now - 60), "pid": "706"},
        # mc-60000007 vanished other-repo session; mc-60000008 still live in other-repo
        {"handle": "%8", "session": "mc-60000008", "cwd": str(other_wt), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "708"},
        # mc-60000009 still shows old claude pane in our snapshot while a concurrent scan replaced it with codex
        {"handle": "%9", "session": "mc-60000009", "cwd": str(wt2), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "709"},
        # mc-60000012 / mc-60000013 / mc-60000014 moved into unrelated nested git repos (including inside .git/hooks)
        {"handle": "%12", "session": "mc-60000012", "cwd": str(wt2_nested / "src"), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "712"},
        {"handle": "%13", "session": "mc-60000013", "cwd": str(other_nested / "src"), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "713"},
        {"handle": "%14", "session": "mc-60000014", "cwd": str(wt2_nested / ".git" / "hooks"), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "714"},
        # mc-60000015 was in wt1 during our snapshot, then moved to wt2 and a concurrent scan recorded wt2
        {"handle": "%15", "session": "mc-60000015", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "715"},
        # mc-60000018 codex replaced by unidentified `node --interactive` titled `terminal` -> must be pruned
        {"handle": "%18", "session": "mc-60000018", "cwd": str(wt2), "at": now, "cmd": "node", "title": "terminal", "created": str(now - 60), "pid": "718"},
        # mc-60000019 opencode replaced by unidentified `bun repl` titled `terminal` -> must be pruned
        {"handle": "%19", "session": "mc-60000019", "cwd": str(wt2), "at": now, "cmd": "bun", "title": "terminal", "created": str(now - 60), "pid": "719"},
        # mc-60000020 opencode running under bun with positive process evidence -> must be kept
        {"handle": "%20", "session": "mc-60000020", "cwd": str(wt2), "at": now, "cmd": "bun", "title": "terminal", "created": str(now - 60), "pid": "720"},
        # mc-60000021 codex running under node with positive `⌬` title glyph -> must be kept
        {"handle": "%21", "session": "mc-60000021", "cwd": str(wt2), "at": now, "cmd": "node", "title": "⌬ Codex", "created": str(now - 60), "pid": "721"},
    ]
    fake_kids = {
        1: [
            (705, "00:10", "zsh"),
            (718, "00:05", "node --interactive"),
            (719, "00:05", "bun repl"),
            (720, "00:10", "bun /usr/local/bin/opencode"),
        ],
        705: [(7050, "00:09", "node /usr/local/lib/node_modules/@openai/codex/bin/codex.js")],
    }

    def panes_with_concurrent_writer():
        # Simulate another scan adding mc-60000099, replacing mc-60000009, and moving mc-60000015 to wt2
        disk = json.loads(ab._revive_file().read_text())
        disk["agents"]["mc-60000099"] = concurrent_entry
        disk["agents"]["mc-60000009"] = replaced_entry
        disk["agents"]["mc-60000015"] = moved_to_sibling_entry
        ab._write_json_0600(ab._revive_file(), disk)
        return [dict(p) for p in pane_list]

    monkeypatch.setattr(ab, "saved", lambda: [str(repo), str(other_repo)])
    monkeypatch.setattr(ab, "revive", lambda: 100)
    monkeypatch.setattr(ab, "_server_start", lambda: 100)
    monkeypatch.setattr(ab, "_kids", lambda fresh=False: fake_kids)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    monkeypatch.setattr(ab, "_pane_agent_status", lambda p, *a: ("claude", "working", False, False, False))
    monkeypatch.setattr(ab, "_live", lambda ps, pm, recs: {
        p["session"]: {"path": ab._owner_of(p["cwd"], pm), "cwd": p["cwd"], "harness": "claude", "sid": "sid-fresh"}
        for p in ps if ab._owner_of(p["cwd"], pm)
    })
    monkeypatch.setattr(ab, "panes", panes_with_concurrent_writer)
    ab._write_json_0600(ab._revive_file(), revive_seed)

    ab.scan_worktrees(str(wt1))
    after = json.loads(ab._revive_file().read_text())["agents"]
    assert set(after) == {
        "mc-60000001", "mc-60000005", "mc-60000008", "mc-60000009", "mc-60000015",
        "mc-60000020", "mc-60000021", "mc-60000099",
    }
    assert after["mc-60000001"]["sid"] == "sid-fresh"
    assert after["mc-60000005"] == revive_seed["agents"]["mc-60000005"]
    assert after["mc-60000008"] == revive_seed["agents"]["mc-60000008"]
    assert after["mc-60000009"] == replaced_entry
    assert after["mc-60000015"] == moved_to_sibling_entry
    assert after["mc-60000020"] == revive_seed["agents"]["mc-60000020"]
    assert after["mc-60000021"] == revive_seed["agents"]["mc-60000021"]
    assert after["mc-60000099"] == concurrent_entry

    # Transient _kids() failure fails safe for shared-command entries rather than falsely pruning live agents
    monkeypatch.setattr(ab, "_kids", lambda fresh=False: (_ for _ in ()).throw(OSError("ps unavailable")))
    assert ab._revive_entry_live(
        "mc-60000018",
        revive_seed["agents"]["mc-60000018"],
        {"mc-60000018": [{"handle": "%18", "session": "mc-60000018", "cwd": str(wt2), "cmd": "node", "title": "terminal", "pid": "718"}]},
        ab._path_map([str(repo), str(wt1)]),
        set(),
    )
    monkeypatch.setattr(ab, "_kids", lambda fresh=False: fake_kids)

    # Slow-booting revived sibling: Scan 1 sees server change while wt2 is still running /bin/sh, keeps wt2 in
    # .revive-pending.<socket>.json without time expiry, then a delayed Scan 2 (>5 min later) picks up wt2 once it
    # starts Claude and cleans up pending state.
    ab._write_json_0600(ab._revive_file(), {"server": 99, "agents": {"mc-60000001": revive_seed["agents"]["mc-60000001"]}})
    ab._save_revive_pending(100, {"mc-60000001": str(wt1), "mc-60000022": str(wt2), "mc-60000023": str(other_wt)}, rebuild=True)
    monkeypatch.setattr(ab, "_live", lambda ps, pm, recs: {
        p["session"]: {"path": ab._owner_of(p["cwd"], pm), "cwd": p["cwd"], "harness": "claude", "sid": f"sid-{p['session']}"}
        for p in ps if p["cmd"] == "claude" and ab._owner_of(p["cwd"], pm)
    })
    monkeypatch.setattr(ab, "panes", lambda: [
        {"handle": "%1", "session": "mc-60000001", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "701"},
        {"handle": "%22", "session": "mc-60000022", "cwd": str(wt2), "at": now, "cmd": "sh", "title": "sh", "created": str(now - 60), "pid": "722"},
        # mc-60000023 already closed before Scan 1
    ])
    ab.scan_worktrees(str(wt1))
    after_s1 = json.loads(ab._revive_file().read_text())["agents"]
    assert set(after_s1) == {"mc-60000001"}
    pend1 = json.loads(ab._revive_pending_file().read_text())
    assert pend1["rebuild"] is False and pend1["sessions"] == {"mc-60000022": str(wt2)}
    # Advance wall clock well past 2 minutes: pending sibling must NOT expire before being scanned
    real_time = ab.time.time
    monkeypatch.setattr(ab.time, "time", lambda: real_time() + 600)
    monkeypatch.setattr(ab, "panes", lambda: [
        {"handle": "%1", "session": "mc-60000001", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "701"},
        {"handle": "%22", "session": "mc-60000022", "cwd": str(wt2), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "722"},
    ])
    ab.scan_worktrees(str(wt1))
    after_s2 = json.loads(ab._revive_file().read_text())["agents"]
    assert set(after_s2) == {"mc-60000001", "mc-60000022"}
    assert not ab._revive_pending_file().exists()
    monkeypatch.setattr(ab.time, "time", real_time)

    # Overlapping rebuild scans: slow Scan A snapshots panes() while mc-60000022 is still booting; fast Scan B finishes
    # first and writes both wt1 + wt2 and clears pending; Scan A finishing afterward preserves Scan B's concurrent wt2.
    ab._write_json_0600(ab._revive_file(), {"server": 100, "agents": {}})
    ab._save_revive_pending(100, {"mc-60000001": str(wt1), "mc-60000022": str(wt2)}, rebuild=True)
    concurrent_wt2 = {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-from-scan-b"}

    def panes_overlapping_rebuild():
        # Fast Scan B finishes after Scan A captured revive_before={} and pending=(True, ...)
        ab._write_json_0600(
            ab._revive_file(),
            {"server": 100, "agents": {"mc-60000001": revive_seed["agents"]["mc-60000001"], "mc-60000022": concurrent_wt2}},
        )
        ab._revive_pending_file().unlink(missing_ok=True)
        return [
            {"handle": "%1", "session": "mc-60000001", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "701"},
            {"handle": "%22", "session": "mc-60000022", "cwd": str(wt2), "at": now, "cmd": "sh", "title": "sh", "created": str(now - 60), "pid": "722"},
        ]

    monkeypatch.setattr(ab, "panes", panes_overlapping_rebuild)
    ab.scan_worktrees(str(wt1))
    after_overlap = json.loads(ab._revive_file().read_text())["agents"]
    assert after_overlap["mc-60000022"] == concurrent_wt2
    assert after_overlap["mc-60000001"]["sid"] == "sid-mc-60000001"

    # Transient OSError reading .revive-pending.<socket>.json must NOT unlink it; once readable, Scan recovers wt2.
    ab._write_json_0600(ab._revive_file(), {"server": 100, "agents": {"mc-60000001": revive_seed["agents"]["mc-60000001"]}})
    ab._save_revive_pending(100, {"mc-60000022": str(wt2)}, rebuild=False)
    real_read_text = Path.read_text
    pending_path = ab._revive_pending_file()

    def flaky_read_text(self, *args, **kwargs):
        if self == pending_path:
            raise OSError("EMFILE")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    monkeypatch.setattr(ab, "panes", lambda: [
        {"handle": "%1", "session": "mc-60000001", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "701"},
        {"handle": "%22", "session": "mc-60000022", "cwd": str(wt2), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "722"},
    ])
    ab.scan_worktrees(str(wt1))
    assert pending_path.exists()
    monkeypatch.setattr(Path, "read_text", real_read_text)
    ab.scan_worktrees(str(wt1))
    assert set(json.loads(ab._revive_file().read_text())["agents"]) == {"mc-60000001", "mc-60000022"}
    assert not pending_path.exists()

    # Scan B overlapping with Scan A's revive(): Scan B captures panes() before Scan A finishes spawning mc-60000022 and
    # writes .revive-pending.<socket>.json; Scan B finishing must NOT prune mc-60000022 or clear rebuild from pending.
    ab._write_json_0600(ab._revive_file(), {"server": 100, "agents": {}})
    pending_path.unlink(missing_ok=True)

    def panes_predating_revive_pending():
        # Scan A finishes spawning mc-60000022 and publishes .revive-pending after Scan B read pending_before=None
        ab._save_revive_pending(100, {"mc-60000001": str(wt1), "mc-60000022": str(wt2)}, rebuild=True)
        return [
            {"handle": "%1", "session": "mc-60000001", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "701"},
        ]

    monkeypatch.setattr(ab, "panes", panes_predating_revive_pending)
    ab.scan_worktrees(str(wt1))
    kept_pending = json.loads(pending_path.read_text())
    assert kept_pending["rebuild"] is True
    assert kept_pending["sessions"] == {"mc-60000001": str(wt1), "mc-60000022": str(wt2)}

    # Also verify replacing an EXISTING pending file with a new token during panes() preserves the replacement
    ab._write_json_0600(ab._revive_file(), {"server": 100, "agents": {}})
    ab._save_revive_pending(100, {"mc-60000001": str(wt1)}, rebuild=False, token="old-token")

    def panes_replacing_revive_pending():
        ab._save_revive_pending(100, {"mc-60000022": str(wt2)}, rebuild=True, token="new-token")
        return [
            {"handle": "%1", "session": "mc-60000001", "cwd": str(wt1), "at": now, "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "701"},
        ]

    monkeypatch.setattr(ab, "panes", panes_replacing_revive_pending)
    ab.scan_worktrees(str(wt1))
    replaced_pending = json.loads(pending_path.read_text())
    assert replaced_pending == {"server": 100, "rebuild": True, "sessions": {"mc-60000022": str(wt2)}, "token": "new-token"}
    pending_path.unlink(missing_ok=True)

    monkeypatch.setattr(ab, "_live", lambda ps, pm, recs: {
        p["session"]: {"path": ab._owner_of(p["cwd"], pm), "cwd": p["cwd"], "harness": "claude", "sid": "sid-fresh"}
        for p in ps if ab._owner_of(p["cwd"], pm)
    })

    # If the pre-panes revive snapshot fails to read (e.g. transient corrupt/unreadable file) and a concurrent scan
    # repairs it before _revive_lock(), newly recorded out-of-scope siblings are preserved fail-safe.
    ab._revive_file().write_text("{corrupt")
    repaired_entry = {"path": str(wt2), "cwd": str(wt2), "harness": "claude", "sid": "sid-repaired"}

    def panes_after_repair():
        ab._write_json_0600(ab._revive_file(), {"server": 100, "agents": {"mc-60000077": repaired_entry}})
        return [pane_list[0]]

    monkeypatch.setattr(ab, "panes", panes_after_repair)
    ab.scan_worktrees(str(wt1))
    repaired_after = json.loads(ab._revive_file().read_text())["agents"]
    assert repaired_after["mc-60000077"] == repaired_entry
    assert repaired_after["mc-60000001"]["sid"] == "sid-fresh"

    # Moving a session from enclosing wt_nested_parent into in-scope wt_nested_target does not keep the stale parent entry,
    # even when the pane runs a shared command (`node`) that `_live` does not attribute to an agent in wt_nested_target.
    ab._write_json_0600(ab._revive_file(), {
        "server": 100,
        "agents": {
            "mc-60000010": {"path": str(wt_nested_parent), "cwd": str(wt_nested_parent), "harness": "claude", "sid": "sid-p"},
            "mc-60000011": {"path": str(wt_nested_parent), "cwd": str(wt_nested_parent), "harness": "codex", "sid": "sid-p2"},
        },
    })
    monkeypatch.setattr(ab, "_live", lambda ps, pm, recs: {
        p["session"]: {"path": ab._owner_of(p["cwd"], pm), "cwd": p["cwd"], "harness": "claude", "sid": "sid-fresh"}
        for p in ps if p["cmd"] == "claude" and ab._owner_of(p["cwd"], pm)
    })
    monkeypatch.setattr(ab, "panes", lambda: [
        {"handle": "%10", "session": "mc-60000010", "cwd": str(wt_nested_target), "at": now,
         "cmd": "claude", "title": "✳ Claude Code", "created": str(now - 60), "pid": "710"},
        {"handle": "%11", "session": "mc-60000011", "cwd": str(wt_nested_target), "at": now,
         "cmd": "node", "title": "node", "created": str(now - 60), "pid": "711"},
    ])
    ab.scan_worktrees(str(wt_nested_target))
    moved_after = json.loads(ab._revive_file().read_text())["agents"]
    assert moved_after == {
        "mc-60000010": {"path": str(wt_nested_target), "cwd": str(wt_nested_target), "harness": "claude", "sid": "sid-fresh"},
    }

    # Under explicit GIT_DIR / GIT_WORK_TREE (and GIT_DIR alone, which exercises the git_roots() fallback),
    # a live out-of-scope main checkout (including subdirectories) stays preserved while a nested checkout is pruned.
    env_pm = ab._path_map([str(repo), str(wt1)])
    other_sub = other_repo / "src"
    other_sub.mkdir(exist_ok=True)
    monkeypatch.setenv("GIT_DIR", str(other_repo / ".git"))
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    assert ab._revive_entry_live(
        "mc-60000016",
        {"path": str(other_repo), "cwd": str(other_repo), "harness": "claude"},
        {"mc-60000016": [{"handle": "%16", "session": "mc-60000016", "cwd": str(other_sub), "cmd": "claude", "title": "✳ Claude Code"}]},
        env_pm,
        set(),
    )
    monkeypatch.setenv("GIT_WORK_TREE", str(other_repo))
    assert ab._revive_entry_live(
        "mc-60000016",
        {"path": str(other_repo), "cwd": str(other_repo), "harness": "claude"},
        {"mc-60000016": [{"handle": "%16", "session": "mc-60000016", "cwd": str(other_sub), "cmd": "claude", "title": "✳ Claude Code"}]},
        env_pm,
        set(),
    )
    monkeypatch.setenv("GIT_DIR", str(wt2_nested / ".git"))
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    assert not ab._revive_entry_live(
        "mc-60000017",
        {"path": str(wt2), "cwd": str(wt2), "harness": "claude"},
        {"mc-60000017": [{"handle": "%17", "session": "mc-60000017", "cwd": str(wt2_nested / "src"), "cmd": "claude", "title": "✳ Claude Code"}]},
        env_pm,
        set(),
    )
    monkeypatch.setenv("GIT_WORK_TREE", str(wt2_nested))
    assert not ab._revive_entry_live(
        "mc-60000017",
        {"path": str(wt2), "cwd": str(wt2), "harness": "claude"},
        {"mc-60000017": [{"handle": "%17", "session": "mc-60000017", "cwd": str(wt2_nested / "src"), "cmd": "claude", "title": "✳ Claude Code"}]},
        env_pm,
        set(),
    )


def test_decisions_cache_invalidation_isolation_and_thread_safety(gl_home, monkeypatch):
    import decisions

    monkeypatch.setattr(decisions, "STATE", gl_home)
    decisions.clear_cache()
    assert decisions.load() == []

    p = gl_home / "decisions.jsonl"
    p.write_text(json.dumps({"key": "k1", "choice": 0, "ts": 100}) + "\n")
    first = decisions.load()
    assert len(first) == 1 and first[0]["key"] == "k1"
    # Mutating returned dicts must not poison cache
    first[0]["key"] = "mutated"
    assert decisions.load()[0]["key"] == "k1"

    # File update invalidates cache automatically
    p.write_text(
        json.dumps({"key": "k1", "choice": 0, "ts": 100}) + "\n"
        + json.dumps({"key": "k2", "choice": 1, "ts": 200}) + "\n"
    )
    second = decisions.load()
    assert [r["key"] for r in second] == ["k1", "k2"]

    # Concurrent reads stay thread-safe
    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(lambda _: decisions.load(), range(18)))
    assert all(len(r) == 2 for r in results)


def test_greenlight_caches_parallel_list_projects_gitlab_mr_details_and_batch_git(gl_home, tmp_path, monkeypatch):
    import greenlight

    greenlight.clear_caches()
    # 1) stat-keyed verifications() & signoffs() invalidation
    vf = gl_home / "verify.json"
    vf.write_text(json.dumps({"p#1": {"verdict": "pass"}}))
    assert greenlight.verifications()["p#1"]["verdict"] == "pass"
    vf.write_text(json.dumps({"p#1": {"verdict": "fail"}, "p#2": {"verdict": "pass"}}))
    assert greenlight.verifications()["p#1"]["verdict"] == "fail"

    sf = gl_home / "signoffs.json"
    sf.write_text(json.dumps({"s1": {"ok": True}}))
    assert greenlight.signoffs()["s1"]["ok"] is True
    sf.write_text(json.dumps({"s1": {"ok": False}, "s2": {"ok": True}}))
    assert greenlight.signoffs()["s1"]["ok"] is False

    # 2) scan_clock_id memoized
    c1 = greenlight.scan_clock_id()
    c2 = greenlight.scan_clock_id()
    assert c1 == c2 and isinstance(c1, str) and len(c1) > 0

    # 3) parallel list_projects deterministic order
    def _fake_gl_all(url):
        proj = url.split("projects/")[1].split("/")[0]
        return [{"iid": 1, "source_branch": proj}]

    monkeypatch.setattr(greenlight, "gl_all", _fake_gl_all)
    pairs = [("gitlab", "org/b"), ("gitlab", "org/a"), ("gitlab", "org/c")]
    open_by_branch, _closes, _milestones, by_iid, errs = greenlight.list_projects(pairs)
    assert errs == {}
    assert ("org/a", 1) in by_iid and ("org/b", 1) in by_iid and ("org/c", 1) in by_iid
    assert open_by_branch[("org/a", "org%2Fa")] == 1

    # 4) GitLab mr_details deduplicates pipelines/{id}/jobs (4 calls, not 5, on failed pipeline)
    api_calls: list[str] = []

    def _fake_gl(url):
        api_calls.append(url)
        if url.endswith("/merge_requests/5"):
            return {"iid": 5, "state": "opened", "sha": "abc", "head_pipeline": {"id": 77, "status": "failed"}}
        if url.endswith("/approvals"):
            return {"approved_by": [], "approvals_left": 1}
        return {}

    def _fake_gl_all_det(url):
        api_calls.append(url)
        if "/pipelines/77/jobs" in url:
            return [{"id": 10, "name": "lint", "stage": "test", "status": "failed", "web_url": "u", "allow_failure": False}]
        return []

    monkeypatch.setattr(greenlight, "gl", _fake_gl)
    monkeypatch.setattr(greenlight, "gl_all", _fake_gl_all_det)
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda _p: {"stages": [{"done": "check=lint"}]})
    det = greenlight.mr_details("org/app", 5)
    assert len(det["_failed_jobs"]) == 1 and det["_failed_jobs"][0]["id"] == 10
    assert len(det["_checks"]) == 1 and det["_checks"][0]["name"] == "lint"
    assert not any("scope[]=failed" in u for u in api_calls)

    # 5) Batched repo branch info matches unbatched lookup_branch / upstream_gone
    origin = _init_repo(tmp_path / "origin")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "checkout", "-q", "-b", "feat/batched")
    _git(clone, "push", "-q", "-u", "origin", "feat/batched")
    _git(clone, "checkout", "-q", "-b", "feat/gone")
    _git(clone, "push", "-q", "-u", "origin", "feat/gone")
    _git(clone, "push", "-q", "origin", "--delete", "feat/gone")
    _git(clone, "fetch", "-q", "--prune", "origin")

    r_batched = {"repo_id": "r1", "path": str(clone), "branch": "feat/batched", "_base_branch": "main"}
    r_gone = {"repo_id": "r1", "path": str(clone), "branch": "feat/gone", "_base_branch": "main"}
    batch = greenlight._batch_repo_branch_info([r_batched, r_gone])
    greenlight._SCAN_BRANCH_INFO.by_repo = batch
    try:
        assert greenlight.lookup_branch(r_batched) == ("feat/batched", True)
        assert greenlight.upstream_gone(r_batched) is False
        assert greenlight.upstream_gone(r_gone) is True
    finally:
        greenlight._SCAN_BRANCH_INFO.by_repo = None


def test_orchestrate_live_worktree_uses_targeted_show_fast_path(gl_home, monkeypatch):
    import orchestrate

    calls: list[tuple[str, ...]] = []

    def _fake_orca(*args):
        calls.append(args)
        if args[:2] == ("worktree", "show"):
            return {"worktree": {"id": "w1", "path": "/w/a", "agents": [{"state": "done", "agentType": "claude"}]}}
        raise AssertionError(f"unexpected full-fleet call: {args}")

    monkeypatch.setattr(orchestrate.greenlight, "orca", _fake_orca)
    wt = orchestrate.live_worktree({"id": "w1", "path": "/w/a"})
    assert wt is not None and wt["agents"][0]["agentType"] == "claude"
    assert calls == [("worktree", "show", "--worktree", "id:w1")]

    # Fallback to worktree ps when show omits agents or raises
    calls.clear()

    def _fallback_orca(*args):
        calls.append(args)
        if args[:2] == ("worktree", "show"):
            return {"worktree": {"id": "w1", "path": "/w/a"}}  # no agents key -> fall back
        if args[:2] == ("worktree", "ps"):
            return {"worktrees": [{"worktreeId": "w1", "id": "w1", "path": "/w/a", "agents": [{"state": "working"}]}]}
        return {}

    monkeypatch.setattr(orchestrate.greenlight, "orca", _fallback_orca)
    wt2 = orchestrate.live_worktree({"id": "w1", "path": "/w/a"})
    assert wt2 is not None and wt2["agents"][0]["state"] == "working"
    assert calls[0][:2] == ("worktree", "show") and calls[1][:2] == ("worktree", "ps")


def test_cleanup_skips_main_only_repos_and_caches_turn_ms_and_gh_me(gl_home, tmp_path, monkeypatch):
    import cleanup

    cleanup.clear_caches()
    # 1) _turn_ms stat-keyed cache invalidation
    tr = tmp_path / "sess.jsonl"
    tr.write_text(json.dumps({"timestamp": "2026-12-01T00:00:10Z"}) + "\n")
    t1 = cleanup._turn_ms(tr)
    assert cleanup._turn_ms(tr) == t1
    tr.write_text(
        json.dumps({"timestamp": "2026-12-01T00:00:10Z"}) + "\n"
        + json.dumps({"timestamp": "2026-12-01T00:01:10Z"}) + "\n"
    )
    t2 = cleanup._turn_ms(tr)
    assert t2 == t1 + 60_000

    # 2) scan() skips Repo() for repos with only main worktree & skips repo list when all roots present
    repo_calls: list[str] = []
    orca_cmds: list[tuple[str, ...]] = []
    wt1 = tmp_path / "wt1"
    wt1.mkdir()

    def _fake_orca(*args):
        orca_cmds.append(args[:2])
        if args[:2] == ("worktree", "list"):
            return {"worktrees": [
                {"id": "m1", "repoId": "r1", "path": str(tmp_path / "r1"), "isMainWorktree": True, "branch": "main"},
                {"id": "m2", "repoId": "r2", "path": str(tmp_path / "r2"), "isMainWorktree": True, "branch": "main"},
                {"id": "w1", "repoId": "r1", "path": str(wt1), "isMainWorktree": False, "branch": "feat"},
            ]}
        if args[:2] == ("terminal", "list"):
            return {"terminals": []}
        raise AssertionError(f"unexpected orca call: {args}")

    real_repo_cls = cleanup.Repo
    monkeypatch.setattr(cleanup, "orca", _fake_orca)
    monkeypatch.setattr(cleanup, "Repo", lambda path: repo_calls.append(path) or mock.MagicMock(path=path, error=None))
    monkeypatch.setattr(cleanup, "git", lambda *_a, **_kw: "deadbeef")
    monkeypatch.setattr(cleanup, "evaluate", lambda w, _r, _b: ("keep", "main") if w.get("isMainWorktree") else ("keep", "open"))

    rows = cleanup.scan()
    assert len(rows) == 3
    assert repo_calls == [str(tmp_path / "r1")]  # r2 had no non-main worktrees -> skipped!
    assert ("repo", "list") not in orca_cmds

    # 3) Thread-safe Repo._gh_me lookup issues `gh api user` only once across threads
    gh_user_calls = 0
    gh_lock = threading.Lock()

    def _fake_run(cmd, **_kw):
        nonlocal gh_user_calls
        if cmd[:3] == ["gh", "api", "user"]:
            with gh_lock:
                gh_user_calls += 1
            time.sleep(0.02)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"login": "me"}), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps([
            {"number": 1, "state": "OPEN", "headRefOid": "abc", "headRefName": "b",
             "author": {"login": "me"}, "latestReviews": [], "mergedAt": None, "baseRefName": "main"},
        ]), "")

    monkeypatch.setattr(cleanup, "run", _fake_run)
    r = real_repo_cls.__new__(real_repo_cls)
    r.host, r.project = "github.com", "o/r"
    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(lambda _: r.mrs("b"), range(4)))
    assert gh_user_calls == 1


def test_session_reaper_skips_lsof_when_idle_and_proc_index_parity(gl_home, tmp_path, monkeypatch):
    import ade_basement
    import session_reaper as sr

    ws = tmp_path / "ws"
    ws.mkdir()
    log_dir = gl_home / "pane-logs"
    log_dir.mkdir(parents=True)
    now_ms = 1_800_000_000_000.0
    now_s = int(now_ms / 1000)

    # Fresh active pane -> fails age check -> listening_pids() MUST NOT be called!
    (log_dir / "mc-11111111.jsonl").write_text(json.dumps({"ts": int(now_ms - 60_000), "d": "working\n"}) + "\n")
    pane = {
        "handle": "%1", "session": "mc-11111111", "cwd": str(ws), "title": "devbox",
        "at": now_s - 5, "cmd": "agy", "pid": 100, "attached": 0, "windows": 1, "panes": 1, "dead": 0, "created": now_s - 120,
    }
    procs = {
        100: {"ppid": 1, "sid": 100, "tty": "ttys001", "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
        101: {"ppid": 100, "sid": 100, "tty": "ttys001", "state": "Sl+", "comm": "agy", "argv": ["agy"]},
    }
    lsof_calls = 0

    def _fail_lsof():
        nonlocal lsof_calls
        lsof_calls += 1
        return set()

    monkeypatch.setattr(sr, "list_panes", lambda: [pane])
    monkeypatch.setattr(sr, "_workspace_paths", lambda _ps: [str(ws)])
    monkeypatch.setattr(sr, "read_procs", lambda: procs)
    monkeypatch.setattr(sr, "listening_pids", _fail_lsof)
    monkeypatch.setattr(sr, "_last_turn_ms", lambda _p: now_ms - 60_000)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: ">")

    rows = sr.scan(now_ms=now_ms, log_dir=log_dir)
    assert len(rows) == 1 and rows[0]["verdict"] == "keep"
    assert lsof_calls == 0

    # _LazyListeners calls listening_pids() at most once concurrently
    lazy = sr._LazyListeners()
    with ThreadPoolExecutor(max_workers=4) as ex:
        vals = list(ex.map(lambda _: lazy.get(), range(8)))
    assert lsof_calls == 1 and all(v == set() for v in vals)

    # _ProcIndex parity with unindexed helpers (including reparented peer & zombie)
    rich_procs = {
        100: {"ppid": 1, "sid": 100, "tty": "ttys009", "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
        101: {"ppid": 100, "sid": 100, "tty": "ttys009", "state": "Sl+", "comm": "agy", "argv": ["agy"]},
        102: {"ppid": 101, "sid": 100, "tty": "ttys009", "state": "Z", "comm": "sh", "argv": ["sh"]},
        999: {"ppid": 1, "sid": 100, "tty": "ttys009", "state": "S", "comm": "node", "argv": ["node", "srv.js"]},
        200: {"ppid": 1, "sid": 200, "tty": "ttys010", "state": "Ss", "comm": "zsh", "argv": ["zsh"]},
    }
    idx = sr._ProcIndex(rich_procs)
    assert sr._infer_agent_kind(100, rich_procs) == sr._infer_agent_kind(100, rich_procs, proc_idx=idx) == "agy"
    assert sr._is_bare_shell_only(200, rich_procs) == sr._is_bare_shell_only(200, rich_procs, proc_idx=idx) is True
    assert sr._is_bare_shell_only(100, rich_procs) == sr._is_bare_shell_only(100, rich_procs, proc_idx=idx) is False
    assert sr.has_background_tasks(100, "agy", procs=rich_procs, listeners=set()) == sr.has_background_tasks(
        100, "agy", procs=rich_procs, listeners=set(), proc_idx=idx
    )


def test_ci_intel_prefetch_outside_lock_and_cache_invalidation(gl_home, monkeypatch):
    import fcntl
    import ci_intel

    monkeypatch.setattr(ci_intel, "STATE", gl_home)
    monkeypatch.setattr(ci_intel, "LEDGER", gl_home / "ci_intel.json")
    monkeypatch.setattr(ci_intel, "LOGS", gl_home / "ci_intel" / "logs")
    ci_intel.clear_caches()

    # Verify lock is NOT held during network fetch callbacks!
    lock_free_during_fetch: list[bool] = []
    threads_seen: set[int] = set()

    def _run(cmd, timeout=60, tries=2):
        threads_seen.add(threading.get_ident())
        lock_file = gl_home / ".ci_intel.lock"
        if lock_file.exists():
            with open(lock_file, "w") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_free_during_fetch.append(True)
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except BlockingIOError:
                    lock_free_during_fetch.append(False)
        else:
            lock_free_during_fetch.append(True)
        time.sleep(0.02)
        return "ERROR: OOMKilled\n"

    rows = [
        {"id": f"w{i}", "name": f"w{i}", "branch": f"b{i}", "project": "o/r", "forge": "gitlab",
         "next": {"step": "ci_green", "owner": "agent"},
         "mr": {"sha": f"{i:012d}", "pipeline": "failed",
                "failed_jobs": [{"id": 100 + i, "name": "test", "stage": "test", "url": f"u{i}"}]}}
        for i in range(4)
    ]
    res = ci_intel.phase(rows, run=_run)
    assert res["fetched"] == 4
    assert lock_free_during_fetch and all(lock_free_during_fetch)

    # overridden() invalidates cache when decisions.jsonl changes
    df = gl_home / "decisions.jsonl"
    assert ci_intel.overridden("@ci-outage:abc", now=1000) is False
    df.write_text(json.dumps({"key": "@ci-outage:abc", "answered": 950, "choice": 1}) + "\n")
    assert ci_intel.overridden("@ci-outage:abc", now=1000) is True


def test_host_metrics_conflict_radar_lifestage_local_gates_harness_dwim(gl_home, tmp_path, monkeypatch):
    import conflict_radar
    import dwim
    import harness
    import harness_limits
    import host_metrics
    import lifestage
    import local_gates

    # 1) host_metrics thread-safe cache & threshold invalidation
    host_metrics.clear_cache()
    cfg = gl_home / "config.json"
    cfg.write_text(json.dumps({"host_metrics": {"cpu_warn_pct": 77.0}}))
    assert host_metrics.load_thresholds()["cpu_warn_pct"] == 77.0
    cfg.write_text(json.dumps({"host_metrics": {"cpu_warn_pct": 66.0}}))
    assert host_metrics.load_thresholds()["cpu_warn_pct"] == 66.0
    monkeypatch.setattr(host_metrics, "_collect_cpu", lambda s, n, t: {"pct": 10.0, "load1": 0.5, "cores": 4, "level": "ok"})
    monkeypatch.setattr(host_metrics, "_collect_mem_swap", lambda s, t: ({"used_gb": 4.0, "total_gb": 16.0, "pct": 25.0, "level": "ok"}, None))
    monkeypatch.setattr(host_metrics, "_collect_disk", lambda p, t: {"pct": 50.0, "free_gb": 100.0, "level": "ok"})
    with ThreadPoolExecutor(max_workers=4) as ex:
        samples = list(ex.map(lambda _: host_metrics.collect(), range(8)))
    assert all(s["level"] == "ok" for s in samples)

    # 2) conflict_radar caches base_ref per (repo_key, target)
    repo = _init_repo(tmp_path / "cr-repo")
    wt1 = tmp_path / "cr-wt1"
    wt2 = tmp_path / "cr-wt2"
    _git(repo, "worktree", "add", "-q", "-b", "f1", str(wt1))
    _git(repo, "worktree", "add", "-q", "-b", "f2", str(wt2))
    (wt1 / "a.txt").write_text("from f1\n")
    (wt2 / "a.txt").write_text("from f2\n")
    base_calls = 0

    def _counting_base_ref(p, mr):
        nonlocal base_calls
        base_calls += 1
        return "main"

    monkeypatch.setattr(conflict_radar.ws_state, "base_ref", _counting_base_ref)
    cr_rows = [
        {"id": "1", "name": "f1", "repo_id": "r1", "branch": "f1", "path": str(wt1), "next": {"owner": "agent", "step": "ci_green"}, "mr": {"iid": 1, "target_branch": "main"}},
        {"id": "2", "name": "f2", "repo_id": "r1", "branch": "f2", "path": str(wt2), "next": {"owner": "agent", "step": "ci_green"}, "mr": {"iid": 2, "target_branch": "main"}},
    ]
    found = conflict_radar.radar(cr_rows)
    assert "1" in found and "2" in found
    assert base_calls == 1  # cached across sibling worktrees!

    # 3) lifestage.worktree_tree & local_gates.tracked_tree clean fast path vs dirty fallback
    clean_repo = _init_repo(tmp_path / "clean-repo")
    head_tree = _git(clean_repo, "rev-parse", "HEAD^{tree}")
    assert lifestage.worktree_tree(clean_repo) == head_tree
    assert local_gates.tracked_tree(clean_repo) == head_tree
    (clean_repo / "a.txt").write_text("dirty\n")
    assert lifestage.worktree_tree(clean_repo) != head_tree
    assert local_gates.tracked_tree(clean_repo) != head_tree

    # 4) harness_limits & harness stat-keyed cache invalidation
    harness.clear_caches()
    harness_limits.record_limit("claude", now=1000.0)
    assert harness_limits.is_capped("claude", now=1050.0) == "cooldown"
    harness_limits.clear_limit("claude")
    assert harness_limits.is_capped("claude", now=1050.0) is None
    codex_dir = tmp_path / "codex-home"
    codex_dir.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    (codex_dir / "models_cache.json").write_text(json.dumps({"models": [{"slug": "m1"}]}))
    assert [m["slug"] for m in harness._codex_cache()] == ["m1"]
    (codex_dir / "models_cache.json").write_text(json.dumps({"models": [{"slug": "m1"}, {"slug": "m2"}]}))
    assert [m["slug"] for m in harness._codex_cache()] == ["m1", "m2"]

    # 5) dwim lazy pool + single snapshot() across multi-action apply()
    snap_calls = 0
    goals = {"id1": "First", "id2": "Second"}

    def _snap():
        nonlocal snap_calls
        snap_calls += 1
        return {"pucks": [
            {"name": "w1", "path": "/p1", "mr": {"ref": "#1"}},
            {"name": "w2", "path": "/p2", "mr": {"ref": "#2"}},
        ]}

    fake_dash = types.SimpleNamespace(
        live_agents=lambda: {
            "id1": ({"worktreeId": "id1", "displayName": "w1", "path": "/p1", "comment": goals["id1"]}, {}),
            "id2": ({"worktreeId": "id2", "displayName": "w2", "path": "/p2", "comment": goals["id2"]}, {}),
        },
        snapshot=_snap,
        run=mock.Mock(return_value={"ok": True}),
    )
    import sys
    import greenlight

    monkeypatch.setitem(sys.modules, "dash", fake_dash)
    monkeypatch.setattr(dwim, "STATE", gl_home)
    monkeypatch.setattr(dwim, "DWIM", gl_home / "dwim")
    monkeypatch.setattr(greenlight, "orca", lambda *a, **_kw: {})
    out = dwim.apply({
        "text": "hold w1 and w2",
        "actions": [
            {"verb": "hold", "ws": "w1", "path": "/p1", "ref": "#1"},
            {"verb": "hold", "ws": "w2", "path": "/p2", "ref": "#2"},
        ],
    })
    assert out["ok"] and len(out["done"]) == 2
    assert snap_calls == 1


def test_review_regressions_nested_worktree_trust_prompts_and_batch_mock(gl_home, tmp_path, monkeypatch):
    import ade_basement
    import cleanup
    import greenlight
    import orchestrate
    import trust

    # 1) Nested worktree inside parent checkout: parent's terminals/busy check MUST NOT hijack nested pane
    parent = _init_repo(tmp_path / "parent-repo")
    nested = parent / "nested-wt"
    _git(parent, "worktree", "add", "-q", "-b", "feat/nested", str(nested))
    now_s = int(time.time())
    monkeypatch.setattr(ade_basement, "saved", lambda: [str(parent)])
    monkeypatch.setattr(ade_basement, "panes", lambda: [
        {"handle": "%9", "session": "mc-99999999", "cwd": str(nested), "at": now_s, "cmd": "zsh", "pid": 900, "title": "zsh"},
    ])
    assert ade_basement.terminals(worktree=str(parent)) == []
    assert len(ade_basement.terminals(worktree=str(nested))) == 1
    assert orchestrate._terminals_for({"path": str(parent)}) == []
    busy, shells = cleanup.busy_terminals()  # cleanup's busy check: the nested pane is the nested worktree's, never its parent's
    assert {os.path.realpath(x) for x in busy} == {os.path.realpath(str(nested))}
    assert {os.path.realpath(x) for x in shells} == {os.path.realpath(str(nested))}

    # 2) Playbook prompt edit invalidates lifecycle_doc() cache & untrusted repo is NEVER cached
    pb_repo = _init_repo(tmp_path / "pb-repo")
    gl_dir = pb_repo / ".greenlight"
    pdir = gl_dir / "prompts"
    pdir.mkdir(parents=True)
    (gl_dir / "lifecycle.md").write_text("# pb\n\n1. `ci_green` — CI.\n2. `merge` — Merge.\n\n## Rules\n\nRepo rule.\n")
    (pdir / "review.md").write_text("Original prompt.\n")
    proj = "acme/pb-repo"
    greenlight.clear_caches()
    greenlight.UNTRUSTED.clear()
    greenlight.REPO_MAIN[proj] = (time.time(), str(pb_repo))
    trust.allow(str(pb_repo))
    try:
        doc1 = greenlight.lifecycle_doc(proj)
        assert doc1["source"] == "repo" and doc1["rules"] == "Repo rule."
        # Modify a prompt file (lifecycle.md untouched!) -> trust fails & cache MUST invalidate
        (pdir / "review.md").write_text("Tampered prompt!\n")
        doc2 = greenlight.lifecycle_doc(proj)
        assert doc2["source"] != "repo" and len(greenlight.UNTRUSTED) == 1
        # Calling again while untrusted must NOT cache the fallback doc
        doc3 = greenlight.lifecycle_doc(proj)
        assert doc3["source"] != "repo"
        greenlight.UNTRUSTED.clear()
        doc4 = greenlight.lifecycle_doc(proj)
        assert doc4["source"] != "repo" and len(greenlight.UNTRUSTED) == 1
    finally:
        greenlight.UNTRUSTED.clear()
        greenlight.REPO_MAIN.pop(proj, None)
        greenlight.clear_caches()

    # 3) _batch_repo_branch_info reads a real repo's branches in one batch (feat/nested has no upstream, so it isn't gone)
    info = greenlight._batch_repo_branch_info([{"repo_id": "r1", "path": str(parent)}])
    upstreams, gone = info["r1"]
    assert upstreams == {} and gone.get("feat/nested") is False


def test_lifecycle_cache_sees_trust_revoke_and_origin_change(gl_home, tmp_path, monkeypatch):
    """#482 review: the lifecycle cache keyed a trust file nobody writes, and not origin; a revoke or a new remote served stale."""
    import greenlight
    import trust

    repo = _init_repo(tmp_path / "rv-repo")
    (repo / ".greenlight").mkdir()
    (repo / ".greenlight" / "lifecycle.md").write_text("# pb\n\n1. `ci_green` — CI.\n2. `merge` — Merge.\n\n## Rules\n\nRepo rule.\n")
    _git(repo, "remote", "add", "origin", "https://github.com/acme/rv-repo.git")
    proj = "acme/rv-repo"
    greenlight.clear_caches()
    greenlight.UNTRUSTED.clear()
    greenlight.REPO_IDS.clear()
    greenlight.REPO_MAIN[proj] = (time.time(), str(repo))
    trust.allow(str(repo))
    try:
        assert greenlight.lifecycle_doc(proj)["source"] == "repo"
        key1 = greenlight._lifecycle_cache_key(proj)
        # A new origin is a new key once _base_id re-asks git (its TTL; cleared here)
        _git(repo, "remote", "set-url", "origin", "https://github.com/other/rv-fork.git")
        greenlight.REPO_IDS.clear()
        assert greenlight._lifecycle_cache_key(proj) != key1
        # Revoking the playbook (only trust.STORE changes) must stop serving the cached repo lifecycle
        assert greenlight.lifecycle_doc(proj)["source"] == "repo"
        trust.revoke(str(repo))
        assert greenlight.lifecycle_doc(proj)["source"] != "repo"
    finally:
        greenlight.UNTRUSTED.clear()
        greenlight.REPO_MAIN.pop(proj, None)
        greenlight.REPO_IDS.clear()
        greenlight.clear_caches()


def test_full_scan_inputs_bounds_git_and_tmux_subprocesses(gl_home, tmp_path, monkeypatch):
    """Full greenlight._scan_inputs() reuses per-repo worktree listings and shares one tmux observation + batched env lookup."""
    import secrets
    import shutil

    import ade_basement as ab
    import ade_common
    import greenlight

    if not shutil.which("tmux"):
        return

    (gl_home / "imported.json").write_text("{}")
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))

    repo1 = _init_repo(tmp_path / "repo1").resolve()
    _git(repo1, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    wts1 = [repo1]
    for i in range(1, 9):
        w = (tmp_path / f"wt-{i:02d}").resolve()
        _git(repo1, "worktree", "add", "-qb", f"feat/w-{i:02d}", str(w))
        wts1.append(w)
    detached = (tmp_path / "wt-detached").resolve()
    _git(repo1, "worktree", "add", "-q", "--detach", str(detached))
    wts1.append(detached)
    _git(repo1, "worktree", "add", "-qb", "agent-hidden", str(repo1 / ".claude/worktrees/agent-1"))

    # Second repo with no remotes at all
    repo2 = _init_repo(tmp_path / "repo2-noremote").resolve()
    wt2 = (tmp_path / "wt2-a").resolve()
    _git(repo2, "worktree", "add", "-qb", "feat/noremote", str(wt2))
    all_wts = [*wts1, repo2, wt2]

    sock = f"gl-scan-perf-{os.getpid()}-{secrets.token_hex(4)}"
    monkeypatch.setattr(ab, "TMUX_SOCKET", sock)
    monkeypatch.setattr(ab, "saved", lambda: [str(repo1), str(repo2)])
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})

    try:
        # Start realistic mc-<8hex> sessions covering subscription, unset-dir default login, cross-harness mismatch, and plain
        for idx, w in enumerate(all_wts):
            sess = f"mc-{idx + 1:08x}"
            cmd = ["tmux", "-f", "/dev/null", "-u", "-L", sock, "new-session", "-d", "-s", sess, "-c", str(w)]
            if idx == 0:
                cmd += ["-e", "GREENLIGHT_SUBSCRIPTION=work", "-e", "CLAUDE_CONFIG_DIR=/tmp/c-work",
                        "sh", "-c", "printf '\\033]2;⠋ Claude Code\\007'; exec sleep 120"]
            elif idx == 1:
                cmd += ["-e", "GREENLIGHT_SUBSCRIPTION=work",
                        "sh", "-c", "printf '\\033]2;⠋ Claude Code\\007'; exec sleep 120"]
            elif idx == 2:
                # Launched as codex under personal, now running Claude -> must NOT report personal subscription for claude
                cmd += ["-e", "GREENLIGHT_SUBSCRIPTION=personal", "-e", "CODEX_HOME=/tmp/cx-personal",
                        "sh", "-c", "printf '\\033]2;⠋ Claude Code\\007'; exec sleep 120"]
            elif idx == 3:
                cmd += ["sh", "-c", "exec sleep 120"]
            else:
                cmd += ["sh", "-c", "printf '\\033]2;⠋ Claude Code\\007'; exec sleep 120"]
            subprocess.run(cmd, check=True, capture_output=True)
        # Session 1 uses default-dir login via -r CLAUDE_CONFIG_DIR (removed in session env)
        subprocess.run(["tmux", "-f", "/dev/null", "-u", "-L", sock, "set-environment", "-r", "-t", "=mc-00000002", "CLAUDE_CONFIG_DIR"],
                       check=True, capture_output=True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            ready = sum(1 for p in ab.panes() if "Claude Code" in (p.get("title") or ""))
            if ready == len(all_wts) - 1:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("timed out waiting for tmux pane titles")

        calls: list[list[str]] = []
        orig_run = subprocess.run

        def track_run(cmd, *a, **kw):
            argv = list(cmd) if isinstance(cmd, list | tuple) else [str(cmd)]
            calls.append(argv)
            return orig_run(cmd, *a, **kw)

        with mock.patch.object(subprocess, "run", side_effect=track_run):
            wts, projects, terms_by_wt = greenlight._scan_inputs()

        # 1. Exact git metadata equivalence with ade_common.git_info
        by_path = {w["path"]: w for w in wts}
        assert set(by_path) == {str(p) for p in all_wts}
        for p in all_wts:
            expected = ade_common.git_info(str(p))
            got = {k: by_path[str(p)][k] for k in expected}
            assert got == expected, f"mismatch for {p}: {got} != {expected}"
        assert projects == {str(repo1): ("github", "acme/widgets")}

        # 2. Exact terminal + subscription equivalence
        by_sess = {t["session"]: t for ts in terms_by_wt.values() for t in ts}
        assert len(by_sess) == len(all_wts)
        assert by_sess["mc-00000001"].get("subscription") == "work"
        assert by_sess["mc-00000002"].get("subscription") == "work"
        assert by_sess["mc-00000003"].get("subscription") is None
        assert by_sess["mc-00000004"].get("subscription") is None
        for idx in range(4, len(all_wts)):
            assert by_sess[f"mc-{idx + 1:08x}"].get("subscription") is None

        # 3. Bounded subprocess counts (no per-worktree git_info storm, no 2nd list-panes, no serial show-environment)
        git_calls = [c for c in calls if Path(str(c[0])).name == "git"]
        tmux_calls = [c for c in calls if Path(str(c[0])).name == "tmux"]
        list_panes_calls = [c for c in tmux_calls if "list-panes" in c]
        non_capture_tmux = [c for c in tmux_calls if "capture-pane" not in c]
        assert len(git_calls) <= 10, f"too many git calls ({len(git_calls)}): {git_calls}"
        assert len(list_panes_calls) == 1, f"expected 1 tmux list-panes, got {len(list_panes_calls)}"
        assert len(non_capture_tmux) <= 2, f"expected <=2 non-capture tmux calls, got {len(non_capture_tmux)}: {non_capture_tmux}"
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def test_full_scan_edge_cases_match_git_info(gl_home, tmp_path, monkeypatch):
    """Edge cases (unborn branch, bare repo + linked worktree, fork gh-resolved + submodule, worktreeConfig) match git_info."""
    import ade_basement as ab
    import ade_common

    (gl_home / "imported.json").write_text("{}")
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})

    # 1. Unborn branch (fresh git init with no commits)
    unborn = (tmp_path / "unborn").resolve()
    unborn.mkdir()
    _git(unborn, "init", "-q", "-b", "main")
    _git(unborn, "remote", "add", "upstream", "https://github.com/acme/unborn.git")

    # 2. Bare repo with linked worktree
    bare = (tmp_path / "bare-host" / ".bare").resolve()
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True, capture_output=True)
    seed = _init_repo(tmp_path / "seed").resolve()
    _git(seed, "push", "-q", str(bare), "main:main")
    bare_wt = (tmp_path / "bare-host" / "wt-main").resolve()
    _git(bare, "worktree", "add", "-q", str(bare_wt), "main")
    _git(bare, "remote", "add", "origin", "https://github.com/acme/bareproj.git")

    # 3. Repo with fork gh-resolved=base + submodule + linked worktree
    fork = _init_repo(tmp_path / "fork").resolve()
    _git(fork, "remote", "add", "origin", "https://github.com/me/app.git")
    _git(fork, "remote", "add", "upstream", "https://github.com/org/app.git")
    _git(fork, "config", "remote.upstream.gh-resolved", "base")
    sub_src = _init_repo(tmp_path / "sub-src").resolve()
    _git(fork, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "submod")
    _git(fork, "commit", "-q", "-m", "add sub")
    fork_wt = (tmp_path / "fork-wt").resolve()
    _git(fork, "worktree", "add", "-qb", "feat/fork", str(fork_wt))

    # 4. Repo with extensions.worktreeConfig=true and per-worktree remote override
    wtc = _init_repo(tmp_path / "wtc").resolve()
    _git(wtc, "remote", "add", "origin", "https://github.com/acme/main-wtc.git")
    _git(wtc, "config", "core.repositoryformatversion", "1")
    _git(wtc, "config", "extensions.worktreeConfig", "true")
    wtc_linked = (tmp_path / "wtc-linked").resolve()
    _git(wtc, "worktree", "add", "-qb", "feat/wtc", str(wtc_linked))
    _git(wtc_linked, "config", "--worktree",
         "url.https://github.com/acme/override-wtc.git.insteadOf", "https://github.com/acme/main-wtc.git")

    monkeypatch.setattr(ab, "saved", lambda: [str(unborn), str(bare), str(fork), str(wtc)])
    monkeypatch.setattr(ab, "panes", lambda: [
        {"handle": "%1", "session": "mc-11111111", "cwd": str(fork / "submod"), "at": int(time.time()),
         "cmd": "zsh", "pid": 1, "title": "zsh"},
    ])
    wts = ab.worktrees()
    by_path = {w["path"]: w for w in wts}
    submod_git = fork / ".git" / "modules" / "submod"
    for check in (unborn, bare, bare_wt, fork, fork_wt, submod_git, wtc, wtc_linked):
        expected = ade_common.git_info(str(check))
        got = {k: by_path[str(check)][k] for k in expected}
        assert got == expected, f"edge-case mismatch for {check}: {got} != {expected}"
    assert by_path[str(wtc_linked)]["projectId"] == "git:github.com/acme/override-wtc"
    assert by_path[str(wtc)]["projectId"] == "git:github.com/acme/main-wtc"
    assert by_path[str(fork_wt)]["projectId"] == "git:github.com/org/app"


def test_scoped_scan_and_terminals_skip_unrelated_repo_remotes(gl_home, tmp_path, monkeypatch):
    """Scoped scans and terminals(paths=None) defer remote resolution so unrelated malformed repos never crash or waste git calls."""
    import ade_basement as ab

    (gl_home / "imported.json").write_text("{}")
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    monkeypatch.setattr(ab, "revive", lambda: None)
    monkeypatch.setattr(ab, "panes", list)
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})

    good = _init_repo(tmp_path / "good").resolve()
    _git(good, "remote", "add", "origin", "https://github.com/acme/good.git")
    good_wt = (tmp_path / "good-wt").resolve()
    _git(good, "worktree", "add", "-qb", "feat/good", str(good_wt))

    broken = _init_repo(tmp_path / "broken").resolve()
    _git(broken, "remote", "add", "origin", "https://[broken/repo.git")
    broken_wt = (tmp_path / "broken-wt").resolve()
    _git(broken, "worktree", "add", "-qb", "feat/broken", str(broken_wt))

    monkeypatch.setattr(ab, "saved", lambda: [str(good), str(broken)])

    git_calls: list[tuple[str, tuple[str, ...]]] = []
    real_git = ab.git

    def track_git(repo, *args):
        git_calls.append((str(repo), args))
        return real_git(repo, *args)

    with (
        mock.patch.object(ab, "git", side_effect=track_git),
        mock.patch.object(ab, "_shared_remote_config", wraps=ab._shared_remote_config) as m_shared,
    ):
        wts, terms = ab.scan_worktrees(str(good_wt))
    assert terms == []
    assert {w["path"]: w["projectId"] for w in wts} == {
        str(good): "git:github.com/acme/good",
        str(good_wt): "git:github.com/acme/good",
    }
    assert m_shared.call_count == 1
    assert not any(
        repo == str(broken) and args and args[0] in ("config", "remote")
        for repo, args in git_calls
    ), f"unrelated repo touched config/remote: {git_calls}"

    # terminals(paths=None) also skips all config/remote calls on saved repos
    git_calls.clear()
    with mock.patch.object(ab, "git", side_effect=track_git):
        assert ab.terminals() == []
    assert not any(args and args[0] in ("config", "remote") for _, args in git_calls)


def test_batch_session_subscriptions_fallback_and_edge_cases(gl_home, tmp_path, monkeypatch):
    """Batched session subscription lookup resists multiline/marker spoofing, falls back cleanly, and skips non-directory harnesses."""
    import secrets
    import shutil

    import ade_basement as ab

    # Non-directory harnesses (agy, None) and non-launched sessions make zero tmux calls
    with mock.patch.object(ab, "tmux", side_effect=AssertionError("must not call tmux")) as m_tmux:
        res = ab._batch_session_subscriptions([("mc-11111111", "agy"), ("mc-11111111", None), ("tab-1", "claude")])
        assert res == {("mc-11111111", "agy"): None, ("mc-11111111", None): None, ("tab-1", "claude"): None}
        assert ab.session_subscription("mc-11111111", "agy") is None
        m_tmux.assert_not_called()

    # Fallback when tmux batch raises or returns unrecognized/malformed output
    with (
        mock.patch.object(ab, "tmux", side_effect=ab.TargetGone("no such session")),
        mock.patch.object(ab, "session_subscription", side_effect=lambda s, k: "work" if s == "mc-aaaaaaaa" else None),
    ):
        res = ab._batch_session_subscriptions([("mc-aaaaaaaa", "claude"), ("mc-bbbbbbbb", "codex")])
        assert res == {("mc-aaaaaaaa", "claude"): "work", ("mc-bbbbbbbb", "codex"): None}
    with (
        mock.patch.object(ab, "tmux", return_value="GREENLIGHT_SUBSCRIPTION=work\n"),
        mock.patch.object(ab, "session_subscription", return_value="fallback") as m_sub,
    ):
        assert ab._batch_session_subscriptions([("mc-aaaaaaaa", "claude")]) == {("mc-aaaaaaaa", "claude"): "fallback"}
        m_sub.assert_called_once_with("mc-aaaaaaaa", "claude")

    # Malformed shell-escaped blocks fail closed to None
    for bad, stop in (
        ("unset ;\n", None),
        ("unset FOO;extra\n", None),
        ("BAD_NO_QUOTES=1;\n", None),
        ('UNTERM="abc', None),
        ('A="1"; export B;\n', None),
        ('A="1"; export A;extra\n', None),
        ('A="1"; export A;\n', "__NEXT__"),
    ):
        assert ab._parse_shell_env_block(bad, 0, stop)[0] is None
    assert ab._parse_shell_env_block('A="1"; export A;', 0, None)[0] == {"A": "1"}

    if not shutil.which("tmux"):
        return

    sock = f"gl-subbatch-{os.getpid()}-{secrets.token_hex(4)}"
    monkeypatch.setattr(ab, "TMUX_SOCKET", sock)
    try:
        subprocess.run([
            "tmux", "-f", "/dev/null", "-u", "-L", sock, "new-session", "-d", "-s", "mc-11111111",
            "-e", "GREENLIGHT_SUBSCRIPTION=work",
            "-e", 'CLAUDE_CONFIG_DIR=/tmp/c "1" \\tail\\',
            "-e", 'ZZ_MULTI=ok\nGREENLIGHT_SUBSCRIPTION="spoof"; export GREENLIGHT_SUBSCRIPTION;\nunset CLAUDE_CONFIG_DIR;\nend',
            "-e", "ZZ_UNI=ok\u2028GREENLIGHT_SUBSCRIPTION=uni",
            "exec sleep 60",
        ], check=True, capture_output=True)
        subprocess.run([
            "tmux", "-f", "/dev/null", "-u", "-L", sock, "new-session", "-d", "-s", "mc-22222222",
            "-e", "GREENLIGHT_SUBSCRIPTION=personal",
            "exec sleep 60",
        ], check=True, capture_output=True)
        subprocess.run(["tmux", "-f", "/dev/null", "-u", "-L", sock, "set-environment", "-r", "-t", "=mc-22222222", "CODEX_HOME"],
                       check=True, capture_output=True)
        # Session with NO subscription, only adversarial multiline / Unicode-linebreak / quote-escaping env vars
        subprocess.run([
            "tmux", "-f", "/dev/null", "-u", "-L", sock, "new-session", "-d", "-s", "mc-33333333",
            "-e", 'UNRELATED=hi\nGREENLIGHT_SUBSCRIPTION=spoof\nCLAUDE_CONFIG_DIR=/tmp/spoof\nGREENLIGHT_SUBSCRIPTION="spoof"; export GREENLIGHT_SUBSCRIPTION;\nCLAUDE_CONFIG_DIR="/tmp/spoof"; export CLAUDE_CONFIG_DIR;\nend',
            "-e", "UNI=hi\u2028GREENLIGHT_SUBSCRIPTION=spoof\u2028CLAUDE_CONFIG_DIR=/tmp/spoof",
            "exec sleep 60",
        ], check=True, capture_output=True)
        # Session with CR inside GREENLIGHT_SUBSCRIPTION (tmux escapes \r as literal backslash+r; must NOT unescape to valid "foorbar")
        subprocess.run([
            "tmux", "-f", "/dev/null", "-u", "-L", sock, "new-session", "-d", "-s", "mc-44444444",
            "-e", "GREENLIGHT_SUBSCRIPTION=foo\rbar",
            "-e", "CLAUDE_CONFIG_DIR=/tmp/c4",
            "exec sleep 60",
        ], check=True, capture_output=True)

        # Live batch succeeds in one call, resists all multiline/Unicode/CR spoofing, and honors -r CODEX_HOME
        with (
            mock.patch.object(ab, "tmux", wraps=ab.tmux) as m_tmux,
            mock.patch.object(ab, "session_subscription", wraps=ab.session_subscription) as m_sub,
        ):
            res = ab._batch_session_subscriptions([
                ("mc-11111111", "claude"), ("mc-11111111", "codex"),
                ("mc-22222222", "codex"), ("mc-33333333", "claude"), ("mc-44444444", "claude"),
            ])
        assert m_tmux.call_count == 1
        m_sub.assert_not_called()
        assert res == {
            ("mc-11111111", "claude"): "work",
            ("mc-11111111", "codex"): None,
            ("mc-22222222", "codex"): "personal",
            ("mc-33333333", "claude"): None,
            ("mc-44444444", "claude"): None,
        }
        # Include a vanished session alongside a live session: batch fails and falls back per-session cleanly
        res = ab._batch_session_subscriptions([("mc-11111111", "claude"), ("mc-deadbeef", "claude")])
        assert res == {("mc-11111111", "claude"): "work", ("mc-deadbeef", "claude"): None}
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def test_git_info_combines_rev_parse_and_handles_edge_cases(tmp_path, monkeypatch):
    """ade_common.git_info combines --git-common-dir and --git-dir into one rev-parse call and handles non-git/empty paths."""
    import ade_common

    repo = _init_repo(tmp_path / "r").resolve()
    _git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    wt = (tmp_path / "wt").resolve()
    _git(repo, "worktree", "add", "-qb", "feat/a", str(wt))
    nongit = (tmp_path / "plain").resolve()
    nongit.mkdir()

    assert ade_common.git_info("") == {
        "path": "", "branch": "", "isMainWorktree": False, "repoId": "", "repo": "", "projectId": "",
    }

    with mock.patch.object(ade_common, "git", wraps=ade_common.git) as g:
        info = ade_common.git_info(str(wt))
        assert info == {
            "path": str(wt), "branch": "refs/heads/feat/a", "isMainWorktree": False,
            "repoId": str(repo), "repo": "r", "projectId": "git:github.com/acme/widgets",
        }
        assert g.call_count == 3, f"expected 3 git calls, got {g.call_count}: {g.call_args_list}"

    with mock.patch.object(ade_common, "git", wraps=ade_common.git) as g:
        assert ade_common.git_info(str(nongit))["repoId"] == ""
        assert g.call_count == 1

    # Fallback when rev-parse output does not split into 2 lines (e.g. mocked single-value git)
    real_git = ade_common.git

    def weird_revparse(p, *args):
        if args == ("rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir"):
            return "a\nb\nc"
        return real_git(p, *args)

    with mock.patch.object(ade_common, "git", side_effect=weird_revparse):
        assert ade_common.git_info(str(wt))["branch"] == "refs/heads/feat/a"

    # Full _scan_inputs() falls back to ade_basement.terminals() when an orca fake omits "terminals"
    import ade_basement as ab
    import greenlight

    fake_wt = {"id": str(wt), "worktreeId": str(wt), "path": str(wt), "repoId": str(repo),
               "projectId": "git:github.com/acme/widgets", "branch": "refs/heads/feat/a"}
    with (
        mock.patch.object(greenlight, "orca", return_value={"worktrees": [fake_wt]}),
        mock.patch.object(ab, "terminals", return_value=[{"worktreeId": str(wt), "handle": "%7"}]) as m_terms,
    ):
        wts_fb, _, terms_fb = greenlight._scan_inputs()
        assert len(wts_fb) == 1 and terms_fb[str(wt)][0]["handle"] == "%7"
        m_terms.assert_called_once_with(paths=[str(wt)])
