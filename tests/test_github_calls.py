"""What a scan and the CI poll ask GitHub for: the calls are the user's hourly allowance, shared by every machine and agent."""
from __future__ import annotations

import json
import re
import time

import greenlight
import microtick
import pytest

REPO = {"defaultBranchRef": {"name": "main"}, "viewerDefaultMergeMethod": "SQUASH", "squashMergeAllowed": True}


def _pr(n, **kw):
    return {"number": n, "url": f"https://github.com/o/r/pull/{n}", "title": f"PR {n}", "body": "", "state": "OPEN", "isDraft": False,
            "createdAt": "2026-01-01", "updatedAt": "u1", "author": {"login": "me"}, "headRefName": f"b{n}", "headRefOid": f"sha{n}",
            "baseRefName": "main", "baseRef": {"target": {"oid": "base1"}}, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "reviewDecision": None, "labels": {"nodes": []}, "milestone": None, "assignees": {"nodes": []},
            "reviewRequests": {"nodes": []}, "latestOpinionatedReviews": {"nodes": []}, "myReviews": {"nodes": []},
            "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}, "commits": _checks("COMPLETED", "SUCCESS")} | kw


def _checks(status, conclusion=None, more=False):
    state = {"SUCCESS": "SUCCESS", None: "PENDING"}.get(conclusion, "FAILURE")
    ctx = {"__typename": "CheckRun", "name": "unit", "status": status, "conclusion": conclusion}
    return {"nodes": [{"commit": {"statusCheckRollup": {"state": state, "contexts": {"pageInfo": {"hasNextPage": more}, "nodes": [ctx]}}}}]}


class FakeGitHub:
    """`gh`, answering the two GraphQL queries about PRs and counting them."""

    def __init__(self):
        self.prs: dict[int, dict] = {}
        self.full: list[int] = []
        self.together: list[list[int]] = []
        self.listings: list[str] = []
        self.more = False
        self.down = False

    def listing(self):
        keep = ("number", "headRefName", "baseRefName", "updatedAt", "headRefOid", "isDraft", "reviewDecision", "author")
        return [{k: p[k] for k in keep} | {"isCrossRepository": False} for p in self.prs.values() if p["state"] == "OPEN"]

    def run(self, cmd, **_kw):
        if cmd[1:3] == ["pr", "list"]:
            self.listings.append("alone")
            return json.dumps([p | {"reviewDecision": p["reviewDecision"] or "", "closingIssuesReferences": [{"number": 70}]} for p in self.listing()])
        if "graphql" not in cmd:
            return "[]"
        query = next(a for a in cmd if a.startswith("query=query"))
        if one := next((int(a[2:]) for a in cmd if a.startswith("n=")), None):
            self.full.append(one)
            repo = REPO | {"pullRequest": self.prs.get(one)}
            if "openPrs:" in query:
                self.listings.append("with a PR")
                nodes = [p | {"closingIssuesReferences": {"nodes": [{"number": 70}]}} for p in self.listing()]
                repo["openPrs"] = {"pageInfo": {"hasNextPage": self.more}, "nodes": nodes}
        else:
            numbers = [int(n) for n in re.findall(r"pullRequest\(number: (\d+)\)", query)]
            self.together.append(numbers)
            if self.down:
                raise RuntimeError("HTTP 502")
            repo = REPO | {f"pr{n}": self.prs[n] for n in numbers}
        return json.dumps({"data": {"viewer": {"login": "me"}, "repository": repo}})

    def scan(self, numbers, every=0, **cache):
        """One full scan's reads of these PRs, each asked for by a workspace. {number: details}"""
        self.full, self.together = [], []
        c = greenlight.MrCache(every=every, **cache)
        listed = {("o/r", n): p for n, p in self.prs.items() if p["state"] == "OPEN"}
        greenlight._forge.gh_renew(c, listed, gl=greenlight)
        out = {n: greenlight.cached_mr_details("o/r", n, "github", listed.get(("o/r", n)), c) for n in numbers}
        c.save()
        return out


@pytest.fixture
def github(gl_home, monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(greenlight, "run", fake.run)
    return fake


def _age(gl_home, secs):
    f = gl_home / greenlight.MR_CACHE
    d = json.loads(f.read_text())
    for e in d["mrs"].values():
        e["at"] -= secs
    f.write_text(json.dumps(d))


def test_open_prs_are_renewed_in_one_question(github, gl_home):
    github.prs = {n: _pr(n) for n in range(1, 26)}
    github.scan(github.prs)
    assert len(github.full) == 25 and github.together == []
    _age(gl_home, 5 * 3600)
    # nothing here moves updatedAt: main moved, CI failed, a conflict, a review
    thread = {"isResolved": False, "first": {"nodes": [{"author": {"login": "bob"}, "body": "why?"}]}, "last": {"nodes": [{"author": {"login": "bob"}}]}}
    github.prs[2] = _pr(2, commits=_checks("COMPLETED", "FAILURE"), baseRef={"target": {"oid": "base2"}})
    github.prs[3] = _pr(3, mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    github.prs[4] = _pr(4, latestOpinionatedReviews={"nodes": [{"state": "APPROVED", "author": {"login": "bob"}}]})
    github.prs[5] = _pr(5, updatedAt="u2", title="renamed", reviewThreads={"nodes": [thread]})
    got = github.scan(github.prs)
    assert github.full == [5], "only the PR whose listing changed is read in full"
    assert [len(b) for b in github.together] == [20, 4]
    assert got[5]["title"] == "renamed" and got[2]["target_oid"] == "base2" and got[2]["_failed_jobs"][0]["name"] == "unit"
    assert got[3]["has_conflicts"] and got[4]["_approved_by"] == ["bob"]
    # a renewed PR is what a full read would have said, field for field
    for n in (1, 2, 3, 4):
        assert got[n] == greenlight.gh_pr("o/r", n)
    # a resolved thread keeps its text and shows resolved
    github.prs[5]["reviewThreads"] = {"pageInfo": {"hasNextPage": False}, "nodes": [thread | {"isResolved": True}]}
    _age(gl_home, 5 * 3600)
    five = github.scan(github.prs)[5]
    assert github.full == [] and five == greenlight.gh_pr("o/r", 5) and five["blocking_discussions_resolved"]


def test_ci_still_running_is_never_served_without_asking(github, gl_home):
    github.prs = {1: _pr(1, commits=_checks("IN_PROGRESS"))}
    assert github.scan([1])[1]["head_pipeline"]["status"] == "running"
    github.prs[1]["commits"] = _checks("COMPLETED", "SUCCESS")
    assert github.scan([1])[1]["head_pipeline"]["status"] == "success" and github.full == []
    github.prs[1]["commits"] = _checks("IN_PROGRESS")
    github.scan([1])
    github.down = True  # the shared question fails: each PR is read by itself, as before
    github.prs[1]["commits"] = _checks("COMPLETED", "FAILURE")
    assert github.scan([1])[1]["head_pipeline"]["status"] == "failed" and github.full == [1]


def test_a_pr_the_shared_question_cannot_vouch_for_is_read_in_full(github, gl_home):
    github.prs = {1: _pr(1), 2: _pr(2)}
    github.scan([1, 2])
    _age(gl_home, 600)
    github.prs[1]["reviewThreads"] = {"pageInfo": {"hasNextPage": False}, "nodes": [
        {"isResolved": False, "first": {"nodes": []}, "last": {"nodes": []}}]}  # a thread the cached copy hasn't got
    listing = {("o/r", n): dict(p) for n, p in github.prs.items()}
    github.prs[2]["headRefOid"] = "pushed-since-the-listing"
    c = greenlight.MrCache(every=0)
    github.full = []
    greenlight._forge.gh_renew(c, listing, gl=greenlight)
    for n in (1, 2):
        greenlight.cached_mr_details("o/r", n, "github", listing["o/r", n], c)
    assert github.full == [1, 2]


def test_one_prs_odd_answer_does_not_stop_the_scan(github, gl_home, monkeypatch):
    github.prs = {1: _pr(1), 2: _pr(2)}
    github.scan([1, 2])
    _age(gl_home, 600)
    real = greenlight._forge.gh_live
    monkeypatch.setattr(greenlight._forge, "gh_live", lambda *a, **k: {n: p | ({"reviewThreads": None} if n == 1 else {}) for n, p in real(*a, **k).items()})
    assert set(github.scan([1, 2])) == {1, 2} and github.full == [1]


def test_the_periodic_full_scan_asks_together_too(github, gl_home):
    github.prs = {n: _pr(n) for n in range(1, 4)}
    github.scan(github.prs)
    github.prs[2] = _pr(2, commits=_checks("COMPLETED", "FAILURE"))
    got = github.scan(github.prs, every=1)  # every=1: each scan is the periodic one
    assert github.full == [] and github.together == [[1, 2, 3]] and got[2]["head_pipeline"]["status"] == "failed"
    github.scan(github.prs, force_refresh=True)
    assert github.full == [1, 2, 3] and github.together == [], "a forced scan still reads each PR"
    # ... and a renewal never puts off the next full read
    for e in (d := json.loads((gl_home / greenlight.MR_CACHE).read_text()))["mrs"].values():
        e["read"] -= greenlight._forge.RENEW_TTL + 1
    (gl_home / greenlight.MR_CACHE).write_text(json.dumps(d))
    github.scan(github.prs, every=1)
    assert github.full == [1, 2, 3] and github.together == []


def test_a_review_or_a_reply_that_leaves_updated_at_alone_is_noticed(github, gl_home):
    def thread(replies):
        return {"pageInfo": {"hasNextPage": False}, "nodes": [{
            "isResolved": False, "comments": {"totalCount": replies}, "first": {"nodes": [{"author": {"login": "bob"}, "body": "why?"}]},
            "last": {"totalCount": replies, "nodes": [{"author": {"login": "bob" if replies == 1 else "me"}}]}}]}
    github.prs = {1: _pr(1, reviewThreads=thread(1)), 2: _pr(2)}
    github.scan([1, 2])
    _age(gl_home, 600)
    mine = {"totalCount": 1, "nodes": [{"author": {"login": "me"}, "commit": {"oid": "sha2"}}]}
    github.prs = {1: _pr(1, reviewThreads=thread(2)), 2: _pr(2, myReviews=mine, reviews={"totalCount": 1})}
    got = github.scan([1, 2])
    assert github.full == [1, 2] and got[1]["_discussions"][0]["notes"][1]["author"]["login"] == "me" and got[2]["_reviewed_sha"] == "sha2"
    _age(gl_home, 600)
    github.scan([1, 2])
    assert github.full == []


def test_a_one_workspace_scan_reads_the_listing_and_its_pr_in_one_question(github):
    github.prs = {1: _pr(1), 2: _pr(2, reviewDecision="APPROVED")}
    pairs = {("github", "o/r")}

    def scan(own):
        github.full, github.listings = [], []
        listing = greenlight.list_projects(pairs, strict=True, own=own)
        c = greenlight.MrCache(full_scan=False, force_refresh=True)
        return listing, greenlight.cached_mr_details("o/r", 2, "github", listing[3]["o/r", 2], c), c

    alone, mr, _ = scan(None)
    assert github.listings == ["alone"] and github.full == [2]
    together, same, cache = scan(2)
    assert github.listings == ["with a PR"] and github.full == [2] and same == mr
    together[3]["o/r", 2].pop("_full")
    keep = ("number", "headRefName", "updatedAt", "headRefOid", "reviewDecision")
    assert together[:3] == alone[:3] and together[4] == alone[4] and together[1] == {("o/r", 70): 1}
    assert [[p[k] for k in keep] for p in together[3].values()] == [[p[k] for k in keep] for p in alone[3].values()]
    # ... and the next full scan can use what it read
    assert cache.held("o/r", 2, greenlight.mr_fingerprint(alone[3]["o/r", 2])) == mr
    github.more = True  # more open PRs than one question lists
    assert scan(2)[1] == mr and github.listings == ["with a PR", "alone"] and github.full == [2]
    github.more = False
    assert scan(9)[1] == mr and github.listings == ["with a PR"] and github.full == [9, 2], "the PR it expected is gone"


def test_branches_without_a_known_pr_are_looked_up_together(gl_home, monkeypatch):
    prs, asked = {'odd"name': 7, "done": 5}, []

    def run(cmd, **_kw):
        query = next(a[6:] for a in cmd if a.startswith("query="))
        names = re.findall(r'(b\d+): pullRequests\(headRefName: ("(?:[^"\\]|\\.)*")', query)
        asked.append([json.loads(b) for _k, b in names])
        if down:
            raise RuntimeError("HTTP 502")
        return json.dumps({"data": {"repository": {k: {"nodes": [{"number": prs[json.loads(b)]}] if json.loads(b) in prs else []} for k, b in names}}})

    alone = []
    monkeypatch.setattr(greenlight, "run", run)
    monkeypatch.setattr(greenlight, "gh", lambda *a: alone.append(a[a.index("--head") + 1]) or [])
    monkeypatch.setattr(greenlight, "_local_head_sha", lambda r: "sha")
    rows = [{"forge": f, "project": "o/r", "branch": b, "linked_mr": n, "path": ""} for f, b, n in (
        ("github", 'odd"name', None), ("github", "done", None), ("github", "new", None), ("github", "linked", 3), ("github", "open", None), ("gitlab", "x", None))]

    def look(rows):
        asked.clear(), alone.clear()
        c = greenlight.MrCache(every=0)
        s = greenlight.RowScanner(({("o/r", "open"): 9}, {}, {}, {}), c, {}, {}, {}, False)
        s.look_up_branches(rows)
        got = [s.by_branch(r, r["branch"], head_sha="sha") for r in rows if r["forge"] == "github" and not r["linked_mr"]]
        c.save()
        return got

    down = True
    assert look(rows[:2]) == [None, None] and alone == ['odd"name', "done"], "a failed question asks for each, as before"
    (gl_home / greenlight.MR_CACHE).unlink()
    down = False
    assert look(rows) == [7, 5, None, 9] and asked == [["done", "new", 'odd"name']] and alone == []
    assert look(rows) == [7, 5, None, 9] and asked == [] == alone, "remembered"


def test_which_pr_a_one_workspace_scan_expects(gl_home, monkeypatch):
    row = {"id": "w", "forge": "github", "linked_mr": None}
    for prev, want in (({"iid": 3, "state": "opened"}, 3), ({"iid": 3, "state": "merged"}, None), (None, None)):
        monkeypatch.setattr(greenlight, "_previous_scan", lambda prev=prev: ({}, {"w": {"id": "w", "mr": prev}}))
        assert greenlight._own_open_pr([row]) == want
    assert greenlight._own_open_pr([row | {"linked_mr": 8}]) == 8
    assert greenlight._own_open_pr([row | {"forge": "gitlab", "linked_mr": 8}]) is greenlight._own_open_pr([]) is None


def test_a_merged_pr_is_read_once_a_day_and_a_closed_one_every_scan(github, gl_home):
    github.prs = {1: _pr(1, state="MERGED", mergedAt="2026-01-02"), 2: _pr(2, state="CLOSED")}
    github.scan([1, 2])
    _age(gl_home, 5 * 3600)
    assert github.scan([1, 2])[1]["state"] == "merged" and github.full == [2], "a closed PR can be reopened"
    github.scan([1], force_refresh=True)
    assert github.full == [1]
    _age(gl_home, greenlight._forge.MERGED_CACHE_TTL + 1)
    github.scan([1])
    assert github.full == [1]


def test_a_branch_whose_pr_was_found_is_not_looked_up_again(gl_home):
    c = greenlight.MrCache()
    c.put_branch("github", "o/r", "done", "s", 7)
    c.put_branch("github", "o/r", "none", "s", None)
    for e in c.branch_entries.values():
        e["at"] = time.time() - 3600
    c.save()
    c = greenlight.MrCache(every=0)
    assert c.get_branch("github", "o/r", "done", "s") == 7 and c.get_branch("github", "o/r", "none", "s") is greenlight._BRANCH_MISS
    assert c.get_branch("github", "o/r", "done", "other head") is greenlight._BRANCH_MISS


def test_the_ci_poll_asks_about_a_repos_prs_together(github, monkeypatch):
    singles = []
    monkeypatch.setattr(greenlight, "gh", lambda *a: singles.append(a[2]) or {"headRefOid": "one", "statusCheckRollup": [{"state": "SUCCESS"}]})
    github.prs = {1: _pr(1), 2: _pr(2, commits=_checks("IN_PROGRESS")), 3: _pr(3, commits=_checks("IN_PROGRESS", "SUCCESS")),
                  4: _pr(4, commits=_checks("COMPLETED", "SUCCESS", more=True)), 5: _pr(5, mergeable="UNKNOWN"), 6: _pr(6, commits={"nodes": []})}
    rows = {f"/w{n}": {"project": "o/r", "forge": "github", "mr": {"iid": n}, "next": {"owner": "ci", "step": "ci_green"}} for n in github.prs}
    rows["/w5"]["next"]["step"] = "no_conflicts"
    queued, _ = microtick._ci_edges(rows, {})
    assert [p for p, _ in queued] == ["/w1", "/w3", "/w4"]
    assert github.together == [[1, 2, 3, 4, 5, 6]] and singles == ["4"], "over 100 checks: gh pr view reads every page"
    github.down, singles[:] = True, []
    microtick._ci_edges(rows, {})
    assert sorted(singles) == ["1", "2", "3", "4", "5", "6"]


def test_the_trail_tells_graphql_from_rest(gl_home, monkeypatch):
    subs = []
    monkeypatch.setattr(greenlight.diag, "span", lambda _k, **kw: subs.append(kw["sub"]) or __import__("contextlib").nullcontext({}))
    monkeypatch.setattr(greenlight, "_run", lambda *a, **k: "")
    for cmd in (["gh", "api", "graphql"], ["gh", "api", "--hostname", "h", "graphql"], ["gh", "api", "repos/o/r"], ["gh", "pr", "view"]):
        greenlight.run(cmd)
    assert subs == ["graphql", "graphql", "api", "pr"]
