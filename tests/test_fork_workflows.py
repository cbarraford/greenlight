"""Fork clones (origin is your fork, upstream has gh-resolved = base) beyond PR lookup: what prompts name, where new branches
start, what diffs are measured against, and what is done with your own fork's PR (#1155, #1156)."""
from __future__ import annotations

import itertools
import json
import re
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
import adopt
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
import worktree_trust
import worktrunk
import ws_state
import yolo
from test_fork_pr_lookup import (  # noqa: F401 - the fixture is autouse
    _gh_pr_node,
    _git,
    _install_gh_stub,
    _isolate_gl_home,
    _make_fork_checkout,
)


@pytest.fixture
def fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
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
    assert worktrunk._fork_base(str(main)) == "upstream/main"


def test_new_branches_when_upstream_was_never_fetched_or_renamed_its_default(fork, tmp_path):
    main, up = fork["main"], fork["upstream_bare"]
    tip = _git(up, "rev-parse", "main")
    for ref in _git(main, "for-each-ref", "--format=%(refname)", "refs/remotes/upstream").splitlines():
        _git(main, "update-ref", "--no-deref", "-d", ref)
    assert worktrunk._fork_base(str(main)) == intake.default_base(str(main)) == "upstream/main"
    assert _git(main, "rev-parse", "upstream/main") == tip != _git(main, "rev-parse", "origin/main")
    # upstream renames main to a name nobody would guess; a pruning fetch leaves upstream/HEAD naming the gone branch
    _git(main, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
    _git(up, "branch", "-m", "main", "release-2")
    _git(up, "symbolic-ref", "HEAD", "refs/heads/release-2")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/main")
    assert worktrunk._fork_base(str(main)) == intake.default_base(str(main)) == "upstream/release-2"


# ---- adopt and trust ----

def test_repo_map_names_the_upstream_project(fork, monkeypatch):
    main = str(fork["main"])
    for repo in ({"id": "r", "path": main}, *({"id": "r", "path": main, "gitRemoteIdentity": {"canonicalKey": f"{host}/you/app"}}
                                              for host in ("github.com", "ssh.github.com"))):
        monkeypatch.setattr(greenlight, "orca", lambda *_a, repo=repo: {"repos": [repo]})
        assert list(adopt.repo_map()) == ["org/app"]
    _git(main, "config", "--unset", "remote.upstream.gh-resolved")
    assert list(adopt.repo_map()) == ["you/app"]


def test_a_direct_clone_of_the_repo_wins_over_a_fork_clone(fork, tmp_path, monkeypatch):
    direct = tmp_path / "direct"
    _git(tmp_path, "init", "-q", str(direct))
    _git(direct, "remote", "add", "origin", "github.com:org/app.git")
    repos = [{"id": "fork", "path": str(fork["main"])}, {"id": "direct", "path": str(direct)}]
    for order in (repos, repos[::-1]):
        monkeypatch.setattr(greenlight, "orca", lambda *_a, order=order: {"repos": order})
        got = adopt.repo_map()
        assert list(got) == ["org/app"] and got["org/app"]["id"] == "direct" and "ambiguous" not in got["org/app"]
    # the same path on GitLab too: ambiguous, whatever order the ADE lists the three in
    lab = tmp_path / "lab"
    _git(tmp_path, "init", "-q", str(lab))
    _git(lab, "remote", "add", "origin", "gitlab.com:org/app.git")
    for order in itertools.permutations([*repos, {"id": "lab", "path": str(lab)}]):
        monkeypatch.setattr(greenlight, "orca", lambda *_a, order=order: {"repos": order})
        assert adopt.repo_map()["org/app"].get("ambiguous") is True, [r["id"] for r in order]


def test_gh_cands_carry_the_head_repo(monkeypatch):
    node = {"number": 5, "title": "T", "isDraft": False, "isCrossRepository": True, "headRefName": "b", "headRefOid": "1" * 40,
            "updatedAt": "", "url": "u", "author": {"login": "you"}, "repository": {"nameWithOwner": "org/app"},
            "headRepository": {"nameWithOwner": "you/app"}, "headRepositoryOwner": {"login": "you"}}
    monkeypatch.setattr(greenlight, "gh", lambda *_a, **_k: {"data": {"viewer": {"login": "you"}, "search": {"nodes": [node]}}})
    (c,) = adopt.gh_cands("author")
    assert c["fork"] is True and c["head_repo"] == "you/app"


def test_adopt_fetches_from_the_right_remote_and_checks_the_commit(fork, tmp_path, monkeypatch):
    main, up, mine = fork["main"], fork["upstream_bare"], fork["fork_bare"]
    base, scratch = _git(main, "rev-parse", "upstream/main"), tmp_path / "scratch"
    review = _commit(up, scratch, base, "refs/pull/22/head", "review.txt")
    _commit(mine, scratch, base, "refs/pull/22/head", "decoy.txt")
    same_repo = _commit(up, scratch, base, "refs/heads/up-own", "up_own.txt")
    own = _commit(mine, scratch, base, "refs/heads/my-feat", "mine.txt")
    _commit(up, scratch, base, "refs/heads/my-feat", "decoy2.txt")
    other = _commit(up, scratch, base, "refs/pull/25/head", "other.txt")

    def fake_orca(*args):
        name, dest = args[args.index("--name") + 1], tmp_path / f"wt-{args[args.index('--name') + 1]}"
        _git(main, "worktree", "add", "-q", "--no-track", "-b", name, str(dest), args[args.index("--base-branch") + 1])
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)

    def cand(iid, sha, branch, role="author", fork=True, head_repo="you/app"):
        return {"project": "org/app", "role": role, "iid": iid, "title": "T", "source_branch": branch, "sha": sha, "forge": "github",
                "fork": fork, "head_repo": head_repo, "repo": {"id": str(main), "path": str(main), "forge": "github"}}

    for bad in (cand(22, "f" * 40, "x", role="review"), cand(23, "f" * 40, "up-own", fork=False), cand(24, "f" * 40, "my-feat")):
        with pytest.raises(RuntimeError, match="expected ffffffffffff"):
            adopt.create(bad)
    assert _git(main, "for-each-ref", "refs/greenlight/adopt") == "" and not list(tmp_path.glob("wt-*"))

    for c, sha, tracks, untrusted in (
        (cand(22, review, "theirs", role="review", head_repo="them/app"), review, "", True),
        (cand(23, same_repo, "up-own", fork=False, head_repo="org/app"), same_repo, "", False),
        (cand(24, own, "my-feat"), own, "origin", False),
        (cand(25, other, "elsewhere", head_repo="your-org/app"), other, "", True),  # an organization's fork: not origin
    ):
        path = adopt.create(c)["path"]
        assert _git(path, "rev-parse", "HEAD") == sha
        got = subprocess.run(["git", "-C", path, "config", f"branch.{Path(path).name[3:]}.remote"], capture_output=True, text=True).stdout.strip()
        assert got == tracks
        assert worktree_trust.is_untrusted_checkout(path) is untrusted


