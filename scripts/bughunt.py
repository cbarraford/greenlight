#!/usr/bin/env python3
"""bughunt: Nightly autonomous bug hunter, regression catcher, and Draft PR patcher for Greenlight.

Runs an isolated copy of Greenlight (--uitest) across stress/chaos fixtures + recent commits,
collects and ranks ALL discovered issues by priority, and opens Draft PRs strictly for the top
N (default: 2) highest-priority confirmed, deduplicated bugs — each gated on a failing regression
test first. Designed to run unattended on a Mac mini (via launchd + caffeinate) or locally.

CLI usage:
    python3 scripts/bughunt.py run [--max-prs 2] [--dry-run] [--since-hours 72] [--soak-secs 90]
                                   [--fuzz-steps 60] [--fixtures default,empty,adversarial,scale,chaos,corrupt]
                                   [--skip-baseline] [--skip-llm] [--with-vm] [--base origin/main]
    python3 scripts/bughunt.py fuzz [--fixture default] [--seed 42] [--steps 60] [--soak-secs 0]
    python3 scripts/bughunt.py replay <trace.jsonl> [--shrink] [--out minimal.jsonl]
    python3 scripts/bughunt.py install [--host SSH_HOST] [--repo PATH] [--hour 2] [--minute 30]
                                       [--max-prs 2] [--with-vm] [--uninstall]
    python3 scripts/bughunt.py run-remote --host SSH_HOST [--repo PATH] [--dry-run] [--max-prs 2]
    python3 scripts/bughunt.py status [--host SSH_HOST]
"""
import argparse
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

harness: Any = None
try:
    import harness as _harness  # noqa: E402
    from greenlight import CONFIG, LIMIT_RE  # noqa: E402
    harness = _harness
except Exception:  # pragma: no cover - allows standalone import in minimal envs
    CONFIG = {"agents": ["claude", "codex"]}
    LIMIT_RE = re.compile(r"rate.?limit|429|usage limit|limit reached", re.I)

PR_LABEL = "nightly-bug-hunter"
LAUNCHD_LABEL = "greenlight-bughunt"
LLM_MAX_COMMITS = 15
DEFAULT_FIXTURES = ("default", "empty", "adversarial", "scale", "chaos", "corrupt")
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
}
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
    "console_error",
})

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


def bughunt_home() -> Path:
    base = Path(os.environ.get("GREENLIGHT_HOME") or (Path.home() / ".greenlight")).expanduser()
    return base / "bughunt"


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


