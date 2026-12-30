"""Tests for scripts/cleanup.py: which workspaces cleanup.py deletes, on canned Orca/GitLab/git data.

Fixtures replay misses from earlier runs: a merged MR kept, a rebased-then-deleted branch, and
approved-by-me review checkouts (kept as "detached HEAD" / "no MR/PR").
"""
import datetime
import json
import os
import re
import subprocess
import time
import urllib.parse
from unittest import mock

import pytest

import cleanup


def _mr(iid, state="merged", branch="b", sha=None, author=None):
    return {
        "iid": iid,
        "state": state,
        "source_branch": branch,
        "sha": sha or f"head{iid}",
        "author": {"username": author or cleanup.ME},
    }


_WORLD_ME_DEFAULT = object()


class World:
    """A fake GitLab project plus fake git worktrees. Every git/glab call cleanup.py makes goes through run()."""

    def __init__(self, mrs=(), approvals=None, versions=None, cant=(), me=_WORLD_ME_DEFAULT):
        self.mrs = {m["iid"]: m for m in mrs}
        self.approvals = approvals or {}  # iid -> [username]
        self.versions = versions or {}  # iid -> [head sha], newest first
        self.cant = set(cant)  # iids GitLab won't let me approve
        self.me = cleanup.ME if me is _WORLD_ME_DEFAULT else me
        self.trees = {}  # path -> {merge, tip, dirty, unpushed, ancestors}
        self.calls = []

    def tree(self, path, tip="tip", merge=None, dirty=False, unpushed=False, ancestors=()):
        self.trees[path] = {"merge": merge, "tip": tip, "dirty": dirty, "unpushed": unpushed, "ancestors": set(ancestors)}

    def run(self, cmd, cwd=None, timeout=60, check=True):
        self.calls.append(cmd)

        def ok(out, rc=0):
            return subprocess.CompletedProcess(cmd, rc, out if isinstance(out, str) else json.dumps(out), "")

        if cmd[0] == "glab":
            endpoint = cmd[-1]
            if endpoint == "user":
                return ok({"username": self.me})
            path = urllib.parse.urlparse(endpoint)
            parts = path.path.split("/")  # projects, pid, merge_requests[, iid[, approvals|versions]]
            if len(parts) == 3:
                branch = urllib.parse.parse_qs(path.query)["source_branch"][0]
                return ok(sorted((m for m in self.mrs.values() if m["source_branch"] == branch), key=lambda m: -m["iid"]))
            iid = int(parts[3])
            if iid not in self.mrs:
                raise RuntimeError(f"glab api {endpoint}: 404 Not Found")
            if len(parts) == 4:
                return ok(self.mrs[iid])
            if parts[4] == "approvals":
                return ok({
                    "approved_by": [{"user": {"username": u}} for u in self.approvals.get(iid, [])],
                    "user_can_approve": iid not in self.cant,
                })
            return ok([{"head_commit_sha": s} for s in self.versions.get(iid, [])])
        assert cmd[:2] == ["git", "-C"], cmd
        t, sub = self.trees[cmd[2].rstrip("/")], cmd[3]
        if sub == "config":
            return ok(f"refs/heads/{t['merge']}" if t["merge"] else "", 0 if t["merge"] else 1)
        if sub == "rev-parse":
            return ok(t["tip"])
        if sub == "status":
            return ok(" M x.go" if t["dirty"] else "")
        if sub == "rev-list":  # rev-list -1 <tip> --not --remotes: non-empty = commits no remote has
            return ok(t["tip"] if t["unpushed"] else "")
        if sub in ("merge-tree", "log"):  # squash_landed: these canned trees never landed by squash
            return ok("", 1 if sub == "merge-tree" else 0)
        if sub == "merge-base" and cmd[4] != "--is-ancestor":
            return ok("")
        if sub == "merge-base":  # --is-ancestor a b
            a, b = cmd[5], cmd[6]
            return ok("", 0 if a == b or (a, b) in t["ancestors"] or (b == "origin/develop" and a == "base") else 1)
        raise AssertionError(cmd)


def _repo(project="acme/widgets"):
    r = cleanup.Repo.__new__(cleanup.Repo)
    r.path, r.error, r.host, r.project, r.base, r.default = "/r", None, "gitlab.com", project, "origin/develop", "develop"
    return r


def _evaluate(world, wt, rp=None, busy=()):
    wt = {"id": wt["path"], **wt}
    with mock.patch.object(cleanup, "run", side_effect=world.run), mock.patch.object(cleanup.os.path, "isdir", return_value=True):
        return cleanup.evaluate(wt, rp or _repo(), set(busy))


def _scan(world, wts, busy=(), rp=None, raw=False):
    """Full scan() on a canned `orca worktree list`, so the per-path dedupe runs too."""
    rp = rp or _repo()
    now = cleanup.NOW_MS
    res = {
        ("worktree", "list"): {"worktrees": wts},
        ("terminal", "list"): {"terminals": [{"worktreeId": i, "lastOutputAt": now} for i in busy]},
        ("repo", "list"): {"repos": [{"id": "r", "path": "/r"}]},
    }
    with (
        mock.patch.object(cleanup, "orca", side_effect=lambda *a: res[a[:2]]),
        mock.patch.object(cleanup, "Repo", return_value=rp),
        mock.patch.object(cleanup, "run", side_effect=world.run),
        mock.patch.object(cleanup.os.path, "isdir", return_value=True),
    ):
        rows = cleanup.scan()
        return rows if raw else {r["path"]: (r["verdict"], r["reason"], r["id"]) for r in rows}


def test_scan_marks_a_busy_shell(gl_home):
    seen = {}
    res = {("worktree", "list"): {"worktrees": [{"id": "a", "repoId": "r", "path": "/w/a"}, {"id": "b", "repoId": "r", "path": "/w/b"}]},
           ("terminal", "list"): {"terminals": [{"worktreeId": "a", "lastOutputAt": cleanup.NOW_MS},
                                                {"worktreeId": "b", "lastOutputAt": cleanup.NOW_MS, "agentIdentity": "claude"}]},
           ("repo", "list"): {"repos": [{"id": "r", "path": "/r"}]}}
    with (mock.patch.object(cleanup, "orca", side_effect=lambda *a: res[a[:2]]), mock.patch.object(cleanup, "Repo", return_value=_repo()),
          mock.patch.object(cleanup, "git", return_value=""), mock.patch.object(cleanup.os.path, "isdir", return_value=False),
          mock.patch.object(cleanup, "evaluate", lambda w, _r, b: (seen.setdefault(w["id"], (w["shell_busy"], w["id"] in b)), ("keep", "x"))[1])):
        cleanup.scan()
    assert seen == {"a": (True, True), "b": (False, True)}


def test_keeps_a_merged_workspace_whose_agent_waits_on_its_background_shells(gl_home):
    world = World([_mr(78, "merged", "me/fix", sha="t78")])
    world.tree("/w/fix", tip="t78", merge="me/fix")
    wt = {"repoId": "r", "path": "/w/fix", "branch": "refs/heads/me/fix", "linkedGitLabMR": 78}
    shells = {"state": "working", "agentType": "claude", "shells": True}  # ade_basement: its pane is quiet, its shells run
    assert _evaluate(world, {**wt, "agents": [shells]}) == ("skip", "MR !78 merged, but its agent is waiting on its background shells")
    assert _evaluate(world, {**wt, "agents": [{**shells, "shells": None, "state": "done"}]}) == ("candidate", "MR !78 merged")


def test_duplicate_worktree_entries_and_stale_open_mr(gl_home):
    # Orca lists a worktree twice, one entry with linkedGitLabMR null
    world = World([_mr(5302, "merged", "me/guards", sha="t5302"), _mr(5290, "opened", "me/guards")])
    world.tree("/w/guards", tip="t5302", merge="me/guards")
    linked = {
        "id": "a",
        "repoId": "r",
        "path": "/w/guards",
        "branch": "refs/heads/me/guards",
        "linkedGitLabMR": 5302,
        "comment": "Merge !5302: GUARDS guards",
    }
    twin = {"id": "b", "repoId": "r", "path": "/w/guards/", "branch": "refs/heads/me/guards", "linkedGitLabMR": None}

    assert _evaluate(world, twin) == ("candidate", "MR !5302 merged (older !5290 open, stale)"), _evaluate(world, twin)
    assert _evaluate(world, linked) == ("candidate", "MR !5302 merged (older !5290 open, stale)")
    assert _evaluate(world, {**linked, "linkedGitLabMR": 5290, "comment": ""})[0] == "candidate"

    # both entries: one row per path, keeping the linked entry's id (the one `orca worktree rm` gets)
    rows = _scan(world, [twin, linked])
    assert list(rows) == ["/w/guards"], rows
    assert rows["/w/guards"] == ("candidate", "MR !5302 merged (older !5290 open, stale)", "a"), rows
    assert _scan(world, [twin, linked], busy=["b"])["/w/guards"][0] == "skip"
    assert _scan(world, [{**twin, "isPinned": True}, linked])["/w/guards"][:2] == ("keep", "pinned")
    assert cleanup.dedupe([twin, linked])[0]["ids"] == ["a", "b"]
    assert cleanup.dedupe([linked])[0] is linked

    # a newer open MR on the branch is real work in progress, not stale
    world2 = World([_mr(5302, "merged", "me/guards", sha="t5302"), _mr(5310, "opened", "me/guards")])
    world2.tree("/w/guards", tip="t5302", merge="me/guards")
    assert _evaluate(world2, twin) == ("keep", "MR !5310 is open")


def test_rebased_merged_mr_and_version_history_lookup(gl_home):
    # GitLab rebased the MR before merging and deleted the branch; local tip is a pushed MR version
    world = World([_mr(78, "merged", "fix-019", sha="rebased78")], versions={78: ["rebased78", "pushed78", "older78"]})
    world.tree("/w/fix-019", tip="pushed78", merge="fix-019", unpushed=True)
    sl019 = {"id": "s", "path": "/w/fix-019", "branch": "refs/heads/fix-019"}
    assert _evaluate(world, sl019, _repo("acme/widgets-private")) == ("candidate", "MR !78 merged")

    # tip behind a pushed version
    world.tree("/w/fix-019", tip="local", merge="fix-019", unpushed=True, ancestors=[("local", "older78")])
    assert _evaluate(world, sl019)[0] == "candidate"

    # commit that was never pushed anywhere is still kept for a human
    world.tree("/w/fix-019", tip="never-pushed", merge="fix-019", unpushed=True)
    assert _evaluate(world, sl019) == ("skip", "MR !78 merged, but local commits aren't in the MR head or any remote")

    # version history is only fetched when the cheap checks fail
    world.calls.clear()
    world.tree("/w/fix-019", tip="rebased78", merge="fix-019")
    assert _evaluate(world, sl019)[0] == "candidate" and not any("versions" in " ".join(c) for c in world.calls)


def test_review_workspaces_approved_and_cant_approve(gl_home):
    me = cleanup.ME
    nl = _repo("acme/ops/deployer")
    world = World(
        [
            _mr(1766, "opened", "bob/gateway-service-account", sha="h1766", author="bob"),
            _mr(1768, "opened", "bob/operator-namespaced-writes", sha="h1768", author="bob"),
            _mr(1785, "merged", "eve/zcash-zebra-7.0.0", sha="h1785", author="frank"),
            _mr(1791, "opened", "fix/operator-container-images", sha="h1791", author="frank"),
            _mr(1792, "opened", "fix/other", sha="h1792", author="frank"),
        ],
        approvals={1766: ["review-bot", me, "erin"], 1768: [me], 1791: [me], 1792: ["carol"]},
        versions={1785: ["h1785", "old1785"]},
    )
    world.tree("/nl/review-ops-1766", tip="h1766")
    r1766 = {"path": "/nl/review-ops-1766", "branch": "", "comment": "Review !1766: docs: tidy the README"}
    assert _evaluate(world, r1766, nl) == ("candidate", "MR !1766 approved by me")

    world.tree("/nl/review-ops-1768", tip="h1768")
    assert _evaluate(world, {"path": "/nl/review-ops-1768", "branch": "refs/heads/mr-1768"}, nl) == ("candidate", "MR !1768 approved by me")

    world.tree("/nl/review-1791", tip="h1791")
    assert _evaluate(world, {"path": "/nl/review-1791", "branch": None, "linkedGitLabMR": 1791}, nl) == ("candidate", "MR !1791 approved by me")

    world.tree("/nl/review-ops-1785", tip="old1785", unpushed=True)
    assert _evaluate(world, {"path": "/nl/review-ops-1785", "comment": "Review !1785: lint"}, nl) == ("candidate", "MR !1785 merged")

    world.tree("/nl/review-1792", tip="h1792")
    assert _evaluate(world, {"path": "/nl/review-1792", "comment": "Review !1792: x"}, nl) == ("keep", "MR !1792 is open")

    # other projects too (widgets-private review-priv-151, detached + linked)
    priv_world = World([_mr(151, "opened", "fix/tss-startup", sha="h151", author="erin")], approvals={151: [me]})
    priv_world.tree("/p/review-priv-151", tip="h151")
    assert _evaluate(
        priv_world,
        {"path": "/p/review-priv-151", "linkedGitLabMR": 151, "comment": "Review !151: fix"},
        _repo("acme/widgets-private"),
    ) == ("candidate", "MR !151 approved by me")

    # one GitLab won't let me approve: the review checkout goes, a workspace on its source branch stays
    cant_world = World([_mr(196, "opened", "sync/develop", sha="h196", author="frank")], cant={196})
    cant_world.tree("/p/mr-196", tip="h196")
    assert _evaluate(cant_world, {"path": "/p/mr-196", "branch": "refs/heads/mr-196"}, _repo("acme/widgets-private")) == (
        "candidate",
        "MR !196 not mine to approve",
    )
    cant_world.tree("/p/sync", tip="h196", merge="sync/develop")
    assert _evaluate(cant_world, {"path": "/p/sync", "branch": "refs/heads/sync/develop"}, _repo("acme/widgets-private")) == (
        "keep",
        "MR !196 is open",
    )


def test_safety_guards_dirty_unpushed_busy_pinned_main_and_detached(gl_home):
    me = cleanup.ME
    nl = _repo("acme/ops/deployer")
    world = World([_mr(1766, "opened", "bob/gateway-service-account", sha="h1766", author="bob")], approvals={1766: ["review-bot", me, "erin"]})
    r1766 = {"path": "/nl/review-ops-1766", "branch": "", "comment": "Review !1766: docs: tidy the README"}

    world.tree("/nl/review-ops-1766", tip="h1766", dirty=True)
    assert _evaluate(world, r1766, nl) == ("skip", "MR !1766 approved by me, but has uncommitted/untracked changes")
    world.tree("/nl/review-ops-1766", tip="mine", unpushed=True)
    assert _evaluate(world, r1766, nl)[0] == "skip"
    world.tree("/nl/review-ops-1766", tip="h1766")
    assert _evaluate(world, r1766, nl, busy=["/nl/review-ops-1766"])[0] == "skip"
    assert _evaluate(world, {**r1766, "isPinned": True}, nl) == ("keep", "pinned")
    assert _evaluate(world, {**r1766, "isMainWorktree": True}, nl) == ("keep", "main checkout")

    # detached trees that name no MR (cache trees) are never looked at
    world.calls.clear()
    assert _evaluate(world, {"path": "/w/widgets", "branch": None, "comment": ""}, nl) == ("keep", "detached HEAD")
    assert not world.calls

    # a comment naming an MR that isn't in this project: nothing found, a detached tree is kept
    world.tree("/nl/gone", tip="x")
    assert _evaluate(world, {"path": "/nl/gone", "comment": "Review !9999: elsewhere"}, nl) == ("keep", "detached HEAD, its MR wasn't found")

    # a branch with no MR still needs to be merged into the default branch
    world.tree("/nl/wip", tip="wip", merge="wip")
    assert _evaluate(world, {"path": "/nl/wip", "branch": "refs/heads/wip"}, nl) == ("keep", "no MR/PR, branch not merged")
    assert _evaluate(world, {"path": "/nl/dev", "branch": "refs/heads/develop"}, nl) == ("keep", "default branch")


def test_goal_met_branch_skips_fresh_age_only_when_already_on_main(gl_home):
    world = World()
    world.tree("/w/issue", tip="base")
    wt = {"path": "/w/issue", "branch": "refs/heads/issue", "comment": "Goal met: issue filed"}
    assert _evaluate(world, wt) == ("candidate", "no MR/PR, branch merged into origin/develop")
    assert _evaluate(world, {**wt, "comment": "File an issue"})[0] == "keep"
    world.tree("/w/issue", tip="unmerged")
    assert _evaluate(world, wt) == ("keep", "no MR/PR, branch not merged")


def test_goal_met_rechecks_goal_pin_and_forge_before_removal(gl_home):
    world = World()
    world.tree("/w/issue", tip="base")
    wt = {"id": "/w/issue", "path": "/w/issue", "branch": "refs/heads/issue", "comment": "  Goal met: issue filed"}
    row = {"id": wt["id"], "ids": [wt["id"]], "path": wt["path"]}
    with (mock.patch.object(cleanup, "orca", return_value={"worktrees": [wt]}),
          mock.patch.object(cleanup, "Repo", return_value=_repo()),
          mock.patch.object(cleanup, "busy_terminals", return_value=(set(), set())),
          mock.patch.object(cleanup, "run", side_effect=world.run),
          mock.patch.object(cleanup.os.path, "isdir", return_value=True)):
        assert cleanup.goal_met_still_candidate(row)
        wt["comment"] = "File an issue"
        assert not cleanup.goal_met_still_candidate(row)
        wt["comment"], wt["isPinned"] = "  Goal met: issue filed", True
        assert not cleanup.goal_met_still_candidate(row)
        wt["isPinned"] = False
        world.mrs[25] = _mr(25, "opened", "issue")
        assert not cleanup.goal_met_still_candidate(row)


def test_scan_marks_whitespace_goal_met_for_apply_recheck(gl_home):
    world = World()
    world.tree("/w/issue", tip="base")
    wt = {"id": "/w/issue", "repoId": "r", "path": "/w/issue", "branch": "refs/heads/issue",
          "comment": "  Goal met: issue filed"}
    row = _scan(world, [wt], raw=True)[0]
    assert row["verdict"] == "candidate" and row["goal_met"] is True


def test_post_merge_lifecycle_steps(gl_home):
    # steps after the merge: a lifecycle with `deploy` keeps a merged workspace until it's signed off
    world = World([_mr(31, "merged", "old-deploy", sha="h31")])
    world.tree("/w/old-deploy", tip="h31", merge="old-deploy")
    od = {"path": "/w/old-deploy", "branch": "refs/heads/old-deploy"}
    (cleanup.greenlight.STATE / "last.json").write_text(
        json.dumps({"rows": [{"path": "/w/old-deploy", "next": {"step": "deploy", "owner": "me", "action": "deploy: x Sign it off?"}}]})
    )
    assert cleanup.greenlight.post_merge("cbarraford/greenlight") == []
    assert _evaluate(world, od, _repo("cbarraford/greenlight")) == ("candidate", "MR !31 merged")

    (cleanup.greenlight.STATE / "lifecycles").mkdir(exist_ok=True)
    (cleanup.greenlight.STATE / "lifecycles/gizmos.md").write_text("# gizmos\n\n1. `merge` — x\n2. `deploy` — Prod runs it. Done: `signoff`\n")
    assert _evaluate(world, od, _repo("acme/gizmos")) == ("keep", "MR !31 merged, still to do: deploy")


def test_post_merge_rejects_stale_and_ambiguous_done_rows(gl_home):
    """Issue #1051: post-merge completion requires exact project, forge, merged MR and head; keep on ambiguity."""
    (cleanup.greenlight.STATE / "lifecycles").mkdir(exist_ok=True)
    (cleanup.greenlight.STATE / "lifecycles/gizmos.md").write_text(
        "# gizmos\n\n1. `merge` — x\n2. `deploy` — Prod runs it. Done: `signoff`\n"
    )
    world = World([_mr(31, "merged", "old-deploy", sha="h31")])
    world.tree("/w/old-deploy", tip="h31", merge="old-deploy")
    od = {"path": "/w/old-deploy", "branch": "refs/heads/old-deploy"}
    rp = _repo("acme/gizmos")

    def write_last(payload):
        (cleanup.greenlight.STATE / "last.json").write_text(json.dumps(payload))
        cleanup.clear_caches()

    done_row = {
        "path": "/w/old-deploy",
        "project": "acme/gizmos",
        "forge": "gitlab",
        "branch": "old-deploy",
        "mr": {"iid": 31, "state": "merged", "sha": "h31", "forge": "gitlab"},
        "next": {"step": "done", "owner": "done"},
    }

    # Exact match allows cleanup
    write_last({"rows": [done_row]})
    assert _evaluate(world, od, rp) == ("candidate", "MR !31 merged")

    # Stale !30 done row at reused path must NOT pass the lifecycle gate for !31
    stale_30 = {**done_row, "mr": {"iid": 30, "state": "merged", "sha": "h30", "forge": "gitlab"}}
    write_last({"rows": [stale_30]})
    assert _evaluate(world, od, rp) == ("keep", "MR !31 merged, still to do: deploy")

    # Mismatched or ambiguous rows must keep
    bad_payloads = [
        {"rows": [{"path": "/w/old-deploy", "next": {"step": "done", "owner": "done"}}]},  # path-only
        {"rows": [{**done_row, "project": "acme/other"}]},  # wrong project
        {"rows": [{**done_row, "forge": "github"}]},  # wrong forge
        {"rows": [{**done_row, "mr": {**done_row["mr"], "forge": "github"}}]},  # conflicting mr.forge
        {"rows": [{**done_row, "mr": {**done_row["mr"], "state": "opened"}}]},  # not merged
        {"rows": [{**done_row, "mr": {**done_row["mr"], "state": "closed"}}]},  # closed, not merged
        {"rows": [{**done_row, "mr": {**done_row["mr"], "sha": "h31-old"}}]},  # stale head sha
        {"rows": [{**done_row, "mr": {**done_row["mr"], "sha": ""}}]},  # missing head sha
        {"rows": [{**done_row, "mr": {**done_row["mr"], "iid": 30}}]},  # another MR opened from the same head
        {"rows": [{**done_row, "mr": None}]},  # no MR
        {"rows": [{**done_row, "_stale_forge": True}]},  # carried-forward stale forge row
        {"rows": [{**done_row, "local": {"state": "complete"}}]},  # local workspace row
        {"rows": [{**done_row, "rebase": {"branch": "old-deploy"}}]},  # rebase row
        {"rows": [{**done_row, "next": {"step": "deploy", "owner": "done"}}]},  # malformed next
        {"rows": [{**done_row, "next": None}]},  # non-dict next
        {"rows": [done_row, {**done_row, "path": "/w/old-deploy/", "next": {"step": "deploy", "owner": "me"}}]},  # duplicate path
        {"rows": [done_row, stale_30]},  # duplicate path with stale twin
        {"rows": None},  # malformed rows
        [],  # non-dict last.json
    ]
    for payload in bad_payloads:
        write_last(payload)
        assert _evaluate(world, od, rp) == ("keep", "MR !31 merged, still to do: deploy"), payload

    # Missing forge/mr arguments also fail closed
    assert cleanup.post_merge_left("/w/old-deploy", "acme/gizmos") == "deploy"

    # Missing head sha on live MR also fails closed
    write_last({"rows": [done_row]})
    world_no_sha = World([{**_mr(31, "merged", "old-deploy"), "sha": None}])
    world_no_sha.tree("/w/old-deploy", tip="h31", merge="old-deploy")
    assert _evaluate(world_no_sha, od, rp) == ("keep", "MR !31 merged, still to do: deploy")
    write_last({"rows": [{**done_row, "mr": {**done_row["mr"], "sha": None}}]})  # two unknown heads aren't a match
    assert _evaluate(world_no_sha, od, rp) == ("keep", "MR !31 merged, still to do: deploy")

    # A bool iid equals 1, but isn't MR !1
    world_one = World([_mr(1, "merged", "old-deploy", sha="h31")])
    world_one.tree("/w/old-deploy", tip="h31", merge="old-deploy")
    write_last({"rows": [{**done_row, "mr": {**done_row["mr"], "iid": True}}]})
    assert _evaluate(world_one, od, rp) == ("keep", "MR !1 merged, still to do: deploy")

    # Multi-step post-merge: stale row keeps all steps; exact match reports the remaining step
    (cleanup.greenlight.STATE / "lifecycles/gizmos.md").write_text(
        "# gizmos\n\n1. `merge` — x\n2. `deploy` — Prod. Done: `signoff`\n3. `smoke` — Smoke. Done: `label=smoke-ok`\n"
    )
    write_last({"rows": [{**stale_30, "next": {"step": "smoke", "owner": "agent"}}]})
    assert _evaluate(world, od, rp) == ("keep", "MR !31 merged, still to do: deploy, smoke")
    write_last({"rows": [{**done_row, "next": {"step": "smoke", "owner": "agent"}}]})
    assert _evaluate(world, od, rp) == ("keep", "MR !31 merged, still to do: smoke")

    # GitLab rebase-before-merge: matches merged MR head sha, rejects pre-rebase sha
    (cleanup.greenlight.STATE / "lifecycles/gizmos.md").write_text(
        "# gizmos\n\n1. `merge` — x\n2. `deploy` — Prod runs it. Done: `signoff`\n"
    )
    world_reb = World([_mr(31, "merged", "old-deploy", sha="h31-rebased")], versions={31: ["h31-rebased", "h31-local"]})
    world_reb.tree("/w/old-deploy", tip="h31-local", merge="old-deploy", unpushed=True)
    write_last({"rows": [{**done_row, "mr": {"iid": 31, "state": "merged", "sha": "h31-local", "forge": "gitlab"}}]})
    assert _evaluate(world_reb, od, rp) == ("keep", "MR !31 merged, still to do: deploy")
    write_last({"rows": [{**done_row, "mr": {"iid": 31, "state": "merged", "sha": "h31-rebased", "forge": "gitlab"}}]})
    assert _evaluate(world_reb, od, rp) == ("candidate", "MR !31 merged")

    # GitHub forge matching
    gh_world = _gh_world([_gh_pr(31, "MERGED", "old-deploy", head_oid="h31") | {"author": {"login": "gh-me"}}])
    gh_world.tree("/w/old-deploy", tip="h31", merge="old-deploy")
    gh_rp = _gh_repo("acme/gizmos")
    write_last({"rows": [done_row]})  # gitlab row does not unlock github PR
    assert _evaluate(gh_world, od, gh_rp) == ("keep", "MR #31 merged, still to do: deploy")
    write_last({"rows": [{**done_row, "forge": "github", "mr": {"iid": 31, "state": "merged", "sha": "h31", "forge": "github"}}]})
    assert _evaluate(gh_world, od, gh_rp) == ("candidate", "MR #31 merged")