def test_adopt_your_fork_pr_on_a_single_branch_clone(fork, tmp_path, monkeypatch):
    main = fork["main"]
    own = _commit(fork["fork_bare"], tmp_path / "scratch", _git(main, "rev-parse", "upstream/main"), "refs/heads/my-feat", "mine.txt")
    _git(main, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")  # as `git clone --depth 1` sets it
    dest = tmp_path / "wt-my-feat"

    def fake_orca(*args):
        _git(main, "worktree", "add", "-q", "--no-track", "-b", "my-feat", str(dest), args[args.index("--base-branch") + 1])
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    got = adopt.create({"project": "org/app", "role": "author", "iid": 24, "title": "T", "source_branch": "my-feat", "sha": own,
                        "forge": "github", "fork": True, "head_repo": "you/app",
                        "repo": {"id": str(main), "path": str(main), "forge": "github"}})
    assert got == {"path": str(dest), "branch": "my-feat"} and _git(dest, "rev-parse", "HEAD") == own
    assert _git(dest, "config", "branch.my-feat.remote") == "origin"
    assert _git(dest, "config", "branch.my-feat.merge") == "refs/heads/my-feat"
    assert worktree_trust.is_untrusted_checkout(str(dest)) is False


def test_adopt_on_a_plain_clone_never_checks_the_listed_commit(plain):
    main, wt = plain["main"], plain["wt"]
    _git(main, "remote", "set-url", "origin", str(plain["fork_bare"]))
    c = {"role": "author", "source_branch": "feat", "sha": "f" * 40, "iid": 1, "forge": "github", "fork": True}
    assert adopt._fetch_adopt_base(str(main), c, None) == ("origin/feat", "feat", "feat", None)
    assert _git(wt, "rev-parse", "origin/feat") == _git(wt, "rev-parse", "HEAD")


def test_own_fork_pr_is_trusted_and_others_are_not(tmp_path, monkeypatch):
    monkeypatch.setattr(greenlight, "ME", "you")
    wt = _make_fork_checkout(tmp_path)["wt"]
    worktree_trust.mark_own_worktree(str(wt))
    _install_gh_stub(monkeypatch, prs=[_gh_pr_node(42, branch="feat", sha=_git(wt, "rev-parse", "HEAD"), head_repo="you/app", head_owner="you")])
    info = ade_common.git_info(str(wt))
    monkeypatch.setattr(greenlight, "orca", lambda *_a, **_k: {"worktrees": [
        {**info, "id": str(wt), "worktreeId": str(wt), "displayName": "feat", "comment": "Fix #1", "agents": []}]})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])
    row = greenlight.scan(save=True)["rows"][0]
    assert row["mr"]["fork"] is True and row["mr"]["head_repo"] == "you/app"
    assert worktree_trust.is_untrusted_checkout(str(wt)) is False
    assert worktree_trust.trust_args("codex", str(wt)) != []
    for change in ({"mr": {**row["mr"], "role": "review"}}, {"mr": {**row["mr"], "head_repo": "stranger/app"}},
                   {"mr": {**row["mr"], "head_repo": ""}}, {"project": "else/app"}, {"goal": "Review #42: T"}):
        (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{**row, **change}]}))
        assert worktree_trust.is_untrusted_checkout(str(wt)) is True, change
        assert worktree_trust.trust_args("codex", str(wt), bypass=True) == [], change


