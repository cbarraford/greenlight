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


@pytest.fixture
def native_gitlab(tmp_path, monkeypatch):
    """Real git repo + main worktree + native GREENLIGHT_HOME with a fake `glab` on PATH."""
    import os
    import shutil
    import subprocess
    import sys
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace

    home = tmp_path / "gl_home"
    home.mkdir()
    main = tmp_path / "widgets"
    main.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tmux_dir = tempfile.mkdtemp(prefix="gl-tgt-", dir="/tmp")  # noqa: S108 - short socket dir for macOS UNIX_PATH_MAX
    scripts = Path(__file__).resolve().parents[1] / "scripts"

    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=env).stdout.strip()

    git(main, "init", "-q", "-b", "main")
    git(main, "remote", "add", "origin", "https://gitlab.com/acme/widgets.git")
    (main / "README.md").write_text("hi\n")
    git(main, "add", "README.md")
    git(main, "commit", "-q", "-m", "init")

    spec = tmp_path / "glab_spec.json"
    calls = tmp_path / "glab_calls.jsonl"
    glab = bin_dir / "glab"
    glab.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "spec = json.loads(open(os.environ['FAKE_GLAB_SPEC']).read())\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['FAKE_GLAB_CALLS'], 'a') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "endpoint = args[-1] if args else ''\n"
        "for pat, err in spec.get('errors', {}).items():\n"
        "    if pat in endpoint:\n"
        "        sys.stderr.write(err + '\\n')\n"
        "        sys.exit(1)\n"
        "mrs = spec.get('mrs', {})\n"
        "if 'merge_requests?state=opened' in endpoint:\n"
        "    print(json.dumps([m for m in mrs.values() if m.get('state') == 'opened']))\n"
        "elif 'merge_requests?source_branch=' in endpoint:\n"
        "    br = endpoint.split('source_branch=', 1)[1].split('&', 1)[0]\n"
        "    print(json.dumps([m for m in mrs.values() if m.get('source_branch') == br]))\n"
        "elif '/milestones?state=active' in endpoint:\n"
        "    print(json.dumps(spec.get('milestones', [])))\n"
        "elif '/discussions' in endpoint:\n"
        "    print('[]')\n"
        "elif '/approvals' in endpoint:\n"
        "    print(json.dumps({'approved_by': [], 'approvals_required': 0, 'approvals_left': 0, 'user_can_approve': True}))\n"
        "elif '/merge_requests/' in endpoint:\n"
        "    iid = endpoint.split('/merge_requests/', 1)[1].split('/', 1)[0].split('?', 1)[0]\n"
        "    if iid not in mrs:\n"
        "        sys.stderr.write('404 Not Found\\n')\n"
        "        sys.exit(1)\n"
        "    print(json.dumps(mrs[iid]))\n"
        "else:\n"
        "    print('[]')\n"
    )
    glab.chmod(0o755)
    (home / "repos.json").write_text(json.dumps([str(main)]))
    (home / "goals.json").write_text("{}")
    (home / "me.json").write_text(json.dumps({"me": "octo"}))
    (home / "imported.json").write_text("{}")

    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    monkeypatch.setenv("GREENLIGHT_ME", "octo")
    monkeypatch.setenv("TMUX_TMPDIR", tmux_dir)
    monkeypatch.setenv("FAKE_GLAB_SPEC", str(spec))
    monkeypatch.setenv("FAKE_GLAB_CALLS", str(calls))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(greenlight, "STATE", home)

    def add_wt(branch, goal=""):
        wt = tmp_path / f"wt-{branch}"
        git(main, "worktree", "add", "-q", "-b", branch, str(wt), "main")
        git(wt, "commit", "-q", "--allow-empty", "-m", f"work on {branch}")
        if goal:
            goals = json.loads((home / "goals.json").read_text())
            goals[str(wt.resolve())] = goal
            (home / "goals.json").write_text(json.dumps(goals))
        return wt

    def read_calls():
        if not calls.exists():
            return []
        out = [json.loads(ln)[-1] for ln in calls.read_text().splitlines() if ln.strip()]
        calls.write_text("")
        return out

    def run_cli(script_name, *args, ok=True):
        p = subprocess.run([sys.executable, str(scripts / f"{script_name}.py"), *args],
                           cwd=scripts.parent, capture_output=True, text=True, timeout=45)
        assert (p.returncode == 0) == ok, (p.stdout, p.stderr)
        return json.loads(p.stdout) if ok and "--json" in args else p

    try:
        yield SimpleNamespace(home=home, main=main, spec=spec, git=git, add_wt=add_wt, read_calls=read_calls, run_cli=run_cli)
    finally:
        shutil.rmtree(tmux_dir, ignore_errors=True)


