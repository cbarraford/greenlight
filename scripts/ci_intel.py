#!/usr/bin/env python3
"""CI failure & flake intelligence: fingerprint failed jobs, spot shared outages, and retry proven flakes once.

    ci_intel.py summary [--json]          the ledger: signatures by kind, verified flakes, active outages
    ci_intel.py flakes [--json]           verified flakes (failed, then passed on a retry at the same commit)
    ci_intel.py classify [FILE] [--job N] classify one job log (FILE, or stdin): its signature, kind and failing tests

What orchestrate.py does with it, each tick (phase `ci`, between the cards and the plan):
  1. A row whose pipeline passed at a commit that failed before marks that failure's signatures verified flakes.
  2. A red `ci_green` row's failed jobs are classified: the job log is fetched through greenlight.run() (at most
     `max_fetch` logs a tick; a rate-limited fetch stops the rest) and cached by (project, job id), so a log is fetched
     once. Each log becomes a signature: the job name and its first real error with timestamps, addresses, line
     numbers, ports, temp paths and SHAs stripped, plus the failing tests' names. Infra patterns (OOM / 137, a lost
     runner or job timeout, a 502/503/EOF, a registry pull) are classified as `infra`; failing tests as `test`.
  3. gate(): when the same signature fails on >= `min_branches` branches of one repo within `window_hours` (or on its
     base branch), it's an outage (`infra_outage` or `base_broken`): every affected row is held and ONE grouped
     `@ci-outage:` ping goes out instead of N agents. Otherwise a job whose signature is high-confidence infra, a
     verified flake whose failing tests don't touch the branch's changed files, or a job that also failed in its
     target branch's latest finished run (one cached forge read per target, `TARGET_TTL`), is retried at most
     `retry_cap` (1-2) times per (sha, job), counted on the workspace card (ws_state `ci_retries`). An aggregate job
     (`AGGREGATE`: a "ci-gate" that fails whenever a job it needs failed) is left out beside another failed job on GitHub:
     it carries no failure of its own, and GitHub re-runs it with the job it needs (GitLab wouldn't, so it stays there).
     Anything else is dispatched as before, with the classification in the card and the Fix CI prompt's {ci_notes}.
Never on a `verified` or `audit` stage: their failures are always an agent's (or the user's).

The ledger is $GREENLIGHT_HOME/ci_intel.json (bounded, written atomically under a lock); cached logs are under
$GREENLIGHT_HOME/ci_intel/logs (newest `MAX_LOGS` kept). Branches are stored as salted hashes (diag.h).

config.json "ci_intel": {"window_hours": 6, "min_branches": 2, "max_fetch": 6, "retry_cap": 1, "defer_mins": 20}
Stdlib only.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

from _gl import paths as _paths


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def _ledger() -> Path:
    return globals().get("LEDGER") or (_state() / "ci_intel.json")


def _logs() -> Path:
    return globals().get("LOGS") or (_state() / "ci_intel" / "logs")


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    if name == "LEDGER":
        return _paths.state_path("ci_intel.json")
    if name == "LOGS":
        return _paths.state_path("ci_intel", "logs")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
DEFAULTS = {"window_hours": 6, "min_branches": 2, "max_fetch": 6, "retry_cap": 1, "defer_mins": 20}
RETRY_SETTLE = 300  # s a job the forge re-ran is left out of gate's decision (a scan still showing it failed is lag): no
                    # second retry for it, and a skip when nothing else failed
MAX_SIGS, MAX_SEEN, MAX_PASSED, MAX_PENDING, MAX_JOBS, MAX_LOGS = 400, 40, 10, 400, 800, 60
TTL = 30 * 86400
LOG_TAIL = 200_000  # bytes of a log kept: the first real error is near the end of a long job
JOBS_PER_ROW = 10
OUTAGE_PREFIX = "@ci-outage:"
OUTAGE_OPTIONS = ["Keep holding", "Dispatch agents anyway"]
PROTECTED = re.compile(r"verif|audit", re.I)  # stages whose failures are never retried or held
# ponytail: aggregate jobs by name (this repo's `ci-gate`); a config list when another repo's gate is named differently
AGGREGATE = re.compile(r"(?:ci|merge)[-_ ]?gate|all[-_ ]checks?[-_ ]pass(?:ed)?", re.I)
TARGET_TTL = 600  # s a target branch's latest run is trusted before it's read again
MAX_TARGETS = 4  # target reads a tick (each one or two forge calls)

INFRA = (  # (class, pattern): high-confidence infrastructure failures, first match wins
    ("oom", r"out of memory|OOMKilled|\bexit (?:code|status) 137\b|signal: killed|\bSIGKILL\b|"
            r"Cannot allocate memory|JavaScript heap out of memory"),
    ("runner", r"runner system failure|job failed \(system failure\)|job's log exceeded limit|"
               r"execution took longer than|job timed out|The action '[^']+' has timed out after (?:(?:\d+|<n>)\s*minutes?|<dur>)|"
               r"lost communication with the server|"
               r"the runner has received a shutdown signal|no space left on device|"
               r"The hosted runner encountered an error|The operation was canceled|"
               r"all 1 tryout slot\(s\) busy in .*/locks/gui after (?:\d+s|<dur>)"),
    ("registry", r"failed to pull image|ErrImagePull|ImagePullBackOff|error pulling image|toomanyrequests|"
                 r"manifest unknown|pull rate limit|error response from daemon: Get"),
    ("network", r"\b50[234]\b (?:bad gateway|service unavailable|gateway time-?out)|bad gateway|service unavailable|"
                r"unexpected EOF|connection reset by peer|i/o timeout|TLS handshake timeout|"
                r"Could not resolve host|Temporary failure in name resolution|RPC failed; curl"),
)
INFRA_RES = [(c, re.compile(p, re.I)) for c, p in INFRA]
_LOOPBACK_RE = re.compile(r"\b127\.0\.0\.1\b")
_LOOPBACK_ERR_KW_RE = re.compile(
    r"(?-i:\b[A-Z]\w*(?:Error|Exception)\b)|\b(?:exception|error|request from|connect(?:ing|ion)?\s+to|reset|refused|closed|failed)\b",
    re.I,
)
_REMOTE_HOST_RE = re.compile(r"https?://(?!127\.0\.0\.1\b|localhost\b|\[::1\])", re.I)
_TB_CHAIN_RE = re.compile(r"^(?:During handling of the above exception|The above exception was the direct cause)")
_CONN_RESET_RE = re.compile(r"connection reset by peer", re.I)
UNITTEST_RE = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)")
TAP_FAIL_RE = re.compile(r"^not ok(?:[ \t]+\d+)?(?:[ \t]+-[ \t]+|[ \t]+)(?!-\s|\d+\s*$)(\S.{1,238}?)\s*$")
TAP_DIRECTIVE_RE = re.compile(r"#\s*(?:TODO|SKIP)\b", re.I)
CJS_FAIL_RE = re.compile(r"^FAIL (\S.{2,238}?)\s*$")  # this repo's script-style .cjs suites: space (not Go's tab) + case name
XCTEST_FAIL_RE = re.compile(
    r"iPhone tests failed:\s*([+-]\[[\w.]+ [\w:]+\])"
    r"|Test Case\s+'([+-]\[[\w.]+ [\w:]+\])'\s+failed\b"
    r"|Test case\s+'([\w.]+(?:\(\))?)'\s+failed\b"
)
TEST_RES = (  # failing test ids: pytest, go, jest/vitest, cargo, unittest, TAP, script-style .cjs, XCTest
    re.compile(r"^FAILED ([\w./-]+\.py(?:::[\w\[\]./-]+)+)"),
    re.compile(r"^\s*--- FAIL: ([\w/.-]+)"),
    re.compile(r"^FAIL\s+([\w.-]+/[\w./-]+)(?:\t|\s+(?:\d+(?:\.\d+)?s\b|\[))"),
    re.compile(r"^\s*(?:FAIL|✕)\s+([\w./-]+\.(?:test|spec)\.[jt]sx?)"),
    re.compile(r"^test ([\w:]+) \.\.\. FAILED"),
    UNITTEST_RE,
    TAP_FAIL_RE,
    CJS_FAIL_RE,
    XCTEST_FAIL_RE,
)
TB_ANY_FRAME_RE = re.compile(r'File "[^"]+", line \d+')
TB_FRAME_RE = re.compile(r'File "(?:[^"]*/)?(tests/test_[\w-]+\.py)", line \d+, in (\w+)')  # a script-style test's frame
TB_END_RE = re.compile(
    r"^(?:(?:[A-Za-z_]\w*\.)+(?:Error|error|gaierror)|"
    r"(?:[A-Za-z_]\w*\.)*(?:[A-Z]\w+(?:Error|Warning|Interrupt|Exit|Expired|Iteration|Disconnected|Fault|Timeout)"
    r"|(?:[A-Z]\w*)?Exception(?:Group)?))\b(?::|\s*$)"
)  # the traceback's last line: what it raised
STEP_META_RE = re.compile(r"^(?:shell:\s|(?:with|env):\s*$)")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# GitHub Actions (`<job>\t<step>\t<ISO-Z> `) and timestamped GitLab lines (`<ISO> `)
PREFIX_RE = re.compile(r"^(?:[^\t\n]+\t){1,2}\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s+|"
                       r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?\s+")
ERROR_RE = re.compile(r"\b(?:error|fail(?:ed|ure)?|fatal|panic|exception|traceback|assert(?:ion)?|killed)\b", re.I)
NOISE_RE = re.compile(r"^(?:section_(?:start|end)|##\[group\]|\$ |Running with gitlab-runner|Preparing|Getting source|Executing|"
                      r"Cleaning up|Uploading artifacts|WARNING: |(?-i:ok[ \t]))|0 failed|no errors?\b|--fail", re.I)
TESTFILE_RE = re.compile(r"[\w-]*(?:_test\.go|test_[\w-]*\.(?:py|cjs|mjs)|[\w-]*_test\.py|\.(?:test|spec)\.[jt]sx?)\b")
PATH_RE = re.compile(r"(?<![\w/])((?:[\w.-]+/)*[\w.-]+\.(?:py|go|cjs|mjs|js|jsx|ts|tsx|rs|swift|rb|java|kt|c|cc|cpp|h|sh))\b")
TMP_RE = re.compile(r"(?:/private)?/(?:tmp|var/folders|var/tmp)/[^\s:'\"]*(?::\d+)*")
NORMALIZE = (  # order matters: the longest / most specific first
    (ANSI_RE, ""),
    (re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?"), "<ts>"),
    (re.compile(r"\b\d\d:\d\d:\d\d(?:[.,]\d+)?\b"), "<ts>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b0x[0-9a-f]+\b", re.I), "<addr>"),
    (re.compile(r"\b[0-9a-f]{7,40}\b"), "<sha>"),
    (TMP_RE, "<tmp>"),
    (re.compile(r"\b(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\]):\d+"), "<host:port>"),
    (re.compile(r"(\.\w{1,6}):\d+(?::\d+)?"), r"\1:<n>"),
    (re.compile(r"\bline \d+"), "line <n>"),
    (re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|seconds|m|min)\b"), "<dur>"),
    (re.compile(r"\b\d{3,}\b"), "<n>"),
    (re.compile(r"\s+"), " "),
)


# ---- normalization & signatures


def normalize(line):
    """One log line as a stable string: the same failure on another run, runner or commit reads the same."""
    s = str(line)
    for rx, sub in NORMALIZE:
        s = rx.sub(sub, s)
    return s.strip()[:240]


def job_key(name):
    """A job name without its parallel index or matrix numbers ("test 2/4" == "test 3/4")."""
    return normalize(re.sub(r"\s*\d+/\d+\s*$|\s*\[\d+\]$", "", str(name or ""))).lower()


def _tb_test(frames):
    """Pick the test function from a traceback's tests/ frames: prefer the innermost test_/verify_ case over shared helpers."""
    non_main = [(f, fn) for f, fn in frames if fn != "main"]
    if not non_main:
        return None
    named = [(f, fn) for f, fn in non_main if fn.startswith(("test_", "verify_"))]
    f, fn = named[-1] if named else non_main[0]
    return f"{f}::{fn}"


