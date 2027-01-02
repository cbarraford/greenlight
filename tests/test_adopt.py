"""Tests for scripts/adopt.py: which MRs adopt.py creates workspaces for, on canned GitLab/GitHub/Orca data."""
import json
import os
import subprocess
from unittest import mock

import pytest

import adopt
import greenlight

NOW = 2_000_000_000  # 2033-05-18
TN = "acme/widgets"
PRIV = "acme/widgets-private"
REPO_TN = {"id": "r-tn", "path": "/w/widgets"}


def _mr(iid, author=None, proj=TN, branch=None, draft=False, updated="2033-05-18T03:00:00Z"):
    return {
        "iid": iid,
        "project_id": 7,
        "title": f"t{iid}",
        "source_branch": branch or f"b{iid}",
        "draft": draft,
        "author": {"username": author or greenlight.ME},
        "updated_at": updated,
        "sha": f"sha{iid}",
        "references": {"full": f"{proj}!{iid}"},
        "web_url": f"https://gitlab.com/{proj}/-/merge_requests/{iid}",
    }


def _row(iid, branch="x", wid=None, proj=TN):
    return {
        "id": wid or f"w{iid}",
        "name": f"ws{iid}",
        "project": proj,
        "branch": branch,
        "linked_mr": None,
        "mr": {"iid": iid, "state": "opened"} if iid else None,
    }


def _verdicts(p):
    return {i["key"].split("!")[1]: (i["verdict"], i["reason"].split(":")[0].split(" (")[0]) for i in p["items"]}


def _run_plan(authored, reviews, rows=(), approved=(), reviewers=None, busy=None, cap=adopt.CAP, puck=(), mrs=None, cant=()):
    """Run adopt.plan with canned GitLab/blocking data; returns (plan_result, looked_up_paths)."""
    me = greenlight.ME
    puck = puck if puck is None or isinstance(puck, dict) else dict.fromkeys(puck, "approval")
    lists = {"author_username": authored, "reviewer_username": reviews}
    looked_up: list[str] = []

    def fake_gl_all(path):
        return next(v for k, v in lists.items() if k in path)

    def fake_gl(path):
        iid = int(path.split("/merge_requests/")[1].split("/")[0])
        if path.endswith(f"/merge_requests/{iid}"):
            looked_up.append(path)
            if iid not in (mrs or {}):
                raise RuntimeError("404 Not found")
            return {"state": "opened"} | mrs[iid]
        if path.endswith("/approvals"):
            return {"approved_by": [{"user": {"username": me}}] if iid in approved else [], "user_can_approve": iid not in cant}
        return [{"user": {"username": me}, "state": (reviewers or {}).get(iid, "reviewed")}]

    with (
        mock.patch.object(greenlight, "gl_all", side_effect=fake_gl_all),
        mock.patch.object(greenlight, "gl", side_effect=fake_gl),
        mock.patch.object(adopt, "repo_map", return_value={TN: {"id": "r-tn", "path": "/w/widgets", "forge": "gitlab"}}),
        mock.patch.object(adopt, "checked_out", return_value=busy or {}),
        mock.patch.object(
            adopt.blocking,
            "blocks",
            return_value=None if puck is None else {f"{p}!{i}": {"reason": r} for (p, i), r in puck.items()},
        ),
    ):
        return adopt.plan(list(rows), NOW - 60, cap=cap, now=NOW), looked_up


def test_parse_remote_and_repo_map(gl_home):
    parse = adopt.parse_remote
    assert parse("gitlab.com/acme/ops/review-agent") == ("gitlab.com", "acme/ops/review-agent")
    assert parse("git" + "@gitlab.com:acme/widgets.git") == ("gitlab.com", "acme/widgets")
    assert parse("https://gitlab.com/acme/widgets.git") == ("gitlab.com", "acme/widgets")
    assert parse("https://oauth2:tok" + "@gitlab.com/acme/crypto/sigs/") == ("gitlab.com", "acme/crypto/sigs")
    assert parse("ssh://git" + "@gitlab.com:22/acme/indexer.git") == ("gitlab.com", "acme/indexer")
    assert parse("") == (None, None)
    assert parse("ssh://git" + "@[2001:db8::1]:2222/acme/indexer.git") == ("[2001:db8::1]", "acme/indexer")  # no hextet is a port
    assert parse("ssh://[::1]/acme/indexer") == ("[::1]", "acme/indexer")
    assert parse("HTTPS://GitHub.com/acme/widgets") == ("GitHub.com", "acme/widgets")  # a scheme in any case

    repos = {
        "repos": [
            # a renamed checkout Orca still lists, first, with the same remote: its missing path must not win
            {"id": "r-old", "path": "/w/old-widgets", "gitRemoteIdentity": {"canonicalKey": "gitlab.com/acme/widgets"}},
            {"id": "r-tn", "path": "/w/widgets", "gitRemoteIdentity": {"canonicalKey": "gitlab.com/acme/widgets"}},
            {"id": "r-nl", "path": "/w/deployer"},  # no identity (cmux/T3 shim shape): origin URL decides
            {"id": "r-gh", "path": "/w/jetty", "gitRemoteIdentity": {"canonicalKey": "github.com/glass-harbor/jetty"}},
        ]
    }
    origin = {"/w/deployer": "git" + "@gitlab.com:acme/ops/deployer.git"}

    def fake_git(path, *a, check=True):
        return origin.get(path, "") if a[:2] == ("remote", "get-url") else ""

    with mock.patch.object(greenlight, "orca", return_value=repos), mock.patch.object(adopt, "git", side_effect=fake_git), \
            mock.patch.object(adopt.os.path, "isdir", side_effect=lambda p: p != "/w/old-widgets"):
        assert adopt.repo_map() == {
            "acme/widgets": {"id": "r-tn", "path": "/w/widgets", "forge": "gitlab"},
            "acme/ops/deployer": {"id": "r-nl", "path": "/w/deployer", "forge": "gitlab"},
            "glass-harbor/jetty": {"id": "r-gh", "path": "/w/jetty", "forge": "github"},
        }


def test_plan_dedupe_verdicts_and_pings(gl_home):
    # dedupe: my MR where I'm also a reviewer shows up once, as mine
    p, _ = _run_plan([_mr(1)], [_mr(1)])
    assert [(i["key"], i["role"]) for i in p["items"]] == [("acme/widgets!1", "author")]

    adopt.save(
        adopt.DISMISSED,
        {
            "acme/widgets!6": {"ts": NOW - 3600, "why": "manual"},
            "acme/widgets!7": {"ts": NOW - 3600, "why": "cleanup"},
            "acme/widgets!10": {"ts": NOW - 3600, "why": "manual"},
            "acme/widgets!99": {"ts": NOW - 3600, "why": "manual"},  # !99 closed since: pruned
        },
    )
    p, _ = _run_plan(
        authored=[_mr(1), _mr(2, branch="feat"), _mr(3, draft=True), _mr(9, branch="busy-b"), _mr(10, updated="2033-05-18T04:00:00Z")],
        reviews=[
            _mr(4, "al"),
            _mr(5, "al", draft=True),
            _mr(6, "al", updated="2033-05-18T02:00:00Z"),
            _mr(7, "al", updated="2033-05-18T04:00:00Z"),
            _mr(8, "al", proj="acme/no-repo"),
            _mr(11, "al", proj="acme/no-repo"),
            _mr(12, "al"),
        ],
        rows=[_row(1), _row(None, branch="feat", wid="wf")],
        approved={4},
        reviewers={6: "unreviewed", 7: "unreviewed"},
        busy={"busy-b": "/w/widgets", "mr-12": "/w/widgets-old"},
    )
    assert _verdicts(p) == {
        "1": ("skip", "covered"),
        "2": ("skip", "covered"),
        "3": ("create", "author MR with no workspace"),
        "4": ("skip", "approved by me"),
        "5": ("skip", "someone else's draft"),
        "6": ("skip", "tombstoned"),
        "7": ("create", "review MR with no workspace"),
        "8": ("no-repo", "no repo in the ADE for acme/no-repo"),
        "9": ("busy", "busy-b is checked out in /w/widgets"),
        "10": ("skip", "tombstoned"),
        "11": ("no-repo", "no repo in the ADE for acme/no-repo"),
        "12": ("busy", "mr-12 is checked out in /w/widgets-old"),
    }, _verdicts(p)
    assert set(p["dismissed"]) == {"acme/widgets!6", "acme/widgets!10"}
    assert [k for k, _ in p["pings"]] == ["@no-repo:acme/no-repo", "@adopt-busy"]
    assert "!8 !11" in p["pings"][0][1] and "acme/widgets!9" in p["pings"][1][1]
    assert all(t.splitlines()[-1].startswith("Options: ") for _, t in p["pings"])
    assert p["seen"] == {"acme/widgets!1": {"id": "w1", "name": "ws1"}}


def test_plan_cap_tombstones_and_created_grace(gl_home):
    # cap: 12 creatable, 10 created, 2 left for the next run
    p, _ = _run_plan([_mr(i) for i in range(1, 13)], [])
    assert [i["verdict"] for i in p["items"]].count("create") == 10
    assert [i["verdict"] for i in p["items"]].count("deferred") == 2
    assert len(_run_plan([_mr(i) for i in range(1, 13)], [], cap=1)[0]["create"]) == 1

    # tombstones: a workspace that vanished while its MR stayed open; not when the MR closed or the workspace remains
    adopt.save(
        adopt.STATE_FILE,
        {
            "seen": {
                "acme/widgets!1": {"id": "w1", "name": "ws1"},  # gone, MR open
                "acme/widgets!2": {"id": "w2", "name": "ws2"},  # gone, MR merged
                "acme/widgets!3": {"id": "w3", "name": "ws3"},  # still there
                "acme/widgets!4": {"id": "w4", "name": "ws4"},  # gone, by cleanup.py
            }
        },
    )
    adopt.LOG.write_text(json.dumps({"name": "ws4", "removed": True}) + "\n")
    p, _ = _run_plan([_mr(1), _mr(3), _mr(4)], [], rows=[_row(3)])
    assert p["dismissed"] == {
        "acme/widgets!1": {"ts": NOW, "why": "manual"},
        "acme/widgets!4": {"ts": NOW, "why": "cleanup"},
    }
    assert _verdicts(p) == {"1": ("skip", "tombstoned"), "3": ("skip", "covered"), "4": ("skip", "tombstoned")}

    # a swarm worker's checkout, listed before they were hidden: its open MR gets a workspace, never a tombstone (#772)
    worker = "/h/.gemini/antigravity-cli/worktrees/fc0c5a24-8263-4d90-be9b-937c0dbadf4f/swarm-fixer-bf1c1c27"
    adopt.DISMISSED.unlink(missing_ok=True)
    adopt.save(adopt.STATE_FILE, {"seen": {"acme/widgets!1": {"id": worker, "name": "swarm-fixer-bf1c1c27"}}})
    p, _ = _run_plan([_mr(1)], [])
    assert p["dismissed"] == {} and _verdicts(p)["1"][0] == "create"

    # an earlier apply created it but no scan has seen it yet: don't create it twice
    adopt.save(adopt.STATE_FILE, {"created": {"acme/widgets!5": NOW - 30}})
    assert _verdicts(_run_plan([_mr(5)], [])[0])["5"][0] == "skip"
    adopt.save(adopt.STATE_FILE, {"created": {"acme/widgets!5": NOW - 7200}})  # older than the scan: it's gone
    assert _verdicts(_run_plan([_mr(5)], [])[0])["5"][0] == "create"


def test_plan_blocks_on_me_and_scan_failure_recovery(gl_home):
    early = "2033-05-18T02:00:00Z"  # before the tombstones below
    adopt.save(
        adopt.DISMISSED,
        {
            "acme/widgets!26": {"ts": NOW - 3600, "why": "manual"},
            "acme/widgets!28": {"ts": NOW - 3600, "why": "cleanup"},
        },
    )
    p, looked_up = _run_plan(
        authored=[_mr(1)],
        reviews=[_mr(2, "al"), _mr(3, "al")],
        puck={
            (TN, 1): "conflict",
            (TN, 2): "approval",
            (TN, 20): "approval",
            (PRIV, 21): "approval",
            (TN, 22): "orphan",
            (TN, 23): "discussion",
            (TN, 24): "approval",
            (TN, 25): "approval",
            (TN, 26): "discussion",
            (TN, 27): "approval",
            (TN, 28): "discussion",
        },
        mrs={
            20: _mr(20, "al"),
            21: _mr(21, "al", proj=PRIV),
            22: _mr(22, "al") | {"state": "merged"},
            23: _mr(23, "al"),
            24: _mr(24, "al", draft=True),
            26: _mr(26, "al", updated=early),
            27: _mr(27, "al", branch="cov"),
            28: _mr(28, "al"),
        },
        rows=[_row(None, branch="cov", wid="wc")],
        approved={3, 23, 28},
    )
    assert _verdicts(p) == {
        "1": ("create", "author MR with no workspace"),
        "2": ("create", "review MR with no workspace"),
        "3": ("skip", "approved by me"),
        "20": ("create", "review MR with no workspace"),
        "21": ("no-repo", "no repo in the ADE for acme/widgets-private"),
        "23": ("create", "review MR with no workspace"),
        "24": ("skip", "someone else's draft"),
        "26": ("skip", "tombstoned"),
        "27": ("skip", "covered"),
        "28": ("create", "review MR with no workspace"),
    }, _verdicts(p)
    assert sorted(int(x.rsplit("/", 1)[1]) for x in looked_up) == [20, 21, 22, 23, 24, 25, 26, 27, 28]
    by = {i["iid"]: i for i in p["items"]}
    assert by[1]["block"] == "conflict" and "block" not in by[3] and by[20]["reason"].endswith("(I'm blocking it: approval)")
    assert by[20]["name"] == "mr-20" and adopt.create_args(by[20] | {"repo": REPO_TN}, "mr-20")[-3] == "Review !20: t20"
    assert set(p["dismissed"]) == {"acme/widgets!26"} and by[28]["cleared"]

    # the scan failed: author/reviewer queries alone, and nothing it can't see is forgotten (tombstones, seen workspaces)
    adopt.save(
        adopt.STATE_FILE,
        {
            "seen": {
                "acme/widgets!20": {"id": "w20", "name": "mr-20"},  # blocked-only, still there
                "acme/widgets!21": {"id": "w21", "name": "mr-21"},  # blocked-only, deleted
            }
        },
    )
    p, looked_up = _run_plan([_mr(1)], [], rows=[_row(20)], puck=None)
    assert _verdicts(p) == {"1": ("create", "author MR with no workspace")} and not looked_up
    assert set(p["dismissed"]) == {"acme/widgets!26", "acme/widgets!28"}
    assert set(p["seen"]) == {"acme/widgets!20", "acme/widgets!21"}

    # the scan's back: !21's workspace vanished while its MR stayed open, so it's tombstoned, not recreated
    p, _ = _run_plan(
        [_mr(1)],
        [],
        rows=[_row(20)],
        puck={(TN, 20), (TN, 21), (TN, 26)},
        mrs={20: _mr(20, "al"), 21: _mr(21, "al"), 26: _mr(26, "al", updated=early)},
    )
    assert _verdicts(p) == {
        "1": ("create", "author MR with no workspace"),
        "20": ("skip", "covered"),
        "21": ("skip", "tombstoned"),
        "26": ("skip", "tombstoned"),
    }, _verdicts(p)
    assert set(p["seen"]) == {"acme/widgets!20"}

    # a requested review GitLab won't let me approve (my commits are in it): no workspace, unless it's blocked on me
    adopt.save(adopt.STATE_FILE, {})
    adopt.save(adopt.DISMISSED, {})
    p, _ = _run_plan(authored=[], reviews=[_mr(13, "al"), _mr(14, "al")], cant={13, 14}, puck={(TN, 14): "discussion"})
    assert _verdicts(p) == {"13": ("skip", "I can't approve it"), "14": ("create", "review MR with no workspace")}, _verdicts(p)


