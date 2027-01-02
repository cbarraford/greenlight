#!/usr/bin/env python3
"""Declarative validity predicates (`valid_while`) and fast invalidation for self-clearing pings.

A ping may carry a `valid_while` dict in its decision record describing the conditions under which it
still needs attention (workspace head SHA, MR state, unresolved threads, trust prompt, automation name,
or untrusted playbook digest). Scans, microticks, and local hooks evaluate these predicates uniformly
and fail open on stale forge data, inconclusive MR lookups, or race windows.
"""
from __future__ import annotations

import collections
import contextlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Collection
from pathlib import Path
from typing import Any, TypeGuard

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
from gl_core import forge as _forge  # noqa: E402

THREAD_KINDS = frozenset({"threads", "mr-threads", "review-threads"})
ASKING_KINDS = frozenset({"trust", "trust-prompt", "agent-waiting", "asking"})
CI_RETRY_KINDS = frozenset({"agent-waiting", "agent-stuck", "asking"})
_FAST_HEAD_EXEMPT_PREFIXES = ("@trust:", "@undo:", "@drift:")
_FAST_HEAD_EXEMPT_SUFFIXES = (":verifier", ":dirty-ahead")
CI_RUN_ACTIVE_TTL = 30
CI_RUN_CACHE_TTL = 120
CI_RUN_RESOLVED_TTL = 3600
_VALID_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_GH_RERUN_RE = re.compile(r"\bgh\s+run\s+rerun\b([^\n;|&`\"')]+)", re.I)
_GLAB_RETRY_RE = re.compile(r"\bglab\s+ci\s+retry\b([^\n;|&`\"')]+)", re.I)
_LEAD_IN = (
    r"(?:(?:please\s+)?(?:(?:should|can|may|shall)\s+(?:i|we)|(?:do\s+you\s+)?want\s+(?:me|us)\s+to|"
    r"would\s+you\s+like(?:\s+(?:me|us))?\s+to|(?:is\s+it\s+)?ok(?:ay)?\s+(?:for\s+(?:me|us)\s+)?to|"
    r"permission\s+to))"
)
_CLI_PREFIX_RE = re.compile(
    rf"^(?:{_LEAD_IN}\s+|please\s+)?"
    r"(?:allow|approve|confirm|run|running|execute|executing|retry|retrying|rerun|re-run)"
    r"(?:\s+(?:running|executing|this\s+command|the\s+command|command))?$",
    re.I,
)
_CLI_TAIL_OK_RE = re.compile(r"^(?:(?:now|again|please)\s*)*[.!?]*$", re.I)
_WAITING_PREFIX_RE = re.compile(r"^agent\s+is\s+waiting\s+on\s+you:\s*", re.I)
_ASKED_HEADER_RE = re.compile(
    r"^[^:\n]{1,80}:\s+an\s+agent\s+here\s+asked\s+you\s+this,\s+and\s+its\s+session\s+ended\s+before\s+you\s+answered:\s*$",
    re.I,
)
_PR_URL_ONLY_RE = re.compile(
    r"^https?://[^/\s]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+/(?:pull|(?:-/)?merge_requests)/\d+/?$",
    re.I,
)
_ANY_CI_REF_RE = re.compile(
    r"\b(?:gh\s+run\s+rerun|glab\s+ci\s+retry)\b[^\n;|&`\"'?)!]{0,120}"
    r"|https?://[^/\s]+/[^\s]+/(?:actions/runs|(?:-/)?(?:jobs|pipelines))/\d+"
    r"|\b(?:run|job|pipeline)\s*(?:#|id\s*)?[`'\"]?\d{5,}[`'\"]?\b",
    re.I,
)
_PROSE_PREFIX_RE = re.compile(
    rf"^(?:{_LEAD_IN}(?:\s+(?:allow|approve|confirm|please)(?:\s+(?:me|us)\s+to)?)?"
    r"|(?:please\s+)?(?:allow|approve|confirm|please)(?:\s+(?:me|us)\s+to)?)$",
    re.I,
)
_URL_PREFIX_RE = re.compile(
    rf"^(?:{_LEAD_IN}\s+|please\s+)?"
    r"(?:(?:allow|approve|confirm|please)\s+(?:(?:me|us)\s+to\s+)?)?"
    r"(?:re-?run(?:ning)?|retr(?:y|ying)|re-?trigger(?:ing)?)"
    r"(?:\s+(?:the|this|that|failed|flaky|only|all|jobs?|in|on|for|of|run|pipeline))*$",
    re.I,
)
_PAREN_NOTE_RE = re.compile(
    r"\(\s*(?:(?:(?:from|for|on|at)\s+)?(?:commit|sha)\s+[0-9a-f]{6,40}"
    r"|(?:on\s+)?branch\s+[A-Za-z0-9_./-]+"
    r"|(?:pr\s*#\d+|mr\s*!\d+)"
    r"|(?:only\s+)?(?:failed|flaky)(?:\s+jobs?)?)\s*\)",
    re.I,
)
_HISTORICAL_PREFIX_RE = re.compile(
    r"^(?:the\s+)?(?:earlier|previous|prior|old|original|last)\s+"
    r"(?:command|run|job|pipeline|attempt|retry|rerun)\s+was\s+",
    re.I,
)
_HISTORICAL_REF_RE = re.compile(r"^(?:(?:run|job|pipeline)\s*)?#?\d{5,}$", re.I)
_PROSE_TAIL_OK_RE = re.compile(
    r"^(?:\s*(?:--failed|failed(?:\s+jobs?)?|(?:from|for)\s+commit\s+[0-9a-f]{6,40}|now|again|please))*\s*[.!?]*$",
    re.I,
)
_GH_URL_RE = re.compile(
    r"https?://([^/\s]+)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/(\d+)(?:/job/(\d+))?",
    re.I,
)
_GL_URL_RE = re.compile(
    r"https?://([^/\s]+)/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)/-/(jobs|pipelines)/(\d+)",
    re.I,
)
_RETRY_RUN_RE = re.compile(
    r"\b(?:re-?run(?:ning)?|retr(?:y|ying)|re-?trigger(?:ing)?)\b"
    r"(?:\s+(?:the|this|that|failed|flaky|only|all|jobs?|in|on|for|of))*\s+"
    r"(?P<kind>(?:github\s+actions?\s+|workflow\s+|actions?\s+|ci\s+|gitlab\s+)?(?:run|job|pipeline))"
    r"\s*(?:#|id\s*)?[`'\"]?(?P<id>\d{5,})[`'\"]?\b",
    re.I,
)
_RUN_THEN_RETRY_RE = re.compile(
    r"\b(?P<kind>(?:github\s+actions?\s+|workflow\s+|actions?\s+|ci\s+|gitlab\s+)(?:run|job|pipeline))"
    r"\s*(?:#|id\s*)?[`'\"]?(?P<id>\d{5,})[`'\"]?\b"
    r"\s+(?:(?:has|is|was)\s+)?(?:failed|failing|errored|timed\s+out|cancell?ed|is\s+red)(?:\s+again)?"
    r"\s*[-—–:,;]\s*"
    r"(?:(?:should|can|may|shall)\s+(?:i|we)\s+|(?:do\s+you\s+)?want\s+(?:me|us)\s+to\s+|please\s+|ok(?:ay)?\s+to\s+)?"
    r"(?:re-?run|retry|re-?trigger)"
    r"(?:\s+(?:it|that|this|the\s+(?:run|job|pipeline)|failed(?:\s+jobs?)?))?",
    re.I,
)
_GH_RESOLVED_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_GH_ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
_GL_RESOLVED_STATUSES = frozenset({"success", "skipped"})
_GL_ACTIVE_STATUSES = frozenset({"running", "pending", "created", "preparing", "waiting_for_resource", "scheduled"})
_CI_CACHE_LOCK = threading.Lock()


