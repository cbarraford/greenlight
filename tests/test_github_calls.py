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
            "reviewRequests": {"nodes": []}, "latestOpinionatedReviews": {"nodes": []},
            "myReviews": {"totalCount": 0, "nodes": []}, "reviews": {"totalCount": 0},
            "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}, "commits": _checks("COMPLETED", "SUCCESS")} | kw


def _thread(tid, replies, *, resolved=False, first_author="bob", last_author=None, body="why?"):
    return {"id": tid, "isResolved": resolved, "comments": {"totalCount": replies},
            "first": {"nodes": [{"author": {"login": first_author}, "body": body}]},
            "last": {"totalCount": replies, "nodes": [{"author": {"login": last_author or first_author}}]}}


def _checks(status, conclusion=None, more=False):
    state = {"SUCCESS": "SUCCESS", None: "PENDING"}.get(conclusion, "FAILURE")
    ctx = {"__typename": "CheckRun", "name": "unit", "status": status, "conclusion": conclusion}
    return {"nodes": [{"commit": {"statusCheckRollup": {"state": state, "contexts": {"pageInfo": {"hasNextPage": more}, "nodes": [ctx]}}}}]}


class FakeGitHub:
    """`gh`, answering the two GraphQL queries about PRs with distinct full vs live response shapes and counting them."""

    _LIVE_KEYS = ("state", "isDraft", "url", "updatedAt", "headRefOid", "baseRefName", "mergeable", "mergeStateStatus",
                  "isInMergeQueue", "reviewDecision", "baseRef", "reviewRequests", "latestOpinionatedReviews", "commits")

    def __init__(self):
        self.prs: dict[int, dict] = {}
        self.full: list[int] = []
        self.together: list[list[int]] = []
        self.listings: list[str] = []
        self.more = False
        self.down = False
        self.combined_down = False

    def listing(self):
        keep = ("number", "headRefName", "baseRefName", "updatedAt", "headRefOid", "isDraft", "reviewDecision", "author")
        return [{k: p[k] for k in keep} | {"isCrossRepository": False} for p in self.prs.values() if p["state"] == "OPEN"]

    @staticmethod
    def _wants_thread_id(query):
        return bool(re.search(r"reviewThreads\([^)]*\)\s*\{(?:[^{}]|\{[^{}]*\})*nodes\s*\{[^{}]*\bid\b", query))

    @classmethod
    def _full_pr(cls, p, query):
        if p is None:
            return None
        out = {k: v for k, v in p.items() if k != "reviews"}
        my_rev = p.get("myReviews")
        if isinstance(my_rev, dict):
            my_rev = dict(my_rev)
            if not re.search(r"myReviews:\s*reviews\([^)]*\)\s*\{[^}]*\btotalCount\b", query):
                my_rev.pop("totalCount", None)
        out["myReviews"] = my_rev
        rt = p.get("reviewThreads")
        if isinstance(rt, dict):
            want_id = cls._wants_thread_id(query)
            want_tc = bool(re.search(r"last:\s*comments\([^)]*\)\s*\{[^{}]*\btotalCount\b", query))
            nodes = []
            for t in rt.get("nodes") or []:
                node = {k: v for k, v in t.items() if k != "comments"}
                if not want_id:
                    node.pop("id", None)
                if isinstance(node.get("last"), dict) and not want_tc:
                    node["last"] = {k: v for k, v in node["last"].items() if k != "totalCount"}
                nodes.append(node)
            out["reviewThreads"] = rt | {"nodes": nodes}
        return out

    @classmethod
    def _live_pr(cls, p, query):
        out = {k: p[k] for k in cls._LIVE_KEYS if k in p and re.search(rf"\b{k}\b", query)}
        if re.search(r"\breviews\s*\{\s*totalCount\s*\}", query) and "reviews" in p:
            out["reviews"] = p["reviews"]
        rt = p.get("reviewThreads")
        if isinstance(rt, dict):
            want_id = cls._wants_thread_id(query)
            want_cc = bool(re.search(r"\bcomments\s*\{\s*totalCount\s*\}", query))
            nodes = []
            for t in rt.get("nodes") or []:
                node = {"isResolved": t["isResolved"]}
                if want_id and "id" in t:
                    node["id"] = t["id"]
                if want_cc and "comments" in t:
                    node["comments"] = t["comments"]
                nodes.append(node)
            out["reviewThreads"] = {"pageInfo": rt.get("pageInfo") or {"hasNextPage": False}, "nodes": nodes}
        else:
            out["reviewThreads"] = rt
        return out

    def run(self, cmd, **_kw):
        if cmd[1:3] == ["pr", "list"]:
            self.listings.append("alone")
            fields = set(cmd[cmd.index("--json") + 1].split(","))
            rows = [p | {"reviewDecision": p["reviewDecision"] or "", "closingIssuesReferences": [{"number": 70}]} for p in self.listing()]
            return json.dumps([{k: v for k, v in r.items() if k in fields} for r in rows])
        if "graphql" not in cmd:
            return "[]"
        query = next(a for a in cmd if a.startswith("query=query"))
        if one := next((int(a[2:]) for a in cmd if a.startswith("n=")), None):
            self.full.append(one)
            if "openPrs:" in query:
                self.listings.append("with a PR")
                if self.combined_down:
                    raise RuntimeError("Could not resolve to a PullRequest")
            repo = REPO | {"pullRequest": self._full_pr(self.prs.get(one), query)}
            if "openPrs:" in query:
                sel = query[query.index("openPrs:"):query.index("pullRequest(number:")]
                raw = [p | {"closingIssuesReferences": {"nodes": [{"number": 70}]}} for p in self.listing()]
                nodes = [{k: v for k, v in p.items() if re.search(rf"\b{k}\b", sel)} for p in raw]
                repo["openPrs"] = {"pageInfo": {"hasNextPage": self.more}, "nodes": nodes}
        else:
            numbers = [int(n) for n in re.findall(r"pullRequest\(number: (\d+)\)", query)]
            self.together.append(numbers)
            if self.down:
                raise RuntimeError("HTTP 502")
            repo = REPO | {f"pr{n}": self._live_pr(self.prs[n], query) for n in numbers}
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
    thread = _thread("t1", 1)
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
    cache_file = gl_home / greenlight.MR_CACHE
    github.prs = {n: _pr(n) for n in range(1, 4)}
    github.scan(github.prs)
    # age read halfway through RENEW_TTL: a renewal must keep that read timestamp, never bumping it to now
    d = json.loads(cache_file.read_text())
    half = greenlight._forge.RENEW_TTL // 2
    for e in d["mrs"].values():
        e["read"] -= half
    before = {k: e["read"] for k, e in d["mrs"].items()}
    cache_file.write_text(json.dumps(d))
    github.prs[2] = _pr(2, commits=_checks("COMPLETED", "FAILURE"))
    got = github.scan(github.prs, every=1)  # every=1: each scan is the periodic one
    assert github.full == [] and github.together == [[1, 2, 3]] and got[2]["head_pipeline"]["status"] == "failed"
    after = {k: e["read"] for k, e in json.loads(cache_file.read_text())["mrs"].items()}
    assert after == before, "a renewal must not bump the full-read timestamp"
    # once past RENEW_TTL, the next scan reads in full
    d = json.loads(cache_file.read_text())
    for e in d["mrs"].values():
        e["read"] -= greenlight._forge.RENEW_TTL
    cache_file.write_text(json.dumps(d))
    github.scan(github.prs, every=1)
    assert github.full == [1, 2, 3] and github.together == []
    # a forced scan always reads each PR in full
    github.scan(github.prs, force_refresh=True)
    assert github.full == [1, 2, 3] and github.together == [], "a forced scan still reads each PR"
    # missing, non-numeric, bool, future, or huge read timestamps never crash or postpone full reads
    for bad in ("_drop", None, True, "soon", int(time.time()) + 3600, 10**400):
        d = json.loads(cache_file.read_text())
        for e in d["mrs"].values():
            e.pop("read", None) if bad == "_drop" else e.__setitem__("read", bad)
        cache_file.write_text(json.dumps(d))
        github.scan(github.prs, every=1)
        assert github.full == [1, 2, 3] and github.together == [], f"bad read={bad!r} must trigger full reads"
        assert all(isinstance(e["read"], int) and e["read"] <= time.time() for e in json.loads(cache_file.read_text())["mrs"].values())


