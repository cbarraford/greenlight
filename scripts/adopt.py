#!/usr/bin/env python3
"""Give every open MR/PR of mine, one I'm a requested reviewer on, or (config `blocking`) one I'm blocking (see
blocking.py), a workspace (so it gets a hex).

    adopt.py scan [--json]            # candidates and why each is skipped; changes nothing
    adopt.py precheck                 # exit 0 = at least one workspace to create, 1 = none
    adopt.py apply [--json] [--cap N] # create them, write tombstones, ping what needs me
    adopt.py dismiss <project>!<iid>... # tombstone them: never adopted while open

A candidate is an open MR across all of GitLab with me as author or reviewer, plus every MR
blocking.py says is blocked on me, for any reason (re-read from GitLab, kept only while it's open). If
that scan fails, adopt runs on the author/reviewer queries alone and keeps any tombstone it can't recheck.
Guards, in order: covered (a workspace in ~/.greenlight/last.json already has it, by MR or by source branch)
→ tombstoned (its workspace was deleted while the MR was open; a review re-request, or a block on me
after the MR changed, clears it) → someone else's MR I've approved (or can't approve) and am not blocking → someone else's
draft → no repo in the ADE for its project (pinged once per project) → branch checked out in another worktree
(pinged) → at most CAP creates per run.

Authored MRs check out their source branch tracking origin; review MRs get `mr-<N>` from the MR head
ref. Goal "Merge !N: <title>" / "Review !N: <title>", no agent, `--setup skip` (Orca's own setup): the lifecycle decides
what happens next. The repo's `.greenlight.json` setup runs in it only once you've approved it (trust.py). greenlight.py stays read-only; this file owns ~/.greenlight/dismissed.json and adopt.json.

Stdlib only. Needs `glab` (GitLab repos) and/or `gh` (GitHub repos) authenticated; blocking.py is GitLab-only.
"""

import argparse
import calendar
import contextlib
import functools
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_basement  # noqa: E402
import blocking  # noqa: E402
import diag  # noqa: E402
import greenlight  # noqa: E402

ME = greenlight.ME
CAP = greenlight.CONFIG["adopt"].get("cap", 10)
ROLES = {"author": "author_username", "reviewer": "reviewer_username"}
from _gl import paths as _paths


def _dismissed() -> Path:
    return globals().get("DISMISSED") or _paths.state_path("dismissed.json")


def _state_file() -> Path:
    return globals().get("STATE_FILE") or _paths.state_path("adopt.json")


def _log_file() -> Path:
    return globals().get("LOG") or _paths.state_path("log.jsonl")


def __getattr__(name: str):
    if name == "DISMISSED":
        return _paths.state_path("dismissed.json")
    if name == "STATE_FILE":
        return _paths.state_path("adopt.json")
    if name == "LOG":
        return _paths.state_path("log.jsonl")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def git(path, *args, check=True):
    p = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=180)
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[:300]}")
    return p.stdout.strip()


def load(f, default):
    try:
        got = json.loads(f.read_text())
    except (OSError, ValueError):
        return default
    return got if isinstance(got, type(default)) else default


def _dict(v):
    return v if isinstance(v, dict) else {}


def save(f, data):
    import uuid
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, f)


_BAD_BRANCH_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//")


def _valid_branch(branch):
    """True when `branch` is a safe git branch name (no leading `-`, control/whitespace, `..`, or invalid ref chars)."""
    if not isinstance(branch, str) or not branch or branch.startswith(("-", "/", ".")) or branch.endswith(("/", ".")):
        return False
    if branch == "@" or _BAD_BRANCH_RE.search(branch):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in branch.split("/"))


# --- project mapping ---------------------------------------------------------------------------

def parse_remote(url):
    """git@host:a/b.git | https://user@host/a/b | ssh://git@host:22/a/b | ssh://[::1]:22/a/b | host/a/b -> (host, "a/b").
    A scheme in any case; an IPv6 literal is the host in its brackets (none of its hextets is a port)."""
    u = (url or "").strip().removesuffix("/").removesuffix(".git")
    m = re.match(r"^(?:[A-Za-z0-9][A-Za-z0-9+.-]*://)?(?:[^@/[]+@)?(\[[^\]/]*\]|[^/:]+)(?::\d+)?[:/](.+)$", u)
    return (m[1], m[2]) if m else (None, None)


def repo_map():
    """{project path: {"id", "path", "forge", ...}} for every repo the ADE knows on a configured forge, worktrees or not.
    Same path on two different hosts/forges is marked ambiguous so adopt won't pick the wrong checkout."""
    out: dict = {}
    forks: set[str] = set()
    gitlab: dict[str, set[str]] = {}
    for r in greenlight.orca("repo", "list")["repos"]:
        if r.get("path") and not os.path.isdir(r["path"]):  # a moved/renamed checkout Orca still lists shares its remote
            continue
        key = (r.get("gitRemoteIdentity") or {}).get("canonicalKey")
        fo = greenlight.ade_common.fork_origin(r["path"]) if r.get("path") else None
        if key:
            host, proj = parse_remote(key)
        elif r.get("path"):  # fallback when gitRemoteIdentity is absent: resolve origin URL (incl. ssh aliases)
            host, proj = greenlight.ade_common.parse_remote_url(git(r["path"], "remote", "get-url", "origin", check=False))
        else:
            host, proj = None, None
        host = greenlight.ade_common.SSH_HOST_ALIASES.get((host or "").lower(), (host or "").lower())
        if fo and host == fo[0].lower() and (proj or "").lower() == fo[1].lower():
            proj = fo[3]  # a fork clone: its PRs are on the repo it was forked from
        if host and proj and (forge := greenlight.forge_for_host(host)):
            own_host = "" if host in ("github.com", "gitlab.com") else host
            if forge == "gitlab":
                gitlab.setdefault(proj, set()).add(own_host)
            if proj not in out or (proj in forks and not fo and not out[proj].get("ambiguous") and (out[proj]["forge"], out[proj].get("host") or "") == (forge, own_host)):
                (forks.add if fo else forks.discard)(proj)  # a clone of the repo itself wins over a fork's, in any order
                entry = {"id": r["id"], "path": r["path"], "forge": forge}
                if own_host:
                    entry["host"] = own_host
                    greenlight.PROJECT_HOST[proj] = own_host
                out[proj] = entry
            elif (out[proj]["forge"], out[proj].get("host") or "") != (forge, own_host):
                if not out[proj].get("ambiguous"):
                    print(f"adopt: ignoring ambiguous project {proj} (present on multiple hosts/forges)", file=sys.stderr)
                out[proj]["ambiguous"] = True
                greenlight.PROJECT_HOST.pop(proj, None)
    greenlight.set_gitlab_clones(gitlab)
    return out