def test_post_merge_branch_signoff_integration(gl_home):
    """Supported branch signoffs (`project@branch`) evaluated into last.json satisfy post_merge_left for the matching merged MR."""
    (cleanup.greenlight.STATE / "lifecycles").mkdir(exist_ok=True)
    (cleanup.greenlight.STATE / "lifecycles/gizmos.md").write_text(
        "# gizmos\n\n1. `merge` — x\n2. `deploy` — Prod runs it. Done: `signoff`\n"
    )
    me = cleanup.greenlight._me()
    mr31 = {
        "iid": 31,
        "state": "merged",
        "source_branch": "old-deploy",
        "sha": "h31",
        "author": {"username": me},
    }
    world = World([_mr(31, "merged", "old-deploy", sha="h31")])
    world.tree("/w/old-deploy", tip="h31", merge="old-deploy")
    od = {"path": "/w/old-deploy", "branch": "refs/heads/old-deploy"}
    rp = _repo("acme/gizmos")

    def save_evaluated(ws_row, mr_obj):
        nxt = cleanup.greenlight.evaluate(ws_row, mr_obj, None)
        row = {
            **ws_row,
            "mr": {"iid": mr_obj["iid"], "state": mr_obj["state"], "sha": mr_obj["sha"],
                   "source_branch": mr_obj["source_branch"], "forge": ws_row["forge"]},
            "next": nxt,
        }
        (cleanup.greenlight.STATE / "last.json").write_text(json.dumps({"rows": [row]}))
        cleanup.clear_caches()
        return nxt

    ws = {"path": "/w/old-deploy", "project": "acme/gizmos", "forge": "gitlab", "branch": "old-deploy", "goal": "Merge !31"}

    # Without signoff, greenlight holds at deploy and cleanup keeps it
    assert save_evaluated(ws, mr31)["step"] == "deploy"
    assert _evaluate(world, od, rp) == ("keep", "MR !31 merged, still to do: deploy")

    # Recording a branch signoff while last.json still holds stale !30 keeps !31 until !31 is evaluated
    (cleanup.greenlight.STATE / "signoffs.json").write_text(json.dumps({"acme/gizmos@old-deploy": ["deploy"]}))
    (cleanup.greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{
        **ws,
        "mr": {"iid": 30, "state": "merged", "sha": "h30", "source_branch": "old-deploy", "forge": "gitlab"},
        "next": {"step": "done", "owner": "done"},
    }]}))
    cleanup.clear_caches()
    assert _evaluate(world, od, rp) == ("keep", "MR !31 merged, still to do: deploy")

    # Once greenlight evaluates !31 with the branch signoff, cleanup accepts completion
    assert save_evaluated(ws, mr31)["owner"] == "done"
    assert _evaluate(world, od, rp) == ("candidate", "MR !31 merged")

    # Local branch signoff (when local branch name differs from MR source_branch) also works
    (cleanup.greenlight.STATE / "signoffs.json").write_text(json.dumps({"acme/gizmos@local-deploy": ["deploy"]}))
    od_local = {"path": "/w/old-deploy", "branch": "refs/heads/local-deploy"}
    ws_local = {**ws, "branch": "local-deploy"}
    assert save_evaluated(ws_local, mr31)["owner"] == "done"
    assert _evaluate(world, od_local, rp) == ("candidate", "MR !31 merged")


def test_github_review_pr_states_and_mr_numbers(gl_home):
    # GitHub: someone else's open PR I approved counts as done for my review checkout; my own stays open
    r = object.__new__(cleanup.Repo)
    r.host, r.project = "github.com", "o/r"
    prs = [
        {
            "number": 7,
            "state": "OPEN",
            "headRefOid": "h7",
            "headRefName": "mr-7",
            "author": {"login": "al"},
            "latestReviews": [{"author": {"login": "gh-me"}, "state": "APPROVED"}],
        },
        {"number": 8, "state": "OPEN", "headRefOid": "h8", "headRefName": "x", "author": {"login": "gh-me"}, "latestReviews": []},
    ]

    def fake_run(cmd, **k):
        payload = {"login": "gh-me"} if cmd[1] == "api" else next(p for p in prs if str(p["number"]) == cmd[3])
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    with mock.patch.object(cleanup, "run", side_effect=fake_run):
        assert [(m["label"], m["state"]) for m in r.mrs(None, [7, 8])] == [("#8", "open"), ("#7", "approved by me")]
    assert cleanup.mr_numbers({"comment": "Review #7: x"}, "mr-7", r) == [7]


def test_repo_init_forges_and_errors(gl_home):
    # TEST-ADD-4: Repo.__init__ SSH GitLab, HTTPS GitHub, missing origin/HEAD -> set-head, unsupported forge, git error
    def mk_run(url, head_seq=("origin/develop",), fail_fetch=False):
        heads = iter(head_seq)

        def fake_run(cmd, **_kw):
            if "get-url" in cmd:
                return subprocess.CompletedProcess(cmd, 0, url + "\n", "")
            if "fetch" in cmd:
                if fail_fetch:
                    raise RuntimeError("offline")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "symbolic-ref" in cmd:
                val = next(heads, "")
                if not val and _kw.get("check", True):
                    raise RuntimeError("no origin/HEAD")
                return subprocess.CompletedProcess(cmd, 0 if val else 1, val + "\n" if val else "", "")
            if "set-head" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        return fake_run

    with mock.patch.object(cleanup, "run", side_effect=mk_run("git" + "@gitlab.com:acme/widgets.git")):
        r = cleanup.Repo("/r")
    assert r.error is None and (r.host, r.project, r.default, r.base) == ("gitlab.com", "acme/widgets", "develop", "origin/develop")

    with mock.patch.object(cleanup, "run", side_effect=mk_run("https://github.com/octo/app.git", head_seq=("", "origin/main"))):
        r = cleanup.Repo("/r")
    assert r.error is None and (r.host, r.project, r.default) == ("github.com", "octo/app", "main")

    with mock.patch.object(cleanup, "run", side_effect=mk_run("https://bitbucket.org/a/b.git")):
        r = cleanup.Repo("/r")
    assert r.error == "unsupported forge bitbucket.org"

    with mock.patch.object(cleanup, "run", side_effect=mk_run("git" + "@gitlab.com:a/b.git", fail_fetch=True)):
        r = cleanup.Repo("/r")
    assert r.error == "offline"


def test_scan_log_and_cli_toctou_fail_closed(gl_home, tmp_path, monkeypatch, capsys):
    import stat
    import sys
    import time
    from pathlib import Path

    import pytest

    # 1. scan() + log() with 0600 permissions
    wt_dir = tmp_path / "wt1"
    wt_dir.mkdir()

    def fake_orca_scan(*args):
        if args[:2] == ("worktree", "list"):
            return {"worktrees": [
                {"id": "w-main", "repoId": "r1", "path": str(tmp_path / "main"), "isMainWorktree": True, "branch": "main"},
                {"id": "w1", "repoId": "r1", "path": str(wt_dir), "isMainWorktree": False, "branch": "refs/heads/feat-1", "displayName": "feat-1"},
                {"id": "w-unk", "repoId": "r-missing", "path": str(tmp_path / "none"), "isMainWorktree": False, "branch": "x"},
            ]}
        if args[:2] == ("terminal", "list"):
            return {"terminals": [{"worktreeId": "w-main", "lastOutputAt": time.time() * 1000}]}
        if args[:2] == ("repo", "list"):
            return {"repos": [{"id": "r1", "path": str(tmp_path / "main")}]}
        return {}

    with (
        mock.patch.object(cleanup, "orca", side_effect=fake_orca_scan),
        mock.patch.object(cleanup, "Repo", lambda path: mock.MagicMock(path=path)),
        mock.patch.object(cleanup, "git", lambda *_a, **_kw: "abc123"),
        mock.patch.object(cleanup, "evaluate", lambda w, _r, _b: ("candidate", "merged") if w["id"] == "w1" else ("keep", "main")),
    ):
        rows = cleanup.scan()
    by_id = {r["id"]: r for r in rows}
    assert by_id["w1"]["verdict"] == "candidate" and by_id["w1"]["tip"] == "abc123"
    assert by_id["w-unk"]["verdict"] == "skip" and by_id["w-unk"]["reason"] == "unknown repo"

    cleanup.log({"name": "feat-1", "path": str(wt_dir), "branch": "feat-1", "reason": "merged", "removed": True})
    assert stat.S_IMODE(cleanup.LOG.stat().st_mode) == 0o600
    logged = json.loads(cleanup.LOG.read_text().strip())
    assert logged["name"] == "feat-1" and logged["removed"] is True

    # 2. CLI scan, precheck, apply TOCTOU guards + BUG-CORE-5 git check=True fail-closed
    wt_ok = tmp_path / "wt-ok"
    wt_dirty = tmp_path / "wt-dirty"
    wt_moved = tmp_path / "wt-moved"
    wt_busy = tmp_path / "wt-busy"
    wt_giterr = tmp_path / "wt-giterr"
    for d in (wt_ok, wt_dirty, wt_moved, wt_busy, wt_giterr):
        d.mkdir()
    cleanup.fullsend.set_member(str(wt_ok), "ok", "ok", True, wid="w-ok", branch="review-source")
    members = cleanup.fullsend.load()
    members["members"][str(wt_ok)]["local"] = False  # a remote member must leave after confirmed removal too
    cleanup.fullsend._write(cleanup.fullsend.FILE, members)

    def make_rows():
        return [
            {"id": "w-ok", "ids": ["w-ok"], "name": "ok", "path": str(wt_ok), "tip": "t1", "branch": "b1", "verdict": "candidate", "reason": "merged"},
            {"id": "w-dirty", "ids": ["w-dirty"], "name": "dirty", "path": str(wt_dirty), "tip": "t2", "branch": "b2", "verdict": "candidate", "reason": "merged"},
            {"id": "w-moved", "ids": ["w-moved"], "name": "moved", "path": str(wt_moved), "tip": "t3", "branch": "b3", "verdict": "candidate", "reason": "merged"},
            {"id": "w-busy", "ids": ["w-busy"], "name": "busy", "path": str(wt_busy), "tip": "t4", "branch": "b4", "verdict": "candidate", "reason": "merged"},
            {"id": "w-giterr", "ids": ["w-giterr"], "name": "giterr", "path": str(wt_giterr), "tip": "t5", "branch": "b5", "verdict": "candidate", "reason": "merged"},
            {"id": "w-keep", "ids": ["w-keep"], "name": "keep", "path": str(tmp_path / "k"), "tip": "", "branch": "main", "verdict": "keep", "reason": "main"},
        ]

    monkeypatch.setattr(cleanup, "scan", make_rows)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "scan"])
    cleanup.main()
    out = capsys.readouterr().out
    assert "WOULD DELETE (5)" in out and "KEPT (1)" in out

    monkeypatch.setattr(sys, "argv", ["cleanup.py", "precheck"])
    with pytest.raises(SystemExit) as ex:
        cleanup.main()
    assert ex.value.code == 0
    capsys.readouterr()

    seen_checks = []

    def fake_git(path, *args, check=True):
        seen_checks.append((Path(path).name, args[0], check))
        if path == str(wt_giterr):
            if check:
                raise RuntimeError("git rev-parse failed")
            return ""
        if args[:2] == ("rev-parse", "HEAD"):
            return "t3-new" if path == str(wt_moved) else {"ok": "t1", "dirty": "t2", "busy": "t4"}.get(Path(path).name.split("-")[-1], "")
        if args[0] == "status":
            return " M file.py" if path == str(wt_dirty) else ""
        return ""

    removed_ids = []

    def fake_orca(*args):
        if args[:2] == ("terminal", "list"):
            return {"terminals": [{"worktreeId": "w-busy", "lastOutputAt": time.time() * 1000}]}
        if args[:2] == ("worktree", "rm"):
            removed_ids.append(args[-1])
            return {}
        return {}

    monkeypatch.setattr(cleanup, "git", fake_git)
    monkeypatch.setattr(cleanup, "orca", fake_orca)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--json"])
    cleanup.main()
    res = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
    assert res["w-ok"]["removed"] is True and removed_ids == ["id:w-ok"]
    assert cleanup.fullsend.member(str(wt_ok)) is None
    assert res["w-dirty"]["removed"] is False and "uncommitted" in res["w-dirty"]["error"]
    assert res["w-moved"]["removed"] is False and "HEAD changed" in res["w-moved"]["error"]
    assert res["w-busy"]["removed"] is False and "terminal became active" in res["w-busy"]["error"]
    assert res["w-giterr"]["removed"] is False and "git rev-parse failed" in res["w-giterr"]["error"]
    assert all(chk is True for _, _, chk in seen_checks)


def test_precheck_scan_error_exits_2(gl_home, monkeypatch, capsys):
    """A broken scan makes precheck fail rather than report no work."""
    import sys

    import pytest

    monkeypatch.setattr(cleanup, "scan", mock.Mock(side_effect=ConnectionError("connection refused")))
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "precheck"])

    with pytest.raises(SystemExit) as ex:
        cleanup.main()

    assert ex.value.code == 2
    assert capsys.readouterr().err == "scan failed: connection refused\n"


def test_member_write_failure_does_not_relabel_removed_worktree(gl_home, tmp_path, monkeypatch, capsys):
    import sys

    wt = tmp_path / "done"
    wt.mkdir()
    row = {"id": "wt-id", "ids": ["wt-id"], "name": "done", "path": str(wt), "tip": "tip", "branch": "b",
           "verdict": "candidate", "reason": "MR #1 merged"}
    removed = []
    monkeypatch.setattr(cleanup, "scan", lambda: [row])
    monkeypatch.setattr(cleanup, "git", lambda _path, *args, **kw: "tip" if args[0] == "rev-parse" else "")
    monkeypatch.setattr(cleanup, "still_busy", lambda _row: False)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **kw: None)
    monkeypatch.setattr(cleanup.fullsend, "member", lambda *a, **kw: {"id": "wt-id"})
    monkeypatch.setattr(cleanup.fullsend, "remove_if_same", mock.Mock(side_effect=OSError("membership write failed")))
    monkeypatch.setattr(cleanup, "orca", lambda *args: removed.append(args) or {})
    monkeypatch.setattr(cleanup, "ask_chief", lambda _rows: None)
    monkeypatch.setattr(cleanup, "_reap_open_sessions", list)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--json"])
    cleanup.main()
    result = json.loads(capsys.readouterr().out)[0]
    assert result["removed"] is True and "membership write failed" in result["member_error"]
    assert removed == [("worktree", "rm", "--worktree", "id:wt-id")]


def test_merged_removal_logs_the_forge_merge_time(gl_home, tmp_path, monkeypatch, capsys):
    """The outcome ledger (decisions.py) credits a merge cleanup removed only by when the forge says it merged."""
    import sys

    rows = []
    for name, merged_at in (("done", 1_800_000_000_000), ("stale", None)):
        wt = tmp_path / name
        wt.mkdir()
        rows.append({"id": f"{name}-id", "ids": [f"{name}-id"], "name": name, "path": str(wt), "tip": "tip", "branch": "b",
                     "verdict": "candidate", "reason": "MR #1 merged" if merged_at else "stale: no MR", "merged_at": merged_at})
    monkeypatch.setattr(cleanup, "scan", lambda: rows)
    monkeypatch.setattr(cleanup, "git", lambda _path, *args, **kw: "tip" if args[0] == "rev-parse" else "")
    monkeypatch.setattr(cleanup, "still_busy", lambda _row: False)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **kw: None)
    monkeypatch.setattr(cleanup, "orca", lambda *args: {})
    monkeypatch.setattr(cleanup, "ask_chief", lambda _rows: None)
    monkeypatch.setattr(cleanup, "_reap_open_sessions", list)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--json"])
    cleanup.main()
    capsys.readouterr()
    logged = {e["name"]: e for e in map(json.loads, cleanup.LOG.read_text().splitlines())}
    assert logged["done"]["merged_at"] == 1_800_000_000_000 and logged["done"]["removed"] is True
    assert "merged_at" not in logged["stale"]


@pytest.mark.parametrize("saved", [True, False])
def test_removing_a_merged_workspace_drops_its_verify_receipt(gl_home, tmp_path, monkeypatch, capsys, saved):
    import sys

    if not saved:  # the disk is full: the receipt is the only proof left, so it stays
        monkeypatch.setattr(cleanup.greenlight, "merged_save", mock.Mock(side_effect=OSError("disk full")))

    state = cleanup.greenlight.STATE
    state.mkdir(parents=True, exist_ok=True)
    (state / "verify.json").write_text(json.dumps({"octo/app#7": {"verdict": "pass"}, "octo/app#8": {"verdict": "fail"}}))
    (state / "last.json").write_text(json.dumps({"rows": [{"name": "done", "path": "/w/done", "project": "octo/app", "goal": "Ship it", "mr": {
        "iid": 7, "state": "opened", "title": "Ship it", "web_url": "https://x/7"}}]}))  # scanned before it merged
    rows = []
    for name, key in (("done", "octo/app#7"), ("closed", None)):
        (tmp_path / name).mkdir()
        rows.append({"id": name, "ids": [name], "name": name, "path": str(tmp_path / name), "tip": "tip", "branch": "b",
                     "verdict": "candidate", "reason": "MR #7 merged" if key else "MR #8 closed", "verify_key": key, "merged_at": 1_796_947_200_000 if key else None, "repo": "app"})
    monkeypatch.setattr(cleanup, "scan", lambda: rows)
    monkeypatch.setattr(cleanup, "git", lambda _path, *args, **kw: "tip" if args[0] == "rev-parse" else "")
    monkeypatch.setattr(cleanup, "still_busy", lambda _row: False)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **kw: None)
    monkeypatch.setattr(cleanup.fullsend, "member", lambda *a, **kw: None)
    monkeypatch.setattr(cleanup.fullsend, "remove_if_same", lambda *a, **kw: None)
    monkeypatch.setattr(cleanup, "orca", lambda *args: {})
    monkeypatch.setattr(cleanup, "ask_chief", lambda _rows: None)
    monkeypatch.setattr(cleanup, "_reap_open_sessions", list)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--json"])
    cleanup.main()
    assert all(r["removed"] for r in json.loads(capsys.readouterr().out))
    if not saved:
        assert "octo/app#7" in json.loads((state / "verify.json").read_text())
        return
    assert json.loads((state / "verify.json").read_text()) == {"octo/app#8": {"verdict": "fail"}}  # a closed MR's stays
    kept = cleanup.greenlight.merged_rows()  # Runway still lists the merge, with its link and what was proved
    assert [(r["name"], r["repo"], r["mr"]["web_url"], r["mr"]["state"], r["mr"]["merged_at"], r["mr"]["verify"]["verdict"]) for r in kept] == [
        ("done", "app", "https://x/7", "merged", "2026-12-11T00:00:00Z", "pass")]


def test_a_verified_change_the_last_scan_missed_keeps_its_proof(gl_home):
    gl = cleanup.greenlight
    gl.STATE.mkdir(parents=True, exist_ok=True)
    (gl.STATE / "merged.json").unlink(missing_ok=True)
    (gl.STATE / "last.json").write_text(json.dumps({"rows": []}))
    mr = {"iid": 7, "ref": "#7", "forge": "github", "sha": "a" * 40, "title": "Ship it", "web_url": "https://x/7"}
    (gl.STATE / "verify.json").write_text(json.dumps({"octo/app#7": {"verdict": "pass", "sha": "a" * 40}}))
    known = {"name": "done", "path": "/w/done", "mr": mr}
    seen = lambda: [(r["name"], r["mr"]["ref"], r["mr"]["web_url"], r["mr"]["title"], r["mr"]["verify"]["phase"]) for r in gl.merged_rows()]
    assert gl.merged_save("octo/app", "7", 1_796_947_200_000, "app", known=known)
    assert seen() == [("done", "#7", "https://x/7", "Ship it", "pass")]
    # the forge's commit decides what the try-out covered, not the last scan's
    scanned = {"project": "octo/app", "mr": {**mr, "pipeline": "success", "approvals": 1}}
    (gl.STATE / "last.json").write_text(json.dumps({"rows": [{**scanned, "name": "twin", "path": "/w/twin"}, {**scanned, "name": "done", "path": "/w/done"}]}))
    assert gl.merged_save("octo/app", "7", None, "app", known=known) and seen()[0][-1] == "pass" and gl.merged_rows()[0]["mr"]["pipeline"] == "success"
    assert gl.merged_save("octo/app", "7", None, "app", known={**known, "mr": {**mr, "sha": "b" * 40}}) and seen()[0][-1] == "verify"
    assert seen()[0][0] == "done" and not {"pipeline", "approvals"} & gl.merged_rows()[0]["mr"].keys()  # nor what its checks covered
    (gl.STATE / "last.json").write_text(json.dumps({"rows": []}))
    assert not gl.merged_save("octo/app", "8", None, "app", known=known)  # never verified: it may be someone else's, reviewed here


