"""Unit tests for batched GitLab GraphQL live renewal, branch batching, merged MR caching, and cleanup optimizations."""
from __future__ import annotations

import json
import subprocess
import time
import types
from pathlib import Path

import cleanup
import greenlight
from gl_core import forge


def _gl_listed(iid: int, *, updated_at: str = "2026-12-29T10:00:00.500Z", sha: str = "abc123", status: str = "ci_still_running"):
    return {
        "iid": iid,
        "updated_at": updated_at,
        "sha": sha,
        "detailed_merge_status": status,
        "has_conflicts": False,
        "draft": False,
        "blocking_discussions_resolved": True,
        "target_branch": "main",
        "title": f"MR {iid}",
        "milestone": None,
        "labels": [],
        "assignees": [],
        "reviewers": [],
    }


def _gl_full_mr(
    iid: int,
    *,
    updated_at: str = "2026-12-29T10:00:00.500Z",
    sha: str = "abc123",
    pl_id: int = 100,
    pl_status: str = "running",
    dms: str = "ci_still_running",
    notes: int = 2,
    resolvable: int = 1,
    resolved: int = 1,
):
    return {
        "iid": iid,
        "state": "opened",
        "web_url": f"https://gitlab.com/acme/app/-/merge_requests/{iid}",
        "title": f"MR {iid}",
        "source_branch": f"feat-{iid}",
        "target_branch": "main",
        "sha": sha,
        "updated_at": updated_at,
        "user_notes_count": notes,
        "draft": False,
        "has_conflicts": False,
        "detailed_merge_status": dms,
        "blocking_discussions_resolved": resolvable == resolved,
        "author": {"username": greenlight._me()},
        "head_pipeline": {"id": pl_id, "status": pl_status, "web_url": f"https://gitlab.com/acme/app/-/pipelines/{pl_id}"},
        "_discussions": [{"notes": [{"resolvable": True, "resolved": True, "author": {"username": "bob"}}]}] * resolved
        + [{"notes": [{"resolvable": True, "resolved": False, "author": {"username": "bob"}}]}] * (resolvable - resolved),
        "_approved_by": [],
        "_approvals_required": 1,
        "_approvals_left": 1,
        "_can_approve": True,
        "_gl_seen": [notes, resolvable, resolved],
    }


def _gl_live_node(
    iid: int,
    *,
    updated_at: str = "2026-12-29T10:00:00Z",
    sha: str = "abc123",
    pl_id: int = 100,
    pl_status: str = "SUCCESS",
    dms: str = "MERGEABLE",
    notes: int = 2,
    resolvable: int = 1,
    resolved: int = 1,
    approved_by: list[str] | None = None,
    req: int = 1,
    left: int = 0,
):
    return {
        "iid": str(iid),
        "state": "opened",
        "updatedAt": updated_at,
        "draft": False,
        "conflicts": False,
        "detailedMergeStatus": dms,
        "diffHeadSha": sha,
        "userNotesCount": notes,
        "resolvableDiscussionsCount": resolvable,
        "resolvedDiscussionsCount": resolved,
        "headPipeline": {
            "id": f"gid://gitlab/Ci::Pipeline/{pl_id}",
            "status": pl_status,
            "path": f"/acme/app/-/pipelines/{pl_id}",
        },
        "approvalsRequired": req,
        "approvalsLeft": left,
        "approvedBy": {"nodes": [{"username": u} for u in (approved_by or ["bob"])]},
    }