def checked_out(path):
    """{branch: worktree path} for every worktree of the repo at path."""
    out, wt = {}, None
    for line in git(path, "worktree", "list", "--porcelain", check=False).splitlines():
        if line.startswith("worktree "):
            wt = line[9:]
        elif line.startswith("branch "):
            out[line[7:].removeprefix("refs/heads/")] = wt
    return out


# --- candidates ------------------------------------------------------------------------------

def project_of(m):
    full = (m.get("references") or {}).get("full") or ""
    if "!" in full:
        return full.rsplit("!", 1)[0]
    parsed = urllib.parse.urlparse(m["web_url"])
    return parsed.path.lstrip("/").split("/-/", 1)[0]


def cand(m, me=None):
    proj = project_of(m)
    who = ME if me is None else me
    mine = m["author"]["username"] == who
    fork = bool(m.get("source_project_id") and m.get("target_project_id") and m["source_project_id"] != m["target_project_id"])
    out = {"key": f"{proj}!{m['iid']}", "project": proj, "project_id": m["project_id"], "iid": m["iid"], "forge": "gitlab",
           "title": m["title"], "source_branch": m["source_branch"], "draft": bool(m.get("draft")),
           "role": "author" if mine else "review", "author": m["author"]["username"], "fork": fork,
           "updated_at": m.get("updated_at") or "", "sha": m.get("sha"), "web_url": m["web_url"]}
    if me is not None:
        out["_gl_login"] = me
    return out


GH_SEARCH = """query($q: String!, $after: String) {
  viewer { login }
  search(type: ISSUE, first: 100, after: $after, query: $q) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number title isDraft isCrossRepository headRefName headRefOid updatedAt url
        author { login }
        repository { nameWithOwner }
        headRepository { nameWithOwner }
        latestReviews(first: 50) { pageInfo { hasNextPage } nodes { author { login } state } }
        reviewRequests(first: 50) { pageInfo { hasNextPage } nodes { requestedReviewer { ... on User { login } } } }
      }
    }
  }
}"""
GH_ROLES = {"author": "author:@me", "reviewer": "review-requested:@me"}
GH_MAX_PAGES = 10
GH_RENAMED_TTL = 86400
SERVER_DOWN = 2  # rename lookups in a row without an answer
INTERVAL_GRACE_S = 120
_SAVE_SCAN = False
@functools.lru_cache(maxsize=32)
def gh_login(host=""):
    return greenlight.gh("api", *(["--hostname", host] if host else []), "user")["login"]  # ME may be the GitLab name


@functools.lru_cache(maxsize=32)
def gl_login(host):
    who = (greenlight.gl("user", host=host) or {}).get("username") or ""
    if not who:
        raise RuntimeError(f"could not determine GitLab username on {host}")
    return who


def _gh_cand_extra(p, viewer_login):
    extra: dict = {}
    if viewer_login:
        extra["_gh_login"] = viewer_login
    lr = p.get("latestReviews")
    if isinstance(lr, dict) and not (lr.get("pageInfo") or {}).get("hasNextPage"):
        extra["_latest_reviews"] = [n for n in (lr.get("nodes") or []) if isinstance(n, dict)]
    rr = p.get("reviewRequests")
    if isinstance(rr, dict) and not (rr.get("pageInfo") or {}).get("hasNextPage"):
        extra["_review_requests"] = [
            {"login": u["login"]}
            for n in (rr.get("nodes") or [])
            if isinstance(n, dict) and isinstance(u := n.get("requestedReviewer"), dict) and u.get("login")
        ]
    return extra


def _gh_cand(p, role, viewer_login):
    return {
        "key": f"{p['repository']['nameWithOwner']}!{p['number']}",
        "project": p["repository"]["nameWithOwner"],
        "project_id": None, "iid": p["number"], "forge": "github", "title": p["title"],
        "source_branch": p["headRefName"], "draft": p["isDraft"],
        "role": "author" if role == "author" else "review",
        "author": (p["author"] or {}).get("login"),
        "fork": bool(p.get("isCrossRepository")),
        "head_repo": greenlight._forge.gh_head_repo(p),
        "updated_at": p["updatedAt"], "sha": p["headRefOid"], "web_url": p["url"],
        **_gh_cand_extra(p, viewer_login),
    }


def _valid_count(raw):
    """Non-negative int `issueCount` from GitHub GraphQL search, else None."""
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None


def _gh_next_cursor(search, page, seen_cursors, unique_count):
    """-> (next_cursor_or_None, complete) from one GitHub GraphQL search page."""
    page_info = search.get("pageInfo")
    has_next = page_info.get("hasNextPage") if isinstance(page_info, dict) else None
    if not isinstance(has_next, bool):
        return None, False
    if has_next:
        end_cursor = page_info.get("endCursor")
        if not isinstance(end_cursor, str) or not end_cursor or end_cursor in seen_cursors or page + 1 >= GH_MAX_PAGES:
            return None, False
        return end_cursor, True
    issue_count = _valid_count(search.get("issueCount"))
    if issue_count is None or issue_count != unique_count:
        return None, False
    return None, True


def _gh_page_parts(d):
    """Extract `(search, nodes, viewer_login, has_errors)` from one GraphQL response, or None if malformed."""
    if not isinstance(d, dict):
        return None
    data = d.get("data")
    if not isinstance(data, dict):
        return None
    search = data.get("search")
    if not isinstance(search, dict) or not isinstance(search.get("nodes"), list):
        return None
    viewer = data.get("viewer")
    viewer_login = viewer.get("login") if isinstance(viewer, dict) else None
    return search, search["nodes"], viewer_login, bool(d.get("errors"))


def _gh_cands_pages(role, host=""):
    """-> (candidates, complete) for one GitHub role/host, paginating through search results."""
    out: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    seen_keys: set[str] = set()
    first_count: int | None = None
    complete = True
    for page in range(GH_MAX_PAGES):
        args = ["api", *(["--hostname", host] if host else []), "graphql",
                "-f", f"q=is:pr is:open archived:false {GH_ROLES[role]}"]
        if cursor:
            args += ["-f", f"after={cursor}"]
        parts = _gh_page_parts(greenlight.gh(*args, "-f", f"query={GH_SEARCH}"))
        if parts is None:
            return out, False
        search, nodes, viewer_login, has_errors = parts
        ic = _valid_count(search.get("issueCount"))
        if has_errors or ic is None or (page > 0 and ic != first_count):
            complete = False
        if page == 0:
            first_count = ic
        for p in nodes:
            if isinstance(p, dict) and p:
                c = _gh_cand(p, role, viewer_login)
                seen_keys.add(c["key"].lower())
                out.append(c)
            else:
                complete = False
        cursor, page_ok = _gh_next_cursor(search, page, seen_cursors, len(seen_keys))
        complete = complete and page_ok
        if not cursor:
            break
        seen_cursors.add(cursor)
    return out, complete