def test_rescan_apply_backs_off_from_a_tick_and_holds_its_lock(gl_home, tmp_path, monkeypatch, capsys):
    """The app's refresh runs `cleanup.py apply --rescan`: never while a tick holds orchestrate.lock (real flock), and a tick
    can't start mid-delete; the TOCTOU re-checks still run before the removal."""
    import fcntl
    import sys

    import pytest

    assert gl_home == cleanup.greenlight.STATE
    wt = tmp_path / "wt"
    wt.mkdir()
    removed, tick_blocked = [], []

    def tick_can_lock():
        with open(gl_home / "orchestrate.lock", "w") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                return False

    def fake_orca(*args):
        if args[:2] == ("worktree", "rm"):
            tick_blocked.append(not tick_can_lock())
            removed.append(args[-1])
        return {}

    import intake

    checked, order = [], []
    monkeypatch.setattr(intake, "sync", lambda: order.append("intake_sync"))
    monkeypatch.setattr(cleanup, "scan", lambda: order.append("scan") or [
        {"id": "w1", "ids": ["w1"], "name": "done", "path": str(wt), "tip": "t1", "branch": "b", "verdict": "candidate",
         "reason": "MR !1 merged"}])
    monkeypatch.setattr(cleanup, "git", lambda path, *a, check=True: checked.append(a[0]) or ("t1" if a[0] == "rev-parse" else ""))
    monkeypatch.setattr(cleanup, "orca", fake_orca)
    monkeypatch.setattr(cleanup, "still_busy", lambda r: False)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **kw: False)
    monkeypatch.setattr(cleanup, "ask_chief", lambda rows: None)
    monkeypatch.setattr(cleanup, "_reap_open_sessions", list)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--rescan"])

    with open(gl_home / "orchestrate.lock", "w") as tick:  # a tick is running
        fcntl.flock(tick, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cleanup.main()
    assert "tick is running" in capsys.readouterr().out
    assert removed == [] and checked == [] and order == []
    assert not (gl_home / "cleanup.lock").exists()  # untouched: its mtime would mute micro-tick cleanup (cleanup_ran_lately)

    cleanup.main()  # no tick: the candidate goes, with orchestrate.lock held throughout
    assert removed == ["id:w1"] and tick_blocked == [True]
    assert order == ["intake_sync", "scan"]  # the tick's order: the ticket hears about the merge before the workspace goes
    assert checked == ["rev-parse", "status"] and "DELETED (1)" in capsys.readouterr().out
    assert tick_can_lock()  # released once it's done

    monkeypatch.setattr(sys, "argv", ["cleanup.py", "scan", "--rescan"])
    with pytest.raises(SystemExit) as ex:
        cleanup.main()
    assert ex.value.code == 2


# ---- squash/rebase merges, idle prompts after a merge, the Chief question (real git where it matters)


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _squashed_world(tmp_path, monkeypatch, conflict=False, body=False):
    """origin/main with a branch's one commit squash-merged as "Add b (#7)" and the branch deleted on the remote: the
    checkout's tip is in no remote and no MR head. body: the squash lists "* add b", as GitHub writes it. conflict: main
    then rewrote the file, so merge-tree conflicts and nothing proves the tip landed."""
    for k, v in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}.items():
        monkeypatch.setenv(k, v)
    origin, wt, other = tmp_path / "origin.git", tmp_path / "wt", tmp_path / "other"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(wt)], check=True, capture_output=True)
    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", "."), _git(wt, "commit", "-qm", "init"), _git(wt, "push", "-q", "origin", "HEAD:main")
    _git(wt, "switch", "-qc", "feat")
    (wt / "b.txt").write_text("b\n")
    _git(wt, "add", "."), _git(wt, "commit", "-qm", "add b"), _git(wt, "push", "-q", "origin", "feat")
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, capture_output=True)
    (other / "b.txt").write_text("b\n")
    _git(other, "add", "."), _git(other, "commit", "-qm", "Add b (#7)", *(["-m", "* add b"] if conflict or body else []))
    if conflict:  # main moved on over the same file
        (other / "b.txt").write_text("b, reworded\n")
        _git(other, "commit", "-qam", "reword b")
    _git(other, "push", "-q", "origin", "HEAD:main", ":feat")
    _git(wt, "fetch", "-q", "--prune", "origin")
    _git(wt, "remote", "set-head", "origin", "main")
    rp = _repo("octo/app")
    rp.host, rp.base, rp.default = "github.com", "origin/main", "main"
    pr = {"label": "#7", "iid": 7, "state": "merged", "sha": "f" * 40, "merged_at": cleanup.NOW_MS - 3.6e6, "target": "main"}
    monkeypatch.setattr(rp, "mrs", lambda *a: [pr], raising=False)
    monkeypatch.setattr(rp, "pushed_heads", lambda iid: [], raising=False)
    return wt, rp


def test_cleanup_keeps_the_forges_own_facts_of_what_merged(gl_home, tmp_path, monkeypatch, capsys):
    """From the scan to the saved row: the last scan saw an older commit, still open, and the try-out was of that one."""
    import sys

    wt, rp = _squashed_world(tmp_path, monkeypatch)
    pr = {**rp.mrs()[0], "title": "Add b", "web_url": "https://x/7"}
    monkeypatch.setattr(rp, "mrs", lambda *a: [pr], raising=False)
    rp.error = None
    tree = {"id": str(wt), "path": str(wt), "repoId": "r", "repo": "app", "branch": "refs/heads/feat", "displayName": "feat", "isMainWorktree": False}
    main = {"id": "m", "path": str(tmp_path / "other"), "repoId": "r", "repo": "app", "isMainWorktree": True}
    removed = []
    monkeypatch.setattr(cleanup, "orca", lambda *a: {"worktrees": [main, tree]} if a[1] == "list" else removed.append(a))
    monkeypatch.setattr(cleanup, "Repo", lambda path: rp)
    monkeypatch.setattr(cleanup, "_prefetch", lambda *a: None)
    monkeypatch.setattr(cleanup, "busy_terminals", lambda: (set(), set()))
    monkeypatch.setattr(cleanup, "still_busy", lambda _row: False)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **kw: None)
    monkeypatch.setattr(cleanup, "ask_chief", lambda _rows: None)
    monkeypatch.setattr(cleanup, "_reap_open_sessions", list)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--json"])
    state = cleanup.greenlight.STATE
    state.mkdir(parents=True, exist_ok=True)
    (state / "merged.json").unlink(missing_ok=True)
    (state / "verify.json").write_text(json.dumps({"octo/app#7": {"verdict": "pass", "sha": "a" * 40}}))
    (state / "last.json").write_text(json.dumps({"rows": [{"name": "feat", "path": str(wt), "project": "octo/app", "mr": {
        "iid": 7, "sha": "a" * 40, "state": "opened", "pipeline": "success"}}]}))
    cleanup.main()
    assert removed, capsys.readouterr().out
    row = cleanup.greenlight.merged_rows()[0]
    assert (row["repo"], row["mr"]["title"], row["mr"]["web_url"], row["mr"]["ref"], row["mr"]["verify"]["phase"]) == ("app", "Add b", "https://x/7", "#7", "verify")
    assert "pipeline" not in row["mr"]


def test_squash_merged_workspace_is_a_candidate(gl_home, tmp_path, monkeypatch):
    wt, rp = _squashed_world(tmp_path, monkeypatch)
    w = {"id": str(wt), "path": str(wt), "branch": "refs/heads/feat"}
    assert _git(wt, "rev-list", "HEAD", "--not", "--remotes")  # the old check's "not on any remote"
    assert cleanup.evaluate(w, rp, set()) == ("candidate", "MR #7 merged")  # merge-tree: tree equals origin/main's
    assert (w["merged_mr"]["ref"], w["merged_mr"]["iid"], w["merged_mr"]["forge"]) == ("#7", 7, rp.forge) and w["merged_mr"]["sha"]  # what Runway keeps of it
    assert w["verify_key"] == "octo/app#7"  # the receipt apply drops with it

    wt2, rp2 = _squashed_world(tmp_path / "c", monkeypatch, conflict=True)  # landed, but merge-tree can't show it: a human
    assert cleanup.evaluate({**w, "id": str(wt2), "path": str(wt2)}, rp2, set())[0] == "skip"


def test_real_unpushed_commit_after_a_squash_stays_skipped(gl_home, tmp_path, monkeypatch):
    wt, rp = _squashed_world(tmp_path, monkeypatch, body=True)
    w = {"id": str(wt), "path": str(wt), "branch": "refs/heads/feat"}
    (wt / "c.txt").write_text("work nobody has\n")
    _git(wt, "add", "."), _git(wt, "commit", "-qm", "more work")
    assert cleanup.evaluate(w, rp, set()) == ("skip", "MR #7 merged, but local commits aren't in the MR head or any remote")
    _git(wt, "reset", "-q", "--hard", "HEAD~1")
    (wt / "c.txt").write_text("work nobody has\n")
    _git(wt, "add", "."), _git(wt, "commit", "-q", "--amend", "--no-edit")  # the squashed commit's subject, more content
    assert cleanup.evaluate(w, rp, set())[0] == "skip"  # a clean merge that changes the tree: subjects aren't asked

    wt2, rp2 = _squashed_world(tmp_path / "c", monkeypatch, conflict=True)
    (wt2 / "c.txt").write_text("work nobody has\n")
    _git(wt2, "add", "."), _git(wt2, "commit", "-qm", "add b")  # a subject the squash body lists never clears new work
    assert cleanup.evaluate({**w, "id": str(wt2), "path": str(wt2)}, rp2, set())[0] == "skip"


