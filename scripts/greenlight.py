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

import contextlib
import contextvars
import datetime
import fcntl
import functools
import json
import hashlib
import os
import random  # noqa: F401 - re-exported for tests patching greenlight.random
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
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bins  # noqa: E402
import ade  # noqa: E402
import ade_common  # noqa: E402
import diag  # noqa: E402
import phone_origin  # noqa: E402
from _gl import config_store as _config_store, proc as _proc, repo_config as _repo_config  # noqa: E402
from _gl import forge_limit  # noqa: E402
from gl_core import (  # noqa: E402
    evaluator as _evaluator,
    forge as _forge,
    lifecycle as _lifecycle,
    report as _report,
    verify_store as _verify_store,
)

if TYPE_CHECKING:
    import greenlight as _SELF  # mypy checks this module against each capability Protocol it's passed as
else:
    _SELF = sys.modules[__name__]

_LAZY_MODS = frozenset({"decide", "autonomy", "decisions", "lifestage", "trust", "stacks"})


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
_STATE_INIT = STATE
# Only what differs between users. config.json's keys replace these whole (no deep merge).
DEFAULT_AGENTS = _config_store.DEFAULT_AGENTS
DEFAULTS = _config_store.DEFAULTS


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
    good = _config_store.usable(raw)
    if bad := sorted(raw.keys() - good.keys()):
        print(f"greenlight: {p}: ignoring {', '.join(bad)} (wrong type; `diag.py doctor` checks it)", file=sys.stderr)
    return {**DEFAULTS, **good}


CONFIG = _config_store._SHARED_CONFIG if _config_store._SHARED_CONFIG is not None else config()
_config_store._SHARED_CONFIG = CONFIG
BOT = CONFIG["review_bot"]
NOW_MS = time.time() * 1000
DEAD_RE, LIMIT_RE = ade_common.DEAD_RE, ade_common.LIMIT_RE  # an agent logged out / out of usage, in any harness's words
KEEP_DRAFT_RE = _evaluator.KEEP_DRAFT_RE
HOLD_RE = _evaluator.HOLD_RE
AUTOMATION_RE = _evaluator.AUTOMATION_RE
REVISIT_RE = _evaluator.REVISIT_RE
AFTER_RE = _evaluator.AFTER_RE
PARKED_RE = _evaluator.PARKED_RE
_PAUSE_HEAD = _evaluator._PAUSE_HEAD
PAUSE_ON_MR_RE = _evaluator.PAUSE_ON_MR_RE
PLAIN_PAUSE_RE = _evaluator.PLAIN_PAUSE_RE
INTENTS = _evaluator.INTENTS
MONTHS = _evaluator.MONTHS
DAYS = _evaluator.DAYS
ISSUE_GOAL_RE = _evaluator.ISSUE_GOAL_RE
GOAL_MET_RE = _evaluator.GOAL_MET_RE
PLAN_RE = _evaluator.PLAN_RE
STATUS_LINE_RE = _evaluator.STATUS_LINE_RE
TRANSIENT_RE = _proc.TRANSIENT_RE
RATE_LIMIT_RE = _proc.RATE_LIMIT_RE
URL_RE = _proc.URL_RE
FORGE_NAME_RE = _proc.FORGE_NAME_RE
REPO_PATH_RE = _proc.REPO_PATH_RE
SCRUB_MAX_CHARS = _proc.SCRUB_MAX_CHARS
OFFLINE_RE = _proc.OFFLINE_RE
STATUS_CLASS = _proc.STATUS_CLASS
RETRY_AFTER_RE = _proc.RETRY_AFTER_RE
HTTP_STATUS_RE = _proc.HTTP_STATUS_RE
FORGE_TOOLS = _proc.FORGE_TOOLS
RATE_LIMIT_TRIES = _proc.RATE_LIMIT_TRIES
RATE_LIMIT_MAX_WAIT = _proc.RATE_LIMIT_MAX_WAIT
RATE_LIMIT_BUDGET = _proc.RATE_LIMIT_BUDGET
PRECHECK_FLIGHT_WAIT = 150.0  # a precheck queued behind a scan, so its wait plus its own scan usually fit auto.py's 300 s
#                               kill (forge slots starved by other processes can still add up to ~2 min)
_backoff = _proc._backoff
_backoff_lock = _proc._backoff_lock
# Order matters in the report: who needs to act, most urgent first.
OWNERS = _evaluator.OWNERS


def run(cmd, timeout=120, tries=1, cwd=None, pass_fds=(), limit_tries=RATE_LIMIT_TRIES):
    # tries > 1: retry timeouts and transient failures (GitLab blips) with short backoff; a forge's 429 is tried `limit_tries` times
    if phone_origin.held_run(cmd):
        raise RuntimeError(phone_origin.WHY)
    sub = cmd[1] if len(cmd) > 1 and re.fullmatch(r"[a-z][a-z-]{0,20}", cmd[1]) else None  # "api", "mr": never an argument
    if sub == "api" and "graphql" in cmd:
        sub = "graphql"  # GitHub counts these against another hourly allowance than the rest of `gh api`
    with diag.span("cmd", tool=Path(cmd[0]).name, sub=sub) as d:
        return _run(cmd, timeout, tries, d, cwd=cwd, pass_fds=pass_fds, limit_tries=limit_tries)


def _cmd_error(msg, tool="", msg_class=None, rc=None, err="", host=None):
    """RuntimeError carrying the tool name and stderr class so callers never re-parse argv (keeps type name RuntimeError).
    `_gl_err` is the tool's own stderr (no argv), `_gl_rc` its exit code."""
    return _proc.cmd_error(msg, tool=tool, msg_class=msg_class, rc=rc, err=err, host=host)


def retry_wait(i, err="", rate_limited=False):
    """Seconds before try i+2: exponential with jitter; a rate limit waits longer, honouring Retry-After, capped."""
    return _proc.retry_wait(i, err=err, rate_limited=rate_limited)


def scrub(err):
    """stderr without the names a forge CLI echoes (URLs, quoted repos and branches, !N / #N): a repo called
    login-service or MR !429 mustn't decide a failure's class or whether it's retried."""
    return _proc.scrub(err)


def is_rate_limited(err):
    """A forge's own "slow down" (HTTP 429 or its rate-limit wording), judged on scrub(stderr)."""
    return _proc.is_rate_limited(err)


def forge_class(err):
    """A failure's class from scrub(stderr): its HTTP status when it prints one, else its wording (diag's classes,
    except that only is_rate_limited() says rate_limit: a repo called rate-limiter mustn't)."""
    return _proc.forge_class(err, class_res=diag.CLASS_RES)


def _http_status(err):
    """Extract a 4xx/5xx HTTP status integer from tool stderr for diag spans, or None."""
    return _proc.http_status(err)


def _try_slot(slot_dir, cap):
    """Acquire one of `cap` flock'd slot files without blocking; -> locked fd or None."""
    return _proc.try_slot(slot_dir, cap)


SlotBusy = _proc.SlotBusy


@contextlib.contextmanager
def forge_slot(tool, wait=60.0):
    """Cross-process concurrency cap for glab/gh: at most `forge_concurrency` live forge calls at once across all
    processes. Released before any retry sleep so backoff never occupies a slot."""
    cap = int(CONFIG.get("forge_concurrency", 8) or 0) if tool in FORGE_TOOLS else 0
    with _proc.forge_slot(tool, wait=wait, cap=cap, slot_dir=STATE / "forge_slots", ensure_dir=_ensure_state_dir):
        yield


SLOT_BUSY_TRIES = _proc.SLOT_BUSY_TRIES
_slots = _proc._slots


def _run(cmd, timeout, tries, d, cwd=None, pass_fds=(), limit_tries=RATE_LIMIT_TRIES):
    """One command with retries (thin wrapper around `_gl.proc.run_with_retries`)."""
    return _proc.run_with_retries(
        _forge.with_host(cmd, gl=_SELF),
        timeout=timeout,
        tries=tries,
        d=d,
        cwd=cwd,
        pass_fds=pass_fds,
        resolve_argv=bins.argv,
        slot_cm=forge_slot,
        retry_wait_fn=retry_wait,
        classify_exc=diag.classify,
        host_fn=lambda c, t: _forge.cmd_host(c, t, config=CONFIG, use_env=True),
        limit_tries=limit_tries,
    )


def _failed_try(p, d):
    """A nonzero exit's stderr and its class (judged without URLs), noted on the span. -> (err, class)"""
    return _proc._failed_try(p, d)


def _ensure_state_dir():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(STATE, 0o700)


ME_RETRY = 600  # seconds gh's name stands in for a rate-limited glab's


def whoami():
    """Your forge username: me.json, else glab's user, else gh's (cached). "" when neither answers.
    A 429 isn't waited out: gitlab.com limits signed-out calls per address, so a glab nobody signed in would hold every
    script up for minutes. gh's answer is asked again after ME_RETRY then (glab may know you under another name), and stays
    your name while neither answers."""
    f, me = STATE / "me.json", ""
    try:
        kept = json.loads(f.read_text())
        me = kept["me"]
        if time.time() < kept.get("until", float("inf")):
            return me
    except (OSError, ValueError, KeyError, TypeError):
        pass
    bins.ensure_path()  # ssh/launchd/systemd PATHs lack ~/.local/bin's glab/gh
    limited = False
    for cmd, key in _forge.whoami_cmds(CONFIG):
        try:
            data = json.loads(run(cmd, timeout=20, limit_tries=1))
            val = data.get(key) if isinstance(data, dict) else None
            if not isinstance(val, str) or not val.strip():
                continue
            me = val.strip()
        except Exception as e:  # noqa: BLE001 - not installed or not logged in: try the next
            limited = limited or getattr(e, "_gl_class", "") == "rate_limit"
            continue
        _ensure_state_dir()
        from _gl import state_io  # noqa: PLC0415
        state_io.write_json_atomic(f, {"me": me, **({"until": time.time() + ME_RETRY} if limited else {})})
        return me
    return me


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
    for rem in dict.fromkeys((ade_common.base_remote_name(path), "origin")):
        head = ade_common.git(path, "symbolic-ref", "--short", f"refs/remotes/{rem}/HEAD")
        if "/" in head:
            return head.split("/", 1)[1]
    return ""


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
    entry = (CONFIG.get("harnesses") or {}).get(name)
    model = entry.get("model") if isinstance(entry, dict) else None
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
        raise _cmd_error(f"orca {' '.join(args)}: {err}", tool="orca", msg_class=diag.classify(err), err=err)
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


def _request_text():
    """Return the active Chief/automation request text, or None if a configured request file is unreadable."""
    if "GREENLIGHT_REQUEST" in os.environ:
        return os.environ["GREENLIGHT_REQUEST"]
    path = os.environ.get("GREENLIGHT_REQUEST_FILE")
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def create_refused(args):
    """READ_ONLY_REFUSAL when args create a workspace for a read-only request, else None. --change overrides."""
    a = [x for x in args if not x.startswith("-")][:2]
    if a != ["worktree", "create"] or any(x.startswith("--change") for x in args):
        return None
    req = _request_text()
    return READ_ONLY_REFUSAL if req is None or read_only(req) else None


def here():
    """This machine's short name, as Orca's `host list` prints it (devbox, not devbox.lan)."""
    return socket.gethostname().split(".")[0].lower()


def same_host(a, b):
    return bool(a) and bool(b) and str(a).split(".")[0].lower() == str(b).split(".")[0].lower()


def is_local(s):
    return (s.get("hostId") or "local") == "local"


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
    return _forge.forge_host(project, gl=_SELF)


def gitlab_host(project):
    return _forge.gitlab_host(project, gl=_SELF)


def set_gitlab_clones(clones):
    _forge.GITLAB_CLONES = clones


def forge_repo(project):
    return _forge.forge_repo(project, gl=_SELF)


def _gh_host_flags(project):
    return _forge.gh_host_flags(project, gl=_SELF)


def gl(path, host=""):
    return _forge.gl_api(path, host=host, gl=_SELF)


def gl_all(path, host=""):
    return _forge.gl_all(path, host=host, gl=_SELF)


def pid(project):
    return _forge.pid(project)


def forge_for_host(host):
    return _forge.forge_for_host(host, config=CONFIG, aliases=ade_common.SSH_HOST_ALIASES)


def forge_project(project_id):
    return _forge.forge_project(project_id, gl=_SELF)


def ref(forge, n):
    return _forge.ref(forge, n)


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


def _repo_lifecycle(project):
    return _lifecycle.repo_lifecycle(project, gl=_SELF)


def lifecycle_source(project):
    return _lifecycle.lifecycle_source(project, gl=_SELF)


def _own_lifecycle(project):
    return _lifecycle.own_lifecycle(project, state=STATE)


def _base_source(project, repo=True):
    return _lifecycle.base_source(project, repo=repo, gl=_SELF)


def _kind_base(project, src):
    return _lifecycle.kind_base(project, src, gl=_SELF)


def lifecycle_file(project):
    return lifecycle_source(project)[0]


def _repo_prompt_entry(project, kind):
    return _lifecycle.repo_prompt_entry(project, kind, gl=_SELF)


def repo_prompt(project, kind):
    return _repo_prompt_entry(project, kind)


def warn_untrusted():
    """After a scan: ping about each repo whose playbook waits for approval, or has a file that can't load."""
    _lifecycle.warn_untrusted(gl=_SELF)
    trust_mod = _mod("trust")
    for main in sorted({m for _, m in list(REPO_MAIN.values()) if m}):
        if (snap := trust_mod.snapshot(main))["rejected"]:
            trust_mod.warn_rejected(snap)


BUILTIN = _lifecycle.BUILTIN
STAGE_RE = _lifecycle.STAGE_RE
DONE_RE = _lifecycle.DONE_RE
RUN_RE = _lifecycle.RUN_RE
OWNER_RE = _lifecycle.OWNER_RE
PHASE_RE = _lifecycle.PHASE_RE
SECTION_RE = _lifecycle.SECTION_RE

_CACHE_LOCK = threading.Lock()
_LIFECYCLE_CACHE: dict[tuple, tuple] = {}
_JSON_FILE_CACHE: dict[str, tuple[tuple[str, int, int, int, int], str]] = {}
_SCAN_CLOCK_ID: str | None = None


def clear_caches():
    """Reset in-process stat-keyed caches (for tests and explicit invalidation)."""
    global _SCAN_CLOCK_ID
    with _CACHE_LOCK:
        _LIFECYCLE_CACHE.clear()
        _JSON_FILE_CACHE.clear()
        _SCAN_CLOCK_ID = None


def _file_stat_key(path):
    return _lifecycle.file_stat_key(path, stat_key_fn=diag.stat_key)


def _prompts_stat_key(main):
    return _lifecycle.prompts_stat_key(main, stat_key_fn=diag.stat_key)


def _lifecycle_cache_key(project):
    return _lifecycle.lifecycle_cache_key(project, gl=_SELF)


def lifecycle_doc(project):
    return _lifecycle.lifecycle_doc(project, gl=_SELF)


BASE_RE = _lifecycle.BASE_RE
BASE_PARTS = _lifecycle.BASE_PARTS
REFUSE_STUB = _lifecycle.REFUSE_STUB
REFUSABLE = _lifecycle.REFUSABLE
TIDY_ROUNDS = _lifecycle.TIDY_ROUNDS
REPO_IDS: dict[str, tuple[float, str]] = {}
REPO_FAIL_TTL = _lifecycle.REPO_FAIL_TTL
SSH_443_HOSTS = _lifecycle.SSH_443_HOSTS
FORGE_HOSTS = _lifecycle.FORGE_HOSTS
DEFAULT_PORTS = _lifecycle.DEFAULT_PORTS
_SCHEME_RE = _lifecycle._SCHEME_RE
_HOST = _lifecycle._HOST
SSH_SCHEMES = _lifecycle.SSH_SCHEMES


def _stamp(text):
    return _lifecycle.stamp(text)


def _forge_key(remote):
    return _lifecycle.forge_key(remote)


def _base_id(project, kind, f=None):
    return _lifecycle.base_id(project, kind, f, gl=_SELF)


def _follow_base(project, doc, stamp):
    return _lifecycle.follow_base(project, doc, stamp, gl=_SELF)


def stamped_lifecycle_md(project, doc, unsent=()):
    return _lifecycle.stamped_lifecycle_md(project, doc, unsent=unsent, gl=_SELF)


def _as_saved(project, f, text, kind):
    return _lifecycle.as_saved(project, f, text, kind, root=ROOT)


def _writes(project, doc):
    return _lifecycle.writes(project, doc)


def _parse_lifecycle(f, text, source):
    return _lifecycle.parse_lifecycle(f, text, source, root=ROOT)


def lifecycle_md(repo, doc):
    return _lifecycle.lifecycle_md(repo, doc)


def lifecycle(project):
    doc = lifecycle_doc(project)
    return Path(doc["file"]).name, [s["key"] for s in doc["stages"]]


def split_merge(steps):
    return _lifecycle.split_merge(steps)


def post_merge(project):
    return split_merge(lifecycle(project)[1])[1]


def own_options(doc):
    """Whether you edited this lifecycle document's Options (more than picking its host): they're yours whole then, an
    option left out is off, so the repo config's knobs don't apply."""
    return doc.get("source") == "yours" and "options" not in (doc.get("tracks_base") or []) and not doc.get("host_only")


def lifecycle_opts(project):
    """The lifecycle's Options with the config files' knobs slotted in (_gl/repo_config.py lifecycle_options): the repo's
    approved lifecycle section beneath your global config.json beneath the lifecycle document's Options beneath your
    per-repo override's lifecycle section."""
    doc = lifecycle_doc(project)
    repo_lc = {} if own_options(doc) else doc.get("config_lifecycle") or {}
    own = _repo_config.override_for(repo_main(project), project).get("lifecycle") or {}
    if not repo_lc and not own:
        return doc["options"]
    return _repo_config.lifecycle_options(doc["options"], repo_lc, own, _repo_config.global_set(CONFIG, DEFAULTS))


def opt_val(opts, key, default=""):
    return _lifecycle.opt_val(opts, key, default)


def repo_autorun(project):
    """The repo config's approved automation.autorun ({kind: gate}), {} for none: Auto-run's default when you saved none."""
    try:
        return dict(lifecycle_doc(project).get("config_autorun") or {})
    except (OSError, ValueError):
        return {}


def repo_bot(project):
    return _lifecycle.repo_bot(lifecycle_opts(project), default_bot=BOT)


def repo_merge_method(project, opts=None):
    return _lifecycle.repo_merge_method(lifecycle_opts(project) if opts is None else opts, default_method=CONFIG["merge_method"])


def repo_auto_stack(project):
    return _lifecycle.repo_auto_stack(lifecycle_opts(project), config=CONFIG)


def _repo_auto_opt(opts, key):
    return _lifecycle.repo_auto_opt(opts, key, config=CONFIG)


def repo_auto_ready(opts):
    return _repo_auto_opt(opts, "auto_ready")


def repo_auto_merge(opts):
    return _repo_auto_opt(opts, "auto_merge")


def repo_human_approval(opts):
    return _lifecycle.repo_human_approval(opts, require_human_approval=bool(CONFIG["require_human_approval"]))


HOST_MODES = _lifecycle.HOST_MODES
_MAC_SKIP_DIRS = _lifecycle._MAC_SKIP_DIRS
_MAC_SWIFT_IMPORTS = _lifecycle._MAC_SWIFT_IMPORTS
_MAC_BUILD_RE = _lifecycle._MAC_BUILD_RE
_MAC_PKG_RE = _lifecycle._MAC_PKG_RE
_MAC_REASON_CACHE: dict[str, tuple[float, str | None]] = {}
_MAC_REASON_TTL = _lifecycle._MAC_REASON_TTL


def _scan_mac_tree(root):
    return _lifecycle.scan_mac_tree(root)


def _scan_mac_sources(root):
    return _lifecycle.scan_mac_sources(root, _repo_config.read_repo)


def needs_mac_reason(path):
    return _lifecycle.needs_mac_reason(
        path, cache=_MAC_REASON_CACHE, scan_tree_fn=_scan_mac_tree, scan_sources_fn=_scan_mac_sources,
    )


def needs_mac(path):
    return bool(needs_mac_reason(path))


