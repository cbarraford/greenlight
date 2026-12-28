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
- Announce each fix at most once (deduplicated across duplicate chains).
- If a tracked fixed bug recurs on a build that contains its fix commit, prepare an exact,
  privacy-checked reopen comment and post nothing without explicit user confirmation.
"""
from __future__ import annotations

import calendar
import contextlib
import hashlib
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
FORM_EXPIRE_SECS = 7 * 86400
MAX_DUP_DEPTH = 5
GH_API = "https://api.github.com"

GH_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/(\d+)\Z")
HEX_SHA_RE = re.compile(r"[0-9a-f]{7,40}\Z", re.I)
SEMVER_RE = re.compile(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
MAIN_VER_RE = re.compile(r"main-\d+-([0-9a-f]{7,40})\Z", re.I)
DUP_STRICT_RE = re.compile(
    r"(?im)^\s*duplicate\s+of\s+(?:#|https://github\.com/[^/\s]+/[^/\s]+/issues/)(\d+)\b"
)
DUP_ANY_RE = re.compile(
    r"(?i)\bduplicate\s+of\s+(?:#|https://github\.com/[^/\s]+/[^/\s]+/issues/)(\d+)\b"
)
CLOSE_KW_TMPL = r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+(?:#|https://github\.com/{repo}/issues/){num}\b"

FetchFn = Callable[[str], Any]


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
    if version is not None:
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
    """Load the local bug-records store, migrating legacy bug-reports.json URLs on first sight."""
    ts = time.time() if now is None else now
    raw = state_io.read_json(records_path(), None)
    recs: list[dict[str, Any]] = []
    if isinstance(raw, dict) and isinstance(raw.get("records"), list):
        recs = [norm for item in raw["records"] if (norm := _normalize_record(item, ts)) is not None]
    store: dict[str, Any] = {"format": RECORDS_FORMAT, "records": recs}
    if _migrate_legacy_reports(store, ts):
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
        recs = sorted(recs, key=lambda r: (r.get("announced_at") is None, float(r.get("last_hit_at") or 0)))[-MAX_RECORDS:]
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
    rec = find_record(store, sig=sig, repo=rec_repo, issue_number=issue_num, pr_number=pr_num)
    if rec is None:
        rec = _default_record(_make_record_id(rec_repo, title, sig, issue_num, pr_num, ts), ts)
        store["records"].append(rec)
    else:
        rec["hit_count"] = int(rec.get("hit_count") or 1) + 1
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
    rec["last_hit_at"] = max(float(rec.get("last_hit_at") or 0), ts)
    if rec.get("status") == "pending_form" and (issue_num or pr_num):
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
    hit_v: str | None = None,
    now: float | None = None,
    err: str | None = None,
    where: str | None = None,
    comp: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Record a report opened in GitHub's pre-filled issue form so polling can link it once submitted."""
    ts = time.time() if now is None else now
    rec_repo = repo or diag.REPO
    clean_title = (title or "").strip()[:240]
    rec = find_record(store, sig=sig) if sig else None
    if rec is None:
        key = sig or ("form:" + hashlib.sha256(f"{rec_repo}:{clean_title}:{int(ts)}".encode()).hexdigest()[:12])
        rec = _default_record(key, ts)
        store["records"].append(rec)
    rec.update(
        sig=sig or rec.get("sig"),
        source="detected_form" if sig else "manual_form",
        repo=rec_repo,
        title=clean_title or rec.get("title") or "",
        hit_v=rec.get("hit_v") or hit_v,
        last_hit_v=hit_v or rec.get("last_hit_v"),
        last_hit_at=ts,
        status="pending_form" if not rec.get("issue_number") else rec["status"],
    )
    if err:
        rec["err"] = err
    if where:
        rec["where"] = where
    if comp:
        rec["comp"] = comp
    if kind:
        rec["kind"] = kind
    return rec


# ---- GitHub API helpers (gh CLI when signed in, public REST API fallback)

