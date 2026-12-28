"""Worktrunk CLI contract used by native workspace creation and cleanup."""
import json
import shutil
import subprocess

import pytest

import worktrunk

LIST_FLAGS = [
    "--config-set", "list.json-schema=2",
    "--config-set", "list.full=false",
    "--config-set", "list.branches=false",
    "--config-set", "list.remotes=false",
    "list", "--format=json",
]


@pytest.fixture(autouse=True)
def no_host_wt(request, tmp_path, monkeypatch):
    """These tests pin the argv to a bare "wt": hide the host's own Worktrunk (~/.local/bin/wt) from bins.find."""
    if request.node.name == "test_real_worktrunk_end_to_end":
        return
    real = shutil.which
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    monkeypatch.setattr(worktrunk.bins, "DIRS", ())
    monkeypatch.setattr(worktrunk.bins.shutil, "which", lambda n, *a, **k: None if n == "wt" else real(n, *a, **k))

def test_create_resolves_worktrunk_path_from_json_stdout(monkeypatch):
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    calls = []

    def fake(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"branch": "fix/ui", "path": "/custom/ui"}), "")

    monkeypatch.setattr(worktrunk.subprocess, "run", fake)
    assert worktrunk.create("/repo", "fix/ui", "release") == "/custom/ui"
    assert calls == [
        ["wt", "-C", "/repo", "switch", "--create", "--no-cd", "--no-hooks", "--format=json", "fix/ui", "--base", "release"],
    ]


def test_a_worktrunk_too_old_for_the_options_says_so(monkeypatch):
    said = "error: unexpected argument '--no-hooks' found\n\n  tip: to pass '--no-hooks' as a value, use '-- --no-hooks'"
    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 2, "", said))
    with pytest.raises(RuntimeError, match=r"needs Worktrunk 0\.35 or newer.*brew upgrade worktrunk.*'--no-hooks' found$"):
        worktrunk.create("/repo", "fix/ui")


def test_a_hook_saying_unexpected_argument_is_not_blamed_on_old_worktrunk(monkeypatch):
    for said, after_checkout in (
        ("Preparing worktree (new branch 'fix/ui')\nHEAD is now at 1234567 init\nerror: unexpected argument '--foo' found\n", True),
        ("Preparing worktree (new branch 'fix/ui')\nerror: unexpected argument '--foo' found\n", False),
    ):
        monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, out=said, **k: subprocess.CompletedProcess(argv, 1, "", out))
        with pytest.raises(worktrunk._Failed) as e:
            worktrunk.create("/repo", "fix/ui")
        assert worktrunk.made_branch(e.value, "fix/ui")
        if after_checkout:
            assert "unexpected argument '--foo' found" in worktrunk.hook_said(e.value)
        else:
            assert worktrunk.made_despite_hook("/repo", "fix/ui", e.value) is None


def test_create_falls_back_to_items_when_stdout_lacks_path(monkeypatch):
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    for switch_stdout in ('{"branch":"fix/ui"}', ""):
        calls = []

        def fake(argv, stdout=switch_stdout, **kwargs):
            calls.append(argv)
            if "list" in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"schema": 2, "items": [
                    {"branch": "fix/ui", "worktree": {"path": "/custom/ui"}},
                    {"branch": "other"},
                ]}), "")
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        monkeypatch.setattr(worktrunk.subprocess, "run", fake)
        assert worktrunk.create("/repo", "fix/ui", "release") == "/custom/ui"
        assert calls == [
            ["wt", "-C", "/repo", "switch", "--create", "--no-cd", "--no-hooks", "--format=json", "fix/ui", "--base", "release"],
            ["wt", "-C", "/repo", *LIST_FLAGS],
        ]


def test_create_gives_a_slow_checkout_ten_minutes(monkeypatch):
    """With Worktrunk and with plain git: a big repo's files, or its Git LFS downloads, can need longer than 2."""
    seen = {}

    def fake(argv, **kwargs):
        if argv[0] == "wt" and no_wt:
            raise FileNotFoundError("wt")
        if "switch" in argv or "add" in argv:
            seen[argv[0].rsplit("/", 1)[-1]] = kwargs["timeout"]
            assert (kwargs["env"]["LANGUAGE"], kwargs["env"]["NO_COLOR"]) == ("en", "1")  # its messages are read
        return subprocess.CompletedProcess(argv, 0, json.dumps({"path": "/custom/ui"}), "")

    monkeypatch.setattr(worktrunk.subprocess, "run", fake)
    monkeypatch.setattr(worktrunk, "_git_wt_dest", lambda _repo, _branch: "/custom/ui")
    for no_wt in (False, True):
        assert worktrunk.create("/repo", "fix/ui") == "/custom/ui"
    assert seen == {"wt": 600, "git": 600}