def repo_host_mode(project, opts=None):
    return _lifecycle.repo_host_mode(lifecycle_opts(project) if opts is None else opts)


def resolve_repo_host(project, path=None, opts=None, check_mac=True):
    return _lifecycle.resolve_repo_host(
        repo_host_mode(project, opts), path, check_mac=check_mac, needs_mac_reason_fn=needs_mac_reason,
    )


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


VERIFY_MAX_ROUNDS = _verify_store.VERIFY_MAX_ROUNDS


def verifications():
    """SHA-pinned verification receipts per MR: {"project#iid": {sha, verdict, round, ts, summary, evidence, defects, unproven}}."""
    return _read_json_dict_cached(STATE / "verify.json", "verify")


def verify_phase(verdict, stale, rnd, rec=None):
    return _verify_store.verify_phase(verdict, stale, rnd, rec)


def verify_status(project, iid, head_sha, workspace=None):
    import lifestage  # noqa: PLC0415
    import verify_grade  # noqa: PLC0415

    return _verify_store.verify_status(
        project, iid, head_sha, workspace,
        verifications_fn=verifications, lifestage_mod=lifestage, verify_grade_mod=verify_grade,
    )


SIGNOFF_GAP_RE = _verify_store.SIGNOFF_GAP_RE


def fs_acceptable(rec):
    return _verify_store.fs_acceptable(rec)


def verify_drop(key):
    _verify_store.verify_drop(key, state=STATE, verifications_fn=verifications)


def merged_save(project, iid, merged_ms=None, repo="", known=None):
    """`known`: the workspace's name, path and MR as the forge has it now, which wins over the last scan's row (or stands in for none)."""
    row, mr = _mr_row(project, iid, (known or {}).get("path")), {k: v for k, v in ((known or {}).get("mr") or {}).items() if v}
    if row:
        was = row["mr"]
        if mr.get("sha") and was.get("sha") != mr["sha"]:  # its checks and approvals were the older commit's
            was = {k: v for k, v in was.items() if k not in ("pipeline", "approvals")}
        row = {**row, "mr": {**was, **mr}}
    elif known and f"{project}#{iid}" in verifications():  # verified: a change of yours, never a review
        row = {**known, "project": project, "mr": {"iid": int(iid), **mr}}
    return _verify_store.merged_save(row, merged_ms, repo, state=STATE, verifications_fn=verifications)


def merged_keep(path, repo=""):
    """A workspace deleted by hand, as cleanup does: Runway still lists its change if the last scan saw it merged."""
    try:
        rows = json.loads((STATE / "last.json").read_text()).get("rows") or ()
    except (OSError, ValueError, AttributeError):
        return False
    row = next((r for r in rows if isinstance(r, dict) and r.get("path") == path and (r.get("mr") or {}).get("state") == "merged"), None)
    return _verify_store.merged_save(row, None, repo, state=STATE, verifications_fn=verifications) if row else False


def merged_rows():
    return _verify_store.merged_rows(state=STATE)


def verify_triage(project, iid, sha, provable, rig_only=None):
    return _verify_store.verify_triage(project, iid, sha, provable, rig_only, state=STATE, verifications_fn=verifications)


def verify_answer(project, iid, sha, act, by):
    if act == "accept" and phone_origin.here():
        return False
    return _verify_store.verify_answer(project, iid, sha, act, by, state=STATE, verifications_fn=verifications)


def verify_html(project, iid, rec):
    import verify_grade  # noqa: PLC0415

    return _verify_store.verify_html(project, iid, rec, state=STATE, verify_grade_mod=verify_grade)


def _emit_verify_diag(project, iid, rec):
    _verify_store.emit_verify_diag(project, iid, rec, diag_mod=diag)


def _log_verdict(project, iid, rec):
    """The verdict's line in its workspaces' activity log. The receipt stands if that fails."""
    try:
        import ws_state  # noqa: PLC0415
        ws_state.record_verdict(project, iid, rec)
    except Exception as e:  # noqa: BLE001 - only the log line is lost
        diag.event("dash_error", comp="verify", err=type(e).__name__, msg_class=diag.classify(str(e)))


def waivable(defects, unproven):
    import verify_grade  # noqa: PLC0415

    return _verify_store.waivable(defects, unproven, config=CONFIG, verify_grade_mod=verify_grade)


def _build_verify_rec(verdict, prev, sha, summary, evidence, defects, unproven, screenshots,
                      scores, gates, tier, runner, scenarios, telemetry, comparisons, provider,
                      required_gates=None, docs_fasttrack=False, required_scenarios=(), revision_verified=True):
    import verify_grade  # noqa: PLC0415

    return _verify_store.build_verify_rec(
        verdict, prev, sha, summary, evidence, defects, unproven, screenshots,
        scores, gates, tier, runner, scenarios, telemetry, comparisons, provider,
        config=CONFIG, verify_grade_mod=verify_grade, waivable_fn=waivable,
        required_gates=required_gates, docs_fasttrack=docs_fasttrack,
        required_scenarios=required_scenarios, revision_verified=revision_verified,
    )


def _mr_row(project, iid, path=None):
    return _verify_store.mr_row(project, iid, path, state=STATE)


def _trigger_verify_microtick(project, iid, workspace="", spawn=True, reason="verify"):
    try:
        import microtick  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return False
    return _verify_store.trigger_verify_microtick(
        project, iid, workspace, spawn, reason,
        state=STATE, microtick_mod=microtick, diag_mod=diag,
        microtick_script=Path(__file__).resolve().with_name("microtick.py"),
    )


def _verification_pins(project, iid, workspace):
    import lifestage  # noqa: PLC0415

    return _verify_store.verification_pins(project, iid, workspace, state=STATE, lifestage_mod=lifestage)


def verify_record(project, iid, verdict, sha="", summary="", evidence="", defects=(), unproven=(), screenshots=(),
                  scores=None, gates=None, tier="", runner="", scenarios=(), telemetry=None, comparisons=(), provider="",
                  workspace="", trigger_microtick=True, required_gates=None, docs_fasttrack=False, required_scenarios=(), revision_verified=True,
                  quality=()):
    return _verify_store.verify_record(
        project, iid, verdict, gl=_SELF, sha=sha, summary=summary, evidence=evidence,
        defects=defects, unproven=unproven, screenshots=screenshots, scores=scores, gates=gates,
        tier=tier, runner=runner, scenarios=scenarios, telemetry=telemetry, comparisons=comparisons,
        provider=provider, workspace=workspace, trigger_microtick=trigger_microtick,
        required_gates=required_gates, docs_fasttrack=docs_fasttrack,
        required_scenarios=required_scenarios, revision_verified=revision_verified, quality=quality,
    )


_GRADE_LISTS = _verify_store._GRADE_LISTS


def _load_grade_files(paths):
    import verify_grade  # noqa: PLC0415

    return _verify_store.load_grade_files(paths, verify_grade_mod=verify_grade)


def _diff_plan(project, iid, sha, workspace=""):
    import local_gates  # noqa: PLC0415
    import verify_grade  # noqa: PLC0415

    return _verify_store.diff_plan(
        project, iid, sha, workspace, state=STATE, verify_grade_mod=verify_grade, local_gates_mod=local_gates,
    )


def _verify_tier_and_gates(a, gf):
    import verify_grade  # noqa: PLC0415

    return _verify_store.verify_tier_and_gates(a, gf, diff_plan_fn=_diff_plan, verify_grade_mod=verify_grade)


def verify_cli(args):
    _verify_store.verify_cli(args, gl=_SELF)


def release_milestone(project, forge="gitlab"):
    return _forge.release_milestone(project, forge=forge, gl=_SELF)


def mr_details(project, iid, forge="gitlab"):
    return _forge.mr_details(project, iid, forge=forge, gl=_SELF)


MR_CACHE = _forge.MR_CACHE
GITHUB_CACHE_TTL = _forge.GITHUB_CACHE_TTL
LIVE_PIPELINE = _forge.LIVE_PIPELINE
LIVE_MERGE_STATUS = _forge.LIVE_MERGE_STATUS


def mr_fingerprint(listed):
    return _forge.mr_fingerprint(listed)


def mr_reusable(mr, forge=None):
    return _forge.mr_reusable(mr, forge=forge)


_BRANCH_MISS: Any = object()
BY_BRANCH_FOUND_TTL = 86400  # ... and a PR it found: the branch's next PR is in the open listing, which wins
BY_BRANCH_CACHE_TTL = 300  # seconds to reuse by_branch() results (including None misses) while HEAD is unchanged
NOT_FOUND_CACHE_TTL = 6 * 3600  # seconds to avoid repeating expected 404 lookups (e.g. non-existent GitLab issue refs)


class MrCache(_forge.MrCache):
    def __init__(
        self, full_scan=True, ttl=None, every=None, force_refresh=False, branch_ttl=None,
        started_ns=None, clock_id="",
    ):
        super().__init__(
            state=STATE, config=CONFIG, full_scan=full_scan, ttl=ttl, every=every,
            force_refresh=force_refresh, started_ns=started_ns, clock_id=clock_id,
        )
        self.branch_ttl = float(CONFIG.get("by_branch_cache_ttl", BY_BRANCH_CACHE_TTL) if branch_ttl is None else branch_ttl)
        try:
            raw = json.loads(self.file.read_text())
        except (OSError, ValueError):
            raw = {}
        branches = raw.get("branches") if isinstance(raw, dict) else None
        self.branch_entries: dict[str, Any] = dict(branches) if isinstance(branches, dict) else {}
        self.branch_seen: set[str] = set()
        self.branch_written: dict[str, Any] = {}
        self.branch_deleted: set[str] = set()
        self.branch_hits = self.branch_misses = 0
        nf = raw.get("not_found") if isinstance(raw, dict) else None
        self.nf_entries: dict[str, float] = self._parse_not_found(nf)
        self.nf_seen: set[str] = set()
        self.nf_written: dict[str, float] = {}
        self.nf_deleted: set[str] = set()

    @staticmethod
    def _parse_not_found(raw: Any) -> dict[str, float]:
        if not isinstance(raw, dict):
            return {}
        return {
            k: float(v) for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, int | float) and not isinstance(v, bool)
        }

    def is_not_found(self, key: str) -> bool:
        with self.lock:
            if self.force:
                return False
            self.nf_seen.add(key)
            at = self.nf_entries.get(key)
            return at is not None and 0 <= time.time() - at <= NOT_FOUND_CACHE_TTL

    def put_not_found(self, key: str) -> None:
        with self.lock:
            now = time.time()
            self.nf_seen.add(key)
            self.nf_entries[key] = now
            self.nf_written[key] = now
            self.nf_deleted.discard(key)

    def clear_not_found(self, key: str) -> None:
        with self.lock:
            self.nf_entries.pop(key, None)
            self.nf_written.pop(key, None)
            self.nf_seen.discard(key)
            self.nf_deleted.add(key)

    def _merge_disk_not_found(
        self, disk: Any, snap_written: dict[str, float], snap_deleted: set[str],
    ) -> dict[str, float]:
        raw = disk.get("not_found") if isinstance(disk, dict) else None
        merged = self._parse_not_found(raw)
        for k in snap_deleted:
            merged.pop(k, None)
        merged.update(snap_written)
        now = time.time()
        return {k: v for k, v in merged.items() if 0 <= now - v <= NOT_FOUND_CACHE_TTL}

    @staticmethod
    def branch_key(forge, project, branch):
        return f"{forge}:{project}:{branch}"

    def _branch_live(self, e: Any, now: float | None = None) -> bool:
        if not isinstance(e, dict) or self.branch_ttl <= 0:
            return False
        limit = max(self.branch_ttl, BY_BRANCH_FOUND_TTL) if e.get("iid") else self.branch_ttl
        return (now or time.time()) - float(e.get("at") or 0) <= limit

    def get_branch(self, forge, project, branch, head_sha):
        k = self.branch_key(forge, project, branch)
        with self.lock:
            self.branch_seen.add(k)
            e = self.branch_entries.get(k)
            if self.refresh or not head_sha or e is None or not self._branch_live(e) or e.get("sha") != head_sha:
                self.branch_misses += 1
                return _BRANCH_MISS
            self.branch_hits += 1
            return e.get("iid")

    def put_branch(self, forge, project, branch, head_sha, iid):
        if not head_sha or self.branch_ttl <= 0:
            return
        k = self.branch_key(forge, project, branch)
        with self.lock:
            self.branch_seen.add(k)
            entry = {"sha": head_sha, "iid": iid, "at": time.time()}
            self.branch_entries[k] = entry
            self.branch_written[k] = entry
            self.branch_deleted.discard(k)

    def invalidate_branch(self, forge, project, branch):
        k = self.branch_key(forge, project, branch)
        with self.lock:
            self.branch_entries.pop(k, None)
            self.branch_written.pop(k, None)
            self.branch_deleted.add(k)

    def _merge_disk_branches(self, disk, snap_written, snap_deleted):
        disk_b = disk.get("branches") if isinstance(disk, dict) else None
        merged = dict(disk_b) if isinstance(disk_b, dict) else {}
        for k in snap_deleted:
            merged.pop(k, None)
        merged.update(snap_written)
        now = time.time()
        return {k: e for k, e in merged.items() if isinstance(e, dict) and (self.branch_ttl <= 0 or self._branch_live(e, now))}

    def save(self, prune=True, spare=()):
        with self.lock:
            snap_entries, snap_seen = dict(self.entries), set(self.seen)
            snap_written, snap_deleted = dict(self.written), set(self.deleted)
            snap_b_entries, snap_b_seen = dict(self.branch_entries), set(self.branch_seen)
            snap_b_written, snap_b_deleted = dict(self.branch_written), set(self.branch_deleted)
            snap_nf_entries, snap_nf_seen = dict(self.nf_entries), set(self.nf_seen)
            snap_nf_written, snap_nf_deleted = dict(self.nf_written), set(self.nf_deleted)
            scans = self.scans
        with contextlib.suppress(OSError):
            self.state.mkdir(parents=True, exist_ok=True)
            with (self.state / "mr_cache.lock").open("a+") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                disk = self._read_disk()
                if disk is None:
                    return
                if prune:
                    out = self._prune_disk(snap_entries, snap_seen, snap_written, snap_deleted, scans, spare, disk)
                    kept_b = tuple(f"{f}:{p}:" for f, p in spare)
                    now = time.time()
                    keep_b = {
                        k: e for k, e in snap_b_entries.items()
                        if k not in snap_b_deleted and (k in snap_b_seen or k.startswith(kept_b))
                        and self._branch_live(e, now)
                    }
                    keep_nf = {
                        k: v for k, v in snap_nf_entries.items()
                        if k not in snap_nf_deleted and (k in snap_nf_seen or k.startswith(kept_b))
                        and 0 <= now - v <= NOT_FOUND_CACHE_TTL
                    }
                    out["branches"] = keep_b
                    if keep_nf:
                        out["not_found"] = keep_nf
                else:
                    out = self._merge_disk(snap_written, snap_deleted, scans, disk)
                    out["branches"] = self._merge_disk_branches(disk, snap_b_written, snap_b_deleted)
                    merged_nf = self._merge_disk_not_found(disk, snap_nf_written, snap_nf_deleted)
                    if merged_nf:
                        out["not_found"] = merged_nf
                tmp = self.file.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w") as fh:
                        fh.write(json.dumps(out))
                    os.replace(tmp, self.file)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise


def cached_mr_details(project, iid, forge, listed, cache, full=None):
    return _forge.cached_mr_details(project, iid, forge, listed, cache, mr_details_fn=mr_details, full=full)


GH_PR_QUERY = _forge.GH_PR_QUERY
GH_STATE = _forge.GH_STATE
GH_ROLLUP = _forge.GH_ROLLUP


def gh(*args):
    return _forge.gh_api(*args, gl=_SELF)


def gh_live(project, numbers):
    return _forge.gh_live(project, numbers, gl=_SELF)


def gh_open_prs(project):
    return _forge.gh_open_prs(project, gl=_SELF)


def gh_open_prs_with(project, number):
    return _forge.gh_open_prs_with(project, number, gl=_SELF)


def gh_branch_prs(project, branches, *, head_repo=""):
    return _forge.gh_branch_prs(project, branches, head_repo=head_repo, gl=_SELF)


def gl_live(project, numbers):
    return _forge.gl_live(project, numbers, gl=_SELF)


def gl_branch_mrs(project, branches):
    return _forge.gl_branch_mrs(project, branches, gl=_SELF)


def branch_cache_key(branch, head_repo=""):
    """Cache key for branch -> PR lookups: scoped by fork head repo when pushing from a fork."""
    return f"{head_repo.lower()}:{branch}" if head_repo else branch


def mr_state(forge, project, iid):
    return _forge.mr_state(forge, project, iid, gl=_SELF)


def branch_mr_state(forge, project, branch):
    return _forge.branch_mr_state(forge, project, branch, gl=_SELF)


def branch_exists(forge, project, branch):
    return _forge.branch_exists(forge, project, branch, gl=_SELF)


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
    if got and got["phase"] == "rebase" and not stacks_mod.needs_rebase(mr, _lifecycle.mr_merge_method(repo_merge_method(proj), mr)):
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


def _live_retarget_target(forge, proj, default, hit, edge):
    """Resolve a retarget cascade's destination branch live via stacks.resolve_target(); fail closed on forge error."""
    start = hit.get("target") or (edge or {}).get("parent_target") or default
    memo: dict[str, dict | None] = {}
    failed = False

    def fetch(branch):
        nonlocal failed
        if branch not in memo:
            memo[branch] = branch_mr_state(forge, proj, branch)
            if memo[branch] is None:
                failed = True
        return memo[branch]

    def is_open(branch):
        res = fetch(branch)
        return bool(res and res.get("state") == "opened")

    target = _mod("stacks").resolve_target(start, default, is_open, fetch)
    return None if failed else target


def _live_stranded(r, live, iid, default, base, edge, scanned, lookup):
    """Verify a stranded (retarget/orphan) or open-parent stack edge against live forge state."""
    known = bool(edge and edge.get("parent_branch") == base)
    c = (edge or {}).get("cascade") or scanned or {}
    mr_row = r.get("mr") or {}
    forge, proj = r["forge"], r["project"]
    if known:
        parent = edge.get("parent")
    elif c.get("parent") and c.get("sha") is None and base != c.get("target") and base == mr_row.get("target_branch"):
        if branch_exists(forge, proj, base) is not False:
            return None
        parent = c["parent"]
    else:
        return None
    hit = lookup(parent) if parent and parent != iid else None
    if known and hit and hit.get("state") == "opened":
        live["_base_mr"] = parent
        return None
    if not hit or hit.get("state") not in ("merged", "closed"):
        return None
    target = _live_retarget_target(forge, proj, default, hit, edge) if hit["state"] == "merged" else default
    if target is None:
        return None
    got, _ = _mod("stacks").stranded(live, edge, parent, hit, target)
    if got:
        got["branch_alive"] = known and branch_exists(forge, proj, base) is not False
    return got


def live_cascade(r, live):
    """Re-verify stack cascade state for a single live MR before evaluate() (e.g. orchestrate.current_mr_state).
    Read-only: never writes stacks.json, and re-verifies every phase against `live` and live forge state."""
    live.pop("_cascade", None)
    live.pop("_base_mr", None)
    if live.get("state") != "opened" or (live.get("author") or {}).get("username") != _me():
        return None
    mr_row = r.get("mr") or {}
    iid = live.get("iid") or mr_row.get("iid")
    if not iid:
        return None
    forge, proj = r["forge"], r["project"]
    stacks_mod = _mod("stacks")
    k = stacks_mod.key(forge, proj, iid)
    edges = stacks_mod.load()["edges"]
    edge = edges.get(k)
    scanned = mr_row.get("cascade")
    scanned = scanned if isinstance(scanned, dict) else None
    if not edge and not scanned:
        return None
    lookup = lambda n: mr_state(forge, proj, n)
    default, base = live.get("_default_branch"), live.get("target_branch")
    if scanned and scanned.get("phase") == "cycle":
        got = stacks_mod.verify_cycle(k, base, default, edges, scanned.get("members"), lookup)
    else:
        phase_edge = edge
        if not phase_edge and scanned and scanned.get("phase") == "rebase":
            parent = scanned.get("parent")
            if parent and parent != iid and (lookup(parent) or {}).get("state") == "merged":
                phase_edge = {"cascade": scanned}
        got, change = stacks_mod.phase(live, phase_edge, None, lookup)
        if got is None and change is False and default and base and base != default:
            got = _live_stranded(r, live, iid, default, base, edge, scanned, lookup)
    if got and got["phase"] == "rebase" and not stacks_mod.needs_rebase(
        live, _lifecycle.mr_merge_method(repo_merge_method(proj), live),
    ):
        got = None
    if got:
        live["_cascade"] = got
    return got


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
    base_rem = ws.get("_base_remote") or "origin"
    onto = f"git rebase --onto {base_rem}/{target} {c['parent_sha'][:12]}" if c.get("parent_sha") else f"git rebase {base_rem}/{target}"
    return "agent", f"Rebase Branch onto {target} (stack cascade: {pref} merged; `{onto}` drops its commits)", None