def test_create_args_and_git_fetch_calls(gl_home):
    mine = {"role": "author", "iid": 5, "title": "Fix x", "source_branch": "me/x", "repo": REPO_TN, "sha": "abc", "forge": "gitlab"}
    theirs = mine | {"role": "review", "iid": 6, "title": "Add y", "source_branch": "al/y"}
    assert adopt.create_args(mine, "origin/me/x") == [
        "worktree", "create", "--name", "me/x", "--repo", "r-tn", "--base-branch", "origin/me/x",
        "--comment", "Merge !5: Fix x", "--setup", "skip",
    ]
    assert adopt.create_args(theirs, "mr-6") == [
        "worktree", "create", "--name", "mr-6", "--repo", "r-tn", "--base-branch", "mr-6",
        "--comment", "Review !6: Add y", "--setup", "skip",
    ]
    assert adopt.create_args(theirs, "abc") == [
        "worktree", "create", "--name", "mr-6", "--repo", "r-tn", "--base-branch", "abc",
        "--comment", "Review !6: Add y", "--setup", "skip",
    ]

    def calls(c):
        def fake_git(_path, *a, **_kw):
            return "fetched-sha" if a[:1] == ("rev-parse",) else ""

        with mock.patch.object(adopt, "git", side_effect=fake_git) as g, mock.patch.object(greenlight, "orca", return_value={"worktree": {}}) as o:
            adopt.create(c)
        return [x.args[1:] for x in g.call_args_list], o.call_args.args

    g, o = calls(mine)
    assert g == [("fetch", "--", "origin", "+refs/heads/me/x:refs/remotes/origin/me/x")] and o[o.index("--base-branch") + 1] == "refs/remotes/origin/me/x"
    g, o = calls(theirs)
    tmp_ref = f"refs/greenlight/adopt/{adopt.os.getpid()}-6"
    assert g == [
        ("fetch", "--", "origin", f"+refs/merge-requests/6/head:{tmp_ref}"),
        ("rev-parse", tmp_ref),
        ("update-ref", "-d", tmp_ref),
    ]
    assert o[o.index("--base-branch") + 1] == "fetched-sha"
    # BUG-CORE-6: stale/None c["sha"] still uses the fetched isolated ref rather than stale metadata
    g_none, o_none = calls(theirs | {"sha": None})
    assert o_none[o_none.index("--base-branch") + 1] == "fetched-sha"
    # Isolated temp ref is cleaned up even if orca() fails
    with mock.patch.object(adopt, "git", return_value="fetched-sha") as g_err, \
            mock.patch.object(adopt, "_prepare_branch", return_value=(None, None)), \
            mock.patch.object(adopt.greenlight, "orca", side_effect=RuntimeError("boom")), \
            pytest.raises(RuntimeError, match="boom"):
        adopt.create(theirs)
    assert [x.args[1:] for x in g_err.call_args_list][-1] == ("update-ref", "-d", tmp_ref)
    with mock.patch.dict(adopt.os.environ, {"GREENLIGHT_ADE": "t3"}), \
            mock.patch.object(adopt, "git", return_value="fetched-sha"), \
            pytest.raises(RuntimeError, match="live ADE backends are retired"):
        adopt.create(theirs)


def test_ensure_branch_on_real_git_repo(gl_home, tmp_path):
    # Orca named it x-2; it ends on x, tracking origin/x, and x-2 is gone
    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    g = tmp_path / "git"
    sh("git", "init", "-q", "--bare", str(g / "origin.git"))
    sh("git", "clone", "-q", str(g / "origin.git"), str(g / "main"))
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x", cwd=g / "main")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/x", cwd=g / "main")
    sh("git", "fetch", "-q", "origin", cwd=g / "main")
    sh("git", "worktree", "add", "-q", "-b", "x-2", str(g / "wt"), "origin/x", cwd=g / "main")
    assert adopt.ensure_branch(str(g / "wt"), "x", "x") == "x"
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD@{u}", cwd=g / "wt") == "origin/x"
    assert "x-2" not in sh("git", "branch", cwd=g / "main")

    # review: mr-6 exists locally (fetched from the MR head) and Orca made mr-6-2 off it
    sh("git", "branch", "mr-6", "origin/x", cwd=g / "main")
    sh("git", "worktree", "add", "-q", "-b", "mr-6-2", str(g / "wt6"), "mr-6", cwd=g / "main")
    assert adopt.ensure_branch(str(g / "wt6"), "mr-6") == "mr-6"
    assert sh("git", "branch", "--show-current", cwd=g / "wt6") == "mr-6"


def test_readopt_with_preserved_local_branch(gl_home, tmp_path):
    """Re-adopting an MR whose local branch was kept by `--no-delete-branch` succeeds without losing commits."""
    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    g = tmp_path / "git"
    sh("git", "init", "-q", "--bare", str(g / "origin.git"))
    sh("git", "clone", "-q", str(g / "origin.git"), str(g / "main"))
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c1", cwd=g / "main")
    c1 = sh("git", "rev-parse", "HEAD", cwd=g / "main")
    sh("git", "branch", "mr-6", c1, cwd=g / "main")  # preserved stale branch (no worktree)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c2", cwd=g / "main")
    c2 = sh("git", "rev-parse", "HEAD", cwd=g / "main")
    sh("git", "push", "-q", "origin", "HEAD:refs/merge-requests/6/head", cwd=g / "main")
    sh("git", "reset", "-q", "--hard", c1, cwd=g / "main")

    # Simulate native/Worktrunk create: fails if the target branch name already exists locally.
    def fake_orca(*args):
        name = args[args.index("--name") + 1]
        base = args[args.index("--base-branch") + 1]
        dest = g / f"wt-{name}"
        sh("git", "worktree", "add", "-q", "-b", name, str(dest), base, cwd=g / "main")
        return {"worktree": {"path": str(dest)}}

    cand6 = {"role": "review", "iid": 6, "title": "Add y", "source_branch": "al/y",
             "repo": {"id": str(g / "main"), "path": str(g / "main")}, "sha": c2, "forge": "gitlab"}

    # Rollback guard: if creation fails after clearing the stale ancestor ref, the ref is restored.
    with mock.patch.object(greenlight, "orca", side_effect=RuntimeError("boom")), pytest.raises(RuntimeError, match="boom"):
        adopt.create(cand6)
    assert sh("git", "rev-parse", "refs/heads/mr-6", cwd=g / "main") == c1

    # Ancestor preserved branch: cleanly replaced on `mr-6` at the updated MR head `c2`.
    with mock.patch.object(greenlight, "orca", side_effect=fake_orca):
        out = adopt.create(cand6)
    assert out["branch"] == "mr-6"
    assert sh("git", "rev-parse", "HEAD", cwd=out["path"]) == c2

    # Diverged preserved branch: local commits are never lost; adopt uses a free suffixed name (`mr-7-2`).
    sh("git", "checkout", "-q", "-b", "mr-7", c1, cwd=g / "main")
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "local-wip", cwd=g / "main")
    local_wip = sh("git", "rev-parse", "HEAD", cwd=g / "main")
    sh("git", "checkout", "-q", "--detach", c1, cwd=g / "main")  # un-check-out mr-7 (preserved without worktree)
    sh("git", "push", "-q", "origin", f"{c2}:refs/merge-requests/7/head", cwd=g / "main")
    cand7 = cand6 | {"iid": 7}
    with mock.patch.object(greenlight, "orca", side_effect=fake_orca):
        out7 = adopt.create(cand7)
    assert out7["branch"] == "mr-7-2"
    assert sh("git", "rev-parse", "HEAD", cwd=out7["path"]) == c2
    assert sh("git", "rev-parse", "refs/heads/mr-7", cwd=g / "main") == local_wip


def test_apply_saves_state_dedupes_pings_and_records_history(gl_home):
    # apply: tombstones saved, pings grouped and de-duped across runs (FLAP), seen recorded
    plan = {
        "items": [],
        "create": [],
        "dismissed": {"k!1": {"ts": 1, "why": "manual"}},
        "seen": {"k!2": {"id": "w", "name": "n"}},
        "pings": [("@no-repo:a/b", "adopt: a/b has no repo in the ADE"), ("@adopt-busy", "adopt: busy")],
    }
    adopt.apply(plan)
    adopt.apply(plan)
    out = [json.loads(line) for line in (gl_home / "outbox.jsonl").read_text().splitlines()]
    assert [o["key"] for o in out] == ["@no-repo:a/b", "@adopt-busy"]
    assert json.loads(adopt.DISMISSED.read_text()) == plan["dismissed"]
    assert json.loads(adopt.STATE_FILE.read_text())["seen"] == plan["seen"]

    # a created workspace is logged, noted in its history, and remembered until a scan sees it
    mine = {"role": "author", "iid": 5, "title": "Fix x", "source_branch": "me/x", "repo": REPO_TN, "sha": "abc", "forge": "gitlab"}
    c = dict(mine, key="acme/widgets!5", project="acme/widgets", name="me/x")
    with mock.patch.object(adopt, "create", return_value={"path": "/w/x", "branch": "me/x"}):
        adopt.apply(plan | {"create": [c], "pings": []})
    rec = json.loads(adopt.LOG.read_text().splitlines()[-1])
    assert rec["did"] == "adopt" and rec["ws"] == "x"
    assert "adopted !5 (author)" in greenlight.history_file("x").read_text()
    assert "acme/widgets!5" in json.loads(adopt.STATE_FILE.read_text())["created"]


