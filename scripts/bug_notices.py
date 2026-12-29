#!/usr/bin/env python3
"""bug_notices: local bug-fix tracking, update-prompt notices, and reopen prompts (issues #1159, #1064).

Keeps a private, local record in $GREENLIGHT_HOME/diag/bug-records.json (mode 0600) linking every
detected error or manual bug report the user hit/filed (including pre-filled GitHub forms) to its
GitHub issue or PR. The schema is shared so #1064 (pre-submit patched/duplicate checks, multi-bug
submission, +1 reactions) reads and writes the same record.

Key invariants:
- Follow each tracked issue to its merged fix PR/commit; follow duplicates to their canonical issue.
- Never announce an issue closed without a fix (not_planned, duplicate without fixed target, or
  completed with no merged PR / closing commit).
- Announce a fix ONLY when the fix commit is actually included in the update offered or the build
  already installed: say nothing about merged-but-not-included fixes.
- Announce each fix at most once (deduplicated across duplicate chains), and never one that didn't hold.
- An unanswered GitHub request decides nothing: the record keeps its state and is asked about again.
- GitHub is asked outside the locks and within a time budget (`refresh`), so a slow answer holds nobody up.
- If a tracked fixed bug recurs on a build that contains its fix commit, prepare an exact,
  privacy-checked reopen comment and post nothing without explicit user confirmation.
"""
from __future__ import annotations

import calendar
import contextlib
import copy
import hashlib
import http.client
import json
import platform
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import diag
from _gl import state_io

ROOT = Path(__file__).resolve().parent.parent
RECORDS_FORMAT = 1
MAX_RECORDS = 300
MAX_IN_VERSIONS = 12
SYNC_TTL = 1800
UPDATE_SYNC_TTL = 60
RECHECK_TTL = 86400  # an issue already settled can still be reopened, or fixed later
RECHECK_FOR = 90 * 86400
FORM_EXPIRE_SECS = 7 * 86400
STATUS_BUDGET = 20.0  # seconds a refresh may spend on GitHub; what's left waits for the next one
UPDATE_BUDGET = 8.0  # the update prompt waits for this one
MAX_TIMELINE_PAGES = 10
MAX_DUP_DEPTH = 5
GH_API = "https://api.github.com"