def test_a_stopped_create_still_says_what_git_printed(monkeypatch):
    """subprocess keeps a timeout's output as bytes. It shows git had made the branch, so its name can be freed."""
    def fake(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 600, stderr=b"Preparing worktree (new branch 'fix/ui')\n")

    monkeypatch.setattr(worktrunk.subprocess, "run", fake)
    for call in (lambda: worktrunk.run("/repo", "switch"), lambda: worktrunk._git_worktree("/repo", "add")):
        with pytest.raises(RuntimeError, match="timed out") as e:
            call()
        assert worktrunk.made_branch(e.value, "fix/ui") and not worktrunk.made_branch(e.value, "fix")


def test_attach_uses_switch_without_create(monkeypatch):
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    calls = []

    def fake(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"branch": "fix/ui", "path": "/custom/ui"}), "")

    monkeypatch.setattr(worktrunk.subprocess, "run", fake)
    assert worktrunk.attach("/repo", "fix/ui") == "/custom/ui"
    assert calls == [
        ["wt", "-C", "/repo", "switch", "--no-cd", "--no-hooks", "--format=json", "fix/ui"],
    ]
    with pytest.raises(RuntimeError, match="invalid branch or base ref"):
        worktrunk.attach("/repo", "pr:12")


def test_remove_preserves_branch_and_waits(monkeypatch):
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    calls = []
    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: (calls.append(argv), subprocess.CompletedProcess(argv, 0, "", ""))[1])
    worktrunk.remove("/repo", "/worktrees/feature", force=True)
    assert calls == [["wt", "-C", "/repo", "remove", "--foreground", "--no-hooks", "--no-delete-branch", "--force", "--", "/worktrees/feature"]]


def test_missing_binary_and_bad_schema(monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError("wt")

    monkeypatch.setattr(worktrunk.subprocess, "run", missing)
    with pytest.raises(RuntimeError, match="not found on PATH or in.*bins\\.wt in config\\.json"):
        worktrunk.items("/repo")
    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "{}", ""))
    with pytest.raises(RuntimeError, match="schema 2"):
        worktrunk.items("/repo")


def test_worktrunk_env_override_and_error_paths(monkeypatch):
    calls = []
    monkeypatch.setenv("WORKTRUNK_BIN", "/custom/bin/wt")
    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: (calls.append(argv), subprocess.CompletedProcess(argv, 0, "", ""))[1])
    worktrunk.remove("/repo", "/worktrees/feature")
    assert calls == [["/custom/bin/wt", "-C", "/repo", "remove", "--foreground", "--no-hooks", "--no-delete-branch", "--", "/worktrees/feature"]]

    for err, says in ((FileNotFoundError, "Worktrunk not found at /custom/bin/wt"),
                      (PermissionError, r"Worktrunk at /custom/bin/wt can't run \(PermissionError\)")):
        monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, err=err, **kw: (_ for _ in ()).throw(err(argv[0])))
        with pytest.raises(RuntimeError, match=says):
            worktrunk.run("/repo", "list")

    monkeypatch.setenv("WORKTRUNK_BIN", "wt-nightly")
    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: (_ for _ in ()).throw(FileNotFoundError(argv[0])))
    with pytest.raises(RuntimeError, match="Worktrunk not found at wt-nightly"):
        worktrunk.run("/repo", "list")
    monkeypatch.setenv("WORKTRUNK_BIN", "/custom/bin/wt")

    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 1)))
    with pytest.raises(RuntimeError, match="wt list timed out"):
        worktrunk.run("/repo", "list")
    with pytest.raises(RuntimeError, match="wt timed out"):
        worktrunk.run("/repo")

    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "boom"))
    with pytest.raises(RuntimeError, match="wt list: boom"):
        worktrunk.run("/repo", "list")
    with pytest.raises(RuntimeError, match="wt list: boom"):
        worktrunk.items("/repo")
    with pytest.raises(RuntimeError, match="wt: boom"):
        worktrunk.run("/repo")

    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "not-json", ""))
    with pytest.raises(RuntimeError, match="invalid JSON"):
        worktrunk.items("/repo")

    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, json.dumps({"schema": 2, "items": []}), ""))
    with pytest.raises(RuntimeError, match="did not identify one worktree"):
        worktrunk.create("/repo", "feat")

    dup = json.dumps({"schema": 2, "items": [
        {"branch": "feat", "worktree": {"path": "/a"}},
        {"branch": "feat", "worktree": {"path": "/b"}},
    ]})
    monkeypatch.setattr(worktrunk.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, dup, ""))
    with pytest.raises(RuntimeError, match="did not identify one worktree"):
        worktrunk.create("/repo", "feat")


