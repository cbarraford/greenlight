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
        "approvedBy": {"pageInfo": {"hasNextPage": False}, "nodes": [{"username": u} for u in (approved_by or ["bob"])]},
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
                            _gl_live_node(6, pl_status="SUCCESS", dms="BLOCKED_STATUS"),
                        ]
                    }
                }
            }
        })

    gl_stub = types.SimpleNamespace(
        run=fake_run,
        forge_host=lambda p: "",
        forge_for_host=lambda h: "gitlab",
        CONFIG={},
        repo_main=lambda p: None,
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
        CONFIG={},
        repo_main=lambda p: None,
        lifecycle_doc=lambda p: {"stages": [{"done": "check=lint"}]},
    )
    forge.gl_renew(cache2, listed, gl=gl_checks)
    assert cache2.get("gitlab", "acme/app", 10, fp) is None

    # GraphQL errors (e.g. GitLab CE missing EE field) and malformed envelopes fail closed without raising
    for bad_payload in (
        {"errors": [{"message": "Field approvalsLeft doesn't exist"}]},
        {"data": ["unexpected"]},
        {"data": {"project": "not-a-dict"}},
    ):
        cache3 = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
        gl_err = types.SimpleNamespace(
            run=lambda cmd, _p=bad_payload, **_kw: json.dumps(_p),
            forge_host=lambda p: "",
            forge_for_host=lambda h: "gitlab",
            CONFIG={},
            repo_main=lambda p: None,
            lifecycle_doc=lambda p: {"stages": [{"done": "ci_green"}]},
        )
        forge.gl_renew(cache3, listed, gl=gl_err)
        assert cache3.get("gitlab", "acme/app", 10, fp) is None