def gh_cands(role, host=""):
    """Open PRs I wrote or was asked to review, in cand()'s shape. The key keeps `!` like GitLab's (adopt.json,
    dismissed.json and greenlight's rows all use <project>!<n>)."""
    return _gh_cands_pages(role, host)[0]


def _renamed_cache_file() -> Path:
    return greenlight.STATE / "gh_renamed_cache.json"


def gl_cands(role, host=""):
    who = gl_login(host) if host else ME
    url = f"merge_requests?scope=all&state=opened&{ROLES[role]}={who}"
    mrs = greenlight.gl_all(url, host=host) if host else greenlight.gl_all(url)
    return [cand(m, me=who if host else None) for m in mrs]


def _gh_full_name(host, proj, outages, preserve):
    """GitHub's current name of `proj`, or None: gone, no access, or no answer (then it's added to `preserve`).
    `outages` counts each server's failures in a row: at SERVER_DOWN its other repos aren't asked, so they don't each
    wait out the retries. One failure can be that repo's own."""
    if outages.get(host, 0) < SERVER_DOWN:
        try:
            name = greenlight.gh("api", *(["--hostname", host] if host else []), f"repos/{proj}")["full_name"]
            outages[host] = 0
            return name
        except Exception as e:  # noqa: BLE001 - its PRs stay unmatched
            # not "auth": that can be one organization refusing this token; signed out altogether, the search failed first
            if greenlight.scan_failure(e)["class"] not in greenlight.RETRYABLE_FORGE_CLASSES:
                outages[host] = 0
                return None
            outages[host] = outages.get(host, 0) + 1
    preserve.add(proj)
    return None


def gh_renamed(repos, *, now=None, preserve_out=None):
    """{GitHub's current owner/name (or '<host>/owner/name' when self-hosted): the ADE's} for GitHub repos renamed
    or cloned in another letter case. Search reports a PR under the current name, the ADE's remote (and greenlight's
    rows) keeps the cloned one, and GitHub redirects the old to the new. `preserve_out` gets the repos whose new name
    is ambiguous or couldn't be asked: their history must be kept."""
    now = time.time() if now is None else now
    ttl = float((greenlight.CONFIG.get("adopt") or {}).get("renamed_ttl", GH_RENAMED_TTL))
    cache_f = _renamed_cache_file()
    raw = load(cache_f, {})
    cache = raw if isinstance(raw, dict) else {}
    dirty = False
    outages: dict[str, int] = {}
    preserve = set() if preserve_out is None else preserve_out
    groups: dict[tuple[str, str], list[str]] = {}
    for proj, r in repos.items():
        if r["forge"] != "github" or r.get("ambiguous"):
            continue
        host = r.get("host") or ""
        ck = f"{host}/{proj}" if host else proj
        ent = cache.get(ck)
        if ttl > 0 and isinstance(ent, dict) and isinstance(ent.get("full_name"), str) and now - float(ent.get("at") or 0) <= ttl:
            name = ent["full_name"]
        else:
            name = _gh_full_name(host, proj, outages, preserve)
            if name is None:
                continue
            cache[ck] = {"full_name": name, "at": now}
            dirty = True
        if name != proj:  # another letter case too: GitHub ignores it, but the rows are matched by exact name
            groups.setdefault((host, name), []).append(proj)
    if dirty and ttl > 0:
        with contextlib.suppress(OSError):
            save(cache_f, cache)
    out: dict[str, str] = {}
    for (host, name), projs in groups.items():
        new_key = f"{host}/{name}" if host else name
        if outages.get(host, 0) >= SERVER_DOWN:  # a clone left unasked may have the same new name: the next run tells
            preserve.update(projs)
        elif len(projs) == 1:
            out[new_key] = projs[0]
        else:
            preserve.update(projs)
            print(f"adopt: ignoring ambiguous GitHub rename target {new_key}", file=sys.stderr)
    return out


def _parse_roles():
    """config.json's adopt.roles: one name or a list -> (valid roles in canonical order, config_ok).
    Unknown names or invalid types warn and mark the scan incomplete so seen/dismissed history isn't discarded."""
    want = (greenlight.CONFIG.get("adopt") or {}).get("roles", list(ROLES))
    if want is None:
        return [], True
    if isinstance(want, str):
        items: list = [want]
    elif isinstance(want, list):
        items = want
    else:
        print(f"adopt: ignoring invalid adopt.roles ({type(want).__name__})", file=sys.stderr)
        return [], False
    bad = [x for x in items if not isinstance(x, str) or x not in ROLES]
    if bad:
        print(f"adopt: ignoring unknown adopt.roles: {bad!r}", file=sys.stderr)
    return [r for r in ROLES if r in items], not bad


def _roles():
    """config.json's adopt.roles: one name or a list; a name that isn't a role is ignored."""
    return _parse_roles()[0]


def _hosted(forge, host, role):
    """One self-hosted server's candidates, or (None, False) when it didn't answer (a VPN that's down mustn't stop the others)."""
    try:
        out, ok = _gh_cands_pages(role, host) if forge == "github" else (gl_cands(role, host), True)
    except Exception as e:  # noqa: BLE001
        print(greenlight.scan_cause(e, greenlight.scan_failure(e), f"adopt: {host} didn't answer"), file=sys.stderr)
        return None, False
    for c in out:
        c["host"] = host
    return out, ok


def _add_blocked(seen, blocks, down):
    """Merge blocking.blocks() entries into `seen`, fetching opened MRs not already discovered."""
    for key, b in sorted((blocks or {}).items()):
        proj, iid = key.rsplit("!", 1)
        host = greenlight.gitlab_host(proj)
        sk = ("gitlab", host, key.lower())
        if sk not in seen:
            if host and ("gitlab", host) in down:
                continue
            me = None
            if host:
                try:
                    me = gl_login(host)
                except Exception:  # noqa: BLE001 - unreachable host: mark incomplete
                    down.add(("gitlab", host))
                    continue
            try:
                m = greenlight.gl(f"projects/{greenlight.pid(proj)}/merge_requests/{iid}")
            except Exception:  # noqa: BLE001 - gone or no access since the scan: skip it
                continue
            if m.get("state") != "opened":  # the scan is cached for minutes: it may have merged since
                continue
            c = cand(m, me=me)
            if host:
                c["host"] = host
            seen[sk] = c
        seen[sk]["block"] = b["reason"]