def _match_test_line(line):
    """(test_id, is_unittest) for one non-traceback line, or (None, False)."""
    for rx in TEST_RES:
        if m := rx.search(line):
            val = "::".join(g for g in m.groups() if g) if len(m.groups()) > 1 else m[1]
            if rx is TAP_FAIL_RE and TAP_DIRECTIVE_RE.search(val):
                return None, False
            if rx is CJS_FAIL_RE and (val.endswith(":") or TMP_RE.match(val) or any(irx.search(line) for _, irx in INFRA_RES)):
                return None, False
            return val, rx is UNITTEST_RE
    return None, False


def failing_tests(lines):
    """[test id] in log order, deduped, at most 20."""
    out: list[str] = []
    frames: list[tuple[str, str]] = []
    tb_gap: int | None = None
    ut_pending, ut_skip = 0, False
    for line in lines:
        if line.lstrip().startswith("Traceback (most recent call last):"):
            frames, tb_gap = [], None
            ut_pending = max(0, ut_pending - 1)
            continue
        if TB_ANY_FRAME_RE.search(line):
            if ut_pending > 0:
                ut_skip, ut_pending = True, 0
            tb_gap = 0
            if m := TB_FRAME_RE.search(line):
                frames.append((m[1], m[2]))
            continue
        if tb_gap is not None:
            if TB_END_RE.match(line.strip()):
                if not ut_skip and (tid := _tb_test(frames)):
                    out.append(tid)
                frames, tb_gap, ut_skip = [], None, False
                continue
            tb_gap += 1
            if tb_gap > 20 or line.startswith("##["):
                frames, tb_gap, ut_skip = [], None, False
        elif ut_pending > 0:
            ut_pending -= 1
        tid, is_ut = _match_test_line(line)
        if tid:
            out.append(tid)
            frames, tb_gap, ut_skip = [], None, False
            ut_pending = 6 if is_ut else 0
    return list(dict.fromkeys(out))[:20]


def test_paths(tests, lines=()):
    """The source paths a failure points at: a pytest id's file, a go package dir, or paths in the error lines."""
    out = []
    for t in tests:
        head = t.split("::", 1)[0]
        if not head or head.startswith("/") or head.endswith(":") or any(c.isspace() for c in head):
            continue
        if "/" in head or head.endswith((".py", ".cjs", ".mjs", ".js", ".ts", ".tsx", ".jsx")):
            out.append(head.split("/", 3)[-1] if head.startswith(("github.com/", "gitlab.com/")) else head)
    for line in lines:
        out += [p for p in PATH_RE.findall(line) if not p.startswith(("/", "<"))]
    return list(dict.fromkeys(out))[:20]


def step_output(lines):
    """Lines without GitHub's step headers (`##[group]Run <script>` … `##[endgroup]`): the echoed script and its env are
    the step's source, not its output (a guard's own `echo "::error::…"` there read as every failure's error)."""
    out: list[str] = []
    buf: list[str] | None = None
    for ln in lines:
        if ln.startswith("##[group]"):
            if buf is not None:
                out.extend(buf)
                buf = None
            if ln.startswith("##[group]Run "):
                buf = []
            else:
                out.append(ln)
        elif buf is not None:
            if ln.startswith("##[endgroup]"):
                if not any(STEP_META_RE.match(x) for x in buf):
                    out.extend(buf)
                buf = None
            else:
                buf.append(ln)
        else:
            out.append(ln)
    if buf is not None:
        out.extend(buf)
    return out


def first_error(lines):
    """The first line that reads as the failure, not the runner's chatter after it."""
    cands = [ln for ln in lines if (ERROR_RE.search(ln) or TB_END_RE.match(ln.strip())) and not NOISE_RE.search(ln.strip())]
    if not cands:
        return ""
    if cands[0].strip().startswith("Traceback (most recent call last):"):
        return next((ln for ln in cands if TB_END_RE.match(ln.strip())), cands[0])
    return cands[0]


def _infra_lines(lines):
    """Lines checked against INFRA_RES: strip `Connection reset by peer` when it comes from a 127.0.0.1 loopback server."""
    out: list[str] = []
    tb_gap: int | None = None
    in_loopback_tb = False
    prev_loopback_err = False
    last_tb_loopback = False
    for ln in lines:
        stripped = ln.strip()
        if _TB_CHAIN_RE.match(stripped):
            prev_loopback_err = last_tb_loopback
            out.append(ln)
            continue
        if stripped.startswith("Traceback (most recent call last):"):
            tb_gap, in_loopback_tb, prev_loopback_err, last_tb_loopback = 0, prev_loopback_err, False, False
            out.append(ln)
            continue
        if TB_ANY_FRAME_RE.search(ln):
            tb_gap, prev_loopback_err = 0, False
            out.append(ln)
            continue
        has_loopback = bool(_LOOPBACK_RE.search(ln))
        if has_loopback and tb_gap is not None:
            in_loopback_tb = True
        scrub = has_loopback or (tb_gap is None and prev_loopback_err and not _REMOTE_HOST_RE.search(ln))
        if tb_gap is not None:
            if TB_END_RE.match(stripped):
                scrub = scrub or in_loopback_tb
                last_tb_loopback = in_loopback_tb
                tb_gap, in_loopback_tb = None, False
            else:
                tb_gap += 1
                if tb_gap > 20 or ln.startswith("##["):
                    tb_gap, in_loopback_tb, last_tb_loopback = None, False, False
        else:
            last_tb_loopback = False
        prev_loopback_err = has_loopback and bool(_LOOPBACK_ERR_KW_RE.search(ln))
        out.append(_CONN_RESET_RE.sub("", ln) if scrub and _CONN_RESET_RE.search(ln) else ln)
    return out


