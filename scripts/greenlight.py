#!/usr/bin/env python3
"""greenlight: work out the next lifecycle step, and who it's waiting on, for every Worktrunk workspace.

    greenlight.py scan [--json] [--fresh] [--workspace <path|id|name>]
                                  facts + next step per workspace; snapshot saved to ~/.greenlight/last.json. Each row also
                                  carries `life`: its lifecycle stage and sub-stage, who holds it, and the suggested move (lifestage.py).
                                  Full scans are single-flight: one queued behind another reuses its result (--fresh never does).
                                  --workspace scans just that workspace (`.` = this one) and merges its row into last.json: use
                                  it before a push. Unchanged MRs reuse cached details (mr_cache.json, by updated_at, with a TTL)
    greenlight.py --help          this text
    greenlight.py report [--workspace <path|id|name>]
                                  scan (or rescan just that workspace), then write ~/.greenlight/report.html (needs-you first)
    greenlight.py precheck        automation gate: exit 0 when something is actionable (or cleanup.py has a workspace
                                  to delete), 1 when nothing is, 2 when the scan itself failed (its cause on stdout)
    greenlight.py note <ws> <text>  append a dated line to ~/.greenlight/history/<ws>.md
    greenlight.py history <ws>      print that workspace's history
    greenlight.py ping [--key <ws>|@k] [--kind <kind>] [--ws <ws>]... [--proactive] <text>  question for the Greenlight menubar app
                                       (outbox.jsonl); --ws names a workspace it's about (its hex is lifted until answered);
                                       --kind names the sort of question for the decision record (decisions.py). A known kind gets
                                       autonomy.py's proposal: preselected in the app, or (opted-in, sure, inert) answered for
                                       you: it prints `auto: <option>`. --proactive (or kind check-in/watch): sent only when
                                       autonomy.py's anti-slop gate passes, else it prints `held: ...` and sends nothing
    greenlight.py resolve <key> <why>       close that question in the app
    greenlight.py import [detect|preview|apply] [--from orca|t3|cmux|herdr|folder] [--path DIR]  another ADE's repos and
                                 goals into the native engine, read-only on its side (importers.py; preview changes nothing)
    greenlight.py repos [list|add <path>...|rm <path|name>...]  the native engine's repos (repos.json): every worktree of each is a workspace
    greenlight.py ade <orca-shaped args>    a compatibility JSON call answered by the native backend (ade.py);
                                            Worktrunk creates and removes the worktrees

Read-only: it never changes anything. The greenlight skill acts on `next.cmd` / `next.owner`.
Deleting finished workspaces is cleanup.py's job (next to this file); creating workspaces for MRs
that have none is adopt.py's.

Stdlib only. Needs `glab` (gitlab.com repos) and `gh` (github.com repos) authenticated. A GitHub PR is
normalised into the GitLab MR shape (gh_pr), so the lifecycle steps, report and dashboard treat both alike. ORCA_ENVIRONMENT=<name> targets a paired runtime
(handy from a laptop; git upstream lookups are skipped when worktree paths aren't local).

State and config live in $GREENLIGHT_HOME (default ~/.greenlight). config.json there overrides DEFAULTS below.
"""

import fcntl
import functools
import json
import contextlib
import hashlib
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import uuid
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bins  # noqa: E402
import ade  # noqa: E402
import ade_common  # noqa: E402
import diag  # noqa: E402

_LAZY_MODS = frozenset({"decide", "autonomy", "decisions", "lifestage", "trust", "stacks", "campaigns"})


def _mod(name):
    """A sibling module, imported on first use and kept in globals() (an already-bound name is used as is)."""
    if name in globals():
        return globals()[name]
    mod = __import__(name)
    globals()[name] = mod
    return mod


def _me():
    """Lazily resolve ME (avoiding import-time forge subprocesses) while respecting greenlight.ME overrides."""
    if "ME" in globals():
        return globals()["ME"]
    val = os.environ.get("GREENLIGHT_ME") or CONFIG["me"] or whoami()
    globals()["ME"] = val
    return val


def __getattr__(name):
    if name == "ME":
        return _me()
    if name in _LAZY_MODS:
        return _mod(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # the skill dir: lifecycles/, prompts/, examples/, memory/
STATE = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
# Only what differs between users. config.json's keys replace these whole (no deep merge).
DEFAULT_AGENTS = ("claude", "codex", "agy")
DEFAULTS = {
    "me": None,                       # your GitLab/GitHub username; None = ask glab (else gh) once, cached in me.json
    "review_bot": None,               # a bot the `review_bot` step assigns as assignee + reviewer; None skips the step
    "agents": list(DEFAULT_AGENTS),  # dispatch order: on a usage limit greenlight moves to the next one (claude|codex|opencode|pi|gemini|agy)
    "bins": {},                       # CLI paths when they're off the PATH greenlight runs with, e.g. {"wt": "~/tools/wt"}; see bins.py
                                      # (an agent's harnesses.<h>.bin wins over bins.<h>)
    "harnesses": {},                  # per agent: {"bypass": true} for full access, {"bin": path}, {"model": id} its default model; see harness.py
    "model_fallbacks": {},            # per slot (chat/page/suggest/auto/decide/dispatch/bughunt/review) or per harness; see harness.py
    "llm_harness": "claude",          # runs the dashboard's own LLM calls (design, suggestions)
    "merge_method": "merge",          # merge | squash | rebase
    "auto_ready": False,              # automatically mark draft MRs/PRs ready when CI & conflicts are green; False asks you first
    "auto_merge": False,              # automatically merge approved MRs/PRs; False asks you first (repo `automerge`/`auto_merge` opts in)
    "auto_stack": False,              # a stacked MR whose parent merged: greenlight retargets it and dispatches its rebase (stacks.py);
                                      # False asks you first. A lifecycle's `auto_stack` / `auto_stack=false` option wins for its repo
    "require_human_approval": True,   # without automerge a human signs off: a reviewer where the forge requires approvals, else you ("merge it?");
                                      # False: a mergeable MR with no other human's approval merges anyway
    "adopt": {"cap": 10, "roles": ["author", "reviewer"]},  # adopt.py: creates per run, which of your MRs get a workspace
    "intake": None,                   # intake.py: tagged tracker issues -> workspaces; off unless {"enabled": true, "sources": [...]}
    "blocking": None,                 # blocking.py roster ({repos, people, teams, lead}); None turns it off
    "suggest_rules": [],              # extra rules for the dashboard's suggested prompts
    "name": "greenlight",                  # what the dashboard's LLM prompts call it
    "scan_fresh_secs": 0,             # also reuse a full scan that finished this recently without queuing behind it (0 = only a queued caller reuses)
    "mr_cache_ttl": 600,              # seconds an unchanged MR's cached details (discussions, approvals, jobs) are reused; 0 = off
    "mr_cache_full_every": 6,         # every Nth full scan refetches every MR anyway (approvals/CI that don't bump updated_at)
    "forge_concurrency": 8,           # max concurrent glab/gh calls across all processes on this host; 0 = unlimited
    "forges": {},                     # self-hosted forge host map, e.g. {"gitlab.corp.com": "gitlab", "github.corp.com": "github"}
    "delivery": {},                   # per ping kind: "banner" | "desk" | "board" (overrides autonomy.DELIVERY_DEFAULTS)
}


def config():
    p = STATE / "config.json"
    try:
        raw = json.loads(p.read_text())
    except FileNotFoundError:
        return dict(DEFAULTS)
    except (OSError, json.JSONDecodeError) as e:
        print(f"greenlight: invalid {p}: {e}", file=sys.stderr)
        return dict(DEFAULTS)
    if not isinstance(raw, dict):
        print(f"greenlight: invalid {p}: expected a JSON object", file=sys.stderr)
        return dict(DEFAULTS)
    return {**DEFAULTS, **raw}


CONFIG = config()
BOT = CONFIG["review_bot"]
NOW_MS = time.time() * 1000
DEAD_RE, LIMIT_RE = ade_common.DEAD_RE, ade_common.LIMIT_RE  # an agent logged out / out of usage, in any harness's words
# Instructions I add to a goal. A word joined to its neighbour by - or _ ("security-hold") is part of a name, not an instruction.
KEEP_DRAFT_RE = re.compile(r"(?<![\w-])(stay|keep|remain)s? (?:a |as )?draft(?![\w-])", re.I)
HOLD_RE = re.compile(r"(?<![\w-])(?:hold|do ?n[o'’]t merge)(?![\w-])", re.I)
AUTOMATION_RE = re.compile(r"\(automation\)", re.I)  # free-form goal driven by an Orca automation: don't dispatch
REVISIT_RE = re.compile(r"revisit (\d{4}-\d\d-\d\d)", re.I)  # "(revisit 2026-11-06)" parks it until then
AFTER_RE = re.compile(r"\(after [#!](\d+)\)|\bafter [#!](\d+) (?:merges|lands|is merged)\b|\bland [#!](\d+) first\b", re.I)  # a dependency the user decided
PARKED_RE = re.compile(r"\(parked\)", re.I)  # parked with no end date, and hidden from the dashboard and report
# "pause until !12 merges": parked while that MR is open, back when it merges or closes. Not "hold": that is a merge
# hold (HOLD_RE). Between the verb and "until" only words for the whole work ("pause this", "park all work"): a part of
# it ("leave the docs until …", "a pause button until …") is a step of the goal, not a pause of the workspace.
_PAUSE_HEAD = (r"\b(?:pause[ds]?|park(?:ed|s)?|leave|set (?:this |it |the work )?aside|(?:do not|don['’]t) work on (?:this|it|the work))"
               r"(?:\s+(?:this|it|all|the|work|everything|here|for now))*\s+until\b")
PAUSE_ON_MR_RE = re.compile(_PAUSE_HEAD + r"(?:(?!\.\s)[^;\n])*?(?:[!#]|merge_requests/|pull/)(\d+)\b(?:(?!\.\s)[^;\n])*?\b(?:merg|land)", re.I)
# The same pause with nothing else in it ("pause until !12 merges.", "… until https://…/pull/12 is merged"): only this much
# is cut out of a goal once !12 is in (without_pause). Anything between ("until QA signs off and !12 merges", "until !12
# is reviewed, then don't merge") is another instruction, kept.
PLAIN_PAUSE_RE = re.compile(f"({_PAUSE_HEAD})" + r"\s+(?:(?:the\s+)?(?:PR|MR|pull request|merge request)\s+)?(?:[!#]|\S*?(?:merge_requests|pull)/)(\d+)"
                            r"""\s+(?:(?:is|has|has been|gets|got|was)\s+)?(?:merge[ds]?|land(?:s|ed)?)\b(?:([ \t]+and\b)|[.!]?)(?=\s|$|[,;:)\]}"'”’`])""", re.I)
# The same instructions in my own words, asked of System One (decide.py). A model can only add to what the patterns
# above find, never take a hold or a draft away; the bar is low for the safe direction (hold, stay draft), high for
# parking (it hides the workspace) and for a date.
INTENTS = {
    "is_held": ("Does the goal tell the bot to hold off merging this PR/MR: hold, don't merge, wait for something "
                "or someone before merging, or ask first?", 0.6),
    "stay_draft": ("Does the goal say to keep the PR/MR as a draft, not mark it ready for review?", 0.6),
    "is_parked": ("Does the goal say to park this work: set it aside, pause it, put it on ice, don't work on it for now?", 0.85),
    "revisit": ("Does the goal say to leave this work alone until a particular later date?", 0.7),
}
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
ISSUE_GOAL_RE = re.compile(r"^Merge MR for #(\d+)")  # issue-linked goal: resolves to the MR/PR that closes issue N
GOAL_MET_RE = re.compile(r"^Goal met:", re.I)  # an agent found a free-form goal already true: nothing to ship, retire it
PLAN_RE = re.compile(r"^Plan:")  # planning-only workspace goal: never driven automatically by greenlight
# Old /workspaces status lines ("Rebase !42 — dispatched 2026-01-13") aren't goals.
STATUS_LINE_RE = re.compile(r"dispatched \d{4}-\d\d-\d\d")
TRANSIENT_RE = re.compile(r"\b50[0234]\b|bad gateway|service unavailable|gateway time-?out|timed? ?out|"
                          r"connection (?:reset|refused)|unexpected EOF|TLS handshake", re.I)
# A forge said "slow down": the request wasn't processed, so even a write is safe to send again after a wait.
# Specific phrases only (plus a parsed 429 status, see is_rate_limited): glab/gh echo the URL, so a bare "429" or
# "rate.?limit" would match MR !429 or a repo named rate-limiter and resend a write.
RATE_LIMIT_RE = re.compile(r"too many requests|rate limit (?:exceeded|reached)|exceeded (?:a|the|your) (?:secondary )?rate limit|"
                           r"secondary rate limit|API rate limit|requested too many times|(?:^|\s):\s*429\b", re.I)
# A URL up to (not including) the ": " go-gitlab puts before the status: `POST https://…/merge: 429 {message: …}`
URL_RE = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://\S+?(?=:?(?:\s|$))", re.I)
# Quoted repo/branch names ('acme/x', "fix-429": no spaces, so contractions and quoted messages stay) and !N / #N refs
FORGE_NAME_RE = re.compile(r"(?<![A-Za-z])'[^'\s]*'|\"[^\"\s]*\"|[!#]\d+\b")
# gh offline, and Go's dropped connection on the RAW stderr (`Get "https://…": EOF`, `Post https://…: read tcp …: EOF`):
# a method and a URL before the EOF, so "could not prompt: EOF" or a config parser's EOF stay local failures
REPO_PATH_RE = re.compile(r"(?<![\w.-])[\w.-]+(?:/[\w.-]+)+")  # owner/repo (and group/sub/repo) paths
SCRUB_MAX_CHARS = 16384  # cap forge stderr inspected by scrub()/forge_class() so oversized error bodies stay bounded
OFFLINE_RE = re.compile(r"error connecting to|check your internet connection|"
                        r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD)\s+\"?https?://\S+?\"?:\s.*\bEOF\s*$", re.I | re.M)
STATUS_CLASS = {401: "auth", 404: "not_found", 429: "rate_limit", 500: "transient", 502: "transient", 503: "transient",
                504: "transient"}
RETRY_AFTER_RE = re.compile(r"retry.?after\W{0,3}(\d{1,4})", re.I)  # "Retry-After: 12" when the tool prints headers
HTTP_STATUS_RE = re.compile(
    r"\bHTTP(?:/[\d.]+)?\s+([45]\d\d)\b|\bstatus(?:\s+code)?[:\s]+([45]\d\d)\b|"
    r"\b([45]\d\d)\s+(?:Too Many Requests|Bad Gateway|Service Unavailable|Gateway Time-?out|"
    r"Unauthori[sz]ed|Forbidden|Not Found|Conflict|Internal Server Error|Method Not Allowed|Gone|Bad Request|"
    r"Unprocessable Entity|Request Time-?out)\b|"
    r":\s*([45]\d\d)\s*\{", re.I,  # go-gitlab: `POST <url>: 405 {message: …}`, `glab: 520 {message: …}`
)
FORGE_TOOLS = frozenset({"glab", "gh"})
RATE_LIMIT_TRIES = 6  # tries for a rate-limited forge call, whatever the caller asked for
RATE_LIMIT_MAX_WAIT = 30.0  # one wait's cap, Retry-After included
RATE_LIMIT_BUDGET = 120.0  # all rate-limit waits in one process (summed across threads): a precheck under auto.py's 300 s timeout must not sleep it out
PRECHECK_FLIGHT_WAIT = 150.0  # a precheck queued behind a scan, so its wait plus its own scan usually fit auto.py's 300 s
#                               kill (forge slots starved by other processes can still add up to ~2 min)
_backoff = {"spent": 0.0}
_backoff_lock = threading.Lock()
# Order matters in the report: who needs to act, most urgent first.
OWNERS = ["me", "greenlight", "agent", "working", "ci", "reviewers", "author", "dependency", "local", "parked", "done"]


def run(cmd, timeout=120, tries=1, cwd=None, pass_fds=()):
    # tries > 1: retry timeouts and transient failures (GitLab blips) with short backoff; a forge's 429 is always retried
    sub = cmd[1] if len(cmd) > 1 and re.fullmatch(r"[a-z][a-z-]{0,20}", cmd[1]) else None  # "api", "mr": never an argument
    with diag.span("cmd", tool=Path(cmd[0]).name, sub=sub) as d:
        return _run(cmd, timeout, tries, d, cwd=cwd, pass_fds=pass_fds)


def _cmd_error(msg, tool="", msg_class=None, rc=None, err=""):
    """RuntimeError carrying the tool name and stderr class so callers never re-parse argv (keeps type name RuntimeError).
    `_gl_err` is the tool's own stderr (no argv), `_gl_rc` its exit code."""
    exc = RuntimeError(msg)
    exc._gl_tool = tool  # type: ignore[attr-defined]
    exc._gl_class = msg_class  # type: ignore[attr-defined]
    exc._gl_rc = rc  # type: ignore[attr-defined]
    exc._gl_err = err  # type: ignore[attr-defined]
    return exc


def retry_wait(i, err="", rate_limited=False):
    """Seconds before try i+2: exponential with jitter; a rate limit waits longer, honouring Retry-After, capped."""
    if not rate_limited:
        return 2 * 2 ** i + random.uniform(0, 0.5)
    m = RETRY_AFTER_RE.search(err or "")
    base = float(m[1]) if m else 5.0 * 2 ** i
    return min(RATE_LIMIT_MAX_WAIT, base + random.uniform(0, min(5.0, base / 2 + 1)))


def _spend_backoff(secs):
    """Take secs from this process's rate-limit budget; False when it's spent (the call fails instead of sleeping)."""
    with _backoff_lock:
        if _backoff["spent"] + secs > RATE_LIMIT_BUDGET:
            return False
        _backoff["spent"] += secs
        return True


def scrub(err):
    """stderr without the names a forge CLI echoes (URLs, quoted repos and branches, !N / #N): a repo called
    login-service or MR !429 mustn't decide a failure's class or whether it's retried."""
    return FORGE_NAME_RE.sub(" ", URL_RE.sub(" ", (err or "")[:SCRUB_MAX_CHARS]))


def is_rate_limited(err):
    """A forge's own "slow down" (HTTP 429 or its rate-limit wording), judged on scrub(stderr)."""
    bare = scrub(err)
    return _http_status(bare) == 429 or bool(RATE_LIMIT_RE.search(bare))


def forge_class(err):
    """A failure's class from scrub(stderr): its HTTP status when it prints one, else its wording (diag's classes,
    except that only is_rate_limited() says rate_limit: a repo called rate-limiter mustn't)."""
    raw = (err or "")[:SCRUB_MAX_CHARS]
    bare = scrub(raw)
    code = _http_status(bare)
    if code in STATUS_CLASS:
        return STATUS_CLASS[code]
    if code and code >= 500:  # 501, 505, Cloudflare's 520-524: the forge's front end, not the request
        return "transient"
    if code == 408:
        return "timeout"
    if code and 400 <= code < 500 and code != 403:  # 400, 405, 410, 422...: the forge answered and said no (403: auth or rate)
        # an OAuth 400 ({"error":"invalid_grant"}: quoted, so judged with only URLs removed) is the login failing
        return "auth" if re.search(r"invalid_grant|invalid_token|bad credentials", URL_RE.sub(" ", raw), re.I) \
            else "rejected"
    if re.search(r"could not resolve to an? ", bare, re.I):  # gh GraphQL: the repo/PR doesn't exist (not DNS)
        return "not_found"
    words = REPO_PATH_RE.sub(" ", bare)  # unquoted names too (acme/token-svc): only the message's own words count
    if OFFLINE_RE.search(raw) or re.search(r"\bGOAWAY\b|stream error: stream ID", words):  # gh offline; Go's HTTP/2 resets
        return "network"
    if is_rate_limited(raw):
        return "rate_limit"
    return next((c for c, r in diag.CLASS_RES if c != "rate_limit" and r.search(words)), "other")


def _http_status(err):
    """Extract a 4xx/5xx HTTP status integer from tool stderr for diag spans, or None."""
    m = HTTP_STATUS_RE.search(err or "")
    return int(next(g for g in m.groups() if g)) if m else None


def _try_slot(slot_dir, cap):
    """Acquire one of `cap` flock'd slot files without blocking; -> locked fd or None."""
    start = random.randrange(cap)
    for off in range(cap):
        fd = os.open(slot_dir / f"slot-{(start + off) % cap}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            os.close(fd)
        except BaseException:
            os.close(fd)
            raise
    return None


class SlotBusy(RuntimeError):
    """forge_slot waited out its timeout: the command never ran."""


@contextlib.contextmanager
def forge_slot(tool, wait=60.0):
    """Cross-process concurrency cap for glab/gh: at most `forge_concurrency` live forge calls at once across all
    processes. Released before any retry sleep so backoff never occupies a slot."""
    cap = int(CONFIG.get("forge_concurrency", 8) or 0) if tool in FORGE_TOOLS else 0
    if cap <= 0:
        yield
        return
    try:
        _ensure_state_dir()
        slot_dir = STATE / "forge_slots"
        slot_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield
        return
    t0, fd = time.monotonic(), None
    while fd is None:
        try:
            fd = _try_slot(slot_dir, cap)
        except OSError:
            break  # the slot files themselves are broken: run unthrottled rather than not at all
        if fd is not None:
            _slots["starved"] = False
        elif time.monotonic() - t0 > wait:
            raise SlotBusy(f"{tool}: all {cap} forge slots busy for {wait:.0f}s")  # nothing was sent: safe to retry
        else:
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


SLOT_BUSY_TRIES = 2  # a call that found every forge slot busy this many times fails (class busy): local contention, not a 429
_slots = {"starved": False}  # while calls in this process starve, later ones try once, briefly (waits mustn't stack per
#                              project); the first call that gets a slot clears it


def _run(cmd, timeout, tries, d, cwd=None, pass_fds=()):
    """One command with retries. `tries` bounds timeouts and transient failures (a write passes 1: never resent once it
    may have landed). A forge's 429 means nothing was processed, so it gets its own RATE_LIMIT_TRIES and never widens
    the caller's limit; every forge slot busy (nothing sent either) gets SLOT_BUSY_TRIES, with no extra sleep."""
    tool = Path(cmd[0]).name
    fails = limited = busy = 0
    starved = _slots["starved"]
    slot_wait = min(float(timeout or 60), 5.0 if starved else 60.0)
    while True:
        d["tries"] = fails + limited + busy + 1
        d.pop("rc", None), d.pop("msg_class", None), d.pop("http_status", None)  # an earlier try's failure isn't this one's
        try:
            with forge_slot(tool, wait=slot_wait):
                p = subprocess.run(bins.argv(cmd), capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=timeout, cwd=cwd, pass_fds=tuple(pass_fds or ()))
        except SlotBusy as e:
            busy += 1
            d["slot_busy"] = busy
            if busy >= (1 if starved else SLOT_BUSY_TRIES):
                _slots["starved"] = True
                d["msg_class"] = "busy"
                raise _cmd_error(f"{' '.join(cmd)}: {e}", tool=tool, msg_class="busy") from None
            continue  # it already waited slot_wait
        except subprocess.TimeoutExpired as e:
            fails += 1
            if fails >= max(1, tries):
                e._gl_tool = tool  # type: ignore[attr-defined]
                raise
            time.sleep(retry_wait(fails - 1))
            continue
        except OSError as e:  # glab/gh not on PATH is "missing", never the forge's "not_found" (a gone repo)
            gone_cwd = cwd is not None and not os.path.isdir(cwd)  # a deleted cwd isn't a missing CLI (nor its path's words)
            cls = "other" if gone_cwd else "missing" if tool in FORGE_TOOLS and isinstance(e, FileNotFoundError) \
                else diag.classify(e)
            d.update(msg_class=cls)
            raise _cmd_error(f"{cmd[0]}: {e.strerror or type(e).__name__}", tool=tool, msg_class=cls) from None
        if p.returncode == 0:
            return p.stdout
        err, cls = _failed_try(p, d)
        failure = _cmd_error(f"{' '.join(cmd)}: {err[:2000]}", tool=tool, msg_class=cls,  # orca's JSON error puts its cause last
                             rc=p.returncode, err=err[:2000])
        if tool in FORGE_TOOLS and is_rate_limited(err):
            limited += 1
            d["rate_limited_tries"] = limited
            wait = retry_wait(limited - 1, err, True)
            if limited >= RATE_LIMIT_TRIES or not _spend_backoff(wait):
                d["backoff_spent"] = limited < RATE_LIMIT_TRIES or None
                d["msg_class"] = failure._gl_class = "rate_limit"  # type: ignore[attr-defined]
                raise failure
        else:
            fails += 1
            if fails >= max(1, tries) or not (TRANSIENT_RE.search(scrub(err)) or
                                              tool in FORGE_TOOLS and cls in ("transient", "timeout", "network")):
                raise failure
            wait = retry_wait(fails - 1)
        time.sleep(wait)


def _failed_try(p, d):
    """A nonzero exit's stderr and its class (judged without URLs), noted on the span. -> (err, class)"""
    err = (p.stderr or p.stdout).strip()
    cls = forge_class(err)  # a repo named login-service or MR !429 isn't auth or a rate limit
    d.update(rc=p.returncode, msg_class=cls)  # the class of stderr, not the message (it has argv)
    if (code := _http_status(err)) is not None:
        d["http_status"] = code
    return err, cls


def _ensure_state_dir():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(STATE, 0o700)


def whoami():
    """Your forge username: me.json, else glab's user, else gh's (cached). "" when neither answers."""
    f = STATE / "me.json"
    try:
        return json.loads(f.read_text())["me"]
    except (OSError, ValueError, KeyError):
        pass
    bins.ensure_path()  # ssh/launchd/systemd PATHs lack ~/.local/bin's glab/gh
    for cmd, key in ((["glab", "api", "user"], "username"), (["gh", "api", "user"], "login")):
        try:
            me = json.loads(run(cmd, timeout=20))[key]
        except Exception:  # noqa: BLE001 - not installed or not logged in: try the next
            continue
        _ensure_state_dir()
        from _gl import state_io  # noqa: PLC0415
        state_io.write_json_atomic(f, {"me": me})
        return me
    return ""


def orca(*args, timeout=120):
    """An Orca-shaped compatibility call answered by Greenlight's native backend."""
    return ade.call(*args)


def primary_agent(agents):
    """The live session to show for a workspace. A completed review may be newer than its still-running parent. An
    agent outside Greenlight (external.py) shows only when none of its own is active there. Among idle ones, the newest
    session (the last dispatch), not the last redraw: an old session's status line repaints too, and its stale question
    or screen must not stand for the worktree."""
    def _key(a):
        active = a.get("state") in ("working", "waiting")
        # Active panes tie-break on stable runStartedAt rather than updatedAt (window_activity redraws ping-pong).
        ts = (a.get("runStartedAt") if active else a.get("createdAt")) or a.get("updatedAt") or a.get("stateStartedAt") or 0
        return (active, not a.get("external"), ts, str(a.get("handle") or ""))
    return max(agents or [{}], key=_key)


def _branch_name(w):
    return (w.get("branch") or "").removeprefix("refs/heads/")


def _repo_default_branch(path):
    if not path or not os.path.isdir(path):
        return ""
    head = ade_common.git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return head.split("/", 1)[1] if "/" in head else ""


def base_branches(wts):
    """{repoId: branch} of each repo's base branch (origin/HEAD when readable locally, else the main checkout's branch):
    a second worktree on that branch is a copy of the base, not a workspace."""
    mains = [(w.get("repoId"), w) for w in wts if w.get("repoId") and w.get("isMainWorktree")]
    if len(mains) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(mains))) as ex:
            defaults = list(ex.map(lambda item: _repo_default_branch(item[1].get("path")), mains))
    else:
        defaults = [_repo_default_branch(w.get("path")) for _, w in mains]
    out = {}
    for (rid, w), d in zip(mains, defaults):
        br = d or _branch_name(w)
        if br:
            out[rid] = br
    return out


def on_base(w, bases):
    """A non-main worktree checked out on its repo's base branch (a Claude subagent's checkout of main, say): no MR can come
    from it and there's nothing to rebase, so it gets no lifecycle."""
    rid, br = w.get("repoId"), _branch_name(w)
    return not w.get("isMainWorktree") and bool(rid) and bool(br) and bases.get(rid) == br


ORCA_AGENTS = {"agy": "antigravity"}  # greenlight's harness names that Orca knows by another id
FROM_ORCA_AGENTS = {v: k for k, v in ORCA_AGENTS.items()}


_KNOWN_AGENTS = ("claude", "codex", "agy", "opencode", "pi", "gemini")


def canonical_agent(name):
    """Normalize ADE-specific agent ids (e.g. Orca's 'antigravity') to greenlight's harness name."""
    if not isinstance(name, str):
        return name
    low = name.strip().lower()
    return FROM_ORCA_AGENTS.get(low, low if low in _KNOWN_AGENTS else name)


def orca_agent(args):
    """`--agent <name>` as Orca knows it, plus that agent's `harnesses.<name>.model` unless a --model was given."""
    args = list(args)
    if "--agent" not in args[:-1]:
        return args
    i = args.index("--agent") + 1
    name = canonical_agent(args[i])
    args[i] = ORCA_AGENTS.get(name, name)
    model = ((CONFIG.get("harnesses") or {}).get(name) or {}).get("model")
    return args + ["--model", model] if model and "--model" not in args else args


def orca_cli(*args, timeout=120):
    """The Orca CLI itself, whatever GREENLIGHT_ADE is (dash.py trees asks every ADE)."""
    args = orca_agent(args)
    # Bare `orca` on Linux outside an Orca terminal is the GNOME screen reader.
    shim = Path.home() / ".config/orca/linux-orca-cli-shim/orca"  # ssh / cron shells have no orca-ide on PATH
    exe = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca-ide") or (shim.exists() and str(shim)) or "orca"
    env = ["--environment", os.environ["ORCA_ENVIRONMENT"]] if os.environ.get("ORCA_ENVIRONMENT") else []
    out = json.loads(run([exe, *args, *env, "--json"], timeout=timeout))
    if not out.get("ok"):
        err = str(out.get("error") or "")
        raise _cmd_error(f"orca {' '.join(args)}: {err}", tool="orca", msg_class=diag.classify(err))
    return out["result"]


# A request that only asks (status, research, billing lookups, inspections) is answered where it's asked, never
# by a new workspace; a workspace is for a change. GREENLIGHT_REQUEST is the user's message (chat.py) or the
# automation's prompt (auto.py); `ade worktree create` refuses while it's read-only. Wrongly refusing a change is
# the worse mistake, so only plain questions and lookups count: every clause has to open with one ("Who's on call?
# Page them." asks for a change), and anything else (a request, unclear) is a change.
LOOKUP = (r"how|what|whats|which|who|whose|when|where|why|is|are|was|were|did|has|does|status|check|look up|lookup|"
          r"tell me|list|summari[sz]e|explain|compare|research|investigate|inspect")
ASKS_RE = re.compile(rf"^\W*(?:(?:can|could|would|will) (?:you|we) |please )?(?:please )?({LOOKUP})\b", re.I)
CLAUSE_RE = re.compile(r"[?.;:,\n]+|!(?=\s|$)|\b(?:(?:and )?then|otherwise|if so|if not|but)\b", re.I)  # clauses, not "and"
COURTESY_RE = re.compile(r"\W*(please|thanks?|thank you)?\W*", re.I)  # "…, please?" is no clause
CHANGES = (r"fix|change|add|implement|update|delete|remove|create|make|write|rename|merge|deploy|ship|set ?up|set|"
           r"refactor|build|rebase|push|commit|edit|install|configure|enable|disable|cancel|send|post|reply|respond|"
           r"comment|open (?:a|an|the|it|up|new)|close|move|bump|upgrade|downgrade|migrate|patch|revert|label|assign|approve|review|restart|"
           r"kill|stop|start|run|launch|dispatch|retry|re-?run|draft|publish|resolve|address|tag|release|save|record|steward|"
           r"archive|clean|turn (on|off)|hold|park|rotate|revoke|pay|buy|order|schedule|book|undo|apply|land|split|"
           r"squash|rewrite|document|test|grant|give|invite|share|allow|deny|block|unblock|take over|pick up|handle|"
           r"spin up|try|continue|proceed|finish|resume|do|go ahead|keep|use|switch|replace|reset|clear|mark|ping|"
           r"notify|e-?mail|message|get|port|hook|wire|file|sort|triage|translate|retrigger|kick off|page|auto-?merge|"
           r"what about|how about|what if|why not|check off|tick off|list (?:it|us|our \w+|my \w+) on|let|put|renew|roll|nudge|"
           r"reassign|cherry-pick|sign[ -]?off|check in|check out|generate|is it possible to|in(?:to)? (?:a|the|our|my|its|this) (?:[\w-]+ )?(?:docs?|readme|wiki|changelog|description|report|notes?)|"
           r"workspace|worktree|agent")  # never complete: a missed verb is why --change exists
CHANGE_RE = re.compile(rf"\b({CHANGES})\b", re.I)  # base forms only: "is !42 merged?" asks about a state
DET = r"the|a|an|it|its|them|this|that|these|those|my|our|your|their|his|her|me|us|him|all|every"
AND_DO_RE = re.compile(rf"\band (?:then )?(?!(?:{DET})\b)(\w+) (?:(?:{DET})\b|(?-i:[A-Z])|[\s$€£]|(?:prs?|mrs?|issues?|tickets?)\b)", re.I)  # "and refund the customer / Alice / !42"
NAME_RE = re.compile(r"(?!\d+[.)]\s)[\w.!#/-]*\d[\w.!#/-]*|\w+(?:-\w+){2,}")  # names, not verbs: "fix-001", "gpt-live-24h-cost" (but "re-run" runs)
ANSWER, ASKED = "\n(answer) ", "\n(asked) "  # chat.py: request, (asked) the chat's question, (answer) the user's answer, …
OFFER_VERB = rf"\b(?!(?:use|do|get|keep|try|set(?! ?up))\b)({CHANGES})\b"  # not "should I use prod?"
S = r"(?:[^.?!\n]|[.!](?=\S))"  # within one sentence ("greenlight.py" doesn't end it)
OFFER_RE = re.compile(  # the chat's question offered a change, not an answer that mentions one ("since the deploy")
    rf"\b(?:i|me|we|us)\b{S}*?{OFFER_VERB}{S}*\?|\bwant (?:a|an|me to|us to|it|this|that|one)\b{S}*\?"  # "can I add a meter?"
    rf"|\b(?:i can|i could|i'll|i will|let me|happy to)\s+(?:\S+\s+){{0,2}}?{OFFER_VERB}"  # "I can add a meter."
    rf"|^[ \t]*(?:[-*•]|\d+[.)])\s+(?:\*\*|__)?{OFFER_VERB}"  # "1. **Add a cost meter**: $2/mo", not a breakdown row:
    rf"(?!(?:[ \t]+(?!(?:{DET})\b)\w+)?(?:\*\*|__)?[ \t]*:)(?!(?:[ \t]+(?!(?:{DET})\b)\w+){{0,2}}(?:\*\*|__)?[ \t]*[$€£])"  # "- Agent runs: $3", "- Test runs cost $3"
    rf"|^`?options:[^\n]*{OFFER_VERB}|{OFFER_VERB}[^\n]*\n`?options:", re.I | re.M)  # "Add a meter?\nOptions: …"
AGREE_RE = re.compile(r"\b(yes|yeah|yep|sure|ok|okay|please do|go for it|sounds good)\b", re.I)  # in an answer: "sure" agrees to a change
READ_ONLY_REFUSAL = ("refused: this request only asks a question (status, research, a billing lookup, an inspection), so "
                     "answer it here from the sources you can read (greenlight.py, ade worktree ps / terminal read, "
                     "glab / gh, the APIs and files on this host) instead of creating a workspace. Workspaces are for "
                     "requests that change something (code, docs, settings, an external system). Only if the request "
                     "(the user's message, or the automation's prompt) does ask for a change, run the same command with "
                     "--change \"<what it changes>\".")


def read_only(text):
    """True when the request is plainly questions or lookups, no question the chat asked about it offered a change,
    and no answer to one asks for a change."""
    req, *turns = re.split("(" + "|".join(map(re.escape, (ASKED, ANSWER))) + ")", NAME_RE.sub(" ", text or ""))
    asked = [t for k, t in zip(turns[0::2], turns[1::2]) if k == ASKED]
    answers = [t for k, t in zip(turns[0::2], turns[1::2]) if k == ANSWER]
    clauses = [c for c in CLAUSE_RE.split(req) if c and not COURTESY_RE.fullmatch(c)]
    proposed = not asked or any(CHANGE_RE.search(q) or not ASKS_RE.search(re.sub(r"^.*?\b(?:me|us) to (?:also )?", "", q, flags=re.S))
                                for q in asked)  # "yes" agrees to a change, unless only a lookup was offered ("would you like me to check staging?")
    def answer_changes(a):  # "prod" narrows the question; "sure" to a proposed change, or a sentence that doesn't ask, is a request
        return CHANGE_RE.search(a) or proposed and AGREE_RE.search(a) or (len(a.split()) > 3 and not ASKS_RE.match(a))
    if any(not ASKS_RE.match(req[m.start(1):]) for m in AND_DO_RE.finditer(req)):  # "and tell me why" still asks
        return False
    return (bool(clauses) and all(ASKS_RE.match(c) for c in clauses) and not CHANGE_RE.search(req)
            and not any(OFFER_RE.search(q) for q in asked)  # "want me to add a meter?", or Options offering one
            and not any(answer_changes(a) for a in answers))


def create_refused(args):
    """READ_ONLY_REFUSAL when args create a workspace for a read-only request, else None. --change overrides."""
    a = [x for x in args if not x.startswith("-")][:2]
    if a != ["worktree", "create"] or any(x.startswith("--change") for x in args):
        return None
    return READ_ONLY_REFUSAL if read_only(os.environ.get("GREENLIGHT_REQUEST", "")) else None


def here():
    """This machine's short name, as Orca's `host list` prints it (devbox, not devbox.lan)."""
    return socket.gethostname().split(".")[0].lower()


def same_host(a, b):
    return bool(a) and bool(b) and str(a).split(".")[0].lower() == str(b).split(".")[0].lower()


ELSEWHERE = ("refused: Orca here answers from {there}, not this machine ({me}), so the workspace and its agent would "
             "run there. Chief's workspaces run where chief does. Pass --host <name> (orca host list) or set "
             "ORCA_ENVIRONMENT only when the user asked for another machine.")
REPO_ELSEWHERE = ("refused: {what} is checked out on {there}, not this machine ({me}), so the workspace and its agent "
                  "would run there.{alt} Only when the user asked for that machine, use --project <id> --host <name>.")
UNVERIFIED = ("refused: Orca didn't answer `project setups`, so whether {what} is on this machine can't be checked "
              "while another host is paired. Try again in a moment.")


def flag(args, name):
    """The value of --name v or --name=v in args, else None."""
    for i, x in enumerate(args):
        if x.startswith(f"--{name}="):
            return x.split("=", 1)[1]
        if x == f"--{name}" and i + 1 < len(args):
            return args[i + 1]
    return None


def repo_setups(sel, setups):
    """The Orca project setups an `--repo` selector (id:, name:, path:, or bare) can mean."""
    kind, _, val = sel.partition(":") if sel.split(":", 1)[0] in ("id", "name", "path") else ("", "", sel)
    keys = {"id": ("repoId", "id"), "name": ("displayName",), "path": ("path",)}.get(kind, ("repoId", "displayName", "path"))
    return [s for s in setups if any(s.get(k) == val for k in keys)]


def project_setups(tries=2):
    """Orca's project setups (each checkout's id, repoId, displayName, path, hostId, projectId), always Orca's whatever
    GREENLIGHT_ADE is (only Orca has hosts); None when Orca didn't answer, after a second try."""
    for _ in range(tries):
        try:
            return [s for s in orca_cli("project", "setups", timeout=20).get("setups") or [] if isinstance(s, dict)]
        except Exception:  # noqa: BLE001 - a blip, or an Orca without them: the caller decides
            pass
    diag.event("placement", op="setups", err="unverified")
    return None


def is_local(s):
    return (s.get("hostId") or "local") == "local"


def local_first(repos):
    """repos (`orca repo list` rows, which carry no host) with this machine's checkouts first, so a pick by name or by
    project (dash.py task repos, adopt.py) lands here when it can (#160). Unchanged under other ADEs (no hosts), and
    when Orca can't say."""
    if not ade.is_orca():
        return list(repos)
    here_ = {(s.get("repoId"), s.get("path")) for s in project_setups(tries=1) or [] if is_local(s)}
    return sorted(repos, key=lambda r: (r.get("id"), r.get("path")) not in here_) if here_ else list(repos)


def place_repo(args, hosts):
    """(args, None) when a --repo or --project-host-setup names a checkout on this machine (or one Orca doesn't know:
    Orca refuses those), else (None, why not), naming this machine's checkout of the same project when there is one.
    A --project-host-setup whose id also names one here gets --host local (setup ids repeat across hosts)."""
    setups = project_setups()
    sel, hs = flag(args, "repo"), flag(args, "project-host-setup")
    what = f"repo {sel}" if sel else f"project setup {hs}"
    if setups is None:
        return None, UNVERIFIED.format(what=what)
    hit = repo_setups(sel, setups) if sel else [s for s in setups if s.get("id") == hs]
    if not hit:
        return list(args), None
    if any(is_local(s) for s in hit):
        return list(args) + (["--host", "local"] if hs and not sel else []), None
    mine = next((s for s in setups if is_local(s) and s.get("projectId") and s.get("projectId") == hit[0].get("projectId")), None)
    names = {h.get("id"): h.get("machineName") or h.get("name") for h in hosts if isinstance(h, dict)}
    alt = f" This machine's checkout of it is --repo id:{mine['repoId']}." if mine else ""
    return None, REPO_ELSEWHERE.format(what=what, there=names.get(hit[0].get("hostId")) or hit[0].get("hostId"), me=here(), alt=alt)


def place_here(args, picked=False):
    """(args, None) that create an Orca workspace on this machine, or (None, why not). An explicit --host or
    ORCA_ENVIRONMENT is the user's choice and stands. Otherwise: a runtime whose `local` is another machine (an Orca
    terminal relayed from elsewhere) is refused; so is a --repo or --project-host-setup only on another paired host,
    unless the user picked that checkout themselves (picked: the sidebar's New workspace on its row); and --project
    gets --host local (#160)."""
    a = [x for x in args if not x.startswith("-")][:2]
    if a == ["worktree", "create"] and flag(args, "repo") is not None and flag(args, "host") == "local":
        args = drop_flag(args, "host")  # Orca refuses --repo with --host ("choose either"); --repo creates here anyway
    if a != ["worktree", "create"] or os.environ.get("ORCA_ENVIRONMENT") or flag(args, "host") is not None:
        return list(args), None
    try:
        hosts = orca_cli("host", "list", timeout=20).get("hosts") or []
    except Exception:  # noqa: BLE001 - an Orca with no `host list` can't be checked: create as before
        hosts = []
    local = next((h for h in hosts if isinstance(h, dict) and h.get("id") == "local"), {})
    if local.get("machineName") and not same_host(local["machineName"], here()):
        return None, ELSEWHERE.format(there=local["machineName"], me=here())
    if not picked and len(hosts) > 1 and (flag(args, "repo") or flag(args, "project-host-setup")):
        args, why = place_repo(args, hosts)
        if why:
            return None, why
    return list(args) + (["--host", "local"] if flag(args, "project") is not None else []), None


def drop_flag(args, name):
    """args minus --name v and --name=v."""
    out, skip = [], False
    for x in args:
        if skip:
            skip = False
        elif x == f"--{name}":
            skip = True
        elif not x.startswith(f"--{name}="):
            out.append(x)
    return out


def without_change(args):
    """args minus --change <why>, which is greenlight's own and not the ADE's."""
    return drop_flag(args, "change")


PROJECT_HOST: dict[str, str] = {}  # project -> custom hostname when not github.com/gitlab.com


def forge_host(project):
    """Custom hostname for a self-hosted project, or '' for github.com/gitlab.com."""
    key = project or ""
    if not key:
        return ""
    if key in PROJECT_HOST:
        return PROJECT_HOST[key]
    if not CONFIG.get("forges"):
        return ""
    main_path = repo_main(key)
    if main_path:
        url = ade_common._primary_remote_url(main_path)
        host, _ = ade_common.parse_remote_url(url)
        h = ade_common.SSH_HOST_ALIASES.get((host or "").strip().lower(), (host or "").strip().lower())
        if h and h not in ("github.com", "gitlab.com") and forge_for_host(h):
            PROJECT_HOST[key] = h
            return h
    PROJECT_HOST[key] = ""
    return ""


def forge_repo(project):
    """Host-qualified repo spec for gh/glab -R when self-hosted, else bare owner/repo."""
    h = forge_host(project)
    return f"{h}/{project}" if h else project


def _gh_host_flags(project):
    h = forge_host(project)
    return ["--hostname", h] if h else []


def _host_for_gl_path(path):
    if path.startswith("projects/"):
        parts = path.split("/", 2)
        if len(parts) >= 2:
            return forge_host(urllib.parse.unquote(parts[1].split("?", 1)[0]))
    return ""


def gl(path, host=""):
    h = host or _host_for_gl_path(path)
    cmd = ["glab", "api"]
    if h and h != "gitlab.com":
        cmd += ["--hostname", h]
    cmd.append(path)
    return json.loads(run(cmd, timeout=45, tries=3))  # worst case ~2.4 min


def gl_all(path, host=""):
    # ponytail: manual paging; `glab api --paginate` concatenates arrays inconsistently across versions
    out, page = [], 1
    while True:
        url = f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}"
        batch = gl(url, host=host) if host else gl(url)
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def pid(project):
    return urllib.parse.quote(project, safe="")


def forge_for_host(host):
    """Map a git remote hostname to 'github' | 'gitlab' | None (respecting config.json 'forges')."""
    h = (host or "").strip().lower()
    h = ade_common.SSH_HOST_ALIASES.get(h, h)
    if h == "github.com":
        return "github"
    if h == "gitlab.com":
        return "gitlab"
    custom = CONFIG.get("forges")
    if isinstance(custom, dict):
        for k, v in custom.items():
            if isinstance(k, str) and k.strip().lower() == h and v in ("github", "gitlab"):
                return v
    return None


def forge_project(project_id):
    """Orca projectId -> (forge, "owner/repo"), or None for repos greenlight can't track."""
    kind, _, rest = (project_id or "").partition(":")
    if kind == "github" and rest:  # "github:octo/greenlight"
        PROJECT_HOST[rest] = ""
        return "github", rest
    host, _, path = rest.partition("/")
    if kind == "git" and path and (forge := forge_for_host(host)):  # "git:gitlab.com/acme/widgets" or self-hosted
        h = ade_common.SSH_HOST_ALIASES.get(host.strip().lower(), host.strip().lower())
        PROJECT_HOST[path] = "" if h in ("github.com", "gitlab.com") else h
        return forge, path
    return None


def ref(forge, n):
    return f"#{n}" if forge == "github" else f"!{n}"


REPO_MAIN: dict[str, tuple[float, str]] = {}  # project -> (when, its main checkout here): scan seeds it, repos.json fills misses
REPO_MAIN_TTL = 300
UNTRUSTED: dict[str, dict] = {}  # main checkout -> trust.snapshot of an in-repo playbook held back this run (scan pings them)


def repo_main(project, *, remotes=None):
    """The main checkout on this machine of `project` (org/repo, a registered repo's name, or a path in a checkout), else
    None. Always the main checkout (git's common dir), never a worktree: a PR branch can't bring its own playbook."""
    p = str(project or "").strip()
    if not p:
        return None
    trust_mod = _mod("trust")
    if p.startswith(("/", "~")):
        return trust_mod.main_of(p)
    hit = REPO_MAIN.get(p)
    if hit and time.monotonic() - hit[0] < REPO_MAIN_TTL:
        return hit[1] or None
    main = None
    with contextlib.suppress(Exception):  # an ambiguous or unreadable registry: no in-repo playbook, fail closed
        import ade_basement
        main = ade_basement.resolve_saved(p, forge_path=p if "/" in p else None, remotes=remotes)
    main = trust_mod.main_of(main) if main else None
    REPO_MAIN[p] = (time.monotonic(), main or "")
    return main


def seed_mains(projects):
    """The scan's {repoId: (forge, project)}: each local repo's main checkout, for repo_main (git's word, not the row's)."""
    now = time.monotonic()
    trust_mod = _mod("trust")
    for rid, fp in projects.items():
        if not str(rid).startswith("/"):
            continue
        hit = REPO_MAIN.get(fp[1])
        if hit and hit[1] and now - hit[0] < REPO_MAIN_TTL:
            continue
        main = trust_mod.main_of(rid) or ""
        if main or not hit or now - hit[0] >= REPO_MAIN_TTL:
            REPO_MAIN[fp[1]] = (now, main)


def seed_row_main(row):
    """Seed REPO_MAIN from a scan row's local path when its project isn't in repos.json (always git's main checkout)."""
    if (proj := row.get("project")) and str(row.get("path") or "").startswith("/"):
        seed_mains({row["path"]: (row.get("forge"), proj)})


def _lifecycle_names(project):
    parts = [p for p in str(project or "").strip("/").split("/") if p]
    if str(project or "").startswith(("/", "~")):
        parts = parts[-1:]  # a checkout's path: its folder is the repo's name
    return ([f"{'__'.join(parts)}.md"] if len(parts) > 1 else []) + ([f"{parts[-1]}.md"] if parts else [])


def _repo_lifecycle(project):
    """(path, text) of the main checkout's .greenlight/lifecycle.md when you trust it, else None. One you don't (or
    that changed since) is noted in UNTRUSTED and never read: none of its Run: commands or automerge apply."""
    trust_mod = _mod("trust")
    main = repo_main(project)
    snap, ok = trust_mod.trusted(main) if main else (None, False)
    if not snap or not snap["files"]:
        return None
    if not ok:
        UNTRUSTED[snap["repo"]] = snap
        return None
    if trust_mod.LIFECYCLE not in snap["files"]:
        return None
    # trust reads its raw bytes: line endings as read_text gives every other lifecycle (and your copy), so all parse alike
    return Path(snap["repo"]) / trust_mod.LIFECYCLE, snap["files"][trust_mod.LIFECYCLE].replace("\r\n", "\n").replace("\r", "\n")


def lifecycle_source(project):
    """(file, text, source): ~/.greenlight/lifecycles/<org>__<repo>.md or <repo>.md (yours, always trusted), else the
    repo main checkout's .greenlight/lifecycle.md (only once trust.py allows it), else bundled, else default.md."""
    if own := _own_lifecycle(project):
        return own, own.read_text(), "yours"
    return _base_source(project)


def _own_lifecycle(project):
    """Your own saved copy (~/.greenlight/lifecycles/<org>__<repo>.md or <repo>.md), else None."""
    return next((f for f in (STATE / "lifecycles" / n for n in _lifecycle_names(project)) if f.exists()), None)


def _base_source(project, repo=True):
    """What your own lifecycle overrides: lifecycle_source without it. repo=False skips the repo's playbook (and its trust ping)."""
    names = _lifecycle_names(project)
    if repo and (found := _repo_lifecycle(project)):
        return found[0], found[1], "repo"
    f = next((f for f in (ROOT / "lifecycles" / n for n in names) if f.exists()), ROOT / "lifecycles" / "default.md")
    return f, f.read_text(), "default" if f.name == "default.md" else "bundled"


def _kind_base(project, src):
    """The base a copy stamped src= follows, or is saved over again: the repo's playbook only for src=repo (or a first save,
    src None), and for src=default default.md itself, even once a bundled lifecycle for this repo ships."""
    if src == "default":
        f = ROOT / "lifecycles" / "default.md"
        return f, f.read_text(), "default"
    return _base_source(project, repo=src in (None, "repo"))


def lifecycle_file(project):
    return lifecycle_source(project)[0]


def _repo_prompt_entry(project, kind):
    trust_mod = _mod("trust")
    main = repo_main(project) if re.fullmatch(r"[\w-]{1,64}", str(kind or "")) else None
    snap, ok = trust_mod.trusted(main) if main else (None, False)
    rel = f"{trust_mod.PROMPTS}/{kind}.md"
    if not snap or rel not in snap["files"]:
        return None
    if not ok:
        UNTRUSTED[snap["repo"]] = snap
        return None
    return snap["files"][rel].strip() or None


def repo_prompt(project, kind):
    """The main checkout's .greenlight/prompts/<kind>.md when you trust its playbook, else None (behind the same gate)."""
    return _repo_prompt_entry(project, kind)


def warn_untrusted():
    """Ping once per repo whose committed playbook was held back this run (trust.warn dedups across runs)."""
    trust_mod = _mod("trust")
    for snap in list(UNTRUSTED.values()):
        trust_mod.warn(snap, "playbook")
    UNTRUSTED.clear()


BUILTIN = {"mr_open": "An MR exists for the branch.", "ci_green": "The head pipeline succeeded (or there's no CI).",
           "no_conflicts": "No merge conflicts.", "verified": "A fresh verifier passed it end to end on the current head commit.",
           "review_bot": "The review bot is assignee and reviewer.",
           "milestone": "A release milestone is set.", "ready": "Not a draft.", "threads": "No unresolved threads.",
           "approved": "The required approvals are in.", "merge": "The forge reports it mergeable."}
STAGE_RE = re.compile(r"^\s*\d+\.\s+`(\w+)`[ \t]*(?:—|-)?[ \t]*(.*)$", re.M)
DONE_RE = re.compile(r"\s*Done:\s*`(signoff|(?:label|check)=[^`]+)`")
RUN_RE = re.compile(r"\s*Run:\s*`([^`]+)`")  # a signoff step's command: the card's button runs it on the host, then signs it off
OWNER_RE = re.compile(r"\s*Owner:\s*`(agent|me|reviewers|ci)`")
PHASE_RE = re.compile(r"\s*Phase:\s*`(define|build|verify|review|land)`")
# a lifecycle's standing rules and its diff-triggered checklist, either order; "## Rules (all agents)" or "## Rules:" too, as the old partition took them
# and its deterministic `## Local Checks` (local_gates.py: commands run before any LLM audit or fresh verifier)
SECTION_RE = re.compile(r"^##[ \t]+(Rules|Checklist|Local Checks)\b[^\n]*$", re.M)


_CACHE_LOCK = threading.Lock()
_LIFECYCLE_CACHE: dict[tuple, tuple] = {}  # key -> (doc, [(file it was built from, its stat key)]): re-checked on every hit
_JSON_FILE_CACHE: dict[str, tuple[tuple[str, int, int, int, int], str]] = {}
_SCAN_CLOCK_ID: str | None = None


def _clone_lifecycle_doc(doc):
    out = dict(doc)
    out["stages"] = [dict(s) for s in doc["stages"]]
    out["options"] = dict(doc["options"])
    for k in ("follows_base", "tracks_base"):
        if k in doc:
            out[k] = list(doc[k])
    if isinstance(doc.get("base"), dict):
        out["base"] = dict(doc["base"])
    if isinstance(doc.get("saved"), dict):
        saved = dict(doc["saved"])
        if isinstance(saved.get("stages"), list):
            saved["stages"] = [dict(s) for s in saved["stages"]]
        if isinstance(saved.get("options"), dict):
            saved["options"] = dict(saved["options"])
        out["saved"] = saved
    return out


def clear_caches():
    """Reset in-process stat-keyed caches (for tests and explicit invalidation)."""
    global _SCAN_CLOCK_ID
    with _CACHE_LOCK:
        _LIFECYCLE_CACHE.clear()
        _JSON_FILE_CACHE.clear()
        _SCAN_CLOCK_ID = None


def _file_stat_key(path):
    if not path:
        return None
    try:
        st = Path(path).stat()
        return (str(path), *diag.stat_key(path, st))  # a same-size rewrite in one mtime tick is a new key too
    except OSError:
        return (str(path), 0, 0, -1)


def _prompts_stat_key(main):
    if not main:
        return None
    pdir = Path(main) / ".greenlight" / "prompts"
    try:
        if not pdir.is_dir():
            return ()
        return (_file_stat_key(pdir), tuple((f.name, _file_stat_key(f)) for f in sorted(pdir.iterdir())))
    except OSError:
        return None


def _is_repo_untrusted(main):
    if not main or not UNTRUSTED:
        return False
    if main in UNTRUSTED:
        return True
    try:
        return str(Path(main).resolve()) in UNTRUSTED
    except OSError:
        return False


def _lifecycle_cache_key(project):
    # Every input lifecycle_doc reads: the files, trust's allowlist, and origin as _base_id knows it (its own TTL: a new
    # remote, or git answering again after a failure, is seen within it).
    own = _own_lifecycle(project)
    names = _lifecycle_names(project)
    default_lc = ROOT / "lifecycles" / "default.md"
    bundled = next((f for f in (ROOT / "lifecycles" / n for n in names) if f.exists()), default_lc)
    trust_mod = _mod("trust")
    main = repo_main(project)
    if _is_repo_untrusted(main):
        return None
    repo_lc = Path(main) / trust_mod.LIFECYCLE if main else None
    repo_cfg = Path(main) / ".greenlight.json" if main else None
    return (
        str(STATE), str(ROOT), str(project or ""),
        _file_stat_key(own), _file_stat_key(bundled), _file_stat_key(default_lc),
        str(main or ""), _file_stat_key(repo_lc), _file_stat_key(repo_cfg),
        _base_id(project, "repo") if main else None,
        _prompts_stat_key(main), _file_stat_key(trust_mod.STORE),
        id(trust_mod.trusted),
    )


def lifecycle_doc(project):
    """The lifecycle as data: {stages: [{key, req, done, run, owner?, phase?}], options, rules, checklist, local_checks, intro, file, source,
    tracks_base, tracks_src, follows_base?, base?}. A custom stage passes on `Done: `signoff``, `Done: `label=x``, or `Done: `check=x``,
    and may set `Owner:` / `Phase:`. tracks_base: the parts that are their base's, not yours (all of a lifecycle that isn't your
    copy; of your copy, each still equal to its stamp), and tracks_src that base's kind (repo, bundled, default; "" for a copy
    without a stamp); restamps: its stamp's base can't be followed now and a save won't keep the stamp, so none of them follows. follows_base: those
    of them taken from its base ({file, source}) instead, because it changed since (saved: your file's own text of each)."""
    ck = _lifecycle_cache_key(project)
    if ck is not None:
        with _CACHE_LOCK:
            hit = _LIFECYCLE_CACHE.get(ck)
        if hit is not None and all(_file_stat_key(f) == k for f, k in hit[1]):  # every file it was built from is unchanged
            return _clone_lifecycle_doc(hit[0])
    untrusted_before = len(UNTRUSTED)
    f, text, source = lifecycle_source(project)
    doc = _parse_lifecycle(f, text, source)
    followed = None
    if source != "yours":
        doc |= {"tracks_base": list(BASE_PARTS), "tracks_src": source}
    else:
        stamp = _stamp(text)
        doc.update(tracks_base=[], tracks_src=stamp.get("src", ""))
        if stamp:
            followed = _follow_base(project, doc, stamp)
    main = repo_main(project)
    if ck is not None and len(UNTRUSTED) == untrusted_before and not _is_repo_untrusted(main):
        with _CACHE_LOCK:
            if len(_LIFECYCLE_CACHE) > 256:
                _LIFECYCLE_CACHE.clear()
            _LIFECYCLE_CACHE[ck] = (_clone_lifecycle_doc(doc), [(x, _file_stat_key(x)) for x in (f, followed) if x])
    return doc


# your saved lifecycle remembers the base it was saved over: its kind (src: repo, bundled or default), which one (id: _base_id)
# and one hash per part.
# A part still equal to that base's is one you never changed, so it follows the base from then on; a part you changed stays yours
BASE_RE = re.compile(r"^<!-- greenlight-base: ([^>\n]*) -->[ \t]*(?:\n|\Z)", re.M)  # its newline too: a title under it stays the title
BASE_PARTS = ("intro", "options", "stages", "rules", "checklist", "local_checks")
REFUSE_STUB = {"stages": [{"key": "merge"}], "options": {}}  # the only parts lifecycle_md can refuse, as it takes them
REFUSABLE = tuple(REFUSE_STUB)
TIDY_ROUNDS = 20  # _as_saved: saves before a base must have settled (each nested Run:/Owner: token takes one)


def _stamp(text):
    m = BASE_RE.search(text)
    return dict(x.split("=", 1) for x in m[1].split() if "=" in x) if m else {}


REPO_IDS: dict[str, tuple[float, str]] = {}  # main checkout -> (when, its forge project or checkout; "" git couldn't tell)
REPO_FAIL_TTL = 60  # _base_id: a git that never answered is asked again sooner (meanwhile nothing follows); one that did keeps its key


SSH_443_HOSTS = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com", "altssh.bitbucket.org": "bitbucket.org"}
# The forges themselves: one project namespace on every port and protocol, its paths case-insensitive, never a home directory
FORGE_HOSTS = {"github.com", "gitlab.com", "bitbucket.org"}
# Ports dropped from a key. Any other port stays in it (a forge's never does), so one server's ssh on :2222 and its https get
# two keys; that only stops a follow, it never merges two projects.
DEFAULT_PORTS = {"22", "80", "443", "9418"}
_SCHEME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+.-]*://")  # git's is_url: a remote that starts so is a URL
_HOST = r"(?:\[[^\]/]*\]|[^/:\[\]]+)"  # an IPv6 literal in its brackets (its hextets are no port), or a name
SSH_SCHEMES = {"ssh", "git+ssh", "ssh+git"}  # git's only remotes whose ~ is the user's home (https's is a literal path)


def _scp_url(remote):
    """git's rule without a scheme: [user@]host:path when a colon comes before any slash (all after it is the path, an
    all-digit owner too, never a port), as the ssh:// URL it means: a relative path is under the user's home (/~/); None for
    anything else (a local path; a later "://" is one git refuses)."""
    if "://" in remote or not (m := re.match(rf"((?:[^@/:\[]*@)?{_HOST}):(.*)", remote, re.S)):
        return None
    if m[2].startswith("/"):
        return f"ssh://{m[1]}{m[2]}"
    return f"ssh://{m[1]}/{'' if m[2].startswith('~') else '~/'}{m[2]}"


def _forge_key(remote):
    """A remote's host/path however it's written, its host lowercased (a path's case can matter); "" when it names no host (a
    plain local or relative path). Its scheme's case, a user or token and a `helper::` prefix don't count. A port outside
    DEFAULT_PORTS stays in it; the forges' SSH-over-443 hosts are the forge's own (SSH_443_HOSTS), and a forge's path is
    lowercased with no leading slash. A path under the user's home over ssh (scp's host:repo, ssh's /~/repo) is keyed by
    user@host, so two users' repos on one self-hosted server never share a key."""
    remote = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*::", "", remote.strip(), count=1)  # git's <helper>::<address>: the address
    if not _SCHEME_RE.match(remote) and not (remote := _scp_url(remote) or ""):
        return ""
    m = re.match(rf"([^:]+)://(?:([^@/:\[]+)[^@/\[]*@)?({_HOST})(?::(\d+))?/(.+)", remote.removesuffix("/").removesuffix(".git"), re.S)
    if not m or "@" in m[3]:  # none, or a host with an @ (git's rare [user@host:port]:path, an empty user): no key (its checkout is the id)
        return ""
    host, path = SSH_443_HOSTS.get(h := m[3].lower(), h), m[5]
    if host in FORGE_HOSTS:
        return f"{host}/{path.removeprefix('~/').lstrip('/').lower()}"
    if m[1].lower() in SSH_SCHEMES and path.startswith("~"):  # ~ is the user's home, ~bob bob's (no login starts with ~)
        if (m[2] or "").startswith("~"):
            return ""
        who, _, path = path.partition("/")
        host = f"{(m[2] or '') if who == '~' else who}@{host}"
    return f"{host}{f':{m[4]}' if m[4] and m[4] not in DEFAULT_PORTS else ''}/{path}"


def _base_id(project, kind, f=None):
    """Which base: a repo playbook by its forge project (so two clones agree and another repo by the same name doesn't; its
    main checkout when origin isn't a forge URL or there is none), None when that can't be told here (no checkout, or
    git has never answered); else the file's name."""
    if kind != "repo":
        key = Path(f).name
    elif not (main := repo_main(project)):
        return None
    else:
        hit = REPO_IDS.get(main)
        if not hit or time.monotonic() - hit[0] >= (REPO_MAIN_TTL if hit[1] else REPO_FAIL_TTL):
            try:
                url = ade_common.git(main, "remote", "get-url", "origin")  # "" with no origin, or when git fails: rev-parse tells
                key = _forge_key(url) or (main if url or ade_common.git(main, "rev-parse", "--git-dir") else "")
            except Exception:  # noqa: BLE001 - git timed out or couldn't run: cached like an answer (see REPO_FAIL_TTL), not 30 s a call
                key = ""
            hit = REPO_IDS[main] = (time.monotonic(), key or (hit[1] if hit else ""))  # a failure keeps the last good key
        if not (key := hit[1]):
            return None
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def _part_hash(doc, k):
    return hashlib.sha256(json.dumps(doc.get(k), sort_keys=True).encode()).hexdigest()[:12]


def _follow_base(project, doc, stamp):
    """Each part of your copy you never changed takes the base's current one (a reorder, a new rule): doc["follows_base"] lists
    them, doc["base"] is that base's {file, source}. When the current base isn't the stamp's (src and id: the playbook awaits
    your approval, a bundled file is gone, or this is another repo by the same name), all stays yours; so does a part of the
    base no save could write (_as_saved's refused: a step lifecycle_md refuses), so your copy still saves. doc["tracks_base"]:
    the parts equal to the stamp; doc["restamps"]: the stamp's base can't be followed as of now and a save won't keep the stamp
    (_keeps_stamp), so a save stamps the copy over the base standing in."""
    if not (same := [k for k in BASE_PARTS if stamp.get(k) == _part_hash(doc, k)]):
        return  # you changed every part: the base needn't even be read
    doc["tracks_base"] = same
    src = stamp.get("src", "")
    if src == "repo" and (not stamp.get("id") or (bid := _base_id(project, "repo")) != stamp["id"]):
        if stamp.get("id") and bid:  # another repo by that name (or the remote changed)
            doc["restamps"] = True
        return  # its playbook isn't even read (nor pinged about)
    found = _kind_base(project, src)
    if found[2] != src or stamp.get("id") != _base_id(project, found[2], found[0]):
        if src != "repo":  # a bundled file is gone
            doc["restamps"] = True
        return found[0]  # another base: the playbook awaits your approval (the stamp is kept), or a bundled file is gone
    base, refused = _as_saved(project, *found)  # as the stamp hashed it, so a base a save would tidy isn't "followed" unchanged
    if moved := [k for k in same if k not in refused and stamp[k] != _part_hash(base, k)]:  # the base moved since the stamp
        doc["saved"] = {k: doc[k] for k in moved}  # your file's own text of each
        doc.update({k: base[k] for k in moved}, follows_base=moved)
        doc["base"] = {"file": base["file"], "source": base["source"]}
    return found[0]


def stamped_lifecycle_md(project, doc, unsent=()):
    """lifecycle_md for your own saved copy, stamped with the base it overrides as of now (see BASE_RE), or with the stamp it
    had while this repo's playbook can't be followed from here (_keeps_stamp). A save for another repo by the same name
    stamps the copy with that repo's base instead. A part of the very base it had that no save could write keeps its old
    hash, so what you left alone follows the base's fix. unsent: the parts the caller didn't send (an older app's, or all
    but the one it changes) stay as they are; one following its base keeps your saved text and its old hash, so it still
    follows (and a dev copy's base, the PR's, never lands in your file)."""
    cur = lifecycle_doc(project) if unsent else {}
    held = {k for k in unsent if k in cur.get("follows_base", ())}
    doc = {**doc, **{k: cur.get(k, "") for k in unsent}, **{k: cur["saved"][k] for k in held}}
    md = _settled_md(project, doc)
    prev = _stamp(own.read_text()) if (own := _own_lifecycle(project)) else {}
    # a copy saved over a bundled or default lifecycle keeps that base: one approved or shipped since would freeze what followed it
    f, text, kind = _kind_base(project, prev.get("src"))
    bid = _base_id(project, kind, f)
    if _keeps_stamp(project, prev, kind, bid):
        stamp = {k: prev[k] for k in ("src", "id", *BASE_PARTS) if k in prev}
    else:
        base, refused = _as_saved(project, f, text, kind)
        kept = refused | held if (prev.get("src"), prev.get("id")) == (kind, bid) else set()
        stamp = {"src": kind, **({"id": bid} if bid else {}),
                 **{k: prev[k] if k in kept and k in prev else _part_hash(base, k) for k in BASE_PARTS}}
    title, _, rest = md.partition("\n")
    return f"{title}\n<!-- greenlight-base: {' '.join(f'{k}={v}' for k, v in stamp.items())} -->\n{rest}"


def _settled_md(project, doc):
    """lifecycle_md, saved again until it reads back as written: the text _as_saved hashes a base by, so a first save of a base
    that settles over several saves still follows it. A later round it refuses leaves the one-save text."""
    md = lifecycle_md(project, doc)
    for _ in range(TIDY_ROUNDS):
        try:
            nxt = lifecycle_md(project, _parse_lifecycle(STATE / "lifecycles" / "settle.md", md, "yours"))
        except ValueError:
            return md
        if nxt == md:
            break
        md = nxt
    return md


def _as_saved(project, f, text, kind):
    """(base, refused): a base as your saved copy of it reads back however often it's saved (lifecycle_md tidies a step's
    whitespace and keeps Run: only on a sign-off; a token it drops can join two others, so it's saved until it settles), and
    a part you never changed hashes equal to its stamp. refused: the parts no save could write, at any round (steps
    lifecycle_md refuses; options are checked too, though a parsed file can't hold one it refuses), kept as written."""
    base = _parse_lifecycle(f, text, kind)
    stub = REFUSE_STUB  # each checked alone
    cur, refused = base, set()
    for _ in range(TIDY_ROUNDS):  # a round that changes a step drops a token from it: it settles
        refused |= {k for k in stub if not _writes(project, {**stub, k: cur[k]})}
        nxt = _parse_lifecycle(f, lifecycle_md(project, {**cur, **{k: stub[k] for k in refused}}), kind)
        nxt = {**nxt, **{k: base[k] for k in refused}}
        if all(_part_hash(nxt, k) == _part_hash(cur, k) for k in BASE_PARTS):
            return nxt, refused
        cur = nxt
    return {**cur, "stages": base["stages"]}, refused | {"stages"}  # never settled: its steps aren't followed


def _writes(project, doc):
    try:
        lifecycle_md(project, doc)
    except ValueError:
        return False
    return True


def _keeps_stamp(project, prev, kind, bid):
    """A save keeps a src=repo stamp while that playbook can't be followed from here: it awaits your approval (the base is
    no repo's now), or which repo this is can't be told (no checkout, or git has never answered). What you saw and saved
    then is your copy's own text, unfollowed: a part you left alone still matches the stamp and follows the playbook later."""
    if prev.get("src") != "repo":
        return False
    if kind == "repo":
        return bid is None
    return not prev.get("id") or _base_id(project, "repo") in (None, prev["id"])


def _parse_lifecycle(f, text, source):
    parts = SECTION_RE.split(text)
    head, sections = parts[0], dict[str, str]()
    for i in range(1, len(parts) - 1, 2):  # a section given twice keeps both
        k = parts[i].lower().replace(" ", "_")
        sections[k] = "\n\n".join(x for x in (sections.get(k, ""), parts[i + 1].strip()) if x)
    stages = []
    for key, rest in STAGE_RE.findall(head):
        m, run, own, ph = DONE_RE.search(rest), RUN_RE.search(rest), OWNER_RE.search(rest), PHASE_RE.search(rest)
        req = PHASE_RE.sub("", OWNER_RE.sub("", RUN_RE.sub("", DONE_RE.sub("", rest)))).strip()
        stage = {"key": key, "req": req, "done": m[1] if m else ("" if key in BUILTIN else "signoff"), "run": run[1] if run else ""}
        if own and key not in BUILTIN:
            stage["owner"] = own[1]
        if ph and key not in BUILTIN:
            stage["phase"] = ph[1]
        stages.append(stage)
    m = re.search(r"^Options:(.*)$", head, re.M)
    first = STAGE_RE.search(head) or m
    intro = "" if f.name == "default.md" and f.parent == ROOT / "lifecycles" else \
        re.sub(r"^Options:.*$|\A#.*$", "", BASE_RE.sub("", head[:first.start()] if first else head).lstrip(), flags=re.M).strip()
    return {"stages": stages, "options": dict(re.findall(r"`(\w+)=?([^`]*)`", m[1])) if m else {},
            "rules": sections.get("rules", ""), "checklist": sections.get("checklist", ""),
            "local_checks": sections.get("local_checks", ""), "intro": intro, "file": str(f),
            "source": source}


def _format_stage(i, s):
    one = lambda t: " ".join(str(t or "").split())
    done = "" if s["key"] in BUILTIN else one(s.get("done")) or "signoff"
    if not re.fullmatch(r"|signoff|(?:label|check)=[^`\s][^`]*", done):
        raise ValueError(f"bad Done for {s['key']}: {done}")
    run = one(s.get("run")) if done == "signoff" else ""
    if "`" in run:
        raise ValueError(f"a Run command can't hold a backtick: {s['key']}")
    own = "" if s["key"] in BUILTIN else one(s.get("owner"))
    if own not in ("", "agent", "me", "reviewers", "ci"):
        raise ValueError(f"bad Owner for {s['key']}: {own}")
    phase = "" if s["key"] in BUILTIN else one(s.get("phase"))
    if phase not in ("", "define", "build", "verify", "review", "land"):
        raise ValueError(f"bad Phase for {s['key']}: {phase}")
    return (f"{i}. `{s['key']}` — {one(s.get('req'))}" + (f" Done: `{done}`" if done else "")
            + (f" Run: `{run}`" if run else "") + (f" Owner: `{own}`" if own else "") + (f" Phase: `{phase}`" if phase else ""))


def _format_options(opts):
    parts = []
    for k, v in opts.items():
        ks, vs = str(k), str(v or "")
        if not re.fullmatch(r"\w+", ks):
            raise ValueError(f"bad option key: {ks}")
        if any(c in vs for c in "`\n\r"):
            raise ValueError(f"option {ks} can't hold backticks or newlines")
        parts.append(f"`{ks}={vs}`" if vs else f"`{ks}`")
    return "Options: " + " ".join(parts)


def lifecycle_md(repo, doc):
    """The inverse of lifecycle_doc. Raises ValueError on a bad or duplicate key, or invalid stage/option metadata."""
    stages = doc["stages"]
    keys = [s["key"] for s in stages]
    if not keys or len(set(keys)) != len(keys) or not all(re.fullmatch(r"\w+", k) for k in keys):
        raise ValueError(f"stage keys must be unique words: {keys}")
    if late := [k for k in split_merge(keys)[1] if k in BUILTIN]:
        raise ValueError(f"only your own steps can come after merge: {late}")
    by_key = {s["key"]: s for s in stages}
    if late_chk := [k for k in split_merge(keys)[1] if str(by_key[k].get("done") or "").startswith("check=")]:
        raise ValueError(f"CI check stages can't come after merge: {late_chk}")
    if "mr_open" in keys:
        if early_mr := [k for k in keys[:keys.index("mr_open")] if k not in BUILTIN and str(by_key[k].get("done") or "").startswith(("label=", "check="))]:
            raise ValueError(f"only sign-off stages can come before mr_open: {early_mr}")
    out = [f"# {repo} lifecycle", ""] + ([doc["intro"].strip(), ""] if doc.get("intro", "").strip() else [])
    opts = doc.get("options") or {}
    if opts:
        out += [_format_options(opts), ""]
    out += [_format_stage(i, s) for i, s in enumerate(stages, 1)]
    if doc.get("rules", "").strip():
        out += ["", "## Rules", "", doc["rules"].strip()]
    if doc.get("checklist", "").strip():
        out += ["", "## Checklist", "", doc["checklist"].strip()]
    if (doc.get("local_checks") or "").strip():
        out += ["", "## Local Checks", "", doc["local_checks"].strip()]
    return "\n".join(out) + "\n"


def lifecycle(project):
    doc = lifecycle_doc(project)
    return Path(doc["file"]).name, [s["key"] for s in doc["stages"]]


def split_merge(steps):
    """(up to and including `merge`, after it). Steps after `merge` run once the MR has merged."""
    i = steps.index("merge") + 1 if "merge" in steps else len(steps)
    return steps[:i], steps[i:]


def post_merge(project):
    return split_merge(lifecycle(project)[1])[1]


def lifecycle_opts(project):
    """{flag: value} from the backticks on the lifecycle's `Options:` line: `solo` -> {"solo": ""}, `milestone=Release-`."""
    return lifecycle_doc(project)["options"]


def opt_val(opts, key, default=""):
    """Read an option value from lifecycle_opts() (tolerating mocked set objects in tests)."""
    return opts.get(key, default) if isinstance(opts, dict) else default


def repo_bot(project):
    """Review bot for `project`: per-repo `review_bot=` option (`none` disables), else global config `review_bot`."""
    opts = lifecycle_opts(project)
    if "review_bot" in opts:
        val = opt_val(opts, "review_bot").strip()
        return None if not val or val.lower() == "none" else val
    return BOT


def repo_merge_method(project, opts=None):
    """Merge method for `project`: per-repo `merge_method=` option, else global config `merge_method`."""
    val = opt_val(lifecycle_opts(project) if opts is None else opts, "merge_method").strip().lower()
    return val if val in ("merge", "squash", "rebase") else CONFIG["merge_method"]


def repo_auto_stack(project):
    """Whether greenlight runs the stack cascade itself for `project`: the lifecycle's `auto_stack` option
    (`auto_stack=false` turns it off), else config.json "auto_stack" (default off: every cascade step asks you)."""
    opts = lifecycle_opts(project)
    if "auto_stack" in opts:
        return opt_val(opts, "auto_stack").strip().lower() not in ("false", "no", "off", "0")
    return CONFIG.get("auto_stack") is True


def _repo_auto_opt(opts, key):
    if key in opts:
        return opt_val(opts, key).strip().lower() not in ("false", "no", "off", "0")
    if "automerge" in opts:
        return True
    return CONFIG.get(key) is True


def repo_auto_ready(opts):
    """Whether greenlight marks draft PRs/MRs ready automatically: the lifecycle's `auto_ready` option
    (`auto_ready=false` turns it off; `automerge` implies it unless `auto_ready=false`),
    else config.json "auto_ready" (default off: asks you first)."""
    return _repo_auto_opt(opts, "auto_ready")


def repo_auto_merge(opts):
    """Whether greenlight merges approved PRs/MRs automatically: the lifecycle's `auto_merge` option
    (`auto_merge=false` turns it off; `automerge` implies it unless `auto_merge=false`),
    else config.json "auto_merge" (default off: asks you first)."""
    return _repo_auto_opt(opts, "auto_merge")


def repo_human_approval(opts):
    """Whether `project` requires another human's approval: per-repo option overrides global config."""
    ha = opt_val(opts, "human_approval").strip().lower()
    if ha in ("true", "false"):
        return ha == "true"
    return bool(CONFIG["require_human_approval"]) and "no_human_approval" not in opts


HOST_MODES = ("server", "mac", "auto")
_MAC_SKIP_DIRS = frozenset({".git", "node_modules", "vendor", "target", ".build", "DerivedData", "Pods", ".venv", "__pycache__", "dist", "build"})
_MAC_SWIFT_IMPORTS = re.compile(r"^\s*import\s+(?:AppKit|SwiftUI|UIKit|Cocoa|XCTest|XCUIApplication)\b", re.M)
_MAC_BUILD_RE = re.compile(r"\b(?:xcodebuild|swiftc|xcrun\s+simctl)\b|\.app/Contents/MacOS\b")
_MAC_PKG_RE = re.compile(r"\.(?:macOS|iOS|tvOS|watchOS|visionOS)\s*\(")


def _read_head(path, limit=8192):
    try:
        with path.open("r", errors="ignore") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _scan_mac_tree(root):
    """Walk up to 2 levels under `root` for Xcode / macOS GUI test markers."""
    for dirpath, dirs, files in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        depth = 0 if str(rel) == "." else len(rel.parts)
        for d in dirs:
            if d.endswith((".xcodeproj", ".xcworkspace")):
                return "Xcode project"
            if d.endswith("UITests"):
                return "GUI tests"
        for f in files:
            if f.endswith(".xctestplan"):
                return "Xcode test plan"
            if f in ("Podfile", "project.yml", "Project.swift"):
                return "Xcode project"
            if (f.startswith("test_uitest") and f.endswith(".py")) or f in ("uitest.py", "vm_test.sh"):
                return "GUI tests"
        if depth >= 2:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if d not in _MAC_SKIP_DIRS and not d.startswith(".")]
    return None


def _scan_mac_sources(root):
    """Check Package.swift, app build scripts, .greenlight.json ios config, and Apple UI Swift imports."""
    cfg_file = root / ".greenlight.json"
    if cfg_file.is_file() and not cfg_file.is_symlink():
        try:
            if cfg_file.stat().st_size <= 16384:
                cfg_data = json.loads(cfg_file.read_text())
                if isinstance(cfg_data, dict):
                    if isinstance(cfg_data.get("ios"), dict):
                        return "iOS app"
                    if isinstance(cfg_data.get("macos"), dict):
                        return "macOS app"
        except (OSError, ValueError, AttributeError):
            pass
    pkg = root / "Package.swift"
    if pkg.is_file() and _MAC_PKG_RE.search(_read_head(pkg)):
        return "Apple Swift package"
    for rel in ("app/build.sh", "Makefile"):
        if (p := root / rel).is_file() and _MAC_BUILD_RE.search(_read_head(p)):
            return "macOS app build"
    checked = 0
    for sub in ("app/Sources", "Sources", "macos", "macOS", "ios", "iOS", "."):
        d = root / sub
        if not d.is_dir():
            continue
        for sf in sorted(d.glob("*.swift")):
            if _MAC_SWIFT_IMPORTS.search(_read_head(sf, 4096)):
                return "macOS/iOS app"
            checked += 1
            if checked >= 12:
                return None
    return None


_MAC_REASON_CACHE: dict[str, tuple[float, str | None]] = {}
_MAC_REASON_TTL = 300.0


def needs_mac_reason(path):
    """Why a repo checkout needs the Mac (Xcode, macOS/iOS app, GUI tests), or None when it runs fine on Linux."""
    if not path:
        return None
    key = str(path)
    now = time.monotonic()
    if (hit := _MAC_REASON_CACHE.get(key)) and now - hit[0] < _MAC_REASON_TTL:
        return hit[1]
    try:
        root = Path(path)
        if not root.is_dir():
            return None
        reason = _scan_mac_tree(root) or _scan_mac_sources(root)
    except OSError:
        return None
    _MAC_REASON_CACHE[key] = (now, reason)
    return reason


def needs_mac(path):
    """True when the checkout at `path` shows Xcode, local Mac/iOS app, or macOS GUI test markers."""
    return bool(needs_mac_reason(path))


def repo_host_mode(project, opts=None):
    """Per-repo host preference (`server` default, `mac`, or `auto`) from its lifecycle `Options:` line."""
    val = opt_val(lifecycle_opts(project) if opts is None else opts, "host").strip().lower()
    return val if val in HOST_MODES else "server"


def resolve_repo_host(project, path=None, opts=None, check_mac=True):
    """Resolved host preference for `project`: {mode, target ('server'|'mac'), needs_mac, reason}.
    Pass `check_mac=False` on hot paths when `needs_mac` is only needed for `mode == 'auto'`."""
    mode = repo_host_mode(project, opts)
    reason = needs_mac_reason(path) if (path and (check_mac or mode == "auto")) else None
    mac = bool(reason)
    target = "mac" if (mode == "mac" or (mode == "auto" and mac)) else "server"
    return {"mode": mode, "target": target, "needs_mac": mac, "reason": reason or ""}


def _read_json_dict_cached(f, kind):
    try:
        st = f.stat()
    except OSError:
        return {}
    key = (str(f), *diag.stat_key(f, st))
    with _CACHE_LOCK:
        hit = _JSON_FILE_CACHE.get(kind)
        raw = hit[1] if hit and hit[0] == key else None
    if raw is not None:
        return json.loads(raw)
    try:
        raw = f.read_text()
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    with _CACHE_LOCK:
        _JSON_FILE_CACHE[kind] = (key, raw)
    return data


def signoffs():
    return _read_json_dict_cached(STATE / "signoffs.json", "signoffs")


VERIFY_MAX_ROUNDS = 3  # verifier fails this many times in a row on an MR: it goes to the user


def verifications():
    """SHA-pinned verification receipts per MR: {"project#iid": {sha, verdict, round, ts, summary, evidence, defects, unproven}}."""
    return _read_json_dict_cached(STATE / "verify.json", "verify")


def verify_phase(verdict, stale, rnd, rec=None):
    """Where the builder <-> verifier loop stands: pass, verify (a fresh verifier's turn), fix (the builder's) or escalated (the user's).
    Full send's one send-back (rec's fs_triage, written by orchestrate.fullsend_triage): an uncertain with gaps a builder can prove goes
    to the builder, and its fix to a fresh verifier whatever the round."""
    if verdict == "uncertain" and ((rec or {}).get("fs_triage") or {}).get("provable"):
        return "verify" if stale else "fix"
    if verdict == "pass":
        return "verify" if stale else "pass"
    if verdict == "uncertain":
        return "verify" if stale and rnd < VERIFY_MAX_ROUNDS else "escalated"
    if verdict == "fail":
        return "escalated" if rnd >= VERIFY_MAX_ROUNDS else "verify" if stale else "fix"
    return "verify"


def verify_status(project, iid, head_sha, workspace=None):
    """The MR's verification at head_sha ({..receipt, stale, phase, max_rounds}), or None if it was never verified.
    A receipt for an older commit is stale: a pass no longer counts, and a fail's fix has landed for the verifier to check."""
    rec = verifications().get(f"{project}#{iid}")
    if not rec:
        return None
    sha, rnd = rec.get("sha"), int(rec.get("round") or 0)
    stale = bool(head_sha and sha and not (head_sha.startswith(sha) or sha.startswith(head_sha)))  # a short sha names its commit too
    out = {**rec, "stale": stale, "phase": verify_phase(rec.get("verdict"), stale, rnd, rec), "max_rounds": VERIFY_MAX_ROUNDS}
    if workspace and out["phase"] == "pass":
        import lifestage  # noqa: PLC0415
        import verify_grade  # noqa: PLC0415

        pins = (lifestage.scenarios_for(workspace) or {}).get("items", ())
        proven_at = (rec.get("carried") or {}).get("from") or sha  # a carried pass's scenarios ran on the commit it verified
        if pins and any(verify_grade.scenario_outcomes(pins, rec.get("scenarios"), proven_at)):
            out.update(phase="verify", pins_changed=True)
    if out["phase"] == "fix" and (fs := rec.get("fs_triage") or {}).get("provable"):
        out["unproven"] = fs["provable"]  # the builder's brief: only the gaps it can prove (the rest stay on the receipt for the user)
    return out


SIGNOFF_GAP_RE = re.compile(r"sign[- ]?off|maintainer|owner'?s|user'?s (ok|approval|review)|approv", re.I)


def fs_acceptable(rec):
    """Full send may take an uncertain verdict as a pass itself: the grader called it a pass but for its unproven gaps (grade.clean,
    set when it was recorded), and none of them is a sign-off: that one is always the user's (verify_triage also needs the model to
    name every gap a rig's)."""
    # a backstop: a sign-off worded some other way is caught by the triage's own question (orchestrate.TRIAGE_WHO: person)
    return (rec.get("grade") or {}).get("clean") is True and not any(SIGNOFF_GAP_RE.search(str(u)) for u in rec.get("unproven") or ())


def verify_drop(key):
    """Forget the verify receipt for `project#iid` (cleanup, once its merged MR's workspace is gone)."""
    f = STATE / "verify.json"
    if not key:
        return
    with (STATE / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications()
        if vs.pop(key, None) is None:
            return
        tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(vs, indent=1))
        os.replace(tmp, f)


def verify_triage(project, iid, sha, provable, rig_only=None):
    """Full send's triage of an uncertain verdict at sha: the unproven gaps a builder can prove. None, and it's a pass when
    fs_acceptable (accepted by fullsend), else the user's. Once per verdict, and never on one that follows a send-back
    (fs_sent_back). rig_only: the gaps the model named as held back only by a rig the repo doesn't have (no person's call);
    it's accepted only when that's every gap on the receipt: one unasked, unanswered or a person's keeps it the user's.
    Returns the record, or None when it no longer applies."""
    key, f = f"{project}#{iid}", STATE / "verify.json"
    with (STATE / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications()
        rec = vs.get(key)
        if not rec or rec.get("verdict") != "uncertain" or rec.get("sha") != sha or rec.get("fs_triage") or rec.get("fs_sent_back"):
            return None
        rec["fs_triage"] = {"sha": sha, "provable": [u for u in provable if isinstance(u, str) and u.strip()], "ts": int(time.time())}
        gaps = {u for u in rec.get("unproven") or () if isinstance(u, str) and u.strip()}
        if not rec["fs_triage"]["provable"] and gaps <= set(rig_only or ()) and fs_acceptable(rec):  # every gap, of all, is a rig's
            rec["accepted"] = {"by": "fullsend", "ts": int(time.time()), "was": "uncertain", "gaps": list(rec.get("unproven") or [])}
            rec["verdict"] = "pass"
        tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(vs, indent=1))
        os.replace(tmp, f)
    return rec


def verify_answer(project, iid, sha, act, by):
    """Your (or Full send's) answer to an escalated verdict given at sha. "fix" and "verify" start the rounds over: its list goes back
    to the builder, or a fresh verifier takes the commits since. "accept": it counts as a pass. False when the verdict is no longer that one."""
    key, f = f"{project}#{iid}", STATE / "verify.json"
    with (STATE / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications()
        rec = vs.get(key)
        if not rec or rec.get("sha") != sha or rec.get("verdict") not in ("fail", "uncertain"):
            return False
        if act == "accept":
            rec["accepted"] = {"by": by, "ts": int(time.time()), "was": rec["verdict"], "gaps": list(rec.get("unproven") or [])}
            rec["verdict"] = "pass"
        else:
            rec["rounds_reset"] = {"by": by, "ts": int(time.time()), "from": rec.get("round")}
            rec["round"] = 0
            if act == "fix" and rec["verdict"] == "uncertain":
                rec["fs_triage"] = {"sha": sha, "provable": [u for u in rec.get("unproven") or () if isinstance(u, str) and u.strip()], "ts": int(time.time())}
        tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(vs, indent=1))
        os.replace(tmp, f)
    return True


def verify_html(project, iid, rec):
    """A standalone HTML evidence dossier for one verification run; returns its path."""
    import verify_grade
    slug = re.sub(r"[^\w.-]+", "_", f"{project}-{iid}")
    out = STATE / "verify" / f"{slug}.html"
    return verify_grade.render_dossier_html(project, iid, rec, out, max_rounds=VERIFY_MAX_ROUNDS)


def _emit_verify_diag(project, iid, rec):
    """Emit a privacy-safe verification metric event (only enum tokens, hashes, and numbers)."""
    grade = rec.get("grade") if isinstance(rec.get("grade"), dict) else {}
    gates = rec.get("gates") or grade.get("gates") or []
    fields = {
        "mr_h": diag.h(f"{project}#{iid}"),
        "repo_h": diag.h(project),
        "verdict": rec.get("verdict") or "unknown",
        "round": int(rec.get("round") or 0),
        "defects": len(rec.get("defects") or []),
        "unproven": len(rec.get("unproven") or []),
        "gates_ok": sum(1 for g in gates if isinstance(g, dict) and g.get("ok")),
        "gates_failed": sum(1 for g in gates if isinstance(g, dict) and not g.get("ok")),
    }
    if isinstance(grade.get("average"), (int, float)):
        fields["score"] = float(grade["average"])
    if isinstance(grade.get("min_score"), (int, float)):
        fields["min_score"] = float(grade["min_score"])
    if rec.get("tier"):
        fields["tier"] = str(rec["tier"])
    if rec.get("runner"):
        fields["runner"] = str(rec["runner"])
    if grade.get("provider"):
        fields["provider"] = str(grade["provider"])
    diag.event("verify", **fields)


def waivable(defects, unproven):
    """The unproven gaps, when there's no defect but minor ones and every gap matches a regex in config.json's verify.waivers (default
    none: an environment gap you accept, like "no macOS VM"); else []."""
    v = CONFIG.get("verify") if isinstance(CONFIG.get("verify"), dict) else {}
    w = v.get("waivers")
    pats = [p for p in w if isinstance(p, str) and p] if isinstance(w, list) else []  # a bare string waives nothing
    import verify_grade  # noqa: PLC0415 - as _build_verify_rec
    if verify_grade.blocking_defects(defects) or not unproven or not pats:
        return []
    try:
        return list(unproven) if all(any(re.search(p, u, re.I) for p in pats) for u in unproven) else []
    except re.error:
        return []


def _note_line(x):
    """A defect or gap as one line: a grade file may hold objects, not strings, and each verifier picks its own keys.
    `severity: text (place) — key: value …`: text is the first of description/summary/problem/title/what, and every
    other non-blank field follows, so nothing (repro, expected/actual, introduced) is lost. No text: the other fields' JSON,
    still behind the severity (`blocking_defects` reads `minor:` there). An object with nothing in it is no defect."""
    if not isinstance(x, dict):
        return str(x or "").strip()
    f = {k: v.strip() if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
         for k, v in x.items() if v not in (None, [], {})}
    f = {k: v for k, v in f.items() if v}
    sev = f.pop("severity", None) or f.pop("sev", None)  # ponytail: a second alias stays as a trailing field, never lost
    where = f.pop("location", None) or f.pop("file", None)
    body = next((f.pop(k) for k in ("description", "summary", "problem", "title", "what") if k in f), None)
    if body is None and f:
        body, f = json.dumps({k: x[k] for k in f}, sort_keys=True, ensure_ascii=False), {}
    return " ".join(p for p in (sev and f"{sev}:", body, where and f"({where})", *(f"— {k}: {v}" for k, v in f.items())) if p)


def _build_verify_rec(verdict, prev, sha, summary, evidence, defects, unproven, screenshots,
                      scores, gates, tier, runner, scenarios, telemetry, comparisons, provider,
                      required_gates=None, docs_fasttrack=False, required_scenarios=(), revision_verified=True):
    """Build a normalized verification receipt. Every pass is graded (all required scores and gates, no blocking
    defect); only a fail or uncertain with no scores or gates is kept as given."""
    import verify_grade
    defs = [t for d in defects if (t := _note_line(d))]
    unp = [t for u in unproven if (t := _note_line(u))]
    shots = [s.strip() for s in screenshots if s and s.strip()]
    graded = bool(scores or gates or required_scenarios or scenarios or verdict in ("auto", "pass"))
    grade = None
    final_verdict = verdict
    grading = {"scores": scores, "gates": gates, "defects": defs, "tier": tier, "config": CONFIG, "strict_unproven": True,
               "required_gates": required_gates, "docs_fasttrack": docs_fasttrack,
               "required_scenarios": required_scenarios, "scenarios": scenarios, "sha": sha, "revision_verified": revision_verified}
    if graded:
        grade = verify_grade.evaluate_grade(unproven=unp, requested_verdict=verdict, **grading)
        if provider:
            grade["provider"] = str(provider)
        final_verdict = grade["verdict"]
    # graded a pass but for its gaps: what a waiver (config verify.waivers) or full send's triage (fs_acceptable) may lift
    clean = graded and final_verdict == "uncertain" and verify_grade.evaluate_grade(
        unproven=(), requested_verdict="auto", **grading)["verdict"] == "pass"
    waived = waivable(defs, unp) if final_verdict == "uncertain" else []
    if waived and clean:
        final_verdict = "pass"  # its only gaps are ones you waived (config verify.waivers); the receipt keeps them
        if grade:
            grade["reason"] = "pass: every unproven gap matches a waiver (config verify.waivers)"
    else:
        waived = []
    last = int(prev.get("round") or 0) if prev.get("verdict") in ("fail", "uncertain") else 0
    rnd = 0 if final_verdict == "pass" else last if last and prev.get("sha") == (sha or "") else last + 1
    sum_text = summary.strip() or (grade["reason"] if grade else "")
    rec = {"sha": sha or "", "verdict": final_verdict, "round": rnd, "ts": int(time.time()), "summary": sum_text,
           "evidence": evidence.strip(), "defects": defs, "unproven": unp}
    if final_verdict != "pass" and ((prev.get("fs_triage") or {}).get("provable") or prev.get("fs_sent_back")):
        rec["fs_sent_back"] = True  # full send sent it back once: another uncertain is the user's
    if shots:
        rec["screenshots"] = shots
    if waived:
        rec["waived"] = waived
    if grade:
        rec["grade"] = {k: grade[k] for k in ("average", "min_score", "lowest_dim", "computed_verdict",
                                              "failed_gates", "below_floor", "missing_dims", "missing_gates", "thresholds", "reason",
                                              "required_scenarios", "failed_scenarios", "missing_scenarios")
                        if k in grade}
        if grade.get("provider"):
            rec["grade"]["provider"] = grade["provider"]
        if clean:
            rec["grade"]["clean"] = True
        if grade.get("scores"):
            rec["scores"] = grade["scores"]
        if grade.get("gates"):
            rec["gates"] = grade["gates"]
    if tier:
        rec["tier"] = str(tier)
    if runner:
        rec["runner"] = str(runner)
    if scenarios:
        rec["scenarios"] = list(scenarios)
    if not revision_verified:
        rec["revision_verified"] = False
    if telemetry:
        rec["telemetry"] = dict(telemetry)
    if comparisons:
        rec["comparisons"] = list(comparisons)
    return rec


def _mr_row(project, iid):
    """last.json's row for `project#iid` that has a worktree path ({} when none)."""
    try:
        data = json.loads((STATE / "last.json").read_text())
    except (OSError, ValueError):
        return {}
    for row in data.get("rows") or ():
        if not isinstance(row, dict):
            continue
        mr = row.get("mr") or {}
        if row.get("project") == project and str(mr.get("iid")) == str(iid) and row.get("path"):
            return row
    return {}


def _workspace_path_for_mr(project, iid, workspace=""):
    """Resolve the local worktree path for `project#iid` (explicit path, else last.json lookup)."""
    if workspace and str(workspace).strip():
        return str(workspace).strip()
    return str(_mr_row(project, iid).get("path") or "")


def _trigger_verify_microtick(project, iid, workspace="", spawn=True, reason="verify"):
    """Queue an immediate non-blocking microtick after recording a verification verdict so the PR advances right away.
    reason "mr": a background merge audit passed (audit.py merge), so the merge it held goes now, not at the next tick."""
    ws_path = _workspace_path_for_mr(project, iid, workspace)
    if not ws_path:
        return False
    try:
        import microtick  # noqa: PLC0415
        if microtick.config().get(reason) is False:
            return False
        rec = microtick.enqueue(ws_path, reason=reason, blocking=False, immediate=True)
        if not rec:
            return False
        if not spawn or os.environ.get("GREENLIGHT_NO_MICROTICK") or os.environ.get("PYTEST_CURRENT_TEST"):
            status = "off"
        elif microtick.orchestrator_busy():
            status = "busy"  # the running tick doesn't drain it: a timer or `microtick.py watch` must (diag.py doctor)
        else:
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().with_name("microtick.py")), "drain"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            status = "started"
        diag.event("microtick", op="spawn", reason=reason, status=status)  # whether a drain was started at all
        return True
    except Exception:  # noqa: BLE001 - microtick is best-effort and never blocks verify_record
        return False


def _verification_pins(project, iid, workspace):
    import lifestage  # noqa: PLC0415

    row = _mr_row(project, iid)
    candidates = [row]
    if workspace:
        candidates.append({"path": workspace})
    return [name for r in candidates for name in (lifestage.scenarios_for(r) or {}).get("items", ())]


def verify_record(project, iid, verdict, sha="", summary="", evidence="", defects=(), unproven=(), screenshots=(),
                  scores=None, gates=None, tier="", runner="", scenarios=(), telemetry=None, comparisons=(), provider="",
                  workspace="", trigger_microtick=True, required_gates=None, docs_fasttrack=False, required_scenarios=(), revision_verified=True):
    """Record a verifier's verdict on project#iid at sha (reset: forget it; auto: compute from rubric grade).
    A fail or uncertain after one counts a round; a pass starts over; a verdict on the commit the last one checked
    replaces it in the same round. Without --evidence, an HTML dossier is written for it. Returns the stored record (None on reset).
    A pass is graded like auto (verify_grade.evaluate_grade): short of every required score and gate it files as uncertain."""
    if verdict not in ("pass", "fail", "uncertain", "auto", "reset"):
        raise ValueError(f"bad verdict {verdict!r}: expected pass, fail, uncertain, auto or reset")
    key, f = f"{project}#{iid}", STATE / "verify.json"
    _ensure_state_dir()
    with (STATE / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications()
        if f.exists() and not vs and f.read_text().strip() not in ("", "{}"):  # never write over receipts it can't read
            raise ValueError(f"{f} is unreadable: fix or move it, then record again")
        prev, rec = vs.pop(key, None) or {}, None
        if verdict != "reset":
            pins = [*(required_scenarios or ()), *_verification_pins(project, iid, workspace)]
            rec = _build_verify_rec(verdict, prev, sha, summary, evidence, defects, unproven, screenshots,
                                    scores, gates, tier, runner, scenarios, telemetry, comparisons, provider,
                                    required_gates=required_gates, docs_fasttrack=docs_fasttrack,
                                    required_scenarios=pins, revision_verified=revision_verified)
            rec["evidence"] = rec["evidence"] or verify_html(project, iid, rec)
            # the last 10 earlier verdicts on this MR, newest first, as [sha, ts]: a verifier sent there before its verdict moved its loop on (ws_state.moved_on)
            rec["checked"] = [c for c in [[prev.get("sha"), prev.get("ts") or 0], *(prev.get("checked") or [])] if c[0] and c[0] != rec["sha"]][:10]
            vs[key] = rec
        tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(vs, indent=1))
        os.replace(tmp, f)
    if rec:
        _emit_verify_diag(project, iid, rec)
        if trigger_microtick:
            _trigger_verify_microtick(project, iid, workspace=workspace)
    return rec


def _load_grade_file(path_str):
    if not path_str:
        return {}
    data = json.loads(Path(path_str).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"grade file must contain a JSON object: {path_str}")
    return data


_GRADE_LISTS = ("gates", "required_gates", "required_scenarios", "defects", "unproven", "screenshots", "scenarios", "comparisons")


def _load_grade_files(paths):
    """Several grade files as one (a tryout bundle and a web_env evidence pack, say): their lists joined, the
    strictest tier, the first of everything else; scores from the first file that has them."""
    import verify_grade  # noqa: PLC0415
    out: dict = {}
    files = [_load_grade_file(p) for p in paths if p]
    for data in files:
        if len(files) > 1 and not verify_grade.producer_profile(data.get("required_gates"), str(data.get("tier") or "")):
            data = {**data, "required_gates": [*verify_grade.tier_gates(str(data.get("tier") or "")), *(data.get("required_gates") or ())]}
        for k, v in data.items():
            if k in _GRADE_LISTS and isinstance(v, list):
                out[k] = [*(out.get(k) or ()), *v]
            elif k == "revision_verified" and v is not True:
                out[k] = False
            elif k == "tier":
                out[k] = verify_grade.stricter_tier(out.get(k), v)
            elif k == "sha" and v is not None and str(v).strip():
                out["shas"] = [*(out.get("shas") or ()), str(v).strip().lower()]  # each file's commit, checked against --sha
            elif v and not out.get(k):
                out[k] = v
    return out


def _diff_plan(project, iid, sha, workspace=""):
    """verify_grade.classify_diff of the verified commit's own diff against its MR's target, read in its worktree
    ({} when it can't be read): its tier and every gate the diff requires, mixed changes included."""
    import verify_grade  # noqa: PLC0415
    if not sha:
        return {}
    row = _mr_row(project, iid)
    tries = (str(workspace or "").strip(), str(row.get("path") or ""), os.getcwd())  # the flag, last.json's, the verifier's own
    roots = [r for r in dict.fromkeys(_repo_root(p) for p in tries if p and os.path.isdir(p)) if r]
    files: list[str] = next((f for f in (_diff_files(r, (row.get("mr") or {}).get("target_branch"), sha) for r in roots) if f), [])
    if not files:
        return {}
    at_sha = next((r for r in roots if _checkout_at(r, sha)), "")  # else the targets may not be the commit's: assume all
    targets = verify_grade.repo_make_targets(at_sha) if at_sha else verify_grade.MAKE_TARGETS
    return {**verify_grade.classify_diff(files), "make_targets": sorted(targets)}


def _repo_root(path):
    """The top of the git checkout holding `path` ("" when it isn't one)."""
    try:
        p = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def _checkout_at(path, sha):
    """True when `path` is checked out at `sha` with no change to a tracked file (make's inputs are the commit's; an
    untracked file can only add a rule, never take one of the commit's away)."""
    try:
        head = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "-C", path, "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(head) and head.startswith(sha) and dirty.returncode == 0 and not dirty.stdout.strip()


def _diff_files(path, target, sha):
    """Files `sha` changes against its target's merge base in `path` (renames as both sides), [] when git can't say."""
    import local_gates  # noqa: PLC0415 - the base orchestrate's tryout prebake uses
    base = local_gates.base_ref(path, target or None)
    if not base:
        return []
    try:
        p = subprocess.run(["git", "-C", path, "diff", "--name-only", "--no-renames", f"{base}...{sha}"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return [f for f in p.stdout.splitlines() if f.strip()] if p.returncode == 0 else []


def _verify_tier_and_gates(a, gf):
    """(tier, required gates) for a CLI verdict. The commit's own diff, when its worktree is here, sets the floor: its
    tier (never lower than the flag's or the file's) and every gate it needs, so a grade file can't claim docs for a
    Swift change. A web_env evidence file on a web-tier (or lower) diff keeps its own checks plus whichever of the diff's
    make targets the repo has; a native diff outranks web and needs all of its own gates."""
    import verify_grade  # noqa: PLC0415
    claimed = a.tier or str(gf.get("tier") or "")
    declared = list(gf.get("required_gates") or ())
    plan = _diff_plan(a.project, a.iid, a.sha, a.workspace)
    tier = verify_grade.stricter_tier(plan.get("tier"), claimed)
    # a claimed tier the diff outranks keeps its own gates too (macos claimed on a swift diff still needs macos-test)
    plan_gates = [*(plan.get("required_gates") or ()), *(verify_grade.tier_gates(claimed) if plan and claimed != tier else ())]
    use_repo_targets = bool(plan) and (
        verify_grade.producer_profile(declared, tier)
        or plan.get("tier") == "code"
    )
    if use_repo_targets:  # only the make targets this repo can run, from any list
        plan_gates = [x for x in plan_gates if x in plan["make_targets"]]
        declared = [x for x in declared if x not in verify_grade.MAKE_TARGETS or x in plan["make_targets"]]
    return tier, list(dict.fromkeys([*plan_gates, *declared])) or None


def verify_cli(args):
    """greenlight.py verify <project> <iid> <pass|fail|uncertain|auto|reset> [--sha S] [--summary T] [--score dim=val] [--grade-file F] ..."""
    import argparse
    ap = argparse.ArgumentParser(prog="greenlight.py verify", description="Record a verifier's verdict on an MR's head commit.")
    ap.add_argument("project")
    ap.add_argument("iid")
    ap.add_argument("verdict", choices=("pass", "fail", "uncertain", "auto", "reset"))
    ap.add_argument("--sha", default="", help="the commit it verified (the MR's head)")
    ap.add_argument("--summary", default="", help="the verdict in one line")
    ap.add_argument("--evidence", default="", help="a report of the run (path or URL); default: an HTML dossier written for it")
    ap.add_argument("--defect", action="append", default=[], help="a defect found (repeatable)")
    ap.add_argument("--unproven", action="append", default=[], help="something it could not prove (repeatable)")
    ap.add_argument("--screenshot", action="append", default=[], help="a screenshot image path to embed in the HTML dossier (repeatable)")
    ap.add_argument("--score", action="append", default=[], help="rubric score <dim>=<1..5>[:<note>] (repeatable)")
    ap.add_argument("--grade-file", action="append", default=[],
                    help="JSON grade/evidence report from tryout.py, web_env.py or verify_grade.py (repeatable: joined)")
    ap.add_argument("--tier", default="", help="verification tier (python|web|swift|macos|full|docs)")
    ap.add_argument("--runner", default="", help="where the try-out ran (local|mini|...)")
    ap.add_argument("--workspace", default="", help="local worktree path to advance immediately via microtick")
    a = ap.parse_args(args)
    if a.verdict != "reset" and not re.fullmatch(r"[0-9a-f]{7,40}", a.sha):
        ap.error("--sha needs the commit it checked (7-40 hex digits): a verdict is pinned to it")
    gf = _load_grade_files(a.grade_file)
    scores = a.score if a.score else gf.get("scores")
    if a.tier and gf.get("tier") and a.tier != str(gf["tier"]):
        ap.error(f"--tier {a.tier} conflicts with the grade file's tier {gf['tier']}: rerun the try-out at the tier you mean")
    stale = [s for s in gf.get("shas") or () if not (re.fullmatch(r"[0-9a-f]{7,40}", s) and (a.sha.startswith(s) or s.startswith(a.sha)))]
    if a.verdict not in ("fail", "reset") and stale:  # only a fail can't become a pass (a waiver can lift an uncertain)
        ap.error(f"a --grade-file was made at {stale[0][:12]}, not {a.sha[:12]}: run the try-out again on this commit, or record "
                 "it without that --grade-file")
    tier, required = _verify_tier_and_gates(a, gf)
    if a.verdict == "pass" and not (scores and gf.get("gates")):
        ap.error("a pass is graded: record auto with every --score and a --grade-file whose required gates ran "
                 "(tryout.py run or web_env.py verify writes one); without them it would only file as uncertain")
    rec = verify_record(
        a.project, a.iid, a.verdict, sha=a.sha,
        summary=a.summary or str(gf.get("summary") or ""),
        evidence=a.evidence,
        defects=[*(gf.get("defects") or ()), *a.defect],
        unproven=[*(gf.get("unproven") or ()), *a.unproven],
        screenshots=[*(gf.get("screenshots") or ()), *a.screenshot],
        scores=scores, gates=gf.get("gates"),
        tier=tier,
        runner=a.runner or str(gf.get("runner") or ""),
        scenarios=gf.get("scenarios") or (),
        telemetry=gf.get("telemetry"),
        comparisons=gf.get("comparisons") or (),
        provider=str(gf.get("provider") or ""),
        workspace=a.workspace,
        required_gates=required,
        required_scenarios=gf.get("required_scenarios") or (),
        revision_verified=gf.get("revision_verified", True) is True,
    )
    print(json.dumps(rec or {"reset": f"{a.project}#{a.iid}"}, indent=1))


def release_milestone(project, forge="gitlab"):
    """The active milestone named <prefix>x.y.z (prefix from `milestone=`, default Release-) due latest."""
    prefix = re.escape(opt_val(lifecycle_opts(project), "milestone") or "Release-")
    if forge == "github":
        ms = [{**m, "due_date": (m.get("due_on") or "")[:10]}
              for m in gh("api", *_gh_host_flags(project), f"repos/{project}/milestones?state=open&per_page=100")]
    else:
        ms = gl_all(f"projects/{pid(project)}/milestones?state=active")
    ms = [m for m in ms if re.fullmatch(prefix + r"\d+\.\d+\.\d+", m["title"]) and m.get("due_date")]
    ms.sort(key=lambda m: m["due_date"], reverse=True)
    if not ms or (len(ms) > 1 and ms[0]["due_date"] == ms[1]["due_date"]):
        return None  # ambiguous: greenlight asks
    return ms[0]


def _gl_mr_subfetches(project, base, mr):
    """Fetch independent GitLab MR details (discussions, approvals, jobs, blocks), in parallel."""
    pl = mr.get("head_pipeline") or {}
    need_failed = pl.get("status") == "failed" and bool(pl.get("id"))
    need_checks = bool(pl.get("id") and any(s["done"].startswith("check=") for s in lifecycle_doc(project)["stages"]))
    need_blocks = mr.get("detailed_merge_status") == "merge_request_blocked"
    tasks: dict[str, tuple] = {
        "discussions": (gl_all, f"{base}/discussions"),
        "approvals": (gl, f"{base}/approvals"),
    }
    if need_checks:
        tasks["jobs"] = (gl_all, f"projects/{pid(project)}/pipelines/{pl['id']}/jobs")
    elif need_failed:
        tasks["failed_jobs"] = (gl_all, f"projects/{pid(project)}/pipelines/{pl['id']}/jobs?scope[]=failed")
    if need_blocks:
        tasks["blocks"] = (gl, f"{base}/blocks")
    use_pool = len(tasks) > 1
    if use_pool:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
            futs = {k: ex.submit(fn, arg) for k, (fn, arg) in tasks.items()}
            res = {k: f.result() for k, f in futs.items()}
    else:
        res = {k: fn(arg) for k, (fn, arg) in tasks.items()}
    return res, need_failed, need_checks


def mr_details(project, iid, forge="gitlab"):
    if forge == "github":
        return gh_pr(project, iid)
    base = f"projects/{pid(project)}/merge_requests/{iid}"
    mr = gl(base)
    if mr["state"] == "opened":
        res, need_failed, need_checks = _gl_mr_subfetches(project, base, mr)
        mr["_discussions"] = res["discussions"]
        ap = res["approvals"]
        mr["_approved_by"] = [a["user"]["username"] for a in ap.get("approved_by", [])]
        mr["_approvals_required"] = ap.get("approvals_required") or 0
        mr["_approvals_left"] = ap.get("approvals_left") or 0
        mr["_can_approve"] = ap.get("user_can_approve", True)  # False when my commits are in it
        me = _me()
        mine = [n for d in mr["_discussions"] for n in d["notes"] if n["author"]["username"] == me and (n.get("position") or {}).get("head_sha")]
        # ponytail: the head your newest diff comment saw, and its merge-base with the target; an approval or a plain comment carries no sha
        pos = max(mine, key=lambda n: n["created_at"])["position"] if mine else {}
        mr["_reviewed_sha"], mr["_reviewed_base"] = pos.get("head_sha"), pos.get("base_sha")
        if "jobs" in res:
            all_jobs = res["jobs"]
            if need_failed:
                mr["_failed_jobs"] = [{"name": j["name"], "stage": j["stage"], "url": j["web_url"], "id": j.get("id")}
                                      for j in all_jobs if j.get("status") == "failed" and not j.get("allow_failure")]
            if need_checks:
                mr["_checks"] = [{"name": j["name"], "stage": j.get("stage") or "", "status": j["status"]} for j in all_jobs]
        elif "failed_jobs" in res:
            mr["_failed_jobs"] = [{"name": j["name"], "stage": j["stage"], "url": j["web_url"], "id": j.get("id")}
                                  for j in res["failed_jobs"] if not j.get("allow_failure")]
        if "blocks" in res:  # depends on other MRs: name the open ones
            mr["_blocked_by"] = [b["blocking_merge_request"]["iid"] for b in res["blocks"]
                                 if b["blocking_merge_request"]["state"] == "opened"]
    return mr


# ---- incremental scans: an MR whose listing fingerprint hasn't moved reuses its cached details
MR_CACHE = "mr_cache.json"
GITHUB_CACHE_TTL = 120  # GitHub's listing can't see the base moving (mergeStateStatus is too costly to list): reuse briefly
LIVE_PIPELINE = frozenset({"created", "waiting_for_resource", "preparing", "pending", "running", "scheduled"})
LIVE_MERGE_STATUS = frozenset({"checking", "unchecked", "ci_still_running", "approvals_syncing", "preparing"})


def mr_fingerprint(listed):
    """What the open-MR listing says about one MR; a change in any of it refetches the details. None: can't tell."""
    if not isinstance(listed, dict):
        return None
    if listed.get("updatedAt"):  # gh_open_prs
        # GitHub doesn't bump updatedAt when a review lands, so that's listed too. Nor when the base moves (BEHIND/DIRTY),
        # but mergeStateStatus is computed per PR and times out 500-PR listings: GITHUB_CACHE_TTL bounds that instead.
        return ["github", listed["updatedAt"], listed.get("headRefOid"), bool(listed.get("isDraft")), listed.get("baseRefName"),
                listed.get("reviewDecision")]
    if not listed.get("updated_at"):
        return None
    ms = listed.get("milestone")
    return [
        "gitlab", listed["updated_at"], listed.get("sha"), listed.get("detailed_merge_status"),
        bool(listed.get("has_conflicts")), bool(listed.get("draft")),
        listed.get("blocking_discussions_resolved"), listed.get("target_branch"), listed.get("title"),
        ms.get("title") if isinstance(ms, dict) else None,
        sorted(str(x) for x in listed.get("labels") or []),
        sorted(str(u.get("username") or "") for u in listed.get("assignees") or [] if isinstance(u, dict)),
        sorted(str(u.get("username") or "") for u in listed.get("reviewers") or [] if isinstance(u, dict)),
    ]


def mr_reusable(mr, forge=None):
    """A cached MR is reusable only when nothing in it moves on its own: no pipeline or merge check still running.
    On GitHub a failed run can be re-run without changing the PR listing, so failed CI is always refetched there."""
    pl = (mr or {}).get("head_pipeline") or {}
    if forge == "github" and pl.get("status") == "failed":
        return False
    return (mr or {}).get("state") == "opened" and pl.get("status") not in LIVE_PIPELINE and \
        (mr or {}).get("detailed_merge_status") not in LIVE_MERGE_STATUS


class MrCache:
    """Per-MR forge details keyed by (forge, project, iid) and the listing's fingerprint (updated_at and friends).
    An entry lives `mr_cache_ttl` seconds, and every `mr_cache_full_every`th full scan refetches everything, so approvals
    and CI that some GitLab versions change without bumping updated_at are never missed for long."""

    def __init__(self, full_scan=True, ttl=None, every=None, force_refresh=False):
        self.ttl = float(CONFIG.get("mr_cache_ttl", 600) if ttl is None else ttl)
        every = int(CONFIG.get("mr_cache_full_every", 6) if every is None else every)
        self.full_scan = bool(full_scan)
        self.lock = threading.Lock()
        self.hits = self.misses = 0
        self.file = STATE / MR_CACHE
        try:
            data = json.loads(self.file.read_text())
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        mrs = data.get("mrs")
        self.entries: dict = mrs if isinstance(mrs, dict) else {}
        self.scans = int(data.get("scans") or 0) + (1 if full_scan else 0)
        self.refresh = bool(force_refresh) or self.ttl <= 0 or bool(full_scan and every > 0 and self.scans % every == 0)
        self.seen = set()
        self.written: dict = {}
        self.deleted: set = set()

    @staticmethod
    def key(forge, project, iid):
        return f"{forge}:{project}#{iid}"

    def get(self, forge, project, iid, fp):
        k = self.key(forge, project, iid)
        with self.lock:
            self.seen.add(k)
            e = self.entries.get(k)
            if self.refresh or not fp or not isinstance(e, dict) or e.get("fp") != fp or \
                    time.time() - float(e.get("at") or 0) > (min(self.ttl, GITHUB_CACHE_TTL) if forge == "github" else self.ttl):
                self.misses += 1
                return None
            self.hits += 1
            return json.loads(json.dumps(e["mr"]))  # a copy: the scan adds keys to it

    def put(self, forge, project, iid, fp, mr):
        k = self.key(forge, project, iid)
        with self.lock:
            self.seen.add(k)
            if fp and mr_reusable(mr, forge):
                entry = {"fp": fp, "at": time.time(), "mr": json.loads(json.dumps(mr))}
                self.entries[k] = entry
                self.written[k] = entry
                self.deleted.discard(k)
            else:
                self.entries.pop(k, None)
                self.written.pop(k, None)
                self.deleted.add(k)

    def save(self, prune=True, spare=()):
        """Write the cache under mr_cache.lock; prune=True (a full scan) drops MRs no longer listed open, except under
        `spare` ((forge, project) pairs whose listing failed, so nothing about them is known), while prune=False merges
        only this scan's updates into the current file so concurrent scans don't clobber each other."""
        with self.lock:
            snap_entries = dict(self.entries)
            snap_seen = set(self.seen)
            snap_written = dict(self.written)
            snap_deleted = set(self.deleted)
            scans = self.scans
        with contextlib.suppress(OSError):
            _ensure_state_dir()
            with (STATE / "mr_cache.lock").open("a+") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                if prune:
                    kept = tuple(self.key(f, p, "") for f, p in spare)
                    keep = {k: e for k, e in snap_entries.items() if k in snap_seen or k.startswith(kept)}
                    out = {"scans": scans, "mrs": keep}
                else:
                    try:
                        disk = json.loads(self.file.read_text())
                    except (OSError, ValueError):
                        disk = {}
                    disk = disk if isinstance(disk, dict) else {}
                    disk_mrs = disk.get("mrs")
                    merged = dict(disk_mrs) if isinstance(disk_mrs, dict) else {}
                    for k in snap_deleted:
                        merged.pop(k, None)
                    merged.update(snap_written)
                    disk_scans = int(disk.get("scans") or 0)
                    out = {"scans": max(disk_scans, scans) if self.full_scan else disk_scans, "mrs": merged}
                tmp = self.file.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as fh:
                    fh.write(json.dumps(out))
                os.replace(tmp, self.file)


def cached_mr_details(project, iid, forge, listed, cache):
    """mr_details(), from the cache when the listing's fingerprint for this MR is unchanged."""
    fp = mr_fingerprint(listed) if cache is not None else None
    if fp and (hit := cache.get(forge, project, iid, fp)) is not None:
        return hit
    mr = mr_details(project, iid, forge)
    if cache is not None and fp:
        cache.put(forge, project, iid, fp, mr)
    return mr


GH_PR_QUERY = """query($owner: String!, $name: String!, $n: Int!) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequest(number: $n) {
      number url title body state isDraft createdAt updatedAt mergedAt author { login avatarUrl }
      headRefName headRefOid isCrossRepository baseRefName baseRef { target { oid } branchProtectionRule { requiredApprovingReviewCount } } mergeable mergeStateStatus reviewDecision
      labels(first: 30) { nodes { name } }
      milestone { title }
      assignees(first: 20) { nodes { login avatarUrl } }
      reviewRequests(first: 20) { nodes { requestedReviewer { ... on User { login } ... on Team { name } } } }
      latestOpinionatedReviews(first: 30) { nodes { state author { login } } }
      myReviews: reviews(last: 30) { nodes { author { login } commit { oid } } }
      reviewThreads(first: 100) { nodes { isResolved
        first: comments(first: 1) { nodes { author { login } body path line } } last: comments(last: 1) { nodes { author { login } } } } }
      commits(last: 1) { nodes { commit { statusCheckRollup { state contexts(first: 100) { nodes { __typename
        ... on CheckRun { name status conclusion detailsUrl checkSuite { workflowRun { workflow { name } } } }
        ... on StatusContext { context state targetUrl } } } } } } }
    }
  }
}"""
GH_STATE = {"OPEN": "opened", "MERGED": "merged", "CLOSED": "closed"}
GH_ROLLUP = {"SUCCESS": "success", "PENDING": "running", "EXPECTED": "running", "FAILURE": "failed", "ERROR": "failed"}


def gh(*args):
    return json.loads(run(["gh", *args], timeout=45, tries=3))


def gh_open_prs(project):
    return gh("pr", "list", "-R", forge_repo(project), "--state", "open", "--limit", "500",
              "--json", "number,headRefName,baseRefName,closingIssuesReferences,updatedAt,headRefOid,isDraft,reviewDecision")


def mr_state(forge, project, iid):
    """{state (opened|merged|closed), target, sha} of one MR/PR by number, or None when the forge can't say."""
    try:
        if forge == "github":
            p = gh("pr", "view", str(iid), "-R", forge_repo(project), "--json", "state,baseRefName,headRefOid")
            return {"state": GH_STATE.get(p.get("state"), str(p.get("state")).lower()), "target": p.get("baseRefName"), "sha": p.get("headRefOid")}
        m = gl(f"projects/{pid(project)}/merge_requests/{iid}")
        return {"state": m.get("state"), "target": m.get("target_branch"), "sha": m.get("sha")}
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return None


def branch_exists(forge, project, branch):
    """Whether the branch is still on the forge; None when the forge can't say (a lookup error isn't a deletion)."""
    try:
        if forge == "github":
            run(["gh", "api", *_gh_host_flags(project), f"repos/{project}/branches/{urllib.parse.quote(branch, safe='')}", "--silent"], timeout=45)
        else:
            gl(f"projects/{pid(project)}/repository/branches/{urllib.parse.quote(branch, safe='')}")
        return True
    except RuntimeError as e:
        return False if getattr(e, "_gl_class", None) == "not_found" or re.search(r"\b404\b|not found", str(e), re.I) else None


def cascade_of(r, mr, ctx):
    """My open MR's place in a stack: mr["_cascade"] (stacks.py's phase, for stack_step) and r["stack"] (the row's rollup).
    ctx: this scan's stack graph and helpers (scan() builds it); a cascade's start or end goes in ctx["changes"]."""
    stacks_mod = _mod("stacks")
    forge, proj, default, base = r["forge"], r["project"], mr.get("_default_branch"), mr.get("target_branch")
    k = stacks_mod.key(forge, proj, mr["iid"])
    edge = ctx["edges"].get(k)
    lookup = lambda n: mr_state(forge, proj, n)
    got, change = stacks_mod.phase(mr, edge, stacks_mod.cycle_of(ctx["graph"], k) if k in ctx["cycles"] else None, lookup)
    if got is None and change is False and default and base and base != default and not mr.get("_base_mr"):
        # it targets a branch no open MR comes from: the parent we remember left, or (its branch deleted) the newest MR
        # from that branch did. A long-lived branch someone once merged from (develop) is never taken for a parent.
        known = edge and edge.get("parent_branch") == base
        alive = branch_exists(forge, proj, base)
        parent = edge["parent"] if known else ctx["by_branch"](r, base) if alive is False else None
        hit = lookup(parent) if parent and parent != mr["iid"] else None
        target = hit and hit.get("state") == "merged" and stacks_mod.resolve_target(
            hit.get("target") or (edge or {}).get("parent_target") or default, default, lambda b: (proj, b) in ctx["open"],
            lambda b: (n := ctx["by_branch"](r, b)) and lookup(n))
        got, change = stacks_mod.stranded(mr, edge, parent, hit, target or default)
        if got:
            got["branch_alive"] = alive is not False
    if got and got["phase"] == "rebase" and not stacks_mod.needs_rebase(mr, repo_merge_method(proj)):
        got, change = None, None  # a plain merge kept the parent's commits: nothing to drop
    if change is not False:
        ctx["changes"].append((k, change))
        diag.event("cascade", did=got["phase"] if got else "done", forge=forge, mr_h=diag.h(k))
    if got:
        mr["_cascade"] = got
    children = sum(1 for p in ctx["graph"].values() if p == k)
    if got or children or ctx["graph"].get(k):
        r["stack"] = {"depth": ctx["depth"].get(k), "parent": mr.get("_base_mr") and ref(forge, mr["_base_mr"]),
                      "children": children, "phase": got and got["phase"]}


def stack_step(ws, mr):
    """The stack cascade's step for my open MR (cascade_of set mr["_cascade"]) -> (owner, action, cmd), or None."""
    c = mr.get("_cascade")
    if not c:
        return None
    iid, proj, forge = mr["iid"], ws["project"], ws.get("forge")
    github = forge == "github"
    pref = ref(forge, c["parent"]) if c.get("parent") is not None else "its parent"
    target = c.get("target") or mr.get("_default_branch")
    repo_ref = forge_repo(proj)
    retarget = ((["gh", "pr", "edit", str(iid), "-R", repo_ref, "--base", target] if github
                 else ["glab", "mr", "update", str(iid), "-R", repo_ref, "--target-branch", target]) if target else None)
    auto = repo_auto_stack(proj)
    if c["phase"] == "cycle":
        loop = " → ".join(ref(forge, int(m.rsplit("#", 1)[1])) for m in c.get("members") or [])
        return "me", f"stacked {'PRs' if github else 'MRs'} target each other in a cycle ({loop}): retarget one onto {target or 'the default branch'} by hand", None
    if c["phase"] == "orphan":
        ask = f"retarget onto {target}?" if target else "retarget it by hand?"
        return "me", f"targets {mr.get('target_branch')}, but {pref} was closed without merging: {ask}", retarget
    if c["phase"] == "retarget":
        if auto and retarget and not c.get("branch_alive"):
            return "greenlight", f"retarget onto {target}: {pref} merged (stack cascade)", retarget
        why = f"its branch {mr.get('target_branch')} is still there" if c.get("branch_alive") else "auto_stack is off"
        return "me", f"{pref} merged: retarget onto {target or 'the default branch'}? (stack cascade; {why})", retarget
    if not auto:
        return None  # rebase phase without auto_stack: the lifecycle as usual (a conflict still asks for a rebase)
    rebase = ["gh", "pr", "update-branch", str(iid), "-R", repo_ref, "--rebase"] if github else ["glab", "mr", "rebase", str(iid), "-R", repo_ref]
    if hold := _mod("stacks").human_hold(mr, _me(), repo_bot(proj)):
        return "me", (f"{pref} merged and this now targets {target}: the cascade rebase force-pushes, which resets {hold}. "
                      "Rebase it now?"), rebase
    onto = f"git rebase --onto origin/{target} {c['parent_sha'][:12]}" if c.get("parent_sha") else f"git rebase origin/{target}"
    return "agent", f"Rebase Branch onto {target} (stack cascade: {pref} merged; `{onto}` drops its commits)", None


def gh_check_status(c):
    """A CheckRun / StatusContext -> GitLab job status."""
    if c["__typename"] == "StatusContext":
        return {"SUCCESS": "success", "PENDING": "pending", "EXPECTED": "pending"}.get(c["state"], "failed")
    if c["status"] != "COMPLETED":
        return "running" if c["status"] == "IN_PROGRESS" else "pending"
    return {"SUCCESS": "success", "NEUTRAL": "success", "SKIPPED": "skipped"}.get(c["conclusion"], "failed")


def linked_number(v):
    """Orca's linked MR/PR as its number: newer Orca stores linkedPR as {"number": 39, ...}, not 39."""
    return v.get("number") if isinstance(v, dict) else v


APPROVAL_RULES_TTL = 3600  # a repo's required-approval count, cached per repo and base branch
APPROVAL_RULES_MISS_TTL = 300  # GitHub couldn't say (no rulesets on the server, no access): ask again in 5 minutes


_APPROVAL_RULES_LOCK = threading.Lock()


def _load_approval_rules(f):
    try:
        return json.loads(f.read_text()) if f.exists() else {}
    except (OSError, ValueError):
        return {}


def _save_approval_rules(f, key, entry):
    """mr_details runs on 8 threads: re-read and merge under a lock (no entries lost within one process; two processes
    can still race, which only costs a refetch), then replace atomically (a reader never sees half a file)."""
    with _APPROVAL_RULES_LOCK:
        cache = _load_approval_rules(f) | {key: entry}
        try:
            _ensure_state_dir()
            tmp = f.with_name(f"{f.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(cache))
            os.replace(tmp, f)
        except OSError:
            pass


def gh_branch_rules(project, branch):
    try:
        pages = gh("api", *_gh_host_flags(project), "--paginate", "--slurp",
                   f"repos/{project}/rules/branches/{urllib.parse.quote(branch, safe='')}?per_page=100")
        if isinstance(pages, list) and all(isinstance(pg, list) for pg in pages):
            return [r for pg in pages for r in pg]
    except Exception:  # noqa: BLE001 - unknown, not zero
        pass
    return None


def gh_required_approvals(project, branch):
    """Approving reviews GitHub's rulesets require on `branch` (classic protection comes in the PR query):
    an int, cached an hour per repo and branch in approval_rules.json, or None (cached 5 minutes) when GitHub couldn't say."""
    f, key = STATE / "approval_rules.json", f"{project}@{branch}"
    hit = _load_approval_rules(f).get(key) or {}
    age = time.time() - (hit.get("at") or 0)
    if isinstance(hit.get("n"), int) and age < APPROVAL_RULES_TTL:
        return hit["n"]
    if "n" in hit and hit["n"] is None and age < APPROVAL_RULES_MISS_TTL:
        return None
    rules = gh_branch_rules(project, branch)
    n = None if not isinstance(rules, list) else max(
        [(r.get("parameters") or {}).get("required_approving_review_count") or 0
         for r in rules if isinstance(r, dict) and r.get("type") == "pull_request"] or [0])
    _save_approval_rules(f, key, {"n": n, "at": int(time.time())})
    return n


def approvals_needed(mr):
    """Whether the forge needs any approval on this MR/PR before it can merge: GitLab's count, or on GitHub the
    branch protection / rulesets count and reviewDecision. False means approvals are no blocker and nothing says otherwise."""
    return bool(mr.get("_approvals_required") or mr.get("_approvals_left")
                or mr.get("detailed_merge_status") in ("not_approved", "requested_changes"))


def gh_conflicts(pr):
    """GitHub can already report DIRTY while mergeable is still UNKNOWN."""
    if pr.get("mergeStateStatus") == "DIRTY":
        return True
    return {"CONFLICTING": True, "MERGEABLE": False}.get(pr.get("mergeable"))


def gh_pr(project, number):
    """A GitHub PR in the GitLab MR shape mr_details returns. The gh user (the viewer) becomes ME,
    so every author/approver test in check() and evaluate() reads the same for both forges."""
    owner, name = project.split("/", 1)
    d = json.loads(run(["gh", "api", *_gh_host_flags(project), "graphql", "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"n={number}",
                        "-f", f"query={GH_PR_QUERY}"], timeout=45, tries=3))["data"]
    me, repo, p = d["viewer"]["login"], d["repository"], d["repository"]["pullRequest"]
    gl_me = _me()
    user = lambda u: {"username": gl_me if (u or {}).get("login") == me else (u or {}).get("login") or "ghost",
                      "login": (u or {}).get("login") or "ghost", "avatar_url": (u or {}).get("avatarUrl")}
    roll = ((p["commits"]["nodes"] or [{}])[0].get("commit") or {}).get("statusCheckRollup")
    pipeline = roll and GH_ROLLUP.get(roll["state"], "failed")
    threads = [{"notes": [{"resolvable": True, "resolved": t["isResolved"], "author": user(f.get("author")), "body": f.get("body") or "",
                           "position": {"new_path": f.get("path"), "new_line": f.get("line")}},
                          {"author": user((t["last"]["nodes"] or [{}])[0].get("author"))}]}
               for t in p["reviewThreads"]["nodes"] for f in [(t["first"]["nodes"] or [{}])[0]]]
    reviews = [(r["state"], user(r["author"])["username"]) for r in p["latestOpinionatedReviews"]["nodes"]]
    requested = [r["requestedReviewer"].get("login") or r["requestedReviewer"].get("name")
                 for r in p["reviewRequests"]["nodes"] if r.get("requestedReviewer")]
    mss, decision = p["mergeStateStatus"], p["reviewDecision"]
    conflicts = gh_conflicts(p)
    if p["state"] != "OPEN":
        status, conflicts = None, bool(conflicts)
    elif conflicts is None:
        status = "checking"  # Even a draft needs a fresh read after the base moves.
    elif p["isDraft"]:
        status = "draft_status"
    elif conflicts:
        status = "conflict"
    elif mss == "BEHIND":
        status = "need_rebase"
    elif decision == "CHANGES_REQUESTED":
        status = "requested_changes"
    elif decision == "REVIEW_REQUIRED":
        status = "not_approved"
    elif pipeline == "running":
        status = "ci_still_running"
    elif mss in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):  # UNSTABLE: only non-required checks failed (ci_green catches them)
        status = "mergeable"
    elif mss == "BLOCKED":
        status = "ci_must_pass" if pipeline == "failed" else "blocked_status"
    else:  # UNKNOWN: GitHub computes mergeability lazily
        status = "checking"
    contexts = (roll or {}).get("contexts", {}).get("nodes", [])
    checks = [{"name": c.get("name") or c.get("context"), "status": gh_check_status(c), "url": c.get("detailsUrl") or c.get("targetUrl"),
               "stage": ((((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {}).get("name") or "checks")}
              for c in contexts]
    # PENDING alone (e.g. a legacy status context) doesn't tell whether a runner started.
    statuses = {c.get("status") for c in contexts}
    return {
        "iid": p["number"], "web_url": p["url"], "title": p["title"], "description": p.get("body"), "state": GH_STATE[p["state"]], "draft": p["isDraft"],
        "author": user(p["author"]), "has_conflicts": conflicts,
        "assignees": [user(a) for a in p["assignees"]["nodes"]],
        "reviewers": [{"username": n} for n in dict.fromkeys(requested + [u for _, u in reviews])],
        "milestone": p["milestone"], "labels": [l["name"] for l in p["labels"]["nodes"]],
        "head_pipeline": pipeline and {"status": pipeline, "web_url": p["url"] + "/checks"},
        "detailed_merge_status": status, "blocking_discussions_resolved": all(t["isResolved"] for t in p["reviewThreads"]["nodes"]),
        "source_branch": p["headRefName"], "target_branch": p["baseRefName"], "sha": p["headRefOid"], "updated_at": p["updatedAt"],
        "created_at": p.get("createdAt"), "merged_at": p.get("mergedAt"), "fork": bool(p.get("isCrossRepository")),
        "target_oid": ((p.get("baseRef") or {}).get("target") or {}).get("oid"),
        "_discussions": threads, "_approved_by": [u for s, u in reviews if s == "APPROVED"],
        # classic branch protection (null unless you can read it) or the base branch's rulesets, whichever asks more
        "_approvals_required": max((((p.get("baseRef") or {}).get("branchProtectionRule") or {}).get("requiredApprovingReviewCount") or 0),
                                   (gh_required_approvals(project, p["baseRefName"]) or 0) if p["state"] == "OPEN" else 0,
                                   int(decision == "REVIEW_REQUIRED")),  # display only: the rail reads "0 of 1", not "none required", on an unreadable count
        "_approvals_left": int(decision == "REVIEW_REQUIRED"),
        "_can_approve": p["author"] is None or p["author"]["login"] != me,  # GitHub won't let you approve your own PR
        "_reviewed_sha": next((r["commit"]["oid"] for r in reversed((p.get("myReviews") or {}).get("nodes") or [])
                               if (r.get("author") or {}).get("login") == me and r.get("commit")), None),
        "_default_branch": (repo["defaultBranchRef"] or {}).get("name"),
        "_checks": checks, "_failed_jobs": [c for c in checks if c["status"] == "failed"],
        "_ci_phase": "ci_running" if "IN_PROGRESS" in statuses else "ci_queued" if "QUEUED" in statuses else None,
        "_forge": "github",
    }


def unresolved(mr):
    """Discussions with a resolvable, unresolved first note."""
    return [d for d in mr.get("_discussions", [])
            if d["notes"] and d["notes"][0].get("resolvable") and not d["notes"][0].get("resolved")]


def awaiting_me(d):
    """An unresolved thread whose last word isn't mine: whoever spoke last, a person or the review bot,
    waits on a fix or a reply. Only my note (a reply, or GitLab's note for my push to the line) hands it back."""
    return d["notes"][-1]["author"]["username"] != _me()


def thread_line(d):
    """'author, file:line: "first line"' for one discussion: a {threads} entry."""
    n = d["notes"][0]
    pos = n.get("position") or {}
    where = pos.get("new_path") or pos.get("old_path")
    where = where and f"{where}:{pos.get('new_line') or pos.get('old_line') or ''}".rstrip(":")
    text = next((l.strip() for l in (n.get("body") or "").splitlines() if l.strip()), "")
    text = text[:160] + "…" * (len(text) > 160)
    return ", ".join(filter(None, [n["author"].get("login") or n["author"]["username"], where])) + (f': "{text}"' if text else "")


def said(ws, mr, publish=False):
    """What I wrote in the goal: the goal (and any old status line) minus the MR's own title, which
    "Merge !N: <title>" goals copy in. A title like "hold inbounds on ..." is never an instruction.
    If the title was edited since, the old copy stays in, so it can still ask me (never merge by mistake).
    publish: a title with a parking or automation marker keeps the goal whole too (a push never hides your own)."""
    title = (mr.get("title") or "").strip()
    texts = list(dict.fromkeys(t for t in ((ws.get("comment", ""),) if ws.get("_goal_backfill") else
                                           (ws.get("goal", ""), ws.get("comment", ""))) if t))
    # An edited title can absorb an explicit hold from an older goal. Keep the
    # hold in that ambiguous case; a false hold is safer than an automatic merge.
    markers = "hold|parked|automation|do ?n[o'’]t merge" if publish else "hold|do ?n[o'’]t merge"  # publishing fails safe
    if title and not re.search(rf"(?:\(|[—–-]\s*)\s*(?:{markers})\b", title, re.I):
        header = re.compile(rf"^((?:Merge|Review)\s+[#!]\d+:\s*){re.escape(title)}(?=[.!?]?(?:$|\n)|\s+\((?!until\b)|\s+[—–-]\s+)", re.I)
        texts = [header.sub(r"\1", t, count=1) for t in texts]
    return "\n".join(texts)


def publish_stop(ws, mr=None):
    """The goal holds, parks or automates a push, read as the push gate reads it: a title the goal copies in that
    carries such a marker counts (said(publish=True)). The orchestrator, the gate and saved fixes share this one reading."""
    text = said(ws, mr if mr is not None else ws.get("mr") or {}, publish=True)
    return any(rx.search(text) for rx in (HOLD_RE, PARKED_RE, AUTOMATION_RE))


def when(text, today=None):
    """The first date mentioned in a goal, as YYYY-MM-DD. None when it cannot be resolved."""
    import calendar
    import datetime as dt
    t, today = text.lower(), today or dt.date.today()
    found = []

    def add(pattern, parse):
        for m in re.finditer(pattern, t):
            try:
                d = parse(m)
                found.append((m.start(), d.isoformat() if d else None))
            except ValueError:
                found.append((m.start(), None))

    add(r"\b(\d{4})-(\d\d)-(\d\d)\b", lambda m: dt.date(int(m[1]), int(m[2]), int(m[3])))
    mon = "|".join(MONTHS)
    absolute = rf"(?:\d{{4}}-\d\d-\d\d|(?:{mon})[a-z]*\.? \d{{1,2}}(?:st|nd|rd|th)?(?:,? \d{{4}})?|\d{{1,2}}(?:st|nd|rd|th)? (?:{mon})[a-z]*(?:,? \d{{4}})?)"
    def next_after(m):
        base = when(m[2], today)
        if not base:
            return None
        d = dt.date.fromisoformat(base)
        return d + dt.timedelta(days=(DAYS.index(m[1]) - d.weekday()) % 7 or 7)
    add(rf"\bnext ({'|'.join(DAYS)}) after (?:the )?({absolute})", next_after)
    def month_day(m):
        a, b = (m[1], m[2]) if m[1][:3] in MONTHS else (m[2], m[1])
        years = [int(m[3])] if m[3] else range(today.year, today.year + 9)
        for year in years:
            try:
                d = dt.date(year, MONTHS.index(a[:3]) + 1, int(b))
            except ValueError:
                continue
            if m[3] or d >= today:
                return d
        return None
    add(rf"\b({mon})[a-z]*\.? (\d{{1,2}})(?:st|nd|rd|th)?\b(?:,? (\d{{4}}))?", month_day)
    add(rf"\b(\d{{1,2}})(?:st|nd|rd|th)? ({mon})[a-z]*\b(?:,? (\d{{4}}))?", month_day)
    add(r"\btomorrow\b", lambda m: today + dt.timedelta(days=1))
    def offset(m):
        n = {"a": 1, "one": 1, "two": 2, "three": 3}.get(m[1]) or int(m[1])
        if m[2] == "month":
            year, month = today.year + (today.month - 1 + n) // 12, (today.month - 1 + n) % 12 + 1
            return dt.date(year, month, min(today.day, calendar.monthrange(year, month)[1]))
        return today + dt.timedelta(days=n * {"day": 1, "week": 7}[m[2]])
    add(r"\bin (\d{1,3}|a|one|two|three) (day|week|month)s?\b", offset)
    add(r"\bnext week\b", lambda m: today + dt.timedelta(days=7 - today.weekday()))
    def weekday(m):
        ahead = (DAYS.index(m[1]) - today.weekday()) % 7 or 7
        return today + dt.timedelta(days=ahead)
    add(rf"\b(?:next|on|until|till|after) ({'|'.join(DAYS)})\b", weekday)
    chosen = min(found, key=lambda item: item[0], default=(len(t), None))[1]
    if chosen and re.match(r"^\s*(?:until\s+)?after\s+", t):
        return (dt.date.fromisoformat(chosen) + dt.timedelta(days=1)).isoformat()
    return chosen


def goal_clauses(text):
    """Split separate instructions, keeping month abbreviations such as `Dec. 3` together."""
    return re.split(r"[;\n]|(?<=[!?])\s+|(?<=\.)\s+(?!\d)|"
                    r",\s+(?=(?:and|but|come back|revisit|return to|resume|pick (?:this )?up)\b)|"
                    r"\band\s+(?=(?:revisit|check|review)\b)", text, flags=re.I)


def work_resumes_on(text):
    """A date that explicitly ends a work pause, rather than a deadline or a status-check date."""
    mon = "|".join(MONTHS)
    date_head = rf"(?:\d{{4}}-\d\d-\d\d|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{mon})|(?:{mon})[a-z]*\.?\s+\d|tomorrow|next\s+\w+|in\s+(?:\d+|a|one|two|three)\s+(?:day|week|month)|{'|'.join(DAYS)})"
    parts = goal_clauses(text)
    conditional_pause = False
    for part in parts:
        if m := re.search(r"\b(?:pause|park|hold|leave|set (?:this |it |the work )?aside|(?:do not|don['’]t) work on (?:this|it|the work))\b[^.;\n]*?\buntil\b", part, re.I):
            if re.search(r"\bmerg(?:e|ing)\b", m.group(), re.I):
                continue  # a merge hold is not a pause of the work
            tail = part[m.end():].strip()
            if re.match(rf"^(?:(?:on|after)\s+)?{date_head}", tail, re.I) and (d := when("until " + tail)):
                return d
            conditional_pause = True  # an approval/CI condition is not replaced by a later status date
        if m := re.search(r"\b(?:resume(?: work)?|restart(?: work)?|come back(?: to (?:it|this|work))?|return to (?:it|this|work)|revisit(?: (?:it|this|work))?)\b", part, re.I):
            status_check = re.search(r"\b(?:to (?:check|review)(?: (?:its|the|our))? (?:status|progress)|for (?:a )?status (?:check|update)|status (?:check|update))\b", part, re.I)
            if conditional_pause or status_check:
                continue
            tail = part[m.end():].strip()
            if re.match(rf"^(?:on|by|after)\s+{date_head}|^{date_head}", tail, re.I) and (d := when(tail)):
                return d
    return None


def paused_on_mr(text):
    """The MR number a goal pauses the work on ("pause until !12 merges"), or None."""
    return (m := PAUSE_ON_MR_RE.search(text or "")) and int(m[1]) or None


def without_pause(text, n):
    """The goal with its "pause until !n merges" instructions cut out, to re-read once !n is merged or closed: the
    satisfied pause must not leave a hold or a park behind (#685). Only a plain pause goes (PLAIN_PAUSE_RE), every one on
    !n: a hold before it ("hold the merge and pause until …") or after it (", don't merge before QA") stays, and a pause
    with another condition or instruction inside it stays whole."""
    def cut(m):
        if int(m[2]) != n:
            return m[0]
        # "Pause until !12 merges and QA signs off" still says "Pause until QA signs off".
        # An explicit next action ("and ship it") is a continuation, not another condition.
        # A dot may be inside a hostname or mark its DNS root. Treat it as a full stop only
        # at the end of the goal or before an explicit next step (". Run the tests.").
        # A bare verb can start a condition ("Merge checks pass"). Require its object.
        verb = r"(?:ship|merge|push|deploy)\s+"
        simple = r"run the tests|resume work"
        next_step = rf"(?:then|{simple}|{verb}(?:it|this|to\s+[\w/.-]+))\b"
        end = rf"(?=\s*(?:[!?,;]|$|\.(?:\s*$|\s+{next_step})))"
        action = rf"\s+(?:then\s+)?(?:{verb}(?:it|this|to\s+[\w/.-]+{end})|{simple})\b"
        if m[3] and not re.match(action, text[m.end():], re.I):
            return m[1]
        return " "

    out = PLAIN_PAUSE_RE.sub(cut, text or "")
    return re.sub(r"[ \t]{2,}", " ", out).strip()


_DEP_REF = r"(?:(?:the\s+)?(?:PR|MR|issue)s?\s+)?[!#](\d+)"
BUILDS_ON_WAIT_RE = re.compile(
    rf"(?:\b(?:builds?\s+on|depends?\s+on|blocked\s+(?:on|by))\s+(?P<refs>{_DEP_REF}(?:\s*(?:,|and|&)\s*{_DEP_REF})*)\s*[:;\-–—]?\s*)?"
    rf"\bwait(?:ing)?\s+(?:for|until)\s+(?P<wait>(?:both|all|\d+|{_DEP_REF})[^.;\n]*?\b(?:merg\w*|land\w*)\b(?:,?\s*then\s+rebase\b[^.;\n]*)?)[.!]?",
    re.I,
)


_REF_RESOLVED_TTL = 120
_REF_RESOLVED_MAX = 512
_REF_RESOLVED_LOCK = threading.Lock()
_REF_RESOLVED_CACHE: dict[tuple[str, str, str, int], tuple[float, bool]] = {}


def _ref_resolved(forge, project, sigil, iid):
    """True when PR/MR or issue `iid` (with sigil '!' or '#') is merged or closed; False when open or unknown."""
    key = (forge, project, sigil, iid)
    now = time.monotonic()
    with _REF_RESOLVED_LOCK:
        if (cached := _REF_RESOLVED_CACHE.get(key)) is not None and now - cached[0] < _REF_RESOLVED_TTL:
            return cached[1]
    try:
        if forge != "github":
            raw = mr_state(forge, project, iid) if sigil == "!" else gl(f"projects/{pid(project)}/issues/{iid}")
        else:
            # GitHub's REST issues endpoint returns state for both issues and PRs (merged PRs have state="closed"),
            # avoiding noisy `gh pr view` 404s on issue references.
            raw = gh("api", *_gh_host_flags(project), f"repos/{project}/issues/{iid}")
        st = (raw or {}).get("state")
        if st is None:
            return False
        resolved = str(st).lower() in ("merged", "closed")
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return False
    with _REF_RESOLVED_LOCK:
        if len(_REF_RESOLVED_CACHE) >= _REF_RESOLVED_MAX:
            expired = [k for k, (ts, _) in _REF_RESOLVED_CACHE.items() if now - ts >= _REF_RESOLVED_TTL]
            for k in expired:
                _REF_RESOLVED_CACHE.pop(k, None)
            if len(_REF_RESOLVED_CACHE) >= _REF_RESOLVED_MAX:
                _REF_RESOLVED_CACHE.clear()
        _REF_RESOLVED_CACHE[key] = (now, resolved)
    return resolved


def _strip_resolved_builds_on(ws, mr, text):
    """Remove resolved dependency-wait clauses like 'Builds on #644 and #641: wait for both PRs to merge, then rebase onto main'
    once every referenced PR/MR/issue is merged or closed so System One does not keep is_held=True."""
    if not text or PARKED_RE.search(text) or (mr and mr.get("state") in ("merged", "closed")):
        return text
    forge, project = ws.get("forge"), ws.get("project")
    if not project:
        return text

    def _cut(m):
        refs = [(sig, int(n)) for sig, n in re.findall(r"([!#])(\d+)", m.group(0))]
        if not refs:
            return m.group(0)
        return " " if all(_ref_resolved(forge, project, sig, n) for sig, n in refs) else m.group(0)

    out = BUILDS_ON_WAIT_RE.sub(_cut, text)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def mr_pause(ws, mr, text):
    """(n, state) when the goal pauses the work until MR n merges; state is opened/merged/closed, or None when the forge
    can't say. None when a "(parked)" (a park by hand wins) or the workspace's own MR is merged or closed.
    ponytail: same-project refs only; a cross-repo ref (group/proj!N) needs mr_state to take that project."""
    if PARKED_RE.search(text) or (mr and mr.get("state") in ("merged", "closed")) or not (n := paused_on_mr(text)):
        return None
    return n, (mr_state(ws.get("forge"), ws["project"], n) or {}).get("state")


def intents(ws, mr=None):
    """What my goal tells greenlight: {is_held, stay_draft, is_parked, revisit_date (YYYY-MM-DD or None)}, read from
    said(): the patterns first, then System One for the same thing in other words. Once per scan row."""
    if "_intents" in ws:
        return ws["_intents"]
    text = said(ws, mr or {})
    pause = mr_pause(ws, mr, text)
    while pause and pause[1] in ("merged", "closed"):
        rest = without_pause(text, pause[0])
        if rest == text:
            break  # ambiguous instruction, keep it intact
        text = rest
        if not (other := paused_on_mr(text)) or other == pause[0]:
            break
        pause = mr_pause(ws, mr, text)  # another dependency can still park the workspace
    text = _strip_resolved_builds_on(ws, mr, text)
    out = {"is_held": bool(HOLD_RE.search(text)), "stay_draft": bool(KEEP_DRAFT_RE.search(text)),
           "is_parked": bool(PARKED_RE.search(text)), "revisit_date": (m := REVISIT_RE.search(text)) and m[1]}
    decide_mod = _mod("decide")
    model_on = decide_mod.configured() != "local"
    prior = ws.get("_revisit") or {}
    if model_on and not out["revisit_date"] and prior.get("text") == text:
        out["revisit_date"] = prior.get("date")
    if not model_on:
        ws.pop("_revisit", None)
    if text.strip() and model_on:
        asked = {k: {"type": "bool", "question": q, "context": "The goal a user wrote for a coding workspace; a PR/MR title in it is a name, not an instruction."}
                 for k, (q, _) in INTENTS.items() if not out.get("revisit_date" if k == "revisit" else k)}
        got = decide_mod.batch(text, asked) if asked else {}
        for k, a in got.items():
            if a["provider"] != "local" and a["prob"] >= INTENTS[k][1]:
                if k == "revisit":
                    parts = goal_clauses(text)
                    cues = [re.search(r"\b(?:revisit|come back|return to|resume|pick (?:this )?up|until)\b", part, re.I) for part in parts]
                    dated = []
                    for part, cue in zip(parts, cues):
                        if not cue:
                            continue
                        suffix = part[cue.end():]
                        d = when(suffix) or when(part[cue.start():])
                        if not d and not re.search(r"\b(?:later|after|in|next|on|until|by)\b", suffix, re.I):
                            d = when(part[:cue.start()])
                        dated.append(d)
                    out["revisit_date"] = next((d for d in dated if d), None) or (when(text) if not any(cues) and len(parts) == 1 else None)
                else:
                    if k in ("is_held", "is_parked"):
                        # A work-stopping "yes" from the model alone needs a second ask to agree: one flaky answer is cached for a day,
                        # and a full-send push sat held on it (#622). A distinct key keeps its own cache entry even when len(asked) == 1;
                        # if the second ask falls back to "local" (uncached), fail closed and retry on the next scan.
                        key, question, threshold = f"{k}_confirm", asked[k], INTENTS[k][1]
                        if k == "is_parked" and pause and pause[1] in ("merged", "closed"):
                            # The dependency has ended. Only a confident no can dismiss a separate work restriction.
                            key, threshold = "independent_park", 1 - threshold
                            question = {**question, "question": "A dependency has resolved. Does the remaining goal independently "
                                        "ask to stop work, for example pending approval or another condition?"}
                        again = decide_mod.batch(text, {key: question}).get(key)
                        if again and again["provider"] != "local" and again["prob"] < threshold:
                            continue
                    out[k] = True
    if model_on and not out["revisit_date"]:
        out["revisit_date"] = work_resumes_on(text)  # an explicit dated work pause must not become indefinite on a weak model answer
    resumes_work = (out["revisit_date"] and work_resumes_on(text) == out["revisit_date"])
    if prior.get("text") == text and prior.get("date") == out["revisit_date"]:
        resumes_work = prior.get("resumes_work", resumes_work)
    if resumes_work and not PARKED_RE.search(text) and not re.search(r"\bindefinitely\b|until (?:I|you) unpark", text, re.I):
        out["is_parked"] = False  # a dated work pause ends on its date; a dated status check does not unpark work
    if pause:
        out["paused_on"] = pause
    ws["_intents"] = out
    if out["revisit_date"]:
        ws["_revisit"] = {"text": text, "date": out["revisit_date"], "resumes_work": bool(resumes_work)}
    return out


def _full_send_may_merge(ws, mr, proj, checks):
    """Full send takes the merge that would be yours only as automerge would: a step of your own before merge (`checks`), a
    lifecycle you trust (a lapsed repo lifecycle falls back to default.md, losing its sign-offs), and into the default branch
    (a stacked MR lands with its base; GitLab has no _default_branch, so origin/HEAD decides, and an unknown one never merges)."""
    import fullsend  # noqa: PLC0415
    if not checks or not fullsend.is_member(ws):
        return False
    default = mr.get("_default_branch") or _repo_default_branch(ws.get("path"))
    if not default or mr.get("target_branch") != default:
        return False
    main = repo_main(proj)
    trust_mod = _mod("trust")
    snap, ok = trust_mod.trusted(main) if main else (None, False)
    return not (snap and not ok and trust_mod.LIFECYCLE in (snap.get("files") or {}))


def _check_custom(step, mr, ws):
    """Evaluate a repo's own custom stage: `label=x`, `check=name`, or `signoff`, respecting optional `Owner:`."""
    proj = ws["project"]
    stage = next(s for s in lifecycle_doc(proj)["stages"] if s["key"] == step)
    name, req = step.replace("_", " "), stage["req"] or "done?"
    done, own = stage["done"], stage.get("owner") or ""
    if done.startswith("label="):
        label = done[6:]
        return None if mr and label in mr.get("labels", []) else (own or "agent", f"{name}: {req} (add the label `{label}` when it's met)", None)
    if done.startswith("check="):
        want = done[6:]
        hits = [c for c in (mr.get("_checks") or []) if c.get("name") == want] if mr else []
        if any(c.get("status") in ("success", "skipped") for c in hits):
            return None
        if any(c.get("status") in ("running", "pending", "queued", "in_progress", "created") for c in hits):
            return "ci", f"{name}: check `{want}` running", None
        if not hits and mr and (mr.get("head_pipeline") or {}).get("status") in ("running", "pending", "created", "waiting_for_resource", "preparing", "scheduled"):
            return "ci", f"{name}: waiting for check `{want}`", None
        return own or "agent", f"{name}: {req} (check `{want}` has not passed)", None
    ws_branch, mr_branch = ws.get("branch") or "", (mr or {}).get("source_branch") or ""
    ref_id = str(mr["iid"]) if mr else f"@{ws_branch or ws.get('name') or 'branch'}"
    so = signoffs()
    keys = ([f"{proj}#{mr['iid']}"] if mr else []) + [f"{proj}@{b}" for b in dict.fromkeys((mr_branch, ws_branch, "" if mr else ref_id[1:])) if b]
    if any(step in so.get(k, []) for k in keys):
        return None
    return own or "me", f"{name}: {req} Sign it off?", ["python3", str(HERE / "greenlight.py"), "signoff", proj, ref_id, step]


def _change_lines(path, sha, target):
    """sha's own change against its base on target: ({file: [hunk, ...]}, base), each hunk its enclosing function's name (git's
    hunk header context) and its added/removed lines in order, no context or line numbers, so a rebase that moved only the base
    reads the same while a line moved or reordered doesn't. None when git can't say, or on a binary file."""
    try:
        base = subprocess.run(["git", "-C", path, "merge-base", sha, target], capture_output=True, text=True, timeout=30).stdout.strip()
        if not base:
            return None
        diff = subprocess.run(["git", "-C", path, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                               "--submodule=short", base, sha, "--"],
                              capture_output=True, text=True, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    files: dict[str, list[list[str]]] = {}
    cur: list[list[str]] | None = None
    hunk: list[str] | None = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            cur, hunk = files.setdefault(line, [[]]), None
        elif cur is None:
            return None  # text before any file header (a submodule summary from someone's config): can't say
        elif line.startswith("@@"):
            hunk = [line.split("@@", 2)[-1].strip()]  # the function the hunk is in; its line numbers move in a rebase
            cur.append(hunk)
        elif hunk is not None:
            hunk.append(line)  # -U0: every hunk line is an added or removed one, whatever it starts with after that
        elif line.startswith("Binary files "):
            return None  # ponytail: no carry over a binary change; compare post-image blobs if that ever matters
        elif line.startswith(("new file mode", "deleted file mode", "old mode", "new mode")):
            cur[0].append(line)
    return files, base


SHA_RE = re.compile(r"[0-9a-f]{7,40}")


@functools.lru_cache(maxsize=256)
def _same_change(path, old, new, target):
    """new is old rebased with the PR's own added and removed lines untouched, in the same order and functions (a conflict
    resolution that changed any isn't). On an unmoved base only the very same tree is. Cached per process: a scan asks once per
    head, not once per evaluate."""
    if not (path and SHA_RE.fullmatch(old or "") and SHA_RE.fullmatch(new or "") and os.path.isdir(path)):
        return False
    a, b = _change_lines(path, old, target), _change_lines(path, new, target)
    if not (a and b and a[0] and a[0] == b[0]):
        return False
    if a[1] != b[1]:
        return True
    try:  # same base: no rebase happened, so a line moved to an equal spot elsewhere would read the same; ask for the same tree
        trees = subprocess.run(["git", "-C", path, "rev-parse", f"{old}^{{tree}}", f"{new}^{{tree}}"],
                               capture_output=True, text=True, timeout=30, check=True).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False
    return len(trees) == 2 and trees[0] == trees[1]


def _carry_verify(proj, mr, workspace):
    """A pass whose commit was only rebased since (same change line for line, see _same_change) moves to the new head once its
    CI is green, so a rebase that moved only the base doesn't buy a second verify. CI covers what the new base changed under it,
    just as it does for an unrebased PR that merges onto a main that moved since its verify. "moved" when it moved the pass,
    "wait" while the new head's CI hasn't passed yet, else None (verify again)."""
    key, head, f = f"{proj}#{mr['iid']}", mr.get("sha") or "", STATE / "verify.json"
    rec = verifications().get(key) or {}
    old, target = rec.get("sha") or "", mr.get("target_branch") or ""
    if rec.get("verdict") != "pass" or not head or not old or head.startswith(old) or old.startswith(head) or not target:
        return None
    if not _same_change((workspace or {}).get("path"), old, head, f"origin/{target}"):
        return None
    st = (mr.get("head_pipeline") or {}).get("status")
    if st in LIVE_PIPELINE:
        return "wait"  # the new head's CI is what vouches for the new base
    if st != "success":
        return None  # no CI, or a run that failed, was skipped or waits on a person: nothing vouches for the new base
    with (STATE / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications()
        cur = vs.get(key)
        if cur and cur.get("verdict") == "pass" and cur.get("sha") == head:
            return "moved"  # another scan carried it first
        if not cur or cur.get("sha") != old or cur.get("verdict") != "pass":
            return None
        # the verifier sent to old passed: keep it on the record (ws_state.moved_on), as verify_record does
        cur["checked"] = [c for c in [[old, cur.get("ts") or 0], *(cur.get("checked") or [])] if c[0] and c[0] != head][:10]
        cur["carried"] = {"from": (cur.get("carried") or {}).get("from") or old, "ts": int(time.time())}
        cur["sha"] = head
        tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(vs, indent=1))
        os.replace(tmp, f)
    diag.event("verify_carry", mr_h=diag.h(key), repo_h=diag.h(proj))
    return "moved"


def _check_verify(proj, mr, workspace=None):
    """The built-in `verified` step: a fresh verifier's SHA-pinned pass on the head commit. A fail goes back to the builder, then to a
    fresh verifier once a fix lands, up to VERIFY_MAX_ROUNDS; then (or on uncertain) to the user."""
    v = verify_status(proj, mr["iid"], mr.get("sha"), workspace)
    if v and v["phase"] == "verify" and v.get("verdict") == "pass" and (carry := _carry_verify(proj, mr, workspace)):
        if carry == "wait":
            return "ci", "waiting on CI: a green run carries the verified pass over the rebase (the change is the same line for line)", None
        v = verify_status(proj, mr["iid"], mr.get("sha"), workspace)
    if not v:
        return "agent", "Verify changes end to end (fresh verifier)", None
    if v["phase"] == "pass":
        return None
    if v.get("pins_changed"):
        return "agent", "Verify required scenarios (fresh verifier)", None
    grade = v.get("grade") if isinstance(v.get("grade"), dict) else {}
    gtag = f" [grade {grade['average']:.2f}/5]" if isinstance(grade.get("average"), (int, float)) else ""
    why = v.get("summary") or grade.get("reason") or (v.get("defects") or ["see the verification evidence"])[0]
    if v["phase"] == "escalated":
        if v["verdict"] == "uncertain":
            return "me", f"verifier uncertain{gtag}: {why}", None
        return "me", f"verification failed {v['round']}/{VERIFY_MAX_ROUNDS} rounds{gtag}: {why}", None
    if v["phase"] == "fix" and v.get("verdict") == "uncertain":
        return "agent", f"Prove what the verifier couldn't (full send){gtag}: {'; '.join(v.get('unproven') or [])[:300]}", None
    if v["phase"] == "fix":
        return "agent", f"Fix verification defects (round {v['round']}/{VERIFY_MAX_ROUNDS}){gtag}: {why}", None
    if v["verdict"] == "pass":
        return "agent", f"Re-verify changes (new commits since verified {(v.get('sha') or '')[:7]})", None
    return "agent", f"Re-verify after fixes (round {v['round'] + 1}/{VERIFY_MAX_ROUNDS})", None


def _check_pipeline(mr):
    st = (mr.get("head_pipeline") or {}).get("status")
    if st in (None, "success", "manual", "skipped"):
        return None
    if st in ("running", "pending", "created", "waiting_for_resource", "preparing", "scheduled"):
        return "ci", f"pipeline {st}", None
    return "agent", f"Fix CI (pipeline {st}: {mr['head_pipeline']['web_url']})", None


def _check_threads(mr):
    ds = unresolved(mr)
    todo = [d for d in ds if awaiting_me(d)]  # a bot's unanswered finding is work too, not an answer
    if ds and not todo:  # we replied last on every one: the reviewer has to re-review
        return "reviewers", f"{len(ds)} threads answered, waiting on reviewer re-review", None
    if todo or mr.get("blocking_discussions_resolved") is False:  # GitLab's flag catches what the first-note test misses
        return "agent", f"Resolve MR Threads ({len(todo) or 'GitLab says some'} unresolved)", None
    return None


def _check_metadata(step, mr, ws, milestone):
    """Build the forge edit only for a review assignment, milestone or draft transition."""
    iid, proj = mr["iid"], ws["project"]
    github = ws.get("forge") == "github"
    repo_ref = forge_repo(proj)
    upd = ["gh", "pr", "edit", str(iid), "-R", repo_ref] if github else ["glab", "mr", "update", str(iid), "-R", repo_ref]
    if step == "review_bot":
        bot = repo_bot(proj)
        if not bot:
            return None
        assignees = {u["username"] for u in mr["assignees"]}
        reviewers = {u["username"] for u in mr["reviewers"]}
        if bot in assignees and bot in reviewers:
            return None
        flags = (["--add-assignee", bot, "--add-reviewer", bot] if github
                 else ["--assignee", f"+{bot}", "--reviewer", f"+{bot}"])
        return "greenlight", f"assign {bot} as assignee + reviewer", upd + flags
    if step == "milestone":
        if mr.get("milestone"):
            return None
        if not milestone:
            return "me", "which milestone? latest active release is ambiguous", None
        return "greenlight", f"set milestone {milestone['title']}", upd + ["--milestone", milestone["title"]]
    if not mr["draft"]:
        return None
    ready = ["gh", "pr", "ready", str(iid), "-R", repo_ref] if github else upd + ["--ready"]
    if intents(ws, mr)["stay_draft"]:
        return "me", "goal says keep draft but everything else is green: take it out of draft?", ready  # the card's Mark ready runs it
    if not repo_auto_ready(lifecycle_opts(proj)):
        return "me", "everything is green: mark ready for review?", ready
    return "greenlight", "mark ready for review", ready


def _blocked_merge(mr, opts):
    st = mr.get("detailed_merge_status")
    if st == "need_rebase":
        if "auto_rebase" in opts:
            return "agent", "Rebase Branch (behind target branch)", None
        return "me", "GitLab needs a rebase to merge (no conflict): rebase it?", None
    if st in ("ci_must_pass", "ci_still_running", "checking", "unchecked", "preparing"):
        return "ci", f"merge status {st}", None
    if st == "merge_request_blocked" and mr.get("_blocked_by"):
        return "dependency", "waiting on " + ", ".join(f"!{i}" for i in mr["_blocked_by"]) + " to merge first", None
    if st == "blocked_status":
        return "me", "GitHub blocks the merge (branch protection): check the PR", None
    return "me", f"not mergeable: {st}", None


def _audited_merge(ws, mr, merge, *, full_send=False):
    """Every unattended route must pin both the reviewed head and the audited base."""
    import audit  # noqa: PLC0415

    proj, iid, base = ws["project"], mr["iid"], mr.get("target_branch")
    github = ws.get("forge") == "github"
    v = audit.merge_verdict(ws, mr)
    if v.get("closed"):
        return "done", "already merged or closed", None
    pin = ([sys.executable, str(Path(__file__).resolve().with_name("audit.py")), "checked-merge", "github" if github else "gitlab",
            proj, str(iid), base, mr["sha"], v["target_oid"], *merge]
           if mr.get("sha") and base and v.get("target_oid") else None)
    if v.get("pending"):
        return "ci", f"automerge waits on the semantic audit of {(mr.get('sha') or '')[:8]}", merge  # the user can still click Merge
    if not v.get("ok") or not pin:
        manual_pin = merge + ["--match-head-commit" if github else "--sha", mr["sha"]] if mr.get("sha") else merge
        return "me", f"automerge held by the semantic audit: {audit.summary(v)}. Merge anyway?", pin or manual_pin
    via = " (full send)" if full_send else ""  # guard_merge rechecks membership before acting
    return "greenlight", f"merge (semantic audit passed){via}", pin


def _merge_approval(ws, mr, opts, merge):
    """Decide who may merge after the forge, hold and base checks have all passed."""
    proj = ws["project"]
    if not repo_human_approval(opts) or set(mr.get("_approved_by", [])) - {_me(), repo_bot(proj)}:
        if not repo_auto_merge(opts):
            return "me", "approved and mergeable: merge it?", merge
        return _audited_merge(ws, mr, merge)

    keys = [s["key"] for s in lifecycle_doc(proj)["stages"]]
    before = keys[:keys.index("merge")] if "merge" in keys else keys
    checks = [k for k in before if k not in BUILTIN or k == "verified"]
    if "automerge" in opts and repo_auto_merge(opts) and checks:
        return _audited_merge(ws, mr, merge)

    # With no required reviewer, the user's own merge can supply the human signoff.
    explicit = opt_val(opts, "human_approval").strip().lower() == "true"
    yours = not approvals_needed(mr) and not explicit
    if yours and _full_send_may_merge(ws, mr, proj, checks):
        return _audited_merge(ws, mr, merge, full_send=True)
    if "solo" in opts:
        return "me", "mergeable, and nobody else reviews this repo: review it, then merge?", merge
    if not yours:
        return "reviewers", "mergeable but no human approval yet (only a bot or you approved)", None
    return "me", "mergeable, nothing blocks it: merge it?", merge


def _check_merge(mr, ws):
    if hold := (ws.get("_campaign") or {}).get("hold"):  # campaigns.py: an upstream member in another repo lands first
        return ("me" if ws["_campaign"].get("ask") else "dependency"), hold, None
    proj, iid = ws["project"], mr["iid"]
    opts = lifecycle_opts(proj)
    if mr.get("detailed_merge_status") != "mergeable":
        return _blocked_merge(mr, opts)

    github = ws.get("forge") == "github"
    how = repo_merge_method(proj, opts)
    repo_ref = forge_repo(proj)
    merge = (["gh", "pr", "merge", str(iid), "-R", repo_ref, f"--{how}"] if github
             else ["glab", "mr", "merge", str(iid), "-R", repo_ref, "--yes"] + ([f"--{how}"] if how != "merge" else []))
    if intents(ws, mr)["is_held"]:
        return "me", "mergeable, but the goal says hold: merge now?", merge  # yes runs it (the card's Merge button too)
    base, default = mr.get("target_branch"), mr.get("_default_branch") or _repo_default_branch(ws.get("path"))
    if default and base != default and "merge_any_base" not in opts:
        # a stacked PR: it lands with (or after) its base, never auto-merged into a side branch
        if mr.get("_base_mr"):
            return "dependency", f"targets {base}: waiting on {ref(ws.get('forge'), mr['_base_mr'])} to merge first", None
        return "me", f"mergeable into {base}, not {default}: merge it by hand?", None
    return _merge_approval(ws, mr, opts, merge)


def check(step, mr, ws, milestone):
    """Return None if the step passes, otherwise (owner, action, command or None)."""
    if step not in BUILTIN:
        return _check_custom(step, mr, ws)
    if step == "ci_green":
        return _check_pipeline(mr)
    if step == "no_conflicts":
        if mr.get("_forge") == "github" and mr["has_conflicts"] is None:
            return "ci", "Waiting for GitHub to check for conflicts", None
        return ("agent", "Rebase Branch (merge conflicts)", None) if mr["has_conflicts"] else None
    if step == "verified":
        return _check_verify(ws["project"], mr, ws)
    if step in ("review_bot", "milestone", "ready"):
        return _check_metadata(step, mr, ws, milestone)
    if step == "threads":
        return _check_threads(mr)
    if step == "approved":
        # GitLab's status names only its first blocker (a dependency MR hides not_approved): check the count too
        if mr.get("detailed_merge_status") in ("not_approved", "requested_changes") or mr.get("_approvals_left"):
            return "reviewers", "waiting on approvals", None
        return None
    if step == "merge":
        return _check_merge(mr, ws)
    return None  # an existing MR satisfies mr_open


def _step_result(proj, step, hit, name):
    owner, action, cmd = hit
    out = {"step": step, "owner": owner, "action": action, "cmd": cmd, "lifecycle": name}
    if step not in BUILTIN:
        stage = next((s for s in lifecycle_doc(proj)["stages"] if s["key"] == step), None)
        if stage and stage.get("phase"):
            out["phase"] = stage["phase"]
    return out


def _parked_step(ws, mr):
    goal = intents(ws, mr)
    snooze = goal["revisit_date"]
    if PLAN_RE.match(ws["goal"]):
        return {"step": "plan", "owner": "parked", "action": "being planned in the Plan view", "hidden": True}
    if (pause := goal.get("paused_on")) and pause[1] not in ("merged", "closed"):  # a forge that can't say keeps it parked
        return {"step": "parked", "owner": "parked", "action": f"parked until {ref(ws.get('forge'), pause[0])} merges", "auto": True}
    if mr and mr["state"] in ("merged", "closed"):
        return None
    if goal["is_parked"]:
        return {"step": "parked", "owner": "parked", "action": "parked until you unpark it", "hidden": True}
    if (snooze and snooze > time.strftime("%Y-%m-%d")
            and (ws.get("_revisit", {}).get("resumes_work") or REVISIT_RE.search(said(ws, mr or {})))):
        return {"step": "parked", "owner": "parked", "action": f"parked until {snooze}", "auto": True}
    return None


def _goal_step(ws, milestone, name, steps):
    """A branch without an MR can still have custom work ahead of the mr_open stage."""
    if ws.get("branch_gone"):
        return {"step": "done", "owner": "done", "action": "its branch was deleted on the remote, so the change is over: cleanup.py removes it if its commits are on the remote, else delete it yourself"}
    if ws["branch"].startswith("auto-") and not ws["goal"]:
        return {"step": "automation", "owner": "me", "action": "automation run with no MR: delete?"}
    if not ws["goal"]:
        return {"step": "goal", "owner": "me", "action": "no MR and no goal: what's this workspace for?"}
    if AUTOMATION_RE.search(ws["goal"]):
        return {"step": "freeform", "owner": "working", "action": "run by an Orca automation"}
    if GOAL_MET_RE.match(ws["goal"]):
        return {"step": "done", "owner": "done", "action": f"{ws['goal'][:200]}: cleanup.py removes it once nothing on it can be lost"}
    if "mr_open" in steps:
        for step in steps[:steps.index("mr_open")]:
            if step not in BUILTIN and (hit := check(step, None, ws, milestone)):
                return _step_result(ws["project"], step, hit, name)
    return {"step": "freeform", "owner": "agent", "action": f"work toward goal: {ws['goal']}"}


def _review_step(mr, me):
    if me in mr.get("_approved_by", []):
        return {"step": "done", "owner": "done", "action": "approved by me: remove workspace"}
    mine = [d for d in unresolved(mr) if d["notes"][0]["author"]["username"] == me]
    if not mine and not mr.get("_can_approve", True):
        return {"step": "review", "owner": "reviewers", "action": "your commits are in it: you can't approve, waiting on others"}
    if not mine:
        return {"step": "review", "owner": "me", "action": "review it"}
    if any(awaiting_me(d) for d in mine):
        return {"step": "review", "owner": "me", "action": "author replied on your threads: re-review"}
    return {"step": "review", "owner": "author", "action": f"{len(mine)} of your threads open, waiting on author"}


def evaluate(ws, mr, milestone):
    """Resolve the first applicable lifecycle step, including who should act on it."""
    if parked := _parked_step(ws, mr):
        return parked
    name, steps = lifecycle(ws["project"])
    if not mr:
        return _goal_step(ws, milestone, name, steps)
    pre, post = split_merge(steps)
    me = _me()
    if mr["state"] == "merged" and mr["author"]["username"] == me:
        for step in post:  # your own steps after the merge (deploy, verify): signoff/label/check only, the MR is done
            if step not in BUILTIN and (hit := check(step, mr, ws, milestone)):
                return _step_result(ws["project"], step, hit, name)
    if mr["state"] in ("merged", "closed"):
        return {"step": "done", "owner": "done", "action": f"MR {mr['state']}: cleanup.py removes it"}
    if mr["author"]["username"] != me:
        return _review_step(mr, me)
    if hit := stack_step(ws, mr):  # stacks.py: its parent merged (or the stack is malformed), before any other step
        return _step_result(ws["project"], "no_conflicts", hit, name) | {"cascade": mr["_cascade"]["phase"]}
    for step in pre:
        if hit := check(step, mr, ws, milestone):
            return _step_result(ws["project"], step, hit, name)
    return {"step": "merge", "owner": "ci", "action": f"all steps green, waiting on {'GitHub' if ws.get('forge') == 'github' else 'GitLab'}",
            "lifecycle": name}


_SCAN_BRANCH_INFO = threading.local()


def _batch_repo_branch_info(rows):
    """Per-repo batched git config + for-each-ref for lookup_branch() and upstream_gone() during a scan."""
    repo_sample: dict[str, str] = {}
    for r in rows:
        rid, path = r.get("repo_id"), r.get("path") or ""
        if rid and path and rid not in repo_sample and os.path.isdir(path):
            repo_sample[rid] = path
    if not repo_sample:
        return {}

    def _one_repo(item):
        rid, path = item
        upstreams: dict[str, str] = {}
        gone: dict[str, bool] = {}
        try:
            cfg = subprocess.run(
                ["git", "-C", path, "config", "--get-regexp", r"^branch\..*\.merge$"],
                capture_output=True, text=True, timeout=15,
            )
            if cfg.returncode in (0, 1):
                for line in cfg.stdout.splitlines():
                    k, _, v = line.partition(" ")
                    if k.startswith("branch.") and k.endswith(".merge"):
                        upstreams[k[7:-6]] = v.strip().removeprefix("refs/heads/")
            refs = subprocess.run(
                ["git", "-C", path, "for-each-ref", "--format=%(refname:short)\t%(upstream:track)", "refs/heads/"],
                capture_output=True, text=True, timeout=15,
            )
            if refs.returncode == 0:
                for line in refs.stdout.splitlines():
                    br, _, track = line.partition("\t")
                    if br:
                        gone[br] = track.strip() == "[gone]"
        except (OSError, subprocess.SubprocessError):
            return rid, None
        return rid, (upstreams, gone)

    items = list(repo_sample.items())
    if len(items) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(items))) as ex:
            results = list(ex.map(_one_repo, items))
    else:
        results = [_one_repo(items[0])]
    return {rid: data for rid, data in results if data is not None}


def upstream_gone(r):
    """The branch was pushed and its remote branch has since been deleted (as of the checkout's last `fetch --prune`,
    which cleanup.py runs). Merged or abandoned on the forge: either way the change is over."""
    if not os.path.isdir(r["path"]):
        return False
    cache = getattr(_SCAN_BRANCH_INFO, "by_repo", None)
    if cache and (entry := cache.get(r.get("repo_id"))):
        gone_map = entry[1]
        if r["branch"] in gone_map:
            return gone_map[r["branch"]]
    p = subprocess.run(["git", "-C", r["path"], "for-each-ref", "--format=%(upstream:track)", f"refs/heads/{r['branch']}"],
                       capture_output=True, text=True)
    return p.stdout.strip() == "[gone]"


def lookup_branch(r):
    """(head branch to find r's MR/PR by, whether a finished one found by that name is trusted). The branch it pushes to
    (branch.<b>.merge) unless that's the default branch: a worktree made from origin/main tracks main, and a PR whose head
    is main is never this workspace's (a fork's main could be one), so its own name, untrusted (holds_tip checks the
    commits). No upstream, or not local: its own name, trusted as always."""
    if not os.path.isdir(r.get("path") or ""):
        return r["branch"], True
    cache = getattr(_SCAN_BRANCH_INFO, "by_repo", None)
    if cache and (entry := cache.get(r.get("repo_id"))):
        upstream = entry[0].get(r["branch"], "")
    else:
        upstream = ade_common.git(r["path"], "config", f"branch.{r['branch']}.merge").removeprefix("refs/heads/")
    if upstream and upstream in (r.get("_base_branch") or _repo_default_branch(r["path"]), "main", "master"):
        return r["branch"], upstream == r["branch"]
    return upstream or r["branch"], True  # no upstream (or not a checkout git can read): its own name, as always


def holds_tip(r, mr):
    """The MR/PR is this branch's work: its head is the local tip, or one holds the other with that commit not on the
    default branch, or the head is behind the tip and the branch's own work put it there (a follow-up after a merge-commit
    or fast-forward merge: _own_reflog has the head, where a reused name made from main at that head has it only as its
    creation); else the tip is, or is behind, a commit it was pushed with (GitLab's versions: it rebases before merging;
    GitHub's commits: a suggestion or "Update branch" made on the forge) that isn't on the default branch. A listed commit
    behind the tip counts only when _own_reflog has it too, on the default branch or not (a follow-up after GitLab
    rebased the head, or after "Update branch" and a merge commit): a reused name built on an old PR's first commit
    would otherwise match. ponytail: no default branch: the tip only; reflogs expire
    (90 days); GitHub lists at most 250 commits."""
    path, tip = r["path"], ade_common.git(r["path"], "rev-parse", "--verify", "-q", f"refs/heads/{r['branch']}")
    default = next((ref for b in (r.get("_base_branch"), _repo_default_branch(path), "main", "master") if b and
                    ade_common.git(path, "rev-parse", "--verify", "-q", ref := f"refs/remotes/origin/{b}")), None)
    anc = lambda a, b: subprocess.run(bins.argv(["git", "-C", path, "merge-base", "--is-ancestor", a, b]),
                                      capture_output=True, timeout=30).returncode == 0
    off_default = lambda a, b: bool(default) and anc(a, b) and not anc(a, default)
    was_at = lambda h: h in _own_reflog(path, r["branch"])
    sha = mr.get("sha")
    if not tip or sha and (tip == sha or off_default(tip, sha) or off_default(sha, tip) or
                           bool(default) and anc(sha, tip) and was_at(sha)):
        return bool(tip)
    if r["forge"] == "gitlab":
        heads = [v.get("head_commit_sha") for v in gl(f"projects/{pid(r['project'])}/merge_requests/{mr['iid']}/versions?per_page=100")]
    else:
        heads = [c["sha"] for page in gh("api", *_gh_host_flags(r["project"]), "--paginate", "--slurp",
                                         f"repos/{r['project']}/pulls/{mr['iid']}/commits?per_page=100")
                 for c in page]
    return any(h and (tip == h or off_default(tip, h) or bool(default) and anc(h, tip) and was_at(h)) for h in heads)


def _made_commit(gs):
    """A reflog subject for a commit this branch made: a commit (amend, merge, initial), revert, am, cherry-pick, a rebase
    or `pull --rebase` that finished, or a merge or pull that made a merge commit. Never a fast-forward, fetch, push,
    update-ref, reset or rename: those move it to a commit made elsewhere (main's head, for a reused name)."""
    return (gs.startswith(("commit", "revert:", "am:")) or gs.startswith("cherry-pick:") and gs != "cherry-pick: fast-forward"
            or gs.startswith(("rebase", "pull")) and "(finish)" in gs or gs.startswith(("merge ", "pull")) and "Merge made" in gs)


def _own_reflog(path, branch):
    """Commits this branch made, from its reflog since it was last (re)made: `git checkout -B`, `branch -f`, `worktree add
    -B` and `reset` keep an old branch's entries, so a name reused that way would otherwise own its last PR's head.
    ponytail: a forge-made head (GitHub's "Update branch") fast-forwarded into and then merged with a merge commit isn't
    found once a follow-up is committed; a `git rebase` with nothing of its own onto an old PR's fast-forward-merged head
    is."""
    out = ade_common.git(path, "reflog", "--format=%H%x09%gs", f"refs/heads/{branch}") or ""
    own = set()
    for ln in out.splitlines():  # newest first
        h, _, gs = ln.partition("\t")
        if gs.startswith(("branch: Created", "branch: Reset", "reset:")):
            break
        if h and _made_commit(gs):
            own.add(h)
    return own


CODEX_TOOL_ROW = re.compile(r"• (?:Ran|Explored|Edited|Read|Searched|Called|Waited|Added|Deleted|Updated Plan|Listed)\b")
COMPLETE_RE = re.compile(r"^(?:I )?(?:Done|Fixed|Added|Updated|Implemented|Completed|Resolved|Built|Verified|Repaired|Refactored|Wrote|Ran|Finished|Changes complete|Tests passed|"
                         r"(?:The (?:fix|changes|work|task)|Everything) (?:is|are) (?:in place|done|complete|ready))\b", re.I)
SUGGESTION_RE = re.compile(r"(?:^|[.!]\s+)(?:(?:Suggested\s+next\s+step|Next):|I\s+(?:suggest|recommend))\s+\S", re.I | re.M)
HANDOFF_HOLD_RE = re.compile(r"\b(?:blocked|paused|a?waiting|await|wait (?:for|on|until)|needs?|permission|approval|sign(?:s|ed)?[ -]?off|"
                             r"authori[sz](?:e|ation)|consent|confirmation|require[ds]?|must be granted)\b|"
                             r"(?:^|[.!:;,—–-]\s+|⚠\ufe0f?\s*|\b(?:and|but|then)\s+|"
                             r"\bafter\s+(?=your\b[^.!?]{1,100}\b(?:I|we)(?:\s+(?:will|can)|['’]ll)\b)|"
                             r"\b(?:pending|until|without|(?:only|proceed|continue|resume|(?:will|can|['’]ll)\s+[^.!?]{1,100}) after)\s+(?=your\b))"
                             r"(?:do(?: not|n['’]t)|wait|hold|allow|grant|accept|"
                             r"click|tap|paste|enter|type|press|send|provide|"
                             r"your (?:action|response|choice|turn|consent|help|feedback|selection|preference|vote|review|instructions|reply|green light))\b", re.I)


def _handoff_request(text):
    # A wrap in “per your instructions” or “your review comments” doesn't start a directive.
    text = re.sub(r"\b(per|addressed|applied|used|your)\s*\n\s*(?=(?:your|review)\b)", r"\1 ", text, flags=re.I)
    # Keep a wrapped “Do not” directive distinct from “tests that do not …”.
    text = re.sub(r"\b(that|which)\s+(?=do(?:n['’]t)?\b)", r"\1 ", text, flags=re.I)
    text = re.sub(r"\bdo\s+not\b", "do not", text, flags=re.I)
    rows = [line.strip().lstrip("⚠️ ") for line in text.splitlines()]
    report = " ".join(rows)
    # A hard wrap can split a word. Keep the surrounding rows for phrases like "must be granted".
    joined = [a + b for a, b in zip(rows, rows[1:])]
    contextual = [" ".join([*rows[:i], pair, *rows[i + 2:]]) for i, pair in enumerate(joined)]
    # “You can” may wrap. A directive can also start on its own row without punctuation above it.
    return (re.search(r"\byou\b(?!\s+can\b)", report, re.I)
            or any(REPLY_ASKS_RE.search(x) or DIRECTIVE_RE.search(x) or HANDOFF_HOLD_RE.search(x) or ade_common.ASK_RE.search(x)
                   for x in [report, *rows, *joined, *contextual]))


def _final_message(ag, visible):
    """The rows of the agent's last message above its input box (visible[-1]), without the rows printed after it
    (Claude's "· done" line; Codex's work time and quota notices). [] when the last thing shown isn't a message."""
    end = ade_common.reply_end(visible, len(visible) - 1)
    while end > 0 and (re.match(r"\s*(?:Worked for\b|⚠)", visible[end - 1])
                       or (ag.get("type") == "claude" and " · done " in visible[end - 1])):
        if _handoff_request(visible[end - 1]):  # a warning can itself require input
            return []
        end = ade_common.reply_end(visible, end - 1)
    rows = visible[:end]
    if ag.get("type") == "codex":
        start = max((i for i, x in enumerate(rows) if x.startswith("• ")), default=None)
        if start is None or any(x.startswith(("›", "■")) for x in rows[start:]):  # you wrote, or stopped it, since
            return []
        tool = CODEX_TOOL_ROW.match(rows[start]) and any(x.lstrip().startswith("└") for x in rows[start + 1:start + 3])
        msg = [] if tool else rows[start:]
        end = len(msg)
        if end and msg[-1].strip() == "Next: none":
            end -= 1
        if end >= 2 and msg[end - 1].endswith("?"):
            # Rejoin a word only inside a known push question. A lost space in the lead could hide a directive.
            width, tail = ade_common.pane_width(msg[:end]), msg[end - 1]
            for i in range(end - 2, -1, -1):
                left = msg[i]
                if not (rest := ade_common.wrapped_rest(left, tail, width)):
                    break
                tail = left + rest
                prefix = left.strip().removeprefix("• ")
                ask = PUSH_ASK_RE.fullmatch(prefix + rest)
                if ask and len(prefix) > len(ask["lead"] or ""):
                    msg[i:end] = [tail]
                    break
        return msg
    out: list[str] = []
    for line in reversed(rows):
        out.insert(0, line)
        if not line.startswith("  "):
            break  # the message's first row
    return out


def _completed_handoff(ws, visible):
    """A model can mistake a completed handoff to the builder for an interactive prompt."""
    ag, nxt, mr = ws["agent"], ws["next"], ws.get("mr") or {}
    if nxt.get("owner") != "agent" or ag.get("state") != "done" or ag.get("asking") or ag.get("shells") or ag.get("external"):
        return False
    raw = _final_message(ag, visible)
    if ag.get("type") == "codex" and len(raw) >= 2 and raw[-1].strip() == "Next: none":
        # The ADE keeps no transcript for Codex: its last message on screen is the whole reply.
        text = " ".join(x.strip().removeprefix("• ") for x in raw[:-1] if x.strip())
        return _full_send_push_question(ws, text)
    reply = (ag.get("said") or "").strip()
    if ag.get("type") == "claude" and nxt.get("step") != "verified":
        if not raw or not raw[0].startswith(("⏺ ", "● ")):  # a hard wrap can hide a request above the last row
            return False
        msg = [x.strip() for x in raw]
        msg[0] = msg[0][2:].lstrip()
        text = " ".join(msg)
        completed = COMPLETE_RE.match(text) or re.match(r"(?:(?:I )?pushed|(?:All )?(?:tests|checks) passed)\b", text, re.I)
        # A suggested follow-up can't dismiss a request in the report or the transcript.
        report = "\n".join(msg)
        return bool(completed and SUGGESTION_RE.search(report) and "/goal Fix the verifier's defects" not in text
                    and not _handoff_request(report) and not _handoff_request(reply))
    shown = ag.get("type") == "codex" or (ag.get("type") == "claude" and len(visible) >= 3 and " · done " in visible[-2])
    msg = [x.removeprefix("● ").strip().removeprefix("• ") for x in raw] if shown else []
    v = mr.get("verify") or {}
    marker = rf"Next: /goal Fix the verifier's defects on PR #{re.escape(str(mr.get('iid')))}\b"
    at = next((i for i in range(len(msg) - 1, -1, -1) if msg[i].startswith("Next:")), len(msg))
    # a narrow pane wraps the handoff line onto indented rows of its own (a later reply starts with its own bullet)
    end = next((i for i in range(at + 1, len(msg)) if not raw[i][:1].isspace() or raw[i].lstrip().startswith("•")), len(msg))
    nxt_row = " ".join(msg[at:end])
    if not reply and nxt_row and not any("?" in x for x in msg):
        # The ADE can retire the final reply before a sibling finishes verification, and keeps none for Codex.
        reply = "\n".join([*msg[:at], nxt_row, *msg[end:]])
    lines = [x.strip() for x in reply.split("\n") if x.strip()]
    # a report names its defects in any words; a question or an imperative sentence asks you something. The handoff
    # line itself names the fix, not a question, and must name this PR, from a transcript or the screen alike
    if (nxt.get("step") != "verified" or "?" in reply
            or not lines or not (m := re.match(marker, lines[-1]))
            or DIRECTIVE_RE.search(" ".join([*lines[:-1], lines[-1][m.end():]]))):  # rows after Next: too (joined as its wrap)
        return False
    import fullsend  # noqa: PLC0415
    return (mr.get("role") == "author" and v.get("phase") == "fix" and v.get("verdict") == "fail"
            and not v.get("stale") and bool(v.get("sha")) and v["sha"] == mr.get("sha") and fullsend.is_member(ws))


# a statement before a push question can still hand the user a decision
# (an imperative sentence, or one that names your part; "whether", "approval" or "a decision" alone is report wording)
DIRECTIVE_RE = re.compile(r"(?:^|[.!:;]\s+)(?:please|choose|pick|select|decide|confirm|approve|review|sign off|reply|answer|respond|tell|let me)\b|"
                          r"\b(?:your (?:decision|approval|answer|input|call|go-ahead|sign-off|ok)|needs? (?:you|your|approval|sign-off)\b|"
                          r"(?:must|need to|have to) (?:confirm|approve|review|decide|choose|pick)|not sure|unsure|whether\b[^.]*\bor\b(?! not)|"
                          r"wait(?:ing)? (?:for|on) (?:you|your)|(?:if|once|when) you (?:approve|agree|decide|confirm|choose))\b", re.I)
# REPLY_ASKS_RE without its bare "confirm"/"approve": "tests confirm the fix" before a push question is a report
LEAD_ASKS_RE = re.compile(r"\?|\b(?:tell me|let me know|your call|you decide|up to you|should I|shall I|do you want|want me to|"
                          r"which (?:one|option|way)|or I can)\b", re.I)
PUSH_ASK_RE = re.compile(r"(?P<lead>.*[.!:]\s+)?(?:Waiting for confirmation to proceed with the rebased history\.|"
                         r"(?:Should I|May I|Can I|Do you want me to|Would you like me to) (?:force-push the rebased branch|push"
                         r"(?: (?:it|this|these commits|the commits|the changes|the branch|the rebased branch))?)(?: now)?\?)", re.I | re.S)


# all a reply may say after its push question: a thank-you, nothing that could be another request
SIGN_OFF_RE = re.compile(r"(?:thanks|thank you|cheers)(?: (?:again|so much|for (?:your|the) (?:help|input|patience|time|review)"
                         r"(?: earlier)?))?[.!]*", re.I)


def push_only(question, said=""):
    """The question, and the reply it ends (or comes before a bare thank-you in), ask nothing but push approval (Full send
    gives that). Read flattened, so the scan and the ping read a reply alike."""
    question, said = (re.sub(r"\s*Next: none$", "", " ".join(str(x or "").split())).strip() for x in (question, said))
    ask = PUSH_ASK_RE.fullmatch(question)
    at = said.rfind(question) if question else -1
    before, after = (said[:at].strip(), said[at + len(question):].strip()) if at >= 0 else (said, "")
    rest = [before, (ask["lead"] or "").strip() if ask else ""]
    return (bool(ask) and not any(LEAD_ASKS_RE.search(x) or DIRECTIVE_RE.search(x) for x in rest)
            and (not after or bool(SIGN_OFF_RE.fullmatch(after))))


def _full_send_push_question(ws, question):
    """A completed push-only question can yield to a gated publish turn. Never answer a live prompt."""
    ag = ws["agent"]
    said, question = (re.sub(r"\n\s*Next: none$", "", (x or "").strip()).strip() for x in (ag.get("said"), question))
    if (not push_only(question, said) or ws["next"]["owner"] != "agent" or ag.get("state") != "done" or ag.get("asking")
            or ag.get("shells") or ag.get("external")):  # it asks something else too
        return False
    import fullsend  # noqa: PLC0415
    import orchestrate  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    key = (fullsend.entry(ws) or {}).get("card")
    if not key:
        return False
    plan = orchestrate._recover_local({**ws, "card": key}, ws_state.load(key))  # a scan keys its rows after this overlay
    rewrite = re.search(r"rebased\s+(?:history|branch)", question, re.I)
    return bool(plan and plan.get("publish") and not (plan.get("fast_forward") and rewrite))


def _rebase_question(row, terminals):
    """Display a stopped Codex turn's choice without turning it into an answerable terminal prompt."""
    ag = row.get("agent") or {}
    if ag.get("state") not in ("waiting", "done") or ag.get("type") != "codex" or not ag.get("pane_key"):
        return
    term = next((t for t in terminals.get(row["id"], [])
                 if f"{t.get('tabId')}:{t.get('leafId')}" == ag["pane_key"]), None)
    if not term or not term.get("handle"):
        return
    try:
        tail = orca("terminal", "read", "--terminal", term["handle"], "--limit", "60", "--join-wrapped")["terminal"]["tail"]
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        return
    if not isinstance(tail, str | list):
        return
    lines = [ade_common.screen_line(str(line)).rstrip() for line in (tail.splitlines() if isinstance(tail, str) else tail)]
    row["rebase"].pop("question", None)
    if question := _last_rebase_choice(lines):
        row["rebase"]["question"] = question


def _last_rebase_choice(lines):
    """Only keep the latest turn. A composer with a footer or placeholder is still unsent."""
    for i in range(len(lines) - 1, -1, -1):
        text = lines[i]
        if text.startswith("› "):
            # A bordered composer separates the draft from its status line with a rule instead of a blank.
            under = ["" if ade_common.CLOSE_RE.fullmatch(line.strip().replace(" ", "")) else line
                     for line in lines[i + 1:]]
            if any(line.startswith(("›", "• ")) for line in under):
                return ""
            if not ade_common.PLACEHOLDER_RE.fullmatch(text[2:]) and ade_common._codex_footer(under, True) == len(under):
                return ""
        if text.startswith("? ") and text != "? for shortcuts":
            break
    else:
        return ""
    parts, width = [text[2:]], ade_common.pane_width(lines)
    for prev, line in zip(lines[i:], lines[i + 1:], strict=False):
        if line.startswith(("• ", "›")):
            break
        if line.startswith("  • "):
            parts.append(line.strip())
        elif line.startswith("  "):
            parts[-1] += " " + line.strip()
        else:
            parts[-1] += ade_common.wrapped_rest(prev, line, width)
    if len(parts) >= 3 and parts[0].endswith("?"):
        each = 4000 // len(parts) - 4  # for display: a narrow pane's choices, whole; a long one keeps both ends
        parts = [p if len(p) <= each else f"{p[:each // 3]} … {p[-(each - each // 3 - 3):]}" for p in parts]
        return ade_common.clean_prompt_str(" ".join(parts))
    return ""


def screen(ws, terminals):
    """What the workspace's newest agent terminal shows (ade_common.agent_state over its last 60 lines), or None."""
    agent_type, pane = canonical_agent(ws["agent"].get("type")), ws["agent"].get("pane_key")
    if ws["agent"].get("state") in ("working", "waiting") and not pane:
        return None  # another same-type session cannot prove this agent is done or has answered its prompt
    terms = sorted((t for t in terminals.get(ws["id"], []) if
                    (f"{t.get('tabId')}:{t.get('leafId')}" == pane if pane else
                     t.get("agentIdentity") and (not agent_type or canonical_agent(t["agentIdentity"]) == agent_type))),
                   key=lambda t: t.get("lastOutputAt") or 0, reverse=True)
    if not terms:
        return None
    ws["agent"]["terminal"] = terms[0]["handle"]
    try:
        tail = orca("terminal", "read", "--terminal", terms[0]["handle"], "--limit", "60")["terminal"].get("tail", "")
    except Exception:
        return None
    lines = tail.splitlines() if isinstance(tail, str) else [str(x) for x in tail]
    seen = ade_common.agent_state(lines, ws["agent"].get("type") or terms[0].get("agentIdentity") or "")
    shown = ade_common._trim_tail(lines)  # use the same view of the composer as the state classifier
    seen["spinner"] = ade_common.spinner_above(shown)  # agy's under a wrapped tray row: only this and the model see it
    rows = [x.rstrip() for x in shown if (t := x.strip()) and t.lower() != "? for shortcuts"]  # indents kept: see below
    visible = [x for x in rows[:ade_common.footer_start(rows)]  # the input box, not the status line under it
               if (t := x.strip()) == "┃" and agent_type == "opencode" or not re.fullmatch(r"[│┃|\s─━═\-–—╭╮╰╯]+", t)]
    if seen["state"] in ("finished", "waiting_for_user") and visible:
        prompt = visible[-1].strip()
        inner = ade_common.BOX_RE.sub("", prompt).strip() if ade_common.BOX_RE.search(prompt) else prompt
        idle_prompt = not ade_common.spinner_above(shown) and not visible[-1][:1].isspace() and (  # running; a draft's
            # indented "  > " line; a picker's row: none of them is an empty box
            (prompt == "┃" and agent_type == "opencode") or
            (inner[:1] in "❯›>" and not ade_common.OPTION_RE.match(inner) and not ade_common.draft(shown)))
        if (seen["state"] == "waiting_for_user" and seen.get("provider") != "local" and not seen.get("ask") and idle_prompt
                and (prompt in ("❯", "›") or inner[:1] in "❯›" and ade_common.PLACEHOLDER_RE.match(inner[1:].strip()))
                and _completed_handoff(ws, visible)):
            seen["state"] = "finished"
        seen["idle_prompt"] = bool(idle_prompt)
        if agent_type == "codex" and idle_prompt and not seen.get("ask"):
            # the ADE keeps no transcript for Codex: the reply it ended its turn on is its last message on screen
            seen["reply"] = "\n".join(x.strip().removeprefix("• ") for x in _final_message(ws["agent"], visible)).strip()
        if len(visible) >= 2:
            seen["idle_complete"] = bool(idle_prompt and COMPLETE_RE.match(visible[-2].strip()))
    ws["agent"]["screen"] = {k: seen[k] for k in ("state", "prob", "provider")}
    if seen["state"] == "rate_limited" and seen["prob"] >= SURE:
        note_limit(agent_type or terms[0].get("agentIdentity"), lines, terms[0].get("lastOutputAt"),
                   terms[0].get("handle") or "", model=ws["agent"].get("model"), subscription=terms[0].get("subscription"),
                   session=terms[0].get("session"))
        if user_reply := ade_common.extract_last_user_reply(lines):
            ws["agent"]["user_reply"] = user_reply
        else:
            ws["agent"].pop("user_reply", None)
    else:
        ws["agent"].pop("user_reply", None)
    if seen.get("ask"):
        ws["agent"]["asking"] = seen["ask"]
    else:
        # A push reply cannot supersede a pending command. Other replies can replace stale commands.
        kind = (ws["agent"].get("asking") or {}).get("kind")
        keep_command = kind == "command" and seen["state"] == "waiting_for_user" and push_only(seen.get("reply"))
        if ws["agent"].get("state") != "waiting" or not (kind == "question" or keep_command):
            ws["agent"].pop("asking", None)
    return seen


def note_limit(agent, lines, out_ms=None, pane="", *, model=None, subscription=None, session=None):
    """An agent's screen says it is out of quota: record it (harness_limits), so every pick skips it until the reset the
    screen names (agy's "Resets in 58h32m9s"), not only this workspace's handoff. Reading the same screen again each scan
    never pushes the reset back (harness_limits.note_screen_limit, which reads only the limit line and what follows)."""
    import harness  # noqa: PLC0415 - it imports this module
    agent = harness.canonical(agent)
    if not agent or not isinstance(agent, str):
        return
    import subscriptions  # noqa: PLC0415 - legacy panes lack a marker but retain their credential location

    account = subscription
    if not account and agent in subscriptions.DIRECTORY:
        location = None
        if isinstance(session, str) and session:
            try:
                import ade_basement  # noqa: PLC0415 - ask the pane's tmux session, never the scanner's environment

                location = ade_basement.session_home(session, agent)
            except Exception:  # noqa: BLE001 - an unavailable session cannot identify a custom credential directory
                location = False
        if location is not False:
            account = subscriptions.legacy_subscription(agent, location)
    configured = subscriptions.for_harness(agent)
    targets = ([subscriptions.key(agent, account)] if account else
               [subscriptions.key(agent, sub["id"]) for sub in configured])
    secs = out_ms / 1000 if isinstance(out_ms, int | float) and not isinstance(out_ms, bool) else 0
    for target in targets:
        with contextlib.suppress(Exception):  # an unwritable limits file never fails a scan
            harness.note_screen_limit(target, "\n".join(lines), printed=secs if 0 < secs <= time.time() else None,
                                      pane=pane, model=model)


def handoff_agent(now):
    """The configured agent that takes over from `now` (out of quota): the first other one no known limit holds, else
    the first other one (the orchestrator waits while every candidate is capped). None when `now` is the only one."""
    import harness  # noqa: PLC0415 - it imports this module
    import subscriptions  # noqa: PLC0415 - another login of this harness takes the work first

    name = harness.canonical(now)
    if subscriptions.for_harness(name) != [{"id": "default", "label": "Default"}] and not harness.is_capped(name):
        return now
    others = [a for a in CONFIG["agents"] if a != now]
    if not others:
        return None
    return harness.uncapped_first(others)[0]


def prompt_text(ag):
    """What the agent's prompt asks (its question, and the command it wants to run), for an action line; "" if none."""
    return ade_common.format_prompt_text(ag.get("asking") if isinstance(ag, dict) else None)


def waiting_action(ag, where=""):
    """The "waiting on you" action for an agent stopped on a prompt, naming what it asks when that's known."""
    is_trust = isinstance(ag, dict) and isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "trust"
    lead = f"agent is waiting on a trust prompt{where}" if is_trust else f"agent is waiting on you{where}"
    what = prompt_text(ag)
    return f"{lead}: {what[:300]}" if what else lead


def asked():
    """{workspace id: {q, ts}}: the last question each workspace's agent stopped on. ~/.greenlight/asked.json"""
    try:
        d = json.loads((STATE / "asked.json").read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def remember_ask(ws_id, text, created=None, *, kind=None, finished=False):
    """Keep what an agent asked you (text; None: forget it) past its session: a dispatch after the session ended (a
    crash, a kill) carries the question in its brief (orchestrate.brief), so it's asked again, not silently dropped.
    created: the asking (or forgetting) session's start, in ms; kind: its prompt's kind; finished: it ended a turn."""
    if not ws_id or (text is not None and not text.strip()):
        return
    _ensure_state_dir()
    with (STATE / "asked.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cur = asked()
        rec = cur.get(ws_id) or {}
        if text is None and (not rec or not _answered(rec, created, finished)):
            return
        if text is not None and rec and _keeps(rec, text, created, kind):
            return
        # asked no earlier than its session started (clocks: the pane's start can lead this host's by a moment)
        born = created if isinstance(created, (int, float)) else None
        ts = max(int(time.time()), -(-int(born) // 1000) if born else 0)
        cur.pop(ws_id, None) if text is None else cur.update({ws_id: {"q": text[:600], "ts": ts, **({"by": born} if born else {})}})
        tmp = STATE / f"asked.json.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(cur, indent=1))
        os.replace(tmp, STATE / "asked.json")


def _later(rec, created):
    """A session started after the question was saved (ms against s, with a second of slack)."""
    return isinstance(created, (int, float)) and created > (int(rec.get("ts") or 0) + 1) * 1000


def _answered(rec, created, finished):
    """Whether this session going on answers the saved question. The one that asked: yes. An older one (the asker's pane
    closed beside it): no. A later one (a replacement): only by ending a turn after the question was handed to it (its
    brief carries it, so it re-asks or it's moot); its start, or a session nobody handed it to, proves nothing."""
    by = rec.get("by")
    if not isinstance(created, (int, float)) or (by and abs(created - by) <= 1000):
        return True
    if by and created < by:
        return False
    if not _later(rec, created):
        return True
    handed = rec.get("handed")
    return bool(finished and handed and created >= (handed - 1) * 1000)


def _keeps(rec, text, created, kind):
    """The saved question stays: the same question again (from a later session it's that one's now), or a session's own
    prompt (trust, a tool approval, an update) from a session started after it: the question it was handed stays the one
    to answer, and the prompt is on its screen anyway."""
    if rec.get("q") == text[:600]:
        return not _later(rec, created)
    return bool(kind) and _later(rec, created)


def mark_handed(ws_id):
    """The saved question went into a new worker's brief: a session started from now on that ends a turn answers it."""
    if not ws_id:
        return
    _ensure_state_dir()
    with (STATE / "asked.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cur = asked()
        if ws_id not in cur:
            return
        cur[ws_id]["handed"] = int(time.time())
        tmp = STATE / f"asked.json.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(cur, indent=1))
        os.replace(tmp, STATE / "asked.json")


def _born(ag):
    """remember_ask's created and kind for this agent's session and its own prompt (trust, approval…), when known."""
    kind = ag["asking"].get("kind") if isinstance(ag.get("asking"), dict) else None
    kind = None if kind in ("question", "plan", "reply") else kind  # a question of its own (it may be the one it was handed)
    return {**({"created": ag["created"]} if isinstance(ag.get("created"), (int, float)) else {}), **({"kind": kind} if kind else {})}


def _forget_ask(ws, finished=False):
    """The agent that asked went on (it works, or finished a turn): its question was answered (see _answered)."""
    remember_ask(ws.get("id"), None, (ws.get("agent") or {}).get("created"), finished=finished)


REPLY_ASKS_RE = re.compile(r"\?|\b(?:tell me|let me know|your call|you decide|up to you|should I|shall I|do you want|want me to|"
                     r"confirm|approve|which (?:one|option|way)|or I can)\b", re.I)
REPLY_Q = ("This is an AI coding agent's last message before it stopped and handed back to the developer. Does it end by "
           "asking the developer to decide, answer, approve or do something before the work can go on? A report of what was "
           "done, or an optional suggestion the work doesn't wait on, is no.")


REPLY_CHOICE_RE = re.compile(r"\bor\b|\b(?:which|what)\b.*\byou\b", re.I)  # a closing question that hands you a choice
REPLY_OFFER_RE = re.compile(r"^\W*(?:(?:do|would) you )?(?:want|like|prefer)\b|^\W*(?:shall I|anything else|happy to|any preference)\b|"
                            r"\b(?:also|too|next|optional(?:ly)?|if you (?:want|like|prefer))\b", re.I)
# ...unless it's an offer ("Want me to also add a chart or a table?", "Would you like a chart or a table?", "Anything else, or
# are we good?"): the model judges those. ponytail: an opener list; real Haiku said yes (0.82-0.93) to "Would you like / Do you
# want milliseconds or seconds?" after the weighed essay and no (0.08-0.3) to these offers after finished work (verify of f7a0e7bf)
REPLY_OPTIONAL_Q = ("This is an AI coding agent's last message before it stopped and handed back to the developer. It closes on "
                    "a question. Is everything the developer asked for already done, so that question only offers optional extra or "
                    "follow-up work the developer can skip? A choice the requested work still depends on (how to build it, which "
                    "option to ship, whether to go ahead) is no.")


def optional_offer(said):
    """The model is SURE a reply's closing choice only offers optional extra work, its offer in an earlier sentence the opener
    list can't see ("As a bonus, I can add a chart or a table. Which would you prefer?"); no answer keeps the hold. Real Haiku
    (verify of 1ebc9df5): such offers 0.85-0.94, choices the work waits on 0.04-0.40 over four draws of the weighed essay."""
    try:
        r = _mod("decide").bool(said[-1000:], REPLY_OPTIONAL_Q)
    except Exception:
        return False
    return r.get("provider") != "local" and r.get("prob", 0) >= SURE


def reply_ask(ag):
    """The closing paragraph of an agent's last reply when it asks you something the work waits on, else "": one System One
    call per reply, two when it closes on a direct choice (decide caches them). ponytail: REPLY_ASKS_RE keeps replies with no
    ask in them from costing a call; widen it if real asks slip by."""
    said = (ag.get("said") or "").strip()
    if not said or not REPLY_ASKS_RE.search(said[-600:]):
        return ""
    end = said.rstrip("*_` ")
    last = re.split(r"(?<=[.!?])\s+", end)[-1]
    if end.endswith("?") and REPLY_CHOICE_RE.search(last) and not REPLY_OFFER_RE.search(last) and not optional_offer(said):
        return ask_para(said)  # it ends on a direct choice ("A or B?", "which … you"): it waits on you whatever REPLY_Q
        # says (real Haiku read a long weighed "either works" ending "milliseconds or seconds?" as no, 0.40); an optional
        # extra after finished work goes on to REPLY_Q, so it holds only on that yes
    try:
        r = _mod("decide").bool(said[-1000:], REPLY_Q)  # its end: 3000 chars of a weighed "either works" read as no (0.04) where 1000 read yes (0.85)
    except Exception:  # no model answer: the reply stays a plain "done", as before
        return ""
    # a reply that ends on a question needs only the model's yes (a long one scored 0.65 while it waited on a choice);
    # one whose ask sits higher up still needs SURE
    if r.get("provider") == "local" or not r.get("value") or r.get("prob", 0) < (0.5 if end.endswith("?") else SURE):
        return ""
    return ask_para(said)


def ask_para(said):
    """The paragraph of a reply that asks, not a sign-off after it (else its last); its end, where the question is."""
    paras = [x.strip() for x in str(said or "").split("\n\n") if x.strip()]
    return next((x for x in reversed(paras) if REPLY_ASKS_RE.search(x)), paras[-1] if paras else "")[-300:]


def reply_asking(ag, q):
    """An agent that stopped on a reply asking q waits as a prompt would: its ask, tied to that reply (said_h) so the
    dashboard holds it until the agent says more."""
    t = ade_common.clean_prompt_str(q)
    ag.update(state="waiting", asking={"agent": ag.get("type") or "claude", "kind": "reply", "text": "…" + t[-199:] if len(t) > 200 else t,  # its end: the question
                                       "cmd": "", "said_h": ade_common.said_hash(ag.get("said"))})


EXTERNAL_STALE_H = 6  # an agent outside Greenlight running this long (since its process started: idle can't be seen)
                      # is the user's to close, not "working"
SURE = 0.7  # how sure the screen reading must be before it overrides Orca's state or the step's owner


def _external_agent(nxt, ag):
    """An external agent owns its terminal. Hold even when the process check failed."""
    # the outside agent's own kind (the shown one may be Greenlight's); none: by_worktree_safe's "the check failed"
    who, h = ag.get("ext_type") or "an agent", (NOW_MS - ag["since"]) / 3.6e6 if ag.get("since") else 0
    if not ag.get("ext_type"):
        nxt.update(owner="working", action="the process check failed, so whether an agent runs here outside Greenlight "
                                           "can't be told: greenlight holds off until it can (diag.py errors says why)")
    elif h >= EXTERNAL_STALE_H:  # open for hours: likely done and idle at its prompt, which only the user can close
        # no hour count in the text: the question's marker is the action, and a changing one re-asks every hour
        nxt.update(owner="me", action=f"{who} has been running here outside Greenlight for over {EXTERNAL_STALE_H}h: once "
                                      "it's done, close it (or take it over in the Basement) and greenlight carries on")
    else:
        nxt.update(owner="working", action=f"{who} runs here outside Greenlight: nothing is dispatched or merged until "
                                           "it exits (then take it over in the Basement)")


DIVERGED_NOTE = " · Local and remote histories have diverged. Review both before publishing."


def _diverged_note(ws):
    """A prompt that doesn't say what it asks gets the checkout's own reason to stop."""
    if ws["agent"].get("asking") or not ws.get("mr"):
        return ""
    import fullsend  # noqa: PLC0415
    return DIVERGED_NOTE if fullsend.is_member(ws) and fullsend.relation(ws) == "diverged" else ""


def _waiting_agent(ws, state):
    """Return True if waiting handled the step. A stale alert can only fall through to dispatch."""
    nxt, ag = ws["next"], ws["agent"]
    if state == "working":
        ag["state"] = "working"
        _forget_ask(ws)
        if nxt["owner"] in ("agent", "greenlight"):
            nxt["owner"] = "working"
    elif state == "unsent_draft":
        nxt.update(owner="me", action=f"a draft sits unsent in {ag['terminal']}'s input box: send or clear it, then greenlight dispatches")
    elif state == "logged_out":
        nxt.update(owner="me", action=f"agent logged out: /login in {ag['terminal']}, then greenlight re-dispatches")
    elif state in ("finished", "rate_limited") and nxt["owner"] == "agent":
        ag["state"] = "done"
        ag.pop("asking", None)
        _forget_ask(ws, finished=True)
        return False
    else:
        where = f" in {ag['terminal']}" if ag.get("terminal") else ""
        last = f": {ag['last'][:200]}" if ag.get("last") else ""
        nxt.update(owner="me", action=waiting_action(ag, where) if ag.get("asking") else f"agent is waiting on you{where}{last}" + _diverged_note(ws))
        remember_ask(ws.get("id"), prompt_text(ag), **_born(ag))  # last may be a final reply
    return True


def _wait_at_prompt(ws, keep=False):
    """keep: a push ask never replaces a real question saved earlier (as _hold_reply's)."""
    ag = ws["agent"]
    ag["state"] = "waiting"
    ws["next"].update(owner="me", action=waiting_action(ag, f" in {ag['terminal']}") + _diverged_note(ws))
    if not keep:
        remember_ask(ws.get("id"), prompt_text(ag) or ag.get("last") or "", **_born(ag))


def _interruption_action(ag, state):
    asks = f": {prompt_text(ag)[:300]}" if ag.get("asking") else ""
    is_trust = isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "trust"
    wait_lead = f"agent is waiting on a trust prompt in {ag['terminal']}" if is_trust else f"agent is waiting on you in {ag['terminal']}"
    return {"logged_out": f"agent logged out: /login in {ag['terminal']} before greenlight continues",
            "rate_limited": f"agent rate limited in {ag['terminal']}: inspect before greenlight continues",
            "unsent_draft": f"a draft sits unsent in {ag['terminal']}: send or clear it before greenlight continues",
            "waiting_for_user": f"{wait_lead} before greenlight continues{asks}",
            "stuck_looping": f"agent looks stuck in a loop in {ag['terminal']}: inspect before greenlight continues"}[state]


def _mechanical_step(ws, state, idle):
    """Never merge or mark ready over background work, an unresolved prompt or an uncertain screen."""
    nxt, ag = ws["next"], ws["agent"]
    if ag["state"] == "done":
        # A turn can end while commands still run.
        if state == "working":
            ag["state"] = nxt["owner"] = "working"
        elif state == "waiting_for_user":
            _wait_at_prompt(ws)
        elif state == "unsent_draft":  # typed after the turn ended (the Basement's read drops Claude's grey suggestion):
            nxt.update(owner="me", action=_interruption_action(ag, state))  # it may say "don't merge yet"
        return
    if state in ("logged_out", "rate_limited", "unsent_draft", "waiting_for_user", "stuck_looping"):
        ag["state"] = "waiting" if state == "waiting_for_user" else "done"
        nxt.update(owner="me", action=_interruption_action(ag, state))
        if state == "waiting_for_user":
            remember_ask(ws.get("id"), prompt_text(ag) or ag.get("last") or "", **_born(ag))
    elif not idle:
        if not (nxt.get("step") == "ready" and _pass_verdict_in_session(ws)):
            nxt["owner"] = "working"


def _rate_limited_agent(nxt, ag):
    import harness  # noqa: PLC0415 - it imports this module
    cur_type = canonical_agent(ag.get("type"))
    nxt["quota_agent"] = cur_type  # asking_holds replaces the handoff text before saving the scan
    now = next((a for a in CONFIG["agents"] if canonical_agent(a) == cur_type), None) or (  # its config name (antigravity: agy)
        CONFIG["agents"][0] if CONFIG["agents"] else "agent")
    if nxt_agent := handoff_agent(now):
        nxt["agent"] = nxt_agent
        nxt["action"] += f" [{now} out of tokens: dispatch with {nxt['agent']}]"
        if harness.is_capped(nxt_agent):
            nxt["quota_blocked"] = True
        else:
            nxt.pop("quota_blocked", None)
    else:
        nxt["quota_blocked"] = True
        nxt.update(owner="me", action=f"{now} out of tokens in {ag['terminal']}: wait for reset or configure another agent")


def _dispatch_step(ws, state, idle, at_prompt=False):
    """An agent-owned step can dispatch again only after the current agent has stopped (at_prompt: at its empty input box)."""
    nxt, ag = ws["next"], ws["agent"]
    if ag["state"] == "working":
        if idle:
            ag["state"] = "done"
        elif state in (None, "finished"):
            nxt["owner"] = "working"
            return
    if state is None:
        return
    h = ag["terminal"]
    if state == "finished":
        _forget_ask(ws, finished=True)  # idle at its prompt: whatever it asked was answered
    elif state == "working":
        ag["state"] = nxt["owner"] = "working"  # the ADE said done (a turn ended on running background shells): its card shows
        _forget_ask(ws)  # an agent works here again: whatever it asked is answered or carried over
    elif state == "logged_out":
        nxt.update(owner="me", action=f"agent logged out: /login in {h}, then greenlight re-dispatches")
    elif state == "rate_limited":
        ag["state"] = "done"
        ag.pop("asking", None)
        _rate_limited_agent(nxt, ag)
    elif state == "stuck_looping":
        nxt.update(owner="me", action=f"agent looks stuck in a loop in {h}: look at it, then stop or redirect it")
    elif state == "unsent_draft":
        nxt.update(owner="me", action=f"a draft sits unsent in {h}'s input box: send or clear it, then greenlight dispatches")
    elif state == "waiting_for_user":
        _wait_on_screen(ws, at_prompt)


def _wait_on_screen(ws, at_prompt):
    ag = ws["agent"]
    if at_prompt and ag["state"] == "done" and not ag.get("asking") and (q := ask_para(ag.get("said"))):
        # its empty box shows the reply is what it waits on (else a prompt no reader names is, not the reply above it)
        if _full_send_push_question(ws, q):
            return
        reply_asking(ag, q)  # the screen, not reply_ask, saw its reply ask: same ask, so the dashboard holds it too
        ws["next"]["held_from"] = ws["next"].get("owner")  # the step it hands back to, as _hold_reply's
    import orchestrate  # noqa: PLC0415
    saving = prompt_text(ag) or ag.get("last") or ""  # what _wait_at_prompt would save over an unanswered question
    push = push_only(saving) or push_only(ask_para(saving), saving)  # whole, or its asking paragraph (a thank-you after it)
    _wait_at_prompt(ws, keep=push and bool(orchestrate.open_question(ws)))


def _hold_reply(ws, q):
    """Nothing dispatches over a reply's question: the next worker wouldn't know what was asked."""
    ag = ws["agent"]
    reply_asking(ag, q)
    ws["next"].update(owner="me", action=waiting_action(ag), held_from=ws["next"].get("owner"))  # the step it hands back to
    import orchestrate  # noqa: PLC0415
    if not (push_only(q) and orchestrate.open_question(ws)):  # a push ask never replaces a real question saved earlier
        remember_ask(ws.get("id"), prompt_text(ag), **_born(ag))


def _verdict_in_session(ws):
    """A verdict is recorded for the MR's head since this agent's session started (verify ts in s, created in ms)."""
    mr = ws.get("mr") or {}
    v, created = mr.get("verify") or {}, (ws.get("agent") or {}).get("created")
    return bool(v.get("verdict") and not v.get("stale") and v.get("sha") and v["sha"] == mr.get("sha")
                and created and (v.get("ts") or 0) * 1000 >= created)


def _pass_verdict_in_session(ws):
    """True when this session's verifier already recorded a fresh PASS verdict for the current head."""
    return _verdict_in_session(ws) and ((ws.get("mr") or {}).get("verify") or {}).get("verdict") == "pass"


def agent_overlay(ws, terminals):
    """Reconcile the lifecycle owner and agent using at most one reading of the terminal."""
    nxt, ag = ws["next"], ws["agent"]
    if nxt.get("step") == "done" and nxt.get("owner") == "done":
        return
    q = reply_ask(ag) if ag.get("state") == "done" else ""
    push = bool(q) and _full_send_push_question(ws, q)
    seen = None
    if q and not push:
        # After a user replies to a question, Claude can hit its usage limit before emitting a new assistant reply:
        # check the terminal once before holding on the stale reply question.
        seen = screen(ws, terminals) if terminals.get(ws.get("id")) else None
        if not (seen and seen["state"] == "rate_limited" and seen["prob"] >= SURE):
            _hold_reply(ws, q)
            return
        _forget_ask(ws, finished=True)
    if ag.get("state") == "done":  # it finished a turn after asking (a prompt is "waiting"): the answer came
        _forget_ask(ws, finished=True)
    if ag.get("external") and nxt["owner"] in ("agent", "greenlight"):
        _external_agent(nxt, ag)
        return

    mechanical = nxt["owner"] == "greenlight" and ag["state"] in ("working", "done")
    if ag["state"] != "waiting" and nxt["owner"] != "agent" and not mechanical:
        return
    if seen is None:
        seen = screen(ws, terminals)
    state = seen["state"] if seen and seen["prob"] >= SURE else None
    if state == "working" and seen.get("provider") != "local" and not seen.get("spinner") and _verdict_in_session(ws):
        state = None  # its verdict is in for this head: a model's "working" alone (no spinner, shells) doesn't hold the next step
    if (ag["state"] in ("waiting", "done") and nxt["owner"] == "agent" and state == "waiting_for_user" and seen.get("reply")
            and not seen.get("ask") and not ag.get("asking") and not ag.get("said")):
        # Inventory can call the same Codex reply waiting or done. Recover it so a
        # push question in it is a reply's, and your "Push it" hands the step back like a structured reply's (issue 665)
        ag.update(state="done", said=seen["reply"], last=seen["reply"][-400:])
    if ag["state"] == "waiting" and _waiting_agent(ws, state):
        return
    at_prompt = bool(seen and seen.get("idle_prompt") and not seen.get("ask"))
    if push and seen and seen.get("ask"):
        _wait_at_prompt(ws)  # a live prompt on its screen is the question now, not the reply it ended on
        return
    if push and not at_prompt and state in (None, "finished", "waiting_for_user") and (seen or ag.get("terminal")):
        _hold_reply(ws, q)  # its screen shows something other than an empty input box: a prompt may be waiting there
        return

    # A completed message can corroborate a low-confidence idle prompt. Live shells take precedence.
    idle = bool(seen and seen["state"] == "finished" and seen.get("idle_prompt")
                and (state == "finished" or seen.get("idle_complete")) and not ag.get("shells"))
    if mechanical:
        _mechanical_step(ws, state, idle)
    else:
        _dispatch_step(ws, state, idle, at_prompt)


def backfills_load():
    try:
        return json.loads((STATE / "goal_backfill.json").read_text())
    except (OSError, ValueError):
        return {}


def backfill_revision():
    try:
        stat = (STATE / "goal_backfill.json").stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


@contextlib.contextmanager
def backfill_lock():
    _ensure_state_dir()
    with (STATE / "goal_backfill.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class BackfillChanged(Exception):
    """A scan must recompute against the goal overlay it publishes with."""


ANY_BACKFILL_REVISION = object()


def backfills_update(change):
    """Serialize goal overlay edits from ticks and standalone reports. Only writes if data actually changed."""
    with backfill_lock():
        data = backfills_load()
        before = json.dumps(data, sort_keys=True)
        change(data)
        if json.dumps(data, sort_keys=True) != before:
            backfills_write_unlocked(data)
            return True
        return False


def backfills_write_unlocked(data):
    tmp = STATE / "goal_backfill.tmp"
    tmp.write_text(json.dumps(data))
    os.replace(tmp, STATE / "goal_backfill.json")


def goal_with_backfill(comment, worktree_id, backfills, branch=None, linked_mr=None, forge=None, project=None):
    """A generated goal applies only while the user's Orca comment still matches the original one."""
    goal = "" if STATUS_LINE_RE.search(comment) else comment
    remembered = backfills.get(worktree_id)
    if not remembered:
        return goal, False
    if ((comment != remembered.get("comment") and not (not remembered.get("comment") and not goal))
            or branch is not None and remembered.get("branch", branch) != branch
            or forge is not None and remembered.get("forge") != forge
            or project is not None and remembered.get("project") != project
            or "linked_mr" in remembered and remembered["linked_mr"] != linked_mr):
        return goal, True  # the user has superseded this generated goal
    return goal or remembered.get("goal") or "", False


FORGE_ANSWERED = frozenset({"not_found", "conflict", "rejected"})  # failures only a reachable forge returns
# Carried forward as a blip; "missing" (glab/gh not on PATH) too: the repo's facts didn't change, this machine did.
RETRYABLE_FORGE_CLASSES = frozenset({"rate_limit", "transient", "timeout", "network", "busy", "missing"})
# A whole forge failing this way is down, not one repo gone; "busy" (every local forge slot taken) is this machine's queue.
FORGE_OUTAGE_CLASSES = (RETRYABLE_FORGE_CLASSES - {"busy"}) | {"auth"}
# Failures a repo's row rides out (carried, quiet) for stale_forge_max_secs when its forge isn't down: the blips, and an
# auth failure on some repos only (a token renewed partway through a scan). The rest (404, rejected) are lasting at once.
STALE_CLOCK_CLASSES = RETRYABLE_FORGE_CLASSES | {"auth", "other"}  # other: a forge reply nothing recognises (a proxy page)
FORGE_TOOL_OF = {"gitlab": "glab", "github": "gh"}


def _retryable_forge_error(e):
    """(True, msg_class) when `e` is a retryable forge failure (429, 5xx, timeout, network) from glab/gh."""
    if isinstance(e, subprocess.TimeoutExpired):
        cmd0 = getattr(e, "_gl_tool", None) or (e.cmd[0] if isinstance(e.cmd, (list, tuple)) and e.cmd else "")
        if Path(str(cmd0)).name in FORGE_TOOLS:
            return True, "timeout"
        return False, None
    tool = getattr(e, "_gl_tool", None)
    cls = getattr(e, "_gl_class", None)
    if tool in FORGE_TOOLS and cls in RETRYABLE_FORGE_CLASSES:
        return True, cls
    return False, None


def _sync_forge_outage_pings(pairs, failed):
    """Send one keyed ping (@gitlab-down / @github-down) when every project on a forge fails to list in a full scan,
    and resolve it on the first full scan where that forge responds again. Uses ask=True, dedupe=False + pinged() check
    so a second outage within 24h after recovery is never muted by situation dedupe."""
    by_forge: dict = {}
    for forge, proj in pairs:
        by_forge.setdefault(forge, []).append((forge, proj))
    open_pings = pinged()
    for forge, fpairs in sorted(by_forge.items()):
        tool = FORGE_TOOL_OF.get(forge, "")
        label = SCAN_TOOLS.get(tool, forge.capitalize())
        key = f"@{forge}-down"
        classes = [failed[p] for p in fpairs if p in failed]
        answered = len(classes) < len(fpairs) or any(c in FORGE_ANSWERED for c in classes)  # a listing or a 4xx got through
        if forge_down(classes, len(fpairs)):
            if key not in open_pings:
                cls = _outage_class(classes)
                why = SCAN_WHY.get(cls, "unreachable")
                fix = SCAN_FIX_AUTH.get(tool, "") if cls == "auth" else SCAN_FIX_CLASS.get(cls, "check your connection, then ↻")
                text = f"{label} {why}: {fix}.\nOptions: Fixed it — rescan | Ignore for now"
                with contextlib.suppress(Exception):
                    ping(text, key=key, kind="forge-outage", ask=True, dedupe=False)
        elif key in open_pings and answered:  # busy slots, a missing glab or a local crash alone prove nothing
            with contextlib.suppress(Exception):
                resolve(key, f"{label} is responding again")


def forge_down(classes, total):
    """Every one of `total` listings failed with `classes`, and the forge looks down: its login failed (GitLab 404s
    private repos to a bad token, so a 404 beside an auth failure doesn't clear it), or an outage class with no answer
    (404, 4xx, conflict) from the forge at all."""
    return bool(classes) and len(classes) == total and (
        "auth" in classes or not any(c in FORGE_ANSWERED for c in classes) and any(c in FORGE_OUTAGE_CLASSES for c in classes))


def down_forges(pairs, failed):
    """The forges whose every listing failed the forge_down() way this scan."""
    out = set()
    for forge in {f for f, _ in pairs}:
        fp = [p for p in pairs if p[0] == forge]
        if forge_down([failed[p] for p in fp if p in failed], len(fp)):
            out.add(forge)
    return out


def _outage_class(classes):
    """The class a down forge is reported under: auth first (it has a fix), else the first outage class."""
    return "auth" if "auth" in classes else next(c for c in classes if c in FORGE_OUTAGE_CLASSES)


def _list_one_project(pair):
    forge, proj = pair
    open_by_branch: dict = {}
    closes: dict = {}
    listed: dict = {}
    try:
        if forge == "github":
            for pr in gh_open_prs(proj):
                open_by_branch[(proj, pr["headRefName"])] = pr["number"]
                listed[(proj, pr["number"])] = pr
                for i in pr.get("closingIssuesReferences") or []:
                    closes.setdefault((proj, i["number"]), pr["number"])
        else:
            for m in gl_all(f"projects/{pid(proj)}/merge_requests?state=opened"):
                open_by_branch[(proj, m["source_branch"])] = m["iid"]
                listed[(proj, m["iid"])] = m
    except Exception as e:  # noqa: BLE001 - one project's outage must not blank every other project's rows
        cls = getattr(e, "_gl_class", None) or ("timeout" if isinstance(e, subprocess.TimeoutExpired) else
                                                "other" if getattr(e, "_gl_tool", None) in FORGE_TOOLS else
                                                "local")  # a code bug or bad output here: asked at once
        return pair, open_by_branch, closes, listed, None, cls, e
    try:
        milestone = release_milestone(proj, forge) if "milestone" in lifecycle(proj)[1] else None
    except Exception:
        milestone = None
    return pair, open_by_branch, closes, listed, milestone, None, None


def list_projects(pairs, notify=False, strict=False):
    """One open-MR/PR listing per (forge, project), plus each one's release milestone. A project whose listing fails is
    recorded in `failed` ({(forge, project): class}), not fatal: the scan keeps going and that project's rows keep their last
    good state, flagged `_stale_forge` (or, for a lasting failure, an error row). When every listing fails it raises if the
    forge looks down (an outage class: auth, network, 429, 5xx, timeout, missing tool) or when `strict` (a one-workspace
    scan, e.g. the push gate's); a full scan where every repo 404s shows per-row errors instead."""
    ordered = sorted(pairs)
    use_pool = len(ordered) > 1
    if use_pool:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(ordered))) as ex:
            results = list(ex.map(_list_one_project, ordered))
    else:
        results = [_list_one_project(p) for p in ordered]
    open_by_branch: dict = {}
    closes: dict = {}
    milestones: dict = {}
    listed: dict = {}
    failed: dict = {}
    errors: dict = {}
    for pair, ob, cl, ls, ms, fail_cls, err in results:
        forge, proj = pair
        if fail_cls is not None:
            failed[pair] = fail_cls
            errors[pair] = err
            diag.event("forge_listing", forge=forge, ok=False, msg_class=fail_cls)
            continue
        open_by_branch.update(ob)
        for ck, cv in cl.items():
            closes.setdefault(ck, cv)
        listed.update(ls)
        milestones[proj] = ms
    if notify and pairs:
        _sync_forge_outage_pings(pairs, failed)
    down = [c for c in failed.values() if c in FORGE_OUTAGE_CLASSES]
    forges = {f for f, _ in pairs}
    if failed and len(failed) == len(pairs) and (strict or forges <= down_forges(pairs, failed)):
        # the forge is down (or the login is), or a strict one-workspace scan (the push gate) couldn't read its repo:
        # fail loudly; a full scan where every repo 404s shows per-row errors instead
        cls = _outage_class(down) if down else None
        raise next(e for k, e in errors.items() if cls is None or failed[k] == cls)
    return open_by_branch, closes, milestones, listed, failed


def stale_forge_row(r, prev, cls, roster=None, reason=None, since=None, down=False):
    """A row whose forge read failed this scan: the last good row's MR facts, next step and stage carried forward,
    flagged `_stale_forge` (so nothing automated merges, dispatches or pings on it) and without `next.cmd`. The owner is
    kept, so a blip doesn't close the workspace's open question (close_stale). Without a last good row it's an owner-`me`
    error row saying why. `since` (from _alone_since) starts the stale_forge_max_secs clock; `down`: its whole forge is
    down this scan, which never ages a row (the outage ping speaks for it)."""
    out = dict(r)
    if isinstance(prev, dict) and isinstance(prev.get("next"), dict):
        for k in ("mr", "life", "branch_gone", "_base_next", "card", "_revisit"):
            if k in prev:
                out[k] = json.loads(json.dumps(prev[k]))
        out["next"] = {k: v for k, v in prev["next"].items() if k != "cmd"}
        if isinstance(out.get("_base_next"), dict):
            out["_base_next"].pop("cmd", None)
    else:  # the action stays the same scan to scan: it keys the owner-me ping (the age is in _stale_since, the class in
        out["mr"] = None  # _stale_class: a blip's class flips between 429, 5xx and timeouts, so it isn't in the text)
        what = "PRs" if r.get("forge") == "github" else "MRs"
        action = reason or f"greenlight couldn't list this repo's {what}" + (
            f" ({cls})" if cls not in STALE_CLOCK_CLASSES else "") + "; it tries again on the next scan"
        out["next"] = {"step": "error", "owner": "me", "action": action}
        ls = _mod("lifestage")
        out["life"] = ls.now(ls.place(out), r["agent"]["state"], False, ls.block_of(out, roster or {}),
                             r["agent"].get("asking"))
    now = int(time.time())
    out["_stale_since"] = since or now
    out["_stale_seen"] = now  # the scan that last saw it failing (an idle gap restarts the clock)
    if reason is None:
        out["_stale_repo"] = True  # the repo's listing failed (every workspace on it alike), not one MR
    if down:
        out["_stale_down"] = True
    limit = float(CONFIG.get("stale_forge_max_secs", STALE_FORGE_MAX_SECS))
    if out["next"].get("step") == "error" and not down and (
            cls not in STALE_CLOCK_CLASSES or time.time() - out["_stale_since"] > limit):
        out["_stale_lasting"] = True  # won't clear by itself: phase_me asks the owner (a blip, or a down forge, doesn't)
    out["_stale_forge"], out["_stale_class"] = True, cls
    return out


class WorkspaceNotFound(LookupError):
    """`scan --workspace` named no scannable workspace (or more than one)."""

    def __init__(self, msg, *, ambiguous=False):
        super().__init__(msg)
        self.ambiguous = ambiguous


def pick_workspace(rows, target):
    """The one scanned row `--workspace` names: a path (the worktree or a directory inside it), a worktree id, or a name."""
    t = str(target or "").strip()
    if not t:
        raise WorkspaceNotFound("--workspace needs a path, worktree id or name")
    real = os.path.realpath(os.path.expanduser(t))
    paths = {r["id"]: os.path.realpath(r["path"]) for r in rows if r.get("path")}
    hits = [r for r in rows if paths.get(r["id"]) == real] or \
        [r for r in rows if r["id"] == t] or [r for r in rows if r["name"] == t] or \
        [r for r in rows if paths.get(r["id"]) and real.startswith(paths[r["id"]].rstrip(os.sep) + os.sep)]
    if not hits:
        raise WorkspaceNotFound(f"no tracked workspace matches {t!r} (main checkouts, detached HEADs and untracked repos aren't scanned)")
    if len(hits) > 1:
        raise WorkspaceNotFound(f"{t!r} matches {len(hits)} workspaces; pass its path or worktree id", ambiguous=True)
    return hits


def _write_last(result):
    """Atomically replace last.json (0600) and point STATE/scan_id at its scan_id and inode. Callers hold keep()'s locks."""
    scan_id = result["scan_id"]
    tmp = STATE / f"last.{uuid.uuid4().hex}.json"
    marker = STATE / f"scan_id.{uuid.uuid4().hex}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(result))
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        tmp.replace(STATE / "last.json")
        marker.write_text(f"{scan_id} { (STATE / 'last.json').stat().st_ino }")
        marker.replace(STATE / "scan_id")
    finally:
        tmp.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)


def _row_sort_key(r):
    owner = (r.get("next") or {}).get("owner")
    return (OWNERS.index(owner) if owner in OWNERS else len(OWNERS), r.get("project") or "", r.get("name") or "")


def _newer_patch_rows(new_rows, prev, started_ns, clock_id):
    """Subset of `new_rows` newer than `prev`'s full scan and any existing same-clock row_patch for the same id."""
    same_clock = clock_id == prev.get("scan_clock_id") and clock_id != "unknown"
    prev_started = prev.get("accepted_scan_started_ns", prev.get("scan_started_ns", 0))
    if same_clock and isinstance(prev_started, int) and started_ns < prev_started:
        return []
    by_id = {pt["id"]: pt for pt in prev.get("row_patches") or [] if isinstance(pt, dict) and "id" in pt}
    kept = []
    for r in new_rows:
        pt = by_id.get(r["id"])
        if pt and pt.get("clock") == clock_id and clock_id != "unknown" and isinstance(pt.get("started_ns"), int) and started_ns < pt["started_ns"]:
            continue
        kept.append(r)
    return kept


def _drop_workspace_from_last(target):
    """Remove a gone workspace from last.json (and row_patches) so a micro-tick skips cleanly instead of acting on stale rows."""
    t = str(target or "").strip()
    if not t or not (STATE / "last.json").exists():
        return None
    real = os.path.realpath(os.path.expanduser(t))
    import ws_state  # noqa: PLC0415
    with backfill_lock(), ws_state.lock():
        try:
            prev = json.loads((STATE / "last.json").read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(prev, dict) or not isinstance(prev.get("rows"), list) or not prev.get("scan_id"):
            return prev if isinstance(prev, dict) else None

        def _gone(r):
            if not isinstance(r, dict):
                return False
            rp = os.path.realpath(r["path"]) if r.get("path") else ""
            return rp == real or r.get("id") == t or r.get("name") == t

        matched = [r for r in prev["rows"] if _gone(r)]
        if len(matched) != 1:
            return prev
        gone_id = matched[0].get("id")
        kept = [r for r in prev["rows"] if not (isinstance(r, dict) and r.get("id") == gone_id)]
        kept_ids = {r.get("id") for r in kept if isinstance(r, dict)}
        patches = [pt for pt in prev.get("row_patches") or [] if isinstance(pt, dict) and pt.get("id") in kept_ids]
        updated = prev | {"rows": kept, "row_patches": patches}
        _write_last(updated)
        return updated


def keep_rows(new_rows, started_ns, clock_id, expected_backfill_revision=ANY_BACKFILL_REVISION, started=None):
    """Merge a `scan --workspace` result into last.json: replace (or add) those rows, keep every other row, and keep the
    file's scan_id, ts and scan_started_ns (a one-row refresh is not a full scan: adopt trusts `ts`, and ws_state's card
    writes check `scan_id`). Each merged row is also kept as a row patch, so a full scan that started before it can't
    overwrite it with older facts (keep() replays it). False when there's no full scan to merge into."""
    _ensure_state_dir()
    import ws_state
    with backfill_lock(), ws_state.lock():
        if expected_backfill_revision is not ANY_BACKFILL_REVISION and backfill_revision() != expected_backfill_revision:
            raise BackfillChanged()
        try:
            prev = json.loads((STATE / "last.json").read_text())
        except (OSError, ValueError):
            return False
        if not isinstance(prev, dict) or not isinstance(prev.get("rows"), list) or not prev.get("scan_id"):
            return False
        newer = _newer_patch_rows(new_rows, prev, started_ns, clock_id)
        if not newer:
            return True
        ids = {r["id"] for r in newer}
        scan_id = prev["scan_id"]
        fresh = [r | {"_scan_id": scan_id} for r in newer]
        rows = [r for r in prev["rows"] if not (isinstance(r, dict) and r.get("id") in ids)] + fresh
        rows.sort(key=_row_sort_key)
        patches = [pt for pt in prev.get("row_patches") or [] if isinstance(pt, dict) and pt.get("id") not in ids]
        patches += [{"id": r["id"], "path": r.get("path"), "started_ns": started_ns, "clock": clock_id, "row": r} for r in fresh]
        _write_last(prev | {"rows": rows, "row_patches": patches})
        close_stale(rows, scan_started=started, scanned_ids=ids)
    return True


def _replay_row_patches(result, previous):
    """keep(): a `scan --workspace` row newer than this full scan wins over the full scan's (older) row for it, and
    a workspace created and scanned after the full scan started is carried forward instead of dropped."""
    started = result.get("accepted_scan_started_ns", result.get("scan_started_ns", 0))
    clock = result.get("scan_clock_id")
    live = [pt for pt in previous.get("row_patches") or [] if isinstance(pt, dict) and pt.get("clock") == clock and
            clock != "unknown" and isinstance(pt.get("started_ns"), int) and pt["started_ns"] > started]
    if not live:
        return result | {"row_patches": []}
    by_id = {pt["id"]: pt for pt in live}
    seen = set()
    rows = []
    for r in result["rows"]:
        rid = r.get("id")
        if rid in by_id:
            rows.append(json.loads(json.dumps(by_id[rid]["row"])))
            seen.add(rid)
        else:
            rows.append(r)
    for pt in live:  # workspaces added and scanned with --workspace after the full scan began
        if pt["id"] not in seen and isinstance(pt.get("row"), dict):
            rows.append(json.loads(json.dumps(pt["row"])))
            seen.add(pt["id"])
    rows.sort(key=_row_sort_key)
    return result | {"rows": rows, "row_patches": [pt for pt in live if pt["id"] in seen]}


# ---- single-flight: one full scan at a time across processes; callers queued behind it reuse its result
_flight = threading.local()


def _scan_done_file():
    return STATE / "scan.done"


def _reusable_scan(asked, waited, asked_ns=None, clock=None):
    """last.json, when a full saved scan finished while we queued for the lock or within scan_fresh_secs; else None.
    That scan began before we asked (we queued behind it), so its facts can be one scan older than our trigger: the
    price of single-flight. A caller that must see its own change first passes reuse=False (--fresh)."""
    try:
        done = json.loads(_scan_done_file().read_text())
        last = json.loads((STATE / "last.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(done, dict) or not isinstance(last, dict) or last.get("scan_id") != done.get("scan_id"):
        return None
    finished = float(done.get("finished") or 0)
    fresh = float(CONFIG.get("scan_fresh_secs", 0) or 0)
    same_clock = bool(clock and clock != "unknown" and done.get("clock") == clock and
                      isinstance(done.get("finished_ns"), int) and asked_ns is not None)
    finished_after_ask = (done["finished_ns"] >= asked_ns) if same_clock else (finished >= asked)
    if (waited and finished_after_ask) or (fresh > 0 and time.time() - finished <= fresh):
        return last
    return None


def _mark_scan_done(res):
    with contextlib.suppress(OSError, KeyError, TypeError):
        tmp = _scan_done_file().with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps({"scan_id": res["scan_id"], "finished": time.time(),
                                   "finished_ns": time.monotonic_ns(), "clock": scan_clock_id()}))
        os.replace(tmp, _scan_done_file())


@contextlib.contextmanager
def scan_flight(wait=600.0):
    """Hold STATE/scan.lock (flock) for a full scan's network part. Yields True when it had to wait for another scan.
    After `wait` seconds it gives up waiting and scans anyway: a wedged scan must not stop every later one."""
    _ensure_state_dir()
    with (STATE / "scan.lock").open("a+") as fh:
        t0, waited, held = time.monotonic(), False, False
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except BlockingIOError:
                waited = True
                if time.monotonic() - t0 > wait:
                    break
                time.sleep(0.2)
        diag.event("scan_flight", waited=waited, held=held, secs=round(time.monotonic() - t0, 3))
        try:
            yield waited
        finally:
            if held:
                fcntl.flock(fh, fcntl.LOCK_UN)


def scan(save=True, workspace=None, reuse=True, _backfill_retries=0, flight_wait=600.0):
    """Facts + next step per workspace. Full scans are single-flight (scan_flight): one queued behind another reuses the
    result it just saved (reuse=False never does, and also bypasses MrCache). workspace=<path|id|name> scans only that
    row (fresh) and merges it into last.json."""
    if workspace is not None:
        return _scan(save=save, only=workspace, fresh=True, _backfill_retries=_backfill_retries)
    if getattr(_flight, "held", False):  # already inside a scan in this thread
        return _scan(save=save, fresh=not reuse, _backfill_retries=_backfill_retries)
    asked, asked_ns, clock = time.time(), time.monotonic_ns(), scan_clock_id()
    with scan_flight(wait=flight_wait) as waited:
        if reuse and (hit := _reusable_scan(asked, waited, asked_ns=asked_ns, clock=clock)) is not None:
            diag.event("scan_reused", waited=waited)
            return hit
        _flight.held = True
        try:
            res = _scan(save=save, fresh=not reuse, _backfill_retries=_backfill_retries)
        finally:
            _flight.held = False
        if save and res.get("scan_id"):
            _mark_scan_done(res)
        return res


def _scan_inputs(only=None):
    """Live worktrees, the forge project of each repo, and each worktree's terminals."""
    native = ade.is_native()
    target = os.path.expanduser(str(only).strip()) if only is not None else ""
    scoped = native and (target == "." or os.sep in target) and os.path.exists(os.path.join(target, ".git"))
    if scoped:
        import ade_basement
        wts, term_list = ade_basement.scan_worktrees(os.path.realpath(target))
    else:
        wts = orca("worktree", "ps", "--limit", "10000")["worktrees"]
        if native:
            import ade_basement
            term_list = ade_basement.terminals(paths=[w["path"] for w in wts if w.get("path")])
        else:
            term_list = orca("terminal", "list", "--limit", "10000")["terminals"]
    if native and all("id" in w and "projectId" in w for w in wts):
        full = {w["id"]: w for w in wts}
    else:
        full = {w["id"]: w for w in orca("worktree", "list", "--limit", "10000")["worktrees"]}
    terminals: dict = {}
    for t in term_list:
        terminals.setdefault(t["worktreeId"], []).append(t)
    projects = {w["repoId"]: fp for w in full.values() if (fp := forge_project(w.get("projectId")))}
    seed_mains(projects)
    return wts, projects, terminals


def workspace_row(w, branch, forge, project, backfills):
    """One worktree's row before any forge call: its goal (with any backfill), agent and identity. -> (row, superseded)."""
    ag = primary_agent(w.get("agents"))
    comment = (w.get("comment") or "").strip()
    linked = linked_number(w.get("linkedPR" if forge == "github" else "linkedGitLabMR"))
    goal, superseded = goal_with_backfill(comment, w["worktreeId"], backfills, branch, linked, forge, project)
    row = {
        "id": w["worktreeId"], "name": w["displayName"], "path": w["path"], "branch": branch,
        "project": project, "forge": forge, "repo_id": w["repoId"], "goal": goal,
        "_goal_backfill": bool(not superseded and backfills.get(w["worktreeId"]) and
                               goal == backfills[w["worktreeId"]].get("goal") and (not comment or STATUS_LINE_RE.search(comment))),
        "comment": comment,
        "pinned": w.get("isPinned"), "linked_mr": linked,
        **({} if is_local(w) else {"hostId": w["hostId"]}),  # another paired host's: its agents run there (is_local)
        "agent": {"state": ag.get("state", "none"), "type": canonical_agent(ag.get("agentType")),
                  **({"model": ag["model"]} if isinstance(ag.get("model"), str) and ag["model"] else {}),
                  **({"menu_h": ag["menu_h"]} if ag.get("menu_h") else {}),  # the live view tells an answered menu by it
                  # any outside agent, even behind our own (an auto-merge must not land under it)
                  **({"external": True, "since": ext.get("stateStartedAt"), "ext_type": canonical_agent(ext.get("agentType"))}
                     if (ext := next((a for a in w.get("agents") or [] if a.get("external")), None)) else {}),
                  "pane_key": ag.get("paneKey"),
                  **({"state_since": ag["stateStartedAt"]} if isinstance(ag.get("stateStartedAt"), int) else {}),
                  **({"created": ag["createdAt"]} if isinstance(ag.get("createdAt"), int) else {}),  # its session's start (ms)
                  "last": (ag.get("lastAssistantMessage") or ag.get("said") or "")[-400:],
                  **({"said": ag["said"][-3000:]} if ag.get("said") else {}),  # the native engine's last reply, for reply_ask
                  **({"asking": ag["asking"]} if isinstance(ag.get("asking"), dict) else {}),  # the prompt it's stopped on
                  **({"shells": True, "out_at": w.get("lastOutputAt")} if ag.get("shells") else {}),  # its turn ended on background
                  # shells still running; out_at: the worktree's last output as this scan saw it (dash.live_state's hold)
                  "read_at": w.get("lastOutputAt"),  # what this scan read off the screen holds until the worktree prints again
                  "idle_h": w.get("lastOutputAt") and round((NOW_MS - w["lastOutputAt"]) / 3.6e6, 1)},
    }
    return row, superseded


def _scan_rows(wts, projects, backfills, save=False):
    """-> (rows, skipped, superseded_backfills) for every trackable worktree."""
    import workbench
    superseded_backfills = {}
    rows, skipped, bases = [], 0, base_branches(wts)
    import fullsend  # noqa: PLC0415
    members = fullsend.members()
    for w in wts:
        branch = (w.get("branch") or "").removeprefix("refs/heads/")
        rebase = None if branch else fullsend.interrupted(w.get("path"), w.get("worktreeId"), members)
        if rebase:
            branch = rebase["branch"]
        if w.get("isMainWorktree") or not branch or on_base(w, bases):
            skipped += 1  # main checkouts, detached HEADs (cache trees), base-branch copies
            continue
        forge, project = projects.get(w["repoId"], ("", ""))
        local = workbench.local_record(w, forge, save)
        if local:
            forge, project = "", w.get("repo") or Path(w["repoId"]).name
        elif not forge:
            skipped += 1
            continue
        row, superseded = workspace_row(w, branch, forge, project, backfills)
        if rebase:
            working = (row.get("agent") or {}).get("state") == "working" or any(
                a.get("state") == "working" for a in w.get("agents") or ())
            nxt = {"step": "no_conflicts", "owner": "working", "action": "Rebasing"} if working else {
                "step": "no_conflicts", "owner": "me", "action": "Resume interrupted rebase"}
            row.update(rebase=rebase, mr=None, next=nxt)
            row["life"] = _mod("lifestage").place(row)
        elif local:
            row.update(local=local, mr=None, next=workbench.local_step(local), goal=row["goal"] or local.get("goal", ""))
            row["life"] = _mod("lifestage").place(row)
        if superseded:
            superseded_backfills[w["worktreeId"]] = backfills[w["worktreeId"]]
        row["_base_branch"] = bases.get(w["repoId"]) or ""  # ci_intel: a red base branch is "base_broken", not this MR's fault
        rows.append(row)
    return rows, skipped, superseded_backfills


def _prune_superseded(superseded_backfills, projects, backfill_read):
    """Drop goal backfills a live comment or link now supersedes; -> the backfill revision this scan has read."""
    fresh = {w["worktreeId"]: w for w in orca("worktree", "ps", "--limit", "10000")["worktrees"]}
    with backfill_lock():
        if backfill_revision() != backfill_read:
            return backfill_read
        current = backfills_load()
        before = json.dumps(current, sort_keys=True)
        for wid, old in superseded_backfills.items():
            live = fresh.get(wid)
            if not live or current.get(wid) != old:
                continue
            identity = projects.get(live.get("repoId"))
            if not identity:
                continue
            live_forge, live_project = identity
            link = linked_number(live.get("linkedPR" if live_forge == "github" else "linkedGitLabMR"))
            if goal_with_backfill((live.get("comment") or "").strip(), wid, current,
                                  (live.get("branch") or "").removeprefix("refs/heads/"), link,
                                  live_forge, live_project)[1]:
                current.pop(wid, None)
        if json.dumps(current, sort_keys=True) != before:
            backfills_write_unlocked(current)
            return backfill_revision()
    return backfill_read


def _face(u):
    return {"name": u.get("login") or u["username"], "avatar": u.get("avatar_url")}


def mr_summary(r, mr):
    """last.json's projection of a forge MR (the raw `_discussions` etc. stay out of it)."""
    pipeline = (mr.get("head_pipeline") or {}).get("status")
    phase = mr.get("_ci_phase") if r["forge"] == "github" else {
        "running": "ci_running", "created": "ci_queued", "pending": "ci_queued", "waiting_for_resource": "ci_queued"}.get(pipeline or "")
    return {k: mr.get(k) for k in ("iid", "web_url", "title", "state", "draft", "created_at", "updated_at", "merged_at")} | {
        "ref": ref(r["forge"], mr["iid"]), "forge": r["forge"],
        "author": mr["author"].get("login") or mr["author"]["username"], "role": "author" if mr["author"]["username"] == _me() else "review",
        "fork": bool(mr.get("fork")) or (bool(mr.get("source_project_id")) and bool(mr.get("target_project_id"))
                                         and mr["source_project_id"] != mr["target_project_id"]),
        # Basement card byline: forge avatars, username on hover
        "by": _face(mr["author"]), "assignees": [_face(a) for a in mr.get("assignees") or []],
        # hex signals (dashboard): as of this scan
        "pipeline": pipeline, "ci_phase": phase, "conflicts": mr.get("has_conflicts", False),
        "target_oid": mr.get("target_oid"),
        "threads": len(unresolved(mr)), "approvals": len(mr.get("_approved_by", [])),
        "threads_fingerprint": hashlib.sha1(json.dumps(sorted(thread_line(d) for d in unresolved(mr))).encode()).hexdigest()[:12],
        "approvals_required": mr.get("_approvals_required", 0), "mergeable": mr.get("detailed_merge_status") == "mergeable", "rebase": mr.get("detailed_merge_status") == "need_rebase",
        # hover card (dashboard)
        "source_branch": mr.get("source_branch"), "target_branch": mr.get("target_branch"), "labels": mr.get("labels", []),
        "description": (mr.get("description") or "")[:2000],  # Basement ⌘J matches on it; ponytail: first 2000 chars
        "milestone": (mr.get("milestone") or {}).get("title"), "approved_by": mr.get("_approved_by", []),
        "pipeline_url": (mr.get("head_pipeline") or {}).get("web_url"),
        "sha": mr.get("sha"), "reviewed_sha": mr.get("_reviewed_sha"),  # the review prompt's {sha} and {last_review_sha}
        "reviewed_base": mr.get("_reviewed_base"),  # and {last_review_base}: GitLab's only, a GitHub review carries none
        "todo_threads": [thread_line(d) for d in unresolved(mr) if awaiting_me(d)][:40],
        "failed_jobs": mr.get("_failed_jobs", [])[:40],  # the Resolve threads / Fix CI prompts' {threads} / {failed_jobs}
        "threads_total": sum(1 for d in mr.get("_discussions", []) if d["notes"] and d["notes"][0].get("resolvable")),
        "verify": verify_status(r["project"], mr["iid"], mr.get("sha"), r)}


class RowScanner:
    """Finds each row's MR (listing first, then per-branch lookups) and evaluates its next step. Thread-safe per row."""

    def __init__(self, listing, cache, backfills, terminals, roster, save, prev_rows=None):
        self.open_by_branch, self.closes, self.milestones, self.listed = listing
        self.cache, self.backfills, self.terminals, self.roster, self.save = cache, backfills, terminals, roster, save
        self.prev_rows = prev_rows or {}
        self.prune_candidates = []
        self.stack_ctx = None  # stack_context(): this scan's stack graph, for cascade_of
        self.newly_merged = []  # campaign members this scan saw merge (campaigns.rollup)
        self.campaigns = None  # (campaigns.json as loaded, this scan's rows, the previous scan's): sync_closed's inputs

    def persist(self):
        """After keep() accepted this scan: only an accepted scan moves the stack graph and the campaigns on (a stale one
        never re-pins a cascade)."""
        if ctx := self.stack_ctx:
            stacks_mod = _mod("stacks")
            stacks_mod.update(lambda d: stacks_mod.observe(stacks_mod.apply(d, ctx["changes"]), ctx["listing"], ctx["scanned"]))
        if self.campaigns and self.campaigns[0]["campaigns"]:
            _, rows, prev_list = self.campaigns
            camps_mod = _mod("campaigns")
            camps_mod.update(lambda d: camps_mod.sync_closed(camps_mod.mark_merged(d, self.newly_merged), rows, prev_list))

    def closing(self, r, issue):
        """The open MR/PR that closes issue N ("Merge MR for #N")."""
        if r["forge"] == "github":
            return self.closes.get((r["project"], issue))
        try:
            hits = [m for m in gl(f"projects/{pid(r['project'])}/issues/{issue}/closed_by") if m["state"] == "opened"]
        except RuntimeError:  # no such issue (or not visible): fall back to the branch
            return None
        return hits[0]["iid"] if hits else None

    @staticmethod
    def by_branch(r, branch):
        """Newest MR/PR of any state whose source branch is this one."""
        if r["forge"] == "github":
            hits = gh("pr", "list", "-R", forge_repo(r["project"]), "--head", branch, "--state", "all", "--limit", "1", "--json", "number")
            return hits[0]["number"] if hits else None
        q = urllib.parse.urlencode({"source_branch": branch, "state": "all", "order_by": "created_at"})
        hits = gl(f"projects/{pid(r['project'])}/merge_requests?{q}")
        return hits[0]["iid"] if hits else None

    def find_mr(self, r):
        upstream, tracked = lookup_branch(r)
        gitlab = r["forge"] == "gitlab"
        named = re.fullmatch(r"mr-(\d+)(?:-.*)?", r["branch"])  # review checkouts: mr-5191 (adopt names PR ones mr-N too)
        iid = (r["linked_mr"] or self.open_by_branch.get((r["project"], upstream))
               or self.open_by_branch.get((r["project"], r["branch"])) or (named and int(named[1])))
        if not iid and (m := re.search(r"!(\d+)" if gitlab else r"^(?:Review|Merge) #(\d+)", r["comment"])):  # old status line: "Thread !129 — dispatched …"
            iid = int(m[1])
        if not iid and (m := ISSUE_GOAL_RE.match(r["goal"])):  # a sent plan: the MR/PR that closes its issue
            iid = self.closing(r, int(m[1]))
        by_name = not iid
        if by_name:
            iid = self.by_branch(r, upstream)
        if not iid:
            return None
        mr = cached_mr_details(r["project"], iid, r["forge"], self.listed.get((r["project"], iid)), self.cache)
        if by_name and not tracked and mr.get("state") != "opened" and not holds_tip(r, mr):
            return None  # an older finished PR from a reused branch name, not this workspace's work
        if mr.get("_default_branch") and mr.get("target_branch") != mr["_default_branch"]:
            mr["_base_mr"] = self.open_by_branch.get((r["project"], mr["target_branch"]))  # stacked: the PR its base comes from
        if self.stack_ctx and mr.get("state") == "opened" and mr["author"]["username"] == _me():
            cascade_of(r, mr, self.stack_ctx | {"by_branch": self.by_branch})
        return mr

    def one(self, r):
        ls = _mod("lifestage")
        try:
            mr = self.find_mr(r)
            if not r.get("_base_branch") and (mr or {}).get("_default_branch"):
                r["_base_branch"] = mr["_default_branch"]
            remembered = self.backfills.get(r["id"])
            if remembered and "resolved_mr" in remembered and remembered["resolved_mr"] != (mr or {}).get("iid"):
                r["goal"] = "" if STATUS_LINE_RE.search(r["comment"]) else r["comment"]
                r["_goal_backfill"] = False
                if self.save:
                    self.prune_candidates.append((r["id"], remembered, (mr or {}).get("iid")))
            r["mr"] = mr and mr_summary(r, mr)
            r["branch_gone"] = not mr and upstream_gone(r)
            r["next"] = evaluate(r, mr, self.milestones.get(r["project"]))
            r["_base_next"] = r["next"].copy()  # agent overlay may append failover instructions to the visible action
            life = ls.place(r)  # before the overlay: who the step itself is waiting on
            agent_overlay(r, self.terminals)
        except Exception as e:
            retryable, cls = _retryable_forge_error(e)
            if not retryable and getattr(e, "_gl_tool", None) in FORGE_TOOLS and \
                    (getattr(e, "_gl_class", None) or "other") in STALE_CLOCK_CLASSES:  # a token renewed mid-scan, a
                retryable, cls = True, getattr(e, "_gl_class", None) or "other"  # proxy page: ride the stale clock
            if retryable:  # 429, 5xx, timeout or network blip: carry the last good row forward instead of blanking MR
                prev = self.prev_rows.get(r["id"])  # bounded like a listing failure: one MR's details failing for good
                return stale_forge_row(r, _carry_forward(prev, cls), cls, self.roster,  # turns into an error row that says so
                                       reason="greenlight couldn't evaluate this MR; it tries again on the next scan",
                                       since=_alone_since(prev))
            why = (getattr(e, "_gl_err", None) or "").strip() or str(e)  # stderr, not argv (gh's GraphQL query would fill it)
            kind = getattr(e, "_gl_class", None)
            r["mr"], r["next"] = None, {"step": "error", "owner": "me",
                                        "action": f"greenlight couldn't evaluate{f' ({kind})' if kind else ''}: {why}"[:300]}
            r["_stale_lasting"] = True  # won't clear by itself: asked even when the card had an MR (_mr_inconclusive)
            life = ls.place(r)
        r["life"] = ls.now(life, r["agent"]["state"], "logged out" in r["next"].get("action", ""), ls.block_of(r, self.roster),
                           r["agent"].get("asking"))
        return r


def stack_context(listed, failed, pairs):
    """This scan's stack graph from the open listings (listed: {(project, iid): PR/MR}); a project whose listing failed
    is left out of `scanned`, so its remembered edges are never pruned on a blip."""
    stacks_mod = _mod("stacks")
    listing: list[dict] = []
    for (proj, iid), m in listed.items():
        gh_pr = "headRefName" in m
        listing.append({"forge": "github" if gh_pr else "gitlab", "project": proj, "iid": iid,
                        "source": m.get("headRefName" if gh_pr else "source_branch"),
                        "target": m.get("baseRefName" if gh_pr else "target_branch"), "sha": m.get("headRefOid" if gh_pr else "sha")})
    graph = stacks_mod.parents(listing)
    _, depth, cycles = stacks_mod.order(graph)
    return {"graph": graph, "depth": depth, "cycles": cycles, "edges": stacks_mod.load()["edges"], "listing": listing,
            "open": {(m["project"], m["source"]) for m in listing}, "changes": [],
            "scanned": {(forge, proj) for forge, proj in pairs if (forge, proj) not in failed}}


def _previous_scan():
    """-> (last.json as a dict, its rows by worktree id)."""
    prev_file = STATE / "last.json"
    try:
        prev = json.loads(prev_file.read_text()) if prev_file.exists() else {}
    except (OSError, ValueError):
        prev = {}
    prev = prev if isinstance(prev, dict) else {}
    return prev, {r["id"]: r for r in prev.get("rows", []) if isinstance(r, dict) and "id" in r}


def scratch_row(r):
    """An agent's or a tool's scratch checkout (a branch under /tmp or ~/.cache) with no goal, no MR and no agent: not a
    workspace, so off the board and out of "what's this workspace for?" (ade_common.hidden_scratch). Never removed."""
    return ade_common.hidden_scratch(r.get("path"), goal=r.get("goal") or "", mr=r.get("mr"),
                                     agents=(r.get("agent") or {}).get("state") not in (None, "none"))


def _evaluate_rows(rows, prev_rows, failed, scanner):
    """Every row's MR and next step: live where its project listed, carried forward (stale) where it didn't."""
    for r in rows:
        p = prev_rows.get(r["id"])
        if p and p.get("goal") == r["goal"] and p.get("comment") == r["comment"] and p.get("_revisit"):
            r["_revisit"] = p["_revisit"]
    prev_list = list(prev_rows.values())
    camps_mod = _mod("campaigns")
    camps = camps_mod.load()
    camps_mod.annotate(rows, camps, prev_list)  # r["_campaign"]: a member's merge waits on its upstream ones
    down = down_forges({(r["forge"], r["project"]) for r in rows}, failed)
    stale = [stale_forge_row(r, _carry_forward(p, cls, d), cls, scanner.roster, since=_alone_since(p, d), down=d)
             for r in rows if (cls := failed.get((r["forge"], r["project"])))
             for p, d in [(prev_rows.get(r["id"]), r["forge"] in down)]]
    live_rows = [r for r in rows if (r["forge"], r["project"]) not in failed]
    branch_cache = _batch_repo_branch_info(live_rows) if len(live_rows) > 1 else {}

    def _eval_one(r):
        prev_cache = getattr(_SCAN_BRANCH_INFO, "by_repo", None)
        _SCAN_BRANCH_INFO.by_repo = branch_cache
        try:
            return scanner.one(r)
        finally:
            _SCAN_BRANCH_INFO.by_repo = prev_cache

    if len(live_rows) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(min(8, len(live_rows))) as ex:
            rows = list(ex.map(_eval_one, live_rows)) + stale
    else:
        rows = [_eval_one(r) for r in live_rows] + stale
    after_holds(rows, prev_list)  # a one-workspace scan (a micro-tick) sees #N in the last full scan's rows
    asking_holds(rows)
    scanner.newly_merged = camps_mod.rollup(rows, camps, prev_list)  # r["campaign"]: its campaign's progress and its place in it
    scanner.campaigns = (camps, rows, prev_list)
    return rows


def after_holds(rows, known=()):
    """A goal that says "(after #N)", "after #N merges" or "land #N first": while #N is another workspace's open MR in the same
    repo, the row waits on it (owner dependency): nothing dispatched, and no "a dispatch didn't move it" question. Once #N
    merges (or its workspace is gone) the row goes on as its steps say. An agent at work here is left alone. known: the last
    scan's rows, for a scan of fewer workspaces; this scan's own rows win."""
    seen = {(r.get("project"), (r.get("mr") or {}).get("iid")): r for r in [*known, *rows]}
    open_mrs = {k: r for k, r in seen.items() if (r.get("mr") or {}).get("state") == "opened"}
    for r in rows:
        nxt = r.get("next") or {}
        if nxt.get("owner") in (None, "done", "parked", "working"):
            continue
        for m in AFTER_RE.finditer(r.get("goal") or ""):
            n = int(next(g for g in m.groups() if g))
            if (dep := open_mrs.get((r.get("project"), n))) is not None and dep.get("id", dep) != r.get("id", r):
                r["next"] = {**nxt, "owner": "dependency", "cmd": None,
                             "action": f"waiting on {ref(r.get('forge'), n)} to merge first (the goal says after {ref(r.get('forge'), n)})"}
                break
    return rows


STALE_FORGE_MAX_SECS = 1800  # one repo failing alone this long (its forge fine) turns into an error row that says why
STALE_IDLE_GAP_SECS = 7200  # a gap past the slowest schedule (1 h) means asleep/paused: restart an unescalated blip's clock


def _alone_since(prev, forge_is_down=False):
    """When this repo started failing on its own with a blip: the previous row's `_stale_since`, but only if that row was
    a carried blip too. Time its forge spent down, or a different (lasting) failure before, doesn't count. A long idle gap
    (asleep, paused automation) restarts an unescalated blip's clock; already-lasting rows and pre-upgrade rows without
    `_stale_seen` keep their clock."""
    p = prev or {}
    if forge_is_down or not p.get("_stale_forge") or p.get("_stale_down") or p.get("_stale_class") not in STALE_CLOCK_CLASSES:
        return None
    seen = p.get("_stale_seen")
    gap = max(float(STALE_IDLE_GAP_SECS), float(CONFIG.get("stale_forge_max_secs", STALE_FORGE_MAX_SECS)))
    if seen and not p.get("_stale_lasting") and time.time() - float(seen) > gap:
        return None  # no scan saw it for a while (asleep, paused): that time isn't time spent failing
    return p.get("_stale_since")


def _carry_forward(prev, cls, forge_is_down=False):
    """The last good row to keep while a listing fails: for a blip (429, 5xx, timeout, network), or while its whole forge
    is down (an expired login too: the row's facts didn't change, the access did; the outage ping says so). One repo's
    404 or rejection won't clear by itself, so that row turns into an owner-`me` error that says why."""
    if (prev or {}).get("next", {}).get("step") == "error":
        return None  # an error row has no facts to keep: rebuild its diagnosis from this failure
    if forge_is_down:  # the outage ping speaks for these rows
        return prev
    since = _alone_since(prev)
    limit = float(CONFIG.get("stale_forge_max_secs", STALE_FORGE_MAX_SECS))
    if cls not in STALE_CLOCK_CLASSES or since and time.time() - since > limit:
        return None  # a lasting failure, or a "blip" that never cleared on its own: say so instead of showing old facts
    return prev


def _finish_rows(rows, prev_rows, only, save):
    """Sort, give each row its card key, and note what changed since the last scan."""
    rows.sort(key=lambda r: (OWNERS.index(r["next"]["owner"]), r["project"], r["name"]))
    import ws_state
    if only is not None:  # its card key is the one the full scan gave it (keyed() picks keys against every row's name)
        for r in rows:
            if (p := prev_rows.get(r["id"])) and p.get("card") and not r.get("card"):
                r["card"] = p["card"]
    ws_state.keyed(rows, migrate=save)  # previews resolve legacy identities without writing owner pointers
    verifier_not_builder(rows)  # needs each row's card key
    if only is None:
        try:
            import conflict_radar
            conflict_radar.annotate(rows, CONFIG)  # sibling workspaces' file and hunk overlaps: rows' `overlaps`
        except Exception:  # noqa: BLE001 - the radar is advisory; a scan never fails on it
            pass
    else:  # a one-row scan has no siblings to compare: keep what the last full scan found
        for r in rows:
            if (p := prev_rows.get(r["id"])) and "overlaps" in p:
                r["overlaps"] = p["overlaps"]

    _ensure_state_dir()
    for r in rows:
        p = prev_rows.get(r["id"])
        if p and (p["next"]["step"], p["next"]["owner"]) != (r["next"]["step"], r["next"]["owner"]):
            r["changed"] = f"{p['next']['step']}/{p['next']['owner']} → {r['next']['step']}/{r['next']['owner']}"
    return rows


def _save_scan(result, only, backfill_read, prune_candidates, after=None):
    """Save a scan: a full one through keep(), a --workspace one merged by keep_rows(). -> the saved result, or None to
    retry (the goal backfills changed under it), or "full" when a one-row scan has no full scan to merge into."""
    rows = result["rows"]
    try:
        if only is not None:
            if not keep_rows(rows, result["scan_started_ns"], result["scan_clock_id"],
                             expected_backfill_revision=backfill_read, started=result.get("started")):
                return "full"
        elif not keep(result, expected_backfill_revision=backfill_read):
            return json.loads((STATE / "last.json").read_text())
    except BackfillChanged:
        return None
    saved = json.loads((STATE / "last.json").read_text())
    if only is not None:
        saved = saved | {"rows": [r for r in saved["rows"] if r.get("id") in {x["id"] for x in rows}]}
    save_followups(rows, prune_candidates)
    if after:
        after()
    return saved


def _scan(save=True, only=None, fresh=False, _backfill_retries=0):
    scan_started_ns = time.monotonic_ns()
    started = int(time.time())  # wall clock, for the dashboard: a scan that began after an action can show its result
    clock_id = scan_clock_id()
    with diag.span("scan_phase", name="worktrees", one=only is not None):
        wts, projects, terminals = _scan_inputs(only)
    backfill_before = backfill_revision()
    backfills = backfills_load()
    backfill_read = backfill_revision()
    if backfill_before != backfill_read:
        if _backfill_retries >= 2:
            raise OSError("goal backfill changed repeatedly during scan")
        return _scan(save=save, only=only, fresh=fresh, _backfill_retries=_backfill_retries + 1)
    rows, skipped, superseded_backfills = _scan_rows(wts, projects, backfills, save=save)
    if only is not None:  # scan --workspace: just this row (the other rows' facts stay as last.json has them)
        rows = pick_workspace(rows, only)
        superseded_backfills = {k: v for k, v in superseded_backfills.items() if k == rows[0]["id"]}
    if superseded_backfills and save:
        backfill_read = _prune_superseded(superseded_backfills, projects, backfill_read)

    # One open-MR/PR listing per project resolves most branches without per-branch lookups.
    local_rows = [r for r in rows if r.get("local") or r.get("rebase")]
    rows = [r for r in rows if not r.get("local") and not r.get("rebase")]
    for r in local_rows:
        if r.get("rebase"):
            _rebase_question(r, terminals)
    pairs = {(r["forge"], r["project"]) for r in rows}
    with diag.span("scan_phase", name="listings", one=only is not None):
        open_by_branch, closes, milestones, listed, failed = list_projects(pairs, notify=only is None, strict=only is not None)
    mr_cache = MrCache(full_scan=only is None, force_refresh=fresh or only is not None)
    prev, prev_rows = _previous_scan()
    scanner = RowScanner((open_by_branch, closes, milestones, listed), mr_cache, backfills, terminals,
                         _mod("lifestage").blocks(), save, prev_rows=prev_rows)  # blocks(): MRs someone is waiting on me for
    scanner.stack_ctx = stack_context(listed, failed, pairs)
    with diag.span("scan_phase", name="evaluate", one=only is not None):
        rows = _evaluate_rows(rows, prev_rows, failed, scanner) + local_rows
    hid = set()  # scratch rows hidden, not removed: never "removed" in the report
    if only is None:  # an asked-for one-workspace scan keeps its row
        hid = {r["id"] for r in rows if not r.get("rebase") and scratch_row(r)}
        rows = [r for r in rows if r["id"] not in hid]
    mr_cache.save(prune=only is None, spare=failed)
    if (diag_d := getattr(_flight, "span", None)) is not None:  # not truthiness: scan_cli's span dict is still empty here
        diag_d.update(mr_cache_hits=mr_cache.hits, mr_cache_misses=mr_cache.misses, stale_projects=len(failed) or None)
    rows = _finish_rows(rows, prev_rows, only, save)
    gone = [] if only is not None else [p["name"] for i, p in prev_rows.items() if i not in {r["id"] for r in rows} | hid]
    scan_id = uuid.uuid4().hex
    if save:
        for r in rows:
            r["_scan_id"] = scan_id
    result = {"scan_id": scan_id, "scan_started_ns": scan_started_ns, "scan_clock_id": clock_id,
              "started": started, "ts": int(time.time()), "prev_ts": prev.get("ts"), "skipped": skipped, "gone": gone, "rows": rows}
    if not save:  # an actionable precheck mustn't overwrite the snapshot the run's report diffs against
        return result
    saved = _save_scan(result, only, backfill_read, scanner.prune_candidates, after=scanner.persist)
    if saved is None:
        if _backfill_retries >= 2:
            raise OSError("goal backfill changed repeatedly during scan")
        return _scan(save=save, only=only, fresh=fresh, _backfill_retries=_backfill_retries + 1)
    if saved == "full":  # no full scan to merge into yet: this first one has to be full
        return scan(save=save)
    return saved


def save_followups(rows, prune_candidates):
    """After a saved scan: drop goal backfills the accepted rows superseded, and record backfilled goals' decisions."""
    import ws_state
    if prune_candidates:
        with backfill_lock(), ws_state.lock():
            accepted = {r["id"]: (r.get("mr") or {}).get("iid") for r in json.loads((STATE / "last.json").read_text())["rows"]}
            current = backfills_load()
            before = json.dumps(current, sort_keys=True)
            for wid, remembered, iid in prune_candidates:
                if wid in accepted and accepted[wid] == iid and current.get(wid) == remembered:
                    current.pop(wid, None)
            if json.dumps(current, sort_keys=True) != before:
                backfills_write_unlocked(current)
    for r in rows:
        if r.get("_goal_backfill") and (r.get("mr") or {}).get("ref"):
            _mod("decisions").backfilled_goal(r["id"], r["mr"]["ref"], r["goal"], r.get("project"), r.get("forge"))
    warn_untrusted()  # a committed playbook held back for want of your approval: ask once


def scan_clock_id():
    """Identify a boot so monotonic scan starts are comparable across processes, not across reboots."""
    global _SCAN_CLOCK_ID
    if _SCAN_CLOCK_ID is not None:
        return _SCAN_CLOCK_ID
    with _CACHE_LOCK:
        if _SCAN_CLOCK_ID is not None:
            return _SCAN_CLOCK_ID
        try:
            cid = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            try:
                cid = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True,
                                     timeout=2, check=True).stdout.strip() or "unknown"
            except (OSError, subprocess.SubprocessError):
                cid = "unknown"
        if cid != "unknown":
            _SCAN_CLOCK_ID = cid
        return cid


def keep(result, expected_backfill_revision=ANY_BACKFILL_REVISION):
    _ensure_state_dir()
    import ws_state
    with backfill_lock(), ws_state.lock():
        if expected_backfill_revision is not ANY_BACKFILL_REVISION and backfill_revision() != expected_backfill_revision:
            raise BackfillChanged()
        saved = STATE / "last.json"
        try:
            previous = json.loads(saved.read_text())
            previous_started = previous.get("scan_started_ns", 0)
        except (OSError, ValueError):
            previous = {}
            previous_started = 0
        same_clock = (result.get("scan_clock_id") == previous.get("scan_clock_id")
                      and result.get("scan_clock_id") != "unknown")
        if same_clock and result.get("scan_started_ns", 0) < previous_started:
            patches = previous.get("dashboard_merges") or []
            baseline = previous.get("accepted_scan_started_ns", previous.get("dashboard_base_started_ns", previous_started))
            if not patches or result.get("scan_started_ns", 0) < baseline:
                return False
            rows = [row.copy() for row in result["rows"]]
            for patch in patches:
                for i, row in enumerate(rows):
                    mr = row.get("mr") or {}
                    same_request = (row.get("forge"), row.get("project"), mr.get("iid")) == \
                                   (patch.get("forge"), patch.get("project"), patch["iid"]) and \
                                   (patch.get("request") or mr.get("sha") == patch["sha"])
                    same_worktree = patch.get("request") or row.get("path") == patch.get("path") and row.get("id") == patch.get("id")
                    if same_request and same_worktree and mr.get("state") in ("opened", "open"):
                        merged = row.copy()
                        merged["mr"] = mr | {"state": "merged"}
                        if "next" in patch["row"]:
                            merged["next"] = patch["row"]["next"]
                        merged["life"] = _mod("lifestage").place(merged) if patch.get("request") else patch["row"].get("life", merged.get("life"))
                        rows[i] = merged
            result = result | {"rows": rows, "scan_started_ns": previous_started, "dashboard_merges": patches,
                               "dashboard_base_started_ns": previous.get("dashboard_base_started_ns", previous_started),
                               "accepted_scan_started_ns": result.get("scan_started_ns", 0)}
        result = _replay_row_patches(result, previous if isinstance(previous, dict) else {})
        result = result | {"rows": [row.copy() for row in result["rows"]]}
        scan_id = result.setdefault("scan_id", uuid.uuid4().hex)
        for row in result["rows"]:
            row["_scan_id"] = scan_id
        _write_last(result)
        close_stale(result["rows"], scan_started=result.get("started"))
    return True


def outbox(ev):
    _ensure_state_dir()
    path = STATE / "outbox.jsonl"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab+") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")  # keep a killed append from swallowing the next event
        fh.write((json.dumps({"ts": int(time.time())} | ev) + "\n").encode())


def pinged(update=None):
    """Open questions keyed by workspace name or id: {key: ts}. ~/.greenlight/pinged.json"""
    f = STATE / "pinged.json"
    if update is None:
        try:
            return json.loads(f.read_text()) if f.exists() else {}
        except (OSError, ValueError):
            return {}
    _ensure_state_dir()
    tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(update))
    os.replace(tmp, f)


def _publication_changed(key, binding, reuse, started):
    """Check the original question after composition, under the same lock as delivery."""
    book = _mod("decisions")
    row = next((r for r in book.rows() if r.get("id") == binding["worktree_id"]), None)
    if not row or not _mod("fullsend").publication_current(row, binding):
        return True
    if reuse:
        # Later attempts append a counter or audit key. Undo must not reopen an older attempt.
        prefix = re.sub(r":\d+$", "", key)
        last: dict = next((d for d in reversed(book.load()) if d.get("key") == prefix or str(d.get("key")).startswith(prefix + ":")), {})
        if last.get("id") != reuse["id"]:
            return True
    return bool(stuck_moot(key, {"ts": started} | binding, row, {}))


def ping(text, key=None, ws=(), kind=None, proactive=False, ask=False, *, auto_ok=False, reuse=None, never_auto=False, verbatim=False, dedupe=True, publication=None, extra=None, meta=None, infer_ws=True):
    """Serialize the decision, audit and outbox path across concurrent scans. A question about a Full send workspace goes out as
    asks.compose writes it. auto_ok: its first option may be given for you though it's an `ask`. reuse: a record whose answers this repeats.
    never_auto: an `ask` whose written answers are never given for you either (you opened its answer window: asks.write_for).
    verbatim: ask the original question directly so a model cannot paraphrase or omit findings.
    dedupe: when True (default), collapse repeated pings with the same situation fingerprint into the existing record;
    when "open", dedupe only into open or auto-resolved records (never mute against dismissed/cleared records)."""
    ask = ask or never_auto or verbatim
    dedupe = False if (key or "").startswith("@undo:") else dedupe
    started = int(time.time())
    _ensure_state_dir()
    q = None
    if reuse and reuse.get("acts"):
        q = {f: reuse[f] for f in ("options", "shown", "acts")} | {"text": f"{text}\nOptions: {' | '.join(reuse['shown'])}", "raw": text, "auto": None}
        if reuse.get("loop_breaker"):
            q["loop_breaker"] = True
            q["loop_snapshot"] = reuse.get("loop_snapshot", {})
        if reuse.get("fs_generation") and (key or "").startswith("@undo:") and ":publish@" in (reuse.get("key") or ""):
            # A corrected publication answer belongs to the original commit and assignment, even during a rescan.
            key, ws = reuse["key"], [reuse["worktree_id"]]
            publication = {f: reuse.get(f) for f in (*_mod("decisions").FIELDS, "fs_generation")} | {"undo_of": reuse["id"]}
    elif not verbatim and not proactive and not (key or "").startswith("@undo:") and _full_send_of([*([key] if key and not key.startswith("@") else []), *ws]):
        try:  # before the lock: a model writes it
            q = _mod("asks").compose(text, key, ws, kind, ask, auto_ok, never_auto=never_auto)
        except Exception as e:  # noqa: BLE001 - the caller's own question still goes out
            diag.event("ping", ping_kind=kind, op="compose", err=type(e).__name__)
    if q and never_auto:
        q = q | {"auto": None}
    with (STATE / "ping.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if reuse and reuse.get("loop_breaker") and not _mod("asks").attempts_current(reuse.get("loop_snapshot", {})):
            return None  # a failed action must not replace a newer diagnostic with its old choices
        if publication and _publication_changed(key, publication, reuse, started):
            return {"superseded": True}
        if publication and q:
            q["binding"] = publication
        return _ping(text, key, ws, kind, proactive, ask, q, publication=publication, extra=extra, reuse=bool(reuse), never_auto=never_auto or verbatim, dedupe=dedupe, meta=meta, infer_ws=infer_ws)


def _full_send_of(keys, *, generation=False):
    """(card key, model) when a question is about a workspace in full send (scripts/fullsend.py), else None."""
    try:
        import fullsend  # noqa: PLC0415
        snapshot = fullsend.members()
        found = [fullsend.member(wid=k, snapshot=snapshot) or fullsend.member(card=k, snapshot=snapshot) for k in dict.fromkeys(keys)]
        if not found or not all(found) or any(m is not found[0] and m != found[0] for m in found):
            return None  # one workspace, in full send; a grouped ping (A, B, C) with any of them outside it is asked
        pair = (found[0].get("card") or found[0].get("name"), fullsend.model())
        return (*pair, found[0]) if generation else pair
    except Exception:  # noqa: BLE001 - a broken full-send file only means the question is asked
        return None


def _log_full_send_call(fs, prop, kind, audit_id):
    """The Full send log's line for a question Chief answered for you: the pick, how sure, the model, and its undo."""
    try:
        import ws_state  # noqa: PLC0415
        ws_state.record_activity(fs[0], f"Chief answered for you: {prop['choice']}", kind="decided", step=kind,
                                 detail=f"undo: autonomy.py undo {audit_id}", prob=prop.get("prob"), model=fs[1])
    except Exception as e:  # noqa: BLE001 - the answer stands; only its log line is lost
        print(f"full send log: {e}", file=sys.stderr)


_KNOWN_PING_KINDS = diag.KNOWN_KINDS


def _outbox_kind(kind, key, decision_ws, text, decisions_mod, resolved=None):
    """The outbox's `ping_kind`: a privacy-safe token the app logs in the diag trail (never a custom lifecycle step or workspace name).
    The outbox's own `kind` stays the raw kind delivery policy keys on (#636). resolved: kind_of()'s answer when the caller has it."""
    if kind:
        s = decisions_mod.slug(kind)
        return s if s in _KNOWN_PING_KINDS else "custom"
    k = resolved or decisions_mod.kind_of(kind, key, decisions_mod.situations(decision_ws, text))
    if key and key.startswith("@"):
        return k if diag.token(k) else "other"
    return k if k in _KNOWN_PING_KINDS else "custom"


def _trail_kind(kind, decisions_mod):
    """A caller's kind for the diag trail: a known kind's slug, else "custom" (None stays None)."""
    return _outbox_kind(kind, None, (), "", decisions_mod) if kind else None


def delivery_policy(kind, cfg=None):
    """Return the delivery policy ('banner', 'desk', or 'board') for a ping kind from config.json + defaults."""
    return _mod("autonomy").delivery_policy(kind, cfg=cfg, state=STATE)


def _dedupe_ping(text, key, display_ws, decision_ws, kind, decisions_mod, delivery_meta, trail, *, mute_dismissed=True, deadline=None):
    """Dedupe pings by situation fingerprint (kind, worktree, step, normalised options). trail: the ping's diag fields, logged
    once here with outcome="deduped" in place of the delivered event (#654).
    Returns (deduped_result, match_info). When deduped_result is not None, no new record or banner is sent."""
    try:
        match = decisions_mod.match_ping(text, key=key, ws=decision_ws, kind=kind, window=FLAP,
                                         mute_dismissed=mute_dismissed, deadline=deadline)
    except OSError:
        return None, None
    if not match["deduped"]:
        return None, match
    live_key = match.get("key")
    if match["open"] and live_key:
        cur = pinged()
        drop = match.get("old_key") if match.get("reopened") and match.get("old_key") != live_key else None
        if live_key not in cur or (drop and drop in cur):
            cur.pop(drop, None)
            pinged(cur | {live_key: int(time.time())})
    if match.get("reopened"):  # sync the app's inbox quietly without sending a second banner
        outbox({"reopen": match.get("old_key") or live_key or "", "record": match["id"],
                "question": match["question"], "options": match["options"]}
               | ({"deadline": match["deadline"]} if match.get("deadline") else {})
               | ({"key": live_key} if live_key else {}) | ({"ws": display_ws} if display_ws else {}) | delivery_meta)
    diag.event("ping", **trail, outcome="deduped", n=match["asked"])
    print(f"skipped: situation {match['fp']} already asked ({match['asked']}x)")
    return {"deduped": match["id"], "count": match["asked"], "open": match["open"], "key": live_key}, match


def _composed_matches(q, saved, decisions_mod):
    """Whether the saved decision record still matches the workspace, repo and kind that asks.compose's bar saw."""
    if not isinstance(saved, dict):
        return False
    if "kind" in q and decisions_mod.slug(saved.get("kind") or "") != q["kind"]:
        return False
    if "repo" in q and saved.get("repo") != q["repo"]:
        return False
    if "worktree_id" in q and saved.get("worktree_id") != q["worktree_id"]:
        return False
    return not ("workspace" in q and saved.get("workspace") != q["workspace"])


def _send_composed(q, key, display_ws, decision_ws, kind, delivery_meta, *, meta=None):
    """Record and deliver asks.compose's question, or the answer it gives itself. An answer that is the caller's own option comes
    back as {"auto": option}, for the caller to act on; any other is carried out by asks.run_answers. Never one for a kind whose
    outcome rate keeps it below tier 1 (autonomy.outcome_holds): that's asked."""
    decisions_mod = _mod("decisions")
    ev = ({"text": q["text"], "raw": q["raw"]} | ({"key": key} if key else {}) | ({"ws": display_ws} if display_ws else {})
          | ({"deadline": meta["deadline"]} if isinstance(meta, dict) and meta.get("deadline") else {})
          | delivery_meta)
    conf = q.get("confidence")  # the writer's; none on a repeat of an earlier record's answers
    extra = ({f: q[f] for f in ("options", "shown", "acts", "raw")} | q.get("binding", {})
             | ({"loop_breaker": True} if q.get("loop") or q.get("loop_breaker") else {})
             | (meta or {}))
    if "loop_snapshot" in q:
        extra["loop_snapshot"] = q["loop_snapshot"]
    rid = decisions_mod.asked(q["text"], "ping", key, decision_ws, kind, extra=extra
                              | ({"confidence": conf, "sure": q.get("sure")} if conf is not None else {}))  # sure None too: this asking's own
    saved = next((r for r in decisions_mod.load() if r["id"] == rid), None)
    if extra.get("loop_breaker") and saved:
        ev["text"] = saved["question"] + "\nOptions: " + " | ".join(saved["shown"])
    if q.get("loop"):
        if any(e.get("record") == rid for e in outbox_events()):
            return {"asked": rid}
        _mod("autonomy").record_loop_hold(q["loop"], kind, q["raw"], key, display_ws)
    if q["auto"] is not None and not _composed_matches(q, saved, decisions_mod):
        q = q | {"auto": None}  # the scan moved on or two same-named workspaces split between compose and the record
    if q["auto"] is not None and _outcome_held(rid, decisions_mod):
        q = q | {"auto": None}
    if q["auto"] is not None:
        act = q["acts"][q["auto"]]
        resolved_kind = (saved.get("kind") if saved else None) or q.get("kind") or kind
        a = _mod("autonomy").act(rid, {"choice": act["label"], "kind": resolved_kind, "prob": conf, "provider": "fullsend", "raw": q["raw"]}, q["text"], key,
                                 display_ws)
        outbox({"record": rid, "auto": {"id": a["id"], "choice": act["label"]}} | ev)
        _log_full_send_call(_full_send_of(decision_ws), {"choice": act["label"]}, resolved_kind, a["id"])
        if act["id"].startswith("o"):
            return {"auto": act["label"], "id": a["id"]}
    else:
        outbox({"record": rid} | ev)
    if key:
        pinged(pinged() | {key: int(time.time())})
    return {"asked": rid}


def _outcome_held(rid, decisions_mod):
    """Whether the kind the saved record rid has (what calibrate counts it under) is held below tier 1 by its outcome rate.
    The journal is read strictly: one that can't be read (or a record that isn't there) can't vouch for an answer."""
    try:
        recs = decisions_mod._read_strict(decisions_mod.file())
        rec_kind = next(r.get("kind") for r in recs if r.get("id") == rid)
        return not isinstance(rec_kind, str) or not rec_kind or _mod("autonomy").outcome_holds(rec_kind, decisions_mod.calibrate(recs))
    except Exception as e:  # noqa: BLE001 - asked instead
        print(f"autonomy: {e}", file=sys.stderr)
        return True


def _recover_auto(text, key, decisions_mod, autonomy_mod):
    """Recover a committed auto answer whose outbox append failed, without making another decision."""
    records = {r["id"]: r for r in decisions_mod.load()}
    for a in reversed(autonomy_mod.audit_log()):
        r = records.get(a.get("record"))
        if (a.get("act") == "auto" and not a.get("undone") and not a.get("cancelled") and a.get("key") == key
                # a composed question's audit holds the text asks.py wrote, and the caller's text that earned the answer (a re-asked
                # record keeps its first caller's raw)
                and text in (a.get("text"), a["raw"] if "raw" in a else r and r.get("raw"))
                and a.get("ts", 0) > time.time() - FLAP and r and r.get("answer_via") == "auto"):
            if any(e.get("auto", {}).get("id") == a["id"] for e in outbox_events()):
                return None
            rec_kind = a.get("kind") or r.get("kind")
            acts = r.get("acts") if isinstance(r.get("acts"), list) else []
            picked = r.get("picked")
            act = (acts[picked] if isinstance(picked, int) and not isinstance(picked, bool) and 0 <= picked < len(acts)
                   else next((x for x in acts if isinstance(x, dict) and x.get("label") == a.get("choice")), None))
            acting = bool(acts) and not (isinstance(act, dict) and isinstance(act.get("id"), str) and act["id"].startswith("o"))
            outbox({"record": r["id"], "text": text, "key": key, "ws": a.get("ws") or [],
                    "delivery": delivery_policy(rec_kind), **({"kind": rec_kind} if rec_kind else {}),
                    "ping_kind": _outbox_kind(rec_kind, key, a.get("ws") or [], text, decisions_mod),
                    "auto": {"id": a["id"], "choice": a["choice"], "prob": a["prob"]}})
            if acting:
                return {"asked": r["id"]}
            print(f"auto: {a['choice']}  (recovered; undo: autonomy.py undo {a['id']}). Act on it now as the user's answer.")
            return {"auto": a["choice"], "id": a["id"]}
    return None


def _asked_lately(text, key):
    """Why a keyed question isn't sent again now, or ""."""
    # A scan may ask the same workspace question again; don't repeatedly answer it for the user.
    if any(e.get("key") == key and e.get("raw", e.get("text")) == text and e.get("auto") and e.get("ts", 0) > time.time() - FLAP
           for e in outbox_events()):
        return f"{key} was answered for you in the last {FLAP // 3600}h"
    return ""


def _held_by_gate(slug, text, key, autonomy_mod):
    """autonomy.gate()'s refusal of a proactive question, logged and said, or None when it may interrupt."""
    try:
        g = autonomy_mod.gate(slug or "proactive", text)
    except Exception as e:  # a broken gate never swallows a question
        print(f"autonomy: {e}", file=sys.stderr)
        return None
    if g["ok"]:
        return None
    autonomy_mod.audit({"act": "held", "kind": g["kind"], "score": g["score"], "threshold": g["threshold"], "text": text, "key": key})
    print(f"held: {g['kind']} scores {g['score']} < {g['threshold']} (acted on {g['acted']}, dismissed {g['dismissed']}, "
          f"{g['waiting']} waiting); nothing sent")
    return g


def _answer_for_you(ev, prop, fs, slug, kind, decision_ws):
    """Tier 1: the proposal recorded and sent as the answer, or None when it couldn't be logged (the question is asked)."""
    text, key = ev["text"], ev.get("key")
    try:
        with _mod("fullsend")._lock() if fs else contextlib.nullcontext():
            if fs and fs != _full_send_of(decision_ws, generation=True):
                raise ValueError("full send changed while deciding")
            rid = _mod("decisions").asked(text, "ping", key, decision_ws, kind, proposal=prop)
            a = _mod("autonomy").act(rid, prop, text, key, ev.get("ws") or [])
    except Exception as e:  # couldn't log it: ask instead
        print(f"autonomy: {e}", file=sys.stderr)
        return None
    outbox({"record": rid, "auto": {"id": a["id"], "choice": prop["choice"], "prob": prop["prob"], "count": prop["count"], "agree": prop["agree"]}} | ev)
    if fs:
        _log_full_send_call(fs, prop, slug, a["id"])
    print(f"auto: {prop['choice']}  (P {prop['prob']}, {prop['agree']} of {prop['count']} past {slug} answers; "
          f"undo: autonomy.py undo {a['id']}). Act on it now as the user's answer.")
    return {"auto": prop["choice"], "id": a["id"]}


def _deliver(ev, decision_ws, kind, prop, ask, *, meta=None, infer_ws=True):
    """Record the question and send it to the app."""
    key, text = ev.get("key"), ev["text"]
    # Undo must be able to link the user's eventual answer before the app sees this re-ask.
    rid = _mod("decisions").asked(text, "ping", key, decision_ws, kind, proposal=prop, infer_ws=infer_ws, extra=meta)
    # a crash after this exact decision was already delivered: only its key is missing
    sent = not ask and key and not key.startswith("@") and any(
        e.get("record") == rid and e.get("key") == key and e.get("text") == text and e.get("ts", 0) > time.time() - FLAP for e in outbox_events())
    if not sent:
        outbox({"record": rid} | ev)
    if key:
        pinged(pinged() | {key: int(time.time())})
    return {"asked": rid} if rid or ask else None


def _send_loop_hold(loop, q, text, key, display_ws, decision_ws, slug, kind, autonomy_mod, delivery_meta):
    """Log the loop-breaker hold once and deliver the diagnostic ask with its actions (never auto-answered)."""
    if q and q.get("loop") and q["loop"] != autonomy_mod.loop_state(slug, ws=decision_ws, text=text):
        return None  # the loop changed while waiting for ping.lock, let the next tick ask from current state
    # Quota may have changed since compose. Recheck under ping.lock without consuming the key on deferral.
    diag_q = _mod("asks").diagnostic_ask(raw=text, loop=loop, ws=decision_ws)
    if diag_q["defer"]:
        return None
    return _send_composed(diag_q, key, display_ws, decision_ws, kind, delivery_meta)


def _loop_for_ping(prop, slug, key, decision_ws, text, reuse, never_auto, autonomy_mod, ask=False):
    """Loop-breaker state for a ping (from `prop`, or directly for an `ask=True` stuck fork: autonomy.loop_applies)."""
    if reuse or never_auto or (key or "").startswith("@undo:") or not autonomy_mod.loop_applies(text, ask):
        return None
    if (prop or {}).get("loop"):
        return prop["loop"]
    if slug == "agent-stuck":
        return autonomy_mod.loop_state(slug, ws=decision_ws, text=text)
    return None


def _drop_looped_auto(q, slug, decision_ws, text, autonomy_mod):
    """q without its auto answer when the step started looping while the model wrote it (checked under ping.lock): a
    question with answers of its own (Push it) is never answered for you on a looping step."""
    if q.get("auto") is not None and slug == "agent-stuck" and autonomy_mod.loop_state(slug, ws=decision_ws, text=text):
        return q | {"auto": None}
    return q


def _checked_loop(prop, q, *args):
    """Keep the original question manual when history is unavailable."""
    try:
        loop = _loop_for_ping(prop, *args)
        if not loop and (prop or {}).get("loop"):
            return None, None, None  # custom options, even if composed before the loop started
        return loop, prop, q
    except OSError:
        return None, None, None


def _ping_proposal(q, slug, eff_kind, key, decision_ws, text, reuse, never_auto, autonomy_mod, ask):
    """Resolve loop hold, autonomy proposal, and Full send context for a ping."""
    if q and (q.get("loop") or ask or not slug):
        loop = q.get("loop") or (_loop_for_ping(None, slug, key, decision_ws, text, reuse, never_auto, autonomy_mod, ask)
                                 if q.get("auto") is not None else None)
        if loop:
            return loop, None, None, q if q.get("loop") else None
        return None, None, None, _drop_looped_auto(q, eff_kind, decision_ws, text, autonomy_mod)
    fs = _full_send_of(decision_ws, generation=True) if slug and not ask else None
    prop = None if ask or not slug else autonomy_mod.quiet_propose(slug, text, full_send=fs and fs[1], ws=decision_ws)
    loop, prop, q = _checked_loop(prop, q, slug, key, decision_ws, text, reuse, never_auto, autonomy_mod, ask)
    return loop, fs, prop, q


def _deadline_for_ping(eff_kind, text, q, key, decision_ws, ask, proactive, reuse, never_auto, publication, autonomy_mod, decisions_mod):
    """Build {at, label, choice} for an opted-in, eligible, executable deadline ping, or None when it must ask normally."""
    if (ask or proactive or reuse or never_auto or publication
            or str(key or "").startswith("@undo:") or (q and (q.get("loop") or q.get("loop_breaker")))):
        return None
    if not autonomy_mod.deadline_eligible(eff_kind):
        return None
    s = autonomy_mod.settings()
    if eff_kind not in (s.get("deadline") or ()):
        return None
    if q:
        acts, shown = q.get("acts") or [], q.get("shown") or []
        if not acts or not shown:
            return None
        first_label, first_act = shown[0], acts[0]
        native0 = (q.get("options") or [None])[0]
        question = decisions_mod.split_options(q["text"])[0]
        if not autonomy_mod.deadline_option_allowed(first_label, question, first_act=first_act, raw=q.get("raw") or text, native_option=native0):
            return None
    else:
        question, opts = decisions_mod.split_options(text)
        if not opts:
            return None
        first_label, first_act = opts[0], None
        if not autonomy_mod.deadline_option_allowed(first_label, question):
            return None
    row = autonomy_mod.resolve_row(decision_ws, text)
    if not _mod("asks").deadline_executable(first_label, eff_kind, row=row, first_act=first_act):
        return None
    nxt = autonomy_mod.next_round_at(s=s)
    if not nxt:
        return None
    return {"at": nxt[0], "label": nxt[1], "choice": first_label}


def _schedule_deadline_wake(decision_ws, deadline):
    """Best-effort micro-tick wake at the round deadline so due defaults run at the round time."""
    if not deadline or not decision_ws:
        return
    with contextlib.suppress(Exception):
        import microtick  # noqa: PLC0415
        if not microtick.orchestrator_enabled():
            return
        ids = set(decision_ws)
        for row in _mod("decisions").rows():
            if (row.get("id") in ids or row.get("name") in ids) and row.get("path"):
                microtick.enqueue(row["path"], "deadline", due_at=deadline["at"])


def _ping_dedupe_and_send(ev, q, prop, auto_failed, dedupe, text, key, display_ws, decision_ws, kind, ask,
                          decisions_mod, delivery_meta, trail, publication=None, extra=None, deadline=None, extra_meta=None, infer_ws=True):
    """Dedupe by situation fingerprint when allowed, then deliver the composed or plain question."""
    match = None
    if dedupe and not auto_failed and not (key or "").startswith("@undo:"):
        done, match = _dedupe_ping(text, key, display_ws, decision_ws, kind, decisions_mod, delivery_meta, trail,
                                   mute_dismissed=dedupe != "open", deadline=deadline)
        if done is not None:
            if done.get("open") and match and match.get("deadline"):
                _schedule_deadline_wake(decision_ws, match["deadline"])
            return done
    diag.event("ping", **trail)  # one trail event per ping: delivered here, or an early exit's outcome
    auto_valid_while = None
    key_s = str(key or "")
    auto_ok_key = not key_s.startswith("@") or key_s.startswith(("@drift:", "@rereview:", "@watchdog:"))
    if auto_ok_key and not (isinstance(extra_meta, dict) and extra_meta.get("valid_while")) and len(decision_ws) == 1:
        with contextlib.suppress(Exception):
            row = _mod("autonomy").resolve_row(decision_ws, text)
            if pred := _mod("ping_validity").build_for_row(row):
                auto_valid_while = {"valid_while": pred}
    meta = ((auto_valid_while or {}) | (extra_meta or {}) | (publication or {}) | (extra or {})
            | ({"repeat": match["repeat"]} if match and match["repeat"] else {})
            | ({"deadline": deadline} if deadline else {})) or None
    if q:  # no tier-1 answer for the caller's own options: the question asks.py wrote (or its plain one)
        res = _send_composed(q, key, display_ws, decision_ws, kind, delivery_meta, meta=meta)
    else:
        if prop and prop["tier"] == 2:
            ev["suggest"] = {f: prop[f] for f in ("choice", "index", "prob", "count", "agree")}
        res = _deliver(ev, decision_ws, kind, prop, ask, meta=meta, infer_ws=infer_ws)
    if deadline and isinstance(res, dict) and res.get("asked"):
        _schedule_deadline_wake(decision_ws, deadline)
    return res


def _ping(text, key=None, ws=(), kind=None, proactive=False, ask=False, q=None, *, publication=None, extra=None, reuse=False, never_auto=False, dedupe=True, meta=None, infer_ws=True):
    """ws: the workspaces (names) it's about; a workspace key counts as one. The app lifts their hexes until it's answered.
    kind: the sort of question, for the decision record (decisions.py); guessed from the key or the lifecycle step when not given.
    A kind autonomy.py knows gets its proposal (tier 1: answered for you and returned as {"auto": option, "id": audit id};
    tier 2: preselected in the app). proactive: only when autonomy.gate() lets it interrupt; held: returns {"held": gate}.
    ask: always ask, no proposal (an undo asking again)."""
    decisions_mod, autonomy_mod = _mod("decisions"), _mod("autonomy")
    if key and not ask:
        if back := _recover_auto(text, key, decisions_mod, autonomy_mod):
            diag.event("ping", ping_kind=_trail_kind(kind, decisions_mod), ws_n=len(ws or ()), proactive=proactive, ask=ask, outcome="recovered")
            return back
        if why := _asked_lately(text, key):
            diag.event("ping", ping_kind=_trail_kind(kind, decisions_mod), ws_n=len(ws or ()), proactive=proactive, ask=ask, outcome="skipped")
            print(f"skipped: {why}")
            return None
    names, raw_ws = scanned_names(), list(ws)
    own = [key] if key and not key.startswith("@") else []
    display_ws = list(dict.fromkeys([names.get(w, w) for w in own + raw_ws]))
    decision_ws = list(dict.fromkeys(own + raw_ws))
    slug = decisions_mod.slug(kind) if kind else None
    if proactive and not slug:
        kind = slug = "proactive"
    if (proactive or slug in autonomy_mod.PROACTIVE) and (g := _held_by_gate(slug, text, key, autonomy_mod)):
        diag.event("ping", ping_kind=_trail_kind(slug, decisions_mod), ws_n=len(ws or ()), proactive=proactive, ask=ask, outcome="held")
        return {"held": g}
    eff_kind = slug or decisions_mod.kind_of(kind, key, decisions_mod.situations(decision_ws, text))
    policy = delivery_policy(eff_kind)
    ping_kind = _outbox_kind(kind, key, decision_ws, text, decisions_mod, resolved=eff_kind)
    trail = {"ping_kind": ping_kind, "ws_n": len(ws or ()), "proactive": proactive, "ask": ask, "delivery": policy}
    delivery_meta = {"delivery": policy, "ping_kind": ping_kind} | ({"kind": eff_kind} if eff_kind else {})
    ev = {"text": text} | ({"key": key} if key else {}) | ({"ws": display_ws} if display_ws else {}) | delivery_meta
    loop, fs, prop, q = _ping_proposal(q, slug, eff_kind, key, decision_ws, text, reuse, never_auto, autonomy_mod, ask)
    if loop:
        diag.event("ping", **trail)
        return _send_loop_hold(loop, q, text, key, display_ws, decision_ws, slug, kind, autonomy_mod, delivery_meta)
    auto_failed = False
    if prop and prop["tier"] == 1:
        if done := _answer_for_you(ev, prop, fs, slug, kind, decision_ws):
            diag.event("ping", **trail)
            return done
        prop, auto_failed = None, True
    if q and q["auto"] is not None:
        diag.event("ping", **trail)
        return _send_composed(q, key, display_ws, decision_ws, kind, delivery_meta, meta=meta)
    deadline = _deadline_for_ping(eff_kind, text, q, key, decision_ws, ask, proactive, reuse, never_auto, publication, autonomy_mod, decisions_mod)
    if deadline:
        delivery_meta = delivery_meta | {"delivery": "desk"}
        trail = trail | {"delivery": "desk"}
        ev = ev | {"delivery": "desk", "deadline": deadline}
    return _ping_dedupe_and_send(ev, q, prop, auto_failed, dedupe, text, key, display_ws, decision_ws, kind, ask,
                                 decisions_mod, delivery_meta, trail, publication=publication, extra=extra, deadline=deadline, extra_meta=meta, infer_ws=infer_ws)


FLAP = 24 * 3600


_OUTBOX_CACHE: tuple[str, tuple[int, int, int, int], list[dict]] | None = None


def outbox_events():
    global _OUTBOX_CACHE
    f = STATE / "outbox.jsonl"
    try:
        st = f.stat()
    except FileNotFoundError:
        _OUTBOX_CACHE = None
        return []
    key = (st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns)
    if _OUTBOX_CACHE is not None and _OUTBOX_CACHE[0] == str(f) and _OUTBOX_CACHE[1] == key:
        return [dict(e) for e in _OUTBOX_CACHE[2]]
    events = []
    for line in f.read_text(errors="replace").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if isinstance(obj, dict):
                events.append(obj)
    _OUTBOX_CACHE = (str(f), key, [dict(e) for e in events])
    return events


def scanned_names():
    """{name or id: name} for every workspace in the last scan (~/.greenlight/last.json)."""
    f = STATE / "last.json"
    try:
        rows = json.loads(f.read_text()).get("rows", []) if f.exists() else []
    except (OSError, ValueError):
        rows = []
    return {r["id"]: r["name"] for r in rows} | {r["name"]: r["name"] for r in rows}


def ping_cli(args):
    """greenlight.py ping [--key K] [--kind KIND] [--ws W]... [--proactive] <text>: --ws takes a workspace name or id; an unknown one sends nothing."""
    key, kind, ws, proactive = None, None, [], False
    while len(args) > 1 and args[0] in ("--key", "--kind", "--ws", "--proactive"):
        if args[0] == "--proactive":
            proactive, args = True, args[1:]
            continue
        flag, val, args = args[0], args[1], args[2:]
        if flag == "--key":
            key = val
        elif flag == "--kind":
            kind = val
        else:
            ws.append(val)
    if not re.search(r"\nOptions: *\S.*\|", " ".join(args)):  # no buttons, only "Reply", in the app
        sys.exit("greenlight.py ping: end the text with a line `Options: first | second`; nothing sent")
    names = scanned_names()
    if unknown := [w for w in ws if w not in names]:
        sys.exit(f"greenlight.py ping: unknown workspace {', '.join(unknown)} (not in the last scan); nothing sent")
    ping(" ".join(args), key, ws, kind, proactive)


def resolve(key, why):
    _ensure_state_dir()
    with (STATE / "ping.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        keys = _mod("decisions").resolve(key, why, lambda delivered: outbox({"resolve": delivered, "why": why}))
        pinged({k: t for k, t in pinged().items() if k not in keys})


def grouped_moot(names, asked, rows):
    """A grouped question is moot once every workspace it names has finished or gone since it was asked.
    asked: their situations in its decision record, which is the last scan's view of them. One already finished then (a deploy,
    a delete), one greenlight was about to finish itself (asked after its own merge, the record still reads unfinished) or one
    with no record keeps the question open: cleanup removes a merged workspace by itself, so its going says nothing about the
    question. So does one missing from the scan with its folder still there (skipped mid-rebase or by a failed git call, not
    gone), or any time the folders are another machine's (ORCA_ENVIRONMENT), and any unfinished workspace under a named name:
    the dashboard lifts by name, so a twin, or one recreated under that name, still reads as asked."""
    asked = [t for t in asked if t.get("workspace") in names]
    if not names or {t["workspace"] for t in asked} != set(names):
        return False
    if any(r["name"] in names and r["next"]["owner"] != "done" for r in rows):
        return False
    by_id, remote = {r["id"]: r for r in rows}, bool(os.environ.get("ORCA_ENVIRONMENT"))
    for t in asked:  # each by its id, never by name: a twin's row says nothing about this one
        wid = str(t.get("worktree_id")); r = by_id.get(wid)
        if t.get("owner") in (None, "done", "greenlight") or (r["next"]["owner"] != "done" if r else remote or os.path.isdir(wid.split("::")[-1])):  # an Orca id is repo::path
            return False
    return True


def _asked_fork(card, key):
    """(sig, verdict) of the card's 'ask the user' fork verdict that asked `key`, or (None, None)."""
    import orchestrate  # noqa: PLC0415
    forks = card.get("forks") if isinstance(card.get("forks"), dict) else {}
    return next(((s, v) for s, v in forks.items()
                 if isinstance(v, dict) and v.get("ping_key") == key and v.get("choice") == orchestrate.FORK[-1]), (None, None))


def _moved_to(asked, now):
    """Why the situation `now` ("step@sha") isn't the one `asked` was, or ""."""
    (a_step, _, a_sha), (n_step, _, n_sha) = asked.partition("@"), now.partition("@")
    if a_sha and n_sha and a_sha != n_sha:
        return f"situation changed: new head {n_sha[:12]}"
    return f"situation changed: {n_step}" if a_step and n_step and a_step != n_step else ""


def stuck_moot(key, rec, row, card):
    """Why an agent-stuck question (`@stuck:`, orchestrate's fork 'ask the user') no longer applies, or "". It was asked about
    an idle agent at one situation, step@sha: its fork verdict's sig (orchestrate.sig, the identity the tick asked on), else
    its decision record's. Once this scan's row has moved on, the dashboard would otherwise keep reading "Needs you" while
    nothing waits (2026-12-10: three rows, their agents re-dispatched and working). Moved on: a new head or step, its agent
    working again (the screen proves it, as remember_ask needs), or a launch since it was asked. A row whose facts a blip left
    unread says nothing; a dirty-ahead question is about the tree, which orchestrate rechecks, so only a new head closes it.
    A row with no MR head (none yet, a free-form goal) has no situation to compare, so only its agent or a launch can."""
    since, nxt, mr = rec.get("ts"), (row or {}).get("next") or {}, (row or {}).get("mr") or {}
    if not row or not _is_num(since) or row.get("_stale_forge") or row.get("_mr_inconclusive") or nxt.get("step") == "error":
        return ""
    if key.endswith(":verifier"):
        import fullsend  # noqa: PLC0415
        import orchestrate  # noqa: PLC0415
        # A new head alone cannot fix the workspace's verifier configuration.
        if not fullsend.is_member(row) or not orchestrate.fresh_verifier(row):
            return "no longer awaiting Full send verification"
        return "independent verifier configured" if orchestrate.route_order(row, card) else ""
    ag = row.get("agent") or {}
    screen = ag.get("screen")
    screen = screen if isinstance(screen, dict) else {}
    prob = screen.get("prob")
    working = "an agent is working on it again" if (  # asked only while its agent sat idle: someone set it going again
        ag.get("state") == "working" and screen.get("state") == "working" and isinstance(prob, int | float) and prob >= SURE) else ""
    if ":publish@" in key:  # about one commit in one state; once answered, only a change of either lets it be asked again
        # A delayed activity sample from before the question isn't a new turn.
        began = ag.get("state_since")
        if working and not rec.get("undo_of") and (not isinstance(began, int) or began <= 0 or began // 1000 > since) and (
                not rec.get("answered") or rec.get("answer_via") in ("auto", "deadline")):
            return working
        import fullsend  # noqa: PLC0415
        import local_gates  # noqa: PLC0415
        if not fullsend.publication_current(row, rec):
            return "publication handoff changed"
        if (status := fullsend.relation(row)) in ("", "unknown"):
            return ""
        return "" if key.startswith(fullsend.hold_key(row, local_gates.head_sha(row["path"]), status)) else "its local work changed"
    moved = ""
    if mr.get("sha"):
        fork_sig, _ = _asked_fork(card, key)
        if fork_sig and "@" in fork_sig:
            import orchestrate  # noqa: PLC0415
            moved = _moved_to(fork_sig, orchestrate.sig(row))
        else:
            moved = _moved_to(f"{rec.get('step') or ''}@{rec.get('sha') or ''}", f"{nxt.get('step') or ''}@{mr['sha']}")
    if key.endswith(":dirty-ahead"):
        return moved if "new head" in moved else ""
    if moved:
        return moved
    if working:
        return working
    if any(isinstance(d, dict) and not d.get("pending") and _is_num(d.get("ts")) and d["ts"] > since for d in card.get("dispatches") or []):
        return "dispatched again since it was asked"
    return ""


def close_moot_stuck(key, rec, row):
    """Close `key` when stuck_moot says it no longer applies, and drop the card's fork verdict that asked it, so the row isn't
    held as the user's (asking_holds) on a question that's gone and the tick judges the step afresh if the agent stops on it
    again. Runs inside keep()/keep_rows(), under their ws_state.lock(): it loads and saves the card without taking it again
    (a second flock on a new fd would wait on this process forever). Fails open: the question stays as it was."""
    try:
        import ws_state  # noqa: PLC0415
        card = ws_state.load(row["card"]) if row and row.get("card") and ws_state.path(row["card"]).exists() else {}
        why = stuck_moot(key, rec, row, card)
        if not why:
            return
        if (s := _asked_fork(card, key)[0]) is not None:
            card["forks"] = {k: v for k, v in card["forks"].items() if k != s}
            ws_state.save(card)
    except Exception as e:  # noqa: BLE001 - a scan never fails on closing a question
        diag.event("close_stale", op="stuck", err=type(e).__name__)
        return
    resolve(key, why)


def _close_stale_trust(key, open_pings, by_key, stuck_ids, stuck_ws, scan_started, scanned_ids):
    """Resolve a @trust:<id> ping only when a scan started after it shows the workspace gone or no longer on a trust prompt."""
    target_id = key.removeprefix("@trust:")
    if scanned_ids is not None and target_id not in scanned_ids:
        return
    ping_ts = open_pings.get(key)
    if scan_started is not None and isinstance(ping_ts, (int, float)) and ping_ts >= scan_started:
        return
    names = [target_id, *(stuck_ids.get(key) or stuck_ws.get(key, []))]
    r = next((by_key[n] for n in names if n in by_key), None)
    if r is None:
        resolve(key, "workspace removed")
    elif ((r.get("agent") or {}).get("asking") or {}).get("kind") != "trust":
        resolve(key, "trust prompt no longer active")


def _load_stale_ping_context(open_pings, ws_prefixes):
    undo_ws, stuck_ws, stuck_ids, group_ws, asked, stuck_recs = {}, {}, {}, {}, {}, {}
    if any(k.startswith("@") for k in open_pings):
        for e in outbox_events():
            k = str(e.get("key", ""))
            if k.startswith("@undo:") and e.get("ws"):
                undo_ws[k] = e["ws"]
            elif k.startswith(ws_prefixes) and e.get("ws"):
                stuck_ws[k] = e["ws"]
            elif k.startswith("@") and k in open_pings and "text" in e:
                group_ws[k] = e.get("ws") or []  # the latest ask: one re-asked with no --ws is closed by hand again
    need_stuck = any(k.startswith(ws_prefixes) for k in open_pings)
    all_decs = _mod("decisions").load() if (group_ws or need_stuck) else []
    for r in all_decs if group_ws else ():
        if r.get("key") in group_ws:
            asked[r["key"]] = [t for t in r.get("workspaces") or [r] if t.get("workspace")]
    if need_stuck:
        stuck_ids = {r.get("key"): [t.get("worktree_id") for t in [r] + (r.get("workspaces") or []) if t.get("worktree_id")]
                     for r in all_decs if str(r.get("key", "")).startswith(ws_prefixes)}
        stuck_recs = {r["key"]: r for r in all_decs if str(r.get("key", "")).startswith("@stuck:")}
    return undo_ws, stuck_ws, stuck_ids, group_ws, asked, stuck_recs


def _holds_undo(row, key):
    """A diff re-review hold or a 24h deadline undo waits on this Undo's question: it stays open while the workspace is
    alive so close_stale doesn't auto-resolve a re-opened question right after the deadline action moved it off `me`."""
    try:
        import orchestrate  # noqa: PLC0415
        import ws_state  # noqa: PLC0415
        aid_from_key = key.removeprefix("@undo:") if isinstance(key, str) and key.startswith("@undo:") else ""
        if (aid_from_key and (row.get("next") or {}).get("owner") != "done"
                and any(e.get("id") == aid_from_key and e.get("act") == "deadline" for e in _mod("autonomy").audit_log())
                and any(r.get("key") == key and _mod("decisions").is_open(r) for r in _mod("decisions").load())):
            return True
        card = ws_state.load(row["card"]) if row.get("card") and ws_state.path(row["card"]).exists() else {}
        hold = card.get("rereview_hold") or {}
        if hold and not hold.get("auto_id"):
            hold = orchestrate._with_auto_id(hold, ws_state.decision_records())
    except Exception as e:  # noqa: BLE001 - a scan never fails on closing a question
        diag.event("close_stale", op="undo", err=type(e).__name__)
        return True
    aid = hold.get("auto_id")
    return bool(aid) and key == f"@undo:{aid}"


def _close_stale_with_predicates(rows, open_pings, by_key, ws_prefixes, scan_started):
    """Evaluate `valid_while` predicates on open keyed and keyless records, plus `@drift:`/`@rereview:`/`@watchdog:`."""
    pv = _mod("ping_validity")
    all_open = [r for r in _mod("decisions").load() if _mod("decisions").is_open(r)]
    by_rec_key = {str(r["key"]): r for r in all_open if r.get("key")}
    for key in list(open_pings):
        if key.startswith(("@stuck:", "@trust:", "@undo:")):
            continue
        rec = by_rec_key.get(key)
        if key.startswith(ws_prefixes) and not key.startswith(("@stuck:", "@trust:")):
            wid = (rec or {}).get("worktree_id") or ((rec or {}).get("valid_while") or {}).get("ws_id")
            row = by_key.get(wid) if wid else None
            why, token = pv.evaluate_prefix_row(key, rec, row)
            if why:
                resolve(key, why)
                diag.event("ping_clear", ping_kind=str((rec or {}).get("kind") or "other"), via="predicate", reason=token,
                           ws_h=diag.h(wid) if wid else None)
                continue
        if rec and isinstance(rec.get("valid_while"), dict):
            why, token = pv.evaluate(rec["valid_while"], rec, by_key=by_key, scan_started=scan_started)
            if why:
                resolve(key, why)
                ws_id = rec["valid_while"].get("ws_id") or rec.get("worktree_id")
                diag.event("ping_clear", ping_kind=str(rec.get("kind") or "other"), via="predicate", reason=token,
                           ws_h=diag.h(ws_id) if ws_id else None)
    pv.reconcile_keyless(rows, scan_started=scan_started)


def close_stale(rows, *, scan_started=None, scanned_ids=None):
    """Questions about a workspace close once it's gone or no longer waiting on me (an agent-stuck one: stuck_moot). Called by
    keep()/keep_rows() under ws_state.lock()."""
    open_pings = pinged()
    by_key = {r["name"]: r for r in rows if r.get("name")} | {r["id"]: r for r in rows if r.get("id")}
    ws_prefixes = ("@stuck:", "@drift:", "@rereview:", "@watchdog:", "@trust:")
    if open_pings:
        undo_ws, stuck_ws, stuck_ids, group_ws, asked, stuck_recs = _load_stale_ping_context(open_pings, ws_prefixes)
        for key in open_pings:
            if key.startswith("@trust:"):
                _close_stale_trust(key, open_pings, by_key, stuck_ids, stuck_ws, scan_started, scanned_ids)
                continue
            if key.startswith(ws_prefixes):
                names = stuck_ids.get(key) or stuck_ws.get(key, [])
                if names and not any(name in by_key for name in names):
                    resolve(key, "workspace removed")
                elif rec := stuck_recs.get(key):
                    close_moot_stuck(key, rec, by_key.get(rec.get("worktree_id")))
                continue
            if key.startswith("@undo:"):
                names = undo_ws.get(key, [])
                if names and not any((r := by_key.get(name)) and (r["next"]["owner"] == "me" or _holds_undo(r, key)) for name in names):
                    resolve(key, "workspaces no longer waiting on you")
                continue
            if key.startswith("@"):  # other grouped questions are closed by hand (`greenlight.py resolve`), or once grouped_moot
                if grouped_moot(group_ws.get(key, []), asked.get(key, []), rows):
                    resolve(key, "workspaces finished or removed")
                continue
            r = by_key.get(key)
            if r is None:
                resolve(key, "workspace removed")
            elif r["next"]["owner"] != "me":
                resolve(key, f"now {r['next']['owner']}: {r['next']['action'][:120]}")
    with contextlib.suppress(Exception):
        _close_stale_with_predicates(rows, pinged(), by_key, ws_prefixes, scan_started)


def report(res):
    import html
    rows = [r for r in res["rows"] if not r["next"].get("hidden")]
    counts = {o: sum(r["next"]["owner"] == o for r in rows) for o in OWNERS}
    label = {"me": "Needs you", "greenlight": "Greenlight will do", "agent": "Idle — needs an agent",
             "working": "Agent working", "ci": "Waiting on CI", "reviewers": "Waiting on reviewers",
             "author": "Waiting on author", "dependency": "Waiting on another MR/PR", "local": "Local workspaces", "parked": "Parked (revisit later)", "done": "Done — cleanup"}
    e = html.escape
    bar = "".join(f'<span class="seg o-{o}" style="flex:{n}" title="{label[o]}: {n}"></span>' for o, n in counts.items() if n)
    legend = "".join(f'<li><i class="o-{o}"></i>{label[o]} <b>{n}</b></li>' for o, n in counts.items() if n)
    changed = [r for r in rows if r.get("changed")]
    sections = []
    if changed or res["gone"]:
        items = "".join(f"<li><b>{e(r['name'])}</b> {e(r['changed'])}</li>" for r in changed)
        items += "".join(f"<li><b>{e(n)}</b> removed</li>" for n in res["gone"])
        sections.append(f"<section><h2>Since last run</h2><ul class=changes>{items}</ul></section>")
    def vtag(r):  # the verify step's receipt, linked to its evidence
        v = (r.get("mr") or {}).get("verify")
        if not v:
            return ""
        st = "stale" if v.get("stale") and v.get("verdict") == "pass" else v.get("verdict") or ""
        avg = (v.get("grade") or {}).get("average") if isinstance(v.get("grade"), dict) else None
        if isinstance(avg, (int, float)):
            st = f"{st} ({avg:.2f}/5)"
        ev = str(v.get("evidence") or "")  # a web page or a file on this host links; anything else (javascript:, a relative path) is named
        href = ev if re.match(r"https?://", ev) else "file://" + ev if ev.startswith("/") else ""
        ev = f' · <a href="{e(href)}">evidence</a>' if href else f" · evidence {e(ev)}" if ev else ""
        return f"<div class=sub>verify: {e(st)}{ev}</div>"
    import conflict_radar
    def otag(r):  # conflict_radar.py: sibling workspaces changing the same files
        text = conflict_radar.short(r.get("overlaps"))
        return f'<div class="sub warn">overlap: {e(text)}</div>' if text else ""
    def mr_cell(r):
        mr = r.get("mr")
        if not mr:
            return "—"
        ref_s = e(mr.get("ref") or "!" + str(mr["iid"]))
        url = str(mr.get("web_url") or "")
        link = f'<a href="{e(url)}">{ref_s}</a>' if re.match(r"https?://", url) else ref_s
        return f'{link}<div class=sub>{e(mr["role"])}</div>'
    for o in OWNERS:
        group = [r for r in rows if r["next"]["owner"] == o]
        if not group:
            continue
        trs = "".join(
            "<tr><td>{n}<div class=sub>{p}</div></td><td>{mr}</td><td><code>{s}</code></td><td>{a}{g}{v}{ov}</td><td>{ag}</td></tr>".format(
                n=e(r["name"]), p=e(r["project"].rsplit("/", 1)[-1] + " · " + r["branch"]),
                mr=mr_cell(r),
                s=e(r["next"]["step"]), a=e(r["next"]["action"]),
                g=f'<div class=sub>goal: {e(r["goal"][:140])}</div>' if r["goal"] else '<div class="sub warn">no goal</div>', v=vtag(r), ov=otag(r),
                ag=f'{e(r["agent"]["state"])}<div class=sub>{"—" if r["agent"]["idle_h"] is None else f"{r['agent']['idle_h']}h idle"}</div>')
            for r in group)
        sections.append(f'<section><h2><i class="o-{o}"></i>{label[o]} <span class=n>{len(group)}</span></h2>'
                        f"<table><tr><th>Workspace</th><th>MR</th><th>Step</th><th>Next</th><th>Agent</th></tr>{trs}</table></section>")
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(res["ts"]))
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Greenlight Report</title><style>
:root{{--bg:#fafaf9;--fg:#1c1917;--mut:#78716c;--line:#e7e5e4;--card:#fff;
--me:#dc2626;--greenlight:#7c3aed;--agent:#ea580c;--working:#16a34a;--ci:#0891b2;--reviewers:#2563eb;--author:#64748b;--dependency:#94a3b8;--local:var(--mut);--parked:#d6d3d1;--done:#a8a29e}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0c0a09;--fg:#f5f5f4;--mut:#a8a29e;--line:#292524;--card:#1c1917}}}}
body{{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,sans-serif}}
main{{max-width:1100px;margin:auto}}h1{{margin:0 0 4px}}.meta{{color:var(--mut);margin-bottom:16px}}
.bar{{display:flex;height:18px;border-radius:6px;overflow:hidden;gap:2px}}.seg{{min-width:6px}}
ul.legend{{list-style:none;padding:0;display:flex;flex-wrap:wrap;gap:6px 16px;margin:10px 0 24px}}
i{{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px}}
{"".join(f".o-{o}{{background:var(--{o})}}" for o in OWNERS)}
section{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin-bottom:16px;overflow-x:auto}}
h2{{font-size:16px;margin:4px 0 10px}}.n{{color:var(--mut);font-weight:400}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:6px 8px;border-top:1px solid var(--line);vertical-align:top}}
th{{color:var(--mut);font-weight:500;border-top:0}}.sub{{color:var(--mut);font-size:12px}}.warn{{color:var(--me)}}
a{{color:var(--reviewers)}}code{{font-size:12px}}ul.changes{{margin:0;padding-left:18px}}
</style></head><body><main><h1>Greenlight</h1>
<div class=meta>{when} · {len(rows)} workspaces tracked · {res['skipped']} skipped (main checkouts / detached / not on GitLab or GitHub)</div>
<div class=bar>{bar}</div><ul class=legend>{legend}</ul>{''.join(sections)}</main></body></html>"""


def history_file(name):
    # one markdown file per workspace, named after the workspace (me/x -> me__x)
    return STATE / "history" / (name.replace("/", "__") + ".md")


def note(name, text):
    f = history_file(name)
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {text}\n")


SCAN_TOOLS = {"glab": "GitLab", "gh": "GitHub", "wt": "Worktrunk", "orca": "Orca", "orca-ide": "Orca",
              "tmux": "tmux", "cmux": "cmux", "herdr": "herdr", "t3": "t3"}
SCAN_WHY = {"auth": "login expired", "rate_limit": "rate limited", "timeout": "timed out", "network": "unreachable",
            "busy": "calls queued too long on this machine", "missing": "CLI isn't installed (or not on PATH)",
            "transient": "server error", "permission": "permission denied"}
SCAN_FIX_AUTH = {"glab": "run glab auth login --hostname gitlab.com, then ↻", "gh": "run gh auth login, then ↻"}
SCAN_FIX_CLASS = {"rate_limit": "wait a few minutes, then ↻", "timeout": "try ↻ again", "busy": "try ↻ again",
                  "missing": "install it or put it on the scan's PATH, then ↻",
                  "transient": "try ↻ again", "network": "check your connection, then ↻"}


def _scan_error_newer(f, started_ns):
    """True when scan_error.json already holds a failure from a scan started after `started_ns`."""
    try:
        prev = json.loads(f.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(prev, dict):
        return False
    pns = prev.get("started_ns")
    if isinstance(pns, int) and not isinstance(pns, bool):
        return pns > started_ns
    pst = prev.get("started")
    return isinstance(pst, (int, float)) and not isinstance(pst, bool) and pst > started_ns / 1_000_000_000


def scan_failed(e, started_ns=None):
    """Why the last scan died, for the dashboard footer (scan_error.json); a newer scan that finishes removes it.
    Only the tool, the error's class and the fix go in it: the message has argv (project paths)."""
    f = STATE / "scan_error.json"
    st_ns = started_ns if started_ns is not None else time.time_ns()
    if e is None:
        with contextlib.suppress(OSError):
            _ensure_state_dir()
            with (STATE / "scan_error.lock").open("a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if started_ns is not None and _scan_error_newer(f, st_ns):
                    return
                f.unlink(missing_ok=True)
        return
    if isinstance(e, subprocess.TimeoutExpired):
        cmd0 = getattr(e, "_gl_tool", None) or (e.cmd[0] if isinstance(e.cmd, (list, tuple)) and e.cmd else str(e.cmd or "").split(" ", 1)[0])
        cand = str(cmd0).rsplit("/", 1)[-1]
        tool, cls = cand if cand in SCAN_TOOLS else "", "timeout"
    elif getattr(e, "_gl_tool", None) is not None:
        cand = str(getattr(e, "_gl_tool", "") or "").rsplit("/", 1)[-1]
        tool = cand if cand in SCAN_TOOLS else ""
        cls = getattr(e, "_gl_class", None) or "other"
    else:
        text = str(e)
        head, sep, err = text.partition(": ")
        cand = head.split(" ", 1)[0].rsplit("/", 1)[-1]
        tool = cand if cand in SCAN_TOOLS else ""
        # classify stderr only when the message carries argv (same rule as _run): a repo named "token-*" isn't auth
        cls = diag.classify(err if tool and sep else text)
    why = SCAN_WHY.get(cls, "failed")
    if cls == "auth":
        fix = SCAN_FIX_AUTH.get(tool, "")
    elif tool in ("orca", "orca-ide") and cls in ("network", "timeout", "not_found", "other"):
        fix = "check Orca is running, then ↻"
    else:
        fix = SCAN_FIX_CLASS.get(cls, "")
    out = {"ts": int(time.time()), "started": st_ns // 1_000_000_000, "started_ns": st_ns, "class": cls, "tool": tool,
           "msg": f"{SCAN_TOOLS[tool]} {why}" if tool else why if why != "failed" else "crashed",
           "fix": fix}
    with contextlib.suppress(OSError):  # the traceback still reaches stderr
        _ensure_state_dir()
        with (STATE / "scan_error.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if _scan_error_newer(f, st_ns):
                return out
            tmp = f.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(out))
            os.replace(tmp, f)
    return out


def scan_cause(e, info):
    """One line for a precheck whose scan died: scan_failed()'s summary and fix, then the error's last line
    (without run()'s argv prefix: it has project paths, and it pushed the summary out of auto.py's 200 chars)."""
    text = str(e).partition(": ")[2] if getattr(e, "_gl_tool", None) is not None else str(e)
    tail = next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip()), type(e).__name__)
    head = (info or {}).get("msg") or "crashed"
    fix = (info or {}).get("fix")
    return f"scan failed ({head}{f'; {fix}' if fix else ''}): {tail[:200]}"


def scan_cli(cmd, workspace=None, reuse=True):
    """main()'s scan, timed in the trail, its failure in scan_error.json. A precheck whose scan dies exits 2 with
    its cause on stdout: 1 is "nothing to do", and auto.py records a 2 as a failed run, not a skipped one."""
    info = None
    try:
        with diag.span("scan", op="scan_ws" if workspace is not None else cmd, one=workspace is not None) as d:
            scan_start_ns = time.time_ns()
            _flight.span = d
            try:
                wait = {"flight_wait": PRECHECK_FLIGHT_WAIT} if cmd == "precheck" else {}  # wait + scan fit auto.py's 300 s
                res = scan(save=cmd != "precheck", workspace=workspace, reuse=reuse, **wait)
            except WorkspaceNotFound:
                raise
            except Exception as e:
                if workspace is None:  # one workspace's repo failing isn't the fleet's: no dashboard footer for it
                    info = scan_failed(e, started_ns=scan_start_ns)
                raise
            finally:
                _flight.span = None
            if workspace is None:  # a one-row scan says nothing about the others: a full scan's failure note stays
                scan_failed(None, started_ns=scan_start_ns)
            d["rows"] = len(res["rows"])
            for o in OWNERS:  # how many rows each owner holds: the shape of the queue, no names
                d[f"n_{o}"] = sum(r["next"]["owner"] == o for r in res["rows"]) or None
    except Exception as e:
        if cmd != "precheck":
            raise
        import traceback
        traceback.print_exc()  # the run's log keeps the whole story
        print(scan_cause(e, info), flush=True)
        sys.exit(2)
    return res


def asking_holds(rows):
    """An agent row whose stuck-agent question (a fork verdict 'ask the user', orchestrate.plan) is still unanswered is the
    user's: the tick won't dispatch it, so it shows as theirs, not as an agent row nothing moves. next.asked holds the
    question's key (phase_me doesn't ask it again). Fails open: an unreadable card leaves the row as it was."""
    idx = [i for i, r in enumerate(rows) if (r.get("next") or {}).get("owner") == "agent" and not r.get("_stale_forge")]
    if not idx:
        return
    try:
        import orchestrate  # noqa: PLC0415
        import ws_state  # noqa: PLC0415
        keys = [r.get("card") for r in rows] if all(r.get("card") for r in rows) else \
            [k.get("card") for k in ws_state.keyed([dict(r) for r in rows], migrate=False)]  # keys depend on every row's name
        cards = {keys[i]: ws_state.load(keys[i]) for i in idx if keys[i] and ws_state.path(keys[i]).exists()}
        records = ws_state.decision_records() if any(c.get("forks") for c in cards.values()) else []
    except Exception:  # noqa: BLE001
        return
    for i in idx:
        r, card = rows[i], cards.get(keys[i])
        with contextlib.suppress(Exception):
            if card and _held_stuck_agent(r, card, records, steward=True) and not orchestrate.publish_unparks({**r, "card": keys[i]}, card, records):
                v = card["forks"][orchestrate.sig(r)]
                why = v.get("why") or "greenlight asked what to do next"
                decision = orchestrate.fork_record(v, records) or {}
                left = decision.get("answered")
                r["next"] = {**r["next"], "owner": "me", "cmd": None, "asked": decision.get("key") or v.get("ping_key") or "",
                             "action": f"you left it: {why}" if left else f"waiting on your answer: {why}"}


OUT_OF_TOKENS_RE = re.compile(r" \[(\S+) out of tokens: dispatch with (\S+)\]")


def verifier_not_builder(rows):
    """A fresh verifier whose agent ran out of tokens goes to an agent that didn't build the MR (its card knows who did,
    which agent_overlay can't read: card keys come after it), the builder's only when no other is left: next.agent and
    the action's note follow. Fails open: an unreadable card leaves the row as agent_overlay set it."""
    import orchestrate  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    for r in rows:
        nxt = r.get("next") or {}
        if not (nxt.get("agent") and r.get("card") and orchestrate.fresh_verifier(r)
                and (m := OUT_OF_TOKENS_RE.search(nxt.get("action") or ""))):
            continue
        with contextlib.suppress(Exception):
            if (pick := orchestrate.verifier_order(r, ws_state.load(r["card"]), CONFIG["agents"])[0]) != canonical_agent(m[1]):
                nxt["agent"] = pick
                nxt["action"] = nxt["action"].replace(m[0], f" [{m[1]} out of tokens: dispatch with {pick}]")


def _is_num(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _held_stuck_agent(row, card, records, steward=False):
    """True when an `agent` row already asked the user at this exact step@sha and no redispatch answer arrived.
    steward: count a Steward (full send) card too; the precheck leaves those to the tick."""
    if not isinstance(card, dict) or (not steward and card.get("steward")) or card.get("steward_drift"):
        return False
    dispatches = card.get("dispatches")
    if isinstance(dispatches, list) and any(isinstance(d, dict) and d.get("pending") for d in dispatches):
        return False
    import orchestrate  # noqa: PLC0415 - precheck only
    import ws_state  # noqa: PLC0415 - precheck only
    if ws_state.would_reset(card, row):
        return False
    forks = card.get("forks")
    if not isinstance(forks, dict):
        return False
    cached = forks.get(orchestrate.sig(row))
    if not (isinstance(cached, dict) and cached.get("done") and cached.get("choice") == orchestrate.FORK[-1]):
        return False
    if orchestrate.fork_superseded(row, cached, records):
        return False
    pkey = cached.get("ping_key")
    if not pkey:
        return True
    since = cached.get("ts", 0)
    if not _is_num(since):
        return False
    answered = orchestrate.fork_answer(cached, records)
    if orchestrate.stale_for_full_send(row, cached, answered):
        return False  # the planner needs an agent-owned row to rejudge a pre-enrollment question
    return not (answered and answered.get("choice") == 0)


def _actionable_precheck_counts(rows):
    """(actionable_rows, held_stuck_rows) excluding stale forge rows and unchanged stuck-agent forks awaiting the user."""
    candidates = [r for r in rows if r["next"]["owner"] in ("greenlight", "agent") and not r.get("_stale_forge")]
    agent_idx = [i for i, r in enumerate(rows) if r["next"]["owner"] == "agent" and not r.get("_stale_forge")]
    if not agent_idx:
        return len(candidates), 0
    cards, records = {}, []
    try:
        import ws_state  # noqa: PLC0415 - precheck only
        if any(not rows[i].get("card") for i in agent_idx):
            keyed_rows = ws_state.keyed([dict(r) for r in rows], migrate=False)
            agent_pairs = [(rows[i], keyed_rows[i].get("card")) for i in agent_idx]
        else:
            agent_pairs = [(rows[i], rows[i].get("card")) for i in agent_idx]
        for _, key in agent_pairs:
            if key and key not in cards and ws_state.path(key).exists():
                cards[key] = ws_state.load(key)
        if any(isinstance(c, dict) and isinstance(c.get("forks"), dict) and c["forks"] for c in cards.values()):
            records = ws_state.decision_records()
    except Exception:  # noqa: BLE001 - fail open: treat rows as actionable if card state is unreadable
        return len(candidates), 0
    held = 0
    for row, key in agent_pairs:
        if not key or key not in cards:
            continue
        try:
            if _held_stuck_agent(row, cards[key], records):
                held += 1
        except Exception:  # noqa: BLE001 - fail open per row on corrupt card/git/decision state
            continue
    return len(candidates) - held, held


def precheck_cli(res):
    """Exit 0 when a run has work: an actionable row, an MR to adopt, or a workspace cleanup.py would delete.
    One command for the automation's precheck: a shell `a || b` would turn a's exit 2 into b's verdict."""
    n, held = _actionable_precheck_counts(res["rows"])
    try:  # MRs with no workspace yet: adopt.py creates them, so a run should follow
        import adopt
        n += len(adopt.plan(res["rows"], res.get("ts"))["create"])
    except Exception as e:
        print(f"adopt plan failed: {e}", file=sys.stderr)
    if not n and keep(res):  # no run follows its scan, so this is the freshest snapshot the dashboard will get
        _mark_scan_done(res)
    suffix = f" ({held} held awaiting user)" if held else ""
    print(f"{n} actionable workspace(s) or adoption(s){suffix}")
    if not n:
        try:  # finished workspaces: the run's cleanup.py apply deletes them
            import cleanup
            gone = sum(r["verdict"] == "candidate" for r in cleanup.scan())
            print(f"{gone} workspace(s) to delete")
            n += gone
            if not n:
                import session_reaper
                reap_n = session_reaper.count_if_enabled()
                if reap_n:
                    print(f"{reap_n} session(s) to close")
                    n += reap_n
        except Exception as e:
            print(f"cleanup check failed: {e}", file=sys.stderr)
    sys.exit(0 if n else 1)


def repos_cli(argv):
    """The native engine's repo registry (repos.json): list it, add by path, or rm by path or registered name. Exit code."""
    import ade_basement
    op, paths = (argv[0] if argv else "list"), argv[1:]
    if op == "list":
        print(json.dumps([{"path": r, "exists": Path(r).is_dir()} for r in ade_basement.saved()], indent=1))
        return 0
    if op not in ("add", "rm") or not paths:
        print("usage: greenlight.py repos [list | add <path>... | rm <path|name>...]", file=sys.stderr)
        return 2
    rc = 0
    for p in paths:
        try:
            if op == "add":
                print(f"added {ade_basement.register(p)}")
            else:
                print(f"removed {ade_basement.unregister(p)}")
        except RuntimeError as e:
            print(e, file=sys.stderr)
            rc = 1
    return rc


SCAN_CMDS = ("scan", "report", "precheck")
SCAN_WORKSPACE = True  # scan/report take --workspace: orchestrate.py's micro-ticks rescan just their one workspace
OTHER_CMDS = ("note", "ping", "resolve", "ade", "pane", "import", "repos", "signoff", "verify", "ios", "macos", "tryout", "history")


def usage_error(msg):
    print(f"greenlight.py: {msg}\nrun `greenlight.py --help` for usage", file=sys.stderr)
    sys.exit(2)


def _help():
    print(__doc__.strip())
    sys.exit(0)


def _scan_flags(cmd, rest):
    """--json, --fresh, --workspace <w> / --workspace=<w> (--ws too); anything else is a usage error."""
    opts = {"json": False, "workspace": None, "fresh": False}
    it = iter(rest)
    for a in it:
        if a in ("-h", "--help"):
            _help()
        elif a in ("--json", "--fresh"):
            opts[a[2:]] = True
        elif a.startswith(("--workspace=", "--ws=")):
            opts["workspace"] = a.split("=", 1)[1]
        elif a in ("--workspace", "--ws"):
            opts["workspace"] = next(it, None)
            if opts["workspace"] is None:
                usage_error(f"{a} needs a workspace path, worktree id or name")
        else:
            usage_error(f"unknown argument {a!r} for {cmd}")
    if opts["workspace"] is not None and cmd == "precheck":
        usage_error("--workspace works with scan and report, not precheck")
    return opts


def scan_args(argv):
    """argv after the script for scan / report / precheck (or bare flags, which mean scan) -> (cmd, opts).
    --help prints the usage and exits 0; an unknown subcommand or flag exits 2 instead of scanning."""
    if argv and argv[0] in ("-h", "--help", "help"):
        _help()
    cmd, rest = ("scan", argv) if not argv or argv[0].startswith("-") else (argv[0], argv[1:])
    if cmd not in SCAN_CMDS:
        usage_error(f"unknown subcommand {cmd!r} (one of: {', '.join(SCAN_CMDS + OTHER_CMDS)})")
    return cmd, _scan_flags(cmd, rest)


def _strip_ade_flags(args, drop):
    """Strip flags named in `drop` from an `ade <noun> <verb> ...` argv without misreading another flag's value."""
    out, i = list(args[:2]), 2
    while i < len(args):
        tok = args[i]
        if tok.startswith("--") and "=" in tok:
            k = tok[2:].partition("=")[0]
            if k not in drop:
                out.append(tok)
            i += 1
        elif tok.startswith("--"):
            k = tok[2:]
            has_val = i + 1 < len(args) and not args[i + 1].startswith("--")
            if k in ade_common.VALUE_FLAGS and i + 1 < len(args) and (k not in drop or k in ("prompt", "comment", "text")):
                has_val = True
            if k not in drop:
                out.extend(args[i:i + (2 if has_val else 1)])
            i += 2 if has_val else 1
        else:
            out.append(tok)
            i += 1
    return out


def _ade_launch_pick(agent, model, effort, sub):
    """Return (ready, skips) for a CLI `ade` launch using the same quota/availability rules as the dashboard."""
    import harness  # noqa: PLC0415
    import prompt_store  # noqa: PLC0415
    import subscriptions  # noqa: PLC0415
    chain = prompt_store.workspace_chain((agent, model, effort))
    if sub and sub != "default":
        primary = (subscriptions.key(agent, sub), model, effort)
        expanded = [primary]
        expanded.extend(
            cand for h, m, e in chain for s in subscriptions.for_harness(h)
            if (cand := (subscriptions.key(h, s["id"]), m, e)) != primary
        )
        return harness.eligible(expanded, record=True, local=True)
    return harness.subscription_eligible(chain, record=True, local=True)


def _resolve_ade_launch(args):
    """Apply quota and availability fallback to CLI `ade worktree create --agent` and `ade agent launch`.
    Returns (rewritten_args, meta, blocked_error)."""
    is_create, is_launch = args[:2] == ["worktree", "create"], args[:2] == ["agent", "launch"]
    if not (is_create or is_launch):
        return list(args), {}, ""
    parsed = ade_common.flags(args[2:])
    if is_create and any(parsed.get(k) in (None, True, "") for k in ("repo", "name")):
        return list(args), {}, ""
    raw_agent = parsed.get("agent") if isinstance(parsed.get("agent"), str) else ""
    if is_create and not raw_agent:
        return list(args), {}, ""
    import harness  # noqa: PLC0415
    import subscriptions  # noqa: PLC0415
    agent = harness.canonical(ade_common.default_agent() if not raw_agent or raw_agent == "auto" else raw_agent)
    if raw_agent and raw_agent != "auto" and agent not in harness.H:
        return list(args), {}, ""
    model = parsed.get("model") if isinstance(parsed.get("model"), str) and parsed.get("model") else None
    effort = parsed.get("effort") if isinstance(parsed.get("effort"), str) and parsed.get("effort") else None
    sub = parsed.get("subscription") if isinstance(parsed.get("subscription"), str) and parsed.get("subscription") else None
    ready, skips = _ade_launch_pick(agent, model, effort, sub)
    cleaned = _strip_ade_flags(args, {"agent", "model", "effort", "subscription"})
    if not ready:
        if is_create:
            return _strip_ade_flags(cleaned, {"prompt"}), {}, f"the workspace was made, but no eligible agent is available: {', '.join(skips)}"
        return cleaned, {}, "No eligible workspace models: " + ", ".join(skips)
    keyed, chosen_model, chosen_effort = ready[0]
    chosen_agent, chosen_sub = subscriptions.split(keyed)
    rewritten = [*cleaned, "--agent", chosen_agent]
    for opt_name, val in (("model", chosen_model), ("effort", chosen_effort), ("subscription", chosen_sub if chosen_sub != "default" else None)):
        if val:
            rewritten += [f"--{opt_name}", val]
    meta = {"agent": chosen_agent, **({"model": chosen_model} if chosen_model else {}), **({"subscription": chosen_sub} if chosen_sub != "default" else {})}
    return rewritten, meta, ""


def _ade_launch_busy(cleaned):
    """Return an error string if `ade agent launch` targets a native worktree with an active working agent."""
    if cleaned[:2] != ["agent", "launch"] or not ade.is_native():
        return ""
    parsed = ade_common.flags(cleaned[2:])
    raw_wt = parsed.get("worktree")
    wid = raw_wt.removeprefix("id:") if isinstance(raw_wt, str) else ""
    if not wid:
        return ""
    import ade_basement  # noqa: PLC0415
    if active := ade_basement._live_working_agent(wid):
        return f"{active[0]} is already working in {wid} ({active[1]}): no second agent beside it"
    return ""


def _run_ade_cli(raw_args):
    if why := create_refused(raw_args):
        print(why, file=sys.stderr)
        sys.exit(3)
    os.environ.pop("GREENLIGHT_REQUEST", None)  # not for the ADE: a tmux server started here would hand it to every pane
    cleaned = [a for a in without_change(raw_args) if a != "--json"]
    if busy := _ade_launch_busy(cleaned):
        print(json.dumps({"error": busy}, indent=1))
        sys.exit(1)
    rewritten, meta, blocked = _resolve_ade_launch(cleaned)
    if blocked and cleaned[:2] == ["agent", "launch"]:
        out = {"error": blocked}
    else:
        try:
            out = orca(*rewritten)
        except ade.Usage as e:  # a mistyped call (an agent's, usually): say what's missing, not a traceback
            print(f"greenlight.py ade: {e}", file=sys.stderr)
            sys.exit(2)
        except RuntimeError as e:  # expected ADE refusal/failure on remove/launch: JSON error, not uncaught traceback
            if cleaned[:2] not in (["worktree", "remove"], ["agent", "launch"]):
                raise
            out = {"error": str(e) or type(e).__name__}
        if isinstance(out, dict):
            if blocked and not out.get("error"):
                out["error"] = blocked
            elif meta and out.get("terminal"):
                out.update(meta)
    print(json.dumps(out, indent=1))
    if isinstance(out, dict) and out.get("error"):  # done in part (native: made, but its agent didn't start)
        sys.exit(1)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "note":  # greenlight.py note <workspace> "<what happened>"
        note(sys.argv[2], " ".join(sys.argv[3:]))
        return
    if cmd == "ping":  # notification + bell-inbox question on the Mac menubar app (it tails outbox.jsonl)
        ping_cli(sys.argv[2:])
        return
    if cmd == "resolve":
        resolve(sys.argv[2], " ".join(sys.argv[3:]) or "no longer needed")
        return
    if cmd == "ade":  # greenlight.py ade worktree set --worktree id:<id> --comment "<goal>"
        _run_ade_cli(sys.argv[2:])
        return
    if cmd == "pane":  # greenlight.py pane ls|split|run|send|capture|wait|status|skill: agent-facing Basement pane CLI
        import pane
        os.environ.pop("GREENLIGHT_REQUEST", None)  # never leak a chat request id into a cold tmux server
        try:
            sys.exit(pane.main(sys.argv[2:]))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
            print(f"pane: {e}", file=sys.stderr)
            sys.exit(1)
    if cmd == "import":  # greenlight.py import [detect|preview|apply] [--from S]... [--path DIR]...: importers.py
        import importers
        try:
            print(json.dumps(importers.run(sys.argv[2:]), indent=1))
        except (SystemExit, RuntimeError) as e:
            print(e, file=sys.stderr)
            sys.exit(2)
        return
    if cmd == "repos":  # greenlight.py repos [list | add <path>... | rm <path>...]: the native engine's repos.json
        sys.exit(repos_cli(sys.argv[2:]))
    if cmd == "signoff":  # greenlight.py signoff <project> <iid|@branch> <stage>: the user signed off a custom stage
        _ensure_state_dir()
        with (STATE / "signoffs.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            so = signoffs()
            k = f"{sys.argv[2]}{sys.argv[3]}" if sys.argv[3].startswith("@") else f"{sys.argv[2]}#{sys.argv[3]}"
            so[k] = sorted(set(so.get(k, [])) | {sys.argv[4]})
            tmp = (STATE / "signoffs.json").with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(so, indent=1))
            os.replace(tmp, STATE / "signoffs.json")
        return
    if cmd == "verify":  # greenlight.py verify <project> <iid> <pass|fail|uncertain|reset> --sha S [--summary T] ...
        verify_cli(sys.argv[2:])
        return
    if cmd == "ios":  # greenlight.py ios <doctor|inspect|new|bootstrap|sim|build|test|run|ui|snap|crashes|device|cleanup> ...
        import ios
        sys.exit(ios.main(sys.argv[2:]))
    if cmd == "macos":  # greenlight.py macos <doctor|inspect|build|test|run|stop|snap|audit-entitlements|verify-release|vm-test|cleanup> ...
        import macos_app
        sys.exit(macos_app.main(sys.argv[2:]))
    if cmd == "workbench":
        import workbench
        sys.exit(workbench.main(sys.argv[2:]))
    if cmd == "web":  # greenlight.py web <doctor|inspect|env|start|status|stop|snap|verify|cleanup> ...
        import web_env
        sys.exit(web_env.main(sys.argv[2:]))
    if cmd == "tryout":  # greenlight.py tryout <doctor|plan|run|status|gc> ...
        import tryout
        sys.exit(tryout.main(sys.argv[2:]))
    if cmd == "history":  # greenlight.py history <workspace>
        f = history_file(sys.argv[2])
        print(f.read_text() if f.exists() else "(no history)")
        return
    scan_main(sys.argv[1:])


def scan_main(argv):
    """scan / report / precheck (or no argument): scan, then print, report or gate on the result."""
    cmd, opts = scan_args(argv)
    try:
        res = scan_cli(cmd, workspace=opts["workspace"], reuse=not opts["fresh"])
    except WorkspaceNotFound as e:  # --workspace named nothing scannable
        print(f"greenlight.py: {e}", file=sys.stderr)
        if cmd != "report" or not (STATE / "last.json").exists():
            sys.exit(2)
        if e.ambiguous:
            res = json.loads((STATE / "last.json").read_text())
        else:
            res = _drop_workspace_from_last(opts["workspace"]) or json.loads((STATE / "last.json").read_text())
    if cmd == "precheck":
        precheck_cli(res)
    if cmd == "report":
        out = STATE / "report.html"
        if opts["workspace"]:  # a one-row rescan was merged into last.json: the report still covers every workspace
            with contextlib.suppress(OSError, ValueError):
                res = json.loads((STATE / "last.json").read_text())
        out.write_text(report(res))
        print(out)
        return
    if opts["json"]:
        print(json.dumps(res, indent=1))
        return
    for r in res["rows"]:
        mr = r["mr"].get("ref") or f"!{r['mr']['iid']}" if r.get("mr") else "-"
        print(f"{r['next']['owner']:10} {r['next']['step']:12} {mr:6} {r['name'][:40]:40} {r['next']['action'][:90]}")


if __name__ == "__main__":
    diag.install("greenlight")
    main()
