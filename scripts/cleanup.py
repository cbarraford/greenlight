#!/usr/bin/env python3
"""Delete Orca workspaces whose work has landed or been abandoned.

    cleanup.py scan [--json]      # list candidates + kept/skipped workspaces, change nothing
    cleanup.py precheck           # Orca precheck: exit 0 = candidates exist (start the agent), 1 = skip, 2 = scan failed
    cleanup.py apply [--json]     # remove every candidate via `orca worktree rm` (the repo's approved
                                  # .greenlight.json teardown runs first: trust.py; a failed one only warns)
    cleanup.py apply --rescan     # the same, from the app's refresh (fired once its `greenlight.py scan` exits 0, not awaited);
                                  # skipped while an orchestrate.py tick holds orchestrate.lock (the tick cleans up itself)

A workspace is a candidate when its MR/PR is merged or closed, or is someone else's MR that I've
approved (or, for a review checkout, one GitLab won't let me approve), or (no MR/PR at all) when the branch tip is already contained in origin/<default branch>.
Its MRs are the union of: the linked GitLab MR (or GitHub PR) when Orca has one, the MR named by the
workspace comment ("Review !N" / "Merge !N") or an `mr-N` branch, and every MR/PR whose source branch
is the branch's upstream name (falling back to the local name). The newest of them decides: if it is
open the workspace is kept; an older open MR behind a newer merged/closed one is stale and ignored.

Orca can list one worktree twice (one entry without the linked MR); entries are merged by path first,
so the stale twin can't keep a finished workspace alive. A detached HEAD is only considered when it
names an MR (review checkouts); every other detached tree is kept.

Nothing is removed unless nothing can be lost. Never touched: the repo's main checkout, detached
HEADs (e.g. cache trees), pinned workspaces, the default branch, and anything whose state
can't be observed. A candidate is skipped (and reported) when it has uncommitted or untracked
changes, a local tip that no MR/PR head, pushed MR version or remote contains (unless a squash or rebase merge
already landed all of it: squash_landed), or a terminal that printed output in the last ACTIVE_MINUTES (an idle
transcript-tracked agent redrawing its prompt doesn't count: in_use), or, unless its MR merged, an agent holding text
you typed but haven't sent (_unsent_draft; merged, the text goes once in_use clears it, and the reason says so).
`apply` asks Chief once about the finished workspaces it still skips (ask_chief).

A merged-looking branch with no MR could just be a fresh branch with no commits yet, so that case
also requires the branch to have been pushed under its own name, or the workspace to be idle for
FRESH_HOURS.

Stdlib only. Needs `glab` (gitlab.com) and `gh` (github.com) authenticated.
"""

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_common  # noqa: E402
import bins  # noqa: E402
import blocking  # noqa: E402
import diag  # noqa: E402
import external  # noqa: E402
import fullsend  # noqa: E402
import greenlight  # noqa: E402

ACTIVE_MINUTES = 30
FRESH_HOURS = 48
SEED_MAX_AGE = 120  # seconds: reuse fresh last.json / mr_cache.json state before redundant forge lookups
# Used when orchestrate.py sets GREENLIGHT_CLEANUP_TICK=1: a one-workspace tick leaves the other rows' scan time old,
# so the 120 s limit made cleanup ask the forge about all of them. A reused fact only ever keeps a workspace, never deletes one.
TICK_SEED_AGE = 3600
ME = greenlight.ME
from _gl import paths as _paths


def _log_file() -> Path:
    return globals().get("LOG") or _paths.state_path("log.jsonl")


def __getattr__(name: str):
    if name == "LOG":
        return _paths.state_path("log.jsonl")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
NOW_MS = time.time() * 1000
MR_REF = re.compile(r"^(?:Review|Merge) [!#](\d+)\b")  # greenlight's workspace comments: "Review !1768: ..." / "Merge #12: ..."
REVIEW_REF = re.compile(r"^Review ([!#])(\d+)\b")  # detached-HEAD review checkout comment
MR_BRANCH = re.compile(r"^mr-(\d+)$")  # review checkouts of someone else's MR: `mr-1768`
GH_FORCE_PUSH_QUERY = (
    "query($owner:String!,$name:String!,$n:Int!,$after:String){"
    "repository(owner:$owner,name:$name){"
    "pullRequest(number:$n){"
    "timelineItems(first:100,after:$after,itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]){"
    "pageInfo{hasNextPage endCursor}"
    "nodes{... on HeadRefForcePushedEvent{beforeCommit{oid} afterCommit{oid}}}"
    "}}}}"
)
GH_PR_COMMITS_QUERY = (
    "query($owner:String!,$name:String!,$n:Int!,$after:String){"
    "repository(owner:$owner,name:$name){"
    "pullRequest(number:$n){"
    "commits(first:100,after:$after){"
    "pageInfo{hasNextPage endCursor}"
    "nodes{commit{oid}}"
    "}}}}"
)
GH_COMMIT_QUERY = (
    "query($owner:String!,$name:String!,$oid:GitObjectID!){"
    "repository(owner:$owner,name:$name){object(oid:$oid){__typename oid}}}"
)

GH_BRANCH_PR_FIELDS = ("number state headRefOid headRefName author{login} mergedAt closedAt isCrossRepository "
                       "headRepository{name nameWithOwner} headRepositoryOwner{login} baseRefName title url")
GH_BRANCH_PRS = (f"pullRequests(first:30,headRefName:$%s,orderBy:{{field:CREATED_AT,direction:DESC}}){{"
                 f"pageInfo{{hasNextPage}} nodes{{{GH_BRANCH_PR_FIELDS}}}}}")
PR_HISTORY, PR_HISTORY_MAX = "pr_history.json", 500  # merged GitHub PRs' commit ids, the newest 500 PRs
NOT_FOUND_FILE, NOT_FOUND_TTL, NOT_FOUND_MAX = "cleanup_not_found.json", 6 * 3600, 500
GH_BRANCHES_PER_QUERY = 50  # a query costs one point per 100 lists in it, rounded up
GL_PREFETCH_BATCH = 20
GL_CLEANUP_MR_FIELDS = (
    "iid state diffHeadSha title webUrl mergedAt closedAt sourceBranch targetBranch "
    "sourceProjectId targetProjectId author { username } "
    "approvedBy { pageInfo { hasNextPage } nodes { username } }"
)

_CACHE_LOCK = threading.Lock()
_GH_ME_LOCK = threading.Lock()
_TURN_MS_CACHE: dict[tuple[str, int, int, int, int], float] = {}
_LAST_ROWS_CACHE: tuple[tuple[str, int, int, int, int] | None, list] = (None, [])
_LAST_DATA_CACHE: tuple[tuple[str, int, int, int, int] | None, dict] = (None, {})
_MR_CACHE_DATA: tuple[tuple[str, int, int, int, int] | None, dict] = (None, {})
_NOT_FOUND_DATA: tuple[tuple[str, int, int, int, int] | None, dict] = (None, {})


_GH_USER_RE = re.compile(r"\A[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:_[A-Za-z0-9]{3,8}|\[bot\])?\Z")
_GH_APP_BOT_RE = re.compile(r"\Aapp/[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\Z")
_GL_USER_RE = re.compile(r"\A[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*\Z")


def _valid_forge_user(value, *, forge="gitlab", allow_app_bot=False):
    """Return `value` when it is a valid forge login/username, else None."""
    if not isinstance(value, str) or not value:
        return None
    if forge == "github":
        if len(value) > 39:
            return None
        if _GH_USER_RE.fullmatch(value) or (allow_app_bot and _GH_APP_BOT_RE.fullmatch(value)):
            return value
        return None
    if forge == "gitlab":
        if len(value) > 255 or value.lower().endswith((".git", ".atom")):
            return None
        return value if _GL_USER_RE.fullmatch(value) else None
    return None


def _canon_forge_user(value, forge):
    """Canonical comparison key for a validated forge username (maps GitHub `app/<slug>` to `<slug>[bot]`)."""
    low = value.casefold()
    return f"{low[4:]}[bot]" if forge == "github" and low.startswith("app/") else low


def clear_caches():
    """Reset stat-keyed file caches (used by tests and callers needing fresh reads)."""
    global _LAST_ROWS_CACHE, _LAST_DATA_CACHE, _MR_CACHE_DATA, _NOT_FOUND_DATA
    with _CACHE_LOCK:
        _TURN_MS_CACHE.clear()
        _LAST_ROWS_CACHE = (None, [])
        _LAST_DATA_CACHE = (None, {})
        _MR_CACHE_DATA = (None, {})
        _NOT_FOUND_DATA = (None, {})


