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
    bins._CONF_CACHE.clear()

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

        # Same-size atomic replacement invalidates via st_ino.
        tmp_cfg = gl / "config.tmp"
        tmp_cfg.write_text(json.dumps({"bins": {"tmux": "/opt/bin/tmux-v3", "git": "/opt/bin/git"}}))
        os.replace(tmp_cfg, cfg)
        assert bins.configured("tmux") == "/opt/bin/tmux-v3"
        assert parses == 3

        # Invalid JSON returns None and recovers cleanly once fixed.
        cfg.write_text("{not valid json")
        assert bins.configured("tmux") is None
        cfg.write_text(json.dumps({"bins": {"tmux": "/opt/bin/tmux-v4"}}))
        assert bins.configured("tmux") == "/opt/bin/tmux-v4"

        # Switching GREENLIGHT_HOME isolates caches per path.
        gl2 = tmp_path / "gl2"
        gl2.mkdir()
        (gl2 / "config.json").write_text(json.dumps({"bins": {"tmux": "/usr/local/tmux-2"}}))
        monkeypatch.setenv("GREENLIGHT_HOME", str(gl2))
        assert bins.configured("tmux") == "/usr/local/tmux-2"
        monkeypatch.setenv("GREENLIGHT_HOME", str(gl))
        assert bins.configured("tmux") == "/opt/bin/tmux-v4"

        # Symlink retargeting invalidates cache cleanly.
        target_a = tmp_path / "cfg_a.json"
        target_b = tmp_path / "cfg_b.json"
        target_a.write_text(json.dumps({"bins": {"tmux": "/opt/bin/sym-a"}}))
        target_b.write_text(json.dumps({"bins": {"tmux": "/opt/bin/sym-b"}}))
        cfg.unlink()
        cfg.symlink_to(target_a)
        assert bins.configured("tmux") == "/opt/bin/sym-a"
        cfg.unlink()
        cfg.symlink_to(target_b)
        assert bins.configured("tmux") == "/opt/bin/sym-b"

        # Removing config.json clears the override cleanly.
        cfg.unlink()
        assert bins.configured("tmux") is None


def test_bins_configured_does_not_cache_transient_read_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bins

    gl = tmp_path / "gl"
    gl.mkdir()
    cfg = gl / "config.json"
    cfg.write_text(json.dumps({"bins": {"tmux": "/opt/bin/tmux"}}))
    monkeypatch.setenv("GREENLIGHT_HOME", str(gl))
    bins._CONF_CACHE.clear()

    orig_open = Path.open
    calls = 0

    class _FlakyFile:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __enter__(self) -> _FlakyFile:
            self._inner.__enter__()  # type: ignore[attr-defined]
            return self

        def __exit__(self, *exc: object) -> object:
            return self._inner.__exit__(*exc)  # type: ignore[attr-defined]

        def fileno(self) -> int:
            return int(self._inner.fileno())  # type: ignore[attr-defined]

        def read(self) -> bytes:
            raise OSError("transient read error")

    def flaky_open(self: Path, *args: object, **kwargs: object) -> object:
        nonlocal calls
        if self == cfg:
            calls += 1
            if calls == 1:
                return _FlakyFile(orig_open(self, *args, **kwargs))  # type: ignore[call-overload]
        return orig_open(self, *args, **kwargs)  # type: ignore[call-overload]

    with mock.patch.object(Path, "open", flaky_open):
        assert bins.configured("tmux") is None
        assert bins.configured("tmux") == "/opt/bin/tmux"


def test_parse_tmux_batch_and_scan_scope_edge_cases() -> None:
    import ade_basement

    chunk = ["%1", "%2"]
    prefix, suffix = "__GL_BATCH_deadbeef:", "__"

    # Valid batch with empty and multi-line payloads
    valid = f"{prefix}0{suffix}\nline a\nline b\n{prefix}1{suffix}\n{prefix}END{suffix}\n"
    assert ade_basement._parse_tmux_batch(valid, chunk, prefix, suffix) == {"%1": ["line a", "line b"], "%2": []}

    # Non-ASCII digit ("²".isdigit() is True in Python) and out-of-bounds index must not raise
    assert ade_basement._parse_tmux_batch(f"{prefix}0{suffix}\n{prefix}²{suffix}\n{prefix}END{suffix}\n", chunk, prefix, suffix) == {}
    assert ade_basement._parse_tmux_batch(f"{prefix}0{suffix}\n{prefix}99{suffix}\n{prefix}END{suffix}\n", chunk, prefix, suffix) == {}

    # Early-END spoofing inside pane 0 must be rejected rather than overwriting pane 1
    spoof_end = (
        f"{prefix}0{suffix}\npane0\n{prefix}1{suffix}\nSPOOFED\n{prefix}END{suffix}\n"
        f"{prefix}1{suffix}\nreal1\n{prefix}END{suffix}\n"
    )
    assert ade_basement._parse_tmux_batch(spoof_end, chunk, prefix, suffix) == {}

    # Duplicate marker spoofing without early END must also be rejected
    spoof_dup = f"{prefix}0{suffix}\n{prefix}1{suffix}\nfake\n{prefix}1{suffix}\nreal\n{prefix}END{suffix}\n"
    assert ade_basement._parse_tmux_batch(spoof_dup, chunk, prefix, suffix) == {}

    # Missing END or leading junk before marker 0 must be rejected
    assert ade_basement._parse_tmux_batch(f"{prefix}0{suffix}\na\n{prefix}1{suffix}\nb\n", chunk, prefix, suffix) == {}
    assert ade_basement._parse_tmux_batch(f"junk\n{prefix}0{suffix}\na\n{prefix}1{suffix}\nb\n{prefix}END{suffix}\n", chunk, prefix, suffix) == {}

    # _tmux_scan_scope restores ContextVars cleanly after an exception
    assert ade_basement._SCOPED_SCREENS.get() is None
    assert ade_basement._SCOPED_ENVS.get() is None
    with pytest.raises(RuntimeError, match="boom"), ade_basement._tmux_scan_scope({"%1": ["x"]}, {"s": {"A": "1"}}):
        assert ade_basement._SCOPED_SCREENS.get() == {"%1": ["x"]}
        assert ade_basement._SCOPED_ENVS.get() == {"s": {"A": "1"}}
        raise RuntimeError("boom")
    assert ade_basement._SCOPED_SCREENS.get() is None
    assert ade_basement._SCOPED_ENVS.get() is None