def gh_check_status(c):
    return _forge.gh_check_status(c)


def linked_number(v):
    return _forge.linked_number(v)


APPROVAL_RULES_TTL = _forge.APPROVAL_RULES_TTL
APPROVAL_RULES_MISS_TTL = _forge.APPROVAL_RULES_MISS_TTL
_APPROVAL_RULES_LOCK = _forge._APPROVAL_RULES_LOCK


def gh_branch_rules(project, branch):
    return _forge.gh_branch_rules(project, branch, gl=_SELF)


fresh_branch_policy = _forge.fresh_branch_policy


def gh_branch_policy(project, branch):
    return _forge.gh_branch_policy(project, branch, gl=_SELF)


def _ctx_pool_map(fn, items, *, max_workers):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(contextvars.copy_context().run, fn, item) for item in items]
        return [f.result() for f in futs]


def gh_required_approvals(project, branch):
    return _forge.gh_required_approvals(project, branch, gl=_SELF)


def approvals_needed(mr):
    return _forge.approvals_needed(mr)


def gh_conflicts(pr):
    return _forge.gh_conflicts(pr)


def gh_pr(project, number):
    return _forge.gh_pr(project, number, gl=_SELF)


def unresolved(mr):
    return _evaluator.unresolved(mr)


def awaiting_me(d):
    return _evaluator.awaiting_me(d, me=_me())


def thread_line(d):
    return _evaluator.thread_line(d)


def said(ws, mr, publish=False):
    return _evaluator.said(ws, mr, publish=publish)


def publish_stop(ws, mr=None):
    return _evaluator.publish_stop(ws, mr)


def when(text, today=None):
    return _evaluator.when(text, today=today)


def goal_clauses(text):
    return _evaluator.goal_clauses(text)


def work_resumes_on(text):
    return _evaluator.work_resumes_on(text, when_fn=when)


def paused_on_mr(text):
    return _evaluator.paused_on_mr(text)


def without_pause(text, n):
    return _evaluator.without_pause(text, n)


_DEP_REF = _evaluator._DEP_REF
BUILDS_ON_WAIT_RE = _evaluator.BUILDS_ON_WAIT_RE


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
    return _evaluator.strip_resolved_builds_on(ws, mr, text, ref_resolved_fn=_ref_resolved)


def mr_pause(ws, mr, text):
    return _evaluator.mr_pause(ws, mr, text, mr_state_fn=mr_state)


def intents(ws, mr=None):
    return _evaluator.intents(ws, mr, gl=_SELF)


def _full_send_is_member(ws):
    import fullsend  # noqa: PLC0415

    return fullsend.is_member(ws)


def _audit_merge_verdict(ws, mr):
    import audit  # noqa: PLC0415

    return audit.merge_verdict(ws, mr)


def _audit_summary(v):
    import audit  # noqa: PLC0415

    return audit.summary(v)


def _full_send_may_merge(ws, mr, proj, checks):
    return _evaluator.full_send_may_merge(ws, mr, proj, checks, gl=_SELF)


def _check_custom(step, mr, ws):
    return _evaluator.check_custom(step, mr, ws, gl=_SELF)


def _change_lines(path, sha, target):
    """sha's own change against its base on target: ({file: [hunk, ...]}, base), each hunk its enclosing function's name (git's
    hunk header context) and its added/removed lines in order, no context or line numbers, so a rebase that moved only the base
    reads the same while a line moved or reordered doesn't. None when git can't say, or on a binary file."""
    try:
        base = subprocess.run(["git", "-C", path, "merge-base", sha, target], capture_output=True, text=True, timeout=30).stdout.strip()
        if not base:
            return None
        diff = subprocess.run(["git", "-C", path, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                               "--src-prefix=a/", "--dst-prefix=b/",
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
    base_rem = (workspace or {}).get("_base_remote") or "origin"
    if not _same_change((workspace or {}).get("path"), old, head, f"{base_rem}/{target}"):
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
    return _evaluator.check_verify(proj, mr, workspace, gl=_SELF)


def _audited_merge(ws, mr, merge, *, full_send=False):
    return _evaluator.audited_merge(ws, mr, merge, full_send=full_send, gl=_SELF)


def _merge_approval(ws, mr, opts, merge):
    return _evaluator.merge_approval(ws, mr, opts, merge, gl=_SELF)


def _check_merge(mr, ws):
    return _evaluator.check_merge(mr, ws, gl=_SELF)


def check(step, mr, ws, milestone):
    return _evaluator.check(step, mr, ws, milestone, gl=_SELF)


def evaluate(ws, mr, milestone):
    return _evaluator.evaluate(ws, mr, milestone, gl=_SELF)


_SCAN_BRANCH_INFO = threading.local()


def _read_repo_branch_info(item):
    rid, path = item
    upstreams: dict[str, str] = {}
    gone: dict[str, bool] = {}
    heads: dict[str, str] = {}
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
            ["git", "-C", path, "for-each-ref", "--format=%(refname:short)\t%(upstream:track)\t%(objectname)", "refs/heads/"],
            capture_output=True, text=True, timeout=15,
        )
        if refs.returncode == 0:
            for line in refs.stdout.splitlines():
                parts = line.split("\t")
                if br := (parts[0] if parts else ""):
                    gone[br] = (parts[1].strip() == "[gone]") if len(parts) > 1 else False
                    if len(parts) > 2 and parts[2].strip():
                        heads[br] = parts[2].strip()
    except (OSError, subprocess.SubprocessError):
        return rid, None, None
    return rid, (upstreams, gone), heads


def _batch_repo_branch_info(rows, heads_out=None):
    """Per-repo batched git config + for-each-ref for lookup_branch(), upstream_gone(), and HEAD SHAs during a scan."""
    repo_sample: dict[str, str] = {}
    for r in rows:
        rid, path = r.get("repo_id"), r.get("path") or ""
        if rid and path and rid not in repo_sample and os.path.isdir(path):
            repo_sample[rid] = path
    if not repo_sample:
        return {}
    items = list(repo_sample.items())
    if len(items) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(items))) as ex:
            results = list(ex.map(_read_repo_branch_info, items))
    else:
        results = [_read_repo_branch_info(items[0])]
    if heads_out is not None:
        for rid, _data, heads in results:
            if heads is not None:
                heads_out[rid] = heads
    return {rid: data for rid, data, _heads in results if data is not None}


def _local_head_sha(r):
    """Current local HEAD SHA for row r's branch (using batched for-each-ref when available), else ''."""
    path = r.get("path") or ""
    if not path or not os.path.isdir(path):
        return ""
    heads_cache = getattr(_SCAN_BRANCH_INFO, "heads_by_repo", None)
    br = r.get("branch") or ""
    if heads_cache and br and (heads := heads_cache.get(r.get("repo_id"))):
        if br in heads:
            return heads[br]
    if br:
        sha = ade_common.git(path, "rev-parse", "--verify", "-q", f"refs/heads/{br}")
        if sha:
            return sha
    return ade_common.git(path, "rev-parse", "--verify", "-q", "HEAD")


def has_own_remote_ref(path, branch, *, base_remote="origin"):
    """True when `branch` already exists on the user's push remote (`origin`, or `base_remote` when there is no
    `origin` remote): pushed under its own name, not a renamed alias for `branch.<local>.merge`."""
    if not (path and branch and os.path.isdir(path)):
        return False
    if ade_common.git(path, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}"):
        return True
    if base_remote and base_remote != "origin" and not ade_common.git(path, "remote", "get-url", "origin"):
        return bool(ade_common.git(path, "rev-parse", "--verify", "-q", f"refs/remotes/{base_remote}/{branch}"))
    return False


def upstream_gone(r):
    """The branch was pushed and its remote branch has since been deleted (as of the checkout's last `fetch --prune`,
    which cleanup.py runs). Merged or abandoned on the forge: either way the change is over."""
    if not os.path.isdir(r["path"]):
        return False
    cache = getattr(_SCAN_BRANCH_INFO, "by_repo", None)
    entry = cache.get(r.get("repo_id")) if cache else None
    if entry and r["branch"] in entry[1]:
        gone = entry[1][r["branch"]]
    else:
        p = subprocess.run(["git", "-C", r["path"], "for-each-ref", "--format=%(upstream:track)", f"refs/heads/{r['branch']}"],
                           capture_output=True, text=True)
        gone = p.stdout.strip() == "[gone]"
    return gone and not has_own_remote_ref(r["path"], r["branch"], base_remote=r.get("_base_remote") or "origin")


BASE_NAMES = frozenset(("main", "master", "develop", "development", "dev", "trunk", "staging", "next"))
# ponytail: long-lived branches known by name; ask the forge for its protected ones if a repo's own (release/1.x) gets confused


def resolve_upstream(path, branch, default_branch="", *, base_remote="origin", upstream=None):
    """Resolve `(lookup_branch, kind)` for a local branch (`kind` in `self`, `base`, `own_remote`, `local`, `upstream`, `none`).
    Keeps `branch` when `branch.<b>.merge` is empty, equals `branch`, names a base branch, already exists on the user's
    push remote, or tracks a local-only upstream (`branch.<b>.remote == "."`)."""
    if not branch:
        return branch, "none"
    if upstream is None:
        upstream = ade_common.git(path, "config", f"branch.{branch}.merge").removeprefix("refs/heads/")
    if not upstream:
        return branch, "none"
    if upstream == branch:
        return branch, "self"
    base = default_branch or (_repo_default_branch(path) if os.path.isdir(path) else "")
    if upstream in (base, *BASE_NAMES):
        return branch, "base"
    if has_own_remote_ref(path, branch, base_remote=base_remote):
        return branch, "own_remote"
    if os.path.isdir(path) and ade_common.git(path, "config", f"branch.{branch}.remote") == ".":
        return branch, "local"
    return upstream, "upstream"


def lookup_branch(r):
    """(head branch to find r's MR/PR by, whether a finished one found by that name is trusted). The branch it pushes to
    (branch.<b>.merge) unless that's the default branch or another base (BASE_NAMES), a local-only upstream (remote='.'),
    or the branch already has its own remote ref (e.g. a stacked branch cut from origin/<parent> and pushed without -u):
    a worktree made from origin/main or a local branch tracks that base, so its own name, untrusted (holds_tip checks the
    commits). No upstream, or not local: its own name, trusted as always."""
    if not os.path.isdir(r.get("path") or ""):
        return r["branch"], True
    cache = getattr(_SCAN_BRANCH_INFO, "by_repo", None)
    upstream = entry[0].get(r["branch"], "") if (cache and (entry := cache.get(r.get("repo_id")))) else None
    lookup, kind = resolve_upstream(
        r["path"], r["branch"], r.get("_base_branch") or "",
        base_remote=r.get("_base_remote") or "origin", upstream=upstream,
    )
    return lookup, kind not in ("base", "local")


def born_after(path, branch, ended):
    """This checkout made `branch` after `ended` (ISO time, or unix ms), when an MR/PR found only by its name was merged or
    closed: a reused name or a stacked branch cut from a merged parent, not that change's branch. Never for one that pushes
    to its own remote branch (a merged PR checked out later), nor when the time or the reflog entry that made the branch
    isn't known."""
    pushes_to = ade_common.git(path, "config", f"branch.{branch}.merge").removeprefix("refs/heads/")
    if not ended or pushes_to == branch:
        return False
    try:
        at = ended / 1000 if isinstance(ended, int | float) else datetime.datetime.fromisoformat(ended).timestamp()
    except ValueError:
        return False
    for ln in (ade_common.git(path, "reflog", "--date=unix", "--format=%gd%x09%gs", f"refs/heads/{branch}") or "").splitlines():
        when, _, gs = ln.partition("\t")
        if gs.startswith(("branch: Created", "branch: Reset")):  # newest first: when it was last (re)made
            return int(when.rpartition("{")[2].rstrip("}")) > at
    return False


def strangers_fork(mr):
    """Someone else's MR/PR from their fork: a branch name it shares with a workspace proves nothing."""
    src = mr.get("source_project_id")
    fork = mr.get("isCrossRepository") or mr.get("fork") or src and src != mr.get("target_project_id")
    who = mr.get("author") or {}
    return bool(fork) and (who.get("login") or who.get("username")) != _me()


def _git_is_ancestor(path, a, b):
    return subprocess.run(bins.argv(["git", "-C", path, "merge-base", "--is-ancestor", a, b]),
                          capture_output=True, timeout=30).returncode == 0


def _mr_pushed_heads(r, mr):
    """Commit SHAs previously pushed to `mr` on the forge (GitLab versions or GitHub PR commits)."""
    if r["forge"] == "gitlab":
        return [v.get("head_commit_sha") for v in gl(f"projects/{pid(r['project'])}/merge_requests/{mr['iid']}/versions?per_page=100")]
    return [c["sha"] for page in gh("api", *_gh_host_flags(r["project"]), "--paginate", "--slurp",
                                    f"repos/{r['project']}/pulls/{mr['iid']}/commits?per_page=100")
            for c in page]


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
    base_rem = r.get("_base_remote") or (ade_common.base_remote_name(path) if os.path.isdir(path) else "origin")
    rems = tuple(dict.fromkeys((base_rem, "origin")))
    default = next((ref for b in (r.get("_base_branch"), _repo_default_branch(path), "main", "master") if b
                    for rem in rems if ade_common.git(path, "rev-parse", "--verify", "-q", ref := f"refs/remotes/{rem}/{b}")), None)
    anc = lambda a, b: _git_is_ancestor(path, a, b)
    off_default = lambda a, b: bool(default) and anc(a, b) and not anc(a, default)
    was_at = lambda h: h in _own_reflog(path, r["branch"])
    sha = mr.get("sha")
    if not tip or sha and (tip == sha or off_default(tip, sha) or off_default(sha, tip) or
                           bool(default) and anc(sha, tip) and was_at(sha)):
        return bool(tip)
    return any(h and (tip == h or off_default(tip, h) or bool(default) and anc(h, tip) and was_at(h))
               for h in _mr_pushed_heads(r, mr))


def _direct_commit(gs):
    """A reflog subject for a commit directly authored on this branch (excludes bare `rebase (finish)`, which a
    0-commit stacked branch records when rebasing onto main or an updated parent)."""
    return (gs.startswith(("commit", "revert:", "am:"))
            or gs.startswith("cherry-pick:") and gs != "cherry-pick: fast-forward"
            or gs.startswith(("merge ", "pull")) and "Merge made" in gs)


def _made_commit(gs):
    """A reflog subject for a commit this branch made: a commit (amend, merge, initial), revert, am, cherry-pick, a rebase
    or `pull --rebase` that finished, or a merge or pull that made a merge commit. Never a fast-forward, fetch, push,
    update-ref, reset or rename: those move it to a commit made elsewhere (main's head, for a reused name)."""
    return _direct_commit(gs) or gs.startswith(("rebase", "pull")) and "(finish)" in gs


def upstream_reflog_info(path, branch, upstream, base=""):
    """For an MR found only via a different upstream branch name (`branch.<local>.merge`), inspect `branch`'s reflog
    since its latest creation or reset and return `(allowed, stacked_cut)`:
    - `allowed`: True only when post-reset reflog entries prove ownership (explicit rename from `refs/heads/<upstream>`
      or a directly authored commit on `branch`). Missing/empty reflogs and bare rebases fail closed.
    - `stacked_cut`: True unless proven renamed from `upstream` or created directly from a base branch without a reset."""
    if not (path and os.path.exists(path)):  # synthetic/non-existent paths in mocked tests; real dirs fail closed below
        return True, False
    out = ade_common.git(path, "reflog", "--format=%H%x09%gs", f"refs/heads/{branch}")
    if not out:
        return False, True
    want_rename = f"Branch: renamed refs/heads/{upstream} to refs/heads/{branch}"
    base_names = {b for b in (base, *BASE_NAMES) if b}
    renamed = committed = created_from_base = False
    for ln in out.splitlines():
        h, _, gs = ln.partition("\t")
        if gs == want_rename:
            renamed = True
        elif h and _direct_commit(gs):
            committed = True
        elif gs.startswith(("branch: Reset", "reset:")):
            break
        elif gs.startswith("branch: Created"):
            if gs.startswith("branch: Created from "):
                src = gs.removeprefix("branch: Created from ").strip()
                src_branch = src.removeprefix("refs/heads/")
                if src.startswith("refs/remotes/"):
                    src_branch = src.removeprefix("refs/remotes/").partition("/")[2]
                elif "/" in src and src.partition("/")[0] in set((ade_common.git(path, "remote") or "origin").splitlines()):
                    src_branch = src.partition("/")[2]
                created_from_base = src_branch != upstream and src_branch in base_names
            break
    stacked_cut = not (renamed or created_from_base)
    return renamed or committed, stacked_cut