def classify(job_name, log):
    """{sig, kind: infra|test|unknown, infra, tests, paths, line}: deterministic for the same failure."""
    raw = ANSI_RE.sub("", str(log or "").replace("\ufeff", "")).splitlines()
    lines = step_output([PREFIX_RE.sub("", ln) for ln in raw if ln.strip()])
    lines = [ln for ln in lines if ln.strip()]
    tests = failing_tests(lines)
    infra_lines = () if tests else _infra_lines(lines)
    infra = None if tests else next((c for c, rx in INFRA_RES if any(rx.search(ln) for ln in infra_lines)), None)
    err = first_error(lines)
    kind = "test" if tests else "infra" if infra else "unknown"
    basis = ",".join(sorted(TMP_RE.sub("<tmp>", t) for t in tests)) if tests else infra or normalize(err)
    sig = hashlib.sha1(f"{job_key(job_name)}|{kind}|{basis}".encode()).hexdigest()[:12]
    error_lines = [ln for ln in lines if (ERROR_RE.search(ln) or TESTFILE_RE.search(ln))
                   and not NOISE_RE.search(ln.strip())][-40:]
    return {"sig": sig, "kind": kind, "infra": infra, "tests": tests, "paths": test_paths(tests, error_lines),
            "line": normalize(err), "job": job_key(job_name)}


# ---- the ledger


_CACHE_LOCK = threading.Lock()
_OPTS_CACHE: tuple[tuple[str, int, int, int, int] | None, dict] = (None, {})
_DECISIONS_CACHE: tuple[tuple[str, int, int, int, int] | None, list[dict]] = (None, [])


def clear_caches():
    """Reset stat-keyed config/decisions caches (for tests)."""
    global _OPTS_CACHE, _DECISIONS_CACHE
    with _CACHE_LOCK:
        _OPTS_CACHE = (None, {})
        _DECISIONS_CACHE = (None, [])


def opts():
    global _OPTS_CACHE
    cfg_path = _state() / "config.json"
    try:
        st = cfg_path.stat()
        key = (str(cfg_path), *diag.stat_key(cfg_path, st))
    except OSError:
        o_def: dict = dict(DEFAULTS)
        o_def["retry_cap"] = max(1, min(2, int(o_def["retry_cap"])))
        o_def["min_branches"] = max(2, int(o_def["min_branches"]))
        return o_def
    with _CACHE_LOCK:
        if _OPTS_CACHE[0] == key:
            return dict(_OPTS_CACHE[1])
    try:
        conf = json.loads(cfg_path.read_text()).get("ci_intel")
    except (OSError, ValueError, AttributeError):
        conf = {}
    o: dict = DEFAULTS | {k: v for k, v in (conf if isinstance(conf, dict) else {}).items() if k in DEFAULTS and isinstance(v, int | float)}
    o["retry_cap"] = max(1, min(2, int(o["retry_cap"])))  # never unbounded, never zero (0 turns retries off: use max_fetch 0)
    o["min_branches"] = max(2, int(o["min_branches"]))
    with _CACHE_LOCK:
        _OPTS_CACHE = (key, dict(o))
    return o


def blank():
    return {"v": 1, "sigs": {}, "pending": {}, "jobs": {}, "deferred": {}, "targets": {}}


def load():
    try:
        d = json.loads(_ledger().read_text())
        return blank() | {k: v for k, v in d.items() if k == "v" or isinstance(v, dict)} if isinstance(d, dict) else blank()
    except (OSError, ValueError):
        return blank()


@contextlib.contextmanager
def locked():
    """The ledger for a read-modify-write: saved atomically on a clean exit."""
    st = _state()
    st.mkdir(parents=True, exist_ok=True)
    with open(st / ".ci_intel.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        led = load()
        yield led
        save(led)


def _newest(d, n, ts=lambda v: v.get("ts", 0) if isinstance(v, dict) else 0):
    return dict(sorted(d.items(), key=lambda kv: ts(kv[1]), reverse=True)[:n])


def prune(led, now=None):
    now = now or time.time()
    cut = now - TTL
    for s in led["sigs"].values():
        s["seen"] = [x for x in s.get("seen", []) if x.get("ts", 0) >= cut][-MAX_SEEN:]
        s["passed"] = [x for x in s.get("passed", []) if x.get("ts", 0) >= cut][-MAX_PASSED:]
        if isinstance(s.get("target_passes"), dict):
            s["target_passes"] = {k: v for k, v in s["target_passes"].items() if isinstance(v, dict) and v.get("ts", 0) >= cut}
    led["sigs"] = _newest({k: s for k, s in led["sigs"].items() if s.get("last", 0) >= cut}, MAX_SIGS,
                          lambda s: s.get("last", 0))
    led["pending"] = _newest({k: p for k, p in led["pending"].items() if p.get("ts", 0) >= cut}, MAX_PENDING)
    led["jobs"] = _newest({k: j for k, j in led["jobs"].items() if j.get("ts", 0) >= cut}, MAX_JOBS)
    led["deferred"] = _newest({k: d for k, d in led["deferred"].items() if d.get("ts", 0) >= cut}, MAX_PENDING)
    led["targets"] = _newest({k: t for k, t in led["targets"].items() if t.get("ts", 0) >= now - TARGET_TTL}, MAX_PENDING)
    return led


def save(led):
    prune(led)
    _state().mkdir(parents=True, exist_ok=True)
    path = _ledger()
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(led, separators=(",", ":")))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def branch_h(branch):
    return diag.h(branch) or hashlib.sha1(str(branch).encode()).hexdigest()[:10]


def record_failure(led, project, branch, sha, info, base=False, now=None, *, job_id=None):
    """A sighting of `info`'s signature on (project, branch, sha); the failure stays pending until that sha passes."""
    now = now or time.time()
    s = led["sigs"].setdefault(info["sig"], {"first": now, "seen": [], "passed": [], "verified": False})
    s.update({k: info[k] for k in ("kind", "infra", "tests", "paths", "line", "job")}, last=now)
    b, sha = branch_h(branch), (sha or "")[:12]
    hit = next((x for x in s["seen"] if x["p"] == project and x["b"] == b and x["sha"] == sha), None)
    fresh_failure = hit is None
    if hit is None:
        s["seen"].append({"p": project, "b": b, "sha": sha, "ts": now, "base": bool(base),
                          "job_ids": [job_id] if job_id else [], "failed_at": now})
    else:
        # Seeing the same red pipeline keeps the branch active but does not prove a fresh failure after recovery.
        # Several shards can share this signature. Alternating between them is still the same incident.
        ids = hit.get("job_ids") or []
        if job_id and job_id not in ids:
            hit.update(job_ids=(ids + [job_id])[-JOBS_PER_ROW:], failed_at=now)
            fresh_failure = True
        hit["ts"] = now
        hit["base"] = bool(hit.get("base") or base)
    if fresh_failure and isinstance(s.get("target_passes"), dict):
        s["target_passes"].pop(outage_key(project, info["sig"]), None)
    if sha:
        pend = led["pending"].setdefault(f"{project}|{sha}", {"sigs": [], "ts": now})
        pend["ts"] = now
        if info["sig"] not in pend["sigs"]:
            pend["sigs"].append(info["sig"])


def record_pass(led, project, sha, now=None):
    """The pipeline passed at `sha`: every signature that failed at that same commit is a verified flake. -> [sig]"""
    sha = (sha or "")[:12]
    if not sha:
        return []
    now = now or time.time()
    pend = led["pending"].pop(f"{project}|{sha}", None)
    out = []
    for sig in (pend or {}).get("sigs", []):
        if s := led["sigs"].get(sig):
            s["passed"].append({"p": project, "sha": sha, "ts": now})
            s["verified"] = True
            out.append(sig)
    return out