def test_a_review_or_a_reply_that_leaves_updated_at_alone_is_noticed(github, gl_home):
    def threads(*specs):
        return {"pageInfo": {"hasNextPage": False}, "nodes": [_thread(tid, n, last_author=who) for tid, n, who in specs]}

    github.prs = {1: _pr(1, reviewThreads=threads(("t1", 2, "bob"), ("t2", 1, "bob"))), 2: _pr(2)}
    github.scan([1, 2])
    _age(gl_home, 600)
    mine = {"totalCount": 1, "nodes": [{"author": {"login": "me"}, "commit": {"oid": "sha2"}}]}
    github.prs = {1: _pr(1, reviewThreads=threads(("t1", 2, "bob"), ("t2", 2, "me"))), 2: _pr(2, myReviews=mine, reviews={"totalCount": 1})}
    got = github.scan([1, 2])
    assert github.full == [1, 2] and got[1]["_discussions"][1]["notes"][1]["author"]["login"] == "me" and got[2]["_reviewed_sha"] == "sha2"
    # steady state: live renewal succeeds without full reads
    _age(gl_home, 600)
    github.scan([1, 2])
    assert github.full == [] and github.together == [[1, 2]]
    # equal-sum reply shift (+1 on t1, -1 on t2) is still noticed
    _age(gl_home, 600)
    github.prs[1] = _pr(1, reviewThreads=threads(("t1", 3, "me"), ("t2", 1, "bob")))
    got = github.scan([1, 2])
    assert github.full == [1] and got[1]["_discussions"][0]["notes"][1]["author"]["login"] == "me"
    # replacing a thread with another of the same comment count is noticed by thread id
    _age(gl_home, 600)
    t3 = _thread("t3", 1, first_author="alice")
    github.prs[1] = _pr(1, reviewThreads={"pageInfo": {"hasNextPage": False}, "nodes": [_thread("t1", 3, last_author="me"), t3]})
    got = github.scan([1, 2])
    assert github.full == [1] and got[1]["_discussions"][1]["notes"][0]["author"]["login"] == "alice"
    # missing, malformed, or id-less counts fail closed on live-only AND both-full-and-live responses
    no_id = {k: v for k, v in _thread("t1", 1).items() if k != "id"}
    github.prs[3] = _pr(3)
    github.prs[4] = _pr(4, myReviews={"nodes": []}, reviews=None)  # missing count on both full and live
    github.prs[5] = _pr(5, reviewThreads={"pageInfo": {"hasNextPage": False}, "nodes": [no_id]})  # missing id on both
    github.scan([1, 2, 3, 4, 5])
    _age(gl_home, 600)
    github.prs[3] = _pr(3, reviews=[1])  # non-dict connection
    github.prs[1] = _pr(1, reviewThreads={"pageInfo": {"hasNextPage": False}, "nodes": [
        _thread("t1", 3, last_author="me"), t3 | {"comments": None}]})
    github.scan([1, 2, 3, 4, 5])
    assert github.full == [1, 3, 4, 5]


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
    assert "_full" not in together[3]["o/r", 2]
    keep = ("number", "headRefName", "updatedAt", "headRefOid", "reviewDecision")
    assert together[:3] == alone[:3] and together[4] == alone[4] and together[1] == {("o/r", 70): 1}
    assert [[p[k] for k in keep] for p in together[3].values()] == [[p[k] for k in keep] for p in alone[3].values()]
    # ... and the next full scan can use what it read
    assert cache.held("o/r", 2, greenlight.mr_fingerprint(alone[3]["o/r", 2])) == mr
    github.more = True  # more open PRs than one question lists
    assert scan(2)[1] == mr and github.listings == ["with a PR", "alone"] and github.full == [2]
    github.more = False
    assert scan(9)[1] == mr and github.listings == ["with a PR"] and github.full == [9, 2], "the PR it expected is gone"
    github.combined_down = True  # GraphQL error (e.g. NOT_FOUND) falls back to separate listing and PR read
    assert scan(9)[1] == mr and github.listings == ["with a PR", "alone"] and github.full == [9, 2]
    github.combined_down = False


