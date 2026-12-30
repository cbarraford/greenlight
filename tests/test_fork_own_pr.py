"""Fork clones (origin is your fork, upstream has gh-resolved = base): adopt, trust, Full send integrate/rebase,
and branch_has_open_mr for your own fork's PR (#1155)."""
from __future__ import annotations

import itertools
import json
import re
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
import fullsend
import greenlight
import orchestrate
import worktree_trust
from test_fork_base_remote import (
    _commit,
    _make_fetching_fork,
    _row,
)
from test_fork_pr_lookup import (  # noqa: F401 - the fixture is autouse
    _gh_pr_node,
    _git,
    _install_gh_stub,
    _isolate_gl_home,
    _make_fork_checkout,
)


@pytest.fixture
def fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    return _make_fetching_fork(tmp_path, monkeypatch)


@pytest.fixture
def plain(tmp_path: Path) -> dict[str, Path]:
    """The same two remotes, but upstream isn't the base: not a fork clone."""
    return _make_fork_checkout(tmp_path, resolved="")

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
    assert _git(dest, "rev-parse", "--symbolic-full-name", "my-feat@{u}") == "refs/remotes/origin/my-feat"
    assert _git(dest, "rev-parse", "my-feat@{u}") == own
    assert worktree_trust.is_untrusted_checkout(str(dest)) is False
    own2 = _commit(fork["fork_bare"], tmp_path / "scratch2", own, "refs/heads/my-feat", "mine2.txt")
    _git(dest, "fetch", "-q", "origin")
    assert _git(dest, "rev-parse", "my-feat@{u}") == own2
    _git(fork["fork_bare"], "update-ref", "-d", "refs/heads/my-feat")
    _git(dest, "fetch", "-q", "--prune", "origin")
    assert subprocess.run(["git", "-C", str(dest), "rev-parse", "--verify", "-q", "refs/remotes/origin/my-feat"], capture_output=True).returncode != 0


def test_adopt_on_a_plain_clone_never_checks_the_listed_commit(plain):
    main, wt = plain["main"], plain["wt"]
    _git(main, "remote", "set-url", "origin", str(plain["fork_bare"]))
    c = {"role": "author", "source_branch": "feat", "sha": "f" * 40, "iid": 1, "forge": "github", "fork": False}
    assert adopt._fetch_adopt_base(str(main), c, None) == ("refs/remotes/origin/feat", "feat", "feat", None)
    assert _git(wt, "rev-parse", "origin/feat") == _git(wt, "rev-parse", "HEAD")
    pr_sha = _commit(plain["fork_bare"], main.parent / "pr_scratch", _git(wt, "rev-parse", "HEAD"), "refs/pull/1/head", "pr.txt")
    base, want, upstream, tmp_ref = adopt._fetch_adopt_base(str(main), c | {"fork": True}, None)
    try:
        assert (base, want, upstream) == (pr_sha, "feat", None) and tmp_ref
    finally:
        if tmp_ref:
            _git(main, "update-ref", "-d", tmp_ref)


def test_fork_clone_covered_branch_only_matches_own_fork_pr(fork, monkeypatch):
    main = fork["main"]
    own_pr = {
        "key": "org/app!42", "project": "org/app", "project_id": None, "iid": 42, "forge": "github",
        "title": "My fork PR", "source_branch": "feat", "draft": False, "role": "author", "author": "you",
        "fork": True, "head_repo": "you/app", "updated_at": "2033-05-18T03:00:00Z", "sha": "a" * 40,
        "web_url": "https://github.com/org/app/pull/42",
    }
    stranger_pr = {
        "key": "org/app!43", "project": "org/app", "project_id": None, "iid": 43, "forge": "github",
        "title": "Stranger fork PR", "source_branch": "feat", "draft": False, "role": "review", "author": "stranger",
        "fork": True, "head_repo": "stranger/app", "updated_at": "2033-05-18T03:00:00Z", "sha": "b" * 40,
        "web_url": "https://github.com/org/app/pull/43", "_gh_login": "you", "_latest_reviews": [], "_review_requests": [],
    }
    own_pr2 = dict(own_pr, key="org/app!44", iid=44, title="My second fork PR")
    rows = [{"id": "w-feat", "name": "feat", "project": "org/app", "branch": "feat", "linked_mr": None, "mr": None}]
    monkeypatch.setattr(adopt, "repo_map", lambda: {"org/app": {"id": str(main), "path": str(main), "forge": "github"}})
    monkeypatch.setattr(adopt, "candidates", lambda *_a: ([dict(own_pr), dict(own_pr2), dict(stranger_pr)], True))
    monkeypatch.setattr(adopt, "checked_out", lambda _p: {"feat": str(fork["wt"])})
    real_fo = ade_common.fork_origin
    fo_calls = []
    monkeypatch.setattr(ade_common, "fork_origin", lambda p: (fo_calls.append(p), real_fo(p))[1])
    p = adopt.plan(rows, 1_999_999_940, now=2_000_000_000)
    by = {i["iid"]: (i["verdict"], i["reason"]) for i in p["items"]}
    assert by[42] == ("skip", "covered: a workspace already has it")
    assert by[44] == ("skip", "covered: a workspace already has it")
    assert by[43][0] == "create" and [c["name"] for c in p["create"]] == ["mr-43"]
    assert len(fo_calls) == 1, f"expected one cached fork_origin call per repo, got {len(fo_calls)}"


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


# ---- Full send integrate, rebase, and dispatch ----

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