def outage(led, project, sig, o=None, now=None):
    """{class, branches, sig} when `sig` broke >= min_branches branches of `project` (or its base) in the window."""
    o, now = o or opts(), now or time.time()
    s = led["sigs"].get(sig)
    if not s or s.get("verified") and s.get("kind") != "infra":
        return None  # a flaky test that hit several branches is a flake (retried), not a broken base
    if s.get("kind") == "unknown" and not s.get("tests"):
        return None  # no failing test named (a bare "Traceback ..." in one suite's file): two branches sharing it share nothing provable
    cut = now - o["window_hours"] * 3600
    seen = [x for x in s.get("seen", []) if x["p"] == project and x.get("ts", 0) >= cut]
    recovered = max((p["ts"] for p in s.get("passed", []) if p["p"] == project), default=0)
    if recovered and not _keep_holding(outage_key(project, sig), now):
        seen = [x for x in seen if x.get("failed_at", x["ts"]) >= recovered]
    branches = {x["b"] for x in seen}
    if len(branches) < o["min_branches"] and not any(x.get("base") for x in seen):
        return None
    return {"class": "infra_outage" if s.get("kind") == "infra" else "base_broken", "branches": len(branches), "sig": sig}


def outage_key(project, sig):
    return f"{OUTAGE_PREFIX}{hashlib.sha1(project.encode()).hexdigest()[:8]}:{sig}"


# ---- the forge: bounded log fetches and retries (through greenlight.run)


def job_ref(job):
    """(run id, job id) of a failed job: GitLab's id, or a GitHub Actions URL's .../runs/R/job/J."""
    if job.get("id"):
        return None, str(job["id"])
    m = re.search(r"/actions/runs/(\d+)/job/(\d+)", job.get("url") or "")
    return (m[1], m[2]) if m else (None, None)


def fetch_cmd(forge, project, job):
    run_id, jid = job_ref(job)
    if not jid:
        return None
    if forge == "github":
        return ["gh", "run", "view", "--job", jid, "--log-failed", "-R", project]
    return ["glab", "api", f"projects/{urllib.parse.quote(project, safe='')}/jobs/{jid}/trace"]


def retry_cmd(forge, project, job):
    _, jid = job_ref(job)
    if not jid:
        return None
    if forge == "github":
        return ["gh", "run", "rerun", "--job", jid, "-R", project]
    return ["glab", "ci", "retry", jid, "-R", project]


def _log_file(project, jid):
    return _logs() / (hashlib.sha1(f"{project}|{jid}".encode()).hexdigest()[:16] + ".log")


def _cache_log(project, jid, text, *, prune_old=True):
    _logs().mkdir(parents=True, exist_ok=True, mode=0o700)
    f = _log_file(project, jid)
    tmp = f.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, f)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if prune_old:
        _prune_log_cache()


def _prune_log_cache():
    with contextlib.suppress(OSError):
        logs = sorted(_logs().glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in logs[MAX_LOGS:]:
            old.unlink(missing_ok=True)


class Budget:
    """Log fetches left this tick. A rate-limited (or auth) failure spends the rest: never an API burst."""

    def __init__(self, n):
        self._lock = threading.Lock()
        self.left, self.used, self.stopped = int(n), 0, False

    def take(self):
        with self._lock:
            if self.stopped or self.left <= 0:
                return False
            self.left -= 1
            self.used += 1
            return True

    def stop(self):
        with self._lock:
            self.stopped, self.left = True, 0


def _fetch_gh_annotations(project, jid, run):
    """Check-run annotation messages for a GitHub job whose `--log-failed` returned empty (e.g. runner cancellation)."""
    raw = run(["gh", "api", f"repos/{project}/check-runs/{jid}/annotations"], timeout=30, tries=2)
    items = json.loads(raw or "[]")
    if not isinstance(items, list):
        return ""
    return "\n".join(str(a["message"]) for a in items if isinstance(a, dict) and a.get("message"))[-LOG_TAIL:]


def _gh_api_log_cmd(project, jid, *, allow_escape=True):
    return ["gh", "api", *(["--allow-escape-sequences"] if allow_escape else ()), f"repos/{project}/actions/jobs/{jid}/logs"]


def _fetch_gh_api_log(project, jid, run):
    """Fetch a completed GitHub job's log through REST (works even while sibling jobs in the workflow run are still in progress)."""
    try:
        return run(_gh_api_log_cmd(project, jid, allow_escape=True), timeout=60, tries=2)[-LOG_TAIL:]
    except Exception as e:  # noqa: BLE001 - older gh CLIs lack --allow-escape-sequences
        low = str(e).lower()
        if "unknown flag" in low and "allow-escape-sequences" in low:
            return run(_gh_api_log_cmd(project, jid, allow_escape=False), timeout=60, tries=2)[-LOG_TAIL:]
        raise


def _fetch_raw_log(forge, project, jid, cmd, run, in_progress):
    """Fetch raw log tail; use GitHub's job REST endpoint when the parent workflow run is still in progress."""
    if forge == "github" and in_progress:
        return _fetch_gh_api_log(project, jid, run)
    try:
        return run(cmd, timeout=60, tries=2)[-LOG_TAIL:]
    except Exception as e:  # noqa: BLE001 - fallback when a workflow run is still in progress
        if forge == "github" and "still in progress" in str(e).lower():
            return _fetch_gh_api_log(project, jid, run)
        raise


def fetch_log(forge, project, job, budget, run=None, *, prune_old=True, in_progress=False):
    """The job's log tail: cached by (project, job id), else fetched within the budget. None: not now."""
    _, jid = job_ref(job)
    cmd = fetch_cmd(forge, project, job)
    if not cmd or not jid:
        return None
    f = _log_file(project, jid)
    if f.exists():
        return f.read_text(errors="replace")
    if not budget.take():
        return None
    if run is None:
        import greenlight  # noqa: PLC0415 - its import reads config; only a live tick needs it
        run = greenlight.run
    with diag.span("ci_fetch", forge=forge) as d:
        try:
            text = _fetch_raw_log(forge, project, jid, cmd, run, in_progress)
        except Exception as e:  # noqa: BLE001 - a failed fetch leaves the job unclassified (dispatched as before)
            cls = getattr(e, "_gl_class", None) or diag.classify(e)
            d.update(msg_class=cls, outcome="failed")
            if cls in ("rate_limit", "auth"):
                budget.stop()
            return None
        if forge == "github" and not text.strip():
            try:
                text = _fetch_gh_annotations(project, jid, run)
            except Exception as e:  # noqa: BLE001 - transient annotation errors must not poison the empty log cache
                cls = getattr(e, "_gl_class", None) or diag.classify(e)
                if cls != "not_found":
                    d.update(msg_class=cls, outcome="failed")
                    if cls in ("rate_limit", "auth"):
                        budget.stop()
                    return None
        d.update(outcome="fetched")
    _cache_log(project, jid, text, prune_old=prune_old)
    return text


# ---- the tick phase


def in_progress(r):
    """True when the row's workflow/pipeline still has running or queued jobs alongside a failed one."""
    mr = (r or {}).get("mr") or {}
    return (mr.get("ci_phase") or mr.get("_ci_phase")) in ("ci_running", "ci_queued")


def _job_info(led, forge, project, job, budget, run, now, prefetched=None, *, row_in_progress=False):
    """The cached or fresh classification of one failed job, or None when it can't be had this tick."""
    _, jid = job_ref(job)
    key = f"{project}|{jid}" if jid else None
    if key and (hit := led["jobs"].get(key)) and (s := led["sigs"].get(hit["sig"])):
        # Recheck old unknown failures when a new runner signature fits and the original log is still cached.
        if (s.get("kind") != "unknown" or not any(rx.search(s.get("line") or "") for _, rx in INFRA_RES)
                or not _log_file(project, jid).is_file()):
            return {"sig": hit["sig"], **{k: s.get(k) for k in ("kind", "infra", "tests", "paths", "line", "job")}}
    if prefetched is not None and key in prefetched:
        log = prefetched[key]
    else:
        log = fetch_log(forge, project, job, budget, run, in_progress=row_in_progress)
    if log is None:
        return None
    info = classify(job.get("name"), log)
    if key:
        led["jobs"][key] = {"sig": info["sig"], "ts": now}
    return info


def _base_branches(rows):
    """{project: {base/target branch names}} from row metadata and open MRs targeting another branch,
    excluding branches that are themselves the source of an open PR (stacked parents)."""
    defaults: dict[str, set[str]] = {}
    targets: dict[str, set[str]] = {}
    pr_sources: dict[str, set[str]] = {}
    for r in rows:
        proj = r.get("project") or ""
        if not proj:
            continue
        if b := r.get("_base_branch"):
            defaults.setdefault(proj, set()).add(b)
        mr = r.get("mr") or {}
        tgt, src = mr.get("target_branch"), mr.get("source_branch") or r.get("branch")
        if tgt and tgt != src and mr.get("state") not in ("merged", "closed"):
            targets.setdefault(proj, set()).add(tgt)
            if src:
                pr_sources.setdefault(proj, set()).add(src)
    return {p: defaults.get(p, set()) | (targets.get(p, set()) - pr_sources.get(p, set()))
            for p in defaults.keys() | targets.keys()}


def _observe_row(led, r, budget, o, run, now, base_names=(), prefetched=None):
    """Classify a red row's failed jobs into r["_ci"]."""
    mr, project, forge = r.get("mr") or {}, r.get("project") or "", r.get("forge") or "gitlab"
    sha, jobs = mr.get("sha") or "", []
    src = mr.get("source_branch") or r.get("branch")
    base = bool(src) and (src == r.get("_base_branch") or src in base_names)
    running = in_progress(r)
    for job in (mr.get("failed_jobs") or [])[:JOBS_PER_ROW]:
        info = _job_info(led, forge, project, job, budget, run, now, prefetched=prefetched, row_in_progress=running)
        entry = {"name": job.get("name"), "stage": job.get("stage") or "", "url": job.get("url"), "id": job.get("id")}
        if info:
            record_failure(led, project, src, sha, info, base=base, now=now, job_id=job_ref(job)[1])
            s = led["sigs"][info["sig"]]
            entry |= {k: info[k] for k in ("sig", "kind", "infra", "tests", "paths", "line")} | {
                "verified": bool(s.get("verified")), "outage": None}  # set once every row's sighting is in
        jobs.append(entry)
    unclassified = any("sig" not in j for j in jobs)
    dkey = f"{project}|{sha[:12]}"
    missing_log = any("sig" not in j and job_ref(j)[1] for j in jobs)
    if unclassified and (budget.left <= 0 or missing_log):
        since = led["deferred"].setdefault(dkey, {"ts": now})["ts"]
    else:
        led["deferred"].pop(dkey, None)
        since = None
    r["_ci"] = {"jobs": jobs, "sha": sha, "deferred_since": since}


def _collect_uncached_jobs(rows, led_snap, limit):
    """Collect up to `limit` unique uncached (key, forge, project, job, in_progress) entries from red ci_green rows."""
    to_fetch: list[tuple[str, str, str, dict, bool]] = []
    seen_keys: set[str] = set()
    for r in rows:
        mr, nxt = r.get("mr") or {}, r.get("next") or {}
        if r.get("_stale_forge") or not (nxt.get("step") == "ci_green" and nxt.get("owner") == "agent" and mr.get("pipeline") == "failed"):
            continue
        project, forge, running = r.get("project") or "", r.get("forge") or "gitlab", in_progress(r)
        for job in (mr.get("failed_jobs") or [])[:JOBS_PER_ROW]:
            _, jid = job_ref(job)
            key = f"{project}|{jid}" if jid else None
            if not key or key in seen_keys or not fetch_cmd(forge, project, job):
                continue
            seen_keys.add(key)
            if ((hit := led_snap["jobs"].get(key)) and led_snap["sigs"].get(hit["sig"])) or _log_file(project, jid).exists():
                continue
            to_fetch.append((key, forge, project, job, running))
            if len(to_fetch) >= limit:
                return to_fetch
    return to_fetch


def _prefetch_logs(rows, led_snap, budget, run):
    """Fetch uncached failed-job logs outside `locked()`: probe first job serially (honors rate-limit stop),
    then fetch remaining within budget concurrently. Returns {f'{project}|{jid}': text_or_None}."""
    to_fetch = _collect_uncached_jobs(rows, led_snap, budget.left)
    if not to_fetch:
        return {}
    prefetched: dict[str, str | None] = {}
    # Probe the first uncached job serially so a 429/auth error halts immediately with 1 call.
    k0, f0, p0, j0, ip0 = to_fetch[0]
    prefetched[k0] = fetch_log(f0, p0, j0, budget, run, prune_old=False, in_progress=ip0)
    rest = to_fetch[1:]
    if rest and not budget.stopped and budget.left > 0:
        if len(rest) == 1:
            k1, f1, p1, j1, ip1 = rest[0]
            prefetched[k1] = fetch_log(f1, p1, j1, budget, run, prune_old=False, in_progress=ip1)
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(rest))) as ex:
                results = list(ex.map(lambda t: (t[0], fetch_log(t[1], t[2], t[3], budget, run, prune_old=False, in_progress=t[4])), rest))
            prefetched.update(results)
    _prune_log_cache()
    return prefetched