def test_branches_without_a_known_pr_are_looked_up_together(gl_home, monkeypatch):
    prs, asked = {'odd"name': 7, "done": 5}, []
    odd_replies: dict[str, object] = {}

    def run(cmd, **_kw):
        query = next(a[6:] for a in cmd if a.startswith("query="))
        names = re.findall(r'(b\d+): pullRequests\(headRefName: ("(?:[^"\\]|\\.)*")', query)
        asked.append([json.loads(b) for _k, b in names])
        if down:
            raise RuntimeError("HTTP 502")
        repo = {}
        for k, raw in names:
            b = json.loads(raw)
            if b in odd_replies:
                repo[k] = odd_replies[b]
            else:
                repo[k] = {"nodes": [{"number": prs[b]}] if b in prs else []}
        return json.dumps({"data": {"repository": repo}})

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
    # null/malformed aliases in a mixed batch fall back individually instead of caching a false negative
    (gl_home / greenlight.MR_CACHE).unlink()
    odd_replies.update({"null-nodes": {"nodes": None}, "null-num": {"nodes": [{"number": None}]}, "null-alias": None})
    mixed = [{"forge": "github", "project": "o/r", "branch": b, "linked_mr": None, "path": ""}
             for b in ("done", "new", "null-nodes", "null-num", "null-alias")]
    assert look(mixed) == [5, None, None, None, None] and alone == ["null-nodes", "null-num", "null-alias"]