def test_last_turn_is_the_newest_transcript_write(gl_home, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    ws = str(tmp_path / "ws")
    assert cleanup.last_turn_ms(ws) is None  # no session ever ran there
    proj = tmp_path / ".claude/projects" / ws.replace("/", "-").replace(".", "-").replace("_", "-")
    (proj / "s1/subagents").mkdir(parents=True)
    (proj / "s1.jsonl").write_text("{}\n")
    (proj / "s1/subagents/a.jsonl").write_text("{}\n")
    os.utime(proj / "s1.jsonl", (1000, 1000))
    os.utime(proj / "s1/subagents/a.jsonl", (2000, 2000))
    assert cleanup.last_turn_ms(ws) == 2000 * 1000  # a subagent still writing counts
    os.utime(proj / "s1.jsonl", (3000, 3000))
    assert cleanup.last_turn_ms(ws) == 3000 * 1000


def _iso(secs):
    return datetime.datetime.fromtimestamp(secs, datetime.UTC).isoformat().replace("+00:00", "Z")


def test_last_turn_ignores_untimed_metadata(gl_home, tmp_path, monkeypatch):
    # reopening a session appends untimed metadata, which moves the mtime: the turn is the newest entry timestamp
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    ws = str(tmp_path / "ws")
    proj = tmp_path / ".claude/projects" / ws.replace("/", "-").replace(".", "-").replace("_", "-")
    proj.mkdir(parents=True)
    lines = [{"type": "user", "timestamp": _iso(5000), "message": {"content": '{"timestamp": "2099-01-01T00:00:00Z"}'}},
             {"type": "assistant", "timestamp": _iso(4000),  # a nested, unescaped one (a tool input, a snapshot) isn't the turn
              "message": {"content": [{"type": "tool_use", "input": {"timestamp": "2099-01-01T00:00:00Z"}}]}},
             {"type": "file-history-snapshot", "snapshot": {"timestamp": "2099-01-01T00:00:00Z"}},
             {"type": "last-prompt"}, {"type": "session-owner"}]
    (proj / "s1.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    os.utime(proj / "s1.jsonl", (9000, 9000))
    assert cleanup.last_turn_ms(ws) == 5000 * 1000  # not the mtime, nor a timestamp quoted inside a message


def test_last_turn_reads_every_transcript_shape(gl_home, tmp_path, monkeypatch):
    # #423 review: Workflow agents sit a level deeper, agy stamps `created_at`, a raw U+2028 splits no line, nesting can't crash
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    ws = str(tmp_path / "ws")
    proj = tmp_path / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", ws)
    (proj / "s1/subagents/workflows/wf_1").mkdir(parents=True)
    main = [{"type": "user", "timestamp": _iso(5000), "message": {"content": "pasted\u2028text"}}, {"type": "data-flow-records"}]
    (proj / "s1.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in main) + "[" * 100_000 + "\n")
    assert "\u2028" in (proj / "s1.jsonl").read_text()  # raw, as Node writes it
    assert cleanup.last_turn_ms(ws) == 5000 * 1000  # the raw separator didn't cut the line; the deep one didn't crash
    (proj / "s1/subagents/workflows/wf_1/agent-a.jsonl").write_text(json.dumps({"timestamp": _iso(6000)}) + "\n")
    assert cleanup.last_turn_ms(ws) == 6000 * 1000  # a Workflow agent still working: the parent waits untimed
    agy = tmp_path / "agy.jsonl"
    agy.write_text(json.dumps({"created_at": _iso(7000), "role": "user"}) + "\n" + json.dumps({"role": "meta"}) + "\n")
    os.utime(agy, (9000, 9000))
    assert cleanup._turn_ms(agy) == 7000 * 1000  # agy's own stamp, not the mtime


def test_last_turn_reads_subagents_of_a_long_path(gl_home, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    # the folder Claude Code 2.1.358 made for this path
    ws = "/private/tmp/gl-folder-name/" + "fix-\U0001f680" * 18 + "/" + "b" * 90
    proj = tmp_path / ".claude/projects" / ("-private-tmp-gl-folder-name-" + "fix---" * 18 + "-" + "b" * 63 + "-j8yoxd")
    (proj / "s1/subagents").mkdir(parents=True)
    (proj / "s1.jsonl").write_text(json.dumps({"type": "user", "timestamp": _iso(5000)}) + "\n")
    assert cleanup.last_turn_ms(ws) == 5000 * 1000
    (proj / "s1/subagents/agent-a.jsonl").write_text(json.dumps({"timestamp": _iso(6000)}) + "\n")
    assert cleanup.last_turn_ms(ws) == 6000 * 1000


def test_idle_since_reads_signed_head_moves(gl_home, tmp_path, monkeypatch):
    # log.showSignature prints "No signature" on stdout ahead of the reflog selector for a signed commit
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    key, cfg = tmp_path / "key", tmp_path / "gitconfig"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    cfg.write_text(f"[gpg]\n\tformat = ssh\n[user]\n\tsigningkey = {key}\n[log]\n\tshowSignature = true\n")
    for k, v in {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "", "GIT_COMMITTER_DATE": "@1000 +0000"}.items():
        monkeypatch.setenv(k, v)
    ws = tmp_path / "ws"
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    _git(ws, "commit", "-q", "-S", "--allow-empty", "-m", "signed")
    assert cleanup.idle_since_ms({"path": str(ws)}) == 1000 * 1000


def test_idle_since_reads_head_moves_and_turns(gl_home, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    for k, v in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "", "GIT_COMMITTER_DATE": "@1000 +0000"}.items():
        monkeypatch.setenv(k, v)
    ws = tmp_path / "ws"
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    _git(ws, "commit", "-q", "--allow-empty", "-m", "x")
    assert cleanup.idle_since_ms({"path": str(ws), "lastActivityAt": 7}) == 7  # Orca's own signal wins
    assert cleanup.idle_since_ms({"path": str(ws)}) == 1000 * 1000  # native: the HEAD reflog
    proj = tmp_path / ".claude/projects" / str(ws).replace("/", "-").replace(".", "-").replace("_", "-")
    proj.mkdir(parents=True)
    (proj / "s.jsonl").write_text(json.dumps({"type": "user", "timestamp": _iso(5000)}) + "\n")
    assert cleanup.idle_since_ms({"path": str(ws)}) == 5000 * 1000  # a later agent turn
    assert cleanup.idle_since_ms({"path": str(tmp_path / "gone")}) == cleanup.NOW_MS  # nothing readable: keep


def test_idle_since_fresh_worktree_off_old_commit(gl_home, tmp_path, monkeypatch):
    # a worktree made now off a days-old main: its HEAD moved now (the reflog entry), though the commit is old (%ct)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    for k, v in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": ""}.items():
        monkeypatch.setenv(k, v)
    old = int(cleanup.NOW_MS / 1000) - 72 * 3600
    main, ws = tmp_path / "main", tmp_path / "ws"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{old} +0000")
    _git(main, "commit", "-q", "--allow-empty", "-m", "old main")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    _git(main, "worktree", "add", "-q", "-b", "fresh", str(ws), "main")
    assert _git(ws, "log", "-1", "--format=%ct") == str(old)  # the commit is 72h old
    idle_h = (cleanup.NOW_MS - cleanup.idle_since_ms({"path": str(ws)})) / 3.6e6
    assert idle_h < 1 < cleanup.FRESH_HOURS  # but the workspace was made just now: fresh, kept
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{old + 3600} +0000")
    _git(ws, "reset", "-q", "--hard", "main")  # a HEAD move an hour after the commit, 71h ago: that's its idle time
    assert cleanup.idle_since_ms({"path": str(ws)}) == (old + 3600) * 1000


def test_no_mr_merged_branch_waits_for_idle(gl_home, monkeypatch):
    # the native engine lists no lastActivityAt: an untouched, merged, never-pushed branch is deleted after FRESH_HOURS
    world = World()
    world.tree("/nl/done", tip="base")
    wt = {"path": "/nl/done", "branch": "refs/heads/done"}
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **k: None)
    monkeypatch.setattr(cleanup, "idle_since_ms", lambda w: cleanup.NOW_MS - 3.6e6)
    assert _evaluate(world, wt) == ("keep", "no MR/PR, tip in origin/develop but never pushed and idle only 1h (fresh branch?)")
    monkeypatch.setattr(cleanup, "idle_since_ms", lambda w: cleanup.NOW_MS - (cleanup.FRESH_HOURS + 1) * 3.6e6)
    assert _evaluate(world, wt) == ("candidate", "no MR/PR, branch merged into origin/develop")


def test_idle_prompt_after_merge_is_not_activity(gl_home, monkeypatch):
    merged_ms = cleanup.NOW_MS - 7.2e6  # two hours ago
    merged = datetime.datetime.fromtimestamp(merged_ms / 1000, datetime.UTC).isoformat()
    assert abs(cleanup._ms(merged) - merged_ms) < 1 and cleanup._ms("2026-12-02T10:00:00Z") and cleanup._ms(None) is None
    world = World([{**_mr(308, "merged", "fix/x", sha="t308"), "merged_at": merged}])
    world.tree("/w/x", tip="t308", merge="fix/x")
    # what the engine reported for such a pane: "working" (a leftover "1 agent" row), output in the last minute
    agent = {"state": "working", "agentType": "claude", "updatedAt": cleanup.NOW_MS, "stateStartedAt": merged_ms - 7.2e6}
    w = {"id": "/w/x", "path": "/w/x", "branch": "refs/heads/fix/x", "agents": [agent]}
    turn = {"at": merged_ms - 6e5}  # its last turn: ten minutes before the merge
    monkeypatch.setattr(cleanup, "last_turn_ms", lambda path: turn["at"])
    assert _evaluate(world, w, busy=["/w/x"]) == ("candidate", "MR !308 merged")
    turn["at"] = merged_ms + 6e5  # a turn since the merge, still going: mid-turn, kept
    assert _evaluate(world, w, busy=["/w/x"]) == ("skip", f"MR !308 merged, but a terminal was active in the last {cleanup.ACTIVE_MINUTES}m")
    turn["at"] = None  # no transcript to read: the terminal rule stands
    assert _evaluate(world, w, busy=["/w/x"])[0] == "skip"
    just = datetime.datetime.fromtimestamp((cleanup.NOW_MS - 1.8e5) / 1000, datetime.UTC).isoformat()  # merged 3 min ago
    world_now = World([{**_mr(308, "merged", "fix/x", sha="t308"), "merged_at": just}])
    world_now.tree("/w/x", tip="t308", merge="fix/x")
    turn["at"] = cleanup.NOW_MS - 3e5  # a turn begun before that merge, last written 5 min ago (a long tool call): mid-turn
    assert _evaluate(world_now, w, busy=["/w/x"])[0] == "skip"
    turn["at"] = merged_ms - 6e5
    assert _evaluate(world, {**w, "agents": []}, busy=["/w/x"])[0] == "skip"  # no agent: the terminal rule
    assert _evaluate(world, {**w, "shell_busy": True}, busy=["/w/x"])[0] == "skip"  # a shell beside it printing: still activity
    gemini = {**agent, "agentType": "gemini"}  # no session last_turn_ms can read: a stale Claude transcript can't clear it
    assert _evaluate(world, {**w, "agents": [agent, gemini]}, busy=["/w/x"])[0] == "skip"

    # apply's re-check reads the live agents by the same rule
    r = {"id": "/w/x", "ids": ["/w/x"], "path": "/w/x", "merged_at": merged_ms}
    live = {("terminal", "list"): {"terminals": [{"worktreeId": "/w/x", "lastOutputAt": time.time() * 1000, "agentIdentity": "claude"}]},
            ("worktree", "list"): {"worktrees": [w]}}
    monkeypatch.setattr(cleanup, "orca", lambda *a: live[a[:2]])
    assert cleanup.still_busy(r) is False
    assert cleanup.still_busy({**r, "merged_at": None}) is True
    live[("terminal", "list")]["terminals"].append({"worktreeId": "/w/x", "lastOutputAt": time.time() * 1000})  # a shell
    assert cleanup.still_busy(r) is True


def test_scan_row_carries_merged_at_to_apply_recheck(gl_home, monkeypatch):
    # evaluate() sees a copy of the worktree (scan adds shell_busy): the row must still carry the merge time it found,
    # or apply's still_busy() loses the after-merge rule and refuses what the scan called a candidate
    merged_ms = cleanup.NOW_MS - 7.2e6
    merged = datetime.datetime.fromtimestamp(merged_ms / 1000, datetime.UTC).isoformat()
    world = World([{**_mr(308, "merged", "fix/x", sha="t308"), "merged_at": merged}])
    world.tree("/w/x", tip="t308", merge="fix/x")
    agent = {"state": "working", "agentType": "claude", "updatedAt": cleanup.NOW_MS}
    w = {"id": "/w/x", "repoId": "r", "path": "/w/x", "branch": "refs/heads/fix/x", "agents": [agent]}
    monkeypatch.setattr(cleanup, "last_turn_ms", lambda path: merged_ms - 6e5)  # its last turn: before the merge
    live = {("worktree", "list"): {"worktrees": [w]}, ("repo", "list"): {"repos": [{"id": "r", "path": "/r"}]},
            ("terminal", "list"): {"terminals": [{"worktreeId": "/w/x", "lastOutputAt": time.time() * 1000, "agentIdentity": "claude"}]}}
    monkeypatch.setattr(cleanup, "orca", lambda *a: live[a[:2]])
    with (mock.patch.object(cleanup, "Repo", return_value=_repo()), mock.patch.object(cleanup, "run", side_effect=world.run),
          mock.patch.object(cleanup.os.path, "isdir", return_value=True)):
        [row] = cleanup.scan()
    assert (row["verdict"], row["reason"]) == ("candidate", "MR !308 merged")
    assert abs(row["merged_at"] - merged_ms) < 1, row
    assert cleanup.still_busy(row) is False


def test_idle_redrawing_agent_on_non_merged_finished_workspaces(gl_home, monkeypatch):
    # Idle TUI keepalives (e.g. agy emitting bracketed-paste re-arm every ~2s) keep lastOutputAt fresh
    # even hours after the agent's last turn. Finished workspaces without merged_at (approved reviews,
    # closed MRs, no-MR merged branches) must still clear when every agent is done and idle past ACTIVE_MINUTES.
    now_ms = cleanup.NOW_MS
    old_turn = now_ms - 4 * 3600_000
    idle_agy = {"state": "done", "agentType": "agy", "updatedAt": now_ms, "stateStartedAt": now_ms}
    world = World(
        [_mr(1766, "opened", "bob/fix", sha="h1766", author="bob"),
         _mr(1767, "closed", "me/abandoned", sha="h1767")],
        approvals={1766: [cleanup.ME]},
    )
    world.tree("/w/review-1766", tip="h1766")
    world.tree("/w/closed-1767", tip="h1767", merge="me/abandoned")
    world.tree("/w/nomr-merged", tip="base", merge="nomr-merged")

    turn = {"at": old_turn}
    monkeypatch.setattr(cleanup, "last_turn_ms", lambda path: turn["at"])
    rev = {"path": "/w/review-1766", "comment": "Review !1766: x", "agents": [idle_agy]}
    closed = {"path": "/w/closed-1767", "branch": "refs/heads/me/abandoned", "agents": [idle_agy]}
    nomr = {"path": "/w/nomr-merged", "branch": "refs/heads/nomr-merged", "agents": [idle_agy]}
    assert _evaluate(world, rev, busy=["/w/review-1766"]) == ("candidate", "MR !1766 approved by me")
    assert _evaluate(world, closed, busy=["/w/closed-1767"]) == ("candidate", "MR !1767 closed")
    assert _evaluate(world, nomr, busy=["/w/nomr-merged"]) == ("candidate", "no MR/PR, branch merged into origin/develop")

    # Safety guards fail closed without merged_at: working, waiting, recent transcript, no transcript, busy shell, unknown agent
    assert _evaluate(world, {**rev, "agents": [{**idle_agy, "state": "working"}]}, busy=["/w/review-1766"])[0] == "skip"
    assert _evaluate(world, {**rev, "agents": [{**idle_agy, "state": "waiting"}]}, busy=["/w/review-1766"])[0] == "skip"
    assert _evaluate(world, {**rev, "shell_busy": True}, busy=["/w/review-1766"])[0] == "skip"
    assert _evaluate(world, {**rev, "agents": [idle_agy, {**idle_agy, "agentType": "gemini"}]}, busy=["/w/review-1766"])[0] == "skip"
    turn["at"] = now_ms - 5 * 60_000  # recent transcript write: mid-turn
    assert _evaluate(world, rev, busy=["/w/review-1766"])[0] == "skip"
    turn["at"] = None  # no transcript found: fail closed
    assert _evaluate(world, rev, busy=["/w/review-1766"])[0] == "skip"

    # apply's TOCTOU still_busy() applies the same rule when merged_at is None
    turn["at"] = old_turn
    row = {"id": "/w/review-1766", "ids": ["/w/review-1766"], "path": "/w/review-1766", "merged_at": None}
    live = {
        ("terminal", "list"): {"terminals": [{"worktreeId": "/w/review-1766", "lastOutputAt": time.time() * 1000, "agentIdentity": "agy"}]},
        ("worktree", "list"): {"worktrees": [{"id": "/w/review-1766", "path": "/w/review-1766", "agents": [idle_agy]}]},
    }
    monkeypatch.setattr(cleanup, "orca", lambda *a: live[a[:2]])
    assert cleanup.still_busy(row) is False
    live[("worktree", "list")]["worktrees"][0]["agents"] = [{**idle_agy, "state": "working"}]
    assert cleanup.still_busy(row) is True
    live[("worktree", "list")]["worktrees"][0]["agents"] = [{**idle_agy, "state": "waiting", "asking": {"text": "Allow?"}}]
    assert cleanup.still_busy({**row, "merged_at": now_ms - 7.2e6}) is True  # prompt appeared before apply


def test_unsent_draft_at_an_idle_prompt_keeps_the_workspace(gl_home, monkeypatch):
    # removing a worktree kills its panes: text typed at an idle agent's prompt but not sent keeps it while not merged.
    # The screens go through the native backend's real `terminal read` and ade_common.draft().
    import ade
    import ade_basement

    now_ms = cleanup.NOW_MS
    world = World([_mr(1766, "opened", "bob/fix", sha="h1766", author="bob")], approvals={1766: [cleanup.ME]})
    world.tree("/w/review-1766", tip="h1766")
    monkeypatch.setattr(cleanup, "last_turn_ms", lambda path: now_ms - 4 * 3600_000)
    screens = {"%7": "Done. Updated tests.\n" + "─" * 60 + "\n❯ \n" + "─" * 60}

    def tmux(*a):
        if a[0] != "capture-pane":
            raise AssertionError(a)
        if a[4] not in screens:
            raise RuntimeError("tmux capture-pane: can't find pane")
        return screens[a[4]]

    monkeypatch.setattr(ade_basement, "tmux", tmux)
    live = {}
    monkeypatch.setattr(cleanup, "orca", lambda *a: ade.call(*a) if a[:2] == ("terminal", "read") else live[a[:2]])
    agent = {"state": "done", "agentType": "claude", "handle": "%7", "updatedAt": now_ms}
    rev = {"path": "/w/review-1766", "comment": "Review !1766: x", "agents": [agent]}
    assert _evaluate(world, rev, busy=["/w/review-1766"]) == ("candidate", "MR !1766 approved by me")

    held = ("skip", "MR !1766 approved by me, but its agent holds text you haven't sent")
    screens["%7"] = "Done. Updated tests.\n" + "─" * 60 + "\n❯ wait, also check the docs\n" + "─" * 60
    assert _evaluate(world, rev, busy=["/w/review-1766"]) == held
    assert _evaluate(world, rev, busy=[]) == held  # typed a while ago: the pane is quiet, the text still there
    agy = {**agent, "agentType": "agy"}
    screens["%7"] = "All checks passed.\n" + "─" * 60 + "\n>\n" + "─" * 60 + "\n[Gemini 4 Neon] 5% | feat"
    assert _evaluate(world, {**rev, "agents": [agy]}, busy=["/w/review-1766"])[0] == "candidate"
    screens["%7"] = "All checks passed.\n" + "─" * 60 + "\n> also fix lint\n" + "─" * 60 + "\n[Gemini 4 Neon] 5% | feat"
    assert _evaluate(world, {**rev, "agents": [agy]}, busy=["/w/review-1766"]) == held
    codex = {**agent, "agentType": "codex"}  # idle Codex: its placeholder over the status line and hint row reads empty
    footer = "\n\n  GPT-6.1-Sol medium · Context 73% left · my-branch\n  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts\n"
    screens["%7"] = "• Checked it.\n\n\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m" + footer
    assert _evaluate(world, {**rev, "agents": [codex]}, busy=["/w/review-1766"])[0] == "candidate"
    screens["%7"] = "• Checked it.\n\n\x1b[1m›\x1b[0m also fix lint" + footer
    assert _evaluate(world, {**rev, "agents": [codex]}, busy=["/w/review-1766"]) == held
    del screens["%7"]  # unreadable: kept
    assert _evaluate(world, rev, busy=["/w/review-1766"]) == held

    # apply's re-check sees a draft typed since the scan: not merged, it keeps the workspace
    screens["%7"] = "Done.\n" + "─" * 60 + "\n❯ one more thing\n" + "─" * 60
    live[("terminal", "list")] = {"terminals": []}
    live[("worktree", "list")] = {"worktrees": [{"id": "/w/review-1766", "path": "/w/review-1766", "agents": [agent]}]}
    row = {"id": "/w/review-1766", "ids": ["/w/review-1766"], "path": "/w/review-1766", "merged_at": None}
    assert cleanup.still_busy(row) is True
    screens["%7"] = "Done.\n" + "─" * 60 + "\n❯ \n" + "─" * 60
    assert cleanup.still_busy(row) is False


def test_unsent_draft_after_merge_goes_once_the_agent_sat_quiet(gl_home, monkeypatch):
    # merged: a draft keeps the workspace only while in_use does (its session wrote in the last ACTIVE_MINUTES, or a
    # non-agent terminal printed). Once the agent sat quiet longer than that, the text goes, and the reason says so.
    import ade
    import ade_basement

    now_ms = cleanup.NOW_MS
    merged_ms = now_ms - 4 * 3600_000
    merged = datetime.datetime.fromtimestamp(merged_ms / 1000, datetime.UTC).isoformat()
    world = World([{**_mr(326, "merged", "fix/d", sha="t326"), "merged_at": merged}])
    world.tree("/w/d", tip="t326", merge="fix/d")
    turn = {"at": merged_ms - 6e5}  # its last turn: before the merge, four hours ago
    monkeypatch.setattr(cleanup, "last_turn_ms", lambda path: turn["at"])
    screens = {"%9": "Done.\n" + "─" * 60 + "\n❯ also bump the docs\n" + "─" * 60}
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: screens[a[4]])
    out_at = {"ms": now_ms - 4 * 3600_000}  # the pane's last output: as old as the turn (genuinely quiet)
    w = {"id": "/w/d", "repoId": "r", "path": "/w/d", "branch": "refs/heads/fix/d",
         "agents": [{"state": "done", "agentType": "claude", "handle": "%9", "updatedAt": merged_ms}]}

    def orca(*a):
        if a[:2] == ("terminal", "read"):
            return ade.call(*a)
        if a[:2] == ("terminal", "list"):
            return {"terminals": [{"worktreeId": "/w/d", "lastOutputAt": out_at["ms"], "agentIdentity": "claude"}]}
        return {("worktree", "list"): {"worktrees": [w]}, ("repo", "list"): {"repos": [{"id": "r", "path": "/r"}]}}[a[:2]]

    def scan():
        with (mock.patch.object(cleanup, "Repo", return_value=_repo()), mock.patch.object(cleanup, "run", side_effect=world.run),
              mock.patch.object(cleanup.os.path, "isdir", return_value=True)):
            [row] = cleanup.scan()
        return row

    monkeypatch.setattr(cleanup, "orca", orca)
    gone = ("candidate", "MR !326 merged; its agent's unsent text goes with it")
    assert _evaluate(world, w, busy=[]) == gone  # quiet past ACTIVE_MINUTES
    assert _evaluate(world, w, busy=["/w/d"]) == gone  # its prompt redrawing: still not a turn
    row = scan()  # apply's re-check takes the scan's own row, through busy_terminals on that old lastOutputAt
    assert (row["verdict"], row["reason"]) == gone and row["merged_at"] and cleanup.still_busy(row) is False
    out_at["ms"] = time.time() * 1000
    assert cleanup.still_busy(row) is False and row["reason"] == gone[1]  # noted once

    active = ("skip", f"MR !326 merged, but a terminal was active in the last {cleanup.ACTIVE_MINUTES}m")
    turn["at"] = now_ms - 6e5  # its session wrote ten minutes ago: kept
    assert _evaluate(world, w, busy=["/w/d"]) == active
    assert cleanup.still_busy(row) is True
    turn["at"] = merged_ms - 6e5
    assert _evaluate(world, {**w, "shell_busy": True}, busy=["/w/d"]) == active  # a shell beside it printed: kept

    screens["%9"] = "Done.\n" + "─" * 60 + "\n❯ \n" + "─" * 60  # nothing typed: no note
    row = scan()
    assert (row["verdict"], row["reason"]) == ("candidate", "MR !326 merged")
    screens["%9"] = "Done.\n" + "─" * 60 + "\n❯ one more thing\n" + "─" * 60  # typed since the scan: apply notes it
    assert cleanup.still_busy(row) is False and row["reason"] == gone[1]
    row = {**row, "reason": "MR !326 merged"}
    turn["at"] = now_ms - 6e5  # ...unless it's kept: its session wrote since, and the log never says the text went
    assert cleanup.still_busy(row) is True and row["reason"] == "MR !326 merged"


def test_chief_question_goes_through_the_real_outbox(gl_home):
    rows = [{"name": "a", "verdict": "skip", "reason": "MR !1 merged, but has uncommitted/untracked changes"}]
    cleanup.ask_chief(rows)
    cleanup.ask_chief(rows)  # the next tick: not asked twice
    asked = [e for e in cleanup.greenlight.outbox_events() if e.get("key") == "@cleanup" and "text" in e]
    assert len(asked) == 1 and "- a: MR !1 merged" in asked[0]["text"] and "@cleanup" in cleanup.greenlight.pinged()
    cleanup.ask_chief([])
    assert "@cleanup" not in cleanup.greenlight.pinged()
    assert any(e.get("resolve") == "@cleanup" for e in cleanup.greenlight.outbox_events())


def test_skipped_finished_workspaces_become_one_chief_question(gl_home, monkeypatch):
    asked, resolved = [], []
    monkeypatch.setattr(cleanup.greenlight, "ping", lambda text, **kw: asked.append((text, kw)))
    monkeypatch.setattr(cleanup.greenlight, "resolve", lambda key, why: resolved.append(key))
    rows = [{"name": "a", "verdict": "skip", "reason": "MR !1 merged, but has uncommitted/untracked changes"},
            {"name": "b", "verdict": "skip", "reason": "MR lookup failed: 502"},  # transient: retried, not asked
            {"name": "c", "verdict": "skip", "reason": "MR !3 merged, but a terminal was active in the last 30m"},
            {"name": "e", "verdict": "skip", "reason": "MR !5 merged, but its agent is waiting on its background shells"},  # transient too
            {"name": "d", "verdict": "candidate", "reason": "MR !4 merged"}]
    cleanup.ask_chief(rows)
    (text, kw), = asked
    assert kw["key"] == "@cleanup" and kw["ws"] == ["a"] and "- a: MR !1 merged, but has uncommitted" in text
    monkeypatch.setattr(cleanup.greenlight, "pinged", lambda: {"@cleanup": 1})
    cleanup.ask_chief(rows[1:])
    assert resolved == ["@cleanup"] and len(asked) == 1


def test_draft_after_merge_on_a_real_tmux_pane_genuinely_quiet_past_active_minutes(gl_home, tmp_path, monkeypatch):
    # The quiet case on a real tmux server (its own socket), a real git worktree and the native backend's real `terminal
    # list`/`read`: lastOutputAt is tmux's own window_activity, never a made-up number. Only ACTIVE_MINUTES is scaled to
    # seconds, so the pane really sits quiet past it. A shell that printed keeps the workspace; once every pane has been
    # quiet past ACTIVE_MINUTES, a merged one goes with its draft and says so; not merged, the draft keeps it.
    import shutil
    import sys

    import ade_basement
    import pytest

    if not shutil.which("tmux"):
        pytest.skip("no tmux")
    home = tmp_path / "home"
    repo, wt = tmp_path / "widgets", tmp_path / "widgets.fix-d"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    sock = f"gl-test-quiet-{os.getpid()}"
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setattr(cleanup, "ACTIVE_MINUTES", 0.1)  # 6 s: a scan under load stays well inside it

    def sh(*a, cwd=None):
        return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def tm(*a):
        return sh("tmux", "-L", sock, "-f", "/dev/null", *a)

    sh("git", "init", "-q", "-b", "main", str(repo))
    sh("git", "-c", "user.name=t", "-c", "user.email=tester", "commit", "-q", "--allow-empty", "-m", "x", cwd=repo)
    sh("git", "-C", str(repo), "worktree", "add", "-q", "-b", "fix/d", str(wt))
    ade_basement.register(str(repo))
    path, tip = str(wt.resolve()), sh("git", "-C", str(wt), "rev-parse", "HEAD")
    proj = home / ".claude/projects" / cleanup.re.sub(r"[^A-Za-z0-9]", "-", path)
    proj.mkdir(parents=True)
    old = time.time() - 4 * 3600  # its last turn: four hours ago, before the merge
    (proj / "s.jsonl").write_text("{}\n")
    os.utime(proj / "s.jsonl", (old, old))
    mr = {"label": "#326", "iid": 326, "sha": tip, "target": "main", "state": "merged", "merged_at": (old + 600) * 1000}
    rp = _repo()
    rp.mrs, rp.pushed_heads = (lambda *a: [mr]), (lambda iid: [])
    monkeypatch.setattr(cleanup, "Repo", lambda *a: rp)

    def until(check):
        for _ in range(100):  # a busy machine starts the pane, or stamps its output, late
            if check():
                return
            time.sleep(0.1)
        raise AssertionError("timed out")

    def scan():
        cleanup.NOW_MS = time.time() * 1000  # one run's clock, as at import
        return next(r for r in cleanup.scan() if r["path"] == path)

    screen = "Done.\n" + "─" * 60 + "\n❯ also bump the docs\n" + "─" * 60
    show = "import sys,time;print(sys.argv[1],flush=True);time.sleep(600)"
    try:
        agent = tm("new-session", "-d", "-s", "mc-d", "-x", "100", "-y", "20", "-c", path, "-P", "-F", "#{pane_id}",
                   sys.executable, "-c", show, screen)
        tm("set-option", "-t", "mc-d", "allow-rename", "off")
        tm("select-pane", "-t", agent, "-T", "✳ fixture")
        shell = tm("new-session", "-d", "-s", "mc-sh", "-c", path, "-P", "-F", "#{pane_id}", "/bin/cat")
        tm("send-keys", "-t", shell, "make test", "Enter")  # a non-agent terminal prints
        until(lambda: cleanup.orca("terminal", "read", "--terminal", agent, "--limit", "80")["terminal"]["draft"] == "also bump the docs")
        until(lambda: cleanup.busy_terminals()[1] == {path})
        active = ("skip", f"MR #326 merged, but a terminal was active in the last {cleanup.ACTIVE_MINUTES}m")
        assert (r := scan())["verdict"] == "skip" and (r["verdict"], r["reason"]) == active

        time.sleep(cleanup.ACTIVE_MINUTES * 60 + 1.5)  # nothing prints: tmux's activity stamps are whole seconds
        terms = cleanup.orca("terminal", "list", "--limit", "10000")["terminals"]
        assert {t["handle"] for t in terms} == {agent, shell} and all(t["worktreeId"] == path for t in terms)
        assert all(time.time() * 1000 - t["lastOutputAt"] > cleanup.ACTIVE_MINUTES * 60_000 for t in terms)
        assert cleanup.busy_terminals() == (set(), set())  # genuinely quiet, as tmux itself reports it
        gone = ("candidate", "MR #326 merged; its agent's unsent text goes with it")
        row = scan()
        assert (row["verdict"], row["reason"]) == gone and row["merged_at"]
        assert cleanup.still_busy(row) is False  # apply's re-check, on the scan's own row

        tm("send-keys", "-t", shell, "make lint", "Enter")  # the shell prints again before apply: kept
        until(lambda: cleanup.busy_terminals()[1] == {path})
        assert cleanup.still_busy(row) is True

        mr.update(state="closed", merged_at=None)  # not merged: the draft keeps it, however quiet
        time.sleep(cleanup.ACTIVE_MINUTES * 60 + 1.5)
        assert cleanup.busy_terminals() == (set(), set())
        assert (r := scan())["verdict"] == "skip" and r["reason"] == "MR #326 closed, but its agent holds text you haven't sent"
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def _gh_repo(project="octo/app"):
    r = _repo(project)
    r.host, r.base, r.default = "github.com", "origin/main", "main"
    return r


def _gh_world(prs, timeline_pages=None, objects=None, commit_pages=None):
    """Fake GitHub PR + GraphQL + git world routed through cleanup.run()."""
    world = World()
    base_run = world.run
    timeline_pages = timeline_pages or {}  # (pr_number, after_cursor) -> payload dict or Exception
    commit_pages = commit_pages or {}  # (pr_number, after_cursor) -> payload dict or Exception
    objects = objects or {}  # oid -> {"__typename": "Commit", "oid": oid} | None | Exception

    def gh_run(cmd, cwd=None, timeout=60, check=True):
        if cmd[0] != "gh":
            return base_run(cmd, cwd=cwd, timeout=timeout, check=check)
        world.calls.append(cmd)
        if cmd[:2] == ["gh", "api"] and cmd[-1] == "user":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"login": "gh-me"}), "")
        if cmd[:3] == ["gh", "pr", "view"]:
            pr = next(p for p in prs if str(p["number"]) == cmd[3])
            return subprocess.CompletedProcess(cmd, 0, json.dumps(pr), "")
        if cmd[:3] == ["gh", "pr", "list"]:
            head = cmd[cmd.index("--head") + 1]
            return subprocess.CompletedProcess(cmd, 0, json.dumps([p for p in prs if p["headRefName"] == head]), "")
        if cmd[:3] == ["gh", "api", "graphql"]:
            params = {}
            for i, tok in enumerate(cmd):
                if tok in ("-f", "-F") and i + 1 < len(cmd) and "=" in cmd[i + 1]:
                    k, v = cmd[i + 1].split("=", 1)
                    params[k] = v
            if "oid" in params:
                val = objects.get(params["oid"])
                if isinstance(val, Exception):
                    raise val
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"repository": {"object": val}}}), "")
            pages = commit_pages if "commits(" in params.get("query", "") else timeline_pages
            res = pages.get((int(params["n"]), params.get("after")))
            if isinstance(res, Exception):
                raise res
            return subprocess.CompletedProcess(cmd, 0, json.dumps(res), "")
        raise AssertionError(cmd)

    world.run = gh_run
    return world


def _gh_pr(number, state="MERGED", branch="fix/force-push", head_oid="aa782128" * 5):
    return {
        "number": number,
        "state": state,
        "headRefOid": head_oid,
        "headRefName": branch,
        "author": {"login": "octocat"},
        "latestReviews": [],
        "mergedAt": "2026-01-01T00:00:00Z" if state == "MERGED" else None,
        "baseRefName": "main",
    }


def _tl_page(nodes, has_next=False, cursor=None):
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "timelineItems": {
                        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                        "nodes": nodes,
                    }
                }
            }
        }
    }


def test_github_force_push_verified_head_on_later_page(gl_home):
    prev_oid = "b7d5a670c13a2a601c9b6a1f8c4e8932b28fdefb"
    final_oid = "aa7821286ad3d26134f6b7e6e4e3baf95dafd156"
    world = _gh_world(
        [_gh_pr(610, "MERGED", "codex-limit", head_oid=final_oid)],
        timeline_pages={
            (610, None): _tl_page(
                [{"beforeCommit": {"oid": "1" * 40}, "afterCommit": {"oid": "2" * 40}}],
                has_next=True,
                cursor="cur-page-1",
            ),
            (610, "cur-page-1"): _tl_page(
                [{"beforeCommit": {"oid": prev_oid}, "afterCommit": {"oid": final_oid}}],
                has_next=False,
                cursor="cur-page-2",
            ),
        },
        objects={prev_oid: {"__typename": "Commit", "oid": prev_oid}},
    )
    wt = {"path": "/w/codex-limit", "branch": "refs/heads/codex-limit", "linkedPR": 610}
    world.tree("/w/codex-limit", tip=prev_oid, merge="codex-limit", unpushed=True)
    assert _evaluate(world, wt, _gh_repo()) == ("candidate", "MR #610 merged")
    graphql_calls = [c for c in world.calls if c[:3] == ["gh", "api", "graphql"]]
    assert any("after=cur-page-1" in c for c in graphql_calls)

    # existing safety checks still apply when the previous head is verified
    world.tree("/w/codex-limit", tip=prev_oid, merge="codex-limit", unpushed=True, dirty=True)
    assert _evaluate(world, wt, _gh_repo()) == ("skip", "MR #610 merged, but has uncommitted/untracked changes")

    # cheap head match short-circuits before any GraphQL call
    world.calls.clear()
    world.tree("/w/codex-limit", tip=final_oid, merge="codex-limit")
    assert _evaluate(world, wt, _gh_repo()) == ("candidate", "MR #610 merged")
    assert not any(c[:3] == ["gh", "api", "graphql"] for c in world.calls)

    # approved-by-me review checkout of someone else's force-pushed PR is also eligible when recoverable
    review_pr = _gh_pr(611, "OPEN", "other/fix", head_oid=final_oid)
    review_pr["latestReviews"] = [{"author": {"login": "gh-me"}, "state": "APPROVED"}]
    review_world = _gh_world(
        [review_pr],
        timeline_pages={(611, None): _tl_page([{"beforeCommit": {"oid": prev_oid}, "afterCommit": {"oid": final_oid}}])},
        objects={prev_oid: {"__typename": "Commit", "oid": prev_oid}},
    )
    review_world.tree("/w/review-611", tip=prev_oid, unpushed=True)
    assert _evaluate(review_world, {"path": "/w/review-611", "branch": "refs/heads/mr-611"}, _gh_repo()) == (
        "candidate",
        "MR #611 approved by me",
    )


def test_github_force_push_skips_unrelated_unpublished_commit(gl_home):
    prev_oid = "b7d5a670c13a2a601c9b6a1f8c4e8932b28fdefb"
    final_oid = "aa7821286ad3d26134f6b7e6e4e3baf95dafd156"
    local_oid = "deadbeef" * 5
    world = _gh_world(
        [_gh_pr(610, "MERGED", "codex-limit", head_oid=final_oid)],
        timeline_pages={(610, None): _tl_page([{"beforeCommit": {"oid": prev_oid}, "afterCommit": {"oid": final_oid}}])},
        objects={local_oid: {"__typename": "Commit", "oid": local_oid}},
    )
    wt = {"path": "/w/codex-limit", "branch": "refs/heads/codex-limit", "linkedPR": 610}
    # neither an unrelated commit nor a mere ancestor matches (exact commit ID required)
    world.tree("/w/codex-limit", tip=local_oid, merge="codex-limit", unpushed=True, ancestors=[(local_oid, prev_oid)])
    assert _evaluate(world, wt, _gh_repo()) == ("skip", "MR #610 merged, but local commits aren't in the MR head or any remote")
    assert not any("oid=" in tok for c in world.calls for tok in c)


