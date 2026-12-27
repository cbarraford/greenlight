"""Regression tests for #893: fork clones where origin is your fork and upstream has gh-resolved = base."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement
import ade_common
import adopt
import audit
import cleanup
import fullsend
import greenlight
from _gl import repo_config, ssh_util
from gl_core import forge as gl_forge
from gl_core import lifecycle as gl_lifecycle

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


def _page_slice(items: list[dict], first: int, after: str | None = None) -> dict:
    start = int(after.removeprefix("c:")) if after and after.startswith("c:") else 0
    chunk = items[start:start + first]
    end = start + len(chunk)
    has_next = end < len(items)
    return {"pageInfo": {"hasNextPage": has_next, "endCursor": f"c:{end}" if has_next else None}, "nodes": chunk}


def _install_gh_stub(monkeypatch: pytest.MonkeyPatch, *, prs: list[dict], viewer: str = "you") -> list[list[str]]:
    """Stand-in `gh` behind greenlight.run(): enforces limits, cursors, and repo matching for org/app only."""
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "pr", "list"]:
            repo = cmd[cmd.index("-R") + 1]
            if repo != "org/app":
                return "[]"
            state = cmd[cmd.index("--state") + 1] if "--state" in cmd else "open"
            head = cmd[cmd.index("--head") + 1] if "--head" in cmd else None
            limit = int(cmd[cmd.index("--limit") + 1]) if "--limit" in cmd else 30
            out = [p for p in prs
                   if (state == "all" or p["state"].lower() == state.lower())
                   and (head is None or p["headRefName"] == head)]
            return json.dumps(out[:limit])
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
            # Single paginated pullRequests([states: [...], ]headRefName: $branch, first: 100, after: $after, ...)
            if m_single := re.search(r"pullRequests\((?:states:\s*\[([^\]]+)\],\s*)?headRefName:\s*\$branch,\s*first:\s*(\d+)", query):
                branch = kv["branch"]
                want_states = {s.strip() for s in m_single.group(1).split(",")} if m_single.group(1) else None
                first = int(m_single.group(2))
                matching = [p for p in prs if p["headRefName"] == branch and (not want_states or p["state"] in want_states)]
                return json.dumps({"data": {"repository": {"pullRequests": _page_slice(matching, first, kv.get("after"))}}})
            # Batched branch lookup (gh_branch_prs / cleanup.prefetch)
            repo_data = {}
            for m in re.finditer(r'(b\d+):\s*pullRequests\(([^)]+)\)', query):
                alias, args_s = m.group(1), m.group(2)
                bm = re.search(r'headRefName:\s*(?:"([^"]+)"|\$(b\d+))', args_s)
                fm = re.search(r"first:\s*(\d+)", args_s)
                if not bm or not fm:
                    continue
                branch = bm.group(1) if bm.group(1) is not None else kv[bm.group(2)]
                matching = [p for p in prs if p["headRefName"] == branch]
                repo_data[alias] = _page_slice(matching, int(fm.group(1)))
            return json.dumps({"data": {"repository": repo_data}})
        if cmd[:2] == ["gh", "api"] and cmd[-1] == "user":
            return json.dumps({"login": viewer})
        if cmd[:2] == ["gh", "api"] and "/rules/branches/" in cmd[-1]:
            return "[]"
        if cmd[:2] == ["gh", "api"] and "/commits?" in cmd[-1]:
            # PR commits endpoint used by holds_tip()
            m_num = re.search(r"/pulls/(\d+)/commits", cmd[-1])
            pr = next((p for p in prs if p["number"] == int(m_num.group(1))), None) if m_num else None
            return json.dumps([[{"sha": pr["headRefOid"]}] if pr else []])
        raise AssertionError(f"unexpected gh command: {cmd}")

    monkeypatch.setattr(greenlight, "run", fake_run)
    monkeypatch.setattr(audit, "_run", lambda cmd, timeout=90: fake_run(cmd))
    return calls


# ---- 1. Shared remote resolution: repo_config, ade_common, ade_basement, adopt, lifecycle ----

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


def test_git_config_parsing_keeps_first_url_handles_mixed_case_and_worktree_config(tmp_path: Path):
    env = _make_fork_checkout(tmp_path, resolved="")
    main, wt = env["main"], env["wt"]

    # 1. Multi-URL remote: first url = wins (matching `git remote get-url`), not the added push mirror.
    _git(main, "remote", "set-url", "--add", "origin", "https://gitlab.com/you/mirror.git")
    assert repo_config.remote_of(main) == ("github.com", "you/app")
    assert ade_common.base_remote(wt) == ("origin", "https://github.com/you/app.git")

    # 2. Mixed-case [Remote "upstream"] and quoted url still resolve when gh-resolved = base.
    cfg = main / ".git" / "config"
    cfg.write_text(
        '[remote "origin"]\n\turl = "https://github.com/you/app.git"\n'
        '[Remote "upstream"]\n\turl = "https://github.com/org/app.git"\n\tgh-resolved = "base"\n',
        encoding="utf-8",
    )
    assert repo_config.gh_resolved_bases(wt) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    # 3. config.worktree is ignored unless extensions.worktreeConfig is true (last value wins; quotes & bare key supported).
    cfg.write_text(
        '[remote "origin"]\n\turl = https://github.com/you/app.git\n'
        '[remote "upstream"]\n\turl = https://github.com/org/app.git\n',
        encoding="utf-8",
    )
    wt_gitdir = Path((wt / ".git").read_text().split(":", 1)[1].strip())
    (wt_gitdir / "config.worktree").write_text('[remote "upstream"]\n\tgh-resolved = base\n', encoding="utf-8")
    (main / ".git" / "config.worktree").write_text('[remote "upstream"]\n\tgh-resolved = base\n', encoding="utf-8")
    assert repo_config.gh_resolved_bases(wt) == []
    assert repo_config.gh_resolved_bases(main) == []

    # Quoted "true" works, and a later "false" overrides it (matching Git's boolean parser).
    base_cfg = cfg.read_text()
    cfg.write_text(base_cfg + '[extensions]\n\tworktreeConfig = "true"\n', encoding="utf-8")
    assert repo_config.gh_resolved_bases(wt) == ["upstream"]
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    cfg.write_text(base_cfg + '[extensions]\n\tworktreeConfig = true\n\tworktreeConfig = false\n', encoding="utf-8")
    assert repo_config.gh_resolved_bases(wt) == []

    cfg.write_text(base_cfg + "[extensions]\n\tworktreeConfig\n", encoding="utf-8")
    assert repo_config.gh_resolved_bases(wt) == ["upstream"]

    # Numeric Git booleans (incl. octal leading zero) and single-line [extensions] section match `git config --type=bool`.
    for truthy in ("2", "01", "010"):
        cfg.write_text(base_cfg + f"[extensions]\n\tworktreeConfig = {truthy}\n", encoding="utf-8")
        assert repo_config.gh_resolved_bases(wt) == ["upstream"], truthy
    for falsy in ("00", "1_0"):  # 00 is false; Python underscore literal 1_0 is rejected by Git
        cfg.write_text(base_cfg + f"[extensions]\n\tworktreeConfig = {falsy}\n", encoding="utf-8")
        assert repo_config.gh_resolved_bases(wt) == [], falsy
    cfg.write_text(base_cfg + "[extensions]\n\tworktreeConfig = true\n\tworktreeConfig = 00\n", encoding="utf-8")
    assert repo_config.gh_resolved_bases(wt) == []
    cfg.write_text(base_cfg + "[extensions] worktreeConfig = true\n", encoding="utf-8")
    assert repo_config.gh_resolved_bases(wt) == ["upstream"]


def test_hostless_origin_agrees_across_repo_config_base_remote_and_audit(tmp_path: Path):
    env = _make_fork_checkout(tmp_path, origin_url=str(tmp_path / "local-mirror.git"),
                              upstream_url="https://github.com/org/app.git")
    main, wt = env["main"], env["wt"]

    for local_origin in (str(tmp_path / "local-mirror.git"), f"file://{tmp_path / 'local-mirror.git'}"):
        _git(main, "remote", "set-url", "origin", local_origin)
        assert repo_config.remote_of(main) == ("github.com", "org/app")
        assert ade_common.base_remote(wt) == ("upstream", "https://github.com/org/app.git")
        assert audit.target_remote(str(wt)) == "upstream"


def test_ssh_port_and_ssh_alias_origins_agree_across_repo_config_base_remote_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ssh_443 = "ssh://git" + "@ssh.github.com:443/you/app.git"
    env = _make_fork_checkout(tmp_path, origin_url=ssh_443, upstream_url="https://github.com/org/app.git")
    main, wt = env["main"], env["wt"]

    assert repo_config.remote_of(main) == ("github.com", "org/app")
    assert ade_common.base_remote(wt) == ("upstream", "https://github.com/org/app.git")
    assert audit.target_remote(str(wt)) == "upstream"

    # SSH Host alias (`git@github-work:you/app.git` -> HostName github.com) also agrees everywhere.
    alias_url = "git" + "@github-work:you/app.git"
    _git(main, "remote", "set-url", "origin", alias_url)
    monkeypatch.setattr(ssh_util, "ssh_hostname", lambda a: "github.com" if a == "github-work" else "")
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    assert ade_common.base_remote(wt) == ("upstream", "https://github.com/org/app.git")
    assert audit.target_remote(str(wt)) == "upstream"


def test_per_worktree_config_isolates_project_and_head_repo_across_worktrees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "ME", "you")
    env = _make_fork_checkout(tmp_path, resolved="")
    main, wt = env["main"], env["wt"]
    wt2 = tmp_path / "wt2"
    _git(main, "worktree", "add", "-q", "-b", "other", str(wt2), "upstream/main")
    sha = _git(wt, "rev-parse", "HEAD")

    # Enable extensions.worktreeConfig and set gh-resolved = base ONLY on wt (not main, not wt2).
    # Put wt2 LAST so repo-wide projects[rid] resolves to you/app while wt overrides to org/app!
    _git(main, "config", "extensions.worktreeConfig", "true")
    _git(wt, "config", "--worktree", "remote.upstream.gh-resolved", "base")

    prs = [
        _gh_pr_node(10, branch="feat", sha="1" * 40, head_repo="org/app", head_owner="org", cross=False, author="maintainer"),
        _gh_pr_node(12, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, author="you"),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    main_info = ade_common.git_info(str(main))
    wt_info = ade_common.git_info(str(wt))
    wt2_info = ade_common.git_info(str(wt2))
    main_rec = {**main_info, "id": str(main), "worktreeId": str(main), "displayName": "main", "comment": "", "agents": []}
    wt_rec = {**wt_info, "id": str(wt), "worktreeId": str(wt), "displayName": "feat", "comment": "Fix", "agents": []}
    wt2_rec = {**wt2_info, "id": str(wt2), "worktreeId": str(wt2), "displayName": "other", "comment": "Other", "agents": []}
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    # Order-independent: all three orderings keep wt on org/app (with _head_repo=you/app) and wt2 on you/app (with _head_repo="").
    for order in ([main_rec, wt_rec, wt2_rec], [main_rec, wt2_rec, wt_rec], [wt_rec, main_rec, wt2_rec]):
        monkeypatch.setattr(greenlight, "orca", lambda *a, wts=order, **k: {"worktrees": wts})
        res = greenlight.scan(save=False)
        by_name = {r["name"]: r for r in res["rows"]}
        assert by_name["feat"]["project"] == "org/app" and by_name["feat"]["_head_repo"] == "you/app"
        assert by_name["feat"]["mr"] is not None and by_name["feat"]["mr"]["iid"] == 12
        assert by_name["other"]["project"] == "you/app" and by_name["other"]["_head_repo"] == ""
        assert by_name["other"]["mr"] is None

    # Direct _row_head_repo fallback matches only when the row's project matches the checkout's upstream base.
    assert greenlight._row_head_repo({"forge": "github", "path": str(wt), "project": "org/app"}) == "you/app"
    assert greenlight._row_head_repo({"forge": "github", "path": str(wt), "project": "you/app"}) == ""
    assert greenlight._row_head_repo({"forge": "github", "path": str(wt), "project": "other/app"}) == ""
    # _row_project_and_fork mismatch guard: shared fork_by_repo does not leak into a row for an unrelated project.
    assert greenlight._row_project_and_fork(
        {"repoId": str(main), "path": str(wt2)}, {str(main): ("github", "other/app")},
        {str(main): ("github.com", "you/app", "upstream", "org/app")},
    ) == ("github", "other/app", "", "")


def test_cross_host_gh_resolved_keeps_origin_everywhere_and_custom_remote_name_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path, origin_url="https://gitlab.com/you/app.git",
                              upstream_url="https://github.com/org/app.git")
    main, wt = env["main"], env["wt"]

    # Cross-host remote with gh-resolved = base must NOT hijack a GitLab origin anywhere.
    assert ade_common.fork_origin(wt) is None
    assert ade_common.base_remote(wt) == ("origin", "https://gitlab.com/you/app.git")
    assert ade_common.git_info(str(wt))["projectId"] == "git:gitlab.com/you/app"
    assert repo_config.remote_of(main) == ("gitlab.com", "you/app")
    assert ade_basement._forge_path(str(main)) == "you/app"
    assert audit.target_remote(str(wt)) == "origin"
    assert greenlight._repo_default_branch(str(wt)) == "main"

    # Cleanup also stays on the GitLab origin instead of flipping to GitHub without head_repo filtering.
    real_run = cleanup.run
    monkeypatch.setattr(cleanup, "run", lambda cmd, **kw: (
        real_run(["git", "-C", str(wt), "fetch", "--quiet", str(env["fork_bare"]), "+refs/heads/*:refs/remotes/origin/*"], **kw)
        if len(cmd) >= 4 and cmd[0] == "git" and "fetch" in cmd else real_run(cmd, **kw)
    ))
    crepo = cleanup.Repo(str(wt))
    assert crepo.error is None and crepo.forge == "gitlab" and crepo.project == "you/app" and crepo.head_repo == ""

    # Same-repo upstream is not a cross-repo fork.
    _git(main, "remote", "set-url", "origin", "https://github.com/org/app.git")
    assert ade_common.fork_origin(wt) is None

    # Non-"upstream" remote name ("parent") with gh-resolved = base on same host works.
    _git(main, "remote", "set-url", "origin", "https://github.com/you/app.git")
    _git(main, "remote", "rename", "upstream", "parent")
    assert repo_config.gh_resolved_bases(wt) == ["parent"]
    assert ade_common.fork_origin(wt) == ("github.com", "you/app", "parent", "org/app")


def test_repo_main_adopt_and_lifecycle_base_id_resolve_fork_to_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path)
    main = env["main"]
    ade_basement.register(str(main))
    greenlight.REPO_MAIN.clear()
    greenlight.REPO_IDS.clear()
    assert greenlight.repo_main("org/app") == str(main.resolve())

    # lifecycle.base_id hashes the upstream repo (org/app), not the fork (you/app).
    expected_id = gl_lifecycle.base_id("org/app", "repo", gl=greenlight._SELF)
    assert expected_id is not None
    assert expected_id == hashlib.sha256(b"github.com/org/app").hexdigest()[:8]

    # adopt.repo_map resolves upstream both with fallback (no gitRemoteIdentity) AND when Orca sends origin's canonicalKey.
    for repo_rec in (
        {"id": str(main), "path": str(main)},
        {"id": str(main), "path": str(main), "gitRemoteIdentity": {"canonicalKey": "github.com/you/app"}},
    ):
        monkeypatch.setattr(greenlight, "orca", lambda *a, rec=repo_rec, **k: {"repos": [rec]})
        rmap = adopt.repo_map()
        assert "org/app" in rmap and "you/app" not in rmap


# ---- 2. End-to-end scan: fork PR lookup, closing issues, pagination, deleted forks, stack/verify ----

def test_scan_finds_fork_pr_on_upstream_and_merges_there(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "ME", "you-gitlab")  # intentionally different from GitHub login "you"
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    target_oid = _git(wt, "rev-parse", "upstream/main")

    prs = [
        _gh_pr_node(10, branch="feat", sha="1" * 40, head_repo="org/app", head_owner="org", cross=False, author="maintainer", target_oid=target_oid),
        _gh_pr_node(11, branch="feat", sha="2" * 40, head_repo="stranger/app", head_owner="stranger", cross=True, author="stranger", target_oid=target_oid),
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
    assert row["_head_repo"] == "you/app" and row["_base_remote"] == "upstream"
    assert row["mr"] is not None and row["mr"]["iid"] == 12
    assert row["mr"]["pipeline"] == "success" and row["mr"]["mergeable"] is True
    assert row["next"]["step"] == "merge"
    assert row["next"]["cmd"][:6] == ["gh", "pr", "merge", "12", "-R", "org/app"]
    assert not any("you/app" in " ".join(c) for c in calls)


def test_scan_closing_issue_matches_only_own_fork_pr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "ME", "you")
    env = _make_fork_checkout(tmp_path, branch="local-name")
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")

    # Both a stranger PR (#70) and our fork PR (#71) close issue #42; neither matches branch name "local-name".
    prs = [
        _gh_pr_node(70, branch="stranger-fix", sha="1" * 40, head_repo="stranger/app", head_owner="stranger",
                    cross=True, author="stranger", closing_issues=[42]),
        _gh_pr_node(71, branch="fork-fix", sha=sha, head_repo="you/app", head_owner="you",
                    cross=True, author="you", closing_issues=[42]),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    info = ade_common.git_info(str(wt))
    wts = [{**info, "id": str(wt), "worktreeId": str(wt), "displayName": "local-name",
            "comment": "Merge MR for #42: fix issue", "agents": []}]
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": wts})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    res = greenlight.scan(save=False)
    assert res["rows"][0]["mr"] is not None and res["rows"][0]["mr"]["iid"] == 71


def test_scan_upgrades_legacy_origin_project_id_and_requires_commit_proof_for_deleted_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "ME", "you")
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")

    # 1. Deleted fork PR (#19) whose commit matches our tip -> found even behind a newer stranger PR (#20).
    prs = [
        _gh_pr_node(20, branch="feat", sha="9" * 40, head_repo="stranger/app", head_owner="stranger", cross=True, state="CLOSED", author="stranger"),
        _gh_pr_node(19, branch="feat", sha=sha, head_repo=None, head_owner="you", cross=True, state="MERGED", author="you",
                    merged_at="2099-01-01T00:00:00Z"),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    wts = [
        {"id": str(env["main"]), "worktreeId": str(env["main"]), "repoId": str(env["main"]), "path": str(env["main"]),
         "branch": "refs/heads/main", "isMainWorktree": True, "displayName": "main", "projectId": "git:github.com/you/app", "comment": "", "agents": []},
        {"id": str(wt), "worktreeId": str(wt), "repoId": str(env["main"]), "path": str(wt),
         "branch": "refs/heads/feat", "isMainWorktree": False, "displayName": "feat", "projectId": "git:github.com/you/app", "comment": "Fix", "agents": []},
    ]
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": wts})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    res = greenlight.scan(save=False)
    assert res["rows"][0]["project"] == "org/app"
    assert res["rows"][0]["mr"] is not None and res["rows"][0]["mr"]["iid"] == 19

    # 2. Deleted fork PR (#21) from an unrelated old fork (different SHA, not in our history) must NOT match!
    (greenlight.STATE / greenlight.MR_CACHE).unlink(missing_ok=True)
    prs[1] = _gh_pr_node(21, branch="feat", sha="8" * 40, head_repo=None, head_owner="you", cross=True, state="MERGED", author="you",
                         merged_at="2099-01-01T00:00:00Z")
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    assert gl_forge.gh_matches_head_repo(prs[1], "you/app") is False
    assert gl_forge.gh_deleted_fork_owner_match(prs[1], "you/app") is True
    res2 = greenlight.scan(save=False)
    assert res2["rows"][0]["mr"] is None


def test_fork_branch_lookup_paginates_past_100_strangers_and_never_caches_truncated_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "ME", "you")
    env = _make_fork_checkout(tmp_path, branch="patch-1")
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")

    # 1. Deleted-fork candidate on truncated page 1 must NOT hide exact match #111 on page 2.
    deleted_p1 = _gh_pr_node(9999, branch="patch-1", sha="d" * 40, head_repo=None, head_owner="you",
                             cross=True, state="CLOSED", author="you")
    strangers = [
        _gh_pr_node(2000 - i, branch="patch-1", sha=f"{i + 1:040x}", head_repo=f"s{i}/app", head_owner=f"s{i}",
                    cross=True, state="CLOSED", author=f"s{i}")
        for i in range(110)
    ]
    ours = _gh_pr_node(111, branch="patch-1", sha=sha, head_repo="you/app", head_owner="you",
                       cross=True, state="MERGED", author="you", merged_at="2099-01-01T00:00:00Z")
    _install_gh_stub(monkeypatch, prs=[deleted_p1, *strangers, ours], viewer="you")

    # Batched gh_branch_prs (first: 20) omits truncated "patch-1" even with deleted_p1 on page 1.
    assert greenlight.gh_branch_prs("org/app", ["patch-1"], head_repo="you/app") == {}

    # Single-branch paginated lookup skips deleted_p1 and finds exact match PR #111 on page 2!
    cache = greenlight.MrCache(force_refresh=False)
    scanner = greenlight.RowScanner(({}, {}, {}, {}), cache, {}, {}, {}, False)
    row = {"id": str(wt), "name": "patch-1", "path": str(wt), "branch": "patch-1", "project": "org/app",
           "forge": "github", "repo_id": str(env["main"]), "goal": "", "comment": "", "linked_mr": None,
           "_head_repo": "you/app", "_base_remote": "upstream"}
    mr = scanner.find_mr(row)
    assert mr is not None and mr["iid"] == 111

    # 2. Real max_pages exhaustion (>500 stranger PRs, plus a page-1 deleted-fork candidate): returns None WITHOUT caching a false miss!
    overflow = [
        deleted_p1,
        *(
            _gh_pr_node(5000 - i, branch="patch-1", sha=f"{i + 1:040x}", head_repo=f"s{i}/app", head_owner=f"s{i}",
                        cross=True, state="CLOSED", author=f"s{i}")
            for i in range(505)
        ),
    ]
    _install_gh_stub(monkeypatch, prs=overflow, viewer="you")
    cache2 = greenlight.MrCache(force_refresh=False)
    scanner2 = greenlight.RowScanner(({}, {}, {}, {}), cache2, {}, {}, {}, False)
    assert scanner2.by_branch(row, "patch-1", head_sha=sha, head_repo="you/app") is None
    assert cache2.get_branch("github", "org/app", greenlight.branch_cache_key("patch-1", "you/app"), sha) is greenlight._BRANCH_MISS

    # 3. Missing or repeated endCursor stops safely with truncated=True (no infinite loop, no poisoned cache).
    monkeypatch.setattr(greenlight, "run", lambda _cmd, **_kw: json.dumps({
        "data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": None}, "nodes": [deleted_p1]}}},
    }))
    hits_null, trunc_null = gl_forge.gh_find_fork_prs("org/app", "patch-1", "you/app", first_only=True, gl=greenlight._SELF)
    assert hits_null == [] and trunc_null is True

    monkeypatch.setattr(greenlight, "run", lambda _cmd, **_kw: json.dumps({
        "data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": "stuck"}, "nodes": []}}},
    }))
    hits_rep, trunc_rep = gl_forge.gh_find_fork_prs("org/app", "patch-1", "you/app", first_only=True, gl=greenlight._SELF)
    assert hits_rep == [] and trunc_rep is True


def test_scan_does_not_match_same_repo_pr_for_fork_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


def test_stack_step_and_carry_verify_use_upstream_base_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    old_sha = _git(wt, "rev-parse", "HEAD")

    # stack_step builds rebase command against upstream/<target>, never fork's stale origin/<target>.
    monkeypatch.setattr(greenlight, "repo_auto_stack", lambda _p: True)
    mr = {"iid": 80, "target_branch": "main", "_default_branch": "main",
          "_cascade": {"phase": "rebase", "parent": 79, "target": "main", "parent_sha": "abcdef1234567890"}}
    ws = {"project": "org/app", "forge": "github", "_base_remote": "upstream"}
    owner, action, _cmd = greenlight.stack_step(ws, mr)
    assert owner == "agent" and "git rebase --onto upstream/main abcdef123456" in action

    # _carry_verify compares against upstream/main (not stale origin/main).
    # Make a no-op rebase / identical-change commit onto upstream/main.
    _git(wt, "commit", "--amend", "-q", "-m", "add feature (reworded)")
    new_sha = _git(wt, "rev-parse", "HEAD")
    assert new_sha != old_sha
    greenlight._ensure_state_dir()
    (greenlight.STATE / "verify.json").write_text(json.dumps({
        "org/app#80": {"sha": old_sha, "verdict": "pass", "round": 1, "ts": int(time.time()), "summary": "ok"},
    }), encoding="utf-8")
    moved = greenlight._carry_verify(
        "org/app",
        {"iid": 80, "sha": new_sha, "target_branch": "main", "head_pipeline": {"status": "success"}},
        {"path": str(wt), "_base_remote": "upstream"},
    )
    assert moved == "moved"


# ---- 3. Cleanup on fork checkout (including deleted-fork safety, pagination, and mr_cache seeding) ----

def test_cleanup_queries_upstream_paginates_and_blocks_unrelated_deleted_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(greenlight, "ME", "you-gitlab")
    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")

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
    assert repo.project == "org/app" and repo.remote == "upstream" and repo.base == "upstream/main" and repo.head_repo == "you/app"

    wt_rec = {"id": str(wt), "worktreeId": str(wt), "path": str(wt), "branch": "refs/heads/feat",
              "repoId": str(main), "isMainWorktree": False, "comment": "", "agents": []}

    # 1. Merged same-repo PR (#40), stranger fork PR (#41), AND an unrelated deleted-fork PR (#41b) with same owner
    #    must NOT remove our fork worktree (even though feat is pushed with -u to origin!).
    prs = [
        _gh_pr_node(40, branch="feat", sha="4" * 40, head_repo="org/app", head_owner="org", cross=False, state="MERGED", author="maintainer", merged_at="2099-01-01T00:00:00Z"),
        _gh_pr_node(41, branch="feat", sha="5" * 40, head_repo="stranger/app", head_owner="stranger", cross=True, state="MERGED", author="stranger", merged_at="2099-01-01T00:00:00Z"),
        _gh_pr_node(410, branch="feat", sha="6" * 40, head_repo=None, head_owner="you", cross=True, state="MERGED", author="you", merged_at="2099-01-01T00:00:00Z"),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    repo.prefetch(["feat"])
    verdict, reason = cleanup.evaluate(wt_rec, repo, set(), allow_seed=False)
    assert verdict == "keep" and "#40" not in reason and "#41" not in reason and "#410" not in reason

    # 2. Newer closed fork PR (#43) on page 1 + older OPEN fork PR (#42) past 35 strangers on page 2:
    #    prefetch MUST omit the truncated page so _gh_prs paginates and keeps the workspace!
    many_strangers = [
        _gh_pr_node(900 - i, branch="feat", sha=f"{i + 1:040x}", head_repo=f"s{i}/app", head_owner=f"s{i}",
                    cross=True, state="CLOSED", author=f"s{i}")
        for i in range(35)
    ]
    our_closed_newer = _gh_pr_node(43, branch="feat", sha=sha, head_repo="you/app", head_owner="you",
                                   cross=True, state="CLOSED", author="you", merged_at="2099-01-01T00:00:00Z")
    our_open = _gh_pr_node(42, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, state="OPEN", author="you")
    _install_gh_stub(monkeypatch, prs=[our_closed_newer, *many_strangers, our_open], viewer="you")
    repo.prefetch(["feat"])
    assert "feat" not in repo._gh_found  # truncated page omitted even though #43 was on page 1
    verdict, reason = cleanup.evaluate(wt_rec, repo, set(), allow_seed=False)
    assert verdict == "keep" and "#42 is open" in reason

    # 3. Truncated fork lookup (>500 PRs) MUST fail closed and refuse deletion — even if an approved-by-me OPEN PR is on page 1.
    overflow_strangers = [
        _gh_pr_node(5000 - i, branch="feat", sha=f"{i + 1:040x}", head_repo=f"s{i}/app", head_owner=f"s{i}",
                    cross=True, state="CLOSED", author=f"s{i}")
        for i in range(505)
    ]
    approved_open = _gh_pr_node(44, branch="feat", sha=sha, head_repo="you/app", head_owner="you",
                                cross=True, state="OPEN", author="collab")
    approved_open["latestReviews"] = [{"state": "APPROVED", "author": {"login": "you"}}]
    for page1_pr in (our_closed_newer, approved_open):
        _install_gh_stub(monkeypatch, prs=[page1_pr, *overflow_strangers], viewer="you")
        repo.prefetch(["feat"])
        verdict, reason = cleanup.evaluate(wt_rec, repo, set(), allow_seed=False)
        assert verdict == "skip" and "truncated" in reason

    # 4. Once our fork PR (#42) merges on upstream (even while origin/main is stale), cleanup marks it as a candidate.
    our_merged = _gh_pr_node(42, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, state="MERGED", author="you", merged_at="2099-01-01T00:00:00Z")
    _install_gh_stub(monkeypatch, prs=[*many_strangers, our_merged], viewer="you")
    monkeypatch.setattr(cleanup, "outside_agent", lambda *_a, **_k: None)
    repo.prefetch(["feat"])
    verdict, reason = cleanup.evaluate(wt_rec, repo, set(), allow_seed=False)
    assert verdict == "candidate" and "#42 merged" in reason

    # 5. _seed_from_mr_cache reads the fork-scoped branch cache key (not the unscoped upstream key).
    cleanup.clear_caches()
    greenlight._ensure_state_dir()
    bkey = greenlight.branch_cache_key("feat", "you/app")
    (greenlight.STATE / greenlight.MR_CACHE).write_text(json.dumps({
        "branches": {f"github:org/app:{bkey}": {"iid": None, "sha": sha, "at": time.time()}},
    }), encoding="utf-8")
    assert cleanup._seed_from_mr_cache(repo, str(wt), "feat", "feat", [], sha, time.time()) == []


# ---- 4. Audit push gate, PR gate, merge target refresh, and _review_subject on fork checkout ----

def test_audit_origin_push_url_and_source_is_origin_on_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]

    assert audit.origin_push_url(str(wt), "org/app", "github") == "https://github.com/you/app.git"
    assert audit.target_remote(str(wt), "org/app", "github") == "upstream"
    assert audit.target_remote_url(str(wt), "org/app", "github") == "https://github.com/org/app.git"
    assert audit.base_ref(str(wt), "main") == "upstream/main"
    diff = audit.branch_diff(str(wt), "main")
    assert diff is not None and "feature.txt" in diff and "hello upstream" not in diff

    # Wrong scanned project -> refused.
    assert audit.origin_push_url(str(wt), "other/app", "github") is None
    # Tampered origin pushurl pointing to a third repo OR directly to upstream org/app -> refused (even if gh-resolved is later unset)!
    for bad_pushurl in ("https://github.com/evil/app.git", "https://github.com/org/app.git"):
        _git(main, "remote", "set-url", "--push", "origin", bad_pushurl)
        assert audit.origin_push_url(str(wt), "org/app", "github") is None, bad_pushurl
    _git(main, "config", "--unset", "remote.upstream.gh-resolved")
    assert audit.origin_push_url(str(wt), "org/app", "github") is None
    _git(main, "config", "remote.upstream.gh-resolved", "base")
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
    assert audit.source_is_origin("org/app", 53, "github", origin_repo="you/app") is False

    refs50 = audit.forge_refs("org/app", 50, "github")
    assert refs50 is not None and refs50.ours is False and refs50.head_repo == "you/app"

    # REST fallback (incl. missing base.repo.id failing closed).
    def rest_only(cmd, timeout=90):
        if cmd[:2] != ["gh", "api"] or "graphql" in cmd:
            return None
        if cmd[-1].endswith("/pulls/50"):
            return json.dumps({"state": "open", "head": {"sha": sha, "repo": {"id": 2, "full_name": "you/app"}},
                               "base": {"ref": "main", "repo": {"id": 1, "full_name": "org/app"}}})
        if cmd[-1].endswith("/pulls/51"):
            return json.dumps({"state": "open", "head": {"sha": sha, "repo": {"id": 3, "full_name": "stranger/app"}},
                               "base": {"ref": "main", "repo": {"id": 1, "full_name": "org/app"}}})
        if cmd[-1].endswith("/pulls/54"):
            return json.dumps({"state": "open", "head": {"sha": sha, "repo": {"id": 2, "full_name": "you/app"}},
                               "base": {"ref": "main", "repo": {}}})  # missing base repo id
        if "/git/ref/heads/" in cmd[-1]:
            return json.dumps({"object": {"sha": "base1"}})
        return None

    with mock.patch.object(audit, "_run", side_effect=rest_only):
        assert audit.source_is_origin("org/app", 50, "github", origin_repo="you/app") is True
        assert audit.source_is_origin("org/app", 51, "github", origin_repo="you/app") is False
        assert audit.source_is_origin("org/app", 54, "github", origin_repo="you/app") is False
        rest_refs = audit.forge_refs("org/app", 50, "github")
        assert rest_refs == (sha, "main", "base1") and rest_refs.ours is False and rest_refs.head_repo == "you/app"


def test_audit_pre_pr_push_and_gate_pr_on_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    upstream_main_sha = _git(wt, "rev-parse", "upstream/main")
    assert upstream_main_sha != _git(wt, "rev-parse", "origin/main")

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
        assert audit.main(["gate", "push", "--path", str(wt), "--execute"]) == 0
    assert pushed.call_args.kwargs["destination"] == "https://github.com/you/app.git"
    assert ("https://github.com/org/app.git", "main") in seen_ls_remote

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


def test_audit_post_pr_push_gate_on_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    upstream_main_sha = _git(wt, "rev-parse", "upstream/main")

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
            _git(wt, "update-ref", "refs/remotes/origin/feat", sha)


def test_audit_ref_refresh_and_review_subject_use_upstream_on_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    upstream_main_sha = _git(wt, "rev-parse", "upstream/main")
    origin_main_sha = _git(wt, "rev-parse", "origin/main")

    prs = [_gh_pr_node(60, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, target_oid=upstream_main_sha)]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")

    real_audit_git = audit.git

    def local_audit_git(path, *args, timeout=60):
        if args and args[0] == "fetch":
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
    _git(wt, "update-ref", "refs/remotes/upstream/main", origin_main_sha)
    assert audit.fetch_mr_refs(str(wt), {"project": "org/app", "forge": "github",
                                         "mr": {"target_branch": "main", "source_branch": "feat"}}) is True
    assert _git(wt, "rev-parse", "upstream/main") == upstream_main_sha

    _git(wt, "update-ref", "refs/remotes/upstream/main", origin_main_sha)
    refs60 = audit.forge_refs("org/app", 60, "github")
    audit._refresh_audit_target(str(wt), sha, "main", refs60, "org/app", 60, "github")
    assert _git(wt, "rev-parse", "upstream/main") == upstream_main_sha

    # _review_subject also resolves upstream/main instead of stale origin/main.
    row = {"path": str(wt), "branch": "feat", "project": "org/app", "forge": "github",
           "mr": {"iid": 60, "role": "author", "sha": sha, "target_branch": "main"}}
    with (mock.patch.object(audit, "row_for", return_value=row),
          mock.patch.object(fullsend, "is_member", return_value=True),
          mock.patch.object(fullsend, "rebase_identity", return_value=("id",))):
        subj = audit._review_subject(str(wt), "main")
    assert subj is not None and subj[1][0] == upstream_main_sha


# ---- 6. Verification defect regressions: adopt, prompts/base_ref, saved overrides, own-fork trust ----

def test_adopt_create_on_fork_fetches_upstream_and_verifies_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import worktree_trust

    env = _make_fork_checkout(tmp_path)
    main, upstream_bare, fork_bare = env["main"], env["upstream_bare"], env["fork_bare"]
    upstream_main_sha = _git(main, "rev-parse", "upstream/main")

    # Make distinct commits: review #22 on upstream vs decoy #22 on fork; same-repo upstream branch; own fork branch; stranger fork #25.
    scratch = tmp_path / "scratch-work"
    _git(tmp_path, "clone", "-q", str(upstream_bare), str(scratch))
    _git(scratch, "checkout", "-q", "-b", "review-pr", upstream_main_sha)
    (scratch / "rev.txt").write_text("upstream review #22\n", encoding="utf-8")
    _git(scratch, "add", "rev.txt")
    _git(scratch, "commit", "-q", "-m", "upstream review 22")
    upstream_rev_sha = _git(scratch, "rev-parse", "HEAD")
    _git(scratch, "push", "-q", str(upstream_bare), "HEAD:refs/pull/22/head")

    _git(scratch, "checkout", "-q", "-b", "fork-decoy", upstream_main_sha)
    (scratch / "decoy.txt").write_text("fork decoy #22\n", encoding="utf-8")
    _git(scratch, "add", "decoy.txt")
    _git(scratch, "commit", "-q", "-m", "fork decoy 22")
    _git(scratch, "push", "-q", str(fork_bare), "HEAD:refs/pull/22/head")

    _git(scratch, "checkout", "-q", "-b", "up-own", upstream_main_sha)
    (scratch / "up_own.txt").write_text("my branch on upstream\n", encoding="utf-8")
    _git(scratch, "add", "up_own.txt")
    _git(scratch, "commit", "-q", "-m", "my branch on upstream")
    up_own_sha = _git(scratch, "rev-parse", "HEAD")
    _git(scratch, "push", "-q", str(upstream_bare), "HEAD:refs/heads/up-own")

    _git(scratch, "checkout", "-q", "-b", "my-fork-feat", upstream_main_sha)
    (scratch / "my_fork.txt").write_text("my branch on fork\n", encoding="utf-8")
    _git(scratch, "add", "my_fork.txt")
    _git(scratch, "commit", "-q", "-m", "my branch on fork")
    my_fork_sha = _git(scratch, "rev-parse", "HEAD")
    _git(scratch, "push", "-q", str(fork_bare), "HEAD:refs/heads/my-fork-feat")

    _git(scratch, "checkout", "-q", "-b", "stranger-fork", upstream_main_sha)
    (scratch / "stranger.txt").write_text("stranger fork #25\n", encoding="utf-8")
    _git(scratch, "add", "stranger.txt")
    _git(scratch, "commit", "-q", "-m", "stranger fork 25")
    stranger_sha = _git(scratch, "rev-parse", "HEAD")
    _git(scratch, "push", "-q", str(upstream_bare), "HEAD:refs/pull/25/head")

    # Route `git fetch` for origin/upstream to the real bare repos while keeping https://github.com/... remote URLs intact.
    real_adopt_git = adopt.git

    def local_adopt_git(path, *args, check=True):
        if args and args[0] == "fetch":
            mapped = list(args)
            for idx, tok in enumerate(mapped):
                if tok == "origin":
                    mapped[idx] = str(fork_bare)
                    break
                if tok == "upstream":
                    mapped[idx] = str(upstream_bare)
                    break
            return real_adopt_git(path, *mapped, check=check)
        return real_adopt_git(path, *args, check=check)

    monkeypatch.setattr(adopt, "git", local_adopt_git)

    def fake_orca(*args):
        name = args[args.index("--name") + 1]
        base = args[args.index("--base-branch") + 1]
        dest = tmp_path / f"wt-{name}"
        _git(main, "worktree", "add", "-q", "-b", name, str(dest), base)
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    repo = {"id": str(main), "path": str(main), "forge": "github"}

    # 1. Review PR #22 fetches upstream's refs/pull/22/head (never fork's decoy #22) and marks untrusted.
    rev_cand = {"project": "org/app", "role": "review", "iid": 22, "title": "Review upstream",
                "source_branch": "colleague", "repo": repo, "sha": upstream_rev_sha, "forge": "github", "fork": True}
    rev_out = adopt.create(rev_cand)
    assert _git(Path(rev_out["path"]), "rev-parse", "HEAD") == upstream_rev_sha
    assert worktree_trust.is_untrusted_checkout(rev_out["path"]) is True

    # 2. Mismatched expected SHA fails closed AND cleans up refs/greenlight/adopt/*.
    bad_cand = {**rev_cand, "iid": 22, "sha": "f" * 40}
    with pytest.raises(RuntimeError, match="expected ffffffffffff"):
        adopt.create(bad_cand)
    assert _git(main, "for-each-ref", "refs/greenlight/adopt") == ""
    with pytest.raises(RuntimeError, match="expected aaaaaaaaaaaa"):
        adopt._verify_fetched_sha("not-a-sha", "a" * 40, "upstream refs/pull/22/head")

    # 3. Author's same-repo PR on upstream fetches refs/heads/up-own from upstream and stays trusted.
    up_cand = {"project": "org/app", "role": "author", "iid": 23, "title": "Upstream branch",
               "source_branch": "up-own", "repo": repo, "sha": up_own_sha, "forge": "github", "fork": False}
    up_out = adopt.create(up_cand)
    assert _git(Path(up_out["path"]), "rev-parse", "HEAD") == up_own_sha
    assert worktree_trust.is_untrusted_checkout(up_out["path"]) is False

    # 4. Author's own fork PR fetches origin/my-fork-feat, tracks origin, and stays trusted.
    fork_cand = {"project": "org/app", "role": "author", "iid": 24, "title": "My fork PR",
                 "source_branch": "my-fork-feat", "repo": repo, "sha": my_fork_sha, "forge": "github",
                 "fork": True, "head_repo": "you/app"}
    fork_out = adopt.create(fork_cand)
    assert _git(Path(fork_out["path"]), "rev-parse", "HEAD") == my_fork_sha
    assert _git(Path(fork_out["path"]), "rev-parse", "--abbrev-ref", "HEAD@{u}") == "origin/my-fork-feat"
    assert worktree_trust.is_untrusted_checkout(fork_out["path"]) is False

    # 5. Author PR from a different fork fetches pull ref from upstream and stays untrusted.
    other_cand = {"project": "org/app", "role": "author", "iid": 25, "title": "Other fork PR",
                  "source_branch": "stranger-fork", "repo": repo, "sha": stranger_sha, "forge": "github",
                  "fork": True, "head_repo": "other/app"}
    other_out = adopt.create(other_cand)
    assert _git(Path(other_out["path"]), "rev-parse", "HEAD") == stranger_sha
    assert worktree_trust.is_untrusted_checkout(other_out["path"]) is True


def test_prompts_review_scope_and_base_refs_use_upstream_on_fork(tmp_path: Path):
    import local_gates
    import orchestrate
    import prompt_store
    import ws_state

    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    upstream_main_sha = _git(wt, "rev-parse", "upstream/main")
    origin_main_sha = _git(wt, "rev-parse", "origin/main")
    assert upstream_main_sha != origin_main_sha

    mr = {
        "iid": 42, "ref": "#42", "web_url": "https://github.com/org/app/pull/42", "title": "Fix bug",
        "source_branch": "feat", "target_branch": "main", "sha": sha, "role": "author", "conflicts": True,
    }
    row = {"id": str(wt), "name": "feat", "path": str(wt), "branch": "feat", "project": "org/app",
           "forge": "github", "goal": "Fix #1", "mr": mr}

    # Base refs and touched-file diffs measure against upstream/main, excluding upstream_only.txt from stale origin/main.
    assert repo_config.base_remote_name(wt) == "upstream"
    assert ws_state.base_ref(str(wt), mr) == "upstream/main"
    assert ws_state.touched(row) == ["feature.txt"]
    assert local_gates.base_ref(str(wt), "main") == "upstream/main"
    assert local_gates.touched(str(wt), "main") == ["feature.txt"]
    assert fullsend.conflict_target(row) == upstream_main_sha

    # Conflict, review, and verify prompts all fetch both origin and upstream and name upstream/main instead of origin/main.
    for kind in ("conflicts", "review", "verify"):
        text, _ = prompt_store.filled_prompt(row, kind)
        assert "upstream/main" in text, (kind, text)
        assert "origin/main" not in text, (kind, text)
        assert "git fetch --multiple origin upstream" in text, (kind, text)

    # Custom saved prompt with `git fetch origin {target}` is also rewritten to `git fetch upstream main`.
    custom = greenlight.STATE / "prompts" / "app" / "conflicts.md"
    custom.parent.mkdir(parents=True, exist_ok=True)
    custom.write_text("git fetch origin {target} && git merge origin/{target}\n", encoding="utf-8")
    custom_text, own = prompt_store.filled_prompt(row, "conflicts")
    assert own is True and custom_text == "git fetch upstream main && git merge upstream/main"
    custom.unlink()

    # Full-send conflict rewrite replaces step 2 and names explicit fetch of origin + upstream.
    conflicts_text, _ = prompt_store.filled_prompt(row, "conflicts")
    fs_conflicts = orchestrate._conflict_prompt({**row, "_fs_generation": "gen1"}, conflicts_text)
    assert "fullsend.py integrate --full-send-generation gen1" in fs_conflicts
    assert "Merge upstream/main" not in fs_conflicts
    assert "git fetch --multiple origin upstream" in fs_conflicts

    # Full-send CI text and orchestrate._review_round also fetch and target upstream/main.
    ci_text = prompt_store.full_send_ci("Fix CI.", "feat", "main", base_remote="upstream")
    assert "git fetch upstream main" in ci_text and "merge upstream/main in" in ci_text and "origin/main" not in ci_text
    rev_round = orchestrate._review_round(row, mr)
    assert f"git fetch upstream main && git merge-base upstream/main {sha}" in rev_round


def test_fork_checkout_loads_saved_origin_overrides_and_allows_update_reset(tmp_path: Path):
    import dash_settings

    env = _make_fork_checkout(tmp_path)
    main = env["main"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    # Legacy pre-upgrade overrides saved under origin's project (`you/app`).
    repo_config.set_override("you__app", "lifecycle.auto_merge", True)
    repo_config.set_override("by-host/github.com__you__app", "setup", "echo legacy-setup")

    # Both regular overrides and executable hooks still apply after resolving to `org/app`.
    assert repo_config.override_for(main, "org/app")["lifecycle"]["auto_merge"] is True
    assert repo_config.hook_override(main, "setup") == (True, "echo legacy-setup")
    explained = {r["key"]: r for r in repo_config.explain(main, "org/app")["keys"]}
    assert explained["lifecycle.auto_merge"]["value"] is True and explained["lifecycle.auto_merge"]["source"] == "you"
    assert explained["setup"]["value"] == "echo legacy-setup" and explained["setup"]["source"] == "you"

    # Updating saves under `org/app` and wins over the legacy fork override.
    stem, fb = dash_settings._choose_override_stem("lifecycle.auto_merge", False, "org/app", str(main))
    assert stem == "org__app"
    repo_config.set_override(stem, "lifecycle.auto_merge", False, fallback_stems=fb)
    assert repo_config.override_for(main, "org/app")["lifecycle"]["auto_merge"] is False

    # Executable hooks stay scoped to origin's by-host stem so forks with shared upstream never share hooks.
    hstem, hfb = dash_settings._choose_override_stem("setup", False, "org/app", str(main))
    assert hstem == "by-host/github.com__you__app"
    repo_config.set_override(hstem, "setup", "echo new-setup", fallback_stems=hfb)
    assert repo_config.hook_override(main, "setup") == (True, "echo new-setup")

    # Resetting walks top-down across both new and legacy fork layers (both hooks and lifecycle.*).
    for key in ("setup", "lifecycle.auto_merge", "lifecycle.auto_merge"):
        rstem, rfb = dash_settings._choose_override_stem(key, True, "org/app", str(main))
        repo_config.set_override(rstem, key, reset=True, fallback_stems=rfb)
    assert repo_config.hook_override(main, "setup") == (False, None)
    assert "auto_merge" not in (repo_config.override_for(main, "org/app").get("lifecycle") or {})

    # Renamed fork (`origin=you/my-app`, `upstream=org/app`) also retains a legacy bare basename override `my-app.json`.
    _git(main, "remote", "set-url", "origin", "https://github.com/you/my-app.git")
    repo_config.set_override("my-app", "lifecycle.auto_stack", True)
    assert repo_config.override_for(main, "org/app")["lifecycle"]["auto_stack"] is True


def test_own_fork_pr_stays_trusted_while_review_and_stranger_fork_stay_untrusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import worktree_trust

    monkeypatch.setattr(greenlight, "ME", "you")
    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")

    worktree_trust.mark_own_worktree(str(wt))
    prs = [_gh_pr_node(42, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, author="you")]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    info = ade_common.git_info(str(wt))
    wts = [{**info, "id": str(wt), "worktreeId": str(wt), "displayName": "feat", "comment": "Fix #1", "agents": []}]
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": wts})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    res = greenlight.scan(save=True)
    mr = res["rows"][0]["mr"]
    assert mr is not None and mr["fork"] is True and mr["role"] == "author" and mr["head_repo"] == "you/app"
    assert worktree_trust.is_untrusted_checkout(str(wt)) is False
    assert worktree_trust.trust_args("codex", str(wt)) != []

    # Stranger fork PR or review PR on the same checkout must still be untrusted.
    for bad_mr in (
        {**mr, "role": "review"},
        {**mr, "head_repo": "stranger/app"},
        {**mr, "head_repo": ""},
    ):
        (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{**res["rows"][0], "mr": bad_mr}]}), encoding="utf-8")
        assert worktree_trust.is_untrusted_checkout(str(wt)) is True
        assert worktree_trust.trust_args("codex", str(wt), bypass=True) == []


def test_fork_base_remote_across_intake_dwim_trees_tryout_rewrite_fullsend_orch_and_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    import dash_rpc.trees as trees
    import dwim
    import intake
    import local_gates
    import orchestrate
    import rewrite_review
    import tryout
    import worktree_trust

    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    upstream_main_sha = _git(wt, "rev-parse", "upstream/main")
    origin_main_sha = _git(wt, "rev-parse", "origin/main")
    assert upstream_main_sha != origin_main_sha

    # 1. intake.default_base prefers upstream/main even when refs/remotes/upstream/HEAD is absent and origin/HEAD exists!
    _git(main, "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
    assert intake.default_base(str(main)) == "upstream/main"
    fetched_remotes: list[tuple[str, ...]] = []
    real_adopt_git = adopt.git

    def track_git(path, *args, check=True):
        if args and args[0] == "fetch":
            fetched_remotes.append(args)
            return ""
        return real_adopt_git(path, *args, check=check)

    orca_calls: list[tuple[str, ...]] = []
    with (mock.patch.object(adopt, "git", side_effect=track_git),
          mock.patch.object(greenlight, "orca", side_effect=lambda *a: (orca_calls.append(a), {"worktree": {}})[1])):
        intake.create_ws({"name": "issue-9-fix", "id": "9", "title": "Fix", "goal": "Fix #9", "url": "https://x/9",
                          "ade": {"id": str(main), "path": str(main)}})
    assert fetched_remotes == [("fetch", "upstream")]
    assert orca_calls and orca_calls[0][orca_calls[0].index("--base-branch") + 1] == "upstream/main"

    # 2. dwim.card_diff and dash_rpc.trees (_branch_base + tree_diff) diff against upstream/main and label it "main".
    mr = {"iid": 42, "ref": "#42", "sha": sha, "source_branch": "feat", "target_branch": "main", "role": "author",
          "state": "opened", "conflicts": True}
    row = {"id": str(wt), "card": "feat", "name": "feat", "path": str(wt), "branch": "feat",
           "project": "org/app", "forge": "github", "mr": mr, "next": {"step": "ci_green", "owner": "agent"}}
    cd = dwim.card_diff("diff", [], row)
    assert cd is not None and [f["path"] for f in cd["files"]] == ["feature.txt"]
    with mock.patch.object(trees, "_scanned_row_for", return_value=row):
        td = trees.tree_diff(str(wt), "branch")
    assert td.get("base") == "main" and [f[0] for f in td.get("files") or []] == ["feature.txt"]

    # 3. tryout._target_of strips at most one matching prefix and _named_local_checks/_append_local_checks target upstream/main.
    assert tryout._target_of(wt, "upstream/main") == "main"
    assert tryout._target_of(wt, "upstream/origin/release") == "origin/release"
    assert tryout._target_of(wt, "origin/main") == "main"
    gate = {"name": "py", "cmd": "true", "argv": ["true"], "globs": ["feature.txt"], "timeout": 30, "on": ["verify"]}
    gate_up = {"name": "up", "cmd": "true", "argv": ["true"], "globs": ["upstream_only.txt"], "timeout": 30, "on": ["verify"]}
    with (mock.patch.object(audit, "row_for", return_value=row),
          mock.patch.object(local_gates, "declared", return_value={"gates": [gate, gate_up], "invalid": []})):
        picked = tryout._named_local_checks(wt, [], "local", "org/app#42", "upstream/main")
    assert [g["name"] for g in picked] == ["py"]
    bundle: dict = {"ok": True, "gates": [], "runner": "cache"}
    tryout._append_local_checks(bundle, wt, [gate], sha, "upstream/main", 60)
    assert bundle["ok"] is True and bundle["local_checks"] == {"py": "pass"}

    # 4. rewrite_review._binding verifies refs/remotes/upstream/main (not stale origin/main).
    _git(wt, "update-ref", "refs/remotes/origin/feat", sha)
    identity = {"generation": "g1", "remote": sha, "branch": "feat", "target": "main"}
    with (mock.patch.object(fullsend, "rebase_identity", return_value=identity),
          mock.patch.object(orchestrate, "last_builder", return_value="claude")):
        assert rewrite_review._binding(row, sha, origin_main_sha) is None
        bound = rewrite_review._binding(row, sha, upstream_main_sha)
    assert bound is not None and bound["onto"] == upstream_main_sha

    # 5. fullsend (_target_ref, _git_rebase_matches, hold_question, integrate, managed_rebase) & orchestrate (_recover_local, prebake_tryout).
    assert fullsend._target_ref(str(wt), "main") == "refs/remotes/upstream/main"
    with mock.patch.object(fullsend, "rebase_identity", return_value=identity), \
         mock.patch.object(fullsend, "_trace_branch", return_value=True):
        assert fullsend._git_rebase_matches(row, sha, origin_main_sha) is False
        assert fullsend._git_rebase_matches(row, sha, upstream_main_sha) is True
    hq = fullsend.hold_question(row, "diverged", sha)
    assert "1 commit on top of main" in hq  # against upstream/main (1 commit), NOT origin/main (2 commits)

    monkeypatch.chdir(wt)
    real_sub_run = subprocess.run
    intercepted: list[list[str]] = []

    def sub_wrapper(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] in (["git", "merge"], ["git", "rebase"]):
            intercepted.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)
        return real_sub_run(cmd, *a, **kw)

    with (mock.patch.object(audit, "row_for", return_value=row),
          mock.patch.object(fullsend, "generation", return_value="g1"),
          mock.patch.object(audit, "unread_row", return_value=False),
          mock.patch.object(orchestrate, "may_push", return_value=True),
          mock.patch.object(fullsend, "_integration_method", return_value="merge"),
          mock.patch.object(audit, "forge_refs", return_value=audit._ForgeRefs(sha, "main", upstream_main_sha, head_repo="you/app")),
          mock.patch.object(audit, "source_is_origin", return_value=True),
          mock.patch.object(fullsend, "conflict_target", return_value=upstream_main_sha),
          mock.patch.object(orchestrate, "held", return_value=False),
          mock.patch.object(orchestrate, "open_question", return_value=""),
          mock.patch.object(orchestrate, "parked", return_value=False),
          mock.patch.object(fullsend, "relation", return_value="synchronized"),
          mock.patch.object(subprocess, "run", side_effect=sub_wrapper)):
        assert fullsend.integrate("g1", sha) == 0
    assert intercepted and intercepted[-1][-1] == upstream_main_sha

    with (mock.patch.object(audit, "row_for", return_value=row),
          mock.patch.object(fullsend, "rebase_identity", return_value=identity),
          mock.patch.object(audit, "unread_row", return_value=False),
          mock.patch.object(orchestrate, "held", return_value=False),
          mock.patch.object(fullsend, "relation", return_value="synchronized"),
          mock.patch.object(fullsend, "_save_rebase"),
          mock.patch.object(subprocess, "run", side_effect=sub_wrapper)):
        assert fullsend.managed_rebase(expected="g1", head=sha, onto=upstream_main_sha) == 0
    assert intercepted[-1] == ["git", "rebase", upstream_main_sha]

    # orchestrate._recover_local passes upstream_main_sha to audit.push_objection, and prebake_tryout passes upstream/main.
    (wt / "feature.txt").write_text("ahead change\n", encoding="utf-8")
    _git(wt, "commit", "-q", "-am", "ahead")
    seen_targets: list[str] = []
    with (mock.patch.object(fullsend, "is_member", return_value=True),
          mock.patch.object(fullsend, "relation", return_value="ahead"),
          mock.patch.object(fullsend, "publication_undo", return_value=None),
          mock.patch.object(fullsend, "left_local", return_value=False),
          mock.patch.object(orchestrate, "may_push", return_value=True),
          mock.patch.object(orchestrate, "held", return_value=False),
          mock.patch.object(audit, "push_objection", side_effect=lambda _r, _h, t: (seen_targets.append(t), None)[1])):
        orchestrate._recover_local(row, {"dispatches": []})
    assert seen_targets == [upstream_main_sha]

    _git(wt, "reset", "-q", "--hard", sha)
    seen_bases: list[str] = []
    with (mock.patch.object(tryout, "make_plan", side_effect=lambda _p, base="": (seen_bases.append(base), {"required_gates": []})[1]),
          mock.patch.object(orchestrate, "_repo_supports_tryout", return_value=False)):
        orchestrate.prebake_tryout(row)
    assert seen_bases == ["upstream/main"]

    # 6. worktree_trust._is_foreign_base allows upstream/main, blocks flagged/review upstream refs and non-base remotes.
    assert worktree_trust._is_foreign_base(str(main), "upstream/main") is False
    _git(main, "update-ref", "refs/remotes/upstream/mr-9", upstream_main_sha)
    assert worktree_trust._is_foreign_base(str(main), "upstream/mr-9") is True
    _git(main, "update-ref", "refs/remotes/upstream/flagged-up", upstream_main_sha)
    worktree_trust.flag_untrusted_branch(str(main), "flagged-up")
    assert worktree_trust._is_foreign_base(str(main), "upstream/flagged-up") is True
    _git(main, "remote", "add", "stranger", "https://github.com/stranger/app.git")
    _git(main, "update-ref", "refs/remotes/stranger/main", upstream_main_sha)
    assert worktree_trust._is_foreign_base(str(main), "stranger/main") is True


def test_fullsend_integrate_on_own_fork_pr_and_refuses_stranger_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import orchestrate

    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    upstream_main_sha = _git(wt, "rev-parse", "upstream/main")
    _git(wt, "update-ref", "refs/remotes/origin/feat", sha)

    prs = [
        _gh_pr_node(70, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, target_oid=upstream_main_sha),
        _gh_pr_node(71, branch="feat", sha=sha, head_repo="stranger/app", head_owner="stranger", cross=True, target_oid=upstream_main_sha),
    ]
    perm = {"viewerPermission": "WRITE"}
    branch_info = {"protected": False, "commit": {"sha": sha}}
    base_calls = _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    base_run = greenlight.run

    def fork_gh_run(cmd, **kw):
        if cmd[:2] == ["gh", "api"] and re.fullmatch(r"repos/[^/]+/[^/]+/branches/[^/]+", cmd[-1]):
            if cmd[-1] != "repos/you/app/branches/feat":
                raise RuntimeError(f"branch not found on upstream: {cmd[-1]}")
            return json.dumps(branch_info)
        if cmd[:2] == ["gh", "api"] and "graphql" in cmd:
            kv = dict(a.split("=", 1) for i, a in enumerate(cmd) if i > 0 and cmd[i - 1] in ("-f", "-F") and "=" in a)
            if "viewerPermission" in kv.get("query", ""):
                return json.dumps({"data": {"repository": {
                    "viewerPermission": perm["viewerPermission"], "mergeCommitAllowed": True, "squashMergeAllowed": True,
                    "defaultBranchRef": {"name": "main", "branchProtectionRule": {"requiresLinearHistory": False}},
                }}})
        return base_run(cmd, **kw)

    monkeypatch.setattr(greenlight, "run", fork_gh_run)
    monkeypatch.setattr(audit, "_run", lambda cmd, timeout=90: fork_gh_run(cmd))

    own_mr = {"iid": 70, "ref": "#70", "sha": sha, "source_branch": "feat", "target_branch": "main",
              "target_oid": upstream_main_sha, "role": "author", "state": "opened", "conflicts": True,
              "fork": True, "head_repo": "you/app"}
    row = {"id": str(wt), "card": "feat", "name": "feat", "path": str(wt), "branch": "feat",
           "project": "org/app", "forge": "github", "mr": own_mr, "next": {"step": "no_conflicts", "owner": "agent"}}

    monkeypatch.chdir(wt)
    real_sub_run = subprocess.run
    git_ops: list[list[str]] = []

    def sub_wrapper(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] in (["git", "merge"], ["git", "rebase"]):
            git_ops.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)
        return real_sub_run(cmd, *a, **kw)

    identity = {"generation": "g1", "remote": sha, "branch": "feat", "target": "main"}
    # Real _integration_method, real audit.source_is_origin, real audit.forge_refs (no mocks on any of them!).
    with (mock.patch.object(audit, "row_for", return_value=row),
          mock.patch.object(fullsend, "generation", return_value="g1"),
          mock.patch.object(fullsend, "rebase_identity", return_value=identity),
          mock.patch.object(fullsend, "_save_rebase"),
          mock.patch.object(audit, "unread_row", return_value=False),
          mock.patch.object(orchestrate, "may_push", return_value=True),
          mock.patch.object(orchestrate, "held", return_value=False),
          mock.patch.object(orchestrate, "open_question", return_value=""),
          mock.patch.object(orchestrate, "parked", return_value=False),
          mock.patch.object(fullsend, "relation", return_value="synchronized"),
          mock.patch.object(subprocess, "run", side_effect=sub_wrapper)):
        # 1. Non-admin fork contributor -> managed rebase onto upstream_main_sha.
        assert fullsend.integrate("g1", sha) == 0
        assert git_ops[-1] == ["git", "rebase", upstream_main_sha]
        # 2. Admin contributor with merge commits allowed -> merge commit of upstream_main_sha.
        perm["viewerPermission"] = "ADMIN"
        with mock.patch.object(greenlight, "repo_merge_method", return_value="merge"):
            assert fullsend.integrate("g1", sha) == 0
        assert git_ops[-1][:2] == ["git", "merge"] and git_ops[-1][-1] == upstream_main_sha
        # 3. Protected fork branch is refused.
        branch_info["protected"] = True
        with pytest.raises(ValueError, match="Source branch protected or changed"):
            fullsend.integrate("g1", sha)
        branch_info["protected"] = False
    assert any(c[:3] == ["gh", "pr", "view"] and "headRepository" in c[-1] for c in base_calls)

    # 4. Stranger fork PR and missing head_repo are still refused.
    for bad_mr in ({**own_mr, "iid": 71, "head_repo": "stranger/app"}, {**own_mr, "head_repo": ""}):
        bad_row = {**row, "mr": bad_mr}
        with (mock.patch.object(audit, "row_for", return_value=bad_row),
              mock.patch.object(fullsend, "generation", return_value="g1"),
              mock.patch.object(audit, "unread_row", return_value=False),
              mock.patch.object(orchestrate, "may_push", return_value=True),
              pytest.raises(ValueError, match="Cannot integrate a fork")):
            fullsend.integrate("g1", sha)


def test_orchestrate_branch_has_open_mr_ignores_stranger_and_same_repo_prs_on_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    import orchestrate

    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    row = {"id": str(wt), "name": "feat", "path": str(wt), "branch": "feat", "project": "org/app", "forge": "github"}

    # Stranger fork PR, same-repo upstream PR, and closed own fork PR must NOT block dispatch.
    prs = [
        _gh_pr_node(81, branch="feat", sha="1" * 40, head_repo="stranger/app", head_owner="stranger", cross=True, state="OPEN"),
        _gh_pr_node(82, branch="feat", sha="2" * 40, head_repo="org/app", head_owner="org", cross=False, state="OPEN"),
        _gh_pr_node(83, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, state="CLOSED"),
    ]
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    assert orchestrate.branch_has_open_mr(row) is False

    # Once your own fork opens a PR on that branch, branch_has_open_mr returns True.
    prs.append(_gh_pr_node(84, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, state="OPEN"))
    _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    assert orchestrate.branch_has_open_mr(row) is True

    # Truncated open-PR listing fails closed rather than racing an unseen open PR.
    with mock.patch.object(greenlight._forge, "gh_find_fork_prs", return_value=([], True)):
        assert orchestrate.branch_has_open_mr(row) is True


def test_worktrunk_default_base_and_create_use_upstream_on_fork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import worktrunk

    env = _make_fork_checkout(tmp_path)
    main = env["main"]
    upstream_main_sha = _git(main, "rev-parse", "upstream/main")
    origin_main_sha = _git(main, "rev-parse", "origin/main")
    assert upstream_main_sha != origin_main_sha
    _git(main, "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")

    assert worktrunk._default_base(str(main)) == "upstream/main"

    # 1. With wt present: passes --base upstream/main when base is omitted on a fork clone.
    wt_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(worktrunk, "run", lambda _r, *a, **_kw: (wt_calls.append(a), "")[1])
    monkeypatch.setattr(worktrunk, "_switch_path", lambda _r, _b, _o: "/wt/new-up")
    assert worktrunk.create(str(main), "new-up") == "/wt/new-up"
    assert "--base" in wt_calls[0] and wt_calls[0][wt_calls[0].index("--base") + 1] == "upstream/main"

    # 2. When upstream uses `develop` (no HEAD/main/master), select upstream/develop (not stale origin/main).
    _git(main, "update-ref", "-d", "refs/remotes/upstream/main")
    _git(main, "update-ref", "refs/remotes/upstream/develop", upstream_main_sha)
    wt_calls.clear()
    assert worktrunk._default_base(str(main)) == "upstream/develop"
    assert worktrunk.create(str(main), "new-dev") == "/wt/new-up"
    assert "--base" in wt_calls[0] and wt_calls[0][wt_calls[0].index("--base") + 1] == "upstream/develop"

    # 3. When upstream has ambiguous non-standard branches (no HEAD/main/master/develop), do NOT pass stale --base origin/main to wt.
    _git(main, "update-ref", "-d", "refs/remotes/upstream/develop")
    _git(main, "update-ref", "refs/remotes/upstream/trunk", upstream_main_sha)
    _git(main, "update-ref", "refs/remotes/upstream/canary", upstream_main_sha)
    wt_calls.clear()
    assert worktrunk.create(str(main), "new-ambig") == "/wt/new-up"
    assert "--base" not in wt_calls[0]
    _git(main, "update-ref", "-d", "refs/remotes/upstream/trunk")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/canary")
    _git(main, "update-ref", "refs/remotes/upstream/main", upstream_main_sha)

    # 4. Git worktree fallback (no wt binary): starts from upstream/main, not stale origin/main.
    monkeypatch.setattr(worktrunk, "run", mock.Mock(side_effect=worktrunk._WtMissing("no wt")))
    monkeypatch.setattr(worktrunk, "_git_wt_dest", lambda _r, b: str(tmp_path / f"wt-{b}"))
    dest = worktrunk.create(str(main), "new-up-git")
    assert _git(Path(dest), "rev-parse", "HEAD") == upstream_main_sha


def test_saved_fork_lifecycle_stops_automerge_on_tick(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import dash_rpc.admin as admin
    import dash_settings
    import orchestrate

    monkeypatch.setattr(greenlight, "ME", "you")
    monkeypatch.setitem(greenlight.CONFIG, "auto_merge", True)
    monkeypatch.setitem(greenlight.CONFIG, "auto_ready", True)
    monkeypatch.setitem(greenlight.CONFIG, "require_human_approval", False)

    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]
    sha = _git(wt, "rev-parse", "HEAD")
    ade_basement.remember(str(main))

    # Pre-upgrade saved private lifecycle under origin's project name (`you__app.md`) disables auto_merge.
    lc_dir = greenlight.STATE / "lifecycles"
    lc_dir.mkdir(parents=True, exist_ok=True)
    lc_file = lc_dir / "you__app.md"
    lc_file.write_text("# you/app\n\nOptions: `auto_merge=false`\n\n1. `merge` — Merge it.\n", encoding="utf-8")
    greenlight.REPO_MAIN.clear()

    prs = [_gh_pr_node(90, branch="feat", sha=sha, head_repo="you/app", head_owner="you", cross=True, author="you")]
    calls = _install_gh_stub(monkeypatch, prs=prs, viewer="you")
    info = ade_common.git_info(str(wt))
    wts = [{**info, "id": str(wt), "worktreeId": str(wt), "displayName": "feat", "comment": "Fix #90", "agents": []}]
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": wts})
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])

    res = greenlight.scan(save=True)
    row = res["rows"][0]
    assert row["project"] == "org/app"
    assert greenlight.lifecycle_doc("org/app")["source"] == "yours"
    assert greenlight.lifecycle_opts("org/app").get("auto_merge") == "false"
    # Saved auto_merge=false keeps merge owned by "me", so orchestrate must NOT auto-merge!
    assert row["next"]["step"] == "merge" and row["next"]["owner"] == "me"
    actions = orchestrate.plan([row], {}, judge=False)
    assert not any(a.get("do") == "merge" for a in actions)
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in calls)

    # Resetting via Settings clears BOTH org__app.md and you__app.md (never resurrecting you__app.md),
    # and NEVER deletes a shared lifecycles/app.md owned by other repos!
    shared_app = lc_dir / "app.md"
    shared_app.write_text("# app\n\nOptions: `auto_merge=true`\n\n1. `merge` — Merge it.\n", encoding="utf-8")
    # Qualified you__app.md (auto_merge=false) beats shared app.md (auto_merge=true).
    assert greenlight.lifecycle_opts("org/app").get("auto_merge") == "false"
    (lc_dir / "org__app.md").write_text("# org/app\n\nOptions: `auto_merge=false`\n\n1. `merge` — Merge it.\n", encoding="utf-8")
    dash_settings._handle_lifecycle("lifecycle-reset", "org/app", "",
                                    lifecycle_key_fn=admin._lifecycle_key, find_repo_path_fn=lambda _a: str(main))
    assert not (lc_dir / "org__app.md").exists()
    assert not lc_file.exists()
    assert shared_app.exists()  # shared app.md for other repos is untouched!


def test_renamed_fork_preserves_autorun_prompts_agent_picks_and_settings_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    import dash_settings
    import orchestrate
    import prompt_store

    env = _make_fork_checkout(tmp_path)
    # Rename local checkout folder to `app-fork` and origin URL to `you/app-fork`.
    renamed_main = tmp_path / "app-fork"
    env["main"].rename(renamed_main)
    wt = env["wt"]
    # Point linked worktree gitdir back to renamed_main cleanly.
    _git(renamed_main, "worktree", "repair", str(wt))
    _git(renamed_main, "remote", "set-url", "origin", "https://github.com/you/app-fork.git")
    ade_basement.remember(str(renamed_main))
    greenlight.REPO_MAIN.clear()

    sha = _git(wt, "rev-parse", "HEAD")
    # Save pre-upgrade Auto-run gate ("Stop before push"), custom prompt, and agent pick under `app-fork`.
    (greenlight.STATE / "autorun.json").write_text(json.dumps({"app-fork": {"conflicts": 0}}), encoding="utf-8")
    pdir = greenlight.STATE / "prompts" / "app-fork"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "conflicts.md").write_text("Custom fork conflict steps for {target} on origin/{target}\n", encoding="utf-8")
    (pdir / "agents.json").write_text(json.dumps({"conflicts": {"model": "codex:gpt-5"}}), encoding="utf-8")

    mr = {
        "iid": 95, "ref": "#95", "web_url": "https://github.com/org/app/pull/95", "title": "Fix fork",
        "source_branch": "feat", "target_branch": "main", "sha": sha, "role": "author", "state": "opened",
        "conflicts": True, "fork": True, "head_repo": "you/app-fork",
    }
    row = {"id": str(wt), "name": "feat", "path": str(wt), "branch": "feat", "project": "org/app",
           "forge": "github", "goal": "Fix #95", "mr": mr, "next": {"step": "no_conflicts", "owner": "agent"}}

    assert prompt_store.autorun_for(prompt_store.autorun(), "app", "org/app") == {"conflicts": 0}
    assert orchestrate.may_push(row) is False
    assert orchestrate.prompt_pick(row) == ("codex", "gpt-5", None)
    text, own = prompt_store.filled_prompt(row, "conflicts")
    assert own is True and "Custom fork conflict steps for main on upstream/main" in text
    mv = prompt_store.moves(row)
    conf_move = next(m for m in mv if m["kind"] == "conflicts")
    assert "Stop before pushing" in conf_move["auto"]
    assert "OK to git push --force-with-lease" not in conf_move["auto"]

    # Settings edits under `app-fork` beat any existing `app` entry in autorun.json and prompts/!
    (greenlight.STATE / "autorun.json").write_text(json.dumps({"app": {"conflicts": 1}, "app-fork": {"conflicts": 0}}), encoding="utf-8")
    assert prompt_store.autorun_for(prompt_store.autorun(), "app", "org/app") == {"conflicts": 0}
    assert orchestrate.may_push(row) is False
    mv2 = prompt_store.moves(row)
    conf2 = next(m for m in mv2 if m["kind"] == "conflicts")
    assert conf2["repo"] == "app-fork" and "Stop before pushing" in conf2["auto"]

    (greenlight.STATE / "prompts" / "app").mkdir(parents=True, exist_ok=True)
    (greenlight.STATE / "prompts" / "app" / "conflicts.md").write_text("Stale upstream short prompt\n", encoding="utf-8")
    dash_settings._handle_autorun("autorun-set", "app-fork", json.dumps({"conflicts": 1}))
    assert prompt_store.autorun_for(prompt_store.autorun(), "app", "org/app") == {"conflicts": 1}
    dash_settings._handle_prompt("prompt-set", "app-fork/conflicts", "Updated prompt for origin/{target}")
    updated_text, _ = prompt_store.filled_prompt(row, "conflicts")
    assert "Updated prompt for upstream/main" in updated_text

    # Clearing an inherited prompt or agent pick removes BOTH primary and fallback files (no resurrection).
    # Simulate folder named `app` with origin `you/app-fork` so `_repo_keys("app")` covers both `app` and `app-fork`.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "checkouts").mkdir()
    app_main = tmp_path / "checkouts" / "app"
    renamed_main.rename(app_main)
    _git(app_main, "worktree", "repair", str(wt))
    ade_basement.forget(str(renamed_main))
    ade_basement.remember(str(app_main))
    greenlight.REPO_MAIN.clear()
    reset_p = dash_settings._handle_prompt("prompt-set", "app/conflicts", "")
    assert reset_p["own"] is False and not (pdir / "conflicts.md").exists()
    reset_a = dash_settings._handle_prompt("prompt-agent-set", "app/conflicts", "{}")
    assert reset_a["model"] == "" and prompt_store.prompt_agents("app", "org/app") == {}

    # _repo_main_paths indexes primary displayNames before fork aliases so a fork never shadows another repo's name.
    import dash_rpc.admin as admin
    other_tools = tmp_path / "app-fork-real"
    other_tools.mkdir()
    fake_repos = [
        {"path": str(app_main), "displayName": "app", "gitRemoteIdentity": {"canonicalKey": "github.com/org/app"}},
        {"path": str(other_tools), "displayName": "app-fork", "gitRemoteIdentity": {"canonicalKey": "github.com/acme/app-fork"}},
    ]
    with mock.patch.object(greenlight, "orca", return_value={"repos": fake_repos}):
        paths = admin._repo_main_paths()
    assert paths["app-fork"] == str(other_tools)
    assert paths["org/app"] == str(app_main)
    assert paths["you/app-fork"] == str(app_main)


def test_insteadof_shorthand_and_develop_default_upstream(tmp_path: Path):
    import intake
    import worktrunk

    env = _make_fork_checkout(tmp_path)
    main, wt = env["main"], env["wt"]
    upstream_main_sha = _git(main, "rev-parse", "upstream/main")

    # 1a. URL shorthand via git insteadOf on upstream (`gh:org/app.git`) agrees across repo_config, ade_common, and audit.
    _git(main, "config", "url.https://github.com/.insteadOf", "gh:")
    _git(main, "remote", "set-url", "upstream", "gh:org/app.git")
    assert repo_config.base_remote_name(wt) == "upstream"
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    assert ade_common.base_remote(str(wt))[0] == "upstream"
    assert audit.target_remote(str(wt)) == "upstream"

    # 1b. Both remotes using `gh:` shorthand still expand to github.com.
    _git(main, "remote", "set-url", "origin", "gh:you/app.git")
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    assert repo_config.origin_project_of(main) == "you/app"

    # 1c. No-colon shorthand on origin (`me/app.git`) rewritten to github.com vs gitlab.com (cross-host rejected!).
    _git(main, "config", "url.https://github.com/you/.insteadOf", "me/")
    _git(main, "remote", "set-url", "origin", "me/app.git")
    assert repo_config.base_remote_name(wt) == "upstream"
    assert repo_config.origin_project_of(main) == "you/app"
    _git(main, "config", "--unset", "url.https://github.com/you/.insteadOf")
    _git(main, "config", "url.https://gitlab.com/you/.insteadOf", "me/")
    assert repo_config.base_remote_name(wt) == "origin"
    assert ade_common.base_remote(str(wt))[0] == "origin"

    # 1d. Cross-host rewrite of matching raw host (`github.com/org/` -> `gitlab.com/org/`) is rejected!
    _git(main, "config", "--unset", "url.https://gitlab.com/you/.insteadOf")
    _git(main, "remote", "set-url", "origin", "https://github.com/you/app.git")
    _git(main, "remote", "set-url", "upstream", "https://github.com/org/app.git")
    _git(main, "config", "url.https://gitlab.com/org/.insteadOf", "https://github.com/org/")
    assert repo_config.base_remote_name(wt) == "origin"
    assert ade_common.base_remote(str(wt))[0] == "origin"
    _git(main, "config", "--unset", "url.https://gitlab.com/org/.insteadOf")

    # 2a. With upstream/HEAD missing and origin/HEAD -> origin/develop, BOTH intake and worktrunk pick upstream/develop
    # even when upstream/main ALSO exists!
    _git(main, "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
    _git(main, "update-ref", "refs/remotes/origin/develop", _git(main, "rev-parse", "origin/main"))
    _git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    _git(main, "update-ref", "refs/remotes/upstream/develop", upstream_main_sha)
    assert intake.default_base(str(main)) == "upstream/develop"
    assert worktrunk._default_base(str(main)) == "upstream/develop"

    # 2b. A lone fetched PR branch on upstream (`refs/remotes/upstream/someones-pr`) is NEVER treated as the default base.
    _git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/main")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/develop")
    _git(main, "update-ref", "refs/remotes/upstream/someones-pr", upstream_main_sha)
    assert intake.default_base(str(main)) == "origin/main"
    assert worktrunk._default_base(str(main)) == "origin/HEAD"


def test_tryout_reuse_ci_queries_upstream_base_repo_on_fork(tmp_path, monkeypatch):
    """tryout.py --reuse-ci resolves GitHub check-runs against the upstream base repo on a fork clone."""
    import shutil
    import tryout

    env = _make_fork_checkout(tmp_path)
    wt = env["wt"]
    head_sha = _git(wt, "rev-parse", "HEAD")

    assert tryout._github_repo_slug(wt) == "org/app"

    seen_cmds: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "gh":
            seen_cmds.append(cmd)
            payload = json.dumps({
                "check_runs": [
                    {"id": 1, "name": "python-and-lint", "status": "completed", "conclusion": "success"},
                ],
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)
    monkeypatch.setattr(tryout.subprocess, "run", fake_run)

    checks = tryout.fetch_green_ci_checks(wt, head_sha)
    assert checks == {"python-and-lint"}
    assert seen_cmds == [["gh", "api", f"repos/org/app/commits/{head_sha}/check-runs?filter=latest&per_page=100"]]

    # Without gh-resolved=base, a plain clone still queries origin.
    _git(wt, "config", "--unset", "remote.upstream.gh-resolved")
    assert tryout._github_repo_slug(wt) == "you/app"


def test_fork_hooks_isolated_across_origin_ports_with_shared_upstream(tmp_path, monkeypatch):
    """Two fork checkouts sharing upstream whose origins differ only by SSH port (including default vs explicit port)
    keep executable setup/teardown hooks strictly isolated on set, worktree create, and reset."""
    import ade_basement
    import dash_rpc.admin as admin
    from _gl import repo_config

    home = greenlight.STATE
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")

    def make_repo(name: str, origin_url: str) -> Path:
        repo = tmp_path / name
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "you@example.com")
        _git(repo, "config", "user.name", "You")
        (repo / "README.md").write_text(f"{name}\n")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-qm", "init")
        _git(repo, "remote", "add", "origin", origin_url)
        _git(repo, "remote", "add", "upstream", "https://forge.example/org/app.git")
        _git(repo, "config", "remote.upstream.gh-resolved", "base")
        return repo

    def verify_pair(origin_a: str, origin_b: str, tag: str) -> None:
        a = make_repo(f"alpha_{tag}", origin_a)
        b = make_repo(f"beta_{tag}", origin_b)
        (home / "repos.json").write_text(json.dumps([str(a), str(b)]))
        for f in (home / "repos").rglob("*.json") if (home / "repos").exists() else ():
            f.unlink()

        res = admin.task(
            "repo-config-set", f"alpha_{tag}",
            json.dumps({"key": "setup", "value": "touch port-marker"}),
        )
        assert "error" not in res
        assert repo_config.hook_override(a, "setup") == (True, "touch port-marker")
        assert repo_config.hook_override(b, "setup") == (False, None)

        alpha_files = {p: p.read_bytes() for p in (home / "repos").rglob("*.json")}
        assert alpha_files

        # Real worktree creation in beta must NOT execute alpha's setup hook.
        wt_b = tmp_path / f"wt_beta_{tag}"
        monkeypatch.setattr(ade_basement.worktrunk, "_git_wt_dest", lambda repo, br: str(wt_b))
        monkeypatch.setattr(ade_basement.worktrunk, "run", mock.Mock(side_effect=ade_basement.worktrunk._WtMissing("no wt")))
        created = ade_basement.create(str(b), f"feat-{tag}", base="HEAD")
        wt_path = Path(created["worktree"]["path"])
        assert wt_path.is_dir()
        assert not (wt_path / "port-marker").exists()

        # Resetting setup from beta must leave alpha's override file byte-for-byte untouched.
        res_reset = admin.task(
            "repo-config-set", f"beta_{tag}",
            json.dumps({"key": "setup", "reset": True}),
        )
        assert "error" not in res_reset
        assert {p: p.read_bytes() for p in (home / "repos").rglob("*.json")} == alpha_files
        assert repo_config.hook_override(a, "setup") == (True, "touch port-marker")

        # Ambiguous org/app lookup must refuse when alpha and beta have different origin ports.
        with pytest.raises(ValueError, match="2 repositories"):
            admin._config_checkout("org/app")

    verify_pair(
        "ssh://git" + "@forge.example:2222/you/app-fork.git",
        "ssh://git" + "@forge.example:3333/you/app-fork.git",
        "ports",
    )
    verify_pair(
        "ssh://git" + "@forge.example/you/app-fork.git",
        "ssh://git" + "@forge.example:2222/you/app-fork.git",
        "default_vs_port",
    )


def test_conditional_include_per_worktree_origin_isolated_in_scan_and_cleanup(tmp_path, monkeypatch):
    """A linked worktree whose conditional Git include overrides origin to another fork must NOT match
    the common origin's fork PRs in full scan, targeted --workspace scan, or cleanup."""
    import ade_basement
    import ade_common
    import cleanup
    import greenlight

    home = greenlight.STATE
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    monkeypatch.setattr(ade_basement, "panes", list)
    monkeypatch.setattr(ade_basement, "revive", lambda: None)

    env = _make_fork_checkout(
        tmp_path,
        origin_url="https://github.com/k1yr5/cli.git",
        upstream_url="https://github.com/org/app.git",
        branch="fix/cache-list-pager-stderr",
    )
    main, wt = env["main"], env["wt"]
    wt_sha = _git(wt, "rev-parse", "HEAD")

    # Override origin ONLY for the linked worktree via conditional include placed BEFORE common [remote "origin"].
    inc = tmp_path / "wt-origin.gitconfig"
    inc.write_text('[remote "origin"]\n\turl = https://github.com/other/ghcli.git\n')
    cfg = main / ".git" / "config"
    cfg.write_text(f'[includeIf "onbranch:fix/cache-list-pager-stderr"]\n\tpath = {inc}\n' + cfg.read_text())

    assert _git(main, "remote", "get-url", "origin") == "https://github.com/k1yr5/cli.git"
    assert _git(wt, "remote", "get-url", "origin") == "https://github.com/other/ghcli.git"
    assert ade_common.fork_origin(str(main)) == ("github.com", "k1yr5/cli", "upstream", "org/app")
    assert ade_common.fork_origin(str(wt)) == ("github.com", "other/ghcli", "upstream", "org/app")

    monkeypatch.setattr(ade_basement, "saved", lambda: [str(main)])
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])
    monkeypatch.setattr(ade_basement.external, "agents", lambda **_k: [])
    greenlight.orca("worktree", "set", "--worktree", str(wt), "--comment", "Fix pager stderr")

    # Upstream org/app has open PR #15463 from k1yr5/cli on the exact same branch name.
    pr_common = _gh_pr_node(
        15463,
        branch="fix/cache-list-pager-stderr",
        sha=wt_sha,
        head_repo="k1yr5/cli",
        head_owner="k1yr5",
        cross=True,
    )
    _install_gh_stub(monkeypatch, prs=[pr_common], viewer="other")

    # Both full scan and targeted --workspace scan must NOT assign k1yr5/cli's PR #15463 to wt.
    full_rows = greenlight.scan(save=False)["rows"]
    wt_full = next(r for r in full_rows if os.path.realpath(r["path"]) == os.path.realpath(wt))
    assert wt_full["mr"] is None
    assert wt_full["_head_repo"] == "other/ghcli"

    scoped_rows = greenlight.scan(save=False, workspace=str(wt))["rows"]
    wt_scoped = next(r for r in scoped_rows if os.path.realpath(r["path"]) == os.path.realpath(wt))
    assert wt_scoped["mr"] is None
    assert wt_scoped["_head_repo"] == "other/ghcli"

    # Cleanup must also resolve fork origin per worktree and NOT match k1yr5/cli's PR #15463.
    repo_obj = cleanup.Repo.__new__(cleanup.Repo)
    repo_obj.path = str(main)
    repo_obj.error = None
    repo_obj.remote = "upstream"
    repo_obj.base = "upstream/main"
    repo_obj.default = "main"
    repo_obj.host = "github.com"
    repo_obj.project = "org/app"
    repo_obj._forge = "github"
    repo_obj._gh_me = "other"
    repo_obj.head_repo = "k1yr5/cli"
    repo_obj._gh_found = {"fix/cache-list-pager-stderr": [pr_common]}

    wt_entry = {
        "id": str(wt),
        "path": str(wt),
        "branch": "fix/cache-list-pager-stderr",
        "isMainWorktree": False,
        "comment": "",
        "agents": [],
    }
    verdict, reason = cleanup.evaluate(wt_entry, repo_obj, set(), allow_seed=False)
    assert verdict == "keep"
    assert "#15463" not in reason