def phase(rows, cards=None, run=None, now=None):
    """orchestrate.py's `ci` phase: ledger updates and r["_ci"] on red ci_green rows. -> summary dict."""
    o, now = opts(), now or time.time()
    budget, flakes, red = Budget(o["max_fetch"]), 0, 0
    recovered: set[str] = set()
    bases = _base_branches(rows)
    with diag.span("ci_intel") as d:
        prefetched = _prefetch_logs(rows, load(), budget, run)
        with locked() as led:
            for r in rows:
                mr = r.get("mr") or {}
                if not r.get("_stale_forge") and mr.get("pipeline") == "success" and mr.get("sha") and r.get("project"):
                    passed = record_pass(led, r["project"], mr["sha"], now)
                    flakes += len(passed)
                    recovered.update(outage_key(r["project"], sig) for sig in passed)
            for r in rows:
                mr, nxt = r.get("mr") or {}, r.get("next") or {}
                if r.get("_stale_forge"):  # its repo's listing failed this scan: no log fetches, no outage pings on it
                    continue
                if nxt.get("step") == "ci_green" and nxt.get("owner") == "agent" and mr.get("pipeline") == "failed":
                    red += 1
                    _observe_row(led, r, budget, o, run, now, bases.get(r.get("project") or "", ()), prefetched=prefetched)
            for r in rows:
                for j in (r.get("_ci") or {}).get("jobs") or []:
                    if "sig" in j:
                        j["outage"] = outage(led, r.get("project") or "", j["sig"], o, now)
            groups = outage_groups(rows, o, now)
            d.update(n=red, fetched=budget.used, flakes=flakes, outages=len(groups))
        if not budget.stopped:  # a rate-limited or logged-out forge: no more calls this tick
            if groups:
                recovered.update(_recover_targets(rows, run, now, budget))
                groups = outage_groups(rows, o, now)
            if not budget.stopped:
                _mark_target_red(rows, run, now, budget)
                groups = outage_groups(rows, o, now)
    for r in rows:
        _sync_card(r, cards)
    return {"red": red, "fetched": budget.used, "verified": flakes, "outages": sorted(groups), "rate_limited": budget.stopped,
            "recovered": sorted(recovered - groups.keys())}


def _sync_card(r, cards=None):
    key = r.get("card")
    if not key:
        return
    if r.get("_ci"):
        lines = notes(r)
    elif (r.get("mr") or {}).get("pipeline") != "failed" and (cards is None or (cards.get(key) or {}).get("ci_intel")):
        lines = []
    else:
        return
    with contextlib.suppress(Exception):
        import ws_state  # noqa: PLC0415 - lazy: stdlib-only, but keeps classify/CLI imports light
        c = ws_state.set_ci_intel(key, lines)
        if cards is not None:
            cards[key] = c


def notes(r):
    """Lines for the card and the Fix CI prompt's {ci_notes}: what greenlight learned about each failed job."""
    out = []
    for j in (r.get("_ci") or {}).get("jobs") or []:
        if "sig" not in j:
            out.append(f"{j['name']}: not classified yet (log not fetched)")
            continue
        what = (f"infra ({j['infra']})" if j["kind"] == "infra" else
                f"test failure: {', '.join(j['tests'][:3])}" if j["kind"] == "test" else f"error: {j['line'][:120]}")
        tags = [t for t in (j.get("verified") and "a verified flake: it passed on a retry at the same commit before",
                            j.get("outage") and f"{j['outage']['class']} across {j['outage']['branches']} branches",
                            j.get("target_pass") and f"target passed at {j['target_pass'][:12]}. Incorporate the target fix before retrying",
                            j.get("red_on") and f"it failed in {j['red_on']}'s latest run too") if t]
        out.append(f"{j['name']}: {what} [sig {j['sig']}]" + (f"; {'; '.join(tags)}" if tags else ""))
    return out[:JOBS_PER_ROW]


def notes_for(r, now=None):
    """{ci_notes} for a row outside a tick (the dashboard's button): from the ledger's cached classifications."""
    if r.get("_ci"):
        return notes(r)
    return [n for n in notes({"_ci": _cached_ci(r, now)}) if "not classified" not in n]