@pytest.mark.parametrize("bad_ref", [
    "",
    True,
    123,
    "-bad",
    "--base-flag",
    "@",
    "^",
    "-",
    "pr:12",
    "mr:5",
    "https://github.com/a/b/pull/1",
    "a..b",
    "bad branch",
    "bad\nbranch",
    "bad\x00branch",
])
def test_create_rejects_invalid_branch_and_base(bad_ref):
    with pytest.raises(RuntimeError, match="invalid branch or base ref"):
        worktrunk.create("/repo", bad_ref)
    with pytest.raises(RuntimeError, match="invalid branch or base ref"):
        worktrunk.create("/repo", "feat", bad_ref)


@pytest.mark.parametrize("bad_repo", ["", None, True, "-repo", "--config"])
def test_run_rejects_invalid_repo(bad_repo):
    with pytest.raises(RuntimeError, match="invalid repo path"):
        worktrunk.run(bad_repo, "list")


@pytest.mark.parametrize("bad_path", ["", None, True, "relative/path", "-dash", "--delete-branch"])
def test_remove_rejects_invalid_path(bad_path):
    with pytest.raises(RuntimeError, match="invalid worktree path"):
        worktrunk.remove("/repo", bad_path)


def test_real_worktrunk_end_to_end(tmp_path, monkeypatch):
    if not shutil.which("wt"):
        pytest.skip("wt binary not installed")
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir()
    (xdg / "worktrunk").mkdir(parents=True)
    # Prove items()/create() override user [list] full = true config cleanly without forge/LLM calls.
    (xdg / "worktrunk" / "config.toml").write_text("[list]\nfull = true\nbranches = true\nremotes = true\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"], cwd=repo, check=True)

    wt_path = worktrunk.create(str(repo), "feat-e2e")
    assert wt_path and (tmp_path / wt_path).is_dir()
    listed = {item["worktree"]["path"]: item.get("branch") for item in worktrunk.items(str(repo))}
    assert listed[wt_path] == "feat-e2e"

    (tmp_path / wt_path / "dirty.txt").write_text("uncommitted")
    with pytest.raises(RuntimeError, match="wt remove:"):
        worktrunk.remove(str(repo), wt_path, force=False)

    worktrunk.remove(str(repo), wt_path, force=True)
    assert not (tmp_path / wt_path).exists()
    branches = subprocess.run(["git", "-C", str(repo), "branch", "--list", "feat-e2e"], capture_output=True, text=True, check=True).stdout
    assert "feat-e2e" in branches

    reattached = worktrunk.attach(str(repo), "feat-e2e")
    assert reattached and (tmp_path / reattached).is_dir()
    worktrunk.remove(str(repo), reattached)
    assert not (tmp_path / reattached).exists()


def test_git_fallback_doesnt_track_the_base(tmp_path, monkeypatch):
    """Without wt, a branch cut from origin/develop doesn't push to develop (its open PR would pass for this branch's own)."""
    def missing(*a, **k):
        raise worktrunk._WtMissing("wt")

    repo, dest = tmp_path / "repo", tmp_path / "docs"
    for a in (["init", "-q", "-b", "main", str(repo)],
              ["-C", str(repo), "-c", "user.name=tester", "-c", "user.email=tester", "commit", "-q", "--allow-empty", "-m", "base"],
              ["-C", str(repo), "remote", "add", "origin", str(repo)], ["-C", str(repo), "update-ref", "refs/remotes/origin/develop", "HEAD"]):
        subprocess.run(["git", *a], check=True, capture_output=True)
    monkeypatch.setattr(worktrunk, "run", missing)
    monkeypatch.setattr(worktrunk, "_git_wt_dest", lambda _repo, _branch: str(dest))
    assert worktrunk.create(str(repo), "docs", "origin/develop") == str(dest)
    assert subprocess.run(["git", "-C", str(repo), "config", "branch.docs.merge"], capture_output=True, text=True, check=False).stdout == ""


def test_git_fallback_starts_from_the_default_branch(tmp_path, monkeypatch):
    """Without wt and with no base named, the branch the main checkout is on doesn't end up in the new workspace."""
    def missing(*a, **k):
        raise worktrunk._WtMissing("wt")

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=tester", "-c", "user.email=tester", *a],
                              check=True, capture_output=True, text=True).stdout.strip()

    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("checkout", "-q", "-b", "other-work")
    git("commit", "-q", "--allow-empty", "-m", "unrelated")
    monkeypatch.setattr(worktrunk, "run", missing)
    monkeypatch.setattr(worktrunk, "_git_wt_dest", lambda _repo, branch: str(tmp_path / branch))
    worktrunk.create(str(repo), "local-only")
    assert git("rev-parse", "local-only") == git("rev-parse", "main")
    git("update-ref", "refs/remotes/origin/trunk", "main")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    git("branch", "-f", "main", "other-work")  # unpushed work on the local default branch
    worktrunk.create(str(repo), "with-remote")
    assert git("rev-parse", "with-remote") == git("rev-parse", "origin/trunk")