def test_include_path_gh_resolved_base_read_from_effective_git_config(tmp_path, monkeypatch):
    """remote.upstream.gh-resolved = base supplied only via local include.path is honored by
    ade repo list (canonicalKey), ade_common, repo_config, and audit."""
    import ade_basement
    import ade_common
    import audit
    from _gl import repo_config

    home = greenlight.STATE
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    monkeypatch.setattr(ade_basement, "panes", list)
    monkeypatch.setattr(ade_basement, "revive", lambda: None)

    env = _make_fork_checkout(
        tmp_path,
        origin_url="https://github.com/lingyicute/ghcli.git",
        upstream_url="https://github.com/cli/cli.git",
        branch="trunk-fix",
    )
    main = env["main"]
    # Remove direct gh-resolved from .git/config and supply it ONLY through local include.path.
    _git(main, "config", "--unset", "remote.upstream.gh-resolved")
    inc = tmp_path / "base-only.gitconfig"
    inc.write_text('[remote "upstream"]\n\tgh-resolved = base\n')
    _git(main, "config", "include.path", str(inc))

    assert _git(main, "config", "--includes", "--get", "remote.upstream.gh-resolved") == "base"
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "cli/cli")
    assert ade_common.base_remote(str(main)) == ("upstream", "https://github.com/cli/cli.git")
    assert ade_common.fork_origin(str(main)) == ("github.com", "lingyicute/ghcli", "upstream", "cli/cli")
    assert audit.target_remote(str(main)) == "upstream"

    (home / "repos.json").write_text(json.dumps([str(main)]))
    repos = greenlight.orca("repo", "list")["repos"]
    entry = next(r for r in repos if os.path.realpath(r["path"]) == os.path.realpath(main))
    assert entry["gitRemoteIdentity"]["canonicalKey"] == "github.com/cli/cli"


