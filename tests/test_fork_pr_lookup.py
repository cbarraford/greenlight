"""Regression tests for #893: fork clones where origin is your fork and upstream has gh-resolved = base."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement
import ade_common
import adopt
import audit
import cleanup
import greenlight
from _gl import repo_config
from gl_core import forge as gl_forge

GIT_WHO = ("-c", "user.name=tester", "-c", "user.email=tester@example.com")


@pytest.fixture(autouse=True)
def _isolate_gl_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gl_home = tmp_path / "gl"
    monkeypatch.setenv("GREENLIGHT_HOME", str(gl_home))
    monkeypatch.setattr(greenlight, "STATE", gl_home)


def _git(path: str | Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(path), *GIT_WHO, *args], check=True, capture_output=True, text=True)
    return p.stdout.strip()


def _make_fork_checkout(tmp_path: Path, *, origin_url: str = "https://github.com/you/app.git",
                        upstream_url: str = "https://github.com/org/app.git",
                        resolved: str = "base", branch: str = "feat") -> dict[str, Path]:
    """Create a real git clone whose origin is a fork and upstream has gh-resolved = base, plus a linked worktree."""
    upstream_bare = tmp_path / "upstream.git"
    fork_bare = tmp_path / "fork.git"
    main = tmp_path / "main"
    wt = tmp_path / "wt"

    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(upstream_bare)], check=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(fork_bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    (main / "README.md").write_text("hello\n", encoding="utf-8")
    _git(main, "add", "README.md")
    _git(main, "commit", "-q", "-m", "initial")

    # Push initial commit to both bare repos, then advance upstream/main so origin/main is stale.
    _git(main, "remote", "add", "origin", str(fork_bare))
    _git(main, "remote", "add", "upstream", str(upstream_bare))
    _git(main, "push", "-q", "origin", "main")
    _git(main, "push", "-q", "upstream", "main")

    (main / "README.md").write_text("hello upstream\n", encoding="utf-8")
    _git(main, "commit", "-q", "-am", "upstream advance")
    _git(main, "push", "-q", "upstream", "main")
    _git(main, "fetch", "-q", "origin")
    _git(main, "fetch", "-q", "upstream")
    _git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(main, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")

    # Cut worktree from upstream/main and push branch to fork.
    _git(main, "worktree", "add", "-q", "-b", branch, str(wt), "upstream/main")
    (wt / "feature.txt").write_text("my change\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-q", "-m", "add feature")
    _git(wt, "push", "-q", "-u", "origin", branch)

    # Set GitHub URLs + gh-resolved as `gh repo fork --clone` does (with insteadOf left unset unless tests need local fetch).
    _git(main, "remote", "set-url", "origin", origin_url)
    _git(main, "remote", "set-url", "upstream", upstream_url)
    if resolved:
        _git(main, "config", "remote.upstream.gh-resolved", resolved)

    return {"main": main, "wt": wt, "fork_bare": fork_bare, "upstream_bare": upstream_bare}


def _gh_pr_node(number: int, *, branch: str, sha: str, head_repo: str | None, head_owner: str | None,
                cross: bool = True, state: str = "OPEN", author: str = "you", target: str = "main",
                target_oid: str = "base0", draft: bool = False, mergeable: str = "MERGEABLE",
                mss: str = "CLEAN", review_decision: str = "APPROVED",
                closing_issues: list[int] | None = None, merged_at: str | None = None) -> dict:
    hr = None if head_repo is None else {"name": head_repo.split("/", 1)[1], "nameWithOwner": head_repo}
    ho = None if head_owner is None else {"login": head_owner}
    return {
        "number": number,
        "url": f"https://github.com/org/app/pull/{number}",
        "title": f"PR #{number}",
        "body": f"Closes #{closing_issues[0]}" if closing_issues else "",
        "state": state,
        "isDraft": draft,
        "isCrossRepository": cross,
        "headRefName": branch,
        "headRefOid": sha,
        "headRepository": hr,
        "headRepositoryOwner": ho,
        "baseRefName": target,
        "baseRef": {"target": {"oid": target_oid}, "branchProtectionRule": {"requiredApprovingReviewCount": 0}},
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "mergedAt": merged_at,
        "closedAt": merged_at,
        "author": {"login": author, "avatarUrl": ""},
        "assignees": {"nodes": []},
        "labels": {"nodes": []},
        "milestone": None,
        "mergeable": mergeable,
        "mergeStateStatus": mss,
        "isInMergeQueue": False,
        "reviewDecision": review_decision,
        "reviewRequests": {"nodes": []},
        "latestOpinionatedReviews": {"nodes": [{"state": "APPROVED", "author": {"login": "reviewer"}}]},
        "latestReviews": [{"state": "APPROVED", "author": {"login": "reviewer"}}],
        "myReviews": {"totalCount": 0, "nodes": []},
        "reviews": {"totalCount": 0},
        "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "state": "SUCCESS",
            "contexts": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS",
                 "detailsUrl": "https://github.com/org/app/runs/1", "checkSuite": None},
            ]},
        }}}]},
        "closingIssuesReferences": [{"number": n} for n in (closing_issues or [])],
    }


def _install_gh_stub(monkeypatch: pytest.MonkeyPatch, *, prs: list[dict], viewer: str = "you") -> list[list[str]]:
    """Stand-in `gh` behind greenlight.run(): answers PR list, view, and GraphQL queries for org/app only."""
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            repo = cmd[cmd.index("-R") + 1]
            if repo != "org/app":
                return "[]"
            state = cmd[cmd.index("--state") + 1] if "--state" in cmd else "open"
            head = cmd[cmd.index("--head") + 1] if "--head" in cmd else None
            out = [p for p in prs
                   if (state == "all" or p["state"].lower() == state.lower())
                   and (head is None or p["headRefName"] == head)]
            return json.dumps(out)
        if cmd[:3] == ["gh", "pr", "view"]:
            num = int(cmd[3])
            repo = cmd[cmd.index("-R") + 1]
            if repo != "org/app":
                raise RuntimeError("not found")
            hit = next(p for p in prs if p["number"] == num)
            return json.dumps(hit)
        if cmd[:2] == ["gh", "api"] and "graphql" in cmd:
            kv = dict(a.split("=", 1) for i, a in enumerate(cmd) if i > 0 and cmd[i - 1] in ("-f", "-F") and "=" in a)
            owner, name = kv.get("owner"), kv.get("name") or kv.get("repo")
            if f"{owner}/{name}" != "org/app":
                return json.dumps({"data": {"viewer": {"login": viewer}, "repository": {"pullRequest": None}}})
            query = kv.get("query", "")
            repo_meta = {"defaultBranchRef": {"name": "main"}, "viewerDefaultMergeMethod": "MERGE",
                         "mergeCommitAllowed": True, "squashMergeAllowed": True, "rebaseMergeAllowed": True}
            if "pullRequest(number:" in query:
                n = int(kv.get("n") or kv.get("number"))
                pr = next((p for p in prs if p["number"] == n), None)
                repo_data = {**repo_meta, "pullRequest": pr}
                if "openPrs:" in query:
                    open_nodes = [p | {"closingIssuesReferences": {"nodes": p.get("closingIssuesReferences") or []}}
                                  for p in prs if p["state"] == "OPEN"]
                    repo_data["openPrs"] = {"pageInfo": {"hasNextPage": False}, "nodes": open_nodes}
                return json.dumps({"data": {"viewer": {"login": viewer}, "repository": repo_data}})
            # Batched branch lookup (gh_branch_prs / cleanup.prefetch)
            repo_data: dict = {}
            import re
            for m in re.finditer(r'(b\d+):\s*pullRequests\([^)]*headRefName:\s*(?:"([^"]+)"|\$(b\d+))', query):
                alias = m.group(1)
                branch = m.group(2) if m.group(2) is not None else kv[m.group(3)]
                repo_data[alias] = {"nodes": [p for p in prs if p["headRefName"] == branch]}
            return json.dumps({"data": {"repository": repo_data}})
        if cmd[:2] == ["gh", "api"] and cmd[-1] == "user":
            return json.dumps({"login": viewer})
        if cmd[:2] == ["gh", "api"] and "/rules/branches/" in cmd[-1]:
            return "[]"
        raise AssertionError(f"unexpected gh command: {cmd}")

    monkeypatch.setattr(greenlight, "run", fake_run)
    monkeypatch.setattr(audit, "_run", lambda cmd, timeout=90: fake_run(cmd))
    return calls


# ---- 1. Shared remote resolution: repo_config, ade_common, ade_basement, adopt ----

def test_remote_resolution_prefers_gh_resolved_base(tmp_path: Path):
    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]

    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.gh_resolved_bases(wt) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    assert repo_config.project_of(main) == "org/app"

    assert ade_common.base_remote(wt) == ("upstream", "https://github.com/org/app.git")
    assert ade_common._primary_remote_url(wt) == "https://github.com/org/app.git"
    assert ade_common.fork_origin(wt) == ("github.com", "you/app", "upstream", "org/app")
    assert ade_common.git_info(str(wt))["projectId"] == "git:github.com/org/app"
    assert ade_basement._forge_path(str(main)) == "org/app"

    # Non-base gh-resolved value ("other") overrides earlier base -> falls back to origin.
    _git(main, "config", "remote.upstream.gh-resolved", "other")
    assert repo_config.gh_resolved_bases(wt) == []
    assert repo_config.project_of(main) == "you/app"
    assert ade_common.base_remote(wt) == ("origin", "https://github.com/you/app.git")
    assert ade_common.fork_origin(wt) is None


def test_remote_resolution_ignores_same_repo_or_cross_host_and_handles_custom_name(tmp_path: Path):
    env = _make_fork_checkout(tmp_path, origin_url="https://github.com/org/app.git",
                              upstream_url="https://github.com/org/app.git")
    assert ade_common.fork_origin(env["wt"]) is None  # origin and upstream are the same repo

    # Cross-host remote is not a fork of origin on the same forge.
    _git(env["main"], "remote", "set-url", "origin", "https://gitlab.com/you/app.git")
    assert ade_common.fork_origin(env["wt"]) is None

    # Non-"upstream" remote name with gh-resolved = base works too.
    _git(env["main"], "remote", "set-url", "origin", "https://github.com/you/app.git")
    _git(env["main"], "remote", "rename", "upstream", "parent")
    assert repo_config.gh_resolved_bases(env["wt"]) == ["parent"]
    assert ade_common.fork_origin(env["wt"]) == ("github.com", "you/app", "parent", "org/app")


def test_repo_main_and_adopt_resolve_fork_checkout_to_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    monkeypatch.setattr(greenlight, "STATE", tmp_path / "gl")
    env = _make_fork_checkout(tmp_path)
    ade_basement.register(str(env["main"]))
    greenlight.REPO_MAIN.clear()
    assert greenlight.repo_main("org/app") == str(env["main"].resolve())

    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"repos": [{"id": str(env["main"]), "path": str(env["main"])}]})
    rmap = adopt.repo_map()
    assert "org/app" in rmap and "you/app" not in rmap


# ---- 2. End-to-end scan: finds fork PR on upstream, ignores same-repo / stranger PRs, merges on upstream ----

def test_scan_finds_fork_pr_on_upstream_and_merges_there(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "STATE", tmp_path / "gl")
    monkeypatch.setattr(greenlight, "ME", "you-gitlab")  # intentionally different from GitHub login "you"
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    target_oid = _git(wt, "rev-parse", "upstream/main")

    prs = [
        # Same branch name on upstream repo itself (isCrossRepository=False) — must NOT match fork checkout!
        _gh_pr_node(10, branch="feat", sha="1" * 40, head_repo="org/app", head_owner="org", cross=False, author="maintainer", target_oid=target_oid),
        # Same branch name from a stranger's fork — must NOT match!
        _gh_pr_node(11, branch="feat", sha="2" * 40, head_repo="stranger/app", head_owner="stranger", cross=True, author="stranger", target_oid=target_oid),
        # Our fork's PR — MUST match!
        _gh_pr_node(12, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, author="you", target_oid=target_oid),
    ]
    calls = _install_gh_stub(monkeypatch, prs=prs, viewer="you")

    info = ade_common.git_info(str(wt))
    main_info = ade_common.git_info(str(env["main"]))
    wts = [
        {**main_info, "id": str(env["main"]), "worktreeId": str(env["main"]), "displayName": "main", "comment": "", "agents": []},
        {**info, "id": str(wt), "worktreeId": str(wt), "displayName": "feat", "comment": "Ship feature", "agents": []},
    ]
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": wts})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    res = greenlight.scan(save=False)
    assert len(res["rows"]) == 1
    row = res["rows"][0]
    assert row["project"] == "org/app"
    assert row["mr"] is not None
    assert row["mr"]["iid"] == 12
    assert row["mr"]["pipeline"] == "success"
    assert row["mr"]["mergeable"] is True
    assert row["next"]["step"] == "merge"
    assert row["next"]["cmd"][:5] == ["gh", "pr", "merge", "12", "-R"]
    assert row["next"]["cmd"][5] == "org/app"
    # Every gh listing/PR query went to org/app, never to the fork you/app.
    assert not any("you/app" in " ".join(c) for c in calls)


def test_scan_upgrades_legacy_origin_project_id_and_handles_closed_or_deleted_fork_pr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "STATE", tmp_path / "gl")
    monkeypatch.setattr(greenlight, "ME", "you")
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")

    # Closed/merged PRs are NOT in open listing -> exercises _by_branch_forge and gh_branch_prs.
    # Put a newer stranger PR (#20) ahead of our merged PR (#19) whose fork was deleted (headRepository=None).
    prs = [
        _gh_pr_node(20, branch="feat", sha="9" * 40, head_repo="stranger/app", head_owner="stranger", cross=True, state="CLOSED", author="stranger"),
        _gh_pr_node(19, branch="feat", sha=sha, head_repo=None, head_owner="you", cross=True, state="MERGED", author="you",
                    merged_at="2099-01-01T00:00:00Z"),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")

    # Simulate legacy Orca returning origin's projectId (you/app) for this fork worktree.
    wts = [
        {"id": str(env["main"]), "worktreeId": str(env["main"]), "repoId": str(env["main"]), "path": str(env["main"]),
         "branch": "refs/heads/main", "isMainWorktree": True, "displayName": "main", "projectId": "git:github.com/you/app", "comment": "", "agents": []},
        {"id": str(wt), "worktreeId": str(wt), "repoId": str(env["main"]), "path": str(wt),
         "branch": "refs/heads/feat", "isMainWorktree": False, "displayName": "feat", "projectId": "git:github.com/you/app", "comment": "Fix", "agents": []},
    ]
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": wts})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    res = greenlight.scan(save=False)
    row = res["rows"][0]
    assert row["project"] == "org/app"
    assert row["mr"] is not None and row["mr"]["iid"] == 19 and row["mr"]["state"] == "merged"

    # Batched gh_branch_prs also skips #20 and finds #19 for you/app.
    batched = greenlight.gh_branch_prs("org/app", ["feat"], head_repo="you/app")
    assert batched == {"feat": 19}
    assert gl_forge.gh_matches_head_repo(prs[0], "you/app") is False
    assert gl_forge.gh_matches_head_repo(prs[1], "you/app") is True


def test_scan_does_not_match_same_repo_pr_for_fork_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "STATE", tmp_path / "gl")
    monkeypatch.setattr(greenlight, "ME", "you")
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    prs = [
        _gh_pr_node(30, branch="feat", sha="3" * 40, head_repo="org/app", head_owner="org", cross=False, author="you"),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    info = ade_common.git_info(str(wt))
    wts = [{**info, "id": str(wt), "worktreeId": str(wt), "displayName": "feat", "comment": "My fork work", "agents": []}]
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": wts})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    res = greenlight.scan(save=False)
    assert res["rows"][0]["project"] == "org/app"
    assert res["rows"][0]["mr"] is None


# ---- 3. Cleanup on fork checkout ----

def test_cleanup_queries_upstream_and_filters_by_fork_head_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    monkeypatch.setattr(greenlight, "STATE", tmp_path / "gl")
    monkeypatch.setattr(greenlight, "ME", "you-gitlab")
    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")

    # Intercept only `git fetch` to fetch from the local bare repos while keeping GitHub URLs intact.
    real_run = cleanup.run
    fetched_remotes: list[str] = []

    def local_fetch_run(cmd, cwd=None, timeout=60, check=True):
        if len(cmd) >= 4 and cmd[0] == "git" and "fetch" in cmd:
            rem = cmd[-1]
            fetched_remotes.append(rem)
            bare = env["fork_bare"] if rem == "origin" else env["upstream_bare"]
            return real_run(["git", "-C", str(wt), "fetch", "--quiet", str(bare), f"+refs/heads/*:refs/remotes/{rem}/*"],
                            cwd=cwd, timeout=timeout, check=check)
        return real_run(cmd, cwd=cwd, timeout=timeout, check=check)

    monkeypatch.setattr(cleanup, "run", local_fetch_run)
    repo = cleanup.Repo(str(wt))
    assert repo.error is None
    assert set(fetched_remotes) == {"origin", "upstream"}
    assert repo.project == "org/app"
    assert repo.remote == "upstream"
    assert repo.base == "upstream/main"
    assert repo.head_repo == "you/app"

    wt_rec = {"id": str(wt), "worktreeId": str(wt), "path": str(wt), "branch": "refs/heads/feat",
              "repoId": str(main), "isMainWorktree": False, "comment": "", "agents": []}

    # A merged same-repo PR (#40) and merged stranger fork PR (#41) with the same branch name must NOT remove our fork worktree!
    prs = [
        _gh_pr_node(40, branch="feat", sha="4" * 40, head_repo="org/app", head_owner="org", cross=False, state="MERGED", author="maintainer", merged_at="2099-01-01T00:00:00Z"),
        _gh_pr_node(41, branch="feat", sha="5" * 40, head_repo="stranger/app", head_owner="stranger", cross=True, state="MERGED", author="stranger", merged_at="2099-01-01T00:00:00Z"),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    repo.prefetch(["feat"])
    verdict, reason = cleanup.evaluate(wt_rec, repo, set(), allow_seed=False)
    assert verdict == "keep" and "#40" not in reason and "#41" not in reason

    # Open fork PR (#42) keeps the worktree.
    prs.append(_gh_pr_node(42, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, state="OPEN", author="you"))
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    repo.prefetch(["feat"])
    verdict, reason = cleanup.evaluate(wt_rec, repo, set(), allow_seed=False)
    assert verdict == "keep" and "#42 is open" in reason

    # Once our fork PR (#42) merges on upstream (even though origin/main is stale!), cleanup marks it as a candidate.
    prs[-1] = _gh_pr_node(42, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, state="MERGED", author="you", merged_at="2099-01-01T00:00:00Z")
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    monkeypatch.setattr(cleanup, "outside_agent", lambda *_a, **_k: None)
    repo.prefetch(["feat"])
    verdict, reason = cleanup.evaluate(wt_rec, repo, set(), allow_seed=False)
    assert verdict == "candidate" and "#42 merged" in reason


# ---- 4. Audit push gate, PR gate, and merge target refresh on fork checkout ----

def test_audit_origin_push_url_and_source_is_origin_on_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "STATE", tmp_path / "gl")
    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]

    # Fork with gh-resolved = base pointing to org/app -> pushing to origin (you/app) is allowed!
    assert audit.origin_push_url(str(wt), "org/app", "github") == "https://github.com/you/app.git"
    assert audit.target_remote(str(wt), "org/app", "github") == "upstream"
    assert audit.target_remote_url(str(wt), "org/app", "github") == "https://github.com/org/app.git"
    assert audit.base_ref(str(wt), "main") == "upstream/main"
    # Diff is against upstream/main (contains only feature.txt, NOT upstream's README.md change!).
    diff = audit.branch_diff(str(wt), "main")
    assert diff is not None and "feature.txt" in diff and "hello upstream" not in diff

    # Wrong scanned project -> refused (fail closed).
    assert audit.origin_push_url(str(wt), "other/app", "github") is None
    # Tampered origin pushurl pointing to a third repo -> refused (fail closed).
    _git(main, "remote", "set-url", "--push", "origin", "https://github.com/evil/app.git")
    assert audit.origin_push_url(str(wt), "org/app", "github") is None
    # Legitimate SSH pushurl for the SAME fork repo -> allowed!
    ssh_url = "git" + "@github.com:you/app.git"
    _git(main, "remote", "set-url", "--push", "origin", ssh_url)
    assert audit.origin_push_url(str(wt), "org/app", "github") == ssh_url
    _git(main, "config", "--unset", "remote.origin.pushurl")

    # source_is_origin for fork checkout: only PRs from you/app with isCrossRepository=True pass.
    sha = _git(wt, "rev-parse", "HEAD")
    prs = [
        _gh_pr_node(50, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True),
        _gh_pr_node(51, branch="feat", sha=sha, head_repo="stranger/app", head_owner="stranger", cross=True),
        _gh_pr_node(52, branch="feat", sha=sha, head_repo="org/app", head_owner="org", cross=False),
        _gh_pr_node(53, branch="feat", sha=sha, head_repo=None, head_owner="you", cross=True),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    assert audit.source_is_origin("org/app", 50, "github", origin_repo="you/app") is True
    assert audit.source_is_origin("org/app", 51, "github", origin_repo="you/app") is False
    assert audit.source_is_origin("org/app", 52, "github", origin_repo="you/app") is False
    assert audit.source_is_origin("org/app", 53, "github", origin_repo="you/app") is False  # deleted fork: fail closed

    refs50 = audit.forge_refs("org/app", 50, "github")
    assert refs50 is not None and refs50.ours is False and refs50.head_repo == "you/app"

    # REST fallback when GraphQL / `gh pr view` fails (hourly GraphQL limit exhausted).
    def rest_only(cmd, timeout=90):
        if cmd[:2] != ["gh", "api"] or "graphql" in cmd:
            return None
        if cmd[-1].endswith("/pulls/50"):
            return json.dumps({"state": "open", "head": {"sha": sha, "repo": {"id": 2, "full_name": "you/app"}},
                               "base": {"ref": "main", "repo": {"id": 1, "full_name": "org/app"}}})
        if cmd[-1].endswith("/pulls/51"):
            return json.dumps({"state": "open", "head": {"sha": sha, "repo": {"id": 3, "full_name": "stranger/app"}},
                               "base": {"ref": "main", "repo": {"id": 1, "full_name": "org/app"}}})
        if "/git/ref/heads/" in cmd[-1]:
            return json.dumps({"object": {"sha": "base1"}})
        return None

    with mock.patch.object(audit, "_run", side_effect=rest_only):
        assert audit.source_is_origin("org/app", 50, "github", origin_repo="you/app") is True
        assert audit.source_is_origin("org/app", 51, "github", origin_repo="you/app") is False
        rest_refs = audit.forge_refs("org/app", 50, "github")
        assert rest_refs == (sha, "main", "base1") and rest_refs.ours is False and rest_refs.head_repo == "you/app"


def test_audit_gate_push_and_create_draft_pr_on_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    upstream_main_sha = _git(wt, "rev-parse", "upstream/main")
    origin_main_sha = _git(wt, "rev-parse", "origin/main")
    assert upstream_main_sha != origin_main_sha  # prove origin/main is genuinely stale

    # 1. Pre-PR push gate checks target against upstream/main, pushes to origin (you/app).
    pre_pr_row = {"path": str(wt), "goal": "Add feature", "branch": "feat", "project": "org/app", "forge": "github"}
    seen_ls_remote: list[tuple[str, str]] = []

    def fake_remote_sha(_path, dest, branch):
        seen_ls_remote.append((dest, branch))
        if dest == "https://github.com/org/app.git" and branch == "main":
            return upstream_main_sha
        if dest == "https://github.com/you/app.git" and branch == "feat":
            return sha
        return None

    with (mock.patch.object(audit, "row_for", return_value=pre_pr_row),
          mock.patch.object(audit, "default_target", return_value="main"),
          mock.patch.object(audit, "remote_branch_sha", side_effect=fake_remote_sha),
          mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}),
          mock.patch.object(audit, "push_audited", return_value=0) as pushed):
        rc = audit.main(["gate", "push", "--path", str(wt), "--execute"])
    assert rc == 0
    assert pushed.call_args.kwargs["destination"] == "https://github.com/you/app.git"
    assert ("https://github.com/org/app.git", "main") in seen_ls_remote

    # 2. gate pr --execute verifies branch on origin and target on upstream, then opens PR with --head you:feat.
    pr_cmds: list[list[str]] = []
    meta = tmp_path / "pr_meta.json"
    meta.write_text(json.dumps({"title": "Add feature", "body": "Closes #1", "target": "main"}), encoding="utf-8")
    monkeypatch.setattr(greenlight, "run", lambda cmd, **_kw: (pr_cmds.append(list(cmd)), "https://github.com/org/app/pull/99")[1])
    with (mock.patch.object(audit, "row_for", return_value=pre_pr_row),
          mock.patch.object(audit, "remote_branch_sha", side_effect=fake_remote_sha),
          mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}),
          mock.patch.object(audit, "rescan")):
        assert audit.main(["gate", "pr", str(meta), "--path", str(wt), "--execute"]) == 0
    assert pr_cmds and pr_cmds[0][:8] == ["gh", "pr", "create", "--repo", "org/app", "--head", "you:feat", "--base"]

    # 3. Post-PR push gate accepts our fork PR (#60) and pushes to origin, while rejecting a stranger's (#61) or upstream PR (#62).
    (wt / "feature.txt").write_text("my change v2\n", encoding="utf-8")
    _git(wt, "commit", "-q", "-am", "v2")
    new_sha = _git(wt, "rev-parse", "HEAD")
    prs = [
        _gh_pr_node(60, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, target_oid=upstream_main_sha),
        _gh_pr_node(61, branch="feat", sha=sha, head_repo="stranger/app", head_owner="stranger", cross=True, target_oid=upstream_main_sha),
        _gh_pr_node(62, branch="feat", sha=sha, head_repo="org/app", head_owner="org", cross=False, target_oid=upstream_main_sha),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    for iid, expect_rc in ((60, 0), (61, 4), (62, 4)):
        scoped_row = {
            "path": str(wt), "goal": "Add feature", "branch": "feat", "project": "org/app", "forge": "github",
            "mr": {"iid": iid, "sha": sha, "source_branch": "feat", "target_branch": "main"},
        }
        with (mock.patch.object(audit, "row_for", return_value=scoped_row),
              mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}),
              mock.patch.object(audit, "push_audited", return_value=0) as pushed):
            rc = audit.main(["gate", "push", "--path", str(wt), "--execute"])
        assert rc == expect_rc, (iid, rc)
        assert pushed.called == (expect_rc == 0)
        if expect_rc == 0:
            assert pushed.call_args.kwargs["destination"] == "https://github.com/you/app.git"
            assert pushed.call_args.args[1] == new_sha
            _git(wt, "update-ref", "refs/remotes/origin/feat", sha)  # reset for next loop case

    # 4. fetch_mr_refs and _refresh_audit_target fetch target from upstream and source from origin.
    real_audit_git = audit.git

    def local_audit_git(path, *args, timeout=60):
        if args and args[0] == "fetch":
            # Redirect named remote fetch to the local bare repo while keeping GitHub URLs in git config.
            mapped = list(args)
            for idx, tok in enumerate(mapped):
                if tok == "origin":
                    mapped[idx] = str(env["fork_bare"])
                    break
                if tok == "upstream":
                    mapped[idx] = str(env["upstream_bare"])
                    break
            return real_audit_git(path, *mapped, timeout=timeout)
        return real_audit_git(path, *args, timeout=timeout)

    monkeypatch.setattr(audit, "git", local_audit_git)
    _git(wt, "update-ref", "refs/remotes/upstream/main", origin_main_sha)  # make local upstream/main stale
    assert audit.fetch_mr_refs(str(wt), {"project": "org/app", "forge": "github",
                                         "mr": {"target_branch": "main", "source_branch": "feat"}}) is True
    assert _git(wt, "rev-parse", "upstream/main") == upstream_main_sha

    _git(wt, "update-ref", "refs/remotes/upstream/main", origin_main_sha)
    refs60 = audit.forge_refs("org/app", 60, "github")
    audit._refresh_audit_target(str(wt), sha, "main", refs60, "org/app", 60, "github")
    assert _git(wt, "rev-parse", "upstream/main") == upstream_main_sha
