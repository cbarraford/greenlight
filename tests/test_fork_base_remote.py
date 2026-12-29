"""Fork clones (origin is your fork, upstream has gh-resolved = base): base-remote refs, diffs, prompts, new branches,
and Full send recovery/pre-bake (#1156)."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ade_basement
import ade_common
import audit
import dash_rpc.trees as trees
import dwim
import fullsend
import greenlight
import intake
import local_gates
import orchestrate
import prompt_store
import rewrite_review
import tryout
import worktrunk
import ws_state
import yolo
from test_fork_pr_lookup import (  # noqa: F401 - the fixture is autouse
    _git,
    _isolate_gl_home,
    _make_fork_checkout,
)


def _make_fetching_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A fork clone whose github.com remotes really fetch: ssh is a script that serves the two bare repos."""
    env = _make_fork_checkout(tmp_path, origin_url="github.com:you/app.git", upstream_url="github.com:org/app.git")
    ssh = tmp_path / "ssh.sh"
    ssh.write_text('#!/bin/sh\nset -eu\nfor last; do :; done\ncase "$last" in\n'
                   f'  "git-upload-pack \'org/app.git\'") exec git-upload-pack "{env["upstream_bare"]}" ;;\n'
                   f'  "git-upload-pack \'you/app.git\'") exec git-upload-pack "{env["fork_bare"]}" ;;\nesac\nexit 1\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(ssh))
    monkeypatch.setenv("GIT_SSH_VARIANT", "simple")
    return env


@pytest.fixture
def fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    return _make_fetching_fork(tmp_path, monkeypatch)


@pytest.fixture
def plain(tmp_path: Path) -> dict[str, Path]:
    """The same two remotes, but upstream isn't the base: not a fork clone."""
    return _make_fork_checkout(tmp_path, resolved="")


def _row(env: dict[str, Path], **mr) -> dict:
    wt = env["wt"]
    return {"id": str(wt), "card": "feat", "name": "feat", "path": str(wt), "branch": "feat", "project": "org/app",
            "forge": "github", "goal": "Fix #1", "next": {"step": "no_conflicts", "owner": "agent"},
            "mr": {"iid": 42, "ref": "#42", "web_url": "https://github.com/org/app/pull/42", "title": "Fix bug",
                   "source_branch": "feat", "target_branch": "main", "sha": _git(wt, "rev-parse", "HEAD"),
                   "role": "author", "state": "opened", "conflicts": True, **mr}}


def _commit(bare: Path, scratch: Path, base: str, ref: str, name: str) -> str:
    """A commit adding file `name` on `base`, pushed to `bare` as `ref`."""
    if not scratch.exists():
        _git(scratch.parent, "clone", "-q", str(bare), str(scratch))
    _git(scratch, "checkout", "-q", "--detach", base)
    (scratch / name).write_text(name, encoding="utf-8")
    _git(scratch, "add", name)
    _git(scratch, "commit", "-q", "-m", name)
    _git(scratch, "push", "-q", str(bare), f"HEAD:{ref}")
    return _git(scratch, "rev-parse", "HEAD")


def _upstream_develop(env: dict[str, Path], tmp_path: Path) -> str:
    """Upstream's default branch becomes develop, one commit past main, and the clone (as gh leaves it) has no upstream/HEAD."""
    sha = _commit(env["upstream_bare"], tmp_path / "dev", _git(env["main"], "rev-parse", "upstream/main"), "refs/heads/develop", "dev.txt")
    _git(env["upstream_bare"], "symbolic-ref", "HEAD", "refs/heads/develop")
    _git(env["main"], "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
    _git(env["main"], "fetch", "-q", "--no-auto-maintenance", "upstream", "+refs/heads/*:refs/remotes/upstream/*")
    subprocess.run(["git", "-C", str(env["main"]), "symbolic-ref", "-d", "refs/remotes/upstream/HEAD"], capture_output=True)  # newer git sets it
    return sha


# ---- refs and prompts ----

def test_base_refs_and_diffs_are_the_base_remotes(fork):
    main, wt, row = fork["main"], fork["wt"], _row(fork)
    up, stale = _git(wt, "rev-parse", "upstream/main"), _git(wt, "rev-parse", "origin/main")
    assert up != stale
    assert ade_common.base_remote_name(str(wt)) == "upstream"
    assert ws_state.base_ref(str(wt), row["mr"]) == local_gates.base_ref(str(wt), "main") == "upstream/main"
    assert ws_state.base_ref(str(wt), {}) == local_gates.base_ref(str(wt)) == "upstream/HEAD"
    assert local_gates.base_ref(str(wt), "upstream/main") == "upstream/main"  # as tryout.py --base hands it on
    assert ws_state.touched(row) == local_gates.touched(str(wt), "main") == ["feature.txt"]
    assert fullsend.conflict_target(row) == up
    assert "1 commit on top of main" in fullsend.hold_question(row, "diverged", row["mr"]["sha"])
    assert [f["path"] for f in dwim.card_diff("diff", [], row)["files"]] == ["feature.txt"]
    for scanned in (row, {}):  # by the PR's target, then by the default branch
        with mock.patch.object(trees, "_scanned_row_for", return_value=scanned):
            diff = trees.tree_diff(str(wt), "branch")
        assert diff["base"] == "main" and [f[0] for f in diff["files"]] == ["feature.txt"]
    # a target only origin has is still found there
    _git(main, "update-ref", "refs/remotes/origin/release", stale)
    assert local_gates.base_ref(str(wt), "release") == ws_state.base_ref(str(wt), {"target_branch": "release"}) == "origin/release"


def test_default_branch_develop_without_a_head_ref(fork, tmp_path):
    dev = _upstream_develop(fork, tmp_path)
    main = fork["main"]
    _git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    assert local_gates.base_ref(str(main)) == ws_state.base_ref(str(main), {}) == "upstream/develop"  # the branch origin's HEAD names
    _git(main, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/main")
    assert local_gates.base_ref(str(main)) == ws_state.base_ref(str(main), {}) == "upstream/develop"  # never origin's stale main
    assert _git(main, "rev-parse", "upstream/develop") == dev


def test_prompts_name_and_fetch_the_base_remote(fork):
    row = _row(fork)
    for kind in ("conflicts", "review", "verify", "ci", "threads"):
        text, _ = prompt_store.filled_prompt(row, kind)
        assert "origin/main" not in text and "git fetch --multiple origin upstream" in text, kind
        assert kind in ("ci", "threads") or "upstream/main" in text, kind
    conflicts = orchestrate._conflict_prompt({**row, "_fs_generation": "gen1"}, prompt_store.filled_prompt(row, "conflicts")[0])
    assert "2. Run `python3" in conflicts and "Merge upstream/main" not in conflicts
    assert "after running `git fetch --multiple origin upstream`" in conflicts
    own = greenlight.STATE / "prompts" / "app" / "conflicts.md"
    own.parent.mkdir(parents=True)
    own.write_text("git fetch origin {target} && git merge origin/{target}")
    assert prompt_store.filled_prompt(row, "conflicts") == ("git fetch upstream main && git merge upstream/main", True)
    sha = row["mr"]["sha"]
    assert f"git fetch upstream main && git merge-base upstream/main {sha}" in orchestrate._review_round(row, row["mr"])
    row["mr"] |= {"conflicts": False, "pipeline": "failed", "failed_jobs": []}
    ci = next(m for m in prompt_store.moves(row, full_send=True) if m["kind"] == "ci")
    assert "`git fetch upstream` and merge upstream/main in" in ci["auto"] and "origin/main" not in ci["auto"]


def test_a_clone_that_is_no_fork_keeps_origin(plain):
    main, wt, row = plain["main"], plain["wt"], _row(plain)
    assert ade_common.default_branch_refs(str(wt)) == ["origin/HEAD", "origin/main", "origin/master"]
    assert ws_state.base_ref(str(wt), row["mr"]) == local_gates.base_ref(str(wt), "main") == "origin/main"
    assert fullsend.conflict_target(row) == _git(wt, "rev-parse", "origin/main")
    assert intake.default_base(str(main)) == "origin/main"
    for kind in ("conflicts", "review", "verify", "ci", "threads"):
        text, _ = prompt_store.filled_prompt(row, kind)
        assert "upstream" not in text and "--multiple" not in text, kind
        want = (prompt_store.PROMPTS / f"{kind}.md").read_text()
        assert text.count("git fetch") == want.count("git fetch") and text.count("origin/main") == want.count("origin/{target}"), kind
    conflicts = orchestrate._conflict_prompt({**row, "_fs_generation": "g"}, prompt_store.filled_prompt(row, "conflicts")[0])
    assert ", after fetching. If" in conflicts and "Merge origin/main" not in conflicts
    assert "git fetch origin main && git merge-base origin/main " in orchestrate._review_round(row, row["mr"])
    assert "failed job, merge origin/main in (rebase" in prompt_store.full_send_ci("Fix.", "feat", "main")
    with mock.patch.object(worktrunk, "run", return_value='{"path": "/wt/x"}') as run:
        assert worktrunk.create(str(main), "x") == "/wt/x"
    assert "--base" not in run.call_args.args


# ---- where new branches start ----

@pytest.mark.parametrize("develop", [False, True])
def test_new_branches_start_from_the_base_remote(fork, tmp_path, monkeypatch, develop):
    main = fork["main"]
    if develop:  # main exists there too: only asking upstream tells which one is the default
        want, name = _upstream_develop(fork, tmp_path), "upstream/develop"
    else:
        want, name = _git(main, "rev-parse", "upstream/main"), "upstream/main"
        _git(main, "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
    calls: list[tuple] = []

    def fake_orca(*a):
        calls.append(a)
        return {"worktree": {}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    intake.create_ws({"name": "issue-9-fix", "goal": "Fix #9", "ade": {"id": str(main), "path": str(main)}})
    assert calls[0][calls[0].index("--base-branch") + 1] == name

    subprocess.run(["git", "-C", str(main), "symbolic-ref", "-d", "refs/remotes/upstream/HEAD"], check=True)
    with mock.patch.object(worktrunk, "run", return_value='{"path": "/wt/x"}') as run:
        worktrunk.create(str(main), "x")
    assert run.call_args.args[-2:] == ("--base", name)
    monkeypatch.setattr(worktrunk, "run", mock.Mock(side_effect=worktrunk._WtMissing("no wt")))
    monkeypatch.setattr(worktrunk, "_git_wt_dest", lambda _r, b: str(tmp_path / f"wt-{b}"))
    assert _git(worktrunk.create(str(main), "plain-git"), "rev-parse", "HEAD") == want


@pytest.mark.skipif(not shutil.which("wt"), reason="needs Worktrunk")
def test_real_worktrunk_takes_the_base(fork, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKTRUNK_CONFIG_PATH", str(tmp_path / "wt.toml"))
    (tmp_path / "wt.toml").write_text(f'worktree-path = "{tmp_path}/trees/{{{{ branch | sanitize }}}}"\n')
    made = worktrunk.create(str(fork["main"]), "real")
    assert made.startswith(str(tmp_path)) and _git(made, "rev-parse", "HEAD") == _git(fork["main"], "rev-parse", "upstream/main")


def test_learning_the_default_branch_offline_changes_nothing(fork, monkeypatch):
    main = fork["main"]
    _git(main, "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")
    ade_common.learn_base_head(str(main))
    assert worktrunk.fork_base(str(main))[0] == "upstream/main"


def test_new_branches_when_upstream_was_never_fetched_or_renamed_its_default(fork, tmp_path):
    main, up = fork["main"], fork["upstream_bare"]
    tip = _git(up, "rev-parse", "main")
    for ref in _git(main, "for-each-ref", "--format=%(refname)", "refs/remotes/upstream").splitlines():
        _git(main, "update-ref", "--no-deref", "-d", ref)
    assert worktrunk.fork_base(str(main))[0] == intake.default_base(str(main)) == "upstream/main"
    assert _git(main, "rev-parse", "upstream/main") == tip != _git(main, "rev-parse", "origin/main")
    # upstream renames main to a name nobody would guess; a pruning fetch leaves upstream/HEAD naming the gone branch
    _git(main, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
    _git(up, "branch", "-m", "main", "release-2")
    _git(up, "symbolic-ref", "HEAD", "refs/heads/release-2")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/main")
    assert worktrunk.fork_base(str(main))[0] == intake.default_base(str(main)) == "upstream/release-2"


@pytest.fixture
def new_ws(fork, tmp_path, monkeypatch):
    """Create a workspace through the native backend, as `dash.py tree new` does, with plain git: (its HEAD, what create said)."""
    monkeypatch.setattr(worktrunk, "run", mock.Mock(side_effect=worktrunk._WtMissing("no wt")))
    monkeypatch.setattr(worktrunk, "_git_wt_dest", lambda _r, b: str(tmp_path / f"new-{b}"))
    monkeypatch.setattr(ade_basement, "_resolve_create_main", lambda _r: str(fork["main"]))

    def make(name, **kw):
        out = ade_basement.create(str(fork["main"]), name, hooks=False, **kw)
        return _git(out["worktree"]["path"], "rev-parse", "HEAD"), out
    return make


@pytest.mark.parametrize("head_ref", [True, False])
def test_a_new_workspace_starts_at_upstreams_newest_commit(fork, tmp_path, new_ws, head_ref):
    main, up = fork["main"], fork["upstream_bare"]
    if not head_ref:
        _git(main, "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
    fetched = main / ".git" / "FETCH_HEAD"
    fetched.write_text("an agent's\n")
    want = _commit(up, tmp_path / "up", _git(main, "rev-parse", "upstream/main"), "refs/heads/main", "later.txt")
    assert _git(main, "rev-parse", "upstream/main") != want
    head, out = new_ws("behind")
    assert head == want and "warn" not in out
    assert fetched.read_text() == "an agent's\n"
    # upstream rewrites main: its tip wins over the one we had
    _git(up, "update-ref", "refs/heads/main", f"{want}~1")
    want = _commit(up, tmp_path / "up", f"{want}~1", "refs/heads/main", "rewritten.txt")
    assert new_ws("rewritten")[0] == want


@pytest.mark.parametrize("fetched", [True, False])
def test_a_new_workspace_follows_upstreams_changed_default(fork, tmp_path, new_ws, fetched):
    """main is still there, and upstream/HEAD still names it."""
    main, up = fork["main"], fork["upstream_bare"]
    want = _commit(up, tmp_path / "up", _git(main, "rev-parse", "upstream/main"), "refs/heads/develop", "dev.txt")
    _git(up, "symbolic-ref", "HEAD", "refs/heads/develop")
    if fetched:
        _git(main, "fetch", "-q", "upstream")
        _git(main, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")  # a newer git may move it
    head, out = new_ws("switched")
    assert head == want and "warn" not in out
    _git(main, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
    with mock.patch.object(greenlight, "orca", return_value={"worktree": {}}) as made:
        intake.create_ws({"name": "issue-9-fix", "goal": "Fix #9", "ade": {"id": str(main), "path": str(main)}})
    assert "upstream/develop" in made.call_args.args


def test_a_new_workspace_offline_says_it_may_be_behind(fork, new_ws, monkeypatch):
    main = fork["main"]
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")
    head, out = new_ws("offline")
    assert head == _git(main, "rev-parse", "upstream/main")
    assert "from upstream" in out["warn"] and "starts from upstream/main as it was here and may be behind" in out["warn"]
    assert "warn" not in new_ws("named", base="origin/main")[1]  # the base was the user's own: nothing to ask


def test_a_new_workspace_offline_with_upstream_never_fetched_asks_once(fork, tmp_path, new_ws, monkeypatch):
    main, asked = fork["main"], tmp_path / "asked"
    for ref in _git(main, "for-each-ref", "--format=%(refname)", "refs/remotes/upstream").splitlines():
        _git(main, "update-ref", "--no-deref", "-d", ref)
    monkeypatch.setenv("GIT_SSH_COMMAND", f"echo asked >> '{asked}'; false")
    head, out = new_ws("offline")
    assert head == _git(main, "rev-parse", "origin/main") and "starts from origin/main as it was here" in out["warn"]
    assert asked.read_text() == "asked\n"


def test_refreshing_upstream_moves_only_its_own_refs(fork, tmp_path, new_ws):
    main, up = fork["main"], fork["upstream_bare"]
    old = _git(main, "rev-parse", "upstream/main")
    want = _commit(up, tmp_path / "up", old, "refs/heads/main", "later.txt")
    _git(up, "tag", "upstream/HEAD", old)  # following it would make the base ambiguous
    _git(main, "branch", "mine", "feat")
    _git(main, "config", "--add", "remote.upstream.fetch", "+refs/heads/main:refs/heads/mine")
    head, out = new_ws("tidy")
    assert head == want == _git(main, "rev-parse", "refs/remotes/upstream/main") and "warn" not in out
    assert _git(main, "rev-parse", "mine") == _git(main, "rev-parse", "feat") and not _git(main, "tag")


def test_a_held_head_lock_doesnt_change_the_base(fork, tmp_path, new_ws):
    main, up = fork["main"], fork["upstream_bare"]
    want = _commit(up, tmp_path / "up", _git(main, "rev-parse", "upstream/main"), "refs/heads/develop", "dev.txt")
    _git(up, "symbolic-ref", "HEAD", "refs/heads/develop")
    (main / ".git" / "refs" / "remotes" / "upstream" / "HEAD.lock").touch()  # another git is writing upstream/HEAD
    head, out = new_ws("locked")
    assert head == want and "warn" not in out


def test_a_default_that_cant_be_fetched_is_said_and_leaves_head_alone(fork, tmp_path, new_ws):
    main, up = fork["main"], fork["upstream_bare"]
    old = _git(main, "rev-parse", "upstream/main")
    _git(up, "branch", "-m", "main", "main/v2")  # the stale upstream/main is in the way of upstream/main/v2
    _commit(up, tmp_path / "up", old, "refs/heads/main/v2", "v2.txt")
    _git(up, "symbolic-ref", "HEAD", "refs/heads/main/v2")
    head, out = new_ws("nested")
    assert head == old == _git(main, "rev-parse", "upstream/HEAD") and "upstream/main as it was here" in out["warn"]


def test_a_local_tag_named_like_the_base_doesnt_hide_it(fork, new_ws):
    main = fork["main"]
    _git(main, "tag", "upstream/main", "origin/main")
    head, out = new_ws("tagged")
    assert head == _git(main, "rev-parse", "refs/remotes/upstream/main") and "warn" not in out


def test_upstream_moving_between_the_question_and_the_fetch(fork, tmp_path, new_ws, monkeypatch):
    main, up = fork["main"], fork["upstream_bare"]
    old = _git(main, "rev-parse", "upstream/main")
    _commit(up, tmp_path / "up", old, "refs/heads/main", "one.txt")
    newer = _commit(up, tmp_path / "up", "HEAD", "refs/heads/next", "two.txt")
    ssh, asked = tmp_path / "ssh.sh", tmp_path / "asked"
    (tmp_path / "moving.sh").write_text(f'#!/bin/sh\nset -eu\nif [ -e "{asked}" ]; then git --git-dir="{up}" update-ref refs/heads/main {newer}; fi\n'
                                        f'touch "{asked}"\nexec "{ssh}" "$@"\n')
    (tmp_path / "moving.sh").chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(tmp_path / "moving.sh"))
    head, out = new_ws("moving")
    assert head == newer == _git(main, "rev-parse", "upstream/main") and "warn" not in out


def test_a_fetch_beside_a_failed_one_counts(fork, tmp_path, new_ws, monkeypatch):
    main, up, real = fork["main"], fork["upstream_bare"], subprocess.run
    want = _commit(up, tmp_path / "up", _git(main, "rev-parse", "upstream/main"), "refs/heads/main", "later.txt")

    def run(cmd, *a, **kw):
        if "--refmap=" in cmd:  # another fetch finishes first, and this one's connection drops
            _git(main, "fetch", "-q", "upstream")
            kw["env"] = {**kw["env"], "GIT_SSH_COMMAND": "false"}
        return real(cmd, *a, **kw)

    monkeypatch.setattr(ade_common.subprocess, "run", run)
    head, out = new_ws("beside")
    assert head == want and "warn" not in out


def test_an_older_fetch_beside_a_failed_one_doesnt_count(fork, tmp_path, new_ws, monkeypatch):
    main, up, real = fork["main"], fork["upstream_bare"], subprocess.run
    older = _commit(up, tmp_path / "up", _git(main, "rev-parse", "upstream/main"), "refs/heads/main", "one.txt")
    _git(main, "fetch", "-q", "upstream", "+refs/heads/main:refs/heads/older", "--refmap", "")  # its commits are here
    _commit(up, tmp_path / "up", older, "refs/heads/main", "two.txt")

    def run(cmd, *a, **kw):
        if "--refmap=" in cmd:  # one that began before upstream moved on stores what it got, and this one's connection drops
            _git(main, "update-ref", "refs/remotes/upstream/main", older)
            kw["env"] = {**kw["env"], "GIT_SSH_COMMAND": "false"}
        return real(cmd, *a, **kw)

    monkeypatch.setattr(ade_common.subprocess, "run", run)
    head, out = new_ws("dropped")
    assert head == older and "may be behind" in out["warn"]


def test_upstream_moving_back_to_what_we_had(fork, tmp_path, new_ws, monkeypatch):
    """Its new default is still followed, though the fetch moves nothing."""
    main, up, real = fork["main"], fork["upstream_bare"], subprocess.run
    want = _commit(up, tmp_path / "up", _git(main, "rev-parse", "upstream/main"), "refs/heads/develop", "one.txt")
    _git(main, "fetch", "-q", "upstream")
    _git(main, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
    _commit(up, tmp_path / "up", want, "refs/heads/develop", "two.txt")
    _git(up, "symbolic-ref", "HEAD", "refs/heads/develop")

    def run(cmd, *a, **kw):
        if "--refmap=" in cmd:
            _git(up, "update-ref", "refs/heads/develop", want)
        return real(cmd, *a, **kw)

    monkeypatch.setattr(ade_common.subprocess, "run", run)
    head, out = new_ws("back")
    assert head == want and "warn" not in out


def test_a_tip_git_refuses_to_store_is_said(fork, tmp_path, new_ws):
    main, up = fork["main"], fork["upstream_bare"]
    old = _git(main, "rev-parse", "upstream/main")
    root = _commit(up, tmp_path / "up", old, "refs/heads/main", "one.txt")
    _commit(up, tmp_path / "up", root, "refs/heads/main", "two.txt")
    (up / "shallow").write_text(root + "\n")  # git fetch exits 0 here and moves nothing
    head, out = new_ws("shallow")
    assert head == old and "may be behind" in out["warn"]


@pytest.mark.parametrize("name", ["main:refs/heads/mine", "main:refs/tags/v1", "*"])
def test_a_remotes_default_branch_is_never_read_as_a_refspec(fork, monkeypatch, name):
    main, real = fork["main"], subprocess.run
    refs = _git(main, "for-each-ref")

    def run(cmd, *a, **kw):
        if "ls-remote" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"ref: refs/heads/{name}\tHEAD\n{'a' * 40}\tHEAD\n", "")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(ade_common.subprocess, "run", run)
    assert ade_common.learn_base_head(str(main)) == "" and _git(main, "for-each-ref") == refs


def test_a_default_branch_named_head_moves_nothing(fork, tmp_path):
    main, up = fork["main"], fork["upstream_bare"]
    old = _git(main, "rev-parse", "upstream/main")
    _commit(up, tmp_path / "up", old, "refs/heads/HEAD", "odd.txt")
    _git(up, "symbolic-ref", "HEAD", "refs/heads/HEAD")
    assert worktrunk.fork_base(str(main))[1]
    assert _git(main, "rev-parse", "upstream/main") == _git(main, "rev-parse", "upstream/HEAD") == old


def test_a_clone_that_is_no_fork_asks_no_remote(plain):
    with mock.patch.object(ade_common.subprocess, "run", side_effect=AssertionError("asked")):
        assert worktrunk.fork_base(str(plain["main"])) == (None, "")
        assert not ade_common.learn_base_head(str(plain["main"]))


# ---- Full send recovery and pre-bake ----

def test_recovery_bindings_and_prebake_use_the_base_remote(fork):
    wt, row = fork["wt"], _row(fork)
    sha, up, stale = row["mr"]["sha"], _git(wt, "rev-parse", "upstream/main"), _git(wt, "rev-parse", "origin/main")
    identity = {"generation": "g1", "remote": sha, "branch": "feat", "target": "main"}
    with (mock.patch.object(fullsend, "rebase_identity", return_value=identity),
          mock.patch.object(fullsend, "_trace_branch", return_value=True),
          mock.patch.object(orchestrate, "last_builder", return_value="claude")):
        assert fullsend._git_rebase_matches(row, sha, up) and not fullsend._git_rebase_matches(row, sha, stale)
        assert rewrite_review._binding(row, sha, stale) is None
        assert rewrite_review._binding(row, sha, up)["onto"] == up
    with (mock.patch.object(tryout, "make_plan", return_value={"required_gates": []}) as plan,
          mock.patch.object(orchestrate, "_repo_supports_tryout", return_value=False)):
        orchestrate.prebake_tryout(row)
    assert plan.call_args.kwargs["base"] == "upstream/main"
    with mock.patch.object(audit, "push_objection", return_value=None) as objection:
        yolo._refusal(row, [], "may I git push?")
    assert objection.call_args.args[2] == up
    (wt / "feature.txt").write_text("ahead\n", encoding="utf-8")
    _git(wt, "commit", "-q", "-am", "ahead")
    with (mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "relation", return_value="ahead"),
          mock.patch.object(fullsend, "publication_undo", return_value=None), mock.patch.object(fullsend, "left_local", return_value=False),
          mock.patch.object(orchestrate, "may_push", return_value=True), mock.patch.object(orchestrate, "held", return_value=False),
          mock.patch.object(audit, "push_objection", return_value=None) as objection):
        orchestrate._recover_local(row, {"dispatches": []})
    assert objection.call_args.args[2] == up