def candidates(forges=("gitlab", "github"), hosts=()):
    """-> (open MRs/PRs I wrote, was asked to review, or am blocking, deduped, newest activity first; whether the
    blocking scan, all roles, every search page, and every self-hosted server answered). Each MR I'm blocking carries
    c["block"] = its reason. Only the forges the ADE has repos on are asked, so a GitHub-only setup never needs glab
    (and vice versa). `hosts`: (forge, host) of each self-hosted server."""
    seen: dict = {}
    roles, roles_ok = _parse_roles()
    down: set[tuple[str, str]] = set()
    pages_ok = True
    for r in roles:
        if "gitlab" in forges:
            for c in gl_cands(r):
                seen.setdefault((c["forge"], "", c["key"].lower()), c)
        if "github" in forges:
            gh_got, gh_ok = _gh_cands_pages(r)
            pages_ok = pages_ok and gh_ok
            for c in gh_got:
                seen.setdefault((c["forge"], "", c["key"].lower()), c)
        for forge, host in hosts:
            if (forge, host) in down:
                continue
            got, got_ok = _hosted(forge, host, r)
            if got is None:
                down.add((forge, host))
                continue
            pages_ok = pages_ok and got_ok
            for c in got:
                seen.setdefault((c["forge"], host, c["key"].lower()), c)
    has_gitlab = "gitlab" in forges or any(f == "gitlab" for f, _ in hosts)
    blocks = blocking.blocks() if has_gitlab else {}
    _add_blocked(seen, blocks, down)
    complete = blocks is not None and roles_ok and len(roles) == len(ROLES) and not down and pages_ok
    return sorted(seen.values(), key=lambda c: c["updated_at"], reverse=True), complete


def iso_ts(s):
    return calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")) if s else 0


def _gl_mr(c, sub):
    path = f"projects/{c['project_id']}/merge_requests/{c['iid']}/{sub}"
    return greenlight.gl(path, host=c["host"]) if c.get("host") else greenlight.gl(path)


def _gh_repo(c):
    return f"{c['host']}/{c['project']}" if c.get("host") else greenlight.forge_repo(c["project"])


def review_done(c):
    """Why someone else's MR needs no review workspace from me (approved, or GitLab won't let me), else None."""
    if c["forge"] == "github":  # GitHub never blocks approving a PR with your commits in it
        me = c.get("_gh_login") or gh_login(c.get("host") or "")
        revs = c["_latest_reviews"] if "_latest_reviews" in c else greenlight.gh(
            "pr", "view", str(c["iid"]), "-R", _gh_repo(c), "--json", "latestReviews")["latestReviews"]
        return "approved by me" if any((r.get("author") or {}).get("login") == me and r["state"] == "APPROVED" for r in revs) else None
    me = c.get("_gl_login") or ME
    ap = _gl_mr(c, "approvals")
    if any(a["user"]["username"] == me for a in ap.get("approved_by", [])):
        return "approved by me"
    if not ap.get("user_can_approve", True):
        return "I can't approve it (no permission, or my commits are in it)"


def rerequested(c, tomb):
    """A tombstone clears when the MR changed after it and either I'm blocking it or (a review) I'm back to
    unreviewed."""
    if iso_ts(c["updated_at"]) <= tomb["ts"]:
        return False
    if c.get("block"):
        return True
    if c["role"] != "review":
        return False
    if c["forge"] == "github":
        me = c.get("_gh_login") or gh_login(c.get("host") or "")
        rr = c["_review_requests"] if "_review_requests" in c else greenlight.gh(
            "pr", "view", str(c["iid"]), "-R", _gh_repo(c), "--json", "reviewRequests")["reviewRequests"]
        return any(r.get("login") == me for r in rr)
    me = c.get("_gl_login") or ME
    revs = _gl_mr(c, "reviewers")
    return any(r["user"]["username"] == me and r.get("state") == "unreviewed" for r in revs)


# --- what's already covered ------------------------------------------------------------------

def interval_s():
    """The greenlight automation's period (`*/N` minutes), default 30 min."""
    sched = _dict(load(greenlight.STATE / "automations.json", {}).get("greenlight")).get("schedule", "")
    m = re.match(r"\*/(\d+) ", sched)
    return int(m[1]) * 60 if m else 1800


def current_rows(save=None):
    """-> (rows, ts) from last.json, or a fresh scan when that's older than one automation interval (+ grace)."""
    last = load(greenlight.STATE / "last.json", {})
    if last.get("rows") is not None and time.time() - last.get("ts", 0) <= interval_s() + INTERVAL_GRACE_S:
        return last["rows"], last["ts"]
    save_scan = _SAVE_SCAN if save is None else save
    res = greenlight.scan(save=save_scan)
    return res["rows"], res["ts"]


def row_keys(rows):
    """{"<project>!<iid>": {id, name}} for rows tied to an open MR."""
    out = {}
    for r in rows:
        iid = (r.get("mr") or {}).get("iid") or r.get("linked_mr")
        if iid and (r.get("mr") or {}).get("state", "opened") == "opened":
            out[f"{r['project']}!{iid}"] = {"id": r["id"], "name": r["name"]}
    return out


def removed_by_cleanup(name):
    log_f = _log_file()
    for line in (log_f.read_text().splitlines() if log_f.exists() else []):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("name") == name and e.get("removed"):
            return True
    return False


def _repo_for(repos, c):
    """The ADE repo matching candidate `c`'s project, forge, and host, or None."""
    r = repos.get(c["project"])
    if not r or r.get("ambiguous"):
        return None
    if r["forge"] != c["forge"] or (r.get("host") or "") != (c.get("host") or ""):
        return None
    return r


def _is_ambig(c, ambig_low, case_ambig):
    low = c["project"].lower()
    return low in ambig_low or (c["forge"], c.get("host") or "", low) in case_ambig


def _reconcile_projects(cands, repos, now, ambig_low, preserve_projs):
    """Rewrite candidate project names back to the ADE's spelling (case differences on any forge, and GitHub renames).
    Returns `case_ambig`: `(forge, host, project.lower())` keys with case-colliding clones on the same forge/host."""
    groups: dict[tuple[str, str, str], list[str]] = {}
    for proj, r in repos.items():
        if not r.get("ambiguous"):
            groups.setdefault((r["forge"], r.get("host") or "", proj.lower()), []).append(proj)
    by_low: dict[tuple[str, str, str], str] = {}
    case_ambig: set[tuple[str, str, str]] = set()
    for lk, projs in groups.items():
        if len(projs) == 1:
            by_low[lk] = projs[0]
        else:
            case_ambig.add(lk)
            preserve_projs.update(projs)
            print(f"adopt: ignoring case-ambiguous clones of {projs[0]}", file=sys.stderr)
    unmatched_gh = []
    for c in cands:
        if _repo_for(repos, c) or _is_ambig(c, ambig_low, case_ambig):
            continue
        if matched := by_low.get((c["forge"], c.get("host") or "", c["project"].lower())):
            c.update(project=matched, key=f"{matched}!{c['iid']}")
        elif c["forge"] == "github":
            unmatched_gh.append(c)
    asked = {c.get("host") or "" for c in unmatched_gh}  # only servers with a PR left to match
    on_asked = {p: r for p, r in repos.items() if r["forge"] == "github" and (r.get("host") or "") in asked}
    if renamed := (gh_renamed(on_asked, now=now, preserve_out=preserve_projs) if on_asked else {}):
        for c in unmatched_gh:
            rk = f"{c['host']}/{c['project']}" if c.get("host") else c["project"]
            if rk in renamed:
                c.update(project=renamed[rk], key=f"{renamed[rk]}!{c['iid']}")
    return case_ambig