def test_github_force_push_skips_missing_or_unavailable_timeline(gl_home):
    prev_oid = "b7d5a670c13a2a601c9b6a1f8c4e8932b28fdefb"
    final_oid = "aa7821286ad3d26134f6b7e6e4e3baf95dafd156"
    wt = {"path": "/w/codex-limit", "branch": "refs/heads/codex-limit", "linkedPR": 610}
    expected = ("skip", "MR #610 merged, but local commits aren't in the MR head or any remote")

    for pages in (
        {(610, None): RuntimeError("gh api graphql: 502 Bad Gateway")},
        {(610, None): subprocess.TimeoutExpired(["gh", "api", "graphql"], 60)},
        {(610, None): {"errors": [{"message": "API rate limit exceeded"}]}},
        {(610, None): {"data": {"repository": {"pullRequest": None}}}},
        {(610, None): {"data": {"repository": {"pullRequest": {"timelineItems": {"pageInfo": {}, "nodes": [{"beforeCommit": {"oid": prev_oid}}]}}}}}},
        {(610, None): _tl_page([{"beforeCommit": None, "afterCommit": {"oid": final_oid}}])},
        {
            (610, None): _tl_page([{"beforeCommit": {"oid": prev_oid}}], has_next=True, cursor="c1"),
            (610, "c1"): RuntimeError("gh api graphql: timeout on page 2"),
        },
        {(610, None): _tl_page([{"beforeCommit": {"oid": prev_oid}}], has_next=True, cursor="")},
    ):
        world = _gh_world(
            [_gh_pr(610, "MERGED", "codex-limit", head_oid=final_oid)],
            timeline_pages=pages,
            objects={prev_oid: {"__typename": "Commit", "oid": prev_oid}},
        )
        world.tree("/w/codex-limit", tip=prev_oid, merge="codex-limit", unpushed=True)
        assert _evaluate(world, wt, _gh_repo()) == expected


def test_github_force_push_skips_when_recoverability_is_uncertain(gl_home):
    prev_oid = "b7d5a670c13a2a601c9b6a1f8c4e8932b28fdefb"
    final_oid = "aa7821286ad3d26134f6b7e6e4e3baf95dafd156"
    wt = {"path": "/w/codex-limit", "branch": "refs/heads/codex-limit", "linkedPR": 610}
    timeline = {(610, None): _tl_page([{"beforeCommit": {"oid": prev_oid}, "afterCommit": {"oid": final_oid}}])}
    merged_skip = ("skip", "MR #610 merged, but local commits aren't in the MR head or any remote")

    # commit object missing (GC'd / deleted fork), GraphQL error, wrong type, or mismatched oid -> skip
    for obj in (
        None,
        RuntimeError("gh api graphql: 503 Service Unavailable"),
        {"__typename": "Blob", "oid": prev_oid},
        {"__typename": "Commit", "oid": "0" * 40},
    ):
        world = _gh_world([_gh_pr(610, "MERGED", "codex-limit", head_oid=final_oid)], timeline_pages=timeline, objects={prev_oid: obj})
        world.tree("/w/codex-limit", tip=prev_oid, merge="codex-limit", unpushed=True)
        assert _evaluate(world, wt, _gh_repo()) == merged_skip

    # closed (unmerged) PR: force-pushed commit neither landed nor has a ref -> skip without trusting timeline
    closed_world = _gh_world(
        [_gh_pr(610, "CLOSED", "codex-limit", head_oid=final_oid)],
        timeline_pages=timeline,
        objects={prev_oid: {"__typename": "Commit", "oid": prev_oid}},
    )
    closed_world.tree("/w/codex-limit", tip=prev_oid, merge="codex-limit", unpushed=True)
    assert _evaluate(closed_world, wt, _gh_repo()) == (
        "skip",
        "MR #610 closed, but local commits aren't in the MR head or any remote",
    )
    assert not any(c[:3] == ["gh", "api", "graphql"] for c in closed_world.calls)


def test_github_merged_pr_earlier_commit_is_candidate(gl_home):
    first_oid = "521c7afa61f5a7370555e37fadc70bcf047ec3e9"
    final_oid = "6947995637dbdb0cb3838d7d7d8f5fd0a25b4d17"
    commits = {
        (627, None): {
            "data": {
                "repository": {
                    "pullRequest": {
                        "commits": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"commit": {"oid": first_oid}}, {"commit": {"oid": final_oid}}],
                        }
                    }
                }
            }
        }
    }
    world = _gh_world(
        [_gh_pr(627, "MERGED", "audit-inconclusive-evidence", head_oid=final_oid)],
        timeline_pages={(627, None): _tl_page([])},
        commit_pages=commits,
        objects={first_oid: {"__typename": "Commit", "oid": first_oid}},
    )
    wt = {"path": "/w/audit-inconclusive", "branch": "refs/heads/audit-inconclusive-evidence", "linkedPR": 627}
    world.tree("/w/audit-inconclusive", tip=first_oid, merge="audit-inconclusive-evidence", unpushed=True)
    assert _evaluate(world, wt, _gh_repo()) == ("candidate", "MR #627 merged")

    # unrecoverable commit still skips
    gone_world = _gh_world(
        [_gh_pr(627, "MERGED", "audit-inconclusive-evidence", head_oid=final_oid)],
        timeline_pages={(627, None): _tl_page([])},
        commit_pages=commits,
        objects={first_oid: None},
    )
    gone_world.tree("/w/audit-inconclusive", tip=first_oid, merge="audit-inconclusive-evidence", unpushed=True)
    assert _evaluate(gone_world, wt, _gh_repo()) == (
        "skip",
        "MR #627 merged, but local commits aren't in the MR head or any remote",
    )


def test_merged_done_agent_with_premerge_turn_is_not_held_30m(gl_home, monkeypatch):
    merged_ms = cleanup.NOW_MS - 10 * 60_000  # merged 10m ago (< ACTIVE_MINUTES)
    merged = datetime.datetime.fromtimestamp(merged_ms / 1000, datetime.UTC).isoformat()
    world = World([{**_mr(710, "merged", "fix/y", sha="t710"), "merged_at": merged}])
    world.tree("/w/y", tip="t710", merge="fix/y")
    done_agy = {"state": "done", "agentType": "agy", "updatedAt": cleanup.NOW_MS}
    w = {"id": "/w/y", "path": "/w/y", "branch": "refs/heads/fix/y", "agents": [done_agy]}
    turn = {"at": merged_ms - 5 * 60_000}  # finished 5m before merge (15m ago)
    monkeypatch.setattr(cleanup, "last_turn_ms", lambda path: turn["at"])
    assert _evaluate(world, w, busy=["/w/y"]) == ("candidate", "MR !710 merged")
    # a turn written AFTER merge within ACTIVE_MINUTES is still kept
    turn["at"] = merged_ms + 2 * 60_000
    assert _evaluate(world, w, busy=["/w/y"])[0] == "skip"
    # a working agent within ACTIVE_MINUTES (even with a pre-merge turn) is still kept
    turn["at"] = merged_ms - 5 * 60_000
    working_agy = {**done_agy, "state": "working"}
    assert _evaluate(world, {**w, "agents": [working_agy]}, busy=["/w/y"])[0] == "skip"


def test_cleanup_seeds_from_fresh_last_json_and_mr_cache(gl_home):
    """Fresh last.json and mr_cache.json eliminate redundant gh/glab calls for open PRs, merged PRs, and unmerged WIP branches."""
    cleanup.clear_caches()
    now = time.time()
    world = _gh_world([
        _gh_pr(10, "OPEN", "feat-open", head_oid="h10") | {"author": {"login": "gh-me"}},
        _gh_pr(11, "OPEN", "rev-unapproved", head_oid="h11") | {"author": {"login": "alice"}},
        _gh_pr(12, "MERGED", "feat-merged", head_oid="h12") | {"author": {"login": "gh-me"}},
    ])
    world.tree("/w/open", tip="h10", merge="feat-open")
    world.tree("/w/rev", tip="h11")
    world.tree("/w/merged", tip="h12", merge="feat-merged")
    world.tree("/w/wip", tip="wip-tip", merge="wip-local")

    # Without fresh last.json, evaluating these 4 workspaces hits `gh` for every one
    gh_before = 0
    for wt in (
        {"path": "/w/open", "branch": "refs/heads/feat-open", "linkedPR": 10},
        {"path": "/w/rev", "branch": "refs/heads/mr-11", "linkedPR": 11},
        {"path": "/w/merged", "branch": "refs/heads/feat-merged", "linkedPR": 12},
        {"path": "/w/wip", "branch": "refs/heads/wip-local"},
    ):
        _evaluate(world, wt, _gh_repo())
    gh_before = sum(1 for c in world.calls if c[0] == "gh")
    assert gh_before >= 7, world.calls

    # Write fresh last.json (2s ago) matching these 4 workspaces -> 0 gh calls!
    world.calls.clear()
    (gl_home / "last.json").write_text(json.dumps({
        "ts": now - 2,
        "rows": [
            {"path": "/w/open", "project": "octo/app", "forge": "github", "branch": "feat-open",
             "next": {"step": "ci_green", "owner": "ci"},
             "mr": {"iid": 10, "state": "opened", "role": "author", "sha": "h10", "target_branch": "main"}},
            {"path": "/w/rev", "project": "octo/app", "forge": "github", "branch": "mr-11",
             "next": {"step": "review", "owner": "me"},
             "mr": {"iid": 11, "state": "opened", "role": "review", "sha": "h11", "approved_by": [], "target_branch": "main"}},
            {"path": "/w/merged", "project": "octo/app", "forge": "github", "branch": "feat-merged",
             "next": {"step": "done", "owner": "done"},
             "mr": {"iid": 12, "state": "merged", "role": "author", "sha": "h12", "target_branch": "main"}},
            {"path": "/w/wip", "project": "octo/app", "forge": "github", "branch": "wip-local",
             "next": {"step": "freeform", "owner": "me"}, "mr": None},
        ],
    }))
    cleanup.clear_caches()

    assert _evaluate(world, {"path": "/w/open", "branch": "refs/heads/feat-open", "linkedPR": 10}, _gh_repo()) == ("keep", "MR #10 is open")
    assert _evaluate(world, {"path": "/w/rev", "branch": "refs/heads/mr-11", "linkedPR": 11}, _gh_repo()) == ("keep", "MR #11 is open")
    assert _evaluate(world, {"path": "/w/wip", "branch": "refs/heads/wip-local"}, _gh_repo()) == ("keep", "no MR/PR, branch not merged")
    assert [c for c in world.calls if c[0] == "gh"] == []

    # Cached state=="merged" in last.json must still verify live before destructive deletion
    assert _evaluate(world, {"path": "/w/merged", "branch": "refs/heads/feat-merged", "linkedPR": 12}, _gh_repo()) == ("candidate", "MR #12 merged")
    assert any(c[0] == "gh" for c in world.calls)

    # Seeding from mr_cache.json alone (without last.json) also makes 0 gh calls
    (gl_home / "last.json").unlink()
    (gl_home / cleanup.greenlight.MR_CACHE).write_text(json.dumps({
        "scans": 1,
        "mrs": {
            "github:octo/app#10": {
                "at": now - 5,
                "mr": {"iid": 10, "state": "opened", "sha": "h10", "source_branch": "feat-open",
                       "target_branch": "main", "author": {"username": cleanup.greenlight._me()}},
            }
        },
        "branches": {
            "github:octo/app:wip-local": {"sha": "wip-tip", "iid": None, "at": now - 5},
        },
    }))
    cleanup.clear_caches()
    world.calls.clear()
    assert _evaluate(world, {"path": "/w/open", "branch": "refs/heads/feat-open", "linkedPR": 10}, _gh_repo()) == ("keep", "MR #10 is open")
    assert _evaluate(world, {"path": "/w/wip", "branch": "refs/heads/wip-local"}, _gh_repo()) == ("keep", "no MR/PR, branch not merged")
    assert [c for c in world.calls if c[0] == "gh"] == []


def test_cleanup_seed_safety_fallbacks(gl_home, monkeypatch):
    """Stale snapshots, just-merged paths, approved reviews, merged no-MR branches, and allow_seed=False always query live."""
    cleanup.clear_caches()
    now = time.time()
    pr_merged = _gh_pr(20, "MERGED", "just-merged", head_oid="h20") | {"author": {"login": "gh-me"}}
    pr_approved = _gh_pr(21, "OPEN", "rev-approved", head_oid="h21") | {"author": {"login": "alice"}}
    pr_approved["latestReviews"] = [{"author": {"login": "gh-me"}, "state": "APPROVED"}]
    world = _gh_world([pr_merged, pr_approved])
    world.tree("/w/just-merged", tip="h20", merge="just-merged")
    world.tree("/w/rev-approved", tip="h21")
    world.tree("/w/merged-nomr", tip="base", merge="merged-nomr", ancestors=[("base", "origin/main")])

    (gl_home / "last.json").write_text(json.dumps({
        "ts": now - 2,
        "rows": [
            {"path": "/w/just-merged", "project": "octo/app", "forge": "github", "branch": "just-merged",
             "next": {"step": "merge", "owner": "greenlight"},
             "mr": {"iid": 20, "state": "opened", "role": "author", "sha": "h20", "target_branch": "main"}},
            {"path": "/w/rev-approved", "project": "octo/app", "forge": "github", "branch": "mr-21",
             "next": {"step": "review", "owner": "me"},
             "mr": {"iid": 21, "state": "opened", "role": "review", "sha": "h21", "approved_by": ["gh-me"], "target_branch": "main"}},
            {"path": "/w/merged-nomr", "project": "octo/app", "forge": "github", "branch": "merged-nomr",
             "next": {"step": "freeform", "owner": "me"}, "mr": None},
        ],
    }))
    cleanup.clear_caches()

    # 1. GREENLIGHT_CLEANUP_FRESH_PATHS bypasses seed for a PR merged during act() in this tick
    monkeypatch.setenv("GREENLIGHT_CLEANUP_FRESH_PATHS", json.dumps(["/w/just-merged"]))
    assert _evaluate(world, {"path": "/w/just-merged", "branch": "refs/heads/just-merged", "linkedPR": 20}, _gh_repo()) == ("candidate", "MR #20 merged")
    assert any(c[0] == "gh" for c in world.calls)
    monkeypatch.delenv("GREENLIGHT_CLEANUP_FRESH_PATHS", raising=False)

    # 2. Review PR with approvals falls back to live check (detects "approved by me")
    world.calls.clear()
    assert _evaluate(world, {"path": "/w/rev-approved", "branch": "refs/heads/mr-21", "linkedPR": 21}, _gh_repo()) == ("candidate", "MR #21 approved by me")
    assert any(c[0] == "gh" for c in world.calls)

    # 3. No-MR branch whose tip IS already in origin/default falls back to live check before deleting
    world.calls.clear()
    assert _evaluate(world, {"path": "/w/merged-nomr", "branch": "refs/heads/merged-nomr", "comment": "Goal met: done"}, _gh_repo()) == ("candidate", "no MR/PR, branch merged into origin/main")
    assert any(c[0] == "gh" for c in world.calls)

    # 4. Stale last.json (> SEED_MAX_AGE) falls back to live check
    (gl_home / "last.json").write_text(json.dumps({
        "ts": now - cleanup.SEED_MAX_AGE - 30,
        "rows": [{"path": "/w/just-merged", "project": "octo/app", "forge": "github", "branch": "just-merged",
                  "next": {"step": "merge", "owner": "greenlight"},
                  "mr": {"iid": 20, "state": "opened", "role": "author", "sha": "h20", "target_branch": "main"}}],
    }))
    cleanup.clear_caches()
    world.calls.clear()
    assert _evaluate(world, {"path": "/w/just-merged", "branch": "refs/heads/just-merged", "linkedPR": 20}, _gh_repo()) == ("candidate", "MR #20 merged")
    assert any(c[0] == "gh" for c in world.calls)

    # 4b. The scheduler's tick keeps on a half-hour-old scan without asking (a one-workspace tick doesn't refresh the rest);
    #     a workspace whose PR it merged itself, a merged one (even with an older opened mr_cache entry) and an older scan are still looked up
    monkeypatch.setenv("GREENLIGHT_CLEANUP_TICK", "1")
    (gl_home / cleanup.greenlight.MR_CACHE).write_text(json.dumps({
        "scans": 1,
        "mrs": {
            "github:octo/app#20": {
                "at": now - 1800,
                "mr": {"iid": 20, "state": "opened", "sha": "h20", "source_branch": "just-merged",
                       "target_branch": "main", "author": {"username": cleanup.greenlight._me()}},
            }
        },
        "branches": {},
    }))
    row = {"path": "/w/just-merged", "project": "octo/app", "forge": "github", "branch": "just-merged",
           "next": {"step": "merge", "owner": "greenlight"},
           "mr": {"iid": 20, "state": "opened", "role": "author", "sha": "h20", "target_branch": "main"}}
    wt = {"path": "/w/just-merged", "branch": "refs/heads/just-merged", "linkedPR": 20}
    for age, state, fresh, want in ((1800, "opened", "", "keep"), (1800, "opened", '["/w/just-merged"]', "candidate"),
                                    (1800, "merged", "", "candidate"), (cleanup.TICK_SEED_AGE + 30, "opened", "", "candidate")):
        (gl_home / "last.json").write_text(json.dumps({"ts": now - age, "rows": [row | {"mr": row["mr"] | {"state": state}}]}))
        monkeypatch.setenv("GREENLIGHT_CLEANUP_FRESH_PATHS", fresh)
        cleanup.clear_caches()
        world.calls.clear()
        assert _evaluate(world, wt, _gh_repo())[0] == want, (age, state, fresh)
        assert any(c[0] == "gh" for c in world.calls) == (want == "candidate")

    # 4c. A seeded no-PR fact always keeps without re-checking ancestry (a concurrent fetch advancing origin/main cannot turn it into a deletion)
    world.tree("/w/wip-race", tip="wip-tip", merge="wip-race")
    (gl_home / "last.json").write_text(json.dumps({
        "ts": now - 1800,
        "rows": [{"path": "/w/wip-race", "project": "octo/app", "forge": "github", "branch": "wip-race",
                  "next": {"step": "freeform", "owner": "me"}, "mr": None}],
    }))
    cleanup.clear_caches()
    world.calls.clear()
    ancestry_calls = 0

    def _advancing_ancestor(path, tip, base):
        nonlocal ancestry_calls
        ancestry_calls += 1
        return ancestry_calls > 1  # False during seed check, True if anything re-checks after a concurrent fetch

    with monkeypatch.context() as mp:
        mp.setattr(cleanup, "is_ancestor", _advancing_ancestor)
        assert _evaluate(world, {"path": "/w/wip-race", "branch": "refs/heads/wip-race", "comment": "Goal met: done"}, _gh_repo()) == ("keep", "no MR/PR, branch not merged")
    assert ancestry_calls == 1 and not any(c[0] == "gh" for c in world.calls)
    (gl_home / cleanup.greenlight.MR_CACHE).unlink(missing_ok=True)
    monkeypatch.delenv("GREENLIGHT_CLEANUP_TICK", raising=False)
    monkeypatch.delenv("GREENLIGHT_CLEANUP_FRESH_PATHS", raising=False)

    # 5. Cached merged PR in last.json still queries live so a newly opened follow-up PR on the same branch is never deleted
    pr_followup = _gh_pr(22, "OPEN", "just-merged", head_oid="h22") | {"author": {"login": "gh-me"}}
    world2 = _gh_world([pr_followup, pr_merged])
    world2.tree("/w/just-merged", tip="h22", merge="just-merged")
    (gl_home / "last.json").write_text(json.dumps({
        "ts": now - 2,
        "rows": [{"path": "/w/just-merged", "project": "octo/app", "forge": "github", "branch": "just-merged",
                  "next": {"step": "done", "owner": "done"},
                  "mr": {"iid": 20, "state": "merged", "role": "author", "sha": "h20", "target_branch": "main"}}],
    }))
    cleanup.clear_caches()
    assert _evaluate(world2, {"path": "/w/just-merged", "branch": "refs/heads/just-merged"}, _gh_repo()) == ("keep", "MR #22 is open")
    assert any(c[0] == "gh" for c in world2.calls)


def test_a_reused_name_or_a_strangers_fork_never_deletes_the_workspace(gl_home, tmp_path, monkeypatch):
    """An MR/PR found only by the branch's name counts when this checkout's branch is its work: not one merged before the
    branch was made, nor a stranger's from their fork. A number the workspace names itself is always kept."""
    monkeypatch.setattr(cleanup.greenlight, "_me", lambda: "octo")
    monkeypatch.setattr(cleanup.greenlight, "gh", lambda *_a: [[]])  # the PR's commits: none known
    wt, who = str(tmp_path / "wt"), ["-c", "user.name=tester", "-c", "user.email=tester"]
    for a in (["init", "-q", "-b", "main", wt], ["-C", wt, *who, "commit", "-q", "--allow-empty", "-m", "base"],
              ["-C", wt, "update-ref", "refs/remotes/origin/develop", "HEAD"], ["-C", wt, "checkout", "-q", "-b", "docs"]):
        subprocess.run(["git", *a], check=True, capture_output=True)
    tip = cleanup.git(wt, "rev-parse", "HEAD")
    pr = {"label": "#7", "iid": 7, "sha": "old", "state": "merged", "merged_at": None, "target": "develop", "ended_at": None, "strangers": False}
    rp = _repo()
    rp.host = "github.com"

    def verdict(m, **more):
        rp.mrs = lambda branch, iids=(): [m]
        return cleanup.evaluate({"id": wt, "path": wt, "branch": "refs/heads/docs", **more}, rp, set())[1]

    old, later = 1_000, 32_503_680_000_000
    assert "#7" not in verdict({**pr, "ended_at": old})
    assert "#7" in verdict({**pr, "ended_at": later})
    assert "#7" not in verdict({**pr, "ended_at": later, "strangers": True})
    assert "#7" in verdict({**pr, "sha": tip, "state": "open", "strangers": True})  # its head is checked out here
    assert "#7" in verdict({**pr, "ended_at": old}, linkedPR=7)


def test_branch_listing_spares_only_live_open_detail(gl_home, monkeypatch):
    world = World([_mr(1), _mr(2, "opened", author="peer")])
    monkeypatch.setattr(cleanup, "run", world.run)
    monkeypatch.setattr(cleanup.blocking, "cached", dict)
    assert _repo().mrs("b", [1, 2])[0]["state"] == "open"
    calls = [cmd[-1] for cmd in world.calls]
    assert len(calls) == 3 and calls[1].endswith("/1") and calls[2].endswith("/2/approvals")
    world.approvals[2] = [cleanup.ME]
    assert _repo().mrs("b", [2])[0]["state"] == "approved by me"