def test_gl_live_and_gl_renew_batches_running_and_expired_skips_fresh(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()

    # MR 1: live running pipeline (at=0 -> needs_renew)
    # MR 2: expired TTL reusable MR (needs_renew)
    # MR 3: fresh reusable MR (should NOT be queried by gl_renew!)
    # MR 4: running pipeline that transitioned to FAILED (must fail closed so mr_details fetches _failed_jobs)
    # MR 5: comment count changed (must fail closed so mr_details fetches _discussions)
    # MR 6: newly merge_request_blocked (must fail closed so mr_details fetches /blocks)
    listed = {
        ("acme/app", i): _gl_listed(i, status="mergeable" if i in (2, 3) else "ci_still_running")
        for i in range(1, 7)
    }
    cache = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    for i in range(1, 7):
        fp = forge.mr_fingerprint(listed[("acme/app", i)])
        pl_st = "success" if i in (2, 3) else "running"
        dms = "mergeable" if i in (2, 3) else "ci_still_running"
        cache.put("gitlab", "acme/app", i, fp, _gl_full_mr(i, pl_status=pl_st, dms=dms))
    # Expire MR 2
    cache.entries[cache.key("gitlab", "acme/app", 2)]["at"] = time.time() - 1000
    cache.save(prune=True)

    cache2 = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    gql_calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        gql_calls.append(list(cmd))
        return json.dumps({
            "data": {
                "project": {
                    "mergeRequests": {
                        "nodes": [
                            _gl_live_node(1, pl_status="SUCCESS", dms="MERGEABLE", approved_by=["alice"], left=0),
                            _gl_live_node(2, pl_status="SUCCESS", dms="MERGEABLE", approved_by=["alice", "bob"], left=0),
                            _gl_live_node(4, pl_status="FAILED", dms="CI_MUST_PASS"),
                            _gl_live_node(5, notes=3),
                            _gl_live_node(6, pl_status="SUCCESS", dms="MERGE_REQUEST_BLOCKED"),
                        ]
                    }
                }
            }
        })

    gl_stub = types.SimpleNamespace(
        run=fake_run,
        forge_host=lambda p: "",
        forge_for_host=lambda h: "gitlab",
        lifecycle_doc=lambda p: {"stages": [{"done": "ci_green"}]},
    )
    forge.gl_renew(cache2, listed, gl=gl_stub)

    # One single GraphQL batch queried [1, 2, 4, 5, 6] and skipped fresh MR 3
    assert len(gql_calls) == 1
    q_arg = next(a for a in gql_calls[0] if a.startswith("query="))
    assert '"3"' not in q_arg and '"1"' in q_arg and '"2"' in q_arg

    # MR 1 & 2 renewed in place (live=True -> cache hits with updated pipeline & approvals!)
    m1 = cache2.get("gitlab", "acme/app", 1, forge.mr_fingerprint(listed[("acme/app", 1)]))
    assert m1 is not None and m1["head_pipeline"]["status"] == "success"
    assert m1["detailed_merge_status"] == "mergeable" and m1["_approved_by"] == ["alice"] and m1["_approvals_left"] == 0

    m2 = cache2.get("gitlab", "acme/app", 2, forge.mr_fingerprint(listed[("acme/app", 2)]))
    assert m2 is not None and m2["_approved_by"] == ["alice", "bob"]

    # MR 3 hit directly from fresh cache without GraphQL
    assert cache2.get("gitlab", "acme/app", 3, forge.mr_fingerprint(listed[("acme/app", 3)])) is not None

    # MR 4 (failed pipeline), MR 5 (new comment), MR 6 (newly blocked) failed closed -> cache miss!
    for i in (4, 5, 6):
        assert cache2.get("gitlab", "acme/app", i, forge.mr_fingerprint(listed[("acme/app", i)])) is None, i


def test_gl_renew_fails_closed_for_check_stage_and_graphql_errors(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    listed = {("acme/app", 10): _gl_listed(10)}
    fp = forge.mr_fingerprint(listed[("acme/app", 10)])
    cache = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    cache.put("gitlab", "acme/app", 10, fp, _gl_full_mr(10, pl_status="running"))
    cache.save(prune=True)

    # Lifecycle with check= stage must fail closed when pipeline is live/changed
    cache2 = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    gl_checks = types.SimpleNamespace(
        run=lambda cmd, **_kw: json.dumps({"data": {"project": {"mergeRequests": {"nodes": [_gl_live_node(10)]}}}}),
        forge_host=lambda p: "",
        forge_for_host=lambda h: "gitlab",
        lifecycle_doc=lambda p: {"stages": [{"done": "check=lint"}]},
    )
    forge.gl_renew(cache2, listed, gl=gl_checks)
    assert cache2.get("gitlab", "acme/app", 10, fp) is None

    # GraphQL errors (e.g. GitLab CE missing EE field) fail closed without raising
    cache3 = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    gl_err = types.SimpleNamespace(
        run=lambda cmd, **_kw: json.dumps({"errors": [{"message": "Field approvalsLeft doesn't exist"}]}),
        forge_host=lambda p: "",
        forge_for_host=lambda h: "gitlab",
        lifecycle_doc=lambda p: {"stages": [{"done": "ci_green"}]},
    )
    forge.gl_renew(cache3, listed, gl=gl_err)
    assert cache3.get("gitlab", "acme/app", 10, fp) is None


def test_merged_gitlab_mr_cached_under_merged_fp(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    cache = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    calls = 0

    def fetch(proj, iid, f):
        nonlocal calls
        calls += 1
        return {"iid": iid, "state": "merged", "sha": "deadbeef", "author": {"username": "octo"}}

    first = forge.cached_mr_details("acme/app", 42, "gitlab", None, cache, mr_details_fn=fetch)
    second = forge.cached_mr_details("acme/app", 42, "gitlab", None, cache, mr_details_fn=fetch)
    assert first == second and calls == 1


def test_gl_branch_mrs_batches_and_falls_back_on_truncation():
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        return json.dumps({
            "data": {
                "project": {
                    "mergeRequests": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [
                            {"iid": "5", "sourceBranch": "feat-a", "createdAt": "2026-12-01T00:00:00Z"},
                            {"iid": "9", "sourceBranch": "feat-a", "createdAt": "2026-12-02T00:00:00Z"},
                            {"iid": "12", "sourceBranch": "feat-b", "createdAt": "2026-12-03T00:00:00Z"},
                        ],
                    }
                }
            }
        })

    gl_stub = types.SimpleNamespace(run=fake_run, forge_host=lambda p: "git.corp.local", forge_for_host=lambda h: "gitlab")
    got = forge.gl_branch_mrs("acme/app", ["feat-a", "feat-b", "feat-none"], gl=gl_stub)
    assert got == {"feat-a": 9, "feat-b": 12, "feat-none": None}
    assert len(calls) == 1 and calls[0][:4] == ["glab", "api", "--hostname", "git.corp.local"]

    # Truncated response omits batch so caller falls back per-branch
    gl_trunc = types.SimpleNamespace(
        run=lambda cmd, **_kw: json.dumps({"data": {"project": {"mergeRequests": {"pageInfo": {"hasNextPage": True}, "nodes": []}}}}),
        forge_host=lambda p: "",
        forge_for_host=lambda h: "gitlab",
    )
    assert forge.gl_branch_mrs("acme/app", ["feat-a", "feat-b"], gl=gl_trunc) == {}


def test_rowscanner_closing_caches_gitlab_404_issues(gl_home, monkeypatch):
    gl_calls: list[str] = []

    def fake_gl(path, host=""):
        gl_calls.append(path)
        e = RuntimeError(f"glab api {path}: HTTP 404 Not Found")
        e._gl_class = "not_found"  # type: ignore[attr-defined]
        raise e

    monkeypatch.setattr(greenlight, "gl", fake_gl)
    row = {"forge": "gitlab", "project": "acme/app", "path": "/tmp/x", "branch": "feat"}
    c1 = greenlight.MrCache(full_scan=True)
    s1 = greenlight.RowScanner(({}, {}, {}, {}), c1, {}, {}, {}, True)
    assert s1.closing(row, 999) is None
    assert len(gl_calls) == 1
    c1.save(prune=True)

    # Second scan reuses cached 404 -> 0 gl calls!
    c2 = greenlight.MrCache(full_scan=True)
    s2 = greenlight.RowScanner(({}, {}, {}, {}), c2, {}, {}, {}, True)
    assert s2.closing(row, 999) is None
    assert len(gl_calls) == 1

    # force_refresh bypasses negative cache
    c3 = greenlight.MrCache(full_scan=True, force_refresh=True)
    s3 = greenlight.RowScanner(({}, {}, {}, {}), c3, {}, {}, {}, True)
    assert s3.closing(row, 999) is None
    assert len(gl_calls) == 2


def test_cleanup_gitlab_seeding_blocking_skip_not_found_cache_and_merged_reuse(gl_home, monkeypatch):
    cleanup.clear_caches()
    now = time.time()
    repo = cleanup.Repo.__new__(cleanup.Repo)
    repo.path, repo.error, repo.host, repo.project, repo.base, repo.default = "/r", None, "gitlab.com", "acme/widgets", "origin/main", "main"
    repo._forge = "gitlab"

    # 1. Open GitLab review MR seeded from last.json when can_approve=True and ME not in approved_by
    (gl_home / "last.json").write_text(json.dumps({
        "ts": now - 5,
        "rows": [
            {"path": "/w/rev1", "project": "acme/widgets", "forge": "gitlab", "branch": "mr-50",
             "next": {"step": "review", "owner": "me"},
             "mr": {"iid": 50, "state": "opened", "role": "review", "sha": "h50", "approved_by": ["bob"],
                    "can_approve": True, "source_branch": "peer/feat", "target_branch": "main"}},
            {"path": "/w/rev2", "project": "acme/widgets", "forge": "gitlab", "branch": "mr-51",
             "next": {"step": "review", "owner": "me"},
             "mr": {"iid": 51, "state": "opened", "role": "review", "sha": "h51", "approved_by": [],
                    "can_approve": False, "source_branch": "peer/other", "target_branch": "main"}},
        ],
    }))
    cleanup.clear_caches()
    assert cleanup._seed_from_last(repo, "/w/rev1", "mr-50", [50], "h50", now) == [
        {"label": "!50", "iid": 50, "state": "open", "sha": "h50", "merged_at": None, "target": "main"}
    ]
    # can_approve=False on mr-51 checkout must NOT be seeded (might be "not mine to approve" candidate!)
    assert cleanup._seed_from_last(repo, "/w/rev2", "mr-51", [51], "h51", now) is None

    # 2. mr_cache.json seeds open GitLab MR even without iids (by source_branch) AND reuses immutable merged MR by iid
    (gl_home / cleanup.greenlight.MR_CACHE).write_text(json.dumps({
        "scans": 1,
        "mrs": {
            "gitlab:acme/widgets#60": {
                "at": now - 5,
                "mr": {"iid": 60, "state": "opened", "sha": "h60", "source_branch": "feat-cached",
                       "target_branch": "main", "author": {"username": "peer"}, "_approved_by": [], "_can_approve": True},
            },
            "gitlab:acme/widgets#70": {
                "at": now - 500,
                "mr": {"iid": 70, "state": "merged", "sha": "h70", "source_branch": "done-70",
                       "target_branch": "main", "merged_at": "2026-12-28T10:00:00Z", "author": {"username": cleanup.ME}},
            },
        },
        "branches": {},
    }))
    cleanup.clear_caches()
    assert cleanup._seed_from_mr_cache(repo, "/w/c60", "feat-cached", "feat-cached", [], "h60", now) == [
        {"label": "!60", "iid": 60, "state": "open", "sha": "h60", "merged_at": None, "target": "main"}
    ]

    # 3. Repo.mrs() reuses merged #70 from mr_cache.json, skips /approvals when blocking.cached() is blocking/None,
    #    and caches 404 MR #999 so a second pass makes 0 calls for #999!
    glab_calls: list[str] = []

    def fake_run(cmd, **_kw):
        glab_calls.append(cmd[-1])
        ep = cmd[-1]
        if "source_branch=" in ep:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([]), "")
        if ep.endswith("/merge_requests/999"):
            e = RuntimeError("glab api projects/acme%2Fwidgets/merge_requests/999: HTTP 404 Not Found")
            e._gl_class = "not_found"  # type: ignore[attr-defined]
            raise e
        if ep.endswith("/merge_requests/80"):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "iid": 80, "state": "opened", "sha": "h80", "source_branch": "peer/80",
                "target_branch": "main", "author": {"username": "peer"},
            }), "")
        if ep.endswith("/versions?per_page=100"):
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"head_commit_sha": "v1"}, {"head_commit_sha": "v2"}]), "")
        raise AssertionError(f"unexpected call: {cmd}")

    monkeypatch.setattr(cleanup, "run", fake_run)
    # Blocked MR #80 skips /approvals completely!
    monkeypatch.setattr(cleanup.blocking, "cached", lambda: {"acme/widgets!80": {"reason": "discussion"}})
    got = repo.mrs(None, [70, 80, 999])
    assert [(m["iid"], m["state"]) for m in got] == [(80, "open"), (70, "merged")]
    assert not any(c.endswith("/70") for c in glab_calls), "merged #70 reused from mr_cache.json"
    assert not any(c.endswith("/80/approvals") for c in glab_calls), "blocked #80 skipped /approvals"
    assert sum(1 for c in glab_calls if c.endswith("/999")) == 1

    # Second pass: #999 hits cleanup_not_found.json -> 0 calls for #999!
    glab_calls.clear()
    got2 = repo.mrs(None, [70, 999])
    assert [(m["iid"], m["state"]) for m in got2] == [(70, "merged")]
    assert glab_calls == []

    # 4. Merged GitLab MR pushed_heads() cached in pr_history.json
    m70 = {"iid": 70, "state": "merged"}
    assert cleanup._gl_pushed_heads(repo, m70) == ["v1", "v2"]
    assert cleanup._gl_pushed_heads(repo, m70) == ["v1", "v2"]
    assert sum(1 for c in glab_calls if "/versions" in c) == 1