def _hosted_call(c, fn, *args):
    """Call `fn(*args)`; on a self-hosted candidate, catch transient server errors so other hosts still finish."""
    if not c.get("host"):
        return fn(*args), True
    try:
        return fn(*args), True
    except Exception as e:  # noqa: BLE001
        print(greenlight.scan_cause(e, greenlight.scan_failure(e), f"adopt: {c['host']} didn't answer"), file=sys.stderr)
        return None, False


def _check_adoptable(c, repo, busy_cache, create, cap):
    """Check repo placement, local worktree conflicts, branch validity, and run cap; append to `create` when ready."""
    host_info = greenlight.resolve_repo_host(c["project"], path=repo.get("path"))
    if sys.platform != "darwin" and host_info["target"] == "mac":
        return "skip", f"{c['project']} runs on Mac (host={host_info['mode']})"
    c["repo"] = repo
    if repo["path"] not in busy_cache:
        busy_cache[repo["path"]] = checked_out(repo["path"])
    busy = busy_cache[repo["path"]]
    want_b = f"mr-{c['iid']}" if c["role"] == "review" else c["source_branch"]
    if c["role"] == "author" and not _valid_branch(want_b):
        return "skip", "invalid source branch name"
    if want_b and want_b in busy:
        return "busy", f"{want_b} is checked out in {busy[want_b]}"
    if len(create) >= cap:
        return "deferred", f"over the {cap}-per-run cap: next run"
    reason = f"{c['role']} MR with no workspace" + (f" (I'm blocking it: {c['block']})" if c.get("block") else "")
    c["name"] = ws_name(c)
    create.append(c)
    return "create", reason


def _check_tombstone_and_review(c, dismissed):
    """Run tombstone re-request and review_done checks; return `(skip_reason_or_None, ok)`.
    Only marks `c["cleared"]` once every check succeeds so a failed follow-up never erases a dismissal."""
    tomb, done = dismissed.get(c["key"]), None
    if tomb:
        req, ok = _hosted_call(c, rerequested, c, tomb)
        if not ok:
            return f"{c['host']} didn't answer", False
        if not req:
            return f"tombstoned ({tomb['why']}): its workspace was removed", True
    if c["role"] == "review" and not c.get("block"):
        done, ok = _hosted_call(c, review_done, c)
        if not ok:
            return f"{c['host']} didn't answer", False
    if tomb:
        c["cleared"] = True
    return done, True


def _fork_origin_for(path, project):
    fo = greenlight.ade_common.fork_origin(path) if path and os.path.isdir(path) else None
    if fo and project and fo[3].lower() != project.lower():
        return None
    return fo


def _branch_covered(c, repo, covered_branch, fo_cache=None):
    if (c["project"], c["source_branch"]) not in covered_branch:
        return False
    if not c.get("fork"):
        return True
    if c.get("role") != "author" or not repo or not repo.get("path"):
        return False
    key = (repo["path"], (c.get("project") or "").lower())
    if fo_cache is not None and key in fo_cache:
        fo = fo_cache[key]
    else:
        fo = _fork_origin_for(repo["path"], c.get("project"))
        if fo_cache is not None:
            fo_cache[key] = fo
    return _own_fork(c, fo)


def _evaluate_candidate(c, repos, ambig_low, case_ambig, cur, covered_branch, created, rows_ts, dismissed, busy_cache, create, cap, fo_cache=None):
    """Return `(verdict, reason, ok)` for one candidate `c`, appending to `create` when adopted."""
    k = c["key"]
    r_any, repo = repos.get(c["project"]), _repo_for(repos, c)
    if not repo and _is_ambig(c, ambig_low, case_ambig):
        return "skip", "ambiguous: several clones match this project path", True
    if r_any and not repo:
        return "skip", f"ambiguous: {c['project']} in the ADE belongs to another host/forge ({c.get('host') or c['forge']} skipped)", True
    if k in cur or _branch_covered(c, repo, covered_branch, fo_cache):
        return "skip", "covered: a workspace already has it", True
    if created.get(k, 0) > rows_ts:
        return "skip", "covered: created by an earlier adopt run, not scanned yet", True
    if c["forge"] == "gitlab" and c["role"] == "review" and c["draft"] and k not in dismissed:
        return "skip", "someone else's draft", True
    skip_reason, ok = _check_tombstone_and_review(c, dismissed)
    if skip_reason is not None:
        return "skip", skip_reason, ok
    if c["role"] == "review" and c["draft"]:
        return "skip", "someone else's draft", True
    if not repo:
        return "no-repo", f"no repo in the ADE for {c['project']}", True
    verdict, reason = _check_adoptable(c, repo, busy_cache, create, cap)
    return verdict, reason, True


# --- the plan --------------------------------------------------------------------------------