def is_num(v: Any) -> TypeGuard[int | float]:
    return isinstance(v, int | float) and not isinstance(v, bool)


def ping_kind_token(kind: Any) -> str:
    """Return a privacy-safe `ping_kind` token for `diag.event()` (clamping custom kinds to 'custom')."""
    s = str(kind or "").strip().lower()
    if not s:
        return "other"
    return s if s in diag.KNOWN_KINDS else "custom"


def effective_ping_ts(rec: dict[str, Any] | None) -> float:
    if not isinstance(rec, dict):
        return 0.0
    ts = float(rec["ts"]) if is_num(rec.get("ts")) else 0.0
    last_ts = float(rec["last_ts"]) if is_num(rec.get("last_ts")) else 0.0
    return max(ts, last_ts)


def _same_sha(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    short, full = (a, b) if len(a) < len(b) else (b, a)
    return len(short) >= 7 and full.startswith(short)


def _local_ahead_count(path: str, local_sha: str, remote_sha: str) -> int | None:
    """Commits in `local_sha` not in `remote_sha`, or None when git cannot compare them."""
    if not path or not local_sha or not remote_sha or not os.path.isdir(path):
        return None
    try:
        res = subprocess.run(
            ["git", "-C", path, "rev-list", "--left-right", "--count", f"{remote_sha}...{local_sha}"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if res.returncode != 0:
            return None
        parts = res.stdout.strip().split()
        return int(parts[1]) if len(parts) == 2 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def local_lags_remote(path: str, local_sha: str, remote_sha: str) -> bool:
    """True only when git proves `local_sha` has zero commits ahead of `remote_sha` (strictly behind).

    Fails open (`False`) when `path` is inaccessible, git fails/times out, or `remote_sha` is unfetched.
    """
    if not local_sha or not remote_sha or _same_sha(local_sha, remote_sha):
        return False
    ahead = _local_ahead_count(path, local_sha, remote_sha)
    return ahead == 0


def _valid_repo(repo: str) -> str:
    s = repo.strip().rstrip("/")
    return s if _VALID_REPO_RE.fullmatch(s) else ""


def _url_host(url: str) -> str:
    if not isinstance(url, str):
        return ""
    m = re.match(r"^https?://([^/\s]+)", url.strip(), re.I)
    return _forge.clean_host(m[1]) if m else ""


def _default_host(forge: str) -> str:
    return "github.com" if forge == "github" else "gitlab.com" if forge == "gitlab" else ""


def _split_repo_spec(raw: str, *, is_github: bool) -> tuple[str, str]:
    """Return `(host, repo)` from a `-R`/`--repo` value, supporting host-qualified forms."""
    s = raw.strip().rstrip("/")
    has_scheme = bool(re.match(r"^https?://", s, re.I))
    rest = re.sub(r"^https?://", "", s, flags=re.I) if has_scheme else s
    if rest.count("/") >= 2:
        first, _, tail = rest.partition("/")
        cand = _forge.clean_host(first)
        if cand and (is_github or has_scheme or cand in ("gitlab.com", "localhost") or ":" in cand or cand.startswith("[")):
            return cand, _valid_repo(tail)
    return "", _valid_repo(rest)


def _apply_cli_flag(
    flag: str,
    val: str,
    *,
    allow_job_flag: bool,
    state: dict[str, str],
) -> bool:
    if flag in ("-R", "--repo"):
        rh, repo = _split_repo_spec(val, is_github=allow_job_flag)
        if not repo or (state["repo"] and state["repo"].lower() != repo.lower()):
            return False
        if rh and state["host"] and state["host"].lower() != rh.lower():
            return False
        state["repo"] = repo
        state["host"] = state["host"] or rh
        return True
    if flag == "--hostname":
        if not (host := _forge.clean_host(val)) or (state["host"] and state["host"].lower() != host.lower()):
            return False
        state["host"] = host
        return True
    if val.isdigit():
        if state["job_id"] and state["job_id"] != val:
            return False
        state["job_id"] = val
        return True
    return False


def _parse_cli_retry_args(args: str, *, allow_job_flag: bool) -> tuple[str, str, str, str] | None:
    """Return `(host, repo, bare_id, flag_job_id)` from `gh run rerun` / `glab ci retry` trailing arguments."""
    toks = [t.strip(",:?.") for t in args.split() if t.strip(",:?.")]
    state = {"host": "", "repo": "", "bare_id": "", "job_id": ""}
    value_flags = {"-R", "--repo", "--hostname", *({"-j", "--job"} if allow_job_flag else ())}
    bool_flags = {"--failed", "--debug", "-d"} if allow_job_flag else set()
    i = 0
    while i < len(toks):
        tok = toks[i]
        flag, eq, eq_val = tok.partition("=")
        if eq and flag in value_flags:
            if not _apply_cli_flag(flag, eq_val, allow_job_flag=allow_job_flag, state=state):
                return None
            i += 1
        elif tok in value_flags and i + 1 < len(toks):
            if not _apply_cli_flag(tok, toks[i + 1], allow_job_flag=allow_job_flag, state=state):
                return None
            i += 2
        elif tok in bool_flags:
            i += 1
        elif not tok.startswith("-") and tok.isdigit() and len(tok) >= 4:
            if state["bare_id"] and state["bare_id"] != tok:
                return None
            state["bare_id"] = tok
            i += 1
        else:
            return None
    return state["host"], state["repo"], state["bare_id"], state["job_id"]


def _parse_gh_rerun(args: str) -> dict[str, str] | None:
    parsed = _parse_cli_retry_args(args, allow_job_flag=True)
    if parsed is None:
        return None
    host, run_repo, run_id, job_id = parsed
    if (not run_id and not job_id) or (run_id and job_id):
        return None
    out: dict[str, str] = {"forge": "github"}
    if host:
        out["host"] = host
    if run_repo:
        out["repo"] = run_repo
    if job_id:
        out["job_id"] = job_id
    elif run_id:
        out["run_id"] = run_id
    return out


def _parse_glab_retry(args: str) -> dict[str, str] | None:
    parsed = _parse_cli_retry_args(args, allow_job_flag=False)
    if parsed is None:
        return None
    host, repo, job_id, _ = parsed
    if not job_id:
        return None
    out: dict[str, str] = {"forge": "gitlab", "job_id": job_id}
    if host:
        out["host"] = host
    if repo:
        out["repo"] = repo
    return out


def _known_ws_labels(row: dict[str, Any] | None, rec: dict[str, Any] | None) -> frozenset[str]:
    names: set[str] = set()
    if isinstance(row, dict):
        for k in ("name", "card"):
            if isinstance(v := row.get(k), str) and v.strip():
                names.add(v.strip().lower())
    if isinstance(rec, dict):
        if isinstance(v := rec.get("workspace"), str) and v.strip():
            names.add(v.strip().lower())
    return frozenset(names)


def _strip_label_prefix(prefix: str, *, ws_labels: Collection[str] = ()) -> str:
    s = prefix.strip()
    if ws_labels and ":" in s:
        head, _, rest = s.partition(":")
        if head.strip().lower() in ws_labels:
            s = rest.lstrip()
    s = _WAITING_PREFIX_RE.sub("", s, count=1)
    return s.strip("`'\"( ")


def _is_benign_tail(tail: str) -> bool:
    t = tail.lstrip("`'\" ").strip()
    while m := _PAREN_NOTE_RE.match(t):
        t = t[m.end():].strip()
    return bool(_PROSE_TAIL_OK_RE.fullmatch(t))


def _cli_match_in_sentence(
    sent: str,
    pattern: re.Pattern[str],
    parser: Any,
    *,
    ws_labels: Collection[str] = (),
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for m in pattern.finditer(sent):
        tail = sent[m.end():].lstrip("`'\" )")
        if not _CLI_TAIL_OK_RE.fullmatch(tail):
            continue
        prefix = _strip_label_prefix(sent[:m.start()], ws_labels=ws_labels)
        if prefix and not _CLI_PREFIX_RE.fullmatch(prefix):
            continue
        if parsed := parser(m[1]):
            out.append(parsed)
    return out


def _parse_url_ci_retry_sentence(sent: str, *, ws_labels: Collection[str] = ()) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for pat, is_gh in ((_GH_URL_RE, True), (_GL_URL_RE, False)):
        matches = list(pat.finditer(sent))
        if len(matches) != 1:
            if len(matches) > 1:
                return []
            continue
        m = matches[0]
        prefix = _strip_label_prefix(sent[:m.start()], ws_labels=ws_labels)
        if not prefix or not _URL_PREFIX_RE.fullmatch(prefix) or not _is_benign_tail(sent[m.end():]):
            continue
        host = _forge.clean_host(m[1])
        if not host:
            continue
        if is_gh:
            item: dict[str, str] = {"forge": "github", "host": host, "run_id": m[3]}
            if repo := _valid_repo(m[2]):
                item["repo"] = repo
            if m[4]:
                item["job_id"] = m[4]
        else:
            key = "pipeline_id" if m[3].lower() == "pipelines" else "job_id"
            item = {"forge": "gitlab", "host": host, key: m[4]}
            if repo := _valid_repo(m[2]):
                item["repo"] = repo
        out.append(item)
    return out


def _parse_prose_ci_retry_sentence(sent: str, *, ws_labels: Collection[str] = ()) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for pat, run_first in ((_RETRY_RUN_RE, False), (_RUN_THEN_RETRY_RE, True)):
        for m in pat.finditer(sent):
            prefix = _strip_label_prefix(sent[:m.start()], ws_labels=ws_labels)
            if run_first:
                if prefix and prefix.lower() not in ("the", "this", "that"):
                    continue
            elif prefix and not _PROSE_PREFIX_RE.fullmatch(prefix):
                continue
            if not _is_benign_tail(sent[m.end():]):
                continue
            kind_low = m.group("kind").lower()
            cid = m.group("id")
            forge = ""
            if any(w in kind_low for w in ("github", "action", "workflow")):
                forge = "github"
            elif "gitlab" in kind_low:
                forge = "gitlab"
            if kind_low.endswith("pipeline"):
                id_key = "pipeline_id"
                forge = forge or "gitlab"
            elif kind_low.endswith("job"):
                id_key = "job_id"
            else:
                id_key = "run_id"
            item: dict[str, str] = {id_key: cid}
            if forge:
                item["forge"] = forge
            out.append(item)
    return out


def _ci_target_identity(target: dict[str, str]) -> tuple[str, str, str]:
    return (
        target.get("run_id") or "",
        target.get("job_id") or "",
        target.get("pipeline_id") or "",
    )


def _merge_ci_targets(targets: list[dict[str, str]]) -> dict[str, str] | None:
    """Return a single unambiguous CI retry target, or None if empty or conflicting."""
    by_id: dict[tuple[str, str, str], dict[str, str]] = {}
    for t in targets:
        ident = _ci_target_identity(t)
        prev = by_id.get(ident)
        if prev is None:
            by_id[ident] = dict(t)
            continue
        for k in ("forge", "host", "repo"):
            if t.get(k) and prev.get(k) and t[k].lower() != prev[k].lower():
                return None
            if t.get(k) and not prev.get(k):
                prev[k] = t[k]
    return next(iter(by_id.values())) if len(by_id) == 1 else None


def _is_historical_note(sent: str) -> bool:
    if sent.endswith("?"):
        return False
    m = _HISTORICAL_PREFIX_RE.match(sent)
    if not m:
        return False
    rest = sent[m.end():].rstrip(".").strip().strip("`'\"")
    if not rest:
        return False
    if _GH_URL_RE.fullmatch(rest) or _GL_URL_RE.fullmatch(rest) or _HISTORICAL_REF_RE.fullmatch(rest):
        return True
    low = rest.lower()
    if low.startswith("gh run rerun "):
        return _parse_gh_rerun(rest[len("gh run rerun "):]) is not None
    if low.startswith("glab ci retry "):
        return _parse_glab_retry(rest[len("glab ci retry "):]) is not None
    return False


def _parse_text_ci_retry(text: str, *, ws_labels: Collection[str] = ()) -> dict[str, str] | None:
    if not text:
        return None
    body = "\n".join(ln for ln in text.splitlines() if not re.match(r"^\s*Options:\s*", ln, re.I))
    found: list[dict[str, str]] = []
    for raw_sent in re.split(r"\n+|(?<=[.!?])\s+", body):
        sent = raw_sent.strip()
        if not sent:
            continue
        if _ASKED_HEADER_RE.fullmatch(sent) or _PR_URL_ONLY_RE.fullmatch(sent) or _is_historical_note(sent):
            continue
        sent_targets: list[dict[str, str]] = []
        sent_targets.extend(_cli_match_in_sentence(sent, _GH_RERUN_RE, _parse_gh_rerun, ws_labels=ws_labels))
        sent_targets.extend(_cli_match_in_sentence(sent, _GLAB_RETRY_RE, _parse_glab_retry, ws_labels=ws_labels))
        sent_targets.extend(_parse_url_ci_retry_sentence(sent, ws_labels=ws_labels))
        sent_targets.extend(_parse_prose_ci_retry_sentence(sent, ws_labels=ws_labels))
        if not sent_targets or _merge_ci_targets(sent_targets) is None:
            return None
        found.extend(sent_targets)
    if not found:
        return None
    return _merge_ci_targets(found)


def _normalize_ci_target(
    raw: dict[str, Any] | None,
    *,
    row: dict[str, Any] | None = None,
    rec: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    run_id = str(raw.get("run_id") or "")
    job_id = str(raw.get("job_id") or "")
    pipeline_id = str(raw.get("pipeline_id") or "")
    if not ((run_id and run_id.isdigit()) or (job_id and job_id.isdigit()) or (pipeline_id and pipeline_id.isdigit())):
        return None
    row_d = row if isinstance(row, dict) else {}
    rec_d = rec if isinstance(rec, dict) else {}
    raw_mr = row_d.get("mr")
    row_mr: dict[str, Any] = raw_mr if isinstance(raw_mr, dict) else {}
    forge_raw = raw.get("forge") or row_d.get("forge") or row_mr.get("forge") or rec_d.get("forge") or ""
    forge = str(forge_raw).strip().lower() if isinstance(forge_raw, str) else ""
    repo_raw = raw.get("repo") or row_d.get("project") or rec_d.get("repo") or ""
    repo = _valid_repo(repo_raw) if isinstance(repo_raw, str) else ""
    host = ""
    if "host" in raw and raw.get("host"):
        host = _forge.clean_host(raw.get("host"))
        if not host:
            return None
    elif not raw.get("repo") or (isinstance(row_d.get("project"), str) and repo.lower() == row_d["project"].lower()):
        cand_host = _url_host(str(row_mr.get("web_url") or row_mr.get("pipeline_url") or ""))
        if cand_host and not ((forge == "gitlab" and cand_host == "github.com") or (forge == "github" and cand_host == "gitlab.com")):
            host = cand_host
    out: dict[str, str] = {}
    if forge in ("github", "gitlab"):
        out["forge"] = forge
    if host:
        out["host"] = host
    if repo:
        out["repo"] = repo
    if run_id.isdigit():
        out["run_id"] = run_id
    if job_id.isdigit():
        out["job_id"] = job_id
    if pipeline_id.isdigit():
        out["pipeline_id"] = pipeline_id
    return out


def extract_ci_retry(
    text: str = "",
    *,
    row: dict[str, Any] | None = None,
    rec: dict[str, Any] | None = None,
    include_row_text: bool = True,
) -> dict[str, str] | None:
    """Extract a specific CI run/job/pipeline retry target from question text, prompt cmd, or record."""
    candidates: list[str] = []
    if isinstance(text, str) and text:
        candidates.append(text)
    if include_row_text and isinstance(row, dict):
        ag = row.get("agent")
        if isinstance(ag, dict):
            asking = ag.get("asking")
            if isinstance(asking, dict):
                candidates.extend(val for f in ("cmd", "text") if isinstance(val := asking.get(f), str) and val)
        nxt = row.get("next")
        if isinstance(nxt, dict) and isinstance(nxt.get("action"), str) and nxt["action"]:
            candidates.append(nxt["action"])
    if isinstance(rec, dict):
        candidates.extend(val for f in ("raw", "question") if isinstance(val := rec.get(f), str) and val)
    ws_labels = _known_ws_labels(row, rec)
    for cand in candidates:
        if parsed := _parse_text_ci_retry(cand, ws_labels=ws_labels):
            return _normalize_ci_target(parsed, row=row, rec=rec)
        if _ANY_CI_REF_RE.search(cand):
            return None
    return None


def build_for_row(
    row: dict[str, Any] | None,
    *,
    kind: str | None = None,
    include_asking: bool | None = None,
    text: str = "",
) -> dict[str, Any]:
    """Capture a compact, kind-scoped `valid_while` snapshot for a workspace row."""
    if not isinstance(row, dict):
        return {}
    pred: dict[str, Any] = {}
    if row.get("id"):
        pred["ws_id"] = str(row["id"])
    if row.get("name"):
        pred["ws_name"] = str(row["name"])
    raw_nxt = row.get("next")
    nxt: dict[str, Any] = raw_nxt if isinstance(raw_nxt, dict) else {}
    if nxt.get("owner"):
        pred["owner"] = str(nxt["owner"])
    if nxt.get("step"):
        pred["step"] = str(nxt["step"])
    raw_mr = row.get("mr")
    mr: dict[str, Any] = raw_mr if isinstance(raw_mr, dict) else {}
    if mr.get("iid") is not None:
        pred["mr_iid"] = mr["iid"]
    if mr.get("state"):
        pred["mr_state"] = str(mr["state"]).lower()
    if isinstance(mr.get("sha"), str) and mr["sha"]:
        pred["head_sha"] = mr["sha"]
    ws_path = row["path"] if isinstance(row.get("path"), str) else ""
    if ws_path:
        if local_sha := local_head_sha(ws_path):
            pred["local_head_sha"] = local_sha
    kind_s = str(kind or "").strip().lower()
    if kind_s == "agent-waiting":
        pred["kind"] = "agent-waiting"
        if (pred.get("head_sha") and pred.get("local_head_sha")
                and local_lags_remote(ws_path, str(pred["local_head_sha"]), str(pred["head_sha"]))):
            # Never stamp a mismatched lagging pair as valid at the newer remote PR head.
            pred["head_sha"] = pred["local_head_sha"]
    step_s = str(nxt.get("step") or "").strip().lower()
    want_threads = (kind_s or step_s) in THREAD_KINDS
    if want_threads and mr.get("threads_fingerprint"):
        pred["threads_fingerprint"] = str(mr["threads_fingerprint"])
        threads_val = mr.get("threads")
        pred["threads_count"] = int(threads_val) if is_num(threads_val) and (isinstance(threads_val, int) or math.isfinite(threads_val)) else 0
    want_asking = include_asking if include_asking is not None else (kind_s in ASKING_KINDS)
    raw_ag = row.get("agent")
    ag: dict[str, Any] = raw_ag if isinstance(raw_ag, dict) else {}
    raw_asking = ag.get("asking")
    asking: dict[str, Any] = raw_asking if isinstance(raw_asking, dict) else {}
    if want_asking and isinstance(asking.get("kind"), str) and asking["kind"]:
        pred["asking_kind"] = asking["kind"]
    want_ci_retry = kind_s in CI_RETRY_KINDS or (not kind_s and bool(include_asking))
    if want_ci_retry and (ci_target := extract_ci_retry(text, row=row)):
        pred["ci_run"] = ci_target
    return pred


def row_uncertain(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    nxt = row.get("next") or {}
    return bool(row.get("_stale_forge") or row.get("_mr_inconclusive") or nxt.get("step") == "error")


def _automation_succeeded_after(name: str, since: float) -> bool:
    runs = diag.home() / "auto" / "runs.jsonl"
    if not runs.exists():
        return False
    try:
        with open(runs, encoding="utf-8", errors="replace") as fh:
            tail = collections.deque(fh, maxlen=200)
    except OSError:
        return False
    for line in reversed(tail):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("name") != name:
            continue
        ts = rec.get("ts")
        if not is_num(ts) or float(ts) <= since:
            break
        status = rec.get("status")
        if status == "skipped":
            continue
        return status == "ok"
    return False


def _automation_inactive(name: str) -> tuple[str, str]:
    path = diag.home() / "automations.json"
    if not path.exists():
        return "", ""
    try:
        autos = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(autos, dict):
        return "", ""
    if name not in autos:
        return f"automation {name} removed", "auto_removed"
    entry = autos[name]
    if isinstance(entry, dict) and not diag.automation_on(entry):
        return f"automation {name} disabled", "auto_disabled"
    return "", ""


def _playbook_resolved(repo: str, sha: str) -> str:
    try:
        import trust  # noqa: PLC0415
        snap, is_trusted = trust.trusted(repo)
        if is_trusted:
            return "playbook approved"
        if snap and snap.get("sha") and sha and snap["sha"] != sha:
            return "playbook changed"
    except Exception as e:  # noqa: BLE001 - fail open on trust lookup errors
        diag.event("ping_validity", op="playbook", err=type(e).__name__)
        return ""
    return ""


def _playbook_rejection_moved(repo: str, rejected: dict[str, str]) -> str:
    """Why a ping about files that can't load is over: they load, the repo is gone, or the next scan asks about what's left."""
    try:
        import trust  # noqa: PLC0415
        now = trust.snapshot(repo)["rejected"]
        if now != rejected:
            return "playbook files changed" if now else "playbook files load"
    except Exception as e:  # noqa: BLE001 - fail open, as _playbook_resolved
        diag.event("ping_validity", op="playbook", err=type(e).__name__)
    return ""


def _failed_job_refs(job: dict[str, Any]) -> tuple[str, str]:
    """Return `(run_id, job_id)` for a normalized `mr['failed_jobs']` entry."""
    jid = str(job["id"]) if job.get("id") is not None else ""
    url = str(job.get("url") or "")
    if m := re.search(r"/actions/runs/(\d+)(?:/job/(\d+))?", url):
        return m[1], m[2] or jid
    if not jid and (m := re.search(r"/-/jobs/(\d+)", url)):
        return "", m[1]
    return "", jid


def _ci_target_in_failed_jobs(target: dict[str, str], mr: dict[str, Any], *, target_host: str = "") -> bool:
    for job in mr.get("failed_jobs") or ():
        if not isinstance(job, dict):
            continue
        jh = _url_host(str(job.get("url") or ""))
        if target_host and jh and jh != target_host:
            continue
        j_run, j_job = _failed_job_refs(job)
        if target.get("job_id") and j_job == target["job_id"]:
            return True
        if target.get("run_id") and not target.get("job_id") and j_run == target["run_id"]:
            return True
    if target.get("pipeline_id"):
        purl = str(mr.get("pipeline_url") or "").rstrip("/")
        ph = _url_host(purl)
        if (not target_host or not ph or ph == target_host) and purl.endswith(f"/{target['pipeline_id']}"):
            if str(mr.get("pipeline") or "").lower() in ("failed", "canceled", "cancelled"):
                return True
    return False


def _ci_target_proved_green_by_mr(target: dict[str, str], mr: dict[str, Any], *, target_host: str = "") -> tuple[str, str]:
    """Short-circuit only when the MR payload proves the exact cited pipeline ID succeeded on the same host."""
    if str(mr.get("pipeline") or "").lower() != "success" or mr.get("failed_jobs"):
        return "", ""
    if pid := target.get("pipeline_id"):
        purl = str(mr.get("pipeline_url") or "").rstrip("/")
        ph = _url_host(purl)
        if (not target_host or not ph or ph == target_host) and purl.endswith(f"/{pid}"):
            return f"CI pipeline {pid} succeeded", "ci_ok"
    return "", ""


def _ci_cache_path() -> Path:
    return diag.home() / "ci_run_cache.json"


def _load_ci_cache(now: float) -> dict[str, dict[str, Any]]:
    p = _ci_cache_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, dict) or not is_num(v.get("ts")):
            continue
        if v.get("why"):
            ttl = CI_RUN_RESOLVED_TTL if v.get("terminal") else CI_RUN_ACTIVE_TTL
        else:
            ttl = CI_RUN_CACHE_TTL
        if now - float(v["ts"]) < ttl:
            out[k] = v
    return out


def _save_ci_cache(cache: dict[str, dict[str, Any]]) -> None:
    p = _ci_cache_path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_name(f"ci_run_cache.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _host_flags(forge: str, host: str) -> list[str]:
    default_h = _default_host(forge)
    if host and host != default_h:
        return ["--hostname", host]
    env_vars = ("GH_HOST",) if forge == "github" else ("GITLAB_HOST", "GITLAB_URI", "GL_HOST")
    for var in env_vars:
        if (val := _forge.clean_host(os.environ.get(var, ""))) and val != default_h:
            return ["--hostname", default_h]
    return []


def _resolved_ci_host(target: dict[str, str], forge: str, repo: str) -> str:
    """Resolve and verify the forge host for `target`, or return '' when unsupported/invalid."""
    import greenlight  # noqa: PLC0415
    default_h = _default_host(forge)
    if raw_host := target.get("host"):
        host = _forge.clean_host(raw_host)
        if not host:
            return ""
    else:
        host = (greenlight.gitlab_host(repo) if forge == "gitlab" else greenlight.forge_host(repo)) or default_h
    if host != default_h and greenlight.forge_for_host(host) != forge:
        return ""
    return host


def _ci_target_query(target: dict[str, str]) -> tuple[str, str, str, str, list[str]] | None:
    forge = target.get("forge") or ""
    repo = _valid_repo(target.get("repo") or "")
    if not forge or not repo:
        return None
    host = _resolved_ci_host(target, forge, repo)
    if not host:
        return None
    hflags = _host_flags(forge, host)
    if forge == "github":
        if jid := target.get("job_id"):
            if jid.isdigit():
                return f"github:{host}:{repo}:job:{jid}", host, "job", jid, ["gh", "api", *hflags, f"repos/{repo}/actions/jobs/{jid}"]
        if rid := target.get("run_id"):
            if rid.isdigit():
                return f"github:{host}:{repo}:run:{rid}", host, "run", rid, ["gh", "api", *hflags, f"repos/{repo}/actions/runs/{rid}"]
    elif forge == "gitlab":
        enc = urllib.parse.quote(repo, safe="")
        if jid := target.get("job_id"):
            if jid.isdigit():
                return f"gitlab:{host}:{repo}:job:{jid}", host, "job", jid, ["glab", "api", *hflags, f"projects/{enc}/jobs/{jid}"]
        if pid := target.get("pipeline_id"):
            if pid.isdigit():
                return f"gitlab:{host}:{repo}:pipeline:{pid}", host, "pipeline", pid, ["glab", "api", *hflags, f"projects/{enc}/pipelines/{pid}"]
    return None


def _interpret_ci_api(forge: str, kind_label: str, cid: str, data: dict[str, Any]) -> tuple[str, str, bool]:
    status = str(data.get("status") or "").strip().lower()
    if forge == "github":
        conclusion = str(data.get("conclusion") or "").strip().lower()
        if status == "completed" and conclusion in _GH_RESOLVED_CONCLUSIONS:
            return f"CI {kind_label} {cid} completed ({conclusion})", "ci_ok", True
        if status in _GH_ACTIVE_STATUSES:
            return f"CI {kind_label} {cid} is {status}", "ci_ok", False
        return "", "", False
    if status in _GL_RESOLVED_STATUSES:
        return f"CI {kind_label} {cid} completed ({status})", "ci_ok", True
    if status in _GL_ACTIVE_STATUSES:
        return f"CI {kind_label} {cid} is {status}", "ci_ok", False
    return "", "", False


def _fetch_ci_run_state(target: dict[str, str], *, now: float | None = None) -> tuple[str, str]:
    spec = _ci_target_query(target)
    if spec is None:
        return "", ""
    cache_key, host, kind_label, cid, cmd = spec
    now_ts = time.time() if now is None else now
    with _CI_CACHE_LOCK:
        cache = _load_ci_cache(now_ts)
        if cached := cache.get(cache_key):
            return str(cached.get("why") or ""), str(cached.get("token") or "")
    try:
        from _gl import forge_limit  # noqa: PLC0415
        import greenlight  # noqa: PLC0415
        if target["forge"] == "github" and forge_limit.held(host, now_ts):
            return "", ""
        raw = greenlight.run(cmd, timeout=15, tries=1)
        data = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
        why, token, terminal = _interpret_ci_api(target["forge"], kind_label, cid, data) if isinstance(data, dict) else ("", "", False)
    except Exception as e:  # noqa: BLE001 - fail open on forge lookup errors
        diag.event("ping_validity", op="ci_run", err=type(e).__name__)
        why, token, terminal = "", "", False
    with _CI_CACHE_LOCK:
        cache = _load_ci_cache(now_ts)
        cache[cache_key] = {"ts": now_ts, "why": why, "token": token, "terminal": terminal}
        _save_ci_cache(cache)
    return why, token


def _row_ci_host(row: dict[str, Any] | None, forge: str) -> str:
    if isinstance(row, dict):
        raw_mr = row.get("mr")
        mr: dict[str, Any] = raw_mr if isinstance(raw_mr, dict) else {}
        if h := _url_host(str(mr.get("web_url") or mr.get("pipeline_url") or "")):
            return h
        if proj := str(row.get("project") or ""):
            import greenlight  # noqa: PLC0415
            if h := (greenlight.gitlab_host(proj) if forge == "gitlab" else greenlight.forge_host(proj)):
                return h
    return _default_host(forge)


def _evaluate_ci_run(
    target: dict[str, str],
    row: dict[str, Any] | None,
) -> tuple[str, str]:
    forge = target.get("forge") or ""
    mr = (row.get("mr") or {}) if isinstance(row, dict) and isinstance(row.get("mr"), dict) else {}
    row_repo = str(row.get("project") or "") if isinstance(row, dict) and isinstance(row.get("project"), str) else ""
    same_repo = not target.get("repo") or not row_repo or target["repo"].lower() == row_repo.lower()
    row_host = _row_ci_host(row, forge)
    target_host = _forge.clean_host(target.get("host") or "") or (row_host if same_repo else _default_host(forge))
    default_h = _default_host(forge)
    if target_host and default_h and target_host != default_h:
        import greenlight  # noqa: PLC0415
        if greenlight.forge_for_host(target_host) != forge:
            return "", ""
    same_host = bool(target_host and row_host and target_host == row_host)
    if mr and same_repo and same_host:
        if _ci_target_in_failed_jobs(target, mr, target_host=target_host):
            return "", ""
        if why := _ci_target_proved_green_by_mr(target, mr, target_host=target_host):
            if why[0]:
                return why
    return _fetch_ci_run_state(target)


def _ci_retry_eligible(pred: dict[str, Any], rec: dict[str, Any] | None) -> bool:
    kind_s = str((rec or {}).get("kind") or pred.get("kind") or "").strip().lower()
    if kind_s:
        return kind_s in CI_RETRY_KINDS
    if isinstance(pred.get("ci_run"), dict):
        return True
    key = str((rec or {}).get("key") or "")
    return key.startswith("@stuck:")


def _ci_retry_target(
    pred: dict[str, Any],
    rec: dict[str, Any] | None,
    row: dict[str, Any] | None,
    *,
    text: str = "",
    include_row_text: bool = False,
) -> dict[str, str] | None:
    if not include_row_text and not _ci_retry_eligible(pred, rec):
        return None
    if isinstance(pred.get("ci_run"), dict):
        if norm := _normalize_ci_target(pred["ci_run"], row=row, rec=rec):
            return norm
    return extract_ci_retry(text, row=row, rec=rec, include_row_text=include_row_text)


def ci_target_key(
    pred: dict[str, Any] | None,
    rec: dict[str, Any] | None,
) -> tuple[str, ...] | None:
    """Canonical CI retry target tuple for binding decision dedupe to the current run/job/pipeline."""
    pred_d = pred or {}
    if not _ci_retry_eligible(pred_d, rec):
        return None
    if target := _ci_retry_target(pred_d, rec, None, include_row_text=False):
        forge = (target.get("forge") or "").lower()
        host = (target.get("host") or _default_host(forge)).lower()
        repo = (target.get("repo") or "").lower()
        return (
            "ci",
            forge,
            host,
            repo,
            target.get("run_id") or "",
            target.get("job_id") or "",
            target.get("pipeline_id") or "",
        )
    if isinstance(rec, dict):
        text = "\n".join(val for f in ("raw", "question") if isinstance(val := rec.get(f), str) and val)
        if _ANY_CI_REF_RE.search(text) and (ids := sorted(set(re.findall(r"\b\d{4,}\b", text)))):
            refs = sorted({" ".join(m.group(0).lower().split()) for m in _ANY_CI_REF_RE.finditer(text)})
            return ("ci_refs", *refs, *ids)
    return None


def _agent_waiting_lag_reason(pred: dict[str, Any], row: dict[str, Any], kind_s: str) -> tuple[str, str]:
    if kind_s != "agent-waiting":
        return "", ""
    raw_mr = row.get("mr")
    mr: dict[str, Any] = raw_mr if isinstance(raw_mr, dict) else {}
    remote_sha = str(mr.get("sha") or pred.get("head_sha") or "")
    ws_path = row["path"] if isinstance(row.get("path"), str) else ""
    local_sha = str(pred.get("local_head_sha") or "") or (local_head_sha(ws_path) if ws_path else "")
    if local_sha and remote_sha and local_lags_remote(ws_path, local_sha, remote_sha):
        return f"local head {local_sha[:12]} lags PR head {remote_sha[:12]}", "head_moved"
    return "", ""


def stale_ci_retry_reason(
    row: dict[str, Any] | None,
    text: str = "",
    *,
    rec: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Return `(why, token)` if `row`/`rec`/`text` cites a CI run to retry that is already green/running."""
    if isinstance(row, dict) and row_uncertain(row):
        return "", ""
    raw_pred = rec.get("valid_while") if isinstance(rec, dict) and isinstance(rec.get("valid_while"), dict) else None
    pred: dict[str, Any] = dict(raw_pred) if raw_pred else {}
    target = _ci_retry_target(pred, rec, row, text=text, include_row_text=rec is None)
    if not target:
        return "", ""
    return _evaluate_ci_run(target, row)


def stale_agent_waiting_reason(
    row: dict[str, Any] | None,
    text: str = "",
    *,
    rec: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Return `(why, token)` if an `agent-waiting` prompt for `row` is already stale (lagging head or resolved CI run)."""
    if not isinstance(row, dict) or row_uncertain(row):
        return "", ""
    raw_pred = rec.get("valid_while") if isinstance(rec, dict) and isinstance(rec.get("valid_while"), dict) else None
    pred: dict[str, Any] = dict(raw_pred) if raw_pred else {}
    if (lag := _agent_waiting_lag_reason(pred, row, "agent-waiting")) and lag[0]:
        return lag
    return stale_ci_retry_reason(row, text, rec=rec)


def _evaluate_mr_predicate(pred: dict[str, Any], row: dict[str, Any], rec: dict[str, Any] | None) -> tuple[str, str]:
    mr = row.get("mr") or {}
    mr_state = str(mr.get("state") or "").lower()
    if pred.get("mr_state") in ("opened", "open") and mr_state in ("merged", "closed"):
        return f"MR/PR {mr_state}", "merged"
    if pred.get("head_sha") and mr.get("sha") and not _same_sha(str(mr["sha"]), str(pred["head_sha"])):
        return f"head moved to {str(mr['sha'])[:12]}", "head_moved"
    kind_s = str((rec or {}).get("kind") or pred.get("kind") or "").strip().lower()
    if (lag := _agent_waiting_lag_reason(pred, row, kind_s)) and lag[0]:
        return lag
    if (pred.get("threads_fingerprint") and pred.get("threads_count", 0) > 0
            and mr.get("threads_fingerprint") != pred["threads_fingerprint"]
            and not mr.get("todo_threads") and int(mr.get("threads") or 0) == 0):
        return "review threads resolved", "threads_resolved"
    return "", ""


def _evaluate_row_predicate(
    pred: dict[str, Any],
    row: dict[str, Any] | None,
    *,
    remote: bool,
    rec: dict[str, Any] | None = None,
) -> tuple[str, str]:
    if row is None:
        wid = str(pred.get("ws_id") or "")
        path = wid.split("::")[-1] if wid else ""
        if wid and not remote and os.path.isabs(path) and not os.path.isdir(path):
            return "workspace removed", "done"
        return "", ""
    if row_uncertain(row):
        return "", ""
    nxt = row.get("next") or {}
    if nxt.get("owner") == "done" and pred.get("owner") != "done":
        return "workspace finished", "done"
    if (mr_why := _evaluate_mr_predicate(pred, row, rec)) and mr_why[0]:
        return mr_why
    if pred.get("asking_kind"):
        asking = (row.get("agent") or {}).get("asking") or {}
        if asking.get("kind") != pred["asking_kind"]:
            return f"{pred['asking_kind']} prompt cleared", "trust_gone"
    if ci_target := _ci_retry_target(pred, rec, row):
        if (ci_why := _evaluate_ci_run(ci_target, row)) and ci_why[0]:
            return ci_why
    return "", ""


def scan_predates_ping(rec: dict[str, Any] | None, scan_started: float | None) -> bool:
    """Return True when `scan_started` predates (or shares the second of) `rec`'s effective timestamp."""
    if scan_started is None or not isinstance(rec, dict):
        return False
    ping_ts = effective_ping_ts(rec)
    return ping_ts > 0 and ping_ts >= int(scan_started)


def evaluate(
    pred: dict[str, Any] | None,
    rec: dict[str, Any],
    *,
    by_key: dict[str, dict[str, Any]],
    scan_started: float | None = None,
    scanned_ids: Collection[str] | None = None,
) -> tuple[str, str]:
    """Return `(why, reason_token)` if `pred` is definitively invalidated, else `("", "")`.

    Fails open when `scan_started` predates the ping (or its reopen), when the workspace was not part of
    a partial scan (`scanned_ids`), when the user explicitly reopened the ping, or on uncertain row facts.
    """
    if not isinstance(pred, dict) or not pred or rec.get("user_reopened"):
        return "", ""
    if scan_predates_ping(rec, scan_started):
        return "", ""
    ping_ts = effective_ping_ts(rec)
    if pred.get("automation"):
        auto_name = str(pred["automation"])
        since = float(pred["failed_ts"]) if is_num(pred.get("failed_ts")) else ping_ts
        if _automation_succeeded_after(auto_name, since):
            return f"automation {auto_name} succeeded", "auto_ok"
        return _automation_inactive(auto_name)
    if pred.get("playbook_repo"):
        repo, bad = str(pred["playbook_repo"]), pred.get("playbook_rejected")
        why = _playbook_rejection_moved(repo, bad) if bad else _playbook_resolved(repo, str(pred.get("playbook_sha") or ""))
        if why:
            return why, "trust_gone"
        return "", ""
    ws_id = str(pred.get("ws_id") or "")
    ws_name = str(pred.get("ws_name") or "")
    if ws_id or ws_name:
        row = by_key.get(ws_id) if ws_id else by_key.get(ws_name)
        row_id = ws_id or str((row or {}).get("id") or "")
        if scanned_ids is not None and (not row_id or row_id not in scanned_ids):
            return "", ""
        return _evaluate_row_predicate(pred, row, remote=bool(os.environ.get("ORCA_ENVIRONMENT")), rec=rec)
    if ci_target := _ci_retry_target(pred, rec, None):
        return _evaluate_ci_run(ci_target, None)
    return "", ""


def evaluate_prefix_row(
    key: str,
    rec: dict[str, Any] | None,
    row: dict[str, Any] | None,
    *,
    scan_started: float | None = None,
    scanned_ids: Collection[str] | None = None,
) -> tuple[str, str]:
    """Fallback staleness check for `@drift:`, `@rereview:`, `@watchdog:` and `@ci-update:<card>:<head>` pings."""
    if not row or row_uncertain(row):
        return "", ""
    if isinstance(rec, dict) and rec.get("user_reopened"):
        return "", ""
    if scanned_ids is not None and str(row.get("id") or "") not in scanned_ids:
        return "", ""
    if scan_predates_ping(rec, scan_started):
        return "", ""
    nxt = row.get("next") or {}
    mr = row.get("mr") or {}
    if nxt.get("owner") == "done":
        return "workspace finished", "done"
    mr_state = str(mr.get("state") or "").lower()
    if mr_state in ("merged", "closed"):
        return f"MR/PR {mr_state}", "merged"
    if key.startswith(("@drift:", "@rereview:")) and isinstance(rec, dict) and rec.get("sha") and mr.get("sha"):
        if str(mr["sha"]) != str(rec["sha"]):
            return f"head moved to {str(mr['sha'])[:12]}", "head_moved"
    if key.startswith("@ci-update:") and mr.get("sha") and str(mr["sha"]) != key.rpartition(":")[2]:
        return f"head moved to {str(mr['sha'])[:12]}", "head_moved"
    return "", ""


def resolve_keyless_record(
    rec_id: str,
    why: str,
    reason_token: str,
    ping_kind: str,
    ws_id: str | None,
    *,
    via: str = "predicate",
    only: dict[str, Any] | None = None,
) -> bool:
    """Close an open keyless `via == 'ping'` decision record and emit outbox/diag events."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    ask = ("id", "ts", "asked", "last_ts", "user_reopened")
    closed = False
    with decisions.book() as recs:
        for r in recs:
            if (r.get("id") == rec_id and r.get("via") == "ping" and decisions.is_open(r)
                    and not r.get("user_reopened") and not r.get("key")
                    and (only is None or all(r.get(k) == only.get(k) for k in ask))):
                r["closed"] = f"resolved: {why}"
                r["closed_ts"] = int(time.time())
                greenlight.outbox({"resolve_record": rec_id, "reason": why})
                closed = True
                break
    if closed:
        diag.event("ping_clear", ping_kind=ping_kind_token(ping_kind), via=via, reason=reason_token or "stale",
                   ws_h=diag.h(ws_id) if ws_id else None)
    return closed


def reconcile_keyless(
    rows: list[dict[str, Any]],
    *,
    scan_started: float | None = None,
    scanned_ids: Collection[str] | None = None,
    by_key: dict[str, dict[str, Any]] | None = None,
    open_recs: list[dict[str, Any]] | None = None,
) -> int:
    """Evaluate `valid_while` predicates on open keyless ping records and close obsolete ones."""
    import decisions  # noqa: PLC0415
    lookup = by_key if by_key is not None else (
        {r["name"]: r for r in rows if r.get("name")} | {r["id"]: r for r in rows if r.get("id")}
    )
    recs = open_recs if open_recs is not None else [r for r in decisions.load() if decisions.is_open(r)]
    closed = 0
    for rec in recs:
        if rec.get("via") != "ping" or not decisions.is_open(rec) or rec.get("key") or not rec.get("id"):
            continue
        pred = rec.get("valid_while")
        if not isinstance(pred, dict) or not pred:
            continue
        why, token = evaluate(pred, rec, by_key=lookup, scan_started=scan_started, scanned_ids=scanned_ids)
        if why and resolve_keyless_record(
            str(rec["id"]), why, token, str(rec.get("kind") or "other"),
            str(pred.get("ws_id") or rec.get("worktree_id") or "") or None, via="predicate", only=rec,
        ):
            closed += 1
    return closed


def local_head_sha(path: str) -> str:
    """Fast local `git rev-parse HEAD` for a workspace path, or empty string on error."""
    if not path or not os.path.isdir(path):
        return ""
    try:
        res = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=3, check=False)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _fast_reason_for_rec(rec: dict[str, Any], *, head: str, working: bool, ws_path: str = "") -> tuple[str, str]:
    if rec.get("user_reopened"):
        return "", ""
    key = str(rec.get("key") or "")
    raw_pred = rec.get("valid_while")
    pred: dict[str, Any] = raw_pred if isinstance(raw_pred, dict) else {}
    old_local = str(pred.get("local_head_sha") or "")
    head_exempt = (
        key.startswith(_FAST_HEAD_EXEMPT_PREFIXES)
        or key.endswith(_FAST_HEAD_EXEMPT_SUFFIXES)
        or ":publish@" in key
    )
    if not head_exempt and head and old_local and head != old_local:
        return f"local head moved to {head[:12]}", "head_moved"
    kind_s = str(rec.get("kind") or pred.get("kind") or "").strip().lower()
    pred_head = str(pred.get("head_sha") or "")
    if not head_exempt and kind_s == "agent-waiting" and head and pred_head and local_lags_remote(ws_path, head, pred_head):
        return f"local head {head[:12]} lags PR head {pred_head[:12]}", "head_moved"
    if working and key.startswith("@watchdog:"):
        return "an agent is working on it again", "agent_working"
    return "", ""


def _matching_workspace_recs(recs: list[dict[str, Any]], norm: str) -> list[tuple[dict[str, Any], str]]:
    import decisions  # noqa: PLC0415
    matched: list[tuple[dict[str, Any], str]] = []
    for rec in recs:
        if rec.get("via") != "ping" or not decisions.is_open(rec):
            continue
        wid = str(rec.get("worktree_id") or "")
        raw_pred = rec.get("valid_while")
        pred = raw_pred if isinstance(raw_pred, dict) else {}
        rec_path = wid.split("::")[-1] if wid else str(pred.get("ws_id") or "").split("::")[-1]
        if not rec_path:
            continue
        try:
            resolved = str(Path(rec_path).resolve())
        except (OSError, RuntimeError):
            continue
        if resolved == norm:
            matched.append((rec, wid or norm))
    return matched


def reconcile_workspace_fast(
    ws_path: str,
    *,
    working: bool = False,
    open_recs: list[dict[str, Any]] | None = None,
    open_pings: dict[str, Any] | None = None,
) -> int:
    """Fast local invalidation for a single workspace without waiting for a full scan."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    if not ws_path:
        return 0
    try:
        norm = str(Path(ws_path).resolve())
    except (OSError, RuntimeError):
        return 0
    recs = open_recs if open_recs is not None else [r for r in decisions.load() if decisions.is_open(r)]
    matched = _matching_workspace_recs(recs, norm)
    if not matched:
        return 0
    need_head = any(
        isinstance(p := r.get("valid_while"), dict)
        and (p.get("local_head_sha") or (str(r.get("kind") or p.get("kind") or "").strip().lower() == "agent-waiting" and p.get("head_sha")))
        for r, _ in matched
    )
    head = local_head_sha(norm) if need_head else ""
    pings = open_pings if open_pings is not None else greenlight.pinged()
    resolved_keys: set[str] = set()
    closed = 0
    for rec, ws_ref in matched:
        why, token = _fast_reason_for_rec(rec, head=head, working=working, ws_path=norm)
        if not why:
            continue
        key = rec.get("key")
        if key and key in pings and key not in resolved_keys:
            if greenlight.resolve(key, why, only=rec if rec.get("id") else None):
                resolved_keys.add(str(key))
                diag.event("ping_clear", ping_kind=ping_kind_token(rec.get("kind")), via="fast", reason=token, ws_h=diag.h(ws_ref))
                closed += 1
        elif not key and rec.get("id"):
            if resolve_keyless_record(str(rec["id"]), why, token, str(rec.get("kind") or "other"), ws_ref, via="fast", only=rec):
                closed += 1
    return closed