GH_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/(\d+)\Z")
HEX_SHA_RE = re.compile(r"[0-9a-f]{7,40}\Z", re.I)
SEMVER_RE = re.compile(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
MAIN_VER_RE = re.compile(r"main-\d+-([0-9a-f]{7,40})\Z", re.I)
_ISSUE_REF = (
    r"\[?(?:(?P<repo>[\w.-]+/[\w.-]+)?#(?P<num>\d{1,9})\b(?:\]\(https://github\.com/(?P<link>[\w.-]+/[\w.-]+)/issues/)?"
    r"|https://github\.com/(?P<urepo>[\w.-]+/[\w.-]+)/issues/(?P<unum>\d{1,9})\b)"
)
DUP_ANY_RE = re.compile(r"(?i)(?:\bduplicate\s+of:?|/duplicate)\s+" + _ISSUE_REF)
DUP_STRICT_RE = re.compile(r"(?im)^\s*(?:duplicate\s+of:?|/duplicate)\s+" + _ISSUE_REF)
MAINTAINERS = {"OWNER", "MEMBER", "COLLABORATOR"}
CLOSE_KW_TMPL = r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+(?:#|https://github\.com/{repo}/issues/){num}\b"

LINKS_QUERY = """query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i){
 duplicateOf{number repository{nameWithOwner}}
 timelineItems(last:1,itemTypes:[CLOSED_EVENT]){nodes{... on ClosedEvent{closer{
  ... on PullRequest{number repository{nameWithOwner}} ... on Commit{oid}}}}}}}}"""

FetchFn = Callable[[str], Any]


class Unanswered(Exception):
    """GitHub didn't say: decide nothing, ask again later."""


def records_path() -> Path:
    return diag.home() / "diag" / "bug-records.json"


def lock_path() -> Path:
    return diag.home() / "diag" / "bug-records.lock"


def parse_github_url(url: str | None) -> tuple[str, str, int] | None:
    """Return (repo, 'issue'|'pr', number) for a GitHub issue or PR URL, else None."""
    if not isinstance(url, str):
        return None
    m = GH_URL_RE.fullmatch(url.strip())
    if not m:
        return None
    kind = "pr" if m.group(2) == "pull" else "issue"
    return m.group(1), kind, int(m.group(3))


def parse_iso_ts(raw: str | None) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    clean = raw.strip().removesuffix("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        with contextlib.suppress(ValueError):
            return float(calendar.timegm(time.strptime(clean, fmt)))
    return None


def version_to_ref(version: str | None, commit: str | None = None) -> str | None:
    """Turn a Greenlight version or commit SHA into a git ref/SHA suitable for ancestor checks."""
    if isinstance(commit, str) and HEX_SHA_RE.fullmatch(commit.strip()):
        return commit.strip().lower()
    if not isinstance(version, str):
        return None
    v = version.strip()
    if not v or v in ("unknown", "legacy") or v.startswith("partial-"):
        return None
    if m := MAIN_VER_RE.fullmatch(v):
        return m.group(1).lower()
    if SEMVER_RE.fullmatch(v):
        return v if v.startswith("v") else f"v{v}"
    if HEX_SHA_RE.fullmatch(v):
        return v.lower()
    return None


def current_ref(version: str | None = None) -> str | None:
    """Git ref/SHA for the running build (or `version` when explicitly supplied)."""
    if version:
        return version_to_ref(version)
    if (ROOT / ".git").exists():
        try:
            p = subprocess.run(
                ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=3,
            )
            sha = p.stdout.strip()
            if p.returncode == 0 and HEX_SHA_RE.fullmatch(sha):
                return sha.lower()
        except (OSError, subprocess.SubprocessError):
            pass
    return version_to_ref(diag.version())


def _default_record(rec_id: str, now: float) -> dict[str, Any]:
    return {
        "id": rec_id,
        "sig": None,
        "source": "detected_filed",
        "repo": diag.REPO,
        "title": "",
        "issue_number": None,
        "issue_url": None,
        "after_issue": None,
        "pr_number": None,
        "pr_url": None,
        "err": None,
        "where": None,
        "comp": None,
        "kind": None,
        "hit_v": None,
        "hit_at": now,
        "last_hit_v": None,
        "last_hit_at": now,
        "hit_count": 1,
        "reacted": False,
        "status": "open",
        "close_reason": None,
        "duplicate_of": None,
        "canonical_number": None,
        "canonical_url": None,
        "canonical_title": None,
        "fix_pr": None,
        "fix_commit": None,
        "fixed_at": None,
        "fixed_in_version": None,
        "fixed_in_build": None,
        "in_versions": {},
        "checked_at": 0.0,
        "announced_at": None,
        "announced_in": None,
        "announced_via": None,
        "announced_commits": [],
        "reopened_at": None,
        "reopen_dismissed_v": None,
    }


def _normalize_record(raw: Any, now: float) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    rec = _default_record(raw["id"], now)
    for k in rec:
        if k in raw:
            rec[k] = raw[k]
    if not isinstance(rec["in_versions"], dict):
        rec["in_versions"] = {}
    if not isinstance(rec["announced_commits"], list):
        rec["announced_commits"] = []
    return rec


def _migrate_legacy_reports(store: dict[str, Any], now: float) -> bool:
    """Seed bug-records.json with any already-filed URLs from bug-reports.json (idempotent)."""
    legacy = state_io.read_json(diag.home() / "diag" / "bug-reports.json", None)
    if not isinstance(legacy, dict) or not isinstance(legacy.get("done"), dict):
        return False
    by_sig = {r["sig"] for r in store["records"] if r.get("sig")}
    changed = False
    for sig, info in legacy["done"].items():
        if not isinstance(sig, str) or sig in by_sig or not isinstance(info, dict):
            continue
        url = info.get("url")
        parsed = parse_github_url(url)
        if not parsed:
            continue
        repo, kind, num = parsed
        rec = _default_record(sig, float(info.get("at") or now))
        rec.update(
            sig=sig, source="detected_filed", repo=repo, title=f"Issue #{num}",
            hit_v=info.get("v"), last_hit_v=info.get("v"),
            issue_number=num if kind == "issue" else None,
            issue_url=url if kind == "issue" else None,
            pr_number=num if kind == "pr" else None,
            pr_url=url if kind == "pr" else None,
        )
        store["records"].append(rec)
        by_sig.add(sig)
        changed = True
    return changed


def load_store(now: float | None = None) -> dict[str, Any]:
    """The local bug-records store; the first load brings over the URLs bug-reports.json already had."""
    ts = time.time() if now is None else now
    raw = state_io.read_json(records_path(), None)
    recs: list[dict[str, Any]] = []
    if isinstance(raw, dict) and isinstance(raw.get("records"), list):
        recs = [norm for item in raw["records"] if (norm := _normalize_record(item, ts)) is not None]
    store: dict[str, Any] = {"format": RECORDS_FORMAT, "records": recs}
    if raw is None and _migrate_legacy_reports(store, ts):
        with contextlib.suppress(OSError):
            save_store(store)
    return store


def save_store(store: dict[str, Any]) -> None:
    """Trim and atomically persist bug-records.json with owner-only permissions (0600)."""
    raw_recs = store.get("records")
    recs: list[dict[str, Any]] = raw_recs if isinstance(raw_recs, list) else []
    for r in recs:
        inv = r.get("in_versions")
        if isinstance(inv, dict) and len(inv) > MAX_IN_VERSIONS:
            r["in_versions"] = dict(list(inv.items())[-MAX_IN_VERSIONS:])
    if len(recs) > MAX_RECORDS:
        recs = sorted(recs, key=lambda r: (not _told(r), float(r.get("last_hit_at") or 0)))[-MAX_RECORDS:]
    out = {"format": RECORDS_FORMAT, "records": recs}
    state_io.write_json_atomic(records_path(), out, mode=0o600)


def find_record(
    store: dict[str, Any],
    *,
    rec_id: str | None = None,
    sig: str | None = None,
    repo: str | None = None,
    issue_number: int | None = None,
    pr_number: int | None = None,
) -> dict[str, Any] | None:
    for r in store["records"]:
        if rec_id and r.get("id") == rec_id:
            return r
        if sig and r.get("sig") == sig:
            return r
        if issue_number and r.get("issue_number") == issue_number and (not repo or r.get("repo") == repo):
            return r
        if pr_number and r.get("pr_number") == pr_number and (not repo or r.get("repo") == repo):
            return r
    return None


def _make_record_id(rec_repo: str, title: str, sig: str | None, issue_num: int | None, pr_num: int | None, ts: float) -> str:
    if sig:
        return sig
    if issue_num:
        return f"issue:{rec_repo}#{issue_num}"
    if pr_num:
        return f"pr:{rec_repo}#{pr_num}"
    digest = hashlib.sha256(f"{rec_repo}:{title}:{int(ts)}".encode()).hexdigest()[:12]
    return f"bug:{digest}"


def _unlink(rec: dict[str, Any], status: str, ts: float) -> None:
    """Start over on what GitHub says: another issue is linked now, or this one is open again. Which fix was announced stays."""
    rec.update(
        status=status, close_reason=None, duplicate_of=None,
        canonical_number=None, canonical_url=None, canonical_title=None,
        fix_pr=None, fix_commit=None, fixed_at=None, fixed_in_version=None, fixed_in_build=None, in_versions={},
        reopened_at=None, reopen_dismissed_v=None, checked_at=0.0, hit_v=None, hit_at=ts,
    )


def _apply_optional_fields(rec: dict[str, Any], fields: dict[str, Any]) -> None:
    rec.update({key: val for key, val in fields.items() if val})


def record_bug(
    store: dict[str, Any],
    *,
    title: str,
    url: str | None = None,
    repo: str | None = None,
    sig: str | None = None,
    source: str = "detected_filed",
    hit_v: str | None = None,
    now: float | None = None,
    last_hit_at: float | None = None,
    err: str | None = None,
    where: str | None = None,
    comp: str | None = None,
    kind: str | None = None,
    reacted: bool = False,
    checked_at: float | None = None,
) -> dict[str, Any]:
    """Record or update a link between a hit/reported bug and its GitHub issue or PR."""
    ts = time.time() if now is None else now
    parsed = parse_github_url(url)
    rec_repo = parsed[0] if parsed else (repo or diag.REPO)
    issue_num = parsed[2] if parsed and parsed[1] == "issue" else None
    pr_num = parsed[2] if parsed and parsed[1] == "pr" else None
    rec = find_record(store, sig=sig) if sig else None
    if rec is None:
        rec = find_record(store, repo=rec_repo, issue_number=issue_num, pr_number=pr_num)
        if rec is not None and sig and rec.get("sig"):
            rec = None  # one issue, two errors: each keeps its own record
    if rec is None:
        rec = _default_record(_make_record_id(rec_repo, title, sig, issue_num, pr_num, ts), ts)
        rec["last_hit_at"] = 0.0
        store["records"].append(rec)
    else:
        if rec["status"] != "pending_form":
            rec["hit_count"] = int(rec.get("hit_count") or 1) + 1
        same = (rec["issue_number"], rec["pr_number"]) == (issue_num, pr_num)
        if (issue_num or pr_num) and (rec["status"] in ("fixed", "closed_unfixed") or not (same or (rec["issue_number"], rec["pr_number"]) == (None, None))):
            _unlink(rec, "open", ts)
            rec.update(issue_number=None, issue_url=None, pr_number=None, pr_url=None)
    rec["sig"] = sig or rec.get("sig")
    rec["source"] = source
    rec["repo"] = rec_repo
    _apply_optional_fields(rec, {
        "title": title.strip()[:240] if title else None,
        "issue_number": issue_num,
        "issue_url": url if issue_num else None,
        "pr_number": pr_num,
        "pr_url": url if pr_num else None,
        "err": err,
        "where": where,
        "comp": comp,
        "kind": kind,
        "reacted": True if reacted else None,
    })
    if hit_v:
        rec["hit_v"] = rec.get("hit_v") or hit_v
        rec["last_hit_v"] = hit_v
    rec["last_hit_at"] = max(float(rec["last_hit_at"] or 0), last_hit_at or ts)
    if rec["status"] in ("pending_form", "unsubmitted") and (issue_num or pr_num):
        rec["status"] = "open"
    if checked_at is not None:
        rec["checked_at"] = checked_at
    return rec


def record_form(
    store: dict[str, Any],
    *,
    title: str,
    repo: str | None = None,
    sig: str | None = None,
    source: str | None = None,
    hit_v: str | None = None,
    now: float | None = None,
    last_hit_at: float | None = None,
    err: str | None = None,
    where: str | None = None,
    comp: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Record a bug whose issue isn't known yet (a pre-filled GitHub form, or an error just seen): polling links it."""
    ts = time.time() if now is None else now
    rec_repo = repo or diag.REPO
    clean_title = (title or "").strip()[:240]
    rec = find_record(store, sig=sig) if sig else next(
        (r for r in store["records"] if r["status"] == "pending_form" and not r["sig"] and (r["repo"], r["title"]) == (rec_repo, clean_title)), None)
    if rec is None:
        key = sig or ("form:" + hashlib.sha256(f"{rec_repo}:{clean_title}:{int(ts)}".encode()).hexdigest()[:12])
        rec = _default_record(key, ts)
        rec["last_hit_at"] = 0.0
        store["records"].append(rec)
    elif rec["status"] != "open":  # a new form about a settled issue is a new issue: a later one than the old
        _unlink(rec, "pending_form", ts)
        rec.update(after_issue=rec["issue_number"] or rec["after_issue"], issue_number=None, issue_url=None, pr_number=None, pr_url=None)
    if not (rec["issue_number"] or rec["pr_number"]):
        rec["status"] = "pending_form"
    rec.update(source=source or ("detected_form" if sig else "manual_form"), repo=rec_repo, hit_v=rec["hit_v"] or hit_v,
               last_hit_at=max(float(rec["last_hit_at"] or 0), last_hit_at or ts))
    _apply_optional_fields(rec, {"sig": sig, "title": clean_title, "last_hit_v": hit_v, "err": err, "where": where, "comp": comp, "kind": kind})
    return rec


# ---- GitHub API helpers (gh CLI when signed in, public REST API fallback)

def _gh_signed_in(gh: str | None, timeout: float = 10) -> bool:
    if not gh:
        return False
    try:
        return diag.gh_run(gh, "auth", "status", "--hostname", "github.com", timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _issue_links(data: Any) -> dict[str, Any] | None:
    """What only GraphQL says about a closed issue: {duplicate: (repo, number), pr: (repo, number), commit: sha}, absent when unknown."""
    try:
        issue = data["data"]["repository"]["issue"]
        repo_of = lambda x: str(x["repository"]["nameWithOwner"])  # noqa: E731
        out: dict[str, Any] = {}
        if dup := issue.get("duplicateOf"):
            out["duplicate"] = (repo_of(dup), int(dup["number"]))
        nodes = issue["timelineItems"]["nodes"]
        closer = (nodes[0].get("closer") if nodes else None) or {}
        if closer.get("oid"):
            out["commit"] = str(closer["oid"])
        elif closer.get("number"):
            out["pr"] = (repo_of(closer), int(closer["number"]))
        return out
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


class Fetcher:
    """GitHub's JSON API: `gh api` when signed in, else the public REST API. None when it didn't answer, or the time is up.

    `graphql:<owner>/<repo>#<n>` gives an issue's `_issue_links`, which needs a sign-in."""

    def __init__(self, budget: float | None = None) -> None:
        self.budget = budget or 0.0
        self.until = None if budget is None else time.monotonic() + budget
        self._gh: str | None = None
        self._ready = False

    def spent(self, keep: float = 0) -> bool:
        """No time left, beyond `keep` of the budget."""
        return self.until is not None and time.monotonic() >= self.until - keep * self.budget

    def _timeout(self) -> float:
        """One request may take half the budget at most: a hung one leaves time for the rest."""
        return 15.0 if self.until is None else max(0.1, min(15.0, self.budget / 2, self.until - time.monotonic()))

    def __call__(self, endpoint: str) -> Any:
        if self.spent():
            return None
        if not self._ready:  # asked only once something needs GitHub
            gh = diag.find_gh()
            self._gh, self._ready = gh if _gh_signed_in(gh, min(10, self._timeout())) else None, True
            if self.spent():
                return None
        ep = endpoint.lstrip("/")
        links = re.fullmatch(r"graphql:([^/#]+)/([^/#]+)#(\d+)", ep)
        if self._gh:
            args = ("graphql", "-f", f"query={LINKS_QUERY}", "-f", f"o={links[1]}", "-f", f"n={links[2]}", "-F", f"i={links[3]}") if links else (ep,)
            try:
                p = diag.gh_run(self._gh, "api", *args, timeout=self._timeout())
                got = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else None
            except (OSError, subprocess.SubprocessError, ValueError):
                return None
            return _issue_links(got) if links else got
        return None if links else self._public(ep)

    def _public(self, ep: str) -> Any:
        req = urllib.request.Request(  # noqa: S310 - fixed https://api.github.com host
            f"{GH_API}/{ep}",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "Greenlight"},
        )
        with (contextlib.suppress(OSError, ValueError, http.client.HTTPException), diag.span("report", tool="github", sub="api"),  # URLError is an OSError
              urllib.request.urlopen(req, timeout=self._timeout()) as resp):  # noqa: S310 - fixed https://api.github.com host
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        return None


def make_fetcher(budget: float | None = None) -> FetchFn:
    return Fetcher(budget)


# ---- Issue / PR / Duplicate / Commit tracking

def _duplicate_target(timeline: list[dict[str, Any]], repo: str, num: int, *, loose: bool) -> tuple[str, int] | None:
    """The (repo, number) a maintainer's latest "Duplicate of …" comment names. REST has no field for it."""
    for ev in reversed(timeline):
        body = ev.get("body")
        if ev.get("event") != "commented" or ev.get("author_association") not in MAINTAINERS or not isinstance(body, str):
            continue
        if m := (DUP_ANY_RE if loose else DUP_STRICT_RE).search(body):
            target = (m["urepo"] or m["link"] or m["repo"] or repo), int(m["num"] or m["unum"])
            if (target[0].lower(), target[1]) != (repo.lower(), num):
                return target
    return None


def _timeline(repo: str, num: int, fetch: FetchFn) -> list[dict[str, Any]]:
    """The whole timeline: it runs oldest first, so what closed the issue is on the last page."""
    out: list[dict[str, Any]] = []
    for page in range(1, MAX_TIMELINE_PAGES + 1):
        got = fetch(f"repos/{repo}/issues/{num}/timeline?per_page=100" + (f"&page={page}" if page > 1 else ""))
        if not isinstance(got, list):
            raise Unanswered
        out += [ev for ev in got if isinstance(ev, dict)]
        if len(got) < 100:
            return out
    raise Unanswered


def _closes_issue(pr_issue: dict[str, Any], repo: str, num: int) -> bool:
    rx = re.compile(CLOSE_KW_TMPL.format(repo=re.escape(repo), num=num))
    return any(isinstance(t, str) and rx.search(t) for t in (pr_issue.get("body"), pr_issue.get("title")))


def _closing_prs(timeline: list[dict[str, Any]], repo: str, num: int, reopened: float) -> list[int]:
    """Merged PRs of this repo that say they close the issue, newest first; one merged before a reopening didn't fix it."""
    found: dict[int, float] = {}
    for ev in timeline:
        src = (ev.get("source") or {}).get("issue") if ev.get("event") == "cross-referenced" else None
        if not isinstance(src, dict) or not isinstance(src.get("pull_request"), dict) or not isinstance(src.get("number"), int):
            continue
        merged = parse_iso_ts(src["pull_request"].get("merged_at"))
        src_repo = str((src.get("repository") or {}).get("full_name") or repo)
        if merged and merged >= reopened and src_repo.lower() == repo.lower() and _closes_issue(src, repo, num):
            found[src["number"]] = merged
    return sorted(found, key=lambda n: -found[n])


def _find_fix(
    timeline: list[dict[str, Any]], links: dict[str, Any], issue: dict[str, Any], repo: str, num: int, fetch: FetchFn,
) -> dict[str, Any] | None:
    """The merged PR or commit that closed an issue, as record fields; None when it was closed without one."""
    last = lambda name: next((ev for ev in reversed(timeline) if ev.get("event") == name), {})  # noqa: E731
    closed, reopened = last("closed"), parse_iso_ts(last("reopened").get("created_at")) or 0.0
    by_pr = [links["pr"][1]] if "pr" in links else []
    sha = links.get("commit") or closed.get("commit_id")
    if not by_pr and isinstance(sha, str) and HEX_SHA_RE.fullmatch(sha):  # GitHub's own word, before what a PR says of itself
        return {"fix_commit": sha.lower(), "fix_pr": None, "fixed_at": parse_iso_ts(closed.get("created_at") or issue.get("closed_at"))}
    for pr_num in by_pr or _closing_prs(timeline, repo, num, reopened):
        got = _resolve_pr(repo, pr_num, fetch)
        if got["status"] == "fixed":
            return {k: got[k] for k in ("fix_commit", "fix_pr", "fixed_at")}
    return None


def _resolve_pr(repo: str, pr_num: int, fetch: FetchFn) -> dict[str, Any]:
    pr = fetch(f"repos/{repo}/pulls/{pr_num}")
    if not isinstance(pr, dict):
        raise Unanswered
    url = str(pr.get("html_url") or f"https://github.com/{repo}/pull/{pr_num}")
    title = str(pr.get("title") or "")[:240]
    if pr.get("merged") and isinstance(pr.get("merge_commit_sha"), str) and HEX_SHA_RE.fullmatch(pr["merge_commit_sha"]):
        return {
            "status": "fixed",
            "close_reason": "completed",
            "canonical_number": pr_num,
            "canonical_url": url,
            "canonical_title": title,
            "fix_commit": pr["merge_commit_sha"].lower(),
            "fix_pr": {"number": pr_num, "url": url, "title": title, "merged_at": str(pr.get("merged_at") or "")},
            "fixed_at": parse_iso_ts(pr.get("merged_at")),
        }
    if pr.get("state") == "closed":
        return {"status": "closed_unfixed", "close_reason": "not_planned", "canonical_number": pr_num, "canonical_url": url}
    return {"status": "open", "canonical_number": pr_num, "canonical_url": url, "canonical_title": title}


def _resolve_issue(repo: str, num: int, fetch: FetchFn, visited: frozenset[int] = frozenset()) -> dict[str, Any]:
    """An issue (following duplicates up to MAX_DUP_DEPTH) as open | fixed | closed_unfixed. Raises Unanswered."""
    if num in visited or len(visited) >= MAX_DUP_DEPTH:
        return {"status": "closed_unfixed", "close_reason": "duplicate"}
    issue = fetch(f"repos/{repo}/issues/{num}")
    if not isinstance(issue, dict):
        raise Unanswered
    if isinstance(issue.get("pull_request"), dict):
        return _resolve_pr(repo, num, fetch)
    here = {
        "canonical_number": num,
        "canonical_url": str(issue.get("html_url") or f"https://github.com/{repo}/issues/{num}"),
        "canonical_title": str(issue.get("title") or "")[:240],
    }
    if issue.get("state") == "open":
        return {"status": "open", **here}
    reason = str(issue.get("state_reason") or "").lower() or "completed"
    answer = fetch(f"graphql:{repo}#{num}")
    links = dict(answer or {})
    if "pr" in links and links["pr"][0].lower() != repo.lower():
        del links["pr"]  # no build of this repo holds it
    settled = "duplicate" in links if reason == "duplicate" else reason == "completed" and bool(links.keys() & {"pr", "commit"})
    timeline = [] if settled else _timeline(repo, num, fetch)
    if reason == "completed" and (fix := _find_fix(timeline, links, issue, repo, num, fetch)):
        return {"status": "fixed", "close_reason": reason, **here, **fix}
    dup = links.get("duplicate") if reason == "duplicate" else None
    dup = dup or _duplicate_target(timeline, repo, num, loose=reason == "duplicate")
    if dup and dup[0].lower() == repo.lower():
        return {"duplicate_of": dup[1], **_resolve_issue(repo, dup[1], fetch, visited | {num})}
    if reason == "duplicate" and not dup and answer is None:
        raise Unanswered  # of what? only a signed-in look may say
    return {"status": "closed_unfixed", "close_reason": "duplicate" if dup else reason, **here}


def _search_signature(repo: str, sig: str, what: str, after: int, fetch: FetchFn) -> dict[str, Any] | None:
    """The newest issue or PR (`what`) that carries an error's signature. Raises Unanswered."""
    q = urllib.parse.quote(f'"{sig}" repo:{repo} {what}', safe="")
    res = fetch(f"search/issues?q={q}&per_page=20")
    if not isinstance(res, dict) or not isinstance(res.get("items"), list):
        raise Unanswered
    hits = [it for it in res["items"] if isinstance(it, dict) and isinstance(it.get("number"), int) and it["number"] > after and sig in (it.get("body") or "")]
    return max(hits, key=lambda it: it["number"], default=None)


def _search_title(rec: dict[str, Any], store: dict[str, Any], fetch: FetchFn) -> dict[str, Any] | None:
    """The issue a pre-filled form of your own became: the same title, opened since. Raises Unanswered."""
    repo, want, hit_at = rec["repo"], rec["title"].strip().lower(), float(rec["hit_at"] or 0)
    taken = {r["issue_number"] for r in store["records"] if r is not rec and r["repo"] == repo}
    items = fetch(f"repos/{repo}/issues?state=all&sort=created&direction=desc&per_page=30")
    if not isinstance(items, list):
        raise Unanswered
    for it in items:
        if not isinstance(it, dict) or isinstance(it.get("pull_request"), dict) or not isinstance(it.get("number"), int) or it["number"] in taken:
            continue
        opened = parse_iso_ts(it.get("created_at"))
        if str(it.get("title") or "").strip().lower() == want and opened is not None and hit_at - 60 <= opened <= hit_at + FORM_EXPIRE_SECS:
            return it
    return None


def _match_pending_form(rec: dict[str, Any], store: dict[str, Any], fetch: FetchFn, now: float) -> bool:
    """Try to link a bug whose issue isn't known yet: a form you may have submitted, or an error someone else may have reported."""
    repo, sig, after = rec["repo"], rec["sig"], int(rec["after_issue"] or 0)
    expired = now - float(rec["hit_at"] or 0) > FORM_EXPIRE_SECS
    it = _search_signature(repo, sig, "is:issue", after, fetch) if sig else _search_title(rec, store, fetch)
    # an unsent form about an issue goes back to that one, below
    if not it and sig and (rec["source"] == "detected" or (expired and not after)) and (pr := _search_signature(repo, sig, "is:pr is:merged", 0, fetch)):
        # only a merged one: an open PR can still be dropped for another
        rec.update(pr_number=pr["number"], pr_url=str(pr.get("html_url") or f"https://github.com/{repo}/pull/{pr['number']}"), status="open")
        return True
    if not it and expired and after:  # the form was never sent: back to the issue there is
        it = {"number": after}
    if it:
        rec.update(issue_number=it["number"], issue_url=str(it.get("html_url") or f"https://github.com/{repo}/issues/{it['number']}"), status="open")
        return True
    if expired and sig:  # never sent, but someone else may still report the error
        rec["source"] = "detected"
    elif expired:
        rec["status"] = "unsubmitted"
    return False


def _apply_resolution(rec: dict[str, Any], res: dict[str, Any]) -> None:
    rec["status"] = res["status"]
    rec["close_reason"] = res.get("close_reason")
    rec["duplicate_of"] = res.get("duplicate_of")
    rec["canonical_number"] = res.get("canonical_number")
    rec["canonical_url"] = res.get("canonical_url")
    if res.get("canonical_title"):
        rec["canonical_title"] = res["canonical_title"]
        if not rec.get("title") or rec["title"].startswith("Issue #"):
            rec["title"] = res["canonical_title"]
    if res["status"] == "fixed":
        if rec.get("fix_commit") != res.get("fix_commit"):
            rec["in_versions"] = {}
        rec["fix_commit"] = res.get("fix_commit")
        rec["fix_pr"] = res.get("fix_pr")
        rec["fixed_at"] = res.get("fixed_at")
    else:  # open again, or closed another way: an earlier fix no longer counts
        rec["fix_commit"] = None
        rec["fix_pr"] = None
        rec["fixed_at"] = None


def _told(rec: dict[str, Any]) -> bool:
    """Whether this very fix was announced through this record: an earlier one that didn't hold doesn't count."""
    return rec["fix_commit"] in rec["announced_commits"]


def _due(rec: dict[str, Any], ts: float, ttl: float) -> bool:
    waiting = rec["status"] == "pending_form"
    if rec["status"] == "closed_unfixed" or (rec["status"] == "fixed" and _told(rec)) or (waiting and ts - float(rec["hit_at"] or 0) > FORM_EXPIRE_SECS):
        form = waiting and rec["source"] != "detected"  # looked for until GitHub has answered once, however late
        if not form and ts - float(rec["last_hit_at"] or 0) > RECHECK_FOR:
            return False
        ttl = max(ttl, RECHECK_TTL)
    elif rec["status"] == "unsubmitted":
        return False
    return ts - float(rec["checked_at"] or 0) >= ttl


def sync_records(store: dict[str, Any], *, now: float | None = None, ttl: float = SYNC_TTL, fetch: FetchFn | None = None) -> bool:
    """Ask GitHub about the records due, longest unasked first. Returns True if any record changed.

    Stops halfway through a budget: the other half is for which builds hold the fixes already known."""
    ts = time.time() if now is None else now
    due = sorted((r for r in store["records"] if _due(r, ts, ttl)), key=lambda r: float(r["checked_at"] or 0))
    if not due:
        return False
    api = fetch or make_fetcher()
    changed = False
    for rec in due:
        if isinstance(api, Fetcher) and api.spent(keep=0.5):
            break
        rec["checked_at"] = ts  # answered or not: the others get their turn before this one is asked again
        changed = True
        with contextlib.suppress(Unanswered):
            if rec["status"] == "pending_form" and not _match_pending_form(rec, store, api, ts):
                continue
            if rec.get("issue_number"):
                _apply_resolution(rec, _resolve_issue(rec["repo"], int(rec["issue_number"]), api))
            elif rec.get("pr_number"):
                _apply_resolution(rec, _resolve_pr(rec["repo"], int(rec["pr_number"]), api))
    return changed


# What a click or a report changes, and the fix all the rest is about. Two polls that learn the same don't conflict.
DECISIVE = ("issue_number", "pr_number", "hit_at", "announced_commits", "reopened_at", "reopen_dismissed_v", "fix_commit")


def _merge(fresh: dict[str, Any], before: dict[str, dict[str, Any]], mine: dict[str, dict[str, Any]]) -> tuple[bool, set[str]]:
    """Put what `mine` changed since `before` into `fresh`, except in records decided otherwise meanwhile, which it returns."""
    moved: set[str] = set()
    dirty = False
    for rec in fresh["records"]:
        old, new = before.get(rec["id"]), mine.pop(rec["id"], None)
        if old is None or new is None or any(rec[k] not in (old[k], new[k]) for k in DECISIVE):
            moved.add(rec["id"])
            continue
        changes = {k: v for k, v in new.items() if v != old[k]}
        dirty = dirty or bool(changes)
        rec.update(changes)
    added = [r for i, r in mine.items() if i not in before]
    fresh["records"] += added
    return dirty or bool(added), moved


def refresh(work: Callable[[dict[str, Any], FetchFn], Any], *, budget: float, now: float) -> tuple[Any, set[str]]:
    """Run `work` on a copy of the store with no lock held, as it asks GitHub, then save what it changed.

    Also returns the records someone else changed meanwhile (acknowledged, dismissed, filed): theirs wins, and what `work` said of
    them is out of date."""
    with state_io.file_lock(lock_path()):
        store = load_store(now)
    before = {r["id"]: copy.deepcopy(r) for r in store["records"]}
    out = work(store, make_fetcher(budget))
    with state_io.file_lock(lock_path()):
        fresh = load_store(now)
        dirty, moved = _merge(fresh, before, {r["id"]: r for r in store["records"]})
        if dirty:
            save_store(fresh)
    return out, moved


# ---- Build / commit inclusion checks

def _check_commit_in_ref(repo: str, fix_commit: str, target_ref: str, fetch: FetchFn | None = None) -> bool | None:
    """Return True if fix_commit is an ancestor of target_ref, False if not, None if indeterminate."""
    fc, tr = fix_commit.strip().lower(), target_ref.strip()
    if not fc or not tr:
        return None
    if HEX_SHA_RE.fullmatch(tr) and (fc.startswith(tr.lower()) or tr.lower().startswith(fc)):
        return True
    if (ROOT / ".git").exists() and repo.lower() == diag.REPO.lower():
        try:
            with diag.span("cmd", tool="git", sub="merge-base") as d:
                p = subprocess.run(
                    ["git", "-C", str(ROOT), "merge-base", "--is-ancestor", fc, tr],
                    capture_output=True, text=True, timeout=5,
                )
                d["rc"] = p.returncode
            if p.returncode == 0:
                return True
            if p.returncode == 1:
                return False
        except (OSError, subprocess.SubprocessError):
            pass
    api = fetch or make_fetcher()
    cmp_res = api(f"repos/{repo}/compare/{urllib.parse.quote(fc, safe='')}...{urllib.parse.quote(tr, safe='')}")
    if isinstance(cmp_res, dict) and isinstance(cmp_res.get("status"), str):
        status = cmp_res["status"]
        if status in ("ahead", "identical"):
            return True
        if status in ("behind", "diverged"):
            return False
    return None


def _record_in_ref(rec: dict[str, Any], target_ref: str | None, fetch: FetchFn | None) -> tuple[bool | None, bool]:
    """Cached ancestor check on rec['in_versions']. Returns (included, or None when nobody can say; cache_mutated)."""
    fix_commit = rec.get("fix_commit")
    if not isinstance(fix_commit, str) or not fix_commit or not target_ref:
        return None, False
    inv = rec.setdefault("in_versions", {})
    if target_ref in inv:
        return bool(inv[target_ref]), False
    got = _check_commit_in_ref(rec["repo"], fix_commit, target_ref, fetch=fetch)
    if got is None:
        return None, False
    inv[target_ref] = got
    return got, True


def _hit_despite(rec: dict[str, Any], fetch: FetchFn) -> tuple[bool, bool]:
    """Whether the bug was hit on a build that had the fix, or after the fix on one nobody can place. Returns (it was, cache_mutated)."""
    had, mut = _record_in_ref(rec, version_to_ref(rec["last_hit_v"] or rec["hit_v"]), fetch)
    return had is True or (had is None and float(rec["last_hit_at"] or 0) > float(rec["fixed_at"] or 0)), mut


# ---- Announcement builders

def _canonical_key(rec: dict[str, Any]) -> tuple[str, str]:
    repo = str(rec.get("repo") or diag.REPO).lower()
    if rec.get("canonical_number"):
        return repo, f"issue:{rec['canonical_number']}"
    if rec.get("issue_number"):
        return repo, f"issue:{rec['issue_number']}"
    if rec.get("pr_number"):
        return repo, f"pr:{rec['pr_number']}"
    return repo, str(rec.get("fix_commit") or rec["id"])


def _fix_key(rec: dict[str, Any], commit: str | None) -> tuple[tuple[str, str], str | None]:
    return _canonical_key(rec), commit


def _unannounced(store: dict[str, Any]) -> list[dict[str, Any]]:
    """Fixed records whose fix nobody was told about, through this record or another that led to the same issue."""
    told = {_fix_key(r, sha) for r in store["records"] for sha in r["announced_commits"]}
    return [r for r in store["records"] if r["status"] == "fixed" and r["fix_commit"] and _fix_key(r, r["fix_commit"]) not in told]


def _mark_announced(rec: dict[str, Any], ts: float, version: str | None, via: str, *commits: str) -> None:
    rec.update(announced_at=ts, announced_in=version or diag.version(), announced_via=via, announced_commits=sorted({*rec["announced_commits"], *commits}))


def _notice_item(rec: dict[str, Any], record_ids: list[str]) -> dict[str, Any]:
    num = rec.get("canonical_number") or rec.get("issue_number") or rec.get("pr_number")
    url = rec.get("canonical_url") or rec.get("issue_url") or rec.get("pr_url") or ""
    pr = rec.get("fix_pr") if isinstance(rec.get("fix_pr"), dict) else None
    title = rec.get("title") or rec.get("canonical_title") or (f"Issue #{num}" if num else "Fixed issue")
    return {
        "id": rec["id"],
        "record_ids": record_ids,
        "title": title,
        "issue_number": num,
        "issue_url": url,
        "pr_number": pr.get("number") if pr else None,
        "pr_url": pr.get("url") if pr else None,
        "duplicate_of": rec.get("duplicate_of"),
    }


def split_token(token: str) -> tuple[str, str]:
    """One of a notice's `record_ids`, `<record>@<the fix's commit>`, as (record, commit)."""
    rec_id, _, sha = token.partition("@")
    return rec_id, sha


def _dedupe_notices(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group matching fixed records by canonical issue/PR so each fix is announced once."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in records:
        groups.setdefault(_canonical_key(r), []).append(r)
    return [_notice_item(rs[0], [f"{x['id']}@{x['fix_commit']}" for x in rs]) for rs in groups.values()]


def fixes_for_update(
    store: dict[str, Any],
    *,
    target_version: str | None,
    target_commit: str | None = None,
    target_build: int | None = None,
    current_version: str | None = None,
    now: float | None = None,
    fetch: FetchFn | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fixed bugs included in the offered update (and not already installed or announced)."""
    ts = time.time() if now is None else now
    api = fetch or make_fetcher()
    changed = sync_records(store, now=ts, ttl=UPDATE_SYNC_TTL, fetch=api)
    t_ref = version_to_ref(target_version, target_commit)
    if not t_ref:
        return [], changed
    c_ref = current_ref(current_version)
    matched: list[dict[str, Any]] = []
    for rec in _unannounced(store):
        in_target, mut = _record_in_ref(rec, t_ref, api)
        changed = changed or mut
        if not in_target:
            continue
        if c_ref:
            in_cur, mut2 = _record_in_ref(rec, c_ref, api)
            changed = changed or mut2
            if in_cur:
                continue
        despite, mut3 = _hit_despite(rec, api)
        changed = changed or mut3
        if despite:
            continue
        if target_version and not rec.get("fixed_in_version"):
            rec["fixed_in_version"] = target_version
            if isinstance(target_build, int) and target_build > 0:
                rec["fixed_in_build"] = target_build
            changed = True
        matched.append(rec)
    return _dedupe_notices(matched), changed


def installed_fixes(
    store: dict[str, Any],
    *,
    current_version: str | None = None,
    now: float | None = None,
    fetch: FetchFn | None = None,
    sync: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    """Fixed bugs already present in the running build that have not been announced yet."""
    ts = time.time() if now is None else now
    api = fetch or make_fetcher()
    changed = sync_records(store, now=ts, ttl=SYNC_TTL, fetch=api) if sync else False
    c_ref = current_ref(current_version)
    if not c_ref:
        return [], changed
    matched: list[dict[str, Any]] = []
    for rec in _unannounced(store):
        in_cur, mut = _record_in_ref(rec, c_ref, api)
        changed = changed or mut
        if not in_cur:
            continue
        despite, mut2 = _hit_despite(rec, api)
        changed = changed or mut2
        if despite:
            continue
        matched.append(rec)
    return _dedupe_notices(matched), changed


def ack_fixes(
    store: dict[str, Any],
    ids: list[str],
    *,
    version: str | None = None,
    via: str = "installed",
    now: float | None = None,
) -> int:
    """Mark the fixes a notice named (its `record_ids`), and any duplicate-chain siblings, as announced once.

    An acknowledgment can come days late: it is for the commit that was shown, not for a fix found since."""
    ts = time.time() if now is None else now
    by_id = {r["id"]: r for r in store["records"]}
    shown: dict[tuple[str, str], set[str]] = {}  # two hosts can have named different fixes of one bug
    for x in ids:
        rec_id, sha = split_token(str(x))
        r = by_id.get(rec_id)
        if r and (sha := sha or r["fix_commit"]):
            shown.setdefault(_canonical_key(r), set()).add(sha)
    count = 0
    for rec in store["records"]:
        news = shown.get(_canonical_key(rec), set()).difference(rec["announced_commits"])
        if not news:
            continue
        _mark_announced(rec, ts, version, via if via in ("update_prompt", "installed") else "installed", *news)
        count += 1
    if count:
        diag.event("bug_notice", op="ack_fixes", via=via, outcome="ok", count=count)
    return count


# ---- Recurrence on a fixed build & reopen flow

def render_reopen_comment(rec: dict[str, Any], group: dict[str, Any]) -> dict[str, Any]:
    """Build the exact, privacy-safe public comment for reopening a fixed bug that recurred."""
    e = group["e"]
    page = e["kind"] == "js_error"
    err = {
        "comp": e.get("comp"),
        "kind": e["kind"],
        "err": e.get("err") or e.get("name"),
        "msg_class": e.get("msg_class"),
        "where": [group["at"][1]] if page else e.get("where"),
        "count": group["count"],
    }
    d: dict[str, Any] = {
        "version": e.get("v"),
        "fix_commit": (rec.get("fix_commit") or "")[:12] or None,
        "error": {k: v for k, v in err.items() if v is not None},
    }
    if not page:
        env = {"os": platform.system(), "os_release": platform.release(), "python": platform.python_version()}
        d["env"] = {k: v for k, v in env.items() if diag.token(v)}
    d = {k: v for k, v in d.items() if v is not None}
    comment = (
        "This error happened again on a build that includes the fix. "
        "This note holds only its type, its place in the code and version numbers: no messages, names or logs.\n\n"
        f"```json\n{json.dumps(d, indent=1)}\n```\n\nError signature: `{group['id']}`\n"
    )
    num = rec.get("canonical_number") or rec.get("issue_number")
    url = rec.get("canonical_url") or rec.get("issue_url") or ""
    return {
        "id": group["id"],
        "upto": group["last"],
        "issue_number": num,
        "issue_url": url,
        "repo": rec["repo"],
        "title": rec.get("title") or rec.get("canonical_title") or f"Issue #{num}",
        "err": err["err"],
        "where": group["at"][1],
        "count": group["count"],
        "version": str(e.get("v")),
        "comment": comment,
    }


def recurrence_floor(rec: dict[str, Any]) -> float:
    """An error after this is the bug again, not the one that was reported and fixed."""
    return max(float(rec.get("hit_at") or 0), float(rec.get("fixed_at") or 0))


def find_reopen_candidate(
    store: dict[str, Any],
    recent_groups: dict[str, dict[str, Any]],
    *,
    now: float | None = None,
    fetch: FetchFn | None = None,
) -> tuple[dict[str, Any] | None, set[str], bool]:
    """Return (top_reopen_candidate, suppressed_sigs, store_changed).

    A group's `v` is the version its last error happened on (a page error itself carries only the app's build number).
    suppressed_sigs has every tracked error whose issue already covers it, fixed or reopened from here: error_reports must not
    offer it as new, or file it by itself. A fix that didn't hold counts as announced, so nobody is told it's fixed.
    """
    ts = time.time() if now is None else now
    api = fetch or make_fetcher()
    suppressed: set[str] = set()
    cands: list[tuple[float, dict[str, Any]]] = []
    changed = False
    hit_gate: Callable[[str], Any] | None = None
    with contextlib.suppress(Exception):
        hit_gate = diag.gate()

    for rec in store["records"]:
        sig = rec.get("sig")
        if sig and rec["status"] == "open" and rec["reopened_at"]:
            suppressed.add(sig)
        if not sig or rec["status"] != "fixed" or not rec["fix_commit"] or sig not in recent_groups:
            continue
        g = recent_groups[sig]
        if float(g["last"]) <= recurrence_floor(rec):
            continue
        if rec["issue_number"]:
            suppressed.add(sig)
        ev_v = str(g["e"].get("v"))
        in_build, mut = _record_in_ref(rec, version_to_ref(g.get("v") or ev_v), api)
        changed = changed or mut
        if not in_build:
            continue
        if not _told(rec):
            _mark_announced(rec, ts, ev_v, "recurred", rec["fix_commit"])
            changed = True
        if not rec["issue_number"] or rec["reopen_dismissed_v"] == ev_v:  # a merged PR can't be reopened: it's reported anew
            continue
        item = render_reopen_comment(rec, g)
        if hit_gate and hit_gate(item["comment"]):
            continue
        cands.append((float(g["last"]), item))

    cands.sort(key=lambda pair: -pair[0])
    return (cands[0][1] if cands else None), suppressed, changed


def reopen_issue(
    store: dict[str, Any],
    sig: str,
    group: dict[str, Any] | None,
    *,
    shown: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Reopen the canonical issue for a fixed bug that recurred, posting only the exact previewed comment."""
    ts = time.time() if now is None else now
    rec = find_record(store, sig=sig)
    if not rec or rec.get("status") != "fixed":
        return {"ok": False, "reason": "This bug is no longer marked fixed."}
    num = rec.get("canonical_number") or rec.get("issue_number")
    url = rec.get("canonical_url") or rec.get("issue_url") or ""
    if not num:
        return {"ok": False, "reason": "No linked GitHub issue to reopen."}
    if not group:
        return {"ok": False, "reason": "This error is no longer in the diagnostic trail."}
    rendered = render_reopen_comment(rec, group)
    comment = rendered["comment"]
    if shown != comment:
        return {"ok": False, "reason": "The comment text changed before posting. Review it again."}
    try:
        hit = diag.gate()
    except Exception:  # noqa: BLE001 - fail closed when privacy gate cannot load
        return {"ok": False, "blocked": True, "reason": "The privacy check couldn't load."}
    if hit(comment):
        return {"ok": False, "blocked": True, "reason": "The privacy check found something private in the comment."}

    gh = diag.find_gh()
    if not _gh_signed_in(gh) or not gh:
        return {"ok": True, "reopened": False, "form": True, "url": url, "issue_number": num, "comment": comment}

    # The comment first, and once: `gh issue reopen --comment` posts it even when the reopening is then refused.
    c = diag.gh_run(gh, "issue", "comment", str(num), "--repo", rec["repo"], "--body-file", "-", text=comment)
    if c.returncode:
        return {"ok": False, "reason": c.stderr.strip()[-300:] or "gh issue comment failed"}
    done = False
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        done = diag.gh_run(gh, "issue", "reopen", str(num), "--repo", rec["repo"]).returncode == 0
    if done:
        key = _canonical_key(rec)
        for r in [r for r in store["records"] if _canonical_key(r) == key]:
            linked, hit_v = {k: r[k] for k in ("canonical_number", "canonical_url", "canonical_title", "duplicate_of")}, r["hit_v"]
            _unlink(r, "open", ts)
            r.update(linked, hit_v=hit_v, close_reason="reopened", reopened_at=ts, checked_at=ts)
    else:
        rec.update(reopened_at=ts, reopen_dismissed_v=rendered["version"])
    diag.event("bug_notice", op="reopen", outcome="ok" if done else "commented")
    return {"ok": True, "reopened": done, "commented": not done, "url": url, "issue_number": num}


def reopen_skip(store: dict[str, Any], sig: str, version: str | None = None) -> dict[str, Any]:
    """Dismiss a reopen prompt: `version` is the one the error happened on, so the same error on a later version asks again."""
    rec = find_record(store, sig=sig)
    if rec:
        rec["reopen_dismissed_v"] = version or diag.version()
    return {"ok": True}