def plan(rows=None, rows_ts=None, cap=CAP, now=None):
    """Decide everything, change nothing. -> {"items", "create", "dismissed", "pruned", "seen", "pings"}."""
    now = now or time.time()
    if rows is None:
        rows, rows_ts = current_rows()
    rows_ts = rows_ts or now
    st = load(_state_file(), {})
    seen_before, created = _dict(st.get("seen")), _dict(st.get("created"))
    cur = row_keys(rows)
    ids = {r["id"] for r in rows}
    covered_branch = {(r["project"], r["branch"]) for r in rows}
    repos, items = repo_map(), []
    busy_cache: dict = {}
    fo_cache: dict = {}
    create: list = []
    preserve_projs = {p for p, r in repos.items() if r.get("ambiguous")}
    ambig_low = {p.lower() for p in preserve_projs}
    forges = {r["forge"] for r in repos.values() if not r.get("host") and not r.get("ambiguous")}
    hosts = sorted({(r["forge"], r["host"]) for r in repos.values() if r.get("host") and not r.get("ambiguous")})
    cands, blocks_ok = candidates(forges, hosts) if hosts else candidates(forges)
    case_ambig = _reconcile_projects(cands, repos, now, ambig_low, preserve_projs)
    # ponytail: GitHub PRs only in repos the ADE has. Old PRs on forks scatter across GitHub, and a no-repo ping each is noise
    cands = [c for c in cands if c["forge"] != "github" or _repo_for(repos, c) or _is_ambig(c, ambig_low, case_ambig)]
    open_keys = {c["key"] for c in cands if _repo_for(repos, c) or (not _is_ambig(c, ambig_low, case_ambig) and c["project"] not in repos)}

    # Tombstones: drop ones whose MR closed; add workspaces that vanished while their MR stayed open.
    # Without the blocking scan, an MR missing from open_keys may be a blocked-only one that's still open: keep
    # its tombstone and its seen entry until a run that can tell.
    dismissed_before = dict(load(_dismissed(), {}))
    dismissed = dict(dismissed_before)
    for k, v in seen_before.items():
        # a swarm worker's checkout that held it is hidden now, not removed: its MR still needs a workspace
        if k in open_keys and k not in cur and v["id"] not in ids and k not in dismissed and not ade_basement.agent_worktree(v["id"]):
            dismissed[k] = {"ts": int(now), "why": "cleanup" if removed_by_cleanup(v["name"]) else "manual"}

    for c in cands:
        verdict, reason, ok = _evaluate_candidate(
            c, repos, ambig_low, case_ambig, cur, covered_branch, created, rows_ts, dismissed, busy_cache, create, cap, fo_cache)
        blocks_ok = blocks_ok and ok
        c.update(verdict=verdict, reason=reason)
        items.append(c)

    pings = []
    no_repo: dict = {}
    for i in items:
        if i["verdict"] == "no-repo":
            no_repo.setdefault(i["project"], []).append(i)
    for proj, group in sorted(no_repo.items()):
        mrs = " ".join(greenlight.ref(i["forge"], i["iid"]) for i in group)
        pings.append((f"@no-repo:{proj}", f"adopt: {proj} has no repo in the ADE, so {len(group)} open MR(s) get no "
                      f"workspace: {mrs}. Add the repo to the ADE?\n{group[0]['web_url']}\n"
                      "Options: add the repo | ignore its MRs"))
    busy = [i for i in items if i["verdict"] == "busy"]
    if busy:
        pings.append(("@adopt-busy", "adopt: can't create a workspace, the branch is checked out elsewhere: "
                      + "; ".join(f"{i['key']} ({i['reason']})" for i in busy) + "\nOptions: free the branches | leave them"))
    cleared = {i["key"] for i in items if i.get("cleared")}

    observed_projs = repos.keys() - preserve_projs

    def _keep_unobserved(k):
        return k.split("!", 1)[0] not in observed_projs

    dismissed = {k: v for k, v in dismissed.items() if (k in open_keys or not blocks_ok or _keep_unobserved(k)) and k not in cleared}
    pruned = {k: v for k, v in dismissed_before.items() if k not in dismissed}
    kept_seen = {k: v for k, v in seen_before.items() if k not in open_keys and (not blocks_ok or _keep_unobserved(k))}
    seen = {**kept_seen, **cur}
    return {"items": items, "create": create, "dismissed": dismissed, "pruned": pruned, "seen": seen, "pings": pings}


# --- creating --------------------------------------------------------------------------------

def ws_name(c):
    return c["source_branch"] if c["role"] == "author" else f"mr-{c['iid']}"


def create_args(c, base, name=None):
    name = name or ws_name(c)
    goal = f"{'Merge' if c['role'] == 'author' else 'Review'} {greenlight.ref(c['forge'], c['iid'])}: {c['title']}"
    repo = c["repo"]["id"]
    return ["worktree", "create", "--name", name, "--repo", repo, "--base-branch", base, "--comment", goal, "--setup", "skip"]


def _ref_sha(path, branch):
    p = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                       capture_output=True, text=True, timeout=60)
    return p.stdout.strip() if p.returncode == 0 else ""


def _prepare_branch(path, want, base):
    """Handle a preserved local branch (from `--no-delete-branch`) before Worktrunk creates a worktree.

    Returns `(create_name, restore_sha)`. If `want` already exists locally and is not checked out:
    - when it is an ancestor of `base`, delete the stale ref so Worktrunk can create `want` cleanly
      (and return `old_sha` so callers can restore it if creation fails);
    - when it has diverged commits, leave `refs/heads/<want>` intact and pick a free `<want>-N` name.
    """
    if not base or base.startswith("-") or not os.path.isdir(path):
        return want, None
    old_sha = _ref_sha(path, want)
    if not old_sha or want in checked_out(path):
        return want, None
    anc = subprocess.run(["git", "-C", path, "merge-base", "--is-ancestor", old_sha, base],
                         capture_output=True, text=True, timeout=60)
    if anc.returncode == 0:
        # update-ref, not `branch -D`: the branch's config (its greenlightUntrusted flag) stays for the restore
        subprocess.run(["git", "-C", path, "update-ref", "-d", f"refs/heads/{want}", old_sha],
                       capture_output=True, text=True, timeout=60, check=True)
        return want, old_sha
    n = 2
    while _ref_sha(path, f"{want}-{n}"):
        n += 1
    return f"{want}-{n}", None


def _unset_config(path, key):
    """Unset git config `key`; exit code 5 (key absent) is ok, any other failure (e.g. config.lock) raises."""
    p = subprocess.run(["git", "-C", path, "config", "--unset-all", "--", key], capture_output=True, text=True, timeout=60)
    if p.returncode not in (0, 5):
        raise RuntimeError(f"git config --unset-all {key}: {(p.stderr or p.stdout).strip()[:300]}")


def _flag_and_switch(path, want, *, create_new, untrusted):
    """Switch to `want` (`-c` when new, `-C` when moving an ancestor), flagging it untrusted first if required."""
    import harness  # noqa: PLC0415

    flagged = bool(untrusted and harness.flag_untrusted_branch(path, want))
    try:
        git(path, "switch", "-c" if create_new else "-C", want)
    except Exception:
        if flagged and create_new:
            harness.unflag_missing_branch(path, want)
        raise


_EXACT_ORIGIN_FETCH_RE = re.compile(r"^\+?refs/heads/([^*]+):refs/remotes/origin/\1$")
_IDENTITY_ORIGIN_FETCH_RE = re.compile(r"^\+?refs/heads/(.+):refs/remotes/origin/\1$")


def _ref_overlaps_prefix(pattern: str, prefix: str) -> bool:
    stem = prefix.rstrip("/")
    if pattern == stem or pattern.startswith(prefix):
        return True
    return "*" in pattern and prefix.startswith(pattern.split("*", 1)[0])


