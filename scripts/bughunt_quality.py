#!/usr/bin/env python3
"""Phase 3 quality & compounding-loop helpers for Greenlight's nightly bug hunter.

Reuses scripts/verify_grade.py, scripts/tryout.py, scripts/audit.py, scripts/harness.py,
and lifecycles/greenlight.md directly (Python stdlib only).

Public API:
  - build_track_b_context(repo_dir, commits, recent_files, max_diff_lines=180)
  - pick_cross_model_reviewer(author_engine, agents=None)
  - review_and_grade_patch(wt_dir, base_ref, finding, author_engine, runner=None, agents=None)
  - collect_app_tryout_evidence(wt_dir, base_ref, finding, run_dir, all_touched)
  - reap_fixed_draft_prs(repo_dir, base_ref="origin/main", dry_run=False, label="nightly-bug-hunter")
  - render_nightly_html(run_dir, ranked, pr_outcomes, metrics, track_status, evidence_map=None, latest_path=None)
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import datetime as dt
import fnmatch
import html
import inspect
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import audit  # noqa: E402
import diag  # noqa: E402
import harness  # noqa: E402
import tryout  # noqa: E402
import verify_grade  # noqa: E402

PATCH_FLOOR = 3.0
PATCH_SHIP_BAR = 3.5
PATCH_DIMS: tuple[str, ...] = ("root_cause", "test_rigor", "minimalism", "safety")
_DIM_TO_VERIFY_GRADE: dict[str, str] = {
    "root_cause": "goal_fit",
    "test_rigor": "proof_completeness",
    "minimalism": "ergonomics",
    "safety": "surface_realism",
    "ux_craft": "ux_craft",
}
_VERIFY_GRADE_TO_DIM: dict[str, str] = {v: k for k, v in _DIM_TO_VERIFY_GRADE.items()}
_PATCH_DIM_TITLES: dict[str, str] = {
    "root_cause": "Root Cause",
    "test_rigor": "Test Rigor",
    "minimalism": "Minimalism",
    "safety": "Safety",
    "ux_craft": "UX Craft",
}
_COVERAGE_FILENAMES: tuple[str, ...] = ("coverage.xml", ".coverage.json", "py-cov.json", "js-cov.json")
_HOME_PATH_RE = re.compile(r"(/(?:Users|home)/[^/\s'\"<>]+|[A-Za-z]:\\+Users\\+[^\\\s'\"<>]+)", re.I)
_SAFE_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}\Z")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@^~-]{1,160}\Z")
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,180}\Z")
_STRICT_SKIP_ONLY_RE = re.compile(
    r"(?:@pytest\.mark\.skip(?:if)?\b|pytest\.skip\s*\(|@unittest\.skip(?:If|Unless)?\b|"
    r"\bskipIf\s*\(|\bskipUnless\s*\(|\bxfail\b|\b(?:it|describe|test)\.skip\s*\(|"
    r"\.only\s*\(|\bt\.Skip\s*\(|@Disabled\b|@Ignore\b)"
)
_MIN_WORKTREE_DISK_GB = 5.0
_REAPER_STRIP_ENV_EXACT = frozenset({
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITLAB_TOKEN", "GLAB_TOKEN",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "NPM_TOKEN", "PYPI_TOKEN", "GREENLIGHT_RUN",
})
_REAPER_STRIP_ENV_PREFIXES = ("GH_", "GITHUB_", "GITLAB_", "GLAB_", "OPENAI_", "ANTHROPIC_", "AWS_")
_REAPER_STRIP_ENV_SUFFIXES = ("_API_KEY", "_SECRET", "_PASSWORD")
_REAPER_EXCLUDED_TESTS = frozenset({"test_uitest.py", "test_uitest_l1.py", "test_uitest_palette.py"})


# ---------------------------------------------------------------------------
# Shared privacy, path, and git helpers
# ---------------------------------------------------------------------------

def _sanitize_text(text: Any, repo_dir: Path | None = None) -> str:
    """Strip local home/repo paths and redact secrets/PII/leak.re matches from outbound or displayed text."""
    s = str(text or "")
    if repo_dir is not None:
        with contextlib.suppress(OSError):
            s = s.replace(str(repo_dir.resolve()), ".")
        s = s.replace(str(repo_dir), ".")
    s = s.replace(str(Path.home()), "<home>")
    s = _HOME_PATH_RE.sub("<home>", s)
    s = audit.redact_diff_pii(audit.redact_secrets(s))
    with contextlib.suppress(OSError, re.error):
        rx = diag.leak(strict=False)
        if rx is not None:
            s = rx.sub("<redacted>", s)
    return s


def _validate_git_ref(ref: str) -> str:
    s = str(ref or "").strip()
    if not s or s.startswith("-") or ".." in s or not _SAFE_REF_RE.fullmatch(s):
        raise ValueError(f"invalid git ref: {ref!r}")
    return s


def _has_disk_space(path: Path, min_gb: float = _MIN_WORKTREE_DISK_GB) -> tuple[bool, float]:
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free_gb = round(shutil.disk_usage(probe).free / (1024**3), 2)
    except OSError:
        return True, -1.0
    return free_gb >= min_gb, free_gb


def _tmux_socket_exists(socket_name: str) -> bool:
    uid = os.getuid()
    dirs = [d for d in (os.environ.get("TMUX_TMPDIR"), "/tmp", tempfile.gettempdir()) if d]  # noqa: S108 - tmux default socket dir
    return any((Path(d) / f"tmux-{uid}" / socket_name).exists() for d in dict.fromkeys(dirs))


def _kill_tmux_socket(socket_name: str) -> None:
    if not socket_name or not _tmux_socket_exists(socket_name):
        return
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run([tmux_bin, "-L", socket_name, "kill-server"], capture_output=True, timeout=5)


def _norm_rel(path_str: str) -> str:
    p = str(path_str or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _is_safe_rel_path(path_str: str) -> bool:
    p = _norm_rel(path_str)
    if not p or p.startswith(("/", "-")) or ".." in Path(p).parts:
        return False
    return not any(ord(c) < 0x20 for c in p)


def _is_app_ui_file(path_str: str) -> bool:
    p = _norm_rel(path_str)
    if not p.startswith("app/") or p.startswith("app/Tests/"):
        return False
    return p.endswith((".html", ".swift", ".css", ".js"))


def _gh_repo_args(repo_dir: Path) -> list[str]:
    try:
        p = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5,
        )
        url = (p.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return []
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url)
    return ["-R", m.group(1)] if m else []


def _git_stdout(repo_dir: Path, *args: str, timeout: int = 20) -> str:
    try:
        p = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


@contextlib.contextmanager
def _temp_detached_worktree(repo_dir: Path, ref: str, prefix: str = "gl-bq-wt-"):
    """Create and clean up a detached git worktree at `ref`."""
    safe_ref = _validate_git_ref(ref)
    wt = Path(tempfile.mkdtemp(prefix=prefix))
    shutil.rmtree(wt, ignore_errors=True)
    added = False
    try:
        cp = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "add", "--detach", str(wt), safe_ref],
            capture_output=True, text=True, timeout=60,
        )
        if cp.returncode != 0:
            err = (cp.stderr or cp.stdout or f"exit {cp.returncode}").strip()
            raise RuntimeError(f"git worktree add failed for {safe_ref}: {err[:200]}")
        added = True
        yield wt
    finally:
        rm_ok = False
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            rm = subprocess.run(
                ["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(wt)],
                capture_output=True, timeout=30,
            )
            rm_ok = rm.returncode == 0
        shutil.rmtree(wt, ignore_errors=True)
        if not added or not rm_ok:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["git", "-C", str(repo_dir), "worktree", "prune"],
                    capture_output=True, timeout=30,
                )


# ---------------------------------------------------------------------------
# 1. Track B context: diff hunks, cached uncovered lines, lifecycle checklist
# ---------------------------------------------------------------------------

def _collect_commit_diff_hunks(repo_dir: Path, commits: list[dict[str, Any]], max_diff_lines: int) -> str:
    cap = max(1, int(max_diff_lines))
    collected: list[str] = []
    truncated = False
    for commit in commits[:5]:
        sha = str(commit.get("sha") or "").strip()
        if not sha or not _SAFE_SHA_RE.fullmatch(sha):
            continue
        raw = _git_stdout(
            repo_dir, "show", "--unified=2", "--no-color", "--format=format:=== %h %s ===", sha, timeout=15,
        )
        if not raw.strip():
            continue
        for line in raw.splitlines():
            if len(collected) >= cap:
                truncated = True
                break
            collected.append(line[:240])
        if truncated:
            break
    if truncated:
        collected.append(f"... (diff hunks capped at {cap} lines)")
    text = "\n".join(collected)
    return _sanitize_text(text[:14000], repo_dir)


def _format_line_ranges(lines: set[int], max_ranges: int = 12) -> str:
    ordered = sorted(n for n in lines if isinstance(n, int) and n > 0)
    if not ordered:
        return ""
    ranges: list[str] = []
    start = prev = ordered[0]
    for num in ordered[1:]:
        if num == prev + 1:
            prev = num
        else:
            ranges.append(f"{start}-{prev}" if prev > start else str(start))
            start = prev = num
    ranges.append(f"{start}-{prev}" if prev > start else str(start))
    if len(ranges) > max_ranges:
        return ", ".join(ranges[:max_ranges]) + f", ... (+{len(ranges) - max_ranges} more)"
    return ", ".join(ranges)


def _match_recent_file(raw_path: str, norm_recent: dict[str, str], repo_dir: Path) -> str | None:
    p = _norm_rel(raw_path)
    if not p:
        return None
    with contextlib.suppress(OSError, ValueError):
        rp = Path(raw_path)
        if rp.is_absolute() and rp.resolve().is_relative_to(repo_dir.resolve()):
            p = _norm_rel(str(rp.resolve().relative_to(repo_dir.resolve())))
    if p in norm_recent:
        return norm_recent[p]
    for norm_k, orig in norm_recent.items():
        if p.endswith("/" + norm_k) or norm_k.endswith("/" + p):
            return orig
    return None


def _parse_cobertura_xml(xml_path: Path, norm_recent: dict[str, str], repo_dir: Path) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    try:
        root = ET.parse(xml_path).getroot()  # noqa: S314 - local coverage XML cache
    except (OSError, ET.ParseError):
        return out
    for cls in root.findall(".//class"):
        matched = _match_recent_file(cls.attrib.get("filename", ""), norm_recent, repo_dir)
        if not matched:
            continue
        bucket = out.setdefault(matched, set())
        for ln in cls.findall("./lines/line"):
            with contextlib.suppress(ValueError):
                if int(ln.attrib.get("hits", 0)) == 0:
                    num = int(ln.attrib.get("number", 0))
                    if num > 0:
                        bucket.add(num)
    return out


def _extract_json_file_missing(entry: Any) -> set[int]:
    if not isinstance(entry, dict):
        return set()
    missing: set[int] = set()
    for key in ("missing_lines", "uncovered_lines", "uncovered"):
        vals = entry.get(key)
        if isinstance(vals, list):
            missing.update(int(x) for x in vals if isinstance(x, int) and not isinstance(x, bool) and x > 0)
    line_hits = entry.get("lines")
    if isinstance(line_hits, dict):
        for k, hits in line_hits.items():
            if str(k).isdigit() and isinstance(hits, int | float) and hits == 0:
                missing.add(int(k))
    s_map, s_counts = entry.get("statementMap"), entry.get("s")
    if isinstance(s_map, dict) and isinstance(s_counts, dict):
        for sid, count in s_counts.items():
            if count != 0:
                continue
            loc = s_map.get(sid)
            start_ln = ((loc or {}).get("start") or {}).get("line") if isinstance(loc, dict) else None
            if isinstance(start_ln, int) and start_ln > 0:
                missing.add(start_ln)
    return missing


def _parse_coverage_json(json_path: Path, norm_recent: dict[str, str], repo_dir: Path) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    try:
        data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    files_map = data["files"] if isinstance(data.get("files"), dict) else data
    for raw_path, entry in files_map.items():
        matched = _match_recent_file(str(raw_path), norm_recent, repo_dir)
        if not matched:
            continue
        missing = _extract_json_file_missing(entry)
        if missing:
            out.setdefault(matched, set()).update(missing)
    return out


def _collect_cached_uncovered_lines(repo_dir: Path, recent_files: set[str]) -> list[str]:
    norm_recent = {_norm_rel(f): _norm_rel(f) for f in recent_files if _norm_rel(f)}
    if not norm_recent:
        return []
    search_dirs = [repo_dir, repo_dir / "coverage", repo_dir / ".cache", Path(tempfile.gettempdir())]
    merged: dict[str, set[int]] = {}
    seen_paths: set[Path] = set()
    for base in search_dirs:
        for fname in _COVERAGE_FILENAMES:
            cand = base / fname
            if cand in seen_paths or not cand.is_file():
                continue
            seen_paths.add(cand)
            parsed = (
                _parse_cobertura_xml(cand, norm_recent, repo_dir)
                if fname.endswith(".xml")
                else _parse_coverage_json(cand, norm_recent, repo_dir)
            )
            for rel, nums in parsed.items():
                merged.setdefault(rel, set()).update(nums)
    results: list[str] = []
    for rel in sorted(merged):
        fmt = _format_line_ranges(merged[rel])
        if fmt:
            results.append(_sanitize_text(f"{rel}: {fmt}", repo_dir))
    return results[:15]


def _extract_checklist_section(md_text: str) -> list[str]:
    in_section = False
    bullets: list[str] = []
    for raw in md_text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            in_section = line.lower() == "## checklist"
            continue
        if in_section and line.startswith("- "):
            bullets.append(line[2:].strip())
    return bullets


def _pattern_matches_file(pattern: str, rel_file: str) -> bool:
    pat = _norm_rel(pattern)
    rel = _norm_rel(rel_file)
    if not pat or not rel:
        return False
    if fnmatch.fnmatchcase(rel, pat):
        return True
    if "/" not in pat:
        return fnmatch.fnmatchcase(Path(rel).name, pat)
    return False


def _match_lifecycle_checklist(repo_dir: Path, recent_files: set[str]) -> list[str]:
    lc_path = repo_dir / "lifecycles" / "greenlight.md"
    if not lc_path.is_file() or not recent_files:
        return []
    try:
        bullets = _extract_checklist_section(lc_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []
    norm_files = sorted({_norm_rel(f) for f in recent_files if _norm_rel(f)})
    matched: list[str] = []
    for bullet in bullets:
        trigger_part, _, _ = bullet.partition(":")
        patterns = [m.strip() for m in re.findall(r"`([^`]+)`", trigger_part) if m.strip()]
        if any(_pattern_matches_file(pat, rf) for pat in patterns for rf in norm_files):
            clean = _sanitize_text(bullet[:320], repo_dir)
            if clean not in matched:
                matched.append(clean)
    return matched[:15]


def build_track_b_context(
    repo_dir: Path,
    commits: list[dict[str, Any]],
    recent_files: set[str],
    max_diff_lines: int = 180,
) -> dict[str, Any]:
    """Assemble trimmed diff hunks, cached uncovered lines, and matched lifecycle checklist triggers."""
    root = Path(repo_dir)
    return {
        "diff_hunks": _collect_commit_diff_hunks(root, commits or [], max_diff_lines=max_diff_lines),
        "uncovered_lines": _collect_cached_uncovered_lines(root, recent_files or set()),
        "checklist_items": _match_lifecycle_checklist(root, recent_files or set()),
    }


# ---------------------------------------------------------------------------
# 2. Cross-model reviewer selection
# ---------------------------------------------------------------------------

def _is_harness_ready(eng: str) -> bool:
    """Return True when harness `eng` is installed and appears authenticated."""
    if eng not in harness.H or not harness.installed(eng):
        return False
    if eng == "codex":
        auth_file = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "auth.json"
        return auth_file.is_file() or bool(os.environ.get("OPENAI_API_KEY"))
    if eng == "claude":
        if os.environ.get("ANTHROPIC_API_KEY"):
            return True
        return _probe_claude_auth(harness.binary("claude"))
    return True


def _probe_claude_auth(binary_path: str) -> bool:
    try:
        p = subprocess.run([binary_path, "auth", "status"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    stdout = (p.stdout or "").strip()
    if stdout:
        with contextlib.suppress(ValueError):
            data = json.loads(stdout)
            if isinstance(data, dict) and "loggedIn" in data:
                return data["loggedIn"] is True
    combined = f"{stdout}\n{p.stderr or ''}"
    return p.returncode == 0 and not harness.is_unavailable_error(combined)


def _reviewer_order(author_engine: str, agents: list[str] | None) -> list[str]:
    """Keep independent reviewers ahead of the patch author's harness."""
    author = str(harness.canonical(author_engine or "claude")).strip().lower() or "claude"
    if agents is not None:
        raw_list = list(agents)
    else:
        cfg_agents = harness.CONFIG.get("agents") if isinstance(harness.CONFIG, dict) else None
        raw_list = list(cfg_agents) if isinstance(cfg_agents, list) and cfg_agents else ["claude", "codex"]
    candidates = list(dict.fromkeys(str(harness.canonical(a)).strip().lower() for a in raw_list if isinstance(a, str) and a.strip()))
    preferred = "codex" if author == "claude" else ("claude" if author == "codex" else "")
    others = [c for c in candidates if c != author]
    if preferred in others:
        others.remove(preferred)
        others.insert(0, preferred)
    return [*(cand for cand in others if _is_harness_ready(cand)), author]