def fetch_open_pr_fingerprints(repo_dir: Path = ROOT) -> set[str]:
    """Inspect open nightly-bug-hunter PRs so we never open duplicate PRs for the same fingerprint."""
    if not shutil.which("gh"):
        return set()
    try:
        p = subprocess.run(
            ["gh", "pr", "list", *_gh_repo_args(repo_dir), "--state", "open", "--label", PR_LABEL,
             "--json", "number,body,headRefName"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=20,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return set()
        prs = json.loads(p.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return set()
    fps = set()
    fp_re = re.compile(r"bughunt-fingerprint:\s*([0-9a-f]{8,16})", re.I)
    branch_re = re.compile(r"bughunt/\d{4}-\d{2}-\d{2}-([0-9a-f]{8,16})")
    for pr in prs:
        m = fp_re.search(pr.get("body") or "")
        if m:
            fps.add(m.group(1).lower())
        bm = branch_re.search(pr.get("headRefName") or "")
        if bm:
            fps.add(bm.group(1).lower())
    return fps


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
    candidates: list[Path] = [repo_dir / "node_modules", Path.home() / "node_modules"]
    workshop = Path.home() / "workshop"
    if workshop.is_dir():
        candidates.extend(sorted(p / "node_modules" for p in workshop.iterdir() if p.is_dir()))
    for cand in candidates:
        if (cand / "playwright-core").is_dir():
            return str(cand)
    return None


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


def run_baseline(repo_dir: Path = ROOT) -> list[dict]:
    """Run existing lint, safety, unit, JS (Chromium + WebKit), typecheck, and UI tests to catch direct regressions."""
    findings = []
    env = _playwright_env(repo_dir)
    checks = []
    if shutil.which("ruff"):
        checks.append(("ruff-lint", ["ruff", "check", "scripts/", "tests/"], 120))
    checks.append(("safety-check", [*_python_cmd(), "scripts/check_safety.py"], 60))
    checks.append(("test-py", ["make", "test-py"], 300))
    if _has_playwright(repo_dir):
        checks.append(("test-js", ["make", "test-js"], 300))
        if sys.platform == "darwin" and _has_playwright_browser("webkit", repo_dir):
            checks.append(("test-webkit", ["make", "test-webkit"], 420))
    if sys.platform == "darwin":
        checks.append(("swift-typecheck", ["make", "typecheck"], 180))
        checks.append(("test-ui", ["make", "test-ui"], 240))

    with diag.span("bughunt", phase="baseline"):
        for name, cmd, timeout in checks:
            try:
                p = subprocess.run(cmd, cwd=str(repo_dir), env=env, capture_output=True, text=True, timeout=timeout)
                rc, out = p.returncode, (p.stdout + "\n" + p.stderr).strip()
            except subprocess.TimeoutExpired as e:
                rc = 124
                raw_out = e.stdout
                out_s = raw_out.decode(errors="replace") if isinstance(raw_out, bytes) else (raw_out or "")
                out = f"Timed out after {timeout}s\n{out_s}"
            except OSError as e:
                rc, out = 127, str(e)
            if rc != 0:
                tail = "\n".join(out.splitlines()[-40:])
                findings.append(make_finding(
                    oracle="baseline_regression",
                    track="baseline",
                    fixture="baseline",
                    title=f"Baseline check `{name}` failed on main (exit {rc})",
                    summary=f"Command `{' '.join(cmd)}` failed with exit {rc}",
                    details=tail,
                    where=name,
                    reproducible=True,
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


def _collect_web_findings(
    sess: uitest.UITestSession, st: dict[str, Any], fixture: str, track: str,
    seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for page, errs in (st.get("webErrors") or {}).items():
        for err in errs:
            norm = normalize_error(err)
            key = f"js:{page}:{norm}"
            if key not in seen_keys:
                seen_keys.add(key)
                shot = _maybe_snap(sess, shot_dir, f"{fixture}-{page}-jserr.png", page)
                found.append(make_finding(
                    oracle="js_error", track=track, fixture=fixture,
                    title=f"Uncaught JS error in `{page}` ({fixture}): {norm[:80]}",
                    summary=f"[{page}] {err}", where=f"app/{page}.html",
                    files=[f"app/{page}.html"], screenshot_path=shot, reproducible=False,
                ))
    for page, errs in (st.get("consoleErrors") or {}).items():
        for err in errs:
            norm = normalize_error(err)
            key = f"console:{page}:{norm}"
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(make_finding(
                    oracle="console_error", track=track, fixture=fixture,
                    title=f"console.error in `{page}` ({fixture}): {norm[:80]}",
                    summary=f"[{page}] console.error: {err}", where=f"app/{page}.html",
                    files=[f"app/{page}.html"], reproducible=False,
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
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for page in ("dashboard", "terminal"):
        try:
            pwn = sess.eval(page, "window.__pwned || null", record=False)
        except (OSError, ValueError):
            break
        if pwn.get("ok") and pwn.get("result"):
            key = f"xss:{page}"
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(make_finding(
                    oracle="security", track=track, fixture=fixture,
                    title=f"XSS executed in `{page}` WKWebView ({fixture})",
                    summary=f"window.__pwned became truthy ({pwn['result']}) in {page}",
                    where=f"app/{page}.html", files=[f"app/{page}.html"], reproducible=True,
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
        new_findings.extend(_collect_xss_and_diag_findings(sess, fixture, track, seen_keys))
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


def _run_scripted_flows(
    sess: uitest.UITestSession, fixture: str, seen_keys: set[str], shot_dir: Path | None,
) -> list[dict[str, Any]]:
    """Deterministic UI journeys (workspace page load + stuck-spinner check + narrow-width layout) before monkey fuzzing."""
    hits: list[dict[str, Any]] = []
    try:
        # 1. Narrow viewport layout check (catches empty-state / rail overlap deterministically)
        sess.action("resize", window="dashboard", width=700, height=600)
        time.sleep(0.15)
        hits.extend(_collect_layout_issues(sess, "dashboard", fixture, "narrow700", seen_keys, shot_dir))
        sess.action("resize", window="dashboard", width=1300, height=900)

        # 2. Open first workspace page (if any) and verify loading spinners resolve cleanly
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

    with uitest.UITestSession(fixture=fixture, binary=binary, record_trace=True) as sess:
        tmux_sock = sess.tmux_socket
        with contextlib.suppress(Exception):
            sess.wait_for("terminal", "Boolean(window.term)", timeout=12)
        sess.action("floor", to="center")
        with contextlib.suppress(Exception):
            sess.wait_for("dashboard", "Boolean(document.querySelector('#main'))", timeout=12)

        f0, m0 = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
        findings.extend(f0)
        if m0:
            metrics_samples.append(m0)
        if steps > 0 and sess.is_alive():
            findings.extend(_run_scripted_flows(sess, fixture, seen_keys, shot_dir))

        active_page = "dashboard"
        for i in range(steps):
            if not sess.is_alive():
                f_dead, _ = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
                findings.extend(f_dead)
                break
            try:
                active_page, l_hits = _run_fuzz_step(sess, rng, active_page, fixture, i, seen_keys, shot_dir)
                findings.extend(l_hits)
            except (OSError, ValueError) as e:
                if _settle_if_exiting(sess):
                    f_dead, _ = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
                    findings.extend(f_dead)
                else:
                    key = f"hang:step:{type(e).__name__}"
                    if key not in seen_keys:
                        seen_keys.add(key)
                        findings.append(make_finding(
                            oracle="hang", track="fuzz", fixture=fixture,
                            title=f"RPC failure during fuzz step {i} on `{fixture}`",
                            summary=f"Step {i} raised {type(e).__name__}: {e}",
                            where="UITestServer", reproducible=False,
                        ))
                break
            if (i + 1) % 6 == 0 or i == steps - 1:
                time.sleep(0.08)
                fi, mi = _check_session_oracles(sess, fixture, "fuzz", seen_keys, shot_dir)
                findings.extend(fi)
                if mi:
                    metrics_samples.append(mi)

        trace_steps = list(sess.trace)
        if run_dir and findings:
            trace_path = sess.save_trace(run_dir / "traces" / f"fuzz-{fixture}-seed{seed}.jsonl")
            for f in findings:
                f["trace_path"] = str(trace_path)

    findings.extend(_check_tmux_leak(tmux_sock, fixture))
    return findings, trace_steps, _summarize_metrics(metrics_samples)


def _summarize_metrics(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        return {}
    rss = [s["rssMb"] for s in samples if isinstance(s.get("rssMb"), int | float)]
    fds = [s["openFds"] for s in samples if isinstance(s.get("openFds"), int | float) and s["openFds"] >= 0]
    rpcs = [s["rpcMs"] for s in samples if isinstance(s.get("rpcMs"), int | float)]
    dom_d = [s["domNodes"].get("dashboard", 0) for s in samples if isinstance(s.get("domNodes"), dict)]
    out = {"samples": len(samples)}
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


def evaluate_perf_oracles(soak_metrics: dict[str, Any], history: list[dict[str, Any]], fixture: str = "scale") -> list[dict[str, Any]]:
    """Flag clear memory leaks, FD leaks, or rolling-baseline perf regressions."""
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
    return findings


def run_soak(soak_secs: int = 90, fixture: str = "scale", binary: Path | None = None,
             history: list[dict] | None = None) -> tuple[list[dict], dict]:
    """Sustained churn soak on the scale fixture to catch RSS/FD/DOM leaks and latency regressions."""
    if soak_secs <= 0:
        return [], {}
    seen_keys: set[str] = set()
    findings: list[dict] = []
    samples: list[dict] = []
    deadline = time.monotonic() + soak_secs
    cycle = 0
    with uitest.UITestSession(fixture=fixture, binary=binary, record_trace=False) as sess:
        sess.action("floor", to="center")
        with contextlib.suppress(Exception):
            sess.wait_for("dashboard", "document.querySelectorAll('#main .cell').length >= 10", timeout=15)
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
    summary = _summarize_metrics(samples)
    findings.extend(evaluate_perf_oracles(summary, history or [], fixture=fixture))
    return findings, summary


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
    with uitest.UITestSession(fixture=fixture, binary=binary, record_trace=False) as sess:
        for step in trace_steps:
            if not sess.is_alive():
                break
            op = step.get("op")
            args = step.get("args") or {}
            try:
                if op == "action":
                    name = args.get("name")
                    extra = {k: v for k, v in args.items() if k != "name"}
                    sess.action(name, **extra)
                elif op == "click":
                    sess.click(args.get("target", "dashboard"), args.get("selector", ""))
                elif op == "type":
                    sess.type_text(args.get("target", "dashboard"), args.get("selector", ""), args.get("text", ""))
                elif op == "eval":
                    sess.eval(args.get("target", "dashboard"), args.get("js", "null"), record=False)
            except (OSError, ValueError):
                _settle_if_exiting(sess)
                break
            time.sleep(0.05)
        f_end, _ = _check_session_oracles(sess, fixture, "replay", seen)
        findings.extend(f_end)

    matched = False
    for f in findings:
        if target_fingerprint and f["fingerprint"] == target_fingerprint:
            matched = True
            break
        if target_oracle and f["oracle"] == target_oracle:
            matched = True
            break
        if not target_oracle and not target_fingerprint and f["oracle"] in HARD_ORACLES:
            matched = True
            break
    return matched, findings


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


def run_fuzz_matrix(
    fixtures: tuple[str, ...] = DEFAULT_FIXTURES,
    seed: int = 42,
    steps: int = 60,
    soak_secs: int = 90,
    workers: int = 2,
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
    binary = binary or uitest.build_test_binary()

    with diag.span("bughunt", phase="fuzz"):
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(fixtures)))) as pool:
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
                        oracle="crash",
                        track="fuzz",
                        fixture=fx,
                        title=f"UITest harness failed to launch/run `{fx}` fixture",
                        summary=f"{type(e).__name__}: {e}",
                        where="scripts/uitest.py",
                        reproducible=True,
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
                    minimal = shrink_trace(
                        tr_list,
                        lambda cand, _fx=fx, _fp=fp: replay_trace(cand, fixture=_fx, binary=binary, target_fingerprint=_fp)[0],
                        max_attempts=14,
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

def _augment_agent_cmd(
    eng: str, cmd: list[str], mode: str = "default", add_dirs: list[Path] | None = None,
) -> list[str]:
    """Add scoped tool permissions so headless agents can run uitest/tests safely without global bypass."""
    if eng == "agy":
        extra: list[str] = []
        for d in add_dirs or ():
            extra.extend(["--add-dir", str(d)])
        return [*cmd, *extra]
    if eng != "claude":
        return cmd
    is_bypass = bool(harness and harness.conf(eng).get("bypass") is True)
    extra: list[str] = []
    if mode == "explore":
        extra.extend(["--disallowedTools", "Edit,Write,NotebookEdit"])
        if not is_bypass:
            extra.extend(["--allowedTools", _CLAUDE_EXPLORE_TOOLS])
    elif mode == "patch" and not is_bypass:
        extra.extend(["--allowedTools", _CLAUDE_PATCH_TOOLS])
    for d in add_dirs or ():
        extra.extend(["--add-dir", str(d)])
    return [*cmd, *extra]


def run_agent_with_fallback(
    prompt: str,
    cwd: Path,
    timeout_mins: int = 20,
    agents: list[str] | None = None,
    mode: str = "default",
    add_dirs: list[Path] | None = None,
) -> tuple[str, int, str]:
    """Run an agent prompt across configured harnesses, falling back automatically on usage limits."""
    if harness is None:
        return "harness module unavailable", 127, "none"
    engines = list(agents or CONFIG.get("agents") or ["claude", "codex"])
    last_out, last_rc, last_eng = "", 127, engines[0] if engines else "none"
    for eng in engines:
        last_eng = eng
        try:
            cmd, stdin_text = harness.argv(eng, prompt, stream=False)
            cmd = _augment_agent_cmd(eng, cmd, mode=mode, add_dirs=add_dirs)
            p = subprocess.run(
                cmd, input=stdin_text, cwd=str(cwd), text=True,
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
            continue
        if last_rc == 0 or not LIMIT_RE.search(last_out):
            return last_out, last_rc, eng
    return last_out, last_rc, last_eng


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
        findings = [x for x in raw_findings if isinstance(x, dict)] if isinstance(raw_findings, list) else []
        meta = {
            k: data.get(k)
            for k in ("status", "checks_run", "fixtures_tested", "uitest_started", "notes")
            if k in data
        }
        return True, findings, meta
    if isinstance(data, list):
        return True, [x for x in data if isinstance(x, dict)], {"legacy_list": True}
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


def run_backend_fuzz(seed: int = 42) -> list[dict[str, Any]]:
    """Fast deterministic fuzz pass over pure Python parsers & validators (zero filesystem I/O)."""
    rng = random.Random(seed)
    findings: list[dict[str, Any]] = []
    seen: set[str] = set()
    with diag.span("bughunt", phase="backend_fuzz"):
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


def _daily_llm_focus(today: dt.date | None = None) -> str:
    d = today or dt.date.today()
    return _LLM_FOCUS_AREAS[d.toordinal() % len(_LLM_FOCUS_AREAS)]


def _build_llm_explorer_prompt(
    commit_lines: str,
    shots_dir: Path,
    diff_stat: str = "",
    known_titles: list[str] | None = None,
    focus_area: str = "",
) -> str:
    diff_block = f"\nRecent diff summary (top commits):\n```\n{diff_stat}\n```\n" if diff_stat else ""
    focus_block = f"\nTonight's rotating deep-dive focus (in addition to recent commits):\n- {focus_area}\n" if focus_area else ""
    known_block = ""
    if known_titles:
        items = "\n".join(f"- {t}" for t in known_titles[:12])
        known_block = f"\nAlready tracked open bug-hunter PRs (skip unless regressed further):\n{items}\n"
    return f"""You are Greenlight's nightly QA & regression hunter running in READ-ONLY exploration mode.
Do NOT modify any repository files. Run simple direct commands (`python3 scripts/uitest.py ...`, `git show ...`, `git diff ...`) rather than complex chained subshells.

Recent commits to scrutinize for regressions:
{commit_lines}
{diff_block}{focus_block}{known_block}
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

def run_llm_explorer(
    repo_dir: Path,
    commits: list[dict],
    recent_files: set[str],
    run_dir: Path,
    status_out: dict[str, Any] | None = None,
    known_titles: list[str] | None = None,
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
    focus_area = _daily_llm_focus()
    shots_dest = run_dir / "screenshots" / "llm"
    shots_dest.mkdir(parents=True, exist_ok=True)
    shots_stage = Path(tempfile.mkdtemp(prefix="gl-bughunt-shots-"))
    try:
        prompt = _build_llm_explorer_prompt(
            commit_lines, shots_stage, diff_stat=diff_stat, known_titles=known_titles, focus_area=focus_area,
        )
        with diag.span("bughunt", phase="llm_explorer"):
            out, rc, eng = run_agent_with_fallback(
                prompt, cwd=repo_dir, timeout_mins=15, mode="explore", add_dirs=[shots_stage],
            )
        for shot_file in shots_stage.glob("*"):
            if shot_file.is_file():
                with contextlib.suppress(OSError):
                    shutil.copy2(shot_file, shots_dest / shot_file.name)
    finally:
        shutil.rmtree(shots_stage, ignore_errors=True)

    has_json, raw_items, meta = parse_bughunt_result(out)
    run_status = _classify_llm_explorer_run(out, rc, eng, has_json, raw_items, meta)
    if status_out is not None:
        status_out.update(run_status)
    (run_dir / "llm-explorer.log").write_text(
        f"engine={eng} rc={rc} status={run_status['status']} detail={run_status['detail']}\n\n{out}"
    )

    findings = []
    for item in raw_items:
        if not isinstance(item, dict) or not item.get("summary"):
            continue
        oracle = str(item.get("oracle") or "visual_issue")
        if oracle not in ORACLE_SCORES:
            oracle = "visual_issue"
        raw_files = item.get("files")
        files: list[str] = [str(x) for x in raw_files] if isinstance(raw_files, list) else []
        where_s = str(item.get("where") or "")
        overlap = (
            oracle == "commit_regression"
            or bool(set(files) & recent_files)
            or any(Path(rf).name in where_s for rf in recent_files if rf)
        )
        findings.append(make_finding(
            oracle=oracle,
            track="llm_diff",
            fixture=str(item.get("fixture") or "default"),
            title=str(item.get("title") or item["summary"][:100]),
            summary=str(item["summary"]),
            details=str(item.get("details") or ""),
            where=where_s,
            files=files,
            reproducible=bool(item.get("reproducible")),
            recent_commit_overlap=overlap,
        ))
    return findings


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

def _verify_trace_replay(wt_dir: Path, finding: dict[str, Any]) -> tuple[bool, str]:
    """Rebuild binary from worktree and confirm the minimized UI trace no longer triggers the bug."""
    wt_bin = Path(tempfile.gettempdir()) / f"gl-bughunt-verify-{os.getpid()}-{finding['fingerprint']}"
    try:
        wt_srcs = sorted((wt_dir / "app" / "Sources").glob("*.swift"))
        cmd = ["swiftc", "-Onone", *[str(s) for s in wt_srcs], "-o", str(wt_bin)]
        if platform.machine() == "arm64":
            cmd = ["arch", "-arm64", *cmd]
        env = {**os.environ, "DEVELOPER_DIR": "/Library/Developer/CommandLineTools"}
        cp = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
        if cp.returncode != 0:
            return False, f"Worktree swiftc build failed:\n{(cp.stderr or cp.stdout)[-1000:]}"
        fx, tr_steps = load_trace_file(Path(finding["trace_path"]))
        old_root = uitest.ROOT
        try:
            uitest.ROOT = wt_dir
            still_fails, _ = replay_trace(tr_steps, fixture=fx, binary=wt_bin, target_fingerprint=finding["fingerprint"])
        finally:
            uitest.ROOT = old_root
        if still_fails:
            return False, "Trace replay verification failed: bug still reproduces after patch."
        return True, "trace-replay: PASS (bug no longer reproduces)"
    except Exception as e:
        return False, f"Trace replay verification errored: {e}"
    finally:
        wt_bin.unlink(missing_ok=True)


def _verification_gates(all_touched: list[str]) -> list[tuple[str, list[str], int]]:
    """Build the independent host-side verification command list based on touched files."""
    gates: list[tuple[str, list[str], int]] = [
        ("check_safety", [*_python_cmd(), "scripts/check_safety.py"], 60),
        ("test_release", [*_python_cmd(), "tests/test_release.py"], 60),
        ("test-py", ["make", "test-py"], 300),
    ]
    if shutil.which("ruff"):
        gates.insert(0, ("ruff", ["ruff", "check", "scripts/", "tests/"], 120))
    if sys.platform == "darwin":
        gates.append(("typecheck", ["make", "typecheck"], 180))
    touches_app = any(
        (p.startswith("app/") and p.endswith(".html")) or (p.startswith("app/Sources/") and p.endswith(".swift"))
        for p in all_touched
    )
    if touches_app and _has_playwright():
        gates.append(("test-js", ["make", "test-js"], 300))
    if touches_app and sys.platform == "darwin":
        gates.append(("test-ui", ["make", "test-ui"], 240))
    return gates


def verify_patch_worktree(wt_dir: Path, finding: dict[str, Any], base_ref: str = "HEAD~1") -> tuple[bool, str]:
    """Independent host-side verification gate before pushing or opening a Draft PR."""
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
    if not any(p.startswith("tests/") for p in all_touched):
        return False, f"Repro-first gate failed: no test file modified/added in tests/ (touched: {all_touched})."
    notes.append(f"Touched files ({len(all_touched)}): {', '.join(all_touched[:10])}")

    env = _playwright_env(wt_dir)
    for gname, cmd, timeout in _verification_gates(all_touched):
        try:
            p = subprocess.run(cmd, cwd=str(wt_dir), env=env, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Verification gate `{gname}` crashed: {e}"
        if p.returncode != 0:
            tail = ((p.stdout or "") + "\n" + (p.stderr or ""))[-1200:]
            return False, f"Verification gate `{gname}` failed (rc={p.returncode}):\n{tail}"
        notes.append(f"{gname}: PASS")

    if sys.platform == "darwin" and finding.get("trace_path") and Path(finding["trace_path"]).is_file():
        ok, replay_note = _verify_trace_replay(wt_dir, finding)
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
1. **Repro-first failing test:** Write a clean, focused regression test in `tests/` that reproduces this bug, and run it BEFORE editing production code to prove it fails on `{base_ref}`. If you cannot reproduce the bug with a failing test, stop immediately and explain why without editing production files.
2. **Minimal fix:** Implement the smallest, cleanest fix respecting `AGENTS.md` (stdlib-only Python, privacy rules, no raw quoted interpolation in Swift `evaluateJavaScript`).
3. **Verify:** Confirm your new test passes, `make test` passes (and if you changed `app/`, `make typecheck` and `make test-ui` pass).
4. **Safety & privacy:** Confirm `python3 scripts/check_safety.py` and `python3 tests/test_release.py` pass.

Leave your fix cleanly committed on branch `{branch}` with a concise commit message (do NOT push; the orchestrator verifies and opens the Draft PR).
"""


def _push_and_create_draft_pr(
    wt_dir: Path, finding: dict[str, Any], branch: str, replay_hint: str, verify_notes: str,
) -> tuple[str, str | None, str]:
    push = subprocess.run(
        ["git", "-C", str(wt_dir), "push", "-u", "origin", branch, "--force-with-lease"],
        capture_output=True, text=True, timeout=60,
    )
    if push.returncode != 0:
        return "push_failed", None, f"git push failed: {push.stderr.strip()}"

    fp = finding["fingerprint"]
    pr_title = f"[Nightly Bug Hunt] {finding['title'][:95]}"
    pr_body = f"""## Nightly Bug Hunt — Automated Draft Fix

- **Priority score:** `{finding['priority']}` (`{finding['oracle']}`)
- **Track:** `{', '.join(finding.get('tracks') or [finding['track']])}`
- **Fixture(s):** `{', '.join(finding.get('fixtures') or [finding['fixture']])}`
- **Location:** `{finding.get('where') or 'unknown'}`
- **Repro command:** `{replay_hint}`

### Observed issue
{finding['summary']}

### Host-side verification
```
{verify_notes}
```

---
<sub>Generated autonomously by `scripts/bughunt.py` (repro-first Draft PR; never auto-merged).</sub>
<sub>bughunt-fingerprint: {fp}</sub>
"""
    repo_args = _gh_repo_args(wt_dir)
    pr_cmd = ["gh", "pr", "create", *repo_args, "--draft", "--title", pr_title, "--body", pr_body, "--head", branch, "--label", PR_LABEL]
    pr = subprocess.run(pr_cmd, cwd=str(wt_dir), capture_output=True, text=True, timeout=60)
    if pr.returncode != 0 and "label" in (pr.stderr or "").lower():
        pr = subprocess.run(
            ["gh", "pr", "create", *repo_args, "--draft", "--title", pr_title, "--body", pr_body, "--head", branch],
            cwd=str(wt_dir), capture_output=True, text=True, timeout=60,
        )
    if pr.returncode != 0:
        return "pr_failed", None, f"gh pr create failed: {(pr.stderr or pr.stdout).strip()}"
    pr_url = pr.stdout.strip().splitlines()[-1] if pr.stdout.strip() else ""
    return "opened", pr_url, verify_notes


def patch_and_open_draft_pr(
    finding: dict[str, Any],
    repo_dir: Path,
    base_ref: str,
    run_dir: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create an isolated worktree, run repro-first agent patcher, verify independently, and open Draft PR."""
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
        return result

    try:
        shutil.rmtree(wt_dir, ignore_errors=True)
        add = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "add", "-B", branch, str(wt_dir), base_ref],
            capture_output=True, text=True, timeout=60,
        )
        if add.returncode != 0:
            result["status"], result["note"] = "failed", f"git worktree add failed: {add.stderr.strip()}"
            return result

        replay_hint = f"python3 scripts/bughunt.py replay {finding['trace_path']}" if finding.get("trace_path") else "See details below"
        prompt = _build_patch_prompt(finding, wt_dir, base_ref, branch, replay_hint)
        with diag.span("bughunt", phase="patch"):
            out, rc, eng = run_agent_with_fallback(prompt, cwd=wt_dir, timeout_mins=25, mode="patch")
            (run_dir / f"patch-{fp}.log").write_text(f"engine={eng} rc={rc}\n\n{out}")

        st = subprocess.run(["git", "-C", str(wt_dir), "status", "--porcelain"], capture_output=True, text=True)
        if st.stdout.strip():
            try:
                add_res = subprocess.run(["git", "-C", str(wt_dir), "add", "-A"], capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.SubprocessError) as e:
                result["status"], result["note"] = "failed", f"git add failed: {e}"
                return result
            if add_res.returncode != 0:
                result["status"], result["note"] = "failed", f"git add failed: {(add_res.stderr or add_res.stdout).strip()}"
                return result
            cm = subprocess.run(
                ["git", "-C", str(wt_dir), "commit", "-m", f"fix: {finding['title'][:72]} (bughunt {fp})"],
                capture_output=True, text=True,
            )
            if cm.returncode != 0:
                result["status"], result["note"] = "failed", f"git commit failed: {(cm.stderr or cm.stdout).strip()}"
                return result

        rev = subprocess.run(["git", "-C", str(wt_dir), "rev-list", "--count", f"{base_ref}..HEAD"], capture_output=True, text=True)
        if rev.returncode != 0 or int((rev.stdout or "0").strip() or "0") == 0:
            result["status"], result["note"] = "no_fix", "Agent produced no commit (could not reproduce or fix cleanly)."
            return result

        ok, verify_notes = verify_patch_worktree(wt_dir, finding, base_ref=base_ref)
        if not ok:
            result["status"], result["note"] = "verify_failed", verify_notes
            return result

        status, pr_url, note = _push_and_create_draft_pr(wt_dir, finding, branch, replay_hint, verify_notes)
        result["status"], result["pr_url"], result["note"] = status, pr_url, note
        return result
    finally:
        subprocess.run(["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(wt_dir)], capture_output=True)
        shutil.rmtree(wt_dir, ignore_errors=True)


def open_top_draft_prs(
    ranked_findings: list[dict],
    repo_dir: Path,
    base_ref: str,
    run_dir: Path,
    max_prs: int = 2,
    dry_run: bool = False,
    existing_fps: set[str] | None = None,
    known_fps: set[str] | None = None,
) -> list[dict]:
    """Select strictly the highest-priority eligible findings and open up to `max_prs` Draft PRs."""
    candidates = select_pr_candidates(ranked_findings, existing_fps=existing_fps, known_fps=known_fps)
    outcomes = []
    opened = 0
    for f in candidates:
        if opened >= max_prs:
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


def write_report(
    run_dir: Path,
    ranked_findings: list[dict],
    pr_outcomes: list[dict],
    metrics: dict,
    commits: list[dict],
    max_prs: int,
    track_status: dict[str, dict[str, Any]] | None = None,
    commits_inspected: int | None = None,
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
    return report_path


# ---------------------------------------------------------------------------
# Mac mini / Remote macOS scheduling (launchd + caffeinate)
# ---------------------------------------------------------------------------

def build_launchd_plist(
    repo: Path,
    hour: int = 2,
    minute: int = 30,
    max_prs: int = 2,
    with_vm: bool = False,
    node_path: str | None = None,
) -> str:
    if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
        raise ValueError(f"invalid schedule time {hour}:{minute}")
    if int(max_prs) < 0:
        raise ValueError(f"max_prs must be >= 0 (got {max_prs})")
    py = sys.executable
    args = ["/usr/bin/caffeinate", "-i", py, str(repo / "scripts" / "bughunt.py"), "run", "--pull", "--max-prs", str(int(max_prs))]
    if with_vm:
        args.append("--with-vm")
    gl_home = str(Path(os.environ.get("GREENLIGHT_HOME") or (Path.home() / ".greenlight")).expanduser())
    log_dir = str(bughunt_home())
    env_path = os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    env_vars: dict[str, str] = {"PATH": env_path, "GREENLIGHT_HOME": gl_home}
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
    max_prs: int = 2,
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
        cmd = f"cd {q_repo} && python3 scripts/bughunt.py install {' '.join(flags)}"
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
    cmd = f"cd {q_repo} && (git fetch origin main --quiet 2>/dev/null || true) && caffeinate -i python3 scripts/bughunt.py run {q_args}"
    p = _ssh_exec(host, cmd, stream=True)
    return p.returncode


def show_status(host: str | None = None, repo: str | None = None) -> int:
    if host and host != "local":
        q_repo = _quote_remote_path(repo or "~/.claude/skills/greenlight")
        p = _ssh_exec(host, f"cd {q_repo} && python3 scripts/bughunt.py status", stream=True)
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
    track_status: dict[str, dict[str, Any]], name: str, fn: Any, default: Any,
) -> Any:
    """Execute one nightly track with fault isolation so report generation is never aborted."""
    t0 = time.monotonic()
    try:
        res = fn()
        if name not in track_status:
            track_status[name] = {"status": "ok", "detail": f"{round(time.monotonic() - t0, 1)}s"}
        return res
    except Exception as e:
        track_status[name] = {"status": "error", "detail": f"{type(e).__name__}: {str(e)[:200]}"}
        return default


def run_nightly(args) -> int:
    fixtures = tuple(x.strip() for x in args.fixtures.split(",") if x.strip())
    bad_fx = [fx for fx in fixtures if fx not in uitest.FIXTURES]
    if bad_fx:
        print(f"bughunt: unknown fixture(s): {', '.join(bad_fx)} (expected one of {', '.join(uitest.FIXTURES)})", file=sys.stderr)
        return 2

    # Atomic single-instance lock so overlapping schedules never collide
    home = bughunt_home()
    home.mkdir(parents=True, exist_ok=True)
    lock_file = home / "run.pid"
    if not _acquire_pid_lock(lock_file):
        return 0

    run_id = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    run_dir = home / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Resolve base ref (refresh origin/main if present, and fast-forward when --pull is enabled)
        base_ref = args.base
        if not base_ref or base_ref.startswith("-") or ":" in base_ref or ".." in base_ref or any(c.isspace() or ord(c) < 0x20 for c in base_ref):
            base_ref = "HEAD"
        elif base_ref.startswith("origin/"):
            branch = base_ref.split("/", 1)[1]
            if not branch or branch.startswith("-"):
                base_ref = "HEAD"
            else:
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
                    if chk.returncode != 0:
                        base_ref = "HEAD"
                except (OSError, subprocess.SubprocessError):
                    base_ref = "HEAD"
        if getattr(args, "pull", False):
            _pull_repo_if_clean(ROOT, base_ref)

        commits, recent_files = get_recent_commits(ROOT, since_hours=args.since_hours)
        history = load_perf_history(home)
        raw_findings: list[dict] = []
        metrics: dict = {}
        track_status: dict[str, dict[str, Any]] = {}

        with diag.span("bughunt", phase="full"):
            # Track 0: Baseline gate
            if args.skip_baseline:
                track_status["baseline"] = {"status": "skipped", "detail": "--skip-baseline"}
            else:
                raw_findings.extend(_run_track_isolated(track_status, "baseline", lambda: run_baseline(ROOT), []))

            # Track A0: Fast deterministic Python backend parser/state fuzzer
            raw_findings.extend(_run_track_isolated(track_status, "backend_fuzz", lambda: run_backend_fuzz(args.seed), []))

            # Track A: Parallel chaos fuzzer + scale perf soak
            fuzz_findings, fuzz_metrics = _run_track_isolated(
                track_status,
                "fuzz_soak",
                lambda: run_fuzz_matrix(
                    fixtures=fixtures,
                    seed=args.seed,
                    steps=args.fuzz_steps,
                    soak_secs=args.soak_secs,
                    workers=args.workers,
                    run_dir=run_dir,
                    history=history,
                ),
                ([], {}),
            )
            raw_findings.extend(fuzz_findings)
            metrics.update(fuzz_metrics)

            # Track B: Diff-aware commit regression LLM explorer
            commits_inspected = 0
            if args.skip_llm:
                track_status["llm_diff"] = {"status": "skipped", "detail": "--skip-llm"}
            else:
                llm_status: dict[str, Any] = {}
                commits_inspected = min(LLM_MAX_COMMITS, len(commits))
                known_titles = fetch_open_pr_titles(ROOT)
                llm_hits = _run_track_isolated(
                    track_status,
                    "llm_diff",
                    lambda: run_llm_explorer(ROOT, commits, recent_files, run_dir, status_out=llm_status, known_titles=known_titles),
                    [],
                )
                if llm_status:
                    track_status["llm_diff"] = llm_status
                raw_findings.extend(llm_hits)

            # Optional Tier-2 VM HID smoke
            if args.with_vm:
                raw_findings.extend(_run_track_isolated(track_status, "vm", lambda: run_vm_hid(ROOT, run_dir), []))

            # Rank ALL findings across all tracks, then pick strictly top `max_prs` (default 2)
            ranked = merge_and_rank_findings(raw_findings, recent_files=recent_files)
            existing_fps = fetch_open_pr_fingerprints(ROOT)
            known_fps = load_known_fingerprints(home)
            pr_outcomes = open_top_draft_prs(
                ranked,
                repo_dir=ROOT,
                base_ref=base_ref,
                run_dir=run_dir,
                max_prs=args.max_prs,
                dry_run=args.dry_run,
                existing_fps=existing_fps,
                known_fps=known_fps,
            )

            report_path = write_report(
                run_dir,
                ranked,
                pr_outcomes,
                metrics,
                commits,
                args.max_prs,
                track_status=track_status,
                commits_inspected=commits_inspected,
            )
            prs_opened = sum(1 for o in pr_outcomes if o["status"] == "opened")
            append_perf_history({
                "ts": int(time.time()),
                "date": run_id[:10],
                "findings": len(ranked),
                "eligible": sum(1 for f in ranked if f["auto_pr"]),
                "prs_opened": prs_opened,
                "soak": metrics.get("soak") or {},
            }, home_dir=home)
            diag.event(
                "bughunt",
                status="ok",
                findings=len(ranked),
                eligible=sum(1 for f in ranked if f["auto_pr"]),
                prs_opened=prs_opened,
            )
            print(f"bughunt complete: {len(ranked)} unique findings, {prs_opened} Draft PR(s) opened. Report: {report_path}")
        return 0
    finally:
        lock_file.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description="Greenlight nightly autonomous bug hunter & Draft PR patcher")
    sub = p.add_subparsers(dest="cmd", required=True)

    rn = sub.add_parser("run", help="Run full nightly hunt, rank all issues, open top-N Draft PRs")
    rn.add_argument("--max-prs", type=int, default=2, help="Max Draft PRs to open per run (default: 2)")
    rn.add_argument("--dry-run", action="store_true", help="Hunt & rank without opening PRs")
    rn.add_argument("--since-hours", type=int, default=72, help="Commit lookback window for regression hunting")
    rn.add_argument("--fixtures", default=",".join(DEFAULT_FIXTURES), help="Comma-separated fixture list")
    rn.add_argument("--seed", type=int, default=int(dt.date.today().strftime("%Y%m%d")), help="Base RNG seed")
    rn.add_argument("--fuzz-steps", type=int, default=60, help="Monkey steps per fixture")
    rn.add_argument("--soak-secs", type=int, default=90, help="Scale soak duration in seconds (0 to skip)")
    rn.add_argument("--workers", type=int, default=2, help="Parallel --uitest fixture workers")
    rn.add_argument("--skip-baseline", action="store_true", help="Skip Track 0 baseline suite")
    rn.add_argument("--skip-llm", action="store_true", help="Skip Track B diff-aware LLM explorer")
    rn.add_argument("--with-vm", action="store_true", help="Also run optional Tier-2 VM HID smoke")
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
    inst.add_argument("--max-prs", type=int, default=2)
    inst.add_argument("--with-vm", action="store_true")
    inst.add_argument("--uninstall", action="store_true")

    rem = sub.add_parser("run-remote", help="Trigger an on-demand hunt on a remote Mac (e.g. Mac mini)")
    rem.add_argument("--host", required=True, help="SSH host of the Mac mini")
    rem.add_argument("--repo", default=None, help="Repo path on remote host")
    rem.add_argument("extra", nargs=argparse.REMAINDER, help="Extra arguments forwarded to `bughunt.py run`")

    st = sub.add_parser("status", help="Show latest nightly report, schedule, and perf history")
    st.add_argument("--host", default=None, help="Optional SSH host (e.g. Mac mini)")
    st.add_argument("--repo", default=None, help="Repo path on remote host")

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
    return 2


if __name__ == "__main__":
    diag.install("bughunt")
    sys.exit(main())