def test_github_adopt_and_renamed_repo(gl_home):
    # GitHub: a GitHub-only ADE asks gh (never glab), and a PR gets `Merge #N` and Orca's --pr
    def pr(n):
        return {
            "number": n,
            "title": f"t{n}",
            "isDraft": False,
            "headRefName": f"b{n}",
            "headRefOid": f"s{n}",
            "updatedAt": "2033-05-18T03:00:00Z",
            "url": f"https://github.com/o/r/pull/{n}",
            "author": {"login": "octo"},
            "repository": {"nameWithOwner": "o/r"},
        }

    def fake_gh(*a):
        nodes = [pr(5), {**pr(6), "repository": {"nameWithOwner": "x/fork"}}] if "author:@me" in " ".join(a) else []
        return {"data": {"search": {"nodes": nodes}}}

    with (
        mock.patch.object(greenlight, "gh", side_effect=fake_gh),
        mock.patch.object(greenlight, "gl_all", side_effect=AssertionError("glab")),
        mock.patch.object(adopt, "repo_map", return_value={"o/r": {"id": "r-gh", "path": "/w/r", "forge": "github"}}),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p = adopt.plan([], NOW - 60, now=NOW)
    assert [i["key"] for i in p["items"]] == ["o/r!5"] and not p["pings"]  # x/fork isn't in the ADE: ignored, no ping
    c = p["create"][0]
    assert (c["key"], c["role"], c["name"]) == ("o/r!5", "author", "b5"), c
    args = adopt.create_args(c, "origin/b5")
    assert "Merge #5: t5" in args and "--pr" not in args, args

    # a renamed GitHub repo: search says new/r, the ADE's remote (and greenlight's rows) still old/r
    def gh_ren(*a):
        if a[:2] == ("api", "repos/old/r"):
            return {"full_name": "new/r"}
        nodes = [{**pr(n), "repository": {"nameWithOwner": "new/r"}} for n in (7, 8)] if "author:@me" in " ".join(a) else []
        return {"data": {"search": {"nodes": nodes}}}

    with (
        mock.patch.object(greenlight, "gh", side_effect=gh_ren),
        mock.patch.object(adopt, "repo_map", return_value={"old/r": {"id": "r-gh", "path": "/w/r", "forge": "github"}}),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p = adopt.plan([{"id": "w7", "name": "b7", "project": "old/r", "branch": "b7", "linked_mr": 7}], NOW - 60, now=NOW)
    assert {i["key"]: i["verdict"] for i in p["items"]} == {"old/r!7": "skip", "old/r!8": "create"}, p["items"]
    assert p["create"][0]["repo"]["path"] == "/w/r" and not p["pings"]


def test_repo_cloned_in_another_letter_case(gl_home):
    with mock.patch.object(greenlight, "gh", side_effect=lambda *_a: {"full_name": "Acme/Kapp"}):
        assert adopt.gh_renamed({"acme/kapp": {"forge": "github"}}, now=NOW) == {"Acme/Kapp": "acme/kapp"}


def test_roles_setting(gl_home, monkeypatch):
    for value, want in (
        ("author", ["author"]),
        (["reviewer", "typo"], ["reviewer"]),
        (None, []),
        (["reviewer", "author"], ["author", "reviewer"]),
        (True, []),
        (1, []),
        ({}, []),
        ({"author": False}, []),
    ):
        monkeypatch.setitem(greenlight.CONFIG, "adopt", {"roles": value})
        assert adopt._roles() == want, value
    monkeypatch.setitem(greenlight.CONFIG, "adopt", {})
    assert adopt._roles() == ["author", "reviewer"]

    # Misspelled or invalid adopt.roles (including dicts) warns and marks scan incomplete so seen/dismissed history is preserved
    adopt.save(adopt.STATE_FILE, {"seen": {"acme/widgets!5": {"id": "w5", "name": "ws5"}}})
    adopt.save(adopt.DISMISSED, {"acme/widgets!9": {"ts": NOW, "why": "manual"}})
    for bad_roles in ("review", ["typo"], True, {}, {"author": False}):
        monkeypatch.setitem(greenlight.CONFIG, "adopt", {"roles": bad_roles})
        p, _ = _run_plan([], [])
        assert "acme/widgets!5" in p["seen"] and "acme/widgets!9" in p["dismissed"], bad_roles


def test_self_hosted_server(gl_home, monkeypatch):
    """Self-hosted GitLab server: per-host username, approvals, reviewers (rerequested), blocking scan, case-insensitive
    project match, and graceful failure without repeated retries or losing tombstones."""
    host = "git.corp.example"
    corp_me = "corp-alice"
    monkeypatch.setitem(greenlight.CONFIG, "forges", {host: "gitlab"})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {})
    monkeypatch.setattr(greenlight, "orca", lambda *_a: {"repos": [
        {"id": "r-svc", "path": "/w/svc", "gitRemoteIdentity": {"canonicalKey": f"{host}/team/svc"}}]})
    monkeypatch.setattr(adopt.os.path, "isdir", lambda _p: True)
    monkeypatch.setattr(adopt, "checked_out", lambda _p: {})
    blocking_called = []
    # !1 is both mixed-case (Team/Svc) in discovery and lowercase (team/svc) in blocking: must dedupe to one create with block
    monkeypatch.setattr(adopt.blocking, "blocks", lambda: (
        blocking_called.append(1),
        {"team/svc!1": {"reason": "pipeline"}, "team/svc!4": {"reason": "approval"}},
    )[1])
    adopt.gl_login.cache_clear()
    calls = []

    def run(cmd, **_kw):
        calls.append(cmd)
        url = cmd[-1]
        if url == "user":
            return json.dumps({"username": corp_me})
        if "/approvals" in url:
            return json.dumps({"approved_by": [], "user_can_approve": True})
        if "/reviewers" in url:
            return json.dumps([{"user": {"username": corp_me}, "state": "unreviewed"}])
        if url.endswith("/merge_requests/4"):
            return json.dumps({"state": "opened", **_mr(4, author="bob", proj="team/svc")})
        if f"author_username={corp_me}" in url:
            return json.dumps([_mr(1, author=corp_me, proj="Team/Svc")])  # different letter case from ADE's team/svc
        if f"reviewer_username={corp_me}" in url:
            return json.dumps([
                _mr(2, author="ann", proj="team/svc"),
                _mr(3, author="ann", proj="team/svc", updated="2033-05-18T04:00:00Z"),
            ])
        raise AssertionError(f"unexpected glab url: {url}")

    monkeypatch.setattr(greenlight, "run", run)
    adopt.save(adopt.DISMISSED, {
        "team/svc!3": {"ts": NOW - 3600, "why": "manual"},  # re-requested: cleared
        "team/svc!9": {"ts": NOW, "why": "manual"},  # closed: pruned
    })
    try:
        p = adopt.plan([], NOW - 60, now=NOW)
        assert _verdicts(p) == {
            "1": ("create", "author MR with no workspace"),
            "2": ("create", "review MR with no workspace"),
            "3": ("create", "review MR with no workspace"),
            "4": ("create", "review MR with no workspace"),
        }
        assert len(p["create"]) == 4 and next(c for c in p["create"] if c["iid"] == 1)["block"] == "pipeline"
        assert blocking_called == [1]
        assert calls and all(c[:4] == ["glab", "api", "--hostname", host] for c in calls), calls
        assert any("/merge_requests/2/approvals" in c[-1] for c in calls), calls
        assert any("/merge_requests/3/reviewers" in c[-1] for c in calls), calls
        assert p["dismissed"] == {}

        # Partial failure: /reviewers re-requests a dismissed MR, then /approvals fails -> dismissal MUST NOT be cleared!
        adopt.gl_login.cache_clear()
        adopt.save(adopt.DISMISSED, {
            "team/svc!2": {"ts": NOW - 3600, "why": "manual"},
            "team/svc!9": {"ts": NOW, "why": "manual"},
        })

        def fail_approvals(cmd, **_kw):
            url = cmd[-1]
            if url == "user":
                return json.dumps({"username": corp_me})
            if "/reviewers" in url:
                return json.dumps([{"user": {"username": corp_me}, "state": "unreviewed"}])
            if "/approvals" in url:
                raise RuntimeError("503 service unavailable")
            return json.dumps([_mr(2, author="ann", proj="team/svc", updated="2033-05-18T04:00:00Z")] if "reviewer_username" in url else [])

        monkeypatch.setattr(greenlight, "run", fail_approvals)
        monkeypatch.setattr(adopt.blocking, "blocks", dict)
        p = adopt.plan([], NOW - 60, now=NOW)
        assert _verdicts(p) == {"2": ("skip", f"{host} didn't answer")}
        assert not p["items"][0].get("cleared")
        assert "team/svc!2" in p["dismissed"] and "team/svc!9" in p["dismissed"]

        # Down server: queried once (not once per role, and cached blocks on down host are skipped too)
        adopt.gl_login.cache_clear()
        fail_calls = []

        def fail_run(cmd, **_kw):
            fail_calls.append(cmd)
            raise RuntimeError("no route to host")

        monkeypatch.setattr(greenlight, "run", fail_run)
        monkeypatch.setattr(adopt.blocking, "blocks", lambda: {"team/svc!4": {"reason": "approval"}})
        p = adopt.plan([], NOW - 60, now=NOW)
        assert p["items"] == [] and "team/svc!9" in p["dismissed"]
        assert len(fail_calls) == 1, fail_calls

        # Blocked-only mode (adopt.roles=None) with failing self-hosted gl_login: marks scan incomplete, keeps history
        adopt.gl_login.cache_clear()
        adopt.save(adopt.STATE_FILE, {"seen": {"team/svc!8": {"id": "w8", "name": "ws8"}}})
        monkeypatch.setitem(greenlight.CONFIG, "adopt", {"roles": None})
        p = adopt.plan([], NOW - 60, now=NOW)
        assert p["items"] == [] and "team/svc!9" in p["dismissed"] and "team/svc!8" in p["seen"]

        # Partial discovery failure: author succeeds, reviewer fails (marking host down) -> block reason still attaches to seen MR
        adopt.gl_login.cache_clear()
        monkeypatch.setitem(greenlight.CONFIG, "adopt", {})

        def author_ok_reviewer_down(cmd, **_kw):
            url = cmd[-1]
            if url == "user":
                return json.dumps({"username": corp_me})
            if f"author_username={corp_me}" in url:
                return json.dumps([_mr(1, author=corp_me, proj="team/svc")])
            raise RuntimeError("no route to host")

        monkeypatch.setattr(greenlight, "run", author_ok_reviewer_down)
        monkeypatch.setattr(adopt.blocking, "blocks", lambda: {"team/svc!1": {"reason": "pipeline"}, "team/svc!4": {"reason": "approval"}})
        p = adopt.plan([], NOW - 60, now=NOW)
        assert [c["key"] for c in p["create"]] == ["team/svc!1"] and p["create"][0]["block"] == "pipeline"
    finally:
        adopt.gl_login.cache_clear()


def test_self_hosted_github_enterprise_and_cross_host_isolation(gl_home, monkeypatch):
    """Self-hosted GitHub Enterprise: GraphQL discovery, rename/case cache isolated per host, review_done and rerequested
    fallbacks with host-qualified -R, and cross-host project collisions cannot adopt into the wrong checkout."""
    host = "ghe.corp.example"
    monkeypatch.setitem(greenlight.CONFIG, "forges", {host: "github"})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {})
    monkeypatch.setattr(greenlight, "orca", lambda *_a: {"repos": [
        {"id": "r-pub", "path": "/w/pub-app", "gitRemoteIdentity": {"canonicalKey": "github.com/team/app"}},
        {"id": "r-ghe", "path": "/w/ghe-old", "gitRemoteIdentity": {"canonicalKey": f"{host}/corp/old"}},
    ]})
    monkeypatch.setattr(adopt.os.path, "isdir", lambda _p: True)
    monkeypatch.setattr(adopt, "checked_out", lambda _p: {})
    adopt.gh_login.cache_clear()
    gh_calls = []

    def pr_node(n, repo_name, *, updated="2033-05-18T04:00:00Z", paginated=False):
        return {
            "number": n, "title": f"PR {n}", "isDraft": False, "isCrossRepository": False,
            "headRefName": f"b{n}", "headRefOid": f"sha{n}", "updatedAt": updated,
            "url": f"https://{host}/{repo_name}/pull/{n}", "author": {"login": "dev"},
            "repository": {"nameWithOwner": repo_name},
            "latestReviews": {"pageInfo": {"hasNextPage": paginated}, "nodes": []},
            "reviewRequests": {"pageInfo": {"hasNextPage": paginated}, "nodes": []},
        }

    def fake_gh(*a):
        gh_calls.append(a)
        is_ghe = "--hostname" in a and host in a
        if a[0] == "api" and "graphql" in a:
            q = next(x for x in a if x.startswith("q="))
            if is_ghe:
                if "author:@me" in q:
                    # corp/new is renamed from corp/old; team/app!42 collides with github.com/team/app (must NOT adopt!)
                    return {"data": {"viewer": {"login": "corp-me"}, "search": {"nodes": [
                        pr_node(10, "corp/new"),
                        pr_node(42, "team/app"),
                    ]}}}
                return {"data": {"viewer": {"login": "corp-me"}, "search": {"nodes": [
                    pr_node(11, "corp/new", paginated=True),
                ]}}}
            if "author:@me" in q:
                return {"data": {"viewer": {"login": "pub-me"}, "search": {"nodes": [pr_node(42, "team/app")]}}}
            return {"data": {"viewer": {"login": "pub-me"}, "search": {"nodes": []}}}
        if a[0] == "api" and a[-1].startswith("repos/"):
            if is_ghe and a[-1] == "repos/corp/old":
                return {"full_name": "corp/new"}
            return {"full_name": a[-1].removeprefix("repos/")}
        if a[:2] == ("pr", "view"):
            assert f"{host}/corp/old" in a, a
            if "reviewRequests" in a:
                return {"reviewRequests": [{"login": "corp-me"}]}
            return {"latestReviews": []}
        raise AssertionError(f"unexpected gh call: {a}")

    monkeypatch.setattr(greenlight, "gh", fake_gh)
    adopt.save(adopt.DISMISSED, {"corp/old!11": {"ts": NOW - 3600, "why": "manual"}})
    p = adopt.plan([], NOW - 60, now=NOW)
    created = {(c["project"], c["iid"]): (c.get("host") or "", c["repo"]["id"]) for c in p["create"]}
    assert created == {
        ("corp/old", 10): (host, "r-ghe"),
        ("corp/old", 11): (host, "r-ghe"),
        ("team/app", 42): ("", "r-pub"),
    }, created
    # GHE's team/app!42 was not adopted into r-pub and did not clobber PROJECT_HOST
    assert greenlight.PROJECT_HOST.get("team/app", "") == ""
    assert any(a[:3] == ("api", "--hostname", host) and "graphql" in a for a in gh_calls)
    assert any(a[:4] == ("api", "--hostname", host, "repos/corp/old") for a in gh_calls)
    assert any(a[:4] == ("pr", "view", "11", "-R") and a[4] == f"{host}/corp/old" and "reviewRequests" in a for a in gh_calls)
    assert any(a[:4] == ("pr", "view", "11", "-R") and a[4] == f"{host}/corp/old" and "latestReviews" in a for a in gh_calls)

    # Rename cache isolates hosts: caching public team/app -> team/pub-new doesn't poison GHE team/app
    adopt.save(adopt._renamed_cache_file(), {"team/app": {"full_name": "team/pub-new", "at": NOW}})
    with mock.patch.object(greenlight, "gh", return_value={"full_name": "team/ghe-new"}) as m_gh:
        got = adopt.gh_renamed({"team/app": {"forge": "github", "host": host}}, now=NOW)
    assert got == {f"{host}/team/ghe-new": "team/app"}
    m_gh.assert_called_once_with("api", "--hostname", host, "repos/team/app")

    # Case-ambiguous GitHub clones (Org/App and org/app -> ORG/APP) stay ambiguous in either dict order AND keep history;
    # exact-match PR on Org/App that is cleared & deferred must NOT keep stale seen entry (no zombie re-tombstone)
    adopt.save(adopt._renamed_cache_file(), {})
    for order in (
        {"Org/App": {"id": "r1", "path": "/w/1", "forge": "github"}, "org/app": {"id": "r2", "path": "/w/2", "forge": "github"}},
        {"org/app": {"id": "r2", "path": "/w/2", "forge": "github"}, "Org/App": {"id": "r1", "path": "/w/1", "forge": "github"}},
    ):
        with mock.patch.object(greenlight, "gh", return_value={"full_name": "ORG/APP"}):
            assert adopt.gh_renamed(order, now=NOW) == {}, order
        adopt.save(adopt.STATE_FILE, {"seen": {"Org/App!8": {"id": "w8", "name": "ws8"}}})
        adopt.save(adopt.DISMISSED, {"org/app!7": {"ts": NOW, "why": "manual"}})
        with (
            mock.patch.object(adopt, "repo_map", return_value=order),
            mock.patch.object(adopt, "candidates", return_value=([
                {"key": "ORG/APP!7", "project": "ORG/APP", "project_id": None, "iid": 7, "forge": "github", "title": "t",
                 "source_branch": "b7", "draft": False, "role": "author", "author": "me", "fork": False,
                 "updated_at": "2033-05-18T03:00:00Z", "sha": "s7", "web_url": "https://github.com/ORG/APP/pull/7"},
            ], True)),
        ):
            p_amb = adopt.plan([], NOW - 60, now=NOW)
        assert p_amb["create"] == [] and "org/app!7" in p_amb["dismissed"] and "Org/App!8" in p_amb["seen"], order

    # Exact-match PR on a case-ambiguous clone: cleared & deferred does not retain stale seen entry or re-tombstone next tick
    case_repos = {"Org/App": {"id": "r1", "path": "/w/1", "forge": "github"}, "org/app": {"id": "r2", "path": "/w/2", "forge": "github"}}
    exact_pr = {"key": "Org/App!7", "project": "Org/App", "project_id": None, "iid": 7, "forge": "github", "title": "t",
                "source_branch": "b7", "draft": False, "role": "review", "author": "other", "fork": False,
                "updated_at": "2033-05-18T04:00:00Z", "sha": "s7", "web_url": "https://github.com/Org/App/pull/7",
                "_gh_login": "me", "_latest_reviews": [], "_review_requests": [{"login": "me"}]}
    adopt.save(adopt.STATE_FILE, {"seen": {"Org/App!7": {"id": "w7", "name": "ws7"}}})
    adopt.save(adopt.DISMISSED, {"Org/App!7": {"ts": NOW - 3600, "why": "manual"}})
    with (
        mock.patch.object(adopt, "repo_map", return_value=case_repos),
        mock.patch.object(adopt, "candidates", return_value=([dict(exact_pr)], True)),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p1 = adopt.plan([], NOW - 60, cap=0, now=NOW)
    assert p1["items"][0]["verdict"] == "deferred" and "Org/App!7" not in p1["dismissed"] and "Org/App!7" not in p1["seen"]
    adopt.save(adopt.STATE_FILE, {"seen": p1["seen"]})
    adopt.save(adopt.DISMISSED, p1["dismissed"])
    with (
        mock.patch.object(adopt, "repo_map", return_value=case_repos),
        mock.patch.object(adopt, "candidates", return_value=([dict(exact_pr)], True)),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p2 = adopt.plan([], NOW - 60, cap=10, now=NOW + 60)
    assert [c["key"] for c in p2["create"]] == ["Org/App!7"] and p2["dismissed"] == {}

    # Distinct old GitHub clones redirecting to one current name (old1/r & old2/r -> new/r): preserve_out preserves both histories
    adopt.save(adopt._renamed_cache_file(), {})
    ren_amb = {"old1/r": {"id": "r1", "path": "/w/1", "forge": "github"}, "old2/r": {"id": "r2", "path": "/w/2", "forge": "github"}}
    adopt.save(adopt.STATE_FILE, {"seen": {"old1/r!5": {"id": "w5", "name": "ws5"}}})
    adopt.save(adopt.DISMISSED, {"old2/r!6": {"ts": NOW, "why": "manual"}})
    with (
        mock.patch.object(adopt, "repo_map", return_value=ren_amb),
        mock.patch.object(adopt, "candidates", return_value=([
            {"key": "new/r!5", "project": "new/r", "project_id": None, "iid": 5, "forge": "github", "title": "t",
             "source_branch": "b5", "draft": False, "role": "author", "author": "me", "fork": False,
             "updated_at": "2033-05-18T03:00:00Z", "sha": "s5", "web_url": "https://github.com/new/r/pull/5"},
        ], True)),
        mock.patch.object(greenlight, "gh", return_value={"full_name": "new/r"}),
    ):
        p_ren_amb = adopt.plan([], NOW - 60, now=NOW)
    assert p_ren_amb["create"] == [] and "old1/r!5" in p_ren_amb["seen"] and "old2/r!6" in p_ren_amb["dismissed"]

    # Case ambiguity on GitHub (Org/App + org/app) must NOT suppress case-matching or drop history on GitLab (Org/app <- ORG/APP)
    cross_case = {
        "Org/App": {"id": "r1", "path": "/w/1", "forge": "github"},
        "org/app": {"id": "r2", "path": "/w/2", "forge": "github"},
        "Org/app": {"id": "r3", "path": "/w/3", "forge": "gitlab"},
    }
    adopt.save(adopt.STATE_FILE, {"seen": {"Org/app!5": {"id": "w5", "name": "ws5"}}})
    adopt.save(adopt.DISMISSED, {"Org/app!5": {"ts": NOW, "why": "manual"}})
    with (
        mock.patch.object(adopt, "repo_map", return_value=cross_case),
        mock.patch.object(adopt, "candidates", return_value=([
            {"key": "ORG/APP!5", "project": "ORG/APP", "project_id": 9, "iid": 5, "forge": "gitlab", "title": "t",
             "source_branch": "b5", "draft": False, "role": "author", "author": "me", "fork": False,
             "updated_at": "2033-05-18T03:00:00Z", "sha": "s5", "web_url": "https://gitlab.com/ORG/APP/-/merge_requests/5"},
        ], True)),
    ):
        p_gl = adopt.plan([], NOW - 60, now=NOW)
    assert p_gl["items"][0]["key"] == "Org/app!5" and "tombstoned" in p_gl["items"][0]["reason"]
    assert "Org/app!5" in p_gl["dismissed"]

    # When both old/r and new/r are cloned, an exact-match PR on new/r is NOT rewritten to old/r
    adopt.save(adopt._renamed_cache_file(), {})
    both_repos = {
        "old/r": {"id": "r-old", "path": "/w/old", "forge": "github"},
        "new/r": {"id": "r-new", "path": "/w/new", "forge": "github"},
    }
    with (
        mock.patch.object(adopt, "repo_map", return_value=both_repos),
        mock.patch.object(adopt, "candidates", return_value=([
            {"key": "new/r!1", "project": "new/r", "project_id": None, "iid": 1, "forge": "github", "title": "t",
             "source_branch": "b1", "draft": False, "role": "author", "author": "me", "fork": False,
             "updated_at": "2033-05-18T03:00:00Z", "sha": "s1", "web_url": "https://github.com/new/r/pull/1"},
            {"key": "other/r!2", "project": "other/r", "project_id": None, "iid": 2, "forge": "github", "title": "t2",
             "source_branch": "b2", "draft": False, "role": "author", "author": "me", "fork": False,
             "updated_at": "2033-05-18T03:00:00Z", "sha": "s2", "web_url": "https://github.com/other/r/pull/2"},
        ], True)),
        mock.patch.object(greenlight, "gh", return_value={"full_name": "new/r"}),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p_both = adopt.plan([], NOW - 60, now=NOW)
    assert [(c["project"], c["repo"]["id"]) for c in p_both["create"]] == [("new/r", "r-new")]

    # Host-specific gh_login fallback when viewer.login is absent: uses --hostname, caches per host, retries after failure
    adopt.gh_login.cache_clear()
    login_calls = []

    def fake_user(*a):
        login_calls.append(a)
        if len(login_calls) == 1:
            raise RuntimeError("transient")
        return {"login": "corp-fallback" if host in a else "pub-fallback"}

    monkeypatch.setattr(greenlight, "gh", fake_user)
    with pytest.raises(RuntimeError):
        adopt.gh_login(host)
    assert adopt.gh_login(host) == "corp-fallback"
    assert adopt.gh_login(host) == "corp-fallback"  # cached
    assert adopt.gh_login("") == "pub-fallback"
    assert login_calls == [("api", "--hostname", host, "user"), ("api", "--hostname", host, "user"), ("api", "user")]
    adopt.gh_login.cache_clear()


def test_a_down_github_server_is_not_asked_for_every_repo(gl_home, monkeypatch):
    """A GitHub Enterprise server that's down, beside a github.com PR in a repo the ADE doesn't have (a fork's): the
    rename lookup asks github.com only. One that goes down after its first answer is asked for two repos, not each."""
    host = "ghe.corp.example"
    monkeypatch.setitem(greenlight.CONFIG, "forges", {host: "github"})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {})
    monkeypatch.setattr(greenlight, "orca", lambda *_a: {"repos": [
        {"id": "r-pub", "path": "/w/pub", "gitRemoteIdentity": {"canonicalKey": "github.com/old/pub"}},
        *({"id": f"r{n}", "path": f"/w/{n}", "gitRemoteIdentity": {"canonicalKey": f"{host}/corp/app{n}"}} for n in range(5)),
    ]})
    monkeypatch.setattr(adopt.os.path, "isdir", lambda _p: True)
    monkeypatch.setattr(adopt, "checked_out", lambda _p: {})
    calls: list[list[str]] = []
    up = {"author:@me": False}

    def answer(cmd):
        q = next((a for a in cmd if a.startswith("q=")), "")
        if host in cmd:
            if up["author:@me"] and "author:@me" in q:
                return [{"number": 3, "repository": {"nameWithOwner": "corp/unknown"}}]
            raise greenlight._cmd_error("gh api: dial tcp: connect: no route to host", tool="gh", msg_class="network", rc=1)
        if cmd[-1] == "repos/old/pub":
            return {"full_name": "new/pub"}
        return [{"number": n, "repository": {"nameWithOwner": r}} for n, r in ((1, "new/pub"), (2, "someone/fork"))] if "author:@me" in q else []

    def run(cmd, **_kw):
        calls.append(cmd)
        got = answer(cmd)
        if isinstance(got, dict):
            return json.dumps(got)
        base = {"title": "t", "isDraft": False, "isCrossRepository": False, "headRefName": "b", "headRefOid": "s",
                "updatedAt": "2033-05-18T04:00:00Z", "url": "https://x.example/1", "author": {"login": "me"}}
        return json.dumps({"data": {"viewer": {"login": "me"}, "search": {"nodes": [{**base, **n} for n in got]}}})

    monkeypatch.setattr(greenlight, "run", run)
    p = adopt.plan([], NOW - 60, now=NOW)
    assert [c["key"] for c in p["create"]] == ["old/pub!1"], p["items"]  # the rename on the server that's up still matches
    assert [c[-1] for c in calls if c[-1].startswith("repos/")] == ["repos/old/pub"], calls
    assert len([c for c in calls if host in c]) == 1, calls  # its one search

    calls.clear()
    up["author:@me"] = True
    p = adopt.plan([], NOW - 60, now=NOW)
    assert [c["key"] for c in p["create"]] == ["old/pub!1"], p["items"]
    assert len([c for c in calls if host in c and c[-1].startswith("repos/")]) == 2, calls


def test_a_failed_rename_lookup_keeps_dismissals_and_seen(gl_home, monkeypatch):
    """Both searches answer, then every rename lookup times out: neither the clones asked nor the one skipped
    after them can be matched to its open PR, so what was dismissed or seen there stays."""
    repos = {
        **{f"old/{n}": {"id": f"r-{n}", "path": f"/w/{n}", "forge": "github"} for n in ("a", "a2", "b")},
        "other/c": {"id": "r-c", "path": "/w/c", "forge": "gitlab"},
    }
    pr = {"key": "new/b!7", "project": "new/b", "project_id": None, "iid": 7, "forge": "github", "title": "t",
          "source_branch": "b7", "draft": False, "role": "author", "author": "me", "fork": False,
          "updated_at": "2033-05-18T03:00:00Z", "sha": "s7", "web_url": "https://github.com/new/b/pull/7"}
    monkeypatch.setattr(adopt, "repo_map", lambda: repos)
    monkeypatch.setattr(adopt, "candidates", lambda _f: ([dict(pr)], True))
    monkeypatch.setattr(adopt, "checked_out", lambda _p: {})
    adopt.save(adopt.DISMISSED, {"old/a!6": {"ts": NOW, "why": "manual"}, "old/b!7": {"ts": NOW, "why": "manual"},
                                 "other/c!1": {"ts": NOW, "why": "manual"}})
    adopt.save(adopt.STATE_FILE, {"seen": {"old/b!8": {"id": "w8", "name": "ws8"}}})
    asked = []

    def slow(*a):
        asked.append(a[-1])
        raise subprocess.TimeoutExpired(["gh", *a], 45)

    monkeypatch.setattr(greenlight, "gh", slow)
    p = adopt.plan([], NOW - 60, now=NOW)
    assert asked == ["repos/old/a", "repos/old/a2"]
    assert set(p["dismissed"]) == {"old/a!6", "old/b!7"} and set(p["seen"]) == {"old/b!8"} and p["create"] == []


def test_a_rename_is_not_taken_as_the_only_one_while_a_clone_is_unasked(gl_home):
    """old/a and old/e are both new/app now, but the server goes away in between: new/app isn't old/a's until both answer."""
    repos = {f"old/{n}": {"forge": "github"} for n in "abcde"}
    up = {"up": False}

    def fake_gh(*a):
        if a[-1] in ("repos/old/b", "repos/old/c") and not up["up"]:
            raise subprocess.TimeoutExpired(["gh", *a], 45)
        return {"full_name": "new/app" if a[-1] in ("repos/old/a", "repos/old/e") else a[-1].removeprefix("repos/")}

    with mock.patch.object(greenlight, "gh", side_effect=fake_gh):
        for ok in (False, True):
            up["up"] = ok
            kept: set[str] = set()
            assert adopt.gh_renamed(repos, now=NOW, preserve_out=kept) == {}
            assert kept == ({"old/a", "old/e"} if ok else {"old/a", "old/b", "old/c", "old/d", "old/e"})


def test_one_repo_that_never_answers_does_not_stop_the_other_renames(gl_home):
    def fake_gh(*a):
        if a[-1] == "repos/old/slow":
            raise subprocess.TimeoutExpired(["gh", *a], 45)
        return {"full_name": a[-1].replace("repos/old/", "new/")}

    for order in (("slow", "a", "b"), ("a", "b", "slow")):
        adopt.save(adopt._renamed_cache_file(), {})
        kept: set[str] = set()
        with mock.patch.object(greenlight, "gh", side_effect=fake_gh):
            got = adopt.gh_renamed({f"old/{n}": {"forge": "github"} for n in order}, now=NOW, preserve_out=kept)
        assert got == {"new/a": "old/a", "new/b": "old/b"} and kept == {"old/slow"}, order


def test_a_busy_machine_counts_as_no_answer(gl_home):
    """Every gh slot taken by another scan: the repo wasn't looked up, so its history stays."""
    busy = greenlight._cmd_error("gh api: all 4 forge slots busy", tool="gh", msg_class="busy", rc=1)
    kept: set[str] = set()
    with mock.patch.object(greenlight, "gh", side_effect=busy) as gh:
        assert adopt.gh_renamed({f"old/{n}": {"forge": "github"} for n in "abc"}, now=NOW, preserve_out=kept) == {}
    assert kept == {"old/a", "old/b", "old/c"} and gh.call_count == adopt.SERVER_DOWN


@pytest.mark.parametrize(("said", "cls"), [("Not Found (HTTP 404)", "not_found"), ("Resource not accessible (HTTP 403)", "auth")])
def test_rename_lookup_goes_on_past_a_repo_that_is_gone_or_refused(gl_home, said, cls):
    def fake_gh(*a):
        if a[-1] == "repos/gone/a":
            raise greenlight._cmd_error(f"gh api: {said}", tool="gh", msg_class=cls, rc=1)
        return {"full_name": "new/b"}

    with mock.patch.object(greenlight, "gh", side_effect=fake_gh):
        assert adopt.gh_renamed({"gone/a": {"forge": "github"}, "old/b": {"forge": "github"}}, now=NOW) == {"new/b": "old/b"}


def test_blocked_mr_in_another_letter_case_asks_its_own_server(gl_home, monkeypatch):
    """The roster's Team/Svc is the clone's team/svc on a self-hosted GitLab: the real blocking scan and adopt both
    ask that server, never gitlab.com."""
    host = "git.corp.example"
    monkeypatch.setitem(greenlight.CONFIG, "forges", {host: "gitlab"})
    monkeypatch.setitem(greenlight.CONFIG, "adopt", {"roles": None})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {})
    monkeypatch.setattr(greenlight, "ME", "me")
    clones = [{"id": "r-svc", "path": "/w/svc", "gitRemoteIdentity": {"canonicalKey": f"{host}/team/svc"}}]
    monkeypatch.setattr(greenlight, "orca", lambda *_a: {"repos": clones})
    monkeypatch.setattr(adopt.os.path, "isdir", lambda _p: True)
    monkeypatch.setattr(adopt, "checked_out", lambda _p: {})
    monkeypatch.setattr(adopt.blocking, "REPOS", {"Team/Svc": None})
    monkeypatch.setattr(adopt.blocking, "PEOPLE", {"me"})
    mr = {"state": "opened", "target_branch": "main", "has_conflicts": True, **_mr(4, author="me", proj="team/svc")}
    calls: list[list[str]] = []

    def run(cmd, **_kw):
        calls.append(cmd)
        if cmd[-1] == "user":
            return json.dumps({"username": "me"})
        if "merge_requests?state=opened" in cmd[-1]:
            return json.dumps([mr])
        return json.dumps(mr if cmd[-1].endswith("/merge_requests/4") else {"id": mr["project_id"]})

    monkeypatch.setattr(greenlight, "run", run)
    adopt.gl_login.cache_clear()
    try:
        assert greenlight.gitlab_host("Team/Svc") == ""  # asked before the clones are known: that answer mustn't stick
        p = adopt.plan([], NOW - 60, now=NOW)
        assert [(c["key"], c["host"], c["block"]) for c in p["create"]] == [("team/svc!4", host, "conflict")], p["items"]
        assert calls and all(c[:4] == ["glab", "api", "--hostname", host] for c in calls), calls

        # Which clone's server a GitLab project takes, with others of the same name about
        monkeypatch.setitem(greenlight.CONFIG, "forges", {host: "gitlab", "ghe.corp.example": "github"})
        own, pub, hub, ghe = f"{host}/team/svc", "gitlab.com/Team/Svc", "github.com/Team/Svc", "ghe.corp.example/Team/Svc"
        for have, asked, want in (
            ([own, pub], "team/svc", host), ([own, pub], "Team/Svc", ""),
            ([own, pub], "TEAM/SVC", ""),  # either could be meant: as for a project with no clone
            ([own, hub], "Team/Svc", host), ([own, ghe], "Team/Svc", host), ([own, ghe], "TEAM/SVC", host),  # GitHub's don't count
            ([ghe], "Team/Svc", ""), ([ghe], "team/svc", ""),
            (["gitlab.com/team/svc", "github.com/team/svc", f"{host}/Team/Svc"], "team/svc", ""),
        ):
            greenlight.PROJECT_HOST.clear()
            clones[:] = [{"id": f"r{n}", "path": f"/w/{n}", "gitRemoteIdentity": {"canonicalKey": k}} for n, k in enumerate(have)]
            adopt.repo_map()
            assert greenlight.gitlab_host(asked) == want, (have, asked)
            assert greenlight._forge.with_host(["glab", "api", f"projects/{greenlight.pid(asked)}"], gl=greenlight)[2:-1] == (
                ["--hostname", want] if want else []), (have, asked)
    finally:
        adopt.gl_login.cache_clear()
        greenlight.set_gitlab_clones({})


def test_repo_map_ssh_alias_fallback_and_cross_host_ambiguity(gl_home, monkeypatch):
    """repo_map resolves SSH aliases when gitRemoteIdentity is absent, marks cross-host duplicate paths ambiguous,
    preserves history for ambiguous projects, and skips cross-host GitLab collisions without harmful pings."""
    from types import SimpleNamespace

    import ade_common

    host = "ghe.corp.example"
    gl_host = "git.corp.example"
    monkeypatch.setitem(greenlight.CONFIG, "forges", {host: "github", gl_host: "gitlab"})
    monkeypatch.setattr(greenlight, "PROJECT_HOST", {})
    monkeypatch.setattr(adopt.os.path, "isdir", lambda _p: True)
    monkeypatch.setattr(ade_common.ssh_util.subprocess, "run", lambda cmd, **_kw: SimpleNamespace(
        returncode=0, stdout="hostname github.com\n" if cmd[-1] == "github-work" else f"hostname {cmd[-1]}\n"))
    ade_common.ssh_util.ssh_hostname.cache_clear()
    try:
        repos = {"repos": [
            {"id": "r-alias", "path": "/w/alias"},
            {"id": "r-gl-pub", "path": "/w/gl-pub", "gitRemoteIdentity": {"canonicalKey": "gitlab.com/team/app"}},
            {"id": "r-dup-pub", "path": "/w/dup-pub", "gitRemoteIdentity": {"canonicalKey": "github.com/org/dup"}},
            {"id": "r-dup-ghe", "path": "/w/dup-ghe", "gitRemoteIdentity": {"canonicalKey": f"{host}/org/dup"}},
            {"id": "r-exact-gl", "path": "/w/exact-gl", "gitRemoteIdentity": {"canonicalKey": "gitlab.com/Org/Dup"}},
        ]}
        monkeypatch.setattr(greenlight, "orca", lambda *_a: repos)
        monkeypatch.setattr(adopt, "git", lambda path, *a, check=True: "git" + "@github-work:acme/work.git" if path == "/w/alias" else "")
        rm = adopt.repo_map()
        assert rm["acme/work"] == {"id": "r-alias", "path": "/w/alias", "forge": "github"}
        assert rm["org/dup"]["ambiguous"] is True
        assert "org/dup" not in greenlight.PROJECT_HOST
        assert not rm["Org/Dup"].get("ambiguous")

        # plan() skips ambiguous (including case variants) and cross-host GitLab collisions without @no-repo pings,
        # preserves history for ambiguous projects, while still adopting an exact non-ambiguous match (gitlab.com/Org/Dup)
        adopt.save(adopt.STATE_FILE, {"seen": {"org/dup!8": {"id": "w8", "name": "ws8"}}})
        adopt.save(adopt.DISMISSED, {"org/dup!7": {"ts": NOW, "why": "manual"}})
        amb_cand = {"key": "ORG/DUP!7", "project": "ORG/DUP", "project_id": 1, "iid": 7, "forge": "gitlab",
                    "title": "t", "source_branch": "b7", "draft": False, "role": "author", "author": "me",
                    "fork": False, "updated_at": "2033-05-18T03:00:00Z", "sha": "s7", "web_url": "https://example.com/7"}
        exact_gl = {"key": "Org/Dup!9", "project": "Org/Dup", "project_id": 3, "iid": 9, "forge": "gitlab",
                    "title": "t9", "source_branch": "b9", "draft": False, "role": "author", "author": "me",
                    "fork": False, "updated_at": "2033-05-18T03:00:00Z", "sha": "s9", "web_url": "https://gitlab.com/Org/Dup/-/merge_requests/9"}
        cross_gl = {"key": "team/app!5", "project": "team/app", "project_id": 2, "iid": 5, "forge": "gitlab", "host": gl_host,
                    "title": "t5", "source_branch": "b5", "draft": False, "role": "author", "author": "me",
                    "fork": False, "updated_at": "2033-05-18T03:00:00Z", "sha": "s5", "web_url": f"https://{gl_host}/team/app/-/merge_requests/5"}
        monkeypatch.setattr(adopt, "candidates", lambda *_a: ([amb_cand, exact_gl, cross_gl], True))
        monkeypatch.setattr(adopt, "checked_out", lambda _p: {})
        p = adopt.plan([], NOW - 60, now=NOW)
        assert [c["key"] for c in p["create"]] == ["Org/Dup!9"] and p["pings"] == []
        skipped = [i for i in p["items"] if i["key"] != "Org/Dup!9"]
        assert all(i["verdict"] == "skip" and "ambiguous" in i["reason"] for i in skipped), skipped
        assert "org/dup!8" in p["seen"] and "org/dup!7" in p["dismissed"]
    finally:
        ade_common.ssh_util.ssh_hostname.cache_clear()


def test_sec1_branch_validation_and_ensure_branch_rejection(gl_home):
    bad_branches = ["-flag", "--upload-pack=id", "a..b", "bad space", "bad\x00nul", "bad\nline", "a//b", "a/.hidden", "a.lock", "@", "a@{0}", "a:b", ""]
    for bad in bad_branches:
        assert not adopt._valid_branch(bad), bad
        c = {"role": "author", "iid": 5, "title": "t", "source_branch": bad, "repo": REPO_TN, "sha": "abc", "forge": "gitlab"}
        with pytest.raises(ValueError, match="invalid source branch"):
            adopt.create(c)
        with pytest.raises(ValueError, match="invalid branch name"):
            adopt.ensure_branch("/w/x", bad)
    # Invalid source branch in plan() is skipped safely rather than scheduled for creation
    p, _ = _run_plan([_mr(30, branch="--evil")], [])
    assert _verdicts(p)["30"] == ("skip", "invalid source branch name")
    with pytest.raises(ValueError, match="invalid upstream branch name"):
        adopt.ensure_branch("/w/x", "ok-branch", upstream="-evil")


def test_apply_dismiss_cli_and_log_permissions(gl_home, monkeypatch, capsys):
    import stat
    import sys

    # 1. dismiss CLI records keys
    monkeypatch.setattr(sys, "argv", ["adopt.py", "dismiss", "acme/widgets!5", "octo/app#9"])
    adopt.main()
    saved = json.loads(adopt.DISMISSED.read_text())
    assert "acme/widgets!5" in saved and "octo/app#9" in saved

    # 2. apply creates workspaces, handles failure, writes 0600 log, pings
    sample_plan = {
        "items": [
            {"key": "acme/widgets!1", "verdict": "create", "role": "author", "title": "Fix bug", "reason": "no ws", "name": "fix-bug", "forge": "gitlab", "iid": 1, "project": "acme/widgets", "repo": {"id": "r1"}},
            {"key": "acme/widgets!2", "verdict": "create", "role": "reviewer", "block": "approval", "title": "Review PR", "reason": "no ws", "name": "rev-pr", "forge": "gitlab", "iid": 2, "project": "acme/widgets", "repo": {"id": "r1"}},
            {"key": "acme/widgets!3", "verdict": "deferred", "role": "author", "title": "Later", "reason": "cap"},
        ],
        "create": [],
        "dismissed": {"acme/widgets!9": {"ts": 1, "why": "no-repo"}},
        "seen": {"acme/widgets!1": {"id": "w1", "name": "fix-bug"}},
        "pings": [("@no-repo:x", "No repo for !9")],
    }
    sample_plan["create"] = [sample_plan["items"][0], sample_plan["items"][1]]

    def fake_create(c):
        if c["iid"] == 2:
            raise RuntimeError("branch conflict")
        return {"path": "/w/fix-bug", "branch": "fix-bug"}

    pings = []
    monkeypatch.setattr(adopt, "create", fake_create)
    monkeypatch.setattr(adopt.greenlight, "note", lambda *_a: None)
    monkeypatch.setattr(adopt.greenlight, "ping", lambda text, key: pings.append((key, text)))

    adopt.apply(sample_plan)
    assert sample_plan["items"][0]["created"] is True
    assert sample_plan["items"][1]["created"] is False and "branch conflict" in sample_plan["items"][1]["error"]
    assert pings == [("@no-repo:x", "No repo for !9")]
    assert stat.S_IMODE(adopt.LOG.stat().st_mode) == 0o600

    # 3. main() scan / precheck / apply (text + json + error exit)
    monkeypatch.setattr(adopt, "plan", lambda cap=adopt.CAP: sample_plan)
    monkeypatch.setattr(sys, "argv", ["adopt.py", "scan"])
    adopt.main()
    out = capsys.readouterr().out
    assert "WOULD CREATE" in out and "DEFERRED (cap)" in out

    monkeypatch.setattr(sys, "argv", ["adopt.py", "precheck"])
    with pytest.raises(SystemExit) as ex:
        adopt.main()
    assert ex.value.code == 0
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["adopt.py", "apply", "--json"])
    with pytest.raises(SystemExit) as ex:
        adopt.main()
    assert ex.value.code == 1
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 3 and all("repo" not in r for r in rows)