def _gl_mr_rec(iid, branch, *, author="octo", state="opened", target="main", milestone=None, fork=False, status="mergeable"):
    return {
        "iid": iid, "title": f"MR {iid}", "state": state, "draft": False,
        "source_branch": branch, "target_branch": target, "sha": f"sha-{iid}",
        "updated_at": "2026-01-01T00:00:00Z", "created_at": "2026-01-01T00:00:00Z",
        "web_url": f"https://gitlab.com/acme/widgets/-/merge_requests/{iid}",
        "author": {"username": author}, "assignees": [], "labels": [],
        "detailed_merge_status": status, "has_conflicts": status == "conflict",
        "source_project_id": 200 if fork else 100, "target_project_id": 100,
        "milestone": {"title": milestone} if milestone else None,
    }


def test_targeted_gitlab_scan_real_native_worktrees(native_gitlab):
    """Real native `greenlight.py scan --workspace` (no mocked _scan_rows / linked_mr) skips project listing."""
    # Seed last.json with a full scan of one worktree so --workspace merges cleanly
    # while later worktrees have NO prior row in last.json yet.
    wt_plain = native_gitlab.add_wt("plain-feat", "Implement feature")
    native_gitlab.spec.write_text(json.dumps({
        "mrs": {
            "5": _gl_mr_rec(5, "other-branch"),
            "8": _gl_mr_rec(8, "topic"),
            "12": _gl_mr_rec(12, "peer-branch", author="peer"),
            "15": _gl_mr_rec(15, "plain-feat"),
            "16": _gl_mr_rec(16, "dep-feat"),
            "17": _gl_mr_rec(17, "live-feat"),
            "25": _gl_mr_rec(25, "fork-topic", author="stranger", fork=True),
            "26": _gl_mr_rec(26, "fork-topic"),
            "34": _gl_mr_rec(34, "mr-12"),
            "40": _gl_mr_rec(40, "mr-12-fix"),
        },
        "milestones": [{"title": "Release-1.2.3", "due_date": "2026-12-31"}],
    }))
    native_gitlab.run_cli("greenlight", "scan", "--json")
    native_gitlab.read_calls()

    # Add new native worktrees AFTER the full scan (no prev_rows entry, no linked_mr)
    wt_goal = native_gitlab.add_wt("topic", "Merge !8: fix bug")
    wt_rev = native_gitlab.add_wt("mr-12", "Review !12: peer change")
    wt_suffixed = native_gitlab.add_wt("mr-12-fix", "Follow up on mr-12")
    wt_dep = native_gitlab.add_wt("dep-feat", "Fix issue (after !5)")
    wt_bad_ref = native_gitlab.add_wt("live-feat", "Relates to !999")
    wt_fork_ref = native_gitlab.add_wt("fork-topic", "Merge !25: stranger fork same branch name")

    # 1. Native worktree with goal 'Merge !8: ...' skips project-wide merge_requests?state=opened (3 glab calls)
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_goal), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 8
    assert len(got_calls) == 3 and not any("state=opened" in c for c in got_calls), got_calls

    # 2. Unpushed bare review checkout branch mr-12 skips project-wide listing (3 glab calls)
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_rev), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 12 and res["rows"][0]["mr"]["role"] == "review"
    assert len(got_calls) == 3 and not any("state=opened" in c for c in got_calls), got_calls

    # 3. Suffixed branch mr-12-fix must NOT use the named shortcut: open MR !40 from mr-12-fix wins over !12
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_suffixed), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 40 and any("state=opened" in c for c in got_calls), got_calls

    # 4. Bare mr-12 that HAS been pushed (refs/remotes/origin/mr-12 exists) falls back to listing so !34 wins over !12
    sha = native_gitlab.git(wt_rev, "rev-parse", "HEAD")
    native_gitlab.git(wt_rev, "update-ref", "refs/remotes/origin/mr-12", sha)
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_rev), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 34 and any("state=opened" in c for c in got_calls), got_calls

    # 5. Plain feature branch (no !N, no mr-N, no linked_mr) uses prev_mr from last.json (3 calls)
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_plain), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 15
    assert len(got_calls) == 3 and not any("state=opened" in c for c in got_calls), got_calls

    # 6. Goal with '(after !5)' does NOT mistake !5 for this workspace's MR (falls back to listing -> !16)
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_dep), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 16
    assert any("state=opened" in c for c in got_calls) and not any("/merge_requests/5" in c for c in got_calls), got_calls

    # 7. Bogus !999 in comment on a live repo falls back to listing on 404 and finds the real MR !17
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_bad_ref), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 17 and any("state=opened" in c for c in got_calls), got_calls

    # 8. Stranger's fork MR !25 on same source_branch must NOT short-circuit: falls back to listing so own !26 wins
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_fork_ref), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["mr"]["iid"] == 26 and any("state=opened" in c for c in got_calls), got_calls

    # 9. Milestone lifecycle still skips project-wide MR listing (fetches release milestone only when MR lacks one)
    (native_gitlab.home / "lifecycles").mkdir(exist_ok=True)
    (native_gitlab.home / "lifecycles" / "widgets.md").write_text("1. `mr_open`\n2. `milestone`\n3. `merge`\n")
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_goal), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["next"]["step"] == "milestone"
    assert not any("state=opened" in c for c in got_calls) and any("/milestones" in c for c in got_calls), got_calls

    # When MR already has a milestone, even /milestones is skipped
    data = json.loads(native_gitlab.spec.read_text())
    data["mrs"]["8"] = _gl_mr_rec(8, "topic", milestone="Release-1.2.3")
    native_gitlab.spec.write_text(json.dumps(data))
    res = native_gitlab.run_cli("greenlight", "scan", "--workspace", str(wt_goal), "--json")
    got_calls = native_gitlab.read_calls()
    assert res["rows"][0]["next"]["step"] != "milestone"
    assert len(got_calls) == 3 and not any("state=opened" in c or "/milestones" in c for c in got_calls), got_calls