def test_stacked_workspace_not_deleted_when_parent_pr_merges(gl_home, tmp_path, monkeypatch):
    """A stacked branch cut from origin/<parent> (git autoSetupMerge sets branch.<child>.merge=refs/heads/<parent>)
    must never be deleted when the parent PR merges, while a legitimately renamed branch still cleans up."""
    monkeypatch.setattr(cleanup.greenlight, "_me", lambda: "octo")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "tester", "GIT_AUTHOR_EMAIL": "tester",
        "GIT_COMMITTER_NAME": "tester", "GIT_COMMITTER_EMAIL": "tester",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }

    def g(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=env).stdout.strip()

    origin, main_wt, backup = tmp_path / "origin.git", tmp_path / "main", tmp_path / "backup.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, env=env)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(backup)], check=True, env=env)
    subprocess.run(["git", "clone", "-q", str(origin), str(main_wt)], check=True, env=env, capture_output=True)
    (main_wt / "base.txt").write_text("base\n")
    g(main_wt, "add", "base.txt")
    g(main_wt, "commit", "-q", "-m", "base")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "remote", "set-head", "origin", "main")
    g(main_wt, "remote", "add", "backup", str(backup))

    # Parent branch pushed to origin/parent-feat (PR #400)
    parent_wt = tmp_path / "parent-feat"
    g(main_wt, "worktree", "add", "-q", "-b", "parent-feat", str(parent_wt), "origin/main")
    (parent_wt / "parent.txt").write_text("parent\n")
    g(parent_wt, "add", "parent.txt")
    g(parent_wt, "commit", "-q", "-m", "parent commit")
    parent_sha = g(parent_wt, "rev-parse", "HEAD")
    g(parent_wt, "push", "-q", "-u", "origin", "parent-feat")

    # 1. Exact repro: stacked child worktree cut from origin/parent-feat, committed, pushed without -u
    child_wt = tmp_path / "child-feat"
    g(main_wt, "worktree", "add", "-q", "-b", "child-feat", str(child_wt), "origin/parent-feat")
    assert g(child_wt, "config", "branch.child-feat.merge") == "refs/heads/parent-feat"
    (child_wt / "child.txt").write_text("child\n")
    g(child_wt, "add", "child.txt")
    g(child_wt, "commit", "-q", "-m", "child commit")
    child_sha = g(child_wt, "rev-parse", "HEAD")
    g(child_wt, "push", "-q", "origin", "child-feat")  # no -u: branch.child-feat.merge stays refs/heads/parent-feat
    assert g(child_wt, "config", "branch.child-feat.merge") == "refs/heads/parent-feat"

    # 2. Stacked child with commits NOT pushed to origin (only local or pushed to a separate backup remote)
    child_local = tmp_path / "child-local"
    g(main_wt, "worktree", "add", "-q", "-b", "child-local", str(child_local), "origin/parent-feat")
    (child_local / "local.txt").write_text("local\n")
    g(child_local, "add", "local.txt")
    g(child_local, "commit", "-q", "-m", "child local commit")

    # 3. Fresh stacked child with 0 commits of its own yet, created before parent merges
    child_fresh = tmp_path / "child-fresh"
    g(main_wt, "worktree", "add", "-q", "-b", "child-fresh", str(child_fresh), "origin/parent-feat")

    # 4. Legitimate renamed local branch tracking its own remote PR branch
    renamed_wt = tmp_path / "renamed-wt"
    g(main_wt, "worktree", "add", "-q", "-b", "pushed-name", str(renamed_wt), "origin/main")
    (renamed_wt / "renamed.txt").write_text("renamed\n")
    g(renamed_wt, "add", "renamed.txt")
    g(renamed_wt, "commit", "-q", "-m", "renamed work")
    renamed_sha = g(renamed_wt, "rev-parse", "HEAD")
    g(renamed_wt, "push", "-q", "-u", "origin", "pushed-name")
    g(renamed_wt, "branch", "-m", "pushed-name", "local-name")
    assert g(renamed_wt, "config", "branch.local-name.merge") == "refs/heads/pushed-name"

    # Simulate parent-feat PR #400 merging onto main
    g(main_wt, "merge", "-q", "--no-ff", "parent-feat", "-m", "Merge PR #400")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "fetch", "-q", "origin")

    # 5. Child cut from origin/parent-feat AFTER parent-feat PR #400 already merged
    child_after = tmp_path / "child-after"
    g(main_wt, "worktree", "add", "-q", "-b", "child-after", str(child_after), "origin/parent-feat")

    rp = _gh_repo()
    rp.path = str(main_wt)
    rp.remote = "origin"
    rp.base = "origin/main"
    rp.default = "main"

    future_ms = int((time.time() + 3600) * 1000)
    past_ms = 1_000  # 1970: guaranteed before branch creation
    pr_by_branch: dict[str, list[dict]] = {}

    def fake_mrs(branch, iids=()):
        return list(pr_by_branch.get(branch, []))

    rp.mrs = fake_mrs
    rp.pushed_with = lambda m, tip: False
    rp.commit_recoverable = lambda sha: False

    parent_merged = {
        "label": "#400", "iid": 400, "state": "merged", "sha": parent_sha, "source_branch": "parent-feat",
        "title": "Parent PR", "web_url": "https://github.com/octo/app/pull/400",
        "merged_at": future_ms, "ended_at": future_ms, "target": "main", "strangers": False,
    }
    child_open = {
        "label": "#500", "iid": 500, "state": "open", "sha": child_sha, "source_branch": "child-feat",
        "title": "Child PR", "web_url": "https://github.com/octo/app/pull/500",
        "merged_at": None, "ended_at": None, "target": "main", "strangers": False,
    }
    renamed_merged = {
        "label": "#600", "iid": 600, "state": "merged", "sha": renamed_sha, "source_branch": "pushed-name",
        "title": "Renamed PR", "web_url": "https://github.com/octo/app/pull/600",
        "merged_at": future_ms, "ended_at": future_ms, "target": "main", "strangers": False,
    }

    # Case 1a: parent merged, child has open PR #500 -> MUST keep as MR #500 is open
    pr_by_branch.clear()
    pr_by_branch.update({"parent-feat": [parent_merged], "child-feat": [child_open]})
    assert cleanup.evaluate({"id": "c1", "path": str(child_wt), "branch": "refs/heads/child-feat"}, rp, set()) == (
        "keep", "MR #500 is open",
    )

    # Case 1b: parent merged, child pushed to origin/child-feat with NO PR yet -> MUST keep (not candidate!)
    pr_by_branch.pop("child-feat")
    assert cleanup.evaluate({"id": "c1", "path": str(child_wt), "branch": "refs/heads/child-feat"}, rp, set()) == (
        "keep", "no MR/PR, branch not merged",
    )

    # Case 2a: child with unpushed local commit (no origin/child-local, no PR) -> MUST keep (not skip/candidate for #400!)
    assert cleanup.evaluate({"id": "c2", "path": str(child_local), "branch": "refs/heads/child-local"}, rp, set()) == (
        "keep", "no MR/PR, branch not merged",
    )

    # Case 2b: child-local pushed to another remote (backup) so --not --remotes is empty, still no origin/child-local -> MUST keep!
    g(child_local, "push", "-q", "backup", "child-local")
    assert cleanup.evaluate({"id": "c2", "path": str(child_local), "branch": "refs/heads/child-local"}, rp, set()) == (
        "keep", "no MR/PR, branch not merged",
    )

    # Case 3: fresh child with 0 commits of its own yet -> MUST keep when parent is merged (fresh) or approved-by-me
    v_fresh = cleanup.evaluate({"id": "c3", "path": str(child_fresh), "branch": "refs/heads/child-fresh"}, rp, set())
    assert v_fresh[0] == "keep" and "#400" not in v_fresh[1], v_fresh
    pr_by_branch["parent-feat"] = [{**parent_merged, "state": "approved by me", "merged_at": None, "ended_at": None}]
    v_appr = cleanup.evaluate({"id": "c3", "path": str(child_fresh), "branch": "refs/heads/child-fresh"}, rp, set())
    assert v_appr[0] == "keep" and "#400" not in v_appr[1], v_appr

    # Case 4: child created AFTER parent PR #400 ended (e.g. cut from release/parent branch) -> born_after rejects #400
    pr_by_branch["parent-feat"] = [{**parent_merged, "merged_at": past_ms, "ended_at": past_ms}]
    v_after = cleanup.evaluate({"id": "c5", "path": str(child_after), "branch": "refs/heads/child-after"}, rp, set())
    assert v_after[0] == "keep" and "#400" not in v_after[1], v_after

    # Case 5: child's OWN PR #500 later merges and origin/child-feat is pruned while branch.child-feat.merge still points to parent-feat
    g(main_wt, "push", "-q", "origin", ":child-feat")
    g(main_wt, "fetch", "-q", "--prune", "origin")
    child_merged = {**child_open, "state": "merged", "merged_at": future_ms, "ended_at": future_ms}
    pr_by_branch.update({"parent-feat": [parent_merged], "child-feat": [child_merged]})
    assert cleanup.evaluate({"id": "c1", "path": str(child_wt), "branch": "refs/heads/child-feat"}, rp, set()) == (
        "candidate", "MR #500 merged",
    )

    # Case 6: legitimate renamed local branch tracking its own remote PR branch still cleans up when merged and keeps when open
    pr_by_branch["pushed-name"] = [renamed_merged]
    assert cleanup.evaluate({"id": "r1", "path": str(renamed_wt), "branch": "refs/heads/local-name"}, rp, set()) == (
        "candidate", "MR #600 merged",
    )
    pr_by_branch["pushed-name"] = [{**renamed_merged, "state": "open", "merged_at": None, "ended_at": None}]
    assert cleanup.evaluate({"id": "r1", "path": str(renamed_wt), "branch": "refs/heads/local-name"}, rp, set()) == (
        "keep", "MR #600 is open",
    )