def test_gl_renew_strict_validation_and_blocked_status_forces_full_read(tmp_path: Path):
    """BLOCKED_STATUS always forces a full read so blocker changes are never stale; unblocked clears blockers; bad fields fail closed."""
    state = tmp_path / "state"
    state.mkdir()
    listed = {("acme/app", 1): _gl_listed(1, status="merge_request_blocked")}
    fp = forge.mr_fingerprint(listed[("acme/app", 1)])
    base_mr = _gl_full_mr(1, pl_status="running", dms="merge_request_blocked") | {
        "_blocked_by": [2, 3], "_blocked_by_refs": [["acme/app", 2], ["acme/app", 3]],
    }
    cache = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    cache.put("gitlab", "acme/app", 1, fp, base_mr)
    cache.save(prune=True)

    def run_renew(node):
        c = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
        stub = types.SimpleNamespace(
            run=lambda cmd, **_kw: json.dumps({"data": {"project": {"mergeRequests": {"nodes": [node]}}}}),
            forge_host=lambda p: "",
            forge_for_host=lambda h: "gitlab",
            CONFIG={},
            repo_main=lambda p: None,
            lifecycle_doc=lambda p: {"stages": [{"done": "ci_green"}]},
        )
        forge.gl_renew(c, listed, gl=stub)
        return c.get("gitlab", "acme/app", 1, fp)

    # Already-blocked MR staying BLOCKED_STATUS must fail closed so mr_details re-fetches /blocks (e.g. !1 merged while !2 still blocks)
    assert run_renew(_gl_live_node(1, pl_status="SUCCESS", dms="BLOCKED_STATUS")) is None

    # Once no longer blocked, gl_renew succeeds in place and drops stale _blocked_by/_blocked_by_refs
    unblocked = run_renew(_gl_live_node(1, pl_status="SUCCESS", dms="MERGEABLE"))
    assert unblocked is not None and unblocked["detailed_merge_status"] == "mergeable"
    assert "_blocked_by" not in unblocked and "_blocked_by_refs" not in unblocked

    # Unknown enum, missing headPipeline, truncated approvedBy, empty username, non-bool draft, invalid timestamps -> fail closed
    for bad_node in (
        _gl_live_node(1, dms="SOME_FUTURE_ENUM"),
        {k: v for k, v in _gl_live_node(1).items() if k != "headPipeline"},
        _gl_live_node(1) | {"approvedBy": {"pageInfo": {"hasNextPage": True}, "nodes": [{"username": "bob"}]}},
        _gl_live_node(1) | {"approvedBy": {"pageInfo": {"hasNextPage": False}, "nodes": [{"username": ""}]}},
        _gl_live_node(1) | {"draft": None},
        _gl_live_node(1, updated_at="not-a-timestamp"),
    ):
        assert run_renew(bad_node) is None, bad_node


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

    gl_stub = types.SimpleNamespace(
        run=fake_run, forge_host=lambda p: "git.corp.local", forge_for_host=lambda h: "gitlab",
        CONFIG={}, repo_main=lambda p: None,
    )
    got = forge.gl_branch_mrs("acme/app", ["feat-a", "feat-b", "feat-none"], gl=gl_stub)
    assert got == {"feat-a": 9, "feat-b": 12, "feat-none": None}
    assert len(calls) == 1 and calls[0][:4] == ["glab", "api", "--hostname", "git.corp.local"]

    # Truncated response, missing pageInfo, malformed node (including non-ASCII / huge digit strings), or bad envelope fail closed
    for bad_payload in (
        {"data": {"project": {"mergeRequests": {"pageInfo": {"hasNextPage": True}, "nodes": []}}}},
        {"data": {"project": {"mergeRequests": {"nodes": []}}}},
        {"data": {"project": {"mergeRequests": {"pageInfo": {"hasNextPage": False}, "nodes": [{"iid": "bad", "sourceBranch": "feat-a"}]}}}},
        {"data": {"project": {"mergeRequests": {"pageInfo": {"hasNextPage": False}, "nodes": [{"iid": "²", "sourceBranch": "feat-a"}]}}}},
        {"data": {"project": {"mergeRequests": {"pageInfo": {"hasNextPage": False}, "nodes": [{"iid": "9" * 5000, "sourceBranch": "feat-a"}]}}}},
        {"data": ["bad"]},
    ):
        gl_bad = types.SimpleNamespace(
            run=lambda cmd, _p=bad_payload, **_kw: json.dumps(_p),
            forge_host=lambda p: "", forge_for_host=lambda h: "gitlab", CONFIG={}, repo_main=lambda p: None,
        )
        assert forge.gl_branch_mrs("acme/app", ["feat-a", "feat-b"], gl=gl_bad) == {}

    # gl_live ignores non-ASCII and oversized digit IIDs without raising ValueError; _gl_gid_int same
    gl_live_bad = types.SimpleNamespace(
        run=lambda cmd, **_kw: json.dumps({"data": {"project": {"mergeRequests": {"nodes": [
            {"iid": "²"}, {"iid": "9" * 5000}, {"iid": "7"},
        ]}}}}),
        forge_host=lambda p: "", forge_for_host=lambda h: "gitlab", CONFIG={}, repo_main=lambda p: None,
    )
    assert list(forge.gl_live("acme/app", [7], gl=gl_live_bad)) == [7]
    assert forge._gl_gid_int("gid://gitlab/Ci::Pipeline/²") is None
    assert forge._gl_gid_int("gid://gitlab/Ci::Pipeline/" + "9" * 5000) is None