def test_github_graphql_folds_reviews_and_requests_zero_pr_view(gl_home):
    """GH_SEARCH includes viewer, latestReviews, and reviewRequests so review_done/rerequested make 0 gh pr view calls."""
    gh_calls: list[tuple] = []

    def pr(n, *, approved=False, rerequested=False, has_next_rev=False, updated="2033-05-18T04:00:00Z"):
        return {
            "number": n,
            "title": f"t{n}",
            "isDraft": False,
            "isCrossRepository": False,
            "headRefName": f"b{n}",
            "headRefOid": f"s{n}",
            "updatedAt": updated,
            "url": f"https://github.com/o/r/pull/{n}",
            "author": {"login": "alice"},
            "repository": {"nameWithOwner": "o/r"},
            "latestReviews": {
                "pageInfo": {"hasNextPage": has_next_rev},
                "nodes": [{"author": {"login": "octo"}, "state": "APPROVED"}] if approved else [],
            },
            "reviewRequests": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"requestedReviewer": {"login": "octo"}}] if rerequested else [],
            },
        }

    def fake_gh(*a):
        gh_calls.append(a)
        if a[:2] == ("api", "graphql"):
            q = " ".join(a)
            nodes = []
            if "review-requested:@me" in q:
                nodes = [
                    pr(10, approved=True),         # approved by me -> skip without gh pr view
                    pr(11, rerequested=True),      # tombstoned, re-requested -> create without gh pr view
                    pr(12, rerequested=False),     # tombstoned, not re-requested -> stay skipped without gh pr view
                ]
            return {"data": {"viewer": {"login": "octo"}, "search": {"nodes": nodes}}}
        raise AssertionError(f"unexpected extra gh call: {a}")

    adopt.save(
        adopt.DISMISSED,
        {
            "o/r!11": {"ts": NOW - 3600, "why": "manual"},
            "o/r!12": {"ts": NOW - 3600, "why": "manual"},
        },
    )
    with (
        mock.patch.object(greenlight, "gh", side_effect=fake_gh),
        mock.patch.object(adopt, "repo_map", return_value={"o/r": {"id": "r-gh", "path": "/w/r", "forge": "github"}}),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p = adopt.plan([], NOW - 60, now=NOW)

    assert _verdicts(p) == {
        "10": ("skip", "approved by me"),
        "11": ("create", "review MR with no workspace"),
        "12": ("skip", "tombstoned"),
    }
    # Only the 2 GraphQL search queries (author + reviewer): 0 `gh pr view`, 0 `gh api user`
    assert len(gh_calls) == 2 and all(c[:2] == ("api", "graphql") for c in gh_calls)

    # Fallback: when latestReviews pagination is truncated (hasNextPage=True), review_done falls back to gh pr view
    trunc_pr = pr(13, approved=False, has_next_rev=True)
    fallback_calls: list[tuple] = []

    def fake_gh_fallback(*a):
        fallback_calls.append(a)
        if a[:2] == ("api", "graphql"):
            nodes = [trunc_pr] if "review-requested:@me" in " ".join(a) else []
            return {"data": {"viewer": {"login": "octo"}, "search": {"nodes": nodes}}}
        if a[:3] == ("pr", "view", "13"):
            return {"latestReviews": [{"author": {"login": "octo"}, "state": "APPROVED"}]}
        raise AssertionError(f"unexpected gh call: {a}")

    with (
        mock.patch.object(greenlight, "gh", side_effect=fake_gh_fallback),
        mock.patch.object(adopt, "repo_map", return_value={"o/r": {"id": "r-gh", "path": "/w/r", "forge": "github"}}),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p2 = adopt.plan([], NOW - 60, now=NOW)
    assert _verdicts(p2) == {"13": ("skip", "approved by me")}
    assert any(c[:3] == ("pr", "view", "13") for c in fallback_calls)


def test_gh_renamed_disk_cache_and_ttl(gl_home):
    repos = {
        "old/a": {"id": "r1", "path": "/w/a", "forge": "github"},
        "same/b": {"id": "r2", "path": "/w/b", "forge": "github"},
        "gl/c": {"id": "r3", "path": "/w/c", "forge": "gitlab"},
    }
    calls: list[tuple] = []

    def fake_gh(*a):
        calls.append(a)
        if a == ("api", "repos/old/a"):
            return {"full_name": "new/a"}
        if a == ("api", "repos/same/b"):
            return {"full_name": "same/b"}
        raise AssertionError(a)

    with mock.patch.object(greenlight, "gh", side_effect=fake_gh):
        assert adopt.gh_renamed(repos, now=NOW) == {"new/a": "old/a"}
        assert len(calls) == 2
        # Within TTL: 0 gh calls
        assert adopt.gh_renamed(repos, now=NOW + 3600) == {"new/a": "old/a"}
        assert len(calls) == 2
        # Past TTL (24h): refreshes both GitHub repos
        assert adopt.gh_renamed(repos, now=NOW + adopt.GH_RENAMED_TTL + 10) == {"new/a": "old/a"}
        assert len(calls) == 4


def test_current_rows_grace_window_and_apply_scan_reuse(gl_home, monkeypatch):
    import sys
    import time as _time

    now = int(_time.time())
    (gl_home / "automations.json").write_text(json.dumps({"greenlight": {"schedule": "*/5 * * * *"}}))
    # Slightly past interval_s (300s) by 45s -> within INTERVAL_GRACE_S (120s), reuses last.json with 0 scans
    (gl_home / "last.json").write_text(json.dumps({"ts": now - 345, "rows": [_row(1)]}))
    with mock.patch.object(greenlight, "scan", side_effect=AssertionError("should reuse last.json within grace")):
        rows, ts = adopt.current_rows()
    assert len(rows) == 1 and ts == now - 345

    # Genuinely stale (beyond interval + grace): adopt.py apply saves scan so orchestrator can reuse it
    (gl_home / "last.json").write_text(json.dumps({"ts": now - 1000, "rows": []}))
    scan_calls: list[bool] = []

    def fake_scan(save=True, **_kw):
        scan_calls.append(save)
        if save:
            (gl_home / "scan.done").write_text(json.dumps({"scan_id": "s1", "finished": _time.time()}))
        return {"rows": [], "ts": now}

    monkeypatch.setattr(greenlight, "scan", fake_scan)
    monkeypatch.setattr(adopt, "repo_map", dict)
    monkeypatch.setattr(adopt, "candidates", lambda _f: ([], True))
    monkeypatch.setattr(sys, "argv", ["adopt.py", "apply"])
    adopt.main()
    assert scan_calls == [True]
    assert (gl_home / "scan.done").exists(), "0 creates keeps scan.done so greenlight.py report can reuse it"

    # Creating a workspace in apply() removes scan.done so greenlight.py report scans fresh
    plan_create = {
        "items": [],
        "create": [{
            "key": "acme/widgets!5", "project": "acme/widgets", "iid": 5, "forge": "gitlab",
            "role": "author", "title": "Fix", "source_branch": "me/x", "name": "me/x", "repo": REPO_TN,
        }],
        "dismissed": {},
        "seen": {},
        "pings": [],
    }
    monkeypatch.setattr(adopt, "create", lambda _c: {"path": "/w/x", "branch": "me/x"})
    monkeypatch.setattr(greenlight, "note", lambda *_a: None)
    adopt.apply(plan_create)
    assert not (gl_home / "scan.done").exists(), "creating a workspace invalidates scan.done"


def test_a_single_sign_on_refusal_names_the_remedy_not_a_missing_sign_in(monkeypatch):
    """An organization's SAML refusal: its rows say what to do at once, and GitHub isn't called down or signed out."""
    from _gl.proc import forge_class
    err = "gh: Resource protected by organization SAML enforcement. You must grant your OAuth token access to this organization."
    assert forge_class(err) == forge_class(err + " (HTTP 403)") == greenlight.diag.classify(err) == "sso"
    assert forge_class("gh: Bad credentials (HTTP 401)") == "auth" and forge_class("HTTP 403: Forbidden") == "auth"
    assert not greenlight.forge_down(["sso", "sso"], 2)
    row = {"id": "w", "name": "x", "forge": "github", "project": "acme/widgets", "agent": {"state": "none"}, "goal": "g"}
    out = greenlight.stale_forge_row(row, None, "sso")
    assert out["_stale_lasting"] and "github.com/orgs/acme/sso, then run gh auth login" in out["next"]["action"], out["next"]
    monkeypatch.setitem(greenlight.PROJECT_HOST, "acme/widgets", "git.acme.test")
    assert "git.acme.test/orgs/acme/sso" in greenlight.stale_forge_row(row, None, "sso")["next"]["action"]
    e = greenlight._cmd_error(f"gh api graphql -f query=q: {err}", tool="gh", msg_class="sso", rc=1)
    said = greenlight.scan_cause(e, greenlight.scan_failure(e))
    assert "GitHub wants your organization's single sign-on; open github.com/orgs/<your organization>/sso" in said, said


def test_signed_out_says_how_to_sign_in_without_the_query(gl_home, monkeypatch, capsys):
    import sys
    import time
    (gl_home / "last.json").write_text(json.dumps({"ts": time.time(), "rows": []}))
    monkeypatch.setattr(adopt, "repo_map", lambda: {TN: {"id": "r-gh", "path": "/w/widgets", "forge": "github"}})
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd, *_a, **_kw):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 4, "", "To get started with GitHub CLI, please run:  gh auth login\n",
        )

    monkeypatch.setattr(greenlight.subprocess, "run", _fake_run)
    monkeypatch.setattr(sys, "argv", ["adopt.py", "scan"])
    with pytest.raises(SystemExit) as x:
        adopt.main()
    err = capsys.readouterr().err.strip()
    assert seen_cmds and "graphql" in seen_cmds[0] and any(": " in a for a in seen_cmds[0]), seen_cmds
    assert x.value.code == 2
    assert err == (
        "adopt plan failed (GitHub sign-in needed; run gh auth login, then ↻): "
        "To get started with GitHub CLI, please run:  gh auth login"
    ), err