def _upstream_mr_matches_tip(r, mr, stacked_cut):
    """Check that a finished MR found only via a different upstream branch name isn't a stacked parent's PR."""
    path, branch = r["path"], r["branch"]
    sha = mr.get("sha")
    tip = ade_common.git(path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    if not (sha and tip):
        return not stacked_cut
    if stacked_cut:
        if tip == sha or _git_is_ancestor(path, tip, sha):
            return True
        heads = [h for h in _mr_pushed_heads(r, mr) if h]
        return tip in heads or any(_git_is_ancestor(path, tip, h) for h in heads)
    return not (tip != sha and _git_is_ancestor(path, sha, tip) and sha not in _own_reflog(path, branch))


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
    agent_name = ws["agent"].get("type") or terms[0].get("agentIdentity") or ""
    live = {"live_shells": bool(ws["agent"].get("shells"))} if pane and ws["agent"].get("shells_checked") else {}  # pane: terms holds only its terminal
    seen = ade_common.agent_state(lines, agent_name, **live)
    shown = ade_common._trim_tail(lines)  # use the same view of the composer as the state classifier
    seen["spinner"] = ade_common.spinner_above(shown)  # agy's under a wrapped tray row: only this and the model see it
    rows = [x.rstrip() for x in shown if (t := x.strip()) and t.lower() != "? for shortcuts"]  # indents kept: see below
    content = rows[:ade_common.footer_start(rows)]  # the input box (with borders intact), not the status line under it
    is_visible = lambda x: (t := x.strip()) == "┃" and agent_type == "opencode" or not re.fullmatch(r"[│┃|\s─━═\-–—╭╮╰╯]+", t)
    visible = [x for x in content if is_visible(x)]
    if seen["state"] in ("finished", "waiting_for_user") and visible:
        prompt = visible[-1].strip()
        inner = ade_common.BOX_RE.sub("", prompt).strip() if ade_common.BOX_RE.search(prompt) else prompt
        last_vis = max(i for i, x in enumerate(content) if is_visible(x))
        spans = ade_common.empty_prompt_spans(content)
        wrapped = spans[-1] if spans and spans[-1][1] == last_vis and spans[-1][0] < spans[-1][1] else None
        idle_prompt = not ade_common.spinner_above(shown) and (
            (wrapped is not None and not content[wrapped[0]].startswith("  ") and not ade_common.draft(shown))
            or (not visible[-1][:1].isspace() and (  # running; a draft's indented "  > " line; a picker's row: none of them is an empty box
                (prompt == "┃" and agent_type == "opencode") or
                (inner[:1] in "❯›>" and not ade_common.OPTION_RE.match(inner) and not ade_common.draft(shown)))))
        if (seen["state"] == "waiting_for_user" and seen.get("provider") != "local" and not seen.get("ask") and idle_prompt
                and (prompt in ("❯", "›") or inner[:1] in "❯›" and ade_common.PLACEHOLDER_RE.match(inner[1:].strip()))
                and _completed_handoff(ws, visible)):
            seen["state"] = "finished"
        seen["idle_prompt"] = bool(idle_prompt)
        if agent_type == "codex" and idle_prompt and not seen.get("ask"):
            # the ADE keeps no transcript for Codex: the reply it ended its turn on is its last message on screen
            seen["reply"] = "\n".join(x.strip().removeprefix("• ") for x in _final_message(ws["agent"], visible)).strip()
        prev_row = next((x for x in reversed(content[:wrapped[0]]) if is_visible(x)), "") if wrapped else (visible[-2] if len(visible) >= 2 else "")
        if prev_row:
            seen["idle_complete"] = bool(idle_prompt and COMPLETE_RE.match(prev_row.strip()))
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


def _clip_words(text, limit):
    """Trim prose from the end on a word boundary so short action lines never cut mid-word or leave a dangling list number."""
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    cut = s[:limit - 1].rsplit(" ", 1)[0]
    base = (cut if len(cut) >= limit // 2 else s[:limit - 1]).rstrip()
    m = re.search(r"[ \t]+(\d+)([.)])\Z", base)
    if m:
        n, sep, idx = int(m.group(1)), m.group(2), m.start()
        is_list = (
            bool(re.search(rf"\s2\{sep}\s", s[idx:idx + 1000]))
            if n == 1
            else n > 1 and bool(re.search(rf"(?:^|[\s(\[])(?:{n - 1})\{sep}\s", base[max(0, idx - 1000):idx]))
        )
        if is_list:
            base = base[:idx]
    clean = base.rstrip(" ,;:")
    return (clean or s[:limit - 1].rstrip(" ,;:")) + "…"


_ASK_ABBREV_RE = re.compile(
    r"(?:^|[\s(,])(?:(?:[A-Za-z]\.){2,}|[A-Za-z]\.|(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec|"
    r"Inc|Ltd|Corp|Co|St|Ave|Dr|Mr|Mrs|Ms|Jr|Sr|Prof|Rev|No|Fig|Eq|Vol|Ref|Sec|Ch|Pt|Est|Approx|Incl|Etc|Vs|Cf|Al)\.)\Z",
    re.I,
)
_ASK_LIST_LINE_RE = re.compile(r"(?:^|\n)[ \t]*\d+\.\Z")
_ASK_LIST_INLINE_RE = re.compile(r"[ \t(\[](\d+)\.\Z")
_ASK_LIST_NEXT_RE = re.compile(r"\d+[.)]\s")
_MASK_ASK_RE = re.compile(
    r"```[\s\S]*?```|`[^`\n]*`|https?://\S+|\"[^\"\n]*\"|“[^“”\n]*”|‘[^‘’\n]*’|(?<![A-Za-z0-9])'[^'\n]*'(?![A-Za-z0-9])",
    re.I,
)


def _is_list_marker_at(masked, idx, tail_slice):
    """True when the period at idx ends a numbered list marker (line-start, or inline with a sequential neighbor)."""
    if _ASK_LIST_LINE_RE.search(tail_slice):
        return True
    m = _ASK_LIST_INLINE_RE.search(tail_slice)
    if not m:
        return False
    n = int(m.group(1))
    if n == 1:
        return bool(re.search(r"\s2\.\s", masked[idx + 1:idx + 1001]))
    if n > 1:
        return bool(re.search(rf"(?:^|[\s(\[])(?:{n - 1})\.\s", masked[max(0, idx - 1000):idx]))
    return False


def _split_ask_sentences(s):
    """Split a long paragraph into sentences without breaking inside code, URLs, quotes, initialisms, dates, list numbers, or abbreviations."""
    masked = _MASK_ASK_RE.sub(lambda m: "X" * len(m.group(0)), s)
    sents, start = [], 0
    for m in re.finditer(r"([.!?？])(\s+)", masked):
        idx, punct = m.start(), m.group(1)
        nxt = masked[m.end():m.end() + 1]
        lo = max(start, idx - 24)
        tail_slice = ("X" if lo > start else "") + masked[lo:idx + 1]
        starts_sent = (bool(nxt) and ("A" <= nxt <= "Z" or nxt in "\"'“‘([")) or bool(_ASK_LIST_NEXT_RE.match(masked[m.end():m.end() + 6]))
        if punct == "." and (
            (idx > 0 and masked[idx - 1] == ".")
            or _ASK_ABBREV_RE.search(tail_slice)
            or _is_list_marker_at(masked, idx, tail_slice)
            or not starts_sent
        ):
            continue
        part = s[start:idx + 1].strip()
        if part:
            sents.append(part)
        start = m.end()
    tail = s[start:].strip()
    if tail:
        sents.append(tail)
    return sents


def _closing_question(text, limit):
    """One-line summary for waiting actions: keep the whole paragraph within limit, else the closing request/question without mid-sentence cuts."""
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    sents = _split_ask_sentences(s)
    if sents and (LEAD_ASKS_RE.search(sents[-1]) or DIRECTIVE_RE.search(sents[-1])):
        return _clip_words(sents[-1], limit)
    last_q = next((x for x in reversed(sents) if x.endswith(("?", "？"))), "")
    return _clip_words(last_q or s, limit)


def waiting_action(ag, where=""):
    """The "waiting on you" action for an agent stopped on a prompt, naming what it asks when that's known."""
    is_trust = isinstance(ag, dict) and isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "trust"
    lead = f"agent is waiting on a trust prompt{where}" if is_trust else f"agent is waiting on you{where}"
    what = prompt_text(ag)
    return f"{lead}: {_closing_question(what, 300)}" if what else lead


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
        cur.pop(ws_id, None) if text is None else cur.update({ws_id: {"q": text, "ts": ts, **({"by": born} if born else {})}})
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
    if rec.get("q") == text:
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


_LIST_PARA_RE = re.compile(r"^(?:\d+[.)]|[-*•])\s")


def ask_para(said):
    """The paragraph of a reply that asks, not a sign-off after it (else its last); kept whole so its opening isn't cut."""
    paras = [x.strip() for x in re.split(r"\r?\n[ \t]*\r?\n", str(said or "")) if x.strip()]
    if not paras:
        return ""
    li = len(paras) - 1
    if (li >= 2 and not _LIST_PARA_RE.match(paras[li]) and not REPLY_ASKS_RE.search(paras[li])
            and len(paras[li]) <= 160 and _LIST_PARA_RE.match(paras[li - 1])):
        li -= 1
    if li >= 1 and _LIST_PARA_RE.match(paras[li]):
        while li >= 0 and _LIST_PARA_RE.match(paras[li]):
            li -= 1
        if li >= 0 and REPLY_ASKS_RE.search(paras[li]):
            return paras[li]
    return next((x for x in reversed(paras) if REPLY_ASKS_RE.search(x)), paras[-1])


def reply_asking(ag, q):
    """An agent that stopped on a reply asking q waits as a prompt would: its ask, tied to that reply (said_h) so the
    dashboard holds it until the agent says more."""
    t = ade_common.clean_prompt_str(q)
    said = str(ag.get("said") or "")
    if said and len(said) >= len(str(ag.get("last") or "")):
        ag["last"] = said
        ag.pop("last_truncated", None)
    ag.update(state="waiting", asking={"agent": ag.get("type") or "claude", "kind": "reply", "text": t,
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
        ag.update(state="done", said=seen["reply"], last=seen["reply"])
        ag.pop("last_truncated", None)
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
        return {k: v for k, v in json.loads((STATE / "goal_backfill.json").read_text()).items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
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


FORGE_ANSWERED = frozenset({"not_found", "conflict", "rejected", "sso"})  # failures only a reachable forge returns
# Carried forward as a blip; "missing" (glab/gh not on PATH) too: the repo's facts didn't change, this machine did.
RETRYABLE_FORGE_CLASSES = frozenset({"rate_limit", "transient", "timeout", "network", "busy", "missing"})
# A whole forge failing this way is down, not one repo gone; "busy" (every local forge slot taken) is this machine's queue.
FORGE_OUTAGE_CLASSES = (RETRYABLE_FORGE_CLASSES - {"busy"}) | {"auth"}
# Failures a repo's row rides out (carried, quiet) for stale_forge_max_secs when its forge isn't down: the blips, and an
# auth failure on some repos only (a token renewed partway through a scan). The rest (404, rejected) are lasting at once.
STALE_CLOCK_CLASSES = RETRYABLE_FORGE_CLASSES | {"auth", "disk_full", "ssh_mux", "other"}  # other: a forge reply nothing recognises (a proxy page)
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


def _outage_hosts(forge, fpairs, failed, cls):
    """Sorted unique normalized hostnames for projects on `forge` failing with `cls`."""
    default_host = "gitlab.com" if forge == "gitlab" else "github.com"
    return sorted({
        _forge.clean_host(gitlab_host(proj) if forge == "gitlab" else forge_host(proj)) or default_host
        for _, proj in fpairs if failed.get((forge, proj)) == cls
    })


def _stored_host_list(rec, field="outage_hosts"):
    """Normalized host list stored under `field` on an outage decision record, or None when absent/invalid."""
    raw = rec.get(field)
    if not isinstance(raw, list):
        return None
    norm = sorted({h for item in raw if (h := _forge.clean_host(item))})
    return norm or None


_OUTAGE_RESCAN_OPT = "Fixed it — rescan"
_OUTAGE_IGNORE_OPT = "Ignore for now"


def _user_ignored_outage(dmod, rec):
    """Whether the user dismissed or explicitly ignored an outage decision (not 'Fixed it — rescan', superseded, or resolved)."""
    if dmod.is_open(rec):
        return False
    ans = rec.get("answer")
    if ans is not None:
        return " ".join(str(ans).lower().split()) == _OUTAGE_IGNORE_OPT.lower()
    closed = str(rec.get("closed") or "")
    return bool(closed) and closed != "superseded" and not closed.startswith("resolved:")


def _ignored_auth_hosts(dmod, rec):
    """Sorted auth hostnames ignored so far during the current continuous outage."""
    ignored = set(_stored_host_list(rec, "outage_ignored") or ())
    if rec.get("outage_class") == "auth" and _user_ignored_outage(dmod, rec):
        ignored.update(_stored_host_list(rec, "outage_hosts") or ())
    return sorted(ignored)


def _outage_question(label, why, cls, tool, hosts):
    """Question sentence for a forge outage ping covering `hosts`."""
    host = hosts[0] if len(hosts) == 1 else None
    fix = _forge.auth_fix(tool, hosts=hosts) if cls == "auth" else _class_fix(cls, tool, host) or "check your connection, then ↻"
    return f"{label} {why}: {fix}."


def _sync_open_auth_outage(dmod, last, hosts, question_for):
    """(how, ask_hosts, ignored) for an active outage whose current class is `auth`."""
    was = last.get("outage_class")
    ignored = _ignored_auth_hosts(dmod, last)
    was_hosts = _stored_host_list(last, "outage_hosts")
    if was == "auth" and _user_ignored_outage(dmod, last) and was_hosts is None:
        return None, [], ignored  # legacy closed auth record (no outage_hosts): respect its dismissal
    ask_hosts = [h for h in hosts if h not in ignored]
    if not ask_hosts:
        return ("resolve" if dmod.is_open(last) else None), [], ignored
    if was != "auth" or not dmod.is_open(last):
        return "ask", ask_hosts, ignored
    if was_hosts is not None:
        return ("ask" if was_hosts != ask_hosts else None), ask_hosts, ignored
    if question_for and last.get("question") == question_for(ask_hosts):
        with dmod.book() as live:
            for r in reversed(live):
                if r.get("id") == last.get("id") and dmod.is_open(r):
                    r["outage_hosts"] = ask_hosts
                    break
        return None, ask_hosts, ignored
    return "ask", ask_hosts, ignored


def _sync_open_outage(key, cls, open_pings, hosts=(), question_for=None, recs=None):
    """(how, ask_hosts, ignored) for a down forge: how is "ask", "quiet" (open expired-login question downgraded
    without a banner), "resolve" (close open card while keeping key in pinged.json), or None (what was asked stands)."""
    if key not in open_pings:
        return "ask", list(hosts), []
    with contextlib.suppress(Exception):
        dmod = _mod("decisions")
        live_recs = dmod.load() if recs is None else recs
        last = next((r for r in reversed(live_recs) if r.get("key") == key), None)
        if last is None:
            return None, [], []
        if cls == "auth":
            return _sync_open_auth_outage(dmod, last, list(hosts), question_for)
        was = last.get("outage_class")
        ignored = _ignored_auth_hosts(dmod, last)
        if was == "auth":  # a new record, not new words on this one: an answer names its question by its words
            return ("quiet" if dmod.is_open(last) else None), list(hosts), ignored
        if was != cls and dmod.is_open(last):
            with dmod.book() as live:
                for r in reversed(live):
                    if r.get("id") == last.get("id") and dmod.is_open(r):
                        r["outage_class"] = cls
                        break
    return None, [], []


def _outage_rec_sig(rec):
    """Outage-relevant fields of a decision record whose change invalidates an uncommitted refresh."""
    if rec is None:
        return None
    return (
        rec.get("id"),
        rec.get("answer"),
        rec.get("closed"),
        rec.get("outage_class"),
        rec.get("outage_hosts"),
        rec.get("outage_ignored"),
    )


def _sync_one_forge_outage(forge, fpairs, failed):
    """Sync `@<forge>-down` for one forge, retrying if an inbox answer or dismissal lands before replacement."""
    tool = FORGE_TOOL_OF.get(forge, "")
    label = SCAN_TOOLS.get(tool, forge.capitalize())
    key = f"@{forge}-down"
    classes = [failed[p] for p in fpairs if p in failed]
    answered = len(classes) < len(fpairs) or any(c in FORGE_ANSWERED for c in classes)  # a listing or a 4xx got through
    if not forge_down(classes, len(fpairs)):
        if key in pinged() and answered:  # busy slots, a missing glab or a local crash alone prove nothing
            with contextlib.suppress(Exception):
                resolve(key, f"{label} is responding again")
        return
    cls = _outage_class(classes)
    hosts = _outage_hosts(forge, fpairs, failed, cls)
    why = SCAN_WHY.get(cls, "unreachable")
    qfor = functools.partial(_outage_question, label, why, cls, tool)
    for _ in range(3):
        open_pings = pinged()
        recs = None
        with contextlib.suppress(Exception):
            recs = _mod("decisions").load()
        last = next((r for r in reversed(recs) if r.get("key") == key), None) if recs is not None else None
        how, ask_hosts, ignored = _sync_open_outage(key, cls, open_pings, hosts=hosts, question_for=qfor, recs=recs)
        if how == "resolve":
            with contextlib.suppress(Exception):
                resolve(key, f"{label} auth outage narrowed to ignored servers", only=last, keep_pinged=True)
            return
        if not how:
            return
        text = f"{qfor(ask_hosts)}\nOptions: {_OUTAGE_RESCAN_OPT} | {_OUTAGE_IGNORE_OPT}"
        meta = ({"outage_class": cls}
                | ({"outage_hosts": ask_hosts} if cls == "auth" else {})
                | ({"outage_ignored": ignored} if ignored else {}))
        expected = _outage_rec_sig(last)
        guard = (None if recs is None else
                 lambda live, k=key, exp=expected: _outage_rec_sig(
                     next((r for r in reversed(live) if r.get("key") == k), None),
                 ) == exp)
        res = None
        with contextlib.suppress(Exception):
            res = ping(text, key=key, kind="forge-outage", ask=True, dedupe=False, meta=meta, quiet=how == "quiet", guard=guard)
        if not (isinstance(res, dict) and res.get("stale")):
            return


def _sync_forge_outage_pings(pairs, failed):
    """Send one keyed ping (@gitlab-down / @github-down) when every project on a forge fails to list in a full scan,
    and resolve it on the first full scan where that forge responds again. Uses ask=True, dedupe=False + pinged() check
    so a second outage within 24h after recovery is never muted by situation dedupe."""
    by_forge: dict = {}
    for forge, proj in pairs:
        by_forge.setdefault(forge, []).append((forge, proj))
    for forge, fpairs in sorted(by_forge.items()):
        _sync_one_forge_outage(forge, fpairs, failed)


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


def _list_one_project(pair, own=None):
    forge, proj = pair
    open_by_branch: dict = {}
    closes: dict = {}
    listed: dict = {}
    try:
        if forge == "github":
            prs, full = gh_open_prs_with(proj, own) if own else (None, None)
            for pr in gh_open_prs(proj) if prs is None else prs:
                if not strangers_fork(pr):
                    open_by_branch[(proj, pr["headRefName"])] = pr["number"]
                listed[(proj, pr["number"])] = pr
                for i in pr.get("closingIssuesReferences") or []:
                    closes.setdefault((proj, i["number"]), pr["number"])
            if full and (row := listed.get((proj, own))) and (row["updatedAt"], row["headRefOid"]) == (full["updated_at"], full["sha"]):
                row["_full"] = full  # cached_mr_details() takes it from here
        else:
            for m in gl_all(f"projects/{pid(proj)}/merge_requests?state=opened"):
                if not strangers_fork(m):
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


def list_projects(pairs, notify=False, strict=False, own=None):
    """One open-MR/PR listing per (forge, project), plus each one's release milestone. A project whose listing fails is
    recorded in `failed` ({(forge, project): class}), not fatal: the scan keeps going and that project's rows keep their last
    good state, flagged `_stale_forge` (or, for a lasting failure, an error row). When every listing fails it raises if the
    forge looks down (an outage class: auth, network, 429, 5xx, timeout, missing tool) or when `strict` (a one-workspace
    scan, e.g. the push gate's); a full scan where every repo 404s shows per-row errors instead.
    own: the PR a one-workspace scan expects to need, read with GitHub's listing (gh_open_prs_with)."""
    ordered = sorted(pairs)
    use_pool = len(ordered) > 1
    if use_pool:
        results = _ctx_pool_map(_list_one_project, ordered, max_workers=min(8, len(ordered)))
    else:
        results = [_list_one_project(p, own) for p in ordered]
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
        pair, err = next((k, e) for k, e in errors.items() if cls is None or failed[k] == cls)
        if cls == "auth":
            forge = pair[0]
            hosts = _outage_hosts(forge, [p for p in pairs if p[0] == forge], failed, cls)
            if len(hosts) > 1:
                with contextlib.suppress(AttributeError, TypeError):
                    err._gl_hosts = hosts
        raise err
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
        if cls == "sso" and not reason:
            host = _forge.clean_host(forge_host(r["project"])) or "github.com"
            org = r["project"].split("/")[0]
            action = f"{org} wants its single sign-on: open {host}/orgs/{org}/sso, then run {_forge.auth_login_cmd('gh', host)}"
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
        raise WorkspaceNotFound(f"no tracked workspace matches {t!r} (not scanned: main checkouts, detached HEADs, untracked repos, and a worktree with no GitHub or GitLab remote and no goal)")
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


# The types last.json's readers count on, by row section ("" is the row itself); an absent or null field is fine.
_ROW_TYPES: dict[str, dict[str, Any]] = {
    "": dict.fromkeys(("name", "path", "branch", "project", "forge", "goal", "comment", "card", "_stale_class"), str)
        | dict.fromkeys(("mr", "agent", "next", "life", "_base_next", "_revisit"), dict)
        | dict.fromkeys(("_stale_since", "_stale_seen"), (int, float)) | {"overlaps": list},
    "next": dict.fromkeys(("step", "owner", "action", "phase"), str),
    "mr": dict.fromkeys(("ref", "state", "sha", "title"), str) | {"iid": (int, str), "blocked_by": list, "cascade": dict},
    "agent": {"state": str},
}
_SCAN_TYPES: dict[str, Any] = {"rows": list, "row_patches": list, "dashboard_merges": list, "scan_id": str, "scan_clock_id": str,
               "scan_started_ns": int, "accepted_scan_started_ns": int, "dashboard_base_started_ns": int,
               "ts": (int, float), "gone": list}


def _typed(rec, types):
    return all(rec.get(k) is None or isinstance(rec[k], t) for k, t in types.items())


def _typed_facts(r):
    return isinstance(r, dict) and all(_typed((r.get(part) or {}) if part else r, types) for part, types in _ROW_TYPES.items())


def _typed_row(r):
    return _typed_facts(r) and isinstance(r.get("id"), str) and "\0" not in (r.get("path") or "")


def _unhide(r):
    """The row without a next.hidden that isn't true, false or null: an odd value hides no workspace."""
    n = r.get("next") if isinstance(r, dict) else None
    if not isinstance(n, dict) or n.get("hidden") is None or isinstance(n["hidden"], bool):
        return r
    return r | {"next": {k: v for k, v in n.items() if k != "hidden"}}


def _has_next(r):
    return (r.get("next") or {}).get("owner") in OWNERS


def _showable(r):
    """A saved row with everything a scan's output needs, so it can stand in for a fresh one."""
    import conflict_radar  # noqa: PLC0415
    try:
        seen = r | {"next": {k: v for k, v in r["next"].items() if k != "hidden"}}  # the report would skip a hidden row unread
        return _whole_row(r) and isinstance(r["next"].get("action"), str) and bool(_report.render_report({"rows": [seen]}, overlap_short_fn=conflict_radar.short))
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return False


def _damaged(saved, real):
    """Whether a saved row can't be shown where the `real` scan can show that workspace (or, not having it, any other)."""
    shows = {r["id"]: _showable(r) for r in real}
    return any(not _showable(r) and shows.get(r["id"], not shows or any(shows.values())) for r in saved)


def _saved_scan():
    """-> (last.json without the fields and rows of a shape its readers can't use, whether every row was fine). A caller
    that would keep or show it as every workspace checks the second. ({}, False) when it can't be read."""
    try:
        raw = json.loads((STATE / "last.json").read_text())
    except (OSError, ValueError):
        return {}, False
    if not isinstance(raw, dict):
        return {}, False
    good = {k: v for k, v in raw.items() if k not in _SCAN_TYPES or isinstance(v, _SCAN_TYPES[k])}
    by_id: dict[str, Any] = {}
    for r in map(_unhide, good.get("rows") or []):
        if _typed_row(r) and (r["id"] not in by_id or _showable(r) and not _showable(by_id[r["id"]])):
            by_id[r["id"]] = r  # a second row with the same id may stand where another workspace's was: one stays, the file isn't whole
    good["rows"] = list(by_id.values())
    if not 0 <= good.get("ts", 0) < 1e11:  # a time no clock can show
        del good["ts"]
    if "gone" in good:
        good["gone"] = [n for n in good["gone"] if isinstance(n, str)]
    if "row_patches" in good:
        good["row_patches"] = [p | {"row": _unhide(p.get("row"))} for p in good["row_patches"]
                               if isinstance(p, dict) and _typed_row(p.get("row")) and p.get("id") == p["row"]["id"]]
    if "dashboard_merges" in good:
        good["dashboard_merges"] = [p | {"row": _unhide(p.get("row"))} for p in good["dashboard_merges"] if isinstance(p, dict) and "iid" in p
                                    and (p.get("request") or "sha" in p) and _typed_facts(p.get("row"))
                                    and ("next" not in p["row"] or _has_next(p["row"]))]
    return good, good["rows"] == raw.get("rows")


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
        prev, whole = _saved_scan()
        if not prev.get("scan_id"):
            return prev or None

        def _gone(r):
            rp = os.path.realpath(r["path"]) if r.get("path") else ""
            return rp == real or r.get("id") == t or r.get("name") == t

        matched = [r for r in prev["rows"] if _gone(r)]
        if len(matched) != 1:
            return prev
        gone_id = matched[0].get("id")
        kept = [r for r in prev["rows"] if r["id"] != gone_id]
        kept_ids = {r["id"] for r in kept}
        patches = [pt for pt in prev.get("row_patches") or [] if pt["id"] in kept_ids]
        updated = prev | {"rows": kept, "row_patches": patches}
        if whole:  # else the file stays as it is, so the next scan sees it's damaged and reads every workspace again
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
        prev, whole = _saved_scan()
        if not (whole and prev.get("scan_id") and all(map(_has_next, prev["rows"]))) or _damaged(prev["rows"], new_rows):  # none, or a damaged one: a full scan replaces it
            return False
        newer = _newer_patch_rows(new_rows, prev, started_ns, clock_id)
        if not newer:
            return True
        ids = {r["id"] for r in newer}
        scan_id = prev["scan_id"]
        fresh = [r | {"_scan_id": scan_id} for r in newer]
        rows = [r for r in prev["rows"] if r["id"] not in ids] + fresh
        rows.sort(key=_row_sort_key)
        patches = [pt for pt in prev.get("row_patches") or [] if pt["id"] not in ids]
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
            clock != "unknown" and isinstance(pt.get("started_ns"), int) and pt["started_ns"] > started and _showable(pt["row"])]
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
    except (OSError, ValueError):
        return None
    last, whole = _saved_scan()
    if not isinstance(done, dict) or not whole or last.get("scan_id") != done.get("scan_id"):
        return None
    odd = done.get("odd", ())  # the rows that scan itself couldn't show: any other is damaged since
    if odd is not None and any(not _showable(r) and not (isinstance(odd, list) and r["id"] in odd) for r in last["rows"]):
        return None
    finished = float(done.get("finished") or 0)
    fresh = float(CONFIG.get("scan_fresh_secs", 0) or 0)
    try:
        reuse_after = float(os.environ.get("GREENLIGHT_SCAN_REUSE_AFTER") or 0)
    except ValueError:
        reuse_after = 0.0
    same_clock = bool(clock and clock != "unknown" and done.get("clock") == clock and
                      isinstance(done.get("finished_ns"), int) and asked_ns is not None)
    finished_after_ask = (done["finished_ns"] >= asked_ns) if same_clock else (finished >= asked)
    if ((waited and finished_after_ask)
            or (fresh > 0 and time.time() - finished <= fresh)
            or (reuse_after > 0 and finished >= reuse_after)):
        return last
    return None


def _mark_scan_done(res):
    with contextlib.suppress(OSError, KeyError, TypeError):
        tmp = _scan_done_file().with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps({"scan_id": res["scan_id"], "finished": time.time(),
                                   "odd": [r["id"] for r in res["rows"] if not _showable(r)] if "rows" in res else None,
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
    import ade_basement  # noqa: PLC0415
    target = os.path.expanduser(str(only).strip()) if only is not None else ""
    scoped = (target == "." or os.sep in target) and os.path.exists(os.path.join(target, ".git"))
    if scoped:
        wts, term_list = ade_basement.scan_worktrees(os.path.realpath(target))
    else:
        listing = orca("worktree", "ps", "--limit", "10000", "--with-terminals")
        wts = listing["worktrees"]
        if isinstance(listing.get("terminals"), list):
            term_list = listing["terminals"]
        else:
            term_list = ade_basement.terminals(paths=[w["path"] for w in wts if w.get("path")])
    if all("id" in w and "projectId" in w for w in wts):
        full = {w["id"]: w for w in wts}
    else:
        full = {w["id"]: w for w in orca("worktree", "list", "--limit", "10000")["worktrees"]}
    terminals: dict = {}
    for t in term_list:
        terminals.setdefault(t["worktreeId"], []).append(t)
    projects = {w["repoId"]: fp for w in full.values() if (fp := forge_project(w.get("projectId")))}
    # If an ADE (e.g. legacy Orca) reported origin's projectId for a local fork with gh-resolved = base, upgrade it to the base repo.
    seen_rids: set[str] = set()
    for w in full.values():
        rid, wpath = w.get("repoId"), w.get("path")
        if not rid or rid in seen_rids or not (wpath and os.path.isdir(wpath)):
            continue
        seen_rids.add(rid)
        if (fo := ade_common.fork_origin(wpath)) and (fg := forge_for_host(fo[0])) == "github":
            cur = projects.get(rid)
            if cur is None or (cur[0] == fg and cur[1].lower() == fo[1].lower()):
                projects[rid] = (fg, fo[3])
    seed_mains(projects)
    return wts, projects, terminals


def workspace_row(w, branch, forge, project, backfills):
    """One worktree's row before any forge call: its goal (with any backfill), agent and identity. -> (row, superseded)."""
    ag = primary_agent(w.get("agents"))
    raw_l = ag.get("lastAssistantMessage") or ag.get("said") or ""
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
                  **({"sid": sid} if (sid := ade_common.own_session(ag, w.get("agents") or [])) else {}),
                  **({"state_since": ag["stateStartedAt"]} if isinstance(ag.get("stateStartedAt"), int) else {}),
                  **({"created": ag["createdAt"]} if isinstance(ag.get("createdAt"), int) else {}),  # its session's start (ms)
                  "last": raw_l if ag.get("state") == "waiting" else raw_l[-400:],
                  **({"last_truncated": True} if ag.get("state") != "waiting" and len(raw_l) > 400 else {}),
                  **({"said": ag["said"]} if ag.get("said") else {}),  # the native engine's last reply, for reply_ask and full context
                  **({"asking": ag["asking"]} if isinstance(ag.get("asking"), dict) else {}),  # the prompt it's stopped on
                  **({"shells": True, "out_at": w.get("lastOutputAt")} if ag.get("shells") else {}),  # its turn ended on background
                  # shells still running; out_at: the worktree's last output as this scan saw it (dash.live_state's hold)
                  **({"shells_checked": True} if ag.get("shellsChecked") else {}),
                  "read_at": w.get("lastOutputAt"),  # what this scan read off the screen holds until the worktree prints again
                  "idle_h": w.get("lastOutputAt") and round((NOW_MS - w["lastOutputAt"]) / 3.6e6, 1)},
    }
    return row, superseded


def _stopped_rebase(w, members):
    """The rebase a branchless checkout is in the middle of. Full send's own workspaces only count on the branch they joined with."""
    import fullsend  # noqa: PLC0415
    path, wid = w.get("path"), w.get("worktreeId")
    found = fullsend.interrupted(path, wid, members)
    return found if found or fullsend.member(path, wid=wid, snapshot=members) else fullsend.rebasing(path)


def _scan_rows(wts, projects, backfills, save=False):
    """-> (rows, skipped, superseded_backfills) for every trackable worktree."""
    import workbench
    superseded_backfills = {}
    rows, skipped, bases = [], 0, base_branches(wts)
    import fullsend  # noqa: PLC0415
    members = fullsend.members()
    fork_by_repo: dict[str, tuple[str, str, str, str] | None] = {}
    for w in wts:
        rid, wpath = w.get("repoId"), w.get("path")
        if rid and rid not in fork_by_repo and wpath and os.path.isdir(wpath):
            fork_by_repo[rid] = ade_common.fork_origin(wpath)
    for w in wts:
        branch = (w.get("branch") or "").removeprefix("refs/heads/")
        rebase = None if branch or w.get("isMainWorktree") else _stopped_rebase(w, members)
        if rebase:
            branch = rebase["branch"]
        if w.get("isMainWorktree") or not branch or on_base({**w, "branch": branch}, bases):
            skipped += 1  # main checkouts, detached HEADs (cache trees), base-branch copies
            continue
        forge, project = projects.get(w["repoId"], ("", ""))
        fo = fork_by_repo.get(w["repoId"])
        hrepo, brem = (fo[1], fo[2]) if (fo and forge == "github" and fo[3].lower() == project.lower()) else ("", "")
        local = workbench.local_record(w, forge, save)
        if local:
            forge, project = "", w.get("repo") or _repo_config.repo_name(w["repoId"])
        elif not forge:
            skipped += 1
            continue
        row, superseded = workspace_row(w, branch, forge, project, backfills)
        if forge == "github":
            row["_head_repo"] = hrepo  # always set (including "") so _row_head_repo avoids re-reading .git/config
            if brem:
                row["_base_remote"] = brem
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
        **({"head_repo": mr["head_repo"]} if mr.get("head_repo") else {}),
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
        "can_approve": bool(mr.get("_can_approve", True)),
        "pipeline_url": (mr.get("head_pipeline") or {}).get("web_url"),
        "sha": mr.get("sha"), "reviewed_sha": mr.get("_reviewed_sha"),  # the review prompt's {sha} and {last_review_sha}
        "reviewed_base": mr.get("_reviewed_base"),  # and {last_review_base}: GitLab's only, a GitHub review carries none
        "todo_threads": [thread_line(d) for d in unresolved(mr) if awaiting_me(d)][:40],
        "failed_jobs": mr.get("_failed_jobs", [])[:40],  # the Resolve threads / Fix CI prompts' {threads} / {failed_jobs}
        **({"blocked_by": known} if (known := [[p, i] for p, i in mr.get("_blocked_by_refs") or () if p]) else {}),
        **({"cascade": dict(mr["_cascade"])} if mr.get("_cascade") else {}),
        "threads_total": sum(1 for d in mr.get("_discussions", []) if d["notes"] and d["notes"][0].get("resolvable")),
        "verify": verify_status(r["project"], mr["iid"], mr.get("sha"), r)}


_BRANCH_TRUNCATED = object()


def _row_head_repo(r):
    """'owner/repo' of origin when r is a GitHub fork checkout (gh-resolved = base on another remote), else ''."""
    if r.get("forge") != "github":
        return ""
    if "_head_repo" in r:
        return r["_head_repo"] or ""
    path = r.get("path") or ""
    if path and os.path.isdir(path) and (fo := ade_common.fork_origin(path)) and fo[3].lower() == (r.get("project") or "").lower():
        return fo[1]
    return ""


class RowScanner:
    """Finds each row's MR (listing first, then per-branch lookups) and evaluates its next step. Thread-safe per row."""

    def __init__(self, listing, cache, backfills, terminals, roster, save, prev_rows=None, prefetched=None):
        self.open_by_branch, self.closes, self.milestones, self.listed = listing
        self.open_by_fork: dict[tuple[str, str, str], int] = {}
        self.closes_by_fork: dict[tuple[str, str, int], int] = {}
        for (proj, _iid), pr in self.listed.items():
            if not isinstance(pr, dict) or pr.get("isCrossRepository") is not True:
                continue
            hr = _forge.gh_head_repo(pr).lower()
            if not hr or not pr.get("headRefName"):
                continue
            self.open_by_fork.setdefault((proj, hr, pr["headRefName"]), pr["number"])
            for i in pr.get("closingIssuesReferences") or []:
                self.closes_by_fork.setdefault((proj, hr, i["number"]), pr["number"])
        self.cache, self.backfills, self.terminals, self.roster, self.save = cache, backfills, terminals, roster, save
        self.prev_rows = prev_rows or {}
        self.prefetched = prefetched or {}
        self.looked_up = {}  # {(project, head_repo_lower, branch): PR number or None}: look_up_branches()
        self.prune_candidates = []
        self.stack_ctx = None  # stack_context(): this scan's stack graph, for cascade_of

    def _open_for(self, r, branch, head_repo=""):
        if head_repo:
            return self.open_by_fork.get((r["project"], head_repo.lower(), branch))
        return self.open_by_branch.get((r["project"], branch))

    def persist(self):
        """After keep() accepted this scan: only an accepted scan moves the stack graph on (a stale one never re-pins a cascade)."""
        if ctx := self.stack_ctx:
            stacks_mod = _mod("stacks")
            stacks_mod.update(lambda d: stacks_mod.observe(stacks_mod.apply(d, ctx["changes"]), ctx["listing"], ctx["scanned"]))

    def closing(self, r, issue):
        """The open MR/PR that closes issue N ("Merge MR for #N")."""
        if r["forge"] == "github":
            if head_repo := _row_head_repo(r):
                return self.closes_by_fork.get((r["project"], head_repo.lower(), issue))
            return self.closes.get((r["project"], issue))
        nf_key = f"gitlab:{r['project']}:issue#{issue}"
        if self.cache is not None and hasattr(self.cache, "is_not_found") and self.cache.is_not_found(nf_key):
            return None
        try:
            hits = [m for m in gl(f"projects/{pid(r['project'])}/issues/{issue}/closed_by") if m["state"] == "opened"]
        except RuntimeError as e:  # no such issue (or not visible): fall back to the branch
            if getattr(e, "_gl_class", None) == "not_found":
                if self.cache is not None and hasattr(self.cache, "put_not_found"):
                    self.cache.put_not_found(nf_key)
            return None
        if self.cache is not None and hasattr(self.cache, "clear_not_found"):
            self.cache.clear_not_found(nf_key)
        return hits[0]["iid"] if hits else None

    def look_up_branches(self, rows):
        """Ask GitHub/GitLab once per repo, not once per branch, for the PRs/MRs of branches by_branch() has no answer for."""
        want_gh: dict[tuple[str, str], set[str]] = {}
        want_gl: dict[str, set[str]] = {}
        for r in rows:
            if r["linked_mr"]:
                continue
            head_repo = _row_head_repo(r)
            branch = lookup_branch(r)[0]
            for b in dict.fromkeys((r["branch"], branch)):
                if not b or self._open_for(r, b, head_repo) is not None:
                    continue
                if self.cache.get_branch(r["forge"], r["project"], branch_cache_key(b, head_repo), _local_head_sha(r)) is not _BRANCH_MISS:
                    continue
                if r["forge"] == "github":
                    want_gh.setdefault((r["project"], head_repo.lower()), set()).add(b)
                elif r["forge"] == "gitlab":
                    want_gl.setdefault(r["project"], set()).add(b)
        for (project, hr), branches in want_gh.items():
            if len(branches) > 1:
                found = gh_branch_prs(project, branches, head_repo=hr)
                self.looked_up |= {("github", project, hr, b): n for b, n in found.items()}
        for project, branches in want_gl.items():
            if len(branches) > 1:
                found = gl_branch_mrs(project, branches)
                self.looked_up |= {("gitlab", project, "", b): n for b, n in found.items()}

    def _by_branch_forge(self, r, branch, head_repo=""):
        """Query the forge directly for the newest MR/PR of any state whose source branch is `branch`."""
        if r["forge"] == "github":
            key = ("github", r["project"], head_repo.lower(), branch)
            if key in self.looked_up:
                return self.looked_up[key]
            if head_repo:
                hits, truncated = _forge.gh_find_fork_prs(r["project"], branch, head_repo, first_only=True, gl=_SELF)
                if hits:
                    return hits[0]["number"]
                return _BRANCH_TRUNCATED if truncated else None
            hits = gh("pr", "list", "-R", forge_repo(r["project"]), "--head", branch, "--state", "all", "--limit", "1", "--json", "number")
            return hits[0]["number"] if hits else None
        key = ("gitlab", r["project"], "", branch)
        if key in self.looked_up:
            return self.looked_up[key]
        q = urllib.parse.urlencode({"source_branch": branch, "state": "all", "order_by": "created_at"})
        hits = gl(f"projects/{pid(r['project'])}/merge_requests?{q}")
        return hits[0]["iid"] if hits else None

    def by_branch(self, r, branch, *, head_sha=None, head_repo=""):
        """Newest MR/PR of any state whose source branch is this one, with TTL + HEAD-SHA caching (including None misses)."""
        ckey = branch_cache_key(branch, head_repo)
        if (open_iid := self._open_for(r, branch, head_repo)) is not None:
            if self.cache is not None and hasattr(self.cache, "invalidate_branch"):
                self.cache.invalidate_branch(r["forge"], r["project"], ckey)
            return open_iid
        if head_sha and self.cache is not None and hasattr(self.cache, "get_branch"):
            cached = self.cache.get_branch(r["forge"], r["project"], ckey, head_sha)
            if cached is not _BRANCH_MISS:
                return cached
        iid = self._by_branch_forge(r, branch, head_repo)
        if iid is _BRANCH_TRUNCATED:
            return None  # truncated fork search: never poison the branch cache with a false miss
        if head_sha and self.cache is not None and hasattr(self.cache, "put_branch"):
            self.cache.put_branch(r["forge"], r["project"], ckey, head_sha, iid)
        return iid

    def is_ours(self, r, mr, tracked, *, via_upstream=""):
        """An MR/PR found only by its branch's name is this workspace's work: not a stranger's from their fork, nor an older
        finished one whose name was reused, nor a stacked parent's PR."""
        head_repo = _row_head_repo(r)
        if head_repo:
            if not _forge.gh_matches_head_repo(mr, head_repo) and not holds_tip(r, mr):
                return False
        elif strangers_fork(mr) and not holds_tip(r, mr):
            return False
        if mr.get("state") == "opened":
            return True
        if born_after(r["path"], r["branch"], mr.get("merged_at") or mr.get("closed_at")):
            return False
        if via_upstream and via_upstream != r["branch"]:
            allowed, stacked_cut = upstream_reflog_info(
                r["path"], r["branch"], via_upstream, r.get("_base_branch") or "",
            )
            if not allowed or not _upstream_mr_matches_tip(r, mr, stacked_cut):
                return False
        return tracked or holds_tip(r, mr)

    def _load_mr(self, r, iid):
        listed_row = self.listed.get((r["project"], iid))
        pre = self.prefetched.get((r["project"], iid))
        if pre is not None:
            if listed_row is not None:
                same = listed_row is pre or (
                    (fp := mr_fingerprint(listed_row)) is not None and fp == mr_fingerprint(pre)
                )
            else:
                same = pre.get("state") != "opened"
            if not same:
                pre = None
        return cached_mr_details(r["project"], iid, r["forge"], listed_row, self.cache, full=pre)

    def find_mr(self, r):
        upstream, tracked = lookup_branch(r)
        gitlab = r["forge"] == "gitlab"
        head_repo = _row_head_repo(r)
        named = re.fullmatch(r"mr-(\d+)(?:-.*)?", r["branch"])  # review checkouts: mr-5191 (adopt names PR ones mr-N too)
        open_br = self._open_for(r, r["branch"], head_repo)
        open_up = self._open_for(r, upstream, head_repo) if upstream != r["branch"] else None
        if self.cache is not None and hasattr(self.cache, "invalidate_branch"):
            if open_up is not None:
                self.cache.invalidate_branch(r["forge"], r["project"], branch_cache_key(upstream, head_repo))
            if open_br is not None:
                self.cache.invalidate_branch(r["forge"], r["project"], branch_cache_key(r["branch"], head_repo))
        iid = r["linked_mr"] or open_br or open_up or (named and int(named[1]))
        if not iid and gitlab:
            iid = _evaluator.own_mr_ref(r["comment"])  # old status line: "Thread !129 — dispatched …"
        elif not iid and (m := re.search(r"^(?:Review|Merge) #(\d+)", r["comment"])):
            iid = int(m[1])
        if not iid and (m := ISSUE_GOAL_RE.match(r["goal"])):  # a sent plan: the MR/PR that closes its issue
            iid = self.closing(r, int(m[1]))
        mr = None
        if iid:
            mr = self._load_mr(r, iid)
        else:
            head_sha = _local_head_sha(r)
            for candidate in dict.fromkeys((r["branch"], upstream)):
                cand_iid = self.by_branch(r, candidate, head_sha=head_sha, head_repo=head_repo)
                if not cand_iid:
                    continue
                cand_mr = self._load_mr(r, cand_iid)
                via_up = upstream if candidate != r["branch"] else ""
                cand_tracked = tracked and (candidate == upstream)
                if self.is_ours(r, cand_mr, cand_tracked, via_upstream=via_up):
                    mr = cand_mr
                    break
        if not mr:
            return None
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
    prev, _ = _saved_scan()
    return prev, {r["id"]: r for r in prev.get("rows") or [] if _showable(r)}  # carried forward, a damaged one would hide its workspace


def _whole_row(r):
    """A saved row a scan can carry from or compare with; a broken one's workspace is scanned as new."""
    n = r.get("next") or {}
    return bool(r["id"] and r.get("name") and n.get("step")) and n.get("owner") in OWNERS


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
    down = down_forges({(r["forge"], r["project"]) for r in rows}, failed)
    stale = [stale_forge_row(r, _carry_forward(p, cls, d), cls, scanner.roster, since=_alone_since(p, d), down=d)
             for r in rows if (cls := failed.get((r["forge"], r["project"])))
             for p, d in [(prev_rows.get(r["id"]), r["forge"] in down)]]
    live_rows = [r for r in rows if (r["forge"], r["project"]) not in failed]
    heads_cache: dict[str, dict[str, str]] = {}
    branch_cache = _batch_repo_branch_info(live_rows, heads_out=heads_cache) if len(live_rows) > 1 else {}

    @contextlib.contextmanager
    def _branch_info_scope():
        prev_cache = getattr(_SCAN_BRANCH_INFO, "by_repo", None)
        prev_heads = getattr(_SCAN_BRANCH_INFO, "heads_by_repo", None)
        _SCAN_BRANCH_INFO.by_repo = branch_cache
        _SCAN_BRANCH_INFO.heads_by_repo = heads_cache
        try:
            yield
        finally:
            _SCAN_BRANCH_INFO.by_repo = prev_cache
            _SCAN_BRANCH_INFO.heads_by_repo = prev_heads

    def _eval_one(r):
        with _branch_info_scope():
            return scanner.one(r)

    if len(live_rows) > 1:
        with _branch_info_scope():
            scanner.look_up_branches(live_rows)
        rows = _ctx_pool_map(_eval_one, live_rows, max_workers=min(8, len(live_rows))) + stale
    else:
        rows = [_eval_one(r) for r in live_rows] + stale
    after_holds(rows, list(prev_rows.values()))  # a one-workspace scan (a micro-tick) sees #N in the last full scan's rows
    asking_holds(rows)
    return rows


def _after_allows(r, nxt):
    """Preparation steps that still run while an `(after #N)` dependency is open: reviews (asking the bot for one too), review fixes and verification fixes."""
    step = nxt.get("step")
    if step in ("review_bot", "reviewed", "threads"):
        return True
    return step == "verified" and ((r.get("mr") or {}).get("verify") or {}).get("phase") == "fix"


def after_holds(rows, known=()):
    """A goal that says "(after #N)", "after #N merges" or "land #N first": while #N is another workspace's open MR in the same
    repo, conflict work, a new verify, mark-ready and merge wait on it (owner dependency): nothing dispatched, and no "a
    dispatch didn't move it" question. Reviews, review fixes (`threads`) and verification fixes still go out meanwhile. Once
    #N merges (or its workspace is gone) the row goes on as its steps say. An agent at work here is left alone. known: the
    last scan's rows, for a scan of fewer workspaces; this scan's own rows win."""
    seen = {(r.get("project"), (r.get("mr") or {}).get("iid")): r for r in [*known, *rows]}
    open_mrs = {k: r for k, r in seen.items() if (r.get("mr") or {}).get("state") == "opened"}
    for r in rows:
        nxt = r.get("next") or {}
        if nxt.get("owner") in (None, "done", "parked", "working") or _after_allows(r, nxt):
            continue
        for m in AFTER_RE.finditer(r.get("goal") or ""):
            n = int(next(g for g in m.groups() if g))
            if (dep := open_mrs.get((r.get("project"), n))) is not None and dep.get("id", dep) != r.get("id", r):
                dep_ref = ref(r.get("forge"), n)
                r["next"] = {
                    **nxt,
                    "owner": "dependency",
                    "cmd": None,
                    "action": f"waiting on {dep_ref} to merge first (the goal says after {dep_ref})",
                    "waiting_on": {"kind": "merge", "ref": dep_ref},
                }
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
            return _reportable(_saved_scan()[0])
    except BackfillChanged:
        return None
    saved = json.loads((STATE / "last.json").read_text())
    if only is not None:
        saved = saved | {"rows": [r for r in saved["rows"] if r.get("id") in {x["id"] for x in rows}]}
    save_followups(rows, prune_candidates)
    if after:
        after()
    return saved


def _own_open_pr(rows):
    """The number of the open GitHub PR a one-workspace scan's row had last time, or its linked one: None when there's none to expect."""
    r = rows[0] if len(rows) == 1 else {}
    if r.get("forge") != "github":
        return None
    mr = (_previous_scan()[1].get(r["id"]) or {}).get("mr") or {}
    if linked := r.get("linked_mr"):
        return None if mr.get("iid") == linked and mr.get("state") in ("merged", "closed") else linked
    return mr.get("iid") if mr.get("state") == "opened" else None


def _gitlab_candidate_mr(r, prev_r):
    """Candidate (iid, kind, upstream) for a single-workspace GitLab scan without listing the project.
    Only bare `mr-N` review branches (not suffixed `mr-N-<slug>`) use the named shortcut, and only when no local
    remote-tracking ref `origin/mr-N` exists (so a pushed branch opening its own MR falls back to the listing)."""
    upstream, _ = lookup_branch(r)
    if linked := r.get("linked_mr"):
        return linked, "linked", upstream
    prev_mr = prev_r.get("mr") or {}
    if (prev_r.get("forge") == "gitlab" and prev_r.get("project") == r["project"]
            and prev_r.get("branch") == r["branch"] and prev_mr.get("state") == "opened"
            and type(prev_mr.get("iid")) is int and prev_mr.get("source_branch") == upstream):
        return prev_mr["iid"], "branch", upstream
    if named := re.fullmatch(r"mr-(\d+)", r["branch"]):
        remote = r.get("_base_remote") or "origin"
        pushed = bool(r.get("path") and os.path.isdir(r["path"])
                      and ade_common.git(r["path"], "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{r['branch']}"))
        if not pushed:
            return int(named[1]), "named", upstream
    if own := _evaluator.own_mr_ref(r.get("comment")):
        return own, "branch", upstream
    return None, None, upstream


def _has_stack_edge(project, iid):
    """Whether stacks.json remembers `iid` as a child or parent in this GitLab project."""
    stacks_mod = _mod("stacks")
    edges = stacks_mod.load().get("edges") or {}
    prefix = stacks_mod.key("gitlab", project, "")
    return stacks_mod.key("gitlab", project, iid) in edges or any(
        k.startswith(prefix) and e.get("parent") == iid for k, e in edges.items()
    )


def _targeted_gitlab_matches(r, mr, kind, upstream):
    """True when `mr` can skip the project-wide open-MR listing without changing resolution (and is not stacked).
    Known limit: an unpushed bare `mr-N` review branch accepts open `!N` until the next full scan if another MR
    from `source_branch=mr-N` was opened elsewhere."""
    opened = mr.get("state") == "opened"
    if opened and mr.get("target_branch") != r["_base_branch"]:
        return False
    if kind == "linked":
        return True
    if not opened:
        return False
    if kind == "named":
        return upstream == r["branch"] or (mr.get("source_branch") == upstream and not strangers_fork(mr))
    return mr.get("source_branch") == upstream and not strangers_fork(mr)


def _targeted_gitlab_listing(rows, previous):
    """Targeted single-workspace GitLab fetch: skip `merge_requests?state=opened` when one MR answers safely.
    Runs with strict=True semantics (outside RowScanner.one): forge failures (including MR subfetch 404s) propagate.
    Returns `(listing_tuple_or_None, prefetched)`: when listing_tuple is None, `_scan` falls back to `list_projects`."""
    if len(rows) != 1 or rows[0]["forge"] != "gitlab":
        return None, {}
    r = rows[0]
    proj, prev_r = r["project"], previous.get(r["id"]) or {}
    if not r.get("_base_branch") or prev_r.get("stack"):
        return None, {}
    iid, kind, upstream = _gitlab_candidate_mr(r, prev_r)
    if not iid or _has_stack_edge(proj, iid):
        return None, {}
    try:
        mr = mr_details(proj, iid, "gitlab")
    except Exception as e:
        if getattr(e, "_gl_class", None) == "not_found" and not getattr(e, "_gl_subfetch", False):
            return None, {}  # gone repo (list_projects strict=True raises 404) or stale/bogus MR ref on a live repo
        raise
    prefetched = {(proj, iid): mr}
    if not _targeted_gitlab_matches(r, mr, kind, upstream):
        return None, prefetched
    milestones: dict[str, Any] = {}
    if ("milestone" in lifecycle(proj)[1] and mr.get("state") == "opened"
            and not mr.get("milestone") and (mr.get("author") or {}).get("username") == _me()):
        try:
            milestones[proj] = release_milestone(proj, "gitlab")
        except Exception:
            milestones[proj] = None
    opened = mr.get("state") == "opened"
    ob = {(proj, mr["source_branch"]): iid} if opened and mr.get("source_branch") and not strangers_fork(mr) else {}
    ls = {(proj, iid): mr} if opened else {}
    return (ob, {}, milestones, ls, {}), prefetched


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
    prev, prev_rows = _previous_scan()
    with fresh_branch_policy() if (fresh or only is not None) else contextlib.nullcontext():
        with diag.span("scan_phase", name="listings", one=only is not None):
            targeted, prefetched = _targeted_gitlab_listing(rows, prev_rows) if only is not None else (None, {})
            if targeted is not None:
                open_by_branch, closes, milestones, listed, failed = targeted
                scanned_pairs = set()
            else:
                open_by_branch, closes, milestones, listed, failed = list_projects(
                    pairs, notify=only is None, strict=only is not None, own=_own_open_pr(rows) if only is not None else None)
                scanned_pairs = pairs
        mr_cache = MrCache(
            full_scan=only is None, force_refresh=fresh or only is not None,
            started_ns=scan_started_ns, clock_id=clock_id,
        )
        with diag.span("scan_phase", name="renew", one=only is not None):
            _forge.gh_renew(mr_cache, listed, gl=_SELF)
            _forge.gl_renew(mr_cache, listed, gl=_SELF)
        scanner = RowScanner((open_by_branch, closes, milestones, listed), mr_cache, backfills, terminals,
                             _mod("lifestage").blocks(), save, prev_rows=prev_rows, prefetched=prefetched)  # blocks(): MRs someone is waiting on me for
        scanner.stack_ctx = stack_context(listed, failed, scanned_pairs)  # a partial listing cannot prune other edges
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
                cid = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"], capture_output=True, text=True,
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
        previous, whole = _saved_scan()
        whole = whole and all(map(_has_next, previous["rows"])) and not _damaged(previous["rows"], result["rows"])  # a damaged one is never kept over this scan, however new
        previous_started = previous.get("scan_started_ns", 0)
        same_clock = (result.get("scan_clock_id") == previous.get("scan_clock_id")
                      and result.get("scan_clock_id") != "unknown")
        if same_clock and result.get("scan_started_ns", 0) < previous_started:
            patches = previous.get("dashboard_merges") or []
            baseline = previous.get("accepted_scan_started_ns", previous.get("dashboard_base_started_ns", previous_started))
            if whole and (not patches or result.get("scan_started_ns", 0) < baseline):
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
                            said = {k: v for k, v in patch["row"]["next"].items() if v is not None}
                            merged["next"] = {"step": "done", "action": "merged"} | said
                        merged["life"] = _mod("lifestage").place(merged) if patch.get("request") else patch["row"].get("life", merged.get("life"))
                        rows[i] = merged
            if patches:
                result = result | {"rows": rows, "scan_started_ns": previous_started, "dashboard_merges": patches,
                                   "dashboard_base_started_ns": previous.get("dashboard_base_started_ns", previous_started),
                                   "accepted_scan_started_ns": result.get("scan_started_ns", 0)}
        result = _replay_row_patches(result, previous)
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
            return dict(json.loads(f.read_text())) if f.exists() else {}
        except (OSError, ValueError, TypeError):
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


def _same_text(text):
    return text


def with_repo(text, name, project, others):
    """A question that starts with its workspace's name, with the repo after the name when other repos (`others`) have a workspace
    of that name too: the app's answer quotes the question, so two alike would both be answered as the newest."""
    if not isinstance(text, str) or not isinstance(name, str) or not name or not isinstance(project, str) or not project:
        return text
    other_projects = [o if isinstance(o, str) else "" for o in (others or ())]
    if not other_projects or not re.match(rf"{re.escape(name)}(?![\w/.-]| \()", text):
        return text
    short = project.rpartition("/")[2]
    return f"{name} ({project if short in [o.rpartition('/')[2] for o in other_projects] else short}){text[len(name):]}"


def without_repo(text, name, project):
    """Inverse of with_repo(): strip a leading ` (repo)` qualifier added after `name`, if present."""
    if not isinstance(text, str) or not isinstance(name, str) or not name or not isinstance(project, str) or not project:
        return text
    for repo in (project, project.rpartition("/")[2]):
        if repo and text.startswith(prefix := f"{name} ({repo})"):
            tail = text[len(prefix):]
            if not re.match(r"[\w/.-]", tail):
                return name + tail
    return text


def _which_repo(key, ws):
    """(with_repo, without_repo) for the one scanned workspace a ping is about; any other ping's text stays as it is."""
    rows = _mod("decisions").rows()
    targets = {x for x in (key, *ws) if isinstance(x, str) and x}
    matches = [r for r in rows if r.get("id") in targets]
    if len(matches) != 1:
        return _same_text, _same_text
    r = matches[0]
    rid, name, project = r["id"], r.get("name"), r.get("project")
    others = [o.get("project") for o in rows if o.get("name") == name and o.get("id") != rid]
    return (lambda text: with_repo(text, name, project, others)), (lambda text: without_repo(text, name, project))


def _never_given(q, reason="never_auto"):
    """The question with no answer Greenlight may give for you, and a reason why it was asked."""
    raw_why = q.get("asked_why")
    why = dict(raw_why) if isinstance(raw_why, dict) else {"reason": "", "bar": None, "tree": ""}
    # one kept for you says so even when compose had a milder reason: yolo.answer_open leaves only never_auto questions alone
    replaces = ("", None, "verbatim", "not_full_send") if reason == "never_auto" else ("", None)
    return q | {"auto": None, "asked_why": why | ({"reason": reason} if why.get("reason") in replaces else {})}


def _proactive_held_early(proactive, kind, text):
    """Check autonomy.gate() read-only before calling asks.compose so a held proactive ping spends no model call."""
    autonomy_mod, decisions_mod = _mod("autonomy"), _mod("decisions")
    slug = decisions_mod.slug(kind) if kind else ("proactive" if proactive else None)
    if not (proactive or slug in autonomy_mod.PROACTIVE):
        return False
    try:
        return not autonomy_mod.gate(slug or "proactive", text)["ok"]
    except Exception:  # noqa: BLE001 - a broken gate never blocks a question
        return False


def _compose_ping_q(text, key, ws, kind, proactive, ask, auto_ok, reuse, never_auto, verbatim, publication, meta, *, is_trust_ping=False):
    """Build a composed or reused question before acquiring `ping.lock`, returning `(q, key, ws, publication, meta)`."""
    if reuse and reuse.get("acts"):
        q = ({f: reuse[f] for f in ("options", "shown", "acts")}
             | {"text": f"{text}\nOptions: {' | '.join(reuse['shown'])}", "raw": text, "auto": None,
                "asked_why": {"reason": "never_auto" if never_auto else "reuse", "bar": None, "tree": ""}})
        if reuse.get("loop_breaker"):
            q["loop_breaker"] = True
            q["loop_snapshot"] = reuse.get("loop_snapshot", {})
        if reuse.get("fs_generation") and (key or "").startswith("@undo:") and ":publish@" in (reuse.get("key") or ""):
            # A corrected publication answer belongs to the original commit and assignment, even during a rescan.
            key, ws = reuse["key"], [reuse["worktree_id"]]
            publication = {f: reuse.get(f) for f in (*_mod("decisions").FIELDS, "fs_generation")} | {"undo_of": reuse["id"]}
        return q, key, ws, publication, meta
    if not is_trust_ping and not (key or "").startswith("@undo:") and not _proactive_held_early(proactive, kind, text):
        ws_targets = [*([key] if key and not key.startswith("@") else []), *ws]
        is_fs = bool(_full_send_of(ws_targets))
        try:  # before the lock: compose full context (model writer for non-verbatim, plain structured context for verbatim/fallback)
            q = _mod("asks").compose(text, key, ws, kind, ask, auto_ok if is_fs and not proactive else False,
                                     never_auto=never_auto or proactive or verbatim,
                                     verbatim=verbatim, full_send=is_fs)
            if q is None and is_fs and not verbatim and not proactive and not (meta or {}).get("asked_why"):
                meta = {**(meta or {}), "asked_why": {"reason": "uncomposed", "bar": None, "tree": ""}}
            return q, key, ws, publication, meta
        except Exception as e:  # noqa: BLE001 - the caller's own question still goes out
            diag.event("ping", ping_kind=kind, op="compose", err=type(e).__name__)
            meta = {**(meta or {}), "asked_why": {"reason": "never_auto" if never_auto else "compose_error", "bar": None, "tree": ""}}
    return None, key, ws, publication, meta


def ping(text, key=None, ws=(), kind=None, proactive=False, ask=False, *, auto_ok=False, reuse=None, never_auto=False, verbatim=False, dedupe=True, publication=None, meta=None, infer_ws=True, quiet=False, guard=None):
    """Serialize the decision, audit and outbox path across concurrent scans. Every single-workspace question (Full send or not)
    goes through asks.compose so it carries full context; only Full send workspaces may ever be auto-answered there.
    auto_ok: its first option may be given for you though it's an `ask`. reuse: a record whose answers this repeats.
    never_auto: an `ask` whose written answers are never given for you either (you opened its answer window: asks.write_for).
    verbatim: keep the original question and options verbatim (no model paraphrase), still adding plain workspace context.
    dedupe: when True (default), collapse repeated pings with the same situation fingerprint into the existing record;
    when "open", dedupe only into open or auto-resolved records (never mute against dismissed/cleared records).
    quiet: no banner, for new words on a question you already have."""
    ask = ask or never_auto or verbatim
    dedupe = False if (key or "").startswith("@undo:") else dedupe
    started = int(time.time())
    _ensure_state_dir()
    named, unname = _which_repo(key, ws)
    text = named(text)
    is_trust_ping = _mod("asks").is_trust_ping(kind, key)
    q = None if (proactive or is_trust_ping) else _yolo_question(text, key, ws, kind, ask, auto_ok, never_auto and (reuse or kind in ("asked", "agent-stalled", "ci-outage")))
    if q == "later":
        return None
    if q:  # answered already: nothing about it is asked, whatever the caller wanted
        reuse, ask, never_auto, verbatim = None, False, False, False
    else:
        q, key, ws, publication, meta = _compose_ping_q(
            text, key, ws, kind, proactive, ask, auto_ok, reuse, never_auto, verbatim, publication, meta,
            is_trust_ping=is_trust_ping,
        )
    if q:
        q["text"] = named(q["text"])
        block_auto = never_auto or proactive or verbatim or q.get("full_send") is False
        q = _never_given(q, "never_auto" if never_auto else "not_full_send" if q.get("full_send") is False else "verbatim" if verbatim else "never_auto") if block_auto else q
    elif never_auto and not (meta or {}).get("asked_why"):
        meta = {**(meta or {}), "asked_why": {"reason": "never_auto", "bar": None, "tree": ""}}
    with (STATE / "ping.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if reuse and reuse.get("loop_breaker") and not _mod("asks").attempts_current(reuse.get("loop_snapshot", {})):
            return None  # a failed action must not replace a newer diagnostic with its old choices
        if publication and _publication_changed(key, publication, reuse, started):
            return {"superseded": True}
        if publication and q:
            q["binding"] = publication
        return _ping(text, key, ws, kind, proactive, ask, q, publication=publication, reuse=bool(reuse), never_auto=never_auto or verbatim, dedupe=dedupe, meta=meta, infer_ws=infer_ws, named=named, unname=unname, quiet=quiet, guard=guard)


def _yolo_question(text, key, ws, kind, ask, auto_ok, yours):
    """In YOLO mode, the answer to a question about one Full send workspace (scripts/yolo.py), or None to ask it as usual.
    yours: you opened its answer window."""
    if yours or (key or "").startswith("@undo:") or not _full_send_of([*([key] if key and not key.startswith("@") else []), *ws]):
        return None
    try:
        yolo = _mod("yolo")
        return yolo.question(text, key, ws, kind, ask, auto_ok) if yolo.on() else None
    except Exception as e:  # noqa: BLE001 - the question still goes out
        diag.event("ping", ping_kind=kind, op="yolo", err=type(e).__name__)
        return None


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


def _dedupe_ping(text, key, display_ws, decision_ws, kind, decisions_mod, delivery_meta, trail, *, mute_dismissed=True, deadline=None, valid_while=None, infer_ws=True):
    """Dedupe pings by situation fingerprint (kind, worktree, step, normalised options). trail: the ping's diag fields, logged
    once here with outcome="deduped" in place of the delivered event (#654).
    Returns (deduped_result, match_info). When deduped_result is not None, no new record or banner is sent."""
    try:
        match = decisions_mod.match_ping(text, key=key, ws=decision_ws, kind=kind, window=FLAP,
                                         mute_dismissed=mute_dismissed, deadline=deadline, valid_while=valid_while, infer_ws=infer_ws)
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


def _suggest_for_composed(prop, shown):
    """Map an autonomy tier-2 proposal onto composed `shown` options so suggestions survive composition outside Full send."""
    if not isinstance(prop, dict) or prop.get("tier") != 2:
        return None
    choice = str(prop.get("choice") or "").strip()
    if not choice or not shown:
        return None
    idx = next((i for i, label in enumerate(shown) if str(label).strip().lower() == choice.lower()), None)
    if idx is None:
        return None
    return {"choice": shown[idx], "index": idx, **{f: prop[f] for f in ("prob", "count", "agree") if f in prop}}


def _apply_late_auto_block(q, rid, saved, decisions_mod):
    """Recheck late auto-answer guards after recording rid. Returns (updated_q, aborted_yolo)."""
    if q["auto"] is None:
        return q, False
    if q.get("full_send") is False:
        late = "not_full_send"
    elif not _composed_matches(q, saved, decisions_mod):
        late = "scan_moved"  # the scan moved on or two same-named workspaces split between compose and the record
        if q.get("yolo"):  # written for where it was: the next tick answers for where it is
            with decisions_mod.book() as recs:
                for r in recs:
                    if r["id"] == rid:
                        r["closed"] = "superseded"
            return q, True
    elif not q.get("yolo") and _outcome_held(rid, decisions_mod):
        late = "outcome_held"
    else:
        return q, False
    with decisions_mod.book() as recs:
        for r in recs:
            if r["id"] == rid:
                r["asked_why"] = (r["asked_why"] if isinstance(r.get("asked_why"), dict) else {"bar": None, "tree": ""}) | {"reason": late}
    return q | {"auto": None}, False


def _send_composed(q, key, display_ws, decision_ws, kind, delivery_meta, *, meta=None, prop=None, ask=False):
    """Record and deliver asks.compose's question, or the answer it gives itself. An answer that is the caller's own option comes
    back as {"auto": option}, for the caller to act on; any other is carried out by asks.run_answers. Never one for a kind its
    record holds back (_outcome_held): that's asked."""
    decisions_mod = _mod("decisions")
    sug = _suggest_for_composed(prop, q.get("shown") or []) if q.get("auto") is None else None
    ev = ({"text": q["text"], "raw": q["raw"]} | ({"key": key} if key else {}) | ({"ws": display_ws} if display_ws else {})
          | ({"deadline": meta["deadline"]} if isinstance(meta, dict) and meta.get("deadline") else {})
          | ({"suggest": sug} if sug else {})
          | delivery_meta)
    conf = q.get("confidence")  # the writer's; none on a repeat of an earlier record's answers
    asked_why = q.get("asked_why") if isinstance(q.get("asked_why"), dict) else None
    if q["auto"] is None and not (asked_why and asked_why.get("reason")):
        asked_why = (asked_why or {"bar": None, "tree": ""}) | {"reason": "manual"}
    composed_fields = ("options", "raw") if q.get("verbatim") else ("options", "shown", "acts", "raw")
    extra = ({f: q[f] for f in composed_fields} | q.get("binding", {})
             | ({"full_send": False} if q.get("full_send") is False else {})
             | ({"loop_breaker": True} if q.get("loop") or q.get("loop_breaker") else {})
             | ({"asked_why": asked_why} if asked_why else {})
             | ({"loop_snapshot": q["loop_snapshot"]} if "loop_snapshot" in q else {})
             | (meta or {}))
    rid = decisions_mod.asked(q["text"], "ping", key, decision_ws, kind, proposal=prop if q.get("full_send") is False else None,
                              extra=extra | ({"confidence": conf, "sure": q.get("sure")} if conf is not None else {}))  # sure None too: this asking's own
    saved = next((r for r in decisions_mod.load() if r["id"] == rid), None)
    if extra.get("loop_breaker") and saved:
        ev["text"] = saved["question"] + "\nOptions: " + " | ".join(saved["shown"])
    if q.get("loop"):
        if any(e.get("record") == rid for e in outbox_events()):
            return {"asked": rid}
        _mod("autonomy").record_loop_hold(q["loop"], kind, q["raw"], key, display_ws)
    q, aborted = _apply_late_auto_block(q, rid, saved, decisions_mod)
    if aborted:
        return None
    if q["auto"] is not None:
        act = q["acts"][q["auto"]]
        resolved_kind = (saved.get("kind") if saved else None) or q.get("kind") or kind
        a = _mod("autonomy").act(rid, {"choice": act["label"], "kind": resolved_kind, "prob": conf, "provider": "fullsend", "raw": q["raw"]}, q["text"], key,
                                 display_ws)
        outbox({"record": rid, "auto": {"id": a["id"], "choice": act["label"]}} | ev)
        _log_full_send_call(_full_send_of(decision_ws), {"choice": act["label"]}, resolved_kind, a["id"])
        if act["id"].startswith("o"):
            return {"auto": act["label"], "id": a["id"]}
    elif q.get("full_send") is not False or not _already_sent(rid, ev, ask):  # outside Full send: as _deliver sends it
        outbox({"record": rid} | ev)
    if key:
        pinged(pinged() | {key: int(time.time())})
    return {"asked": rid}


def _outcome_held(rid, decisions_mod):
    """Whether the kind the saved record rid has (what calibrate counts it under) is held below tier 1 by its outcome rate, or for
    autonomy.PICK_KINDS by how often you take Full send's pick (most of those answers don't move the work on, yours included).
    The journal is read strictly: one that can't be read (or a record that isn't there) can't vouch for an answer."""
    try:
        recs = decisions_mod._read_strict(decisions_mod.file())
        rec_kind = next(r.get("kind") for r in recs if r.get("id") == rid)
        autonomy = _mod("autonomy")
        if rec_kind in autonomy.PICK_KINDS:
            return autonomy.pick_holds(rec_kind, recs)
        return not isinstance(rec_kind, str) or not rec_kind or autonomy.outcome_holds(rec_kind, decisions_mod.calibrate(recs))
    except Exception as e:  # noqa: BLE001 - asked instead
        print(f"autonomy: {e}", file=sys.stderr)
        return True


def _recover_auto(text, key, decisions_mod, autonomy_mod, unname=_same_text):
    """Recover a committed auto answer whose outbox append failed, without making another decision."""
    canon = unname(text)
    records = {r["id"]: r for r in decisions_mod.load()}
    for a in reversed(autonomy_mod.audit_log()):
        r = records.get(a.get("record"))
        if (a.get("act") == "auto" and not a.get("undone") and not a.get("cancelled") and a.get("key") == key
                # a composed question's audit holds the text asks.py wrote, and the caller's text that earned the answer (a re-asked
                # record keeps its first caller's raw)
                and any(unname(c) == canon for c in (a.get("text"), a["raw"] if "raw" in a else r and r.get("raw")))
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


def _asked_lately(text, key, unname=_same_text):
    """Why a keyed question isn't sent again now, or ""."""
    # A scan may ask the same workspace question again; don't repeatedly answer it for the user.
    canon = unname(text)
    if any(e.get("key") == key and unname(e.get("raw", e.get("text"))) == canon and e.get("auto") and e.get("ts", 0) > time.time() - FLAP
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


def _already_sent(rid, ev, ask):
    """Whether the app was just sent this record as it stands (a crash after that left only its key missing, or it's asked again
    unchanged). Under another kind or deadline the app has to hear it."""
    key = ev.get("key")
    last: dict = {} if ask or not key or key.startswith("@") else next(
        (e for e in reversed(outbox_events()) if e.get("record") == rid and e.get("key") == key and ("text" in e or "reopen" in e)), {})
    return last.get("ts", 0) > time.time() - FLAP and all(last.get(f) == ev.get(f) for f in ("text", "kind", "ping_kind", "deadline"))


def _deliver(ev, decision_ws, kind, prop, ask, *, meta=None, infer_ws=True, guard=None):
    """Record the question and send it to the app."""
    key, text = ev.get("key"), ev["text"]
    # Undo must be able to link the user's eventual answer before the app sees this re-ask.
    rid = _mod("decisions").asked(text, "ping", key, decision_ws, kind, proposal=prop, infer_ws=infer_ws, extra=meta, guard=guard)
    if guard is not None and rid is None:
        return {"stale": True}
    if not _already_sent(rid, ev, ask):
        outbox({"record": rid} | ev)
    if key:
        pinged(pinged() | {key: int(time.time())})
    return {"asked": rid} if rid or ask else None


def _send_loop_hold(loop, q, text, key, display_ws, decision_ws, slug, kind, autonomy_mod, delivery_meta, named=_same_text):
    """Log the loop-breaker hold once and deliver the diagnostic ask with its actions (never auto-answered)."""
    if q and q.get("loop") and q["loop"] != autonomy_mod.loop_state(slug, ws=decision_ws, text=text):
        return None  # the loop changed while waiting for ping.lock, let the next tick ask from current state
    # Quota may have changed since compose. Recheck under ping.lock without consuming the key on deferral.
    diag_q = _mod("asks").diagnostic_ask(raw=text, loop=loop, ws=decision_ws)
    if diag_q["defer"]:
        return None
    diag_q = diag_q | {"text": named(diag_q["text"])}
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
        why = q.get("asked_why") if isinstance(q.get("asked_why"), dict) else {"reason": "", "bar": None, "tree": ""}
        return q | {"auto": None, "asked_why": why | {"reason": "loop"}}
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
    if q and q.get("yolo"):
        return None, None, None, q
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
        if q.get("full_send") is False and (not q.get("options") or first_act.get("id") != "o0"):
            return None  # non-Full-send workspaces never gain a deadline from model-synthesized options/actions (incl. leave)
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
                          decisions_mod, delivery_meta, trail, publication=None, deadline=None, extra_meta=None, infer_ws=True, guard=None):
    """Dedupe by situation fingerprint when allowed, then deliver the composed or plain question."""
    auto_valid_while = None
    key_s = str(key or "")
    auto_ok_key = not key_s.startswith("@") or key_s.startswith(("@drift:", "@rereview:", "@watchdog:"))
    eff_kind = delivery_meta.get("kind") or kind
    if auto_ok_key and not (isinstance(extra_meta, dict) and extra_meta.get("valid_while")) and len(decision_ws) == 1:
        try:
            row = _mod("autonomy").resolve_row(decision_ws, text)
            if pred := _mod("ping_validity").build_for_row(row, kind=eff_kind):
                auto_valid_while = {"valid_while": pred}
        except Exception as e:  # noqa: BLE001 - predicate capture never blocks a ping
            diag.event("ping_validity", op="build", err=type(e).__name__)
    eff_valid_while = (extra_meta.get("valid_while") if isinstance(extra_meta, dict) else None) or (
        auto_valid_while["valid_while"] if auto_valid_while else None
    )
    match = None
    if dedupe and not auto_failed and not (key or "").startswith("@undo:"):
        done, match = _dedupe_ping(text, key, display_ws, decision_ws, kind, decisions_mod, delivery_meta, trail,
                                   mute_dismissed=dedupe != "open", deadline=deadline, valid_while=eff_valid_while, infer_ws=infer_ws)
        if done is not None:
            if done.get("open") and match and match.get("deadline"):
                _schedule_deadline_wake(decision_ws, match["deadline"])
            return done
    diag.event("ping", **trail)  # one trail event per ping: delivered here, or an early exit's outcome
    meta = ((auto_valid_while or {}) | (extra_meta or {}) | (publication or {})
            | ({"repeat": match["repeat"]} if match and match["repeat"] else {})
            | ({"deadline": deadline} if deadline else {})) or None
    if q:  # no tier-1 answer for the caller's own options: the question asks.py wrote (or its plain one)
        res = _send_composed(q, key, display_ws, decision_ws, kind, delivery_meta, meta=meta, prop=prop, ask=ask)
    else:
        if prop and prop["tier"] == 2:
            ev["suggest"] = {f: prop[f] for f in ("choice", "index", "prob", "count", "agree")}
        res = _deliver(ev, decision_ws, kind, prop, ask, meta=meta, infer_ws=infer_ws, guard=guard)
    if deadline and isinstance(res, dict) and res.get("asked"):
        _schedule_deadline_wake(decision_ws, deadline)
    return res


def _ping(text, key=None, ws=(), kind=None, proactive=False, ask=False, q=None, *, publication=None, reuse=False, never_auto=False, dedupe=True, meta=None, infer_ws=True, named=_same_text, unname=_same_text, quiet=False, guard=None):
    """ws: the workspaces (names) it's about; a workspace key counts as one. The app lifts their hexes until it's answered.
    kind: the sort of question, for the decision record (decisions.py); guessed from the key or the lifecycle step when not given.
    A kind autonomy.py knows gets its proposal (tier 1: answered for you and returned as {"auto": option, "id": audit id};
    tier 2: preselected in the app). proactive: only when autonomy.gate() lets it interrupt; held: returns {"held": gate}.
    ask: always ask, no proposal (an undo asking again)."""
    decisions_mod, autonomy_mod = _mod("decisions"), _mod("autonomy")
    if key and not ask and not (q and q.get("yolo")):  # yolo.question counts its own tries
        if back := _recover_auto(text, key, decisions_mod, autonomy_mod, unname=unname):
            diag.event("ping", ping_kind=_trail_kind(kind, decisions_mod), ws_n=len(ws or ()), proactive=proactive, ask=ask, outcome="recovered")
            return back
        if why := _asked_lately(text, key, unname=unname):
            diag.event("ping", ping_kind=_trail_kind(kind, decisions_mod), ws_n=len(ws or ()), proactive=proactive, ask=ask, outcome="skipped")
            print(f"skipped: {why}")
            return None
    names, raw_ws = scanned_names(), list(ws)
    own = [key] if key and not key.startswith("@") else []
    display_ws = list(dict.fromkeys([names.get(w) or w for w in own + raw_ws]))
    decision_ws = list(dict.fromkeys(own + raw_ws))
    slug = decisions_mod.slug(kind) if kind else None
    if proactive and not slug:
        kind = slug = "proactive"
    if (proactive or slug in autonomy_mod.PROACTIVE) and (g := _held_by_gate(slug, text, key, autonomy_mod)):
        diag.event("ping", ping_kind=_trail_kind(slug, decisions_mod), ws_n=len(ws or ()), proactive=proactive, ask=ask, outcome="held")
        return {"held": g}
    eff_kind = slug or decisions_mod.kind_of(kind, key, decisions_mod.situations(decision_ws, text))
    policy = delivery_policy(eff_kind)
    policy = "desk" if quiet and policy == "banner" else policy
    ping_kind = _outbox_kind(kind, key, decision_ws, text, decisions_mod, resolved=eff_kind)
    trail = {"ping_kind": ping_kind, "ws_n": len(ws or ()), "proactive": proactive, "ask": ask, "delivery": policy}
    delivery_meta = {"delivery": policy, "ping_kind": ping_kind} | ({"kind": eff_kind} if eff_kind else {})
    ev = {"text": text} | ({"key": key} if key else {}) | ({"ws": display_ws} if display_ws else {}) | delivery_meta
    loop, fs, prop, q = _ping_proposal(q, slug, eff_kind, key, decision_ws, text, reuse, never_auto, autonomy_mod, ask)
    if loop:
        diag.event("ping", **trail)
        return _send_loop_hold(loop, q, text, key, display_ws, decision_ws, slug, kind, autonomy_mod, delivery_meta, named=named)
    auto_failed = False
    if prop and prop["tier"] == 1:
        if done := _answer_for_you(ev, prop, fs, slug, kind, decision_ws):
            diag.event("ping", **trail)
            return done
        prop, auto_failed = None, True
    if q and q["auto"] is not None:
        if q.get("yolo"):
            delivery_meta = delivery_meta | {"delivery": "board"}  # no banner: the daily digest has it
        diag.event("ping", **trail)
        return _send_composed(q, key, display_ws, decision_ws, kind, delivery_meta, meta=meta)
    deadline = _deadline_for_ping(eff_kind, text, q, key, decision_ws, ask, proactive, reuse, never_auto, publication, autonomy_mod, decisions_mod)
    if deadline:
        delivery_meta = delivery_meta | {"delivery": "desk"}
        trail = trail | {"delivery": "desk"}
        ev = ev | {"delivery": "desk", "deadline": deadline}
    return _ping_dedupe_and_send(ev, q, prop, auto_failed, dedupe, text, key, display_ws, decision_ws, kind, ask,
                                 decisions_mod, delivery_meta, trail, publication=publication, deadline=deadline, extra_meta=meta, infer_ws=infer_ws, guard=guard)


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


def scanned_names(rows=None):
    """{name or id: name} for every workspace in the last scan (~/.greenlight/last.json), or in rows."""
    by_id, by_name = {}, {}
    for r in _mod("decisions").rows() if rows is None else rows:
        rid, name = r.get("id"), r.get("name")
        if name:
            by_name[name] = name
        if rid:
            by_id[rid] = name or ""
    return by_id | by_name


def ping_cli(args):
    """greenlight.py ping [--key K] [--kind KIND] [--ws W]... [--proactive] <text>: --ws takes a workspace name or id; an unknown one sends nothing, unless the last scan is damaged."""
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
    rows, whole = _mod("decisions").scan()  # one read: a scan saved in between must not vouch for the damaged one before it
    names = scanned_names(rows)
    if whole and (unknown := [w for w in ws if w not in names]):  # a damaged scan can't tell a typo: ask
        sys.exit(f"greenlight.py ping: unknown workspace {', '.join(unknown)} (not in the last scan); nothing sent")
    ping(" ".join(args), key, ws, kind, proactive)


def resolve(key, why, only=None, *, keep_pinged=False):
    """Close the open question under key. only: its decision record as the caller read it; one asked
    under the key since then stays open (asking again can reopen the same record, so its id alone doesn't tell)."""
    _ensure_state_dir()
    with (STATE / "ping.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ask = ("id", "asked", "last_ts", "user_reopened")
        if only and not any(_mod("decisions").is_open(r) and all(r.get(k) == only.get(k) for k in ask) for r in _mod("decisions").load()):
            return
        keys = _mod("decisions").resolve(key, why, lambda delivered: outbox({"resolve": delivered, "why": why}))
        if not keep_pinged:
            pinged({k: t for k, t in pinged().items() if k not in keys})


def release_closed_key(key):
    """Remove `key` from `pinged.json` under `ping.lock` only when no open record owns it (never closes a newly opened question)."""
    _ensure_state_dir()
    dec = _mod("decisions")
    with (STATE / "ping.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if any(r.get("key") == key and dec.is_open(r) for r in dec.load()):
            return False
        cur = pinged()
        if key in cur:
            pinged({k: t for k, t in cur.items() if k != key})
        return True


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
        head = local_gates.head_sha(row["path"])
        if key.startswith(fullsend.hold_key(row, head, status)):
            return ""
        if fullsend.publish_answer_covers(row, rec, head, status):
            return ""
        return "its local work changed"
    if ":rebase@" in key:
        return working if row.get("rebase") else "the rebase is over"
    if ":asked@" in key:
        saved = asked().get(row.get("id")) or {}
        return working if key.endswith(f"@{saved.get('ts')}") else "its agent's question was answered"
    moved = ""
    if mr.get("sha"):
        fork_sig, _ = _asked_fork(card, key)
        if fork_sig and "@" in fork_sig:
            import orchestrate  # noqa: PLC0415
            now_sig = orchestrate.sig(row)
            if orchestrate.legacy_push_fork_cleared(row, card, fork_sig):
                moved = "situation changed: unpushed commit resolved"
            elif orchestrate.fork_entry(row, card, s=now_sig)[0] == fork_sig:
                moved = ""
            else:
                moved = _moved_to(fork_sig, now_sig)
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


def _close_stale_with_predicates(rows, open_pings, by_key, scan_started, scanned_ids=None):
    """Evaluate `valid_while` predicates on open keyed and keyless records, plus the prefixes evaluate_prefix_row knows."""
    pv = _mod("ping_validity")
    all_open = [r for r in _mod("decisions").load() if _mod("decisions").is_open(r)]
    reopened_keys = {str(r["key"]) for r in all_open if r.get("user_reopened") and r.get("key")}
    by_rec_key = {str(r["key"]): r for r in all_open if r.get("key")}
    for key in list(open_pings):
        if key in reopened_keys or key.startswith(("@stuck:", "@trust:", "@undo:")):
            continue
        rec = by_rec_key.get(key)
        if key.startswith(("@drift:", "@rereview:", "@watchdog:", "@ci-update:")):
            wid = (rec or {}).get("worktree_id") or ((rec or {}).get("valid_while") or {}).get("ws_id")
            if scanned_ids is not None and wid and wid not in scanned_ids:
                continue
            row = by_key.get(wid) if wid else None
            why, token = pv.evaluate_prefix_row(key, rec, row, scan_started=scan_started, scanned_ids=scanned_ids)
            if why:
                resolve(key, why)
                diag.event("ping_clear", ping_kind=pv.ping_kind_token((rec or {}).get("kind")), via="predicate", reason=token,
                           ws_h=diag.h(wid) if wid else None)
                continue
        if rec and isinstance(rec.get("valid_while"), dict):
            why, token = pv.evaluate(rec["valid_while"], rec, by_key=by_key, scan_started=scan_started, scanned_ids=scanned_ids)
            if why:
                resolve(key, why)
                ws_id = rec["valid_while"].get("ws_id") or rec.get("worktree_id")
                diag.event("ping_clear", ping_kind=pv.ping_kind_token(rec.get("kind")), via="predicate", reason=token,
                           ws_h=diag.h(ws_id) if ws_id else None)
    pv.reconcile_keyless(rows, scan_started=scan_started, scanned_ids=scanned_ids, by_key=by_key, open_recs=all_open)


def close_stale(rows, *, scan_started=None, scanned_ids=None):
    """Questions about a workspace close once it's gone or no longer waiting on me (an agent-stuck one: stuck_moot). Called by
    keep()/keep_rows() under ws_state.lock()."""
    open_pings = pinged()
    by_key = {r["name"]: r for r in rows if r.get("name")} | {r["id"]: r for r in rows if r.get("id")}
    ws_prefixes = ("@stuck:", "@drift:", "@rereview:", "@watchdog:", "@trust:")
    if open_pings:
        undo_ws, stuck_ws, stuck_ids, group_ws, asked, stuck_recs = _load_stale_ping_context(open_pings, ws_prefixes)
        reopened_keys = {
            str(r["key"]) for r in _mod("decisions").load()
            if _mod("decisions").is_open(r) and r.get("user_reopened") and r.get("key")
        }
        for key in open_pings:
            if key in reopened_keys:
                continue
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
    try:
        _close_stale_with_predicates(rows, pinged(), by_key, scan_started, scanned_ids=scanned_ids)
    except Exception as e:  # noqa: BLE001 - predicate clearing never fails a scan
        diag.event("close_stale", op="predicates", err=type(e).__name__)


def report(res):
    import conflict_radar  # noqa: PLC0415

    return _report.render_report(res, overlap_short_fn=conflict_radar.short)


def history_file(name):
    return _report.history_file(STATE, name)


def note(name, text):
    _report.append_note(STATE, name, text)


SCAN_TOOLS = {"glab": "GitLab", "gh": "GitHub", "wt": "Worktrunk", "orca": "Orca", "orca-ide": "Orca",
              "tmux": "tmux", "cmux": "cmux", "herdr": "herdr", "t3": "t3"}
SCAN_WHY = {"auth": "sign-in needed", "rate_limit": "rate limited", "timeout": "timed out", "network": "unreachable",
            "sso": "wants your organization's single sign-on", "busy": "calls queued too long on this machine", "missing": "CLI isn't installed (or not on PATH)",
            "transient": "server error", "permission": "permission denied", "disk_full": "disk full",
            "ssh_mux": "shared SSH connection failed"}
SCAN_FIX_LIMIT = {"gh": "its hourly limit can take up to an hour to reset, then ↻"}
SCAN_FIX_CLASS = {"rate_limit": "wait a few minutes, then ↻", "timeout": "try ↻ again", "busy": "try ↻ again",
                  "missing": "install it or put it on the scan's PATH, then ↻",
                  "transient": "try ↻ again", "network": "check your connection, then ↻",
                  "disk_full": "free up disk space, then ↻", "ssh_mux": "try ↻ again"}


def _class_fix(cls, tool, host=None):
    """What to do about a failed scan of this class; GitHub's rate limit is hourly, GitLab's clears in minutes."""
    if cls == "rate_limit" and tool == "gh" and (hold := forge_limit.held(host or forge_limit.HOST)):
        return f"its hourly limit resets at {forge_limit.clock(hold['reset'])}, and Greenlight tries again then"
    if cls == "sso":
        return _forge.sso_fix(host)
    return (SCAN_FIX_LIMIT.get(tool) if cls == "rate_limit" else None) or SCAN_FIX_CLASS.get(cls, "")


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


def scan_failure(e):
    """A failure as scan_error.json holds it: {class, tool, msg, fix}, never the message (it has argv: project paths)."""
    host = getattr(e, "_gl_host", None)
    raw_hosts = getattr(e, "_gl_hosts", None)
    hosts = raw_hosts if isinstance(raw_hosts, (list, tuple)) else ()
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
        if not host and tool in FORGE_TOOLS and sep:
            host = _forge.cmd_host(head.split(), tool, config=CONFIG)
    why = SCAN_WHY.get(cls, "failed")
    if cls == "auth":
        fix = _forge.auth_fix(tool, host, hosts=hosts)
    elif tool in ("orca", "orca-ide") and cls in ("network", "timeout", "not_found", "other"):
        fix = "check Orca is running, then ↻"
    else:
        fix = _class_fix(cls, tool, host)
    msg = f"{SCAN_TOOLS[tool]} {why}" if tool else why if why != "failed" else "crashed"
    return {"class": cls, "tool": tool, "msg": msg, "fix": fix}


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
    out = {"ts": int(time.time()), "started": st_ns // 1_000_000_000, "started_ns": st_ns, **scan_failure(e)}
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


def scan_cause(e, info=None, what="scan failed"):
    """One line for a precheck whose scan died: scan_failed()'s summary and fix, then the error's last line
    (without run()'s argv prefix: it has project paths, and it pushed the summary out of auto.py's 200 chars)."""
    info = scan_failure(e) if info is None else info
    if (err := getattr(e, "_gl_err", None)) is not None:
        text = err
    elif isinstance(e, subprocess.TimeoutExpired):
        text = f"timed out after {e.timeout}s"
    else:
        text = str(e)
    fallback = f"exit {rc}" if (rc := getattr(e, "_gl_rc", None)) is not None else type(e).__name__
    tail = next((ln.strip() for ln in reversed(text.splitlines())  # gh's own last line is a second way to sign in
                 if ln.strip() and not ln.startswith("Alternatively,")), fallback)
    head = info.get("msg") or "crashed"
    fix = info.get("fix")
    return f"{what} ({head}{f'; {fix}' if fix else ''}): {tail[:200]}"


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
                if getattr(e, "_gl_tool", None):  # glab or gh said no: its cause and fix, not a traceback (diag.py's hook)
                    e._gl_cause = scan_cause(e, info or scan_failure(e)).replace("↻", "scan again")  # type: ignore[attr-defined]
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
                _, v = orchestrate.fork_entry(r, card)
                if not v:
                    continue
                v = orchestrate._with_auto_id(v, records)  # an undone automatic answer: its re-ask is the question
                why = v.get("why") or "greenlight asked what to do next"
                decision = orchestrate.fork_record(v, records) or {}
                left = orchestrate.fork_answer(v, records)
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
    if not isinstance(forks, dict) or not forks:
        return False
    fork_key, cached = orchestrate.fork_entry(row, card)
    if not (isinstance(cached, dict) and cached.get("done") and cached.get("choice") == orchestrate.FORK[-1]):
        return False
    cached = orchestrate._with_auto_id(cached, records)
    if orchestrate.fork_superseded(row, cached, records, card=card, s=fork_key):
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
        print(scan_cause(e, what="adopt plan failed"), file=sys.stderr)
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


def _unknown_server(path):
    """What to add to config.json when a repo's remote is on a server greenlight doesn't know, else None: its MRs never show."""
    host, _ = ade_common.parse_remote_url(ade_common._primary_remote_url(path))
    if not host or forge_for_host(host):
        return None
    return (f"{host} isn't a server Greenlight knows, so its pull or merge requests won't show. If it's your own GitLab or "
            f'GitHub, add "forges": {{"{host}": "gitlab"}} (or "github") to {STATE / "config.json"}')


def no_origin(path):
    """What to do when a clone has remotes but none called origin, or one it fetches no branches from, else None: its MRs show,
    but push, cleanup and adopt use origin's branches."""
    names = ade_common.git(path, "remote").split()
    if "origin" in names and not ade_common.git(path, "config", "--get-all", "remote.origin.fetch"):  # `git clone --bare` sets none
        return ("it's a clone that fetches no branches from origin, which Greenlight compares and cleans up with: run "
                "`git config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'` and `git fetch origin` in it")
    if not names or "origin" in names:
        return None
    called = f"its remote is called {names[0]}" if len(names) == 1 else f"none of its remotes ({', '.join(names)}) is called origin"
    return (f"{called}, but Greenlight pushes, fetches and cleans up through origin: rename the one you push to with "
            f"`git remote rename {names[0] if len(names) == 1 else '<name>'} origin`")


def repo_hints(path):
    """What a repo just added still needs before all of greenlight works in it."""
    return [h for h in (_unknown_server(path), no_origin(path)) if h]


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
                print(f"added {(repo := ade_basement.register(p))}")
                for hint in repo_hints(repo):
                    print(f"  {hint}")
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
    if cleaned[:2] != ["agent", "launch"]:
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


def _ade_wants_help(raw_args):
    if not raw_args or raw_args[0] == "help":
        return True
    args = iter(raw_args)
    for a in args:
        if a == "--":
            return False
        if a in ("--help", "-h"):
            return True
        if a.startswith("--") and "=" not in a and (a[2:] in ade_common.VALUE_FLAGS or a == "--change"):  # --change: stripped by without_change
            next(args, None)
    return False


def _name_session(out):
    """`ade terminal read`'s answer with the session its pane is in: Chief and its app know a terminal by that, not by a pane's number."""
    import ade_basement  # noqa: PLC0415 - only this call needs it
    t = out.get("terminal") if isinstance(out, dict) else None
    if isinstance(t, dict) and t.get("handle"):
        with contextlib.suppress(RuntimeError, subprocess.SubprocessError):  # gone since, or slow: its rows still stand
            t["session"] = ade_basement.tmux("display-message", "-p", "-t", t["handle"], "#{session_name}").strip()


def _run_ade_cli(raw_args):
    if _ade_wants_help(raw_args):
        print(ade.HELP)
        return
    if why := create_refused(raw_args):
        print(why, file=sys.stderr)
        sys.exit(3)
    os.environ.pop("GREENLIGHT_REQUEST", None)  # not for the ADE: a tmux server started here would hand it to every pane
    os.environ.pop("GREENLIGHT_REQUEST_FILE", None)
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
            if list(rewritten[:2]) == ["terminal", "read"]:
                _name_session(out)
        except ade.Usage as e:  # a mistyped call (an agent's, usually): say what's missing, not a traceback
            print(f"greenlight.py ade: {e}", file=sys.stderr)
            sys.exit(2)
        except RuntimeError as e:  # an expected refusal or failure: a JSON error, not an uncaught traceback
            out = {"error": str(e) or type(e).__name__}
        if isinstance(out, dict):
            if blocked and not out.get("error"):
                out["error"] = blocked
            elif meta and out.get("terminal"):
                out.update(meta)
    print(json.dumps(out, indent=1))
    if isinstance(out, dict) and out.get("error"):  # done in part (native: made, but its agent didn't start)
        sys.exit(1)


# what these take, for the usage line when some of it is missing
NEEDS = {"note": ("<workspace>", "<text>"), "resolve": ("<key>", "[why]"), "history": ("<workspace>",),
         "signoff": ("<project>", "<iid|@branch>", "<stage>")}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if len(sys.argv) - 2 < sum(a.startswith("<") for a in NEEDS.get(cmd, ())):
        usage_error(f"usage: greenlight.py {cmd} {' '.join(NEEDS[cmd])}")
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
        os.environ.pop("GREENLIGHT_REQUEST_FILE", None)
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
        phone_origin.refuse()
        _ensure_state_dir()
        with (STATE / "signoffs.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            so = signoffs()
            k = f"{sys.argv[2]}{sys.argv[3]}" if sys.argv[3].startswith("@") else f"{sys.argv[2]}#{sys.argv[3]}"
            so[k] = sorted(set(so.get(k, [])) | {sys.argv[4]})
            from _gl import state_io  # noqa: PLC0415
            state_io.set_aside(STATE / "signoffs.json")  # damaged, it read as empty
            tmp = (STATE / "signoffs.json").with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(so, indent=1))
            os.replace(tmp, STATE / "signoffs.json")
        return
    if cmd == "verify":  # greenlight.py verify <project> <iid> <pass|fail|uncertain|reset> --sha S [--summary T] ...
        phone_origin.refuse()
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


def _reportable(res):
    """A saved scan less each row the report or the list can't show (one broken by hand)."""
    return res | {"rows": [r for r in res.get("rows") or [] if _showable(r)]}


def _saved_for_report(gone=None):
    """The last full scan, less the workspace `gone` names, for a report nothing was scanned for. When a saved row can't be
    shown, a full scan is run instead, so its workspace isn't missing; if that fails, the rows that can be shown."""
    saved, whole = _saved_scan()
    if whole and all(map(_showable, saved["rows"])):
        return (_drop_workspace_from_last(gone) if gone else None) or saved
    try:
        return scan_cli("report")
    except Exception as e:  # noqa: BLE001 - offline, say: part of a report is better than none
        print(f"greenlight.py: last.json is damaged and a new scan failed ({type(e).__name__}): some workspaces may be missing", file=sys.stderr)
        return _reportable((_drop_workspace_from_last(gone) if gone else None) or _saved_scan()[0])


def no_workspaces():
    """What an empty scan prints: silence would read as a broken setup, and this is a new user's first scan."""
    import ade_basement  # noqa: PLC0415
    if not ade_basement.saved():
        return "no repos yet: `greenlight.py repos add <path>` registers one"
    return ("no workspaces yet: each worktree of a registered repo is one, once the repo has a GitHub or GitLab remote or the worktree has a goal. "
            "Make one with `wt switch --create <branch>` in the repo")


def scan_main(argv):
    """scan / report / precheck (or no argument): scan, then print, report or gate on the result."""
    cmd, opts = scan_args(argv)
    gone = False
    try:
        res = scan_cli(cmd, workspace=opts["workspace"], reuse=not opts["fresh"])
    except WorkspaceNotFound as e:  # --workspace named nothing scannable
        print(f"greenlight.py: {e}", file=sys.stderr)
        if cmd != "report" or not (STATE / "last.json").exists():
            sys.exit(2)
        res, gone = _saved_for_report(None if e.ambiguous else opts["workspace"]), True
    if cmd == "precheck":
        precheck_cli(res)
    if cmd == "report":
        out = STATE / "report.html"
        if opts["workspace"] and not gone:  # a one-row rescan was merged into last.json: the report still covers every workspace
            res = _reportable(_saved_scan()[0] or res)
        out.write_text(report(res))
        print(out)
        return
    if opts["json"]:
        print(json.dumps(res, indent=1))
        return
    if not res["rows"]:
        print(no_workspaces())
    for r in res["rows"]:
        mr = r["mr"].get("ref") or f"!{r['mr']['iid']}" if r.get("mr") else "-"
        print(f"{r['next']['owner']:10} {r['next']['step']:12} {mr:6} {r['name'][:40]:40} {r['next']['action'][:90]}")


if __name__ == "__main__":
    diag.install("greenlight")
    main()