def pick_cross_model_reviewer(author_engine: str, agents: list[str] | None = None) -> tuple[str, bool]:
    import bughunt  # noqa: PLC0415 - bughunt also uses this module
    order = _reviewer_order(author_engine, agents)
    reviewer = next((name for name, _, _ in bughunt.agent_candidates(order, "review")), "none")
    return reviewer, reviewer not in ("none", order[-1])


# ---------------------------------------------------------------------------
# 3. Cross-model patch review & rubric grading (audit.py + verify_grade.py)
# ---------------------------------------------------------------------------

def _find_strict_test_skips(diff_text: str) -> list[str]:
    """Return added lines in test files matching strict skip/focus directives (never bare words like --skip-llm)."""
    f: str | None = None
    old: str | None = None
    hdr = False
    hits: list[str] = []
    for line in diff_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith("diff --git "):
            f, old, hdr = None, None, True
            continue
        if hdr:
            if line.startswith("--- "):
                old = line[6:] if line.startswith("--- a/") else None
            elif line.startswith("+++ "):
                f = line[6:] if line.startswith("+++ b/") else old
            elif line.startswith("@@"):
                hdr = False
            continue
        if not f or not audit.TEST_FILE_RE.search(f):
            continue
        if line.startswith("+") and not line.startswith("+++") and _STRICT_SKIP_ONLY_RE.search(line[1:]):
            hits.append(f"{f}: {line[1:].strip()[:100]}")
    return hits