def test_parse_sh_session_env_rejects_malformed_and_handles_multiline() -> None:
    import ade_basement

    raw = (
        'unset CLAUDE_CONFIG_DIR;\n'
        'NOTES="line 1\nGREENLIGHT_SUBSCRIPTION=evil\nunset CODEX_HOME;\n\\"; export FAKE;\n"; export NOTES;\n'
        'GREENLIGHT_SUBSCRIPTION="work"; export GREENLIGHT_SUBSCRIPTION;\n'
        'QUOTED="a\\"b\\\\c\\`d\\$e"; export QUOTED;\n'
        'CTRL="foo\\rbar"; export CTRL;\n'
    )
    env = ade_basement._parse_sh_session_env(raw)
    assert env["CLAUDE_CONFIG_DIR"] == ""
    assert env["GREENLIGHT_SUBSCRIPTION"] == "work"
    assert "CODEX_HOME" not in env
    assert "FAKE" not in env
    assert env["QUOTED"] == 'a"b\\c`d$e'
    assert env["CTRL"] == "foo\\rbar"
    assert "GREENLIGHT_SUBSCRIPTION=evil" in env["NOTES"]

    with pytest.raises(ValueError):
        ade_basement._parse_sh_session_env("BROKEN=noquotes;\n")
    with pytest.raises(ValueError):
        ade_basement._parse_sh_session_env('A="x"; export B;\n')
    with pytest.raises(ValueError):
        ade_basement._parse_sh_session_env("unset BAD=NAME;\n")