def test_cleanup_gitlab_prefetch_batches_branches_and_iids(gl_home, monkeypatch):
    cleanup.clear_caches()
    repo = cleanup.Repo.__new__(cleanup.Repo)
    repo.path, repo.error, repo.host, repo.project, repo.base, repo.default = "/r", None, "gitlab.com", "acme/widgets", "origin/main", "main"
    repo._forge = "gitlab"
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        assert "graphql" in cmd, f"expected single GraphQL prefetch, got {cmd}"
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "data": {
                "project": {
                    "byBranch": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [
                            {
                                "iid": "10", "state": "merged", "diffHeadSha": "s10", "title": "T10",
                                "webUrl": "https://gitlab.com/acme/widgets/-/merge_requests/10",
                                "mergedAt": "2026-12-28T00:00:00Z", "closedAt": None,
                                "sourceBranch": "feat-10", "targetBranch": "main",
                                "sourceProjectId": 1, "targetProjectId": 1,
                                "author": {"username": cleanup.ME}, "approvedBy": {"nodes": []},
                            },
                            {
                                "iid": "11", "state": "opened", "diffHeadSha": "s11", "title": "T11",
                                "webUrl": "https://gitlab.com/acme/widgets/-/merge_requests/11",
                                "mergedAt": None, "closedAt": None,
                                "sourceBranch": "feat-11", "targetBranch": "main",
                                "sourceProjectId": 1, "targetProjectId": 1,
                                "author": {"username": "peer"}, "approvedBy": {"nodes": [{"username": cleanup.ME}]},
                            },
                        ],
                    },
                    "byIid": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [],
                    },
                }
            }
        }), "")

    monkeypatch.setattr(cleanup, "run", fake_run)
    monkeypatch.setattr(cleanup.blocking, "cached", dict)
    repo.prefetch(["feat-10", "feat-11"], [999])
    assert len(calls) == 1

    # Both workspaces answered from prefetched GraphQL data -> 0 extra REST calls (even for approved review #11 and missing #999)!
    assert repo.mrs("feat-10", [999])[0]["state"] == "merged"
    assert repo.mrs("feat-11", [])[0]["state"] == "approved by me"
    assert len(calls) == 1