def test_which_pr_a_one_workspace_scan_expects(gl_home, monkeypatch):
    row = {"id": "w", "forge": "github", "linked_mr": None}
    for prev, want in (({"iid": 3, "state": "opened"}, 3), ({"iid": 3, "state": "merged"}, None), (None, None)):
        monkeypatch.setattr(greenlight, "_previous_scan", lambda prev=prev: ({}, {"w": {"id": "w", "mr": prev}}))
        assert greenlight._own_open_pr([row]) == want
    for prev, want in (({"iid": 8, "state": "opened"}, 8), ({"iid": 8, "state": "merged"}, None),
                       ({"iid": 8, "state": "closed"}, None), ({"iid": 3, "state": "merged"}, 8), (None, 8)):
        monkeypatch.setattr(greenlight, "_previous_scan", lambda prev=prev: ({}, {"w": {"id": "w", "mr": prev}}))
        assert greenlight._own_open_pr([row | {"linked_mr": 8}]) == want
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


def test_targeted_scan_leaves_unrelated_stack_edges_alone(gl_home, monkeypatch):
    row = {"forge": "gitlab", "project": "a/b", "linked_mr": 8, "_base_branch": "main",
           "id": "work", "name": "work", "path": str(gl_home), "branch": "topic"}
    mr = {"iid": 8, "target_branch": "main", "source_branch": "topic", "state": "opened", "sha": "a",
          "updated_at": "now", "author": {"username": "peer"}}
    monkeypatch.setattr(greenlight, "_scan_inputs", lambda *_: ([], {}, {}))
    monkeypatch.setattr(greenlight, "_scan_rows", lambda *_, **kw: ([row], 0, {}))
    monkeypatch.setattr(greenlight, "lookup_branch", lambda _: ("topic", True))
    monkeypatch.setattr(greenlight, "lifecycle", lambda _: ("", ["milestone"]))
    monkeypatch.setattr(greenlight, "list_projects", lambda *_, **kw: pytest.fail("redundant listing"))
    assert not greenlight._targeted_gitlab_iid([row], {})
    monkeypatch.setattr(greenlight, "lifecycle", lambda _: ("", []))
    assert not greenlight._targeted_gitlab_iid([row], {"work": {"stack": {"children": 1}}})
    assert not greenlight._targeted_gitlab_iid([row | {"linked_mr": None}], {})
    calls = []
    def details(*args):
        calls.append(args)
        return mr.copy()

    def evaluate(rows, prev, failed, scanner):
        result = scanner.find_mr(rows[0])
        assert bool(scanner.stack_ctx["scanned"]) == (mr["target_branch"] != "main")
        return [result]

    monkeypatch.setattr(greenlight, "mr_details", details)
    real_evaluate = greenlight._evaluate_rows
    monkeypatch.setattr(greenlight, "_evaluate_rows", evaluate)
    monkeypatch.setattr(greenlight, "_finish_rows", lambda rows, *_: rows)
    assert greenlight._scan(save=False, only="work")["rows"] == [mr]
    assert len(calls) == 1
    mr["sha"] = "new"
    mr["state"] = "closed"
    assert greenlight._scan(save=False, only="work")["rows"] == [mr]
    mr.update(state="opened", target_branch="parent")
    monkeypatch.setattr(greenlight, "list_projects", lambda *_, **kw: ({}, {}, {}, {("a/b", 8): mr}, {}))
    assert greenlight._scan(save=False, only="work")["rows"] == [mr]
    assert len(calls) == 3
    row.update(goal="feature", comment="feature", agent={"state": "idle", "idle_h": 1})
    monkeypatch.setattr(greenlight, "_evaluate_rows", real_evaluate)
    def limited(*args):
        err = RuntimeError("429")
        vars(err).update(_gl_tool="glab", _gl_class="rate_limit")
        raise err

    monkeypatch.setattr(greenlight, "mr_details", limited)
    merge = {"step": "merge", "owner": "greenlight", "action": "merge it", "cmd": ["glab", "mr", "merge", "8"]}
    seeded = row | {"mr": {"iid": 8, "sha": "old", "ref": "!8", "state": "opened", "role": "author"}, "next": merge, "_base_next": merge}
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [seeded]}))
    assert greenlight._previous_scan()[1]["work"]["next"]["cmd"]  # the old answer could be acted on
    stale = greenlight._scan(save=False, only="work")["rows"][0]
    assert stale["mr"]["sha"] == "old" and stale["_stale_forge"] and stale["_stale_class"] == "rate_limit"
    assert "cmd" not in stale["next"] and "cmd" not in stale["_base_next"]