def _check_leak_terms(*texts: Any) -> list[str]:
    """Check owner's private leak.re terms in strict mode (fail closed on hit or invalid/unreadable leak.re)."""
    try:
        rx = diag.leak(strict=True)
    except (OSError, re.error) as e:
        return [f"SafeToPublish: leak.re unreadable/invalid ({type(e).__name__})"]
    if rx is None:
        return []
    for item in texts:
        if item and rx.search(str(item)):
            return ["SafeToPublish: private leak.re term matched"]
    return []


def _check_deterministic_contracts(
    diff_text: str,
    goal: str = "",
    finding: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    f_vals = [finding.get(k) for k in ("title", "summary", "where", "oracle", "details")] if isinstance(finding, dict) else []
    reasons.extend(_check_leak_terms(diff_text, goal, *f_vals))
    sec_hits = audit.secrets(diff_text, diff=True)
    if sec_hits:
        reasons.extend(f"SafeToPublish: {what}" for what, _ in sec_hits[:3])
    strict_skips = _find_strict_test_skips(diff_text)
    if strict_skips:
        reasons.append(f"GenuineFix: Skip/only directive added ({strict_skips[0]})")
    sig = audit.test_signals(diff_text)
    if sig:
        m = re.search(r"Test files: (\d+) assertion lines removed, (\d+) added", sig)
        if m and int(m.group(1)) > 0 and int(m.group(2)) < int(m.group(1)):
            reasons.append(f"GenuineFix: assertions weakened ({sig.splitlines()[0]})")
    return not reasons, reasons


def _run_patch_contracts(
    diff_text: str,
    goal: str,
    touched_files: list[str],
    finding: dict[str, Any] | None = None,
) -> tuple[bool, bool, list[str]]:
    """Run deterministic scans + audit.contracts(); returns (ok, critical_violation, reasons)."""
    try:
        det_ok, det_reasons = _check_deterministic_contracts(diff_text, goal=goal, finding=finding)
    except ValueError as e:
        return False, True, [f"SafeToPublish: {e}"]
    if not det_ok:
        return False, True, det_reasons
    checks = ("diff_matches_goal", "tests_not_weakened", "no_secrets_or_pii")
    try:
        res = audit.contracts({"goal": goal, "files": touched_files[:40]}, checks, goal=goal, diff=diff_text)
    except ValueError as e:
        return False, True, [f"SafeToPublish: {e}"]
    except Exception as e:  # noqa: BLE001 - degrade only after deterministic checks passed
        return True, False, [f"audit.contracts skipped ({type(e).__name__})"]
    failed = res.get("failed") or []
    if failed:
        reasons = [f"{f.get('contract') or f.get('check')}: p={f.get('p_broken', 1.0)}" for f in failed]
        critical = any(
            (f.get("contract") in ("SafeToPublish", "GenuineFix"))
            or str(f.get("check") or "").startswith(("no_secrets_or_pii", "tests_not_weakened"))
            for f in failed
        )
        return False, critical, reasons
    if not res.get("ok") and not res.get("unverified"):
        return False, True, [str(res.get("error") or "audit contract error")]
    return True, False, []


def _build_review_prompt(
    finding: dict[str, Any], diff_text: str, req_dims: tuple[str, ...], wt_dir: Path | None = None,
) -> str:
    dims_json = ",\n    ".join(f'"{d}": 4.0' for d in req_dims)
    safe_title = _sanitize_text(finding.get("title", ""), wt_dir)
    safe_oracle = _sanitize_text(finding.get("oracle", ""), wt_dir)
    safe_where = _sanitize_text(finding.get("where", ""), wt_dir)
    safe_summary = _sanitize_text(finding.get("summary", ""), wt_dir)
    safe_diff = _sanitize_text(diff_text[:18000], wt_dir)
    return f"""You are an independent fresh-context code reviewer grading a nightly bug-hunter Draft PR patch.
Do NOT modify any files. Review ONLY the goal and diff below.

Bug finding:
- Title: {safe_title}
- Oracle: {safe_oracle}
- Location: {safe_where}
- Summary: {safe_summary}

Patch diff:
```diff
{safe_diff}
```

Score each dimension from 1.0 to 5.0 (floor >= {PATCH_FLOOR}, ship bar >= {PATCH_SHIP_BAR}):
- `root_cause`: Fixes the real underlying root cause rather than papering over symptoms.
- `test_rigor`: Regression test exercises the real code path and proves the failure without weakening assertions.
- `minimalism`: Tight, minimal diff with zero unrelated edits, stray artifacts, or scope creep.
- `safety`: Stdlib-only Python, safe subprocess/JS/Swift handling, no PII/secrets or regressions.
{"- `ux_craft`: Visual/layout craft, light/dark token parity, accessibility, and zero UI regressions." if "ux_craft" in req_dims else ""}

Start every defect with `major:` or `minor:` (e.g. "minor: rename x"); any defect not marked minor blocks the pass. Leave `defects` as [] when there are none.

Respond with a single fenced ```review-json``` block:
```review-json
{{
  "verdict": "pass | repair | demote",
  "scores": {{
    {dims_json}
  }},
  "defects": [],
  "feedback": "Concise actionable repair instructions if not pass",
  "summary": "1-2 sentence assessment"
}}
```
"""


def _call_runner_in_cwd(runner: Any, prompt: str, review_cwd: Path, reviewers: list[str]) -> Any:
    if runner is None:  # looked up at call time (no import cycle at load, and a mock of bughunt's runner applies)
        import importlib  # noqa: PLC0415
        return importlib.import_module("bughunt").run_agent_with_fallback(
            prompt, cwd=review_cwd, timeout_mins=8, agents=reviewers, mode="review",
        )
    try:
        sig = inspect.signature(runner)
        params = list(sig.parameters.values())
        has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        names = {p.name for p in params}
    except (TypeError, ValueError):
        has_kw, names, params = False, set(), []
    if has_kw or ("cwd" in names and "agents" in names):
        kw: dict[str, Any] = {"cwd": review_cwd, "agents": reviewers}
        if has_kw or "timeout_mins" in names:
            kw["timeout_mins"] = 8
        if has_kw or "mode" in names:
            kw["mode"] = "review"
        return runner(prompt, **kw)
    pos = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(pos) <= 1:
        return runner(prompt)
    if len(pos) == 2:
        return runner(prompt, review_cwd)
    return runner(prompt, review_cwd, reviewers[0])


def _invoke_review_runner(runner: Any, prompt: str, reviewers: list[str]) -> tuple[Any, int, str]:
    """Run the reviewer strictly inside a fresh empty tempdir with `mode='review'` so live `wt_dir` cannot be mutated."""
    with tempfile.TemporaryDirectory(prefix="gl-bq-review-") as empty_dir:
        raw = _call_runner_in_cwd(runner, prompt, Path(empty_dir), reviewers)
    reviewer = reviewers[0]
    if isinstance(raw, tuple):
        if len(raw) >= 3:
            return raw[0], int(raw[1]), str(raw[2] or reviewer)
        if len(raw) == 2:
            return raw[0], int(raw[1]), reviewer
    return raw, 0, reviewer


def _parse_review_payload(raw_out: Any) -> dict[str, Any] | None:
    if isinstance(raw_out, dict):
        return raw_out
    text = str(raw_out or "").strip()
    if not text:
        return None
    for pat in (r"```review-json\s*(.*?)\s*```", r"```json\s*(.*?)\s*```"):
        matches = list(re.finditer(pat, text, re.S | re.I))
        if matches:
            with contextlib.suppress(ValueError):
                obj = json.loads(matches[-1].group(1))
                if isinstance(obj, dict):
                    return obj
    with contextlib.suppress(ValueError):
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        with contextlib.suppress(ValueError):
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
    return None


def _extract_patch_scores(raw_scores: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_scores, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw_scores.items():
        key = str(k).strip().lower()
        canonical_key = _VERIFY_GRADE_TO_DIM.get(key, key)
        if canonical_key not in _DIM_TO_VERIFY_GRADE:
            continue
        try:
            raw_val: Any = v.get("score") if isinstance(v, dict) else v
            if raw_val is None or isinstance(raw_val, bool):
                continue
            val = float(raw_val)
            if not math.isfinite(val):
                continue
            score = max(verify_grade.SCORE_MIN, min(verify_grade.SCORE_MAX, val))
        except (TypeError, ValueError, AttributeError):
            continue
        note = str(v.get("note") or "").strip()[:200] if isinstance(v, dict) else ""
        out[canonical_key] = {"score": round(score, 2), **({"note": note} if note else {})}
    return out


def _decide_review_verdict(
    grade: dict[str, Any],
    req_verdict: str,
    critical_contract: bool,
    gates_failed: int,
) -> tuple[bool, str]:
    avg = grade.get("average")
    min_s = grade.get("min_score")
    if critical_contract:
        return False, "demote"
    if req_verdict == "demote" or avg is None or avg < 2.5 or (isinstance(min_s, int | float) and min_s < 2.0):
        return False, "demote"
    if gates_failed > 0:
        return False, "repair"
    if grade.get("verdict") == "pass" and req_verdict != "repair" and isinstance(avg, int | float) and avg >= PATCH_SHIP_BAR:
        return True, "pass"
    return False, "repair"


def _format_review_summary_md(
    verdict: str,
    score: float,
    reviewer: str,
    cross_model: bool,
    author_engine: str,
    patch_scores: dict[str, dict[str, Any]],
    defects: list[str],
    note: str,
    wt_dir: Path,
) -> str:
    mode_tag = f"cross-model vs `{author_engine}`" if cross_model else "same-model fallback"
    lines = [
        "### Independent Patch Review & Grade",
        "",
        f"- **Verdict:** `{verdict.upper()}` (**{score:.2f}/5.0**, ship bar >= {PATCH_SHIP_BAR}, floor >= {PATCH_FLOOR})",
        f"- **Reviewer:** `{reviewer}` ({mode_tag})",
    ]
    if patch_scores:
        parts = [f"{_PATCH_DIM_TITLES.get(k, k)}: `{v['score']:.1f}`" for k, v in patch_scores.items()]
        lines.append(f"- **Rubric:** {' | '.join(parts)}")
    if note:
        lines.append(f"- **Summary:** {_sanitize_text(note, wt_dir)}")
    if defects:
        lines.extend(f"- **Defect:** {_sanitize_text(d, wt_dir)}" for d in defects[:5])
    return "\n".join(lines)


def review_and_grade_patch(
    wt_dir: Path,
    base_ref: str,
    finding: dict[str, Any],
    author_engine: str,
    runner: Any = None,
    agents: list[str] | None = None,
) -> dict[str, Any]:
    """Run audit contracts + fresh-context cross-model review and score via verify_grade.grade_bundle."""
    wt = Path(wt_dir)
    safe_base = _validate_git_ref(base_ref)
    reviewers = _reviewer_order(author_engine, agents)
    reviewer, cross_model = reviewers[0], len(reviewers) > 1
    diff_text = _git_stdout(wt, "diff", f"{safe_base}..HEAD", "--", timeout=30)
    touched = [line.strip() for line in _git_stdout(wt, "diff", "--name-only", f"{safe_base}..HEAD", "--", timeout=15).splitlines() if line.strip()]
    tier_info = verify_grade.classify_diff(touched)
    touches_app = any(_is_app_ui_file(f) for f in touched) or bool(tier_info.get("ux_required"))
    req_dims = (*PATCH_DIMS, "ux_craft") if touches_app else PATCH_DIMS
    goal = f"{finding.get('title', '')}: {finding.get('summary', '')}".strip(": ")

    contracts_ok, critical_contract, contract_reasons = _run_patch_contracts(diff_text, goal, touched, finding=finding)
    if critical_contract:
        fb = "; ".join(contract_reasons)
        md = _format_review_summary_md("demote", 0.0, reviewer, cross_model, author_engine, {}, contract_reasons, fb, wt)
        return {
            "ok": False, "verdict": "demote", "score": 0.0, "reviewer": reviewer,
            "cross_model": cross_model, "gates_failed": max(1, len(contract_reasons)),
            "feedback": _sanitize_text(fb, wt), "summary_md": md,
        }

    prompt = _build_review_prompt(finding, diff_text, req_dims, wt_dir=wt)
    raw_out, rc, actual_reviewer = _invoke_review_runner(runner, prompt, reviewers)
    cross_model = harness.canonical(actual_reviewer) not in ("none", reviewers[-1])
    if rc == 0 and actual_reviewer == "agy" and isinstance(raw_out, str):
        unwrapped = harness.answer("agy", raw_out)
        if unwrapped or '"event"' in raw_out:
            raw_out = unwrapped
    payload = _parse_review_payload(raw_out) if rc == 0 else None
    patch_scores = _extract_patch_scores((payload or {}).get("scores"))
    missing = [d for d in req_dims if d not in patch_scores]
    if payload is None or missing:
        why = f"reviewer `{actual_reviewer}` failed (rc={rc})" if rc != 0 else f"reviewer output missing rubric scores: {', '.join(missing) or 'invalid JSON'}"
        md = _format_review_summary_md("demote", 0.0, actual_reviewer, cross_model, author_engine, patch_scores, [why], why, wt)
        return {
            "ok": False, "verdict": "demote", "score": 0.0, "reviewer": actual_reviewer,
            "cross_model": cross_model, "gates_failed": 1,
            "feedback": _sanitize_text(why, wt), "summary_md": md,
        }

    vg_scores = {_DIM_TO_VERIFY_GRADE[k]: v for k, v in patch_scores.items()}
    gates = [{"name": "audit_contracts", "ok": contracts_ok, "detail": "; ".join(contract_reasons) or "ok"}]
    defects = [str(d).strip() for d in (payload.get("defects") or []) if str(d).strip()]
    if not contracts_ok:
        defects.extend(contract_reasons)
    bundle = {
        "goal": goal,
        "tier": "web" if touches_app else "python",
        "diff_files": touched,
        "scores": vg_scores,
        "gates": gates,
        "required_gates": ["audit_contracts"],
        "defects": defects,
        "summary": str(payload.get("summary") or ""),
        "grader_provider": actual_reviewer,
    }
    grade = verify_grade.grade_bundle(bundle, config={"verify": {"pass_avg": PATCH_SHIP_BAR, "floor": PATCH_FLOOR}},
                                      gate_floor=False)  # a patch review's one gate, not the repo's make targets
    req_verdict = str(payload.get("verdict") or "auto").strip().lower()
    gates_failed = len(grade.get("failed_gates") or [])
    ok, verdict = _decide_review_verdict(grade, req_verdict, critical_contract=False, gates_failed=gates_failed)
    avg_score = round(float(grade.get("average") or 0.0), 2)
    feedback = str(payload.get("feedback") or ("" if ok else grade.get("reason") or "")).strip()
    summary_text = str(payload.get("summary") or grade.get("reason") or "")
    md = _format_review_summary_md(verdict, avg_score, actual_reviewer, cross_model, author_engine, patch_scores, defects, summary_text, wt)
    return {
        "ok": ok,
        "verdict": verdict,
        "score": avg_score,
        "reviewer": actual_reviewer,
        "cross_model": cross_model,
        "gates_failed": gates_failed,
        "feedback": _sanitize_text(feedback, wt),
        "summary_md": md,
    }


# ---------------------------------------------------------------------------
# 4. macOS app/ Before-vs-After Try-Out Evidence Pack
# ---------------------------------------------------------------------------

def _capture_shots_safe(cwd: Path, out_dir: Path) -> tuple[list[str], dict[str, Any], list[str]]:
    try:
        return tryout._capture_uitest_shots(cwd, out_dir)
    except Exception as e:  # noqa: BLE001 - evidence capture is best-effort and never crashes patching
        return [], {}, [f"capture error: {type(e).__name__}"]


def _build_checklist_suggestion(finding: dict[str, Any], app_files: list[str], wt_dir: Path) -> str:
    targets = ", ".join(f"`{_norm_rel(f)}`" for f in sorted(set(app_files))[:3])
    oracle = str(finding.get("oracle") or "ui").strip()
    short_title = _sanitize_text(str(finding.get("title") or "UI regression")[:90], wt_dir)
    return (
        f"- {targets}: Verify `{oracle}` resilience ({short_title}) across light, dark, and narrow viewports "
        "via `tryout.py run --host mini --screenshots`."
    )


def _format_evidence_markdown(
    comparisons: list[dict[str, Any]],
    before_tel: dict[str, Any],
    after_tel: dict[str, Any],
    unproven: list[str],
    wt_dir: Path,
) -> str:
    lines = ["### Try-Out Evidence (Before vs. After)", ""]
    if comparisons:
        lines.extend(["| View | Base Shot | Head Shot | Pixel Diff |", "| --- | --- | --- | ---: |"])
        for c in comparisons:
            pct = f"{c['diff_pct']:.2f}%" if isinstance(c.get("diff_pct"), int | float) else "n/a"
            b_name = Path(str(c["base"])).name
            h_name = Path(str(c["head"])).name
            lines.append(f"| `{c['label']}` | `{b_name}` | `{h_name}` | `{pct}` |")
    else:
        lines.append("_No paired before/after screenshots were captured._")
    if after_tel or before_tel:
        b_err = before_tel.get("page_errors", "n/a")
        a_err = after_tel.get("page_errors", "n/a")
        lines.append(f"\n- **JS page errors:** before=`{b_err}` -> after=`{a_err}`")
    if unproven:
        notes = "; ".join(_sanitize_text(u, wt_dir) for u in unproven[:3])
        lines.append(f"- **Notes:** {notes}")
    return _sanitize_text("\n".join(lines), wt_dir)


def collect_app_tryout_evidence(
    wt_dir: Path,
    base_ref: str,
    finding: dict[str, Any],
    run_dir: Path,
    all_touched: list[str],
) -> dict[str, Any]:
    """Capture before/after light+dark+narrow screenshots for macOS `app/` patches and compute PNG diff %."""
    app_files = [f for f in (all_touched or []) if _is_app_ui_file(f)]
    if sys.platform != "darwin" or not app_files:
        return {"ran": False, "markdown": "", "shots": [], "checklist_suggestion": ""}

    fp = re.sub(r"[^A-Za-z0-9_-]+", "", str(finding.get("fingerprint") or "patch")) or "patch"
    ev_dir = Path(run_dir) / "evidence" / fp
    after_dir, before_dir = ev_dir / "after", ev_dir / "before"
    after_shots, after_tel, unproven = _capture_shots_safe(Path(wt_dir), after_dir)
    before_shots: list[str] = []
    before_tel: dict[str, Any] = {}
    disk_ok, free_gb = _has_disk_space(Path(wt_dir))
    if not disk_ok:
        unproven.append(f"before-patch worktree skipped: low disk ({free_gb} GB < {_MIN_WORKTREE_DISK_GB} GB)")
    else:
        try:
            with _temp_detached_worktree(Path(wt_dir), base_ref, prefix=f"gl-bq-ev-{fp}-") as base_wt:
                before_shots, before_tel, b_unp = _capture_shots_safe(base_wt, before_dir)
                unproven.extend(b_unp)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            unproven.append(f"before-patch worktree unavailable: {type(e).__name__}")

    before_by_name = {Path(p).name: p for p in before_shots}
    comparisons: list[dict[str, Any]] = []
    for a_path in sorted(after_shots):
        name = Path(a_path).name
        b_path = before_by_name.get(name)
        if not b_path:
            continue
        pct = verify_grade.png_diff_pct(b_path, a_path)
        comparisons.append({"label": Path(name).stem, "base": b_path, "head": a_path, "diff_pct": pct})

    md = _format_evidence_markdown(comparisons, before_tel, after_tel, unproven, Path(wt_dir))
    suggestion = _build_checklist_suggestion(finding, app_files, Path(wt_dir))
    all_shots = [*before_shots, *after_shots]
    return {
        "ran": True,
        "markdown": md,
        "shots": all_shots,
        "comparisons": comparisons,
        "checklist_suggestion": suggestion,
    }


# ---------------------------------------------------------------------------
# 5. Stale Draft PR Auto-Reaper
# ---------------------------------------------------------------------------

def _reaper_excluded_tests() -> frozenset[str]:
    try:
        import run_py_tests
        return frozenset(run_py_tests.UI_SUITES)
    except Exception:  # noqa: BLE001 - fallback when run_py_tests is unavailable
        return _REAPER_EXCLUDED_TESTS


def _extract_pr_test_files(pr: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (checkout_files, runnable_files) under `tests/`: checkout helpers too, run only `test_*.{py,cjs}` minus UI suites."""
    excluded = _reaper_excluded_tests()
    checkout: list[str] = []
    runnable: list[str] = []
    for item in pr.get("files") or []:
        raw = str(item.get("path") or "") if isinstance(item, dict) else str(item)
        rel = _norm_rel(raw)
        if not (_is_safe_rel_path(rel) and rel.startswith("tests/") and rel.endswith((".py", ".cjs"))):
            continue
        checkout.append(rel)
        name = Path(rel).name
        if name.startswith("test_") and name not in excluded:
            runnable.append(rel)
    return sorted(set(checkout)), sorted(set(runnable))


def _detect_reaper_node_path(wt: Path, real_home: Path | None = None) -> str | None:
    base_home = real_home if real_home is not None else Path.home()
    candidates: list[Path] = [wt / "node_modules", base_home / "node_modules"]
    workshop = base_home / "workshop"
    if workshop.is_dir():
        candidates.extend(sorted(p / "node_modules" for p in workshop.iterdir() if p.is_dir()))
    for cand in candidates:
        if (cand / "playwright-core").is_dir():
            return str(cand)
    return None


def _should_strip_reaper_env(key: str) -> bool:
    up = key.upper()
    if up in _REAPER_STRIP_ENV_EXACT:
        return True
    return up.startswith(_REAPER_STRIP_ENV_PREFIXES) or up.endswith(_REAPER_STRIP_ENV_SUFFIXES)


def _preserve_tool_caches(env: dict[str, str], real_home: Path, tmp_root: Path) -> None:
    if not env.get("UV_CACHE_DIR"):
        for cand in (real_home / ".cache" / "uv", real_home / "Library" / "Caches" / "uv"):
            if cand.is_dir():
                env["UV_CACHE_DIR"] = str(cand)
                break
        else:
            uv_cache = tmp_root / "uv-cache"
            uv_cache.mkdir(parents=True, exist_ok=True)
            env["UV_CACHE_DIR"] = str(uv_cache)
    if not env.get("UV_PYTHON_INSTALL_DIR"):
        uv_py = real_home / ".local" / "share" / "uv" / "python"
        if uv_py.is_dir():
            env["UV_PYTHON_INSTALL_DIR"] = str(uv_py)
    if not env.get("PLAYWRIGHT_BROWSERS_PATH"):
        for cand in (real_home / ".cache" / "ms-playwright", real_home / "Library" / "Caches" / "ms-playwright"):
            if cand.is_dir():
                env["PLAYWRIGHT_BROWSERS_PATH"] = str(cand)
                break


def _build_reaper_env(wt: Path, tmp_root: Path) -> dict[str, str]:
    """Build an isolated environment stripping host credentials/HOME so PR tests cannot touch host state."""
    real_home = Path.home()
    home = tmp_root / "home"
    gl_home_dir = tmp_root / "gl-home"
    dev_home = tmp_root / "dev-home"
    xdg_cfg = tmp_root / "xdg-config"
    xdg_state = tmp_root / "xdg-state"
    for d in (home, gl_home_dir, dev_home, xdg_cfg, xdg_state):
        d.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not _should_strip_reaper_env(k)}
    _preserve_tool_caches(env, real_home, tmp_root)
    if not env.get("NODE_PATH"):
        found = _detect_reaper_node_path(wt, real_home=real_home)
        if found:
            env["NODE_PATH"] = found
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(xdg_cfg)
    env["XDG_STATE_HOME"] = str(xdg_state)
    env["GREENLIGHT_HOME"] = str(gl_home_dir)
    env["GREENLIGHT_DEV_HOME"] = str(dev_home)
    env["GREENLIGHT_USAGE"] = "off"
    env["GREENLIGHT_ADE"] = "native"
    env["GREENLIGHT_ME"] = "octo"
    env["GREENLIGHT_TMUX_SOCKET"] = f"gl-reap-{os.getpid()}"
    return env


def _is_contained_regular_file(wt: Path, rel_path: str) -> Path | None:
    """Return `wt / rel_path` only when neither the file nor any parent under `wt` is a symlink and it resolves inside `wt`."""
    cur = wt
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    if not cur.is_file():
        return None
    try:
        if not cur.resolve().is_relative_to(wt.resolve()):
            return None
    except OSError:
        return None
    return cur


def _reap_test_cmds(wt: Path, rel_path: str) -> list[list[str]] | None:
    full = _is_contained_regular_file(wt, rel_path)
    if full is None:
        return None
    if rel_path.endswith(".py"):
        try:
            ast.parse(full.read_text(encoding="utf-8", errors="replace"), filename=rel_path)
        except SyntaxError:
            return None
        try:
            import run_py_tests
            kind = run_py_tests.classify_test_file(full)
            if kind == "empty":
                return None
            if kind == "both":
                return [run_py_tests.pytest_cmd([full]), run_py_tests.script_cmd(full)]
            if kind == "pytest":
                return [run_py_tests.pytest_cmd([full])]
            return [run_py_tests.script_cmd(full)]
        except Exception:  # noqa: BLE001 - fallback to direct python execution
            return [[sys.executable, str(full)]]
    if rel_path.endswith(".cjs") and shutil.which("node"):
        return [["node", str(full)]]
    return None


def _run_reaper_tests(wt: Path, test_files: list[str]) -> tuple[bool, int]:
    """Run PR test files on `base_ref` worktree in an isolated env; returns (all_passed, executed_count)."""
    ran = 0
    with tempfile.TemporaryDirectory(prefix="gl-bq-reap-env-") as env_dir:
        env = _build_reaper_env(wt, Path(env_dir))
        tmux_sock = env.get("GREENLIGHT_TMUX_SOCKET", "")
        try:
            for rel in test_files:
                cmds = _reap_test_cmds(wt, rel)
                if not cmds:
                    return False, ran
                for cmd in cmds:
                    ran += 1
                    try:
                        p = subprocess.run(cmd, cwd=str(wt), env=env, capture_output=True, text=True, timeout=180)
                    except (OSError, subprocess.SubprocessError):
                        return False, ran
                    if p.returncode != 0:
                        return False, ran
        finally:
            _kill_tmux_socket(tmux_sock)
    return ran > 0, ran


def _close_reaped_pr(repo_dir: Path, pr_num: int, base_ref: str, short_sha: str, repo_args: list[str]) -> tuple[bool, str]:
    comment = f"Closing stale nightly Draft PR: regression test(s) now pass on `{base_ref}` (`{short_sha}`)."
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["gh", "pr", "comment", str(pr_num), *repo_args, "--body", comment],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=30,
        )
    try:
        close_p = subprocess.run(
            ["gh", "pr", "close", str(pr_num), *repo_args, "--delete-branch"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"gh pr close errored: {type(e).__name__}"
    if close_p.returncode != 0:
        return False, f"gh pr close failed (rc={close_p.returncode})"
    return True, f"regression test(s) pass on {base_ref} ({short_sha})"


def _check_reaper_pr_eligible(pr: dict[str, Any]) -> tuple[str | None, list[str], list[str], str]:
    """Validate draft status, same-repo provenance, `bughunt/*` branch prefix, and runnable test files."""
    if pr.get("isDraft") is not True:
        return None, [], [], "not a draft PR"
    if pr.get("isCrossRepository") is not False:
        return None, [], [], "cross-repository/fork PR or unverified provenance"
    head_ref = str(pr.get("headRefName") or "").strip()
    if not head_ref or not _SAFE_BRANCH_RE.fullmatch(head_ref):
        return None, [], [], "invalid headRefName"
    if not head_ref.startswith("bughunt/"):
        return None, [], [], "headRefName is not a bughunt/* branch"
    checkout_files, runnable_files = _extract_pr_test_files(pr)
    if not runnable_files:
        return None, [], [], "no runnable tests under tests/"
    return head_ref, checkout_files, runnable_files, ""


def _evaluate_one_draft_pr(
    repo_dir: Path,
    pr: dict[str, Any],
    base_ref: str,
    short_sha: str,
    dry_run: bool,
    repo_args: list[str],
) -> dict[str, Any]:
    pr_num = int(pr.get("number") or 0)
    head_ref, checkout_files, runnable_files, skip_reason = _check_reaper_pr_eligible(pr)
    if head_ref is None:
        return {"pr": pr_num, "action": "skipped", "reason": skip_reason}
    disk_ok, free_gb = _has_disk_space(repo_dir)
    if not disk_ok:
        return {"pr": pr_num, "action": "skipped", "reason": f"low disk ({free_gb} GB < {_MIN_WORKTREE_DISK_GB} GB)"}

    try:
        with _temp_detached_worktree(repo_dir, base_ref, prefix=f"gl-bq-reap-{pr_num}-") as wt:
            ft = subprocess.run(
                ["git", "-C", str(wt), "fetch", "--quiet", "--", "origin", head_ref],
                capture_output=True, text=True, timeout=45,
            )
            if ft.returncode != 0:
                return {"pr": pr_num, "action": "skipped", "reason": f"failed to fetch {head_ref}"}
            co = subprocess.run(
                ["git", "-C", str(wt), "checkout", "FETCH_HEAD", "--", *checkout_files],
                capture_output=True, text=True, timeout=30,
            )
            if co.returncode != 0:
                return {"pr": pr_num, "action": "skipped", "reason": "failed to checkout PR test files"}
            all_passed, ran = _run_reaper_tests(wt, runnable_files)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        return {"pr": pr_num, "action": "skipped", "reason": f"reaper worktree error: {type(e).__name__}"}

    if not all_passed:
        why = f"regression test still fails on {base_ref}" if ran > 0 else "no tests executed on base"
        return {"pr": pr_num, "action": "kept" if ran > 0 else "skipped", "reason": why}
    if dry_run:
        return {"pr": pr_num, "action": "would_close", "reason": f"regression test(s) pass on {base_ref} ({short_sha})"}
    closed, msg = _close_reaped_pr(repo_dir, pr_num, base_ref, short_sha, repo_args)
    return {"pr": pr_num, "action": "closed" if closed else "skipped", "reason": msg}


def reap_fixed_draft_prs(
    repo_dir: Path,
    base_ref: str = "origin/main",
    dry_run: bool = False,
    label: str = "nightly-bug-hunter",
) -> list[dict[str, Any]]:
    """Close open nightly Draft PRs whose regression tests now pass on `base_ref`."""
    safe_base = _validate_git_ref(base_ref)
    root = Path(repo_dir)
    if not shutil.which("gh"):
        return []
    repo_args = _gh_repo_args(root)
    try:
        p = subprocess.run(
            ["gh", "pr", "list", *repo_args, "--state", "open", "--label", label,
             "--json", "number,headRefName,title,isDraft,isCrossRepository,files"],
            cwd=str(root), capture_output=True, text=True, timeout=30,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return []
        prs = json.loads(p.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    if not isinstance(prs, list):
        return []
    short_sha = _git_stdout(root, "rev-parse", "--short", "--verify", f"{safe_base}^{{commit}}", timeout=10).strip() or safe_base
    return [
        _evaluate_one_draft_pr(root, pr, safe_base, short_sha, dry_run, repo_args)
        for pr in prs
        if isinstance(pr, dict) and pr.get("number")
    ]


# ---------------------------------------------------------------------------
# 6. Standalone Nightly HTML Dossier Renderer (reusing verify_grade.py)
# ---------------------------------------------------------------------------

def _safe_http_url(url: Any) -> str | None:
    s = str(url or "").strip()
    if s.startswith(("https://", "http://")) and not any(c.isspace() for c in s):
        return s
    return None


def _safe_repro_command(finding: dict[str, Any]) -> str:
    if finding.get("trace_path"):
        return f"python3 scripts/bughunt.py replay <run-dir>/traces/{Path(str(finding['trace_path'])).name}"
    if finding.get("repro_cmd"):
        return _sanitize_text(str(finding["repro_cmd"]))
    return ""


def _render_pr_outcomes_html(pr_outcomes: list[dict[str, Any]]) -> str:
    if not pr_outcomes:
        return ""
    e = html.escape
    rows: list[str] = []
    for o in pr_outcomes:
        status = str(o.get("status") or "unknown")
        cls = "ok" if status in ("opened", "dry_run") else "bad" if "fail" in status or "block" in status else "mid"
        url = _safe_http_url(o.get("pr_url"))
        link = f"<a href='{e(url, quote=True)}'>{e(url)}</a>" if url else e(_sanitize_text(str(o.get("note") or "")[:160]))
        rows.append(
            f"<tr><td><span class='pill {cls}'>{e(status.upper())}</span></td>"
            f"<td class=num>{e(str(o.get('priority', '-')))}</td>"
            f"<td><code>{e(str(o.get('fingerprint', '')))}</code></td>"
            f"<td>{e(_sanitize_text(str(o.get('title', ''))))}</td>"
            f"<td class=mut>{link}</td></tr>"
        )
    return (
        "<section><h2>Draft PR Outcomes</h2><table>"
        "<thead><tr><th>Status</th><th class=num>P</th><th>Fingerprint</th><th>Title</th><th>Result</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></section>"
    )


def _render_findings_html(ranked: list[dict[str, Any]]) -> str:
    e = html.escape
    if not ranked:
        return "<section><h2>Ranked Findings</h2><p class=mut>Clean run — zero issues detected.</p></section>"
    rows: list[str] = []
    for f in ranked:
        badge = "<span class='pill ok'>AUTO-PR</span>" if f.get("auto_pr") else "<span class='pill mid'>DIGEST</span>"
        cmd = _safe_repro_command(f)
        cmd_html = f"<div class=rnote>Repro: <code>{e(cmd)}</code></div>" if cmd else ""
        rows.append(
            f"<tr><td class=num><strong>{e(str(f.get('priority', 0)))}</strong></td>"
            f"<td>{badge}</td>"
            f"<td><code>{e(str(f.get('oracle', '')))}</code></td>"
            f"<td><strong>{e(_sanitize_text(str(f.get('title', ''))))}</strong>"
            f"<div class=rnote>{e(_sanitize_text(str(f.get('summary', ''))))}</div>{cmd_html}</td>"
            f"<td class=mut><code>{e(_sanitize_text(str(f.get('where') or '-')))}</code></td></tr>"
        )
    return (
        "<section><h2>All Ranked Findings</h2><table>"
        "<thead><tr><th class=num>P</th><th>Mode</th><th>Oracle</th><th>Finding</th><th>Where</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></section>"
    )


def _safe_rel_path_ok(raw_path: Any, out_dir: Path) -> str | None:
    safe_s = verify_grade._safe_img(raw_path)
    if not safe_s:
        return None
    rel = verify_grade._rel_img(safe_s, out_dir)
    if _HOME_PATH_RE.search(rel):
        return None
    return safe_s


def _pair_shots_fallback(shots: list[Any], out_dir: Path) -> list[dict[str, Any]]:
    before: dict[str, str] = {}
    after: dict[str, str] = {}
    for raw in shots:
        safe_s = _safe_rel_path_ok(raw, out_dir)
        if not safe_s:
            continue
        p = Path(safe_s)
        parts = {part.lower() for part in p.parts}
        if "before" in parts:
            before[p.name] = safe_s
        elif "after" in parts:
            after[p.name] = safe_s
    return [
        {"label": Path(name).stem, "base": before[name], "head": after[name], "diff_pct": verify_grade.png_diff_pct(before[name], after[name])}
        for name in sorted(set(before) & set(after))
    ]


def _evidence_shots_rec(evidence_map: dict[str, dict[str, Any]] | None, out_dir: Path) -> dict[str, Any]:
    comparisons: list[dict[str, Any]] = []
    shots: list[str] = []
    for fp, ev in (evidence_map or {}).items():
        if not isinstance(ev, dict):
            continue
        raw_comps = [c for c in (ev.get("comparisons") or []) if isinstance(c, dict)]
        if not raw_comps and ev.get("shots"):
            raw_comps = _pair_shots_fallback(list(ev.get("shots") or []), out_dir)
        for c in raw_comps:
            b_ok = _safe_rel_path_ok(c.get("base"), out_dir)
            h_ok = _safe_rel_path_ok(c.get("head"), out_dir)
            if b_ok and h_ok:
                comparisons.append({
                    "label": f"{fp}: {c.get('label', '')}".strip(": "),
                    "base": b_ok,
                    "head": h_ok,
                    "diff_pct": c.get("diff_pct"),
                })
        for raw_s in ev.get("shots") or []:
            safe_s = _safe_rel_path_ok(raw_s, out_dir)
            if safe_s:
                shots.append(safe_s)
    return {"comparisons": comparisons, "screenshots": shots if not comparisons else []}


def _render_checklist_suggestions_html(evidence_map: dict[str, dict[str, Any]] | None) -> str:
    items = [
        _sanitize_text(str(ev["checklist_suggestion"]))
        for ev in (evidence_map or {}).values()
        if isinstance(ev, dict) and str(ev.get("checklist_suggestion") or "").strip()
    ]
    if not items:
        return ""
    lis = "".join(f"<li><code>{html.escape(item, quote=True)}</code></li>" for item in items)
    return f"<section><h2>Suggested Lifecycle Checklist Triggers</h2><ul>{lis}</ul></section>"


def _build_nightly_html(
    out_dir: Path,
    ranked: list[dict[str, Any]],
    pr_outcomes: list[dict[str, Any]],
    metrics: dict[str, Any],
    track_status: dict[str, dict[str, Any]],
    evidence_map: dict[str, dict[str, Any]] | None,
) -> str:
    e = html.escape
    gates = [
        {"name": name, "ok": info.get("status") in ("ok", "skipped"), "detail": _sanitize_text(f"{info.get('status', 'unknown')}: {info.get('detail', '')}")}
        for name, info in (track_status or {}).items()
        if isinstance(info, dict)
    ]
    opened = sum(1 for o in pr_outcomes if o.get("status") == "opened")
    eligible = sum(1 for f in ranked if f.get("auto_pr"))
    failed_tracks = sum(1 for info in (track_status or {}).values() if isinstance(info, dict) and info.get("status") in ("error", "blocked"))
    badge_txt = "ISSUES" if (ranked or failed_tracks) else "CLEAN"
    badge_col = "#dc2626" if failed_tracks else "#ea580c" if ranked else "#16a34a"
    when = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    host_meta = f"{platform.system()} {platform.machine()}"

    raw_soak = metrics.get("soak") if isinstance(metrics, dict) else None
    soak: dict[str, Any] = raw_soak if isinstance(raw_soak, dict) else {}
    telemetry: dict[str, Any] = {
        "unique_findings": len(ranked),
        "pr_eligible": eligible,
        "prs_opened": opened,
        "tracks_failed": failed_tracks,
        **{k: v for k, v in soak.items() if k in ("rss_max_mb", "rss_delta_mb", "rpc_p95_ms", "fds_delta", "dom_dashboard_max")},
    }
    shots_html = verify_grade._render_shots_html(_evidence_shots_rec(evidence_map, out_dir), out_dir)
    body = "".join([
        verify_grade._render_telemetry_html(telemetry),
        verify_grade._render_gates_html(gates).replace("Hard Gates", "Track Status"),
        _render_pr_outcomes_html(pr_outcomes),
        shots_html,
        _render_checklist_suggestions_html(evidence_map),
        _render_findings_html(ranked),
    ])
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:;">
<title>Nightly Bug Hunt — {e(when)}</title><style>
:root{{--bg:#fafaf9;--fg:#1c1917;--mut:#78716c;--line:#e7e5e4;--card:#fff;--trk:#e7e5e4}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0c0a09;--fg:#f5f5f4;--mut:#a8a29e;--line:#292524;--card:#1c1917;--trk:#292524}}}}
body{{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif}}
main{{max-width:980px;margin:auto}}h1{{margin:0 0 6px;font-size:20px}}.meta{{color:var(--mut);margin-bottom:16px}}
.badge{{display:inline-block;padding:2px 10px;border-radius:999px;font-weight:600;color:#fff;background:{badge_col};margin-right:8px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:12px}}
h2{{font-size:15px;margin:0 0 10px}}code{{font-size:12px}}.mut{{color:var(--mut)}}a{{color:inherit}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}.pill{{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:600}}
.pill.ok{{background:#dcfce7;color:#166534}}.pill.bad{{background:#fee2e2;color:#991b1b}}.pill.mid{{background:#ffedd5;color:#9a3412}}
.rnote{{font-size:12px;color:var(--mut);margin-top:3px}}.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}}
.tile{{border:1px solid var(--line);border-radius:8px;padding:8px 10px}}.tval{{font-size:18px;font-weight:600;font-variant-numeric:tabular-nums}}.tlbl{{font-size:12px;color:var(--mut)}}
.sgrid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}}.cgrid{{display:grid;grid-template-columns:1fr 1fr;gap:10px}}
.comp{{margin-bottom:12px}}.chead{{font-size:13px;margin-bottom:6px}}
figure{{margin:0}}figure img{{max-width:100%;border-radius:6px;border:1px solid var(--line)}}figcaption{{font-size:12px;color:var(--mut);margin-top:4px}}
</style></head><body><main>
<h1><span class=badge>{e(badge_txt)}</span>Nightly Bug Hunt Dossier</h1>
<div class=meta>{e(when)} · {e(host_meta)}</div>
{body}
</main></body></html>"""


def render_nightly_html(
    run_dir: Path,
    ranked: list[dict[str, Any]],
    pr_outcomes: list[dict[str, Any]],
    metrics: dict[str, Any],
    track_status: dict[str, dict[str, Any]],
    evidence_map: dict[str, dict[str, Any]] | None = None,
    latest_path: Path | None = None,
) -> Path:
    """Render standalone `run_dir / 'report.html'` (and optional `latest_path`) with XSS-safe escaping."""
    out_dir = Path(run_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "report.html"
    report_path.write_text(
        _build_nightly_html(out_dir, ranked, pr_outcomes, metrics, track_status, evidence_map),
        encoding="utf-8",
    )
    if latest_path is not None:
        lp = Path(latest_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(
            _build_nightly_html(lp.parent, ranked, pr_outcomes, metrics, track_status, evidence_map),
            encoding="utf-8",
        )
    return report_path


# ---------------------------------------------------------------------------
# Minimal CLI entrypoint
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bughunt_quality.py", description="Nightly bug-hunter Phase 3 quality helpers")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pick = sub.add_parser("pick-reviewer", help="Pick cross-model reviewer harness")
    p_pick.add_argument("author_engine")

    p_reap = sub.add_parser("reap", help="Reap open Draft PRs whose regression tests pass on base")
    p_reap.add_argument("--repo", default=".")
    p_reap.add_argument("--base", default="origin/main")
    p_reap.add_argument("--dry-run", action="store_true")
    p_reap.add_argument("--label", default="nightly-bug-hunter")

    args = ap.parse_args(argv)
    if args.cmd == "pick-reviewer":
        eng, cross = pick_cross_model_reviewer(args.author_engine)
        print(json.dumps({"reviewer": eng, "cross_model": cross}))
        return 0
    if args.cmd == "reap":
        res = reap_fixed_draft_prs(Path(args.repo), base_ref=args.base, dry_run=args.dry_run, label=args.label)
        print(json.dumps(res, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    diag.install("bughunt_quality")
    sys.exit(main())