def _compile_fake_claude(root: Path) -> Path:
    fake = root / "fakebin" / "claude"
    fake.parent.mkdir(parents=True, exist_ok=True)
    cc = shutil.which("cc")
    if cc:
        src = root / "fake_claude.c"
        src.write_text(
            "#include <stdio.h>\n"
            "#include <unistd.h>\n"
            "int main(int argc, char **argv){\n"
            "  if (argc > 1) { puts(argv[1]); fflush(stdout); }\n"
            "  sleep(120);\n"
            "  return 0;\n"
            "}\n"
        )
        subprocess.run([cc, "-o", str(fake), str(src)], check=True, capture_output=True)
        return fake
    pytest.skip("needs cc to spawn a fake claude binary")


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_ade_basement_batches_show_environment_and_capture_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ade_basement
    import greenlight
    from _gl import state_io

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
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
        # Pane 0 prints a real Claude permission prompt ("Do you want to proceed?") so screen capture drives state="waiting".
        # Pane 2 includes a multiline env var attempting to spoof GREENLIGHT_SUBSCRIPTION=personal and -CLAUDE_CONFIG_DIR.
        for i, (sess, wt) in enumerate(zip(sessions, wts, strict=True)):
            env_args = (
                ["-e", "GREENLIGHT_SUBSCRIPTION=work", "-e", f"CLAUDE_CONFIG_DIR={sub_a}"]
                if i < 3
                else ["-e", "GREENLIGHT_SUBSCRIPTION=personal", "-e", f"CLAUDE_CONFIG_DIR={sub_b}"]
                if i == 3
                else ["-e", "GREENLIGHT_SUBSCRIPTION=work"]
            )
            if i == 2:
                env_args.extend(["-e", "ZNOTES=first\nGREENLIGHT_SUBSCRIPTION=personal\n-CLAUDE_CONFIG_DIR"])
            msg = "Do you want to proceed?\n1. Yes\n2. No" if i == 0 else f"pane-output-{i}"
            subprocess.run(
                ["tmux", "-u", "-L", sock, "new-session", "-d", "-s", sess, "-c", str(wt), *env_args, str(fake_claude), msg],
                check=True,
            )
            if i == 4:
                subprocess.run(["tmux", "-u", "-L", sock, "set-environment", "-t", sess, "-r", "CLAUDE_CONFIG_DIR"], check=True)
        expected_text = ["Do you want to proceed?", *(f"pane-output-{i}" for i in range(1, 5))]
        deadline = time.monotonic() + 5.0
        ready = False
        while time.monotonic() < deadline:
            if all(
                want in subprocess.run(
                    ["tmux", "-u", "-L", sock, "capture-pane", "-p", "-t", f"={sess}:"],
                    capture_output=True, text=True,
                ).stdout
                for sess, want in zip(sessions, expected_text, strict=True)
            ):
                ready = True
                break
            time.sleep(0.05)
        assert ready, "timed out waiting for fake_claude panes to render expected output"

        recs = {str(wt): {"harness": "claude", "session": sess, "used": int(time.time() * 1000) - 3600_000}
                for wt, sess in zip(wts, sessions, strict=True)}
        (gl / "last_agent.json").write_text(json.dumps(recs))

        # Baseline individual expectations before counting batched run
        expected_subs = {s: ade_basement.session_subscription(s, "claude", strict=True) for s in sessions}
        assert expected_subs[sessions[0]] == "work"
        assert expected_subs[sessions[2]] == "work"  # multiline ZNOTES must not override subscription
        assert expected_subs[sessions[3]] == "personal"
        assert expected_subs[sessions[4]] == "work"  # -CLAUDE_CONFIG_DIR counts as present (default dir)

        tmux_cmds: list[list[str]] = []
        bins_parses = 0
        orig_run = subprocess.run
        orig_loads = json.loads

        def counted_run(cmd: object, *a: object, **kw: object) -> subprocess.CompletedProcess[object]:
            if isinstance(cmd, list | tuple) and cmd and Path(str(cmd[0])).name == "tmux":
                tmux_cmds.append([str(x) for x in cmd])
            return orig_run(cmd, *a, **kw)  # type: ignore[call-overload]

        def counted_bins_loads(s: object, *a: object, **kw: object) -> object:
            nonlocal bins_parses
            if sys._getframe(1).f_code.co_filename.endswith("bins.py"):
                bins_parses += 1
            return orig_loads(s, *a, **kw)  # type: ignore[arg-type]

        import bins
        bins._CONF_CACHE.clear()
        with mock.patch.object(subprocess, "run", side_effect=counted_run), \
             mock.patch.object(bins.json, "loads", new=counted_bins_loads):
            listing = ade_basement.display_listing()

        assert len(listing["worktrees"]) == 6  # main + 5 linked
        wt_by_path = {w["path"]: w for w in listing["worktrees"]}
        # Verify real agent detection & distinct captured screen states (pane 0 waiting vs panes 1..4 done)
        assert wt_by_path[str(wts[0])]["agents"][0]["agentType"] == "claude"
        assert wt_by_path[str(wts[0])]["agents"][0]["state"] == "waiting"
        for i in range(1, 5):
            assert wt_by_path[str(wts[i])]["agents"][0]["agentType"] == "claude"
            assert wt_by_path[str(wts[i])]["agents"][0]["state"] == "done"

        show_env_calls = sum(1 for c in tmux_cmds if "show-environment" in c)
        capture_calls = sum(1 for c in tmux_cmds if "capture-pane" in c)
        assert show_env_calls == 1, f"expected 1 batched show-environment call, got {show_env_calls}"
        assert capture_calls == 1, f"expected 1 batched capture-pane call, got {capture_calls}"
        assert bins_parses == 1, f"expected 1 bins config.json parse during display_listing, got {bins_parses}"

        # Standalone terminals() call also batches show-environment and returns exact subscriptions.
        tmux_cmds.clear()
        with mock.patch.object(subprocess, "run", side_effect=counted_run):
            terms = ade_basement.terminals(paths=[str(main_repo), *(str(w) for w in wts)])
        term_subs = {t["session"]: t.get("subscription") for t in terms if t.get("session") in expected_subs}
        assert term_subs == expected_subs
        assert sum(1 for c in tmux_cmds if "show-environment" in c) == 1

        # Direct _live() call also batches and matches expected subscriptions exactly.
        tmux_cmds.clear()
        ps = ade_basement.panes()
        pm = ade_basement._path_map([str(w) for w in wts])
        with mock.patch.object(subprocess, "run", side_effect=counted_run):
            live = ade_basement._live(ps, pm, recs)
        assert {s: live[s].get("subscription") for s in sessions} == expected_subs
        assert sum(1 for c in tmux_cmds if "show-environment" in c) == 1

        # _batch_screens falls back cleanly when one handle in a batch vanishes, preserving screens across chunks.
        handles = [p["handle"] for p in ps]
        with monkeypatch.context() as mp:
            mp.setattr(ade_basement, "_TMUX_BATCH_MAX", 2)
            batched = ade_basement._batch_screens([*handles[:2], "%99999", *handles[2:]])
            assert set(handles[:2]).issubset(batched)
            assert "%99999" not in batched

        # Multi-chunk _live() with a timeout on chunk 2 preserves chunk 1's subscriptions AND keeps non-`need` user tabs readable.
        user_tab_sess = "mc-usertab"
        subprocess.run(
            ["tmux", "-u", "-L", sock, "new-session", "-d", "-s", user_tab_sess, "-c", str(wts[0]), str(fake_claude), "user-tab"],
            check=True,
        )
        time.sleep(0.2)
        ps_all = ade_basement.panes()
        chunk_calls = 0

        def timeout_second_chunk(cmd: object, *a: object, **kw: object) -> subprocess.CompletedProcess[object]:
            nonlocal chunk_calls
            if isinstance(cmd, list | tuple) and "show-environment" in cmd:
                chunk_calls += 1
                if chunk_calls == 2:
                    raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=20)
            return orig_run(cmd, *a, **kw)  # type: ignore[call-overload]

        with monkeypatch.context() as mp:
            mp.setattr(ade_basement, "_TMUX_BATCH_MAX", 2)
            # Single default login so user_tab_sess (non-LAUNCHED_RE) does not need show-environment
            orig_cfg_text = cfg.read_text()
            cfg.write_text(json.dumps({"agents": ["claude"]}))
            mp.setitem(greenlight.CONFIG, "harnesses", {})
            state_io.clear_json_cache()
            try:
                with mock.patch.object(subprocess, "run", side_effect=timeout_second_chunk):
                    live_partial = ade_basement._live(ps_all, pm, recs)
            finally:
                cfg.write_text(orig_cfg_text)
                state_io.clear_json_cache()
            # Chunk 1 sessions resolved cleanly; chunk 2+ sessions marked unreadable; user_tab_sess stayed readable
            assert live_partial[user_tab_sess].get("unreadable") is not True
            assert live_partial[user_tab_sess]["harness"] == "claude"
            resolved_launched = [s for s in sessions if not live_partial[s].get("unreadable")]
            unreadable_launched = [s for s in sessions if live_partial[s].get("unreadable")]
            assert len(resolved_launched) == 2
            assert len(unreadable_launched) == 3

        # Mid-scan vanished session in _live() falls back cleanly so live sessions still resolve.
        ghost_pane = {"handle": "%999", "session": "mc-deadbeef", "cwd": str(wts[0]), "title": "", "at": "1", "cmd": "claude", "created": "1", "pid": "1"}
        live_with_ghost = ade_basement._live([*ps, ghost_pane], pm, recs)
        assert live_with_ghost["mc-deadbeef"].get("unreadable") is True
        for s in sessions:
            assert live_with_ghost[s].get("subscription") == expected_subs[s]
    finally:
        subprocess.run(["tmux", "-u", "-L", sock, "kill-server"], capture_output=True)