def test_bases_on_the_base_remote_are_trusted_unless_marked(fork):
    main, sha = str(fork["main"]), _git(fork["main"], "rev-parse", "upstream/main")
    _git(main, "remote", "add", "stranger", "github.com:stranger/app.git")
    for ref in ("upstream/mr-9", "upstream/flagged", "stranger/main"):
        _git(main, "update-ref", f"refs/remotes/{ref}", sha)
    worktree_trust.flag_untrusted_branch(main, "flagged")
    assert worktree_trust._is_foreign_base(main, "upstream/main") is False
    assert all(worktree_trust._is_foreign_base(main, b) for b in ("upstream/mr-9", "upstream/flagged", "stranger/main"))
    for remote, untrusted in (("upstream", False), ("stranger", True)):
        _git(main, "config", "branch.feat.remote", remote)
        _git(main, "config", "branch.feat.merge", "refs/heads/main")
        assert worktree_trust.is_untrusted_checkout(str(fork["wt"])) is untrusted
    _git(main, "config", "--unset", "remote.upstream.gh-resolved")
    assert worktree_trust._is_foreign_base(main, "upstream/main") is True


# ---- Full send ----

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


def test_integrate_and_managed_rebase_on_own_fork_pr_only(fork, monkeypatch):
    wt = fork["wt"]
    _git(wt, "remote", "set-url", "origin", "https://github.com/you/app.git")
    _git(wt, "remote", "set-url", "upstream", "https://github.com/org/app.git")
    # upstream's main moves on without a conflict, so the merge and the rebase below are git's own
    up = _commit(fork["upstream_bare"], wt.parent / "adv", _git(wt, "rev-parse", "upstream/main"), "refs/heads/main", "later.txt")
    _git(wt, "fetch", "-q", str(fork["upstream_bare"]), "+refs/heads/main:refs/remotes/upstream/main")
    for key, val in (("user.name", "tester"), ("user.email", "tester@example.com")):
        _git(wt, "config", key, val)
    row = _row(fork, iid=70, ref="#70", target_oid=up, fork=True, head_repo="you/app")
    sha = row["mr"]["sha"]
    _install_gh_stub(monkeypatch, prs=[
        _gh_pr_node(70, branch="feat", sha=sha, head_repo="you/app", head_owner="you", target_oid=up),
        _gh_pr_node(71, branch="feat", sha=sha, head_repo="stranger/app", head_owner="stranger", target_oid=up)])
    stub, api = greenlight.run, {"permission": "WRITE", "protected": False}

    def fake_run(cmd, **kw):
        if re.fullmatch(r"repos/[^/]+/[^/]+/branches/[^/]+", cmd[-1]):
            assert cmd[-1] == "repos/you/app/branches/feat"  # the fork's branch, never a same-named one upstream
            return json.dumps({"protected": api["protected"], "commit": {"sha": sha}})
        if any("viewerPermission" in a for a in cmd):
            return json.dumps({"data": {"repository": {
                "viewerPermission": api["permission"], "mergeCommitAllowed": True, "squashMergeAllowed": True,
                "defaultBranchRef": {"name": "main", "branchProtectionRule": None}}}})
        return stub(cmd, **kw)

    monkeypatch.setattr(greenlight, "run", fake_run)
    monkeypatch.setattr(audit, "_run", lambda cmd, timeout=90: fake_run(cmd))
    monkeypatch.setattr(greenlight, "repo_merge_method", lambda _p: "merge")
    monkeypatch.chdir(wt)
    identity = {"generation": "g1", "remote": sha, "branch": "feat", "target": "main"}
    current = {"row": row}
    with (mock.patch.object(audit, "row_for", side_effect=lambda *_a, **_k: current["row"]),
          mock.patch.object(audit, "unread_row", return_value=False),
          mock.patch.object(fullsend, "generation", return_value="g1"),
          mock.patch.object(fullsend, "rebase_identity", return_value=identity),
          mock.patch.object(fullsend, "relation", return_value="synchronized"),
          mock.patch.object(fullsend, "_save_rebase"),
          mock.patch.object(orchestrate, "may_push", return_value=True), mock.patch.object(orchestrate, "held", return_value=False),
          mock.patch.object(orchestrate, "open_question", return_value=""), mock.patch.object(orchestrate, "parked", return_value=False)):
        assert fullsend.integrate("g1", sha) == 0  # no admin upstream: a managed rebase
        assert _git(wt, "rev-parse", "HEAD~1") == up
        _git(wt, "reset", "-q", "--hard", sha)
        api["permission"] = "ADMIN"
        assert fullsend.integrate("g1", sha) == 0
        assert _git(wt, "rev-parse", "HEAD^1", "HEAD^2").split() == [sha, up]
        _git(wt, "reset", "-q", "--hard", sha)
        api["protected"] = True
        with pytest.raises(ValueError, match="Source branch protected or changed"):
            fullsend.integrate("g1", sha)
        api["protected"] = False
        for bad in ({"iid": 71, "head_repo": "stranger/app"}, {"head_repo": ""}):
            current["row"] = {**row, "mr": {**row["mr"], **bad}}
            with pytest.raises(ValueError, match="Cannot integrate a fork"):
                fullsend.integrate("g1", sha)
            with pytest.raises(ValueError, match="Cannot rebase a PR from a fork"):
                fullsend.managed_rebase()
        current["row"] = {**row, "mr": {**row["mr"], "iid": 71}}  # the scan says mine, GitHub says a stranger's
        with pytest.raises(ValueError, match="Source or target changed"):
            fullsend.integrate("g1", sha)
    assert _git(wt, "rev-parse", "HEAD") == sha


def test_free_form_dispatch_is_only_blocked_by_own_fork_pr(fork, monkeypatch):
    wt = fork["wt"]
    sha, row = _git(wt, "rev-parse", "HEAD"), {k: v for k, v in _row(fork).items() if k != "mr"}
    prs = [_gh_pr_node(81, branch="feat", sha="1" * 40, head_repo="stranger/app", head_owner="stranger"),
           _gh_pr_node(82, branch="feat", sha="2" * 40, head_repo="org/app", head_owner="org", cross=False),
           _gh_pr_node(83, branch="feat", sha=sha, head_repo="you/app", head_owner="you", state="CLOSED")]
    _install_gh_stub(monkeypatch, prs=prs)
    assert orchestrate.branch_has_open_mr(row) is False
    prs.append(_gh_pr_node(84, branch="feat", sha=sha, head_repo="you/app", head_owner="you"))
    assert orchestrate.branch_has_open_mr(row) is True
    with mock.patch.object(greenlight._forge, "gh_find_fork_prs", return_value=([], True)):  # a list cut short may hide one
        assert orchestrate.branch_has_open_mr(row) is True