def _conflicts_with_origin_wildcard(spec: str) -> bool:
    """True when a positive non-identity refspec overlaps `refs/heads/*` or `refs/remotes/origin/*`."""
    s = spec.strip()
    if not s or s.startswith("^") or ":" not in s or _IDENTITY_ORIGIN_FETCH_RE.fullmatch(s):
        return False
    src, dst = s.lstrip("+").rsplit(":", 1)
    return _ref_overlaps_prefix(src, "refs/heads/") or _ref_overlaps_prefix(dst, "refs/remotes/origin/")


def _excluded_origin_ref(spec: str, src_ref: str) -> bool:
    """True when negative fetch refspec `spec` (`^...`) excludes `src_ref`."""
    s = spec.strip()
    if not s.startswith("^"):
        return False
    pat = s[1:]
    if "*" in pat:
        pre, suf = pat.split("*", 1)
        return src_ref.startswith(pre) and src_ref.endswith(suf) and len(src_ref) >= len(pre) + len(suf)
    return src_ref == pat


def _verify_origin_upstream(path, want, upstream, ref):
    got_remote = git(path, "config", "--get", f"branch.{want}.remote", check=False)
    got_merge = git(path, "config", "--get", f"branch.{want}.merge", check=False)
    got_u = git(path, "rev-parse", "--verify", "-q", "--symbolic-full-name", f"{want}@{{u}}", check=False)
    if got_remote != "origin" or got_merge != f"refs/heads/{upstream}" or got_u != ref:
        for key in (f"branch.{want}.remote", f"branch.{want}.merge"):
            _unset_config(path, key)
        raise RuntimeError(
            f"cannot set upstream {ref}: resolved to {got_u or '<none>'} ({got_remote or '<none>'}:{got_merge or '<none>'}), "
            f"expected {ref} (origin:refs/heads/{upstream})"
        )


def _set_origin_upstream(path, want, upstream):
    """Point local branch `want` at `refs/remotes/origin/<upstream>`, widening single-branch fetch refspecs."""
    ref, src_ref = f"refs/remotes/origin/{upstream}", f"refs/heads/{upstream}"
    try:
        git(path, "branch", f"--set-upstream-to={ref}", "--", want)
    except RuntimeError:
        if not git(path, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False):
            raise
        wildcard = "+refs/heads/*:refs/remotes/origin/*"
        specs = git(path, "config", "--get-all", "remote.origin.fetch", check=False).splitlines()
        if any(_excluded_origin_ref(s, src_ref) for s in specs):
            raise RuntimeError(f"cannot set upstream {ref}: excluded by negative remote.origin.fetch refspec") from None
        if any(_conflicts_with_origin_wildcard(s) for s in specs):
            raise RuntimeError(
                f"cannot set upstream {ref}: custom remote.origin.fetch overlaps refs/heads/* or refs/remotes/origin/*"
            ) from None
        if all(_EXACT_ORIGIN_FETCH_RE.fullmatch(s) for s in specs):
            git(path, "config", "--replace-all", "--", "remote.origin.fetch", wildcard)
        elif wildcard not in specs:
            git(path, "config", "--add", "--", "remote.origin.fetch", wildcard)
        git(path, "branch", f"--set-upstream-to={ref}", "--", want)
    _verify_origin_upstream(path, want, upstream, ref)


def ensure_branch(path, want, upstream=None, *, untrusted=False):
    """Put the new worktree on local branch `want` (Orca may pick `<name>-2`), tracking upstream."""
    if not _valid_branch(want):
        raise ValueError(f"invalid branch name: {want!r}")
    if upstream is not None and not _valid_branch(upstream):
        raise ValueError(f"invalid upstream branch name: {upstream!r}")
    cur = git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    if cur != want:
        exists = git(path, "rev-parse", "--verify", "-q", f"refs/heads/{want}", check=False)
        if not exists:
            _flag_and_switch(path, want, create_new=True, untrusted=untrusted)
        elif subprocess.run(["git", "-C", path, "merge-base", "--is-ancestor", f"refs/heads/{want}", "HEAD"],
                            capture_output=True, text=True, timeout=60).returncode == 0:
            _flag_and_switch(path, want, create_new=False, untrusted=untrusted)  # want is behind HEAD: moving it loses nothing
        else:
            want = cur  # a diverged local branch of that name: leave it alone, keep Orca's
        if cur and cur != want:
            git(path, "branch", "-D", "--", cur, check=False)  # same commit as HEAD
    if upstream:
        _set_origin_upstream(path, want, upstream)
    else:
        for key in (f"branch.{want}.remote", f"branch.{want}.merge"):
            _unset_config(path, key)
    return want


_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _verify_fetched_sha(fetched: str, expected: str | None, label: str) -> None:
    if expected and _FULL_SHA_RE.fullmatch(expected) and fetched != expected:
        raise RuntimeError(f"fetched {label} is {fetched[:12]}, expected {expected[:12]}")


def _fetch_branch(path, remote, branch, sha):
    """Fetch a fork clone's `branch` from `remote` into its tracking ref, whatever the refspec, at the listed commit."""
    ref = f"refs/remotes/{remote}/{branch}"
    git(path, "fetch", "--", remote, f"+refs/heads/{branch}:{ref}")
    _verify_fetched_sha(git(path, "rev-parse", "--verify", f"{ref}^{{commit}}"), sha, f"{remote}/{branch}")
    return ref


def _fetch_adopt_base(path, c, fo):
    """Fetch what the workspace starts from: (base, branch to make, origin branch it tracks or None, temporary ref or None).
    On a fork clone (`fo`, its fork_origin()) my fork's branches are origin's; everything else is on the base remote."""
    author, remote = c["role"] == "author", fo[2] if fo else "origin"
    want = c.get("source_branch") if author else f"mr-{c['iid']}"
    if author and not _valid_branch(want):
        raise ValueError(f"invalid source branch name: {want!r}")
    if author and not fo and not c.get("fork"):
        ref = f"refs/remotes/origin/{want}"
        git(path, "fetch", "--", "origin", f"+refs/heads/{want}:{ref}")
        return ref, want, want, None
    if author and _own_fork(c, fo):
        return _fetch_branch(path, "origin", want, c.get("sha")), want, want, None
    if author and not c.get("fork"):  # on the base repo itself: origin (the fork) has no such branch to track
        return _fetch_branch(path, remote, want, c.get("sha")), want, None, None
    head = f"refs/pull/{c['iid']}/head" if c["forge"] == "github" else f"refs/merge-requests/{c['iid']}/head"
    tmp_ref = f"refs/greenlight/adopt/{os.getpid()}-{c['iid']}"
    try:
        git(path, "fetch", "--", remote, f"+{head}:{tmp_ref}")
        base = git(path, "rev-parse", tmp_ref)
        if fo:
            _verify_fetched_sha(base, c.get("sha"), f"{remote} {head}")
    except Exception:
        git(path, "update-ref", "-d", tmp_ref, check=False)
        raise
    return base, want, None, tmp_ref