def _cached_ci(r, now=None):
    led, mr, o = load(), r.get("mr") or {}, opts()
    project, now = r.get("project") or "", now or time.time()
    jobs = []
    for job in mr.get("failed_jobs") or []:
        _, jid = job_ref(job)
        hit = led["jobs"].get(f"{project}|{jid}") if jid else None
        sig = hit["sig"] if hit else ""
        s = led["sigs"].get(sig)
        jobs.append({**job, "name": job.get("name")} | ({"sig": sig, **{k: s.get(k) for k in ("kind", "infra", "tests", "line")},
                                                 "verified": s.get("verified"),
                                                 "outage": outage(led, project, sig, o, now)} if s else {}))
    for job in jobs:
        if (job.get("outage") or {}).get("class") == "base_broken" and not _protected(job) and (key := _target_key(r, job)):
            item = led["targets"].get("passes|" + "|".join(key), {})
            if now - item.get("ts", 0) < TARGET_TTL:
                _apply_target_pass(led, project, job, item, now, o)
        if job.get("outage") or job.get("target_pass") or "sig" not in job or not (key := _target_key(r, job)):
            continue
        item = led["targets"].get("|".join(key), {})
        if now - item.get("ts", 0) >= TARGET_TTL or job_key(job["name"]) not in (item.get("red") or []):
            continue
        # As in _base_failure, a different test in the same job is not a match.
        if job["kind"] == "test":
            jid = (item.get("failed") or {}).get(job["name"])
            if not jid:
                continue
            try:
                log = _log_file(project, str(jid)).read_text(errors="replace")
            except OSError:  # the cache may have been pruned since the tick
                continue
            if not log or classify(job["name"], log)["sig"] != job["sig"]:
                continue
        job["red_on"] = key[2]
    return {"jobs": jobs}


def wait_for_ci(r):
    """Defer a stuck agent while CI is blocked upstream or retryable jobs are still running."""
    ci = r.get("_ci") or _cached_ci(r)
    raw_jobs = ci.get("jobs") or []
    if any(_protected(j) for j in raw_jobs):
        return False
    jobs = signal_jobs(raw_jobs, r.get("forge"))
    if not jobs:
        return in_progress(r)
    if all(j.get("outage") for j in jobs):
        return bool(_held(r, ci, opts(), time.time()))
    if any(j.get("outage") and j.get("sig") and overridden(outage_key(r.get("project") or "", j["sig"])) for j in jobs):
        return False
    running = in_progress(r)
    return all(j.get("red_on") or j.get("outage") or
               (running and ("sig" not in j or j.get("kind") == "infra" or j.get("verified"))) for j in jobs)


def saved_hold(r):
    return _held(r, r.get("_ci") or _cached_ci(r), opts(), time.time())


# ---- the gate


def _protected(job):
    """Verified and audit stages/jobs are never auto-retried or held behind an outage."""
    return bool(PROTECTED.search(job.get("stage") or "") or PROTECTED.search(job.get("name") or ""))


def touches(paths, touched):
    """Does a failing test's path intersect the branch's changed files?"""
    for p in paths:
        p = str(p).strip("/")
        if not p:
            continue
        for f in touched or ():
            f = str(f).strip("/")
            if f and (p == f or f.startswith(p + "/") or p.endswith("/" + f) or f.endswith("/" + p)):
                return True
    return False


def retryable(job, touched):
    """Why this job may be retried mechanically, or None."""
    if _protected(job):
        return None
    if job.get("kind") == "infra" and job.get("infra"):
        return f"infra ({job['infra']})"
    if job.get("verified") and job.get("kind") == "test" and job.get("paths") and touched and not touches(job["paths"], touched):
        return "verified flake"
    if job.get("red_on"):
        return f"red on {job['red_on']}"
    return None


def signal_jobs(jobs, forge):
    """The failed jobs that failed on their own: on GitHub an aggregate job (AGGREGATE) drops out beside any other failed
    job, as `gh run rerun --job` re-runs it with the job it needs. GitLab's `glab ci retry` leaves a gate that already
    failed failed, so there it stays, as before."""
    if forge != "github":
        return list(jobs)
    own = [j for j in jobs if not AGGREGATE.fullmatch(job_key(j.get("name")))]
    return own or list(jobs)


# ---- the target branch: did its latest finished run fail the same job?


def _target_key(r, job):
    """(forge, project, target, workflow) whose latest run says whether `job` is red there too, or None."""
    mr, forge = r.get("mr") or {}, r.get("forge") or "gitlab"
    target = mr.get("target_branch")
    if not target or target == (mr.get("source_branch") or r.get("branch")) or not retry_cmd(forge, r.get("project") or "", job):
        return None
    return forge, r.get("project") or "", target, (job.get("stage") or "") if forge == "github" else ""


def target_red(forge, project, target, workflow, run, failed=None):
    """Job keys that failed in `target`'s latest finished run (GitHub: a push run of `workflow`, never a fork PR's run
    from a branch of the same name): [] when it passed, None when there's none. Raises on a forge error."""
    if forge == "github":
        runs = json.loads(run(["gh", "run", "list", "-R", project, "--branch", target, "--workflow", workflow, "--event", "push",
                               "--status", "completed", "--limit", "5", "--json", "databaseId,conclusion"], timeout=30) or "[]")
        last = next((x for x in runs if x.get("conclusion") in ("success", "failure")), None)
        if not last or last["conclusion"] == "success":
            return [] if last else None
        jobs = json.loads(run(["gh", "run", "view", str(last["databaseId"]), "-R", project, "--json", "jobs"], timeout=30) or "{}")
        bad = [j for j in jobs.get("jobs") or [] if j.get("conclusion") == "failure"]
        if failed is not None:
            failed.update({j["name"]: j["databaseId"] for j in bad if j.get("name") and j.get("databaseId")})
        return sorted({job_key(j.get("name")) for j in bad})
    enc = urllib.parse.quote(project, safe="")
    pls = json.loads(run(["glab", "api", f"projects/{enc}/pipelines?ref={urllib.parse.quote(target, safe='')}&scope=finished&per_page=5"],
                         timeout=30) or "[]")
    last = next((p for p in pls if p.get("status") in ("success", "failed")), None)
    if not last or last["status"] == "success":
        return [] if last else None
    jobs = json.loads(run(["glab", "api", f"projects/{enc}/pipelines/{last['id']}/jobs?scope[]=failed&per_page=100"], timeout=30) or "[]")
    if failed is not None:
        failed.update({j["name"]: j["id"] for j in jobs if j.get("name") and j.get("id") and not j.get("allow_failure")})
    return sorted({job_key(j.get("name")) for j in jobs if not j.get("allow_failure")})


def _read_target(key, run, failed):
    """target_red() in a span: (job keys or None when unreadable, stop: the forge rate-limited or refused us)."""
    if run is None:
        import greenlight  # noqa: PLC0415 - as fetch_log
        run = greenlight.run
    with diag.span("ci_target", forge=key[0]) as d:
        try:
            red = target_red(key[0], key[1], key[2], key[3], run, failed)
        except Exception as e:  # noqa: BLE001 - an unreadable target retries nothing: an agent takes the row, as before
            cls = getattr(e, "_gl_class", None) or diag.classify(e)
            d.update(msg_class=cls, outcome="failed")
            return None, cls in ("rate_limit", "auth")
        d.update(outcome="fetched" if red is not None else "none")
    return red, False


def _targets(keys, run, now):
    """The target reads younger than TARGET_TTL, with any stale one among `keys` read again (at most MAX_TARGETS; a
    refusal stops the rest). A key left unread this tick has no answer: an old read never tags a job."""
    known = {k: t for k, t in load()["targets"].items() if now - t.get("ts", 0) < TARGET_TTL}
    fresh: dict = {}
    for key in keys:
        if "|".join(key) in known:
            continue
        if len(fresh) >= MAX_TARGETS:
            break
        failed: dict = {}
        red, stop = _read_target(key, run, failed)
        fresh["|".join(key)] = {"ts": now, "red": red, "failed": failed}
        if stop:
            break
    if fresh:
        with locked() as led:
            led["targets"].update(fresh)
    return {**known, **fresh}


def _base_failure(key, job, failed, budget, run, now):
    """A red job name alone is not evidence that the PR inherited the target's failure."""
    forge, project, target, _ = key
    if job.get("kind") != "test":
        return
    jid = (failed or {}).get(job["name"])
    log = fetch_log(forge, project, {"id": jid}, budget, run) if jid and budget is not None else None
    if not log or (info := classify(job["name"], log))["sig"] != job["sig"]:
        job.pop("red_on", None)
        return
    with locked() as led:
        record_failure(led, project, target, "", info, base=True, now=now, job_id=str(jid))
        job["outage"] = outage(led, project, job["sig"], now=now)