def _gl_mr_payload(iid, source_branch, sha, *, target_branch="main", state="opened", author="peer", fork=False):
    return {
        "iid": iid, "title": f"MR {iid}", "state": state, "source_branch": source_branch,
        "target_branch": target_branch, "sha": sha, "updated_at": "2026-01-01T00:00:00Z",
        "web_url": f"https://gitlab.com/acme/proj/-/merge_requests/{iid}",
        "draft": False, "has_conflicts": False, "blocking_discussions_resolved": True,
        "detailed_merge_status": "mergeable", "labels": [], "assignees": [], "reviewers": [],
        "author": {"username": author}, "source_project_id": 2 if fork else 1, "target_project_id": 1,
        "head_pipeline": {"status": "success"},
    }


def test_native_worktree_targeted_gitlab_scan(gl_home, tmp_path, monkeypatch):
    import subprocess
    import urllib.parse
    import ade_basement

    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

    main_repo = tmp_path / "proj"
    main_repo.mkdir()
    git(main_repo, "init", "-b", "main")
    git(main_repo, "config", "user.email", "t@example.com")
    git(main_repo, "config", "user.name", "Test")
    git(main_repo, "remote", "add", "origin", "https://gitlab.com/acme/proj.git")
    (main_repo / "a.txt").write_text("base\n")
    git(main_repo, "add", "a.txt")
    git(main_repo, "commit", "-m", "init")

    # Real native worktrees: Review !42 on source branch, mr-42 holding !42's tip, plain author branch, and mr-12-fix with its own MR.
    wt_review = tmp_path / "wt-review"
    wt_named = tmp_path / "wt-named"
    wt_author = tmp_path / "wt-author"
    wt_named_own = tmp_path / "wt-named-own"
    git(main_repo, "worktree", "add", "-b", "feat/review", str(wt_review), "main")
    (wt_review / "f.txt").write_text("wt-review\n")
    git(wt_review, "add", "f.txt")
    git(wt_review, "commit", "-m", "wt-review")
    sha_review = git(wt_review, "rev-parse", "HEAD")

    git(main_repo, "worktree", "add", "-b", "mr-42", str(wt_named), sha_review)
    git(main_repo, "worktree", "add", "-b", "feat/author", str(wt_author), "main")
    # Build mr-12-fix on top of !12's commit + 1 own commit so !12 is an ancestor of mr-12-fix.
    git(main_repo, "worktree", "add", "-b", "mr-12-fix", str(wt_named_own), sha_review)
    for wt in (wt_author, wt_named_own):
        (wt / "f.txt").write_text(wt.name + "\n")
        git(wt, "add", "f.txt")
        git(wt, "commit", "-m", wt.name)
    sha_author = git(wt_author, "rev-parse", "HEAD")
    sha_named_own = git(wt_named_own, "rev-parse", "HEAD")

    ade_basement.register(str(main_repo))
    ade_basement.set_goal(str(wt_review.resolve()), "Review !42: Check patch")
    ade_basement.set_goal(str(wt_author.resolve()), "Fix the bug")
    monkeypatch.setattr(ade_basement, "panes", list)
    monkeypatch.setattr(ade_basement.external, "by_worktree_safe", lambda _paths: {})
    monkeypatch.setattr(greenlight, "_me", lambda: "me")
    monkeypatch.setattr(greenlight, "lifecycle", lambda _: ("", []))

    mrs: dict[int, dict] = {
        12: _gl_mr_payload(12, "other/branch", sha_review, author="peer"),
        42: _gl_mr_payload(42, "feat/review", sha_review, author="peer"),
        57: _gl_mr_payload(57, "mr-12-fix", sha_named_own, author="me"),
        99: _gl_mr_payload(99, "feat/author", sha_author, author="me"),
    }
    gl_calls: list[str] = []

    def fake_gl_all(endpoint):
        gl_calls.append(f"all:{endpoint}")
        if endpoint.endswith("/merge_requests?state=opened"):
            return [m.copy() for m in mrs.values() if m["state"] == "opened"]
        return []

    def fake_gl(endpoint):
        gl_calls.append(f"gl:{endpoint}")
        if "/merge_requests?" in endpoint:
            sb = (urllib.parse.parse_qs(urllib.parse.urlsplit(endpoint).query).get("source_branch") or [""])[0]
            return [m.copy() for m in mrs.values() if m["source_branch"] == sb]
        if endpoint.endswith("/approvals"):
            return {"approved_by": [], "approvals_left": 0}
        if endpoint.endswith("/discussions"):
            return []
        if endpoint.endswith("/pipelines") or "/versions" in endpoint:
            return []
        for iid, m in mrs.items():
            if endpoint.endswith(f"/merge_requests/{iid}"):
                return m.copy()
        err = RuntimeError(f"404: {endpoint}")
        vars(err).update(_gl_tool="glab", _gl_class="not_found")
        raise err

    monkeypatch.setattr(greenlight, "gl_all", fake_gl_all)
    monkeypatch.setattr(greenlight, "gl", fake_gl)

    # 1. Full scan seeds last.json via real native worktree discovery (linked_mr is None for all rows).
    full = greenlight.scan(save=True)
    by_path = {r["path"]: r for r in full["rows"]}
    assert by_path[str(wt_review.resolve())]["linked_mr"] is None
    assert by_path[str(wt_review.resolve())]["mr"]["iid"] == 42
    assert by_path[str(wt_named.resolve())]["mr"]["iid"] == 42
    assert by_path[str(wt_author.resolve())]["mr"]["iid"] == 99
    assert by_path[str(wt_named_own.resolve())]["mr"]["iid"] == 57

    # 2. Focused scan on Review !42 by path: 0 project-listing calls, direct read of !42.
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_review))
    assert res["rows"][0]["linked_mr"] is None and res["rows"][0]["mr"]["iid"] == 42
    assert not any("merge_requests?state=opened" in c for c in gl_calls)

    # 3. Focused scan on mr-42 by path AND by name: 0 project-listing calls, direct read of !42.
    for target in (str(wt_named), "wt-named"):
        gl_calls.clear()
        res = greenlight._scan(save=False, only=target)
        assert res["rows"][0]["linked_mr"] is None and res["rows"][0]["mr"]["iid"] == 42
        assert not any("merge_requests?state=opened" in c for c in gl_calls)

    # 4. Focused scan on mr-12-fix without prior row: !12 does not hold tip -> falls back to listing and finds !57.
    saved = json.loads((greenlight.STATE / "last.json").read_text())
    saved_no_57 = saved | {"rows": [r for r in saved["rows"] if r["path"] != str(wt_named_own.resolve())]}
    (greenlight.STATE / "last.json").write_text(json.dumps(saved_no_57))
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_named_own))
    assert res["rows"][0]["mr"]["iid"] == 57
    assert any("merge_requests?state=opened" in c for c in gl_calls)
    (greenlight.STATE / "last.json").write_text(json.dumps(saved))

    # 5. Focused scan on plain author worktree (no !N, no mr-N) uses prior open row: 0 listing calls.
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_author))
    assert res["rows"][0]["linked_mr"] is None and res["rows"][0]["mr"]["iid"] == 99
    assert not any("merge_requests?state=opened" in c for c in gl_calls)

    # 6. Upstream-first precedence: if upstream changes away from local branch, direct read falls back to listing.
    git(wt_review, "config", "branch.feat/review.merge", "refs/heads/feat/other")
    mrs[60] = _gl_mr_payload(60, "feat/other", sha_review, author="me")
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_review))
    assert res["rows"][0]["mr"]["iid"] == 60
    assert any("merge_requests?state=opened" in c for c in gl_calls)
    git(wt_review, "config", "--unset", "branch.feat/review.merge")
    del mrs[60]

    # 7. Prior row disagreeing with comment selects prior row over stale comment.
    assert greenlight._targeted_gitlab_iid(
        [{"forge": "gitlab", "project": "acme/proj", "id": "w", "branch": "feat/author",
          "_base_branch": "main", "comment": "Review !42"}],
        {"w": {"forge": "gitlab", "project": "acme/proj", "branch": "feat/author", "mr": {"iid": 99, "state": "opened"}}},
    ) == (99, "prev")

    # 8. Reused branch: !99 merges and !100 opens on feat/author -> falls back to listing and finds !100.
    mrs[99]["state"] = "merged"
    mrs[99]["merged_at"] = "2026-01-01T00:00:00Z"
    mrs[100] = _gl_mr_payload(100, "feat/author", sha_author, author="me")
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_author))
    assert res["rows"][0]["mr"]["iid"] == 100
    assert any("merge_requests?state=opened" in c for c in gl_calls)

    # 9. Deleted prior MR (404): falls back to listing, finds replacement !100 (and returns None when none exists).
    del mrs[99]
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_author))
    assert res["rows"][0]["mr"]["iid"] == 100
    assert any("merge_requests?state=opened" in c for c in gl_calls)
    del mrs[100]
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_author))
    assert res["rows"][0]["mr"] is None and res["rows"][0]["next"]["step"] != "error"
    assert any("merge_requests?state=opened" in c for c in gl_calls)

    # 10. Retargeted MR on Review !42 -> falls back to listing without refetching !42 twice.
    mrs[42]["target_branch"] = "parent"
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_review))
    assert res["rows"][0]["mr"]["iid"] == 42
    assert any("merge_requests?state=opened" in c for c in gl_calls)
    assert sum(c.endswith("/merge_requests/42") for c in gl_calls) == 1

    # 11. Stranger's fork on prior row without holding its tip -> falls back, by_branch finds !99, is_ours rejects it.
    mrs[99] = _gl_mr_payload(99, "feat/author", "deadbeef" * 5, author="stranger", fork=True)
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_author))
    assert res["rows"][0]["mr"] is None and res["rows"][0]["next"]["step"] != "error"
    assert any("merge_requests?state=opened" in c for c in gl_calls)
    assert any("source_branch=feat%2Fauthor" in c for c in gl_calls)
    assert sum(c.endswith("/merge_requests/99") for c in gl_calls) == 1

    # 12. Merged MR with no replacement on a newly recreated branch -> falls back, reuses !99 once, is_ours rejects.
    mrs[99] = _gl_mr_payload(99, "feat/author", "deadbeef" * 5, state="merged", author="me")
    mrs[99]["merged_at"] = "2020-01-01T00:00:00Z"
    gl_calls.clear()
    res = greenlight._scan(save=False, only=str(wt_author))
    assert res["rows"][0]["mr"] is None and res["rows"][0]["next"]["step"] != "error"
    assert any("merge_requests?state=opened" in c for c in gl_calls)
    assert any("source_branch=feat%2Fauthor" in c for c in gl_calls)
    assert sum(c.endswith("/merge_requests/99") for c in gl_calls) == 1

    # 13. Rate-limit on native targeted direct read preserves prior row stale and strips cmd.
    mrs[42]["target_branch"] = "main"
    def limited(endpoint):
        err = RuntimeError("429")
        vars(err).update(_gl_tool="glab", _gl_class="rate_limit")
        raise err

    monkeypatch.setattr(greenlight, "gl", limited)
    stale = greenlight._scan(save=False, only=str(wt_review))["rows"][0]
    assert stale["mr"]["iid"] == 42 and stale["_stale_forge"] and stale["_stale_class"] == "rate_limit"
    assert "cmd" not in stale["next"] and "cmd" not in stale["_base_next"]