def test_gl_host_flags_and_rowscanner_gitlab_branch_wiring(gl_home, monkeypatch):
    """_gl_host_flags honors GITLAB_HOST, and RowScanner.look_up_branches/_by_branch_forge batch GitLab without colliding with GitHub."""
    monkeypatch.setenv("GITLAB_HOST", "git.corp.local")
    monkeypatch.setattr(greenlight, "CONFIG", {"forges": {"git.corp.local": "gitlab"}})
    monkeypatch.setattr(greenlight, "repo_main", lambda p: "/repos/acme")
    assert forge._gl_host_flags("acme/app", gl=greenlight) == ["--hostname", "gitlab.com"]
    monkeypatch.delenv("GITLAB_HOST")

    gl_batch_calls: list[tuple[str, set[str]]] = []
    monkeypatch.setattr(greenlight, "gl_branch_mrs", lambda proj, brs: gl_batch_calls.append((proj, set(brs))) or {"b1": 11, "b2": None})
    monkeypatch.setattr(greenlight, "gh_branch_prs", lambda proj, brs, head_repo="": {"b1": 99, "b2": 100})
    monkeypatch.setattr(greenlight, "_local_head_sha", lambda r: "sha1")
    monkeypatch.setattr(greenlight, "lookup_branch", lambda r: (r["branch"], True))
    monkeypatch.setattr(greenlight, "gl", lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected REST call")))

    c = greenlight.MrCache(full_scan=True)
    s = greenlight.RowScanner(({}, {}, {}, {}), c, {}, {}, {}, False)
    rows = [
        {"forge": "gitlab", "project": "acme/app", "branch": "b1", "linked_mr": None, "path": ""},
        {"forge": "gitlab", "project": "acme/app", "branch": "b2", "linked_mr": None, "path": ""},
        {"forge": "github", "project": "acme/app", "branch": "b1", "linked_mr": None, "path": ""},
        {"forge": "github", "project": "acme/app", "branch": "b2", "linked_mr": None, "path": ""},
    ]
    s.look_up_branches(rows)
    assert gl_batch_calls == [("acme/app", {"b1", "b2"})]
    assert s._by_branch_forge(rows[0], "b1") == 11
    assert s._by_branch_forge(rows[1], "b2") is None
    assert s._by_branch_forge(rows[2], "b1") == 99


def test_rowscanner_closing_caches_gitlab_404_clears_on_success_and_ignores_non_404(gl_home, monkeypatch):
    gl_calls: list[str] = []
    mode = {"behavior": "404"}

    def fake_gl(path, host=""):
        gl_calls.append(path)
        if mode["behavior"] == "503":
            e = RuntimeError(f"glab api {path}: HTTP 503 Service Unavailable")
            e._gl_class = "transient"  # type: ignore[attr-defined]
            raise e
        if mode["behavior"] == "404":
            e = RuntimeError(f"glab api {path}: HTTP 404 Not Found")
            e._gl_class = "not_found"  # type: ignore[attr-defined]
            raise e
        return [{"iid": 77, "state": "opened"}]

    monkeypatch.setattr(greenlight, "gl", fake_gl)
    row = {"forge": "gitlab", "project": "acme/app", "path": "/tmp/x", "branch": "feat"}

    # 503 on issue #404 must NEVER be cached as 404!
    mode["behavior"] = "503"
    c0 = greenlight.MrCache(full_scan=True)
    s0 = greenlight.RowScanner(({}, {}, {}, {}), c0, {}, {}, {}, True)
    assert s0.closing(row, 404) is None
    c0.save(prune=True)
    assert "gitlab:acme/app:issue#404" not in greenlight.MrCache(full_scan=True).nf_entries

    # Real 404 is cached and reused on ordinary scan
    mode["behavior"] = "404"
    gl_calls.clear()
    c1 = greenlight.MrCache(full_scan=True)
    s1 = greenlight.RowScanner(({}, {}, {}, {}), c1, {}, {}, {}, True)
    assert s1.closing(row, 999) is None and len(gl_calls) == 1
    c1.save(prune=True)

    c2 = greenlight.MrCache(full_scan=True)
    s2 = greenlight.RowScanner(({}, {}, {}, {}), c2, {}, {}, {}, True)
    assert s2.closing(row, 999) is None and len(gl_calls) == 1

    # force_refresh succeeds -> clears negative cache even when saved with prune=False (_merge_disk_not_found)!
    mode["behavior"] = "ok"
    c3 = greenlight.MrCache(full_scan=False, force_refresh=True)
    s3 = greenlight.RowScanner(({}, {}, {}, {}), c3, {}, {}, {}, True)
    assert s3.closing(row, 999) == 77 and len(gl_calls) == 2
    c3.save(prune=False)

    # Subsequent ordinary scan sees the cleared entry and fetches live
    c4 = greenlight.MrCache(full_scan=True)
    s4 = greenlight.RowScanner(({}, {}, {}, {}), c4, {}, {}, {}, True)
    assert s4.closing(row, 999) == 77 and len(gl_calls) == 3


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
                       "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/60",
                       "source_project_id": 1, "target_project_id": 1,
                       "target_branch": "main", "author": {"username": "peer"}, "_approved_by": [], "_can_approve": True},
            },
            "gitlab:acme/widgets#70": {
                "at": now - 500,
                "mr": {"iid": 70, "state": "merged", "sha": "h70", "source_branch": "done-70",
                       "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/70",
                       "target_branch": "main", "merged_at": "2026-12-28T10:00:00Z", "author": {"username": cleanup.ME}},
            },
            "gitlab:acme/widgets#71": {
                "at": now - 5,
                "mr": {"iid": 71, "state": "opened", "sha": "h71", "source_branch": "fork-collision",
                       "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/71",
                       "source_project_id": 999, "target_project_id": 1,
                       "target_branch": "main", "author": {"username": "stranger"}, "_approved_by": [], "_can_approve": True},
            },
            "gitlab:acme/widgets#72": {
                "at": now - 5,
                "mr": {"iid": 72, "state": "opened", "sha": "h72", "source_branch": "superseded",
                       "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/72",
                       "source_project_id": 1, "target_project_id": 1,
                       "target_branch": "main", "author": {"username": cleanup.ME}, "_approved_by": [], "_can_approve": True},
            },
            "gitlab:acme/widgets#73": {
                "at": now - 5,
                "mr": {"iid": 73, "state": "merged", "sha": "h73", "source_branch": "superseded",
                       "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/73",
                       "source_project_id": 1, "target_project_id": 1,
                       "target_branch": "main", "author": {"username": cleanup.ME}},
            },
        },
        "branches": {},
    }))
    cleanup.clear_caches()
    assert cleanup._seed_from_mr_cache(repo, "/w/c60", "feat-cached", "feat-cached", [], "h60", now) == [
        {"label": "!60", "iid": 60, "state": "open", "sha": "h60", "merged_at": None, "target": "main"}
    ]
    # Stranger's fork MR and stale open MR superseded by newer merged MR are NOT seeded
    assert cleanup._seed_from_mr_cache(repo, "/w/c71", "fork-collision", "fork-collision", [], "h71", now) is None
    assert cleanup._seed_from_mr_cache(repo, "/w/c72", "superseded", "superseded", [], "h72", now) is None
    # Host+port-scoped merged MR cache and mr_cache seeding never match another port or missing web_url
    assert cleanup._cached_merged_gitlab_mr("gitlab.com", "acme/widgets", 70) is not None
    assert cleanup._cached_merged_gitlab_mr("git.corp.local", "acme/widgets", 70) is None

    (gl_home / cleanup.greenlight.MR_CACHE).write_text(json.dumps({
        "scans": 1,
        "mrs": {
            "gitlab:acme/widgets#81": {
                "at": now - 5,
                "mr": {"iid": 81, "state": "merged", "sha": "h81", "source_branch": "port-81",
                       "web_url": "https://git.corp.local:8443/acme/widgets/-/merge_requests/81",
                       "target_branch": "main", "author": {"username": cleanup.ME}},
            },
            "gitlab:acme/widgets#82": {
                "at": now - 5,
                "mr": {"iid": 82, "state": "opened", "sha": "h82", "source_branch": "port-82",
                       "web_url": "https://git.corp.local:8443/acme/widgets/-/merge_requests/82",
                       "source_project_id": 1, "target_project_id": 1,
                       "target_branch": "main", "author": {"username": cleanup.ME}, "_approved_by": [], "_can_approve": True},
            },
            "gitlab:acme/widgets#83": {
                "at": now - 5,
                "mr": {"iid": 83, "state": "opened", "sha": "h83", "source_branch": "no-url",
                       "source_project_id": 1, "target_project_id": 1,
                       "target_branch": "main", "author": {"username": cleanup.ME}, "_approved_by": [], "_can_approve": True},
            },
        },
        "branches": {},
    }))
    cleanup.clear_caches()
    assert cleanup._cached_merged_gitlab_mr("git.corp.local:8443", "acme/widgets", 81) is not None
    assert cleanup._cached_merged_gitlab_mr("git.corp.local:9443", "acme/widgets", 81) is None
    assert cleanup._cached_merged_gitlab_mr("git.corp.local", "acme/widgets", 81) is None
    assert cleanup._gl_endpoint("git.corp.local:0") == ""
    port_repo = cleanup.Repo.__new__(cleanup.Repo)
    port_repo.path, port_repo.error, port_repo.host, port_repo.project, port_repo.base, port_repo.default = (
        "/r", None, "git.corp.local:9443", "acme/widgets", "origin/main", "main"
    )
    port_repo._forge = "gitlab"
    assert cleanup._seed_from_mr_cache(port_repo, "/w/p82", "port-82", "port-82", [82], "h82", now) is None
    assert cleanup._seed_from_mr_cache(port_repo, "/w/p82", "port-82", "port-82", [], "h82", now) is None
    port_repo.host = "git.corp.local:8443"
    assert cleanup._seed_from_mr_cache(port_repo, "/w/p82", "port-82", "port-82", [82], "h82", now) is not None
    assert cleanup._seed_from_mr_cache(port_repo, "/w/p82", "port-82", "port-82", [], "h82", now) is not None
    # Missing web_url fails closed in both iid and branch seeding
    assert cleanup._seed_from_mr_cache(port_repo, "/w/p83", "no-url", "no-url", [83], "h83", now) is None
    assert cleanup._seed_from_mr_cache(port_repo, "/w/p83", "no-url", "no-url", [], "h83", now) is None

    # Restore merged #70 in mr_cache for Repo.mrs() reuse test below
    (gl_home / cleanup.greenlight.MR_CACHE).write_text(json.dumps({
        "scans": 1,
        "mrs": {
            "gitlab:acme/widgets#70": {
                "at": now - 500,
                "mr": {"iid": 70, "state": "merged", "sha": "h70", "source_branch": "done-70",
                       "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/70",
                       "target_branch": "main", "merged_at": "2026-12-28T10:00:00Z", "author": {"username": cleanup.ME}},
            },
        },
        "branches": {},
    }))
    cleanup.clear_caches()

    # _gl_open_review_keep fails closed when approved by me OR when my username is unknown and approvals exist
    assert cleanup._gl_open_review_keep({"approved_by": [cleanup.ME], "can_approve": True}, "mr-1") is False
    orig_me, orig_gl_me = cleanup.ME, cleanup.greenlight._me
    monkeypatch.setattr(cleanup, "ME", "")
    monkeypatch.setattr(cleanup.greenlight, "_me", lambda: "")
    assert cleanup._gl_open_review_keep({"approved_by": ["someone"], "can_approve": True}, "mr-1") is False
    assert cleanup._gl_open_review_keep({"approved_by": [], "can_approve": True}, "mr-1") is True
    monkeypatch.setattr(cleanup, "ME", orig_me)
    monkeypatch.setattr(cleanup.greenlight, "_me", orig_gl_me)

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
                                "author": {"username": cleanup.ME}, "approvedBy": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            },
                            {
                                "iid": "11", "state": "opened", "diffHeadSha": "s11", "title": "T11",
                                "webUrl": "https://gitlab.com/acme/widgets/-/merge_requests/11",
                                "mergedAt": None, "closedAt": None,
                                "sourceBranch": "feat-11", "targetBranch": "main",
                                "sourceProjectId": 1, "targetProjectId": 1,
                                "author": {"username": "peer"},
                                "approvedBy": {"pageInfo": {"hasNextPage": False}, "nodes": [{"username": cleanup.ME}]},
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
    assert 'byIid: mergeRequests(iids: ["999"], first: 1)' in calls[0][-1]  # byIid uses exact count, not 100


def test_cleanup_edge_cases_503_on_404_malformed_prefetch_fresh_paths_and_prefetch_wiring(gl_home, monkeypatch):
    """Covers cleanup.run _gl_class preservation, 503 on !404, malformed prefetch fail-closed, fresh paths, and _prefetch wiring."""
    cleanup.clear_caches()
    repo = cleanup.Repo.__new__(cleanup.Repo)
    repo.path, repo.error, repo.host, repo.project, repo.base, repo.default = "/r", None, "gitlab.com", "acme/widgets", "origin/main", "main"
    repo._forge = "gitlab"

    # 1. cleanup.run preserves _gl_class from greenlight.run; a 503 on MR !404 is NEVER cached in cleanup_not_found.json
    def fake_gl_run(cmd, **_kw):
        e = RuntimeError("glab api projects/acme%2Fwidgets/merge_requests/404: HTTP 503 Service Unavailable")
        e._gl_class = "transient"  # type: ignore[attr-defined]
        raise e

    monkeypatch.setattr(cleanup.greenlight, "run", fake_gl_run)
    try:
        repo.mrs(None, [404])
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert getattr(exc, "_gl_class", None) == "transient"
    assert not cleanup._is_not_found("gitlab.com", "acme/widgets", 404)

    # 2. Malformed GraphQL prefetch nodes (null author / missing pageInfo / non-ASCII or huge iid) fail closed
    assert cleanup._gl_gql_to_rest({"iid": "²", "state": "opened", "author": {"username": "a"}}) is None
    assert cleanup._gl_gql_to_rest({"iid": "9" * 5000, "state": "opened", "author": {"username": "a"}}) is None
    found_b: dict = {}
    found_i: dict = {}
    bad_proj = {
        "byBranch": {"pageInfo": {"hasNextPage": False}, "nodes": [{"iid": "5", "state": "opened", "author": None}]},
        "byIid": {"pageInfo": {"hasNextPage": False}, "nodes": [{"iid": "5", "state": "opened", "author": None}]},
    }
    cleanup._collect_gl_prefetched_branches(bad_proj, ["b5"], found_b)
    cleanup._collect_gl_prefetched_iids(bad_proj, [5], found_i)
    assert found_b == {} and found_i == {}
    no_pi = {"byBranch": {"nodes": []}, "byIid": {"nodes": []}}
    cleanup._collect_gl_prefetched_branches(no_pi, ["b5"], found_b)
    cleanup._collect_gl_prefetched_iids(no_pi, [5], found_i)
    assert found_b == {} and found_i == {}

    # 3. Direct resolution clears stale negative cache, and GREENLIGHT_CLEANUP_FRESH_PATHS / allow_seed=False bypass negative cache
    cleanup._record_not_found("gitlab.com", "acme/widgets", 123)
    assert cleanup._is_not_found("gitlab.com", "acme/widgets", 123)
    live_calls: list[str] = []

    def live_run(cmd, **_kw):
        live_calls.append(cmd[-1])
        if cmd[-1].endswith("/merge_requests/123"):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "iid": 123, "state": "opened", "sha": "h123", "source_branch": "feat-123",
                "target_branch": "main", "author": {"username": cleanup.ME},
            }), "")
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    monkeypatch.setattr(cleanup, "run", live_run)
    monkeypatch.setenv("GREENLIGHT_CLEANUP_FRESH_PATHS", json.dumps(["/w/fresh"]))
    monkeypatch.setattr(cleanup.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(cleanup, "git", lambda p, *a, **k: "h123" if a[:1] == ("rev-parse",) else "")
    verdict, reason = cleanup.evaluate(
        {"id": "w1", "path": "/w/fresh", "branch": "refs/heads/feat-123", "linkedGitLabMR": 123},
        repo, set(), allow_seed=True,
    )
    assert verdict == "keep" and "!123" in reason and any("/merge_requests/123" in c for c in live_calls)
    assert not cleanup._is_not_found("gitlab.com", "acme/widgets", 123)

    # 4. Module-level cleanup._prefetch passes unseeded branches and non-cached iids to GitLab Repo.prefetch, skipping fresh paths
    monkeypatch.setenv("GREENLIGHT_CLEANUP_FRESH_PATHS", json.dumps(["/w/skip-fresh"]))
    cleanup._record_not_found("gitlab.com", "acme/widgets", 888)
    prefetched: list[tuple[list[str], list[int]]] = []
    monkeypatch.setattr(repo, "prefetch", lambda names, iids=(): prefetched.append((list(names), list(iids))))
    wts = [
        {"id": "w0", "repoId": "r1", "path": "/w/skip-fresh", "branch": "refs/heads/feat-fresh", "linkedGitLabMR": 666},
        {"id": "w1", "repoId": "r1", "path": "/w/a", "branch": "refs/heads/feat-a", "linkedGitLabMR": 888},
        {"id": "w2", "repoId": "r1", "path": "/w/b", "branch": "refs/heads/feat-b", "linkedGitLabMR": 777},
    ]
    cleanup._prefetch(wts, {"r1": repo})
    assert prefetched == [(["feat-a", "feat-b"], [777])]
    monkeypatch.delenv("GREENLIGHT_CLEANUP_FRESH_PATHS", raising=False)

    # 5. Repo._glab_host_flags emits --hostname gitlab.com when GITLAB_HOST points elsewhere
    monkeypatch.setenv("GITLAB_HOST", "git.corp.local")
    assert repo._glab_host_flags() == ["--hostname", "gitlab.com"]


def test_gitlab_seed_and_live_recheck_with_distinct_upstream(gl_home, monkeypatch):
    """GitLab `_seed_from_mr_cache` prefers `branch` over `lookup` when `branch != lookup`, stops when `branch`
    has a merged MR (instead of seeding the parent's open MR), falls back to `lookup` when `branch` has none,
    and `_lookup_mrs(..., allow_seed=False)` bypasses prefetched `_gl_found_branches` for both lookups."""
    monkeypatch.setattr(cleanup.greenlight, "_me", lambda: cleanup.ME)
    repo = cleanup.Repo.__new__(cleanup.Repo)
    repo.path, repo.error, repo.host, repo.project, repo.base, repo.default = (
        "/r", None, "gitlab.com", "acme/widgets", "origin/main", "main"
    )
    repo._forge = "gitlab"
    now = time.time()

    def _entry(iid, branch, state):
        return {
            "at": now - 5,
            "mr": {
                "iid": iid, "state": state, "sha": f"h{iid}", "source_branch": branch,
                "web_url": f"https://gitlab.com/acme/widgets/-/merge_requests/{iid}",
                "source_project_id": 1, "target_project_id": 1,
                "target_branch": "main", "author": {"username": cleanup.ME},
                "_approved_by": [], "_can_approve": True,
            },
        }

    # 1. Both own (`child-open`) and upstream (`parent-open`) open -> seeds own MR !91
    # 2. Own (`child-merged`) merged while upstream (`parent-open`) open -> returns None (does not seed parent)
    # 3. Only upstream (`parent-open`) open (`child-none` has no cached MR) -> seeds upstream MR !90
    (gl_home / cleanup.greenlight.MR_CACHE).write_text(json.dumps({
        "scans": 1,
        "mrs": {
            "gitlab:acme/widgets#90": _entry(90, "parent-open", "opened"),
            "gitlab:acme/widgets#91": _entry(91, "child-open", "opened"),
            "gitlab:acme/widgets#92": _entry(92, "child-merged", "merged"),
        },
        "branches": {},
    }))
    cleanup.clear_caches()
    seeded_both = cleanup._seed_from_mr_cache(repo, "/w/c1", "child-open", "parent-open", [], "h91", now)
    assert seeded_both and seeded_both[0]["iid"] == 91
    assert cleanup._seed_from_mr_cache(repo, "/w/c2", "child-merged", "parent-open", [], "h92", now) is None
    seeded_up = cleanup._seed_from_mr_cache(repo, "/w/c3", "child-none", "parent-open", [], "h90", now)
    assert seeded_up and seeded_up[0]["iid"] == 90

    # 4. `_lookup_mrs(..., allow_seed=False)` ignores stale prefetched `_gl_found_branches` for both `branch` and `lookup`
    repo._gl_found_branches = {
        "local-br": [],
        "up-br": [{"iid": 95, "state": "opened", "sha": "h95", "source_branch": "up-br",
                   "target_branch": "main", "author": {"username": cleanup.ME}}],
    }
    live_queries: list[str] = []

    def fake_glab(endpoint):
        live_queries.append(endpoint)
        if "source_branch=up-br" in endpoint:
            return [{"iid": 95, "state": "merged", "sha": "h95", "source_branch": "up-br",
                     "target_branch": "main", "author": {"username": cleanup.ME}}]
        return []

    monkeypatch.setattr(repo, "_glab", fake_glab)
    monkeypatch.setattr(cleanup, "is_ancestor", lambda p, a, b: False)
    mrs = cleanup._lookup_mrs(repo, "/w/nonexistent-live", "local-br", "up-br", [], "h95", allow_seed=False)
    assert [m["state"] for m in mrs] == ["merged"]
    assert any("source_branch=local-br" in q for q in live_queries)
    assert any("source_branch=up-br" in q for q in live_queries)