def run(cmd, cwd=None, timeout=60, check=True):
    if cmd and Path(cmd[0]).name in greenlight.FORGE_TOOLS:  # forge reads: traced, retried on a blip or a 429
        try:
            out = greenlight.run(cmd, timeout=timeout, tries=3, cwd=cwd)
        except RuntimeError as e:
            err = (getattr(e, "_gl_err", None) or str(e)).strip()
            if check:
                wrapped = RuntimeError(f"{' '.join(cmd)}: {err[:300]}")
                for attr in ("_gl_tool", "_gl_class", "_gl_rc", "_gl_err"):
                    if (val := getattr(e, attr, None)) is not None:
                        setattr(wrapped, attr, val)
                raise wrapped from None
            return subprocess.CompletedProcess(cmd, getattr(e, "_gl_rc", None) or 1, "", err)
        return subprocess.CompletedProcess(cmd, 0, out, "")
    p = subprocess.run(bins.argv(cmd), cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {(p.stderr or p.stdout).strip()[:300]}")
    return p


def orca(*args):
    return greenlight.orca(*args, timeout=300)  # rm of a big tree is slow


def git(path, *args, check=True):
    return run(["git", "-C", path, *args], check=check).stdout.strip()


def is_ancestor(path, a, b):
    return run(["git", "-C", path, "merge-base", "--is-ancestor", a, b], check=False).returncode == 0


class Repo:
    """Per-repo facts shared by every worktree of that repo: forge, project, default branch."""

    def __init__(self, path):
        self.path = path
        self.error = None
        self.remote = "origin"
        self.head_repo = ""
        try:
            origin_url = git(path, "remote", "get-url", "origin")
            base_name, url = greenlight.ade_common.base_remote(path)
            if not base_name or base_name == "origin":
                base_name, url = "origin", origin_url
            self.remote = base_name
            run(["git", "-C", path, "fetch", "--quiet", "--prune", "origin"], timeout=180)
            if base_name != "origin":
                run(["git", "-C", path, "fetch", "--quiet", "--prune", base_name], timeout=180)
            head = git(path, "symbolic-ref", "--short", f"refs/remotes/{base_name}/HEAD", check=False)
            if not head:
                run(["git", "-C", path, "remote", "set-head", base_name, "--auto"], check=False)
                head = git(path, "symbolic-ref", "--short", f"refs/remotes/{base_name}/HEAD")
            self.base = head  # e.g. origin/develop or upstream/main
            self.default = head.split("/", 1)[1]
        except Exception as e:  # no origin, offline, ...
            self.error = greenlight.no_origin(path) or str(e)
            return
        host, proj = greenlight.ade_common.parse_remote_url(url)
        self.host, self.project, self._gh_me = host or "", proj or "", None
        self._forge = greenlight.forge_for_host(self.host)
        if not self._forge:
            self.error = f"unsupported forge {self.host}"
            return
        if self._forge == "github" and base_name != "origin":
            ohost, oproj = greenlight.ade_common.parse_remote_url(origin_url)
            if ohost and oproj and ohost.lower() == self.host.lower() and oproj.lower() != self.project.lower():
                self.head_repo = oproj

    @property
    def forge(self):
        return self._forge if hasattr(self, "_forge") else greenlight.forge_for_host(getattr(self, "host", ""))

    def _glab_host_flags(self):
        if self.host and (self.host != "gitlab.com" or any(os.environ.get(v) for v in ("GITLAB_HOST", "GITLAB_URI", "GL_HOST"))):
            return ["--hostname", self.host]
        return []

    def _glab(self, endpoint):
        return json.loads(run(["glab", "api", *self._glab_host_flags(), endpoint]).stdout)

    def _glab_graphql(self, query, raw=()):
        """Run a read-only GitLab GraphQL query for this repo; returns `data` dict or None on failure."""
        if self.forge != "gitlab" or not self.project:
            return None
        cmd = ["glab", "api", *self._glab_host_flags(), "graphql", "-f", f"path={self.project}", "-f", f"query={query}"]
        for k, v in raw:
            cmd += ["-f", f"{k}={v}"]
        try:
            payload = json.loads(run(cmd).stdout)
        except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, TypeError):
            return None
        if not isinstance(payload, dict) or payload.get("errors"):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def _gh_repo(self):
        return f"{self.host}/{self.project}" if self.host and self.host != "github.com" else self.project

    def _gh_api_cmd(self, *args):
        cmd = ["gh", "api"]
        if self.host and (self.host != "github.com" or os.environ.get("GH_HOST")):
            cmd += ["--hostname", self.host]
        cmd.extend(args)
        return cmd

    def _prefetch_gitlab(self, branches, iids=()):
        """Batch-fetch GitLab MRs for multiple branches/iids in one GraphQL query per batch."""
        bnames = sorted(set(filter(None, branches)))
        inums = sorted({int(n) for n in iids if n})
        if len(bnames) + len(inums) < 2:
            return
        found_b: dict[str, list] = {}
        found_i: dict[int, dict | None] = {}
        for i in range(0, max(len(bnames), len(inums)), GL_PREFETCH_BATCH):
            b_part = bnames[i:i + GL_PREFETCH_BATCH]
            i_part = inums[i:i + GL_PREFETCH_BATCH]
            parts = _gl_prefetch_parts(b_part, i_part)
            query = f"query($path: ID!) {{ project(fullPath: $path) {{ {' '.join(parts)} }} }}"
            proj = (self._glab_graphql(query) or {}).get("project")
            if not isinstance(proj, dict):
                continue
            _collect_gl_prefetched_branches(proj, b_part, found_b)
            _collect_gl_prefetched_iids(proj, i_part, found_i)
        self._gl_found_branches = found_b
        self._gl_found_iids = found_i

    def prefetch(self, branches, iids=()):
        """Read every PR/MR of these branches in one batched GraphQL query per repo, for mrs() to answer from."""
        if self.error:
            return
        if self.forge == "gitlab":
            self._prefetch_gitlab(branches, iids)
            return
        if self.forge != "github":
            return
        found: dict[str, list] = {}
        truncated: set[str] = set()
        names = sorted(set(filter(None, branches)))
        for i in range(0, len(names), GH_BRANCHES_PER_QUERY):
            part = {f"b{n}": b for n, b in enumerate(names[i:i + GH_BRANCHES_PER_QUERY])}
            query = (f"query($owner:String!,$name:String!,{','.join(f'${k}:String!' for k in part)}){{"
                     f"repository(owner:$owner,name:$name){{{' '.join(f'{k}:{GH_BRANCH_PRS % k}' for k in part)}}}}}")
            repo = (self._gh_graphql(query, raw=list(part.items())) or {}).get("repository") or {}
            for k, b in part.items():
                conn = repo.get(k) or {}
                nodes = conn.get("nodes")
                if not (isinstance(nodes, list) and all(isinstance(p, dict) for p in nodes)):
                    continue
                if (conn.get("pageInfo") or {}).get("hasNextPage"):
                    truncated.add(b)
                    if getattr(self, "head_repo", ""):
                        continue  # truncated fork page: let _gh_prs paginate so an older open PR isn't hidden by a newer closed one
                found[b] = nodes
        self._gh_found = found
        self._gh_truncated = truncated

    def _repo_me_lock(self):
        lock = getattr(self, "_me_lock", None)
        if lock is None:
            with _GH_ME_LOCK:
                lock = getattr(self, "_me_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._me_lock = lock
        return lock

    def github_me(self):
        with self._repo_me_lock():
            if (err := getattr(self, "_gh_me_err", None)) is not None:
                raise RuntimeError(err)
            if getattr(self, "_gh_me", None) is None:
                try:
                    data = json.loads(run(self._gh_api_cmd("user")).stdout)
                    login = _valid_forge_user(data.get("login") if isinstance(data, dict) else None, forge="github")
                    if login is None:
                        raise RuntimeError("missing GitHub login")
                except Exception as e:
                    self._gh_me_err: str | None = str(e) or type(e).__name__
                    raise
                self._gh_me = login
            return self._gh_me

    def gitlab_me(self):
        with self._repo_me_lock():
            if (err := getattr(self, "_gl_me_err", None)) is not None:
                raise RuntimeError(err)
            if getattr(self, "_gl_me", None) is None:
                try:
                    data = self._glab("user")
                    username = _valid_forge_user(data.get("username") if isinstance(data, dict) else None, forge="gitlab")
                    if username is None:
                        raise RuntimeError("missing GitLab username")
                except Exception as e:
                    self._gl_me_err: str | None = str(e) or type(e).__name__
                    raise
                self._gl_me = username
            return self._gl_me

    def is_others_mr(self, mr):
        """True when `mr` is known to be authored by someone else on this repo's forge (fails closed on error)."""
        if not isinstance(mr, dict) or self.forge not in ("gitlab", "github"):
            return False
        author = _valid_forge_user(mr.get("author"), forge=self.forge, allow_app_bot=self.forge == "github")
        if author is None:
            return False
        try:
            me = self.gitlab_me() if self.forge == "gitlab" else self.github_me()
        except Exception:  # noqa: BLE001 - fail closed when forge login can't be verified
            return False
        me = _valid_forge_user(me, forge=self.forge)
        return me is not None and _canon_forge_user(author, self.forge) != _canon_forge_user(me, self.forge)

    def _gh_prs(self, branch, iids):
        """The PRs numbered iids, then every PR of `branch`: from prefetch() where it has them, else asked now."""
        fields = ("number,state,headRefOid,headRefName,author,latestReviews,mergedAt,closedAt,"
                  "isCrossRepository,headRepository,headRepositoryOwner,baseRefName,title,url")
        found = getattr(self, "_gh_found", None) or {}
        truncated = getattr(self, "_gh_truncated", None) or ()
        by_number = {p["number"]: p for ps in found.values() for p in ps}

        def view(n):
            return json.loads(run(["gh", "pr", "view", str(n), "-R", self._gh_repo(), "--json", fields]).stdout)

        ps = [by_number.get(n) or view(n) for n in iids]
        by_branch: list = []
        head_repo = getattr(self, "head_repo", "")
        if branch in found and not (head_repo and branch in truncated):
            by_branch = greenlight._forge.gh_fork_candidates(found[branch], head_repo) if head_repo else found[branch]
        elif branch and head_repo:
            by_branch, truncated = greenlight._forge.gh_find_fork_prs(
                self.project, branch, head_repo, fields=GH_BRANCH_PR_FIELDS, first_only=False, gl=greenlight._SELF,
            )
            if truncated:
                raise RuntimeError(f"fork PR lookup truncated for {self.project}:{branch}")
        elif branch:
            by_branch = json.loads(run(["gh", "pr", "list", "-R", self._gh_repo(), "--head", branch, "--state", "all",
                                        "--json", fields]).stdout)
        ps += by_branch
        me = self.github_me() if any(p["state"] == "OPEN" for p in ps) else None
        # prefetch() leaves out the reviews: they matter only on someone else's open PR, which my approval finishes
        return [view(p["number"]) if "latestReviews" not in p and p["state"] == "OPEN" and (p["author"] or {}).get("login") != me
                else p for p in ps], me

    def _gl_mr_state(self, m, pid, branch):
        norm = {"opened": "open", "locked": "open", "merged": "merged", "closed": "closed"}
        state = norm[m["state"]]
        if state != "open" or m["author"]["username"] == ME:
            return state
        blk = blocking.cached()
        if blk is None or f"{self.project}!{m['iid']}" in blk:
            return state  # still blocked on me, or blocking roster cache unavailable (fail closed): keep it
        if isinstance(ab := m.get("_prefetched_approved_by"), list) and ME in ab:
            return "approved by me"
        # Review checkout: my approval finishes my part, same as a merge would.
        ap = self._glab(f"projects/{pid}/merge_requests/{m['iid']}/approvals")
        if any(a["user"]["username"] == ME for a in ap.get("approved_by", [])):
            return "approved by me"
        if not ap.get("user_can_approve", True) and m["source_branch"] != branch:
            return "not mine to approve"  # review checkout, my commits are in it: nothing left for me
        return state

    def _gl_resolve_iid(self, pid, iid, allow_seed, found_i):
        if allow_seed and iid in found_i:
            if found_i[iid] is None:
                _record_not_found(self.host, self.project, iid)
            else:
                _clear_not_found(self.host, self.project, iid)
            return found_i[iid]
        if allow_seed and (cached := _cached_merged_gitlab_mr(self.host, self.project, iid)) is not None:
            _clear_not_found(self.host, self.project, iid)
            return cached
        if allow_seed and _is_not_found(self.host, self.project, iid):
            return None
        try:
            got = self._glab(f"projects/{pid}/merge_requests/{iid}")
            _clear_not_found(self.host, self.project, iid)
            return got
        except RuntimeError as e:
            cls = getattr(e, "_gl_class", None)
            is_404 = cls == "not_found" or (cls is None and greenlight.forge_class(str(e)) == "not_found")
            if is_404:  # a comment can name an MR that isn't in this project
                _record_not_found(self.host, self.project, iid)
                return None
            raise

    def _gl_mrs(self, branch, iids, *, allow_seed=True):
        pid = urllib.parse.quote(self.project, safe="")
        found_b = getattr(self, "_gl_found_branches", None) or {}
        found_i = getattr(self, "_gl_found_iids", None) or {}
        ms = []
        if branch:
            if allow_seed and branch in found_b:
                ms = list(found_b[branch])
            else:
                q = urllib.parse.urlencode({"source_branch": branch, "state": "all", "order_by": "created_at"})
                ms = self._glab(f"projects/{pid}/merge_requests?{q}")
        listed = {m["iid"] for m in ms if m.get("sha") and m.get("state") == "opened"}
        listed_all = {m["iid"] for m in ms if m.get("iid") is not None}
        for iid in dict.fromkeys(iids):
            if iid in listed_all:
                _clear_not_found(self.host, self.project, iid)
            if iid not in listed and (got := self._gl_resolve_iid(pid, iid, allow_seed, found_i)) is not None:
                ms.insert(0, got)
        out = {}
        for m in ms:
            if m["iid"] in out:
                continue
            state = self._gl_mr_state(m, pid, branch)
            out[m["iid"]] = {"label": f"!{m['iid']}", "iid": m["iid"], "state": state, "sha": m.get("sha"),
                             "author": m["author"].get("username") if isinstance(m.get("author"), dict) else None,
                             "source_branch": m.get("source_branch"),
                             "title": m.get("title"), "web_url": m.get("web_url"),
                             "merged_at": _ms(m.get("merged_at")), "target": m.get("target_branch"),
                             "ended_at": _ms(m.get("merged_at") or m.get("closed_at")),
                             "strangers": greenlight.strangers_fork(m)}
        return sorted(out.values(), key=lambda m: -m["iid"])

    def mrs(self, branch, iids=(), *, allow_seed=True):
        """[{label, iid, state, sha}] for the given MR/PR numbers plus every MR/PR whose source branch is
        `branch` (skipped when None), deduped, newest first; state normalised to open/merged/closed."""
        if self.forge == "gitlab":
            return self._gl_mrs(branch, iids, allow_seed=allow_seed)
        ps, me = self._gh_prs(branch, iids)
        head_repo = getattr(self, "head_repo", "")
        # gh states are OPEN / MERGED / CLOSED: a merged or closed PR finishes the workspace like a merged/closed MR.
        # Review checkout: my approval finishes my part. ponytail: GitHub has no "can't approve" case to mirror
        out = {p["number"]: {"label": f"#{p['number']}", "iid": p["number"], "sha": p["headRefOid"],
                             "author": p["author"].get("login") if isinstance(p.get("author"), dict) else None,
                             "source_branch": p.get("headRefName"),
                             "title": p.get("title"), "web_url": p.get("url"),
                             "merged_at": _ms(p.get("mergedAt")), "target": p.get("baseRefName"),
                             "ended_at": _ms(p.get("mergedAt") or p.get("closedAt")),
                             "strangers": (False if greenlight._forge.gh_matches_head_repo(p, head_repo)
                                           else True if greenlight._forge.gh_deleted_fork_owner_match(p, head_repo)
                                           else greenlight.strangers_fork(p)), "state":
                             "approved by me" if p["state"] == "OPEN" and (p["author"] or {}).get("login") != me
                             and any((r.get("author") or {}).get("login") == me and r.get("state") == "APPROVED" for r in p["latestReviews"])
                             else p["state"].lower()} for p in reversed(ps)}
        return sorted(out.values(), key=lambda m: -m["iid"])

    def _gh_graphql(self, query, fields=(), raw=()):
        """Run a read-only GitHub GraphQL query for this repo; returns `data` dict or None on any failure."""
        if self.forge != "github" or "/" not in self.project:
            return None
        owner, name = self.project.split("/", 1)
        cmd = self._gh_api_cmd("graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"query={query}")
        for k, v in fields:
            cmd += ["-F", f"{k}={v}"]
        for k, v in raw:
            cmd += ["-f", f"{k}={v}"]
        try:
            payload = json.loads(run(cmd).stdout)
        except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, TypeError):
            return None
        if not isinstance(payload, dict) or payload.get("errors"):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def _gh_oids(self, query, field, iid, extract):
        """Every commit id `extract` finds in a paginated list of a GitHub PR, or None on missing or incomplete evidence."""
        oids: list[str] = []
        seen_cursors: set[str] = set()
        after: str | None = None
        while True:
            raw = [("after", after)] if after is not None else []
            data = self._gh_graphql(query, fields=[("n", iid)], raw=raw)
            page = (((data or {}).get("repository") or {}).get("pullRequest") or {}).get(field)
            if not isinstance(page, dict) or not isinstance(page.get("nodes"), list):
                return None
            oids += extract(page["nodes"])
            page_info = page.get("pageInfo")
            if not isinstance(page_info, dict) or not isinstance(page_info.get("hasNextPage"), bool):
                return None
            if not page_info["hasNextPage"]:
                return list(dict.fromkeys(oids))
            cursor = page_info.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
            after = cursor

    def _gh_pushed_heads(self, iid):
        """The commits a GitHub PR's force-push timeline names; fail closed ([]) on missing or incomplete evidence."""
        return self._gh_oids(GH_FORCE_PUSH_QUERY, "timelineItems", iid, _force_push_oids) or []

    def pushed_with(self, m, tip):
        """Whether `tip` was ever pushed to GitHub PR `m`: a head it had, or one of its commits. A merged PR's history no
        longer changes, so a complete one is read once: a merged workspace kept for its local commits asks every pass."""
        key = f"{self.host}/{self.project}#{m['iid']}"
        if m["state"] == "merged" and isinstance(known := _load_pr_history().get(key), list):
            return tip in known
        heads = self._gh_oids(GH_FORCE_PUSH_QUERY, "timelineItems", m["iid"], _force_push_oids)
        if tip in (heads or []):
            return True
        commits = self._gh_oids(GH_PR_COMMITS_QUERY, "commits", m["iid"], _commit_oids)
        if m["state"] == "merged" and heads is not None and commits:
            _save_pr_history(key, list(dict.fromkeys([*heads, *commits])))
        return tip in (commits or [])

    def pushed_heads(self, iid):
        """Every head the MR/PR has had: GitLab diff versions, or GitHub force-push timeline commits.
        GitLab rebases an MR before merging and deletes its branch; GitHub force-pushes replace the PR head."""
        if self.forge == "gitlab":
            pid = urllib.parse.quote(self.project, safe="")
            vs = self._glab(f"projects/{pid}/merge_requests/{iid}/versions?per_page=100")
            return [v["head_commit_sha"] for v in vs if v.get("head_commit_sha")]
        if self.forge == "github":
            return self._gh_pushed_heads(iid)
        return []

    def commit_recoverable(self, sha):
        """Whether `sha` currently resolves as a Commit object in this GitHub repository."""
        if not sha or self.forge != "github":
            return False
        data = self._gh_graphql(GH_COMMIT_QUERY, raw=[("oid", sha)])
        obj = ((data or {}).get("repository") or {}).get("object")
        return isinstance(obj, dict) and obj.get("__typename") == "Commit" and obj.get("oid") == sha


def _force_push_oids(nodes):
    """Extract non-empty commit OIDs from GitHub HeadRefForcePushedEvent nodes."""
    oids = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        for key in ("beforeCommit", "afterCommit"):
            commit = node.get(key)
            oid = commit.get("oid") if isinstance(commit, dict) else None
            if isinstance(oid, str) and oid:
                oids.append(oid)
    return oids


def _commit_oids(nodes):
    """Commit ids of a GitHub PR's `commits` nodes."""
    commits = [n.get("commit") for n in nodes if isinstance(n, dict)]
    return [c["oid"] for c in commits if isinstance(c, dict) and isinstance(c.get("oid"), str) and c["oid"]]


def _load_pr_history():
    """{host/project#iid: [commit id]} of merged GitHub PRs (pushed_with)."""
    try:
        data = json.loads(_paths.state_path(PR_HISTORY).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_pr_history(key, oids):
    from _gl import state_io  # noqa: PLC0415
    f = _paths.state_path(PR_HISTORY)
    with contextlib.suppress(OSError), state_io.file_lock(f.with_suffix(".lock")):
        known = {k: v for k, v in _load_pr_history().items() if k != key} | {key: oids}
        state_io.write_private_atomic(f, json.dumps(dict(list(known.items())[-PR_HISTORY_MAX:])))


def _gl_pushed_heads(repo, m):
    """GitLab MR diff-version heads, reusing pr_history.json for immutable merged MRs."""
    if repo.forge != "gitlab":
        return repo.pushed_heads(m["iid"])
    key = f"{getattr(repo, 'host', '')}/{repo.project}!{m['iid']}"
    if m["state"] == "merged" and isinstance(known := _load_pr_history().get(key), list):
        return known
    heads = repo.pushed_heads(m["iid"])
    if m["state"] == "merged" and heads:
        _save_pr_history(key, list(dict.fromkeys(heads)))
    return heads


def _pushed_head_safe(repo, tip, finished, contains):
    """Whether `tip` matches an earlier pushed head or commit of a finished MR/PR.
    GitLab keeps permanent diff versions (ancestry is safe). GitHub force-push and squash-merged PR commits
    have no ref after branch deletion and prove neither that changes landed on a closed PR nor that the commit
    wasn't GC'd, so require a merged or approved-by-me PR, an exact commit ID match, and a live Commit object."""
    if repo.forge == "github":
        eligible = [m for m in finished if m["state"] in ("merged", "approved by me")]
        return (
            any(repo.pushed_with(m, tip) for m in eligible)
            and repo.commit_recoverable(tip)
        )
    return any(contains(sha) for m in finished for sha in _gl_pushed_heads(repo, m))


def _ms(iso):
    """A forge timestamp (ISO 8601) in epoch ms, None when there isn't one."""
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000 if iso else None  # Z: < 3.11
    except ValueError:
        return None


def squash_landed(path, tip, base):
    """True when a squash or rebase merge already put tip's changes on base, though tip's SHAs aren't there: merging tip
    into base cleanly changes nothing (merge-tree's result is base's own tree). A conflict, or a clean merge that changes
    the tree, means tip may hold work base lacks: False, a human looks. Commit subjects are never proof: a generic one
    ("fix lint") turns up in some squash body on base and would clear an unrelated unpushed commit (#311 review)."""
    p = run(["git", "-C", path, "merge-tree", "--write-tree", base, tip], check=False)
    return p.returncode == 0 and p.stdout.split()[:1] == [git(path, "rev-parse", f"{base}^{{tree}}", check=False)]


def _entry_stamp(line):
    """A transcript line's own top-level time (ms), else None: never one nested in a tool input or a snapshot. Claude and
    Codex write `timestamp`, agy `created_at`."""
    with contextlib.suppress(ValueError, RecursionError):  # RecursionError: a pathologically nested line
        entry = json.loads(line)
        if isinstance(entry, dict):
            stamp = entry.get("timestamp") or entry.get("created_at")
            return _ms(stamp) if isinstance(stamp, str) else None
    return None


def _turn_ms(f):
    """The newest entry `timestamp` in the tail of transcript f, else its mtime. Not the mtime first: Claude Code appends
    untimed metadata (last-prompt, mode, session-owner, ...) when a session is only reopened or re-attached, so the file
    moves with no turn, and a merged workspace looked busy for good."""
    st = os.stat(f)
    key = (str(f), *diag.stat_key(f, st))
    with _CACHE_LOCK:
        cached = _TURN_MS_CACHE.get(key)
    if cached is not None:
        return cached
    with open(f, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - (1 << 18)))  # ponytail: last 256 KB; one bigger untimed line falls back to the mtime
        tail = fh.read().decode(errors="replace")
    stamps = [t for t in map(_entry_stamp, tail.split("\n")) if t]  # \n only: JSON leaves U+2028 unescaped; a cut first line won't parse
    val = max(stamps) if stamps else st.st_mtime * 1000
    with _CACHE_LOCK:
        if len(_TURN_MS_CACHE) >= 2048:
            _TURN_MS_CACHE.clear()
        _TURN_MS_CACHE[key] = val
    return val


def last_turn_ms(path):
    """When an agent session in path last wrote a turn to its transcript (Claude, with its subagents; Codex; agy), else None."""
    import dash  # noqa: PLC0415 - heavy, and only a workspace with a busy terminal needs it
    files = [f for f, _ in dash.transcript_files(path)]
    folder = ade_common.project_folder(path)
    files += [f for root in ade_common.claude_projects() for f in (root / folder).glob("*/subagents/**/*.jsonl")]  # Workflow agents: subagents/workflows/<run>/
    times = []
    for f in files:
        with contextlib.suppress(OSError):
            times.append(_turn_ms(Path(f)))
    return max(times, default=None)


def idle_since_ms(wt):
    """When the workspace was last touched: Orca's lastActivityAt, else the newest of an agent turn and a HEAD move
    (checkout, commit, reset: its reflog). The native engine lists no lastActivityAt, and its lastOutputAt moves with
    idle redraws, so the FRESH_HOURS rule read every workspace as idle 0h and never fired. None of them: now (keep)."""
    if wt.get("lastActivityAt"):
        return wt["lastActivityAt"]
    # the reflog entry's own time (HEAD@{<epoch>}), not %ct: a fresh worktree off an old main would read as idle for days
    head = git(wt["path"], "log", "-g", "-1", "--no-show-signature", "--date=unix", "--format=%gd", "HEAD", check=False)
    moved = re.fullmatch(r"HEAD@\{(\d+)\}", head)
    times = [t for t in (last_turn_ms(wt["path"]), int(moved[1]) * 1000 if moved else None) if t]
    return max(times, default=NOW_MS)


TRANSCRIPTS = ("claude", "codex", "agy")  # agents whose sessions last_turn_ms can read
_DISCARDABLE_UNTRACKED = frozenset({
    ".ruff_cache", ".mypy_cache", ".pytest_cache", "__pycache__",
    "coverage.xml", ".coverage", "playwright-report", "test-results",
})


def _has_real_dirty(path, *, merged=False):
    """True when `path` has uncommitted/untracked changes worth keeping. On a merged worktree, untracked tool caches alone don't block cleanup."""
    raw = git(path, "status", "--porcelain", "--untracked-files=normal")
    if not raw:
        return False
    if not merged:
        return True
    for line in raw.splitlines():
        if not line.startswith("?? "):
            return True
        top = line[3:].strip().strip('"').split("/", 1)[0]
        if top not in _DISCARDABLE_UNTRACKED and not top.startswith(".coverage."):
            return True
    return False


def _stale_pre_merge_prompt(wt, merged_ms):
    """True when a merged worktree's waiting prompt is from a transcript turn that predates the merge."""
    if not merged_ms:
        return False
    ags = [a for a in wt.get("agents") or [] if not a.get("external")]
    if not ags or any(a.get("agentType") not in TRANSCRIPTS for a in ags):
        return False
    if any((a.get("stateStartedAt") or 0) > merged_ms for a in ags):
        return False
    last = last_turn_ms(wt["path"])
    return last is not None and last <= merged_ms


def _waiting_prompt(wt):
    # the native engine proves a prompt (`asking`, from the screen): a bare "waiting" may be a question at the end of a reply.
    return any(a.get("state") == "waiting" and a.get("asking") for a in wt.get("agents") or [])


DRAFT_NOTE = "; its agent's unsent text goes with it"  # a merged candidate's reason, when a draft goes with the pane


def _unsent_draft(wt):
    """An agent pane of the workspace holds text you typed but haven't sent: removing the worktree kills the pane, and
    the text with it. Quiet, so the busy check misses it. Fails closed when a screen can't be read."""
    for a in wt.get("agents") or []:
        if a.get("external") or not a.get("handle"):
            continue
        try:
            if orca("terminal", "read", "--terminal", a["handle"], "--limit", "80")["terminal"].get("draft") != "":
                return True
        except Exception:  # noqa: BLE001 - unreadable: keep it
            return True
    return False


def busy_terminals():
    """({worktree ids with a terminal that printed in the last ACTIVE_MINUTES}, {those where one wasn't an agent's})."""
    cutoff = time.time() * 1000 - ACTIVE_MINUTES * 60_000
    ts = [t for t in orca("terminal", "list", "--limit", "10000")["terminals"] if (t.get("lastOutputAt") or 0) > cutoff]
    return {t["worktreeId"] for t in ts}, {t["worktreeId"] for t in ts if not t.get("agentIdentity")}


def in_use(wt, busy, merged_ms=None):
    """A terminal of the workspace printed in the last ACTIVE_MINUTES. An agent pane whose TUI redraws or emits
    keepalives while idle at its prompt (e.g. agy re-arming bracketed paste every ~2s, or Claude's leftover row) isn't
    activity when every agent there is transcript-tracked (TRANSCRIPTS) and no non-agent shell printed (wt's shell_busy):
    - After a merge (merged_ms): if every agent is `done` and its last turn predates `merged_ms`, it's clear
      immediately (no 30m hold). Otherwise, a recent transcript write (within ACTIVE_MINUTES) counts as mid-turn,
      and past ACTIVE_MINUTES only a turn written after the merge while working counts (idle prompts can be misread
      as working, #311).
    - Otherwise (closed MR, approved review checkout, no-MR merged branch): any non-done agent (working/waiting) still
      counts as in use; only idle `done` agents whose last transcript write predates ACTIVE_MINUTES are clear.
    The terminal rule stands when no agent is present, shell_busy is set, any agent isn't in TRANSCRIPTS, or no
    transcript can be found."""
    ids = wt.get("ids") or [wt["id"]]
    if not any(i in busy for i in ids):
        return False
    ags = [a for a in wt.get("agents") or [] if not a.get("external")]  # outside_agent judges another ADE's
    if (not ags or wt.get("shell_busy") or any(a.get("agentType") not in TRANSCRIPTS for a in ags)
            or (last := last_turn_ms(wt["path"])) is None):
        return True
    if merged_ms and last <= merged_ms and all(a.get("state") == "done" for a in ags):
        return False
    if last > NOW_MS - ACTIVE_MINUTES * 60_000:
        return True
    if merged_ms:
        return last > merged_ms and any(a.get("state") == "working" for a in ags)
    return any(a.get("state") != "done" for a in ags)


def _load_json_stat_cached(path, slot):
    try:
        st = path.stat()
    except OSError:
        return {}
    key = (str(path), *diag.stat_key(path, st))
    with _CACHE_LOCK:
        cached = globals()[slot]
        if cached[0] == key:
            return cached[1]
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    data = data if isinstance(data, dict) else {}
    with _CACHE_LOCK:
        globals()[slot] = (key, data)
    return data


def _last_rows_cached():
    global _LAST_ROWS_CACHE
    path = greenlight.STATE / "last.json"
    try:
        st = path.stat()
    except OSError:
        return []
    key = (str(path), *diag.stat_key(path, st))
    with _CACHE_LOCK:
        if _LAST_ROWS_CACHE[0] == key:
            return list(_LAST_ROWS_CACHE[1])
    try:
        data = json.loads(path.read_text())
        rows = data["rows"] if isinstance(data, dict) and isinstance(data.get("rows"), list) else []
    except (OSError, ValueError, KeyError, TypeError):
        return []
    with _CACHE_LOCK:
        _LAST_ROWS_CACHE = (key, rows)
    return list(rows)


def _fresh_paths_from_env():
    raw = os.environ.get("GREENLIGHT_CLEANUP_FRESH_PATHS") or ""
    if not raw:
        return set()
    try:
        items = json.loads(raw)
    except ValueError:
        return set()
    return {os.path.normpath(p) for p in items if isinstance(p, str) and p} if isinstance(items, list) else set()


def _seed_head_repo_matches(repo, row, mr, head_repo):
    """True when a GitHub last.json row's fork identity agrees with `head_repo`."""
    if "_head_repo" in row and (row.get("_head_repo") or "").lower() != head_repo.lower():
        return False
    if not isinstance(mr, dict):
        return True
    mr_hr = (mr.get("head_repo") or "").lower()
    if head_repo:
        return mr_hr == head_repo.lower()
    return not (mr.get("fork") or (mr_hr and mr_hr != (repo.project or "").lower()))


def _gl_prefetch_parts(b_part, i_part):
    parts = []
    if b_part:
        bl = ", ".join(json.dumps(b, ensure_ascii=False) for b in b_part)
        parts.append(f"byBranch: mergeRequests(sourceBranches: [{bl}], first: 100) {{ pageInfo {{ hasNextPage }} nodes {{ {GL_CLEANUP_MR_FIELDS} }} }}")
    if i_part:
        il = ", ".join(json.dumps(str(n)) for n in i_part)
        parts.append(f"byIid: mergeRequests(iids: [{il}], first: {len(i_part)}) {{ pageInfo {{ hasNextPage }} nodes {{ {GL_CLEANUP_MR_FIELDS} }} }}")
    return parts


def _collect_gl_prefetched_branches(proj, b_part, found_b):
    if not b_part:
        return
    conn = proj.get("byBranch")
    pi = conn.get("pageInfo") if isinstance(conn, dict) else None
    nodes = conn.get("nodes") if isinstance(conn, dict) else None
    if not isinstance(pi, dict) or pi.get("hasNextPage") is not False or not isinstance(nodes, list):
        return
    grouped: dict[str, list] = {b: [] for b in b_part}
    for n in nodes:
        m = _gl_gql_to_rest(n)
        if m is None:
            return  # fail closed: unparseable node must not turn into an empty branch list
        if m.get("source_branch") in grouped:
            grouped[m["source_branch"]].append(m)
    for b, items in grouped.items():
        items.sort(key=lambda x: -x["iid"])
        found_b[b] = items


def _collect_gl_prefetched_iids(proj, i_part, found_i):
    if not i_part:
        return
    conn = proj.get("byIid")
    pi = conn.get("pageInfo") if isinstance(conn, dict) else None
    nodes = conn.get("nodes") if isinstance(conn, dict) else None
    if not isinstance(pi, dict) or pi.get("hasNextPage") is not False or not isinstance(nodes, list):
        return
    by_id: dict[int, dict] = {}
    for n in nodes:
        m = _gl_gql_to_rest(n)
        if m is None:
            return  # fail closed: unparseable node must not poison cleanup_not_found.json
        by_id[m["iid"]] = m
    for iid in i_part:
        found_i[iid] = by_id.get(iid)


def _pos_ascii_int(raw):
    if type(raw) is int and raw > 0:
        return raw
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 18:
        val = int(raw)
        return val if val > 0 else None
    return None


def _gl_gql_to_rest(node):
    """Normalize a GitLab GraphQL MR node from prefetch() into the REST MR dict shape mrs() reads."""
    if not isinstance(node, dict):
        return None
    iid = _pos_ascii_int(node.get("iid"))
    state = str(node.get("state") or "").lower()
    if iid is None or state not in ("opened", "locked", "merged", "closed"):
        return None
    author = node.get("author")
    if not isinstance(author, dict) or _valid_forge_user(author.get("username"), forge="gitlab") is None:
        return None
    ab_conn = node.get("approvedBy") if isinstance(node.get("approvedBy"), dict) else None
    ab_pi = ab_conn.get("pageInfo") if isinstance(ab_conn, dict) else None
    ab_nodes = ab_conn.get("nodes") if isinstance(ab_conn, dict) else None
    out = {
        "iid": iid,
        "state": state,
        "sha": node.get("diffHeadSha"),
        "title": node.get("title"),
        "web_url": node.get("webUrl"),
        "merged_at": node.get("mergedAt"),
        "closed_at": node.get("closedAt"),
        "source_branch": node.get("sourceBranch"),
        "target_branch": node.get("targetBranch"),
        "author": {"username": author["username"]},
        "source_project_id": node.get("sourceProjectId"),
        "target_project_id": node.get("targetProjectId"),
    }
    if isinstance(ab_pi, dict) and ab_pi.get("hasNextPage") is False and isinstance(ab_nodes, list):
        users = [u["username"] for u in ab_nodes if isinstance(u, dict) and isinstance(u.get("username"), str) and u["username"]]
        if len(users) == len(ab_nodes):
            out["_prefetched_approved_by"] = users
    return out


def _not_found_key(host, project, iid):
    return f"gitlab:{host or 'gitlab.com'}/{project}#{iid}"


def _is_not_found(host, project, iid):
    data = _load_json_stat_cached(greenlight.STATE / NOT_FOUND_FILE, "_NOT_FOUND_DATA")
    ts = data.get(_not_found_key(host, project, iid))
    return isinstance(ts, int | float) and not isinstance(ts, bool) and 0 <= time.time() - float(ts) <= NOT_FOUND_TTL


def _update_not_found(key, ts_val):
    import _gl.state_io as state_io  # noqa: PLC0415

    f = greenlight.STATE / NOT_FOUND_FILE
    now = time.time()
    with contextlib.suppress(OSError), state_io.file_lock(f.with_suffix(".lock")):
        try:
            raw = json.loads(f.read_text())
        except (OSError, ValueError):
            raw = {}
        data = {
            k: v for k, v in (raw.items() if isinstance(raw, dict) else ())
            if isinstance(k, str) and isinstance(v, int | float) and not isinstance(v, bool)
            and 0 <= now - float(v) <= NOT_FOUND_TTL
        }
        if ts_val is None:
            if key not in data:
                return
            data.pop(key, None)
        else:
            data[key] = ts_val
        trimmed = dict(sorted(data.items(), key=lambda kv: kv[1])[-NOT_FOUND_MAX:])
        state_io.write_private_atomic(f, json.dumps(trimmed))


def _record_not_found(host, project, iid):
    _update_not_found(_not_found_key(host, project, iid), int(time.time()))


def _clear_not_found(host, project, iid):
    data = _load_json_stat_cached(greenlight.STATE / NOT_FOUND_FILE, "_NOT_FOUND_DATA")
    key = _not_found_key(host, project, iid)
    if key in data:
        _update_not_found(key, None)


def _gl_endpoint(host):
    h = (host or "gitlab.com").strip().lower()
    if "://" not in h:
        h = f"https://{h}"
    try:
        p = urllib.parse.urlsplit(h)
        port = p.port
    except ValueError:
        return ""
    if not p.hostname or port == 0:
        return ""
    eff_port = port if port is not None else (80 if p.scheme == "http" else 443)
    return f"{p.hostname}:{eff_port}"


def _gl_url_endpoint(url):
    if not isinstance(url, str) or "://" not in url:
        return ""
    return _gl_endpoint(url)


def _cached_merged_gitlab_mr(host, project, iid):
    """Reuse an immutable merged GitLab MR from mr_cache.json when its host:port matches `host`."""
    cache = _load_json_stat_cached(greenlight.STATE / greenlight.MR_CACHE, "_MR_CACHE_DATA")
    ent = (cache.get("mrs") or {}).get(f"gitlab:{project}#{iid}") if isinstance(cache, dict) else None
    mr = ent.get("mr") if isinstance(ent, dict) else None
    if not (isinstance(mr, dict) and mr.get("state") == "merged" and mr.get("iid") == iid
            and mr.get("sha") and isinstance(mr.get("author"), dict) and _valid_forge_user(mr["author"].get("username"), forge="gitlab")):
        return None
    want_ep = _gl_endpoint(host)
    mr_ep = _gl_url_endpoint(mr.get("web_url"))
    if not want_ep or not mr_ep or mr_ep != want_ep:
        return None
    return dict(mr)


def _gl_open_review_keep(mr, branch, *, from_cache=False):
    """True when an open GitLab review MR is definitely not approved-by-me or unapprovable."""
    approved = mr.get("_approved_by" if from_cache else "approved_by") or ()
    me_names = {u for u in (ME, greenlight._me()) if u}
    if approved and (not me_names or any(u in approved for u in me_names)):
        return False
    can_approve = mr.get("_can_approve", True) if from_cache else mr.get("can_approve")
    return can_approve is True or bool(branch and mr.get("source_branch") == branch)


def _seed_from_last(repo, path, branch, iids, tip, now):
    last = _load_json_stat_cached(greenlight.STATE / "last.json", "_LAST_DATA_CACHE")
    ts = float(last.get("ts") or 0)
    max_age = TICK_SEED_AGE if os.environ.get("GREENLIGHT_CLEANUP_TICK") == "1" else SEED_MAX_AGE
    if not ts or not (0 <= now - ts <= max_age):
        return None
    norm = os.path.normpath(path)
    row = next((r for r in last.get("rows") or () if isinstance(r, dict) and r.get("path") and os.path.normpath(r["path"]) == norm), None)
    if (not row or row.get("project") != repo.project or row.get("forge") != repo.forge
            or row.get("branch") != branch or row.get("_stale_forge") or row.get("local") or row.get("rebase")
            or (row.get("next") or {}).get("step") == "error"):
        return None
    mr = row.get("mr")
    head_repo = getattr(repo, "head_repo", "")
    if repo.forge == "github" and not iids and not _seed_head_repo_matches(repo, row, mr, head_repo):
        return None
    if mr is None:
        if not iids and branch and not is_ancestor(path, tip, repo.base):
            return []
        return None
    if not isinstance(mr, dict) or not mr.get("iid"):
        return None
    iid = mr["iid"]
    if any(n > iid for n in iids):
        return None
    label = f"#{iid}" if repo.forge == "github" else f"!{iid}"
    state = mr.get("state")
    if state == "opened":
        if (mr.get("role") == "author"
                or (repo.forge == "github" and not mr.get("approved_by"))
                or (repo.forge == "gitlab" and _gl_open_review_keep(mr, branch))):
            return [{"label": label, "iid": iid, "state": "open", "sha": mr.get("sha"),
                     "merged_at": None, "target": mr.get("target_branch")}]
        return None
    # Never seed destructive "merged"/"closed" states from last.json: a follow-up PR may have
    # been opened on the same branch since the last scan, so deletion candidates always check live.
    return None


def _mr_cache_open_keep(repo, mr, branch):
    author = (mr.get("author") or {}).get("username")
    return (
        author == greenlight._me()
        or (repo.forge == "github" and not mr.get("_approved_by"))
        or (repo.forge == "gitlab" and _gl_open_review_keep(mr, branch, from_cache=True))
    )


def _seed_from_mr_cache(repo, path, branch, lookup, iids, tip, now):
    cache = _load_json_stat_cached(greenlight.STATE / greenlight.MR_CACHE, "_MR_CACHE_DATA")
    if not cache:
        return None
    mrs_map = cache.get("mrs") or {}
    want_ep = _gl_endpoint(repo.host) if repo.forge == "gitlab" else ""
    if repo.forge == "gitlab" and not want_ep:
        return None
    if iids:
        top_iid = max(iids)
        ent = mrs_map.get(f"{repo.forge}:{repo.project}#{top_iid}")
        if isinstance(ent, dict) and 0 <= now - float(ent.get("at") or 0) <= SEED_MAX_AGE:
            mr = ent.get("mr")
            if (isinstance(mr, dict) and mr.get("state") == "opened"
                    and (repo.forge != "gitlab" or _gl_url_endpoint(mr.get("web_url")) == want_ep)
                    and (not lookup or mr.get("source_branch") in {branch, lookup})
                    and _mr_cache_open_keep(repo, mr, branch)):
                label = f"#{top_iid}" if repo.forge == "github" else f"!{top_iid}"
                return [{"label": label, "iid": top_iid, "state": "open", "sha": mr.get("sha"),
                         "merged_at": None, "target": mr.get("target_branch")}]
        return None
    if lookup and branch:
        if repo.forge == "gitlab":
            prefix = f"gitlab:{repo.project}#"
            for src_branch in dict.fromkeys((branch, lookup)):
                newest_mr = None
                newest_fresh = False
                for k, ent in mrs_map.items():
                    if not k.startswith(prefix) or not isinstance(ent, dict):
                        continue
                    mr = ent.get("mr")
                    if not (isinstance(mr, dict) and mr.get("source_branch") == src_branch and _is_int(mr.get("iid"))):
                        continue
                    if greenlight.strangers_fork(mr) or _gl_url_endpoint(mr.get("web_url")) != want_ep:
                        continue
                    if newest_mr is None or mr["iid"] > newest_mr["iid"]:
                        newest_mr = mr
                        newest_fresh = 0 <= now - float(ent.get("at") or 0) <= SEED_MAX_AGE
                if (newest_mr is not None and newest_fresh and newest_mr.get("state") == "opened"
                        and _mr_cache_open_keep(repo, newest_mr, branch)):
                    return [{"label": f"!{newest_mr['iid']}", "iid": newest_mr["iid"], "state": "open",
                             "sha": newest_mr.get("sha"), "merged_at": None, "target": newest_mr.get("target_branch")}]
                if newest_mr is not None:
                    break
        branches_cache = cache.get("branches") or {}
        head_repo = getattr(repo, "head_repo", "")

        def _fresh_miss(b):
            bent = branches_cache.get(f"{repo.forge}:{repo.project}:{greenlight.branch_cache_key(b, head_repo)}")
            return (isinstance(bent, dict) and bent.get("iid") is None and bent.get("sha") == tip
                    and 0 <= now - float(bent.get("at") or 0) <= SEED_MAX_AGE)

        if all(_fresh_miss(b) for b in dict.fromkeys((branch, lookup))) and not is_ancestor(path, tip, repo.base):
            return []
    return None


def _seeded_mrs(repo, path, branch, lookup, iids, tip, allow_seed=True):
    """Reuse fresh last.json (up to TICK_SEED_AGE on ticks) / mr_cache.json (SEED_MAX_AGE) PR/MR state before hitting the forge."""
    if not allow_seed or os.path.normpath(path) in _fresh_paths_from_env():
        return None
    now = time.time()
    seeded = _seed_from_last(repo, path, branch, iids, tip, now)
    if seeded is not None:
        return seeded
    return _seed_from_mr_cache(repo, path, branch, lookup, iids, tip, now)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _matching_post_merge_row(rows, path, project, forge, mr):
    """Unique last.json row matching project, forge, merged MR and head, or None on mismatch/ambiguity."""
    if not (path and project and forge and isinstance(mr, dict)):
        return None
    iid, sha = mr.get("iid"), mr.get("sha")
    if not (_is_int(iid) and isinstance(sha, str) and sha):
        return None
    norm = os.path.normpath(path)
    path_rows = [
        r for r in rows
        if isinstance(r, dict) and isinstance(r.get("path"), str) and r["path"] and os.path.normpath(r["path"]) == norm
    ]
    if len(path_rows) != 1:
        return None
    row = path_rows[0]
    rmr = row.get("mr")
    if (row.get("_stale_forge") or row.get("local") or row.get("rebase")
            or row.get("project") != project or row.get("forge") != forge
            or not isinstance(rmr, dict) or rmr.get("forge") not in (None, forge)
            or rmr.get("state") != "merged" or not _is_int(rmr.get("iid"))
            or rmr.get("iid") != iid or rmr.get("sha") != sha):
        return None
    return row


def post_merge_left(path, project, forge=None, mr=None):
    """The lifecycle's steps after `merge` greenlight hasn't seen done for this workspace, or None. Unsure -> keep."""
    try:
        post = greenlight.post_merge(project)
    except Exception:  # noqa: BLE001 - a lifecycle we can't read: keep rather than delete mid-step
        return "post-merge steps (lifecycle unreadable)"
    if not post:
        return None
    row = _matching_post_merge_row(_last_rows_cached(), path, project, forge, mr)
    nxt = row.get("next") if isinstance(row, dict) else None
    if not isinstance(nxt, dict):
        return ", ".join(post)  # not scanned since the merge, or snapshot ambiguous: all of them
    if nxt.get("owner") == "done" and nxt.get("step") == "done":
        return None
    return nxt["step"] if nxt.get("step") in post else ", ".join(post)


def _linked_mr_number(wt, repo):
    if not isinstance(wt, dict):
        return None
    link = wt.get("linkedGitLabMR" if repo.forge == "gitlab" else "linkedPR")
    num = link.get("number") if isinstance(link, dict) else link
    return num if isinstance(num, int) and not isinstance(num, bool) and num > 0 else None


def mr_numbers(wt, branch, repo):
    """MR/PR numbers the workspace itself names: Orca's link, then its comment or an mr-N branch."""
    ns = [_linked_mr_number(wt, repo),
          *(int(m[1]) for m in [MR_REF.match(wt.get("comment") or ""), MR_BRANCH.match(branch)] if m)]
    return list(dict.fromkeys(n for n in ns if n))


def _precheck_worktree(wt, repo, path, branch):
    if wt.get("isMainWorktree"):
        return "keep", "main checkout"
    if not branch:
        import fullsend  # noqa: PLC0415
        if fullsend.interrupted(path, wt.get("worktreeId")):
            return "keep", "Full send rebase in progress"
        if not MR_REF.match(wt.get("comment") or "") and not wt.get("linkedGitLabMR") and not wt.get("linkedPR"):
            return "keep", "detached HEAD"  # e.g. cache trees; a review checkout names its MR
    if wt.get("isPinned"):
        return "keep", "pinned"
    if (wt.get("comment") or "").startswith("Plan:"):
        return "keep", "a planner: the Plan view owns it"
    if not os.path.isdir(path):
        return "skip", "path missing on disk"
    import workbench
    if workbench.local_record(wt, forge=True, save=False):
        return "keep", "local workspace"
    if repo.error:
        return "skip", f"repo: {repo.error}"
    if branch and branch == repo.default:
        return "keep", "default branch"
    return None


def _target_base(repo, path, m):
    target = m.get("target")
    t_remote = getattr(repo, "remote", "origin")
    if target and git(path, "rev-parse", "--verify", "--quiet", f"refs/remotes/{t_remote}/{target}", check=False):
        return f"{t_remote}/{target}"
    return repo.base


def _tip_in_finished_mrs(repo, path, tip, finished, *, strict_mr=False, allow_squash=True):
    """True when `tip` is accounted for by `finished` MRs (and any remote unless `strict_mr` is True).
    `strict_mr` (used for matches via a different upstream name) rejects tips ahead of the MR head, never accepts
    unrelated remotes, and guards `squash_landed` against tips already in base (or skips it when `allow_squash=False`)."""
    contains = lambda sha: bool(sha) and (tip == sha or is_ancestor(path, tip, sha))
    if any(contains(m.get("sha")) for m in finished):
        return True
    if strict_mr and any(m.get("sha") and is_ancestor(path, m["sha"], tip) for m in finished):
        return False  # tip is strictly ahead of this MR's head: commits added after the MR
    if not strict_mr and not git(path, "rev-list", "-1", tip, "--not", "--remotes"):
        return True
    newest = finished[0] if finished else None
    if allow_squash and newest and newest["state"] == "merged":
        base = _target_base(repo, path, newest)
        if (not strict_mr or not is_ancestor(path, tip, base)) and squash_landed(path, tip, base):
            return True
    return _pushed_head_safe(repo, tip, finished, contains)


def _is_detached_review(wt, branch, repo, mr, *, linked=None):
    """True for a detached-HEAD review checkout whose comment names `mr` without a conflicting explicit link."""
    if branch or not isinstance(mr, dict):
        return False
    iid = mr.get("iid")
    if not _is_int(iid) or (linked is not None and linked != iid):
        return False
    comment = (wt.get("comment") or "").strip() if isinstance(wt, dict) else ""
    m = REVIEW_REF.match(comment)
    if not m:
        return False
    expected_prefix = "!" if repo.forge == "gitlab" else "#" if repo.forge == "github" else None
    return m.group(1) == expected_prefix and int(m.group(2)) == iid


def _post_merge_block(mrs, repo, path, branch, wt):
    """Return `(mr, left)` when a merged MR still has unfinished post-merge steps for this workspace."""
    newest = mrs[0]
    linked = _linked_mr_number(wt, repo)
    targets = [m for m in mrs if linked is not None and m["iid"] == linked and m["state"] == "merged"]
    if newest["state"] == "merged" and newest not in targets:
        targets.append(newest)
    for mr in targets:
        if _is_detached_review(wt, branch, repo, mr, linked=linked):
            continue
        if (left := post_merge_left(path, repo.project, repo.forge, mr)) and not repo.is_others_mr(mr):
            return mr, left
    return None


def _evaluate_with_mrs(mrs, repo, path, tip, *, branch="", wt=None):
    newest = mrs[0]  # an open MR older than a merged one for the same work is stale; a closed duplicate never supersedes an open MR
    open_mrs = [m for m in mrs if m["state"] == "open"]
    if newest["state"] == "open" or (open_mrs and newest["state"] != "merged"):
        active = newest if newest["state"] == "open" else open_mrs[0]
        return ("keep", f"MR {active['label']} is open"), None
    if blocked := _post_merge_block(mrs, repo, path, branch, wt):
        mr, left = blocked
        return ("keep", f"MR {mr['label']} merged, still to do: {left}"), None
    reason = f"MR {newest['label']} {newest['state']}"
    if open_mrs:
        reason += f" (older {', '.join(m['label'] for m in open_mrs)} open, stale)"
    # Local commits must already be on the forge: in a finished MR head (squash merges delete the remote
    # branch), in an earlier pushed version of the MR (GitLab rebases before merging), or in a remote.
    finished = [m for m in mrs if m["state"] != "open"]
    if not _tip_in_finished_mrs(repo, path, tip, finished):
        return ("skip", f"{reason}, but local commits aren't in the MR head or any remote"), None
    return None, reason


def _evaluate_without_mrs(wt, repo, path, branch, tip, pushed_as_self):
    if not branch:
        return ("keep", "detached HEAD, its MR wasn't found"), None
    comment = (wt.get("comment") or "").strip()
    if greenlight.PARKED_RE.search(comment) or greenlight.AUTOMATION_RE.search(comment):
        return ("keep", "no MR/PR, parked or automation workspace"), None
    if m_rev := greenlight.REVISIT_RE.search(comment):
        if m_rev.group(1) >= time.strftime("%Y-%m-%d"):
            return ("keep", f"no MR/PR, revisit scheduled for {m_rev.group(1)}"), None
    if not is_ancestor(path, tip, repo.base):
        return ("keep", "no MR/PR, branch not merged"), None
    if (not greenlight.GOAL_MET_RE.match(comment) and not pushed_as_self
            and (idle_h := (NOW_MS - idle_since_ms(wt)) / 3.6e6) < FRESH_HOURS):
        return ("keep", f"no MR/PR, tip in {repo.base} but never pushed and idle only {idle_h:.0f}h (fresh branch?)"), None
    return None, f"no MR/PR, branch merged into {repo.base}"


def _evaluate_removable(wt, repo, path, busy, mrs, reason):
    is_merged = bool(mrs and mrs[0]["state"] == "merged")
    merged_at = mrs[0].get("merged_at") if is_merged else None
    if _has_real_dirty(path, merged=is_merged):
        return "skip", f"{reason}, but has uncommitted/untracked changes"
    if _waiting_prompt(wt) and not _stale_pre_merge_prompt(wt, merged_at):
        return "skip", f"{reason}, but its agent is stopped on a prompt waiting for you"  # quiet, so the busy check misses it
    if any(a.get("shells") for a in wt.get("agents") or []):  # ade_basement: its turn ended, its background shells run on
        return "skip", f"{reason}, but its agent is waiting on its background shells"  # quiet too
    wt["merged_at"] = merged_at
    wt["closed"] = bool(mrs and mrs[0]["state"] == "closed")
    wt["verify_key"] = f"{repo.project}#{mrs[0]['iid']}" if is_merged else None  # its receipt goes with it
    if is_merged:  # as the forge has it now: the last scan can be a commit behind, or have no row for it
        wt["merged_mr"] = {"ref": mrs[0].get("label"), "forge": repo.forge, **{k: mrs[0].get(k) for k in ("iid", "sha", "title", "web_url")}}
    # merged, an unsent draft keeps it only as long as in_use does (its session wrote in the last ACTIVE_MINUTES, or a
    # shell printed): after that the text goes with it, and the reason says so
    draft = _unsent_draft(wt)
    if draft and not wt["merged_at"]:
        return "skip", f"{reason}, but its agent holds text you haven't sent"
    if in_use(wt, busy, wt["merged_at"]):
        return "skip", f"{reason}, but a terminal was active in the last {ACTIVE_MINUTES}m"
    if (ext := outside_agent(path, quiet=ACTIVE_MINUTES * 60)):
        return "skip", f"{reason}, but {ext} runs in it outside Greenlight"
    return "candidate", reason + DRAFT_NOTE if draft else reason


def _is_ours(repo, path, branch, m, *, tip=None, via_upstream=None):
    """An MR/PR found only by the branch's name is this workspace's (greenlight.RowScanner.is_ours): an older one whose name
    was reused, a stranger's from a fork, or a stacked parent's PR never deletes it."""
    if m.get("strangers") and not greenlight.holds_tip({"path": path, "branch": branch, "forge": repo.forge,
                                                        "project": repo.project, "_base_branch": repo.default}, m):
        return False
    if m["state"] == "open":
        return True
    if greenlight.born_after(path, branch, m.get("ended_at")):
        return False
    if via_upstream and via_upstream != branch:
        allowed, stacked_cut = greenlight.upstream_reflog_info(path, branch, via_upstream, repo.default)
        if not allowed:
            return False
        if tip and not _tip_in_finished_mrs(repo, path, tip, [m], strict_mr=True, allow_squash=not stacked_cut):
            return False
    return True


def _lookup_branch(path, branch, repo):
    """(the branch name to look this workspace's MRs/PRs up by, whether it was pushed under its own name)."""
    if not branch:
        return branch, False
    remote_name = git(path, "config", f"branch.{branch}.merge", check=False).removeprefix("refs/heads/")
    lookup, kind = greenlight.resolve_upstream(
        path, branch, repo.default, base_remote=getattr(repo, "remote", "origin"), upstream=remote_name,
    )
    return lookup, kind == "self"


def _lookup_mrs(repo, path, branch, lookup, iids, tip, *, allow_seed=True):
    """Find this workspace's MRs/PRs, preferring its own branch name before falling back to a different upstream."""
    # Keep 2-arg call when seeding is enabled: tests stub repo.mrs as a 2-arg lambda.
    call_mrs = (lambda b, ids: repo.mrs(b, ids)) if allow_seed else (lambda b, ids: repo.mrs(b, ids, allow_seed=False))
    if not lookup or lookup == branch:
        return [m for m in call_mrs(lookup or None, iids) if m["iid"] in iids or _is_ours(repo, path, branch, m)]
    own = [m for m in call_mrs(branch, iids) if m["iid"] in iids or _is_ours(repo, path, branch, m)]
    # Only skip the upstream lookup when `branch` itself has an own-branch MR (not merely an explicit iid).
    if any(m.get("source_branch") == branch for m in own):
        return own
    up = [m for m in call_mrs(lookup, ()) if _is_ours(repo, path, branch, m, tip=tip, via_upstream=lookup)]
    if not own:
        return up
    # Let `up` win on duplicate iids: `repo.mrs(lookup, ...)` sees the real source branch (e.g. GitLab open vs "not mine to approve").
    by_iid = {m["iid"]: m for m in own} | {m["iid"]: m for m in up}
    return sorted(by_iid.values(), key=lambda m: -m["iid"])


def _prefetch(wts, repos):
    """Each repo's PRs/MRs for the workspaces scan() is about to judge, in one batched GraphQL call per repo."""
    fresh_paths = _fresh_paths_from_env()
    for rid, repo in repos.items():
        if repo.error or repo.forge not in ("github", "gitlab"):
            continue
        names: list = []
        extra_iids: list = []
        for w in wts:
            path, branch = w["path"], (w.get("branch") or "").removeprefix("refs/heads/")
            if w.get("repoId") != rid:
                continue
            if repo.forge == "github" and not branch:
                continue
            with contextlib.suppress(Exception):  # one sick worktree: evaluate() says so
                if repo.forge == "gitlab" and os.path.normpath(path) in fresh_paths:
                    continue  # evaluate() calls mrs(..., allow_seed=False), ignoring prefetched data
                if _precheck_worktree(w, repo, path, branch):
                    continue
                lookup = _lookup_branch(path, branch, repo)[0]
                tip = git(path, "rev-parse", "HEAD")
                iids = mr_numbers(w, branch, repo)
                if _seeded_mrs(repo, path, branch, lookup, iids, tip) is not None:
                    continue
                if lookup:
                    names.append(lookup)
                if branch and lookup != branch:
                    names.append(branch)
                if repo.forge == "gitlab":
                    extra_iids.extend(
                        n for n in iids
                        if _cached_merged_gitlab_mr(repo.host, repo.project, n) is None and not _is_not_found(repo.host, repo.project, n)
                    )
        with contextlib.suppress(Exception):  # it only saves calls: evaluate() asks for each workspace without it
            if repo.forge == "gitlab":
                repo.prefetch(names, extra_iids)
            else:
                repo.prefetch(names)


def evaluate(wt, repo, busy, *, allow_seed=True):
    """-> (verdict, reason) with verdict in candidate / keep / skip."""
    path, branch = wt["path"], (wt.get("branch") or "").removeprefix("refs/heads/")
    if early := _precheck_worktree(wt, repo, path, branch):
        return early
    lookup, pushed_as_self = _lookup_branch(path, branch, repo)
    tip = wt.get("_tip") or git(path, "rev-parse", "HEAD")

    iids = mr_numbers(wt, branch, repo)
    eff_seed = allow_seed and os.path.normpath(path) not in _fresh_paths_from_env()
    seeded = _seeded_mrs(repo, path, branch, lookup or None, iids, tip, allow_seed=eff_seed)
    if seeded is not None:
        if not seeded:
            return "keep", "no MR/PR, branch not merged"
        mrs = seeded
    else:
        try:
            mrs = _lookup_mrs(repo, path, branch, lookup, iids, tip, allow_seed=eff_seed)
        except Exception as e:
            return "skip", f"MR lookup failed: {e}"

    done, reason = (_evaluate_with_mrs(mrs, repo, path, tip, branch=branch, wt=wt) if mrs
                    else _evaluate_without_mrs(wt, repo, path, branch, tip, pushed_as_self))
    if done is not None:
        return done
    return _evaluate_removable(wt, repo, path, busy, mrs, reason)


ALL_PATHS: list = []  # every worktree this run listed (scan() fills it)


def outside_agent(path, fresh=False, paths=None, quiet=None, found=None):
    """The agent another ADE or a plain terminal runs in path, under the native engine (#195 passive coexistence),
    else None. Orca's own agents are in its terminal list (the busy check). quiet (seconds; a removal passes
    ACTIVE_MINUTES, as for our own terminals): one whose terminal printed nothing for that long sits idle at its
    prompt and doesn't count, or a finished workspace would stay for as long as its session is left open.
    found: a scan the caller already ran (external.agents), read instead of scanning again."""
    try:  # against every worktree: whether one of our agents is in its own pane's worktree depends on the nested ones
        every, p = [*(ALL_PATHS if paths is None else paths), path], external.real(path).rstrip("/")
        owned = external.by_worktree(every, external.agents(fresh=fresh, strict=True) if found is None else found)
        # at or under it (resolved: one may be listed through a symlink): removing it removes those nested inside it too
        hits = [a for w, v in owned.items() if (r := external.real(w).rstrip("/")) == p or r.startswith(p + "/") for a in v
                if not (quiet and external.quiet(a, quiet))]
    except external.Unknown:
        return "an agent (the process check failed, so it can't be ruled out)"
    return hits[0]["agent"] if hits else None


def dedupe(wts):
    """One entry per worktree path. Orca can list a worktree twice, one entry without its linked MR; merge
    the twins so the richer facts win (linked MR, comment, pinned) and every id counts for terminal activity."""
    groups: dict = {}
    for w in wts:
        groups.setdefault(os.path.normpath(w["path"]), []).append(w)
    out = []
    for group in groups.values():
        if len(group) == 1:
            out.append(group[0])
            continue
        group.sort(key=lambda w: not (w.get("linkedGitLabMR") or w.get("linkedPR")))
        w = dict(group[0])
        for k in ("linkedGitLabMR", "linkedPR", "comment", "branch", "displayName"):
            w[k] = next((g[k] for g in group if g.get(k)), w.get(k))
        for k in ("isPinned", "isMainWorktree"):
            w[k] = any(g.get(k) for g in group)
        w["lastActivityAt"] = max((g.get("lastActivityAt") or 0) for g in group) or None
        w["ids"] = [g["id"] for g in group]
        w["agents"] = [a for g in group for a in g.get("agents") or []]
        out.append(w)
    return out


def scan():
    wts = dedupe(orca("worktree", "list", "--limit", "10000")["worktrees"])
    ALL_PATHS[:] = [w["path"] for w in wts if w.get("path")]
    busy, shells = busy_terminals()
    # Group by repo; worktree list gives the repo id, the main checkout gives its path.
    roots = {w["repoId"]: w["path"] for w in wts if w.get("isMainWorktree")}
    needed_rids = {w["repoId"] for w in wts if not w.get("isMainWorktree") and w.get("repoId")}
    if any(rid not in roots for rid in needed_rids):
        for r in orca("repo", "list")["repos"]:
            roots.setdefault(r["id"], r["path"])
    active_roots = {rid: roots[rid] for rid in needed_rids if rid in roots}
    if active_roots:
        with ThreadPoolExecutor(min(8, len(active_roots))) as ex:
            repos = dict(zip(active_roots, ex.map(Repo, active_roots.values())))
    else:
        repos = {}
    _prefetch(wts, repos)

    def one(w):
        repo = repos.get(w["repoId"])
        tip = git(w["path"], "rev-parse", "HEAD", check=False) if os.path.isdir(w["path"]) else ""
        ew = w | {"shell_busy": bool(shells & set(w.get("ids") or [w["id"]])), "_tip": tip}  # evaluate() sets merged_at on this copy
        try:
            verdict, reason = evaluate(ew, repo, busy) if (repo or w.get("isMainWorktree")) else ("skip", "unknown repo")
        except Exception as e:
            verdict, reason = "skip", f"error: {e}"
        return {"id": w["id"], "ids": w.get("ids") or [w["id"]], "name": w.get("displayName") or Path(w["path"]).name,
                "path": w["path"], "repo": w.get("repo") or "", "tip": tip, "branch": (w.get("branch") or "").removeprefix("refs/heads/"),
                "project": getattr(repo, "project", None) if repo and not repo.error else None,
                "forge": getattr(repo, "forge", None) if repo and not repo.error else None,
                "verdict": verdict, "reason": reason, "merged_at": ew.get("merged_at"), "closed": ew.get("closed"), "verify_key": ew.get("verify_key"), "merged_mr": ew.get("merged_mr"),
                "goal_met": bool(greenlight.GOAL_MET_RE.match((w.get("comment") or "").strip())) and reason.startswith("no MR/PR")}

    if not wts:
        return []
    with ThreadPoolExecutor(min(8, len(wts))) as ex:
        return list(ex.map(one, wts))


def log(entry):
    log_f = _log_file()
    log_f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(log_f.parent, 0o700)
    fd = os.open(log_f, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps({"ts": int(time.time()), **entry}) + "\n")
    diag.event("cleanup", ws_h=diag.h(entry.get("name")), ok=entry.get("removed"),  # not reason: it's text with names in it
               msg_class=diag.classify(str(entry["error"])) if entry.get("error") else None)


def still_busy(r):
    """apply's re-check of a row's terminals, by in_use()'s rule: an idle redrawing agent doesn't count."""
    busy, shells = busy_terminals()
    ids = r.get("ids") or [r["id"]]
    wt = {"id": r["id"], "ids": ids, "path": r["path"], "shell_busy": bool(shells & set(ids))}
    live = [w for w in dedupe(orca("worktree", "list", "--limit", "10000").get("worktrees") or [])
            if os.path.normpath(w["path"]) == os.path.normpath(r["path"])]
    wt["agents"] = live[0].get("agents") if live else None  # its agents, live: a prompt or a draft may have come since the scan
    if _waiting_prompt(wt) and not _stale_pre_merge_prompt(wt, r.get("merged_at")):
        return True
    draft = _unsent_draft(wt)
    if draft and not r.get("merged_at"):
        return True
    if in_use(wt, busy, r.get("merged_at")):
        return True
    if draft and not r["reason"].endswith(DRAFT_NOTE):  # merged, in_use's rule alone (evaluate's): the log says the text went
        r["reason"] += DRAFT_NOTE
    return False


def goal_met_still_candidate(r):
    """Recheck a fresh no-PR Goal met workspace's goal, pin and live forge state before removing it."""
    trees = dedupe(orca("worktree", "list", "--limit", "10000")["worktrees"])
    wt = next((w for w in trees if os.path.normpath(w["path"]) == os.path.normpath(r["path"])), None)
    if not wt or wt["id"] not in r.get("ids", [r["id"]]) or not greenlight.GOAL_MET_RE.match((wt.get("comment") or "").strip()):
        return False
    verdict, _ = evaluate(wt, Repo(wt["path"]), busy_terminals()[0], allow_seed=False)
    return verdict == "candidate"


CHIEF_KEY = "@cleanup"


def _skipped_path():
    return greenlight.STATE / "cleanup_skipped.json"


def _skip_code(reason):
    if "local commits" in reason:
        return "local_commits"
    if "uncommitted/untracked" in reason:
        return "dirty"
    if "waiting for you" in reason:
        return "waiting_prompt"
    if "holds text" in reason:
        return "unsent_draft"
    if "outside Greenlight" in reason:
        return "outside_agent"
    return "other"


def _actionable_skips(rows):
    return [r for r in rows if r["verdict"] == "skip" and not _lookup_failed(r) and ", but " in r["reason"]
            and "terminal was active" not in r["reason"] and "background shells" not in r["reason"]]


def _skip_entry(r):
    reason = r.get("reason") or ""
    code = _skip_code(reason)
    entry = {"code": code, "reason": reason, "tip": r.get("tip") or "", "ts": int(time.time())}
    path = r.get("path")
    if not path or not os.path.isdir(path):
        return entry
    if code == "local_commits":
        raw = git(path, "log", "--no-show-signature", "--format=%h %s", "HEAD", "--not", "--remotes", check=False)
        commits = [ln.strip()[:120] for ln in raw.splitlines() if ln.strip()][:10]
        if commits:
            entry["commits"] = commits
    elif code == "dirty":
        raw = git(path, "status", "--porcelain", "--untracked-files=normal", check=False)
        n = len([ln for ln in raw.splitlines() if ln.strip()]) if raw else 0
        if n:
            entry["dirty"] = n
    return entry


def _write_state_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_skipped_file(data):
    _write_state_json(_skipped_path(), data)


def _chief_state_path():
    return greenlight.STATE / "cleanup_chief.json"


def _chief_row_key(r):
    path = r.get("path")
    if isinstance(path, str) and path:
        return f"path:{os.path.normpath(path)}"
    name = r.get("name")
    return f"name:{name}" if isinstance(name, str) and name else None


def _open_chief_event():
    """Latest unresolved @cleanup outbox event dict, or None."""
    for ev in reversed(greenlight.outbox_events()):
        if ev.get("resolve") == CHIEF_KEY:
            return None
        if ev.get("key") == CHIEF_KEY and ("text" in ev or "reopen" in ev):
            return ev
    return None


def _chief_fallback(open_ev):
    ws = open_ev.get("ws") if isinstance(open_ev, dict) else None
    if not isinstance(ws, list):
        return {}
    return {
        f"name:{w}": {"name": w, "line": f"- {w}: previously skipped (could not re-check)"}
        for w in ws if isinstance(w, str) and w
    }


def _parse_chief_entries(entries):
    if not isinstance(entries, dict):
        return None
    out = {}
    for k, v in entries.items():
        if not isinstance(k, str) or not k or not isinstance(v, dict):
            continue
        name, line = v.get("name"), v.get("line")
        if isinstance(name, str) and name and isinstance(line, str) and line:
            out[k] = {"name": name, "line": line}
    return out


def _read_chief_state(chief_open, open_ev):
    """Read unresolved @cleanup entries synced to `open_ev`. Returns `(entries, unreadable)`."""
    if not chief_open or open_ev is None:
        return {}, False
    fallback = _chief_fallback(open_ev)
    try:
        raw = json.loads(_chief_state_path().read_text())
    except FileNotFoundError:
        return fallback, False
    except OSError:
        return fallback, True
    except ValueError:
        return fallback, False
    if not isinstance(raw, dict):
        return fallback, False
    if raw.get("event_ts") != open_ev.get("ts") or raw.get("record") != open_ev.get("record"):
        return fallback, False
    parsed = _parse_chief_entries(raw.get("entries"))
    return (fallback, False) if parsed is None else (parsed, False)


def _save_chief_state(entries):
    open_ev = _open_chief_event() if entries else None
    payload = {
        "event_ts": open_ev.get("ts") if isinstance(open_ev, dict) else None,
        "record": open_ev.get("record") if isinstance(open_ev, dict) else None,
        "entries": entries,
    }
    _write_state_json(_chief_state_path(), payload)


def _lookup_failed(r):
    """True when cleanup couldn't evaluate the workspace (forge/repo/unexpected error) rather than judging it clear."""
    if r.get("verdict") != "skip":
        return False
    reason = r.get("reason") or ""
    return reason.startswith(("MR lookup failed:", "repo:", "error:")) or reason == "unknown repo"


def _read_skipped_file():
    """Read cleanup_skipped.json. Returns {} when missing/corrupt; raises OSError on transient read failures."""
    try:
        raw = json.loads(_skipped_path().read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}


def _merge_skipped(rows, prev):
    data = {os.path.normpath(r["path"]): _skip_entry(r) for r in _actionable_skips(rows) if r.get("path")}
    has_preserved = False
    for r in rows:
        if _lookup_failed(r) and r.get("path"):
            key = os.path.normpath(r["path"])
            if key in prev and key not in data:
                data[key] = prev[key]
                has_preserved = True
    return data, has_preserved


def save_skipped(rows):
    """Persist actionable skipped workspaces for dashboard/sidebar display, preserving prior entries on lookup errors."""
    prev = _read_skipped_file()
    data, _ = _merge_skipped(rows, prev)
    _write_skipped_file(data)
    return data


def drop_skipped(path):
    """Remove a deleted workspace from cleanup_skipped.json."""
    if not path:
        return
    sp = _skipped_path()
    try:
        data = json.loads(sp.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    key = os.path.normpath(path)
    if key in data:
        data.pop(key, None)
        _write_skipped_file(data)


def _skip_detail(r):
    """Short git delta summary for a skipped workspace in ask_chief, or '' when unavailable."""
    path = r.get("path")
    if not path or not os.path.isdir(path):
        return ""
    reason = r.get("reason") or ""
    if "local commits" in reason:
        subj = git(path, "log", "-1", "--no-show-signature", "--format=%h %s", check=False)
        return f" (HEAD: {subj[:80]})" if subj else ""
    if "uncommitted/untracked" in reason:
        raw = git(path, "status", "--porcelain", "--untracked-files=normal", check=False)
        n = len([ln for ln in raw.splitlines() if ln.strip()]) if raw else 0
        return f" ({n} file{'s' if n != 1 else ''})" if n else ""
    return ""


def _open_chief_workspaces():
    """Workspace names named in the latest open @cleanup outbox question, or empty set."""
    ev = _open_chief_event()
    ws = ev.get("ws") if isinstance(ev, dict) else None
    return {w for w in ws if isinstance(w, str) and w} if isinstance(ws, list) else set()


def _merge_chief_lines(rows, left, prev_chief):
    """Build `{row_key: {"name": name, "line": bullet_line}}` for active skips plus carried lookup failures."""
    entries = {}
    for r in left:
        key = _chief_row_key(r)
        name = r.get("name")
        if key and isinstance(name, str) and name:
            entries[key] = {"name": name, "line": f"- {name}: {r['reason']}{_skip_detail(r)}"}
    for r in rows:
        if not _lookup_failed(r):
            continue
        key = _chief_row_key(r)
        name = r.get("name")
        if not key or not isinstance(name, str) or not name or key in entries:
            continue
        prev = prev_chief.get(key)
        if prev is None and key.startswith("path:"):
            prev = prev_chief.get(f"name:{name}")
        if prev is not None:
            entries[key] = prev
    return entries


def ask_chief(rows):
    """Finished workspaces apply couldn't clear go to Chief as one question, each with its reason; the question closes once
    none is left. A failed lookup, an agent mid-turn or one waiting on its background shells isn't asked about: the next tick retries it. Re-asked at most daily (greenlight.ping)."""
    left = _actionable_skips(rows)
    chief_open = CHIEF_KEY in greenlight.pinged()
    open_ev = _open_chief_event() if chief_open else None
    prev_unreadable = False
    try:
        prev = _read_skipped_file()
    except OSError:
        prev, prev_unreadable = {}, True
    if prev_unreadable:
        has_preserved = False
    else:
        data, has_preserved = _merge_skipped(rows, prev)
        with contextlib.suppress(OSError):
            _write_skipped_file(data)
    prev_chief, chief_unreadable = _read_chief_state(chief_open, open_ev)
    next_chief = _merge_chief_lines(rows, left, prev_chief)
    with contextlib.redirect_stdout(sys.stderr):  # ping prints; `apply --json` owns stdout
        if left:
            greenlight.ping("Finished workspaces cleanup.py won't delete on its own (something could be lost):\n"
                            + "\n".join(e["line"] for e in next_chief.values())
                            + "\nDelete them by hand once you've checked, or tell me what to keep.",
                            key=CHIEF_KEY, ws=list(dict.fromkeys(e["name"] for e in next_chief.values())), kind="cleanup")
            if not chief_unreadable:
                with contextlib.suppress(OSError):
                    _save_chief_state(next_chief)
        elif chief_open:
            has_failed = any(_lookup_failed(r) for r in rows)
            blocked = has_preserved or bool(next_chief) or ((prev_unreadable or chief_unreadable) and has_failed)
            if not blocked:
                greenlight.resolve(CHIEF_KEY, "nothing left that needs a human")
            if not chief_unreadable:
                with contextlib.suppress(OSError):
                    _save_chief_state(next_chief if blocked else {})


def reap_candidates_count():
    """Count closeable open-workspace/orphan sessions when session_reaper is on; 0 when turned off or on failure."""
    try:
        import session_reaper  # noqa: PLC0415
        return session_reaper.count_if_enabled()
    except Exception as e:  # noqa: BLE001 - session reaping never fails workspace cleanup
        print(f"session reaper scan failed: {e}", file=sys.stderr)
        return 0


def _reap_open_sessions():
    """Run the open-workspace/orphan session reaper (session_reaper.py; on unless config turns it off); failures only warn."""
    try:
        import session_reaper  # noqa: PLC0415
        return session_reaper.apply_if_enabled()
    except Exception as e:  # noqa: BLE001 - session reaping never fails workspace cleanup
        print(f"session reaper failed: {e}", file=sys.stderr)
        return []


def _print_reaped(reaped):
    closed = [r for r in reaped if r.get("verdict") == "candidate"]
    if not closed:
        return
    print(f"\n## CLOSED SESSIONS ({len(closed)})")
    for r in sorted(closed, key=lambda x: x["session"]):
        mark = "✓ " if r.get("closed") else "✗ "
        err = f" — {r['error']}" if r.get("error") else ""
        print(f"- {mark}{r['session']} ({r['harness'] or 'shell'}) — {r['reason']}{err}")


def rescan_lock():
    """apply --rescan's hold on orchestrate.lock, so it never deletes mid-tick (nor a tick starts mid-delete): the open file
    while held, None when a tick has it. Taken before cleanup.lock is opened, whose mtime cleanup_ran_lately reads."""
    greenlight.STATE.mkdir(parents=True, exist_ok=True)
    lock = (greenlight.STATE / "orchestrate.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["scan", "precheck", "apply"])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--rescan", action="store_true", help="apply from the app's refresh: skip while a tick runs")
    a = ap.parse_args()
    if a.rescan and a.cmd != "apply":
        ap.error("--rescan goes with apply")
    if a.rescan:
        tick_lock = rescan_lock()  # held until exit
        if not tick_lock:
            print("an orchestrate.py tick is running: it does the cleanup")
            return
        try:  # a tick's order: a ticket hears about the merge (from the scan just made) before its workspace goes
            import intake  # noqa: PLC0415
            intake.sync()
        except Exception as e:  # noqa: BLE001 - like the tick, a failed sync doesn't stop the cleanup; it retries next time
            print(f"intake sync failed: {e}", file=sys.stderr)

    if a.cmd == "apply":  # one at a time: a micro-tick's apply and the scheduled tick's would remove the same tree
        lock = (greenlight.STATE / "cleanup.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another cleanup.py apply is running")
            return
    try:
        rows = scan()
    except Exception as e:
        print(f"scan failed: {e}", file=sys.stderr)
        sys.exit(2)
    cands = [r for r in rows if r["verdict"] == "candidate"]

    if a.cmd == "precheck":
        print(f"{len(cands)} workspace(s) to delete")
        reap_n = 0 if cands else reap_candidates_count()
        if reap_n:
            print(f"{reap_n} session(s) to close")
        sys.exit(0 if (cands or reap_n) else 1)

    reaped = []
    if a.cmd == "apply":
        for r in cands:
            try:
                # Re-verify worktree state immediately before deletion to close the scan→apply TOCTOU window.
                if r.get("goal_met") and not goal_met_still_candidate(r):
                    raise RuntimeError("Goal met workspace changed since scan")
                if os.path.isdir(r["path"]):
                    cur_tip = git(r["path"], "rev-parse", "HEAD")
                    if r.get("tip") and cur_tip and cur_tip != r["tip"]:
                        raise RuntimeError("HEAD changed since scan")
                    if _has_real_dirty(r["path"], merged=bool(r.get("merged_at"))):
                        raise RuntimeError("uncommitted/untracked changes appeared since scan")
                    if still_busy(r):
                        raise RuntimeError("terminal became active since scan")
                    if outside_agent(r["path"], fresh=True, quiet=ACTIVE_MINUTES * 60):
                        raise RuntimeError("an agent outside Greenlight started in it since scan")
                member_before = fullsend.member(r["path"], wid=r["id"])
                orca("worktree", "rm", "--worktree", f"id:{r['id']}")
                try:
                    fullsend.remove_if_same(r["path"], member_before, merged_ms=r.get("merged_at"), closed=r.get("closed"))
                except Exception as e:  # workspace is already gone: report membership failure separately and finish teardown
                    r["member_error"] = str(e)[-300:]
                with contextlib.suppress(Exception):
                    if r.get("verify_key"):
                        project, iid = r["verify_key"].rsplit("#", 1)
                        greenlight.merged_save(project, iid, r.get("merged_at"), r.get("repo") or "",  # Runway's merged list outlives the workspace
                                               known={"name": r["name"], "path": r["path"], "mr": r.get("merged_mr")})
                    greenlight.verify_drop(r.get("verify_key"))  # a merged MR's verify receipt: nothing reads it again
                for mod_name in ("ios", "macos_app", "web_env"):
                    with contextlib.suppress(Exception):
                        __import__(mod_name).cleanup_workspace(r["path"])
                r["removed"] = True
            except Exception as e:
                r["removed"], r["error"] = False, str(e)[-300:]
            log({k: r[k] for k in ("name", "path", "branch", "reason", "removed")}
                | ({"repo": r["project"]} if r.get("project") else {})
                | ({"forge": r["forge"]} if r.get("forge") else {})
                | ({"merged_at": r["merged_at"]} if r.get("merged_at") else {})  # the outcome ledger dates the merge by it
                | ({"error": r["error"]} if not r["removed"] else {})
                | ({"member_error": r["member_error"]} if r.get("member_error") else {}))
        try:
            ask_chief(rows)
        except Exception as e:  # noqa: BLE001 - the question is a courtesy; the removals stand
            print(f"couldn't ask about the skipped workspaces: {e}", file=sys.stderr)
        reaped = _reap_open_sessions()

    if a.json:  # intentionally preserves the [workspace_row, ...] schema; reaped sessions are logged to log.jsonl & diag
        print(json.dumps(rows, indent=1))
        return
    for verdict in ("candidate", "skip", "keep"):
        group = [r for r in rows if r["verdict"] == verdict]
        if not group:
            continue
        title = {"candidate": "DELETED" if a.cmd == "apply" else "WOULD DELETE", "skip": "SKIPPED (needs a human)",
                 "keep": "KEPT"}[verdict]
        print(f"\n## {title} ({len(group)})")
        for r in sorted(group, key=lambda r: r["path"]):
            mark = "" if verdict != "candidate" or a.cmd != "apply" else ("✓ " if r["removed"] else "✗ ")
            print(f"- {mark}{r['name']} [{r['branch'] or '-'}] — {r['reason']}" + (f" — {r['error']}" if r.get("error") else ""))
    _print_reaped(reaped)


if __name__ == "__main__":
    diag.install("cleanup")
    main()
