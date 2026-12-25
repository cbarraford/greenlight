#!/usr/bin/env python3
"""bughunt: Nightly autonomous bug finder and regression catcher for Greenlight.

Runs an isolated copy of Greenlight (--uitest) across stress/chaos fixtures + recent commits,
collects and ranks ALL discovered issues by priority, and pings only about ones no earlier night
found. It fixes nothing unless asked: --max-prs N opens Draft PRs for the top N confirmed,
deduplicated bugs, each gated on a failing regression test first. Designed to run unattended on a Mac mini (via launchd + caffeinate) or locally.

CLI usage:
    python3 scripts/bughunt.py run [--max-prs 0] [--dry-run] [--since-hours 72] [--soak-secs 90]
                                   [--fuzz-steps 60] [--fixtures default,empty,adversarial,scale,chaos,corrupt]
                                   [--skip-baseline] [--skip-llm] [--with-vm] [--diag-host SSH_HOST] [--base origin/main]
    python3 scripts/bughunt.py fuzz [--fixture default] [--seed 42] [--steps 60] [--soak-secs 0]
    python3 scripts/bughunt.py replay <trace.jsonl> [--shrink] [--out minimal.jsonl]
    python3 scripts/bughunt.py install [--host SSH_HOST] [--repo PATH] [--hour 2] [--minute 30]
                                       [--max-prs 0] [--with-vm] [--uninstall]
    python3 scripts/bughunt.py run-remote --host SSH_HOST [--repo PATH] [--dry-run] [--max-prs 0]
    python3 scripts/bughunt.py status [--host SSH_HOST]
    python3 scripts/bughunt.py doctor [--host SSH_HOST] [--repo PATH] [--json]
"""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import random
import re
import secrets
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import diag  # noqa: E402
import uitest  # noqa: E402

bq: Any = None
try:
    import bughunt_quality as _bq  # type: ignore[import-not-found]  # noqa: E402
    bq = _bq
except ImportError:
    pass

vg: Any = None
try:
    import verify_grade as _vg  # noqa: E402
    vg = _vg
except ImportError:
    pass

harness: Any = None
try:
    import harness as _harness  # noqa: E402
    from greenlight import CONFIG, DEFAULT_AGENTS, LIMIT_RE  # noqa: E402
    harness = _harness
except Exception:  # pragma: no cover - allows standalone import in minimal envs
    DEFAULT_AGENTS = ("claude", "codex", "agy")
    CONFIG = {"agents": list(DEFAULT_AGENTS)}
    LIMIT_RE = re.compile(r"rate.?limit|429|usage limit|limit reached", re.I)

PR_LABEL = "nightly-bug-hunter"
LAUNCHD_LABEL = "greenlight-bughunt"
LLM_MAX_COMMITS = 15
DEFAULT_FIXTURES = (
    "default", "empty", "adversarial", "scale", "chaos", "corrupt",
    "projects", "dual-host", "rich-forge",
)
DEFAULT_VIEWPORTS = ((682, 520), (700, 600), (900, 600), (1300, 900), (1680, 1020))
_LLM_FOCUS_AREAS = (
    "Basement & Pipe (`terminal.html`): PTY tabs, splits, `⌘J` palette search/actions, Look dialog, sidebar collapse/expand.",
    "Greenlight Center workspace pages (`dashboard.html`): open pages, Insights tiles, All Output modal, hover cards, Answer & Reply flows.",
    "Narrow & minimum window sizes (`682x520`, `700x600`, `900x600`): empty states, Context/Park rail gutters, chat header truncation, overflow.",
    "Settings window tabs, Chief chat composer/DWIM commands, and `adversarial`/`corrupt` resilience (XSS, unicode, missing fields).",
    "High-cardinality `scale` fixture (50 workspaces): Overview vs List switching, search filtering, scrolling, and responsiveness.",
)
_CRASH_HEADER_RE = re.compile(
    r"(?:\*\*\* Terminating app due to uncaught exception|"
    r"Fatal error:|Assertion failed:|Precondition failed:|"
    r"Thread \d+ Crashed|EXC_BAD_ACCESS|Segmentation fault|Bus error)"
)
_PERMISSION_DENIED_RE = re.compile(
    r"(?:permission|command|bash|tool)[^.\n]{0,50}(?:denied|blocked|refused|not allowed)|"
    r"nothing ran|unable to (?:run|execute)",
    re.I,
)
_CLAUDE_EXPLORE_TOOLS = ",".join((
    "Read",
    "Glob",
    "Grep",
    "Bash(python3 scripts/uitest.py *)",
    "Bash(python3 *)",
    "Bash(git log *)",
    "Bash(git show *)",
    "Bash(git diff *)",
    "Bash(git status*)",
    "Bash(ls *)",
    "Bash(cat *)",
    "Bash(head *)",
    "Bash(tail *)",
    "Bash(rg *)",
    "Bash(grep *)",
    "Bash(sleep *)",
    "Bash(mkdir *)",
    "Bash(echo *)",
))
_CLAUDE_PATCH_TOOLS = ",".join((
    "Read",
    "Edit",
    "Write",
    "Glob",
    "Grep",
    "Bash(python3 *)",
    "Bash(uv *)",
    "Bash(make *)",
    "Bash(ruff *)",
    "Bash(git *)",
    "Bash(node *)",
    "Bash(shellcheck *)",
    "Bash(swiftc *)",
    "Bash(arch *)",
    "Bash(ls *)",
    "Bash(cat *)",
    "Bash(head *)",
    "Bash(tail *)",
    "Bash(rg *)",
    "Bash(grep *)",
    "Bash(sleep *)",
    "Bash(echo *)",
))
FUZZ_INPUTS = (
    "status",
    "park the auth ones",
    "x" * 240,
    '"><img src=x onerror="window.__pwned=1">',
    "unicode-\u00e9-\u4e2d\u6587-\U0001f680-\u202e-rtl",
    "quote's \"double\" \\backslash\\ `tick` $(echo nope)",
    "/clear",
    "",
)

# Priority base scores: higher = more important. Hard oracles are eligible for autonomous Draft PRs.
ORACLE_SCORES = {
    "security": 100,
    "crash": 95,
    "baseline_regression": 90,
    "hang": 85,
    "python_exception": 80,
    "js_error": 75,
    "commit_regression": 72,
    "process_leak": 65,
    "perf_regression": 60,
    "console_error": 50,
    "layout_issue": 30,
    "visual_issue": 25,
    "harness_error": 15,
}
PING_PRIORITY = 80  # a finding worth a ping: security, crashes, a broken main, hangs, exceptions
HARD_ORACLES = frozenset({
    "security",
    "crash",
    "baseline_regression",
    "hang",
    "python_exception",
    "js_error",
    "commit_regression",
    "process_leak",
    "perf_regression",
})
MIN_DISK_GB = 5.0
RUN_RETENTION_DAYS = 14
SUPPRESSION_TTL_DAYS = 30
_PLACEHOLDER_TITLES = frozenset({"short bug title"})
_PLACEHOLDER_SUMMARIES = frozenset({"exact observed failure or error message"})
_PLACEHOLDER_WHERES = frozenset({"app/dashboard.html or scripts/dash.py:123"})
_PLACEHOLDER_DETAILS = frozenset({"exact uitest.py commands that reproduced it and observed output"})
_STRAY_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".log", ".tmp", ".orig", ".rej", ".bak"})
_STRAY_NAMES = frozenset({".DS_Store", "coverage.xml", ".coverage"})
_STRAY_DIRS = frozenset({"screenshots", "traces", "__pycache__", ".pytest_cache", ".mypy_cache"})
_HOME_PATH_RE = re.compile(r"(/(?:Users|home)/[^/\s'\"]+|[A-Za-z]:\\+Users\\+[^\\\s'\"]+)", re.I)
_SAFE_REPRO_PY_SCRIPTS = frozenset({
    "scripts/fuzz_backend.py",
    "scripts/check_safety.py",
    "scripts/js_lint.py",
    "scripts/tokens.py",
    "scripts/icons.py",
})
_REPRO_INT_RE = re.compile(r"^\d{1,10}\Z")
_REPRO_IDENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}\Z")
_SHELL_META_RE = re.compile(r"[;&|`$><\r\n]")
_BAD_REPRO_OUTPUT_RE = re.compile(
    r"(?:^usage:|unrecognized arguments|\b(?:ImportError|ModuleNotFoundError|SyntaxError)\b)",
    re.I | re.M,
)
_DIAG_STR_KEYS = frozenset({"phase", "status", "tier", "outcome", "verdict", "engine"})
_DIAG_NUM_KEYS = frozenset({"round", "score", "gates_failed", "findings", "eligible", "prs_opened"})
_DIAG_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:+-]{1,64}\Z")

# Normalization patterns for stable cross-run fingerprinting.
_NORM_PATTERNS = (
    (re.compile(r"gl-uitest-[0-9a-f]{6,16}"), "gl-uitest-<id>"),
    (re.compile(r"/var/folders/[^\s'\")]+"), "<tmp>"),
    (re.compile(r"/tmp/[^\s'\")]+"), "<tmp>"),  # noqa: S108 - regex matching temp paths in error messages
    (re.compile(r"0x[0-9a-fA-F]{4,}"), "0x<hex>"),
    (re.compile(r"\bpid[=:\s]+\d+", re.I), "pid=<n>"),
    (re.compile(r"\b\d{10,13}\b"), "<ts>"),
    (re.compile(r"\s+"), " "),
)


def _greenlight_home() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or (Path.home() / ".greenlight")).expanduser()


def bughunt_home() -> Path:
    return _greenlight_home() / "bughunt"


def _emit_bughunt_diag(phase: str, **fields: Any) -> None:
    """Emit a privacy-safe `diag.event('bughunt', ...)` restricted strictly to allowlisted tokens and numbers."""
    payload: dict[str, Any] = {}
    if isinstance(phase, str) and _DIAG_TOKEN_RE.fullmatch(phase):
        payload["phase"] = phase
    for key, val in fields.items():
        if val is None:
            continue
        if key in _DIAG_STR_KEYS and isinstance(val, str):
            tok = val.strip()
            if tok and _DIAG_TOKEN_RE.fullmatch(tok):
                payload[key] = tok
        elif key in _DIAG_NUM_KEYS and isinstance(val, int | float) and not isinstance(val, bool):
            payload[key] = val
    diag.event("bughunt", **payload)


def _total_ram_gb() -> float | None:
    """Return total host RAM in GiB, or None if unavailable."""
    try:
        if sys.platform == "darwin":
            p = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5)
            if p.returncode == 0 and p.stdout.strip().isdigit():
                return int(p.stdout.strip()) / (1024**3)
        elif hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_sz = os.sysconf("SC_PAGE_SIZE")
            if isinstance(pages, int) and isinstance(page_sz, int) and pages > 0 and page_sz > 0:
                return (pages * page_sz) / (1024**3)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _default_workers() -> int:
    """Default to 1 worker on <=8 GB RAM hosts (e.g. M1 Mac mini) to avoid swap thrashing."""
    ram = _total_ram_gb()
    return 1 if ram is not None and ram <= 8.5 else 2


def _check_disk_free_gb(path: Path | None = None, min_gb: float = MIN_DISK_GB) -> tuple[bool, float]:
    """Return (has_enough_space, free_gb) for the filesystem containing `path`."""
    target = Path(path) if path is not None else bughunt_home()
    probe = target if target.exists() else target.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free_gb = round(shutil.disk_usage(probe).free / (1024**3), 2)
    except OSError:
        return True, -1.0
    return free_gb >= min_gb, free_gb


SLOT_EMPTY_GRACE_SECS = 30.0


def _slot_lock_path(home_dir: Path | None = None) -> Path:
    """Resolve slot lock path compatible with tryout.py (`~/.greenlight-tryout/locks/slot-1.lock`)."""
    if home_dir is not None:
        return home_dir / "slot.lock"
    default_gl = (Path.home() / ".greenlight").resolve()
    env_gl = os.environ.get("GREENLIGHT_HOME")
    if env_gl and Path(env_gl).expanduser().resolve() != default_gl:
        return bughunt_home() / "slot.lock"
    return Path.home() / ".greenlight-tryout" / "locks" / "slot-1.lock"


@contextlib.contextmanager
def _acquire_slot_lock(lock_path: Path | None = None):
    """Acquire an atomic directory slot lock (compatible with tryout.py meta.json) with dead-PID reclaim."""
    from _gl import state_io  # noqa: PLC0415
    with state_io.try_acquire_slot_dir(lock_path or _slot_lock_path(), label="bughunt", orphan_secs=SLOT_EMPTY_GRACE_SECS) as ok:
        yield ok


def gc_bughunt_artifacts(
    home_dir: Path | None = None,
    tmp_dir: Path | None = None,
    max_age_days: int = RUN_RETENTION_DAYS,
    now: float | None = None,
) -> dict[str, int]:
    """Prune old nightly runs (>14d) and orphaned `gl-bughunt-wt-*` / `gl-bughunt-shots-*` temp dirs."""
    t_now = time.time() if now is None else now
    runs_cutoff = t_now - (max_age_days * 86400)
    tmp_cutoff = t_now - 86400
    pruned_runs, pruned_tmp = 0, 0
    runs_root = (home_dir or bughunt_home()) / "runs"
    if runs_root.is_dir():
        for entry in runs_root.iterdir():
            with contextlib.suppress(OSError):
                if entry.is_dir() and entry.stat().st_mtime < runs_cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    pruned_runs += 1
    scratch = tmp_dir or Path(tempfile.gettempdir())
    if scratch.is_dir():
        for entry in scratch.iterdir():
            if not entry.name.startswith(("gl-bughunt-wt-", "gl-bughunt-shots-")):
                continue
            with contextlib.suppress(OSError):
                if entry.is_dir() and entry.stat().st_mtime < tmp_cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    pruned_tmp += 1
    return {"runs_pruned": pruned_runs, "tmp_pruned": pruned_tmp}


def normalize_error(text: str) -> str:
    s = str(text or "").strip()
    for rx, repl in _NORM_PATTERNS:
        s = rx.sub(repl, s)
    return s[:220].strip()


def make_fingerprint(oracle: str, summary: str, where: str = "") -> str:
    key = f"{oracle}|{normalize_error(summary)}|{normalize_error(where)}"
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def score_finding(f: dict) -> int:
    """Compute deterministic priority score so the top-2 Draft PR selection picks highest-impact bugs."""
    base = ORACLE_SCORES.get(f.get("oracle", ""), 20)
    bonus = 0
    if f.get("reproducible"):
        bonus += 10
    if f.get("recent_commit_overlap"):
        bonus += 8
    fixtures = f.get("fixtures") or ([f["fixture"]] if f.get("fixture") else [])
    if any(fx in ("default", "empty") for fx in fixtures):
        bonus += 5
    if len(set(fixtures)) > 1:
        bonus += min(9, 3 * (len(set(fixtures)) - 1))
    return base + bonus


def make_finding(
    *,
    oracle: str,
    track: str,
    title: str,
    summary: str,
    fixture: str = "default",
    details: str = "",
    where: str = "",
    reproducible: bool = False,
    files: list | None = None,
    trace_path: str | None = None,
    screenshot_path: str | None = None,
    recent_commit_overlap: bool = False,
) -> dict:
    fp = make_fingerprint(oracle, summary, where)
    auto_pr = (oracle in HARD_ORACLES) and bool(reproducible)
    f = {
        "fingerprint": fp,
        "oracle": oracle,
        "track": track,
        "fixture": fixture,
        "fixtures": [fixture] if fixture else [],
        "title": title[:140],
        "summary": summary[:400],
        "details": details[:4000],
        "where": where[:160],
        "reproducible": bool(reproducible),
        "auto_pr": auto_pr,
        "files": list(files or []),
        "trace_path": str(trace_path) if trace_path else None,
        "screenshot_path": str(screenshot_path) if screenshot_path else None,
        "recent_commit_overlap": bool(recent_commit_overlap),
    }
    f["priority"] = score_finding(f)
    return f


def merge_and_rank_findings(findings: list[dict], recent_files: set[str] | None = None) -> list[dict]:
    """Merge duplicate findings discovered across tracks/fixtures and sort strictly by priority desc."""
    recent_files = recent_files or set()
    by_fp: dict[str, dict] = {}
    for raw in findings:
        f = dict(raw)
        fp = f.get("fingerprint") or make_fingerprint(f.get("oracle", ""), f.get("summary", ""), f.get("where", ""))
        f["fingerprint"] = fp
        if not f.get("recent_commit_overlap") and recent_files:
            hit_files = set(f.get("files") or [])
            where = f.get("where") or ""
            if (hit_files & recent_files) or any(Path(rf).name in where for rf in recent_files):
                f["recent_commit_overlap"] = True
        if fp not in by_fp:
            f["fixtures"] = sorted(set(f.get("fixtures") or ([f["fixture"]] if f.get("fixture") else [])))
            f["tracks"] = sorted({f.get("track", "unknown")})
            f["auto_pr"] = (f.get("oracle") in HARD_ORACLES) and bool(f.get("reproducible"))
            f["priority"] = score_finding(f)
            by_fp[fp] = f
        else:
            cur = by_fp[fp]
            cur["fixtures"] = sorted(set(cur.get("fixtures", [])) | set(f.get("fixtures") or ([f["fixture"]] if f.get("fixture") else [])))
            cur["tracks"] = sorted(set(cur.get("tracks", [])) | {f.get("track", "unknown")})
            cur["files"] = sorted(set(cur.get("files", [])) | set(f.get("files") or []))
            cur["reproducible"] = bool(cur.get("reproducible") or f.get("reproducible"))
            cur["recent_commit_overlap"] = bool(cur.get("recent_commit_overlap") or f.get("recent_commit_overlap"))
            if not cur.get("trace_path") and f.get("trace_path"):
                cur["trace_path"] = f["trace_path"]
            if not cur.get("verify_fingerprint") and f.get("verify_fingerprint"):
                cur["verify_fingerprint"] = f["verify_fingerprint"]
            if not cur.get("screenshot_path") and f.get("screenshot_path"):
                cur["screenshot_path"] = f["screenshot_path"]
            if len(f.get("details", "")) > len(cur.get("details", "")):
                cur["details"] = f["details"]
            cur["auto_pr"] = (cur.get("oracle") in HARD_ORACLES) and bool(cur.get("reproducible"))
            cur["priority"] = score_finding(cur)
    ranked = sorted(by_fp.values(), key=lambda x: (-x["priority"], x["fingerprint"]))
    return ranked


def select_pr_candidates(
    ranked_findings: list[dict],
    existing_fps: set[str] | None = None,
    known_fps: set[str] | None = None,
) -> list[dict]:
    """Return eligible, deduplicated findings in strict descending priority order."""
    skip = set(existing_fps or ()) | set(known_fps or ())
    return [
        f for f in ranked_findings
        if f.get("auto_pr") and f.get("fingerprint") not in skip
    ]


# ---------------------------------------------------------------------------
# Deduplication helpers (open PRs + known-issues.json)
# ---------------------------------------------------------------------------

def load_known_fingerprints(home_dir: Path | None = None) -> set[str]:
    p = (home_dir or bughunt_home()) / "known-issues.json"
    if not p.is_file():
        return set()
    try:
        data = json.loads(p.read_text())
        if isinstance(data, list):
            return {str(x) for x in data}
        if isinstance(data, dict):
            return {str(x) for x in data.get("fingerprints", [])}
    except (OSError, ValueError):
        pass
    return set()