def test_targeted_gitlab_scan_strict_errors_preserve_last_json_and_retry(native_gitlab, monkeypatch):
    """404/429/503/401, subfetch 404, and stacked-target fallback listing failures raise (strict=True),
    keep last.json intact, and make orchestrate.py tick --workspace exit non-zero so microtick._finish retries."""
    wt_goal = native_gitlab.add_wt("topic", "Merge !8: fix bug")
    native_gitlab.spec.write_text(json.dumps({"mrs": {"8": _gl_mr_rec(8, "topic")}}))
    native_gitlab.run_cli("greenlight", "scan", "--json")
    saved_before = (native_gitlab.home / "last.json").read_text()
    native_gitlab.read_calls()

    # All four forge failure classes (404 gone repo, 429, 503, 401) must fail loudly and leave last.json untouched
    monkeypatch.setattr(greenlight.time, "sleep", lambda *_: None)
    for err_msg in (
        "HTTP 404 Not Found",
        "HTTP 429 Too Many Requests",
        "HTTP 503 Service Unavailable",
        "HTTP 401 Unauthorized",
    ):
        native_gitlab.spec.write_text(json.dumps({"mrs": {}, "errors": {"merge_requests": err_msg}}))
        greenlight._backoff["spent"] = 0.0
        with pytest.raises(RuntimeError):
            greenlight.scan(workspace=str(wt_goal), save=True)
        assert (native_gitlab.home / "last.json").read_text() == saved_before, f"last.json overwritten on {err_msg}"
        native_gitlab.read_calls()

    # Subfetch 404 (/approvals on existing MR !8) must raise directly (no fallback listing, no error-row overwrite)
    native_gitlab.spec.write_text(json.dumps({
        "mrs": {"8": _gl_mr_rec(8, "topic")},
        "errors": {"/approvals": "HTTP 404 Not Found"},
    }))
    with pytest.raises(RuntimeError):
        greenlight.scan(workspace=str(wt_goal), save=True)
    got_calls = native_gitlab.read_calls()
    assert not any("state=opened" in c for c in got_calls), got_calls
    assert (native_gitlab.home / "last.json").read_text() == saved_before

    # Stacked-target fallback listing failure (mr_details succeeds, fallback list_projects fails with 503) must ALSO raise
    native_gitlab.spec.write_text(json.dumps({
        "mrs": {"8": _gl_mr_rec(8, "topic", target="parent-branch")},
        "errors": {"state=opened": "HTTP 503 Service Unavailable"},
    }))
    with pytest.raises(RuntimeError):
        greenlight.scan(workspace=str(wt_goal), save=True)
    assert (native_gitlab.home / "last.json").read_text() == saved_before
    native_gitlab.read_calls()

    # Real CLI: orchestrate.py tick --workspace exits non-zero on transient 503 so microtick._finish retries with backoff
    native_gitlab.spec.write_text(json.dumps({"mrs": {}, "errors": {"merge_requests": "HTTP 503 Service Unavailable"}}))
    tick_p = native_gitlab.run_cli("orchestrate", "tick", "--workspace", str(wt_goal), "--json", ok=False)
    assert (native_gitlab.home / "last.json").read_text() == saved_before
    microtick.enqueue(str(wt_goal), "mr", now=1000.0, immediate=True)
    k = microtick.key(microtick.workspace_root(str(wt_goal)))
    assert microtick._claim(k, 1000.0) is not None
    microtick._finish(k, tick_p.returncode, 1000.0, microtick.config())
    rec = microtick._read(k)
    assert rec.get("pending") is True and rec.get("failures") == 1 and rec.get("retry_at", 0) > 1000.0, rec