def _init_repo_with_remote(root: Path, name: str = "repo", *, ref_format: str | None = None) -> tuple[Path, Path, str]:
    remote = root / f"{name}-remote.git"
    main_repo = root / name
    init_cmd = ["git", "init", "--bare", "-q", "-b", "main"]
    if ref_format:
        init_cmd.append(f"--ref-format={ref_format}")
    subprocess.run([*init_cmd, str(remote)], check=True)
    clone_cmd = ["git", "clone", "-q"]
    if ref_format:
        clone_cmd.append(f"--ref-format={ref_format}")
    subprocess.run([*clone_cmd, str(remote), str(main_repo)], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "config", "user.name", "Test"], check=True)
    (main_repo / "f.txt").write_text("init\n")
    subprocess.run(["git", "-C", str(main_repo), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(main_repo), "push", "-q", "-u", "origin", "main"], check=True)
    head_sha = subprocess.run(
        ["git", "-C", str(main_repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    return remote, main_repo, head_sha


def test_trees_batches_git_upstream_sha_per_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dash
    from dash_rpc import trees as trees_mod

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path.resolve()
    gl = root / "gl"
    gl.mkdir()
    (gl / "imported.json").write_text("{}")
    (gl / "config.json").write_text(json.dumps({"agents": ["claude"]}))
    (gl / "autorun.json").write_text(json.dumps({"repo": {"ci": 0}}))

    _remote, main_repo, head_sha = _init_repo_with_remote(root)

    # Add an unrelated non-UTF-8 remote ref and a Unicode line-separator ref to ensure _repo_upstreams never crashes or mis-splits.
    subprocess.run(
        ["git", "-C", str(main_repo), "update-ref", "--stdin"],
        input=(
            b"create refs/remotes/origin/bad-x " + head_sha.encode() + b"\n"
            + f"create refs/heads/line\u2028sep {head_sha}\n".encode()
        ),
        check=True,
    )

    # APFS rejects non-UTF-8 filenames. Keep the invalid byte in Git's packed refs.
    subprocess.run(["git", "-C", str(main_repo), "pack-refs", "--all"], check=True)
    packed = main_repo / ".git" / "packed-refs"
    packed.write_bytes(packed.read_bytes().replace(b"refs/remotes/origin/bad-x", b"refs/remotes/origin/bad-\xff"))
    assert b"refs/remotes/origin/bad-\xff" in subprocess.check_output(["git", "-C", str(main_repo), "for-each-ref"])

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

    # Cold run: 1 batched for-each-ref call for all 6 worktrees (0 rev-parse @{u} calls)
    with mock.patch.object(subprocess, "run", side_effect=counted_run):
        result = trees_mod.trees(listings={"native": listing})

    by_path = {t["path"]: t for t in result}
    for wt, _branch, pushed in wts:
        if pushed:
            assert by_path[str(wt)].get("pushed") == head_sha
        else:
            assert by_path[str(wt)].get("pushed") is None

    for_each_calls = [c for c in git_cmds if "for-each-ref" in c]
    rev_parse_calls = [c for c in git_cmds if "rev-parse" in c and "@{u}" in c]
    assert len(for_each_calls) == 1, f"expected 1 for-each-ref call, got {for_each_calls}"
    assert len(rev_parse_calls) == 0, f"expected 0 rev-parse calls, got {rev_parse_calls}"

    # Warm run: 0 upstream git calls (all served from cache)
    git_cmds.clear()
    with mock.patch.object(subprocess, "run", side_effect=counted_run):
        result2 = trees_mod.trees(listings={"native": listing})
    by_path2 = {t["path"]: t for t in result2}
    for wt, _branch, pushed in wts:
        assert by_path2[str(wt)].get("pushed") == (head_sha if pushed else None)
    assert len([c for c in git_cmds if "rev-parse" in c and "@{u}" in c or "for-each-ref" in c]) == 0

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


def test_populate_pushed_shas_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dash_rpc import trees as trees_mod

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path.resolve()
    trees_mod._UPSTREAM_SHA_CACHE.clear()

    # 1. Singleton repo group uses rev-parse @{u} (not for-each-ref)
    _rem_s, repo_s, sha_s = _init_repo_with_remote(root, "single")
    git_cmds: list[list[str]] = []
    orig_run = subprocess.run

    def counted_run(cmd: object, *a: object, **kw: object) -> subprocess.CompletedProcess[object]:
        if isinstance(cmd, list | tuple) and cmd and Path(str(cmd[0])).name == "git":
            git_cmds.append([str(x) for x in cmd])
        return orig_run(cmd, *a, **kw)  # type: ignore[call-overload]

    item_s: dict[str, object] = {}
    with mock.patch.object(subprocess, "run", side_effect=counted_run):
        trees_mod._populate_pushed_shas([(item_s, str(repo_s))])
    assert item_s["pushed"] == sha_s
    assert any("rev-parse" in c for c in git_cmds)
    assert not any("for-each-ref" in c for c in git_cmds)

    # 2. Subdirectory of a repo and transiently unreadable HEAD must fall back cleanly and never poison cache
    sub = repo_s / "nested" / "dir"
    sub.mkdir(parents=True)
    item_sub: dict[str, object] = {}
    trees_mod._populate_pushed_shas([(item_sub, str(sub))])
    assert item_sub["pushed"] == sha_s
    assert trees_mod._git_upstream_sha(str(sub)) == sha_s

    if os.geteuid() != 0:
        head_file = repo_s / ".git" / "HEAD"
        trees_mod._UPSTREAM_SHA_CACHE.clear()
        head_file.chmod(0o000)
        try:
            item_unreadable: dict[str, object] = {}
            trees_mod._populate_pushed_shas([(item_unreadable, str(repo_s))])
            assert item_unreadable["pushed"] is None
        finally:
            head_file.chmod(0o644)
        item_recovered: dict[str, object] = {}
        trees_mod._populate_pushed_shas([(item_recovered, str(repo_s))])
        assert item_recovered["pushed"] == sha_s

    # 3. Conditional includeIf "onbranch:release/**" resolves each linked worktree's own upstream accurately
    _rem_c, repo_c, sha_c = _init_repo_with_remote(root, "cond")
    alt_rem = root / "cond-alt.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(alt_rem)], check=True)
    subprocess.run(["git", "-C", str(repo_c), "remote", "add", "alt", str(alt_rem)], check=True)
    wt_dev = root / "cond-dev"
    wt_rel = root / "cond-rel"
    subprocess.run(["git", "-C", str(repo_c), "worktree", "add", "-q", "-b", "feat/dev", str(wt_dev)], check=True)
    subprocess.run(["git", "-C", str(wt_dev), "push", "-q", "-u", "origin", "feat/dev"], check=True)
    subprocess.run(["git", "-C", str(repo_c), "worktree", "add", "-q", "-b", "release/1", str(wt_rel)], check=True)
    (wt_rel / "f.txt").write_text("release\n")
    subprocess.run(["git", "-C", str(wt_rel), "commit", "-q", "-am", "rel"], check=True)
    rel_sha = subprocess.run(["git", "-C", str(wt_rel), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(wt_rel), "push", "-q", "alt", "release/1"], check=True)
    subprocess.run(["git", "-C", str(wt_rel), "fetch", "-q", "alt"], check=True)
    inc_cfg = root / "rel-only.cfg"
    inc_cfg.write_text('[branch "release/1"]\n\tremote = alt\n\tmerge = refs/heads/release/1\n')
    with (repo_c / ".git" / "config").open("a") as fh:
        fh.write(f'\n[includeIf "onbranch:release/**"]\n\tpath = {inc_cfg}\n')

    trees_mod._UPSTREAM_SHA_CACHE.clear()
    it_dev, it_rel = {}, {}
    trees_mod._populate_pushed_shas([(it_dev, str(wt_dev)), (it_rel, str(wt_rel))])
    assert it_dev["pushed"] == sha_c
    assert it_rel["pushed"] == rel_sha

    # 4. extensions.worktreeConfig negative cache invalidates when config.worktree is created
    _rem_w, repo_w, sha_w = _init_repo_with_remote(root, "wtcfg")
    subprocess.run(["git", "-C", str(repo_w), "config", "extensions.worktreeConfig", "true"], check=True)
    wt_w1 = root / "wtcfg-1"
    wt_w2 = root / "wtcfg-2"
    subprocess.run(["git", "-C", str(repo_w), "worktree", "add", "-q", "-b", "w1", str(wt_w1)], check=True)
    subprocess.run(["git", "-C", str(repo_w), "worktree", "add", "-q", "-b", "w2", str(wt_w2)], check=True)
    subprocess.run(["git", "-C", str(wt_w1), "push", "-q", "-u", "origin", "w1"], check=True)
    # Push w2 to remote WITHOUT setting upstream in common config yet
    subprocess.run(["git", "-C", str(wt_w2), "push", "-q", "origin", "w2"], check=True)
    subprocess.run(["git", "-C", str(wt_w2), "fetch", "-q", "origin"], check=True)

    trees_mod._UPSTREAM_SHA_CACHE.clear()
    iw1, iw2 = {}, {}
    trees_mod._populate_pushed_shas([(iw1, str(wt_w1)), (iw2, str(wt_w2))])
    assert iw1["pushed"] == sha_w
    assert iw2["pushed"] is None  # negatively cached

    # Configure w2's upstream via --worktree (creates config.worktree without touching HEAD/common config)
    subprocess.run(["git", "-C", str(wt_w2), "config", "--worktree", "branch.w2.remote", "origin"], check=True)
    subprocess.run(["git", "-C", str(wt_w2), "config", "--worktree", "branch.w2.merge", "refs/heads/w2"], check=True)
    iw1b, iw2b = {}, {}
    trees_mod._populate_pushed_shas([(iw1b, str(wt_w1)), (iw2b, str(wt_w2))])
    assert iw1b["pushed"] == sha_w
    assert iw2b["pushed"] == sha_w

    # 5. _repo_upstreams failure and custom non-heads/remotes symref both fall back to _git_upstream_sha
    # Use wt_w1 and repo_w (neither has config.worktree) so both enter the batch group and invoke _repo_upstreams.
    trees_mod._UPSTREAM_SHA_CACHE.clear()
    with mock.patch.object(trees_mod, "_repo_upstreams", return_value=None) as mock_ru:
        f1, f2 = {}, {}
        trees_mod._populate_pushed_shas([(f1, str(wt_w1)), (f2, str(repo_w))])
        mock_ru.assert_called_once()
        assert f1["pushed"] == sha_w
        assert f2["pushed"] == sha_w

    trees_mod._UPSTREAM_SHA_CACHE.clear()
    with mock.patch.object(trees_mod, "_repo_upstreams", return_value=({}, {"refs/heads/w1": "refs/custom/w1"}, (), ())) as mock_ru2:
        c1, c2 = {}, {}
        trees_mod._populate_pushed_shas([(c1, str(wt_w1)), (c2, str(repo_w))])
        mock_ru2.assert_called_once()
        assert c1["pushed"] == sha_w
        assert c2["pushed"] is None

    # 5b. Mid-scan mutation (first-push race where symref exists with sha=None, or HEAD switch mid-read) must not poison cache
    trees_mod._UPSTREAM_SHA_CACHE.clear()
    with mock.patch.object(trees_mod, "_repo_upstreams", return_value=({}, {"refs/heads/w1": "refs/remotes/origin/w1"}, (), ())):
        r1, r2 = {}, {}
        trees_mod._populate_pushed_shas([(r1, str(wt_w1)), (r2, str(repo_w))])
        assert r1["pushed"] is None
        assert str(wt_w1) not in trees_mod._UPSTREAM_SHA_CACHE

    trees_mod._UPSTREAM_SHA_CACHE.clear()
    orig_ru = trees_mod._repo_upstreams

    def switch_head_mid_read(sample_ws: str, dirs: tuple[Path, Path] | None = None) -> tuple[dict[str, str], dict[str, str], tuple[Path, ...], tuple[object, ...]] | None:
        res = orig_ru(sample_ws, dirs)
        subprocess.run(["git", "-C", str(wt_w1), "checkout", "-q", "-b", "w1-switched"], check=True)
        return res

    with mock.patch.object(trees_mod, "_repo_upstreams", side_effect=switch_head_mid_read):
        s1, s2 = {}, {}
        trees_mod._populate_pushed_shas([(s1, str(wt_w1)), (s2, str(repo_w))])
        assert str(wt_w1) not in trees_mod._UPSTREAM_SHA_CACHE
    subprocess.run(["git", "-C", str(wt_w1), "checkout", "-q", "w1"], check=True)

    # 6. Git reftable repository works on cold start AND after pushing a new commit
    chk = subprocess.run(["git", "init", "-h"], capture_output=True, text=True)
    if "--ref-format" in (chk.stdout + chk.stderr):
        _rem_rt, repo_rt, sha_rt = _init_repo_with_remote(root, "reftable", ref_format="reftable")
        wt_rt = root / "rt-wt"
        subprocess.run(["git", "-C", str(repo_rt), "worktree", "add", "-q", "-b", "rt-feat", str(wt_rt)], check=True)
        subprocess.run(["git", "-C", str(wt_rt), "push", "-q", "-u", "origin", "rt-feat"], check=True)
        trees_mod._UPSTREAM_SHA_CACHE.clear()
        rt1, rt2 = {}, {}
        trees_mod._populate_pushed_shas([(rt1, str(repo_rt)), (rt2, str(wt_rt))])
        assert rt1["pushed"] == sha_rt
        assert rt2["pushed"] == sha_rt

        (wt_rt / "f.txt").write_text("rt-v2\n")
        subprocess.run(["git", "-C", str(wt_rt), "commit", "-q", "-am", "rt2"], check=True)
        subprocess.run(["git", "-C", str(wt_rt), "push", "-q"], check=True)
        sha_rt2 = subprocess.run(["git", "-C", str(wt_rt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        rt1b, rt2b = {}, {}
        trees_mod._populate_pushed_shas([(rt1b, str(repo_rt)), (rt2b, str(wt_rt))])
        assert rt2b["pushed"] == sha_rt2


def test_bins_and_doctor_import_path_python39_compat(tmp_path: Path) -> None:
    """scripts/bins.py is imported by diag.py/update.py/hook_setup.py/greenlight.py before Python 3.12 enforcement."""
    import ast
    import glob as _glob

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    for name in ("bins.py", "diag.py", "update.py", "hook_setup.py"):
        src = (scripts_dir / name).read_text(encoding="utf-8")
        # Python 3.9 grammar check in stdlib (catches match/case, except*, type aliases, etc.).
        tree = ast.parse(src, filename=name, feature_version=(3, 9))
        has_future_annotations = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )
        # Runtime isinstance/issubclass(..., A | B) fails on Python 3.9 even with future annotations (strict on bins.py).
        if name == "bins.py":
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in ("isinstance", "issubclass")
                    and len(node.args) >= 2
                ):
                    for sub in ast.walk(node.args[1]):
                        assert not (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)), (
                            f"{name}:{getattr(sub, 'lineno', '?')} uses PEP 604 '|' inside {node.func.id}()"
                        )
        if not has_future_annotations:
            # Without future annotations, PEP 604 `X | Y` in module/class AnnAssign or any function signature crashes at import on 3.9.
            def _collect_eval_anns(body: list[ast.stmt], *, in_scope: bool) -> list[ast.AST]:
                anns: list[ast.AST] = []
                for stmt in body:
                    if in_scope and isinstance(stmt, ast.AnnAssign):
                        anns.append(stmt.annotation)
                    elif isinstance(stmt, ast.ClassDef):
                        anns.extend(_collect_eval_anns(stmt.body, in_scope=True))
                    elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                        if stmt.returns is not None:
                            anns.append(stmt.returns)
                        anns.extend(
                            arg.annotation
                            for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs, stmt.args.vararg, stmt.args.kwarg)
                            if arg is not None and arg.annotation is not None
                        )
                        anns.extend(_collect_eval_anns(stmt.body, in_scope=False))
                    else:
                        for attr in ("body", "orelse", "finalbody"):
                            sub_body = getattr(stmt, attr, None)
                            if isinstance(sub_body, list):
                                anns.extend(_collect_eval_anns(sub_body, in_scope=in_scope))
                        for handler in getattr(stmt, "handlers", ()):
                            anns.extend(_collect_eval_anns(handler.body, in_scope=in_scope))
                return anns

            for ann in _collect_eval_anns(tree.body, in_scope=True):
                for sub in ast.walk(ann):
                    assert not (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)), (
                        f"{name}:{getattr(sub, 'lineno', '?')} uses PEP 604 '|' annotation without from __future__ import annotations"
                    )

    # Also exercise the real Python 3.9 interpreter when installed (e.g. uv python or macOS system python3.9).
    py39 = shutil.which("python3.9")
    if not py39:
        uv_matches = sorted(_glob.glob(os.path.expanduser("~/.local/share/uv/python/cpython-3.9*/bin/python3.9")))
        py39 = uv_matches[-1] if uv_matches else None
    if py39:
        gl = tmp_path / "gl39"
        gl.mkdir()
        (gl / "config.json").write_text(json.dumps({"bins": {"tmux": "/opt/bin/tmux"}}))
        env = {**os.environ, "GREENLIGHT_HOME": str(gl)}

        # bins.py imports and runs cleanly on Python 3.9
        r_bins = subprocess.run(
            [py39, "-c", f"import sys; sys.path.insert(0, {str(scripts_dir)!r}); import bins; assert bins.configured('tmux') == '/opt/bin/tmux'"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        assert r_bins.returncode == 0, r_bins.stderr

        # diag.py doctor --quick reports python ok:false (rc=1, clean stderr) rather than crashing with TypeError
        r_doc = subprocess.run(
            [py39, str(scripts_dir / "diag.py"), "doctor", "--quick"],
            capture_output=True, text=True, env=env, timeout=20,
        )
        assert r_doc.returncode == 1 and "Traceback" not in r_doc.stderr, r_doc.stderr
        doc = json.loads(r_doc.stdout)
        py_chk = next((c for c in doc.get("checks", []) if c.get("check") == "python"), None)
        assert py_chk is not None and py_chk.get("ok") is False, doc

        # update.py --help and hook_setup.py --help exit 0; greenlight.py --help prints Python 3.12 message
        for helper in ("update.py", "hook_setup.py"):
            r_help = subprocess.run([py39, str(scripts_dir / helper), "--help"], capture_output=True, text=True, env=env, timeout=15)
            assert r_help.returncode == 0, f"{helper}: {r_help.stderr}"
        r_gl = subprocess.run([py39, str(scripts_dir / "greenlight.py"), "--help"], capture_output=True, text=True, env=env, timeout=15)
        assert r_gl.returncode != 0
        assert "needs Python 3.12" in (r_gl.stderr + r_gl.stdout)
        assert "TypeError" not in (r_gl.stderr + r_gl.stdout)


def test_upstream_cache_invalidates_on_included_and_global_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative-cached 'no upstream' must invalidate when include.path or global/system git config sets branch.<name>.remote/merge."""
    from dash_rpc import trees as trees_mod

    root = tmp_path.resolve()
    global_cfg = root / "global.gitconfig"
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    trees_mod._UPSTREAM_SHA_CACHE.clear()
    trees_mod._GIT_SYS_CFG_CACHE.clear()

    _remote, main_repo, head_sha = _init_repo_with_remote(root, "inc")
    wt1 = root / "inc-wt1"
    wt2 = root / "inc-wt2"
    wt3 = root / "inc-wt3"
    for wt, br in ((wt1, "b-inc"), (wt2, "b-rel"), (wt3, "b-glob")):
        subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", br, str(wt)], check=True)
        # Push to remote WITHOUT -u so no upstream is configured yet.
        subprocess.run(["git", "-C", str(wt), "push", "-q", "origin", br], check=True)
        subprocess.run(["git", "-C", str(wt), "fetch", "-q", "origin"], check=True)

    # Declare absolute (existing empty) and relative (initially missing) include.path files in .git/config.
    abs_inc = root / "extra.gitconfig"
    abs_inc.write_text("# initially empty\n")
    rel_inc = main_repo / ".git" / "nested.gitconfig"
    with (main_repo / ".git" / "config").open("a") as fh:
        fh.write(f"\n[include]\n\tpath = {abs_inc}\n\tpath = nested.gitconfig\n")

    # Cold run: all 3 branches have no upstream (batched and negatively cached with include/global config paths in stamp).
    i1, i2, i3 = {}, {}, {}
    trees_mod._populate_pushed_shas([(i1, str(wt1)), (i2, str(wt2)), (i3, str(wt3))])
    assert i1["pushed"] is None and i2["pushed"] is None and i3["pushed"] is None

    # Warm run with no changes serves from cache with zero git calls.
    with mock.patch.object(subprocess, "run", side_effect=AssertionError("expected cache hit")):
        w1, w2, w3 = {}, {}, {}
        trees_mod._populate_pushed_shas([(w1, str(wt1)), (w2, str(wt2)), (w3, str(wt3))])
        assert w1["pushed"] is None and w2["pushed"] is None and w3["pushed"] is None

    # 1. Edit existing include.path file to configure b-inc's upstream -> invalidates immediately.
    abs_inc.write_text('[branch "b-inc"]\n\tremote = origin\n\tmerge = refs/heads/b-inc\n')
    a1, a2, a3 = {}, {}, {}
    trees_mod._populate_pushed_shas([(a1, str(wt1)), (a2, str(wt2)), (a3, str(wt3))])
    assert a1["pushed"] == head_sha
    assert a2["pushed"] is None
    assert a3["pushed"] is None

    # 2. Create previously-missing relative include.path file (with nested include) -> invalidates immediately.
    leaf_inc = root / "leaf.gitconfig"
    rel_inc.write_text(f"[include]\n\tpath = {leaf_inc}\n")
    b1, b2, b3 = {}, {}, {}
    trees_mod._populate_pushed_shas([(b1, str(wt1)), (b2, str(wt2)), (b3, str(wt3))])
    assert b2["pushed"] is None
    leaf_inc.write_text('[branch "b-rel"]\n\tremote = origin\n\tmerge = refs/heads/b-rel\n')
    c1, c2, c3 = {}, {}, {}
    trees_mod._populate_pushed_shas([(c1, str(wt1)), (c2, str(wt2)), (c3, str(wt3))])
    assert c1["pushed"] == head_sha
    assert c2["pushed"] == head_sha
    assert c3["pushed"] is None

    # 3. Single-worktree push (falls back to _git_upstream_sha) must not cache without includes and go stale on include edit.
    (wt1 / "f.txt").write_text("push-1\n")
    subprocess.run(["git", "-C", str(wt1), "commit", "-q", "-am", "p1"], check=True)
    subprocess.run(["git", "-C", str(wt1), "push", "-q"], check=True)
    sha_p1 = subprocess.run(["git", "-C", str(wt1), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    p1, p2, p3 = {}, {}, {}
    trees_mod._populate_pushed_shas([(p1, str(wt1)), (p2, str(wt2)), (p3, str(wt3))])
    assert p1["pushed"] == sha_p1
    # Repoint b-inc's upstream in the included file to main -> wt1 must reflect the new upstream immediately.
    abs_inc.write_text('[branch "b-inc"]\n\tremote = origin\n\tmerge = refs/heads/main\n')
    p1b, p2b, p3b = {}, {}, {}
    trees_mod._populate_pushed_shas([(p1b, str(wt1)), (p2b, str(wt2)), (p3b, str(wt3))])
    assert p1b["pushed"] == head_sha

    # 4. Create/update global git config to configure b-glob's upstream -> invalidates immediately.
    global_cfg.write_text('[branch "b-glob"]\n\tremote = origin\n\tmerge = refs/heads/b-glob\n')
    d1, d2, d3 = {}, {}, {}
    trees_mod._populate_pushed_shas([(d1, str(wt1)), (d2, str(wt2)), (d3, str(wt3))])
    assert d1["pushed"] == head_sha
    assert d2["pushed"] == head_sha
    assert d3["pushed"] == head_sha

    # 5. GIT_CONFIG_PARAMETERS disables cache cleanly rather than serving stale entries.
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'branch.b-glob.remote=nonexistent'")
    e3: dict[str, object] = {}
    trees_mod._populate_pushed_shas([(e3, str(wt3))])
    assert e3["pushed"] is None


def test_upstream_cache_default_global_xdg_system_prefix_and_include_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover default ~/.gitconfig, $XDG_CONFIG_HOME/git/config, GIT_CONFIG_SYSTEM, %(prefix)/, and include-discovery race."""
    from dash_rpc import trees as trees_mod

    root = tmp_path.resolve()
    fake_home = root / "home"
    fake_xdg = root / "xdg"
    fake_home.mkdir()
    fake_xdg.mkdir()
    sys_cfg = root / "system.gitconfig"

    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_xdg))
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(sys_cfg))
    trees_mod._UPSTREAM_SHA_CACHE.clear()
    trees_mod._GIT_SYS_CFG_CACHE.clear()

    _remote, main_repo, head_sha = _init_repo_with_remote(root, "defcfg")
    wt_home, wt_xdg, wt_sys = root / "wt-home", root / "wt-xdg", root / "wt-sys"
    for wt, br in ((wt_home, "b-home"), (wt_xdg, "b-xdg"), (wt_sys, "b-sys")):
        subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", br, str(wt)], check=True)
        subprocess.run(["git", "-C", str(wt), "push", "-q", "origin", br], check=True)
        subprocess.run(["git", "-C", str(wt), "fetch", "-q", "origin"], check=True)

    # Cold run: all 3 negatively cached; default ~/.gitconfig, XDG config, and GIT_CONFIG_SYSTEM are stamped.
    h1, x1, s1 = {}, {}, {}
    trees_mod._populate_pushed_shas([(h1, str(wt_home)), (x1, str(wt_xdg)), (s1, str(wt_sys))])
    assert h1["pushed"] is None and x1["pushed"] is None and s1["pushed"] is None

    # 1. Default ~/.gitconfig creation invalidates cache.
    (fake_home / ".gitconfig").write_text('[branch "b-home"]\n\tremote = origin\n\tmerge = refs/heads/b-home\n')
    h2, x2, s2 = {}, {}, {}
    trees_mod._populate_pushed_shas([(h2, str(wt_home)), (x2, str(wt_xdg)), (s2, str(wt_sys))])
    assert h2["pushed"] == head_sha and x2["pushed"] is None and s2["pushed"] is None

    # 2. Default $XDG_CONFIG_HOME/git/config creation invalidates cache.
    (fake_xdg / "git").mkdir(parents=True)
    (fake_xdg / "git" / "config").write_text('[branch "b-xdg"]\n\tremote = origin\n\tmerge = refs/heads/b-xdg\n')
    h3, x3, s3 = {}, {}, {}
    trees_mod._populate_pushed_shas([(h3, str(wt_home)), (x3, str(wt_xdg)), (s3, str(wt_sys))])
    assert h3["pushed"] == head_sha and x3["pushed"] == head_sha and s3["pushed"] is None

    # 3. GIT_CONFIG_SYSTEM creation invalidates cache.
    sys_cfg.write_text('[branch "b-sys"]\n\tremote = origin\n\tmerge = refs/heads/b-sys\n')
    h4, x4, s4 = {}, {}, {}
    trees_mod._populate_pushed_shas([(h4, str(wt_home)), (x4, str(wt_xdg)), (s4, str(wt_sys))])
    assert h4["pushed"] == head_sha and x4["pushed"] == head_sha and s4["pushed"] == head_sha

    # 4. %(prefix)/ include.path fails closed (returns None from _parse_config_extra_paths) rather than watching wrong path.
    raw_prefix = b"file:.git/config\x00include.path\n%(prefix)/etc/missing.cfg\x00"
    assert trees_mod._parse_config_extra_paths(raw_prefix, str(main_repo), set()) is None

    # 5. Discovery-to-stat race: included file A mutates to add nested include B between discovery and _stat_paths -> no stale cache.
    inc_a = root / "race-a.cfg"
    inc_b = root / "race-b.cfg"
    inc_a.write_text("# empty\n")
    with (main_repo / ".git" / "config").open("a") as fh:
        fh.write(f"\n[include]\n\tpath = {inc_a}\n")
    trees_mod._UPSTREAM_SHA_CACHE.clear()
    orig_stat_paths = trees_mod._stat_paths
    mutated = False

    def mutate_before_stat(paths: tuple[Path, ...], *, allow_devnull: bool = False) -> tuple[object, ...] | None:
        nonlocal mutated
        if not mutated and inc_a in paths:
            mutated = True
            inc_a.write_text(f"[include]\n\tpath = {inc_b}\n")
        return orig_stat_paths(paths, allow_devnull=allow_devnull)

    with mock.patch.object(trees_mod, "_stat_paths", side_effect=mutate_before_stat):
        res = trees_mod._repo_upstreams(str(wt_home))
    assert mutated and res is None

    # 6. `git var GIT_CONFIG_SYSTEM` discovery caches both rc=0 and older-git rc=129 (no per-hit spawns), not timeouts.
    monkeypatch.delenv("GIT_CONFIG_SYSTEM", raising=False)
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    trees_mod._GIT_SYS_CFG_CACHE.clear()
    calls = 0

    def fake_var_ok(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 0, "/opt/homebrew/etc/gitconfig\n", "")

    with mock.patch.object(subprocess, "run", side_effect=fake_var_ok):
        assert trees_mod._git_system_config_paths(str(main_repo)) == (Path("/opt/homebrew/etc/gitconfig"),)
        assert trees_mod._git_system_config_paths(str(main_repo)) == (Path("/opt/homebrew/etc/gitconfig"),)
    assert calls == 1

    trees_mod._GIT_SYS_CFG_CACHE.clear()
    calls = 0

    def fake_var_129(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 129, "", "usage: git var (-l | <variable>)\n")

    with mock.patch.object(subprocess, "run", side_effect=fake_var_129):
        assert trees_mod._git_system_config_paths(str(main_repo)) == (Path("/etc/gitconfig"),)
        assert trees_mod._git_system_config_paths(str(main_repo)) == (Path("/etc/gitconfig"),)
    assert calls == 1

    trees_mod._GIT_SYS_CFG_CACHE.clear()
    calls = 0

    def fake_var_timeout(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

    with mock.patch.object(subprocess, "run", side_effect=fake_var_timeout):
        assert trees_mod._git_system_config_paths(str(main_repo)) == (Path("/etc/gitconfig"),)
        assert trees_mod._git_system_config_paths(str(main_repo)) == (Path("/etc/gitconfig"),)
    assert calls == 2