def _own_fork(c, fo):
    """My own PR from the fork this clone's origin is."""
    return bool(fo) and c["role"] == "author" and greenlight._forge.gh_matches_head_repo(c, fo[1])


def create(c):
    import harness  # noqa: PLC0415

    path = c["repo"]["path"]
    fo = _fork_origin_for(path, c.get("project"))
    tmp_ref = None
    try:
        base, want, upstream, tmp_ref = _fetch_adopt_base(path, c, fo)
        create_name, restore_sha = _prepare_branch(path, want, base)
        untrusted = c["role"] != "author" or (c.get("fork") and not _own_fork(c, fo))
        flagged = False
        try:
            if untrusted and os.path.isdir(path) and not _ref_sha(path, create_name):  # flag first: a partial create can't leave it bare
                flagged = harness.flag_untrusted_branch(path, create_name)
            res = greenlight.orca(*create_args(c, base, name=create_name))
        except Exception:
            if flagged and not restore_sha:
                harness.unflag_missing_branch(path, create_name)
            if restore_sha:
                subprocess.run(["git", "-C", path, "branch", "--", want, restore_sha],
                               capture_output=True, text=True, timeout=60)
            raise
    finally:
        if tmp_ref:
            git(path, "update-ref", "-d", tmp_ref, check=False)
    wt = (res.get("worktree") or res)
    if wt.get("path") and untrusted:
        harness.mark_untrusted_worktree(wt["path"])
    branch = ensure_branch(wt["path"], want, upstream, untrusted=untrusted) if wt.get("path") else None
    return {"path": wt.get("path"), "branch": branch, **({"setup_error": str(res["error"])[-300:]} if res.get("error") else {})}


def log(entry):
    log_f = _log_file()
    log_f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(log_f.parent, 0o700)
    fd = os.open(log_f, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps({"ts": int(time.time()), **entry}) + "\n")
    diag.event("adopt", did=str(entry.get("did") or "").replace(" ", "_"), ws_h=diag.h(entry.get("ws")), mr_h=diag.h(entry.get("mr")),
               role=entry.get("role"), msg_class=diag.classify(str(entry["error"])) if entry.get("error") else None)


def apply(p):
    import fcntl
    now = int(time.time())
    d_f = _dismissed()
    d_f.parent.mkdir(parents=True, exist_ok=True)
    with (d_f.parent / "adopt.lock").open("a+") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        if "pruned" in p:
            pruned = _dict(p["pruned"])
            cur_d = {k: v for k, v in load(d_f, {}).items() if k not in pruned or v != pruned[k]}
        else:
            cleared = {i["key"] for i in p.get("items") or () if i.get("cleared")}
            cur_d = {k: v for k, v in load(d_f, {}).items() if k not in cleared}
        save(d_f, p["dismissed"] | cur_d)
    st = load(_state_file(), {})
    created = {k: t for k, t in _dict(st.get("created")).items() if k not in p["seen"]}
    for c in p["create"]:
        try:
            out = create(c)
            c.update(created=True, **out)
            created[c["key"]] = now
            r = greenlight.ref(c["forge"], c["iid"])
            ws_name = (Path(out["path"]).name if out.get("path") else "") or c["name"]
            log({"ws": ws_name, "mr": r, "did": "adopt", "project": c["project"], "role": c["role"]})
            greenlight.note(ws_name, f"adopted {r} ({c['role']}): no workspace existed"
                            + (f"; {out['setup_error']}" if out.get("setup_error") else ""))
        except Exception as e:
            c.update(created=False, error=str(e)[-300:])
            log({"ws": c["name"], "mr": greenlight.ref(c["forge"], c["iid"]), "did": "adopt failed", "error": c["error"]})
    save(_state_file(), {"seen": p["seen"], "created": created})
    if any(c.get("created") is True for c in p["create"]):  # worktrees mutated: next scan must not reuse a pre-adopt snapshot
        with contextlib.suppress(OSError):
            (greenlight.STATE / "scan.done").unlink(missing_ok=True)
    with contextlib.redirect_stdout(sys.stderr):  # ping's "skipped" note mustn't pollute --json
        for key, text in p["pings"]:
            greenlight.ping(text, key)


def main():
    ap = argparse.ArgumentParser()
    if sys.argv[1:2] == ["dismiss"]:  # adopt.py dismiss <project>!<iid>...: never adopt these (the no-repo ping's "ignore")
        import fcntl
        d_f = _dismissed()
        d_f.parent.mkdir(parents=True, exist_ok=True)
        with (d_f.parent / "adopt.lock").open("a+") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            save(d_f, load(d_f, {}) | {k: {"ts": int(time.time()), "why": "ignored"} for k in sys.argv[2:]})
        return
    ap.add_argument("cmd", choices=["scan", "precheck", "apply"])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--cap", type=int, default=CAP)
    a = ap.parse_args()
    global _SAVE_SCAN
    prev_save = _SAVE_SCAN
    _SAVE_SCAN = a.cmd == "apply"
    try:
        p = plan(cap=a.cap)
    except Exception as e:
        print(greenlight.scan_cause(e, what="adopt plan failed"), file=sys.stderr)  # {e} has argv
        sys.exit(1 if a.cmd == "precheck" else 2)
    finally:
        _SAVE_SCAN = prev_save
    if a.cmd == "precheck":
        print(f"{len(p['create'])} workspace(s) to adopt")
        sys.exit(0 if p["create"] else 1)
    if a.cmd == "apply":
        apply(p)
    items = p["items"]
    failed = a.cmd == "apply" and any(i.get("created") is False for i in p["create"])
    if a.json:
        print(json.dumps([{k: v for k, v in i.items() if k != "repo" and not k.startswith("_")} for i in items], indent=1))
        if failed:
            sys.exit(1)
        return
    titles = {"create": "CREATED" if a.cmd == "apply" else "WOULD CREATE", "deferred": "DEFERRED (cap)",
              "busy": "BRANCH BUSY (pinged)", "no-repo": "NO ADE REPO (pinged)", "skip": "SKIPPED"}
    for verdict, title in titles.items():
        group = [i for i in items if i["verdict"] == verdict]
        if not group:
            continue
        print(f"\n## {title} ({len(group)})")
        for i in group:
            mark = "" if verdict != "create" or a.cmd != "apply" else ("✓ " if i.get("created") else "✗ ")
            print(f"- {mark}{i['key']} [{i['role']}{'/' + i['block'] if i.get('block') else ''}] {i['title'][:60]} — {i['reason']}"
                  + (f" — {i['error']}" if i.get("error") else ""))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    diag.install("adopt")
    main()