def test_draft_review_does_not_fetch_approval(gl_home, monkeypatch):
    monkeypatch.setattr(adopt, "_gl_mr", lambda *_: pytest.fail("unnecessary draft approval lookup"))
    c = adopt.cand(_mr(7, author="peer", draft=True))
    verdict, reason, ok = adopt._evaluate_candidate(c, {}, set(), set(), {}, set(), {}, NOW, {}, {}, [], 1)
    assert (verdict, reason, ok) == ("skip", "someone else's draft", True)
    monkeypatch.setattr(adopt, "rerequested", lambda *_: True)
    monkeypatch.setattr(adopt, "review_done", lambda *_: None)
    adopt._evaluate_candidate(c, {}, set(), set(), {}, set(), {}, NOW, {c["key"]: {"ts": 1}}, {}, [], 1)
    assert c["cleared"]


def test_authored_fork_pr_on_direct_clone_fetches_pr_ref(gl_home, tmp_path, monkeypatch):
    """Authored fork PRs on a direct upstream clone fetch refs/pull/<N>/head (or merge-requests), never upstream's branch."""
    import worktree_trust

    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    g = tmp_path / "git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(g / "upstream.git"))
    sh("git", "clone", "-q", str(g / "upstream.git"), str(g / "seed"))
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "up-main", cwd=g / "seed")
    c_main = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/main", cwd=g / "seed")

    # Fork commit pushed ONLY to PR/MR head refs on upstream, NOT refs/heads/fork-feat or refs/heads/main
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "fork-pr", cwd=g / "seed")
    c_fork = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/pull/42/head", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/merge-requests/43/head", cwd=g / "seed")

    sh("git", "clone", "-q", str(g / "upstream.git"), str(g / "direct"))
    direct = g / "direct"

    # 1. Non-existent upstream branch name: must fetch refs/pull/42/head, not fail on refs/heads/fork-feat
    cand_gh = {"role": "author", "fork": True, "source_branch": "fork-feat", "iid": 42, "forge": "github", "sha": c_fork,
               "title": "Fork feat", "project": "org/repo", "repo": {"id": str(direct), "path": str(direct), "forge": "github"}}
    base, want, upstream, tmp_ref = adopt._fetch_adopt_base(str(direct), cand_gh, None)
    try:
        assert (base, want, upstream) == (c_fork, "fork-feat", None)
        assert tmp_ref and tmp_ref.startswith("refs/greenlight/adopt/")
    finally:
        if tmp_ref:
            sh("git", "update-ref", "-d", tmp_ref, cwd=direct)

    # 2. Same-named branch as upstream's main: must resolve to c_fork (PR head), never upstream's c_main
    cand_main = cand_gh | {"source_branch": "main"}
    base_m, want_m, upstream_m, tmp_ref_m = adopt._fetch_adopt_base(str(direct), cand_main, None)
    try:
        assert base_m == c_fork and base_m != c_main
        assert want_m == "main" and upstream_m is None and tmp_ref_m
    finally:
        if tmp_ref_m:
            sh("git", "update-ref", "-d", tmp_ref_m, cwd=direct)

    # 3. GitLab authored fork MR on direct clone: fetches refs/merge-requests/43/head
    cand_gl = cand_gh | {"iid": 43, "forge": "gitlab"}
    base_gl, want_gl, upstream_gl, tmp_ref_gl = adopt._fetch_adopt_base(str(direct), cand_gl, None)
    try:
        assert (base_gl, want_gl, upstream_gl) == (c_fork, "fork-feat", None) and tmp_ref_gl
    finally:
        if tmp_ref_gl:
            sh("git", "update-ref", "-d", tmp_ref_gl, cwd=direct)

    # 4. Full adopt.create(): lands on c_fork, no upstream tracking to origin, marked untrusted
    def fake_orca(*args):
        name = args[args.index("--name") + 1]
        b = args[args.index("--base-branch") + 1]
        dest = g / f"wt-{name}"
        sh("git", "worktree", "add", "-q", "--no-track", "-b", name, str(dest), b, cwd=direct)
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    out = adopt.create(cand_gh)
    assert out["branch"] == "fork-feat"
    assert sh("git", "rev-parse", "HEAD", cwd=out["path"]) == c_fork
    assert subprocess.run(["git", "-C", out["path"], "config", "branch.fork-feat.remote"], capture_output=True, text=True).stdout.strip() == ""
    assert worktree_trust.is_untrusted_checkout(out["path"]) is True