def _gh_signed_in(gh: str | None) -> bool:
    if not gh:
        return False
    try:
        return diag.gh_run(gh, "auth", "status", "--hostname", "github.com", timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def make_fetcher() -> FetchFn:
    """Return a GitHub JSON API fetcher using `gh api` when authenticated, else stdlib urllib."""
    gh = diag.find_gh()
    use_gh = _gh_signed_in(gh)

    def fetch(endpoint: str) -> Any:
        ep = endpoint.lstrip("/")
        if use_gh and gh:
            try:
                p = diag.gh_run(gh, "api", ep, timeout=15)
                if p.returncode == 0 and p.stdout.strip():
                    return json.loads(p.stdout)
                return None
            except (OSError, subprocess.SubprocessError, ValueError):
                return None
        req = urllib.request.Request(  # noqa: S310 - fixed https://api.github.com host
            f"{GH_API}/{ep}",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "Greenlight"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - fixed https://api.github.com host
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            pass
        return None

    return fetch


# ---- Issue / PR / Duplicate / Commit tracking

def _parse_duplicate_target(issue: dict[str, Any], timeline: list[dict[str, Any]], own_num: int) -> int | None:
    """Return the canonical issue number if this issue was closed as a duplicate, else None."""
    state_reason = str(issue.get("state_reason") or "").lower()
    for ev in reversed(timeline):
        if ev.get("event") == "marked_as_duplicate":
            for key in ("canonical_issue", "subject", "duplicate"):
                sub = ev.get(key)
                if isinstance(sub, dict) and isinstance(sub.get("number"), int) and sub["number"] != own_num:
                    return int(sub["number"])
    rx = DUP_ANY_RE if state_reason == "duplicate" else DUP_STRICT_RE
    for ev in reversed(timeline):
        if ev.get("event") != "commented":
            continue
        body = ev.get("body")
        if isinstance(body, str) and (m := rx.search(body)):
            target = int(m.group(1))
            if target != own_num:
                return target
    return None


def _pr_closes_issue(pr_issue: dict[str, Any], repo: str, num: int) -> bool:
    body = pr_issue.get("body")
    if not isinstance(body, str) or not body:
        return False
    rx = re.compile(CLOSE_KW_TMPL.format(repo=re.escape(repo), num=num))
    return bool(rx.search(body))


def _timeline_merged_prs(timeline: list[dict[str, Any]], repo: str, num: int, closed_ts: float | None) -> list[tuple[int, int]]:
    """Candidate merged PR numbers from timeline events, ranked (priority, pr_number) highest first."""
    cands: dict[int, int] = {}
    for ev in timeline:
        if ev.get("event") not in ("cross-referenced", "connected"):
            continue
        src = (ev.get("source") or {}).get("issue") if isinstance(ev.get("source"), dict) else None
        if not isinstance(src, dict) or not isinstance(src.get("pull_request"), dict):
            continue
        pr_meta = src["pull_request"]
        merged_at = pr_meta.get("merged_at")
        pr_num = src.get("number")
        if not merged_at or not isinstance(pr_num, int):
            continue
        src_repo = ((src.get("repository") or {}).get("full_name") or "").lower()
        if src_repo and src_repo != repo.lower():
            continue
        score = 0
        if ev.get("event") == "connected" or _pr_closes_issue(src, repo, num):
            score += 4
        m_ts = parse_iso_ts(merged_at)
        if closed_ts and m_ts and abs(closed_ts - m_ts) <= 300:
            score += 2
        if score > cands.get(pr_num, 0):
            cands[pr_num] = score
    return sorted(((sc, n) for n, sc in cands.items() if sc > 0), reverse=True)


def _find_fix_in_timeline(
    timeline: list[dict[str, Any]],
    repo: str,
    num: int,
    fetch: FetchFn,
) -> tuple[str | None, dict[str, Any] | None, float | None]:
    """Locate the merged PR or closing commit for a closed issue, or (None, None, None) if closed unfixed."""
    closed_ev = next((ev for ev in reversed(timeline) if ev.get("event") == "closed"), None)
    closed_ts = parse_iso_ts(closed_ev.get("created_at")) if isinstance(closed_ev, dict) else None
    close_sha = closed_ev.get("commit_id") if isinstance(closed_ev, dict) else None

    for _score, pr_num in _timeline_merged_prs(timeline, repo, num, closed_ts):
        pr = fetch(f"repos/{repo}/pulls/{pr_num}")
        if not isinstance(pr, dict) or not pr.get("merged"):
            continue
        sha = pr.get("merge_commit_sha")
        if isinstance(sha, str) and HEX_SHA_RE.fullmatch(sha):
            fix_pr = {
                "number": int(pr_num),
                "url": str(pr.get("html_url") or f"https://github.com/{repo}/pull/{pr_num}"),
                "title": str(pr.get("title") or "")[:200],
                "merged_at": str(pr.get("merged_at") or ""),
            }
            return sha.lower(), fix_pr, parse_iso_ts(pr.get("merged_at")) or closed_ts

    if isinstance(close_sha, str) and HEX_SHA_RE.fullmatch(close_sha):
        return close_sha.lower(), None, closed_ts
    return None, None, None


def _resolve_pr(repo: str, pr_num: int, fetch: FetchFn) -> dict[str, Any] | None:
    pr = fetch(f"repos/{repo}/pulls/{pr_num}")
    if not isinstance(pr, dict):
        return None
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


def _resolve_issue(
    repo: str,
    num: int,
    fetch: FetchFn,
    visited: set[int] | None = None,
) -> dict[str, Any] | None:
    """Resolve an issue (following duplicate chains up to MAX_DUP_DEPTH) to open | fixed | closed_unfixed."""
    seen = set(visited or ())
    if num in seen or len(seen) >= MAX_DUP_DEPTH:
        return {"status": "closed_unfixed", "close_reason": "duplicate"}
    seen.add(num)
    issue = fetch(f"repos/{repo}/issues/{num}")
    if not isinstance(issue, dict):
        return None
    if isinstance(issue.get("pull_request"), dict):
        return _resolve_pr(repo, num, fetch)
    url = str(issue.get("html_url") or f"https://github.com/{repo}/issues/{num}")
    title = str(issue.get("title") or "")[:240]
    if issue.get("state") == "open":
        return {"status": "open", "canonical_number": num, "canonical_url": url, "canonical_title": title}
    timeline = fetch(f"repos/{repo}/issues/{num}/timeline?per_page=100")
    if not isinstance(timeline, list):
        return None
    dup_num = _parse_duplicate_target(issue, timeline, num)
    if dup_num is not None:
        target = _resolve_issue(repo, dup_num, fetch, seen)
        if target is None:
            return None
        target.setdefault("duplicate_of", dup_num)
        return target
    reason = str(issue.get("state_reason") or "").lower() or None
    if reason in ("not_planned", "duplicate"):
        return {"status": "closed_unfixed", "close_reason": reason, "canonical_number": num, "canonical_url": url}
    fix_commit, fix_pr, fixed_at = _find_fix_in_timeline(timeline, repo, num, fetch)
    if not fix_commit:
        return {"status": "closed_unfixed", "close_reason": reason or "completed", "canonical_number": num, "canonical_url": url}
    return {
        "status": "fixed",
        "close_reason": "completed",
        "canonical_number": num,
        "canonical_url": url,
        "canonical_title": title,
        "fix_commit": fix_commit,
        "fix_pr": fix_pr,
        "fixed_at": fixed_at,
    }


def _match_pending_form(rec: dict[str, Any], store: dict[str, Any], fetch: FetchFn, now: float) -> bool:
    """Try to link a pre-filled form submission to its created GitHub issue."""
    repo = rec["repo"]
    sig = rec.get("sig")
    taken = {r.get("issue_number") for r in store["records"] if r is not rec and r.get("repo") == repo and r.get("issue_number")}
    hit_at = float(rec.get("hit_at") or 0)
    if sig:
        q = urllib.parse.quote(f'"{sig}" repo:{repo} is:issue', safe="")
        res = fetch(f"search/issues?q={q}&per_page=5")
        items = res.get("items") if isinstance(res, dict) else None
        if isinstance(items, list):
            for it in items:
                num = it.get("number")
                if isinstance(num, int) and sig in (it.get("body") or ""):
                    rec["issue_number"] = num
                    rec["issue_url"] = str(it.get("html_url") or f"https://github.com/{repo}/issues/{num}")
                    rec["status"] = "open"
                    return True
    elif rec.get("title"):
        items = fetch(f"repos/{repo}/issues?state=all&sort=created&direction=desc&per_page=30")
        if isinstance(items, list):
            want = rec["title"].strip().lower()
            for it in items:
                if not isinstance(it, dict) or isinstance(it.get("pull_request"), dict):
                    continue
                num = it.get("number")
                c_ts = parse_iso_ts(it.get("created_at"))
                if (isinstance(num, int) and num not in taken
                        and str(it.get("title") or "").strip().lower() == want
                        and c_ts is not None and hit_at - 60 <= c_ts <= hit_at + FORM_EXPIRE_SECS):
                    rec["issue_number"] = num
                    rec["issue_url"] = str(it.get("html_url") or f"https://github.com/{repo}/issues/{num}")
                    rec["status"] = "open"
                    return True
    if now - hit_at > FORM_EXPIRE_SECS:
        rec["status"] = "unsubmitted"
    return False


def _apply_resolution(rec: dict[str, Any], res: dict[str, Any], now: float) -> None:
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
    elif res["status"] == "open":
        rec["fix_commit"] = None
        rec["fix_pr"] = None
        rec["fixed_at"] = None
    rec["checked_at"] = now


def sync_records(store: dict[str, Any], *, now: float | None = None, ttl: float = SYNC_TTL, fetch: FetchFn | None = None) -> bool:
    """Refresh open and pending_form records from GitHub. Returns True if any record changed."""
    ts = time.time() if now is None else now
    due = [
        r for r in store["records"]
        if r.get("status") in ("open", "pending_form") and (ts - float(r.get("checked_at") or 0)) >= ttl
    ]
    if not due:
        return False
    api = fetch or make_fetcher()
    changed = False
    for rec in due:
        if rec["status"] == "pending_form":
            matched = _match_pending_form(rec, store, api, ts)
            rec["checked_at"] = ts
            changed = True
            if not matched:
                continue
        res: dict[str, Any] | None = None
        if rec.get("issue_number"):
            res = _resolve_issue(rec["repo"], int(rec["issue_number"]), api)
        elif rec.get("pr_number"):
            res = _resolve_pr(rec["repo"], int(rec["pr_number"]), api)
        if res is not None:
            _apply_resolution(rec, res, ts)
            changed = True
    return changed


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
            p = subprocess.run(
                ["git", "-C", str(ROOT), "merge-base", "--is-ancestor", fc, tr],
                capture_output=True, text=True, timeout=5,
            )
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


def commit_in_ref(repo: str, fix_commit: str, target_ref: str | None, fetch: FetchFn | None = None) -> bool:
    """Conservative bool: True only when fix_commit is proven included in target_ref."""
    if not fix_commit or not target_ref:
        return False
    return _check_commit_in_ref(repo, fix_commit, target_ref, fetch=fetch) is True


def _record_in_ref(rec: dict[str, Any], target_ref: str | None, fetch: FetchFn | None) -> tuple[bool, bool]:
    """Cached ancestor check on rec['in_versions']. Returns (included, cache_mutated)."""
    fix_commit = rec.get("fix_commit")
    if not isinstance(fix_commit, str) or not fix_commit or not target_ref:
        return False, False
    inv = rec.setdefault("in_versions", {})
    if target_ref in inv:
        return bool(inv[target_ref]), False
    got = _check_commit_in_ref(rec["repo"], fix_commit, target_ref, fetch=fetch)
    if got is None:
        return False, False
    inv[target_ref] = got
    return got, True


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


def _dedupe_notices(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group matching fixed records by canonical issue/PR so each fix is announced once."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in records:
        groups.setdefault(_canonical_key(r), []).append(r)
    return [_notice_item(rs[0], [x["id"] for x in rs]) for rs in groups.values()]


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
    for rec in store["records"]:
        if rec.get("status") != "fixed" or rec.get("announced_at") is not None or not rec.get("fix_commit"):
            continue
        in_target, mut = _record_in_ref(rec, t_ref, api)
        changed = changed or mut
        if not in_target:
            continue
        if c_ref:
            in_cur, mut2 = _record_in_ref(rec, c_ref, api)
            changed = changed or mut2
            if in_cur:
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
    for rec in store["records"]:
        if rec.get("status") != "fixed" or rec.get("announced_at") is not None or not rec.get("fix_commit"):
            continue
        in_cur, mut = _record_in_ref(rec, c_ref, api)
        changed = changed or mut
        if not in_cur:
            continue
        hit_ref = version_to_ref(rec.get("hit_v"))
        if hit_ref and hit_ref == c_ref:
            continue
        if hit_ref:
            in_hit, mut2 = _record_in_ref(rec, hit_ref, api)
            changed = changed or mut2
            if in_hit:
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
    """Mark the given fix record IDs (and any duplicate-chain siblings) as announced once."""
    ts = time.time() if now is None else now
    wanted = {str(x) for x in ids if isinstance(x, str) and x}
    if not wanted:
        return 0
    canon_keys = {_canonical_key(r) for r in store["records"] if r.get("id") in wanted}
    count = 0
    for rec in store["records"]:
        if rec.get("announced_at") is not None:
            continue
        if rec.get("id") in wanted or _canonical_key(rec) in canon_keys:
            rec["announced_at"] = ts
            rec["announced_in"] = version or diag.version()
            rec["announced_via"] = via if via in ("update_prompt", "installed") else "installed"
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
        "version": e.get("v") or diag.version(),
        "comment": comment,
    }


def find_reopen_candidate(
    store: dict[str, Any],
    recent_groups: dict[str, dict[str, Any]],
    *,
    current_version: str | None = None,
    fetch: FetchFn | None = None,
) -> tuple[dict[str, Any] | None, set[str], bool]:
    """Return (top_reopen_candidate, suppressed_sigs, store_changed).

    suppressed_sigs contains every signature that belongs to a fixed bug recurring on a fixed build
    (whether offered to reopen or already dismissed for this version), so error_reports never files
    a duplicate issue or auto-files it.
    """
    api = fetch or make_fetcher()
    suppressed: set[str] = set()
    cands: list[tuple[float, dict[str, Any]]] = []
    changed = False
    cur_fallback = current_ref(current_version)
    hit_gate: Callable[[str], Any] | None = None
    with contextlib.suppress(Exception):
        hit_gate = diag.gate()

    for rec in store["records"]:
        sig = rec.get("sig")
        if not sig or rec.get("status") != "fixed" or not rec.get("fix_commit"):
            continue
        num = rec.get("canonical_number") or rec.get("issue_number")
        if not num or sig not in recent_groups:
            continue
        g = recent_groups[sig]
        floor_ts = max(float(rec.get("hit_at") or 0), float(rec.get("fixed_at") or 0), float(rec.get("reopened_at") or 0))
        if float(g["last"]) <= floor_ts:
            continue
        ev_v = str(g["e"].get("v") or current_version or diag.version())
        ref = version_to_ref(ev_v) or cur_fallback
        in_build, mut = _record_in_ref(rec, ref, api)
        changed = changed or mut
        if not in_build:
            continue
        suppressed.add(sig)
        if rec.get("reopen_dismissed_v") == ev_v:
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
    if isinstance(shown, str) and shown and shown != comment:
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

    repo = rec["repo"]
    p = diag.gh_run(gh, "issue", "reopen", str(num), "--repo", repo, "--comment", comment)
    if p.returncode == 0:
        rec.update(
            status="open", close_reason="reopened", reopened_at=ts,
            fix_commit=None, fix_pr=None, fixed_at=None,
            announced_at=None, announced_in=None, announced_via=None,
            reopen_dismissed_v=None, checked_at=ts, in_versions={},
        )
        diag.event("bug_notice", op="reopen", outcome="ok")
        return {"ok": True, "reopened": True, "url": url, "issue_number": num}

    err_txt = p.stderr.strip()[-300:]
    if re.search(r"\b403\b|forbidden|permission|must have|cannot reopen", err_txt, re.I):
        c = diag.gh_run(gh, "issue", "comment", str(num), "--repo", repo, "--body-file", "-", text=comment)
        if c.returncode == 0:
            rec["reopened_at"] = ts
            rec["reopen_dismissed_v"] = rendered["version"]
            diag.event("bug_notice", op="reopen", outcome="commented")
            return {"ok": True, "reopened": False, "commented": True, "url": url, "issue_number": num}
        return {"ok": False, "reason": c.stderr.strip()[-300:] or "gh issue comment failed"}
    return {"ok": False, "reason": err_txt or "gh issue reopen failed"}


def reopen_skip(store: dict[str, Any], sig: str, version: str | None = None) -> dict[str, Any]:
    """Dismiss a reopen prompt for the current version."""
    rec = find_record(store, sig=sig)
    if rec:
        rec["reopen_dismissed_v"] = version or diag.version()
    return {"ok": True}