def test_git_config_env_home_gitconfig_empty_override_large_config_and_local_origin_hooks(tmp_path, monkeypatch):
    """Covers Review 1/2/3 findings in repo_config and admin:
    (1) GIT_CONFIG env ignored like git remote, (2) ~/.gitconfig include with GIT_CONFIG_GLOBAL unset,
    (3) empty gh-resolved= override clearing base, (4) >64 KiB .git/config include detection,
    (5) local-path origin never sharing upstream hook_stems/checkout_identity,
    (6) _purge_repo_overrides removing origin-scoped fork hook files."""
    import ade_basement
    import ade_common
    import dash_rpc.admin as admin
    from _gl import repo_config

    home = greenlight.STATE
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    monkeypatch.setattr(ade_basement, "panes", list)
    monkeypatch.setattr(ade_basement, "revive", lambda: None)

    env = _make_fork_checkout(tmp_path)
    main = env["main"]

    # (1) GIT_CONFIG=/dev/null must NOT hide remotes or gh-resolved=base (git remote ignores GIT_CONFIG).
    monkeypatch.setenv("GIT_CONFIG", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    assert ade_common.fork_origin(str(main)) == ("github.com", "you/app", "upstream", "org/app")
    assert repo_config.hook_stems(main) == ["by-host/github.com__you__app", "you__app"]
    monkeypatch.delenv("GIT_CONFIG")

    # (2) ~/.gitconfig include with GIT_CONFIG_GLOBAL unset is honored identically across all readers.
    _git(main, "config", "--unset", "remote.upstream.gh-resolved")
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    inc_global = fake_home / "inc.gitconfig"
    inc_global.write_text('[remote "upstream"]\n\tgh-resolved = base\n')
    (fake_home / ".gitconfig").write_text(f"[include]\n\tpath = {inc_global}\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    (home / "repos.json").write_text(json.dumps([str(main)]))
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.base_remote_name(main) == "upstream"
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    assert os.path.realpath(admin._config_checkout("org/app")) == os.path.realpath(main)

    # (3) Empty gh-resolved = override via GIT_CONFIG_COUNT/PARAMETERS clears earlier base.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.upstream.gh-resolved")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "")
    assert repo_config.gh_resolved_bases(main) == []
    monkeypatch.delenv("GIT_CONFIG_COUNT")
    monkeypatch.delenv("GIT_CONFIG_KEY_0")
    monkeypatch.delenv("GIT_CONFIG_VALUE_0")

    # Also empty gh-resolved = on fast path (no includes) clears earlier base.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    cfg = main / ".git" / "config"
    orig_cfg = cfg.read_text()
    cfg.write_text(orig_cfg + '\n[remote "upstream"]\n\tgh-resolved = base\n\tgh-resolved =\n')
    assert repo_config.gh_resolved_bases(main) == []

    # (4) >64 KiB .git/config with [include] past 65,536 bytes still detects includes.
    pad = "".join(f'[branch "pad-{i:04d}"]\n\tremote = origin\n\tmerge = refs/heads/pad-{i:04d}\n' for i in range(1300))
    assert len(pad) > 65536
    inc_big = tmp_path / "big-inc.gitconfig"
    inc_big.write_text('[remote "upstream"]\n\tgh-resolved = base\n')
    cfg.write_text(orig_cfg + "\n" + pad + f"\n[include]\n\tpath = {inc_big}\n")
    assert repo_config.has_per_worktree_config(main) is True
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    # (4b) UTF-8 BOM before [include] is accepted by real Git and honored by repo_config.
    cfg.write_bytes(b"\xef\xbb\xbf" + f"[include]\n\tpath = {inc_big}\n".encode() + orig_cfg.encode())
    assert _git(main, "config", "--includes", "--get", "remote.upstream.gh-resolved") == "base"
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    # (4c) Malformed included Git config fails closed (never falls back to raw .git/config hook_stems).
    bad_inc = tmp_path / "bad.gitconfig"
    bad_inc.write_text("[\n")
    cfg.write_text(f"[include]\n\tpath = {bad_inc}\n" + orig_cfg)
    assert repo_config.hook_stems(main) == []
    assert repo_config.remote_of(main) == ("", "")

    # (4d) Inline [user] [include] syntax is accepted by real Git and honored by repo_config.
    cfg.write_text(f"[user] [include] path = {inc_big}\n" + orig_cfg)
    assert _git(main, "config", "--includes", "--get", "remote.upstream.gh-resolved") == "base"
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    # (4e) CRLF bare extensions.worktreeConfig key activates config.worktree just like Git.
    cfg.write_bytes((orig_cfg + "\r\n[extensions]\r\n\tworktreeConfig\r\n").encode())
    (main / ".git" / "config.worktree").write_text('[remote "upstream"]\n\tgh-resolved = base\n')
    assert repo_config.has_worktree_config(main) is True
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    (main / ".git" / "config.worktree").unlink()

    # (4f) System Git config (GIT_CONFIG_SYSTEM, inline [remote "upstream"] gh-resolved = base, and default system path).
    cfg.write_text(orig_cfg)
    sys_cfg = tmp_path / "sys.gitconfig"
    sys_cfg.write_text(f"[include]\n\tpath = {inc_big}\n")
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(sys_cfg))
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    sys_cfg.write_text('[remote "upstream"] gh-resolved = base\n')
    assert _git(main, "config", "--includes", "--get", "remote.upstream.gh-resolved") == "base"
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")
    monkeypatch.delenv("GIT_CONFIG_SYSTEM")
    monkeypatch.setattr(repo_config, "_DEFAULT_SYSTEM_GITCONFIG", sys_cfg)
    assert repo_config._system_git_config_files() == [sys_cfg]
    assert repo_config._global_has_includes() is True
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    cfg.write_text(orig_cfg)
    _git(main, "config", "remote.upstream.gh-resolved", "base")

    # (6) Removing a fork repo through real admin.task("repo-remove") purges its origin-scoped setup hook file
    # when no other clone uses that origin, and preserves it when another registered clone shares that origin.
    res = admin.task("repo-config-set", "org/app", json.dumps({"key": "setup", "value": "echo fork-setup"}))
    assert "error" not in res
    hook_file = repo_config.override_path("by-host/github.com__you__app")
    assert hook_file.is_file()

    # Sibling clone sharing the exact same origin preserves the hook file on removal of the first clone.
    main2 = tmp_path / "main2"
    main2.mkdir()
    _git(main2, "init", "-q", "-b", "main")
    _git(main2, "remote", "add", "origin", "https://github.com/you/app.git")
    _git(main2, "remote", "add", "upstream", "https://github.com/org/app.git")
    _git(main2, "config", "remote.upstream.gh-resolved", "base")
    (home / "repos.json").write_text(json.dumps([str(main), str(main2)]))
    rm_shared = admin.task("repo-remove", "org/app", json.dumps({"path": "org/app", "checkout": str(main)}))
    assert "error" not in rm_shared
    assert hook_file.is_file()

    # Removing the last registered clone deletes the origin-scoped hook file.
    rm_last = admin.task("repo-remove", "org/app", json.dumps({"path": "org/app", "checkout": str(main2)}))
    assert "error" not in rm_last
    assert not hook_file.exists()

    # (5) Local-path origin with gh-resolved=base upstream never falls back to upstream in hook_stems or checkout_identity.
    _git(main, "remote", "set-url", "origin", str(tmp_path / "local-mirror.git"))
    assert repo_config.hook_stems(main) == []
    assert repo_config.checkout_identity(main) == os.path.realpath(main)


def test_cleanup_truncated_prefetch_seed_invalidation_and_mismatched_base_fail_closed(tmp_path, monkeypatch):
    """Covers Review 1/2/3 cleanup & scan edge cases:
    (1) Non-fork main + conditional-fork worktree with truncated 30-PR prefetch page pages to find open PR #7;
    (2) Stale last.json seeds (both mr=None and open mr, fork<->non-fork) are rejected on origin mismatch;
    (3) Conditional include changing base project fails closed in cleanup;
    (4) Conditional include making worktree non-fork uses that worktree's projectId in greenlight.scan."""
    import ade_basement
    import cleanup
    import greenlight

    home = greenlight.STATE
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    monkeypatch.setattr(ade_basement, "panes", list)
    monkeypatch.setattr(ade_basement, "revive", lambda: None)

    env = _make_fork_checkout(tmp_path, origin_url="https://github.com/org/app.git",
                              upstream_url="https://github.com/org/app.git", branch="patch-1")
    main, wt = env["main"], env["wt"]
    wt_sha = _git(wt, "rev-parse", "HEAD")
    _git(main, "config", "--unset", "remote.upstream.gh-resolved")

    # Conditional include turns ONLY wt into a fork (origin=you/app, upstream=org/app gh-resolved=base).
    inc = tmp_path / "wt-fork.gitconfig"
    inc.write_text('[remote "origin"]\n\turl = https://github.com/you/app.git\n[remote "upstream"]\n\tgh-resolved = base\n')
    cfg = main / ".git" / "config"
    orig_cfg = cfg.read_text()
    cfg.write_text(f'[includeIf "onbranch:patch-1"]\n\tpath = {inc}\n' + orig_cfg)

    pr_closed = _gh_pr_node(500, branch="patch-1", sha=wt_sha, head_repo="you/app", head_owner="you",
                            cross=True, state="CLOSED", author="you")
    pr_open = _gh_pr_node(7, branch="patch-1", sha=wt_sha, head_repo="you/app", head_owner="you",
                          cross=True, state="OPEN", author="you")
    page1_nodes = [pr_closed, *[_gh_pr_node(100 + i, branch="patch-1", sha="a" * 40, head_repo=f"s{i}/app",
                                            head_owner=f"s{i}", cross=True, state="CLOSED", author=f"s{i}") for i in range(29)]]

    repo_obj = cleanup.Repo.__new__(cleanup.Repo)
    repo_obj.path = str(main)
    repo_obj.error = None
    repo_obj.remote = "origin"
    repo_obj.base = "origin/main"
    repo_obj.default = "main"
    repo_obj.host = "github.com"
    repo_obj.project = "org/app"
    repo_obj._forge = "github"
    repo_obj._gh_me = "you"
    repo_obj.head_repo = ""  # main is NOT a fork

    # (1) Prefetch gets a truncated page 1 (hasNextPage=True); evaluate() must paginate via gh_find_fork_prs and find #7!
    monkeypatch.setattr(repo_obj, "_gh_graphql", lambda *_a, **_k: {
        "repository": {"b0": {"nodes": page1_nodes, "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}},
    })
    repo_obj.prefetch(["patch-1"])
    assert "patch-1" in repo_obj._gh_truncated
    _install_gh_stub(monkeypatch, prs=[*page1_nodes, pr_open], viewer="you")

    wt_entry = {"id": str(wt), "path": str(wt), "branch": "patch-1", "isMainWorktree": False, "comment": "", "agents": []}
    verdict, reason = cleanup.evaluate(wt_entry, repo_obj, set(), allow_seed=False)
    assert verdict == "keep" and "#7" in reason

    # (2) Stale last.json seeds (both mr=None from another fork AND open mr from another fork) are rejected!
    now = int(time.time())
    (home / "last.json").write_text(json.dumps({
        "ts": now,
        "rows": [{
            "path": str(wt), "project": "org/app", "forge": "github", "branch": "patch-1",
            "_head_repo": "other/app", "mr": None, "next": {"step": "mr_open"},
        }],
    }))
    cleanup._LAST_DATA_CACHE = (None, {})
    assert cleanup._seeded_mrs(repo_obj, str(wt), "patch-1", "patch-1", [], wt_sha, allow_seed=True, head_repo="you/app") is None

    (home / "last.json").write_text(json.dumps({
        "ts": now,
        "rows": [{
            "path": str(wt), "project": "org/app", "forge": "github", "branch": "patch-1",
            "_head_repo": "you/app", "mr": {"iid": 7, "state": "opened", "role": "author", "fork": True, "head_repo": "you/app"},
            "next": {"step": "ci_green"},
        }],
    }))
    cleanup._LAST_DATA_CACHE = (None, {})
    assert cleanup._seeded_mrs(repo_obj, str(wt), "patch-1", "patch-1", [], wt_sha, allow_seed=True, head_repo="") is None

    # (3) Conditional include changing wt's base project to another/repo fails closed in cleanup.
    inc_other = tmp_path / "wt-other-base.gitconfig"
    inc_other.write_text('[remote "origin"]\n\turl = https://github.com/other/repo.git\n[remote "upstream"]\n\tgh-resolved =\n')
    cfg.write_text(f'[includeIf "onbranch:patch-1"]\n\tpath = {inc_other}\n' + orig_cfg)
    verdict2, reason2 = cleanup.evaluate(wt_entry, repo_obj, set(), allow_seed=False)
    assert verdict2 == "skip" and "identity" in reason2

    # (4) In greenlight.scan, a non-fork conditional include pointing to other/repo uses other/repo (NOT shared org/app).
    monkeypatch.setattr(ade_basement, "saved", lambda: [str(main)])
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])
    monkeypatch.setattr(ade_basement.external, "agents", lambda **_k: [])
    greenlight.orca("worktree", "set", "--worktree", str(wt), "--comment", "Patch 1 work")
    _install_gh_stub(monkeypatch, prs=[], viewer="you")
    scoped = greenlight.scan(save=False, workspace=str(wt))["rows"]
    assert scoped[0]["project"] == "other/repo" and scoped[0]["_head_repo"] == ""


def test_mirror_identity_and_repo_config_mirror_refuse_cross_port_fork_hooks(tmp_path, monkeypatch):
    """mirror_identity binds forks to their origin remote (refusing explicit ports and different forks)
    so Settings mirror save/reset never copies or deletes executable hooks across different ports."""
    import ade_basement
    import dash_rpc.admin as admin
    from _gl import repo_config

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG", raising=False)

    def make_fork(path: Path, origin_url: str) -> Path:
        path.mkdir(parents=True)
        _git(path, "init", "-q", "-b", "main")
        _git(path, "remote", "add", "origin", origin_url)
        _git(path, "remote", "add", "upstream", "https://github.com/org/app.git")
        _git(path, "config", "remote.upstream.gh-resolved", "base")
        return path

    a = make_fork(tmp_path / "host_a" / "widgets", "ssh://git" + "@github.com:2222/you/app.git")
    b = make_fork(tmp_path / "host_b" / "widgets", "ssh://git" + "@github.com:2223/you/app.git")
    assert repo_config.mirror_identity(a) == ""
    assert repo_config.mirror_identity(b) == ""

    home_a = tmp_path / "gl_a"
    home_b = tmp_path / "gl_b"
    home_a.mkdir()
    home_b.mkdir()
    (home_a / "repos.json").write_text(json.dumps([str(a)]))
    (home_b / "repos.json").write_text(json.dumps([str(b)]))

    # Save setup hook on host A: returned identity must be empty (not upstream's github.com/org/app).
    monkeypatch.setenv("GREENLIGHT_HOME", str(home_a))
    monkeypatch.setattr(greenlight, "STATE", home_a)
    monkeypatch.setattr(ade_basement, "HOME", home_a)
    monkeypatch.setattr(ade_basement, "REPOS", home_a / "repos.json")
    res_a = admin.task("repo-config-set", "widgets", json.dumps({"key": "setup", "value": "touch port-marker"}))
    assert "error" not in res_a
    assert res_a.get("identity", "") == ""

    # Host B has its own local setup hook; mirrored save AND mirrored reset from A must be refused.
    monkeypatch.setenv("GREENLIGHT_HOME", str(home_b))
    monkeypatch.setattr(greenlight, "STATE", home_b)
    monkeypatch.setattr(ade_basement, "HOME", home_b)
    monkeypatch.setattr(ade_basement, "REPOS", home_b / "repos.json")
    res_b_local = admin.task("repo-config-set", "widgets", json.dumps({"key": "setup", "value": "echo b-own"}))
    assert "error" not in res_b_local

    for payload in (
        {"key": "setup", "value": "touch port-marker", "identity": "github.com/org/app"},
        {"key": "setup", "value": "touch port-marker", "identity": ""},
        {"key": "setup", "reset": True, "identity": "github.com/org/app"},
    ):
        res_m = admin.task("repo-config-mirror", "widgets", json.dumps(payload))
        assert res_m.get("error") or res_m.get("mirrored") is False
    assert repo_config.hook_override(b, "setup") == (True, "echo b-own")

    # Standard HTTPS vs SSH on the SAME fork share mirror_identity ("github.com/you/app"), while another fork differs.
    c_https = make_fork(tmp_path / "host_c" / "widgets", "https://github.com/you/app.git")
    c_ssh = make_fork(tmp_path / "host_d" / "widgets", "git" + "@github.com:you/app.git")
    c_other = make_fork(tmp_path / "host_e" / "widgets", "https://github.com/other/app.git")
    assert repo_config.mirror_identity(c_https) == "github.com/you/app"
    assert repo_config.mirror_identity(c_ssh) == "github.com/you/app"
    assert repo_config.mirror_identity(c_other) == "github.com/other/app"


def test_commented_and_inline_remote_headers_honored_in_scan_and_repo_list(tmp_path, monkeypatch):
    """Valid Git config headers with trailing comments (`[remote "upstream"] # default PR base`)
    and inline remote sections are parsed identically to Git across repo_config, ade repo list, and scan."""
    import ade_basement
    from _gl import repo_config

    home = greenlight.STATE
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    monkeypatch.setattr(ade_basement, "panes", list)
    monkeypatch.setattr(ade_basement, "revive", lambda: None)
    monkeypatch.setattr(ade_basement, "terminals", lambda **_k: [])
    monkeypatch.setattr(ade_basement.external, "agents", lambda **_k: [])

    env = _make_fork_checkout(
        tmp_path,
        origin_url="https://github.com/lingyicute/ghcli.git",
        upstream_url="https://github.com/org/app.git",
        branch="trunk",
    )
    main, wt = env["main"], env["wt"]
    wt_sha = _git(wt, "rev-parse", "HEAD")

    cfg = main / ".git" / "config"
    text = cfg.read_text()
    assert '[remote "upstream"]' in text
    cfg.write_text(text.replace('[remote "upstream"]', '[remote "upstream"] # default PR base', 1))

    assert _git(main, "config", "remote.upstream.gh-resolved") == "base"
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    (home / "repos.json").write_text(json.dumps([str(main)]))
    repos = greenlight.orca("repo", "list")["repos"]
    entry = next(r for r in repos if os.path.realpath(r["path"]) == os.path.realpath(main))
    assert entry["gitRemoteIdentity"]["canonicalKey"] == "github.com/org/app"

    pr_15453 = _gh_pr_node(15453, branch="trunk", sha=wt_sha, head_repo="lingyicute/ghcli",
                           head_owner="lingyicute", cross=True, author="lingyicute")
    _install_gh_stub(monkeypatch, prs=[pr_15453], viewer="lingyicute")
    greenlight.orca("worktree", "set", "--worktree", str(wt), "--comment", "Trunk PR")
    scoped = greenlight.scan(save=False, workspace=str(wt))["rows"]
    assert scoped[0]["project"] == "org/app"
    assert scoped[0]["mr"] is not None and scoped[0]["mr"]["iid"] == 15453

    # Legacy dotted `[remote.upstream]` and backslash-escaped `[remote "up\stream"]` headers resolve identically.
    for hdr in ("[remote.upstream]", '[remote "up\\stream"]'):
        cfg.write_text(text.replace('[remote "upstream"]', hdr, 1))
        assert _git(main, "config", "remote.upstream.gh-resolved") == "base"
        assert repo_config.gh_resolved_bases(main) == ["upstream"]
        assert repo_config.remote_of(main) == ("github.com", "org/app")
        repos_alt = greenlight.orca("repo", "list")["repos"]
        entry_alt = next(r for r in repos_alt if os.path.realpath(r["path"]) == os.path.realpath(main))
        assert entry_alt["gitRemoteIdentity"]["canonicalKey"] == "github.com/org/app"
        scoped_alt = greenlight.scan(save=False, workspace=str(wt))["rows"]
        assert scoped_alt[0]["project"] == "org/app"
        assert scoped_alt[0]["mr"] is not None and scoped_alt[0]["mr"]["iid"] == 15453

    # Inline multi-section `[core] [remote "upstream"] gh-resolved = base` also resolves cleanly.
    cfg.write_text(text.replace("\tgh-resolved = base\n", "") + '\n[core] [remote "upstream"] gh-resolved = base\n')
    assert _git(main, "config", "remote.upstream.gh-resolved") == "base"
    assert repo_config.gh_resolved_bases(main) == ["upstream"]
    assert repo_config.remote_of(main) == ("github.com", "org/app")

    # Inline `[remote "upstream"] [core]` puts subsequent keys under `core`, NOT `remote.upstream`.
    cfg.write_text(text.replace("\tgh-resolved = base\n", "") + '\n[remote "upstream"] [core]\n\tgh-resolved = base\n')
    assert repo_config.gh_resolved_bases(main) == []
    assert repo_config.remote_of(main) == ("github.com", "lingyicute/ghcli")

    # Unclosed/malformed section headers fail closed via Git.
    for bad_hdr in (
        '[branch "x]y"',
        '[branch "x\\',
        '[remote "upstream"]\u00a0gh-resolved = base',
        "[remote_bad] key = value",
        '[] [remote "upstream"] gh-resolved = base',
    ):
        cfg.write_text(text + f"\n{bad_hdr}\n")
        assert repo_config.remote_of(main) == ("", "")
        assert repo_config.hook_stems(main) == []


def test_local_gates_and_ws_state_select_upstream_develop_without_upstream_head(tmp_path, monkeypatch):
    """Targetless local_gates.base_ref and ws_state.base_ref select upstream/develop (not stale origin/develop)
    when upstream has only develop and no upstream/HEAD, so a docs-only commit leaves a failing *.py gate out of scope."""
    import local_gates
    import ws_state

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG", raising=False)

    env = _make_fork_checkout(tmp_path)
    main = env["main"]
    stale_sha = _git(main, "rev-parse", "origin/main")

    # Convert remotes to a develop-only repo: origin/develop is stale, upstream/develop adds src/up.py, no upstream/HEAD.
    _git(main, "checkout", "-q", "-b", "develop", stale_sha)
    (main / "src").mkdir()
    (main / "src" / "up.py").write_text("x = 1\n")
    _git(main, "add", "src/up.py")
    _git(main, "commit", "-qm", "upstream python commit")
    up_dev_sha = _git(main, "rev-parse", "HEAD")

    _git(main, "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/main")
    _git(main, "update-ref", "-d", "refs/remotes/origin/main")
    _git(main, "update-ref", "refs/remotes/origin/develop", stale_sha)
    _git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    _git(main, "update-ref", "refs/remotes/upstream/develop", up_dev_sha)

    wt_docs = tmp_path / "wt-docs"
    _git(main, "worktree", "add", "-q", "-b", "docs-only", str(wt_docs), up_dev_sha)
    (wt_docs / "NOTES.md").write_text("docs change\n")
    _git(wt_docs, "add", "NOTES.md")
    _git(wt_docs, "commit", "-qm", "docs only")

    assert local_gates.base_ref(wt_docs) == "refs/remotes/upstream/develop"
    assert ws_state.base_ref(str(wt_docs), {}) == "refs/remotes/upstream/develop"
    assert local_gates.touched(wt_docs) == ["NOTES.md"]
    assert ws_state.touched({"path": str(wt_docs), "mr": {}}) == ["NOTES.md"]

    gates = [{"name": "py-check", "cmd": "exit 3", "globs": ["*.py"], "on": ["verify"], "timeout": 10}]
    res = local_gates.run(wt_docs, phase="verify", target=None, gates=gates)
    assert res["complete"] is True
    assert res["outcomes"]["py-check"] == "out_of_scope"
    assert res["ran"] == []

    # Distinct case A: both upstream/main and upstream/develop exist while origin/HEAD points to origin/develop ->
    # origin/HEAD branch hint selects upstream/develop over upstream/main for both callers, even when a local
    # branch named `origin/develop` exists (which would make `symbolic-ref --short` return `remotes/origin/develop`).
    _git(main, "update-ref", "refs/remotes/upstream/main", stale_sha)
    _git(main, "branch", "origin/develop", stale_sha)
    assert local_gates.base_ref(wt_docs) == "refs/remotes/upstream/develop"
    assert ws_state.base_ref(str(wt_docs), {}) == "refs/remotes/upstream/develop"

    # Distinct case B: origin/HEAD absent and only upstream/develop available (with stale origin/main) ->
    # explicit upstream/develop fallback still beats stale origin/main for both callers.
    _git(main, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
    _git(main, "update-ref", "-d", "refs/remotes/upstream/main")
    _git(main, "update-ref", "refs/remotes/origin/main", stale_sha)
    assert local_gates.base_ref(wt_docs) == "refs/remotes/upstream/develop"
    assert ws_state.base_ref(str(wt_docs), {}) == "refs/remotes/upstream/develop"

    # Distinct case C: local branch named `upstream/develop` MUST NOT shadow missing `refs/remotes/upstream/develop`.
    _git(main, "update-ref", "-d", "refs/remotes/upstream/develop")
    wt_shadow = tmp_path / "wt-shadow"
    _git(main, "worktree", "add", "-q", "-b", "upstream/develop", str(wt_shadow), stale_sha)
    (wt_shadow / "app.py").write_text("y = 2\n")
    _git(wt_shadow, "add", "app.py")
    _git(wt_shadow, "commit", "-qm", "shadow python change")
    assert local_gates.base_ref(wt_shadow) == "refs/remotes/origin/main"
    assert ws_state.base_ref(str(wt_shadow), {}) == "refs/remotes/origin/main"
    assert local_gates.touched(wt_shadow) == ["app.py"]
    res_shadow = local_gates.run(wt_shadow, phase="verify", target=None, gates=gates)
    assert res_shadow["outcomes"]["py-check"] == "fail"