def test_single_branch_clone_adopt_creates_remote_tracking_ref(gl_home, tmp_path, monkeypatch):
    """Adopting an authored non-fork PR on a depth-1 --single-branch clone sets a working @{u} that `git fetch origin` refreshes."""
    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    g = tmp_path / "git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(g / "origin.git"))
    sh("git", "clone", "-q", str(g / "origin.git"), str(g / "seed"))
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/main", cwd=g / "seed")
    sh("git", "checkout", "-q", "-b", "upstream-feat", cwd=g / "seed")
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "feat1", cwd=g / "seed")
    c_feat1 = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/upstream-feat", cwd=g / "seed")

    sh("git", "clone", "-q", "--depth", "1", "--single-branch", "--branch", "main", f"file://{g / 'origin.git'}", str(g / "single"))
    single = g / "single"
    assert sh("git", "config", "--get-all", "remote.origin.fetch", cwd=single) == "+refs/heads/main:refs/remotes/origin/main"
    assert subprocess.run(["git", "-C", str(single), "rev-parse", "--verify", "refs/remotes/origin/upstream-feat"], capture_output=True).returncode != 0

    cand = {"role": "author", "fork": False, "source_branch": "upstream-feat", "iid": 7, "forge": "github", "title": "Feat",
            "project": "org/repo", "repo": {"id": str(single), "path": str(single), "forge": "github"}}
    assert adopt._fetch_adopt_base(str(single), cand, None) == ("refs/remotes/origin/upstream-feat", "upstream-feat", "upstream-feat", None)
    assert sh("git", "rev-parse", "--verify", "refs/remotes/origin/upstream-feat", cwd=single) == c_feat1

    # Force-push on origin must also update refs/remotes/origin/upstream-feat cleanly
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--amend", "--allow-empty", "-m", "feat2", cwd=g / "seed")
    c_feat2 = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "-f", "origin", "HEAD:refs/heads/upstream-feat", cwd=g / "seed")

    def fake_orca(*args):
        name = args[args.index("--name") + 1]
        b = args[args.index("--base-branch") + 1]
        dest = g / f"wt-{name}"
        sh("git", "worktree", "add", "-q", "--no-track", "-b", name, str(dest), b, cwd=single)
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    out = adopt.create(cand)
    assert out["branch"] == "upstream-feat"
    assert sh("git", "rev-parse", "HEAD", cwd=out["path"]) == c_feat2
    assert sh("git", "config", "branch.upstream-feat.remote", cwd=out["path"]) == "origin"
    assert sh("git", "config", "branch.upstream-feat.merge", cwd=out["path"]) == "refs/heads/upstream-feat"
    assert sh("git", "rev-parse", "--symbolic-full-name", "upstream-feat@{u}", cwd=out["path"]) == "refs/remotes/origin/upstream-feat"
    assert sh("git", "rev-parse", "upstream-feat@{u}", cwd=out["path"]) == c_feat2

    # Advancing remote feat and running plain `git fetch origin` must refresh origin/upstream-feat (not leave it stale)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "feat3", cwd=g / "seed")
    c_feat3 = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/upstream-feat", cwd=g / "seed")
    sh("git", "fetch", "-q", "origin", cwd=out["path"])
    assert sh("git", "rev-parse", "upstream-feat@{u}", cwd=out["path"]) == c_feat3
    assert sh("git", "rev-parse", "refs/remotes/origin/upstream-feat", cwd=out["path"]) == c_feat3

    # Force-pushing remote feat and running plain `git fetch origin` also refreshes cleanly
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--amend", "--allow-empty", "-m", "feat4", cwd=g / "seed")
    c_feat4 = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "-f", "origin", "HEAD:refs/heads/upstream-feat", cwd=g / "seed")
    sh("git", "fetch", "-q", "origin", cwd=out["path"])
    assert sh("git", "rev-parse", "upstream-feat@{u}", cwd=out["path"]) == c_feat4

    # Calling ensure_branch again does not duplicate the wildcard fetch refspec
    assert adopt.ensure_branch(out["path"], "upstream-feat", "upstream-feat") == "upstream-feat"
    fetch_specs = sh("git", "config", "--get-all", "remote.origin.fetch", cwd=single).splitlines()
    assert fetch_specs == ["+refs/heads/*:refs/remotes/origin/*"], fetch_specs

    # Deleting the remote feature branch after merge must NOT break `git fetch origin` or `git fetch --prune origin`
    sh("git", "push", "-q", "origin", ":refs/heads/upstream-feat", cwd=g / "seed")
    sh("git", "checkout", "-q", "main", cwd=g / "seed")
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "main2", cwd=g / "seed")
    c_main2 = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/main", cwd=g / "seed")
    sh("git", "fetch", "-q", "origin", cwd=out["path"])
    assert sh("git", "rev-parse", "refs/remotes/origin/main", cwd=out["path"]) == c_main2
    sh("git", "fetch", "-q", "--prune", "origin", cwd=out["path"])
    assert subprocess.run(["git", "-C", out["path"], "rev-parse", "--verify", "-q", "refs/remotes/origin/upstream-feat"], capture_output=True).returncode != 0

    # Custom extra refspec alongside a single-branch refspec is preserved while widening to wildcard
    sh("git", "config", "--replace-all", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main", cwd=single)
    sh("git", "config", "--add", "remote.origin.fetch", "+refs/notes/*:refs/notes/*", cwd=single)
    sh("git", "push", "-q", "origin", f"{c_feat4}:refs/heads/upstream-feat", cwd=g / "seed")
    sh("git", "fetch", "-q", "--", "origin", "+refs/heads/upstream-feat:refs/remotes/origin/upstream-feat", cwd=single)
    assert adopt.ensure_branch(out["path"], "upstream-feat", "upstream-feat") == "upstream-feat"
    custom_specs = sh("git", "config", "--get-all", "remote.origin.fetch", cwd=single).splitlines()
    assert "+refs/notes/*:refs/notes/*" in custom_specs and "+refs/heads/*:refs/remotes/origin/*" in custom_specs, custom_specs

    # Overlapping custom destination refspec (+refs/pull/*/head:refs/remotes/origin/pr/*) must NOT be widened with wildcard
    sh("git", "push", "-q", "origin", f"{c_main2}:refs/pull/1/head", cwd=g / "seed")
    sh("git", "push", "-q", "origin", f"{c_feat4}:refs/heads/pr/1", cwd=g / "seed")
    overlap_specs = ["+refs/heads/main:refs/remotes/origin/main", "+refs/pull/*/head:refs/remotes/origin/pr/*"]
    sh("git", "config", "--replace-all", "remote.origin.fetch", overlap_specs[0], cwd=single)
    sh("git", "config", "--add", "remote.origin.fetch", overlap_specs[1], cwd=single)
    with pytest.raises(RuntimeError, match="overlaps refs/heads/\\* or refs/remotes/origin/\\*"):
        adopt.ensure_branch(out["path"], "upstream-feat", "upstream-feat")
    assert sh("git", "config", "--get-all", "remote.origin.fetch", cwd=single).splitlines() == overlap_specs
    sh("git", "fetch", "-q", "origin", cwd=single)  # fetch still succeeds without collision error

    # Directly overlapping branch `pr/1` must NOT silently bind branch.pr/1.merge to refs/pull/1/head
    sh("git", "fetch", "-q", "--", "origin", "+refs/heads/pr/1:refs/remotes/origin/pr/1", cwd=single)
    wt_pr1 = g / "wt-pr1"
    sh("git", "worktree", "add", "-q", "--no-track", "-b", "pr/1", str(wt_pr1), "refs/remotes/origin/pr/1", cwd=single)
    with pytest.raises(RuntimeError, match="origin:refs/pull/1/head"):
        adopt.ensure_branch(str(wt_pr1), "pr/1", "pr/1")
    assert subprocess.run(["git", "-C", str(wt_pr1), "config", "--get", "branch.pr/1.remote"], capture_output=True).returncode != 0
    assert subprocess.run(["git", "-C", str(wt_pr1), "config", "--get", "branch.pr/1.merge"], capture_output=True).returncode != 0
    assert sh("git", "config", "--get-all", "remote.origin.fetch", cwd=single).splitlines() == overlap_specs

    # Conflicting source mapping (+refs/heads/*:refs/remotes/archive/*) must NOT silently resolve @{u} to refs/remotes/archive/*
    archive_specs = ["+refs/heads/*:refs/remotes/archive/*"]
    sh("git", "config", "--replace-all", "remote.origin.fetch", archive_specs[0], cwd=single)
    with pytest.raises(RuntimeError, match="overlaps refs/heads/\\* or refs/remotes/origin/\\*"):
        adopt.ensure_branch(out["path"], "upstream-feat", "upstream-feat")
    assert sh("git", "config", "--get-all", "remote.origin.fetch", cwd=single).splitlines() == archive_specs
    # Even when both archive/* and origin/* are already configured, _verify_origin_upstream rejects @{u} resolving to archive/*
    sh("git", "config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=single)
    sh("git", "update-ref", "refs/remotes/archive/upstream-feat", c_feat4, cwd=single)
    with pytest.raises(RuntimeError, match="resolved to refs/remotes/archive/upstream-feat"):
        adopt.ensure_branch(out["path"], "upstream-feat", "upstream-feat")
    assert subprocess.run(["git", "-C", out["path"], "config", "--get", "branch.upstream-feat.remote"], capture_output=True).returncode != 0
    assert subprocess.run(["git", "-C", out["path"], "config", "--get", "branch.upstream-feat.merge"], capture_output=True).returncode != 0

    # Negative fetch refspec (^refs/heads/private/*) must reject excluded upstream without mutating remote.origin.fetch
    sh("git", "push", "-q", "origin", f"{c_feat4}:refs/heads/private/feat", cwd=g / "seed")
    neg_specs = ["+refs/heads/main:refs/remotes/origin/main", "^refs/heads/private/*"]
    sh("git", "config", "--replace-all", "remote.origin.fetch", neg_specs[0], cwd=single)
    sh("git", "config", "--add", "remote.origin.fetch", neg_specs[1], cwd=single)
    sh("git", "fetch", "-q", "--", "origin", "+refs/heads/private/feat:refs/remotes/origin/private/feat", cwd=single)
    wt_priv = g / "wt-priv"
    sh("git", "worktree", "add", "-q", "--no-track", "-b", "private/feat", str(wt_priv), "refs/remotes/origin/private/feat", cwd=single)
    with pytest.raises(RuntimeError, match="excluded by negative remote.origin.fetch"):
        adopt.ensure_branch(str(wt_priv), "private/feat", "private/feat")
    assert sh("git", "config", "--get-all", "remote.origin.fetch", cwd=single).splitlines() == neg_specs
    assert subprocess.run(["git", "-C", str(wt_priv), "rev-parse", "--symbolic-full-name", "private/feat@{u}"], capture_output=True).returncode != 0


def test_colliding_origin_tag_does_not_block_adopt(gl_home, tmp_path, monkeypatch):
    """A local tag named `origin/<branch>` must not make worktree creation, ancestor checks, trust, or upstream ambiguous."""
    import worktree_trust

    # a developer's global tag.gpgsign makes a bare `git tag` ask for a message and fail
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    g = tmp_path / "git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(g / "origin.git"))
    sh("git", "clone", "-q", str(g / "origin.git"), str(g / "seed"))
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "main-c", cwd=g / "seed")
    c_main = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/main", cwd=g / "seed")
    sh("git", "checkout", "-q", "-b", "shadow", cwd=g / "seed")
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "shadow-c", cwd=g / "seed")
    c_shadow = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/shadow", cwd=g / "seed")

    sh("git", "clone", "-q", "--single-branch", "--branch", "main", f"file://{g / 'origin.git'}", str(g / "repo"))
    repo = g / "repo"
    sh("git", "tag", "origin/shadow", "main", cwd=repo)
    # Preserved local ancestor branch also tests `_prepare_branch` against the colliding tag
    sh("git", "branch", "shadow", "main", cwd=repo)

    def fake_orca(*args):
        name = args[args.index("--name") + 1]
        b = args[args.index("--base-branch") + 1]
        assert b == "refs/remotes/origin/shadow", b
        dest = g / f"wt-{name}"
        sh("git", "worktree", "add", "-q", "--no-track", "-b", name, str(dest), b, cwd=repo)
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    cand = {"role": "author", "fork": False, "source_branch": "shadow", "iid": 8, "forge": "github", "title": "Shadow",
            "project": "org/repo", "repo": {"id": str(repo), "path": str(repo), "forge": "github"}}
    out = adopt.create(cand)
    assert out["branch"] == "shadow"
    assert sh("git", "rev-parse", "HEAD", cwd=out["path"]) == c_shadow and c_shadow != c_main
    assert sh("git", "rev-parse", "--symbolic-full-name", "shadow@{u}", cwd=out["path"]) == "refs/remotes/origin/shadow"
    assert sh("git", "rev-parse", "shadow@{u}", cwd=out["path"]) == c_shadow
    assert worktree_trust._is_foreign_base(str(repo), "refs/remotes/origin/shadow") is False
    assert worktree_trust.is_untrusted_checkout(out["path"]) is False