def _target_passes(key, run, failed):
    """Require a successful push pipeline and a matching job that actually ran."""
    forge, project, target, workflow = key
    if forge == "github":
        runs = json.loads(run(["gh", "run", "list", "-R", project, "--branch", target, "--workflow", workflow,
                               "--event", "push", "--limit", "1", "--json", "databaseId,headSha,conclusion"], timeout=30))
        if runs and runs[0].get("conclusion") == "failure":
            jobs = json.loads(run(["gh", "run", "view", str(runs[0]["databaseId"]), "-R", project, "--json", "jobs"], timeout=30))["jobs"]
            failed.update({j["name"]: j["databaseId"] for j in jobs if j.get("name") and j.get("databaseId") and j.get("conclusion") == "failure"})
        if not runs or runs[0].get("conclusion") != "success":
            return {}
        head = runs[0]["headSha"]
        jobs = json.loads(run(["gh", "run", "view", str(runs[0]["databaseId"]), "-R", project, "--json", "jobs"], timeout=30))["jobs"]
    else:
        root = "projects/" + urllib.parse.quote(project, safe="") + "/pipelines"
        runs = json.loads(run(["glab", "api", f"{root}?ref={urllib.parse.quote(target, safe='')}&source=push&per_page=1"], timeout=30))
        if runs and runs[0].get("status") == "failed":
            jobs = json.loads(run(["glab", "api", f"{root}/{runs[0]['id']}/jobs?scope[]=failed&per_page=100"], timeout=30) or "[]")
            failed.update({j["name"]: j["id"] for j in jobs if j.get("name") and j.get("id") and not j.get("allow_failure")})
        if not runs or runs[0].get("status") != "success":
            return {}
        head = runs[0]["sha"]
        jobs = json.loads(run(["glab", "api", f"{root}/{runs[0]['id']}/jobs?per_page=100"], timeout=30))
    passes = {}
    for j in jobs:
        stamp = j.get("completedAt") or j.get("finished_at")
        if stamp and (j.get("conclusion") or j.get("status")) == "success":
            ts = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            passes[j["name"]] = {"sha": head, "ts": ts}
    return passes


def _apply_target_pass(led, project, job, item, now, o=None):
    passed = item.get("passes", {}).get(job["name"])
    if not (passed and passed.get("sha") and passed["ts"] <= now):
        return None
    seen = [s for s in led["sigs"].get(job["sig"], {}).get("seen", []) if s["p"] == project]
    base_seen = [s for s in seen if s.get("base")]
    if base_seen:
        last_base = max(s.get("failed_at", s["ts"]) for s in base_seen)
        if passed["ts"] <= last_base:
            return None
        if job.get("target") and any(s["b"] == branch_h(job["target"]) for s in base_seen):
            job["recovered_base"] = passed["sha"]
    else:
        o = o or opts()
        last = max((s.get("failed_at", s["ts"]) for s in seen), default=now)
        if passed["ts"] <= last and (item.get("ts", 0) < last or passed["ts"] < now - o["window_hours"] * 3600):
            return None
    job.update(outage=None, target_pass=passed["sha"])
    return passed


def _last_sig_failure(led, project, sig):
    seen = [s for s in led["sigs"].get(sig, {}).get("seen", []) if s["p"] == project]
    return max((s.get("failed_at", s["ts"]) for s in seen), default=0)


def _recover_targets(rows, run, now, budget=None):
    if run is None:
        import greenlight  # noqa: PLC0415
        run = greenlight.run
    led, o = load(), opts()
    recovered: set[str] = set()
    reads = 0
    for row in rows:
        project = row.get("project")
        for job in signal_jobs((row.get("_ci") or {}).get("jobs") or [], row.get("forge")):
            if (job.get("outage") or {}).get("class") != "base_broken" or _protected(job):
                continue
            key = _target_key(row, job)
            group = outage_key(project, job["sig"])
            if not key:
                continue
            cache = "passes|" + "|".join(key)
            item = led["targets"].get(cache, {})
            last_fail = _last_sig_failure(led, project, job["sig"])
            if now - item.get("ts", 0) >= TARGET_TTL or item.get("ts", 0) < last_fail:
                if reads >= MAX_TARGETS:
                    continue
                reads += 1
                try:
                    failed: dict = {}
                    passes = _target_passes(key, run, failed)
                except Exception as exc:  # noqa: BLE001 - a failed read never lifts a hold
                    if (getattr(exc, "_gl_class", None) or diag.classify(exc)) in ("rate_limit", "auth"):
                        if budget:
                            budget.stop()
                        return recovered
                    passes = {}
                item = led["targets"][cache] = {"ts": now, "passes": passes, "failed": failed}
                with locked() as latest:
                    latest["targets"][cache] = item
            job["target"] = key[2]
            _base_failure(key, job, item.get("failed", {}), budget, run, now)
            if passed := _apply_target_pass(led, project, job, item, now, o):
                with locked() as latest:
                    sig = latest["sigs"].get(job["sig"], {})
                    reports = sig.setdefault("target_passes", {})
                    if reports.get(group) != passed:
                        reports[group] = passed
                        recovered.add(group)
                        diag.event("ci_target", outcome="recovered")
    return recovered


def _mark_target_red(rows, run, now, budget=None):
    """Tag each red row's failed job that its target's latest finished run failed too (`red_on`). Only rows not held and not
    already retried as infra; each (forge, project, target, workflow) is read once per TARGET_TTL, at most MAX_TARGETS reads a tick."""
    want: dict[tuple, list] = {}
    for r in rows:
        jobs = signal_jobs((r.get("_ci") or {}).get("jobs") or [], r.get("forge"))
        if not jobs or any("sig" not in j or _protected(j) or j.get("outage") or j.get("target_pass") for j in jobs) or all(retryable(j, None) for j in jobs):
            continue
        for j in jobs:
            if key := _target_key(r, j):
                want.setdefault(key, []).append(j)
    if not want:
        return
    known = _targets(list(want), run, now)
    for key, jobs in want.items():
        red = (known.get("|".join(key)) or {}).get("red") or []
        for j in jobs:
            if job_key(j.get("name")) in red:
                j["red_on"] = key[2]
                _base_failure(key, j, known["|".join(key)].get("failed", {}), budget, run, now)


def retry_key(sha, job):
    return f"{(sha or '')[:12]}:{job_key(job.get('name'))}"


def _held(r, ci, o, now):
    """The outage hold for a row whose every failed job (an aggregate one aside, signal_jobs) is in one active outage."""
    jobs = signal_jobs(ci["jobs"], r.get("forge"))
    if not jobs or any(not j.get("outage") or _protected(j) for j in jobs):
        return None
    first = min(jobs, key=lambda j: j["sig"])
    key = outage_key(r.get("project") or "", first["sig"])
    if overridden(key, now):
        return None
    cls = first["outage"]["class"]
    return {"do": "ci_hold", "group": key, "class": cls, "sig": first["sig"],
            "why": f"CI {cls.replace('_', ' ')}: {first['outage']['branches']} branches fail with signature {first['sig']}"}