def _gh_repo_args(repo_dir: Path = ROOT) -> list[str]:
    """Resolve `owner/repo` from `origin` so `gh` works even in multi-remote checkouts."""
    try:
        p = subprocess.run(["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=5)
        url = (p.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return []
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url)
    return ["-R", m.group(1)] if m else []


def _extract_pr_fingerprints(pr: dict[str, Any]) -> set[str]:
    fps: set[str] = set()
    fp_re = re.compile(r"bughunt-fingerprint:\s*([0-9a-f]{8,16})", re.I)
    branch_re = re.compile(r"bughunt/\d{4}-\d{2}-\d{2}-([0-9a-f]{8,16})")
    m = fp_re.search(pr.get("body") or "")
    if m:
        fps.add(m.group(1).lower())
    bm = branch_re.search(pr.get("headRefName") or "")
    if bm:
        fps.add(bm.group(1).lower())
    return fps


def fetch_open_pr_fingerprints(repo_dir: Path = ROOT) -> set[str]:
    """Fingerprints of every open bughunt PR (by body marker or `bughunt/` branch, labelled or not), so we never open a duplicate."""
    if not shutil.which("gh"):
        return set()
    try:
        p = subprocess.run(
            # No --label filter: a PR opened while the label was missing (#384/#387/#389) must still count.
            ["gh", "pr", "list", *_gh_repo_args(repo_dir), "--state", "open", "--limit", "200",
             "--json", "number,body,headRefName"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=20,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return set()
        prs = json.loads(p.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return set()
    fps: set[str] = set()
    for pr in prs:
        fps |= _extract_pr_fingerprints(pr)
    return fps


def load_suppression_ledger(home_dir: Path | None = None) -> dict[str, Any]:
    """Load `~/.greenlight/bughunt/ledger.json` tracking closed-unmerged Draft PR suppressions."""
    p = (home_dir or bughunt_home()) / "ledger.json"
    if not p.is_file():
        return {"suppressed": {}}
    try:
        data = json.loads(p.read_text())
        if isinstance(data, dict) and isinstance(data.get("suppressed"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"suppressed": {}}


def save_suppression_ledger(ledger: dict[str, Any], home_dir: Path | None = None) -> None:
    p = (home_dir or bughunt_home()) / "ledger.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    try:
        with open(tmp, "w") as fh:
            json.dump(ledger, fh, indent=2)
        os.replace(tmp, p)
    except OSError:
        tmp.unlink(missing_ok=True)


def _git_blob_sha(repo_dir: Path, rel_path: str) -> str | None:
    if not rel_path or rel_path.startswith("-") or ".." in Path(rel_path).parts:
        return None
    try:
        p = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", f"HEAD:{rel_path}"],
            capture_output=True, text=True, timeout=5,
        )
        return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _parse_iso_ts(val: str | None, fallback: float) -> float:
    if not val:
        return fallback
    try:
        return dt.datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return fallback


def _record_closed_pr_in_ledger(
    suppressed: dict[str, Any], pr: dict[str, Any], repo_dir: Path,
) -> bool:
    if pr.get("mergedAt"):
        return False
    raw_closed_at = pr.get("closedAt")
    if not raw_closed_at or not str(raw_closed_at).strip():
        return False
    fps = _extract_pr_fingerprints(pr)
    if not fps:
        return False
    closed_ts = _parse_iso_ts(str(raw_closed_at), -1.0)
    if closed_ts <= 0:
        return False
    files_map: dict[str, str] = {}
    for item in pr.get("files") or []:
        path = item.get("path") if isinstance(item, dict) else str(item)
        if not path or _is_test_file(path):
            continue
        blob = _git_blob_sha(repo_dir, path)
        if blob:
            files_map[path] = blob
    changed = False
    for fp in fps:
        prev = suppressed.get(fp)
        if not isinstance(prev, dict) or int(closed_ts) > int(prev.get("closed_at") or 0):
            suppressed[fp] = {
                "closed_at": int(closed_ts),
                "pr_number": pr.get("number"),
                "files": files_map,
                "reason": "closed_unmerged",
                "unsuppressed": False,
            }
            changed = True
    return changed


def sync_closed_pr_suppressions(
    repo_dir: Path = ROOT,
    home_dir: Path | None = None,
    ttl_days: int = SUPPRESSION_TTL_DAYS,
    now: float | None = None,
) -> set[str]:
    """Sync closed-unmerged nightly-bug-hunter PRs into `ledger.json` and return active suppressed fingerprints."""
    t_now = time.time() if now is None else now
    ledger = load_suppression_ledger(home_dir)
    suppressed = ledger.setdefault("suppressed", {})
    dirty = False
    # Labelled PRs, plus unlabelled ones (opened while the label was missing or refused) by their body marker.
    for flt in (["--label", PR_LABEL], ["--search", "bughunt-fingerprint in:body sort:created-desc"]):
        if not shutil.which("gh"):
            break
        try:
            p = subprocess.run(
                ["gh", "pr", "list", *_gh_repo_args(repo_dir), "--state", "closed", *flt,
                 "--limit", "50", "--json", "number,mergedAt,closedAt,body,headRefName,files"],
                cwd=str(repo_dir), capture_output=True, text=True, timeout=20,
            )
            if p.returncode == 0 and p.stdout.strip():
                for pr in json.loads(p.stdout):
                    if isinstance(pr, dict) and _record_closed_pr_in_ledger(suppressed, pr, repo_dir):
                        dirty = True
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    active: set[str] = set()
    expired: list[str] = []
    ttl_secs = ttl_days * 86400
    for fp, rec in list(suppressed.items()):
        if not isinstance(rec, dict):
            expired.append(fp)
            continue
        if t_now - float(rec.get("closed_at") or 0) >= ttl_secs:
            expired.append(fp)
            continue
        if rec.get("unsuppressed"):
            continue
        raw_files = rec.get("files")
        recorded_files: dict[str, Any] = raw_files if isinstance(raw_files, dict) else {}
        if any(_git_blob_sha(repo_dir, path) != blob for path, blob in recorded_files.items()):
            rec["unsuppressed"] = True
            dirty = True
            continue
        active.add(fp)
    for fp in expired:
        suppressed.pop(fp, None)
        dirty = True
    if dirty:
        save_suppression_ledger(ledger, home_dir)
    return active


# ---------------------------------------------------------------------------
# Recent commits helper (bridges Track B & priority scoring)
# ---------------------------------------------------------------------------

def get_recent_commits(repo_dir: Path = ROOT, since_hours: int = 72) -> tuple[list[dict], set[str]]:
    """Return (commits, changed_files) over the last `since_hours` hours."""
    try:
        p = subprocess.run(
            ["git", "-C", str(repo_dir), "log", f"--since={since_hours} hours ago",
             "--name-only", "--pretty=format:===%h\t%s"],
            capture_output=True, text=True, timeout=15,
        )
        if p.returncode != 0:
            return [], set()
    except (OSError, subprocess.SubprocessError):
        return [], set()

    commits: list[dict[str, Any]] = []
    files: set[str] = set()
    cur: dict[str, Any] | None = None
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("==="):
            sha, _, subj = line[3:].partition("\t")
            cur = {"sha": sha, "subject": subj, "files": []}
            commits.append(cur)
        elif cur is not None:
            cur["files"].append(line)
            files.add(line)
    return commits, files


# ---------------------------------------------------------------------------
# Track 0: Baseline test/lint/typecheck gate
# ---------------------------------------------------------------------------

def _python_cmd() -> list[str]:
    return ["uv", "run", "--no-project", "python"] if shutil.which("uv") else [sys.executable]


def fetch_open_pr_titles(repo_dir: Path = ROOT) -> list[str]:
    """Return titles of open nightly-bug-hunter PRs so Track B skips already-tracked issues."""
    if not shutil.which("gh"):
        return []
    try:
        p = subprocess.run(
            ["gh", "pr", "list", *_gh_repo_args(repo_dir), "--state", "open", "--label", PR_LABEL, "--json", "title"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=20,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return []
        return [str(pr.get("title") or "").strip() for pr in json.loads(p.stdout) if pr.get("title")]
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def _get_recent_diff_stat(repo_dir: Path, commits: list[dict], limit: int = 5) -> str:
    """Return compact `git show --stat` summaries for the newest commits to save Track B exploration turns."""
    chunks: list[str] = []
    for c in commits[:limit]:
        sha = str(c.get("sha") or "")
        if not sha:
            continue
        try:
            p = subprocess.run(
                ["git", "-C", str(repo_dir), "show", "--stat", "--format=%h %s", sha],
                capture_output=True, text=True, timeout=10,
            )
            if p.returncode == 0 and p.stdout.strip():
                chunks.append("\n".join(p.stdout.strip().splitlines()[:8]))
        except (OSError, subprocess.SubprocessError):
            continue
    return "\n\n".join(chunks)


def _pull_repo_if_clean(repo_dir: Path, base_ref: str) -> str:
    """Fast-forward `repo_dir` to `origin/<branch>` when clean and on the target branch."""
    branch = base_ref.split("/", 1)[1] if base_ref.startswith("origin/") else base_ref
    if branch in ("HEAD", ""):
        return "skip_head"
    if branch.startswith("-"):
        return "pull_failed"
    try:
        cur = subprocess.run(["git", "-C", str(repo_dir), "symbolic-ref", "--short", "HEAD"], capture_output=True, text=True, timeout=10)
        if cur.returncode != 0 or cur.stdout.strip() != branch:
            return "skip_branch"
        st = subprocess.run(["git", "-C", str(repo_dir), "status", "--porcelain"], capture_output=True, text=True, timeout=10)
        if st.returncode != 0 or st.stdout.strip():
            return "skip_dirty"
        pull = subprocess.run(["git", "-C", str(repo_dir), "pull", "--ff-only", "--", "origin", f"refs/heads/{branch}"], capture_output=True, text=True, timeout=30)
        return "pulled" if pull.returncode == 0 else "pull_failed"
    except (OSError, subprocess.SubprocessError):
        return "pull_failed"


def _detect_playwright_node_path(repo_dir: Path = ROOT) -> str | None:
    """Locate a `node_modules` directory providing `playwright-core` if not already on default NODE_PATH."""
    if not shutil.which("node"):
        return None
    env_np = os.environ.get("NODE_PATH")
    if env_np and subprocess.run(["node", "-e", "require.resolve('playwright-core')"], capture_output=True).returncode == 0:
        return env_np
    return _bq._detect_reaper_node_path(repo_dir)


def _playwright_env(repo_dir: Path = ROOT) -> dict[str, str]:
    env = dict(os.environ)
    if not env.get("NODE_PATH"):
        found = _detect_playwright_node_path(repo_dir)
        if found:
            env["NODE_PATH"] = found
    return env


def _has_playwright(repo_dir: Path = ROOT) -> bool:
    if not shutil.which("node"):
        return False
    p = subprocess.run(["node", "-e", "require.resolve('playwright-core')"], env=_playwright_env(repo_dir), capture_output=True)
    return p.returncode == 0


def _has_playwright_browser(browser: str, repo_dir: Path = ROOT) -> bool:
    if browser not in ("chromium", "webkit") or not shutil.which("node"):
        return False
    js = f"const fs=require('fs'), p=require('playwright-core')[{json.dumps(browser)}].executablePath(); process.exit(fs.existsSync(p)?0:1)"
    p = subprocess.run(["node", "-e", js], env=_playwright_env(repo_dir), capture_output=True)
    return p.returncode == 0


def _is_test_file(path: str) -> bool:
    """True for Python/JS tests under `tests/` or Swift tests under `app/Tests/*.swift`."""
    return path.startswith("tests/") or (path.startswith("app/Tests/") and path.endswith(".swift"))


# Well above what each suite takes (test-py: about 13 min), as a busy Mac runs slower and queues test runs.
SUITE_SECS = {"test-py": 2400, "test-js": 900, "test-webkit": 900, "typecheck": 600, "test-swift": 900, "test-ui": 900}
# uv couldn't download: a Mac that wakes at 2:30 often has no network yet.
_NO_NETWORK = re.compile(r"Request failed after \d+ retries|network was disabled")


def _run_check(cmd: list[str], repo_dir: Path, env: dict[str, str], timeout: int) -> tuple[int, str]:
    """(exit code, output) of one baseline check: 124 when it ran out of time, 127 when it couldn't start."""
    try:
        p = subprocess.run(cmd, cwd=str(repo_dir), env=env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + "\n" + p.stderr).strip()
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, f"Timed out after {timeout}s\n{out}"
    except OSError as e:
        return 127, str(e)


def _check_twice(cmd: list[str], repo_dir: Path, env: dict[str, str], timeout: int) -> tuple[int, str, bool, str]:
    """(exit code, what happened, whether main is really broken, output) of a check, run again when it fails.

    Without a network the second run uses what uv has cached, and its result is the one that counts."""
    rc, out = _run_check(cmd, repo_dir, env, timeout)
    if rc not in (0, 124, 127):
        offline = bool(_NO_NETWORK.search(out))
        rc2, out2 = _run_check(cmd, repo_dir, {**env, "UV_OFFLINE": "1"} if offline else env, timeout)
        if offline:
            rc, out = rc2, out2
        elif rc2 == 0:
            return rc, "failed once, then passed", False, out
    if rc == 124:
        return rc, f"didn't finish in {timeout // 60} min", False, out
    if rc and _NO_NETWORK.search(out):
        return rc, "couldn't run without a network", False, out
    return rc, f"failed on main (exit {rc})", True, out


def run_baseline(repo_dir: Path = ROOT) -> list[dict]:
    """Run existing lint, safety, unit, JS (Chromium + WebKit), typecheck, Swift, and UI tests."""
    findings = []
    env = _playwright_env(repo_dir)
    py = _python_cmd()
    checks: list[tuple[str, list[str], int]] = []
    if shutil.which("ruff"):
        checks.append(("ruff-lint", ["ruff", "check", "scripts/", "tests/", "app/kokoro.py"], 120))
    if shutil.which("shellcheck"):
        sh_targets = [
            *(str(p.relative_to(repo_dir)) for p in sorted((repo_dir / "app").glob("*.sh"))),
            *(str(p.relative_to(repo_dir)) for p in sorted((repo_dir / "scripts").glob("*.sh"))),
            *(rel for rel in (".githooks/pre-commit", ".githooks/pre-push") if (repo_dir / rel).is_file()),
        ]
        if sh_targets:
            checks.append(("shellcheck", ["shellcheck", "-S", "warning", *sh_targets], 60))
    checks.extend([
        ("safety-check", [*py, "scripts/check_safety.py"], 60),
        ("tokens-check", [*py, "scripts/tokens.py", "check"], 60),
        ("icons-check", [*py, "scripts/icons.py", "check"], 60),
        ("js-lint", [*py, "scripts/js_lint.py"], 60),
        ("test-py", ["make", "test-py"], SUITE_SECS["test-py"]),
    ])
    if _has_playwright(repo_dir):
        checks.append(("test-js", ["make", "test-js"], SUITE_SECS["test-js"]))
        if _has_playwright_browser("webkit", repo_dir):
            checks.append(("test-webkit", ["make", "test-webkit"], SUITE_SECS["test-webkit"]))
    if sys.platform == "darwin":
        checks.append(("swift-typecheck", ["make", "typecheck"], SUITE_SECS["typecheck"]))
        checks.append(("test-swift", ["make", "test-swift"], SUITE_SECS["test-swift"]))
        checks.append(("test-ui", ["make", "test-ui"], SUITE_SECS["test-ui"]))

    with diag.span("bughunt", phase="baseline"):
        for name, cmd, timeout in checks:
            rc, outcome, broken, out = _check_twice(cmd, repo_dir, env, timeout)
            if rc != 0:
                findings.append(make_finding(
                    oracle="baseline_regression",
                    track="baseline",
                    fixture="baseline",
                    title=f"Baseline check `{name}` {outcome}",
                    summary=f"Command `{' '.join(cmd)}` {outcome}",
                    details="\n".join(out.splitlines()[-40:]),
                    where=name,
                    reproducible=broken,
                ))
    return findings


# ---------------------------------------------------------------------------
# Track A: Isolated --uitest Chaos Fuzzer, Perf Soak, Replay & Trace Shrinker
# ---------------------------------------------------------------------------

_DISCOVER_CLICKABLES_JS = """(() => {
  const sels = [];
  const els = document.querySelectorAll('button, [role="button"], .cell, .tab, .pill, [data-action]');
  for (const el of els) {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    const style = getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || style.pointerEvents === 'none') continue;
    if (el.disabled) continue;
    if (el.id) { sels.push('#' + CSS.escape(el.id)); continue; }
    const act = el.getAttribute('data-action');
    if (act) { sels.push(`[data-action="${act.replace(/"/g, '')}"]`); continue; }
    const name = el.getAttribute('data-name');
    if (name && el.classList.contains('cell')) { sels.push(`.cell[data-name="${name.replace(/"/g, '')}"]`); continue; }
    if (el.classList.contains('tab') && el.dataset.id) { sels.push(`.tab[data-id="${el.dataset.id.replace(/"/g, '')}"]`); continue; }
  }
  return [...new Set(sels)].slice(0, 40);
})()"""

_DISCOVER_INPUTS_JS = """(() => {
  const sels = [];
  for (const el of document.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea')) {
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.height < 10) continue;
    const style = getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || el.disabled || el.readOnly) continue;
    if (el.id) sels.push('#' + CSS.escape(el.id));
    else if (el.className && typeof el.className === 'string') {
      const cls = el.className.trim().split(/\\s+/)[0];
      if (cls) sels.push(el.tagName.toLowerCase() + '.' + CSS.escape(cls));
    }
  }
  return [...new Set(sels)].slice(0, 15);
})()"""

_LAYOUT_CHECK_JS = """(() => {
  const issues = [];
  const vw = window.innerWidth, vh = window.innerHeight;
  if (vw > 0 && document.documentElement.scrollWidth > vw + 48) {
    issues.push(`horizontal overflow: scrollWidth=${document.documentElement.scrollWidth} > innerWidth=${vw}`);
  }
  const main = document.querySelector('#main, #term, body');
  if (main) {
    const r = main.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) issues.push(`collapsed root container ${main.id || 'body'}`);
  }
  const dock = document.getElementById('dock');
  if (dock && !dock.hidden) {
    const dr = dock.getBoundingClientRect();
    if (dr.width > 0) {
      const ep = document.querySelector('#main .empty .ep');
      if (ep && ep.getBoundingClientRect().right > dr.left + 2) {
        issues.push(`empty state clipped under #dock: right=${Math.round(ep.getBoundingClientRect().right)} > dockLeft=${Math.round(dr.left)}`);
      }
    }
  }
  const h1 = document.querySelector('.ht h1'), ht = document.querySelector('.ht');
  if (h1 && ht && h1.getBoundingClientRect().right > ht.getBoundingClientRect().right + 4) {
    issues.push(`workspace title h1 overflow: right=${Math.round(h1.getBoundingClientRect().right)} > container=${Math.round(ht.getBoundingClientRect().right)}`);
  }
  return issues;
})()"""

_SPINNER_STUCK_JS = """(() => {
  const stuck = [];
  if (window.ui && ui.page && ui.page.loading) stuck.push('workspace page still loading');
  if (window.ui && ui.ask) {
    for (const [k, st] of Object.entries(ui.ask)) {
      if (st && st.loading) stuck.push(`ask(${k}) still loading`);
      if (st && st.sending) stuck.push(`answer(${k}) still sending`);
    }
  }
  if (window.ui && ui.out && !ui.out.loaded) stuck.push('all-output transcript still loading');
  return stuck;
})()"""

_CONTRAST_CHECK_JS = """(() => {
  const parseRGB = s => {
    const m = String(s || '').match(/rgba?\\(\\s*([\\d.]+)\\s*,\\s*([\\d.]+)\\s*,\\s*([\\d.]+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/i);
    return m ? [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]] : null;
  };
  const blend = (fg, bg) => {
    const a = fg[3];
    return [fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a), 1];
  };
  const dark = document.documentElement.dataset.appearance === 'dark'
    || (document.documentElement.dataset.appearance !== 'light' && window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches);
  const rootBg = dark ? [20, 20, 22, 1] : [255, 255, 255, 1];
  const effectiveBg = el => {
    const stack = [];
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      const c = parseRGB(getComputedStyle(n).backgroundColor);
      if (c && c[3] > 0.01) { stack.push(c); if (c[3] >= 0.99) break; }
    }
    let bg = rootBg;
    for (let i = stack.length - 1; i >= 0; i--) bg = blend(stack[i], bg);
    return bg;
  };
  const lum = c => {
    const ch = [c[0], c[1], c[2]].map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
  };
  const issues = [];
  for (const el of document.querySelectorAll('.hx .body, button, .pill, .badge, .chip, .tab, .btn, a, h1, h2')) {
    if (issues.length >= 5) break;
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) continue;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) < 0.05 || el.disabled) continue;
    const txt = (el.textContent || '').trim();
    if (!txt) continue;
    const fgRaw = parseRGB(st.color);
    if (!fgRaw || fgRaw[3] < 0.05) continue;
    const bg = effectiveBg(el);
    const fg = fgRaw[3] < 0.99 ? blend(fgRaw, bg) : fgRaw;
    const l1 = lum(fg), l2 = lum(bg);
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    if (ratio < 2.5) {
      const cls = (typeof el.className === 'string' && el.className.trim()) ? '.' + el.className.trim().split(/\\s+/)[0] : '';
      const tag = el.tagName.toLowerCase() + (el.id ? '#' + el.id : cls);
      issues.push(`low contrast (${ratio.toFixed(2)}:1 < 2.5:1) on ${tag} "${txt.slice(0, 24)}"`);
    }
  }
  return issues;
})()"""

_DOM_CHURN_TAG_JS = """(() => {
  const refs = [];
  for (const el of document.querySelectorAll('button, .cell, .row, .tab, input, textarea')) {
    if (refs.length >= 8) break;
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.height < 10) continue;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    refs.push(el);
  }
  window.__glChurnRefs = refs;
  return refs.length;
})()"""

_DOM_CHURN_CHECK_JS = """(() => {
  const refs = Array.isArray(window.__glChurnRefs) ? window.__glChurnRefs : [];
  delete window.__glChurnRefs;
  return {total: refs.length, detached: refs.filter(el => !el.isConnected).length};
})()"""


def _is_expected_chaos_forge_error(ev: dict[str, Any], fixture: str) -> bool:
    """Under the chaos fixture, stub glab/gh CLIs intentionally return rate-limit 429 failures."""
    if fixture != "chaos" or ev.get("comp") not in ("dash", "greenlight"):
        return False
    return ev.get("err") == "RuntimeError" and ev.get("msg_class") == "rate_limit"


def _read_isolated_diag_errors(home: Path, fixture: str = "default") -> list[dict]:
    """Read isolated $GREENLIGHT_HOME/diag/{events,app}.jsonl for hangs, uncaught errors, dash_errors."""
    hits = []
    for fname in ("events.jsonl", "app.jsonl"):
        p = home / "diag" / fname
        if not p.is_file():
            continue
        try:
            lines = p.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("kind")
            if kind == "hang":
                hits.append({
                    "oracle": "hang",
                    "summary": f"Main-thread hang ({ev.get('secs')}s) in {ev.get('comp', 'app')}",
                    "where": str(ev.get("where") or ev.get("comp") or "app"),
                    "details": json.dumps(ev),
                })
            elif kind in ("uncaught", "dash_error"):
                if _is_expected_chaos_forge_error(ev, fixture):
                    continue
                where = ev.get("where")
                where_s = where[-1] if isinstance(where, list) and where else str(where or ev.get("comp") or "")
                hits.append({
                    "oracle": "python_exception",
                    "summary": f"{kind}: {ev.get('err', 'error')} ({ev.get('msg_class', 'other')}) in {ev.get('comp', '?')}",
                    "where": where_s,
                    "details": json.dumps(ev),
                })
            elif kind == "js_error":
                hits.append({
                    "oracle": "js_error",
                    "summary": f"App-logged js_error on {ev.get('page', 'unknown')}",
                    "where": str(ev.get("page") or "webview"),
                    "details": json.dumps(ev),
                })
    return hits


def _surface_source_and_window(surface: str) -> tuple[str, str, str]:
    """Map any UITest WebView surface key (dashboard, terminal, stage, canvas, l1:*, view:*, term:*) to (source, win, tag)."""
    safe_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", surface).strip("_") or "webview"
    if surface == "dashboard":
        return "app/dashboard.html", "dashboard", safe_tag
    if surface == "terminal" or surface.startswith("term:"):
        return "app/terminal.html", surface, safe_tag
    if surface == "stage" or surface.endswith(":stage"):
        win = surface[:-6] if surface.endswith(":stage") else "active"
        return "app/stage.html", win, safe_tag
    if surface == "canvas" or surface.endswith(":canvas"):
        win = surface[:-7] if surface.endswith(":canvas") else "active"
        return "app/stage.html", win, safe_tag
    if surface.startswith(("l1:", "view:")):
        return "app/dashboard.html", surface, safe_tag
    return f"app/{surface}.html", "active", safe_tag


def _collect_web_findings(
    sess: uitest.UITestSession, st: dict[str, Any], fixture: str, track: str,
    seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for surface, errs in (st.get("webErrors") or {}).items():
        if not isinstance(errs, list):
            continue
        src_file, win_name, tag = _surface_source_and_window(str(surface))
        for err in errs:
            norm = normalize_error(err)
            key = f"js:{surface}:{norm}"
            if key not in seen_keys:
                seen_keys.add(key)
                shot = _maybe_snap(sess, shot_dir, f"{fixture}-{tag}-jserr.png", win_name)
                found.append(make_finding(
                    oracle="js_error", track=track, fixture=fixture,
                    title=f"Uncaught JS error in `{surface}` ({fixture}): {norm[:80]}",
                    summary=f"[{surface}] {err}", where=src_file,
                    files=[src_file], screenshot_path=shot, reproducible=False,
                ))
    for surface, errs in (st.get("consoleErrors") or {}).items():
        if not isinstance(errs, list):
            continue
        src_file, _, _ = _surface_source_and_window(str(surface))
        for err in errs:
            norm = normalize_error(err)
            key = f"console:{surface}:{norm}"
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(make_finding(
                    oracle="console_error", track=track, fixture=fixture,
                    title=f"console.error in `{surface}` ({fixture}): {norm[:80]}",
                    summary=f"[{surface}] console.error: {err}", where=src_file,
                    files=[src_file], reproducible=False,
                ))
    return found


def _extract_crash_excerpt(log_text: str, max_chars: int = 3500) -> str:
    """Keep the exception reason + top stack frames instead of tail-truncating to AppKit boilerplate."""
    if len(log_text) <= max_chars:
        return log_text
    matches = list(_CRASH_HEADER_RE.finditer(log_text))
    if matches:
        start = max(0, matches[-1].start() - 200)
        head_budget = max_chars - 500
        excerpt = log_text[start : start + head_budget]
        if start + head_budget < len(log_text):
            tail = log_text[-450:]
            return f"{excerpt}\n... [truncated] ...\n{tail}"
        return excerpt
    head = log_text[:1200]
    tail = log_text[-(max_chars - 1250) :]
    return f"{head}\n... [truncated] ...\n{tail}"


def _settle_if_exiting(sess: uitest.UITestSession, wait_secs: float = 0.3) -> bool:
    """Give a crashing child a brief moment to report its exit code; return True if dead."""
    if not sess.is_alive():
        return True
    proc = getattr(sess, "proc", None)
    if proc is not None and hasattr(proc, "wait"):
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=wait_secs)
    return not sess.is_alive()


def _record_crash_finding(
    sess: uitest.UITestSession, fixture: str, track: str, seen_keys: set[str],
) -> list[dict[str, Any]]:
    rc = sess.proc.returncode if sess.proc else -1
    key = f"crash:{rc}"
    if key in seen_keys:
        return []
    seen_keys.add(key)
    log_p = sess.root / "app.log"
    log_excerpt = _extract_crash_excerpt(log_p.read_text(errors="replace")) if log_p.is_file() else ""
    return [make_finding(
        oracle="crash", track=track, fixture=fixture,
        title=f"Greenlight exited unexpectedly under `{fixture}` fixture (rc={rc})",
        summary=f"Greenlight --uitest process exited unexpectedly with code {rc}",
        details=log_excerpt, where="app", reproducible=False,
    )]


def _collect_xss_and_diag_findings(
    sess: uitest.UITestSession, fixture: str, track: str, seen_keys: set[str],
    surfaces: tuple[str, ...] = ("dashboard", "terminal"),
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for surface in surfaces:
        try:
            pwn = sess.eval(surface, "window.__pwned || null", record=False)
        except (OSError, ValueError):
            break
        if pwn.get("ok") and pwn.get("result"):
            key = f"xss:{surface}"
            if key not in seen_keys:
                seen_keys.add(key)
                src_file, _, _ = _surface_source_and_window(surface)
                found.append(make_finding(
                    oracle="security", track=track, fixture=fixture,
                    title=f"XSS executed in `{surface}` WKWebView ({fixture})",
                    summary=f"window.__pwned became truthy ({pwn['result']}) in {surface}",
                    where=src_file, files=[src_file], reproducible=True,
                ))
    if sess.home:
        for ev in _read_isolated_diag_errors(sess.home, fixture=fixture):
            key = f"diag:{ev['oracle']}:{normalize_error(ev['summary'])}"
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(make_finding(
                    oracle=ev["oracle"], track=track, fixture=fixture,
                    title=f"{ev['oracle']} under `{fixture}`: {ev['summary'][:80]}",
                    summary=ev["summary"], details=ev["details"], where=ev["where"], reproducible=False,
                ))
    return found


def _active_xss_surfaces(st: dict[str, Any]) -> tuple[str, ...]:
    surfaces: list[str] = ["dashboard", "terminal"]
    dom_nodes = (st.get("metrics") or {}).get("domNodes")
    if isinstance(dom_nodes, dict):
        for name, count in dom_nodes.items():
            if name not in surfaces and isinstance(count, int | float) and count > 0:
                surfaces.append(str(name))
    return tuple(surfaces)


def _check_session_oracles(
    sess: uitest.UITestSession, fixture: str, track: str, seen_keys: set[str],
    shot_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Poll a live --uitest session for crashes, JS/console errors, XSS, diag errors, and metrics."""
    new_findings: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    if not sess.is_alive():
        new_findings.extend(_record_crash_finding(sess, fixture, track, seen_keys))
        return new_findings, metrics

    t0 = time.monotonic()
    try:
        st = sess.state()
    except (OSError, ValueError) as e:
        if _settle_if_exiting(sess):
            new_findings.extend(_record_crash_finding(sess, fixture, track, seen_keys))
            return new_findings, metrics
        key = f"hang:rpc:{type(e).__name__}"
        if key not in seen_keys:
            seen_keys.add(key)
            new_findings.append(make_finding(
                oracle="hang", track=track, fixture=fixture,
                title=f"Greenlight UI RPC stalled/disconnected under `{fixture}` fixture",
                summary=f"RPC state() failed: {type(e).__name__}: {e}",
                where="UITestServer", reproducible=False,
            ))
        return new_findings, metrics
    rpc_ms = round((time.monotonic() - t0) * 1000.0, 1)

    if st.get("ok"):
        metrics = dict(st.get("metrics") or {})
        metrics["rpcMs"] = rpc_ms
        if rpc_ms > 2500.0 and "hang:slow_rpc" not in seen_keys:
            seen_keys.add("hang:slow_rpc")
            new_findings.append(make_finding(
                oracle="hang", track=track, fixture=fixture,
                title=f"Main-thread stall: state() RPC took {rpc_ms}ms on `{fixture}`",
                summary=f"UITest state() RPC blocked main thread for {rpc_ms}ms (>2500ms)",
                where="main-thread", reproducible=False,
            ))
        new_findings.extend(_collect_web_findings(sess, st, fixture, track, seen_keys, shot_dir))
        new_findings.extend(
            _collect_xss_and_diag_findings(sess, fixture, track, seen_keys, surfaces=_active_xss_surfaces(st))
        )
    return new_findings, metrics


def _maybe_snap(sess: uitest.UITestSession, shot_dir: Path | None, name: str, window: str = "active") -> str | None:
    if shot_dir is None:
        return None
    try:
        shot_dir.mkdir(parents=True, exist_ok=True)
        out = shot_dir / name
        r = sess.screenshot(out, window=window)
        return str(out) if r.get("ok") else None
    except (OSError, ValueError):
        return None


def _collect_layout_issues(
    sess: uitest.UITestSession, page: str, fixture: str, tag: str, seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    r = sess.eval(page, _LAYOUT_CHECK_JS, record=False)
    issues = r.get("result") if r.get("ok") and isinstance(r.get("result"), list) else []
    hits: list[dict[str, Any]] = []
    for iss in issues:
        key = f"layout:{page}:{iss}"
        if key not in seen_keys:
            seen_keys.add(key)
            shot = _maybe_snap(sess, shot_dir, f"{fixture}-{page}-layout-{tag}.png", page)
            hits.append(make_finding(
                oracle="layout_issue", track="fuzz", fixture=fixture,
                title=f"Layout anomaly in `{page}` ({fixture}): {iss[:80]}",
                summary=f"[{page}] {iss}", where=f"app/{page}.html",
                files=[f"app/{page}.html"], screenshot_path=shot, reproducible=False,
            ))
    return hits


def _collect_contrast_issues(
    sess: uitest.UITestSession, page: str, fixture: str, theme: str, seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    """Deterministic WCAG contrast check (<2.5:1 unreadable foreground/background) reported as digest-only visual_issue."""
    r = sess.eval(page, _CONTRAST_CHECK_JS, record=False)
    issues = r.get("result") if r.get("ok") and isinstance(r.get("result"), list) else []
    hits: list[dict[str, Any]] = []
    src_file, win_name, tag = _surface_source_and_window(page)
    for iss in issues:
        key = f"contrast:{page}:{theme}:{iss}"
        if key not in seen_keys:
            seen_keys.add(key)
            shot = _maybe_snap(sess, shot_dir, f"{fixture}-{tag}-contrast-{theme}.png", win_name)
            hits.append(make_finding(
                oracle="visual_issue", track="fuzz", fixture=fixture,
                title=f"Low contrast in `{page}` ({fixture}/{theme}): {str(iss)[:75]}",
                summary=f"[{page}/{theme}] {iss}", where=src_file,
                files=[src_file], screenshot_path=shot, reproducible=False,
            ))
    return hits


def _check_dom_churn(
    sess: uitest.UITestSession, page: str, fixture: str, seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    """Verify key interactive DOM nodes survive rapid `rescan` ticks without full-DOM replacement flicker."""
    tagged = sess.eval(page, _DOM_CHURN_TAG_JS, record=False)
    count = tagged.get("result") if tagged.get("ok") and isinstance(tagged.get("result"), int) and not isinstance(tagged.get("result"), bool) else 0
    if count < 3:
        return []
    sess.action("rescan")
    time.sleep(0.1)
    sess.action("rescan")
    time.sleep(0.15)
    chk = sess.eval(page, _DOM_CHURN_CHECK_JS, record=False)
    res = chk.get("result") if chk.get("ok") and isinstance(chk.get("result"), dict) else {}
    total = res.get("total", 0)
    detached = res.get("detached", 0)
    if isinstance(total, int) and isinstance(detached, int) and total >= 3 and detached >= 3 and detached * 2 >= total:
        key = f"dom_churn:{page}:{fixture}"
        if key not in seen_keys:
            seen_keys.add(key)
            src_file, win_name, tag = _surface_source_and_window(page)
            shot = _maybe_snap(sess, shot_dir, f"{fixture}-{tag}-dom-churn.png", win_name)
            return [make_finding(
                oracle="layout_issue", track="fuzz", fixture=fixture,
                title=f"DOM identity churn across rescan on `{page}` ({detached}/{total} replaced)",
                summary=f"[{page}] {detached}/{total} visible interactive DOM nodes detached during rapid rescan",
                where=src_file, files=[src_file], screenshot_path=shot, reproducible=False,
            )]
    return []


def _run_theme_and_stability_flows(
    sess: uitest.UITestSession, fixture: str, seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    """Run Light<->Dark appearance sweep (layout + contrast) and rapid-rescan DOM stability probe."""
    hits: list[dict[str, Any]] = []
    try:
        for mode in ("light", "dark"):
            sess.action("setAppearance", mode=mode)
            time.sleep(0.12)
            hits.extend(_collect_layout_issues(sess, "dashboard", fixture, f"theme-{mode}", seen_keys, shot_dir))
            hits.extend(_collect_contrast_issues(sess, "dashboard", fixture, mode, seen_keys, shot_dir))
    finally:
        with contextlib.suppress(OSError, ValueError):
            sess.action("setAppearance", mode="system")
    hits.extend(_check_dom_churn(sess, "dashboard", fixture, seen_keys, shot_dir))
    return hits


def _run_fixture_specific_flows(
    sess: uitest.UITestSession, fixture: str, seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    """Run targeted journeys for dual-host SSH recovery, rich-forge harness modes, and default relaunch persistence."""
    hits: list[dict[str, Any]] = []
    if fixture == "dual-host" and hasattr(sess, "set_ssh_mode"):
        try:
            sess.set_ssh_mode("exit255")
            sess.action("rescan")
            time.sleep(0.2)
            if not sess.is_alive():
                hits.extend(_record_crash_finding(sess, fixture, "fuzz", seen_keys))
                return hits
            sess.set_ssh_mode("ok")
            sess.action("rescan")
            time.sleep(0.2)
            f_rec, _ = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
            hits.extend(f_rec)
        finally:
            with contextlib.suppress(OSError, ValueError):
                sess.set_ssh_mode("ok")
    elif fixture == "rich-forge" and hasattr(sess, "set_harness_mode"):
        try:
            for mode, prompt in (("approval", "uitest-approval"), ("quota", "status"), ("ok", None)):
                sess.set_harness_mode(mode)
                sess.action("sendChat", text=prompt) if prompt else sess.action("rescan")
                time.sleep(0.2)
                f_rf, _ = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
                hits.extend(f_rf)
        finally:
            with contextlib.suppress(OSError, ValueError):
                sess.set_harness_mode("ok")
    elif fixture == "default" and hasattr(sess, "relaunch") and getattr(sess, "suite", None):
        sess.relaunch()
        with contextlib.suppress(Exception):
            sess.wait_for("dashboard", "Boolean(document.querySelector('#main'))", timeout=10)
        f_rel, _ = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
        hits.extend(f_rel)
    return hits


def _run_scripted_flows(
    sess: uitest.UITestSession, fixture: str, seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    """Deterministic UI journeys (layout, theme/contrast, DOM churn, workspace page, fixture/relaunch) before fuzzing."""
    hits: list[dict[str, Any]] = []
    try:
        # 1. Narrow viewport layout check (catches empty-state / rail overlap deterministically)
        sess.action("resize", window="dashboard", width=700, height=600)
        time.sleep(0.15)
        hits.extend(_collect_layout_issues(sess, "dashboard", fixture, "narrow700", seen_keys, shot_dir))
        sess.action("resize", window="dashboard", width=1300, height=900)

        # 2. Light<->Dark theme sweep (layout + WCAG contrast) & rapid-rescan DOM stability check
        hits.extend(_run_theme_and_stability_flows(sess, fixture, seen_keys, shot_dir))

        # 3. Open first workspace page (if any) and verify loading spinners resolve cleanly
        first = sess.eval("dashboard", "(window.ui && ui.snap && ui.snap.pucks && ui.snap.pucks[0]) ? ui.snap.pucks[0].name : null", record=False)
        ws_name = first.get("result") if first.get("ok") else None
        if isinstance(ws_name, str) and ws_name:
            sess.eval("dashboard", f"openPage({json.dumps(ws_name)})")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                st_r = sess.eval("dashboard", _SPINNER_STUCK_JS, record=False)
                if st_r.get("ok") and st_r.get("result") == []:
                    break
                time.sleep(0.2)
            st_end = sess.eval("dashboard", _SPINNER_STUCK_JS, record=False)
            stuck = st_end.get("result") if st_end.get("ok") and isinstance(st_end.get("result"), list) else []
            for msg in stuck:
                key = f"hang:spinner:{msg}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    shot = _maybe_snap(sess, shot_dir, f"{fixture}-stuck-spinner.png", "dashboard")
                    hits.append(make_finding(
                        oracle="hang", track="fuzz", fixture=fixture,
                        title=f"Unresolved UI spinner on `{fixture}`: {msg}",
                        summary=f"Workspace page spinner remained stuck >5s ({msg})",
                        where="app/Sources/App.swift", files=["app/Sources/App.swift", "app/dashboard.html"],
                        screenshot_path=shot, reproducible=False,
                    ))
            hits.extend(_collect_layout_issues(sess, "dashboard", fixture, "page", seen_keys, shot_dir))
            sess.eval("dashboard", "window.closePage && closePage()")

        # 4. Fixture-specific recovery/mode journeys (dual-host SSH, rich-forge harness, default relaunch)
        hits.extend(_run_fixture_specific_flows(sess, fixture, seen_keys, shot_dir))
    except (OSError, ValueError):
        pass
    return hits


def _run_fuzz_step(
    sess: uitest.UITestSession, rng: random.Random, active_page: str,
    fixture: str, step_idx: int, seen_keys: set[str], shot_dir: Path | None,
) -> tuple[str, list[dict[str, Any]]]:
    """Execute one randomized UI action; returns (updated_active_page, layout_findings)."""
    roll = rng.random()
    layout_hits: list[dict[str, Any]] = []
    if roll < 0.22:
        fl = rng.choice(("pipe", "basement", "center"))
        sess.action("floor", to=fl)
        return ("dashboard" if fl == "center" else "terminal"), layout_hits
    if roll < 0.34:
        w, h = rng.choice(DEFAULT_VIEWPORTS)
        win = "dashboard" if active_page == "dashboard" else "terminal"
        sess.action("resize", window=win, width=w, height=h)
    elif roll < 0.44:
        act = rng.choice(("toggleChat", "openSettings", "closeSettings", "rescan", "openPalette", "closePalette", "chatClear"))
        sess.action(act)
    elif roll < 0.50:
        sess.action("sendChat", text=rng.choice(("what should I work on next?", "highlight auth", "status")))
    elif roll < 0.78:
        r = sess.eval(active_page, _DISCOVER_CLICKABLES_JS, record=False)
        sels = r.get("result") if r.get("ok") and isinstance(r.get("result"), list) else []
        if sels:
            sess.click(active_page, rng.choice(sels))
    elif roll < 0.92:
        r = sess.eval(active_page, _DISCOVER_INPUTS_JS, record=False)
        sels = r.get("result") if r.get("ok") and isinstance(r.get("result"), list) else []
        if sels:
            sess.type_text(active_page, rng.choice(sels), rng.choice(FUZZ_INPUTS))
    else:
        layout_hits.extend(_collect_layout_issues(sess, active_page, fixture, str(step_idx), seen_keys, shot_dir))
    return active_page, layout_hits


def _check_tmux_leak(tmux_sock: str | None, fixture: str) -> list[dict[str, Any]]:
    if not tmux_sock:
        return []
    try:
        cp = subprocess.run(["tmux", "-L", tmux_sock, "list-sessions"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if cp.returncode == 0 and cp.stdout.strip():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["tmux", "-L", tmux_sock, "kill-server"], capture_output=True, timeout=5)
        return [make_finding(
            oracle="process_leak", track="fuzz", fixture=fixture,
            title=f"Isolated tmux server survived quit() on `{fixture}`",
            summary=f"tmux -L {tmux_sock} still had live sessions after clean quit",
            details=cp.stdout, where="scripts/uitest.py", reproducible=True,
        )]
    return []


def _tag_trigger_step(items: list[dict[str, Any]], step_idx: int) -> list[dict[str, Any]]:
    for item in items:
        item.setdefault("trigger_step", step_idx)
    return items


def fuzz_session(
    fixture: str = "default",
    seed: int = 42,
    steps: int = 60,
    binary: Path | None = None,
    run_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Run a seeded deterministic monkey session on one isolated --uitest instance.

    Returns (findings, trace_steps, summary_metrics).
    """
    rng = random.Random(seed)
    seen_keys: set[str] = set()
    findings: list[dict[str, Any]] = []
    metrics_samples: list[dict[str, Any]] = []
    shot_dir = (run_dir / "screenshots") if run_dir else None
    tmux_sock = None

    with uitest.UITestSession(fixture=fixture, binary=binary, record_trace=True, keep_defaults=(fixture == "default")) as sess:
        tmux_sock = sess.tmux_socket
        with contextlib.suppress(Exception):
            sess.wait_for("terminal", "Boolean(window.term)", timeout=12)
        sess.action("floor", to="center")
        with contextlib.suppress(Exception):
            sess.wait_for("dashboard", "Boolean(document.querySelector('#main'))", timeout=12)

        f0, m0 = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
        findings.extend(_tag_trigger_step(f0, len(sess.trace)))
        if m0:
            metrics_samples.append(m0)
        if steps > 0 and sess.is_alive():
            findings.extend(_tag_trigger_step(_run_scripted_flows(sess, fixture, seen_keys, shot_dir), len(sess.trace)))

        active_page = "dashboard"
        for i in range(steps):
            if not sess.is_alive():
                f_dead, _ = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
                findings.extend(_tag_trigger_step(f_dead, len(sess.trace)))
                break
            try:
                active_page, l_hits = _run_fuzz_step(sess, rng, active_page, fixture, i, seen_keys, shot_dir)
                findings.extend(_tag_trigger_step(l_hits, len(sess.trace)))
            except (OSError, ValueError) as e:
                if _settle_if_exiting(sess):
                    f_dead, _ = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
                    findings.extend(_tag_trigger_step(f_dead, len(sess.trace)))
                else:
                    key = f"hang:step:{type(e).__name__}"
                    if key not in seen_keys:
                        seen_keys.add(key)
                        findings.extend(_tag_trigger_step([make_finding(
                            oracle="hang", track="fuzz", fixture=fixture,
                            title=f"RPC failure during fuzz step {i} on `{fixture}`",
                            summary=f"Step {i} raised {type(e).__name__}: {e}",
                            where="UITestServer", reproducible=False,
                        )], len(sess.trace)))
                break
            if (i + 1) % 6 == 0 or i == steps - 1:
                time.sleep(0.08)
                fi, mi = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
                findings.extend(_tag_trigger_step(fi, len(sess.trace)))
                if mi:
                    metrics_samples.append(mi)

        trace_steps = list(sess.trace)
        if run_dir and findings:
            trace_path = sess.save_trace(run_dir / "traces" / f"fuzz-{fixture}-seed{seed}.jsonl")
            for f in findings:
                f["trace_path"] = str(trace_path)

    findings.extend(_check_tmux_leak(tmux_sock, fixture))
    return findings, trace_steps, _summarize_metrics(metrics_samples)


def _total_dom_nodes(sample: dict[str, Any]) -> int | None:
    dom_map = sample.get("domNodes")
    if not isinstance(dom_map, dict) or not dom_map:
        return None
    return sum(int(v) for v in dom_map.values() if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0)


def _count_child_and_zombie_procs(parent_pid: int) -> tuple[int, int]:
    """Count (direct+descendant child processes, zombie descendants) for `parent_pid` via `ps`."""
    if parent_pid <= 0:
        return 0, 0
    try:
        cp = subprocess.run(["ps", "-eo", "pid=,ppid=,stat="], capture_output=True, text=True, timeout=5)
        if cp.returncode != 0:
            return 0, 0
    except (OSError, subprocess.SubprocessError):
        return 0, 0
    children_of: dict[int, list[tuple[int, str]]] = {}
    for line in cp.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        children_of.setdefault(int(parts[1]), []).append((int(parts[0]), parts[2]))
    total, zombies = 0, 0
    queue = [parent_pid]
    seen: set[int] = {parent_pid}
    while queue:
        cur = queue.pop()
        for cpid, stat in children_of.get(cur, ()):
            if cpid in seen:
                continue
            seen.add(cpid)
            total += 1
            if "Z" in stat.upper():
                zombies += 1
            queue.append(cpid)
    return total, zombies


def _summarize_metrics(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        return {}
    rss = [s["rssMb"] for s in samples if isinstance(s.get("rssMb"), int | float)]
    fds = [s["openFds"] for s in samples if isinstance(s.get("openFds"), int | float) and s["openFds"] >= 0]
    rpcs = [s["rpcMs"] for s in samples if isinstance(s.get("rpcMs"), int | float)]
    dom_d = [s["domNodes"].get("dashboard", 0) for s in samples if isinstance(s.get("domNodes"), dict)]
    dom_totals = [t for s in samples if (t := _total_dom_nodes(s)) is not None]
    out: dict[str, Any] = {"samples": len(samples)}
    if rss:
        out["rss_start_mb"] = rss[0]
        out["rss_end_mb"] = rss[-1]
        out["rss_max_mb"] = max(rss)
        out["rss_delta_mb"] = round(rss[-1] - rss[0], 1)
    if fds:
        out["fds_start"] = fds[0]
        out["fds_end"] = fds[-1]
        out["fds_delta"] = fds[-1] - fds[0]
    if rpcs:
        rpcs_sorted = sorted(rpcs)
        p95_idx = min(len(rpcs_sorted) - 1, int(len(rpcs_sorted) * 0.95))
        out["rpc_p50_ms"] = round(statistics.median(rpcs_sorted), 1)
        out["rpc_p95_ms"] = round(rpcs_sorted[p95_idx], 1)
    if dom_d:
        out["dom_dashboard_max"] = max(dom_d)
    if dom_totals:
        out["dom_total_start"] = dom_totals[0]
        out["dom_total_end"] = dom_totals[-1]
        out["dom_total_max"] = max(dom_totals)
        out["dom_total_delta"] = dom_totals[-1] - dom_totals[0]
    return out


def load_perf_history(home_dir: Path | None = None, limit: int = 14) -> list[dict]:
    p = (home_dir or bughunt_home()) / "history.jsonl"
    if not p.is_file():
        return []
    rows = []
    for line in p.read_text(errors="replace").splitlines()[-limit:]:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def append_perf_history(record: dict, home_dir: Path | None = None):
    d = home_dir or bughunt_home()
    d.mkdir(parents=True, exist_ok=True)
    with (d / "history.jsonl").open("a") as f:
        f.write(json.dumps(record) + "\n")


def _evaluate_soak_growth_oracles(soak_metrics: dict[str, Any], fixture: str) -> list[dict[str, Any]]:
    """Flag post-cooldown DOM node leaks, child/zombie process leaks, and idle CPU spikes."""
    findings: list[dict[str, Any]] = []
    dom_delta = soak_metrics.get("dom_post_cooldown_delta", 0)
    dom_end = soak_metrics.get("dom_total_post_cooldown", 0)
    if isinstance(dom_delta, int | float) and dom_delta >= 1500 and dom_end >= 2000:
        findings.append(make_finding(
            oracle="perf_regression", track="soak", fixture=fixture,
            title=f"DOM node leak during `{fixture}` soak (+{int(dom_delta)} nodes post-cooldown)",
            summary=f"Total DOM nodes grew by +{int(dom_delta)} post-cooldown (end={int(dom_end)})",
            details=json.dumps(soak_metrics, indent=2),
            where="app/dashboard.html", files=["app/dashboard.html", "app/terminal.html"], reproducible=True,
        ))
    zombies = soak_metrics.get("zombie_procs_end", 0)
    child_delta = soak_metrics.get("child_procs_delta", 0)
    if (isinstance(zombies, int) and zombies >= 3) or (isinstance(child_delta, int) and child_delta >= 10):
        findings.append(make_finding(
            oracle="process_leak", track="soak", fixture=fixture,
            title=f"Child/zombie process leak during `{fixture}` soak (delta={child_delta}, zombies={zombies})",
            summary=f"Soak left leaked child/zombie processes (delta={child_delta}, zombies={zombies})",
            details=json.dumps(soak_metrics, indent=2),
            where="app/Sources/App.swift", files=["app/Sources/App.swift"], reproducible=True,
        ))
    idle_cpu = soak_metrics.get("idle_cpu_pct")
    if isinstance(idle_cpu, int | float) and idle_cpu >= 50.0:
        findings.append(make_finding(
            oracle="perf_regression", track="soak", fixture=fixture,
            title=f"Idle CPU spike after `{fixture}` soak ({idle_cpu}% CPU)",
            summary=f"App consumed {idle_cpu}% CPU while idle during post-soak cooldown (>=50%)",
            details=json.dumps(soak_metrics, indent=2),
            where="app/Sources/App.swift", files=["app/Sources/App.swift"], reproducible=True,
        ))
    return findings


def evaluate_perf_oracles(soak_metrics: dict[str, Any], history: list[dict[str, Any]], fixture: str = "scale") -> list[dict[str, Any]]:
    """Flag clear memory leaks, FD leaks, DOM/process/idle-CPU leaks, or rolling-baseline perf regressions."""
    findings: list[dict[str, Any]] = []
    if not soak_metrics:
        return findings

    rss_delta = soak_metrics.get("rss_delta_mb", 0)
    if rss_delta >= 90.0:
        findings.append(make_finding(
            oracle="perf_regression",
            track="soak",
            fixture=fixture,
            title=f"Memory leak during `{fixture}` soak (+{rss_delta} MB RSS)",
            summary=f"RSS grew by +{rss_delta} MB during soak ({soak_metrics.get('rss_start_mb')} -> {soak_metrics.get('rss_end_mb')} MB)",
            details=json.dumps(soak_metrics, indent=2),
            where="app/Sources/App.swift",
            reproducible=True,
        ))

    fds_delta = soak_metrics.get("fds_delta", 0)
    if fds_delta >= 40:
        findings.append(make_finding(
            oracle="perf_regression",
            track="soak",
            fixture=fixture,
            title=f"File descriptor leak during `{fixture}` soak (+{fds_delta} FDs)",
            summary=f"Open FDs grew by +{fds_delta} during soak ({soak_metrics.get('fds_start')} -> {soak_metrics.get('fds_end')})",
            details=json.dumps(soak_metrics, indent=2),
            where="app/Sources/App.swift",
            reproducible=True,
        ))

    prior_rss = [h["soak"]["rss_max_mb"] for h in history if isinstance(h.get("soak"), dict) and "rss_max_mb" in h["soak"]]
    if len(prior_rss) >= 3 and "rss_max_mb" in soak_metrics:
        med = statistics.median(prior_rss)
        if med > 0 and soak_metrics["rss_max_mb"] > med * 1.40 and (soak_metrics["rss_max_mb"] - med) > 40:
            findings.append(make_finding(
                oracle="perf_regression",
                track="soak",
                fixture=fixture,
                title=f"Peak RSS jumped {round((soak_metrics['rss_max_mb'] / med - 1) * 100)}% vs baseline",
                summary=f"Soak peak RSS {soak_metrics['rss_max_mb']} MB exceeds rolling median {round(med, 1)} MB by >40%",
                details=json.dumps({"current": soak_metrics, "baseline_median_rss_mb": med}, indent=2),
                where="app/Sources/App.swift",
                reproducible=True,
            ))

    prior_p95 = [h["soak"]["rpc_p95_ms"] for h in history if isinstance(h.get("soak"), dict) and "rpc_p95_ms" in h["soak"]]
    if len(prior_p95) >= 3 and "rpc_p95_ms" in soak_metrics:
        med_p95 = statistics.median(prior_p95)
        if med_p95 > 0 and soak_metrics["rpc_p95_ms"] > max(med_p95 * 2.0, 400.0):
            findings.append(make_finding(
                oracle="perf_regression",
                track="soak",
                fixture=fixture,
                title=f"UI responsiveness regression: RPC p95 {soak_metrics['rpc_p95_ms']}ms vs {round(med_p95, 1)}ms baseline",
                summary=f"Soak RPC p95 latency {soak_metrics['rpc_p95_ms']}ms is >2x rolling median {round(med_p95, 1)}ms",
                details=json.dumps({"current": soak_metrics, "baseline_median_p95_ms": med_p95}, indent=2),
                where="app/Sources/App.swift",
                reproducible=True,
            ))
    findings.extend(_evaluate_soak_growth_oracles(soak_metrics, fixture))
    return findings


def _collect_post_cooldown_soak(
    sess: uitest.UITestSession, fixture: str, soak_secs: int,
    samples: list[dict[str, Any]], seen_keys: set[str], child_start: int | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    extra_findings: list[dict[str, Any]] = []
    extra_metrics: dict[str, Any] = {}
    if not sess.is_alive():
        return extra_findings, extra_metrics
    cpu_pre = samples[-1].get("cpuSecs") if samples else None
    t_cool = time.monotonic()
    time.sleep(min(2.0, max(0.2, soak_secs * 0.1)))
    f_cool, m_cool = _check_session_oracles(sess, fixture, "soak", seen_keys)
    dt_cool = max(0.05, time.monotonic() - t_cool)
    extra_findings.extend(f_cool)
    if m_cool:
        dom_cool = _total_dom_nodes(m_cool)
        dom_start = _total_dom_nodes(samples[0]) if samples else None
        if dom_cool is not None:
            extra_metrics["dom_total_post_cooldown"] = dom_cool
            if dom_start is not None:
                extra_metrics["dom_post_cooldown_delta"] = dom_cool - dom_start
        cpu_post = m_cool.get("cpuSecs")
        if isinstance(cpu_pre, int | float) and isinstance(cpu_post, int | float) and cpu_post >= cpu_pre:
            extra_metrics["idle_cpu_pct"] = round(((cpu_post - cpu_pre) / dt_cool) * 100.0, 1)
    proc_pid = getattr(getattr(sess, "proc", None), "pid", None)
    if isinstance(proc_pid, int) and proc_pid > 0:
        c_end, z_end = _count_child_and_zombie_procs(proc_pid)
        extra_metrics["child_procs_end"] = c_end
        extra_metrics["zombie_procs_end"] = z_end
        if child_start is not None:
            extra_metrics["child_procs_start"] = child_start
            extra_metrics["child_procs_delta"] = c_end - child_start
    return extra_findings, extra_metrics


def run_soak(soak_secs: int = 90, fixture: str = "scale", binary: Path | None = None,
             history: list[dict] | None = None) -> tuple[list[dict], dict]:
    """Sustained churn soak on the scale fixture to catch RSS/FD/DOM/process leaks and idle CPU spikes."""
    if soak_secs <= 0:
        return [], {}
    seen_keys: set[str] = set()
    findings: list[dict] = []
    samples: list[dict] = []
    extra_metrics: dict[str, Any] = {}
    deadline = time.monotonic() + soak_secs
    cycle = 0
    with uitest.UITestSession(fixture=fixture, binary=binary, record_trace=False) as sess:
        sess.action("floor", to="center")
        with contextlib.suppress(Exception):
            sess.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 10", timeout=15)
        proc_pid = getattr(getattr(sess, "proc", None), "pid", None)
        child_start = _count_child_and_zombie_procs(proc_pid)[0] if isinstance(proc_pid, int) and proc_pid > 0 else None
        while time.monotonic() < deadline and sess.is_alive():
            cycle += 1
            try:
                sess.action("floor", to=("basement" if cycle % 2 else "center"))
                if cycle % 3 == 0:
                    sess.action("rescan")
                if cycle % 4 == 0:
                    w, h = DEFAULT_VIEWPORTS[cycle % len(DEFAULT_VIEWPORTS)]
                    sess.action("resize", window="active", width=w, height=h)
                if cycle % 5 == 0:
                    sess.action("toggleChat")
            except (OSError, ValueError):
                pass
            time.sleep(min(2.0, max(0.2, deadline - time.monotonic())))
            f_i, m_i = _check_session_oracles(sess, fixture, "soak", seen_keys)
            findings.extend(f_i)
            if m_i:
                samples.append(m_i)
        f_cool, extra_metrics = _collect_post_cooldown_soak(sess, fixture, soak_secs, samples, seen_keys, child_start)
        findings.extend(f_cool)
    summary = _summarize_metrics(samples)
    summary.update(extra_metrics)
    findings.extend(evaluate_perf_oracles(summary, history or [], fixture=fixture))
    return findings, summary


def _replay_matches(findings: list[dict[str, Any]], target_oracle: str | None, target_fingerprint: str | None) -> bool:
    for f in findings:
        if target_fingerprint and f["fingerprint"] == target_fingerprint:
            return True
        if target_oracle and f["oracle"] == target_oracle:
            return True
        if not target_oracle and not target_fingerprint and f["oracle"] in HARD_ORACLES:
            return True
    return False


def _poll_replay_extra_oracles(
    sess: uitest.UITestSession, fixture: str, seen: set[str], page: str = "dashboard",
) -> list[dict[str, Any]]:
    """Run stuck-spinner and layout oracles during trace replay so those bugs can confirm."""
    if not sess.is_alive():
        return []
    hits: list[dict[str, Any]] = []
    with contextlib.suppress(OSError, ValueError):
        hits.extend(_collect_layout_issues(sess, page, fixture, "replay", seen, None))
    with contextlib.suppress(OSError, ValueError):
        st_r = sess.eval("dashboard", _SPINNER_STUCK_JS, record=False)
        stuck = st_r.get("result") if st_r.get("ok") and isinstance(st_r.get("result"), list) else []
        if stuck:
            deadline = time.monotonic() + 5.0
            while stuck and time.monotonic() < deadline and sess.is_alive():
                time.sleep(0.2)
                st_r = sess.eval("dashboard", _SPINNER_STUCK_JS, record=False)
                stuck = st_r.get("result") if st_r.get("ok") and isinstance(st_r.get("result"), list) else []
        for msg in stuck:
            key = f"hang:spinner:{msg}"
            if key not in seen:
                seen.add(key)
                hits.append(make_finding(
                    oracle="hang", track="replay", fixture=fixture,
                    title=f"Unresolved UI spinner on `{fixture}`: {msg}",
                    summary=f"Workspace page spinner remained stuck >5s ({msg})",
                    where="app/Sources/App.swift", files=["app/Sources/App.swift", "app/dashboard.html"],
                    reproducible=False,
                ))
    return hits


def _exec_replay_step(sess: uitest.UITestSession, step: dict[str, Any], active_page: str) -> str:
    op = step.get("op")
    args = step.get("args") or {}
    if op == "action":
        name = args.get("name")
        extra = {k: v for k, v in args.items() if k != "name"}
        sess.action(name, **extra)
        if name == "floor" and isinstance(extra.get("to"), str):
            return "dashboard" if extra["to"] == "center" else "terminal"
    elif op == "click":
        sess.click(args.get("target", "dashboard"), args.get("selector", ""))
    elif op == "type":
        sess.type_text(args.get("target", "dashboard"), args.get("selector", ""), args.get("text", ""))
    elif op == "eval":
        sess.eval(args.get("target", "dashboard"), args.get("js", "null"), record=False)
    return active_page


def replay_trace(
    trace_steps: list[dict],
    fixture: str = "default",
    binary: Path | None = None,
    target_oracle: str | None = None,
    target_fingerprint: str | None = None,
) -> tuple[bool, list[dict]]:
    """Replay a recorded trace on a fresh isolated --uitest instance and check if the bug reproduces."""
    seen: set[str] = set()
    findings: list[dict] = []
    active_page = "dashboard"
    with uitest.UITestSession(fixture=fixture, binary=binary, record_trace=False) as sess:
        with contextlib.suppress(Exception):
            sess.wait_for("terminal", "Boolean(window.term)", timeout=10)
        with contextlib.suppress(Exception):
            sess.wait_for("dashboard", "Boolean(document.querySelector('#main'))", timeout=10)
        for idx, step in enumerate(trace_steps):
            if not sess.is_alive():
                break
            try:
                active_page = _exec_replay_step(sess, step, active_page)
            except (OSError, ValueError):
                _settle_if_exiting(sess)
                break
            time.sleep(0.05)
            if (idx + 1) % 5 == 0:
                f_mid, _ = _check_session_oracles(sess, fixture, "replay", seen)
                findings.extend(f_mid)
                findings.extend(_poll_replay_extra_oracles(sess, fixture, seen, active_page))
                if _replay_matches(findings, target_oracle, target_fingerprint):
                    return True, findings
        f_end, _ = _check_session_oracles(sess, fixture, "replay", seen)
        findings.extend(f_end)
        findings.extend(_poll_replay_extra_oracles(sess, fixture, seen, active_page))

    return _replay_matches(findings, target_oracle, target_fingerprint), findings


def _try_shrink_pass(
    cur: list[dict[str, Any]], slices: list[tuple[int, int]], check_fn: Any,
    attempts: int, max_attempts: int, complement: bool = False,
) -> tuple[list[dict[str, Any]] | None, int]:
    for lo, hi in slices:
        if attempts >= max_attempts:
            break
        cand = (cur[:lo] + cur[hi:]) if complement else cur[lo:hi]
        if not cand or len(cand) == len(cur):
            continue
        attempts += 1
        if check_fn(cand):
            return cand, attempts
    return None, attempts


def shrink_trace(steps: list[dict[str, Any]], check_fn: Any, max_attempts: int = 24) -> list[dict[str, Any]]:
    """Delta-debugging (ddmin) trace minimizer: shrinks a failing trace to the smallest reproducer."""
    if len(steps) <= 2:
        return list(steps)
    cur = list(steps)
    n, attempts = 2, 0
    while len(cur) >= 2 and attempts < max_attempts:
        bounds = [(i * len(cur)) // n for i in range(n + 1)]
        slices = [(bounds[i], bounds[i + 1]) for i in range(n) if bounds[i] < bounds[i + 1]]
        reduced: list[dict[str, Any]] | None = None
        if n == 2:
            reduced, attempts = _try_shrink_pass(cur, slices, check_fn, attempts, max_attempts, complement=False)
            if reduced is not None:
                cur, n = reduced, 2
                continue
        reduced, attempts = _try_shrink_pass(cur, slices, check_fn, attempts, max_attempts, complement=True)
        if reduced is not None:
            cur, n = reduced, max(n - 1, 2)
        elif n >= len(cur):
            break
        else:
            n = min(len(cur), n * 2)
    return cur


def load_trace_file(path: Path) -> tuple[str, list[dict]]:
    fixture = "default"
    steps = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        if obj.get("meta"):
            fixture = obj.get("fixture", "default")
        else:
            steps.append(obj)
    return fixture, steps


def save_trace_file(path: Path, fixture: str, steps: list[dict]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w") as f:
        f.write(json.dumps({"meta": True, "fixture": fixture}) + "\n")
        for idx, s in enumerate(steps):
            rec = dict(s)
            rec["seq"] = idx
            f.write(json.dumps(rec) + "\n")
    return p


def _shrink_with_prefix(
    tr_list: list[dict[str, Any]],
    trigger_step: int | None,
    check_fn: Any,
    max_attempts: int = 18,
) -> list[dict[str, Any]]:
    """Try `trace[:trigger_step+1]` first before ddmin so late-tail steps vanish in 1 probe."""
    seed_trace = list(tr_list)
    used = 0
    if isinstance(trigger_step, int) and 0 < trigger_step < len(seed_trace):
        prefix = seed_trace[: min(len(seed_trace), trigger_step + 1)]
        if len(prefix) < len(seed_trace):
            used += 1
            if check_fn(prefix):
                seed_trace = prefix
    return shrink_trace(seed_trace, check_fn, max_attempts=max(1, max_attempts - used))


def run_fuzz_matrix(
    fixtures: tuple[str, ...] = DEFAULT_FIXTURES,
    seed: int = 42,
    steps: int = 60,
    soak_secs: int = 90,
    workers: int | None = None,
    binary: Path | None = None,
    run_dir: Path | None = None,
    history: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    """Run parallel fuzz sessions across the fixture matrix + scale soak, replaying & shrinking hard hits."""
    if sys.platform != "darwin":
        return [], {}

    all_findings: list[dict] = []
    traces_by_fixture: dict[str, list[dict]] = {}
    fuzz_metrics: dict[str, dict] = {}
    eff_workers = _default_workers() if workers is None else workers
    binary = binary or uitest.build_test_binary()
    uitest._catch_kills()  # here, on the main thread: the workers' sessions can't install it, and a kill cuts them all

    with diag.span("bughunt", phase="fuzz"):
        with ThreadPoolExecutor(max_workers=max(1, min(eff_workers, len(fixtures)))) as pool:
            futs = {
                pool.submit(fuzz_session, fx, seed + idx * 17, steps, binary, run_dir): fx
                for idx, fx in enumerate(fixtures)
            }
            for fut in as_completed(futs):
                fx = futs[fut]
                try:
                    f_list, tr, m = fut.result()
                    all_findings.extend(f_list)
                    traces_by_fixture[fx] = tr
                    fuzz_metrics[fx] = m
                except Exception as e:
                    all_findings.append(make_finding(
                        oracle="harness_error",
                        track="fuzz",
                        fixture=fx,
                        title=f"UITest harness failed to launch/run `{fx}` fixture",
                        summary=f"{type(e).__name__}: {e}",
                        where="scripts/uitest.py",
                        reproducible=False,
                    ))

        # Verify & shrink hard-oracle hits from fuzzing so only deterministic bugs become PR candidates.
        # Track confirmed_fps and (fp, fx) attempts separately so a flaky hit on chaos still replays on default/scale.
        confirmed_fps: set[str] = set()
        attempted_pairs: set[tuple[str, str]] = set()
        for f in all_findings:
            if f["oracle"] not in HARD_ORACLES or f["reproducible"]:
                continue
            fp = f["fingerprint"]
            fx = f["fixture"]
            if fp in confirmed_fps or (fp, fx) in attempted_pairs:
                continue
            attempted_pairs.add((fp, fx))
            tr_list = traces_by_fixture.get(fx)
            if not tr_list:
                continue
            try:
                ok, _ = replay_trace(tr_list, fixture=fx, binary=binary, target_fingerprint=fp)
            except Exception:
                ok = False
            if ok:
                confirmed_fps.add(fp)
                f["reproducible"] = True
                f["auto_pr"] = True
                f["priority"] = score_finding(f)
                try:
                    minimal = _shrink_with_prefix(
                        tr_list,
                        f.get("trigger_step"),
                        lambda cand, _fx=fx, _fp=fp: replay_trace(cand, fixture=_fx, binary=binary, target_fingerprint=_fp)[0],
                        max_attempts=18,
                    )
                except Exception:
                    minimal = tr_list
                if run_dir:
                    min_path = save_trace_file(run_dir / "traces" / f"minimal-{fx}-{fp}.jsonl", fx, minimal)
                    f["trace_path"] = str(min_path)

    soak_findings: list[dict[str, Any]] = []
    soak_metrics: dict[str, Any] = {}
    if soak_secs > 0:
        with diag.span("bughunt", phase="soak"):
            soak_findings, soak_metrics = run_soak(
                soak_secs=soak_secs, fixture="scale", binary=binary, history=history,
            )
            all_findings.extend(soak_findings)

    return all_findings, {"fuzz": fuzz_metrics, "soak": soak_metrics}


# ---------------------------------------------------------------------------
# Headless agent runner (uses Greenlight's harness.py with limit fallback)
# ---------------------------------------------------------------------------

def _augment_codex_cmd(
    cmd: list[str], mode: str, add_dirs: list[Path] | None, cwd: Path | None,
) -> list[str]:
    has_stdin = bool(cmd and cmd[-1] == "-")
    body = list(cmd[:-1]) if has_stdin else list(cmd)
    extra: list[str] = []
    if mode in ("explore", "patch"):
        dirs = [str(d) for d in (add_dirs or ())]
        tmp_dir = tempfile.gettempdir()
        if tmp_dir not in dirs:
            dirs.append(tmp_dir)
        for d in dirs:
            extra.extend(["--add-dir", d])
    if cwd and harness and hasattr(harness, "trust"):
        extra.extend(harness.trust("codex", str(cwd)))
    return [*body, *extra, *(["-"] if has_stdin else [])]


def _augment_agent_cmd(
    eng: str,
    cmd: list[str],
    mode: str = "default",
    add_dirs: list[Path] | None = None,
    cwd: Path | None = None,
) -> list[str]:
    """Add scoped tool permissions so headless agents can run uitest/tests safely without global bypass."""
    if mode == "review":
        raise ValueError("review requires a fresh restricted command")
    if eng == "codex":
        return _augment_codex_cmd(cmd, mode=mode, add_dirs=add_dirs, cwd=cwd)
    if eng == "agy":
        extra: list[str] = []
        for d in add_dirs or ():
            extra.extend(["--add-dir", str(d)])
        if cwd and harness and hasattr(harness, "trust"):
            extra.extend(harness.trust("agy", str(cwd)))
        return [*cmd, *extra]
    if eng != "claude":
        return cmd
    is_bypass = bool(harness and harness.conf(eng).get("bypass") is True)
    extra = []
    if mode == "explore":
        extra.extend(["--disallowedTools", "Edit,Write,NotebookEdit"])
        if not is_bypass:
            extra.extend(["--allowedTools", _CLAUDE_EXPLORE_TOOLS])
    elif mode == "patch" and not is_bypass:
        extra.extend(["--allowedTools", _CLAUDE_PATCH_TOOLS])
    for d in add_dirs or ():
        extra.extend(["--add-dir", str(d)])
    return [*cmd, *extra]


def _ensure_bughunt_agy_models(
    chain: list[tuple[str, str | None, str | None]],
) -> list[tuple[str, str | None, str | None]]:
    """Guarantee every agy candidate in bughunt carries a valid model slug (agy exits 3 without one)."""
    if not hasattr(harness, "default_agy_model"):
        return chain
    resolved: list[tuple[str, str | None, str | None]] = []
    seen_keys: set[tuple[str, str | None]] = set()
    for h, m, e in chain:
        if h == "agy" and not m:
            m = harness.default_agy_model()
        key = (h, harness.effective_model(h, m))
        if key not in seen_keys:
            seen_keys.add(key)
            resolved.append((h, m, e))
    return resolved


def agent_candidates(
    agents: list[str] | None, mode: str, author: str | None = None, *, record: bool = False,
) -> list[tuple[str, str | None, str | None]]:
    if agents == []:
        return []
    configured = agents or list(CONFIG.get("agents") or DEFAULT_AGENTS)
    if not hasattr(harness, "fallback_chain"):
        return [(e, None, None) for e in configured]
    primary = harness.canonical(configured[0])
    slot = "review" if mode in ("review", "lifecycle") else "bughunt"
    chain = harness.fallback_chain(primary, default=primary, slot=slot, allowed=agents, agents=agents)
    # The first entry names the harness alone. Surface its pins to lifecycle callers too.
    if chain and chain[0] == (primary, None, None):
        chain[0] = (primary, *harness.default_model_for(primary, slot))
    if slot == "bughunt":
        chain = _ensure_bughunt_agy_models(chain)
    if mode == "review":
        chain = [entry for entry in chain if entry[0] in harness.REVIEW_CONTROLS]
    if slot == "review" and author:
        # The patch author's harness is last even if review fallbacks list one of its models.
        chain.sort(key=lambda entry: entry[0] == author)
    if _logins_listed(chain):  # quota by bughunt's own login: local checks only in eligible()
        ready, held = _own_login_free(chain)
        eligible, skips = harness.eligible(ready, quota_checked=True, record=record and chain[0] not in held)
        if record and eligible and (why := held.get(chain[0])):  # as eligible() reports a skipped first choice
            harness.emit_fallback(harness.canonical(chain[0][0]), harness.canonical(eligible[0][0]), eligible[0][1], why)
        skips = [f"{h}:{m} ({why})" if m else f"{h} ({why})" for (h, m, _), why in held.items()] + skips
    else:
        eligible, skips = harness.eligible(chain, record=record)
    for reason in skips:
        print(f"Skipping {reason}", file=sys.stderr)
    return eligible


def _logins_listed(entries):
    """Whether any candidate's harness has subscriptions listed. bughunt runs each CLI with no subscription environment,
    so for those its quota is its own (inherited) login's, not routing's "is any listed login free"."""
    import subscriptions  # noqa: PLC0415 - beside harness, which agent_candidates' guard found

    return any(subscriptions.for_harness(harness.canonical(e[0])) != [{"id": "default", "label": "Default"}] for e in entries)


def _own_login_free(entries):
    """(entries, {held entry: reason}): the candidates whose own (inherited) login no known limit holds."""
    held = {entry: why for entry in entries if (why := harness.is_capped(entry[0], entry[1], inherited=True))}
    for (h, _, _), why in held.items():  # as eligible() reports its own skips
        diag.event("candidate_skip", harness=base if (base := harness.canonical(h)) in harness.H else "unknown", reason=why)
    return [e for e in entries if e not in held], held


def _agent_fallback_why(out: str, rc: int) -> str | None:
    if harness and hasattr(harness, "fallback_reason"):
        why = harness.fallback_reason(out, missing=(rc == 127))
        if why:
            return why
    if rc == 127:
        return "missing"
    return "rate_limit" if LIMIT_RE.search(out) else None


def _no_reviewer(agents: list[str] | None) -> tuple[str, int, str]:
    # Preserve the missing executable diagnostic for an explicitly requested runner.
    if agents and len(agents) == 1:
        name = harness.canonical(agents[0])
        if name in harness.REVIEW_CONTROLS and not harness.installed(name):
            return f"Missing prompt-only reviewer: {harness.binary(name)}", 127, name
    return "No available harness can enforce prompt-only review.", 127, "none"


def run_agent_with_fallback(
    prompt: str,
    cwd: Path,
    timeout_mins: int = 20,
    agents: list[str] | None = None,
    mode: str = "default",
    add_dirs: list[Path] | None = None,
    author: str | None = None,
) -> tuple[str, int, str]:
    """Run an agent prompt across configured harnesses, falling back on auth, missing binary, or usage limits."""
    if harness is None:
        return "harness module unavailable", 127, "none"
    candidates = agent_candidates(agents, mode, author, record=True)
    last_out, last_rc, last_eng = "No eligible models. See candidate_skip diagnostics for login, installation and quota details.", 1, "none"
    if mode == "review" and not candidates:
        return _no_reviewer(agents)
    use_tools = mode != "review"
    for idx, (eng, model, effort) in enumerate(candidates):
        last_eng = eng
        started = time.time()
        has_next = idx + 1 < len(candidates)
        if eng == "agy" and not model and hasattr(harness, "default_agy_model"):
            model = harness.default_agy_model()
        try:
            argv_kw: dict[str, Any] = {"stream": False, "tools": use_tools}
            if not use_tools:
                argv_kw["review"] = True
            if model is not None:
                argv_kw["model"] = model
            if effort is not None:
                argv_kw["effort"] = effort
            try:
                cmd, stdin_text = harness.argv(eng, prompt, **argv_kw)
            except TypeError:
                if not use_tools:
                    raise ValueError(f"harness {eng!r} does not support toolless review mode") from None
                argv_kw.pop("tools", None)
                cmd, stdin_text = harness.argv(eng, prompt, **argv_kw)
            if use_tools:
                cmd = _augment_agent_cmd(eng, cmd, mode=mode, add_dirs=add_dirs, cwd=cwd)
            workspace = contextlib.nullcontext((str(cwd), None)) if use_tools else harness.restricted_workspace("gl-review-")
            with workspace as (run_dir, env):
                p = subprocess.run(
                    cmd, input=stdin_text, cwd=run_dir, env=env, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    timeout=timeout_mins * 60,
                )
            last_out, last_rc = p.stdout or "", p.returncode
        except subprocess.TimeoutExpired as e:
            raw_out = e.stdout
            last_out = raw_out.decode(errors="replace") if isinstance(raw_out, bytes) else (raw_out or "")
            last_out += "\n[timed out]"
            last_rc = 124
        except (ValueError, OSError) as e:
            last_out, last_rc = str(e), 127
            if has_next and hasattr(harness, "emit_fallback"):
                reason = "missing" if isinstance(e, FileNotFoundError) and e.filename == harness.binary(eng) else "unavailable"
                harness.emit_fallback(eng, candidates[idx + 1][0], candidates[idx + 1][1], reason)
            continue
        if eng == "agy" and hasattr(harness, "answer") and '"event"' in last_out and last_rc != 124:
            unwrapped = harness.answer("agy", last_out) if last_rc == 0 else ""
            if unwrapped:
                last_out = unwrapped
            else:
                last_out = harness.failure_text(eng, p)
                last_rc = last_rc or 1
        if last_rc == 0:
            if hasattr(harness, "clear_limit"):
                harness.clear_limit(eng, model, started=started)
            return last_out, 0, eng
        why = _agent_fallback_why(last_out, last_rc)
        if why == "rate_limit" and hasattr(harness, "record_limit"):
            harness.record_limit(eng, last_out, model=model)
            rest = candidates[idx + 1:]
            candidates[idx + 1:], _ = _own_login_free(rest) if _logins_listed(rest) else harness.order_by_availability(rest)
        if why and idx + 1 < len(candidates):
            if hasattr(harness, "emit_fallback"):
                harness.emit_fallback(eng, candidates[idx + 1][0], candidates[idx + 1][1], why)
            continue
        return last_out, last_rc, eng
    return last_out, last_rc, last_eng


def _is_placeholder_finding(item: dict[str, Any]) -> bool:
    """Reject prompt-template placeholder findings echoed back by failed or confused agents."""
    title = str(item.get("title") or "").strip().lower()
    summary = str(item.get("summary") or "").strip().lower()
    where = str(item.get("where") or "").strip().lower()
    details = str(item.get("details") or "").strip().lower()
    if title in _PLACEHOLDER_TITLES or summary in _PLACEHOLDER_SUMMARIES:
        return True
    if where in _PLACEHOLDER_WHERES or details in _PLACEHOLDER_DETAILS:
        return True
    return "exact observed failure" in summary and "short bug title" in title


def parse_bughunt_result(text: str) -> tuple[bool, list[dict[str, Any]], dict[str, Any]]:
    """Extract (found_valid_block, findings, telemetry_meta) from the last ```bughunt-json``` block."""
    matches = list(re.finditer(r"```bughunt-json\s*(.*?)\s*```", text, re.S | re.I))
    if not matches:
        return False, [], {}
    try:
        data = json.loads(matches[-1].group(1))
    except ValueError:
        return False, [], {}
    if isinstance(data, dict):
        raw_findings = data.get("findings")
        findings = [
            x for x in raw_findings
            if isinstance(x, dict) and not _is_placeholder_finding(x)
        ] if isinstance(raw_findings, list) else []
        meta = {
            k: data.get(k)
            for k in ("status", "checks_run", "fixtures_tested", "uitest_started", "notes")
            if k in data
        }
        return True, findings, meta
    if isinstance(data, list):
        findings = [x for x in data if isinstance(x, dict) and not _is_placeholder_finding(x)]
        return True, findings, {"legacy_list": True}
    return False, [], {}


def parse_bughunt_json(text: str) -> list[dict]:
    """Extract structured findings from a fenced ```bughunt-json ... ``` block in agent output."""
    _, findings, _ = parse_bughunt_result(text)
    return findings


def _classify_llm_explorer_run(
    out: str, rc: int, eng: str, has_json: bool, raw_items: list[dict[str, Any]], meta: dict[str, Any],
) -> dict[str, Any]:
    """Determine Track B execution status (ok / blocked / error) so blocked runs never fake a clean pass."""
    base: dict[str, Any] = {
        "engine": eng,
        "rc": rc,
        "checks_run": meta.get("checks_run"),
        "fixtures_tested": meta.get("fixtures_tested") or [],
        "uitest_started": meta.get("uitest_started"),
    }
    if rc != 0:
        return {**base, "status": "error", "detail": f"{eng} exited {rc}"}
    if not has_json:
        return {**base, "status": "error", "detail": f"{eng} output lacked a valid bughunt-json block"}
    reported = str(meta.get("status") or "").lower()
    if reported in ("blocked", "error", "skipped"):
        return {**base, "status": reported, "detail": str(meta.get("notes") or f"agent reported {reported}")[:200]}
    if meta.get("uitest_started") is False or (isinstance(meta.get("checks_run"), int) and meta["checks_run"] <= 0):
        return {**base, "status": "blocked", "detail": str(meta.get("notes") or "zero uitest checks executed")[:200]}
    if not raw_items and _PERMISSION_DENIED_RE.search(out):
        return {**base, "status": "blocked", "detail": "agent reported tool/command permission denial"}
    checks = meta.get("checks_run")
    detail = f"engine={eng}, checks={checks if checks is not None else '?'}, findings={len(raw_items)}"
    return {**base, "status": "ok", "detail": detail}


def _backend_fuzz_cases(rng: random.Random) -> list[tuple[str, Any, Any]]:
    """Build deterministic realistic adversarial inputs for pure Python parser/validator functions."""
    import dash
    import dwim
    import lifestage

    strings = ["", "   ", "Advice: do it", "Label\nBody line", '"\'nested\'"', "\u202e\U0001f680" + ("a" * 300), "1. One\n2. Two\n❯"]
    layouts: list[dict[str, Any]] = [
        {},
        {"puck": None, "tiles": None, "wide": None},
        {"puck": {"widget": "meter", "props": {}}, "tiles": [{"widget": "note", "title": None, "props": {}}], "wide": {"widget": "files", "props": {}}},
        {"puck": {"widget": "bad", "props": []}, "tiles": ["not-a-dict", {"widget": "stat", "props": "bad"}], "wide": 123},
    ]
    pucks: list[dict[str, Any]] = [
        {"name": "fix-auth", "project": "acme/w", "repo": "w", "goal": "Fix auth", "state": "needs", "step": "review", "owner": "me", "branch": "fix-auth", "agent": {"state": "waiting"}},
        {"name": "empty-fields", "project": "", "repo": "", "goal": "", "state": "quiet", "step": "freeform", "owner": "parked", "branch": "", "agent": {}},
    ]
    cases: list[tuple[str, Any, Any]] = [("dash.py:validate", dash.validate, (lay,)) for lay in layouts]
    for s in strings:
        cases.append(("dash.py:split_label", dash.split_label, (s,)))
        cases.append(("dash.py:split_advice", dash.split_advice, (s,)))
        cases.append(("lifestage.py:sentence", lifestage.sentence, (s,)))
        cases.append(("dwim.py:grammar", dwim.grammar, (s, pucks, "fix-auth")))
    for tail in ([], ["❯ 1. A", "  2. B"], ["☐ Plan", "│ Q?", "❯ 1. X", "   desc", "────"], [s for s in strings[:4]]):
        cases.append(("dash.py:menu", dash.menu, (tail,)))
        cases.append(("dash.py:picker", dash.picker, (tail,)))
    # Seeded random combinations of board commands
    verbs = ("park", "unpark", "merge", "open", "retry", "status", "focus", "")
    for _ in range(12):
        cmd = f"{rng.choice(verbs)} {rng.choice(strings[:5])}"
        cases.append(("dwim.py:grammar", dwim.grammar, (cmd, pucks, rng.choice(("fix-auth", "", None)))))
    return cases


def _wrap_external_finding(item: dict[str, Any], default_track: str, *, force_unrepro: bool = False) -> dict[str, Any]:
    oracle = str(item.get("oracle") or "python_exception")
    if oracle not in ORACLE_SCORES:
        oracle = "python_exception"
    repro_cmd = str(item.get("repro_cmd") or "").strip()
    details = str(item.get("details") or "")
    if repro_cmd and repro_cmd not in details:
        details = f"Repro command: {repro_cmd}\n{details}".strip()
    where_s = str(item.get("where") or "")
    files = list(item.get("files") or [])
    if not files and ":" in where_s and where_s.split(":", 1)[0].endswith(".py"):
        mod_path = where_s.split(":", 1)[0]
        if "/" not in mod_path:
            files = [f"scripts/{mod_path[:-3].replace('.', '/')}.py"]
        else:
            files = [mod_path]
    finding = make_finding(
        oracle=oracle,
        track=str(item.get("track") or default_track),
        fixture=str(item.get("fixture") or default_track),
        title=str(item.get("title") or item.get("summary") or "Unnamed finding"),
        summary=str(item.get("summary") or item.get("title") or ""),
        details=details,
        where=where_s,
        files=files,
        reproducible=False if force_unrepro else bool(item.get("reproducible")),
    )
    if repro_cmd:
        finding["repro_cmd"] = repro_cmd
    return finding


def _fuzz_subprocess_detail(stderr: Any, stdout: Any) -> str:
    streams: list[tuple[str, str]] = []
    for label, chunk in (("stderr", stderr), ("stdout", stdout)):
        if isinstance(chunk, bytes):
            chunk = chunk.decode("utf-8", errors="replace")
        text = (chunk or "").strip() if isinstance(chunk, str) else ""
        if text:
            streams.append((label, text))
    if not streams:
        return ""
    budget = 750 if len(streams) > 1 else 1500
    return "\n".join(f"{label}: {text[-budget:]}" for label, text in streams)


def _fuzz_harness_error(seed: int, title: str, summary: str, detail: str) -> list[dict[str, Any]]:
    return [_wrap_external_finding({
        "oracle": "harness_error",
        "track": "backend_fuzz",
        "fixture": "backend_fuzz",
        "title": title,
        "summary": summary,
        "details": detail,
        "where": "scripts/fuzz_backend.py:main",
        "files": ["scripts/fuzz_backend.py"],
        "reproducible": False,
        "repro_cmd": f"python3 scripts/fuzz_backend.py --seed {int(seed)} --json",
    }, "backend_fuzz")]


def _run_fuzz_backend_subprocess(seed: int) -> list[dict[str, Any]]:
    """Run `scripts/fuzz_backend.py` in a fresh Python process so `--pull` never mixes stale and updated modules."""
    fuzz_script = ROOT / "scripts" / "fuzz_backend.py"
    try:
        cp = subprocess.run(
            [sys.executable, str(fuzz_script), "--seed", str(int(seed)), "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        detail = _fuzz_subprocess_detail(exc.stderr, exc.stdout) or str(exc)
        return _fuzz_harness_error(
            seed,
            "fuzz_backend subprocess timed out",
            f"fuzz_backend.py exceeded {exc.timeout}s timeout",
            detail,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _fuzz_harness_error(
            seed,
            f"fuzz_backend subprocess error: {type(exc).__name__}",
            str(exc)[:200],
            str(exc)[-1500:],
        )
    if cp.returncode in (0, 1) and cp.stdout.strip():
        try:
            raw = json.loads(cp.stdout)
        except json.JSONDecodeError:
            raw = None
        if isinstance(raw, list):
            findings = [_wrap_external_finding(item, "backend_fuzz") for item in raw if isinstance(item, dict)]
            if cp.returncode == 0 or findings:
                return findings
    detail = _fuzz_subprocess_detail(cp.stderr, cp.stdout)
    return _fuzz_harness_error(
        seed,
        f"fuzz_backend subprocess failed (exit {cp.returncode})",
        f"fuzz_backend.py exited {cp.returncode} without valid JSON findings",
        detail,
    )


def run_backend_fuzz(seed: int = 42) -> list[dict[str, Any]]:
    """Fast deterministic backend fuzzer; delegates to `fuzz_backend` in a fresh subprocess when installed."""
    with diag.span("bughunt", phase="backend_fuzz"):
        # Test-injection seam only: bughunt.py never imports fuzz_backend in-process.
        if "fuzz_backend" in sys.modules:
            fuzz_mod = sys.modules["fuzz_backend"]
            if fuzz_mod is not None and hasattr(fuzz_mod, "run_all"):
                raw = fuzz_mod.run_all(seed) or []
                return [_wrap_external_finding(item, "backend_fuzz") for item in raw if isinstance(item, dict)]
        elif (ROOT / "scripts" / "fuzz_backend.py").is_file():
            return _run_fuzz_backend_subprocess(seed)

        rng = random.Random(seed)
        findings: list[dict[str, Any]] = []
        seen: set[str] = set()
        for where, fn, call_args in _backend_fuzz_cases(rng):
            try:
                fn(*call_args)
            except Exception as e:
                key = f"{where}:{type(e).__name__}"
                if key in seen:
                    continue
                seen.add(key)
                mod_file = f"scripts/{where.split(':', 1)[0]}"
                findings.append(make_finding(
                    oracle="python_exception",
                    track="backend_fuzz",
                    fixture="backend",
                    title=f"Backend parser crash in `{where}`: {type(e).__name__}",
                    summary=f"{where} raised {type(e).__name__}: {str(e)[:200]}",
                    details=f"args={call_args!r}",
                    where=where,
                    files=[mod_file],
                    reproducible=True,
                ))
    return findings


def _set_track_status(status_out: dict[str, Any] | None, status: str, detail: str) -> None:
    if status_out is not None:
        status_out.update({"status": status, "detail": detail})


def _parse_diff_fuzz_result(
    cp: subprocess.CompletedProcess[str], seed: int, status_out: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    raw_out = (cp.stdout or "").strip()
    try:
        data = json.loads(raw_out) if raw_out else {}
    except ValueError:
        err = (cp.stderr or raw_out or f"rc={cp.returncode}").strip()
        _set_track_status(status_out, "error", f"invalid diff_fuzz JSON (rc={cp.returncode}): {err[:160]}")
        return []
    if not isinstance(data, dict):
        _set_track_status(status_out, "error", "unexpected diff_fuzz JSON payload")
        return []
    if data.get("skipped"):
        _set_track_status(status_out, "skipped", str(data.get("reason") or "skipped"))
        return []
    if cp.returncode not in (0, 1):
        _set_track_status(status_out, "error", f"diff_fuzz exited {cp.returncode}")
        return []
    raw_items = data.get("findings")
    items: list[Any] = raw_items if isinstance(raw_items, list) else []
    findings = [_wrap_external_finding(item, "diff_fuzz") for item in items if isinstance(item, dict)]
    _set_track_status(status_out, "ok", f"seed={seed}, findings={len(findings)}")
    return findings


def run_diff_fuzz(
    repo_dir: Path = ROOT,
    seed: int = 42,
    status_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Track A2: Cross-engine Playwright differential fuzzer (Chromium vs WebKit) via `tests/diff_fuzz.cjs`."""
    script_path = repo_dir / "tests" / "diff_fuzz.cjs"
    if not script_path.is_file():
        _set_track_status(status_out, "skipped", "tests/diff_fuzz.cjs not found")
        return []
    if not shutil.which("node"):
        _set_track_status(status_out, "skipped", "node not installed")
        return []
    env = _playwright_env(repo_dir)
    cmd = ["node", str(script_path), "--seed", str(int(seed)), "--json"]
    with diag.span("bughunt", phase="diff_fuzz"):
        try:
            cp = subprocess.run(cmd, cwd=str(repo_dir), env=env, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as exc:
            _set_track_status(status_out, "error", f"{type(exc).__name__}: {str(exc)[:180]}")
            return []
    return _parse_diff_fuzz_result(cp, seed, status_out)


def _sanitizer_output_has_greenlight_issue(out: str, rc: int) -> bool:
    if "Greenlight" not in out:
        return False
    markers = ("ThreadSanitizer", "AddressSanitizer", "SUMMARY: ", "Fatal error:", "Assertion failed:")
    return rc < 0 or any(m in out for m in markers)


def _exec_sanitizer_suites(
    bin_path: Path, repo_dir: Path, tmp_dir: Path, eff_mode: str,
) -> list[dict[str, Any]]:
    run_env = {**os.environ, "GREENLIGHT_HOME": str(tmp_dir / "home"), "GREENLIGHT_USAGE": "off"}
    supp = repo_dir / "scripts" / "tsan.supp"
    if eff_mode == "tsan" and supp.is_file():
        run_env["TSAN_OPTIONS"] = f"suppressions={supp}"
    elif eff_mode == "asan":
        run_env["ASAN_OPTIONS"] = "detect_leaks=0:abort_on_error=1"
    findings: list[dict[str, Any]] = []
    for flag in ("--unittest", "--vimtest", "--attachtest"):
        try:
            rp = subprocess.run([str(bin_path), flag], cwd=str(repo_dir), env=run_env, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError):
            continue
        if rp.returncode == 0:
            continue
        combined = f"{rp.stdout or ''}\n{rp.stderr or ''}".strip()
        if _sanitizer_output_has_greenlight_issue(combined, rp.returncode):
            findings.append(make_finding(
                oracle="crash", track="sanitizer", fixture=f"swift-{eff_mode}",
                title=f"Swift {eff_mode.upper()} failure in `{flag}` (rc={rp.returncode})",
                summary=f"Offline Swift {eff_mode.upper()} failed on {flag} with Greenlight frames (rc={rp.returncode})",
                details=_extract_crash_excerpt(combined, max_chars=3500),
                where="app/Sources", files=["app/Sources"], reproducible=True,
            ))
    return findings


def run_swift_sanitizer(
    repo_dir: Path = ROOT,
    mode: str | None = None,
    status_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Track 0b: Offline Swift TSan/ASan run on headless unit/vim/attach tests (never live `--uitest` GUI)."""
    if sys.platform != "darwin":
        _set_track_status(status_out, "skipped", "macOS only")
        return []
    if not shutil.which("swiftc"):
        _set_track_status(status_out, "skipped", "swiftc not installed")
        return []
    eff_mode = mode if mode in ("tsan", "asan") else ("tsan" if dt.date.today().toordinal() % 2 == 0 else "asan")
    san_flag = "-sanitize=thread" if eff_mode == "tsan" else "-sanitize=address"
    srcs = sorted((repo_dir / "app" / "Sources").glob("*.swift"))
    tests = sorted((repo_dir / "app" / "Tests").glob("*.swift"))
    if not srcs or not tests:
        _set_track_status(status_out, "skipped", "Swift sources/tests missing")
        return []
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"gl-bughunt-{eff_mode}-"))
    try:
        bin_path = tmp_dir / f"Greenlight-{eff_mode}"
        cmd = ["swiftc", "-Onone", "-DGREENLIGHT_TESTS", san_flag, *[str(s) for s in (*srcs, *tests)], "-o", str(bin_path)]
        if platform.machine() == "arm64":
            cmd = ["arch", "-arm64", *cmd]
        build_env = uitest.swift_env(repo_dir)
        with diag.span("bughunt", phase="sanitizer"):
            try:
                bp = subprocess.run(cmd, cwd=str(repo_dir), env=build_env, capture_output=True, text=True, timeout=240)
            except (OSError, subprocess.SubprocessError) as exc:
                _set_track_status(status_out, "error", f"{eff_mode} build failed: {exc}")
                return []
            if bp.returncode != 0:
                err = (bp.stderr or bp.stdout or f"rc={bp.returncode}").strip()
                _set_track_status(status_out, "error", f"{eff_mode} compile failed: {err[-180:]}")
                return []
            findings = _exec_sanitizer_suites(bin_path, repo_dir, tmp_dir, eff_mode)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    _set_track_status(status_out, "ok", f"mode={eff_mode}, findings={len(findings)}")
    return findings


def run_diag_track(since_hours: int = 72, diag_host: str | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Track D: ingest production diag-trail & `.ips` crash clusters via `bughunt_diag` when installed."""
    with diag.span("bughunt", phase="diag"):
        diag_mod: Any = None
        try:
            import bughunt_diag as _bd  # type: ignore[import-not-found]
            diag_mod = _bd
        except ImportError:
            return [], []
        if diag_mod is None or not hasattr(diag_mod, "run_diag_hunter"):
            return [], []
        raw, ctx = diag_mod.run_diag_hunter(since_hours=since_hours, diag_host=diag_host)
        findings = [
            _wrap_external_finding(item, "diag", force_unrepro=True)
            for item in (raw or [])
            if isinstance(item, dict)
        ]
        ctx_lines = [str(line).strip() for line in (ctx or []) if str(line).strip()]
        return findings, ctx_lines


def _daily_llm_focus(today: dt.date | None = None) -> str:
    d = today or dt.date.today()
    return _LLM_FOCUS_AREAS[d.toordinal() % len(_LLM_FOCUS_AREAS)]


def _format_track_b_context(track_b_context: dict[str, Any] | None) -> str:
    """Format trimmed diff hunks, uncovered lines, and matched lifecycle checklist triggers for Track B."""
    if not isinstance(track_b_context, dict):
        return ""
    blocks: list[str] = []
    hunks = str(track_b_context.get("diff_hunks") or "").strip()
    if hunks:
        blocks.append(f"\nRecent commit diff hunks (trimmed):\n```diff\n{hunks[:6000]}\n```\n")
    uncovered = [str(x).lstrip("- ").strip() for x in (track_b_context.get("uncovered_lines") or [])[:20] if str(x).strip()]
    if uncovered:
        u_items = "\n".join(f"- {line}" for line in uncovered)
        blocks.append(f"\nUncovered lines in recently changed files (prioritize probing these paths):\n{u_items}\n")
    checklist = [str(x).lstrip("- ").strip() for x in (track_b_context.get("checklist_items") or [])[:15] if str(x).strip()]
    if checklist:
        c_items = "\n".join(f"- {line}" for line in checklist)
        blocks.append(f"\nMatched checklist items to verify:\n{c_items}\n")
    return "".join(blocks)


def _load_track_b_context(repo_dir: Path, commits: list[dict[str, Any]], recent_files: set[str]) -> dict[str, Any]:
    if bq is None or not hasattr(bq, "build_track_b_context"):
        return {}
    try:
        ctx = bq.build_track_b_context(repo_dir, commits, recent_files)
        return ctx if isinstance(ctx, dict) else {}
    except Exception:
        return {}


def _build_llm_explorer_prompt(
    commit_lines: str,
    shots_dir: Path,
    diff_stat: str = "",
    known_titles: list[str] | None = None,
    focus_area: str = "",
    diag_context: list[str] | None = None,
    track_b_context: dict[str, Any] | None = None,
) -> str:
    diff_block = f"\nRecent diff summary (top commits):\n```\n{diff_stat}\n```\n" if diff_stat else ""
    ctx_block = _format_track_b_context(track_b_context)
    focus_block = f"\nTonight's rotating deep-dive focus (in addition to recent commits):\n- {focus_area}\n" if focus_area else ""
    diag_block = ""
    if diag_context:
        cleaned = [line.lstrip("- ").strip() for line in diag_context[:10] if line.lstrip("- ").strip()]
        if cleaned:
            d_items = "\n".join(f"- {line}" for line in cleaned)
            diag_block = f"\nRecent production diagnostic clusters to investigate & reproduce:\n{d_items}\n"
    known_block = ""
    if known_titles:
        items = "\n".join(f"- {t}" for t in known_titles[:12])
        known_block = f"\nAlready tracked open bug-hunter PRs (skip unless regressed further):\n{items}\n"
    return f"""You are Greenlight's nightly QA & regression hunter running in READ-ONLY exploration mode.
Do NOT modify any repository files. Run simple direct commands (`python3 scripts/uitest.py ...`, `git show ...`, `git diff ...`) rather than complex chained subshells.

Recent commits to scrutinize for regressions:
{commit_lines}
{diff_block}{ctx_block}{focus_block}{diag_block}{known_block}
Instructions:
1. Launch an isolated background app instance with:
   `python3 scripts/uitest.py start --fixture default` (and optionally `--fixture scale`, `--fixture adversarial`, `--fixture corrupt`, or `--fixture empty`).
   Save the returned socket path. NEVER touch the real `~/.greenlight`.
2. Drive the app through `scripts/uitest.py` (`action`, `click`, `type`, `eval`, `state`, `screenshot`) to thoroughly test:
   - The UI/backend features touched by the recent commits above.
   - Tonight's deep-dive focus area and edge cases (empty states, narrow resizing, switching Pipe <-> Basement <-> Greenlight Center <-> Settings, opening/closing dialogs).
3. Capture screenshots into `{shots_dir}` when you spot visual/layout issues or after key state transitions.
4. ALWAYS stop every started instance cleanly with `python3 scripts/uitest.py stop --socket <SOCK>` before finishing.
5. Report ONLY concrete, observed bugs (zero speculation). End your response with a single fenced JSON object:

```bughunt-json
{{
  "status": "ok | blocked | error",
  "uitest_started": true,
  "checks_run": 6,
  "fixtures_tested": ["default"],
  "notes": "Brief summary of flows actually exercised (or why blocked)",
  "findings": [
    {{
      "title": "Short bug title",
      "oracle": "commit_regression | js_error | console_error | hang | layout_issue | visual_issue | security",
      "fixture": "default",
      "summary": "Exact observed failure or error message",
      "where": "app/dashboard.html or scripts/dash.py:123",
      "files": ["app/dashboard.html"],
      "reproducible": true,
      "repro_steps": [],
      "repro_cmd": "",
      "details": "Exact uitest.py commands that reproduced it and observed output"
    }}
  ]
}}
```
If commands could not run, set `"status": "blocked"`, `"uitest_started": false`, `"checks_run": 0`. If tests ran cleanly with no bugs, set `"status": "ok"`, `"uitest_started": true`, `"checks_run": <N>`, and `"findings": []`.
"""


# ---------------------------------------------------------------------------
# Track B: Diff-Aware Commit Regression LLM Explorer
# ---------------------------------------------------------------------------

def _split_repro_argv(repro_cmd: Any) -> list[str] | None:
    if isinstance(repro_cmd, str):
        raw = repro_cmd.strip()
        if not raw or len(raw) > 512 or _SHELL_META_RE.search(raw):
            return None
        try:
            parts = shlex.split(raw)
        except ValueError:
            return None
    elif isinstance(repro_cmd, list) and all(isinstance(x, str) for x in repro_cmd):
        if any(_SHELL_META_RE.search(x) for x in repro_cmd):
            return None
        parts = [x.strip() for x in repro_cmd if x.strip()]
    else:
        return None
    return parts if 2 <= len(parts) <= 20 else None


def _validate_flag_args(
    rest: list[str], bool_flags: frozenset[str], value_flags: dict[str, re.Pattern[str]],
) -> bool:
    """Validate optional CLI flags strictly against per-script bool and value-flag allowlists."""
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in bool_flags:
            i += 1
            continue
        if "=" in tok:
            flag, val = tok.split("=", 1)
            rx = value_flags.get(flag)
            if rx is None or not rx.fullmatch(val):
                return False
            i += 1
            continue
        rx = value_flags.get(tok)
        if rx is None or i + 1 >= len(rest) or not rx.fullmatch(rest[i + 1]):
            return False
        i += 2
    return True


def _validate_repro_args(norm: str, rest: list[str]) -> bool:
    """Strict per-script argument allowlist so Track B `repro_cmd` can never invoke mutating flags."""
    if norm == "scripts/check_safety.py":
        return rest == []
    if norm in ("scripts/tokens.py", "scripts/icons.py"):
        return rest == ["check"]
    if norm == "scripts/js_lint.py":
        return rest in ([], ["--strict"])
    if norm == "scripts/fuzz_backend.py":
        return _validate_flag_args(
            rest,
            frozenset({"--json"}),
            {"--seed": _REPRO_INT_RE, "--suite": _REPRO_IDENT_RE},
        )
    if norm == "tests/diff_fuzz.cjs":
        return _validate_flag_args(
            rest,
            frozenset({"--json"}),
            {"--seed": _REPRO_INT_RE, "--steps": _REPRO_INT_RE},
        )
    return rest == []


_EXCLUDED_REPRO_TESTS = frozenset({"test_uitest.py", "test_uitest_l1.py", "test_uitest_palette.py"})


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


def _validate_repro_target(prog: str, target: str, rest: list[str], repo_dir: Path) -> tuple[str, str, str] | None:
    if not target or target.startswith(("-", "/", "~")) or ".." in target or "\\" in target:
        return None
    norm = Path(target).as_posix()
    resolved = (repo_dir / norm).resolve()
    if not resolved.is_relative_to(repo_dir.resolve()) or not resolved.is_file():
        return None
    if prog in ("python3", "python"):
        is_test = (
            norm.startswith("tests/test_")
            and norm.endswith(".py")
            and Path(norm).name not in _EXCLUDED_REPRO_TESTS
        )
        if (norm not in _SAFE_REPRO_PY_SCRIPTS and not is_test) or not _validate_repro_args(norm, rest):
            return None
        return sys.executable, "python3", norm
    if prog == "node":
        is_cjs = norm == "tests/diff_fuzz.cjs" or (norm.startswith("tests/test_") and norm.endswith(".cjs"))
        if is_cjs and _validate_repro_args(norm, rest):
            return "node", "node", norm
    return None


def _parse_safe_repro_cmd(repro_cmd: Any, repo_dir: Path = ROOT) -> tuple[list[str], str] | None:
    """Strictly allowlist standalone Track B `repro_cmd` argv (argv-only, no shell or mutating flags)."""
    parts = _split_repro_argv(repro_cmd)
    if not parts:
        return None
    prog, target, rest = parts[0], parts[1], parts[2:]
    validated = _validate_repro_target(prog, target, rest, repo_dir)
    if validated is None:
        return None
    exec_prog, display_prog, norm_target = validated
    return [exec_prog, norm_target, *rest], " ".join([display_prog, norm_target, *rest])


def _verify_llm_repro_cmd(item: dict[str, Any], repo_dir: Path = ROOT) -> tuple[bool, str | None, str]:
    """Host-verify an allowlisted standalone `repro_cmd` in a detached worktree + isolated env."""
    parsed = _parse_safe_repro_cmd(item.get("repro_cmd"), repo_dir=repo_dir)
    if parsed is None:
        return False, None, ""
    argv, display_cmd = parsed
    if argv[0] == "node" and not shutil.which("node"):
        return False, None, ""
    tmux_sock = f"gl-repro-{os.getpid()}"
    try:
        with _detached_explore_worktree(repo_dir) as repro_wt, tempfile.TemporaryDirectory(prefix="gl-bughunt-repro-") as tmp:
            tmp_p = Path(tmp)
            home_dir = tmp_p / "home"
            dev_home = tmp_p / "dev-home"
            home_dir.mkdir(parents=True, exist_ok=True)
            dev_home.mkdir(parents=True, exist_ok=True)
            env = _playwright_env(repro_wt) if argv[0] == "node" else dict(os.environ)
            env.pop("GREENLIGHT_RUN", None)
            env["GREENLIGHT_HOME"] = str(home_dir)
            env["GREENLIGHT_DEV_HOME"] = str(dev_home)
            env["GREENLIGHT_USAGE"] = "off"
            env["GREENLIGHT_ME"] = "octo"
            env["GREENLIGHT_ADE"] = "native"
            env["GREENLIGHT_TMUX_SOCKET"] = tmux_sock
            try:
                cp = subprocess.run(argv, cwd=str(repro_wt), env=env, capture_output=True, text=True, timeout=60)
            finally:
                _kill_tmux_socket(tmux_sock)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False, None, ""
    if cp.returncode in (0, 2, 126, 127):
        return False, None, ""
    out_s = (cp.stdout or "").strip()
    if out_s.startswith("{"):
        with contextlib.suppress(ValueError):
            payload = json.loads(out_s)
            if isinstance(payload, dict) and payload.get("skipped"):
                return False, None, ""
    combined = f"{cp.stdout or ''}\n{cp.stderr or ''}".strip()
    if _BAD_REPRO_OUTPUT_RE.search(combined):
        return False, None, ""
    return True, display_cmd, f"Host-verified repro_cmd failed (rc={cp.returncode}): {combined[-600:]}"


def _verify_llm_repro_steps(
    item: dict[str, Any], fixture: str, oracle: str, run_dir: Path,
) -> tuple[bool, str | None, str | None]:
    """Independently verify LLM-supplied `repro_steps` on a fresh `--uitest` session; never trust self-attestation."""
    steps = item.get("repro_steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(s, dict) and s.get("op") for s in steps):
        return False, None, None
    try:
        ok, observed = replay_trace(steps, fixture=fixture, target_oracle=oracle)
    except Exception:
        return False, None, None
    matched = next(
        (
            f for f in (observed or [])
            if isinstance(f, dict) and f.get("oracle") == oracle and f.get("fingerprint")
        ),
        None,
    )
    if not ok or matched is None:
        return False, None, None
    verify_fp = str(matched["fingerprint"])
    trace_p = save_trace_file(run_dir / "traces" / f"llm-{fixture}-{verify_fp}.jsonl", fixture, steps)
    return True, str(trace_p), verify_fp


def _mark_own_worktree(wt_dir: Path, repo_dir: Path, src_ref: str) -> None:
    """Mark a temp worktree cut from `src_ref` in `repo_dir`: own only when that source is; an untrusted source (review,
    fork or flagged branch, a foreign ref, a detached HEAD) keeps its verdict on the copy, so no agent gets session trust
    for the same commits. Raises OSError when the untrusted flag can't be written (the caller removes the worktree)."""
    if not harness or not hasattr(harness, "mark_own_worktree"):
        return
    repo = str(repo_dir)
    if harness.is_untrusted_create(repo, "", base=src_ref) or (src_ref == "HEAD" and harness.is_untrusted_checkout(repo)):
        harness.mark_untrusted_worktree(str(wt_dir))
    else:
        harness.mark_own_worktree(str(wt_dir))


def _remove_own_worktree(repo_dir: Path, wt_dir: Path) -> bool:
    snap = harness.worktree_snapshot(str(wt_dir)) if harness and hasattr(harness, "worktree_snapshot") else None
    rm_ok = False
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        rm = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(wt_dir)],
            capture_output=True, timeout=30,
        )
        rm_ok = rm.returncode == 0
    shutil.rmtree(wt_dir, ignore_errors=True)
    if harness and hasattr(harness, "unmark_own_worktree"):
        harness.unmark_own_worktree(str(wt_dir), snapshot=snap)
    return rm_ok


@contextlib.contextmanager
def _detached_explore_worktree(repo_dir: Path):
    """Create a temporary named-branch git worktree for Track B so exploration can never dirty `repo_dir`."""
    explore_wt = Path(tempfile.mkdtemp(prefix="gl-bughunt-wt-explore-"))
    shutil.rmtree(explore_wt, ignore_errors=True)
    branch = f"bughunt/explore-{os.getpid()}-{secrets.token_hex(4)}"
    added = False
    try:
        cp = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "add", "-b", branch, str(explore_wt), "HEAD"],
            capture_output=True, text=True, timeout=60,
        )
        if cp.returncode != 0:
            err = (cp.stderr or cp.stdout or f"exit {cp.returncode}").strip()
            raise RuntimeError(f"git worktree add failed: {err[:200]}")
        added = True
        _mark_own_worktree(explore_wt, repo_dir, "HEAD")
        yield explore_wt
    finally:
        rm_ok = _remove_own_worktree(repo_dir, explore_wt)
        # Prune first: git refuses to delete a branch a registered (even missing) worktree still has checked out.
        if not added or not rm_ok:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["git", "-C", str(repo_dir), "worktree", "prune"],
                    capture_output=True, timeout=30,
                )
        if added:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["git", "-C", str(repo_dir), "branch", "-D", "--", branch], capture_output=True, timeout=30)


def _build_llm_findings(
    raw_items: list[dict[str, Any]], recent_files: set[str], run_dir: Path, repo_dir: Path = ROOT,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict) or not item.get("summary") or _is_placeholder_finding(item):
            continue
        oracle = str(item.get("oracle") or "visual_issue")
        if oracle not in ORACLE_SCORES:
            oracle = "visual_issue"
        fixture = str(item.get("fixture") or "default")
        raw_files = item.get("files")
        files: list[str] = [str(x) for x in raw_files] if isinstance(raw_files, list) else []
        where_s = str(item.get("where") or "")
        overlap = (
            oracle == "commit_regression"
            or bool(set(files) & recent_files)
            or any(Path(rf).name in where_s for rf in recent_files if rf)
        )
        verified_repro, trace_path, verify_fp = _verify_llm_repro_steps(item, fixture, oracle, run_dir)
        verified_cmd: str | None = None
        cmd_note = ""
        if not verified_repro and item.get("repro_cmd"):
            verified_repro, verified_cmd, cmd_note = _verify_llm_repro_cmd(item, repo_dir=repo_dir)
        details_s = str(item.get("details") or "")
        if cmd_note:
            details_s = f"{details_s}\n{cmd_note}".strip()
        finding = make_finding(
            oracle=oracle,
            track="llm_diff",
            fixture=fixture,
            title=str(item.get("title") or item["summary"][:100]),
            summary=str(item["summary"]),
            details=details_s,
            where=where_s,
            files=files,
            reproducible=verified_repro,
            trace_path=trace_path,
            recent_commit_overlap=overlap,
        )
        if verify_fp:
            finding["verify_fingerprint"] = verify_fp
        if verified_cmd:
            finding["repro_cmd"] = verified_cmd
        findings.append(finding)
    return findings


def run_llm_explorer(
    repo_dir: Path,
    commits: list[dict],
    recent_files: set[str],
    run_dir: Path,
    status_out: dict[str, Any] | None = None,
    known_titles: list[str] | None = None,
    diag_context: list[str] | None = None,
) -> list[dict]:
    """Ask a headless coding agent to exercise recently changed flows against a live --uitest app."""
    if sys.platform != "darwin":
        if status_out is not None:
            status_out.update({"status": "skipped", "detail": "macOS only"})
        return []
    commit_lines = "\n".join(
        f"- {c['sha']} {c['subject']} ({', '.join(c['files'][:6])})" for c in commits[:LLM_MAX_COMMITS]
    )
    if not commit_lines:
        commit_lines = "- (No commits in window — focus on long-tail interactive UI flows: look dialog, palette, diff, settings, chat)"

    diff_stat = _get_recent_diff_stat(repo_dir, commits, limit=5)
    track_b_ctx = _load_track_b_context(repo_dir, commits, recent_files)
    focus_area = _daily_llm_focus()
    shots_dest = run_dir / "screenshots" / "llm"
    shots_dest.mkdir(parents=True, exist_ok=True)
    shots_stage = Path(tempfile.mkdtemp(prefix="gl-bughunt-shots-"))
    try:
        prompt = _build_llm_explorer_prompt(
            commit_lines,
            shots_stage,
            diff_stat=diff_stat,
            known_titles=known_titles,
            focus_area=focus_area,
            diag_context=diag_context,
            track_b_context=track_b_ctx,
        )
        try:
            with _detached_explore_worktree(repo_dir) as explore_wt, diag.span("bughunt", phase="llm_explorer"):
                out, rc, eng = run_agent_with_fallback(
                    prompt, cwd=explore_wt, timeout_mins=15, mode="explore", add_dirs=[shots_stage],
                )
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if status_out is not None:
                status_out.update({"status": "error", "detail": str(exc)[:200]})
            return []
        for shot_file in shots_stage.glob("*"):
            if shot_file.is_file():
                with contextlib.suppress(OSError):
                    shutil.copy2(shot_file, shots_dest / shot_file.name)
    finally:
        shutil.rmtree(shots_stage, ignore_errors=True)

    # Never extract findings from echoed prompt text when the agent exited non-zero.
    if rc != 0:
        has_json = False
        raw_items: list = []
        meta: dict = {}
    else:
        has_json, raw_items, meta = parse_bughunt_result(out)
    run_status = _classify_llm_explorer_run(out, rc, eng, has_json, raw_items, meta)
    if status_out is not None:
        status_out.update(run_status)
    (run_dir / "llm-explorer.log").write_text(
        f"engine={eng} rc={rc} status={run_status['status']} detail={run_status['detail']}\n\n{out}"
    )
    return _build_llm_findings(raw_items, recent_files, run_dir, repo_dir=repo_dir)


# ---------------------------------------------------------------------------
# Optional Tier-2 macOS VM HID smoke check
# ---------------------------------------------------------------------------

def run_vm_hid(repo_dir: Path, run_dir: Path) -> list[dict]:
    """Run optional Tier-2 macOS VM HID smoke via scripts/vm_test.sh if tart or lume is available."""
    if sys.platform != "darwin" or not (shutil.which("tart") or shutil.which("lume")):
        return []
    out_dir = run_dir / "vm-shots"
    out_dir.mkdir(parents=True, exist_ok=True)
    with diag.span("bughunt", phase="vm_hid"):
        try:
            p = subprocess.run(
                ["bash", str(repo_dir / "scripts" / "vm_test.sh"), "--run", "scripts/vm_hid_smoke.sh", "--out", str(out_dir)],
                cwd=str(repo_dir), capture_output=True, text=True, timeout=900,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return [make_finding(
                oracle="crash", track="vm", fixture="vm-hid",
                title="Tier-2 VM HID run errored", summary=str(e),
                where="scripts/vm_hid_smoke.sh", reproducible=False,
            )]
        if p.returncode != 0:
            return [make_finding(
                oracle="baseline_regression", track="vm", fixture="vm-hid",
                title=f"Tier-2 VM HID smoke failed (exit {p.returncode})",
                summary=f"vm_hid_smoke.sh exited with {p.returncode}",
                details=(p.stdout + "\n" + p.stderr)[-3000:],
                where="scripts/vm_hid_smoke.sh", reproducible=True,
            )]
    return []


# ---------------------------------------------------------------------------
# Stage 4: Repro-First Autonomous Draft PR Patcher (Top-N Priority Cap)
# ---------------------------------------------------------------------------

def _verify_trace_replay(wt_dir: Path, finding: dict[str, Any], touched_files: list[str] | None = None) -> tuple[bool, str]:
    """Confirm the minimized UI trace no longer triggers the bug on the patched worktree."""
    touches_swift = touched_files is None or any(p.startswith("app/Sources/") and p.endswith(".swift") for p in touched_files)
    wt_bin: Path | None = None
    owned_bin = False
    try:
        if touches_swift:
            wt_bin = Path(tempfile.gettempdir()) / f"gl-bughunt-verify-{os.getpid()}-{finding['fingerprint']}"
            owned_bin = True
            wt_srcs = sorted((wt_dir / "app" / "Sources").glob("*.swift"))
            wt_tests = sorted((wt_dir / "app" / "Tests").glob("*.swift"))
            cmd = ["swiftc", "-Onone", "-DGREENLIGHT_TESTS", *[str(s) for s in (*wt_srcs, *wt_tests)], "-o", str(wt_bin)]
            if platform.machine() == "arm64":
                cmd = ["arch", "-arm64", *cmd]
            cp = subprocess.run(cmd, env=uitest.swift_env(wt_dir), capture_output=True, text=True, timeout=180)
            if cp.returncode != 0:
                return False, f"Worktree swiftc build failed:\n{(cp.stderr or cp.stdout)[-1000:]}"
        else:
            wt_bin = uitest.build_test_binary()
        fx, tr_steps = load_trace_file(Path(finding["trace_path"]))
        old_root = uitest.ROOT
        try:
            uitest.ROOT = wt_dir
            target_fp = finding.get("verify_fingerprint") or finding["fingerprint"]
            still_fails, _ = replay_trace(tr_steps, fixture=fx, binary=wt_bin, target_fingerprint=target_fp)
        finally:
            uitest.ROOT = old_root
        if still_fails:
            return False, "Trace replay verification failed: bug still reproduces after patch."
        return True, "trace-replay: PASS (bug no longer reproduces)"
    except Exception as e:
        return False, f"Trace replay verification errored: {e}"
    finally:
        if owned_bin and wt_bin is not None:
            wt_bin.unlink(missing_ok=True)


def _classify_patch_tier(all_touched: list[str]) -> tuple[str, set[str]]:
    """Classify touched files via `verify_grade.classify_diff` (soft-imported) into `(tier, required_gates)`."""
    if vg is not None and hasattr(vg, "classify_diff") and all_touched:
        try:
            info = vg.classify_diff(all_touched)
            if isinstance(info, dict):
                return str(info.get("tier") or "python"), set(info.get("required_gates") or ())
        except Exception:
            pass
    if any(p.startswith(("app/Sources/", "app/Tests/")) and p.endswith(".swift") for p in all_touched):
        return "swift", set()
    if any(p.startswith("app/") and p.endswith(".html") for p in all_touched):
        return "web", set()
    return ("python" if all_touched else "unknown"), set()


def _verification_gates(all_touched: list[str], base_ref: str | None = None) -> list[tuple[str, list[str], int]]:
    """Build the independent host-side verification command list with CI parity based on touched files."""
    py = _python_cmd()
    diff_cmd = [*py, "scripts/check_diff_quality.py", *(["--base", base_ref] if base_ref else [])]
    gates: list[tuple[str, list[str], int]] = [
        ("check_safety", [*py, "scripts/check_safety.py"], 60),
        ("tokens", [*py, "scripts/tokens.py", "check"], 60),
        ("icons", [*py, "scripts/icons.py", "check"], 60),
        ("js_lint", [*py, "scripts/js_lint.py"], 60),
        ("check_diff_quality", diff_cmd, 120),
        ("test_release", [*py, "tests/test_release.py"], 60),
        ("test-py", ["make", "test-py"], SUITE_SECS["test-py"]),
    ]
    if shutil.which("ruff"):
        gates.insert(0, ("ruff", ["ruff", "check", "scripts/", "tests/", "app/kokoro.py"], 120))
    sh_files = [p for p in all_touched if p.endswith(".sh") or p.startswith(".githooks/")]
    if sh_files and shutil.which("shellcheck"):
        gates.append(("shellcheck", ["shellcheck", "-S", "warning", *sh_files], 60))
    if sys.platform == "darwin":
        gates.append(("typecheck", ["make", "typecheck"], SUITE_SECS["typecheck"]))
    _, req_gates = _classify_patch_tier(all_touched)
    touches_app = any(
        (p.startswith("app/") and p.endswith(".html"))
        or (p.startswith(("app/Sources/", "app/Tests/")) and p.endswith(".swift"))
        for p in all_touched
    )
    needs_js = touches_app or bool(req_gates & {"test-js", "test-webkit"})
    needs_swift_ui = touches_app or bool(req_gates & {"test-swift", "test-ui"})
    if needs_js and _has_playwright():
        gates.append(("test-js", ["make", "test-js"], SUITE_SECS["test-js"]))
        if _has_playwright_browser("webkit"):
            gates.append(("test-webkit", ["make", "test-webkit"], SUITE_SECS["test-webkit"]))
    if needs_swift_ui and sys.platform == "darwin":
        gates.append(("test-swift", ["make", "test-swift"], SUITE_SECS["test-swift"]))
        gates.append(("test-ui", ["make", "test-ui"], SUITE_SECS["test-ui"]))
    return gates


def _is_stray_artifact(rel_path: str) -> bool:
    p = Path(rel_path)
    if p.name in _STRAY_NAMES or p.suffix.lower() in _STRAY_SUFFIXES:
        return True
    return any(part in _STRAY_DIRS for part in p.parts)


def _parse_porcelain_paths(stdout: str) -> tuple[list[str], list[str]]:
    """Return (tracked_or_intended_paths, untracked_stray_paths) from `git status --porcelain -uall`."""
    intended: list[str] = []
    stray_untracked: list[str] = []
    for raw in stdout.splitlines():
        if len(raw) < 4:
            continue
        code = raw[:2]
        path_part = raw[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        if not path_part:
            continue
        if code == "??" and _is_stray_artifact(path_part):
            stray_untracked.append(path_part)
        elif not _is_stray_artifact(path_part):
            intended.append(path_part)
    return sorted(set(intended)), sorted(set(stray_untracked))


def _stage_intended_changes(wt_dir: Path) -> tuple[bool, list[str], str]:
    """Stage only intended patch/test files explicitly (never `git add -A`) and drop stray untracked artifacts."""
    st = subprocess.run(
        ["git", "-C", str(wt_dir), "status", "--porcelain", "-uall"],
        capture_output=True, text=True, timeout=30,
    )
    if st.returncode != 0:
        return False, [], f"git status failed: {(st.stderr or st.stdout).strip()}"
    intended, stray = _parse_porcelain_paths(st.stdout or "")
    for rel in stray:
        target = (wt_dir / rel).resolve()
        if target.is_relative_to(wt_dir.resolve()):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
    if not intended:
        return True, [], ""
    try:
        add_res = subprocess.run(
            ["git", "-C", str(wt_dir), "add", "--", *intended],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, [], f"git add failed: {e}"
    if add_res.returncode != 0:
        return False, [], f"git add failed: {(add_res.stderr or add_res.stdout).strip()}"
    return True, intended, ""


def _check_tests_not_weakened(wt_dir: Path, base_ref: str) -> tuple[bool, str]:
    """Use `audit.test_signals` to reject weakened/skipped test assertions in the branch diff."""
    try:
        import audit
    except ImportError:
        return True, "audit module unavailable"
    diff_p = subprocess.run(
        ["git", "-C", str(wt_dir), "diff", f"{base_ref}..HEAD"],
        capture_output=True, text=True, timeout=30,
    )
    if diff_p.returncode != 0:
        return True, "diff unavailable"
    sig = audit.test_signals(diff_p.stdout or "")
    if not sig:
        return True, "no test assertion regressions"
    if "Skip/only added:" in sig:
        return False, f"GenuineFix gate failed: test skip/only added ({sig})"
    m = re.search(r"Test files: (\d+) assertion lines removed, (\d+) added", sig)
    if m and int(m.group(1)) > 0 and int(m.group(2)) < int(m.group(1)):
        return False, f"GenuineFix gate failed: assertions weakened ({sig})"
    return True, f"test-signals: PASS ({sig})"


def _targeted_test_cmd(base_wt: Path, rel_path: str) -> tuple[list[str] | None, bool, str]:
    """Resolve (cmd, is_pytest, skip_or_error_msg) for running one targeted test file on `base_wt`."""
    full = base_wt / rel_path
    if not full.is_file():
        return None, False, f"{rel_path} missing in base worktree"
    if rel_path.endswith(".py"):
        try:
            ast.parse(full.read_text(), filename=rel_path)
        except SyntaxError as e:
            return None, False, f"{rel_path} has SyntaxError on base_ref: {e}"
        try:
            import run_py_tests
            kind = run_py_tests.classify_test_file(full)
            is_pytest = kind in ("pytest", "both")
            cmd = run_py_tests.pytest_cmd([full]) if is_pytest else run_py_tests.script_cmd(full)
            return cmd, is_pytest, ""
        except Exception:
            return [*_python_cmd(), str(full)], False, ""
    if rel_path.endswith(".cjs"):
        if not _has_playwright(base_wt):
            return None, False, f"{rel_path} skipped (playwright unavailable)"
        return ["node", str(full)], False, ""
    if rel_path.startswith("app/Tests/") and rel_path.endswith(".swift"):
        if sys.platform != "darwin":
            return None, False, f"{rel_path} skipped (macOS only)"
        return ["make", "test-swift"], False, ""
    return None, False, f"{rel_path} unsupported test runner"


def _run_targeted_test_on_base(base_wt: Path, rel_path: str, env: dict[str, str]) -> tuple[bool, str]:
    """Run one regression test file on unpatched `base_wt`. Returns (failed_as_expected, detail)."""
    cmd, is_pytest, err = _targeted_test_cmd(base_wt, rel_path)
    if cmd is None:
        return False, err
    try:
        p = subprocess.run(cmd, cwd=str(base_wt), env=env, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{rel_path} errored on base: {e}"
    if p.returncode == 0:
        return False, f"{rel_path} passed unexpectedly on base_ref"
    if is_pytest and p.returncode != 1:
        return False, f"{rel_path} failed collection/setup on base_ref (pytest rc={p.returncode})"
    if rel_path.endswith(".py"):
        combined_out = f"{p.stdout or ''}\n{p.stderr or ''}"
        if re.search(r"\b(?:ImportError|ModuleNotFoundError)\b", combined_out):
            return False, f"{rel_path} failed with ImportError/ModuleNotFoundError on base_ref"
    return True, f"{rel_path} failed on {base_wt.name} (rc={p.returncode})"


def _verify_red_on_base(wt_dir: Path, test_files: list[str], base_ref: str) -> tuple[bool, str]:
    """Mechanically prove at least one added/changed regression test FAILS on unpatched `base_ref`."""
    candidates = [
        p for p in test_files
        if (p.startswith("tests/") and p.endswith((".py", ".cjs")))
        or (p.startswith("app/Tests/") and p.endswith(".swift"))
    ]
    if not candidates:
        return False, "Red-on-base gate failed: no runnable regression test file found."
    base_wt = Path(tempfile.mkdtemp(prefix="gl-bughunt-red-"))
    shutil.rmtree(base_wt, ignore_errors=True)
    try:
        add = subprocess.run(
            ["git", "-C", str(wt_dir), "worktree", "add", "--detach", str(base_wt), base_ref],
            capture_output=True, text=True, timeout=60,
        )
        if add.returncode != 0:
            return False, f"Red-on-base gate failed: could not checkout {base_ref}: {(add.stderr or add.stdout).strip()}"
        for rel in candidates:
            src = wt_dir / rel
            if not src.is_file():
                continue
            dst = base_wt / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        env = _playwright_env(base_wt)
        details: list[str] = []
        for rel in candidates:
            red, msg = _run_targeted_test_on_base(base_wt, rel, env)
            details.append(msg)
            if red:
                return True, f"red-on-base: PASS ({msg})"
        return False, f"Red-on-base gate failed: regression test(s) passed on {base_ref} ({'; '.join(details)})."
    finally:
        subprocess.run(["git", "-C", str(wt_dir), "worktree", "remove", "--force", str(base_wt)], capture_output=True)
        shutil.rmtree(base_wt, ignore_errors=True)


def verify_patch_worktree(
    wt_dir: Path, finding: dict[str, Any], base_ref: str = "HEAD~1", check_red_on_base: bool = True,
) -> tuple[bool, str]:
    """Independent host-side verification gate (repro-first Red->Green, GenuineFix, CI parity)."""
    notes = []
    st = subprocess.run(["git", "-C", str(wt_dir), "status", "--porcelain"], capture_output=True, text=True)
    changed = [line[3:].strip() for line in st.stdout.splitlines() if line.strip()]
    diff_committed = subprocess.run(
        ["git", "-C", str(wt_dir), "diff", "--name-only", f"{base_ref}..HEAD"], capture_output=True, text=True,
    )
    committed_files = [l.strip() for l in diff_committed.stdout.splitlines() if l.strip()] if diff_committed.returncode == 0 else []
    all_touched = sorted(set(changed) | set(committed_files))
    if not all_touched:
        return False, "No code changes produced by patcher."
    test_files = [p for p in all_touched if _is_test_file(p)]
    if not test_files:
        return False, f"Repro-first gate failed: no test file modified/added in tests/ or app/Tests/ (touched: {all_touched})."
    notes.append(f"Touched files ({len(all_touched)}): {', '.join(all_touched[:10])}")

    ok_sig, sig_note = _check_tests_not_weakened(wt_dir, base_ref)
    if not ok_sig:
        return False, sig_note
    notes.append(sig_note)

    env = _playwright_env(wt_dir)
    for gname, cmd, timeout in _verification_gates(all_touched, base_ref=base_ref):
        try:
            p = subprocess.run(cmd, cwd=str(wt_dir), env=env, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Verification gate `{gname}` crashed: {e}"
        if p.returncode != 0:
            tail = ((p.stdout or "") + "\n" + (p.stderr or ""))[-1200:]
            return False, f"Verification gate `{gname}` failed (rc={p.returncode}):\n{tail}"
        notes.append(f"{gname}: PASS")

    if check_red_on_base:
        ok_red, red_note = _verify_red_on_base(wt_dir, test_files, base_ref)
        if not ok_red:
            return False, red_note
        notes.append(red_note)

    if sys.platform == "darwin" and finding.get("trace_path") and Path(finding["trace_path"]).is_file():
        ok, replay_note = _verify_trace_replay(wt_dir, finding, touched_files=all_touched)
        if not ok:
            return False, replay_note
        notes.append(replay_note)

    return True, "\n".join(notes)


def _build_patch_prompt(finding: dict[str, Any], wt_dir: Path, base_ref: str, branch: str, replay_hint: str) -> str:
    return f"""You are Greenlight's autonomous nightly bug fixer working in an isolated worktree (`{wt_dir}`).

Target finding (priority {finding['priority']}, oracle `{finding['oracle']}`, fixture `{finding['fixture']}`):
- Title: {finding['title']}
- Summary: {finding['summary']}
- Location: {finding.get('where') or 'unknown'}
- Repro command: `{replay_hint}`
- Details:
```
{finding.get('details', '')[:2500]}
```

Strict 4-gate contract (do NOT skip any gate):
1. **Repro-first failing test:** Write a clean, focused regression test in `tests/` (or `app/Tests/*.swift` for Swift bugs) that reproduces this bug, and run it BEFORE editing production code to prove it fails on `{base_ref}`. The host will mechanically verify your test fails on `{base_ref}` and passes on `HEAD`. If you cannot reproduce the bug with a failing test, stop immediately and explain why without editing production files.
2. **Minimal fix:** Implement the smallest, cleanest fix respecting `AGENTS.md` (stdlib-only Python, functions <= 100 lines, C901 <= 15, privacy rules, no raw quoted interpolation in Swift `evaluateJavaScript`).
3. **Verify:** Confirm your new test passes, `make lint`, `make check-diff`, and `make test-py` pass (and if you changed `app/`, `make typecheck`, `make test-swift`, `make test-js`, `make test-webkit`, and `make test-ui` pass).
4. **Safety & privacy:** Confirm `python3 scripts/check_safety.py` and `python3 tests/test_release.py` pass.

Leave your fix cleanly committed on branch `{branch}` with a concise commit message (do NOT push; the orchestrator verifies and opens the Draft PR).
"""


def _build_repair_prompt(
    finding: dict[str, Any], wt_dir: Path, branch: str, verify_notes: str, round_num: int, max_rounds: int,
) -> str:
    return f"""You are Greenlight's autonomous nightly bug fixer in repair round {round_num}/{max_rounds} inside worktree `{wt_dir}` (branch `{branch}`).

Your patch for `{finding['title']}` failed host-side verification:
```
{verify_notes[:2200]}
```

Fix ONLY the failing verification gate(s) above:
- Do NOT weaken, delete, or skip any test assertions.
- Ensure your regression test still fails on the unpatched base commit and passes with your fix.
- Keep all changes minimal, clean, stdlib-only Python (functions <= 100 lines, C901 <= 15), and free of stray debug files.
- Commit your repair cleanly on `{branch}` (do NOT push).
"""


def _sanitize_outbound_text(text: str, repo_dir: Path | None = None) -> str:
    """Strip/relativize local home paths and scrub secrets/PII before any outbound PR text leaves the box."""
    s = str(text or "")
    if repo_dir is not None:
        s = s.replace(str(repo_dir.resolve()), ".")
        s = s.replace(str(repo_dir), ".")
    s = s.replace(str(bughunt_home()), "<bughunt-home>")
    s = s.replace(str(Path.home()), "<home>")
    s = _HOME_PATH_RE.sub("<home>", s)
    try:
        import audit
        s = audit.redact_diff_pii(audit.redact_secrets(s))
    except ImportError:
        pass
    return s


def _load_leak_patterns() -> list[re.Pattern[str]]:
    leak_file = _greenlight_home() / "leak.re"
    if not leak_file.is_file():
        return []
    pats: list[re.Pattern[str]] = []
    try:
        for line in leak_file.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            with contextlib.suppress(re.error):
                pats.append(re.compile(line, re.I))
    except OSError:
        return []
    return pats


def _check_outbound_privacy(text: str, wt_dir: Path | None = None, base_ref: str | None = None) -> tuple[bool, str]:
    """Fail-closed privacy check (`audit.secrets` + `leak.re`) on PR text and branch diff before pushing."""
    audit: Any = None
    try:
        import audit as _audit
        audit = _audit
    except ImportError:
        pass
    if audit is not None:
        hits = audit.secrets(text)
        if hits:
            return False, f"Outbound privacy gate blocked PR metadata: {hits[0][0]}"
    for rx in _load_leak_patterns():
        if rx.search(text):
            return False, "Outbound privacy gate blocked PR metadata: matched leak.re"
    if wt_dir is not None and base_ref:
        dp = subprocess.run(
            ["git", "-C", str(wt_dir), "diff", f"{base_ref}..HEAD"],
            capture_output=True, text=True, timeout=30,
        )
        if dp.returncode == 0 and dp.stdout:
            if audit is not None:
                dhits = audit.secrets(dp.stdout, diff=True)
                if dhits:
                    return False, f"Outbound privacy gate blocked branch diff: {dhits[0][0]}"
            for rx in _load_leak_patterns():
                if rx.search(dp.stdout):
                    return False, "Outbound privacy gate blocked branch diff: matched leak.re"
    return True, "ok"


def _pr_replay_hint(finding: dict[str, Any]) -> str:
    if finding.get("trace_path"):
        return f"python3 scripts/bughunt.py replay <run-dir>/traces/{Path(finding['trace_path']).name}"
    if finding.get("repro_cmd"):
        return _sanitize_outbound_text(str(finding["repro_cmd"]))
    return "See details below"


def _format_pr_quality_sections(
    wt_dir: Path,
    review_summary_md: str = "",
    evidence_md: str = "",
    checklist_suggestion: str = "",
) -> str:
    sections: list[str] = []
    for raw, heading in (
        (review_summary_md, "### Cross-model review & grade"),
        (evidence_md, "### App try-out evidence"),
        (checklist_suggestion, "### Suggested checklist addition"),
    ):
        safe = _sanitize_outbound_text(raw, repo_dir=wt_dir).strip()
        if not safe:
            continue
        sections.append(f"\n{safe}\n" if safe.startswith("#") else f"\n{heading}\n{safe}\n")
    return "".join(sections)


def _push_and_create_draft_pr(
    wt_dir: Path,
    finding: dict[str, Any],
    branch: str,
    replay_hint: str,
    verify_notes: str,
    base_ref: str | None = None,
    review_summary_md: str = "",
    evidence_md: str = "",
    checklist_suggestion: str = "",
) -> tuple[str, str | None, str]:
    fp = finding["fingerprint"]
    safe_title = _sanitize_outbound_text(f"[Nightly Bug Hunt] {finding['title'][:95]}", repo_dir=wt_dir)
    safe_replay = _sanitize_outbound_text(replay_hint, repo_dir=wt_dir)
    safe_summary = _sanitize_outbound_text(finding["summary"], repo_dir=wt_dir)
    safe_verify = _sanitize_outbound_text(verify_notes, repo_dir=wt_dir)
    safe_where = _sanitize_outbound_text(str(finding.get("where") or "unknown"), repo_dir=wt_dir)
    quality_sections = _format_pr_quality_sections(
        wt_dir,
        review_summary_md=review_summary_md,
        evidence_md=evidence_md,
        checklist_suggestion=checklist_suggestion,
    )
    pr_body = f"""## Nightly Bug Hunt — Automated Draft Fix

- **Priority score:** `{finding['priority']}` (`{finding['oracle']}`)
- **Track:** `{', '.join(finding.get('tracks') or [finding['track']])}`
- **Fixture(s):** `{', '.join(finding.get('fixtures') or [finding['fixture']])}`
- **Location:** `{safe_where}`
- **Repro command:** `{safe_replay}`

### Observed issue
{safe_summary}

### Host-side verification
```
{safe_verify}
```
{quality_sections}
---
<sub>Generated autonomously by `scripts/bughunt.py` (repro-first Draft PR; never auto-merged).</sub>
<sub>bughunt-fingerprint: {fp}</sub>
"""
    ok_priv, priv_note = _check_outbound_privacy(f"{safe_title}\n{pr_body}", wt_dir=wt_dir, base_ref=base_ref)
    if not ok_priv:
        return "privacy_blocked", None, priv_note

    push = subprocess.run(
        ["git", "-C", str(wt_dir), "push", "-u", "origin", branch, "--force-with-lease"],
        capture_output=True, text=True, timeout=60,
    )
    if push.returncode != 0:
        return "push_failed", None, f"git push failed: {push.stderr.strip()}"

    repo_args = _gh_repo_args(wt_dir)
    pr_cmd = ["gh", "pr", "create", *repo_args, "--draft", "--title", safe_title, "--body", pr_body, "--head", branch, "--label", PR_LABEL]
    pr = subprocess.run(pr_cmd, cwd=str(wt_dir), capture_output=True, text=True, timeout=60)
    if pr.returncode != 0 and "label" in (pr.stderr or "").lower():
        # The label is how later runs find this PR (dedup, closed-PR suppression, reaper): create it, then retry.
        # A hung create (TimeoutExpired) still falls through to the retry and the unlabelled fallback.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["gh", "label", "create", *repo_args, PR_LABEL, "--description", "Opened by scripts/bughunt.py"],
                           cwd=str(wt_dir), capture_output=True, text=True, timeout=30)
        pr = subprocess.run(pr_cmd, cwd=str(wt_dir), capture_output=True, text=True, timeout=60)
    if pr.returncode != 0 and "label" in (pr.stderr or "").lower():
        pr = subprocess.run(
            ["gh", "pr", "create", *repo_args, "--draft", "--title", safe_title, "--body", pr_body, "--head", branch],
            cwd=str(wt_dir), capture_output=True, text=True, timeout=60,
        )
    if pr.returncode != 0:
        return "pr_failed", None, f"gh pr create failed: {(pr.stderr or pr.stdout).strip()}"
    pr_url = pr.stdout.strip().splitlines()[-1] if pr.stdout.strip() else ""
    return "opened", pr_url, safe_verify


def _commit_worktree_changes(wt_dir: Path, message: str) -> tuple[bool, str]:
    ok_stage, staged, err = _stage_intended_changes(wt_dir)
    if not ok_stage:
        return False, err
    if not staged:
        return True, ""
    cm = subprocess.run(
        ["git", "-C", str(wt_dir), "commit", "-m", message],
        capture_output=True, text=True, timeout=60,
    )
    if cm.returncode != 0:
        return False, f"git commit failed: {(cm.stderr or cm.stdout).strip()}"
    return True, ""


def _touched_branch_files(wt_dir: Path, base_ref: str, fallback_files: list[str] | None = None) -> list[str]:
    """Return sorted files touched between `base_ref` and `HEAD` (with optional finding file fallback)."""
    files: set[str] = set()
    try:
        dp = subprocess.run(
            ["git", "-C", str(wt_dir), "diff", "--name-only", f"{base_ref}..HEAD"],
            capture_output=True, text=True, timeout=30,
        )
        if dp.returncode == 0:
            files.update(line.strip() for line in (dp.stdout or "").splitlines() if line.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    if files:
        return sorted(files)
    return sorted({str(p).strip() for p in (fallback_files or ()) if str(p).strip()})


def _build_review_repair_prompt(finding: dict[str, Any], wt_dir: Path, branch: str, feedback: str) -> str:
    return f"""You are Greenlight's autonomous nightly bug fixer in a targeted cross-model review repair pass inside worktree `{wt_dir}` (branch `{branch}`).

Your patch for `{finding['title']}` passed automated verification gates, but cross-model review requested targeted fixes:
```
{feedback[:2200]}
```

Address ONLY the reviewer feedback above:
- Do NOT weaken, delete, or skip any test assertions.
- Keep all changes minimal, clean, stdlib-only Python (functions <= 100 lines, C901 <= 15), and free of stray debug files.
- Commit your repair cleanly on `{branch}` (do NOT push).
"""


def _run_verify_repair_loop(
    wt_dir: Path,
    finding: dict[str, Any],
    base_ref: str,
    branch: str,
    log_path: Path,
    patch_add_dirs: list[Path] | None,
    max_repair_rounds: int,
    eng: str,
    tier: str,
) -> tuple[bool, str, str, str]:
    """Run initial verify + bounded verify-repair rounds. Returns (ok, verify_notes, last_eng, commit_err)."""
    fp = finding["fingerprint"]
    ok, verify_notes = verify_patch_worktree(wt_dir, finding, base_ref=base_ref)
    _emit_bughunt_diag("patch", status="ok" if ok else "retry", tier=tier, engine=eng, round=0, gates_failed=0 if ok else 1)
    last_eng = eng
    for r_idx in range(1, max(0, max_repair_rounds) + 1):
        if ok:
            break
        repair_prompt = _build_repair_prompt(finding, wt_dir, branch, verify_notes, r_idx, max_repair_rounds)
        with diag.span("bughunt", phase="patch_repair"):
            r_out, r_rc, r_eng = run_agent_with_fallback(
                repair_prompt, cwd=wt_dir, timeout_mins=8, mode="patch", add_dirs=patch_add_dirs,
            )
            last_eng = r_eng
            with open(log_path, "a") as lf:
                lf.write(f"\n=== repair {r_idx} (engine={r_eng} rc={r_rc}) ===\n{r_out}\n")
        ok_cm, cm_err = _commit_worktree_changes(wt_dir, f"fix: repair verification gate #{r_idx} (bughunt {fp})")
        if not ok_cm:
            return False, verify_notes, last_eng, cm_err
        ok, verify_notes = verify_patch_worktree(wt_dir, finding, base_ref=base_ref)
        _emit_bughunt_diag(
            "patch_repair", status="ok" if ok else "retry", tier=tier, engine=last_eng, round=r_idx, gates_failed=0 if ok else 1,
        )
    return ok, verify_notes, last_eng, ""


def _invoke_patch_review(
    wt_dir: Path, base_ref: str, finding: dict[str, Any], author_engine: str, tier: str, round_num: int,
) -> dict[str, Any]:
    with diag.span("bughunt", phase="review"):
        try:
            review = bq.review_and_grade_patch(
                wt_dir, base_ref, finding, author_engine, runner=run_agent_with_fallback,
            )
        except Exception as exc:
            review = {
                "ok": False, "verdict": "demote", "score": 0.0, "reviewer": "none",
                "cross_model": False, "gates_failed": 1,
                "feedback": f"review error: {type(exc).__name__}", "summary_md": "",
            }
    if not isinstance(review, dict):
        review = {"ok": False, "verdict": "demote", "score": 0.0, "reviewer": "none", "gates_failed": 1, "feedback": "invalid review payload", "summary_md": ""}
    _emit_bughunt_diag(
        "review",
        status="ok" if review.get("ok") else "fail",
        tier=tier,
        verdict=str(review.get("verdict") or ("pass" if review.get("ok") else "demote")),
        engine=str(review.get("reviewer") or "none"),
        score=float(review.get("score") or 0.0),
        gates_failed=int(review.get("gates_failed") or 0),
        round=round_num,
    )
    return review


def _run_patch_review_gate(
    wt_dir: Path,
    base_ref: str,
    finding: dict[str, Any],
    author_engine: str,
    branch: str,
    log_path: Path,
    patch_add_dirs: list[Path] | None,
    verify_notes: str,
    tier: str,
) -> tuple[bool, dict[str, Any], str, str]:
    """Run cross-model review/grade with up to 1 targeted repair + re-verify pass when verdict=='repair'."""
    if bq is None or not hasattr(bq, "review_and_grade_patch"):
        return True, {}, verify_notes, ""
    fp = finding["fingerprint"]
    review = _invoke_patch_review(wt_dir, base_ref, finding, author_engine, tier, round_num=0)
    if review.get("ok"):
        return True, review, verify_notes, ""
    if str(review.get("verdict") or "") != "repair":
        detail = str(review.get("feedback") or review.get("summary_md") or "demoted by cross-model review")[:400]
        return False, review, verify_notes, detail

    feedback = str(review.get("feedback") or review.get("summary_md") or "Address cross-model review feedback")
    repair_prompt = _build_review_repair_prompt(finding, wt_dir, branch, feedback)
    with diag.span("bughunt", phase="review_repair"):
        r_out, r_rc, r_eng = run_agent_with_fallback(
            repair_prompt, cwd=wt_dir, timeout_mins=8, mode="patch", add_dirs=patch_add_dirs,
        )
        with open(log_path, "a") as lf:
            lf.write(f"\n=== review repair 1 (engine={r_eng} rc={r_rc}) ===\n{r_out}\n")
    ok_cm, cm_err = _commit_worktree_changes(wt_dir, f"fix: address cross-model review feedback (bughunt {fp})")
    if not ok_cm:
        return False, review, verify_notes, cm_err
    ok_reverify, new_verify = verify_patch_worktree(wt_dir, finding, base_ref=base_ref)
    if not ok_reverify:
        return False, review, verify_notes, f"Re-verification failed after review repair: {new_verify[:320]}"
    review2 = _invoke_patch_review(wt_dir, base_ref, finding, r_eng or author_engine, tier, round_num=1)
    if review2.get("ok"):
        return True, review2, new_verify, ""
    detail = str(review2.get("feedback") or review2.get("summary_md") or "demoted after review repair")[:400]
    return False, review2, new_verify, detail


def _collect_patch_evidence(
    wt_dir: Path, base_ref: str, finding: dict[str, Any], run_dir: Path, all_touched: list[str],
) -> dict[str, Any]:
    """Collect privacy-safe app/ try-out evidence pack via `bughunt_quality` when available."""
    if bq is None or not hasattr(bq, "collect_app_tryout_evidence"):
        return {}
    if not any(p.startswith("app/") for p in all_touched):
        return {}
    try:
        ev = bq.collect_app_tryout_evidence(wt_dir, base_ref, finding, run_dir, all_touched)
        return ev if isinstance(ev, dict) else {}
    except Exception:
        return {}


def patch_and_open_draft_pr(
    finding: dict[str, Any],
    repo_dir: Path,
    base_ref: str,
    run_dir: Path,
    dry_run: bool = False,
    max_repair_rounds: int = 2,
) -> dict[str, Any]:
    """Create an isolated worktree, run repro-first agent patcher + bounded repair loop, review, verify, and open Draft PR."""
    fp = finding["fingerprint"]
    branch = f"bughunt/{dt.date.today().isoformat()}-{fp}"
    wt_dir = Path(tempfile.mkdtemp(prefix=f"gl-bughunt-wt-{fp}-"))
    result: dict[str, Any] = {
        "fingerprint": fp, "title": finding["title"], "priority": finding["priority"],
        "status": "skipped", "pr_url": None, "note": "",
    }
    if dry_run:
        shutil.rmtree(wt_dir, ignore_errors=True)
        result["status"] = "dry_run"
        result["note"] = f"Would create branch {branch} and open Draft PR for priority={finding['priority']} ({finding['oracle']})"
        _emit_bughunt_diag("patch", status="ok", outcome="dry_run")
        return result

    eng, tier, final_score = "none", "unknown", None
    try:
        shutil.rmtree(wt_dir, ignore_errors=True)
        add = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "add", "-B", branch, str(wt_dir), base_ref],
            capture_output=True, text=True, timeout=60,
        )
        if add.returncode != 0:
            result["status"], result["note"] = "failed", f"git worktree add failed: {add.stderr.strip()}"
            return result
        try:
            _mark_own_worktree(wt_dir, repo_dir, base_ref)
        except OSError as e:
            result["status"], result["note"] = "failed", f"couldn't keep the untrusted verdict on {branch}: {e}"
            return result

        local_replay = f"python3 scripts/bughunt.py replay {finding['trace_path']}" if finding.get("trace_path") else str(finding.get("repro_cmd") or "See details below")
        patch_add_dirs = [Path(finding["trace_path"]).parent] if finding.get("trace_path") else None
        log_path = run_dir / f"patch-{fp}.log"
        prompt = _build_patch_prompt(finding, wt_dir, base_ref, branch, local_replay)
        with diag.span("bughunt", phase="patch"):
            out, rc, eng = run_agent_with_fallback(
                prompt, cwd=wt_dir, timeout_mins=20, mode="patch", add_dirs=patch_add_dirs,
            )
            log_path.write_text(f"=== round 0 (engine={eng} rc={rc}) ===\n{out}\n")

        ok_cm, cm_err = _commit_worktree_changes(wt_dir, f"fix: {finding['title'][:72]} (bughunt {fp})")
        if not ok_cm:
            result["status"], result["note"] = "failed", cm_err
            return result

        rev = subprocess.run(["git", "-C", str(wt_dir), "rev-list", "--count", f"{base_ref}..HEAD"], capture_output=True, text=True)
        if rev.returncode != 0 or int((rev.stdout or "0").strip() or "0") == 0:
            result["status"], result["note"] = "no_fix", "Agent produced no commit (could not reproduce or fix cleanly)."
            return result

        all_touched = _touched_branch_files(wt_dir, base_ref, fallback_files=finding.get("files"))
        tier, _ = _classify_patch_tier(all_touched)
        ok, verify_notes, eng, cm_err = _run_verify_repair_loop(
            wt_dir, finding, base_ref, branch, log_path, patch_add_dirs, max_repair_rounds, eng, tier,
        )
        if cm_err:
            result["status"], result["note"] = "failed", cm_err
            return result
        if not ok:
            result["status"], result["note"] = "verify_failed", verify_notes
            return result

        ok_rev, review, verify_notes, rev_detail = _run_patch_review_gate(
            wt_dir, base_ref, finding, eng, branch, log_path, patch_add_dirs, verify_notes, tier,
        )
        if review:
            final_score = float(review.get("score") or 0.0)
        if not ok_rev:
            result.update({
                "status": "demoted_review", "score": final_score if final_score is not None else 0.0,
                "detail": rev_detail, "note": rev_detail,
            })
            return result

        all_touched = _touched_branch_files(wt_dir, base_ref, fallback_files=finding.get("files"))
        evidence = _collect_patch_evidence(wt_dir, base_ref, finding, run_dir, all_touched)
        status, pr_url, note = _push_and_create_draft_pr(
            wt_dir, finding, branch, _pr_replay_hint(finding), verify_notes, base_ref=base_ref,
            review_summary_md=str(review.get("summary_md") or ""),
            evidence_md=str(evidence.get("markdown") or ""),
            checklist_suggestion=str(evidence.get("checklist_suggestion") or ""),
        )
        result["status"], result["pr_url"], result["note"] = status, pr_url, note
        if final_score is not None:
            result["score"] = final_score
        if evidence.get("ran"):
            result["evidence"] = evidence
        return result
    finally:
        _emit_bughunt_diag(
            "patch",
            status="ok" if result["status"] == "opened" else "fail",
            outcome=str(result["status"]),
            tier=tier,
            engine=eng,
            score=final_score,
        )
        _remove_patch_worktree(repo_dir, wt_dir, branch)


def _remove_patch_worktree(repo_dir: Path, wt_dir: Path, branch: str) -> None:
    """Drop the fix worktree, its registration, its trust mark and its local branch, even when the agent broke its `.git` file.

    A leftover registration makes the next `worktree add -B` for the same finding fail ("already used by worktree").
    The branch is safe to delete: an opened PR's commits are already on the remote, and failed attempts are discarded.
    """
    def git(*args: str) -> None:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, timeout=30)

    if not _remove_own_worktree(repo_dir, wt_dir):  # removes the directory and unmarks its trust either way
        git("worktree", "prune")  # only clears the registration once the directory is gone
    git("branch", "-D", branch)  # fails while still registered, so it goes last


def open_top_draft_prs(
    ranked_findings: list[dict],
    repo_dir: Path,
    base_ref: str,
    run_dir: Path,
    max_prs: int = 2,
    dry_run: bool = False,
    existing_fps: set[str] | None = None,
    known_fps: set[str] | None = None,
    max_attempts: int | None = None,
) -> list[dict]:
    """Select strictly the highest-priority eligible findings and open up to `max_prs` Draft PRs."""
    candidates = select_pr_candidates(ranked_findings, existing_fps=existing_fps, known_fps=known_fps)
    attempt_cap = max_attempts if max_attempts is not None else (max_prs if dry_run else (max_prs + 1 if max_prs > 0 else 0))
    outcomes = []
    opened = 0
    for attempts, f in enumerate(candidates):
        if opened >= max_prs or attempts >= attempt_cap:
            break
        res = patch_and_open_draft_pr(f, repo_dir=repo_dir, base_ref=base_ref, run_dir=run_dir, dry_run=dry_run)
        outcomes.append(res)
        if res["status"] in ("opened", "dry_run"):
            opened += 1
    return outcomes


# ---------------------------------------------------------------------------
# Report generation
# ---------------------------------------------------------------------------

def _format_commit_summary(commits: list[dict], commits_inspected: int | None) -> str:
    total = len(commits)
    inspected = min(LLM_MAX_COMMITS, total) if commits_inspected is None else commits_inspected
    if inspected == 0 and total > 0:
        return f"{total} in window (0 inspected — Track B skipped)"
    if total > inspected:
        return f"{inspected} of {total} recent commits"
    return f"{total}"


def _format_track_status_lines(track_status: dict[str, dict[str, Any]]) -> list[str]:
    if not track_status:
        return []
    out = ["## Track Status", ""]
    for name, info in track_status.items():
        st = info.get("status", "unknown")
        detail = info.get("detail") or ""
        suffix = f" — {detail}" if detail else ""
        out.append(f"- **`{name}`:** `{st}`{suffix}")
    out.append("")
    return out


def _maybe_render_html_dossier(
    run_dir: Path,
    ranked_findings: list[dict[str, Any]],
    pr_outcomes: list[dict[str, Any]],
    metrics: dict[str, Any],
    status_map: dict[str, dict[str, Any]],
    evidence_map: dict[str, dict[str, Any]] | None = None,
) -> Path | None:
    if bq is None or not hasattr(bq, "render_nightly_html"):
        return None
    ev_map: dict[str, dict[str, Any]] = dict(evidence_map or {})
    for o in pr_outcomes:
        fp = o.get("fingerprint")
        ev = o.get("evidence")
        if fp and isinstance(ev, dict) and fp not in ev_map:
            ev_map[str(fp)] = ev
    try:
        return bq.render_nightly_html(
            run_dir,
            ranked_findings,
            pr_outcomes,
            metrics,
            status_map,
            evidence_map=ev_map,
            latest_path=bughunt_home() / "latest.html",
        )
    except Exception:
        return None


def write_report(
    run_dir: Path,
    ranked_findings: list[dict],
    pr_outcomes: list[dict],
    metrics: dict,
    commits: list[dict],
    max_prs: int,
    track_status: dict[str, dict[str, Any]] | None = None,
    commits_inspected: int | None = None,
    evidence_map: dict[str, dict[str, Any]] | None = None,
) -> Path:
    now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    status_map = track_status or {}
    lines = [
        f"# Nightly Bug Hunt Report — {now_s}",
        "",
        f"- **Host:** `{platform.node()}` ({platform.system()} {platform.machine()})",
        f"- **Commits inspected:** {_format_commit_summary(commits, commits_inspected)}",
        f"- **Total unique findings:** {len(ranked_findings)} "
        f"({sum(1 for f in ranked_findings if f['auto_pr'])} PR-eligible, "
        f"{sum(1 for f in ranked_findings if not f['auto_pr'])} digest-only)",
        f"- **Draft PR cap:** {max_prs} (strictly highest-priority confirmed bugs)",
        "",
    ]
    lines.extend(_format_track_status_lines(status_map))

    if pr_outcomes:
        lines += ["## Draft PRs Attempted (Top Priority)", ""]
        for o in pr_outcomes:
            link = f" — {o['pr_url']}" if o.get("pr_url") else ""
            lines.append(f"- **[{o['status']}]** (P={o['priority']}, `{o['fingerprint']}`) {o['title']}{link}")
            if o.get("note") and o["status"] != "opened":
                lines.append(f"  - {o['note'].splitlines()[0]}")
        lines.append("")

    soak = metrics.get("soak") or {}
    if soak:
        lines += [
            "## Performance & Soak Summary (`scale` fixture)",
            "",
            f"- RSS: `{soak.get('rss_start_mb', '?')} -> {soak.get('rss_end_mb', '?')} MB` "
            f"(delta `{soak.get('rss_delta_mb', '?')} MB`, max `{soak.get('rss_max_mb', '?')} MB`)",
            f"- Open FDs: `{soak.get('fds_start', '?')} -> {soak.get('fds_end', '?')}` (delta `{soak.get('fds_delta', '?')}`)",
            f"- UI RPC latency: p50 `{soak.get('rpc_p50_ms', '?')} ms`, p95 `{soak.get('rpc_p95_ms', '?')} ms`",
            f"- Max Dashboard DOM nodes: `{soak.get('dom_dashboard_max', '?')}`",
            "",
        ]

    lines += ["## All Ranked Findings", ""]
    failed_tracks = [k for k, v in status_map.items() if v.get("status") in ("blocked", "error")]
    if not ranked_findings:
        if failed_tracks:
            lines.append(
                f"_No findings recorded, but track(s) did not complete cleanly: {', '.join(failed_tracks)} (see Track Status)._"
            )
        else:
            lines.append("_Clean run — zero issues detected across all tracks._")
    else:
        for i, f in enumerate(ranked_findings, 1):
            badge = "AUTO-PR" if f["auto_pr"] else "DIGEST"
            fxs = ", ".join(f.get("fixtures") or [f["fixture"]])
            lines.append(f"{i}. **[P={f['priority']} | {badge} | `{f['oracle']}`]** {f['title']} (`{f['fingerprint']}`)")
            lines.append(f"   - Fixtures: `{fxs}` | Reproducible: `{f['reproducible']}` | Where: `{f.get('where') or '-'}`")
            lines.append(f"   - {f['summary']}")
            if f.get("trace_path"):
                lines.append(f"   - Replay: `python3 scripts/bughunt.py replay {f['trace_path']}`")
            if f.get("screenshot_path"):
                lines.append(f"   - Screenshot: `{f['screenshot_path']}`")
    lines.append("")

    report_path = run_dir / "report.md"
    report_path.write_text("\n".join(lines))
    (run_dir / "findings.json").write_text(json.dumps({
        "ts": int(time.time()),
        "track_status": status_map,
        "metrics": metrics,
        "findings": ranked_findings,
        "pr_outcomes": pr_outcomes,
    }, indent=2))
    latest = bughunt_home() / "latest.md"
    latest.parent.mkdir(parents=True, exist_ok=True)
    latest.write_text(report_path.read_text())
    _maybe_render_html_dossier(run_dir, ranked_findings, pr_outcomes, metrics, status_map, evidence_map=evidence_map)
    return report_path


# ---------------------------------------------------------------------------
# Mac mini / Remote macOS scheduling (launchd + caffeinate)
# ---------------------------------------------------------------------------

def _build_env_path(existing: str | None = None) -> str:
    """Ensure ~/.local/bin, Homebrew (/opt/homebrew/bin, /usr/local/bin), and system paths are on PATH."""
    base = existing if existing is not None else os.environ.get("PATH", "")
    required = [str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    seen: list[str] = []
    for part in [*required, *(p for p in base.split(":") if p)]:
        if part not in seen:
            seen.append(part)
    return ":".join(seen)


def _remote_path_prefix() -> str:
    return 'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"'


def build_launchd_plist(
    repo: Path,
    hour: int = 2,
    minute: int = 30,
    max_prs: int = 0,
    with_vm: bool = False,
    node_path: str | None = None,
) -> str:
    if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
        raise ValueError(f"invalid schedule time {hour}:{minute}")
    if int(max_prs) < 0:
        raise ValueError(f"max_prs must be >= 0 (got {max_prs})")
    py = sys.executable
    args = ["/usr/bin/caffeinate", "-dimsu", py, str(repo / "scripts" / "bughunt.py"), "run", "--pull", "--max-prs", str(int(max_prs))]
    if with_vm:
        args.append("--with-vm")
    gl_home = str(_greenlight_home())
    log_dir = str(bughunt_home())
    env_vars: dict[str, str] = {"PATH": _build_env_path(), "GREENLIGHT_HOME": gl_home}
    resolved_np = node_path if node_path is not None else _detect_playwright_node_path(repo)
    if resolved_np:
        env_vars["NODE_PATH"] = resolved_np
    obj = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": args,
        "WorkingDirectory": str(repo),
        "EnvironmentVariables": env_vars,
        "StartCalendarInterval": {"Hour": int(hour), "Minute": int(minute)},
        "StandardOutPath": f"{log_dir}/launchd.out.log",
        "StandardErrorPath": f"{log_dir}/launchd.err.log",
    }
    return plistlib.dumps(obj, fmt=plistlib.FMT_XML, sort_keys=False).decode()


def _quote_remote_path(path: str) -> str:
    """Safely shell-quote a remote path while preserving leading ~/ tilde expansion."""
    if path == "~":
        return "~"
    if path.startswith("~/"):
        return "~/" + shlex.quote(path[2:])
    return shlex.quote(path)


def _ssh_exec(host: str, remote_cmd: str, stream: bool = False) -> subprocess.CompletedProcess:
    if not host or host.startswith("-"):
        raise ValueError(f"invalid ssh host: {host!r}")
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--", host, remote_cmd]
    if stream:
        return subprocess.run(cmd)
    return subprocess.run(cmd, capture_output=True, text=True)


def install_schedule(
    host: str | None = None,
    repo: str | None = None,
    hour: int = 2,
    minute: int = 30,
    max_prs: int = 0,
    with_vm: bool = False,
    uninstall: bool = False,
) -> int:
    if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
        print(f"bughunt install: invalid time {hour:02d}:{minute:02d} (hour 0-23, minute 0-59)", file=sys.stderr)
        return 2
    if int(max_prs) < 0:
        print(f"bughunt install: --max-prs must be >= 0 (got {max_prs})", file=sys.stderr)
        return 2
    if host and host != "local":
        # Verify remote host is macOS, then delegate install onto the remote host (e.g. Mac mini)
        chk = _ssh_exec(host, "uname -s")
        if chk.returncode != 0:
            print(f"bughunt: SSH to {host} failed: {chk.stderr.strip()}", file=sys.stderr)
            return 1
        if chk.stdout.strip() != "Darwin":
            print(f"bughunt: remote host {host} is {chk.stdout.strip()!r}, expected macOS (Darwin) for --uitest.", file=sys.stderr)
            return 1
        q_repo = _quote_remote_path(repo or "~/.claude/skills/greenlight")
        flags = [
            "--host local",
            f"--hour {int(hour)}",
            f"--minute {int(minute)}",
            f"--max-prs {int(max_prs)}",
        ]
        if with_vm:
            flags.append("--with-vm")
        if uninstall:
            flags.append("--uninstall")
        cmd = f"{_remote_path_prefix()} && cd {q_repo} && python3 scripts/bughunt.py install {' '.join(flags)}"
        p = _ssh_exec(host, cmd, stream=True)
        return p.returncode

    if sys.platform != "darwin":
        print("bughunt install: local schedule requires macOS (or pass --host <mac-mini-ssh-host>).", file=sys.stderr)
        return 1

    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    if uninstall:
        subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
        plist_path.unlink(missing_ok=True)
        print(f"uninstalled {plist_path}")
        return 0

    bughunt_home().mkdir(parents=True, exist_ok=True)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    target_repo = Path(repo).expanduser().resolve() if repo else ROOT
    plist_path.write_text(build_launchd_plist(target_repo, hour=hour, minute=minute, max_prs=max_prs, with_vm=with_vm))
    subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
    subprocess.run(["launchctl", "load", "-w", str(plist_path)], check=True)
    print(f"installed {LAUNCHD_LABEL} at {hour:02d}:{minute:02d} daily (max_prs={max_prs}) -> {plist_path}")
    return 0


def run_remote(host: str, repo: str | None = None, extra_args: list[str] | None = None) -> int:
    q_repo = _quote_remote_path(repo or "~/.claude/skills/greenlight")
    q_args = " ".join(shlex.quote(a) for a in (extra_args or []))
    cmd = (
        f"{_remote_path_prefix()} && cd {q_repo} && "
        f"(git fetch origin main --quiet 2>/dev/null || true) && "
        f"caffeinate -dimsu python3 scripts/bughunt.py run {q_args}"
    )
    p = _ssh_exec(host, cmd, stream=True)
    return p.returncode


def show_status(host: str | None = None, repo: str | None = None) -> int:
    if host and host != "local":
        q_repo = _quote_remote_path(repo or "~/.claude/skills/greenlight")
        p = _ssh_exec(host, f"{_remote_path_prefix()} && cd {q_repo} && python3 scripts/bughunt.py status", stream=True)
        return p.returncode

    home = bughunt_home()
    latest = home / "latest.md"
    plist = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    print(f"Host:     {platform.node()} ({platform.system()} {platform.machine()})")
    print(f"Schedule: {'installed (' + str(plist) + ')' if plist.is_file() else 'not installed'}")
    hist = load_perf_history(home, limit=5)
    if hist:
        print(f"Recent runs ({len(hist)}):")
        for h in hist:
            soak = h.get("soak") or {}
            print(f"  {h.get('date', '?')}  findings={h.get('findings', 0)}  prs={h.get('prs_opened', 0)}  "
                  f"rss_max={soak.get('rss_max_mb', '-')}MB  rpc_p95={soak.get('rpc_p95_ms', '-')}ms")
    if latest.is_file():
        print("\n" + latest.read_text())
    else:
        print("No nightly runs recorded yet.")
    return 0


def _probe_agent_auth(eng: str) -> tuple[bool, str]:
    """Check whether agent CLI `eng` is installed and appears logged in without spending tokens."""
    if harness is None:
        return False, "not installed"
    eng = harness.canonical(eng)
    if capped := harness.is_capped(eng, inherited=True):
        if not harness.installed(eng):
            return False, "not installed"
        # A model-specific hold need not prevent the nightly builder from running.
        if not agent_candidates([eng], "bughunt"):
            return False, f"capped ({capped})"
        return True, "fallback model available"
    if why := harness.unavailable(eng):
        return False, "not installed" if why == "missing" else "logged out"
    return True, "installed+auth" if eng in ("claude", "codex", "agy") else "installed"


def _doctor_checks(repo_dir: Path = ROOT) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    py_ok = sys.version_info >= (3, 12)
    checks.append({
        "name": "python", "ok": py_ok, "required": True,
        "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} (need >=3.12)",
    })
    disk_ok, free_gb = _check_disk_free_gb(bughunt_home(), min_gb=MIN_DISK_GB)
    checks.append({
        "name": "disk_free", "ok": disk_ok, "required": True,
        "detail": f"{free_gb} GB free (min {MIN_DISK_GB} GB)",
    })
    if sys.platform == "darwin":
        try:
            ws = subprocess.run(["pgrep", "-x", "WindowServer"], capture_output=True, timeout=5)
            ws_ok = ws.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ws_ok = False
        checks.append({"name": "window_server", "ok": ws_ok, "required": True, "detail": "running" if ws_ok else "not running"})
    git_ok = bool(shutil.which("git"))
    checks.append({"name": "git", "ok": git_ok, "required": True, "detail": shutil.which("git") or "missing"})
    gh_ok, gh_detail = False, "gh not installed"
    if shutil.which("gh"):
        try:
            p = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=10)
            gh_ok = p.returncode == 0
            gh_detail = "authenticated" if gh_ok else "not authenticated"
        except (OSError, subprocess.SubprocessError) as e:
            gh_detail = str(e)
    checks.append({"name": "gh_auth", "ok": gh_ok, "required": True, "detail": gh_detail})
    pw_ok = _has_playwright(repo_dir)
    cr_ok = _has_playwright_browser("chromium", repo_dir) if pw_ok else False
    wk_ok = _has_playwright_browser("webkit", repo_dir) if pw_ok else False
    checks.append({
        "name": "playwright", "ok": pw_ok and cr_ok and wk_ok, "required": False,
        "detail": f"core={pw_ok} chromium={cr_ok} webkit={wk_ok}",
    })
    configured = list(CONFIG.get("agents") or DEFAULT_AGENTS)
    agent_states = {eng: _probe_agent_auth(eng) for eng in configured}
    any_agent = any(ok for ok, _ in agent_states.values())
    agent_summary = ", ".join(f"{e}:{st}" for e, (_, st) in agent_states.items())
    checks.append({"name": "agents", "ok": any_agent, "required": True, "detail": agent_summary})
    return checks


def run_doctor(host: str | None = None, repo: str | None = None, as_json: bool = False) -> int:
    """Verify host readiness for unattended nightly bughunt runs (locally or on remote Mac via SSH)."""
    if host and host != "local":
        q_repo = _quote_remote_path(repo or "~/.claude/skills/greenlight")
        j_flag = " --json" if as_json else ""
        p = _ssh_exec(host, f"{_remote_path_prefix()} && cd {q_repo} && python3 scripts/bughunt.py doctor{j_flag}", stream=True)
        return p.returncode
    checks = _doctor_checks(Path(repo).expanduser().resolve() if repo else ROOT)
    overall = all(c["ok"] for c in checks if c["required"])
    payload = {
        "ok": overall,
        "host": platform.node(),
        "platform": f"{platform.system()} {platform.machine()}",
        "ram_gb": round(r, 1) if (r := _total_ram_gb()) is not None else None,
        "default_workers": _default_workers(),
        "checks": checks,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        for c in checks:
            mark = "OK  " if c["ok"] else ("FAIL" if c["required"] else "WARN")
            print(f"{mark} {c['name']:15s} {c['detail']}")
    return 0 if overall else 1


# ---------------------------------------------------------------------------
# Full Nightly Orchestration (`bughunt.py run`)
# ---------------------------------------------------------------------------

def _acquire_pid_lock(lock_file: Path) -> bool:
    """Atomically acquire a PID lock file, reclaiming only if the recorded holder PID is dead."""
    for _ in range(2):
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            return True
        except FileExistsError:
            try:
                old_pid = int(lock_file.read_text().strip())
            except (OSError, ValueError):
                lock_file.unlink(missing_ok=True)
                continue
            if old_pid <= 0:
                lock_file.unlink(missing_ok=True)
                continue
            try:
                os.kill(old_pid, 0)
                print(f"bughunt: another run is active (pid {old_pid}); skipping.", file=sys.stderr)
                return False
            except PermissionError:
                print(f"bughunt: another run is active (pid {old_pid}); skipping.", file=sys.stderr)
                return False
            except ProcessLookupError:
                lock_file.unlink(missing_ok=True)
    return False


def _run_track_isolated(
    track_status: dict[str, dict[str, Any]],
    name: str,
    fn: Any,
    default: Any,
    status_out: dict[str, Any] | None = None,
) -> Any:
    """Execute one nightly track with fault isolation and per-phase diag telemetry."""
    t0 = time.monotonic()
    try:
        res = fn()
        if status_out and status_out.get("status"):
            track_status[name] = dict(status_out)
        elif name not in track_status:
            track_status[name] = {"status": "ok", "detail": f"{round(time.monotonic() - t0, 1)}s"}
        st = str(track_status[name].get("status") or "ok")
        _emit_bughunt_diag(name, status=st)
        return res
    except Exception as e:
        track_status[name] = {"status": "error", "detail": f"{type(e).__name__}: {str(e)[:200]}"}
        _emit_bughunt_diag(name, status="error")
        return default


def run_pr_reaper(
    repo_dir: Path = ROOT,
    base_ref: str = "origin/main",
    dry_run: bool = False,
    status_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Phase 0 PR auto-reaper: close open nightly Draft PRs whose regression test now passes on `base_ref`."""
    if bq is None or not hasattr(bq, "reap_fixed_draft_prs"):
        _set_track_status(status_out, "skipped", "bughunt_quality unavailable")
        return []
    with diag.span("bughunt", phase="pr_reaper"):
        reaped = bq.reap_fixed_draft_prs(repo_dir, base_ref=base_ref, dry_run=dry_run, label=PR_LABEL) or []
    closed = sum(1 for r in reaped if isinstance(r, dict) and r.get("action") == "closed")
    would_close = sum(1 for r in reaped if isinstance(r, dict) and r.get("action") == "would_close")
    kept = sum(1 for r in reaped if isinstance(r, dict) and r.get("action") == "kept")
    _set_track_status(status_out, "ok", f"checked={len(reaped)}, closed={closed}, would_close={would_close}, kept={kept}")
    outcome = "closed" if closed else ("would_close" if would_close else "clean")
    _emit_bughunt_diag("pr_reaper", status="ok", outcome=outcome, findings=len(reaped))
    return reaped


def _run_reaper_phase(
    args: Any,
    base_ref: str,
    track_status: dict[str, dict[str, Any]],
    *,
    disk_ok: bool = True,
    free_gb: float = -1.0,
) -> list[dict[str, Any]]:
    if getattr(args, "skip_reap", False):
        track_status["pr_reaper"] = {"status": "skipped", "detail": "--skip-reap"}
        _emit_bughunt_diag("pr_reaper", status="skipped")
        return []
    if not disk_ok:
        track_status["pr_reaper"] = {"status": "blocked", "detail": f"low disk ({free_gb} GB < {MIN_DISK_GB} GB)"}
        _emit_bughunt_diag("pr_reaper", status="blocked")
        return []
    reap_status: dict[str, Any] = {}
    return _run_track_isolated(
        track_status,
        "pr_reaper",
        lambda: run_pr_reaper(ROOT, base_ref=base_ref, dry_run=bool(getattr(args, "dry_run", False)), status_out=reap_status),
        [],
        status_out=reap_status,
    )


def _finding_kind(f: dict[str, Any]) -> str:
    """What stays the same about a problem from night to night: its counts, times and line numbers don't."""
    return f"{f.get('oracle')}|{re.sub(r'[0-9][0-9.,]*', '#', str(f.get('title', '')))}"


def _new_findings(run_dir: Path, ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """This run's serious findings, one per kind, that no earlier run still on disk (two weeks of them) had."""
    seen: set[str] = set()
    for p in run_dir.parent.glob("*/findings.json"):
        if p.parent.name != run_dir.name:
            with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
                seen.update(_finding_kind(f) for f in json.loads(p.read_text()).get("findings", []))
    new: list[dict[str, Any]] = []
    for f in ranked:
        if f.get("priority", 0) >= PING_PRIORITY and _finding_kind(f) not in seen:
            seen.add(_finding_kind(f))
            new.append(f)
    return new


def _notify_run_summary(
    pr_outcomes: list[dict[str, Any]],
    track_status: dict[str, dict[str, Any]],
    ranked_findings: list[dict[str, Any]],
    new: list[dict[str, Any]] | None = None,
) -> bool:
    """One `greenlight.ping()` for something new, a Draft PR, or a track that errored or blocked; otherwise silent."""
    opened = [o for o in pr_outcomes if o.get("status") == "opened"]
    failed = [f"{k}({v.get('status')})" for k, v in track_status.items() if v.get("status") in ("error", "blocked")]
    if not opened and not failed and not new:
        return False
    parts: list[str] = []
    if new:
        parts.append(f"{len(new)} new: {', '.join(str(f.get('title', ''))[:100] for f in new[:3])}{', …' if len(new) > 3 else ''}")
    if opened:
        links = ", ".join(o.get("pr_url") or o["fingerprint"] for o in opened)
        parts.append(f"opened {len(opened)} Draft PR(s): {links}")
    if failed:
        parts.append(f"track issues: {', '.join(failed)}")
    msg = (
        f"Nightly bug hunt: {'; '.join(parts)} ({len(ranked_findings)} finding(s)).\n"
        "Options: review PRs | inspect report | dismiss"
    )
    try:
        import greenlight as _gl
        _gl.ping(msg, key="@bughunt", kind="bughunt-summary")
        return True
    except Exception:
        return False


def _resolve_nightly_base(base_ref: str) -> str:
    if not base_ref or base_ref.startswith("-") or ":" in base_ref or ".." in base_ref or any(c.isspace() or ord(c) < 0x20 for c in base_ref):
        return "HEAD"
    if not base_ref.startswith("origin/"):
        return base_ref
    branch = base_ref.split("/", 1)[1]
    if not branch or branch.startswith("-"):
        return "HEAD"
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["git", "-C", str(ROOT), "fetch", "--quiet", "--", "origin", f"refs/heads/{branch}"],
            capture_output=True, timeout=30,
        )
    try:
        chk = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}"],
            capture_output=True, timeout=10,
        )
        return base_ref if chk.returncode == 0 else "HEAD"
    except (OSError, subprocess.SubprocessError):
        return "HEAD"


def run_nightly(args) -> int:
    raw_fixtures = getattr(args, "fixtures", None)
    if raw_fixtures is None:
        fixtures = tuple(fx for fx in DEFAULT_FIXTURES if fx in uitest.FIXTURES)
    else:
        fixtures = tuple(x.strip() for x in raw_fixtures.split(",") if x.strip())
    bad_fx = [fx for fx in fixtures if fx not in uitest.FIXTURES]
    if bad_fx:
        print(f"bughunt: unknown fixture(s): {', '.join(bad_fx)} (expected one of {', '.join(uitest.FIXTURES)})", file=sys.stderr)
        return 2

    # Atomic single-instance lock + shared slot lock so overlapping schedules and tryouts never collide
    home = bughunt_home()
    home.mkdir(parents=True, exist_ok=True)
    lock_file = home / "run.pid"
    if not _acquire_pid_lock(lock_file):
        return 0

    try:
        with _acquire_slot_lock() as got_slot:
            if not got_slot:
                print("bughunt: another heavy job holds the host slot lock; skipping.", file=sys.stderr)
                return 0
            return _run_nightly_locked(args, fixtures, home)
    finally:
        lock_file.unlink(missing_ok=True)


def _finalize_nightly_run(
    run_dir: Path,
    run_id: str,
    home: Path,
    ranked: list[dict[str, Any]],
    pr_outcomes: list[dict[str, Any]],
    metrics: dict[str, Any],
    commits: list[dict[str, Any]],
    max_prs: int,
    track_status: dict[str, dict[str, Any]],
    commits_inspected: int,
) -> None:
    evidence_map = {
        str(o["fingerprint"]): o["evidence"]
        for o in pr_outcomes
        if isinstance(o, dict) and o.get("fingerprint") and isinstance(o.get("evidence"), dict)
    }
    report_path = write_report(
        run_dir, ranked, pr_outcomes, metrics, commits, max_prs,
        track_status=track_status, commits_inspected=commits_inspected, evidence_map=evidence_map,
    )
    prs_opened = sum(1 for o in pr_outcomes if o["status"] == "opened")
    eligible = sum(1 for f in ranked if f["auto_pr"])
    append_perf_history({
        "ts": int(time.time()), "date": run_id[:10], "findings": len(ranked),
        "eligible": eligible, "prs_opened": prs_opened, "soak": metrics.get("soak") or {},
    }, home_dir=home)
    _emit_bughunt_diag("summary", status="ok", findings=len(ranked), eligible=eligible, prs_opened=prs_opened)
    _notify_run_summary(pr_outcomes, track_status, ranked, _new_findings(run_dir, ranked))
    print(f"bughunt complete: {len(ranked)} unique findings, {prs_opened} Draft PR(s) opened. Report: {report_path}")


def _run_phase2_tracks(args: Any, track_status: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Run Track 0b (offline Swift TSan/ASan) and Track A2 (Playwright Chromium vs WebKit differential fuzz)."""
    hits: list[dict[str, Any]] = []
    if getattr(args, "skip_sanitizer", False):
        track_status["sanitizer"] = {"status": "skipped", "detail": "--skip-sanitizer"}
        _emit_bughunt_diag("sanitizer", status="skipped")
    else:
        san_status: dict[str, Any] = {}
        hits.extend(_run_track_isolated(
            track_status, "sanitizer", lambda: run_swift_sanitizer(ROOT, status_out=san_status), [],
            status_out=san_status,
        ))

    if getattr(args, "skip_diff_fuzz", False):
        track_status["diff_fuzz"] = {"status": "skipped", "detail": "--skip-diff-fuzz"}
        _emit_bughunt_diag("diff_fuzz", status="skipped")
    else:
        df_status: dict[str, Any] = {}
        hits.extend(_run_track_isolated(
            track_status, "diff_fuzz", lambda: run_diff_fuzz(ROOT, seed=args.seed, status_out=df_status), [],
            status_out=df_status,
        ))
    return hits


def _run_nightly_locked(args: Any, fixtures: tuple[str, ...], home: Path) -> int:
    gc_bughunt_artifacts(home)
    run_id = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    run_dir = home / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    base_ref = _resolve_nightly_base(args.base)
    if getattr(args, "pull", False) and _pull_repo_if_clean(ROOT, base_ref) == "pull_failed":
        # A copy that can't fast-forward would hunt stale code and file PRs for bugs main already fixed.
        _emit_bughunt_diag("pull", status="error")
        print(f"bughunt: couldn't pull {ROOT} to {base_ref} (diverged, or the fetch failed); check `git -C {ROOT} pull --ff-only`, and reset only a diverged copy.", file=sys.stderr)
        return 1

    commits, recent_files = get_recent_commits(ROOT, since_hours=args.since_hours)
    history = load_perf_history(home)
    raw_findings: list[dict] = []
    metrics: dict = {}
    track_status: dict[str, dict[str, Any]] = {}
    disk_ok, free_gb = _check_disk_free_gb(home, min_gb=MIN_DISK_GB)

    with diag.span("bughunt", phase="full"):
        _run_reaper_phase(args, base_ref, track_status, disk_ok=disk_ok, free_gb=free_gb)

        if args.skip_baseline:
            track_status["baseline"] = {"status": "skipped", "detail": "--skip-baseline"}
            _emit_bughunt_diag("baseline", status="skipped")
        else:
            raw_findings.extend(_run_track_isolated(track_status, "baseline", lambda: run_baseline(ROOT), []))

        raw_findings.extend(_run_phase2_tracks(args, track_status))
        raw_findings.extend(_run_track_isolated(track_status, "backend_fuzz", lambda: run_backend_fuzz(args.seed), []))
        diag_findings, diag_ctx = _run_track_isolated(
            track_status,
            "diag",
            lambda: run_diag_track(since_hours=args.since_hours, diag_host=getattr(args, "diag_host", None)),
            ([], []),
        )
        raw_findings.extend(diag_findings)

        if not disk_ok:
            track_status["fuzz_soak"] = {"status": "blocked", "detail": f"low disk ({free_gb} GB < {MIN_DISK_GB} GB)"}
            _emit_bughunt_diag("fuzz_soak", status="blocked")
        else:
            fuzz_findings, fuzz_metrics = _run_track_isolated(
                track_status,
                "fuzz_soak",
                lambda: run_fuzz_matrix(
                    fixtures=fixtures, seed=args.seed, steps=args.fuzz_steps,
                    soak_secs=args.soak_secs, workers=args.workers, run_dir=run_dir, history=history,
                ),
                ([], {}),
            )
            raw_findings.extend(fuzz_findings)
            metrics.update(fuzz_metrics)

        commits_inspected = 0
        if args.skip_llm:
            track_status["llm_diff"] = {"status": "skipped", "detail": "--skip-llm"}
            _emit_bughunt_diag("llm_diff", status="skipped")
        else:
            llm_status: dict[str, Any] = {}
            commits_inspected = min(LLM_MAX_COMMITS, len(commits))
            known_titles = fetch_open_pr_titles(ROOT)
            llm_hits = _run_track_isolated(
                track_status,
                "llm_diff",
                lambda: run_llm_explorer(
                    ROOT, commits, recent_files, run_dir,
                    status_out=llm_status, known_titles=known_titles, diag_context=diag_ctx,
                ),
                [],
                status_out=llm_status,
            )
            raw_findings.extend(llm_hits)

        if args.with_vm:
            raw_findings.extend(_run_track_isolated(track_status, "vm", lambda: run_vm_hid(ROOT, run_dir), []))

        ranked = merge_and_rank_findings(raw_findings, recent_files=recent_files)
        existing_fps = fetch_open_pr_fingerprints(ROOT)
        known_fps = load_known_fingerprints(home) | sync_closed_pr_suppressions(ROOT, home)
        if not disk_ok and not args.dry_run:
            track_status["patch"] = {"status": "blocked", "detail": f"low disk ({free_gb} GB < {MIN_DISK_GB} GB)"}
            _emit_bughunt_diag("patch", status="blocked")
            pr_outcomes: list[dict[str, Any]] = []
        else:
            pr_outcomes = open_top_draft_prs(
                ranked, repo_dir=ROOT, base_ref=base_ref, run_dir=run_dir,
                max_prs=args.max_prs, dry_run=args.dry_run, existing_fps=existing_fps, known_fps=known_fps,
            )

        _finalize_nightly_run(
            run_dir, run_id, home, ranked, pr_outcomes, metrics, commits, args.max_prs, track_status, commits_inspected,
        )
    return 0


def main():
    p = argparse.ArgumentParser(description="Greenlight nightly autonomous bug hunter & Draft PR patcher")
    sub = p.add_subparsers(dest="cmd", required=True)

    rn = sub.add_parser("run", help="Run full nightly hunt, rank all issues, open top-N Draft PRs")
    rn.add_argument("--max-prs", type=int, default=0, help="Max Draft PRs to open per run (default: 0, only find)")
    rn.add_argument("--dry-run", action="store_true", help="Hunt & rank without opening PRs")
    rn.add_argument("--since-hours", type=int, default=72, help="Commit lookback window for regression hunting")
    rn.add_argument("--fixtures", default=None, help="Comma-separated fixture list (default: all available DEFAULT_FIXTURES)")
    rn.add_argument("--seed", type=int, default=int(dt.date.today().strftime("%Y%m%d")), help="Base RNG seed")
    rn.add_argument("--fuzz-steps", type=int, default=60, help="Monkey steps per fixture")
    rn.add_argument("--soak-secs", type=int, default=90, help="Scale soak duration in seconds (0 to skip)")
    rn.add_argument("--workers", type=int, default=_default_workers(), help="Parallel --uitest fixture workers")
    rn.add_argument("--skip-reap", action="store_true", help="Skip Phase 0 auto-reaping of already-fixed Draft PRs")
    rn.add_argument("--skip-baseline", action="store_true", help="Skip Track 0 baseline suite")
    rn.add_argument("--skip-sanitizer", action="store_true", help="Skip Track 0b offline Swift TSan/ASan suite")
    rn.add_argument("--skip-diff-fuzz", action="store_true", help="Skip Track A2 Playwright Chromium vs WebKit diff fuzzer")
    rn.add_argument("--skip-llm", action="store_true", help="Skip Track B diff-aware LLM explorer")
    rn.add_argument("--with-vm", action="store_true", help="Also run optional Tier-2 VM HID smoke")
    rn.add_argument("--diag-host", default=None, help="Optional remote SSH host for Track D diag ingestion")
    rn.add_argument("--pull", action="store_true", help="Fast-forward repo to origin/<base> when clean before running")
    rn.add_argument("--base", default="origin/main", help="Base git ref for fix worktrees")

    fz = sub.add_parser("fuzz", help="Run standalone Track A fuzzer on one fixture")
    fz.add_argument("--fixture", default="default", choices=uitest.FIXTURES)
    fz.add_argument("--seed", type=int, default=42)
    fz.add_argument("--steps", type=int, default=60)
    fz.add_argument("--soak-secs", type=int, default=0)
    fz.add_argument("--out-dir", default=None)

    rp = sub.add_parser("replay", help="Replay a recorded trace.jsonl and optionally delta-shrink it")
    rp.add_argument("trace", help="Path to trace.jsonl")
    rp.add_argument("--shrink", action="store_true", help="Delta-minimize the trace")
    rp.add_argument("--out", default=None, help="Output path for shrunk trace")
    rp.add_argument("--oracle", default=None, help="Specific oracle name to match")

    inst = sub.add_parser("install", help="Install nightly launchd schedule (locally or on Mac mini via --host)")
    inst.add_argument("--host", default=os.environ.get("GREENLIGHT_HOST"), help="SSH host (e.g. Mac mini) or 'local'")
    inst.add_argument("--repo", default=None, help="Repo path on target host")
    inst.add_argument("--hour", type=int, default=2)
    inst.add_argument("--minute", type=int, default=30)
    inst.add_argument("--max-prs", type=int, default=0)
    inst.add_argument("--with-vm", action="store_true")
    inst.add_argument("--uninstall", action="store_true")

    rem = sub.add_parser("run-remote", help="Trigger an on-demand hunt on a remote Mac (e.g. Mac mini)")
    rem.add_argument("--host", required=True, help="SSH host of the Mac mini")
    rem.add_argument("--repo", default=None, help="Repo path on remote host")
    rem.add_argument("extra", nargs=argparse.REMAINDER, help="Extra arguments forwarded to `bughunt.py run`")

    st = sub.add_parser("status", help="Show latest nightly report, schedule, and perf history")
    st.add_argument("--host", default=None, help="Optional SSH host (e.g. Mac mini)")
    st.add_argument("--repo", default=None, help="Repo path on remote host")

    doc = sub.add_parser("doctor", help="Check macOS WindowServer, disk, Python, gh auth, Playwright, and agent CLIs")
    doc.add_argument("--host", default=None, help="Optional SSH host (e.g. Mac mini)")
    doc.add_argument("--repo", default=None, help="Repo path on remote host")
    doc.add_argument("--json", action="store_true", help="Output structured JSON")

    args = p.parse_args()
    if args.cmd == "run":
        return run_nightly(args)
    if args.cmd == "fuzz":
        out_dir = Path(args.out_dir) if args.out_dir else Path(tempfile.mkdtemp(prefix="gl-fuzz-"))
        findings, _, metrics = fuzz_session(fixture=args.fixture, seed=args.seed, steps=args.steps, run_dir=out_dir)
        if args.soak_secs > 0:
            sf, sm = run_soak(soak_secs=args.soak_secs, fixture=args.fixture)
            findings.extend(sf)
            metrics = {"fuzz": metrics, "soak": sm}
        ranked = merge_and_rank_findings(findings)
        print(json.dumps({"fixture": args.fixture, "seed": args.seed, "findings": ranked, "metrics": metrics, "out_dir": str(out_dir)}, indent=2))
        return 1 if any(f["auto_pr"] or f["oracle"] in HARD_ORACLES for f in ranked) else 0
    if args.cmd == "replay":
        fx, steps = load_trace_file(Path(args.trace))
        ok, findings = replay_trace(steps, fixture=fx, target_oracle=args.oracle)
        print(json.dumps({"reproduced": ok, "steps": len(steps), "findings": findings}, indent=2))
        if ok and args.shrink:
            minimal = shrink_trace(steps, lambda cand: replay_trace(cand, fixture=fx, target_oracle=args.oracle)[0])
            out = Path(args.out) if args.out else Path(args.trace).with_suffix(".min.jsonl")
            save_trace_file(out, fx, minimal)
            print(f"shrunk {len(steps)} -> {len(minimal)} steps -> {out}")
        return 0 if ok else 1
    if args.cmd == "install":
        return install_schedule(
            host=args.host, repo=args.repo, hour=args.hour, minute=args.minute,
            max_prs=args.max_prs, with_vm=args.with_vm, uninstall=args.uninstall,
        )
    if args.cmd == "run-remote":
        extra = [a for a in (args.extra or []) if a != "--"]
        return run_remote(host=args.host, repo=args.repo, extra_args=extra)
    if args.cmd == "status":
        return show_status(host=args.host, repo=args.repo)
    if args.cmd == "doctor":
        return run_doctor(host=args.host, repo=args.repo, as_json=args.json)
    return 2


if __name__ == "__main__":
    diag.install("bughunt")
    sys.exit(main())