def test_stacked_review_regressions_and_fork_clones(gl_home, tmp_path, monkeypatch):
    """Covers review regressions: fresh pushed child, rebased 0-commit children (squash-merge & force-push),
    missing reflogs, local-only remote='.', explicit iids alongside open upstream PR, squash-merged &
    rebased-before-merge renamed branches, fork clones, mr_cache seeding, and prefetch of both branch names."""
    monkeypatch.setattr(cleanup.greenlight, "_me", lambda: "octo")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "tester", "GIT_AUTHOR_EMAIL": "tester",
        "GIT_COMMITTER_NAME": "tester", "GIT_COMMITTER_EMAIL": "tester",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }

    def g(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=env).stdout.strip()

    origin, upstream, main_wt = tmp_path / "origin.git", tmp_path / "upstream.git", tmp_path / "main"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, env=env)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(upstream)], check=True, env=env)
    subprocess.run(["git", "clone", "-q", str(origin), str(main_wt)], check=True, env=env, capture_output=True)
    (main_wt / "base.txt").write_text("base\n")
    g(main_wt, "add", "base.txt")
    g(main_wt, "commit", "-q", "-m", "base")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "remote", "set-head", "origin", "main")
    g(main_wt, "remote", "add", "upstream", str(upstream))
    g(main_wt, "push", "-q", "upstream", "main")

    # Parent A (merge-commit merged) and Parent B (squash-merged) and Parent C (amended before merge)
    parent_a = tmp_path / "parent-a"
    g(main_wt, "worktree", "add", "-q", "-b", "parent-a", str(parent_a), "origin/main")
    (parent_a / "a.txt").write_text("a\n")
    g(parent_a, "add", "a.txt")
    g(parent_a, "commit", "-q", "-m", "parent a")
    parent_a_sha = g(parent_a, "rev-parse", "HEAD")
    g(parent_a, "push", "-q", "-u", "origin", "parent-a")

    parent_b = tmp_path / "parent-b"
    g(main_wt, "worktree", "add", "-q", "-b", "parent-b", str(parent_b), "origin/main")
    (parent_b / "b.txt").write_text("b\n")
    g(parent_b, "add", "b.txt")
    g(parent_b, "commit", "-q", "-m", "parent b")
    parent_b_sha = g(parent_b, "rev-parse", "HEAD")
    g(parent_b, "push", "-q", "-u", "origin", "parent-b")

    parent_c = tmp_path / "parent-c"
    g(main_wt, "worktree", "add", "-q", "-b", "parent-c", str(parent_c), "origin/main")
    (parent_c / "c.txt").write_text("c1\n")
    g(parent_c, "add", "c.txt")
    g(parent_c, "commit", "-q", "-m", "parent c1")
    g(parent_c, "push", "-q", "-u", "origin", "parent-c")

    # 1. Fresh 0-commit stacked child pushed without -u before making its first commit
    child_fp = tmp_path / "child-fresh-pushed"
    g(main_wt, "worktree", "add", "-q", "-b", "child-fresh-pushed", str(child_fp), "origin/parent-a")
    g(child_fp, "push", "-q", "origin", "child-fresh-pushed")

    # 2. Fresh 0-commit stacked child that will rebase onto origin/main after parent-b squash-merges
    child_reb_main = tmp_path / "child-reb-main"
    g(main_wt, "worktree", "add", "-q", "-b", "child-reb-main", str(child_reb_main), "origin/parent-b")

    # 3. Fresh 0-commit stacked child that will rebase onto force-pushed origin/parent-c
    child_reb_parent = tmp_path / "child-reb-parent"
    g(main_wt, "worktree", "add", "-q", "-b", "child-reb-parent", str(child_reb_parent), "origin/parent-c")

    # 4. Fresh 0-commit stacked child with missing/deleted reflog
    child_noreflog = tmp_path / "child-noreflog"
    g(main_wt, "worktree", "add", "-q", "-b", "child-noreflog", str(child_noreflog), "origin/parent-a")
    reflog_file = main_wt / ".git" / "logs" / "refs" / "heads" / "child-noreflog"
    if reflog_file.exists():
        reflog_file.unlink()

    # 5. Local-only upstream tracking (branch.<local>.remote == ".")
    child_dot = tmp_path / "child-dot"
    g(main_wt, "worktree", "add", "-q", "--track", "-b", "child-dot", str(child_dot), "parent-a")
    assert g(child_dot, "config", "branch.child-dot.remote") == "."
    assert g(child_dot, "config", "branch.child-dot.merge") == "refs/heads/parent-a"

    # 6. Legitimately renamed branch (squash-merged, and also tested with explicit closed iid + open upstream PR, and pushed_with)
    ren_sq = tmp_path / "ren-sq"
    g(main_wt, "worktree", "add", "-q", "-b", "pushed-sq", str(ren_sq), "origin/main")
    (ren_sq / "sq.txt").write_text("sq\n")
    g(ren_sq, "add", "sq.txt")
    g(ren_sq, "commit", "-q", "-m", "squash work")
    g(ren_sq, "push", "-q", "-u", "origin", "pushed-sq")
    g(ren_sq, "branch", "-m", "pushed-sq", "local-sq")

    # 7. Upstream-only org branch for fork-clone test (exists on refs/remotes/upstream/org-feat, NOT origin/org-feat)
    org_wt = tmp_path / "org-wt"
    g(main_wt, "worktree", "add", "-q", "-b", "org-feat", str(org_wt), "origin/parent-a")
    g(org_wt, "push", "-q", "upstream", "org-feat")
    g(main_wt, "fetch", "-q", "upstream")

    # Merge parent-a (merge commit), squash-merge parent-b and pushed-sq, amend+force-push parent-c
    g(main_wt, "merge", "-q", "--no-ff", "parent-a", "-m", "Merge parent-a")
    g(main_wt, "merge", "-q", "--squash", "parent-b")
    g(main_wt, "commit", "-q", "-m", "Squash parent-b")
    g(main_wt, "merge", "-q", "--squash", "local-sq")
    g(main_wt, "commit", "-q", "-m", "Squash local-sq")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "fetch", "-q", "origin")

    g(child_reb_main, "rebase", "-q", "origin/main")

    g(parent_c, "commit", "-q", "--amend", "-m", "parent c2")
    parent_c_sha = g(parent_c, "rev-parse", "HEAD")
    g(parent_c, "push", "-q", "--force", "origin", "parent-c")
    g(main_wt, "fetch", "-q", "origin")
    g(child_reb_parent, "rebase", "-q", "origin/parent-c")

    rp = _gh_repo()
    rp.path, rp.remote, rp.base, rp.default, rp.head_repo = str(main_wt), "origin", "origin/main", "main", ""
    future_ms = int((time.time() + 3600) * 1000)
    pr_by_branch: dict[str, list[dict]] = {}
    pr_by_iid: dict[int, dict] = {}

    def fake_mrs(branch, iids=()):
        out = {m["iid"]: m for m in pr_by_branch.get(branch, [])}
        for iid in iids:
            if iid in pr_by_iid:
                out.setdefault(iid, pr_by_iid[iid])
        return sorted(out.values(), key=lambda m: -m["iid"])

    rp.mrs = fake_mrs
    rp.pushed_with = lambda m, tip: False
    rp.commit_recoverable = lambda sha: False

    def _mk_pr(iid, branch, state, sha):
        return {
            "label": f"#{iid}", "iid": iid, "state": state, "sha": sha, "source_branch": branch,
            "title": f"PR {iid}", "web_url": f"https://github.com/octo/app/pull/{iid}",
            "merged_at": future_ms if state == "merged" else None,
            "ended_at": future_ms if state in ("merged", "closed") else None,
            "target": "main", "strangers": False,
        }

    pr_by_branch["parent-a"] = [_mk_pr(401, "parent-a", "merged", parent_a_sha)]
    pr_by_branch["parent-b"] = [_mk_pr(402, "parent-b", "merged", parent_b_sha)]
    pr_by_branch["parent-c"] = [_mk_pr(403, "parent-c", "merged", parent_c_sha)]

    # 1. Fresh pushed stacked child (0 commits, pushed without -u): MUST stay kept by FRESH_HOURS (pushed_as_self=False)
    assert cleanup._lookup_branch(str(child_fp), "child-fresh-pushed", rp) == ("child-fresh-pushed", False)
    v_fp = cleanup.evaluate({"id": "fp", "path": str(child_fp), "branch": "refs/heads/child-fresh-pushed",
                             "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_fp[0] == "keep" and "fresh branch" in v_fp[1], v_fp

    # 2. Fresh stacked child rebased onto origin/main after parent-b squash-merged: MUST NOT delete as MR #402 merged
    v_rm = cleanup.evaluate({"id": "rm", "path": str(child_reb_main), "branch": "refs/heads/child-reb-main",
                             "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_rm[0] == "keep" and "#402" not in v_rm[1], v_rm

    # 3. Fresh stacked child rebased onto force-pushed parent-c before parent-c merged: MUST NOT delete as MR #403 merged
    v_rp = cleanup.evaluate({"id": "rp", "path": str(child_reb_parent), "branch": "refs/heads/child-reb-parent",
                             "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_rp[0] == "keep" and "#403" not in v_rp[1], v_rp

    # 4. Missing reflog on fresh stacked child: fails closed -> MUST NOT delete as MR #401 merged
    v_nr = cleanup.evaluate({"id": "nr", "path": str(child_noreflog), "branch": "refs/heads/child-noreflog",
                             "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_nr[0] == "keep" and "#401" not in v_nr[1], v_nr

    # 5. Local-only upstream (remote="."): looked up by own branch name with pushed_as_self=False -> kept as fresh
    assert cleanup._lookup_branch(str(child_dot), "child-dot", rp) == ("child-dot", False)
    v_dot = cleanup.evaluate({"id": "dot", "path": str(child_dot), "branch": "refs/heads/child-dot",
                              "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_dot[0] == "keep" and "#401" not in v_dot[1], v_dot

    # 6a. Explicit closed linkedPR iid on renamed branch MUST NOT hide an open PR on its upstream branch!
    pr_by_iid[100] = _mk_pr(100, "old-branch", "closed", "0" * 40)
    pr_by_branch["pushed-sq"] = [_mk_pr(200, "pushed-sq", "open", "a" * 40)]
    assert cleanup.evaluate(
        {"id": "rsq", "path": str(ren_sq), "branch": "refs/heads/local-sq", "linkedPR": 100}, rp, set(),
    ) == ("keep", "MR #200 is open")

    # 6b. Squash-merged renamed branch exercises _tip_in_finished_mrs's squash_landed path (strict_mr=True)
    pr_by_branch["pushed-sq"] = [_mk_pr(601, "pushed-sq", "merged", "1" * 40)]
    assert cleanup.evaluate({"id": "rsq", "path": str(ren_sq), "branch": "refs/heads/local-sq"}, rp, set()) == (
        "candidate", "MR #601 merged",
    )

    # 6c. Approved-by-me renamed branch exercises _pushed_head_safe path (strict_mr=True, bypassing squash_landed)
    pr_by_branch["pushed-sq"] = [_mk_pr(602, "pushed-sq", "approved by me", "2" * 40)]
    rp.pushed_with = lambda m, tip: m["iid"] == 602
    rp.commit_recoverable = lambda sha: True
    assert cleanup.evaluate({"id": "rsq", "path": str(ren_sq), "branch": "refs/heads/local-sq"}, rp, set()) == (
        "candidate", "MR #602 approved by me",
    )
    rp.pushed_with = lambda m, tip: False
    rp.commit_recoverable = lambda sha: False

    # 7. Fork clone: refs/remotes/upstream/org-feat MUST NOT be treated as user's own remote ref on origin
    fork_rp = _gh_repo()
    fork_rp.path, fork_rp.remote, fork_rp.base, fork_rp.default, fork_rp.head_repo = (
        str(main_wt), "upstream", "upstream/main", "main", "octo/app",
    )
    assert cleanup._lookup_branch(str(org_wt), "org-feat", fork_rp) == ("parent-a", False)

    # 8. _seed_from_mr_cache: matches open PR when source_branch == branch != lookup, and doesn't hide branch on lookup-only miss
    now = time.time()
    tip_sq = g(ren_sq, "rev-parse", "HEAD")
    cache_path = cleanup.greenlight.STATE / cleanup.greenlight.MR_CACHE
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({
        "mrs": {
            "github:octo/app#700": {
                "at": now,
                "mr": {"state": "opened", "source_branch": "local-sq", "sha": tip_sq,
                       "target_branch": "main", "author": {"username": "octo"}},
            },
        },
        "branches": {
            "github:octo/app:pushed-sq": {"at": now, "iid": None, "sha": tip_sq},
        },
    }))
    cleanup.clear_caches()
    seeded_open = cleanup._seed_from_mr_cache(rp, str(ren_sq), "local-sq", "pushed-sq", [700], tip_sq, now)
    assert seeded_open and seeded_open[0]["iid"] == 700
    assert cleanup._seed_from_mr_cache(rp, str(ren_sq), "local-sq", "pushed-sq", [], tip_sq, now) is None

    # 9. _prefetch sends both lookup and branch when lookup != branch
    prefetched: list[str] = []
    rp.prefetch = lambda names: prefetched.extend(names)
    cleanup._prefetch([{"id": "rsq", "repoId": "r1", "path": str(ren_sq), "branch": "refs/heads/local-sq"}], {"r1": rp})
    assert "pushed-sq" in prefetched and "local-sq" in prefetched

    # 10. Stacked child cut from origin/parent at S1, parent pushes S2, main advances, child runs `git merge origin/main`
    # (recording `Merge made`), then parent squash-merges onto main -> stacked_cut skips squash_landed -> MUST keep!
    p_merge = tmp_path / "parent-merge"
    g(main_wt, "worktree", "add", "-q", "-b", "parent-merge", str(p_merge), "origin/main")
    (p_merge / "pm1.txt").write_text("s1\n")
    g(p_merge, "add", "pm1.txt")
    g(p_merge, "commit", "-q", "-m", "s1")
    g(p_merge, "push", "-q", "-u", "origin", "parent-merge")

    child_merge = tmp_path / "child-merge-main"
    g(main_wt, "worktree", "add", "-q", "-b", "child-merge-main", str(child_merge), "origin/parent-merge")

    (p_merge / "pm2.txt").write_text("s2\n")
    g(p_merge, "add", "pm2.txt")
    g(p_merge, "commit", "-q", "-m", "s2")
    p_merge_s2 = g(p_merge, "rev-parse", "HEAD")
    g(p_merge, "push", "-q", "origin", "parent-merge")

    (main_wt / "other.txt").write_text("other\n")
    g(main_wt, "add", "other.txt")
    g(main_wt, "commit", "-q", "-m", "main advances")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "fetch", "-q", "origin")

    g(child_merge, "merge", "-q", "--no-edit", "origin/main")  # reflog records "Merge made"

    g(main_wt, "merge", "-q", "--squash", "parent-merge")
    g(main_wt, "commit", "-q", "-m", "Squash parent-merge")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "fetch", "-q", "origin")

    pr_by_branch["parent-merge"] = [_mk_pr(404, "parent-merge", "merged", p_merge_s2)]
    v_cm = cleanup.evaluate({"id": "cm", "path": str(child_merge), "branch": "refs/heads/child-merge-main",
                             "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_cm[0] == "keep" and "#404" not in v_cm[1], v_cm

    # 11. Stacked child commits WIP then runs `git reset --hard origin/parent` (0 commits after reset):
    # pre-reset commit must NOT count as ownership -> MUST keep when parent merges!
    child_reset0 = tmp_path / "child-reset-zero"
    g(main_wt, "worktree", "add", "-q", "-b", "child-reset-zero", str(child_reset0), "origin/parent-a")
    (child_reset0 / "wip.txt").write_text("wip\n")
    g(child_reset0, "add", "wip.txt")
    g(child_reset0, "commit", "-q", "-m", "wip")
    g(child_reset0, "reset", "-q", "--hard", "origin/parent-a")
    v_r0 = cleanup.evaluate({"id": "r0", "path": str(child_reset0), "branch": "refs/heads/child-reset-zero",
                             "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_r0[0] == "keep" and "#401" not in v_r0[1], v_r0

    # 12. Slash-named parent ending in a BASE_NAMES segment (`alice/dev`): child merges `origin/main` before parent
    # squash-merges -> must still be treated as stacked_cut=True (NOT base!) -> MUST keep!
    p_slash = tmp_path / "parent-alice-dev"
    g(main_wt, "worktree", "add", "-q", "-b", "alice/dev", str(p_slash), "origin/main")
    (p_slash / "ad1.txt").write_text("ad1\n")
    g(p_slash, "add", "ad1.txt")
    g(p_slash, "commit", "-q", "-m", "ad1")
    g(p_slash, "push", "-q", "-u", "origin", "alice/dev")
    child_slash = tmp_path / "child-alice-dev"
    g(main_wt, "worktree", "add", "-q", "-b", "child-alice-dev", str(child_slash), "origin/alice/dev")
    (p_slash / "ad2.txt").write_text("ad2\n")
    g(p_slash, "add", "ad2.txt")
    g(p_slash, "commit", "-q", "-m", "ad2")
    p_slash_s2 = g(p_slash, "rev-parse", "HEAD")
    g(p_slash, "push", "-q", "origin", "alice/dev")
    (main_wt / "other2.txt").write_text("other2\n")
    g(main_wt, "add", "other2.txt")
    g(main_wt, "commit", "-q", "-m", "main advances 2")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "fetch", "-q", "origin")
    g(child_slash, "merge", "-q", "--no-edit", "origin/main")
    g(main_wt, "merge", "-q", "--squash", "alice/dev")
    g(main_wt, "commit", "-q", "-m", "Squash alice/dev")
    g(main_wt, "push", "-q", "origin", "main")
    g(main_wt, "fetch", "-q", "origin")
    pr_by_branch["alice/dev"] = [_mk_pr(405, "alice/dev", "merged", p_slash_s2)]
    v_sl = cleanup.evaluate({"id": "sl", "path": str(child_slash), "branch": "refs/heads/child-alice-dev",
                             "createdAt": cleanup.NOW_MS}, rp, set())
    assert v_sl[0] == "keep" and "#405" not in v_sl[1], v_sl


def test_gitlab_open_mr_not_overwritten_by_not_mine_to_approve(gl_home, monkeypatch):
    """On GitLab, when local `feat-2` tracks `origin/feat` and names an open teammate MR `!55` where
    `user_can_approve=False`, `repo.mrs(lookup)`'s `open` state must beat `repo.mrs(branch, iids)`'s
    `not mine to approve` state so the active workspace is never deleted."""
    monkeypatch.setattr(cleanup.blocking, "cached", lambda: set())
    world = World([_mr(55, "opened", "feat", sha="h55", author="teammate")])
    world.cant.add(55)
    world.tree("/w/feat-2", tip="h55", merge="feat")
    wt = {"path": "/w/feat-2", "branch": "refs/heads/feat-2", "linkedGitLabMR": 55}
    assert _evaluate(world, wt) == ("keep", "MR !55 is open")


def test_transient_lookup_error_preserves_skipped_and_open_chief_question(gl_home, tmp_path):
    """Transient MR/repo/evaluation lookup errors must preserve cleanup_skipped.json entries and keep
    the open @cleanup Desk question unresolved until those workspaces can actually be checked."""
    wt1 = tmp_path / "ws1"
    wt2 = tmp_path / "ws2"
    wt1.mkdir()
    wt2.mkdir()
    skip_reason = "MR !1 merged, but local commits aren't in the MR head or any remote"

    # Pass 1: actionable skip writes cleanup_skipped.json and opens @cleanup
    rows_pass1 = [
        {"name": "ws1", "path": str(wt1), "tip": "abc123", "verdict": "skip", "reason": skip_reason},
        {"name": "ws2", "path": str(wt2), "tip": "def456", "verdict": "skip", "reason": "MR !2 merged, but has uncommitted/untracked changes"},
    ]
    with mock.patch.object(cleanup, "git", return_value=""):
        cleanup.ask_chief(rows_pass1)
    skipped = json.loads((cleanup.greenlight.STATE / "cleanup_skipped.json").read_text())
    assert set(skipped) == {str(wt1), str(wt2)}
    assert skipped[str(wt1)]["code"] == "local_commits"
    assert "@cleanup" in cleanup.greenlight.pinged()

    # Pass 2a: ws2 (previously skipped) and ws3 (new) hit transient MR lookup failures containing ", but "
    # while ws1 remains actionable -> ws2 preserved & carried in @cleanup ws; ws3 excluded; no error text pinged
    rows_partial = [
        {"name": "ws1", "path": str(wt1), "tip": "abc123", "verdict": "skip", "reason": skip_reason},
        {"name": "ws2", "path": str(wt2), "tip": "def456", "verdict": "skip",
         "reason": "MR lookup failed: request succeeded, but response was invalid"},
        {"name": "ws3", "path": str(tmp_path / "ws3"), "tip": "ghi789", "verdict": "skip",
         "reason": "MR lookup failed: request succeeded, but response was invalid"},
    ]
    with mock.patch.object(cleanup, "git", return_value=""):
        cleanup.ask_chief(rows_partial)
    skipped = json.loads((cleanup.greenlight.STATE / "cleanup_skipped.json").read_text())
    assert set(skipped) == {str(wt1), str(wt2)}
    assert skipped[str(wt2)]["code"] == "dirty"
    latest_ping = [e for e in cleanup.greenlight.outbox_events() if e.get("key") == "@cleanup" and "text" in e][-1]
    assert latest_ping["ws"] == ["ws1", "ws2"]
    assert "ws3" not in latest_ping["text"]
    assert "MR lookup failed:" not in latest_ping["text"]

    # Pass 2b: every skipped workspace fails lookup (MR lookup / repo / error / unknown repo) -> preserved & NOT resolved
    for err_reason in (
        "MR lookup failed: API rate limit exceeded",
        "MR lookup failed: request succeeded, but response was invalid",
        "repo: git fetch failed: offline",
        "error: timeout",
        "unknown repo",
    ):
        rows_err = [{"name": "ws1", "path": str(wt1), "tip": "abc123", "verdict": "skip", "reason": err_reason}]
        cleanup.ask_chief(rows_err)
        skipped = json.loads((cleanup.greenlight.STATE / "cleanup_skipped.json").read_text())
        assert list(skipped) == [str(wt1)], err_reason
        assert skipped[str(wt1)]["code"] == "local_commits", err_reason
        assert "@cleanup" in cleanup.greenlight.pinged(), err_reason
        assert not any(e.get("resolve") == "@cleanup" for e in cleanup.greenlight.outbox_events()), err_reason

    # Pass 2c: transient read OSError on cleanup_skipped.json must NOT overwrite the existing file or resolve @cleanup
    skipped_path = cleanup.greenlight.STATE / "cleanup_skipped.json"
    before_bytes = skipped_path.read_text()
    orig_read_text = cleanup.Path.read_text

    def fail_skipped_read(self, *args, **kwargs):
        if self == skipped_path:
            raise PermissionError("transient read failure")
        return orig_read_text(self, *args, **kwargs)

    with mock.patch.object(cleanup.Path, "read_text", fail_skipped_read):
        with pytest.raises(PermissionError):
            cleanup.save_skipped([{"name": "ws1", "path": str(wt1), "tip": "abc123", "verdict": "skip",
                                   "reason": "MR lookup failed: API rate limit exceeded"}])
        cleanup.ask_chief([{"name": "ws1", "path": str(wt1), "tip": "abc123", "verdict": "skip",
                            "reason": "MR lookup failed: API rate limit exceeded"}])
    assert skipped_path.read_text() == before_bytes
    assert "@cleanup" in cleanup.greenlight.pinged()
    assert not any(e.get("resolve") == "@cleanup" for e in cleanup.greenlight.outbox_events())

    # Pass 2d: write OSError on cleanup_skipped.json still preserves @cleanup and merges only once
    with (
        mock.patch.object(cleanup, "_write_skipped_file", side_effect=OSError("disk full")),
        mock.patch.object(cleanup, "_merge_skipped", wraps=cleanup._merge_skipped) as spy_merge,
    ):
        cleanup.ask_chief([{"name": "ws1", "path": str(wt1), "tip": "abc123", "verdict": "skip",
                            "reason": "MR lookup failed: API rate limit exceeded"}])
    assert spy_merge.call_count == 1
    assert "@cleanup" in cleanup.greenlight.pinged()
    assert not any(e.get("resolve") == "@cleanup" for e in cleanup.greenlight.outbox_events())

    # Pass 3: once lookup succeeds and workspace is clean/candidate, skipped file clears and @cleanup resolves
    cleanup.ask_chief([{"name": "ws1", "path": str(wt1), "tip": "abc123", "verdict": "candidate", "reason": "MR !1 merged"}])
    assert json.loads((cleanup.greenlight.STATE / "cleanup_skipped.json").read_text()) == {}
    assert "@cleanup" not in cleanup.greenlight.pinged()
    assert any(e.get("resolve") == "@cleanup" for e in cleanup.greenlight.outbox_events())

    # Pass 4: name-only rows (no path in cleanup_skipped.json) survive partial lookup failures before recovery
    cleanup.ask_chief([
        {"name": "ws-nopath-1", "verdict": "skip", "reason": skip_reason},
        {"name": "ws-nopath-2", "verdict": "skip", "reason": "MR !2 merged, but has uncommitted/untracked changes"},
    ])
    assert "@cleanup" in cleanup.greenlight.pinged()
    resolves_before = sum(1 for e in cleanup.greenlight.outbox_events() if e.get("resolve") == "@cleanup")
    # Pass 4a: ws-nopath-1 stays actionable while ws-nopath-2 fails lookup -> narrower @cleanup ping emitted
    cleanup.ask_chief([
        {"name": "ws-nopath-1", "verdict": "skip", "reason": skip_reason},
        {"name": "ws-nopath-2", "verdict": "skip", "reason": "MR lookup failed: API rate limit exceeded"},
    ])
    # Pass 4b: ws-nopath-1 clears while ws-nopath-2 still fails lookup -> must NOT prematurely resolve @cleanup
    cleanup.ask_chief([
        {"name": "ws-nopath-1", "verdict": "candidate", "reason": "MR !1 merged"},
        {"name": "ws-nopath-2", "verdict": "skip", "reason": "MR lookup failed: API rate limit exceeded"},
    ])
    assert "@cleanup" in cleanup.greenlight.pinged()
    assert sum(1 for e in cleanup.greenlight.outbox_events() if e.get("resolve") == "@cleanup") == resolves_before
    # Pass 4c: once ws-nopath-2 recovers and clears -> @cleanup resolves
    cleanup.ask_chief([
        {"name": "ws-nopath-1", "verdict": "candidate", "reason": "MR !1 merged"},
        {"name": "ws-nopath-2", "verdict": "candidate", "reason": "MR !2 merged"},
    ])
    assert "@cleanup" not in cleanup.greenlight.pinged()
    assert sum(1 for e in cleanup.greenlight.outbox_events() if e.get("resolve") == "@cleanup") == resolves_before + 1

    # Pass 5: workspace cleared in an earlier pass must NOT block @cleanup resolution on a later unrelated lookup error
    cleanup.ask_chief([
        {"name": "ws-cleared", "verdict": "skip", "reason": skip_reason},
        {"name": "ws-still", "verdict": "skip", "reason": "MR !2 merged, but has uncommitted/untracked changes"},
    ])
    assert "@cleanup" in cleanup.greenlight.pinged()
    resolves_before = sum(1 for e in cleanup.greenlight.outbox_events() if e.get("resolve") == "@cleanup")
    # Pass 5b: ws-cleared clears while ws-still stays actionable -> ws-cleared retired from @cleanup
    cleanup.ask_chief([
        {"name": "ws-cleared", "verdict": "keep", "reason": "MR !99 is open"},
        {"name": "ws-still", "verdict": "skip", "reason": "MR !2 merged, but has uncommitted/untracked changes"},
    ])
    # Pass 5c: ws-still clears while ws-cleared hits an unrelated lookup error -> @cleanup MUST resolve
    cleanup.ask_chief([
        {"name": "ws-cleared", "verdict": "skip", "reason": "MR lookup failed: timeout"},
        {"name": "ws-still", "verdict": "candidate", "reason": "MR !2 merged"},
    ])
    assert "@cleanup" not in cleanup.greenlight.pinged()
    assert sum(1 for e in cleanup.greenlight.outbox_events() if e.get("resolve") == "@cleanup") == resolves_before + 1


@pytest.mark.parametrize("use_paths", [False, True])
def test_ask_chief_alternating_partial_recovery_retires_cleared_names(gl_home, tmp_path, use_paths):
    """When left is empty during partial recovery, cleared workspaces are retired so a later unrelated
    lookup failure on them does not keep @cleanup stuck open."""
    wt1 = tmp_path / "alt-a"
    wt2 = tmp_path / "alt-b"
    wt1.mkdir()
    wt2.mkdir()
    skip_reason = "MR !1 merged, but local commits aren't in the MR head or any remote"
    a_row = {"name": "alt-a", **({"path": str(wt1), "tip": "abc123"} if use_paths else {})}
    b_row = {"name": "alt-b", **({"path": str(wt2), "tip": "def456"} if use_paths else {})}

    with mock.patch.object(cleanup, "git", return_value=""):
        cleanup.ask_chief([
            {**a_row, "verdict": "skip", "reason": skip_reason},
            {**b_row, "verdict": "skip", "reason": "MR !2 merged, but has uncommitted/untracked changes"},
        ])
    assert "@cleanup" in cleanup.greenlight.pinged()
    # alt-a clears while alt-b fails lookup (left is empty) -> alt-a retired, @cleanup stays open for alt-b
    cleanup.ask_chief([
        {**a_row, "verdict": "keep", "reason": "MR !99 is open"},
        {**b_row, "verdict": "skip", "reason": "MR lookup failed: timeout"},
    ])
    assert "@cleanup" in cleanup.greenlight.pinged()
    assert not any(e.get("resolve") == "@cleanup" for e in cleanup.greenlight.outbox_events())
    # alt-b clears while alt-a hits an unrelated lookup error -> @cleanup MUST resolve
    cleanup.ask_chief([
        {**a_row, "verdict": "skip", "reason": "MR lookup failed: timeout"},
        {**b_row, "verdict": "candidate", "reason": "MR !2 merged"},
    ])
    assert "@cleanup" not in cleanup.greenlight.pinged()
    assert any(e.get("resolve") == "@cleanup" for e in cleanup.greenlight.outbox_events())


def test_ask_chief_preserves_text_on_supersede_same_names_and_chief_state_io_errors(gl_home, tmp_path):
    """3-workspace supersede keeps carried skips visible in text; duplicate display names across repos
    both stay in @cleanup; and read/write/corrupt failures on cleanup_chief.json fall back to outbox."""
    skip_commits = "MR !1 merged, but local commits aren't in the MR head or any remote"
    skip_dirty = "MR !2 merged, but has uncommitted/untracked changes"

    # 1) 3-workspace partial lookup failure keeps preserved skip visible in superseded question text
    cleanup.ask_chief([
        {"name": "tri-1", "verdict": "skip", "reason": skip_commits},
        {"name": "tri-2", "verdict": "skip", "reason": skip_dirty},
        {"name": "tri-3", "verdict": "skip", "reason": skip_commits},
    ])
    cleanup.ask_chief([
        {"name": "tri-1", "verdict": "candidate", "reason": "MR !1 merged"},
        {"name": "tri-2", "verdict": "skip", "reason": "MR lookup failed: timeout"},
        {"name": "tri-3", "verdict": "skip", "reason": skip_commits},
    ])
    latest_tri = [e for e in cleanup.greenlight.outbox_events() if e.get("key") == "@cleanup" and "text" in e][-1]
    assert set(latest_tri["ws"]) == {"tri-2", "tri-3"}
    assert "tri-2" in latest_tri["text"] and "tri-3" in latest_tri["text"]
    assert "tri-1" not in latest_tri["text"]
    assert "MR lookup failed:" not in latest_tri["text"]

    # 2) Read OSError on cleanup_chief.json during partial recovery falls back to outbox and leaves file intact
    chief_path = cleanup.greenlight.STATE / "cleanup_chief.json"
    before_chief = chief_path.read_text()
    orig_read_text = cleanup.Path.read_text

    def fail_chief_read(self, *args, **kwargs):
        if self == chief_path:
            raise PermissionError("transient chief read failure")
        return orig_read_text(self, *args, **kwargs)

    with mock.patch.object(cleanup.Path, "read_text", fail_chief_read):
        cleanup.ask_chief([
            {"name": "tri-3", "verdict": "skip", "reason": skip_commits},
            {"name": "tri-2", "verdict": "skip", "reason": "MR lookup failed: timeout"},
            {"name": "tri-4", "verdict": "skip", "reason": skip_dirty},
        ])
    assert chief_path.read_text() == before_chief
    latest_ro = [e for e in cleanup.greenlight.outbox_events() if e.get("key") == "@cleanup" and "text" in e][-1]
    assert set(latest_ro["ws"]) == {"tri-2", "tri-3", "tri-4"}
    assert "tri-2" in latest_ro["text"]

    # 3) Corrupt JSON in cleanup_chief.json falls back to outbox instead of prematurely resolving
    chief_path.write_text("{not valid json")
    cleanup.ask_chief([
        {"name": "tri-2", "verdict": "skip", "reason": "MR lookup failed: timeout"},
        {"name": "tri-3", "verdict": "candidate", "reason": "MR !1 merged"},
        {"name": "tri-4", "verdict": "candidate", "reason": "MR !2 merged"},
    ])
    assert "@cleanup" in cleanup.greenlight.pinged()

    # Clear @cleanup (writes empty cleanup_chief.json)
    cleanup.ask_chief([{"name": "tri-2", "verdict": "candidate", "reason": "MR !2 merged"}])
    assert "@cleanup" not in cleanup.greenlight.pinged()

    # 4) Failed write to cleanup_chief.json leaving stale empty state must NOT prematurely resolve on next lookup error
    orig_write_state = cleanup._write_state_json

    def fail_chief_write(path, data):
        if path == chief_path:
            raise OSError("disk full")
        return orig_write_state(path, data)

    with mock.patch.object(cleanup, "_write_state_json", side_effect=fail_chief_write):
        cleanup.ask_chief([{"name": "stale-a", "verdict": "skip", "reason": skip_commits}])
    assert "@cleanup" in cleanup.greenlight.pinged()
    cleanup.ask_chief([{"name": "stale-a", "verdict": "skip", "reason": "MR lookup failed: timeout"}])
    assert "@cleanup" in cleanup.greenlight.pinged()
    # Replacement ping while write fails (stale-a clears, stale-b opens): stale-b survives subsequent lookup failure
    with mock.patch.object(cleanup, "_write_state_json", side_effect=fail_chief_write):
        cleanup.ask_chief([
            {"name": "stale-a", "verdict": "candidate", "reason": "MR !1 merged"},
            {"name": "stale-b", "verdict": "skip", "reason": skip_dirty},
        ])
    cleanup.ask_chief([
        {"name": "stale-a", "verdict": "candidate", "reason": "MR !1 merged"},
        {"name": "stale-b", "verdict": "skip", "reason": "MR lookup failed: timeout"},
    ])
    assert "@cleanup" in cleanup.greenlight.pinged()
    cleanup.ask_chief([{"name": "stale-b", "verdict": "candidate", "reason": "MR !2 merged"}])
    assert "@cleanup" not in cleanup.greenlight.pinged()

    # 5) Two repos with the same workspace displayName keep both skip lines and preserve independently on lookup error
    repo_a = tmp_path / "repo-a" / "fix"
    repo_b = tmp_path / "repo-b" / "fix"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    with mock.patch.object(cleanup, "git", return_value=""):
        cleanup.ask_chief([
            {"name": "fix", "path": str(repo_a), "tip": "aaa", "verdict": "skip", "reason": skip_commits},
            {"name": "fix", "path": str(repo_b), "tip": "bbb", "verdict": "skip", "reason": skip_dirty},
        ])
    latest_dup = [e for e in cleanup.greenlight.outbox_events() if e.get("key") == "@cleanup" and "text" in e][-1]
    assert skip_commits in latest_dup["text"]
    assert skip_dirty in latest_dup["text"]
    # repo_b fails lookup while repo_a remains actionable -> both reasons stay preserved
    with mock.patch.object(cleanup, "git", return_value=""):
        cleanup.ask_chief([
            {"name": "fix", "path": str(repo_a), "tip": "aaa", "verdict": "skip", "reason": skip_commits},
            {"name": "fix", "path": str(repo_b), "tip": "bbb", "verdict": "skip", "reason": "MR lookup failed: timeout"},
        ])
    chief_data = json.loads(chief_path.read_text())
    assert f"path:{repo_a}" in chief_data["entries"]
    assert f"path:{repo_b}" in chief_data["entries"]
    assert skip_dirty in chief_data["entries"][f"path:{repo_b}"]["line"]


def test_post_merge_steps_skip_others_mrs_and_detached_review_checkouts(gl_home, monkeypatch):
    """Post-merge lifecycle steps apply only to your own MRs, never to someone else's merged MR or
    detached-HEAD review checkouts (which greenlight.py never scans into last.json)."""
    (cleanup.greenlight.STATE / "lifecycles").mkdir(exist_ok=True)
    (cleanup.greenlight.STATE / "lifecycles/gizmos.md").write_text(
        "# gizmos\n\n1. `merge` — x\n2. `deploy` — Prod runs it. Done: `signoff`\n"
    )
    (cleanup.greenlight.STATE / "last.json").write_text(json.dumps({"rows": []}))
    cleanup.clear_caches()

    # GitHub: detached-HEAD review checkout and branch review checkout of someone else's merged PR
    gh_prs = [
        _gh_pr(123, "MERGED", "teammate/fix", head_oid="h123") | {"author": {"login": "teammate"}},
        _gh_pr(126, "MERGED", "my-deploy", head_oid="h126") | {"author": {"login": "gh-me"}},
        _gh_pr(127, "MERGED", "my-older-deploy", head_oid="h127") | {"author": {"login": "gh-me"}},
        _gh_pr(128, "MERGED", "teammate/newer", head_oid="h128") | {"author": {"login": "teammate"}},
        _gh_pr(129, "MERGED", "my-newer-deploy", head_oid="h129") | {"author": {"login": "gh-me"}},
        _gh_pr(131, "CLOSED", "my-closed-newer", head_oid="h131") | {"author": {"login": "gh-me"}},
    ]
    gh_world = _gh_world(gh_prs)
    gh_world.tree("/w/review-123", tip="h123")
    gh_world.tree("/w/mr-123", tip="h123")
    gh_world.tree("/w/my-deploy", tip="h126", merge="my-deploy")
    gh_world.tree("/w/review-own-126", tip="h126")
    gh_world.tree("/w/linked-127", tip="h127")
    gh_rp = _gh_repo("acme/gizmos")

    assert _evaluate(
        gh_world,
        {"path": "/w/review-123", "branch": "", "comment": "Review #123: teammate fix"},
        gh_rp,
    ) == ("candidate", "MR #123 merged")
    # Independent _is_detached_review coverage: detached "Review #126" of own merged PR clears post-merge
    assert _evaluate(
        gh_world,
        {"path": "/w/review-own-126", "branch": "", "comment": "Review #126: self review"},
        gh_rp,
    ) == ("candidate", "MR #126 merged")
    # Matching explicit link + Review comment clears post-merge
    assert _evaluate(
        gh_world,
        {"path": "/w/review-own-126", "branch": "", "comment": "Review #126: self review", "linkedPR": {"number": 126}},
        gh_rp,
    ) == ("candidate", "MR #126 merged")
    # Stale "Review #123" comment on a detached checkout linked to own newer PR #126 MUST NOT bypass #126's post-merge
    assert _evaluate(
        gh_world,
        {"path": "/w/review-own-126", "branch": "", "comment": "Review #123: old review", "linkedPR": 126},
        gh_rp,
    ) == ("keep", "MR #126 merged, still to do: deploy")
    # Reverse numbering order: linkedPR=127 (own older PR, HEAD=h127) + stale "Review #129"/"#128"/"#131" (merged or closed)
    for linked_val in (127, {"number": 127}):
        assert _evaluate(
            gh_world,
            {"path": "/w/linked-127", "branch": "", "comment": "Review #129: stale", "linkedPR": linked_val},
            gh_rp,
        ) == ("keep", "MR #127 merged, still to do: deploy")
        assert _evaluate(
            gh_world,
            {"path": "/w/linked-127", "branch": "", "comment": "Review #128: stale teammate", "linkedPR": linked_val},
            gh_rp,
        ) == ("keep", "MR #127 merged, still to do: deploy")
        assert _evaluate(
            gh_world,
            {"path": "/w/linked-127", "branch": "", "comment": "Review #131: stale closed", "linkedPR": linked_val},
            gh_rp,
        ) == ("keep", "MR #127 merged, still to do: deploy")
    # Wrong forge prefix ("!" on GitHub) MUST NOT bypass post-merge
    assert _evaluate(
        gh_world,
        {"path": "/w/review-own-126", "branch": "", "comment": "Review !126: wrong forge", "linkedPR": 126},
        gh_rp,
    ) == ("keep", "MR #126 merged, still to do: deploy")
    assert _evaluate(
        gh_world,
        {"path": "/w/mr-123", "branch": "refs/heads/mr-123"},
        gh_rp,
    ) == ("candidate", "MR #123 merged")
    # Your own merged non-detached PR with unfinished post-merge step IS still kept
    assert _evaluate(
        gh_world,
        {"path": "/w/my-deploy", "branch": "refs/heads/my-deploy"},
        gh_rp,
    ) == ("keep", "MR #126 merged, still to do: deploy")

    # GitLab: per-host `glab api user` identity (even when ME/greenlight._me() differs, e.g. GitHub fallback)
    monkeypatch.setattr(cleanup, "ME", "gh-only-user")
    monkeypatch.setattr(cleanup.greenlight, "_me", lambda: "gh-only-user")
    gl_world = World(
        [
            _mr(124, "merged", "teammate/gl-fix", sha="h124", author="teammate"),
            _mr(125, "merged", "my-gl-deploy", sha="h125", author="gl-self"),
            _mr(129, "merged", "teammate/newer", sha="h129", author="teammate"),
            _mr(131, "closed", "my-closed-newer", sha="h131", author="gl-self"),
        ],
        me="gl-self",
    )
    gl_world.tree("/w/review-gl-124", tip="h124")
    gl_world.tree("/w/mr-124", tip="h124")
    gl_world.tree("/w/my-gl-deploy", tip="h125", merge="my-gl-deploy")
    gl_world.tree("/w/review-gl-125", tip="h125")
    gl_world.tree("/w/linked-gl-125", tip="h125")
    gl_rp = _repo("acme/gizmos")
    gl_rp.host = "gitlab.internal"
    gl_rp._forge = "gitlab"

    assert _evaluate(
        gl_world,
        {"path": "/w/review-gl-124", "branch": "", "comment": "Review !124: teammate fix"},
        gl_rp,
    ) == ("candidate", "MR !124 merged")
    assert _evaluate(
        gl_world,
        {"path": "/w/review-gl-125", "branch": "", "comment": "Review !125: self review"},
        gl_rp,
    ) == ("candidate", "MR !125 merged")
    assert _evaluate(
        gl_world,
        {"path": "/w/review-gl-124", "branch": None, "linkedGitLabMR": 124},
        gl_rp,
    ) == ("candidate", "MR !124 merged")
    assert _evaluate(
        gl_world,
        {"path": "/w/mr-124", "branch": "refs/heads/mr-124"},
        gl_rp,
    ) == ("candidate", "MR !124 merged")
    # Your own merged non-detached MR on self-hosted GitLab IS kept even though ME differs from gl-self
    assert _evaluate(
        gl_world,
        {"path": "/w/my-gl-deploy", "branch": "refs/heads/my-gl-deploy"},
        gl_rp,
    ) == ("keep", "MR !125 merged, still to do: deploy")
    assert ["glab", "api", "--hostname", "gitlab.internal", "user"] in gl_world.calls
    # GitLab reverse numbering order: linkedGitLabMR=125 (own) + stale "Review !129" (merged) or "!131" (closed)
    for stale_comment in ("Review !129: stale", "Review !131: stale closed"):
        assert _evaluate(
            gl_world,
            {"path": "/w/linked-gl-125", "branch": "", "comment": stale_comment, "linkedGitLabMR": 125},
            gl_rp,
        ) == ("keep", "MR !125 merged, still to do: deploy")


def test_forge_identity_caching_and_malformed_responses(gl_home):
    """Identity lookup failures fail closed, are cached per Repo/scan to avoid serial timeouts,
    retry on the next scan, and reject empty/malformed successful API payloads."""
    (cleanup.greenlight.STATE / "lifecycles").mkdir(exist_ok=True)
    (cleanup.greenlight.STATE / "lifecycles/gizmos.md").write_text(
        "# gizmos\n\n1. `merge` — x\n2. `deploy` — Prod runs it. Done: `signoff`\n"
    )
    (cleanup.greenlight.STATE / "last.json").write_text(json.dumps({"rows": []}))
    cleanup.clear_caches()

    # GitHub: fail closed when `gh api user` fails (bounded to 1 call per Repo), while detached matching Review still clears
    gh_prs = [_gh_pr(123, "MERGED", "teammate/fix", head_oid="h123") | {"author": {"login": "teammate"}}]
    gh_err_world = _gh_world(gh_prs)
    gh_err_world.tree("/w/mr-123", tip="h123")
    gh_err_world.tree("/w/mr-123-b", tip="h123")
    gh_err_world.tree("/w/review-123", tip="h123")
    orig_run = gh_err_world.run
    gh_user_calls = 0

    def fail_user(cmd, **kw):
        nonlocal gh_user_calls
        if cmd[:2] == ["gh", "api"] and cmd[-1] == "user":
            gh_user_calls += 1
            raise RuntimeError("rate limit")
        return orig_run(cmd, **kw)

    gh_err_world.run = fail_user
    gh_err_rp = _gh_repo("acme/gizmos")
    assert _evaluate(
        gh_err_world,
        {"path": "/w/mr-123", "branch": "refs/heads/mr-123"},
        gh_err_rp,
    ) == ("keep", "MR #123 merged, still to do: deploy")
    assert _evaluate(
        gh_err_world,
        {"path": "/w/mr-123-b", "branch": "refs/heads/mr-123"},
        gh_err_rp,
    ) == ("keep", "MR #123 merged, still to do: deploy")
    assert gh_user_calls == 1
    assert _evaluate(
        gh_err_world,
        {"path": "/w/review-123", "branch": "", "comment": "Review #123: teammate fix"},
        gh_err_rp,
    ) == ("candidate", "MR #123 merged")

    # Malformed/empty/whitespace/padded/non-printable/syntax-invalid GitHub `gh api user` responses fail closed
    bad_gh_logins = (
        "", "   ", "\t\n", " gh-me ", "gh-me ", " gh-me", "gh-me\n", "gh\tme",
        "gh-me\x00", "gh-me\u200b", "gh-me\ufffd", "gh-me/", "gh-me/invalid", "@gh-me",
        "_", "_gh-me", "a--b", "owner_a_b", "owner_x", "owner_ac-me", "a" * 40, "app/dependabot", 123, None,
    )
    for bad_login in bad_gh_logins:
        gh_bad_prs = [
            _gh_pr(123, "MERGED", "teammate/fix", head_oid="h123") | {"author": {"login": "teammate"}},
            _gh_pr(130, "OPEN", "open-pr", head_oid="h130") | {"author": {"login": "teammate"}, "latestReviews": []},
        ]
        gh_bad_world = _gh_world(gh_bad_prs)
        gh_bad_world.tree("/w/mr-123", tip="h123")
        gh_bad_world.tree("/w/open-130", tip="h130", merge="open-pr")
        orig_bad_run = gh_bad_world.run

        def bad_gh_user(cmd, _orig=orig_bad_run, _bad=bad_login, **kw):
            if cmd[:2] == ["gh", "api"] and cmd[-1] == "user":
                payload = [] if _bad is None else {"login": _bad}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            return _orig(cmd, **kw)

        gh_bad_world.run = bad_gh_user
        assert _evaluate(
            gh_bad_world,
            {"path": "/w/mr-123", "branch": "refs/heads/mr-123"},
            _gh_repo("acme/gizmos"),
        ) == ("keep", "MR #123 merged, still to do: deploy")
        assert _evaluate(
            gh_bad_world,
            {"path": "/w/open-130", "branch": "refs/heads/open-pr"},
            _gh_repo("acme/gizmos"),
        ) == ("skip", "MR lookup failed: missing GitHub login")

    # Malformed/whitespace/padded/non-printable/syntax-invalid/case-matching PR author (and non-dict author) fails closed
    bad_gh_authors = (
        {"login": ""}, {"login": "   "}, {"login": " gh-me "}, {"login": "gh-me "},
        {"login": "teammate\n"}, {"login": "gh-me\x00"}, {"login": "gh-me\u200b"}, {"login": "gh-me\ufffd"},
        {"login": "gh-me/"}, {"login": "@gh-me"}, {"login": "app/"}, {"login": "_"}, {"login": "a--b"},
        {"login": "owner_a_b"}, {"login": "owner_x"}, {"login": "owner_ac-me"},
        {"login": "a" * 40}, {"login": "GH-ME"}, {"login": None}, {"login": 123}, "teammate", 123, None,
    )
    for bad_author in bad_gh_authors:
        gh_auth_prs = [_gh_pr(126, "MERGED", "my-deploy", head_oid="h126") | {"author": bad_author}]
        gh_auth_world = _gh_world(gh_auth_prs)
        gh_auth_world.tree("/w/my-deploy", tip="h126", merge="my-deploy")
        assert _evaluate(
            gh_auth_world,
            {"path": "/w/my-deploy", "branch": "refs/heads/my-deploy"},
            _gh_repo("acme/gizmos"),
        ) == ("keep", "MR #126 merged, still to do: deploy")

    # Valid GitHub bot & EMU PR authors still clear post-merge, while matching bot alias (`dependabot[bot]` == `app/dependabot`) stays kept
    for other_login in ("dependabot[bot]", "app/dependabot", "alice_acme"):
        gh_bot_prs = [_gh_pr(126, "MERGED", "bot-bump", head_oid="h126") | {"author": {"login": other_login}}]
        gh_bot_world = _gh_world(gh_bot_prs)
        gh_bot_world.tree("/w/bot-bump", tip="h126", merge="bot-bump")
        assert _evaluate(
            gh_bot_world,
            {"path": "/w/bot-bump", "branch": "refs/heads/bot-bump"},
            _gh_repo("acme/gizmos"),
        ) == ("candidate", "MR #126 merged")
    gh_bot_self = _gh_repo("acme/gizmos")
    gh_bot_self._gh_me = "dependabot[bot]"
    assert gh_bot_self.is_others_mr({"author": "app/dependabot"}) is False
    assert gh_bot_self.is_others_mr({"author": "app/renovate"}) is True
    gh_emu_self = _gh_repo("acme/gizmos")
    gh_emu_self._gh_me = "alice_acme"
    assert gh_emu_self.is_others_mr({"author": "ALICE_ACME"}) is False
    assert gh_emu_self.is_others_mr({"author": "bob_acme"}) is True

    # GitLab: fail closed when `glab api user` fails (bounded to 1 call per Repo, retried on fresh Repo)
    gl_err_world = World([_mr(124, "merged", "teammate/gl-fix", sha="h124", author="teammate")], me="gl-self")
    gl_err_world.tree("/w/mr-124", tip="h124")
    gl_err_world.tree("/w/mr-124-b", tip="h124")
    gl_err_world.tree("/w/mr-124-c", tip="h124")
    orig_gl_run = gl_err_world.run
    gl_user_calls = 0

    def fail_gl_user(cmd, **kw):
        nonlocal gl_user_calls
        if cmd[0] == "glab" and cmd[-1] == "user":
            gl_user_calls += 1
            raise RuntimeError("glab offline")
        return orig_gl_run(cmd, **kw)

    gl_err_world.run = fail_gl_user
    gl_err_rp = _repo("acme/gizmos")
    for p in ("/w/mr-124", "/w/mr-124-b", "/w/mr-124-c"):
        assert _evaluate(gl_err_world, {"path": p, "branch": "refs/heads/mr-124"}, gl_err_rp) == (
            "keep",
            "MR !124 merged, still to do: deploy",
        )
    assert gl_user_calls == 1
    gl_err_world.run = orig_gl_run
    assert _evaluate(gl_err_world, {"path": "/w/mr-124", "branch": "refs/heads/mr-124"}, _repo("acme/gizmos")) == (
        "candidate",
        "MR !124 merged",
    )

    # Malformed/empty/whitespace/padded/non-printable/syntax-invalid GitLab `glab api user` responses fail closed
    bad_gl_users = (
        "", "   ", "\t\n", " gl-self ", "gl-self ", " gl-self", "gl-self\n", "gl\tself",
        "gl-self\x00", "gl-self\u200b", "gl-self\ufffd", "gl-self/", "@gl-self", "app/bot",
        ".gl-self", "gl..self", "_", "gl-self-", "a.-b", "gl-self.git", "gl-self.atom", "a" * 256, None,
    )
    for bad_user in bad_gl_users:
        gl_bad_world = World([_mr(124, "merged", "teammate/gl-fix", sha="h124", author="teammate")], me=bad_user)
        gl_bad_world.tree("/w/mr-124", tip="h124")
        assert _evaluate(gl_bad_world, {"path": "/w/mr-124", "branch": "refs/heads/mr-124"}, _repo("acme/gizmos")) == (
            "keep",
            "MR !124 merged, still to do: deploy",
        )

    # Malformed/whitespace/padded/non-printable/syntax-invalid/case-matching GitLab MR author (and non-dict author) fails closed
    bad_gl_authors = (
        {"username": ""}, {"username": "   "}, {"username": " gl-self "}, {"username": "gl-self "},
        {"username": "teammate\n"}, {"username": "gl-self\x00"}, {"username": "gl-self\u200b"}, {"username": "gl-self\ufffd"},
        {"username": "gl-self/"}, {"username": "@gl-self"}, {"username": "app/dependabot"}, {"username": "a..b"},
        {"username": "_"}, {"username": "gl-self-"}, {"username": "a.-b"},
        {"username": "gl-self.git"}, {"username": "gl-self.atom"}, {"username": "a" * 256},
        {"username": "GL-SELF"}, {"username": None}, {"username": 123}, "teammate", 123, None,
    )
    for bad_author in bad_gl_authors:
        gl_mr = _mr(125, "merged", "my-gl-deploy", sha="h125") | {"author": bad_author}
        gl_auth_world = World([gl_mr], me="gl-self")
        gl_auth_world.tree("/w/my-gl-deploy", tip="h125", merge="my-gl-deploy")
        assert _evaluate(gl_auth_world, {"path": "/w/my-gl-deploy", "branch": "refs/heads/my-gl-deploy"}, _repo("acme/gizmos")) == (
            "keep",
            "MR !125 merged, still to do: deploy",
        )

    # Valid dotted GitLab teammate username still clears post-merge
    gl_dotted = World([_mr(125, "merged", "peer-fix", sha="h125", author="alice.smith")], me="gl-self")
    gl_dotted.tree("/w/peer-fix", tip="h125", merge="peer-fix")
    assert _evaluate(gl_dotted, {"path": "/w/peer-fix", "branch": "refs/heads/peer-fix"}, _repo("acme/gizmos")) == (
        "candidate",
        "MR !125 merged",
    )

    # GitLab GraphQL prefetch and merged-MR cache reject malformed author usernames and fall back safely
    for bad_u in ("   ", " peer ", "peer\ufffd", "peer/", "peer\x00", "peer.git", "_", "peer-", "a.-b"):
        assert cleanup._gl_gql_to_rest({"iid": "125", "state": "merged", "author": {"username": bad_u}}) is None
        (cleanup.greenlight.STATE / cleanup.greenlight.MR_CACHE).write_text(json.dumps({
            "mrs": {"gitlab:acme/gizmos#125": {"mr": {
                "iid": 125, "state": "merged", "sha": "h125",
                "web_url": "https://gitlab.com/acme/gizmos/-/merge_requests/125",
                "author": {"username": bad_u},
            }}}
        }))
        cleanup.clear_caches()
        assert cleanup._cached_merged_gitlab_mr("gitlab.com", "acme/gizmos", 125) is None

    # Direct pre-populated malformed cached identity on Repo still fails closed in is_others_mr
    gh_cached = _gh_repo("acme/gizmos")
    gh_cached._gh_me = "   "
    assert gh_cached.is_others_mr({"author": "teammate"}) is False
    gl_cached = _repo("acme/gizmos")
    gl_cached._gl_me = " gl-self "
    assert gl_cached.is_others_mr({"author": "teammate"}) is False


def _make_merged_wt_repo(tmp_path, label, remote_url, branch):
    bare = tmp_path / f"{label}-bare.git"
    main_wt = tmp_path / f"{label}-main"
    feat_wt = tmp_path / f"{label}-feat"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(main_wt)], check=True)
    _git(main_wt, "remote", "add", "origin", str(bare))
    (main_wt / "README.md").write_text("hi\n")
    _git(main_wt, "add", "README.md")
    _git(main_wt, "commit", "-q", "-m", "init")
    _git(main_wt, "push", "-q", "-u", "origin", "main")
    _git(main_wt, "remote", "set-head", "origin", "main")
    _git(main_wt, "worktree", "add", "-q", "-b", branch, str(feat_wt), "origin/main")
    (feat_wt / "feat.txt").write_text("change\n")
    _git(feat_wt, "add", "feat.txt")
    _git(feat_wt, "commit", "-q", "-m", "feat")
    tip = _git(feat_wt, "rev-parse", "HEAD")
    _git(feat_wt, "push", "-q", "-u", "origin", branch)
    _git(main_wt, "merge", "-q", "--no-ff", branch, "-m", "merge feat")
    _git(main_wt, "push", "-q", "origin", "main")
    _git(main_wt, "remote", "set-url", "origin", remote_url)
    return main_wt, feat_wt, tip


def test_apply_retains_worktree_and_fullsend_on_malformed_forge_identity(gl_home, tmp_path, monkeypatch, capsys):
    """End-to-end `cleanup.py apply --json` on real git worktrees must keep clean merged author
    worktrees and their Full send memberships when current-user or MR/PR author identities are
    whitespace-only, padded, non-printable, or syntax-invalid on GitHub or GitLab."""
    import sys

    for k, v in {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }.items():
        monkeypatch.setenv(k, v)

    (cleanup.greenlight.STATE / "lifecycles").mkdir(exist_ok=True)
    for name in ("gizmos", "gizmos-gl"):
        (cleanup.greenlight.STATE / "lifecycles" / f"{name}.md").write_text(
            f"# {name}\n\n1. `merge` — x\n2. `deploy` — Prod runs it. Done: `signoff`\n"
        )
    (cleanup.greenlight.STATE / "last.json").write_text(json.dumps({"rows": []}))

    gh_main, gh_wt, gh_tip = _make_merged_wt_repo(tmp_path, "gh", "https://github.com/acme/gizmos.git", "my-gh-feat")
    gl_main, gl_wt, gl_tip = _make_merged_wt_repo(tmp_path, "gl", "https://gitlab.com/acme/gizmos-gl.git", "my-gl-feat")

    cleanup.fullsend.set_member(str(gh_wt), "my-gh-feat", "Merge #201", True, wid="w-gh", branch="my-gh-feat")
    cleanup.fullsend.set_member(str(gl_wt), "my-gl-feat", "Merge !202", True, wid="w-gl", branch="my-gl-feat")

    state = {"gh_me": "   ", "gl_me": "   ", "gh_author": "gh-owner", "gl_author": "gl-owner"}
    removed_ids: list[str] = []
    worktrees = [
        {"id": "m-gh", "repoId": "r-gh", "path": str(gh_main), "branch": "refs/heads/main", "isMainWorktree": True, "displayName": "gh-main"},
        {"id": "w-gh", "repoId": "r-gh", "path": str(gh_wt), "branch": "refs/heads/my-gh-feat", "isMainWorktree": False, "displayName": "my-gh-feat"},
        {"id": "m-gl", "repoId": "r-gl", "path": str(gl_main), "branch": "refs/heads/main", "isMainWorktree": True, "displayName": "gl-main"},
        {"id": "w-gl", "repoId": "r-gl", "path": str(gl_wt), "branch": "refs/heads/my-gl-feat", "isMainWorktree": False, "displayName": "my-gl-feat"},
    ]

    def fake_orca(*args):
        if args[:2] == ("worktree", "list"):
            return {"worktrees": worktrees}
        if args[:2] == ("terminal", "list"):
            return {"terminals": []}
        if args[:2] == ("worktree", "rm"):
            removed_ids.append(args[-1])
            return {}
        return {}

    orig_run = cleanup.run

    def fake_run(cmd, **kw):
        if cmd and cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, "", "") if "fetch" in cmd else orig_run(cmd, **kw)
        if cmd[:2] == ["gh", "api"] and cmd[-1] == "user":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"login": state["gh_me"]}), "")
        if cmd[:2] == ["gh", "api"] and "graphql" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {}}), "")
        if cmd[:3] == ["gh", "pr", "list"]:
            pr = _gh_pr(201, "MERGED", "my-gh-feat", head_oid=gh_tip) | {"author": {"login": state["gh_author"]}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps([pr]), "")
        if cmd[0] == "glab" and "graphql" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {}}), "")
        if cmd[0] == "glab" and cmd[-1] == "user":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"username": state["gl_me"]}), "")
        if cmd[0] == "glab" and "merge_requests?" in cmd[-1]:
            mr = _mr(202, "merged", "my-gl-feat", sha=gl_tip) | {"author": {"username": state["gl_author"]}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps([mr]), "")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(cleanup, "orca", fake_orca)
    monkeypatch.setattr(cleanup, "run", fake_run)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **k: None)
    monkeypatch.setattr(cleanup, "ask_chief", lambda *a, **k: None)
    monkeypatch.setattr(cleanup, "_reap_open_sessions", list)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--json"])

    # 1) Malformed current-user / MR-author identities and valid/case-variant owner controls stay kept
    for cfg in (
        {"gh_me": "   ", "gl_me": "   ", "gh_author": "gh-owner", "gl_author": "gl-owner"},
        {"gh_me": " gh-owner ", "gl_me": " gl-owner ", "gh_author": "gh-owner", "gl_author": "gl-owner"},
        {"gh_me": "gh-owner/", "gl_me": "gl-owner/", "gh_author": "gh-owner", "gl_author": "gl-owner"},
        {"gh_me": "gh-owner\ufffd", "gl_me": "gl-owner\ufffd", "gh_author": "gh-owner", "gl_author": "gl-owner"},
        {"gh_me": "gh-owner\x00", "gl_me": "@gl-owner", "gh_author": "gh-owner", "gl_author": "gl-owner"},
        {"gh_me": "_", "gl_me": "gl-owner.git", "gh_author": "gh-owner", "gl_author": "gl-owner"},
        {"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": "   ", "gl_author": "   "},
        {"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": " gh-owner ", "gl_author": " gl-owner "},
        {"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": "gh-owner/", "gl_author": "gl-owner\ufffd"},
        {"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": "a" * 40, "gl_author": "gl-owner.git"},
        {"gh_me": "dependabot[bot]", "gl_me": "gl-owner", "gh_author": "app/dependabot", "gl_author": "gl-owner"},
        {"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": "owner_a_b", "gl_author": "gl-owner"},
        {"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": "gh-owner", "gl_author": "gl-owner"},
        {"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": "GH-OWNER", "gl_author": "GL-OWNER"},
    ):
        state.update(cfg)
        cleanup.clear_caches()
        cleanup.main()
        rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
        assert rows["w-gh"]["verdict"] == "keep" and "still to do: deploy" in rows["w-gh"]["reason"]
        assert rows["w-gl"]["verdict"] == "keep" and "still to do: deploy" in rows["w-gl"]["reason"]
        assert removed_ids == []
        assert not cleanup.LOG.exists()
        assert gh_wt.is_dir() and gl_wt.is_dir()
        assert cleanup.fullsend.member(str(gh_wt), wid="w-gh") is not None
        assert cleanup.fullsend.member(str(gl_wt), wid="w-gl") is not None

    # 2) Control: valid distinct teammate authors are removed and their Full send memberships are dropped
    state.update({"gh_me": "gh-owner", "gl_me": "gl-owner", "gh_author": "teammate", "gl_author": "teammate"})
    cleanup.clear_caches()
    cleanup.main()
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["w-gh"]["verdict"] == "candidate" and rows["w-gh"]["removed"] is True
    assert rows["w-gl"]["verdict"] == "candidate" and rows["w-gl"]["removed"] is True
    assert sorted(removed_ids) == ["id:w-gh", "id:w-gl"]
    assert cleanup.LOG.exists()
    assert cleanup.fullsend.member(str(gh_wt), wid="w-gh") is None
    assert cleanup.fullsend.member(str(gl_wt), wid="w-gl") is None