def gate(r, card, o=None, now=None):
    """Before dispatching a red ci_green row: an action instead of an agent (ci_hold / ci_retry / skip), or None."""
    nxt, ci = r.get("next") or {}, r.get("_ci")
    if nxt.get("step") != "ci_green" or nxt.get("owner") != "agent" or not ci:
        return None
    o, now = o or opts(), now or time.time()
    if any(_protected(j) for j in ci["jobs"]):
        return None  # a verified/audit stage is never bypassed: the agent (or the user) owns it
    ci = {**ci, "jobs": signal_jobs(ci["jobs"], r.get("forge"))}  # the retry, the hold and the cap look at jobs that failed on their own
    jobs = ci["jobs"]
    if any("sig" not in j for j in jobs):
        since = ci.get("deferred_since")
        if since and now - since < o["defer_mins"] * 60:
            until = min(since + o["defer_mins"] * 60, now + min(300, max(60, now - since)))
            return {"do": "skip", "why": "CI logs not classified yet (unavailable or fetch budget spent)", "recheck_at": until}
        return None
    if held := _held(r, ci, o, now):
        return held
    recovered = jobs[0].get("recovered_base") if jobs and r.get("_fs_generation") else None
    if recovered and all(j.get("recovered_base") == recovered for j in jobs):
        reasons = ["target recovered"] * len(jobs)
    elif any(j.get("target_pass") for j in jobs):
        return None
    else:
        reasons = [retryable(j, card.get("touched_files") if card else []) for j in jobs]
    if not jobs or not all(reasons):
        return None
    forge, project = r.get("forge") or "gitlab", r.get("project") or ""
    if not all(retry_cmd(forge, project, j) for j in jobs):
        return None  # cannot retry mechanically: let an agent look at it
    import ws_state  # noqa: PLC0415 - lazy, as in _sync_card
    rerun = ws_state.ci_reruns(card or {}, RETRY_SETTLE, now)
    left = [(j, why) for j, why in zip(jobs, reasons) if job_ref(j)[1] not in rerun]  # shown failed right after a re-run: lag
    jobs, reasons = [j for j, _ in left], [why for _, why in left]
    if not jobs:
        return {"do": "skip", "why": "CI just retried: the forge still shows the jobs it re-ran",
                "recheck_at": min(rerun.values()) + RETRY_SETTLE}
    keys = {job_ref(j)[1]: retry_key(ci["sha"], j) for j in jobs}
    receipts = ((card or {}).get("ci_receipts") or {})
    left = [(j, why) for j, why in left if not ((rec := receipts.get(jid := job_ref(j)[1]))
            and rec.get("key") == keys[jid] and rec.get("status") == "superseded")]
    if not left:
        return None
    # A sibling may be awaiting confirmation or have spent its allowance. Resume only known unsent writes.
    resume = [(j, why) for j, why in left if (rec := receipts.get(jid := job_ref(j)[1]))
              and rec.get("key") == keys[jid] and rec.get("status") in ("queued", "unsent")]
    if resume:
        # An uncharged group can include new shard IDs. A spent group can only finish its credited writes.
        fresh = {keys[jid] for j, _ in resume if receipts[jid := job_ref(j)[1]].get("credit") != keys[jid]}
        resume.extend((j, why) for j, why in left if keys[jid := job_ref(j)[1]] in fresh
                      and (receipts.get(jid) or {}).get("key") != keys[jid])
        left = resume
    jobs, reasons = [j for j, _ in left], [why for _, why in left]
    keys = {job_ref(j)[1]: retry_key(ci["sha"], j) for j in jobs}
    uncertain = [t["ts"] for jid, k in keys.items() if (t := receipts.get(jid)) and t["key"] == k
                 and t["status"] in ("reserved", "unknown")]
    if uncertain:
        until = max(uncertain) + RETRY_SETTLE
        return ({"do": "skip", "why": "waiting for the forge to confirm a CI retry", "recheck_at": until}
                if now < until else None)  # still unknown: an agent can investigate, never re-issue the same write
    if not ws_state.ci_budget_available(card or {}, ws_state.ci_retry_costs(card or {}, keys), o["retry_cap"]):
        return None  # retried already at this commit: an agent looks at it now
    slots = {job_ref(j)[1]: ws_state.ci_slot(j) for j in jobs}
    if ws_state.ci_replacements(receipts, keys, slots) is None:
        return None  # let an agent investigate indistinguishable replacements
    observed = {jid: rec.get("batch") for jid, rec in receipts.items()
                if rec.get("key") in keys.values() and rec.get("status") in ("queued", "unsent")}
    if forge == "github" and in_progress(r):
        return {"do": "skip", "why": "workflow still in progress; waiting before retrying failed jobs", "recheck_at": now + 180}
    return {"do": "ci_retry", **({"recovered_base": recovered} if recovered else {}), "sha": ci["sha"], "why": "; ".join(dict.fromkeys(reasons)), "observed": observed,
            "jobs": [{k: j.get(k) for k in ("name", "id", "url", "stage", "sig")} for j in jobs]}


def _load_decisions_cached():
    global _DECISIONS_CACHE
    f = _state() / "decisions.jsonl"
    try:
        st = f.stat()
    except OSError:
        return []
    key = (str(f), *diag.stat_key(f, st))
    with _CACHE_LOCK:
        if _DECISIONS_CACHE[0] == key:
            return _DECISIONS_CACHE[1]
    try:
        lines = f.read_text().splitlines()
    except OSError:
        return []
    parsed: list[dict] = []
    for line in lines:
        with contextlib.suppress(ValueError):
            d = json.loads(line)
            if isinstance(d, dict):
                parsed.append(d)
    with _CACHE_LOCK:
        _DECISIONS_CACHE = (key, parsed)
    return parsed


def _outage_choice(key, now):
    cut = (now or time.time()) - 86400
    for d in reversed(_load_decisions_cached()):
        if d.get("key") == key and (d.get("answered") or 0) >= cut:
            return None if d.get("answer_via") in ("auto", "deadline") else d.get("choice")
    return None


def _keep_holding(key, now):
    return _outage_choice(key, now) == 0


def recovered_rows(rows, groups):
    """A formerly failed commit went green. Only peers with that project's matching signature need a fresh scan."""
    if not groups:
        return
    led = load()
    for row in rows:
        project = row.get("project") or ""
        for job in (row.get("mr") or {}).get("failed_jobs") or []:
            hit = led["jobs"].get(f"{project}|{job_ref(job)[1]}")
            if not hit:
                continue
            key = outage_key(project, hit["sig"])
            if key not in groups:
                continue
            sig = led["sigs"].get(hit["sig"]) or {}
            target_recovered = sig.get("kind") != "infra" and bool((sig.get("target_passes") or {}).get(key))
            if target_recovered or not _keep_holding(key, None):
                yield row
                break


def overridden(key, now=None):
    """The user answered the outage ping with "Dispatch agents anyway" (in the last day)."""
    return _outage_choice(key, now) == 1


def outage_groups(rows, o=None, now=None):
    """{ping key: {class, sig, project, ws: [row ids], names}} for this tick's held rows."""
    groups: dict[str, dict] = {}
    o, now = o or opts(), now or time.time()
    for r in rows:
        nxt = r.get("next") or {}
        if nxt.get("step") == "ci_green" and nxt.get("owner") == "agent" and (ci := r.get("_ci")) and (h := _held(r, ci, o, now)):
            g = groups.setdefault(h["group"], {"class": h["class"], "sig": h["sig"], "project": r.get("project"), "ws": [], "names": []})
            g["ws"].append(r["id"])
            g["names"].append(r["name"])
    return groups


def ping_text(g):
    what = "an infrastructure outage" if g["class"] == "infra_outage" else f"a broken base branch in {g['project']}"
    return (f"CI in {g['project']} looks like {what}: {len(g['ws'])} workspace(s) fail with the same signature "
            f"({g['sig']}): {', '.join(g['names'][:8])}. Greenlight is holding their Fix CI agents instead of sending "
            f"one to each.\nOptions: {' | '.join(OUTAGE_OPTIONS)}")


# ---- CLI


def _summary(led, now=None):
    now = now or time.time()
    kinds: dict[str, int] = {}
    for s in led["sigs"].values():
        kinds[s.get("kind") or "unknown"] = kinds.get(s.get("kind") or "unknown", 0) + 1
    o = opts()
    active = [out | {"project": p, "line": s.get("line"), "tests": s.get("tests")}
              for sig, s in led["sigs"].items() for p in sorted({x["p"] for x in s.get("seen", [])})
              if (out := outage(led, p, sig, o, now))]
    return {"signatures": len(led["sigs"]), "by_kind": kinds, "verified_flakes": sum(bool(s.get("verified")) for s in led["sigs"].values()),
            "pending": len(led["pending"]), "cached_jobs": len(led["jobs"]), "outages": active, "opts": o}


def _flakes(led):
    return [{"sig": k, "job": s.get("job"), "tests": s.get("tests"), "paths": s.get("paths"), "line": s.get("line"),
             "seen": len(s.get("seen", [])), "passed": len(s.get("passed", []))}
            for k, s in sorted(led["sigs"].items(), key=lambda kv: -kv[1].get("last", 0)) if s.get("verified")]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ci_intel.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("summary", "flakes"):
        sub.add_parser(name).add_argument("--json", action="store_true")
    c = sub.add_parser("classify")
    c.add_argument("file", nargs="?")
    c.add_argument("--job", default="job")
    a = ap.parse_args(argv)
    if a.cmd == "classify":
        if a.file:
            with open(a.file, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        else:
            text = sys.stdin.read()
        print(json.dumps(classify(a.job, text), indent=1))
        return 0
    led = load()
    out = _summary(led) if a.cmd == "summary" else _flakes(led)
    if getattr(a, "json", False) or a.cmd == "summary":
        print(json.dumps(out, indent=1))
    else:
        for f in out:
            print(f"{f['sig']}  {f['job']}  {', '.join(f['tests'] or []) or f['line']}  (seen {f['seen']}, passed {f['passed']})")
        if not out:
            print("no verified flakes")
    return 0


if __name__ == "__main__":
    diag.install("ci_intel")
    sys.exit(main())