def test_targeted_scan_leaves_unrelated_stack_edges_alone(gl_home, monkeypatch):
    import stacks

    row = {"forge": "gitlab", "project": "a/b", "linked_mr": 8, "_base_branch": "main",
           "id": "work", "name": "work", "path": str(gl_home), "branch": "topic", "comment": ""}
    mr = {"iid": 8, "target_branch": "main", "source_branch": "topic", "state": "opened", "sha": "a",
          "updated_at": "now", "detailed_merge_status": "mergeable", "has_conflicts": False,
          "author": {"username": "peer"}}
    monkeypatch.setattr(greenlight, "_scan_inputs", lambda *_: ([], {}, {}))
    monkeypatch.setattr(greenlight, "_scan_rows", lambda *_, **kw: ([row], 0, {}))
    monkeypatch.setattr(greenlight, "lookup_branch", lambda _: ("topic", True))
    monkeypatch.setattr(greenlight, "lifecycle", lambda _: ("", []))
    monkeypatch.setattr(greenlight, "list_projects", lambda *_, **kw: pytest.fail("redundant listing"))

    # Known stack (in prev_rows or stacks.json as child or parent) disables targeted shortcut
    assert greenlight._targeted_gitlab_listing([row], {"work": {"stack": {"children": 1}}}) == (None, {})
    (gl_home / "stacks.json").write_text(json.dumps({"edges": {"gitlab:a/b#9": {"forge": "gitlab", "project": "a/b", "iid": 9, "parent": 8}}}))
    assert greenlight._targeted_gitlab_listing([row], {}) == (None, {})
    # Unrelated stack edge in the same project stays untouched when targeted scan succeeds
    (gl_home / "stacks.json").write_text(json.dumps({"edges": {"gitlab:a/b#99": {"forge": "gitlab", "project": "a/b", "iid": 99, "parent": 98, "seen": int(time.time())}}}))

    calls = []
    expect_scanned = [False]

    def details(*args):
        calls.append(args)
        return mr.copy()

    def evaluate(rows, prev, failed, scanner):
        result = scanner.find_mr(rows[0])
        assert bool(scanner.stack_ctx["scanned"]) == expect_scanned[0]
        return [result]

    monkeypatch.setattr(greenlight, "mr_details", details)
    monkeypatch.setattr(greenlight, "_evaluate_rows", evaluate)
    monkeypatch.setattr(greenlight, "_finish_rows", lambda rows, *_: rows)
    assert greenlight._scan(save=False, only="work")["rows"] == [mr]
    assert len(calls) == 1
    assert "gitlab:a/b#99" in stacks.load()["edges"]

    # Closed linked MR stays targeted without listing and never duplicates mr_details
    mr["sha"] = "new"
    mr["state"] = "closed"
    assert greenlight._scan(save=False, only="work")["rows"] == [mr]
    assert len(calls) == 2

    # Stacked MR falls back to list_projects AND reuses prefetched mr when full fingerprint matches
    mr.update(state="opened", target_branch="parent")
    expect_scanned[0] = True
    listed_calls = []

    def fake_list(*args, **kw):
        listed_calls.append(kw)
        return ({}, {}, {}, {("a/b", 8): mr.copy()}, {})

    monkeypatch.setattr(greenlight, "list_projects", fake_list)
    assert greenlight._scan(save=False, only="work")["rows"] == [mr]
    assert len(calls) == 3 and len(listed_calls) == 1 and listed_calls[0].get("strict") is True

    # Full-fingerprint mismatch (same updated_at & sha, but detailed_merge_status moved to conflict):
    # MUST refetch via mr_details instead of serving stale prefetched MR or poisoning mr_cache.json
    conflict_mr = mr | {"detailed_merge_status": "conflict", "has_conflicts": True}
    detail_seq = [mr.copy(), conflict_mr.copy()]
    monkeypatch.setattr(greenlight, "mr_details", lambda *args: calls.append(args) or detail_seq.pop(0))
    monkeypatch.setattr(greenlight, "list_projects", lambda *_, **kw: ({}, {}, {}, {("a/b", 8): conflict_mr.copy()}, {}))
    got = greenlight._scan(save=False, only="work")["rows"][0]
    assert got["detailed_merge_status"] == "conflict" and len(calls) == 5
    cached = json.loads((gl_home / "mr_cache.json").read_text())["mrs"]["gitlab:a/b#8"]
    assert cached["mr"]["detailed_merge_status"] == "conflict"

    # Opened prefetched MR that closed before fallback list_projects (absent from open listing): MUST refetch
    closed_mr = mr | {"state": "closed"}
    detail_seq = [mr.copy(), closed_mr.copy()]
    monkeypatch.setattr(greenlight, "mr_details", lambda *args: calls.append(args) or detail_seq.pop(0))
    monkeypatch.setattr(greenlight, "list_projects", lambda *_, **kw: ({}, {}, {}, {}, {}))
    got = greenlight._scan(save=False, only="work")["rows"][0]
    assert got["state"] == "closed" and len(calls) == 7

    # Closed non-linked MR falls back to list_projects so a replacement open MR on the branch is found
    row_unlinked = row | {"linked_mr": None, "comment": "Merge !8: fix"}
    monkeypatch.setattr(greenlight, "_scan_rows", lambda *_, **kw: ([row_unlinked], 0, {}))
    mr.update(state="closed", target_branch="main")
    mr9 = mr | {"iid": 9, "state": "opened"}
    monkeypatch.setattr(greenlight, "list_projects", lambda *_, **kw: ({("a/b", "topic"): 9}, {}, {}, {("a/b", 9): mr9}, {}))
    monkeypatch.setattr(greenlight, "mr_details", lambda proj, iid, forge="gitlab": (mr9 if iid == 9 else mr).copy())
    assert greenlight._scan(save=False, only="work")["rows"] == [mr9]