def test_fork_pr_not_skipped_as_covered_branch(gl_home, tmp_path):
    """Cross-repo fork PRs/MRs from 'main' or another locally checked-out branch are not falsely skipped as covered."""
    # GitHub review fork PR from 'main' while a local worktree is on 'main' -> must adopt as mr-99
    fork_pr = {
        "key": "org/repo!99", "project": "org/repo", "project_id": None, "iid": 99, "forge": "github",
        "title": "Fork from main", "source_branch": "main", "draft": False, "role": "review", "author": "contrib",
        "fork": True, "head_repo": "contrib/repo", "updated_at": "2033-05-18T03:00:00Z", "sha": "a" * 40,
        "web_url": "https://github.com/org/repo/pull/99", "_gh_login": "octo", "_latest_reviews": [], "_review_requests": [],
    }
    same_repo_pr = {
        "key": "org/repo!100", "project": "org/repo", "project_id": None, "iid": 100, "forge": "github",
        "title": "Same repo feat", "source_branch": "feat", "draft": False, "role": "review", "author": "peer",
        "fork": False, "head_repo": "org/repo", "updated_at": "2033-05-18T03:00:00Z", "sha": "b" * 40,
        "web_url": "https://github.com/org/repo/pull/100", "_gh_login": "octo", "_latest_reviews": [], "_review_requests": [],
    }
    authored_fork_main = {
        "key": "org/repo!101", "project": "org/repo", "project_id": None, "iid": 101, "forge": "github",
        "title": "My fork main", "source_branch": "main", "draft": False, "role": "author", "author": "octo",
        "fork": True, "head_repo": "octo/repo", "updated_at": "2033-05-18T03:00:00Z", "sha": "c" * 40,
        "web_url": "https://github.com/org/repo/pull/101",
    }
    rows = [
        _row(None, branch="main", wid="w-main", proj="org/repo"),
        _row(None, branch="feat", wid="w-feat", proj="org/repo"),
    ]
    repos = {"org/repo": {"id": "r1", "path": str(tmp_path / "direct"), "forge": "github"}}
    with (
        mock.patch.object(adopt, "repo_map", return_value=repos),
        mock.patch.object(adopt, "candidates", return_value=([dict(fork_pr), dict(same_repo_pr), dict(authored_fork_main)], True)),
        mock.patch.object(adopt, "checked_out", return_value={"main": str(tmp_path / "direct")}),
    ):
        p = adopt.plan(rows, NOW - 60, now=NOW)
    assert _verdicts(p) == {
        "99": ("create", "review MR with no workspace"),
        "100": ("skip", "covered"),
        "101": ("busy", f"main is checked out in {tmp_path / 'direct'}"),
    }, _verdicts(p)
    assert [c["name"] for c in p["create"]] == ["mr-99"]

    # If the fork PR IS already linked to a row (by MR iid), k in cur still marks it covered
    rows_linked = [*rows, _row(99, branch="mr-99", wid="w-99", proj="org/repo")]
    with (
        mock.patch.object(adopt, "repo_map", return_value=repos),
        mock.patch.object(adopt, "candidates", return_value=([dict(fork_pr)], True)),
        mock.patch.object(adopt, "checked_out", return_value={}),
    ):
        p_linked = adopt.plan(rows_linked, NOW - 60, now=NOW)
    assert _verdicts(p_linked) == {"99": ("skip", "covered")}

    # GitLab fork MR from 'main' (source_project_id != target_project_id) is also not skipped as covered
    gl_fork = _mr(55, author="contrib", branch="main") | {"source_project_id": 999, "target_project_id": 7}
    p_gl, _ = _run_plan([], [gl_fork], rows=[_row(None, branch="main", wid="w-main")])
    assert _verdicts(p_gl) == {"55": ("create", "review MR with no workspace")}


def test_apply_prunes_closed_dismissed_and_preserves_concurrent(gl_home):
    """apply() drops closed and cleared tombstones via CAS while preserving concurrent additions and updates."""
    adopt.save(
        adopt.DISMISSED,
        {
            "acme/widgets!5": {"ts": NOW - 3600, "why": "manual"},   # closed since
            "acme/widgets!6": {"ts": NOW - 3600, "why": "manual"},   # still open, concurrently updated
            "acme/widgets!7": {"ts": NOW - 3600, "why": "manual"},   # closed, concurrently re-dismissed
            "acme/widgets!8": {"ts": NOW - 3600, "why": "manual"},   # review re-requested (cleared), untouched on disk
            "acme/widgets!9": {"ts": NOW - 3600, "why": "manual"},   # review re-requested (cleared), concurrently re-dismissed
            "acme/widgets!10": {"ts": NOW - 3600, "why": "manual"},  # still open, untouched on disk
        },
    )
    p, _ = _run_plan(
        [_mr(6, updated="2033-05-18T02:00:00Z"), _mr(10, updated="2033-05-18T02:00:00Z")],
        [
            _mr(8, author="peer", updated="2033-05-18T03:00:00Z"),
            _mr(9, author="peer", updated="2033-05-18T03:00:00Z"),
        ],
        reviewers={8: "unreviewed", 9: "unreviewed"},
    )
    assert set(p["dismissed"]) == {"acme/widgets!6", "acme/widgets!10"}
    assert set(p["pruned"]) == {"acme/widgets!5", "acme/widgets!7", "acme/widgets!8", "acme/widgets!9"}
    assert {i["key"] for i in p["items"] if i.get("cleared")} == {"acme/widgets!8", "acme/widgets!9"}

    # Simulate concurrent `adopt.py dismiss` adding !99 and updating !6 (open), !7 (closed), and !9 (cleared)
    on_disk = json.loads(adopt.DISMISSED.read_text())
    on_disk["acme/widgets!99"] = {"ts": NOW + 5, "why": "ignored"}
    on_disk["acme/widgets!6"] = {"ts": NOW + 5, "why": "ignored"}
    on_disk["acme/widgets!7"] = {"ts": NOW + 5, "why": "ignored"}
    on_disk["acme/widgets!9"] = {"ts": NOW + 5, "why": "ignored"}
    adopt.save(adopt.DISMISSED, on_disk)

    with mock.patch.object(adopt, "create", return_value={"path": "/w/created", "branch": "mr-8"}):
        adopt.apply(p)
    after = json.loads(adopt.DISMISSED.read_text())
    assert "acme/widgets!5" not in after, f"closed MR !5 was resurrected: {after}"
    assert "acme/widgets!8" not in after, f"cleared MR !8 was not removed: {after}"
    assert after["acme/widgets!6"] == {"ts": NOW + 5, "why": "ignored"}
    assert after["acme/widgets!7"] == {"ts": NOW + 5, "why": "ignored"}
    assert after["acme/widgets!9"] == {"ts": NOW + 5, "why": "ignored"}
    assert after["acme/widgets!10"] == {"ts": NOW - 3600, "why": "manual"}
    assert after["acme/widgets!99"] == {"ts": NOW + 5, "why": "ignored"}

    # Closed-then-reopened !5 is no longer tombstoned and gets adopted on the next tick
    p2, _ = _run_plan([_mr(5), _mr(10, updated="2033-05-18T02:00:00Z")], [])
    assert _verdicts(p2)["5"] == ("create", "author MR with no workspace")
    assert _verdicts(p2)["10"] == ("skip", "tombstoned")

    # Legacy/synthetic plan dicts without "pruned" still honor cleared items
    adopt.save(adopt.DISMISSED, {"acme/widgets!11": {"ts": NOW, "why": "manual"}})
    adopt.apply({"items": [{"key": "acme/widgets!11", "cleared": True}], "create": [], "dismissed": {}, "seen": {}, "pings": []})
    assert json.loads(adopt.DISMISSED.read_text()) == {}


def test_partial_roles_preserves_dismissed_on_apply(gl_home, monkeypatch):
    """Excluding a role via adopt.roles must not prune dismissed entries for still-open MRs in that role."""
    adopt.save(
        adopt.DISMISSED,
        {
            "acme/widgets!20": {"ts": NOW - 3600, "why": "manual"},  # open review MR
            "acme/widgets!21": {"ts": NOW - 3600, "why": "manual"},  # closed MR
        },
    )
    review_mr = _mr(20, author="peer", updated="2033-05-18T02:00:00Z")

    for partial in (["author"], ["reviewer"], None):
        monkeypatch.setitem(greenlight.CONFIG, "adopt", {"roles": partial})
        p, _ = _run_plan([], [review_mr])
        assert p["pruned"] == {}, (partial, p["pruned"])
        adopt.apply(p)
        on_disk = json.loads(adopt.DISMISSED.read_text())
        assert set(on_disk) == {"acme/widgets!20", "acme/widgets!21"}, (partial, on_disk)

    # Restoring both roles keeps open !20 tombstoned (not recreated) and prunes closed !21
    monkeypatch.setitem(greenlight.CONFIG, "adopt", {})
    p_full, _ = _run_plan([], [review_mr])
    assert _verdicts(p_full) == {"20": ("skip", "tombstoned")}
    assert set(p_full["pruned"]) == {"acme/widgets!21"}
    adopt.apply(p_full)
    assert set(json.loads(adopt.DISMISSED.read_text())) == {"acme/widgets!20"}


def test_unobserved_projects_preserve_dismissals_on_apply(gl_home, tmp_path, monkeypatch, capsys):
    """Moving or unregistering a checkout makes its project unobserved: apply preserves its dismissals and seen state."""
    import sys

    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    checkout = tmp_path / "app"
    moved = tmp_path / "app-moved"
    sh("git", "init", "-q", "-b", "main", str(checkout))
    sh("git", "remote", "add", "origin", "https://github.com/org/app.git", cwd=checkout)

    monkeypatch.setattr(greenlight, "orca", lambda *_a: {"repos": [
        {"id": "r-app", "path": str(checkout), "gitRemoteIdentity": {"canonicalKey": "github.com/org/app"}},
    ]})
    (gl_home / "last.json").write_text(json.dumps({"ts": NOW, "rows": []}))
    monkeypatch.setattr(adopt.time, "time", lambda: NOW)

    pr42 = {
        "number": 42, "title": "Open PR", "isDraft": False, "isCrossRepository": False,
        "headRefName": "feat-42", "headRefOid": "a" * 40, "updatedAt": "2033-05-18T02:00:00Z",
        "url": "https://github.com/org/app/pull/42", "author": {"login": "octo"},
        "repository": {"nameWithOwner": "org/app"}, "headRepository": {"nameWithOwner": "org/app"},
        "latestReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "reviewRequests": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    }
    gh_calls: list[tuple] = []

    def fake_gh(*a):
        gh_calls.append(a)
        q = " ".join(a)
        nodes = [pr42] if "author:@me" in q else []
        return {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": len(nodes), "pageInfo": {"hasNextPage": False}, "nodes": nodes}}}

    monkeypatch.setattr(greenlight, "gh", fake_gh)

    # 1. Dismiss PR #42, temporarily move the only checkout, run real CLI `apply --json --cap 0`
    monkeypatch.setattr(sys, "argv", ["adopt.py", "dismiss", "org/app!42"])
    adopt.main()
    adopt.save(adopt.STATE_FILE, {"seen": {"org/app!41": {"id": "w41", "name": "ws41"}}})

    checkout.rename(moved)
    monkeypatch.setattr(sys, "argv", ["adopt.py", "apply", "--json", "--cap", "0"])
    adopt.main()
    assert json.loads(capsys.readouterr().out) == []
    assert gh_calls == [], f"no forge should be queried when no checkouts exist: {gh_calls}"
    assert "org/app!42" in json.loads(adopt.DISMISSED.read_text())
    assert "org/app!41" in json.loads(adopt.STATE_FILE.read_text())["seen"]

    # Restore checkout: PR #42 is still dismissed (skip: tombstoned, never create)
    moved.rename(checkout)
    monkeypatch.setattr(sys, "argv", ["adopt.py", "scan", "--json"])
    adopt.main()
    scanned = json.loads(capsys.readouterr().out)
    assert [(i["key"], i["verdict"]) for i in scanned] == [("org/app!42", "skip")]
    assert "tombstoned" in scanned[0]["reason"]

    # 2. One of two GitHub repos moved: observed repo's closed dismissal prunes, moved repo's open dismissal stays
    other = tmp_path / "other"
    sh("git", "init", "-q", "-b", "main", str(other))
    sh("git", "remote", "add", "origin", "https://github.com/org/other.git", cwd=other)
    monkeypatch.setattr(greenlight, "orca", lambda *_a: {"repos": [
        {"id": "r-app", "path": str(checkout), "gitRemoteIdentity": {"canonicalKey": "github.com/org/app"}},
        {"id": "r-other", "path": str(other), "gitRemoteIdentity": {"canonicalKey": "github.com/org/other"}},
    ]})
    adopt.save(adopt.DISMISSED, {
        "org/app!42": {"ts": NOW - 60, "why": "ignored"},     # open, checkout moved -> unobserved, must survive
        "org/other!9": {"ts": NOW - 60, "why": "ignored"},   # closed, checkout present -> observed, must prune
    })
    checkout.rename(moved)
    try:
        p = adopt.plan([], NOW - 10, cap=0, now=NOW)
        adopt.apply(p)
        after = json.loads(adopt.DISMISSED.read_text())
        assert set(after) == {"org/app!42"}, after
    finally:
        moved.rename(checkout)


def test_github_search_pagination_and_incomplete_preserves_dismissals(gl_home, monkeypatch, capsys):
    """GitHub search paginates past 100 PRs and preserves dismissals when pagination is incomplete or truncated."""
    def pr_node(n, repo="org/app"):
        return {
            "number": n, "title": f"PR {n}", "isDraft": False, "isCrossRepository": False,
            "headRefName": f"b-{n}", "headRefOid": f"{n:040x}", "updatedAt": "2033-05-18T02:00:00Z",
            "url": f"https://github.com/{repo}/pull/{n}", "author": {"login": "octo"},
            "repository": {"nameWithOwner": repo}, "headRepository": {"nameWithOwner": repo},
            "latestReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "reviewRequests": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        }

    repos = {"org/app": {"id": "r1", "path": "/w/app", "forge": "github"}}
    monkeypatch.setattr(adopt, "repo_map", lambda: repos)
    monkeypatch.setattr(adopt, "checked_out", lambda _p: {})

    # 1. 101 open authored PRs across 2 GraphQL cursor pages: PR #101 is discovered and its dismissal survives apply()
    page1 = [pr_node(i) for i in range(1, 101)]
    page2 = [pr_node(101)]
    gh_calls: list[tuple] = []

    def fake_gh_paginated(*a):
        gh_calls.append(a)
        q = next((x for x in a if x.startswith("q=")), "")
        after = next((x.removeprefix("after=") for x in a if x.startswith("after=")), None)
        if "review-requested:@me" in q:
            return {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}}}
        if after is None:
            return {"data": {"viewer": {"login": "octo"}, "search": {
                "issueCount": 101, "pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": page1}}}
        assert after == "c1", after
        return {"data": {"viewer": {"login": "octo"}, "search": {
            "issueCount": 101, "pageInfo": {"hasNextPage": False, "endCursor": "c2"}, "nodes": page2}}}

    monkeypatch.setattr(greenlight, "gh", fake_gh_paginated)
    adopt.save(adopt.DISMISSED, {
        "org/app!101": {"ts": NOW - 60, "why": "ignored"},   # open on page 2 -> must survive
        "org/app!999": {"ts": NOW - 60, "why": "ignored"},   # closed -> must prune
    })
    p = adopt.plan([], NOW - 10, cap=0, now=NOW)
    assert len(p["items"]) == 101
    assert _verdicts(p)["101"] == ("skip", "tombstoned")
    assert set(p["pruned"]) == {"org/app!999"}
    adopt.apply(p)
    assert set(json.loads(adopt.DISMISSED.read_text())) == {"org/app!101"}
    assert any("after=c1" in c for c in gh_calls)

    # 2. Truncated / incomplete searches (missing/invalid pageInfo or issueCount even on nodes=[],
    #    issueCount != unique_count, missing/repeating cursor, GraphQL errors, null node, or malformed response)
    #    must preserve dismissals so PR #101 is never un-ignored when restored
    incomplete_responses = [
        {"data": {"viewer": {"login": "octo"}, "search": {"nodes": []}}},  # empty nodes without issueCount or pageInfo
        {"data": {"viewer": {"login": "octo"}, "search": {"pageInfo": {"hasNextPage": False}, "nodes": []}}},  # missing issueCount
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "nodes": []}}},  # missing pageInfo
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {}, "nodes": []}}},  # missing hasNextPage
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": None}, "nodes": []}}},
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": False, "pageInfo": {"hasNextPage": False}, "nodes": []}}},
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": -1, "pageInfo": {"hasNextPage": False}, "nodes": []}}},
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": [pr_node(1)]}}},
        {"data": {"viewer": {"login": "octo"}, "search": {"nodes": page1}}},  # no pageInfo on full 100-node page
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 101, "pageInfo": {"hasNextPage": False}, "nodes": page1}}},
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 101, "pageInfo": {"hasNextPage": True, "endCursor": None}, "nodes": page1}}},
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 200, "pageInfo": {"hasNextPage": True, "endCursor": "dup"}, "nodes": [pr_node(1)]}}},
        {"errors": [{"message": "partial"}], "data": {"viewer": {"login": "octo"}, "search": {"issueCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [pr_node(1)]}}},
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 2, "pageInfo": {"hasNextPage": False}, "nodes": [pr_node(1), None]}}},
    ]
    for resp in incomplete_responses:
        adopt.save(adopt.DISMISSED, {"org/app!101": {"ts": NOW - 60, "why": "ignored"}})
        monkeypatch.setattr(greenlight, "gh", lambda *a, resp=resp: (
            resp if "author:@me" in " ".join(a)
            else {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}}}
        ))
        p_inc = adopt.plan([], NOW - 10, cap=0, now=NOW)
        assert p_inc["pruned"] == {}, resp
        adopt.apply(p_inc)
        assert "org/app!101" in json.loads(adopt.DISMISSED.read_text()), resp

    # End-to-end CLI flow: dismiss !101 -> apply --json --cap 0 on metadata-free nodes=[] -> restore 101 results -> scan --json --cap 150
    import sys
    (gl_home / "last.json").write_text(json.dumps({"ts": NOW, "rows": []}))
    monkeypatch.setattr(adopt.time, "time", lambda: NOW)
    adopt.save(adopt.DISMISSED, {})
    monkeypatch.setattr(sys, "argv", ["adopt.py", "dismiss", "org/app!101"])
    adopt.main()
    monkeypatch.setattr(greenlight, "gh", lambda *a: (
        {"data": {"viewer": {"login": "octo"}, "search": {"nodes": []}}}
        if "author:@me" in " ".join(a)
        else {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}}}
    ))
    monkeypatch.setattr(sys, "argv", ["adopt.py", "apply", "--json", "--cap", "0"])
    adopt.main()
    assert json.loads(capsys.readouterr().out) == []
    assert "org/app!101" in json.loads(adopt.DISMISSED.read_text())
    monkeypatch.setattr(greenlight, "gh", fake_gh_paginated)
    monkeypatch.setattr(sys, "argv", ["adopt.py", "scan", "--json", "--cap", "150"])
    adopt.main()
    scanned = json.loads(capsys.readouterr().out)
    by_key = {i["key"]: (i["verdict"], i["reason"]) for i in scanned}
    assert by_key["org/app!101"][0] == "skip" and "tombstoned" in by_key["org/app!101"][1]
    assert sum(1 for i in scanned if i["verdict"] == "create") == 100

    # Moving PR #101 onto page 1 after an incomplete apply still keeps it tombstoned (never create)
    monkeypatch.setattr(greenlight, "gh", lambda *a: {
        "data": {"viewer": {"login": "octo"}, "search": {
            "issueCount": 1 if "author:@me" in " ".join(a) else 0,
            "pageInfo": {"hasNextPage": False},
            "nodes": [pr_node(101)] if "author:@me" in " ".join(a) else [],
        }}
    })
    p_after = adopt.plan([], NOW - 10, cap=10, now=NOW)
    assert _verdicts(p_after) == {"101": ("skip", "tombstoned")}

    # 3. Overlapping pages (cursor drift repeats PR #100 on page 2 instead of #101): unique count < issueCount -> incomplete
    adopt.save(adopt.DISMISSED, {"org/app!101": {"ts": NOW - 60, "why": "ignored"}})

    def fake_gh_overlap(*a):
        q = next((x for x in a if x.startswith("q=")), "")
        after = next((x.removeprefix("after=") for x in a if x.startswith("after=")), None)
        if "review-requested:@me" in q:
            return {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}}}
        if after is None:
            return {"data": {"viewer": {"login": "octo"}, "search": {
                "issueCount": 101, "pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": page1}}}
        return {"data": {"viewer": {"login": "octo"}, "search": {
            "issueCount": 101, "pageInfo": {"hasNextPage": False, "endCursor": "c2"}, "nodes": [pr_node(100)]}}}

    monkeypatch.setattr(greenlight, "gh", fake_gh_overlap)
    p_ov = adopt.plan([], NOW - 10, cap=0, now=NOW)
    assert p_ov["pruned"] == {} and "org/app!101" in p_ov["dismissed"]
    adopt.apply(p_ov)
    assert "org/app!101" in json.loads(adopt.DISMISSED.read_text())

    # 3b. Changing issueCount across pages (102 -> 101 drop skips PR #101 under offset cursor drift) -> incomplete
    adopt.save(adopt.DISMISSED, {"org/app!101": {"ts": NOW - 60, "why": "ignored"}})

    def fake_gh_count_drop(*a):
        q = next((x for x in a if x.startswith("q=")), "")
        after = next((x.removeprefix("after=") for x in a if x.startswith("after=")), None)
        if "review-requested:@me" in q:
            return {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}}}
        if after is None:
            return {"data": {"viewer": {"login": "octo"}, "search": {
                "issueCount": 102, "pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": page1}}}
        return {"data": {"viewer": {"login": "octo"}, "search": {
            "issueCount": 101, "pageInfo": {"hasNextPage": False, "endCursor": "c2"}, "nodes": [pr_node(102)]}}}

    monkeypatch.setattr(greenlight, "gh", fake_gh_count_drop)
    p_drop = adopt.plan([], NOW - 10, cap=0, now=NOW)
    assert p_drop["pruned"] == {} and "org/app!101" in p_drop["dismissed"]
    adopt.apply(p_drop)
    assert "org/app!101" in json.loads(adopt.DISMISSED.read_text())

    # 4. Self-hosted GitHub Enterprise also propagates incomplete pagination
    host = "ghe.corp.example"
    monkeypatch.setattr(adopt, "repo_map", lambda: {"corp/app": {"id": "r-ghe", "path": "/w/ghe", "forge": "github", "host": host}})
    adopt.save(adopt.DISMISSED, {"corp/app!101": {"ts": NOW - 60, "why": "ignored"}})
    monkeypatch.setattr(greenlight, "gh", lambda *a: (
        {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 101, "pageInfo": {"hasNextPage": False}, "nodes": [pr_node(1, "corp/app")]}}}
        if "author:@me" in " ".join(a)
        else {"data": {"viewer": {"login": "octo"}, "search": {"issueCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}}}
    ))
    p_ghe = adopt.plan([], NOW - 10, cap=0, now=NOW)
    assert p_ghe["pruned"] == {} and "corp/app!101" in p_ghe["dismissed"]


def test_reused_no_upstream_branch_clears_stale_tracking_keeps_untrusted(gl_home, tmp_path, monkeypatch):
    """Reusing an idle local branch tracking origin/main for a no-upstream fork PR clears @{u} while keeping greenlightUntrusted."""
    import worktree_trust

    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    g = tmp_path / "git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(g / "upstream.git"))
    sh("git", "clone", "-q", str(g / "upstream.git"), str(g / "seed"))
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base", cwd=g / "seed")
    c_main = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/heads/main", cwd=g / "seed")

    # Fork PR head is a descendant of c_main, pushed only to refs/pull/42/head
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "fork-pr", cwd=g / "seed")
    c_fork = sh("git", "rev-parse", "HEAD", cwd=g / "seed")
    sh("git", "push", "-q", "origin", "HEAD:refs/pull/42/head", cwd=g / "seed")

    sh("git", "clone", "-q", str(g / "upstream.git"), str(g / "direct"))
    direct = g / "direct"

    # Idle local branch `old` at ancestor c_main tracking origin/main
    sh("git", "branch", "--track", "old", "origin/main", cwd=direct)
    assert sh("git", "rev-parse", "--symbolic-full-name", "old@{u}", cwd=direct) == "refs/remotes/origin/main"

    cand = {
        "role": "author", "fork": True, "source_branch": "old", "iid": 42, "forge": "github", "sha": c_fork,
        "title": "Fork PR from old", "project": "org/repo",
        "repo": {"id": str(direct), "path": str(direct), "forge": "github"},
    }

    # If creation fails, `old` is restored with its original tracking config untouched
    with mock.patch.object(greenlight, "orca", side_effect=RuntimeError("boom")), pytest.raises(RuntimeError, match="boom"):
        adopt.create(cand)
    assert sh("git", "rev-parse", "refs/heads/old", cwd=direct) == c_main
    assert sh("git", "rev-parse", "--symbolic-full-name", "old@{u}", cwd=direct) == "refs/remotes/origin/main"

    def fake_orca(*args):
        name = args[args.index("--name") + 1]
        b = args[args.index("--base-branch") + 1]
        dest = g / f"wt-{name}"
        sh("git", "worktree", "add", "-q", "--no-track", "-b", name, str(dest), b, cwd=direct)
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    out = adopt.create(cand)
    assert out["branch"] == "old"
    assert sh("git", "rev-parse", "HEAD", cwd=out["path"]) == c_fork
    # Stale origin/main tracking is cleared
    assert subprocess.run(["git", "-C", out["path"], "rev-parse", "--symbolic-full-name", "@{u}"], capture_output=True).returncode != 0
    assert subprocess.run(["git", "-C", out["path"], "config", "branch.old.remote"], capture_output=True, text=True).stdout.strip() == ""
    assert subprocess.run(["git", "-C", out["path"], "config", "branch.old.merge"], capture_output=True, text=True).stdout.strip() == ""
    # Untrusted flag and worktree trust verdict are preserved
    assert sh("git", "config", "branch.old.greenlightUntrusted", cwd=out["path"]) == "true"
    assert worktree_trust.is_untrusted_checkout(out["path"]) is True

    # Diverged idle local branch `div` tracking origin/main is untouched; new `div-2` has no tracking & is untrusted
    sh("git", "checkout", "-q", "-b", "div", "--track", "origin/main", cwd=direct)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "local-wip", cwd=direct)
    c_div = sh("git", "rev-parse", "HEAD", cwd=direct)
    sh("git", "checkout", "-q", "main", cwd=direct)
    out_div = adopt.create(cand | {"source_branch": "div"})
    assert out_div["branch"] == "div-2"
    assert sh("git", "rev-parse", "refs/heads/div", cwd=direct) == c_div
    assert sh("git", "rev-parse", "--symbolic-full-name", "div@{u}", cwd=direct) == "refs/remotes/origin/main"
    assert subprocess.run(["git", "-C", out_div["path"], "rev-parse", "--symbolic-full-name", "@{u}"], capture_output=True).returncode != 0
    assert worktree_trust.is_untrusted_checkout(out_div["path"]) is True

    # Dangling remote-only config (without merge) is also cleared by ensure_branch(..., upstream=None)
    sh("git", "config", "branch.old.remote", "origin", cwd=out["path"])
    assert adopt.ensure_branch(out["path"], "old", None) == "old"
    assert subprocess.run(["git", "-C", out["path"], "config", "branch.old.remote"], capture_output=True, text=True).stdout.strip() == ""
    assert sh("git", "config", "branch.old.greenlightUntrusted", cwd=out["path"]) == "true"

    # Held .git/config.lock must fail loudly instead of silently leaving stale tracking behind
    sh("git", "config", "branch.old.remote", "origin", cwd=out["path"])
    sh("git", "config", "branch.old.merge", "refs/heads/main", cwd=out["path"])
    lock_file = direct / ".git" / "config.lock"
    lock_file.write_text("")
    try:
        with pytest.raises(RuntimeError, match="config --unset-all"):
            adopt.ensure_branch(out["path"], "old", None)
    finally:
        lock_file.unlink(missing_ok=True)
    assert adopt.ensure_branch(out["path"], "old", None) == "old"
    assert subprocess.run(["git", "-C", out["path"], "rev-parse", "--symbolic-full-name", "@{u}"], capture_output=True).returncode != 0

    # When ensure_branch() switches from Orca's initial branch (`sw-2`) to an unflagged existing ancestor `sw`,
    # the final branch `sw` must be flagged BEFORE switching (surviving even a subsequent _unset_config failure)
    tmp_sw = g / "wt-sw-busy"
    sh("git", "worktree", "add", "-q", "--track", "-b", "sw", str(tmp_sw), "origin/main", cwd=direct)

    def fake_orca_switch(*args):
        b = args[args.index("--base-branch") + 1]
        dest = g / "wt-sw-2"
        sh("git", "worktree", "add", "-q", "--no-track", "-b", "sw-2", str(dest), b, cwd=direct)
        sh("git", "worktree", "remove", "--force", str(tmp_sw), cwd=direct)  # `sw` becomes free before ensure_branch
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca_switch)
    out_sw = adopt.create(cand | {"source_branch": "sw"})
    assert out_sw["branch"] == "sw"
    assert sh("git", "rev-parse", "HEAD", cwd=out_sw["path"]) == c_fork
    assert subprocess.run(["git", "-C", out_sw["path"], "rev-parse", "--symbolic-full-name", "@{u}"], capture_output=True).returncode != 0
    assert sh("git", "config", "branch.sw.greenlightUntrusted", cwd=out_sw["path"]) == "true"
    assert worktree_trust.is_untrusted_checkout(out_sw["path"]) is True

    # Failure in _unset_config() after an alternate-branch switch must still leave the switched branch flagged untrusted
    tmp_sw2 = g / "wt-swfail-busy"
    sh("git", "worktree", "add", "-q", "--track", "-b", "swfail", str(tmp_sw2), "origin/main", cwd=direct)

    def fake_orca_switch_fail(*args):
        b = args[args.index("--base-branch") + 1]
        dest = g / "wt-swfail-2"
        sh("git", "worktree", "add", "-q", "--no-track", "-b", "swfail-2", str(dest), b, cwd=direct)
        sh("git", "worktree", "remove", "--force", str(tmp_sw2), cwd=direct)
        return {"worktree": {"path": str(dest)}}

    monkeypatch.setattr(greenlight, "orca", fake_orca_switch_fail)
    with mock.patch.object(adopt, "_unset_config", side_effect=RuntimeError("config locked")), \
            pytest.raises(RuntimeError, match="config locked"):
        adopt.create(cand | {"source_branch": "swfail"})
    assert sh("git", "rev-parse", "refs/heads/swfail", cwd=direct) == c_fork
    assert sh("git", "config", "branch.swfail.greenlightUntrusted", cwd=direct) == "true"
