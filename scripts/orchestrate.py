#!/usr/bin/env python3
"""The deterministic orchestrator: one greenlight run as a Python state machine instead of an LLM session.

    orchestrate.py tick [--json] [--workspace <path>]
                                    adopt → scan/report → state cards → next.cmd → goal backfill → dispatch → cleanup
    orchestrate.py plan [--json] [--workspace <path>]
                                    the same decisions from the last scan, nothing run (no adopt, scan, cleanup or decide calls)

Each phase is the same step SKILL.md describes, done the same way:
  auth       System One's model failing its login for 15 min (decide.auth_outage), checked first and again at the end:
             one `@auth-outage:` ping, resolved once a call answers again (`decide.py test` counts) or after 2 h with no
             failure (phase_auth)
  adopt      `adopt.py apply` (workspaces for open MRs that have none)
  intake     with config intake.enabled: `intake.py poll` (workspaces for allowlisted, tagged tracker issues) before the scan,
             `intake.py sync` (the ticket hears its MR opened / merged, once each) after it
  scan       `greenlight.py report` (last.json + report.html; it closes stale pings)
  cards      ws_state.observe() on every row: the handoff card, updated at each transition
  unpark     parking.run(): a "(parked)" workspace that needs you loses that mark, back on the floor and in the next scan's work
  ci         ci_intel.phase(): classify red ci_green rows' failed jobs (bounded log fetches), record verified flakes;
             in the plan, ci_intel.gate() holds rows behind one grouped `@ci-outage:` ping or retries an infra failure /
             verified flake once per (sha, job) instead of dispatching an agent (never on a verified or audit stage)
  next.cmd   a `greenlight` row's `next.cmd`, run exactly (glab/gh only; a merge is skipped when the goal says
             hold). A stacked MR whose parent merged is retargeted here
             (auto_stack), and its cascade rebase is the next scan's `no_conflicts` agent step (stacks.py)
  backfill   an MR row with no goal gets "Merge !N: <title>" / "Review !N: <title>" (+ --gitlab-mr when Orca has no link),
             carrying "keep draft" / "hold" from the old comment
  radar      overlapping sibling workspaces (conflict_radar.py, on the scan's rows): the further-along acts first, a
             stacked child waits while an agent still changes its base, and every brief warns about overlaps
  dispatch   an `agent` row with no agent on it gets one, launched with a templated brief: the repo's own prompt for the
             step (prompts/ci|conflicts|threads.md, as the dashboard's buttons), else a /goal brief (goal, lifecycle file,
             next action, MR, the lifecycle's Rules verbatim), and always the workspace's state card. The agent is
             next.agent or config agents[0]; on a usage limit the next one takes it with the card and a handoff note.
  cleanup    `cleanup.py apply`
`tick --workspace <path>` is a micro-tick (microtick.py queues them on an agent stopping, CI finishing, an answer): the same
scan, then cards, me, plan and act for that one workspace only; adopt is left to the scheduled tick, and cleanup too
unless that scan found the workspace finished (merged or closed).
It shares orchestrate.lock with the scheduled tick and exits 75 when that lock is held, so the queue retries it.
The only judgment calls go to decide.py (System One), and only at ambiguous forks: a step that an earlier dispatch
didn't move (same step at the same commit, or the step's third dispatch), or a free-form goal an agent has already
worked on. decide.choice picks redispatch / next agent / ask the user; below config orchestrator.min_confidence
(default 0.75), or with decide.py's local fallback, it asks the user (one ping, `@stuck:<ws>`). Each fork is judged
once per situation (cached in the card). `me`, parked, working, ci, reviewers, author and dependency rows are left alone,
as in SKILL.md. Every mutation is logged to log.jsonl and the workspace's history.

config.json "orchestrator": {"max_dispatch": 5, "min_confidence": 0.75}, plus guardrails.py's max_concurrent_agents (a fleet-wide
cap on live agents), quota_throttle_pct (background headroom per harness) and watchdog_minutes / watchdog_action (stalled
agents); config.json "routing" picks the agent and model per step and repo (guardrails.py's docstring has the shapes).
"""
import contextlib
import fcntl
import hashlib
import uuid
import urllib.parse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import asks  # noqa: E402
import bins  # noqa: E402
import ci_intel  # noqa: E402
import conflict_radar  # noqa: E402
import diag  # noqa: E402
import greenlight  # noqa: E402
import fullsend  # noqa: E402
import guardrails  # noqa: E402
import harness  # noqa: E402
import parking  # noqa: E402
import safety_prompts  # noqa: E402
import subscriptions  # noqa: E402
import update  # noqa: E402
import ws_state  # noqa: E402
import yolo  # noqa: E402
from orch import briefs as _orch_briefs  # noqa: E402
from orch import context as _orch_ctx  # noqa: E402
from orch import executor as _orch_exec  # noqa: E402
from orch import guards as _orch_guards  # noqa: E402
from orch import phases as _orch_phases  # noqa: E402
from orch import planner as _orch_planner  # noqa: E402
from orch.context import (  # noqa: E402
    AGENT_TOKENS,
    AUTH_FIX as AUTH_FIX,
    BUSY_LAUNCH_RE as _BUSY_LAUNCH_RE,
    FIX_KIND,
    FORK,
    GATE_BUDGET,
    LOCAL_HOLDS,
    LOCK_BUSY,
    MAX_AUTO_ATTEMPTS,
    MAX_SAME_STEP,
    MERGE,
    REJUDGE_EVERY,
    REJUDGE_TRIES,
    STARTED_KIND_RE as STARTED_KIND_RE,
    STARTED_RE as STARTED_RE,
    STEP_WENT,
    TICK_GATE_BUDGET,
)
from orch.briefs import (  # noqa: E402
    BRIEF,
    FULL_SEND_RULE as FULL_SEND_RULE,
    LOST_STEP_QUESTION,
    NO_PUSH_LINES,
)

HERE = Path(__file__).resolve().parent
from _gl import paths as _paths
from _gl import config_store as _config_store

OPTS = dict(_orch_ctx.DEFAULT_OPTS) | _config_store.orchestrator_opts(greenlight.CONFIG.get("orchestrator"))


def _log_file() -> Path:
    return globals().get("LOG") or _paths.state_path("log.jsonl")


def __getattr__(name: str):
    if name == "LOG":
        return _paths.state_path("log.jsonl")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
TICK_LOCK_FD = None  # inherited by each mutating child so a killed parent cannot release the tick lock early
GITHUB_LIMITED = re.compile(r"its hourly limit resets at ([^,]+),")  # greenlight.py's own words (_class_fix): GitHub refused, and until when
_gate_deadline = None  # this tick's: set by the first local_gate_failure


def _brief_rules(doc, full_send=False):
    return _orch_briefs.brief_rules(doc, full_send=full_send, yolo=yolo.on())


def _lifecycle_ref(doc):
    return _orch_briefs.lifecycle_ref(doc)


def _custom_hint(doc):
    return _orch_briefs.custom_hint(doc, builtin_steps=greenlight.BUILTIN)


def _min_confidence():
    """Live orchestrator.min_confidence from config.json, falling back to OPTS['min_confidence']."""
    live = fullsend.min_confidence(default=None)
    if live is not None:
        return live
    v = fullsend.valid_confidence(OPTS.get("min_confidence"))
    return fullsend.DEFAULT_MIN_CONFIDENCE if v is None else v


def _triage_rig_min(thresh=None):
    """Effective rig-only confidence bar for fullsend_triage: Balanced (0.75) keeps TRIAGE_RIG_MIN (0.5);
    Cautious (> 0.75) raises it to match; lower thresholds lower it down to 0.0 in YOLO mode."""
    t = _min_confidence() if thresh is None else thresh
    if t > fullsend.DEFAULT_MIN_CONFIDENCE:
        return t
    return min(TRIAGE_RIG_MIN, t)


def _released_by_dial(r, cached, answered, generation):
    """True when lowering the Full send confidence dial clears a cached confidence-only fork hold.
    Excludes pre-handoff verdicts (stale_for_full_send must re-judge those on the Full send model first)."""
    if (not generation or not cached or answered or cached.get("human_only") or cached.get("awaiting_nonagent")
            or cached.get("choice") != FORK[-1] or stale_for_full_send(r, cached, answered)):
        return False
    picked, conf = cached.get("picked"), fullsend.valid_confidence(cached.get("confidence"))
    provider = str(cached.get("provider") or "local")
    if (picked not in (FORK[0], FORK[1]) or conf is None
            or provider in ("rule", "user", "auto", "deadline") or provider.startswith(("local", "decide error"))):
        return False
    return conf >= _min_confidence()


def decide_choice(state, question, options, context="", model=None):
    """decide.choice (scripts/decide.py, System One) when it's there, else its contract's local low-confidence answer.
    model: ask that model instead of System One's (a full-send workspace's calls)."""
    try:
        import decide as _decide
        decide_mod: Any = _decide
    except ImportError:
        decide_mod = None
    if decide_mod is not None:
        try:
            return decide_mod.choice(state, question, options, context=context, **({"model": model} if model else {}))
        except Exception as e:  # noqa: BLE001 - a backend error is a non-answer, never a crash
            err = f"decide error: {str(e)[:120]}"
    else:
        err = None
    p = round(1 / len(options), 3)
    return {"choice": options[-1], "index": len(options) - 1, "probs": {o: p for o in options}, "confidence": p,
            "provider": err or "local"}


KNOWN_STEPS = frozenset(greenlight.BUILTIN) | {"plan", "parked", "done", "automation", "goal", "freeform", "review", "error"}


def _dispatch_diag(entry, row):
    """A dispatch's attribution for diag.py bench: the agent it went to (from `did`), and the row's repo and worktree, hashed."""
    words = str(entry.get("did") or "").split(" ")
    agent = words[1] if len(words) > 1 and words[0] == "dispatched" and words[1] in AGENT_TOKENS else None
    model = guardrails.model_token(entry.get("model")) if agent else None  # which model it ran on: "default" for the harness's own
    sub_h = diag.h(entry["subscription"]) if agent and entry.get("subscription") not in (None, "default") else None
    if not row:
        return {"harness": agent, "model": model, **({"sub_h": sub_h} if sub_h else {})}
    path, iid = row.get("path"), (row.get("mr") or {}).get("iid")
    return {"harness": agent, "model": model, **({"sub_h": sub_h} if sub_h else {}), "repo_h": diag.h(row.get("project")), "wt_h": diag.h(os.path.realpath(path)) if path else None,
            "mrid_h": diag.h(f"{row.get('project')}#{iid}") if iid else None}  # as greenlight.py's verify event hashes its MR


def log(entry, row=None):
    """One log.jsonl line. With its scan row it names the repo too: two repos can each have a workspace of one name."""
    if row and row.get("project"):
        entry = {"repo": row["project"]} | entry
    _orch_ctx.append_log_jsonl(_log_file(), entry)
    raw_step = entry.get("step")
    if raw_step is None or raw_step in KNOWN_STEPS:
        step_tok, step_h = raw_step, None
    else:
        step_tok, step_h = "custom", diag.h(raw_step)
    diag.event("orch", did=str(entry.get("did") or "").split(" ")[0], ws_h=diag.h(entry.get("ws")), mr_h=diag.h(entry.get("mr")),
               ok=entry.get("ok"), step=step_tok, step_h=step_h, **_dispatch_diag(entry, row))


def ref_of(r):
    mr = r.get("mr") or {}
    return mr.get("ref") or (greenlight.ref(r.get("forge") or mr.get("forge"), mr["iid"]) if mr.get("iid") else "")


def _merge_ref(ref, cmd):
    return _orch_ctx.merge_ref_from_cmd(ref, cmd, format_ref=greenlight.ref)


def contract(r):
    return ws_state.contract(r)


def head(r):
    p = r.get("path") or ""
    if not os.path.isdir(p):
        return ""
    out = subprocess.run(["git", "-C", p, "rev-parse", "HEAD"], capture_output=True, text=True)
    return out.stdout.strip()


def current_mr_state(r):
    mr = r.get("mr") or {}
    if not mr.get("iid"):
        return None
    live = greenlight.mr_details(r["project"], mr["iid"], r["forge"])
    candidate = greenlight.release_milestone(r["project"], r["forge"]) if not live.get("milestone") and "milestone" in greenlight.lifecycle(r["project"])[1] else None
    nxt = greenlight.evaluate(r, live, candidate)
    threads = (hashlib.sha1(json.dumps(sorted(greenlight.thread_line(d) for d in greenlight.unresolved(live))).encode()).hexdigest()[:12]
               if (r.get("mr") or {}).get("threads_fingerprint") is not None else None)
    approved = live.get("approved") if (r.get("mr") or {}).get("approved") is not None else None
    return {"sha": live.get("sha"), "target_branch": live.get("target_branch"), "step": nxt["step"], "owner": nxt["owner"],
            "action": nxt["action"], "threads_fingerprint": threads, "approved": approved,
            "milestone_cmd": nxt.get("cmd") if nxt["step"] == "milestone" else None}


def scanned_mr_state(r):
    nxt = r.get("_base_next") or r["next"]
    mr = r.get("mr") or {}
    return {"sha": mr.get("sha"), "target_branch": mr.get("target_branch"),
            "step": nxt["step"], "owner": nxt["owner"], "action": nxt["action"],
            "threads_fingerprint": mr.get("threads_fingerprint"), "approved": mr.get("approved"),
            "milestone_cmd": nxt.get("cmd") if nxt["step"] == "milestone" else None}


def branch_has_open_mr(r):
    """A free-form dispatch needs a fresh scan when a request opened after its scan."""
    head_repo = greenlight._row_head_repo(r) if r["forge"] == "github" else ""
    for branch in {r["branch"], greenlight.lookup_branch(r)[0]}:  # never the default branch: a fork's open main isn't ours
        if r["forge"] == "github":
            if head_repo:
                hits, truncated = greenlight._forge.gh_find_fork_prs(
                    r["project"], branch, head_repo, states=("OPEN",), first_only=True, gl=greenlight._SELF,
                )
                if truncated or any(greenlight._forge.gh_matches_head_repo(p, head_repo) for p in hits):
                    return True
                continue
            hits = greenlight.gh("pr", "list", "-R", r["project"], "--head", branch, "--state", "open", "--json", "number")
        else:
            query = urllib.parse.urlencode({"source_branch": branch, "state": "opened", "per_page": 1})
            hits = greenlight.gl(f"projects/{greenlight.pid(r['project'])}/merge_requests?{query}")
        if hits:
            return True
    return False


def _terminals_for(r):
    """Fetch terminals for workspace r on the native backend."""
    if r.get("path"):
        import ade_basement
        return ade_basement.terminals(worktree=r["path"])
    return greenlight.orca("terminal", "list", "--limit", "10000")["terminals"]


def _active_agents(live):
    return _orch_guards.active_agents(live)


def active_agent_blocks(live, r, rate_limit_handoff=False):
    return _orch_guards.active_agent_blocks(
        live, r, rate_limit_handoff=rate_limit_handoff,
        terminals_fn=_terminals_for, screen_fn=greenlight.screen, sure_threshold=greenlight.SURE,
    )


def merge_agent_blocks(live, r, *, allow_verified_ready=False):
    return _orch_guards.merge_agent_blocks(
        live, r, allow_verified_ready=allow_verified_ready,
        terminals_fn=_terminals_for, screen_fn=greenlight.screen,
        pass_verdict_fn=greenlight._pass_verdict_in_session, sure_threshold=greenlight.SURE,
    )


_UNSET = object()


def _verified_push_turn(r):
    """True when a `verified` row will run a push-only turn rather than a fresh verifier."""
    if (r.get("next") or {}).get("step") != "verified":
        return False
    verify = (r.get("mr") or {}).get("verify") or {}
    if verify.get("push"):
        return True
    if verify.get("phase") == "fix" or (fullsend.is_member(r) and not open_question(r)) or not may_push(r):
        return False
    ahead = local_ahead(r)
    return bool(ahead and ahead[1])


def _push_head_cleared(r):
    """True only when git confirms zero commits ahead of the PR head (at or behind it).
    Diverged branches, missing PR heads, and git errors return False (fail closed)."""
    path, sha = r.get("path"), (r.get("mr") or {}).get("sha")
    if not path or not sha or not os.path.isdir(path):
        return False
    import local_gates  # noqa: PLC0415
    out = local_gates._git(path, "rev-list", "--count", f"{sha}..HEAD")
    return out is not None and out.strip() == "0"


def _push_pr_sha(d):
    _, _, at = str(d.get("sig") or "").partition("@")
    return at.split(":", 1)[1] if ":" in at else at


def _same_sha(a, b):
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def _legacy_push_only_dispatches(card, key):
    """True when `key` is a `verified@<sha>` key whose recorded dispatches are all legacy `role='push'`."""
    if not key.startswith("verified@"):
        return False
    prior = [d for d in card.get("dispatches") or [] if d.get("sig") == key]
    return bool(prior) and all(d.get("role") == "push" for d in prior)


def _is_push_only_fork(card, key):
    """True when `card['forks'][key]` is a push-caused fork stored at `verified@<sha>`
    (either an explicit `push_fork` from a dirty/diverged push or an untagged legacy push-only fork)."""
    forks = card.get("forks") or {}
    v = forks.get(key)
    if not (key.startswith("verified@") and isinstance(v, dict)):
        return False
    if v.get("push_fork"):
        return True
    return _legacy_push_only_dispatches(card, key) and not v.get("for_verify")


def legacy_push_fork_key(card, s, pr_sha=""):
    """When `s` is a `verified-push@` turn and `card` holds a push-only fork at `verified@<pr>`, return that key."""
    if not (s.startswith("verified-push@") and pr_sha):
        return None
    legacy = f"verified@{pr_sha}"
    return legacy if _is_push_only_fork(card, legacy) else None


def legacy_push_fork_cleared(r, card, key):
    """True when `key` is a push-only fork at `verified@<sha>` and git confirms zero commits ahead."""
    return bool(key) and _is_push_only_fork(card, key) and _push_head_cleared(r)


def _spend_bridged_fork(card, source):
    """Drop the `verified@<pr>` verdict a push turn launched on (`source`, from _load_cached_fork): one "dispatch again" is
    one launch, not one for every later commit, nor one that outranks a later answer about the push."""
    if source and (card["forks"].get(source["key"]) or {}).get("ts") == source["ts"]:
        card["forks"].pop(source["key"])


def _carries_over(v):
    """A verdict that is still about its question: unanswered, or a Full send re-judge of it that no launch has taken yet."""
    return isinstance(v, dict) and (v.get("choice") == FORK[-1] or bool(v.get("rejudged") and not v.get("done")))


def fork_entry(r, card, *, s=None):
    """Return `(fork_key, verdict)` for row `r`, bridging legacy/push forks at `verified@<pr>` while ahead,
    parked `verified@<pr>` forks while a clean local commit flips `sig()` to `verified-push@`, and
    `verified-push@<local>:<pr>` forks if `sig()` flips back to `verified@<pr>` while `<local>` stays ahead."""
    forks = card.get("forks") if isinstance(card, dict) else None
    if not isinstance(forks, dict) or not forks:
        return None, None
    cur = sig(r) if s is None else s
    if cur in forks:
        return cur, forks[cur]
    pr_sha = (r.get("mr") or {}).get("sha") or ""
    if legacy := legacy_push_fork_key(card, cur, pr_sha):
        return legacy, forks[legacy]
    if cur.startswith("verified-push@") and pr_sha:
        base = f"verified@{pr_sha}"
        if _carries_over(forks.get(base)):
            return base, forks[base]
    if cur.startswith("verified@") and pr_sha and may_push(r) and any(k.startswith("verified-push@") for k in forks):
        local = head(r)
        if local and local != pr_sha:
            push_key = f"verified-push@{local}:{pr_sha}"
            v = forks.get(push_key)  # the same commit: any verdict no launch has taken still holds
            if isinstance(v, dict) and (v.get("choice") == FORK[-1] or not v.get("done")):
                return push_key, forks[push_key]
    return None, None


def _same_situation(d, s, pr_sha=""):
    """Whether dispatch `d` represents situation `s`, keeping push-only turns separate from fresh verifiers
    (including legacy cards where push turns were recorded under `verified@<sha>` with `role='push'`)."""
    if s.startswith("verified-push@"):
        if d.get("sig") == s:
            return True
        return bool(pr_sha and d.get("role") == "push" and d.get("sig") == f"verified@{pr_sha}")
    if d.get("sig") != s:
        return False
    return not (s.startswith("verified@") and d.get("role") == "push")


def _dispatch_moved_on(d, r, dispatches, *, cleared=_UNSET):
    """Whether dispatch `d` moved on or had its push precondition resolved (commit landed or confirmed dropped)."""
    if ws_state.moved_on(d, r, dispatches):
        return True
    if ws_state.is_verified_push(d):
        if not may_push(r):
            return True
        return _push_head_cleared(r) if cleared is _UNSET else bool(cleared)
    if ws_state.is_verified_publish(d) and fullsend.is_member(r):
        return fullsend.relation(r) in ("synchronized", "behind")
    return False


def _verified_push_drifted(r, a):
    """True when a verified turn's local-push state changed between plan() and act_one().
    An interrupted launch (`pending_sig`) only asks, so the commit it left ahead of the PR holds nothing back."""
    if a.get("publish") or a.get("repair_push") or (r.get("next") or {}).get("step") != "verified":
        return False
    planned = str(a.get("sig") or "")
    live = sig(r)
    if (planned.startswith("verified-push@") or live.startswith("verified-push@")) and live != planned:
        return True
    return bool(not a.get("pending_sig") and fullsend.is_member(r) and not open_question(r) and may_push(r) and local_ahead(r))


def sig(r):
    """The situation a dispatch is for: the step at a commit (a free-form goal: the goal itself)."""
    nxt = r["next"]
    if nxt["step"] == "freeform":
        return f"freeform:{ws_state.digest(r.get('goal') or '')}"
    step = nxt["step"]
    pr_sha = (r.get("mr") or {}).get("sha") or ""
    if _verified_push_turn(r):
        local = head(r)
        if local and pr_sha and local != pr_sha:
            return f"verified-push@{local}:{pr_sha}"
        return f"verified-push@{pr_sha or local}"
    if step == "verified" and ((r.get("mr") or {}).get("verify") or {}).get("phase") == "fix":
        step = "verified-fix"  # the builder fixing a verdict at this commit is a new situation, not a repeat of the verifier that gave it
    return f"{step}@{pr_sha or head(r)}"


def ci_jobs(r):
    """Which run failed: a re-run's jobs get new ids (GitLab) or run URLs (GitHub). '' when none are listed."""
    keys = sorted(str(j.get("id") or j.get("url") or j.get("name")) for j in (r.get("mr") or {}).get("failed_jobs") or []
                  if isinstance(j, dict))
    return ws_state.digest(" ".join(keys)) if keys else ""


def ci_mark(r):
    """The CI run a ci_green dispatch or fork verdict is about: {} for any other step, or when no failed jobs are listed."""
    return {"ci": c} if r["next"]["step"] == "ci_green" and (c := ci_jobs(r)) else {}


def ci_superseded(r, f, records):
    """An automatic fork verdict on a CI run that has since been re-run: the new failure is judged afresh, not held by the old
    one. Never a verdict the user gave or answered, or one from before verdicts kept their run (no `ci`)."""
    if not f or not f.get("ci") or _human_verdict(f, records):
        return False
    return bool((c := ci_jobs(r)) and c != f["ci"])  # f is keyed by sig(r): a ci_green verdict


def fork_superseded(r, f, records, *, allow_conflict_reset=True, card=None, s=None):
    if f and card and s and legacy_push_fork_cleared(r, card, s):
        return True
    if f and f.get("conflict_target") and _conflict_turn(r) and fullsend.is_member(r):
        if not allow_conflict_reset:
            return False
        target = fullsend.conflict_target(r)
        return bool(target and target != f["conflict_target"] and not _human_verdict(f, records))
    return ci_superseded(r, f, records)


def drop_superseded(r, s, f, card):
    """A superseded verdict: close its question, then drop it. False, keeping the verdict for the next tick, when the user
    answered its question since the tick read the journal (checked after the close, which never closes an answered one), the card changed,
    or a write failed."""
    try:
        is_push_fork = _is_push_only_fork(card, s)
        if is_push_fork and not _push_head_cleared(r):
            return False
        if f.get("ping_key") in greenlight.pinged():
            reason = ("the unpushed commit was dropped; ready to verify" if is_push_fork else
                      "the conflict target changed" if f.get("conflict_target") else
                      "the CI run it asked about was re-run and failed again: a new situation")
            greenlight.resolve(f["ping_key"], reason)
        if not is_push_fork and _human_verdict(f, ws_state.decision_records()):
            return False
        return set_fork(r["card"], s, None, ws_state.fork_token(card))
    except Exception:  # noqa: BLE001 - the outbox or the card couldn't be written: the verdict stays, so the next tick retries
        return False


def keyed(rows, migrate=True):
    return ws_state.keyed(rows, migrate=migrate)


def _fork_reason(r, card, s):
    """Return `(why, push_fork)` for dispatch judgment: `push_fork` is True when `s` is `verified@<pr>`
    but the reason is an unresolved dirty/diverged push turn at that PR head."""
    step = r["next"]["step"]
    pr_sha = (r.get("mr") or {}).get("sha") or ""
    ci = ci_mark(r).get("ci")
    # a CI fix that re-ran its jobs keeps the head: a re-run that failed again is new, not a repeat (MAX_SAME_STEP still bounds it)
    same = [d for d in card["dispatches"] if _same_situation(d, s, pr_sha) and not (ci and d.get("ci") and d["ci"] != ci)
            and not ws_state.died_on_quota(d, r, card["dispatches"])]  # a run that ran out of quota proved nothing about the situation
    nxt_agent = r["next"].get("agent")
    if same and "out of tokens" in r["next"]["action"] and nxt_agent and nxt_agent not in {d["agent"] for d in same}:
        return None, False  # the agent we sent hit its limit mid-task: the next one takes it (SKILL.md), no judgment needed
    if same:
        return f"a {same[0]['agent']} dispatch for this same situation ({s}) didn't move it", False
    has_vpush = step == "verified" and any(ws_state.is_verified_push(d) for d in card["dispatches"])
    cleared = _push_head_cleared(r) if has_vpush else _UNSET
    if has_vpush and s.startswith("verified@") and may_push(r) and not cleared:
        stuck_push = [d for d in card["dispatches"]
                      if ws_state.is_verified_push(d) and _same_sha(_push_pr_sha(d), pr_sha)
                      and not ws_state.moved_on(d, r, card["dispatches"])
                      and not ws_state.died_on_quota(d, r, card["dispatches"])]
        if stuck_push:
            return f"a {stuck_push[0]['agent']} dispatch for this same situation ({stuck_push[0]['sig']}) didn't move it", True
    if sum(d.get("step") == step and not _dispatch_moved_on(d, r, card["dispatches"], cleared=cleared)
           and not ws_state.died_on_quota(d, r, card["dispatches"])
           for d in card["dispatches"]) >= MAX_SAME_STEP - 1:
        return f"{MAX_SAME_STEP - 1} dispatches for step {step} haven't passed it", False
    return None, False


def fork(r, card, *, s=None):
    """Why this dispatch needs judgment, or None when it's mechanical."""
    return _fork_reason(r, card, sig(r) if s is None else s)[0]


def _pin_push(r, text):
    return _orch_briefs.pin_push(text, r.get("_fs_generation") or fullsend.generation(r))


def _repair_brief(r, card, handoff):
    """A contract repair has its own builder assignment, independent of the current lifecycle step."""
    import prompt_store  # noqa: PLC0415
    greenlight.seed_row_main(r)
    doc = greenlight.lifecycle_doc(r["project"])
    mr, repair = r["mr"], r["_repair"]
    instruction = ("Check the existing local commits against the failure. Push only those commits if they fix it. "
                   "Do not change code or create another commit." if repair["push_only"] else
                   "Inspect the previous attempt and local changes first. Fix the contract failure and test the fix.")
    push = (_pin_push(r, prompt_store.PUSH_RULE) if repair["may_push"] else
            " Keep your fix local and report it. Do not push.")
    return (f"/goal Repair the diff for {mr.get('web_url') or ref_of(r)} at {mr['sha']} as the builder.\n"
            f"Original goal: {r.get('goal') or mr.get('title') or ''}\n"
            f"{repair.get('source', 'Diff re-review')} evidence: {repair['summary']}\n{instruction}{push}\n"
            "Stop after this repair. Do not record a verification verdict or merge. Independent verification follows.\n"
            f"{_orch_briefs.TEST_RIG_SAFETY_RULE}\n"
            f"Follow {_lifecycle_ref(doc)} and the repository rules.\n{doc.get('rules') or ''}{_repo_brief_note(r)}\n"
            f"{handoff}\n{ws_state.brief(card)}" + _lost_question(r))


def open_question(r):
    """The unanswered question this workspace's last agent asked, unless Full send already answers it (push approval)."""
    q = ((greenlight.asked().get(r.get("id")) or {}).get("q") or "").strip()
    return "" if not q or greenlight.push_only(q) else q


def _lost_question(r, any_state=False):
    """A question whose session ended unanswered goes to the next worker, whatever its turn is for.
    any_state: a new worker beside a finished one (a Center launch opens a new tab)."""
    if (not any_state and (r.get("agent") or {}).get("state") not in (None, "", "none")) or not (q := (greenlight.asked().get(r.get("id")) or {}).get("q")):
        return ""
    member = fullsend.is_member(r)
    if member and not open_question(r):
        return ""  # Full send answered that one: publishing is the authorized move
    if member and yolo.on():
        greenlight.mark_handed(r.get("id"))
        return f"\n\nThe last agent here ended on this question:\n> {q}\n{yolo.SAY}"
    greenlight.mark_handed(r.get("id"))  # a session started from now on that ends a turn without asking it answered it
    return ("\n\nThe last agent here stopped to ask the user this, and its session ended before an answer reached it:\n"
            f"> {q}\nIf the user's answer isn't in this brief, ask it again with the AskUserQuestion tool (agy: ask_question; in plain text, ending your last message on the question, if you have neither) and act on the answer"
            + (f".{LOST_STEP_QUESTION}" if member else "; don't guess."))


def _repo_brief_note(r):
    """The repo's own words for every dispatched agent: your per-repo prompts.dispatch override, else the repo's
    approved prompts.dispatch (or .greenlight/prompts/dispatch.md); "" for none."""
    proj = r.get("project")
    if not proj:
        return ""
    try:
        greenlight.seed_row_main(r)
        from _gl import repo_config  # noqa: PLC0415

        own_prompts = repo_config.override_for(greenlight.repo_main(proj), proj).get("prompts")
        if isinstance(own_prompts, dict) and isinstance(own_prompts.get("dispatch"), str):
            note = own_prompts["dispatch"].strip() or None
        else:
            note = greenlight.repo_prompt(proj, "dispatch")
    except Exception:  # noqa: BLE001 - a repo note never blocks a dispatch
        note = None
    return f"\n\nThe repo's notes for agents:\n{note}" if note else ""


def brief(r, card, handoff=""):
    """The templated dispatch prompt."""
    if head := r.get("_publish_rebase") or r.get("_publish_head"):
        return _orch_briefs.publish_brief(
            r, head_sha=head, generation=fullsend.generation(r),
            audit_script=greenlight.HERE / "audit.py", lost_question=_lost_question(r),
        )
    if r.get("_repair"):
        return _repair_brief(r, card, handoff)
    nxt, mr = r["next"], r.get("mr") or {}
    body = None
    if (kind := FIX_KIND.get(nxt["step"])) and mr:
        import prompt_store  # noqa: PLC0415 - the dashboard's own buttons' prompts, the user's per-repo ones included
        body = next((_fix_prompt(r, m) for m in prompt_store._effective_moves(r, full_send=fullsend.is_member(r)) if m["kind"] == kind), None)
        if body is not None and nxt.get("cascade") == "rebase":
            body = f"Stack cascade rebase: {nxt['action']}\nRun that rebase command (do not merge) so the merged parent's commits are dropped cleanly.\n\n{body}"
    if body is None:
        try:
            greenlight.seed_row_main(r)
            doc = greenlight.lifecycle_doc(r["project"]) if r.get("project") else {"file": "(no MR: free-form goal)", "rules": "", "stages": []}
        except Exception:  # noqa: BLE001
            doc = {"file": "(unknown)", "rules": "", "stages": []}
        extra = "".join(f"\nFailed job: {j.get('name')} ({j.get('stage')}): {j.get('url')}" for j in (mr.get("failed_jobs") or [])[:10])
        extra += "".join(f"\nThread: {t}" for t in (mr.get("todo_threads") or [])[:10])
        if nxt["step"] == "reviewed":
            extra += _review_round(r, mr)
        if nxt.get("cascade") == "rebase":
            extra += "\nStack cascade rebase: push the rebased branch with `audit.py gate push --execute --force-with-lease` after running tests."
        if (v := mr.get("verify") or {}).get("phase") == "fix":
            push_rule = ""
            if v.get("push"):
                import prompt_store  # noqa: PLC0415
                push_rule = prompt_store.PUSH_RULE
            extra += _orch_briefs.verify_fix_extra(v, push_rule=push_rule)
        body = BRIEF.format(goal=r.get("goal") or mr.get("title") or nxt["action"], name=r["name"], project=r.get("project"),
                            lifecycle=_lifecycle_ref(doc), custom_hint=_custom_hint(doc),
                            step=nxt["step"], action=nxt["action"], url=mr.get("web_url") or "(none yet)",
                            extra=_pin_push(r, extra), rules=_pin_push(r, _brief_rules(doc, fullsend.is_member(r))), repo_rules=(f"\n\nThe repo's standing rules:\n{doc['rules']}" if doc["rules"] else ""))
    body = _orch_briefs.with_test_rig_safety(body)
    body += _repo_brief_note(r)
    if fresh_verifier(r) and yolo.on(r):
        body += _orch_briefs.YOLO_VERIFIER_RULE.format(script=yolo.__file__)
    if nxt["step"] == "ci_green" and (card.get("ci_receipts") or {}):
        receipts = card["ci_receipts"]
        if any((rec := receipts.get(ci_intel.job_ref(j)[1])) and rec.get("status") in ("reserved", "unknown")
               for j in mr.get("failed_jobs") or []):
            body += ("\n\nA CI retry for this run may already have reached the forge. Check the live pipeline and job history. "
                     "Do not issue another retry for this run. Fix a confirmed code defect or report what remains unconfirmed.")
    overlap = conflict_radar.brief_warning(r.get("overlaps") if isinstance(r.get("overlaps"), list) else card.get("overlaps"))
    prebake_ctx = _tryout_prebake_context(r)
    if nxt["step"] == "freeform":
        body += ("\n\nIf the goal is already met and needs no change, say why in one line and record it, so greenlight retires "
                 f"the workspace instead of sending another agent: `python3 {shlex.quote(str(update.stable_script("greenlight.py", greenlight.__file__)))} "
                 f"ade worktree set --worktree id:{r.get('id')} --comment \"Goal met: <why>\"`.")
    return (body + _lost_question(r) + _intake_context(r) + (f"\n\n{prebake_ctx}" if prebake_ctx else "")
            + (f"\n\n{handoff}" if handoff else "") + (f"\n\n{overlap}" if overlap else "") + "\n\n" + ws_state.brief(card))


def _review_round(r, mr):
    """The `reviewed` step's scope: the first round reads the whole diff, a later one only what changed since the head the
    last round read (lifestage.py reviewed records it), so a fix round isn't billed for the whole PR again."""
    import lifestage  # noqa: PLC0415
    sha, target, iid = mr.get("sha") or "", mr.get("target_branch") or "", mr.get("iid")
    if not (sha and target and iid and r.get("project")):
        return ""
    scope = lifestage.review_scope(target, sha, lifestage.record("reviewed", {"name": f"{r['project']}#{iid}"}))
    cmd = shlex.join(["python3", str(update.stable_script("lifestage.py", lifestage.__file__)), "reviewed", r["project"], str(iid), sha, target])
    remote = greenlight.ade_common.base_remote_name(r.get("path"))
    return (f"\nReview scope (it wins over the step's \"whole diff\" for a later round): `git fetch {remote} {target} && git merge-base "
            f"{remote}/{target} {sha}` (it prints the base they read: keep it; if it prints nothing, stop and don't review), then give the "
            f"reviewers the step calls for {scope}, with that base in place of `<base>`, and the goal. "
            f"When you're done (fixes pushed, the PR lists what each reviewer found), record the head they read, not the one you "
            f"pushed, and that base, never one taken again now: `{cmd} <base>`.")


def _conflict_prompt(r, text):
    return _orch_briefs.conflict_prompt(
        text,
        generation=r.get("_fs_generation") or fullsend.generation(r),
        target=r["mr"]["target_branch"],
        sha=r["mr"]["sha"],
        fullsend_script=greenlight.HERE / "fullsend.py",
        base_remote=greenlight.ade_common.base_remote_name(r.get("path")),
    )


def _fix_prompt(r, m):
    if m["kind"] not in ("ci", "conflicts", "threads"):
        return m.get("auto") or m["prompt"]
    if held(r) or (r.get("mr") or {}).get("role") != "author" or r.get("_stale_forge"):
        return m["prompt"]
    member = fullsend.is_member(r)
    if member and not m.get("auto"):
        return m["prompt"]
    if m.get("own") and not member:
        return m.get("auto") or m["prompt"]
    import prompt_store  # noqa: PLC0415
    gates = prompt_store.FULL_SEND_AUTO if member else prompt_store.autorun_for(prompt_store._effective_autorun(), m.get("repo"), r.get("project"))
    g = gates.get(m["kind"])
    g = g if isinstance(g, int) and 0 <= g < len(prompt_store.AUTO[m["kind"]][1]) else 1
    text = m.get("auto") or prompt_store.auto_prompt(m["kind"], g, m["prompt"])
    for old, new in NO_PUSH_LINES if g else ():
        text = text.replace(old, new)
    if member and not r.get("next", {}).get("cascade"):
        if m["kind"] == "conflicts":
            return _pin_push(r, _conflict_prompt(r, text))
        text = _orch_briefs.apply_fullsend_push_note(text, fullsend_script=greenlight.HERE / "fullsend.py")
    return _pin_push(r, text) if member else text


def _tryout_prebake_context(r):
    return _orch_briefs.tryout_prebake_context(r)


def _intake_context(r):
    """The linked tracker ticket (intake.py), fenced as untrusted data, or ""."""
    if (greenlight.CONFIG.get("intake") or {}).get("enabled") is not True:
        return ""
    try:
        import intake  # noqa: PLC0415 - only when intake is on
        return intake.context(r)
    except Exception:  # noqa: BLE001 - a missing ticket context never blocks a dispatch
        return ""


def local_gate_failure(r, sha=None, phase="verify", target=None):
    """The lifecycle's local gates on this workspace's worktree (local_gates.py): the result when one failed, else None.
    Only while the worktree holds the commit being judged with no uncommitted edits to tracked files. Untracked files
    don't stop it (a gate's reports would switch the gates off for good); a failure names them for the builder. A gate that can't
    run at all or doesn't fit the tick's budget never stops the step it guards; one that edited files goes to the builder,
    who commits the edits (a formatter's) or reverts them, so the worktree is clean and gated again."""
    global _gate_deadline
    path, mr = r.get("path"), r.get("mr") or {}
    sha = sha or mr.get("sha")
    if not path or not os.path.isdir(path):
        return None
    try:
        import local_gates  # noqa: PLC0415
        if sha and local_gates.head_sha(path) != sha:
            return None
        if local_gates.dirty(path) is not False:  # uncommitted edits: a result would judge them, not the commit
            diag.event("local_gate", on=phase, result="dirty", ok=True)
            return None
        _gate_deadline = _gate_deadline or time.monotonic() + TICK_GATE_BUDGET
        budget = max(0.0, min(GATE_BUDGET, _gate_deadline - time.monotonic()))
        before = local_gates.untracked(path) or set()  # files already there: the gates can't have written them
        res = local_gates.run(path, r.get("project"), phase, target or mr.get("target_branch"), sha or "HEAD", budget=budget)
    except Exception:  # noqa: BLE001 - the verifier or the audit still runs: they check everything a gate would
        return None
    if res["ok"]:
        return None
    extra = sorted(before & (local_gates.untracked(path) or set()))
    if extra:  # not in the commit, but the gate saw them: a scratch file can be what failed
        res["failed"] = {**res["failed"], "untracked": extra[:10] + (["…"] if len(extra) > 10 else [])}
    return res


def local_ahead(r):
    """(commits, clean) when the workspace's branch is strictly ahead of the PR head, else None (at it, behind, diverged,
    or the head isn't here). A verifier pinned to the PR head can't see those commits, so they're pushed first.
    Clean means no edits to tracked files (they may be work in progress, so neither runs). Untracked files alone don't
    count: a failed local gate's report would otherwise stall it for good; the push turn moves them out or asks."""
    path, sha = r.get("path"), (r.get("mr") or {}).get("sha")
    if not path or not sha or not os.path.isdir(path):
        return None
    import local_gates  # noqa: PLC0415
    behind, ahead = map(int, (local_gates._git(path, "rev-list", "--left-right", "--count", f"{sha}...HEAD") or "0 0").split())
    return (ahead, local_gates.dirty(path) is False) if ahead and not behind else None


def may_push(r):
    """Full send authorizes the author's pushes independently of ordinary Auto-run preferences."""
    if fullsend.is_member(r):
        mr = r.get("mr") or {}
        intents = greenlight.intents(r, mr)
        return (mr.get("role") == "author" and mr.get("state") == "opened" and bool(mr.get("source_branch"))
                and mr.get("source_branch") != mr.get("target_branch") and not r.get("_stale_forge")
                and (r.get("next") or {}).get("owner") != "parked" and not (intents.get("is_held") or intents.get("is_parked"))
                and not greenlight.publish_stop(r, mr))  # the gate's reading: a title with "(parked)" can't hide your own
    import prompt_store  # noqa: PLC0415
    picked = prompt_store.autorun_for(prompt_store._effective_autorun(), (r.get("project") or "").rsplit("/", 1)[-1], r.get("project"))
    return not any(picked.get(k) == 0 for k in ("ci", "conflicts", "threads", "verify"))


def dirty_ahead(r, name, n):
    """Unpushed commits beside tracked edits: neither push nor verify, and ask once, since no dispatch is recorded to notice the stall."""
    key = f"@stuck:{r['card']}:dirty-ahead"
    if key not in greenlight.pinged():
        greenlight.ping(f"{name}: {n} unpushed commit(s) beside uncommitted edits, so greenlight won't push or verify. "
                        f"{(r.get('mr') or {}).get('web_url') or ''}\nOptions: I'll commit or revert them | leave it",
                        key=key, ws=[r["id"]], kind="agent-stuck", ask=True)
    return [f"left {name}: unpushed commits beside uncommitted edits; no push or verifier until the tree is clean"]


def builder_next(r):
    return _orch_planner.builder_next(r)


def as_push_turn(r, n):
    return _orch_planner.as_push_turn(r, n)


def as_builder_fix(r, res):
    import local_gates  # noqa: PLC0415
    return _orch_planner.as_builder_fix(r, res, failure_text=local_gates.failure_text(res))


def _repo_supports_tryout(path, gates):
    """True when the worktree declares `.greenlight-tryout.json` or a `Makefile` with every required tryout target."""
    import verify_grade  # noqa: PLC0415
    return verify_grade.repo_runs_gates(path, gates)


def as_tryout_builder_fix(r, bundle):
    return _orch_planner.as_tryout_builder_fix(r, bundle)


def _gate_outlasts(path, base, gates, budget):
    """True when a gate needs longer than `budget` and has no cached pass: cutting it off wastes the tick and strands its simulator."""
    import tryout  # noqa: PLC0415
    cfg = tryout.load_config(path)
    # The built-in limits above 600 s are hang guards: these gates still usually finish within a tick, as before. Simulators and fuzz don't.
    slow = [g for g in gates if tryout.gate_secs(cfg, g) > budget
            and (g in tryout.IOS_REMOTE_GATES | {"bughunt-fuzz"} or tryout.gate_secs(cfg, g) > tryout.GATE_SECS.get(g, 0))]
    if not slow:
        return False
    tree, base_sha = tryout._tree_and_base(Path(path), base)
    return any(tryout.gate_cache_lookup(tree, base_sha, g) is None for g in slow)


def _prebake_path(path):
    return greenlight.STATE / "prebake" / hashlib.sha256(os.fsencode(os.path.realpath(path))).hexdigest()


def _prebake_retry_path(path):
    return _prebake_path(path).with_suffix(".retry.json")


def _load_prebake_retry(path, sha, base_sha):
    if not (sha and base_sha):
        return {}
    p = _prebake_retry_path(path)
    try:
        rec = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) and rec.get("sha") == sha and rec.get("base_sha") == base_sha else {}


def _save_prebake_retry(path, rec):
    from _gl.state_io import write_private_atomic  # noqa: PLC0415
    p = _prebake_retry_path(path)
    if rec is None:
        p.unlink(missing_ok=True)
    else:
        write_private_atomic(p, json.dumps(rec))


def _prebake_mismatch_reason(old, new):
    if not isinstance(old, dict):
        return "inputs_changed"
    old_mr, new_mr = old.get("mr") or {}, new.get("mr") or {}
    if old_mr.get("sha") != new_mr.get("sha"):
        return "sha_changed"
    if old.get("base_sha") != new.get("base_sha"):
        return "base_changed"
    if old.get("_fs_generation") != new.get("_fs_generation"):
        return "generation"
    if old_mr.get("target_branch") != new_mr.get("target_branch"):
        return "target_changed"
    return "inputs_changed"


def _ios_runner_host(bundle):
    runner = str((bundle or {}).get("runner") or "").strip()
    if "->" in runner:
        runner = runner.rsplit("->", 1)[-1].strip()
    if "+" in runner:
        parts = [p.strip() for p in runner.split("+") if p.strip() and p.strip() != "local"]
        runner = parts[-1] if parts else ""
    return "" if runner in ("", "local", "cache") else runner


def _ios_failure_summary(gate):
    tests = gate.get("failed_tests")
    if isinstance(tests, list) and tests:
        return ", ".join(str(t) for t in tests[:10])
    return str(gate.get("detail") or "failed").strip()


def _failed_ios_gates(evidence):
    import tryout  # noqa: PLC0415
    bundle = evidence.get("bundle") if isinstance(evidence, dict) else None
    gates = bundle.get("gates") if isinstance(bundle, dict) else None
    if not isinstance(gates, list):
        return []
    failed = _orch_planner.failed_tryout_gates(gates)
    return failed if failed and all(g.get("name") in tryout.IOS_REMOTE_GATES for g in failed) else []


def _merge_ios_retry_evidence(evidence, retry):
    import tryout  # noqa: PLC0415
    first_gates = retry.get("first_gates") if isinstance(retry.get("first_gates"), list) else []
    if not first_gates:
        return evidence
    first_map = {str(g.get("name") or "test-ios"): str(g.get("detail") or "failed") for g in first_gates if isinstance(g, dict)}
    first_all = "; ".join(f"{n}: {d}" if len(first_map) > 1 else d for n, d in first_map.items())
    bundle = dict(evidence.get("bundle") or {})
    gates = [dict(g) if isinstance(g, dict) else g for g in (bundle.get("gates") or ())]
    failed_names = {g.get("name") for g in _orch_planner.failed_tryout_gates(gates)}
    merged_any = False
    for g in gates:
        if isinstance(g, dict) and g.get("name") in failed_names and g.get("name") in tryout.IOS_REMOTE_GATES:
            d1 = first_map.get(str(g["name"])) or first_all
            d2 = _ios_failure_summary(g)
            g["detail"] = f"run 1: {d1}; run 2: {d2}" if d1 and d1 != d2 else f"{d2} (failed twice)"
            merged_any = True
    if not merged_any:
        run2_note = next((str(g.get("detail") or "failed") for g in gates if isinstance(g, dict) and not g.get("ok")), "") or str(bundle.get("error") or "failed")
        for fg in first_gates:
            if isinstance(fg, dict):
                d1 = str(fg.get("detail") or "failed")
                gates.append({**fg, "ok": False, "test_failed": True, "detail": f"run 1: {d1}; run 2: {run2_note}"})
    bundle["gates"] = gates
    return {**evidence, "bundle": bundle}


def _consume_prebake_evidence(lock, job, evidence, retry):
    if evidence is None:
        return None
    sha = str((job.get("mr") or {}).get("sha") or "")
    base_sha = str(job.get("base_sha") or "")
    ios_failed = _failed_ios_gates(evidence)
    tries = int(retry.get("tries") or 0)
    if ios_failed and sha and base_sha:
        if tries < 1:
            first_gates = [{"name": str(g.get("name") or "test-ios"), "detail": _ios_failure_summary(g)} for g in ios_failed]
            _save_prebake_retry(job["path"], {
                "sha": sha, "base_sha": base_sha, "tries": 1,
                "avoid_host": _ios_runner_host(evidence.get("bundle")),
                "first_gates": first_gates,
            })
            diag.event("prebake", did="retry", reason="ios_failed")
            _start_worker(lock, job, "prebake")
            fullsend.wake(job, time.time() + 600)
            return {"pending": True}
        merged = _merge_ios_retry_evidence(evidence, retry)
        _save_prebake_retry(job["path"], {**retry, "sha": sha, "base_sha": base_sha, "tries": tries + 1, "evidence": merged})
        return merged
    if tries >= 1 and sha and base_sha:
        if (evidence.get("bundle") or {}).get("ok"):
            _save_prebake_retry(job["path"], None)
        else:
            merged = _merge_ios_retry_evidence(evidence, retry)
            _save_prebake_retry(job["path"], {**retry, "sha": sha, "base_sha": base_sha, "tries": tries + 1, "evidence": merged})
            return merged
    return evidence


def _prebake_job(r, plan):
    import local_gates  # noqa: PLC0415
    if not plan.get("sha") or plan["sha"] != r["mr"].get("sha"):
        return None
    base = (local_gates._git(r["path"], "merge-base", plan["base"], plan["sha"])
            or local_gates._git(r["path"], "rev-parse", "--verify", plan["base"] + "^{commit}"))
    if not base:
        return None
    return {"path": r["path"], "id": r["id"], "project": r["project"], "goal": r.get("goal"),
            "mr": {k: r["mr"].get(k) for k in ("iid", "sha", "source_branch", "target_branch", "title")},
            "_fs_generation": r.get("_fs_generation", fullsend.generation(r)), "base_sha": base.strip(), "plan": plan}


def _start_worker(lock, job, command, cwd=None):
    lock.seek(0)
    lock.truncate()
    json.dump(job, lock)
    lock.seek(0)
    try:
        subprocess.Popen([sys.executable, str(HERE / "orchestrate.py"), command], cwd=cwd, stdin=lock,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        lock.truncate(0)
        raise


def _claim_worker_lock():
    """Move the inherited lock off stdin onto a close-on-exec descriptor so child gates never inherit it."""
    fd = os.dup(sys.stdin.fileno())
    os.set_inheritable(fd, False)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), sys.stdin.fileno())
    return os.fdopen(fd, "r+")


def _queue_prebake(job):
    """Pass only this workspace's lock to the child. A killed worker leaves no permanent reservation."""
    path = _prebake_path(job["path"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    sha = str((job.get("mr") or {}).get("sha") or "")
    base_sha = str(job.get("base_sha") or "")
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fullsend.wake(job, time.time() + 60)
            return {"pending": True}
        retry = _load_prebake_retry(job["path"], sha, base_sha)
        result = path.with_suffix(".json")
        if result.exists():
            try:
                rec = json.loads(result.read_text())
                if rec.get("job") == job and 0 <= time.time() - rec["ts"] < 1800:
                    return _consume_prebake_evidence(lock, job, rec["evidence"], retry)
                reason = "expired" if rec.get("job") == job else _prebake_mismatch_reason(rec.get("job"), job)
                diag.event("prebake", did="voided", reason=reason)
            finally:
                result.unlink(missing_ok=True)
        if int(retry.get("tries") or 0) >= 2 and isinstance(retry.get("evidence"), dict):
            return retry["evidence"]
        _start_worker(lock, job, "prebake")
        fullsend.wake(job, time.time() + 600)
        return {"pending": True}


def _run_prebake(job, lock=None):
    import microtick  # noqa: PLC0415
    from _gl.state_io import write_private_atomic  # noqa: PLC0415
    path, gen = job["path"], job["_fs_generation"]
    try:
        if fullsend.generation(job) != gen:
            diag.event("prebake", did="voided", reason="generation")
            return
        with diag.span("prebake"):
            evidence = prebake_tryout(job)
        if fullsend.generation(job) == gen:
            result = _prebake_path(path).with_suffix(".json")
            write_private_atomic(result, json.dumps({"job": job, "ts": time.time(), "evidence": evidence}))
        else:
            diag.event("prebake", did="voided", reason="generation")
    finally:
        if lock:
            fcntl.flock(lock, fcntl.LOCK_UN)
        if microtick.orchestrator_enabled():
            microtick.enqueue(path, "verify", immediate=True, generation=gen)


def _prebake_void(worker, reason):
    if worker:
        diag.event("prebake", did="voided", reason=reason)
    return None


def prebake_tryout(r):
    """Run/reuse deterministic `tryout.py` evidence before launching a fresh LLM verifier (respecting tick budget)."""
    global _gate_deadline
    if OPTS.get("tryout_prebake") is False:
        return None
    path, mr = r.get("path"), r.get("mr") or {}
    sha = mr.get("sha") or ""
    if not path or not os.path.isdir(path):
        return None
    worker = "base_sha" in r
    try:
        import local_gates  # noqa: PLC0415
        import tryout  # noqa: PLC0415
        if sha and local_gates.head_sha(path) != sha:
            return _prebake_void(worker, "head_moved")
        if local_gates.dirty(path) is not False:
            return _prebake_void(worker, "dirty")
        _gate_deadline = _gate_deadline or time.monotonic() + TICK_GATE_BUDGET
        budget = max(0.0, min(GATE_BUDGET, _gate_deadline - time.monotonic()))
        if TICK_LOCK_FD is None and budget < 30:
            return None
        target = mr.get("target_branch") or ""
        remote = greenlight.ade_common.base_remote_name(path)
        base = local_gates.base_ref(path, target) or (f"{remote}/{target}" if target else f"{remote}/main")
        plan = tryout.make_plan(path, base=base)
        if not _repo_supports_tryout(path, plan.get("required_gates") or []):
            return None
        if TICK_LOCK_FD is not None:
            job = _prebake_job(r, plan)
            return _queue_prebake(job) if job else None
        if worker:
            if _prebake_job(r, plan) != r:
                return _prebake_void(True, "inputs_changed")
        elif _gate_outlasts(path, base, plan.get("required_gates") or [], budget):
            return None
        pure_docs = bool(plan.get("pure_docs")) and plan.get("tier") == "docs" and not (plan.get("scenarios") or ())
        shows_mac_app = bool({"web", "swift", "macos"} & set(plan.get("tiers") or ()))  # the shots are of the Mac app, never the iPhone's
        cfg = tryout.load_config(path)
        want_shots = shows_mac_app and bool(tryout.configured_hosts(cfg))
        avoid_host = ""
        if worker:
            budget = 1200 + sum(tryout.gate_secs(cfg, g) or tryout.DEFAULT_GATE_SECS for g in plan.get("required_gates") or ())
            avoid_host = str(_load_prebake_retry(path, sha, r.get("base_sha") or "").get("avoid_host") or "")
        if avoid_host:
            bundle = tryout.run_tryout(
                cwd=path, base=base, reuse_ci=True, want_screenshots=want_shots,
                fail_fast=True, goal=r.get("goal") or mr.get("title") or "", budget_secs=budget,
                avoid_host=avoid_host,
            )
        else:
            bundle = tryout.run_tryout(
                cwd=path, base=base, reuse_ci=True, want_screenshots=want_shots,
                fail_fast=True, goal=r.get("goal") or mr.get("title") or "", budget_secs=budget,
            )
        if worker:
            if bundle.get("sha") != sha:
                return _prebake_void(True, "sha_mismatch")
            if not bundle.get("revision_verified"):
                return _prebake_void(True, "unverified")
            if _prebake_job(r, plan) != r:
                return _prebake_void(True, "inputs_changed")
        return {"bundle": bundle, "plan": plan, "pure_docs": pure_docs, "tests_only": bundle.get("tests_only") is True and not plan.get("scenarios")}
    except Exception:  # noqa: BLE001 - pre-bake is best-effort; verifier still runs if it errors
        return None


def _try_docs_fasttrack(r, name, key, ref, bundle, kind="docs"):
    """Auto-verify a pure docs or tests-only diff (`kind`) when hard gates are green, skipping a full LLM verifier session."""
    mr = r.get("mr") or {}
    sha, iid, proj = mr.get("sha") or "", mr.get("iid"), r.get("project")
    gates = [g for g in (bundle.get("gates") or ()) if isinstance(g, dict)]
    if not (proj and iid and sha and gates and all(g.get("ok") for g in gates)
            and bundle.get("ok") and not bundle.get("defects") and not bundle.get("unproven")
            and not (bundle.get("required_scenarios") or bundle.get("scenarios"))
            and bundle.get("revision_verified", True) is True):
        return None
    tier, fast = ("docs", True) if kind == "docs" else (bundle.get("tier") or "", "tests")
    import verify_grade  # noqa: PLC0415 - a gate it needed that didn't run: a fresh verifier's, never an uncertain receipt
    if verify_grade.evaluate_grade(gates=gates, tier=tier, required_gates=bundle.get("required_gates"),
                                   docs_fasttrack=fast)["verdict"] != "pass":
        return None
    rec = greenlight.verify_record(
        proj, iid, "auto", sha=sha,
        summary=f"{kind}-only fast-track: all hard gates green",
        gates=bundle.get("gates"), tier=tier, runner=bundle.get("runner") or "local",
        telemetry=bundle.get("telemetry"), provider=f"{kind}-fasttrack",
        workspace=r.get("path") or "", required_gates=bundle.get("required_gates"), docs_fasttrack=fast,
    )
    if not rec or rec.get("verdict") != "pass":
        return None
    log({"ws": name, "mr": ref, "did": f"auto-verified ({kind} fast-track)", "ok": True, "step": "verified"}, row=r)
    ws_state.record_activity(key, f"Auto-verified {kind}-only diff via tryout fast-track", kind="verify",
                             step="verified", sha=sha, target=mr.get("target_branch") or "", ok=True, verdict="pass")
    greenlight.note(name, f"{ref} verified: {kind}-only fast-track pass (orchestrator)")
    return [f"auto-verified {name} ({kind} fast-track): pass"]


def launch(agent, wid, prompt, model=None, effort=None, subscription=None):
    return greenlight.orca("agent", "launch", "--agent", agent, "--worktree", f"id:{wid}", "--prompt", prompt,
                           *(["--model", model] if model else []), *(["--effort", effort] if effort else []),
                           *(["--subscription", subscription] if subscription else []))


def prompt_pick(r):
    """(harness, model or None, effort or None) the step's prompt picked in Settings › Repositories › Prompts, or None."""
    kind = FIX_KIND.get(r["next"]["step"])
    if not (kind and r.get("mr") and r.get("project")):
        return None
    if kind == "verify" and ((r.get("mr") or {}).get("verify") or {}).get("phase") == "fix":
        return None  # builder fix after verify fail / local-gate fail: never run the verifier's own pick
    import prompt_store  # noqa: PLC0415 - as brief(): the dashboard's own buttons' picks
    return prompt_store.prompt_agent(r["project"].rsplit("/", 1)[-1], kind)


def fresh_verifier(r):
    return _orch_planner.fresh_verifier(r)


def as_fresh_verifier(r):
    return _orch_planner.as_fresh_verifier(r)


def dispatch_role(r):
    return _orch_planner.dispatch_role(r)


def as_listed(agent, agents):
    return _orch_planner.as_listed(agent, agents, canonical_fn=harness.canonical)


TRAILER_VENDORS = _orch_ctx.TRAILER_VENDORS
_COMMIT_TRAILERS: dict[tuple[str, str], tuple[int, list[str]]] = {}


def _head_commit(r):
    """(commit time, Co-Authored-By names) of the PR head's newest own commit (first parent, no merges: main merged in isn't
    its work), read from the workspace's checkout; None when git can't tell (no checkout, sha not fetched: not cached)."""
    path, sha = r.get("path"), str((r.get("mr") or {}).get("sha") or "")
    if not path or not re.fullmatch(r"[0-9a-f]{7,40}", sha) or not os.path.isdir(path):
        return None
    if (path, sha) not in _COMMIT_TRAILERS:
        try:
            out = greenlight.run(["git", "-C", path, "log", "--no-show-signature", "-1", "--no-merges", "--first-parent",
                                  "--format=%ct%x1f%(trailers:key=Co-authored-by,valueonly,separator=%x1f)", sha, "--"], timeout=10)
        except (RuntimeError, OSError):
            return None
        ts, *names = (str(out or "").strip() or "0").split("\x1f")
        if len(_COMMIT_TRAILERS) > 256:
            _COMMIT_TRAILERS.clear()
        _COMMIT_TRAILERS[(path, sha)] = (int(ts) if ts.isdigit() else 0, [n.strip() for n in names if n.strip()])
    return _COMMIT_TRAILERS[(path, sha)]


def commit_builder(r, agents):
    return _orch_planner.commit_builder_from_trailers(
        _head_commit(r), agents,
        configured_agents=greenlight.CONFIG.get("agents") or [],
        canonical_fn=harness.canonical,
    )


def last_builder(r, card, agents):
    return _orch_planner.last_builder(
        r, card, agents,
        canonical_fn=harness.canonical, commit_builder_fn=commit_builder, build_kinds=ws_state.BUILD_KINDS,
    )


def builder_last(r, card, agents):
    return _orch_planner.builder_last(
        r, card, agents, canonical_fn=harness.canonical, last_builder_fn=last_builder,
    )


def verifier_order(r, card, agents):
    """agents in order for a Verify you ask for (the dashboard's or the Basement's) or the scan's own verifier pick, as a fresh
    verifier's turn, read from the card now (a scan's pick goes stale once a newer build lands): the last builder's agent
    behind the others, with the one the scan saw out of tokens behind the other non-builders. Config aliases
    (antigravity) as the card names them."""
    m = greenlight.OUT_OF_TOKENS_RE.search((r.get("next") or {}).get("action") or "")
    tired = harness.canonical(m[1]) if m else None
    order = builder_last(as_fresh_verifier(r), card, list(dict.fromkeys(harness.canonical(a) for a in agents)))
    builder = harness.canonical(last_builder(as_fresh_verifier(r), card, agents))
    return sorted(order, key=lambda a: (a == builder, a == tired))


def _cross_model_verifier(r, card, agents):
    """For a fresh `verified` run (not a builder fix), prefer a different agent from the last builder."""
    if len(agents) < 2 or not fresh_verifier(r) or not last_builder(r, card, agents):
        return None
    return builder_last(r, card, agents)[0]


_UNREAD_PICK = object()


def _fullsend_route_seq(r, seq, first):
    return _orch_planner.fullsend_route_seq(
        r, seq, first, fs_pair=fullsend.route()[:2], canonical_fn=harness.canonical,
    )


def route_order(r, card, first=None, exhausted=(), *, pick=_UNREAD_PICK):
    """[(agent, model)] a dispatch tries in order: an explicit or handed-off agent first, then the step's prompt pick
    (Settings › Repositories › Prompts), then the routed candidates (config routing: repo, then step), else config agents.
    A lead outside the list keeps its harness's own model; the pick stands in for its harness's default one, leading or not."""
    routes, _ = guardrails.candidates(r)
    names = list(dict.fromkeys(a for a, _ in routes))
    if pick is _UNREAD_PICK:
        pick = prompt_pick(r)
    lead = first or r["next"].get("agent") or (pick or (None,))[0] or _cross_model_verifier(r, card, names) or (names[0] if names else None)
    lead_c = harness.canonical(lead) if lead else None
    lead_pairs = [p for p in routes if harness.canonical(p[0]) == lead_c] or ([(lead, None)] if lead else [])
    seq = [*lead_pairs, *routes]
    if pick:  # routing's own (harness, model) entries stay as they are
        seq = [pick[:2] if p == (pick[0], None) else p for p in ([pick[:2]] if lead == pick[0] else []) + seq]
    fresh_verify = fresh_verifier(r)
    builder = harness.canonical(last_builder(r, card, {*harness.H, *(greenlight.CONFIG.get("agents") or [])})) if fresh_verify else None
    if builder and not (pick and harness.canonical(pick[0]) == builder):  # the builder's agent (antigravity is agy) last: a
        head = [p for p in seq if p[0] == first] if first else []  # verifier whose agent is out of tokens falls to another one;
        rest = [p for p in seq if p not in head]                    # a handoff's agent still leads
        seq = head + sorted(rest, key=lambda p: harness.canonical(p[0]) == builder)  # stable: the others keep their order
    tired = {harness.canonical(a) for a in exhausted}  # the row's agy is config's antigravity
    if fresh_verify:
        orig = seq
        seq = fullsend.verifier_candidates(r, seq)
        active = [p for p in seq if harness.canonical(p[0]) not in tired]
        if fullsend.is_member(r) and active and not harness.split_capped(active)[0]:
            if alt := fullsend.verifier_fallback(r, orig):
                seq = [*seq, alt]
    elif fullsend.is_member(r):  # full send: its model runs the agents, ahead of routing and prompt picks;
        seq = _fullsend_route_seq(r, seq, first)  # never the fresh verifier (no self-grading) or a token handoff
    return [p for p in dict.fromkeys(seq) if harness.canonical(p[0]) not in tired]


def _label(pair):
    name = subscriptions.label(pair[0])
    return f"{name}:{pair[1]}" if pair[1] else name


LAST_LAUNCH: dict[str, str] = {}  # the model and effort the last dispatch() launched with, for its activity line


def launched_model(agent):
    """The model the last dispatch ran on: the one it launched with, else the harness's configured default, else "default"
    (the harness CLI's own, which greenlight can't see). A verifier's line then says which model graded."""
    return LAST_LAUNCH.get("model") or harness.default_model_for(agent)[0] or "default"


def _failed_preflight_read(r, exc):
    """A failed read never authorizes a launch. Recheck transient failures on the bounded queue without copying argv."""
    if (isinstance(exc, (TimeoutError, ConnectionError, subprocess.TimeoutExpired, greenlight.SlotBusy))
            or getattr(exc, "_gl_class", None) in greenlight.RETRYABLE_FORGE_CLASSES):
        if r.get("_workspace_tick") and r.get("_fs_generation"):
            # This action's bounded recheck owns the retry, even when the chain is exhausted.
            r["_preflight_deferred"] = True
        fullsend.wake(r, time.time() + 60)
    return type(exc).__name__


def _dispatch_failure(r, name, reason):
    """A deferred read must not also trigger the failed-scan backoff via tick's exit code."""
    status = "left" if r.get("_preflight_deferred") else "dispatch failed on"
    return [f"{status} {name}: {reason}"]


def _launch_rejected(err):
    return _orch_exec.launch_rejected(err, fallback_reason_fn=harness.fallback_reason)


def _peer_left(peer_card, peer, s, pushes):
    """A linked workspace holds your "leave it" on situation s, or, for a turn that pushes, on its own step (a publish has
    its own sig; the decision sits under the peer's). Answering its question "dispatch again" releases it."""
    return bool(_peer_left_keys(peer_card, peer, s, pushes))


def _peer_left_keys(peer_card, peer, s, pushes):
    """The situations in peer_card that hold your "leave it" (see _peer_left): a supersede clears each of them."""
    forks, records = peer_card.get("forks", {}), None
    out = []
    peer_keys = []
    if pushes and peer.get("next"):
        pk, _ = fork_entry(peer, peer_card)
        if pk:
            peer_keys.append(pk)
    for k in dict.fromkeys([s, *peer_keys]):
        verdict = forks.get(k) or {}
        if verdict.get("choice") == FORK[-1] and verdict.get("done"):
            if legacy_push_fork_cleared(peer, peer_card, k):
                continue
            records = ws_state.decision_records() if records is None else records
            if not ((ans := fork_answer(verdict, records)) and ans.get("choice") == 0):
                out.append(k)
    return out


def peer_left_push(r, peers):
    """A push from r (the gate, a saved fix) would override another workspace's decision about this request."""
    if not (r.get("mr") or {}).get("iid"):
        return False
    s = sig(r) if r.get("next") else ""
    return any(_peer_left(ws_state.load(p["card"]), p, s, True) for p in _linked_peers(r, peers) if p.get("card"))


def _linked_peers(r, peers):
    """Other scanned workspaces for this request on this forge."""
    def key(row):
        return row.get("forge"), row.get("project"), (row.get("mr") or {}).get("iid")

    request = key(r)
    return (peer for peer in peers if peer["id"] != r["id"] and key(peer) == request)


def _workspace_changed(r, live):
    return (live is None or branch_changed(r, live) or link_changed(r, live)
            or (live.get("comment") or "").strip() != (r.get("comment") or "").strip())


def _fallback_rejection(r, peers, assignment, exhausted):
    """A failed launch may have taken minutes. Revalidate the request and peers before the next attempt."""
    try:
        live = live_worktree(r)
        has_mr = (r.get("mr") or {}).get("iid")
        if (_workspace_changed(r, live) or active_agent_blocks(live, r, bool(exhausted))
                or (has_mr and current_mr_state(r) != scanned_mr_state(r))
                or (assignment is not None and ws_state.situation_token(ws_state.load(r["card"])) != assignment)):
            return "rejected: workspace or request changed before quota fallback"
        if not has_mr:
            return "rejected: a new MR opened before quota fallback" if branch_has_open_mr(r) else None

        known = {r["id"]}
        for peer in _linked_peers(r, peers):
            known.add(peer["id"])
            other = live_worktree(peer)
            if _workspace_changed(peer, other):
                return "rejected: linked workspace changed before quota fallback"
            if _active_agents(other) or any(d.get("pending") for d in ws_state.load(peer["card"])["dispatches"]):
                return "rejected: linked workspace active or pending before quota fallback"

        rows = greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]
        _, err = _check_newly_linked_rows(
            r, rows, known, live.get("repoId"), None, merging=False, readying=False, fetch_missing=True,
            fallback_branch=r.get("branch"), agent_msg="rejected: newly linked workspace active before quota fallback",
            missing_err="rejected: linked repository unknown before quota fallback",
        )
        if err and not err.startswith("rejected:"):
            return f"rejected: could not recheck workspace before quota fallback: {err}"
        return err
    except Exception as exc:
        return f"rejected: could not recheck workspace before quota fallback: {_failed_preflight_read(r, exc)}"


def _dispatch_candidates(r, card, first, exhausted, pick):
    order = subscriptions.expand_order(route_order(r, card, first, exhausted, pick=pick))
    return _orch_exec.dispatch_candidates(
        r, order,
        is_local=greenlight.is_local(r),
        quota_throttle_pct=OPTS.get("quota_throttle_pct"),
        split_capped_fn=harness.split_capped,
        emit_quota_fn=guardrails.emit_quota,
        eligible_fn=harness.eligible,
        split_throttled_fn=guardrails.split_throttled,
        label_fn=_label,
        sub_label_fn=subscriptions.label,
        until_text_fn=harness.until_text,
        none_ready_fn=harness.none_ready,
    )


def _handoff_after_failure(r, order, index, assignment, failure, full_send):
    return _orch_exec.handoff_after_failure(
        r, order, index, assignment, failure, full_send,
        split_sub_fn=subscriptions.split,
        sub_key_fn=subscriptions.key,
        sub_label_fn=subscriptions.label,
        canonical_fn=harness.canonical,
        fallback_reason_fn=harness.fallback_reason,
        record_limit_fn=harness.record_limit,
        split_capped_fn=harness.split_capped,
        emit_fallback_fn=harness.emit_fallback,
        ws_update_fn=ws_state.update,
        label_fn=_label,
    )


def _full_send_for_launch(r, candidate):
    """Membership can change between choosing a route and launching a fallback."""
    try:
        if fresh_verifier(r):
            if not fullsend.verifier_candidates(r, [candidate]):
                return None, "rejected: the verifier would use the current Full send model"
            return None, ""
        route = fullsend.route() if fullsend.is_member(r) else None
        return (route if route and candidate == route[:2] else None), ""
    except Exception as exc:
        # A failed lookup is not a failed launch. Do not hand the task to another provider.
        _failed_preflight_read(r, exc)
        return None, "rejected: Full send membership unavailable"


def _launch_guard(r):
    """A brief can take time. Confirm the assignment and user intent immediately before launch."""
    try:
        if r.get("_fs_generation") and fullsend.generation(r) != r["_fs_generation"]:
            return "rejected: Full send handoff changed before launch"
        if r.get("_review_assignment") and not _review_current(r, ws_state.load(r["card"])):
            return "rejected: review changed before launch"
        if left_it(r.get("_retry_verdict")):
            return "rejected: retry authorization withdrawn"
        if (step := r.get("_publish_from")) and parked({**r, **step}, {}, ws_state.decision_records()):
            return "rejected: publication authorization withdrawn"  # your answer to the row's own question meanwhile
    except Exception as exc:
        _failed_preflight_read(r, exc)
        return "rejected: could not confirm launch authorization"
    return None


def dispatch(r, card, first=None, why_handoff="", assignment=None, exhausted=(), peers=()):
    """Launch the first eligible candidate. Only a confirmed refusal can start a fallback."""
    LAST_LAUNCH.clear()
    try:
        pick = prompt_pick(r)
        order, err = _dispatch_candidates(r, card, first, exhausted, pick)
    except Exception as exc:
        _failed_preflight_read(r, exc)
        return None, "rejected: launch route or membership unavailable"
    if not order:
        return None, err
    handoff = why_handoff
    for i, (keyed, model) in enumerate(order):
        agent, sub = subscriptions.split(keyed)
        try:
            prompt = brief(r, card, handoff)
            last = next((d for d in (card.get("dispatches") or ()) if not d.get("pending")), None)
            if last and last.get("stalled"):
                prompt += ("\nThe preceding session stalled. Inspect git status and the diff before continuing. "
                           "Preserve uncommitted work, including untracked files. Check for running jobs before repeating them.")
        except Exception as exc:
            return None, f"rejected: could not prepare the brief ({type(exc).__name__})"
        if i and (reason := _fallback_rejection(r, peers, assignment, exhausted)):
            return None, reason
        full_send, rejection = _full_send_for_launch(r, (agent, model))
        if reason := rejection or _launch_guard(r):
            return None, reason
        mine = pick is not None and (agent, model) == pick[:2]
        effort = full_send[2] if full_send else pick[2] if mine else None
        LAST_LAUNCH.pop("session", None)
        LAST_LAUNCH.pop("handle", None)
        LAST_LAUNCH.pop("waiting", None)
        LAST_LAUNCH.pop("status", None)
        LAST_LAUNCH.update(model=model or "", effort=effort or "")
        if sub != "default":
            LAST_LAUNCH["subscription"] = sub
        else:
            LAST_LAUNCH.pop("subscription", None)
        try:
            res = launch(agent, r["id"], prompt, **({"model": model} if model else {}), **({"effort": effort} if effort else {}),
                         **({"subscription": sub} if sub != "default" else {}))
            if isinstance(res, dict) and isinstance(res.get("terminal"), dict):
                LAST_LAUNCH.update({k: res["terminal"][k] for k in ("handle", "session") if res["terminal"].get(k)})
            if isinstance(res, dict) and res.get("waiting") == "trust":
                LAST_LAUNCH["waiting"] = "trust"
                LAST_LAUNCH["status"] = res.get("status") or "sent, waiting on a trust prompt"
        except Exception as exc:
            failure = str(exc)
            if not _launch_rejected(failure):
                return None, "launch unconfirmed, waiting for the next scan"
            if _BUSY_LAUNCH_RE.search(failure):
                return None, "rejected: an agent is already working in this workspace"
            try:
                card, handoff = _handoff_after_failure(
                    r, order, i, assignment, failure.removeprefix("orca agent launch: "), full_send is not None,
                )
            except SystemExit:
                return None, "card assignment changed during quota failover"
            if card is None:
                return None, handoff
            continue
        if model and not mine:
            diag.event("guard", guard="routing", did="launch", harness=agent, model=guardrails.model_token(model),
                       **({"sub_h": diag.h(sub)} if sub != "default" else {}),
                       **guardrails.step_fields(r["next"].get("step")))
        return agent, ""
    return None, "rejected: no launch candidate"


def held(r, goal=None):
    """The goal says hold. The MR title it copies in doesn't count ("Hold inbound txs" is a name), as in greenlight.said."""
    ws = r if goal is None else {**r, "goal": goal, "comment": goal}
    if goal is not None:
        ws.pop("_intents", None)
    return bool(greenlight.intents(ws, r.get("mr") or {})["is_held"])


def stay_draft(r, goal=None):
    ws = r if goal is None else {**r, "goal": goal, "comment": goal}
    if goal is not None:
        ws.pop("_intents", None)
    return bool(greenlight.intents(ws, r.get("mr") or {})["stay_draft"])


def backfill_goal(r):
    """The goal an MR row with none gets, or None."""
    mr = r.get("mr") or {}
    if r.get("goal") or not mr.get("iid") or mr.get("state") != "opened":
        return None
    goal = f"{'Merge' if mr.get('role') == 'author' else 'Review'} {ref_of(r)}: {mr.get('title') or ''}".strip()
    old = r.get("comment") or ""
    return goal + (f"\n\nPrevious workspace note: {old}" if old else "")


def store_backfill(r, goal):
    """Remember a generated goal without racing a user's edit to the Orca comment."""
    record = {"goal": goal, "comment": (r.get("comment") or "").strip(), "branch": r.get("branch"),
              "linked_mr": r.get("linked_mr"), "resolved_mr": (r.get("mr") or {}).get("iid"),
              "forge": r.get("forge"), "project": r.get("project")}
    greenlight.backfills_update(lambda data: data.__setitem__(r["id"], record))


def _drift_confirmed_in_inbox(drift, records):
    return _orch_guards.drift_confirmed_in_inbox(drift, records)


def _steward_drift_action(card, sha, target, drift):
    return _orch_guards.steward_drift_action(
        card, sha, target, drift, is_stale_confirmed=ws_state.is_stale_confirmed(card, sha, target),
    )


def target_unconfirmed(r):
    """The PR's target changed and you haven't confirmed it. Chief takes a new head itself, and a new target
    only on the tick, when the parent PR merged into it (_parent_merged)."""
    mr, card = r.get("mr") or {}, ws_state.load(r["card"]) if r.get("card") else {}
    drift, target = card.get("steward_drift"), mr.get("target_branch") or ""
    if drift and _drift_confirmed_in_inbox(drift, ws_state.decision_records()):
        return drift.get("target") != target  # you confirmed one new target, not whatever the PR points at now
    if not card.get("steward") and not drift:
        return False
    if card.get("steward_target") and target and target != card["steward_target"]:
        return True  # live forge state: no stale-scan grace for a push
    return (drift or {}).get("kind") == "target_changed"  # a live target change returned above


def _interrupted_rereview_guard(r, card, sha, target, records):
    recs = ws_state.decision_records() if records is None else records
    return _orch_guards.interrupted_rereview_guard(
        r, card, sha, target, recs, sig_val=sig(r), fork_answer_fn=fork_answer,
    )


def _review_paused(r):
    return _orch_guards.review_paused(r)


def _review_question_delivered(hold):
    records = ws_state.decision_records()
    ans = fork_answer(hold, records) or {}
    if ans and (ans.get("id") or ans.get("answered")) != hold.get("consumed"):
        return True  # answered since this hold started (auto or user): it was delivered even if its key was let go
    sent = greenlight.pinged().get(hold["ping_key"])
    if not greenlight._is_num(sent) or sent < hold.get("ts", 0):
        return False
    if not hold.get("consumed"):
        return True
    # A retry reuses the old ping key. Only the replacement decision reaching the outbox proves delivery.
    question = fork_record(hold, records) or {}
    rid = question.get("id")
    return rid and rid != hold["consumed"] and any(e.get("record") == rid for e in greenlight.outbox_events())


def _hold_answer(ans, hold, r):
    """Classify a re-review hold answer: 'release', 'wait', 'paused', or None (ignored/unexecuted).
    Releases on the native retry option (choice 0) or a completed inbox action (asks.OWN with did in done/over); waits while
    Full send still has asks.run_answers to run it, or releases if the workspace left Full send with steward still on.
    An answer Full send gave itself counts only as an acting one (asks.ACTING): never a pause, nor a release before it ran, unless
    the workspace left Full send first (then it never runs: the re-review runs again and its next question is yours)."""
    if not ans or (ans.get("id") or ans["answered"]) == hold.get("consumed"):
        return None
    did = ans.get("did")
    if did and did not in ("done", "over"):
        return None
    if ans.get("answer_via") in ("auto", "deadline"):
        picked = (asks.chosen(ans) or {}).get("id")
        if picked == "o0" and yolo.on(r):
            return "release"
        if picked not in asks.ACTING and not (picked == "fresh" and yolo.on(r)):  # YOLO's last turn: another agent, then on
            return None
        return "wait" if not did and fullsend.is_member(r) else "release"
    if ans.get("choice") is not None:
        return "release" if ans["choice"] == 0 else "paused"
    if (asks.chosen(ans) or {}).get("id") in asks.OWN:
        return "release" if did or not fullsend.is_member(r) else "wait"
    return "paused"


def _review_plan(r, card, sha, target, records):
    if _review_paused(r):
        return {"do": "skip", "why": "diff re-review waits for the workspace to resume"}
    action = {"do": "rereview", "sha": sha, "target": target, "assignment": ws_state.situation_token(card)}
    if interrupted := _interrupted_rereview_guard(r, card, sha, target, records):
        return action | interrupted if interrupted["do"] == "rereview" else interrupted
    hold = card.get("rereview_hold") or {}
    if (hold.get("sha"), hold.get("target")) != (sha, target):
        return action
    records = ws_state.decision_records() if records is None else records
    hold = _with_auto_id(hold, records)
    ans = fork_answer(hold, records)
    verdict = _hold_answer(ans, hold, r)
    if verdict == "wait":
        return {"do": "skip", "why": "diff re-review waits for the chosen action to run"}
    if verdict == "paused":
        return {"do": "skip", "why": "the user paused diff re-review"}
    if verdict == "release":
        return action | {"retry_review": ans.get("id") or ans["answered"]}
    if hold.get("delivering") and not _review_question_delivered(hold):
        return action  # interrupted before delivery, rerun the check and ask again
    if "retry_at" in hold:
        if time.time() >= hold["retry_at"]:
            return action
        return {"do": "skip", "why": "diff re-review awaits a fresh audit", "recheck_at": hold["retry_at"]}
    # Older holds can share the key of an already answered question. Restore the missing question, never reuse its answer.
    old = fork_record(hold, records) if not ans else None
    if old and greenlight._is_num(old.get("answered")) and _hold_answer(old, hold, r) == "release":
        return {"do": "skip", "why": "diff re-review needs a new question", "ask_review": hold["ts"]}
    return {"do": "skip", "why": "diff re-review awaits a retry or new evidence"}


def _review_assignment_matches(r, card):
    expected = r.get("_review_assignment")
    return not _review_paused(r) and (not expected or (
        card.get("steward") and not card.get("steward_drift") and ws_state.situation_token(card) == expected
        and card.get("steward_pending_rereview_sha") == r["mr"]["sha"]
        and (not r.get("_fs_generation") or fullsend.generation(r) == r["_fs_generation"])))


def _review_current(r, card):
    """Revalidate the assignment and any human answer after a potentially long audit or gate run."""
    if not _review_assignment_matches(r, card):
        return False
    if not r.get("_review_assignment"):
        return True
    mr = r["mr"]
    current = _review_plan(r, card, mr["sha"], mr.get("target_branch") or "", None)
    return current["do"] == "rereview" and current.get("retry_review") == r.get("_retry_review")


def _steward_plan_guard(r, card, records=None):
    """Check steward-mode head/target drift and post-agent diff re-review before normal orchestrate actions."""
    mr = r.get("mr") or {}
    if not mr.get("iid") or mr.get("state") != "opened":
        return None
    sha, target = mr.get("sha") or "", mr.get("target_branch") or ""
    drift = card.get("steward_drift")
    if drift and _drift_confirmed_in_inbox(drift, ws_state.decision_records() if records is None else records):
        return {"do": "confirm_drift"}
    if drift and drift.get("kind") == "head_changed" and fullsend.is_member(r):  # full send: Chief takes the new head (a pause from
        return {"do": "confirm_drift"}  # before it joined, or checked_merge's); the diff re-review still has to pass before merge
    if card.get("steward") or drift:
        if act := _steward_drift_action(card, sha, target, drift):
            return act
    if not card.get("steward") or ((r.get("agent") or {}).get("state") or "none") in ("working", "waiting"):
        return None
    if any(d.get("pending") for d in card.get("dispatches") or []):
        return None  # let plan()'s pending/interrupted-launch handler settle uncertain launches first
    pending_sha = card.get("steward_pending_rereview_sha") or ""
    nxt = r.get("next") or {}
    if nxt.get("step") == "no_conflicts" and mr.get("conflicts"):
        return None
    if sha and pending_sha == sha and sha != card.get("steward_reviewed_sha"):
        return _review_plan(r, card, sha, target, records)
    return None


def _parent_merged(r, old, new):
    """The PR was stacked on another one (its old target is that PR's branch), that one merged into the new target and its branch is
    gone: the forge moved this PR there, nobody chose it. A branch that's still there (a develop merged into main) moves nothing, so
    that change was somebody's. False when it can't be told, so you're asked.
    ponytail: looked up once, as the pause starts; a question already open isn't checked again. Re-check in the plan if those add up."""
    try:
        if greenlight.branch_exists(r["forge"], r["project"], old) is not False:  # None: the forge didn't say
            return False
        if r["forge"] == "github":
            hits = greenlight.gh("pr", "list", "-R", greenlight.forge_repo(r["project"]), "--head", old, "--state", "all", "--limit", "1",
                                 "--json", "state,baseRefName,isCrossRepository")
            return bool(hits) and (hits[0]["state"], hits[0]["baseRefName"], hits[0]["isCrossRepository"]) == ("MERGED", new, False)
        q = urllib.parse.urlencode({"source_branch": old, "state": "all", "order_by": "created_at", "per_page": 1})
        hits = greenlight.gl(f"projects/{greenlight.pid(r['project'])}/merge_requests?{q}")
        return (bool(hits) and (hits[0]["state"], hits[0]["target_branch"]) == ("merged", new)
                and hits[0]["source_project_id"] == hits[0]["target_project_id"])
    except Exception as e:  # noqa: BLE001 - asked instead
        print(f"orchestrate: parent of {ref_of(r)}: {e}", file=sys.stderr)
        return False


def _act_confirm_drift(r, name):
    """Apply a user's inbox confirmation of a pending head/target drift pause (full send: Chief's, for a head change or a merged
    parent's target)."""
    moved = (ws_state.load(r["card"]).get("steward_drift") or {}).get("kind") == "target_changed"
    c, pk = ws_state.confirm_drift(r["card"])
    chief = fullsend.is_member(r) and not _drift_confirmed_in_inbox({"ping_key": pk, "ts": 0}, ws_state.decision_records())
    if pk and pk in greenlight.pinged():
        with contextlib.suppress(Exception):
            greenlight.resolve(pk, "confirmed by Chief (full send)" if chief else "confirmed via inbox")
    if chief:  # the Full send log: the new head is taken, and re-reviewed before it can merge
        ws_state.record_activity(r["card"], f"Chief confirmed new target {c.get('steward_target') or ''}" if moved
                                 else f"Chief confirmed new head {(c.get('steward_head') or '')[:7]}", kind="decided",
                                 step=(r.get("next") or {}).get("step", ""),
                                 detail="its parent PR merged into it" if moved else "re-reviewing the diff before merge",
                                 ok=True, model=fullsend.model())
    log({"ws": name, "mr": ref_of(r), "did": "confirmed drift", "ok": True})
    return [f"confirmed drift on {name}" + (" (full send)" if chief else "")]


def _act_drift(r, name, a):
    """Pause the workspace card and ask the user (merge-held, human-only) when head SHA or target branch drifts. Full send:
    a head change is recorded and confirmed at once, with no ping, and so is a target the parent PR merged into; any other target
    change still asks."""
    key, ref = r["card"], ref_of(r)
    kind, old_val, new_val = a["kind"], a["old_value"], a["new_value"]
    sha, target = a.get("sha") or "", a.get("target") or ""
    if fullsend.is_member(r) and (kind == "head_changed" or _parent_merged(r, old_val, new_val)):
        with ws_state.lock():
            c = ws_state.load(key)
            c["steward_drift"] = {"kind": kind, "sha": sha, "target": target, "old_value": old_val, "ts": int(time.time()),
                                  "ping_key": (c.get("steward_drift") or {}).get("ping_key") or ""}  # an open question goes with it
            ws_state.save(c)
        return _act_confirm_drift(r, name)
    summary = (f"target branch changed ({old_val} → {new_val})" if kind == "target_changed"
               else f"head changed unexpectedly ({old_val[:8]} → {new_val[:8]})")
    ping_key = f"@drift:{key}:{ws_state.digest(f'{kind}:{sha}:{target}')}"
    cur = (ws_state.load(key).get("steward_drift") or {})
    old_ping = cur.get("ping_key")
    open_pings = greenlight.pinged()
    ping_ts = int(time.time())
    if old_ping and old_ping != ping_key and old_ping in open_pings:
        with contextlib.suppress(Exception):
            greenlight.resolve(old_ping, f"superseded by {summary}")
    _resolve_rereview_ping(key, f"superseded by {summary}")
    if ping_key not in open_pings:
        opt = f"Confirm target {new_val}" if kind == "target_changed" else f"Confirm head {new_val[:8]}"
        url = (r.get("mr") or {}).get("web_url") or ""
        greenlight.ping(f"{name}: paused — {ref} {summary}. {url}\nOptions: {opt} | Keep waiting",
                        key=ping_key, ws=[r["id"]], kind="merge-held", ask=True)
    with ws_state.lock():
        c = ws_state.load(key)
        cur = c.get("steward_drift") or {}
        if cur.get("kind") == kind and cur.get("sha") == sha and cur.get("target") == target:
            return [f"left {name}: paused on unconfirmed {kind}"]
        c["steward_drift"] = {"kind": kind, "sha": sha, "target": target, "old_value": old_val,
                              "ping_key": ping_key, "ts": ping_ts}
        ws_state.append_activity(c, f"Paused: {summary}", kind="drift", step=r["next"].get("step", ""),
                                 sha=sha, target=target, ok=False)
        ws_state.save(c)
    log({"ws": name, "mr": ref, "did": f"paused ({kind})", "ok": False})
    greenlight.note(name, f"{ref} {summary} → paused and asked the user (orchestrator)")
    return [f"paused {name}: {summary}"]


def _resolve_rereview_ping(key, why):
    prefix = f"@rereview:{key}:"
    for pk in [k for k in greenlight.pinged() if k.startswith(prefix)]:
        with contextlib.suppress(Exception):
            greenlight.resolve(pk, why)


def _rereview_live_ready(r, peers):
    """Run fresh live worktree/agent/MR/peer pre-launch guards before dispatching a re-review fix."""
    try:
        live = live_worktree(r)
    except Exception as e:  # noqa: BLE001
        return f"couldn't re-read workspace before re-review fix: {_failed_preflight_read(r, e)}"
    if _workspace_changed(r, live):
        return "workspace branch, link, or goal changed during diff re-review"
    if active_agent_blocks(live, r, False):
        return "an agent started or is waiting during diff re-review"
    try:
        if (r.get("mr") or {}).get("iid") and current_mr_state(r) != scanned_mr_state(r):
            return "MR head or lifecycle step changed during diff re-review"
    except Exception as e:  # noqa: BLE001
        return f"couldn't re-read MR state during diff re-review: {_failed_preflight_read(r, e)}"
    for peer in _linked_peers(r, peers):
        try:
            other = live_worktree(peer)
        except Exception as e:  # noqa: BLE001 - fail closed on peer lookup failure
            return f"couldn't recheck linked workspace before re-review fix: {_failed_preflight_read(r, e)}"
        if other is None or _active_agents(other):
            return "another workspace has an active agent for this MR"
        if any(d.get("pending") for d in ws_state.load(peer["card"]).get("dispatches") or []):
            return "another workspace has a pending launch for this MR"
    return None


def _ask_review_retry(r, name, hold, reason):
    url = (r.get("mr") or {}).get("web_url") or ""
    # Full send can choose an acting answer. Retries and overrides stay with the user.
    return greenlight.ping(f"{name}: {reason.lower()} at {hold['sha'][:8]} ({hold.get('summary') or 'see the audit'}). {url}\nOptions: retry on next tick | leave it",
                           key=hold["ping_key"], ws=[r["id"]], kind="agent-stuck", ask=True, dedupe="open")


def _rereview_fail_closed(r, name, sha, target, summary, reason):
    """Record a fail-closed diff re-review error/stall without advancing steward_reviewed_sha, and ping the user. In Full send
    an audit that couldn't run is retried by itself first (hold["quiet"]): only its second failure in a row is a question."""
    key, ref = r["card"], ref_of(r)
    ping_key = f"@rereview:{key}:{sha[:12]}"
    hold = {"sha": sha, "target": target, "ping_key": ping_key, "ts": int(time.time()), "summary": summary[:500]}
    if reason == "Re-review fix dispatch failed" and fullsend.is_member(r):
        hold["retry_at"] = time.time() + REJUDGE_EVERY
    if reason == "Diff re-review error":
        import audit  # noqa: PLC0415
        hold["retry_at"] = time.time() + audit.RETRY + 1 if fullsend.is_member(r) else 0
    with ws_state.lock():
        c = ws_state.load(key)
        if not _review_current(r, c):
            return [f"left {name}: diff re-review assignment changed"]
        previous = c.get("rereview_hold") or {}
        same_hold = (previous.get("sha"), previous.get("target")) == (sha, target) and bool(previous.get("ping_key"))
        quiet = reason == "Diff re-review error" and bool(hold["retry_at"]) and not same_hold and not r.get("_retry_review")
        if same_hold and not r.get("_retry_review"):
            hold["ping_key"] = previous["ping_key"]
            hold["ts"] = previous["ts"]  # an answer during the automatic retry still applies
            hold |= {f: previous[f] for f in ("consumed", "auto_id") if previous.get(f)}
        elif r.get("_retry_review"):
            hold["consumed"] = r["_retry_review"]
        else:
            # An earlier question can have been answered in this same second, before this new hold existed.
            prior = fork_record(hold, ws_state.decision_records())
            if prior and greenlight._is_num(prior.get("answered")):
                hold["consumed"] = prior.get("id") or prior["answered"]
        c.update(steward_head=sha, steward_pending_rereview_sha=sha, rereview_hold=hold | {"quiet" if quiet else "delivering": True})
        ws_state.append_activity(c, f"{reason} at {sha[:8]} (fail-closed)", kind="rereview",
                                 step=r["next"].get("step", ""), sha=sha, target=target, detail=summary, ok=False)
        ws_state.save(c)
    if quiet:
        fullsend.wake(r, hold["retry_at"])
        log({"ws": name, "mr": ref, "did": "rereview retrying", "ok": False})
        return [f"left {name}: {reason.lower()} (fail-closed), retrying by itself before asking: {hold['summary']}"]
    if r.get("_retry_review") or not _review_question_delivered(hold):
        sent = _ask_review_retry(r, name, hold, reason)
        if not sent or (isinstance(sent, dict) and sent.get("deduped") and not sent.get("open")):
            return [f"left {name}: diff re-review failed closed, retry question could not be delivered"]
        if isinstance(sent, dict) and (aid := _auto_answer_id(sent.get("asked"))):
            hold["auto_id"] = aid  # its Undo re-asks under @undo:<aid>: fork_record reads that answer too
        if isinstance(sent, dict) and sent.get("deduped") and sent.get("open") and sent.get("key"):
            hold["ping_key"] = sent["key"]
            if greenlight._is_num(sent_ts := greenlight.pinged().get(sent["key"])):
                hold["ts"] = min(hold["ts"], int(sent_ts))
    with ws_state.lock():
        c = ws_state.load(key)
        if _review_assignment_matches(r, c):
            c["rereview_hold"] = hold
            ws_state.save(c)
    if hold.get("retry_at"):
        fullsend.wake(r, hold["retry_at"])
    log({"ws": name, "mr": ref, "did": "rereview held", "ok": False})
    return [f"left {name}: {reason.lower()} (fail-closed): {hold['summary']}"]


def _with_auto_id(hold, records):
    """The hold with its auto answer's audit id, found again from its record if a crash came between asking and saving it."""
    if hold.get("auto_id") or not hold.get("ping_key"):
        return hold
    rec = fork_record(hold, records) or {}
    aid = _auto_answer_id(rec.get("id")) if rec.get("answer_via") in ("auto", "deadline") else None
    return hold | {"auto_id": aid} if aid else hold


def _auto_answer_id(rid):
    """The autonomy audit id of the answer Full send or deadline default gave itself on record rid, or None."""
    if not rid:
        return None
    import autonomy  # noqa: PLC0415
    return next((a["id"] for a in reversed(autonomy.audit_log())
                 if a.get("act") in ("auto", "deadline") and a.get("record") == rid and not a.get("cancelled")), None)


def _repair_row(r):
    """Use the same builder route at quota preflight and dispatch, even when the blocked step is verification."""
    return {**r, "_base_next": r.get("_base_next") or r["next"],
            "next": {"owner": "agent", "step": "review", "action": "Repair contract failure"}}


def _rereview_dispatch_fix(r, name, sha, target, summary, peers):
    """Dispatch one fix agent for contract failures on sha; fail closed without advancing steward_reviewed_sha."""
    if r.get("_deferred"):
        return [f"left {name}: {r['_deferred']}"]
    key, ref = r["card"], ref_of(r)
    fix_sig = f"rereview@{sha}"
    card = ws_state.load(key)
    if not _review_current(r, card):
        return [f"left {name}: diff re-review assignment changed"]
    prior = [d for d in card["dispatches"] if d.get("sig") == fix_sig
             and not ws_state.died_on_quota(d, r, card["dispatches"])]
    allowed = (r.get("mr") or {}).get("role") == "author" and may_push(r) and not held(r)
    if fullsend.is_member(r) and fullsend.relation(r) in ("dirty", "diverged", "rebase", "merging"):
        return _rereview_fail_closed(r, name, sha, target, summary, "Inspect local work before re-review repair")
    ahead = local_ahead(r) if allowed else None
    if ahead and not ahead[1]:
        return dirty_ahead(r, name, ahead[0])
    push_only = bool(ahead)
    if prior and not r.get("_retry_review") and (not push_only or any(d.get("role") == "push" for d in prior)):
        return _rereview_fail_closed(r, name, sha, target, summary, "Diff re-review still failing after fix")
    if why := _rereview_live_ready(r, peers):
        return [f"left {name}: {why}"]
    role = "push" if push_only else "build"
    repair = _repair_row(r)
    repair["_repair"] = {"summary": summary, "may_push": allowed, "push_only": push_only}
    exhausted = exhausted_of(r) if "out of tokens" in r["next"].get("action", "") else set()
    if hold := launch_hold(repair, card, exhausted):
        return [f"left {name}: {hold}"]
    assignment = record_dispatch(r, fix_sig, expected=ws_state.situation_token(card), role=role)
    if assignment is False:
        return [f"left {name}: card assignment changed before re-review fix launch"]
    agent, err = dispatch(repair, ws_state.load(key), assignment=assignment, exhausted=exhausted, peers=peers)
    if agent:
        if record_dispatch(r, fix_sig, agent, expected=assignment) is False:
            return [f"dispatch recording failed on {name}: accepted launch belongs to an older card assignment"]
        with ws_state.lock():
            c = ws_state.load(key)
            c.update(steward_head=sha, steward_pending_rereview_sha=sha,
                     steward_expecting_from_sha=sha, steward_last_agent_state="working")
            ws_state.append_activity(c, f"Re-review failed at {sha[:8]}; dispatched {agent}", kind="rereview",
                                     step=r["next"].get("step", ""), sha=sha, target=target, detail=summary, ok=False,
                                     agent=agent, model=launched_model(agent), role=role)
            ws_state.save(c)
        _resolve_rereview_ping(key, f"dispatched {agent} to fix contracts")
        log({"ws": name, "mr": ref, "did": f"dispatched {agent} (rereview)", "ok": True, "step": "review",
             "model": launched_model(agent)}, row=r)
        return [f"dispatched {agent} to {name}: re-review fix ({summary[:80]})"]
    if _launch_rejected(err):
        clear_pending(r, fix_sig, assignment)
        if _BUSY_LAUNCH_RE.search(err):
            return [f"left {name}: {err}"]
        return _rereview_fail_closed(r, name, sha, target, f"{summary}; dispatch failed: {err[:120]}", "Re-review fix dispatch failed")
    with ws_state.lock():
        c = ws_state.load(key)
        c.update(steward_head=sha, steward_pending_rereview_sha=sha)
        ws_state.append_activity(c, f"Re-review fix launch uncertain at {sha[:8]}", kind="rereview",
                                 step=r["next"].get("step", ""), sha=sha, target=target, detail=err[:160], ok=False)
        ws_state.save(c)
    fullsend.wake(r, time.time() + 120)
    log({"ws": name, "mr": ref, "did": "rereview dispatch uncertain", "ok": False})
    return [f"dispatch failed on {name}: {err[:150]}"]


def _claim_hold_answer(rid):
    """Mark the inbox answer a re-review consumes as carried out ("over", which _hold_answer still reads as a release), so
    asks.run_answers never runs an acting pick that was left unclaimed (Full send off) once Full send comes back on."""
    if not rid:
        return
    with greenlight.decisions.book() as book:
        for d in book:
            if d["id"] == rid and not d.get("did"):
                d.update(did="over", did_at=int(time.time()))


def _act_rereview(r, name, a, peers=()):
    """Re-review the diff at the head SHA via audit.merge_audit after a code agent finishes; fail closed on error."""
    import audit
    key, ref, mr = r["card"], ref_of(r), r.get("mr") or {}
    sha, target = a.get("sha") or "", a.get("target") or ""
    if a.get("assignment"):
        r = {**r, "_review_assignment": a["assignment"], "_retry_review": a.get("retry_review")}
        card = ws_state.load(key)
        if (not _review_current(r, card) or (sha, target) != (mr.get("sha"), mr.get("target_branch") or "")):
            return [f"left {name}: diff re-review assignment or answer changed"]
        _claim_hold_answer(a.get("retry_review"))
    if clear_sig := a.get("clear_interrupted"):
        with ws_state.lock():
            c = ws_state.load(key)
            c["dispatches"] = [d for d in c.get("dispatches") or []
                               if not (d.get("sig") == f"rereview@{sha}" and d.get("agent") == "launch interrupted")]
            c.get("forks", {}).pop(clear_sig, None)
            ws_state.save(c)
    if not r.get("path"):
        verdict = {"ok": False, "failed": [], "error": "no local worktree path to run diff re-review"}
    elif gate := local_gate_failure(r, sha, target=target):  # deterministic checks before the model re-review: a failure goes straight back
        import local_gates  # noqa: PLC0415
        log({"ws": name, "mr": ref, "did": "local gate failed before re-review", "ok": False})
        return _rereview_dispatch_fix(r, name, sha, target, local_gates.failure_text(gate, 400), peers)
    else:
        goal = audit.goal_of(r, mr) or r.get("goal") or mr.get("title") or ""
        try:
            verdict = audit.merge_audit(r["path"], sha=sha, target=target, goal=goal,
                                        project=r["project"], iid=mr["iid"], forge=r["forge"], tag=audit.ident(r, mr),
                                        **({"refresh": True} if a.get("retry_review") else {}))
        except Exception as e:  # noqa: BLE001 - fail closed on any audit error
            verdict = {"ok": False, "failed": [], "error": f"{type(e).__name__}: {e}"}
    if yolo.assumed_good(r, verdict):
        verdict = {**verdict, "ok": True}
    if verdict.get("closed"):
        _resolve_rereview_ping(key, "PR/MR already merged or closed")
        return [f"left {name}: already merged or closed"]
    if verdict.get("ok") and not verdict.get("unverified"):
        detail = audit.summary(verdict)
        with ws_state.lock():
            c = ws_state.load(key)
            if not _review_current(r, c):
                return [f"left {name}: diff re-review assignment changed"]
            c.pop("rereview_hold", None)
            c.update(steward_reviewed_sha=sha, steward_head=sha, steward_pending_rereview_sha="")
            ws_state.append_activity(c, f"Re-reviewed diff at {sha[:8]}", kind="rereview",
                                     step=r["next"].get("step", ""), sha=sha, target=target, detail=detail, ok=True)
            ws_state.save(c)
        _resolve_rereview_ping(key, f"re-review passed at {sha[:8]}")
        log({"ws": name, "mr": ref, "did": "re-reviewed diff", "ok": True}, row=r)
        return [f"re-reviewed {name} at {sha[:8]}: ok"]
    summary = audit.summary(verdict) if not verdict.get("unverified") else "audit unverified (local fallback)"
    if verdict.get("inconclusive"):
        reason = "Diff re-review error" if fullsend.is_member(r) and audit._retryable_rejudge(verdict) else "Scope audit inconclusive"
        return _rereview_fail_closed(r, name, sha, target, summary, reason)
    if verdict.get("failed"):
        return _rereview_dispatch_fix(r, name, sha, target, summary, peers)
    return _rereview_fail_closed(r, name, sha, target, summary, "Diff re-review error")


def dispatch_cap(rows, cards):
    return _orch_planner.dispatch_cap(rows, cards, opts=OPTS, room_fn=guardrails.room)


def exhausted_of(r):
    """The agent the scan's handoff says ran out of tokens, unless the limit recorded for it has lapsed since. Its pane
    keeps the limit line after the reset: once the limit lapses it's a candidate again, so a row never waits on the
    others' resets. With no limit recorded, the screen is what's known."""
    agent = r.get("agent") or {}
    a, model = agent.get("type"), agent.get("model")
    try:
        name = harness.canonical(a)
        if subscriptions.for_harness(name) != [{"id": "default", "label": "Default"}]:
            return set()
        if model and harness.is_capped(name, model):
            return set()  # the candidate filter can skip the capped model or account at the right scope
        lapsed = harness.limit_lapsed(name, model=model)
    except Exception:  # noqa: BLE001 - an unreadable limit: trust the screen
        lapsed = False
    return set() if lapsed else {a}


def quota_hold(r, card, exhausted=(), order=None):
    order = subscriptions.expand_order(route_order(r, card, exhausted=exhausted)) if order is None else order
    return _orch_guards.quota_hold(
        r, order,
        split_capped_fn=harness.split_capped, emit_quota_fn=guardrails.emit_quota,
        wake_fn=fullsend.wake, label_fn=_label, until_text_fn=harness.until_text,
    )


def launch_hold(r, card, exhausted=()):
    """Why this launch waits: every candidate out of quota, or over its quota_throttle_pct headroom; else None."""
    order = subscriptions.expand_order(route_order(r, card, exhausted=exhausted))
    ready = harness.split_capped(order)[0]  # as dispatch: capped candidates are dropped before the throttle
    return quota_hold(r, card, order=order) or throttle_hold(r, card, order=ready)


def throttle_hold(r, card, exhausted=(), order=None):
    cfg = OPTS.get("quota_throttle_pct")
    order = (subscriptions.expand_order(route_order(r, card, exhausted=exhausted)) if order is None else order) if cfg else []
    return _orch_guards.throttle_hold(
        r, order, quota_throttle_pct=cfg,
        split_throttled_fn=guardrails.split_throttled, emit_quota_fn=guardrails.emit_quota, label_fn=_label,
    )


_TICK_RECORDS: list = []  # plan_tick's one read of the user's answers (parked()), for the plan() under it
_REPLAN_CAP: list[tuple[int, str]] = []  # act's re-plan of one row: the (launches left, why) it already counted across the whole fleet


def _note_fleet_cap(acts, why, rows, cards):
    """One `guard` event for a plan whose dispatches max_concurrent_agents held back."""
    held = sum(a.get("why") == why for a in acts)
    if held and why.startswith("dispatch cap:") and not _REPLAN_CAP:
        diag.event("guard", guard="concurrency", did="skip", n=guardrails.live_agents(rows, cards),
                   cap=OPTS.get("max_concurrent_agents"), held=held)


def fork_record(v, records):
    """Undo re-asks under its own key. The most recent question supersedes the old automatic answer."""
    keys = {v.get("ping_key")} if v.get("ping_key") else set()
    if v.get("auto_id"):
        keys.add(f"@undo:{v['auto_id']}")
    return next((d for d in reversed(records) if isinstance(d, dict) and (d.get("key") in keys or keys.intersection(d.get("loop_keys", ())))), None)


def fork_answer(v, records):
    rec = fork_record(v, records)
    if (not rec or rec.get("undone") or rec.get("did") in ("undone", "stale", "failed", "late")
            or (rec.get("answer_via") == "deadline" and rec.get("did") not in ("done", "over"))):
        return None
    return rec if greenlight._is_num(rec.get("answered")) and rec["answered"] >= v.get("ts", 0) else None


def _human_verdict(v, records):
    v = _with_auto_id(v, records)  # here, so the scan's hold and the planner agree: an undone answer's question is yours
    if v.get("auto_id") and (fork_record(v, records) or {}).get("key") == f"@undo:{v['auto_id']}":
        return True
    ans = fork_answer(v, records)
    return ans.get("answer_via") not in ("auto", "deadline") if ans else v.get("provider") == "user"


def _attempt_key(r, s, assignment, generation):
    """The step and head (sig), assignment, enrollment and step-specific evidence. Job IDs are checked separately."""
    mr = r.get("mr") or {}
    evidence = ((mr.get("threads_fingerprint"), mr.get("threads")) if s.startswith("threads@") else
                (mr.get("verify") or {}).get("ts") if s.startswith("verified-fix@") else None)
    return ws_state.digest(json.dumps([assignment, generation, s, evidence]))


def _attempts(r, card, s, generation):
    if not generation:
        return 0
    rec = card.get("fs_recovery") or {}
    if rec.get("key") != _attempt_key(r, s, ws_state.situation_token(card), generation):
        return 0
    ci = ci_mark(r).get("ci")
    if ci and rec.get("ci") and ci != rec["ci"]:
        return 0  # a different failed run, even if the jobs have the same names
    return rec["attempts"]


def _conflict_turn(r):
    mr = r.get("mr") or {}
    return (r["next"]["step"] == "no_conflicts" and not r["next"].get("cascade")
            and mr.get("role") == "author" and mr.get("conflicts") is True and mr.get("sha") and mr.get("target_branch"))


def _record_conflict(r, card, pending):
    if not (_conflict_turn(r) and pending["role"] == "build" and pending["sig"].startswith("no_conflicts@")):
        return
    if fullsend.generation(r) != pending["generation"]:
        return
    old = fullsend.conflict_history(r, card)
    target, head = fullsend.conflict_target(r), r["mr"]["sha"]
    repeat = bool(old["attempts"] and (old["sha"] != head or old["onto"] and target and old["onto"] != target))
    if not target and old.get("sha") == head:
        target = old["onto"]
    card["conflict_recovery"] = {**old, "sha": head, "onto": target, "attempts": old["attempts"] + 1,
                                 "repeats": old["repeats"] + int(repeat), "ts": pending["ts"]}
    pending["previous_conflict"] = old


def _record_attempt(r, card, pending):
    """Count only accepted launches. The journal of dispatches rolls over and is also shared with manual agents."""
    if generation := pending.get("generation"):
        s = pending["sig"]
        old = card.get("fs_recovery") or {}
        key = _attempt_key(r, s, pending["assignment"], generation)
        card["fs_recovery"] = {"key": key, "step": pending["step"], "attempts": _attempts(r, card, s, generation) + 1,
                               "ci": pending.get("ci") or (old.get("ci") if old.get("key") == key else None)}
        pending["recovery_key"] = key
        _record_conflict(r, card, pending)


def _retry_limit(r, s, cached, answered, attempts, repeated=None):
    """A human can release the pause once. A model, new ping key, or completion event cannot renew the budget."""
    if not repeated and attempts < MAX_AUTO_ATTEMPTS:
        return None
    if cached and (cached["choice"] == FORK[-1] or not cached.get("done")):
        if answered and answered.get("answer_via") not in ("auto", "deadline"):
            return None
        if cached.get("human_only") and not answered and cached["choice"] == FORK[-1]:
            return None
    why = f"{attempts} attempts at {s} left the same failure. Automatic retries are paused until new evidence arrives"
    if repeated:
        why = ("Conflict recovery tried a policy-checked integration without publishing. The PR and target are unchanged. "
               "Inspect the unresolved edits or authorize one retry with new instructions")
    return {"choice": FORK[-1], "provider": "rule", "why": why, "human_only": True, "ts": int(time.time()), **ci_mark(r),
            **({"conflict_target": repeated["onto"]} if repeated else {})}


def stale_for_full_send(r, cached, answered):
    """The fork verdict is judged again by the full-send model: an unanswered 'ask the user' that another model made before
    the workspace joined full send. Never one the user answered, a rule's verdict (an interrupted launch, or "judged X
    didn't move it either"), or a non-agent step's gate. Once: the new one
    is marked rejudged (it keeps the question's key and time, so an answer to it still counts)."""
    if (not cached or cached.get("choice") != FORK[-1] or answered or cached.get("provider") == "rule"
            or cached.get("awaiting_nonagent") or cached.get("rejudged")):
        return False
    m = fullsend.entry(r)
    return bool(m) and (cached.get("retry_model") or (cached.get("ts") or 0) < (m.get("since") or 0))




def rejudged(stale, v, ans):
    """The full-send model's verdict on a stale question, keeping the question's key and time (answers to it still count);
    None when the model didn't answer (an error, the local fallback): the one re-judge isn't spent, the next tick retries."""
    if str(ans.get("provider") or "local").startswith(("local", "decide error")):
        return None
    v = v | {"rejudged": True, "ts": stale.get("ts") or v["ts"]}
    pk = stale.get("ping_key")
    if pk and (v["choice"] != FORK[-1] or pk in greenlight.pinged()):  # acting: a late answer to it still counts; unsure:
        v |= {"ping_key": pk, "done": v["choice"] == FORK[-1]}          # the open question stays the one
    return v  # unsure and its question's gone: asked under a new key, as _ping skips a key sent in the last day


def given_back(stale, fails):
    """A stale verdict after a failed re-judge: counted, and after REJUDGE_TRIES the question is the user's again (asked
    under a new key if its own isn't open)."""
    v = stale | {"rejudge_fails": fails, "rejudge_at": int(time.time()), "rejudged": fails >= REJUDGE_TRIES}
    if fails >= REJUDGE_TRIES and stale.get("ping_key") not in greenlight.pinged():
        v = {k: x for k, x in v.items() if k != "ping_key"} | {"done": False}
    return v


def left_it(v):
    """Check for a late hold or a withdrawn retry authorization before launching."""
    if not v or not v.get("ping_key"):
        return False
    records = ws_state.decision_records()
    ans = fork_answer(_with_auto_id(v, records), records)
    if v.get("provider") in ("auto", "deadline", "user") and v.get("choice") == FORK[0] and not ans:
        return True
    return bool(ans and ans.get("choice") != 0)


def parked(r, cards, records):
    """An agent row parked on its 'ask the user' fork (asked, not released by an answer, not up for a full-send re-judge):
    it waits on the user, so its owed verifier isn't verifying anything a sibling should wait for."""
    if not r.get("card"):
        return False
    card = cards.get(r["card"]) or ws_state.load(r["card"])
    hold = card.get("rereview_hold") or {}
    mr = r.get("mr") or {}
    if ((r.get("agent") or {}).get("state") != "working" and hold.get("sha")
            and (hold["sha"], hold.get("target")) == (mr.get("sha"), mr.get("target_branch"))
            and _review_plan({**r, "_deferred": ""}, card, hold["sha"], hold.get("target"), records)["do"] == "skip"):
        return True
    forks = card.get("forks") or {}
    if not forks:
        return False
    fork_key, v = fork_entry(r, card)
    if not (v and v.get("done") and v.get("choice") == FORK[-1]):
        return False
    if legacy_push_fork_cleared(r, card, fork_key):
        return False
    answered = fork_answer(v, records)
    return (not (answered and answered.get("choice") == 0) and not stale_for_full_send(r, v, answered)
            and not _released_by_dial(r, v, answered, fullsend.generation(r))
            and not publish_unparks(r, card, records))


def plan_tick(rows, cards, judge=True, peers=None):
    """Order overlapping work before the dispatch cap. Keep stack deferrals on the rows for act()'s one-row re-plan."""
    pool = rows if peers is None else list({r["id"]: r for r in [*peers, *rows]}.values())
    deferred, recs = _deferrals(pool, cards)
    for r in rows:
        r["_deferred"] = deferred.get(r.get("id"), "")
    ordered = conflict_radar.order_rows(rows)
    _TICK_RECORDS.append(recs)
    try:
        acts = plan(ordered, cards, judge)
        _describe_plan(rows, acts)
        return conflict_radar.order_acts(acts, rows)
    finally:
        _TICK_RECORDS.pop()


def _priority_blocked(r, card, generation, records, at_capacity):
    """A queued step waiting for a person, an audit or fresh evidence has nothing to protect."""
    mr, nxt = r.get("mr") or {}, r["next"]
    wait = card.get("full_send_wait") or {}
    if wait.get("generation", generation) != generation:
        wait = {}
    why = str(wait.get("why") or "")
    audit_wait = (wait.get("state") == "audit"
                  and not why.startswith("Checking published changes")
                  and not why.endswith("diff re-review waits for the workspace to resume")
                  and not (mr.get("sha") and card.get("steward_reviewed_sha") == mr.get("sha")
                           and not card.get("rereview_hold") and not why.startswith("Publication ")))
    cached_wait = wait.get("state") in ("human", "approval") or audit_wait or why.startswith("Decision required")
    if nxt["owner"] != "working" and cached_wait and (wait.get("sha"), wait.get("step")) == (mr.get("sha"), nxt["step"]):
        return True
    if (r.get("_fs_generation", generation) != generation
            or r.get("_stale_forge") or r.get("_mr_inconclusive") or r.get("_card_error") or r.get("_watchdog")
            or card.get("steward_drift") or mr.get("state") in ("merged", "closed")):
        return True
    intents = r.get("_intents") or {}
    if (_agent_waits(r) or intents.get("is_held") or intents.get("is_parked") or greenlight.publish_stop(r)
            or parked(r, {r["card"]: card}, records) or open_question(r)):
        return True
    if generation and nxt.get("owner") == "agent" and not guardrails.live_agents([r], {r["card"]: card}):
        if at_capacity:
            return True
        # Preview launch_hold without emitting quota events or scheduling a wake in the read-only plan.
        order = subscriptions.expand_order(route_order(r, card))
        ready, _ = harness.split_capped(order)
        return bool(order and not guardrails.split_throttled(ready, OPTS.get("quota_throttle_pct"), did=None)[0])
    return False


def _deferrals(pool, cards):
    """The plan and merge guard share the same stack deferrals; a blocked stack base releases its children."""
    held_ids = set()
    recs = None
    members = fullsend.members()
    at_capacity = not OPTS["max_dispatch"] or OPTS.get("max_concurrent_agents") is not None and not dispatch_cap(pool, cards)[0]
    edges = list(conflict_radar.stacked(pool))
    bases = {base["id"] for _, base in edges}
    for r in pool:
        r.pop("_defer_merge", None)
        if not r.get("card") or not r.get("id") or r["id"] not in bases:
            continue
        gen = fullsend.generation(r, snapshot=members)
        card = cards.get(r["card"]) or ws_state.load(r["card"])
        if recs is None:  # a reply landing mid-plan counts for every row next tick
            recs = ws_state.decision_records()
        if _priority_blocked(r, card, gen, recs, at_capacity):
            held_ids.add(r["id"])
    deferred = conflict_radar.deferrals(pool, greenlight.CONFIG, held_ids=held_ids, stack_edges=edges)
    return deferred, recs


def _plan_pending_interrupted(r, card, pending):
    return _orch_planner.plan_pending_interrupted(card, pending, sig_val=sig(r))


def _before_nonagent(r, card, nxt, records):
    """A stopped builder can leave commits while the old published head moves through CI to merge."""
    if nxt["owner"] not in ("ci", "greenlight") or nxt["step"] not in ("ci_green", "ready", "merge", "verified"):
        return None, records
    working = (r.get("agent") or {}).get("state") == "working"
    ready_verified = working and nxt["step"] == "ready" and greenlight._pass_verdict_in_session(r)
    if working and not ready_verified:
        return {"do": "skip", "why": "Agent is still working"}, records
    if records is None:
        records = ws_state.decision_records()
    if _agent_waits(r) or parked(r, {r["card"]: card}, records) or open_question(r):
        return waiting_publish(r, card, parked_row=True) or {"do": "skip", "why": "Waiting for your answer", "state": "human", "unasked": True}, records
    recovery = _recover_local(r, card)
    if recovery and working:
        return {"do": "skip", "why": "Agent is still working"}, records
    if recovery and recovery["do"] == "dispatch" and r.get("_deferred"):
        return {"do": "skip", "why": r["_deferred"]}, records
    return recovery, records


def _plan_nonagent(r, card, nxt, records):
    """Plan a non-agent step: check awaiting-nonagent interrupted forks and mechanical greenlight cmds."""
    forks = card.get("forks") or {}
    prior_question = forks.get(sig(r)) or {} if forks else {}
    if prior_question.get("awaiting_nonagent"):
        if records is None:
            records = ws_state.decision_records()
        answered = fork_answer(_with_auto_id(prior_question, records), records)
        if not answered:
            return {"do": "skip", "why": "interrupted launch needs the user's answer"}, records
        if answered.get("choice") != 0:
            return {"do": "skip", "why": "the user left the interrupted launch parked"}, records
    if fullsend.is_member(r):
        recovery, records = _before_nonagent(r, card, nxt, records)
        if recovery:
            return recovery, records
    if nxt["owner"] != "greenlight" or not (cmd := nxt.get("cmd")):
        return None, records
    checked_merge = isinstance(cmd, list) and len(cmd) > 2 and cmd[:3] == [
        sys.executable, str(Path(greenlight.__file__).resolve().with_name("audit.py")), "checked-merge",
    ]
    if not isinstance(cmd, list) or cmd[:1] not in (["glab"], ["gh"]) and not checked_merge:
        return {"do": "skip", "why": f"next.cmd isn't a glab/gh call: {cmd!r:.80}"}, records
    if "merge" in cmd and held(r):
        return {"do": "skip", "why": "the goal says hold: not merging"}, records
    if r.get("_deferred") and r.get("_defer_merge") and conflict_radar.merging_cmd(cmd):
        return {"do": "skip", "why": r["_deferred"]}, records
    return {"do": "cmd", "cmd": cmd, "action": nxt["action"]}, records


def _tag_push_fork(verdict, is_push_fork):
    return verdict | {"push_fork": True} if is_push_fork else verdict


def _load_cached_fork(r, card, s, records):
    """Load the cached fork verdict (and decision records if needed), normalizing interrupted retries.
    A verdict read from the other key (`verified@<pr>` for a push, or a push's for a dirty tree) names its source in `bridged`:
    it's saved there (set_fork) until a launch spends it. A push's verdict read for `verified@<pr>` keeps its cause."""
    key, cached = fork_entry(r, card, s=s)
    if cached:
        push_only = _is_push_only_fork(card, key)
        if s.startswith("verified@"):
            cached = _tag_push_fork(cached, key.startswith("verified-push@") or push_only)
        if key != s and not push_only:
            cached = cached | {"bridged": {"key": key, "ts": cached.get("ts")}}
    if cached and cached.get("ping_key"):
        if records is None:
            records = ws_state.decision_records()
        cached = _with_auto_id(cached, records)
    answered = fork_answer(cached, records or []) if cached else None
    if cached and not cached.get("done") and cached.get("ping_key") and cached.get("provider") in ("auto", "deadline", "user"):
        cached = cached | {"choice": FORK[-1], "done": True}  # interrupted between planning a retry and launching
    return cached, answered, records


def _plan_agent_fork(r, card, nxt, s, why, judge, records, attempts, generation, *, push_fork=False):
    """Resolve a non-mechanical agent fork via cached verdict, user answer, full-send rejudge, or decide_choice."""
    cached, answered, records = _load_cached_fork(r, card, s, records)
    repeated = _same_conflict(r, card) if generation else None
    if limit := _retry_limit(r, s, cached, answered, attempts, repeated):
        return {"do": "fork", "sig": s, "why": limit["why"], "verdict": _tag_push_fork(limit, push_fork)}, False, records
    if cached and cached["choice"] == FORK[-1] and answered and answered.get("choice") == 0:
        via = answered.get("answer_via")
        provider = "auto" if via == "auto" else "deadline" if via == "deadline" else "user"
        cached = {**cached, "choice": FORK[0], "provider": provider, "done": False, "why": f"{provider} chose dispatch again"}
    latest = next((d for d in card["dispatches"] if _same_situation(d, s, (r.get("mr") or {}).get("sha") or "")), None)
    if cached and cached.get("done") and cached["choice"] != FORK[-1] and latest and latest.get("judged"):
        why = (f"your '{cached['choice']}' didn't move it either" if cached.get("provider") == "user" else
               f"greenlight's judged '{cached['choice']}' didn't move it either")
        cached = _tag_push_fork({"choice": FORK[-1], "picked": None, "confidence": None, "provider": "rule",
                                 "why": why, "human_only": bool(generation), "ts": int(time.time()), **ci_mark(r)}, push_fork)
    if cached and (cached.get("rejudged") or cached.get("dial_released")) and not cached.get("done") and answered and answered.get("choice") != 0:
        cached = {**cached, "choice": FORK[-1], "provider": "user", "done": True, "why": "the user left it"}
        if judge:
            set_fork(r["card"], s, cached, ws_state.fork_token(card))
    stale = None
    if stale_for_full_send(r, cached, answered):
        stale, why, cached = cached, cached.get("why") or why, None
    elif _released_by_dial(r, cached, answered, generation):
        # Release in memory only; record_dispatch persists done=True on actual launch so a skipped tick never locks in a lowered dial.
        cached = {**cached, "choice": cached["picked"], "done": False, "dial_released": True}
    if not judge and not cached:
        return {"do": "fork", "sig": s, "why": why}, False, records
    if stale and stale.get("rejudge_at") and time.time() - stale["rejudge_at"] < REJUDGE_EVERY:
        return {"do": "skip", "why": "the full-send model didn't answer; it's asked again in a few minutes",
                "recheck_at": stale["rejudge_at"] + REJUDGE_EVERY}, False, records
    if not cached:
        rejudge_push = push_fork or bool(stale and stale.get("push_fork") and not latest)
        cached, skip_act = _judge_new_fork(r, card, nxt, s, why, stale, generation, push_fork=rejudge_push)
        if skip_act is not None:
            return skip_act, False, records
    consumed = cached["choice"] != FORK[-1] and not cached.get("done")
    return {"do": "fork", "sig": s, "why": why, "verdict": cached, "left": bool(answered and answered.get("choice") != 0)}, consumed, records


def _judge_new_fork(r, card, nxt, s, why, stale, generation, *, push_fork=False):
    """Run decide_choice for an uncached fork, persisting the verdict or returning a skip action."""
    state = {"workspace": r["name"], "step": nxt["step"], "owner": nxt["owner"], "action": nxt["action"],
             "agent": r.get("agent"), "card": {k: card[k] for k in ws_state.FIELDS}}
    ans = decide_choice(
        state,
        f"Greenlight's next step for workspace {r['name']} is: {nxt['action']}. "
        f"It can't be done mechanically because {why}. What should greenlight do?",
        FORK, context=ws_state.brief(card), model=fullsend.model() if generation else None,
    )
    if generation != fullsend.generation(r):
        return None, {"do": "skip", "why": "Full send handoff changed during judgment"}
    thresh = _min_confidence()
    provider = str(ans.get("provider") or "local")
    conf_v = fullsend.valid_confidence(ans.get("confidence"))
    low = conf_v is None or conf_v < thresh or provider.startswith(("local", "decide error"))
    cached = {"choice": FORK[-1] if low else ans["choice"], "picked": ans["choice"], "confidence": ans.get("confidence"),
              "provider": ans.get("provider"), "why": why, "ts": int(time.time()), **ci_mark(r),
              **({"push_fork": True} if push_fork else {})}
    if generation and not stale and provider.startswith(("local", "decide error")):
        stale = cached | {"choice": FORK[-1], "retry_model": True, "human_only": True}
    if stale and (cached := rejudged(stale, cached, ans)) is None:
        fails = stale.get("rejudge_fails", 0) + 1
        retry = given_back(stale, fails)
        set_fork(r["card"], s, retry, ws_state.fork_token(card))
        if stale.get("retry_model") and retry["rejudged"]:
            return retry, None
        if fails < REJUDGE_TRIES:
            fullsend.wake(r, retry["rejudge_at"] + REJUDGE_EVERY)
        if stale.get("retry_model"):
            return None, {"do": "skip", "why": f"Full send model unavailable, retry scheduled (try {fails} of {REJUDGE_TRIES})"}
        return None, {"do": "skip", "why": f"the full-send model didn't answer (try {fails} of {REJUDGE_TRIES}); its question stays open"}
    if stale and stale.get("bridged"):
        cached["bridged"] = stale["bridged"]
    if not set_fork(r["card"], s, cached, ws_state.fork_token(card)):
        return None, {"do": "skip", "why": "card changed while judging; retry from the current situation"}
    if fullsend.is_member(r):
        ws_state.record_activity(r["card"], f"Chief chose: {cached['choice']}", kind="decided", step=nxt["step"],
                                 detail=why[:200], ok=not low, model=fullsend.model(), prob=ans.get("confidence"))
    return cached, None


def _same_conflict(r, card):
    if _conflict_turn(r):
        prior = fullsend.conflict_history(r, card)
        target = fullsend.conflict_target(r)
        if prior["attempts"] and prior["sha"] == r["mr"]["sha"] and (not target or not prior["onto"] or prior["onto"] == target):
            return prior
    return None


def _waiting_for_slot(recovery, why):
    """Keep the publication status without giving a skipped action any dispatch authority."""
    wait = {"do": "skip", "why": why}
    if recovery and recovery.get("publish"):
        wait["waiting_commit"] = recovery["publish"]
    elif recovery and (note := _publication_wait({}, recovery)):
        wait.update(state=note[0], status=note[1] + " · " + why)
    return wait


def _handoff_pane_key(r):
    """The exhausted pane's key for a scan-driven out-of-tokens handoff, or ''."""
    if hp := r.get("_handoff_pane"):
        return str(hp)
    nxt = r.get("next") or {}
    if not (nxt.get("agent") and "out of tokens" in (nxt.get("action") or "")):
        return ""
    ag = r.get("agent") or {}
    return str(ag.get("pane_key") or ag.get("terminal") or "")


def _emit_quota_handoff(r, name, to_agent, outcome, *, reason="rate_limit", model=None):
    """Record a privacy-safe diag event for a quota handoff attempt or outcome."""
    nxt = r.get("next") or {}
    m = greenlight.OUT_OF_TOKENS_RE.search(nxt.get("action") or "")
    from_raw = nxt.get("quota_agent") or (m[1] if m else None) or (r.get("agent") or {}).get("type")
    from_h = harness.canonical(from_raw) or "unknown"
    to_h = harness.canonical(to_agent) if to_agent else "none"
    diag.event("guard", guard="quota", did="handoff", reason=reason, harness=from_h, to=to_h,
               outcome=outcome, role=dispatch_role(r),
               **({"model": guardrails.model_token(model)} if model else {}),
               ws_h=diag.h(name), **guardrails.step_fields(nxt.get("step")))


STALL_RESTART_CARD_FIELDS = (
    "forks", "fs_recovery", "rereview_hold",
    "steward", "steward_drift", "steward_pending_rereview_sha",
    "steward_reviewed_sha", "steward_head", "steward_target",
)


def _is_dirty_hold(recovery):
    hold = recovery.get("hold") if isinstance(recovery, dict) else None
    return bool(recovery and recovery.get("local_hold") and isinstance(hold, dict)
                and hold.get("status") == "dirty" and not hold.get("undo_of"))


def _can_retry_stall_dispatch(r, card, generation, *, s, attempts, waiting, records):
    """Core eligibility for a one-time automatic stall retry of card['dispatches'][0]."""
    if not generation or not r.get("card") or not card.get("dispatches"):
        return False
    d = card["dispatches"][0]
    if (d.get("sig") != s or d.get("generation") != generation
            or d.get("assignment") != ws_state.situation_token(card)):
        return False
    if _conflict_turn(r) or held(r) or open_question(r) or attempts >= MAX_AUTO_ATTEMPTS:
        return False
    fork_key, f = fork_entry(r, card, s=s)
    if f and not fork_superseded(r, f, records, allow_conflict_reset=attempts < MAX_AUTO_ATTEMPTS, card=card, s=fork_key):
        return False
    return not waiting


def can_restart_stall(r, card, generation):
    """True when watchdog may end a stalled session for a one-time retry."""
    if not generation or not r.get("card") or not card.get("dispatches"):
        return False
    base_next = {**r["next"], **(r.get("_base_next") or {})}
    if base_next.get("owner") != "agent":
        return False
    base_row = {**r, "next": base_next}
    if (base_row.get("agent") or {}).get("state") == "working":
        base_row["agent"] = {**base_row["agent"], "state": "done"}
    s = sig(base_row)
    attempts = _attempts(base_row, card, s, generation)
    _, f = fork_entry(base_row, card, s=s)
    need_recs = bool(f or (card.get("rereview_hold") or {}).get("sha") or card.get("steward_drift"))
    recs = ws_state.decision_records() if need_recs else []
    waiting = parked(base_row, {r["card"]: card}, recs)
    if not _can_retry_stall_dispatch(base_row, card, generation, s=s, attempts=attempts, waiting=waiting, records=recs):
        return False
    if _steward_plan_guard(base_row, card, recs):
        return False
    recovery = _recover_local(base_row, card)
    allow_dirty = card["dispatches"][0].get("role") == "build" and dispatch_role(base_row) == "build"
    return not recovery or (allow_dirty and _is_dirty_hold(recovery))


def _plan_agent(r, card, nxt, n, limit, limit_why, judge, records, generation):
    """Plan an agent-owned step: CI superseding, pending launch, settling, fleet cap, or fork."""
    s = sig(r)
    why, push_fork = _fork_reason(r, card, s)
    attempts = _attempts(r, card, s, generation)
    fork_key, f = fork_entry(r, card, s=s)
    if f and (generation or f.get("ci")) and f.get("ping_key") and records is None:
        records = ws_state.decision_records()
    if f and fork_superseded(r, f, records or [], allow_conflict_reset=attempts < MAX_AUTO_ATTEMPTS, card=card, s=fork_key):
        if judge and not drop_superseded(r, fork_key, f, card):
            return {"do": "skip", "why": "the prior decision changed or could not be retired, check again next tick"}, False, records
        card = {**card, "forks": {k: v for k, v in card["forks"].items() if k != fork_key}}
        fork_key, f = fork_entry(r, card, s=s)
    if pending := next((d for d in card["dispatches"] if d.get("pending")), None):
        return _plan_pending_interrupted(r, card, pending), False, records
    if (hpane := _handoff_pane_key(r)) and any(
            d.get("sig") == s and d.get("handoff_pane") == hpane for d in card["dispatches"]):
        return {"do": "skip", "why": "quota handoff already dispatched for this exhausted session"}, False, records
    waiting = generation and parked(r, {r["card"]: card}, records or [])
    pr_sha = (r.get("mr") or {}).get("sha") or ""
    latest = next((d for d in card["dispatches"] if _same_situation(d, s, pr_sha)), None)
    stalled_retry = bool(
        generation and latest and latest is card["dispatches"][0] and latest.get("stalled")
        and _can_retry_stall_dispatch(r, card, generation, s=s, attempts=attempts, waiting=waiting, records=records or [])
    )
    dirty_build_retry = bool(stalled_retry and latest and latest.get("role") == "build" and dispatch_role(r) == "build")
    recovery = (waiting_publish(r, card, parked_row=True) if waiting else _recover_local(r, card)) if generation else None
    if dirty_build_retry and _is_dirty_hold(recovery):
        recovery = None
    if not waiting and (ci_act := _ci_gate_action(r, card, generation)):
        if recovery and recovery.get("local_hold"):
            return recovery, False, records
        if ci_act["do"] != "ci_retry" or not generation:
            return ci_act, False, records
        if not recovery:
            relation = fullsend.relation(r)
            if relation in ("synchronized", "behind"):
                return ci_act, False, records
            if relation != "ahead" and not (relation == "dirty" and dirty_build_retry):
                why = "Waiting to compare the checkout with the PR head before retrying CI"
                return {"do": "skip", "why": why, "checkout_wait": True}, False, records
    if latest and time.time() - latest.get("ts", 0) < 120 and not latest.get("judged") and not (
            "out of tokens" in nxt["action"] and nxt.get("agent") and nxt["agent"] != latest.get("agent")):
        return _waiting_for_slot(recovery, "recent dispatch still settling"), False, records
    if r.get("_deferred"):
        return {"do": "skip", "why": r["_deferred"]}, False, records
    if recovery:
        if recovery["do"] == "dispatch" and n >= limit:
            return _waiting_for_slot(recovery, limit_why), False, records
        return recovery, recovery["do"] == "dispatch", records
    if stalled_retry:
        return ({"do": "skip", "why": limit_why}, False, records) if n >= limit else ({"do": "dispatch", "sig": s}, True, records)
    if generation and _conflict_turn(r):
        if r.get("_unpublished") or open_question(r):
            return {"do": "skip", "state": "human", "why": "Waiting for your answer before touching local work", "unasked": True}, False, records
        if _same_conflict(r, card):
            return _plan_agent_fork(r, card, nxt, s, why, judge, records, max(attempts, 1), generation)
        if not card["forks"].get(s) and fullsend.conflict_history(r, card)["attempts"] and attempts < MAX_AUTO_ATTEMPTS:
            return ({"do": "skip", "why": limit_why}, False, records) if n >= limit else ({"do": "dispatch", "sig": s}, True, records)
    token_switch = (
        latest and "out of tokens" in nxt["action"] and nxt.get("agent")
        and nxt["agent"] not in {d.get("agent") for d in card["dispatches"] if _same_situation(d, s, pr_sha)}
        and not (f and f["choice"] == FORK[-1])
    )
    if token_switch and attempts < MAX_AUTO_ATTEMPTS:
        return ({"do": "skip", "why": limit_why}, False, records) if n >= limit else ({"do": "dispatch", "sig": s}, True, records)
    if not why and (f or attempts):
        why = "an earlier verdict for this situation is still in effect"
    if not why:
        return ({"do": "skip", "why": limit_why}, False, records) if n >= limit else ({"do": "dispatch", "sig": s}, True, records)
    return _plan_agent_fork(r, card, nxt, s, why, judge, records, attempts, generation, push_fork=push_fork)


def plan(rows, cards, judge=True):
    """[{ws, do, ...}]: what this tick does, in order. judge=False: forks are reported, not sent to decide.py."""
    acts, n, records = [], 0, _TICK_RECORDS[-1] if _TICK_RECORDS else None
    rows = keyed(rows, migrate=False)
    limit, limit_why = _REPLAN_CAP[-1] if _REPLAN_CAP else dispatch_cap(rows, cards)
    members = fullsend.members()
    for r in rows:
        nxt, card = r["next"], cards.get(r["card"]) or ws_state.load(r["card"])
        generation = fullsend.generation(r, snapshot=members)
        act = lambda r=r, gen=generation, **a: acts.append({"ws": r["name"], "id": r["id"]} | ({"generation": gen} if gen else {}) | a)
        if _updating_base(r):
            act(do="skip", why="Updating branch after target CI recovery", recheck_at=time.time() + 60)
            continue
        if r.get("rebase"):
            act(do="skip", why="Rebase in progress", **({"unasked": True} if generation else {}))
            continue
        if r.get("_fs_generation") and generation != r["_fs_generation"]:
            act(do="skip", why="Full send handoff changed while scanning")
            continue
        if r.get("_stale_forge"):
            act(do="skip", why="forge listing failed this scan; the row is stale, so nothing is merged or dispatched")
            continue
        if r.get("_mr_inconclusive") or r.get("_card_error"):
            act(do="skip", why="MR lookup or card refresh is inconclusive; preserving the previous handoff")
            continue
        if card.get("steward_drift") and records is None:
            records = ws_state.decision_records()
        if guard := _steward_plan_guard(r, card, records):
            act(**guard)
            continue
        if goal := backfill_goal(r):
            act(do="goal", goal=goal)
        pending = next((d for d in card["dispatches"] if d.get("pending")), None)
        if pending and nxt["owner"] != "agent":
            act(**_plan_pending_interrupted(r, card, pending))
            continue
        if nxt["owner"] != "agent":
            res, records = _plan_nonagent(r, card, nxt, records)
            if res is None and generation and nxt["owner"] == "me" and (_agent_waits(r) or "asked" in nxt):
                # its question only: the push follows once the row is its step's again; a parked row's is yours alone, also
                # when its agent's reply made it yours before asking_holds could mark it parked
                records = ws_state.decision_records() if records is None else records
                res = waiting_publish(r, card, "asked" in nxt or parked(r, cards, records))
            if res is not None:
                if res["do"] == "dispatch":
                    if n >= limit:
                        res = _waiting_for_slot(res, limit_why)
                    else:
                        n += 1
                act(**res)
        else:
            res, consumed, records = _plan_agent(r, card, nxt, n, limit, limit_why, judge, records, generation)
            act(**res)
            if consumed:
                n += 1
    _note_fleet_cap(acts, limit_why, rows, cards)
    return acts


def _mark_publish_quota(r, c):
    """A recovery turn out of quota is marked as soon as a scan says so, not only once failed_dispatches judges it (after
    120 s): a moved target sends a fallback sooner, and the "out of tokens" handoff it reads is gone after that."""
    dead = [d for d in c["dispatches"] if (d.get("previous_conflict") or str(d.get("sig") or "").startswith(ws_state.PUBLICATION)) and not d.get("quota")
            and not d.get("judged") and ws_state.died_on_quota(d, r, c["dispatches"])]
    if not dead:
        return c
    with ws_state.lock():
        fresh = ws_state.load(r["card"])
        for d in fresh["dispatches"]:
            if any((d.get("sig"), d.get("ts")) == (x.get("sig"), x.get("ts")) for x in dead):
                d["quota"] = True
                if d.get("previous_conflict") and (fresh.get("conflict_recovery") or {}).get("ts") == d["ts"]:
                    fresh["conflict_recovery"] = d["previous_conflict"]
        ws_state.save(fresh)
        return fresh


def failed_dispatches(r, card):
    """The last dispatch ended (no agent working now) and the step is the same: a failed approach, recorded once."""
    d = card["dispatches"][0] if card["dispatches"] else None
    if not d or d.get("pending") or d.get("judged") or (r.get("agent") or {}).get("state") == "working" or r["next"]["owner"] != "agent":
        return None
    if d.get("step") != r["next"]["step"] or time.time() - d.get("ts", 0) < 120 or _dispatch_moved_on(d, r, card["dispatches"]):
        return None
    return d


def _dispatch_blocked(r, c, s, hpane):
    """True when another pending launch, an already-recorded handoff for this pane, or a stale rereview blocks launch."""
    if any(d.get("pending") for d in c["dispatches"]):
        return True
    if hpane and any(d.get("sig") == s and d.get("handoff_pane") == hpane for d in c["dispatches"]):
        return True
    return s.startswith("rereview@") and not _review_current(r, c)


def record_dispatch(r, s, agent=None, verdict=None, expected=None, role=None):
    """Record a launch on the card: pending (agent None), then the agent that took it. role: "verify", "push" or
    "build" (dispatch_role, last_builder); by default from the row."""
    with ws_state.lock():
        c = ws_state.load(r["card"])
        assignment = ws_state.situation_token(c)
        if expected is not None and assignment != expected:
            return False
        pending = next((d for d in c["dispatches"] if d.get("sig") == s and d.get("pending") and d.get("assignment") == (expected or assignment)), None)
        if agent is None:
            hpane = _handoff_pane_key(r)
            if _dispatch_blocked(r, c, s, hpane):
                return False
            mr = r.get("mr") or {}
            generation = fullsend.generation(r) if not s.startswith("rereview@") else ""
            started = int(time.time())
            c["dispatches"] = [{"ts": started, "agent": "launch pending", "step": r["next"]["step"], "sig": s,
                                "source": "orchestrate", "sha": mr.get("sha") or "", "mr_iid": mr.get("iid"),
                                "assignment": assignment, "pending": True, "role": role or dispatch_role(r),
                                **({"handoff_pane": hpane} if hpane else {}),
                                **({"one_turn": True} if s.startswith("publish@") else {}),  # fixes and pushes (publish_brief)
                                **({"spends": verdict["bridged"]} if verdict and verdict.get("bridged") else {}),
                                **({"generation": generation} if generation else {}), **ci_mark(r)}] + c["dispatches"]
        elif pending:
            if expected and assignment != expected:
                return False
            pending.update(agent=agent, pending=False, **{k: v for k, v in LAST_LAUNCH.items() if v})
            if s.startswith("rereview@"):
                c.pop("rereview_hold", None)
            if pending.get("generation") and pending["generation"] == fullsend.generation(r):
                _record_attempt(r, c, pending)
                ws_state.record_flow(c, {**r, "_fs_generation": pending["generation"], "_flow_launch": pending["role"]},
                                     "working", int(time.time()))
            if c.get("steward"):
                c["steward_expecting_from_sha"] = (r.get("mr") or {}).get("sha") or c.get("sha") or ""
                c["steward_last_agent_state"] = "working"
            _spend_bridged_fork(c, pending.pop("spends", None))
            if verdict:
                saved_v = {k: x for k, x in verdict.items() if k != "bridged"} | {"done": True}
                if s.startswith("verified@") and pending.get("role") != "push":
                    saved_v.pop("push_fork", None)
                if s.startswith("verified@") and not saved_v.get("push_fork") and _legacy_push_only_dispatches(c, s):
                    saved_v["for_verify"] = True
                c["forks"][s] = saved_v
                if legacy := legacy_push_fork_key(c, s, (r.get("mr") or {}).get("sha") or ""):
                    c["forks"].pop(legacy, None)
        else:
            return False  # assignment changed while Orca was accepting the launch
        ws_state.save(c)
        return assignment


def clear_pending(r, s, assignment=None):
    with ws_state.lock():
        c = ws_state.load(r["card"])
        rejected = [d for d in c["dispatches"] if d.get("sig") == s and d.get("pending") and
                    (assignment is None or d.get("assignment") == assignment)]
        for d in rejected:
            c["dispatches"].remove(d)
        ws_state.save(c)


def mark_interrupted(r, s, assignment=None):
    with ws_state.lock():
        c = ws_state.load(r["card"])
        for d in c["dispatches"]:
            if d.get("sig") == s and d.get("pending") and (assignment is None or d.get("assignment") == assignment):
                d.update(agent="launch interrupted", pending=False, judged=True)
                _spend_bridged_fork(c, d.pop("spends", None))  # it may have started: only a new answer launches again
                break
        ws_state.save(c)


def set_fork(name, s, v, expected=None, decision=None):
    """Save (or with None, drop) the verdict for `s`. One read from another key (`bridged`) stays there, re-judged or not,
    so its question has one home whatever is committed, undone or throttled before a launch."""
    if v and v.get("bridged"):
        s, v = v["bridged"]["key"], {k: x for k, x in v.items() if k != "bridged"}
    with ws_state.lock():
        c = ws_state.load(name)
        if expected is not None and ws_state.fork_token(c) != expected:
            return False
        if v is None:
            c["forks"].pop(s, None)
        else:
            c["forks"][s] = (v | {"for_verify": True}
                             if s.startswith("verified@") and not v.get("push_fork") and _legacy_push_only_dispatches(c, s) else v)
            if legacy := legacy_push_fork_key(c, s, _push_pr_sha({"sig": s})):
                c["forks"].pop(legacy, None)
        if decision:
            c["decisions_made"] = ws_state.push(c["decisions_made"], decision)
            c["noted_decisions"] = ws_state.push(c.get("noted_decisions", []), decision)
        ws_state.save(c)
        return True




def live_worktree(r, snapshot=None):
    """Use one tick-wide agent snapshot and a targeted fresh metadata read for every action."""
    if snapshot is None:
        try:
            shown = greenlight.orca("worktree", "show", "--worktree", f"id:{r['id']}")
            if "worktree" in shown and not shown["worktree"]:
                return None
            detail = shown.get("worktree") or {}
            if "agents" in detail:
                return {**detail, "worktreeId": r["id"], "agents": detail["agents"]}
        except Exception:
            detail = None
        ps = greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]
        row = next((w for w in ps if w.get("worktreeId") == r["id"]), None)
        if row is None:
            return None
        detail = detail or {}
        return {**row, **detail, "worktreeId": r["id"], "agents": detail.get("agents", row.get("agents", []))}
    row = snapshot.get(r["id"]) if isinstance(snapshot, dict) else next((w for w in snapshot if w.get("worktreeId") == r["id"]), None)
    if row is None:
        return None
    try:
        shown = greenlight.orca("worktree", "show", "--worktree", f"id:{r['id']}")
        if "worktree" in shown and not shown["worktree"]:
            return None  # the target disappeared after the tick snapshot
        detail = shown.get("worktree") or {}
    except Exception:
        fresh = greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]
        row = next((w for w in fresh if w.get("worktreeId") == r["id"]), None)
        if row is None:
            return None
        detail = {}  # the native backend supplies the live row through ps
    return {**row, **detail, "worktreeId": r["id"], "agents": detail.get("agents", row.get("agents", []))}


def branch_changed(r, live):
    return _orch_guards.branch_changed(r, live)


def link_changed(r, live):
    return _orch_guards.link_changed(r, live, linked_number_fn=greenlight.linked_number)


def _guard_steward_merge(r, sha):
    if not r.get("card"):
        return None
    card = ws_state.load(r["card"])
    target = (r.get("mr") or {}).get("target_branch") or ""
    sha_s = str(sha or "")
    if card.get("steward_drift"):
        return f"merge paused on unconfirmed {card['steward_drift'].get('kind', 'drift')}"
    if not card.get("steward"):
        return None
    if ws_state.is_stale_confirmed(card, sha_s, target):
        return "scan is stale after drift confirmation; rescan before merging"
    if card.get("steward_target") and target and card["steward_target"] != target:
        _act_drift(r, r["name"], {"kind": "target_changed", "old_value": card["steward_target"],
                                  "new_value": target, "sha": sha_s, "target": target})
        return f"target branch changed ({card['steward_target']} → {target}); paused and asked user"
    if card.get("steward_head") and sha_s != card["steward_head"] and not card.get("steward_expecting_from_sha"):
        _act_drift(r, r["name"], {"kind": "head_changed", "old_value": card["steward_head"],
                                  "new_value": sha_s, "sha": sha_s, "target": target})
        return f"head changed unexpectedly ({card['steward_head'][:8]} → {sha_s[:8]}); paused and asked user"
    return None


def _check_matching_peers(matching, by_id, *, merging, readying, goal_msg, check_holds=False, allow_ready_id=None):
    return _orch_guards.check_matching_peers(
        matching, by_id, merging=merging, readying=readying, goal_msg=goal_msg,
        check_holds=check_holds, allow_ready_id=allow_ready_id,
        workspace_changed_fn=_workspace_changed, merge_agent_blocks_fn=merge_agent_blocks,
        held_fn=held, stay_draft_fn=stay_draft,
    )


def _resolve_peer_repo_project(r, w, repo_id, projects_by_repo, *, fetch_missing, missing_err):
    if not (repo_id and w.get("repoId") and w["repoId"] != repo_id):
        return True, projects_by_repo, None
    if projects_by_repo is None:
        if not fetch_missing:
            return False, None, missing_err
        try:
            full = greenlight.orca("worktree", "list", "--limit", "10000")["worktrees"]
            projects_by_repo = {x["repoId"]: greenlight.forge_project(x.get("projectId")) for x in full if x.get("projectId")}
        except Exception as e:
            return False, None, f"couldn't identify a newly linked repository: {_failed_preflight_read(r, e)}"
    project = greenlight.forge_project(w.get("projectId")) or projects_by_repo.get(w["repoId"])
    if project != (r.get("forge"), r.get("project")):
        return (False, projects_by_repo, missing_err) if project is None else (False, projects_by_repo, None)
    return True, projects_by_repo, None


def _check_newly_linked_rows(r, rows, known_ids, repo_id, projects_by_repo, *,
                             merging, readying, fetch_missing, agent_msg, missing_err, fallback_branch=None):
    link_field = "linkedPR" if r.get("forge") == "github" else "linkedGitLabMR"
    mr = r.get("mr") or {}
    iid = str(mr.get("iid"))
    source_branch = mr.get("source_branch")
    if fallback_branch is not None and not source_branch:
        source_branch = fallback_branch
    for w in rows:
        same_link = str(greenlight.linked_number(w.get(link_field)) or "") == iid
        same_branch = (w.get("branch") or "").removeprefix("refs/heads/") == source_branch
        if w.get("worktreeId") in known_ids or not (same_link or same_branch):
            continue
        matched, projects_by_repo, err = _resolve_peer_repo_project(
            r, w, repo_id, projects_by_repo, fetch_missing=fetch_missing, missing_err=missing_err,
        )
        if err:
            return projects_by_repo, err
        if not matched:
            continue
        if _active_agents(w):
            return projects_by_repo, agent_msg
        goal = w.get("comment") or ""
        if merging and held(r, goal):
            return projects_by_repo, "a newly linked workspace says hold"
        if readying and stay_draft(r, goal):
            return projects_by_repo, "a newly linked workspace says keep draft"
    return projects_by_repo, None


def _guard_initial_linked_peers(r, live, snapshot, peers, *, merging, readying):
    matching = [r, *_linked_peers(r, peers)]
    allow_ready_id = r["id"] if readying and not merging else None
    for peer in matching:
        try:
            fresh = live_worktree(peer, snapshot)
        except Exception as e:
            return None, None, f"couldn't re-read merge goal: {str(e)[:100]}"
        if fresh is None or branch_changed(peer, fresh) or link_changed(peer, fresh):
            return None, None, "a linked workspace changed since the scan"
        if merge_agent_blocks(fresh, peer, allow_verified_ready=bool(allow_ready_id and peer["id"] == allow_ready_id)):
            return None, None, "an agent is still working on a linked workspace"
        if (fresh.get("comment") or "").strip() != (peer.get("comment") or "").strip():
            return None, None, "a linked workspace goal changed since the scan"
        if merging and (held(peer) or held(peer, fresh.get("comment") or "")):
            return None, None, "a linked workspace says hold now"
        if readying and (stay_draft(peer) or stay_draft(peer, fresh.get("comment") or "")):
            return None, None, "a linked workspace says keep draft"
    try:
        fresh_rows = greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]
    except Exception as e:
        return None, None, f"couldn't recheck linked workspaces: {str(e)[:100]}"
    by_id = {w.get("worktreeId"): w for w in fresh_rows}
    if err := _check_matching_peers(matching, by_id, merging=merging, readying=readying,
                                    goal_msg="a linked workspace goal changed during final check",
                                    allow_ready_id=allow_ready_id):
        return None, None, err
    projects_by_repo, err = _check_newly_linked_rows(
        r, fresh_rows, {p["id"] for p in matching}, live.get("repoId"), None,
        merging=merging, readying=readying, fetch_missing=True,
        agent_msg="an agent is still working on a newly linked workspace",
        missing_err="couldn't identify a newly linked repository",
    )
    return matching, projects_by_repo, err


def _guard_merge_prechecks(r, sha, peers, *, merging, readying):
    if merging and not sha:
        return "no scanned head commit to pin the merge to"
    if merging and "(full send)" in (r.get("next") or {}).get("action", "") and not fullsend.is_member(r):
        return "left full send since the scan: the merge is the user's again"
    if merging and peers and fullsend.is_member(r) and (why := _deferrals(peers, {})[0].get(r.get("id"))):
        return why
    if (merging or readying) and fullsend.is_member(r) and (r.get("mr") or {}).get("role") == "author" and (
            fullsend.relation(r) not in ("synchronized", "behind")):
        return "check for unpublished local work before advancing this PR"
    if merging and (steward_err := _guard_steward_merge(r, sha)):
        return steward_err
    return None


def _guard_live_and_forge(r, snapshot, *, merging, readying):
    try:
        live = live_worktree(r, snapshot)
    except Exception as e:  # noqa: BLE001
        return None, f"couldn't re-read the goal before merging: {str(e)[:100]}"
    if live is None:
        return None, "workspace gone since the scan"
    if branch_changed(r, live) or link_changed(r, live):
        return None, "workspace branch or linked request changed since the scan"
    if merging and held(r, live.get("comment") or ""):
        return None, "the goal says hold now"
    if (live.get("comment") or "").strip() != (r.get("comment") or "").strip():
        return None, "the goal changed since the scan"
    return live, None


def _guard_post_forge_state(r, *, readying):
    if readying and stay_draft(r):
        return "the goal says keep draft"
    if (r.get("mr") or {}).get("iid"):
        try:
            current = current_mr_state(r)
        except Exception as e:
            return f"couldn't re-read MR lifecycle: {str(e)[:100]}"
        if current != scanned_mr_state(r):
            return "MR head or lifecycle step changed since scan"
    try:
        latest_goal = live_worktree(r)
    except Exception as e:
        return f"couldn't re-read goal before forge action: {str(e)[:100]}"
    if _workspace_changed(r, latest_goal):
        return "goal changed since the scan"
    return None


def guard_merge(r, cmd, snapshot=None, peers=()):
    """Re-read the goal before any forge action; pin merges to the scanned head commit."""
    checked_merge = len(cmd) > 2 and cmd[:3] == [sys.executable, str(Path(greenlight.__file__).resolve().with_name("audit.py")), "checked-merge"]
    merging = checked_merge or cmd[1:3] in MERGE
    readying = "ready" in cmd or "--ready" in cmd
    sha = (r.get("mr") or {}).get("sha")
    fs_gen = fullsend.generation(r)
    if err := _guard_merge_prechecks(r, sha, peers, merging=merging, readying=readying):
        return None, err
    if (merging or readying) and (peer_err := fullsend.peer_hold(r, refresh=True)):
        return None, peer_err
    live, err = _guard_live_and_forge(r, snapshot, merging=merging, readying=readying)
    if err:
        return None, err
    matching, projects_by_repo = [], None
    if merging or readying:
        matching, projects_by_repo, err = _guard_initial_linked_peers(r, live, snapshot, peers, merging=merging, readying=readying)
        if err:
            return None, err
    if err := _guard_post_forge_state(r, readying=readying):
        return None, err
    if merging or readying:
        try:
            final_rows = greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]
        except Exception as e:
            return None, f"couldn't recheck linked workspaces after forge read: {str(e)[:100]}"
        final_by_id = {w.get("worktreeId"): w for w in final_rows}
        if err := _check_matching_peers(matching, final_by_id, merging=merging, readying=readying,
                                        goal_msg="a linked workspace goal changed during final check", check_holds=True,
                                        allow_ready_id=r["id"] if readying and not merging else None):
            return None, err
        _, err = _check_newly_linked_rows(
            r, final_rows, {p["id"] for p in matching}, live.get("repoId"), projects_by_repo,
            merging=merging, readying=readying, fetch_missing=False,
            agent_msg="an agent started on a newly linked workspace",
            missing_err="couldn't identify a newly linked repository after forge read",
        )
        if err:
            return None, err
    if fs_gen and fullsend.generation(r) != fs_gen:
        return None, "left full send since the scan: the merge is the user's again"
    return cmd + ((["--match-head-commit", sha] if cmd[0] == "gh" else ["--sha", sha]) if merging and not checked_merge else []), None


def run_cmd(cmd):
    """Run a row's next.cmd. glab/gh go through greenlight.run() (diag cmd span, 429 backoff; no plain retry: a merge or
    update is not repeated on a 5xx); anything else (audit.py checked-merge) runs here, handed the tick lock."""
    if cmd and Path(cmd[0]).name in greenlight.FORGE_TOOLS:
        try:
            fds = (TICK_LOCK_FD,) if TICK_LOCK_FD is not None else ()
            return True, greenlight.run(cmd, timeout=180, pass_fds=fds).strip()[-300:]
        except subprocess.TimeoutExpired as e:
            return False, f"TimeoutExpired: {e}"[-300:]
        except RuntimeError as e:
            return False, (getattr(e, "_gl_err", None) or str(e)).strip()[-300:]
    try:
        p = subprocess.run(bins.argv(cmd), capture_output=True, text=True, timeout=180,
                           pass_fds=(TICK_LOCK_FD,) if TICK_LOCK_FD is not None else ())
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, f"{type(e).__name__}: {e}"[-300:]
    return p.returncode == 0, (p.stdout + p.stderr).strip()[-300:]


def process_start(pid):
    """Use the scheduler's birth identity format when writing its phase marker."""
    from auto import process_start as scheduler_process_start
    return scheduler_process_start(pid)


def script(name, *args, timeout=900):
    t = time.monotonic()
    rc, out = _script(name, *args, timeout=timeout)
    diag.event("script", name=name.removesuffix(".py"), sub=args[0] if args else None, rc=rc, ok=rc == 0,
               secs=time.monotonic() - t, msg_class=diag.classify(out[-500:]) if rc else None)
    return rc, out


def _script(name, *args, timeout=900):
    marker = greenlight.STATE / f"orchestrator-phase-{os.getpid()}.pid"
    try:
        # The child waits for release until its process group is recorded for auto.py's timeout cleanup.
        read_fd, write_fd = os.pipe()
        try:
            p = subprocess.Popen([sys.executable, "-c", "import os,sys; sys.exit(1) if os.read(int(sys.argv[1]),1) != b'1' else None; os.execv(sys.executable,[sys.executable,*sys.argv[2:]])",
                                  str(read_fd), str(HERE / name), *args],
                                 pass_fds=(read_fd,) + ((TICK_LOCK_FD,) if TICK_LOCK_FD is not None else ()), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, start_new_session=True)
            os.close(read_fd)
            marker.write_text(json.dumps({"phase": p.pid, "phase_start": process_start(p.pid),
                                          "root_start": process_start(os.getpid()),
                                          "nonce": os.environ.get("GREENLIGHT_TICK_NONCE")}))
            os.write(write_fd, b"1")
        finally:
            with contextlib.suppress(OSError):
                os.close(read_fd)
            os.close(write_fd)
        try:
            out, _ = p.communicate(timeout=timeout)
            return p.returncode, out.strip()
        except subprocess.TimeoutExpired as e:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            return 124, f"TimeoutExpired: {e}"
    except OSError as e:
        return 124, f"{type(e).__name__}: {e}"
    finally:
        marker.unlink(missing_ok=True)


def phase_cards(rows):
    recs = ws_state.decision_records()
    joining = {k: m for k, m in fullsend.members().items() if m.get("joining")}
    by_id: dict = {}
    by_name: dict = {}
    for rec in recs:
        targets = [rec] + (rec.get("workspaces") or [])
        ids = {t.get("worktree_id") for t in targets if t.get("worktree_id")}
        for ident in ids:
            by_id.setdefault(ident, []).append(rec)
        if not ids:
            for name in {t.get("workspace") for t in targets if t.get("workspace")}:
                by_name.setdefault(name, []).append(rec)
    cards, moved = {}, []
    krows = keyed(rows)
    pre_touches: list[Any] = [ws_state._UNSET] * len(krows)
    if len(krows) > 1:
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
        with ThreadPoolExecutor(max_workers=min(6, len(krows))) as pool:
            futs = [pool.submit(ws_state._prefetch_touch, row) for row in krows]
            for i, fut in enumerate(futs):
                with contextlib.suppress(Exception):
                    pre_touches[i] = fut.result()
    for r, pt in zip(krows, pre_touches):
        try:
            candidates = by_id.get(r["id"], []) + by_name.get(r["name"], [])
            c, t = ws_state.observe(r, contract(r), candidates, _precomputed_touch=pt)
            if (m := joining.get(fullsend.norm(r.get("path")))) and not r.get("_stale_forge") and not r.get("_mr_inconclusive"):
                if fullsend.finish_join(r, m):
                    c = ws_state.load(r["card"])
        except Exception as e:  # noqa: BLE001 - a card is a help, never a blocker
            moved.append(f"{r['name']}: card failed: {e}")
            r["_card_error"] = str(e)[:120]
            continue
        c = _mark_publish_quota(r, c)
        if (d := failed_dispatches(r, c)):
            with ws_state.lock():
                c = ws_state.load(r["card"])
                latest = failed_dispatches(r, c)
                if latest and (latest.get("sig"), latest.get("ts")) == (d.get("sig"), d.get("ts")):
                    c["failed_approaches"] = ws_state.push(c["failed_approaches"], f"{d['agent']} dispatch for {d['step']} "
                                                           f"({time.strftime('%m-%d %H:%M', time.localtime(d['ts']))}) ended with the step unchanged: {r['next']['action'][:160]}")
                    latest["judged"] = True
                    if ws_state.died_on_quota(latest, r, c["dispatches"]):
                        latest["quota"] = True  # kept: after the reset its run still proved nothing about the situation
                        recovery = c.get("fs_recovery") or {}
                        if latest.get("recovery_key") and latest["recovery_key"] == recovery.get("key"):
                            recovery["attempts"] = max(0, recovery["attempts"] - 1)
                            verdict = c["forks"].get(latest["sig"]) or {}
                            if verdict.get("provider") == "user" and verdict.get("choice") == FORK[0]:
                                verdict["done"] = False  # revalidate the answer before spending the refunded retry
                    ws_state.save(c)
        if t:
            moved.append(f"{r['name']}: {t[0] or '(new)'} → {t[1]}")
        if r.get("_state_reset") or c.get("stale_pings"):
            open_pings = greenlight.pinged()
            mr = r.get("mr") or {}
            cur_sha, cur_target = mr.get("sha") or "", mr.get("target_branch") or ""
            target_drifted = bool(c.get("steward_target") and cur_target and cur_target != c["steward_target"])
            hold = c.get("rereview_hold") or {}
            active_rereview = (
                (hold["ping_key"] if hold.get("sha") == cur_sha and hold.get("ping_key") else f"@rereview:{r['card']}:{cur_sha[:12]}")
                if c.get("steward") and not c.get("steward_drift") and not target_drifted and not r.get("_goal_changed")
                and cur_sha and c.get("steward_pending_rereview_sha") == cur_sha
                else ""
            )
            keys = set(c.get("stale_pings") or []) | (
                {k for k in open_pings if k.startswith(stuck_key(r, "")) or
                 (k.startswith(f"@rereview:{r['card']}:") and k != active_rereview)}
                if r.get("_state_reset") else set()
            )
            retry = []
            for k in keys:
                if k in open_pings:
                    try:
                        if k.startswith(stuck_key(r, "") + "publish@"):
                            rec = next((d for d in reversed(candidates) if d.get("key") == k), None)
                            if rec and not greenlight.stuck_moot(k, rec, r, c):
                                continue
                        greenlight.resolve(k, f"situation changed: {r['next']['step']}")
                    except Exception:
                        retry.append(k)
            with ws_state.lock():
                fresh = ws_state.load(r["card"])
                remaining = [k for k in fresh.get("stale_pings") or [] if k not in keys or k in retry]
                remaining = ws_state.merge(remaining, retry)
                if fresh.get("stale_pings") != remaining:
                    fresh["stale_pings"] = remaining
                    ws_state.save(fresh)
                c = fresh
        cards[r["card"]] = c
    return cards, moved


def stuck_key(r, s):
    """Each new stuck question gets a unique key; a resolved one cannot suppress a later question."""
    return f"@stuck:{r['card']}:" + (uuid.uuid4().hex[:12] if s else "")


def _me_marker(r, cards):
    """(marker, marker file, already sent) for a row's owner-me question in its current situation."""
    card = cards.get(r.get("card")) or {}
    mr = r.get("mr") or {}
    situation = f"{r['id']}:{r['project']}:{mr.get('iid')}:{mr.get('sha')}:{mr.get('target_branch')}:{r['next']['step']}:{r['next']['action']}:{card.get('handoff_epoch', '')}"
    marker = f"me-ping:{ws_state.digest(situation)}"
    marker_file = greenlight.STATE / "me-pings" / ws_state.safe(r["id"])
    return marker, marker_file, marker_file.exists() and marker_file.read_text().splitlines()[-1:] == [marker]


def me_ping_skipped(r):
    """Rows phase_me doesn't ask about: a broken card, or facts a blip left unread (a `_stale_forge` row, an MR missing
    for a moment, a row of a forge that's down: its outage ping speaks for it). A repo that stays unreadable on its own
    (`_stale_lasting`: a 404, or a blip past stale_forge_max_secs) is asked about."""
    return bool(r.get("_card_error") or (r.get("_mr_inconclusive") or r.get("_stale_forge")) and not r.get("_stale_lasting"))


def _me_live_ok(r, live_snapshot):
    """True when the worktree and its MR still match the scan that produced `r`."""
    try:
        live = live_worktree(r, live_snapshot)
        return not (live is None or branch_changed(r, live) or link_changed(r, live) or
                    (live.get("comment") or "").strip() != (r.get("comment") or "").strip() or
                    (r.get("mr") or {}).get("iid") and current_mr_state(r) != scanned_mr_state(r))
    except Exception:
        return False  # a transient forge/ADE error cannot authorize an old approval question


def _me_question_text(r):
    cause = f" (cause: {r['_stale_class']})" if r.get("_stale_lasting") and r.get("_stale_class") and \
        f"({r['_stale_class']})" not in r["next"]["action"] else ""  # in the question only: a class flip isn't a new ask
    return f"{r['name']}: {r['next']['action']}{cause} {(r.get('mr') or {}).get('web_url') or ''}"


def _open_question_matches(r, question_text, generated_file, decisions):
    """True when `r` already has an open decision matching this exact situation (manual or identical wording)."""
    cur = next((q for q in reversed(decisions) if q.get("key") == r["id"] and greenlight.decisions.is_open(q)), None)
    if not (cur and cur.get("worktree_id") == r["id"] and cur.get("mr") == (r.get("mr") or {}).get("ref") and
            cur.get("goal") == r.get("goal") and
            cur.get("sha") == (r.get("mr") or {}).get("sha") and
            cur.get("target_branch") == (r.get("mr") or {}).get("target_branch")):
        return False
    # ping() puts the repo after a name two repos share (greenlight.with_repo); this row's own wording has none
    asked = greenlight.without_repo(decisions_raw(cur) or "", r["name"], r.get("project") or "")
    if cur.get("step") != r["next"]["step"]:
        # CI going green under an agent that waits on you moves the step, not its question. A deadline default is for the step
        # it was offered at (asks._deadline_stale), so that one is asked afresh.
        return bool(cur.get("sha") and not cur.get("deadline") and asked == question_text.strip() and
                    cur.get("kind") == "agent-waiting" == _me_prompt(r, question_text)[0])
    old_generated = generated_file.read_text() if generated_file.exists() else None
    return asked == question_text.strip() or asked != old_generated


def decisions_raw(rec):
    """The question as its caller put it: asks.compose sends a longer one."""
    return greenlight.decisions.split_options(rec["raw"])[0] if rec.get("raw") else rec.get("question")


def _seed_asked_repos(rows, cards, open_keys, live_snapshot, load_decisions):
    """Repos already claimed for a failing listing: by a row with a marker, or by a row whose open decision matches
    (recording its marker so siblings see it whatever the sort order, even if another sibling has a superseded decision)."""
    asked = set()
    for r in rows:
        if not (r.get("_stale_repo") and not r.get("_watchdog") and r["next"]["owner"] == "me" and not me_ping_skipped(r)):
            continue
        marker, marker_file, already_sent = _me_marker(r, cards)
        if already_sent:
            asked.add((r.get("forge"), r.get("project")))
        elif r["id"] in open_keys:
            generated_file = marker_file.with_name(marker_file.name + ".generated")
            if _open_question_matches(r, _me_question_text(r), generated_file, load_decisions()) and \
                    _me_live_ok(r, live_snapshot):
                marker_file.parent.mkdir(parents=True, exist_ok=True)
                with marker_file.open("a") as fh:
                    fh.write(marker + "\n")
                asked.add((r.get("forge"), r.get("project")))
    return asked


TRIAGE_Q = "A fresh verifier couldn't prove this about the change: \"{gap}\". Who can close this gap?"
TRIAGE_WHO = {  # the user's first: the catch-all, and what a model that didn't answer says (decide.local)
    "person": "a person must decide, approve, confirm, review or give a go-ahead on something; or it's not clearly one of the other two "
              "(pick this when a gap is mixed)",
    "builder": "a coding agent working in this repo can prove it with the repo's own tools and test harness (tests, the uitest app on "
               "the test Mac, a scripted repro), with no person's input",
    "rig": "only physical hardware, real-world input or an environment the repo doesn't have could prove it, and no person needs to "
           "decide or approve anything",
}


# a gap is a rig's only on a majority: real-model replays (claude-opus-5-5, 3 runs) put real rig gaps (no mic, Xcode, SSH, hosted
# CI, the DESIGN §13 matrix) at rig 0.45-0.88 and every person's call and mixed gap at rig <= 0.10; min_confidence (0.75) passed
# only the mic and SSH. Under half (a torn person 0.33 / rig 0.34) is a person's.
TRIAGE_RIG_MIN = 0.5
TRIAGE_MAX = 12  # gaps asked about in one call; a verdict with more is never accepted on triage alone (greenlight.verify_triage)


def fullsend_triage(rows):
    """Full send: an uncertain verify escalated to the user is triaged once on the full-send model. The gaps a builder can prove go
    back to it (greenlight.verify_phase: fix, then a fresh verifier); none, and every gap named as one only a missing rig holds back
    (never a person's call), it's a pass when greenlight.fs_acceptable, else the user's. A model that didn't
    answer leaves it untriaged for the next tick. The row's next step is re-read in place, so this tick dispatches the builder."""
    out = []
    for r in rows:
        mr, nxt = r.get("mr") or {}, r.get("next") or {}
        v = mr.get("verify") or {}
        if (nxt.get("step") != "verified" or nxt.get("owner") != "me" or v.get("phase") != "escalated" or v.get("verdict") != "uncertain"
                or v.get("stale") or v.get("fs_triage") or v.get("fs_sent_back") or not v.get("unproven") or not fullsend.is_member(r)):
            continue
        if (v.get("grade") or {}).get("infrastructure_gates") or any(str(u).startswith("infrastructure:") for u in v["unproven"]):
            continue
        gaps = [u for u in v["unproven"] if isinstance(u, str) and u.strip()][:TRIAGE_MAX]
        generation = fullsend.generation(r)
        if not generation or r.get("_fs_generation", generation) != generation:
            continue
        try:
            import decide  # noqa: PLC0415
            ans = decide.batch({"workspace": r["name"], "goal": r.get("goal") or mr.get("title") or ""},
                               {str(i): {"type": "choice", "question": TRIAGE_Q.format(gap=g), "options": TRIAGE_WHO} for i, g in enumerate(gaps)}, model=fullsend.model())
        except Exception:  # noqa: BLE001 - a backend error is a non-answer: the next tick asks again
            fullsend.wake(r, time.time() + REJUDGE_EVERY)
            continue
        if generation != fullsend.generation(r):
            continue
        if any(str((ans.get(str(i)) or {}).get("provider") or "local").startswith("local") for i in range(len(gaps))):
            fullsend.wake(r, time.time() + REJUDGE_EVERY)
            continue  # a non-answer, or it left full send while the model ran: the verdict stays the user's
        who = [ans.get(str(i)) or {} for i in range(len(gaps))]
        rig_min = _triage_rig_min()
        provable = [g for g, a in zip(gaps, who) if a.get("choice") == "builder"]
        rig = [g for g, a in zip(gaps, who) if a.get("choice") == "rig" and (c := fullsend.valid_confidence(a.get("confidence"))) is not None and c >= rig_min]
        if not (rec := greenlight.verify_triage(r["project"], mr["iid"], v.get("sha"), provable, rig_only=rig)):
            continue
        mr["verify"] = greenlight.verify_status(r["project"], mr["iid"], mr.get("sha"))
        accepted = rec.get("verdict") == "pass"
        if provable and (chk := greenlight._check_verify(r["project"], mr)):
            r["next"] = {**nxt, "owner": chk[0], "action": chk[1], "cmd": chk[2]}
        elif accepted:  # off the user's queue now (phase_me runs next); the next scan finds the step after verified
            r["next"] = {**nxt, "owner": "working", "action": "full send took the verdict as a pass: only a rig the repo doesn't have holds back each gap", "cmd": None}
            fullsend.wake(r)
        ws_state.record_activity(r["card"], f"Chief: {len(provable)} of {len(gaps)} unproven gaps go back to the builder" if provable
                                 else "Chief: only a rig the repo doesn't have holds back each unproven gap and the grade clears the bar; verified" if accepted
                                 else "Chief: no unproven gap is one a builder can prove; the verdict is yours", kind="decided",
                                 step="verified", ok=bool(provable) or accepted, model=fullsend.model())
        out.append(f"triaged {r['name']}: {len(provable)}/{len(gaps)} provable" + (", accepted" if accepted else ""))
    return out


def _me_prompt(row, question):
    """Only offer lifecycle choices for an actual decision. Terminal blockers need action in the terminal."""
    agent = row.get("agent") or {}
    if agent.get("state") == "waiting" or agent.get("external") or agent.get("asking"):
        return "agent-waiting", question
    step = row["next"]["step"]
    kind, options = {
        "merge": ("merge-held", "merge now | keep waiting"),
        "ready": ("keep-draft", "mark ready | keep draft"),
        "goal": ("goal", "set a goal | leave it"),
        "milestone": ("milestone", "use latest release | choose another"),
        "signoff": ("signoff", "approve | leave it"),
    }.get(step, ("review-verdict", ""))
    return kind, question + (f"\nOptions: {options}" if options else "")


def _same_open_situation(r, text, kind, decs):
    """True when `r`'s open ping already has the same situation fingerprint, so resolving it would orphan the inbox."""
    cur = next((q for q in reversed(decs) if q.get("key") == r["id"] and greenlight.decisions.is_open(q)), None)
    if not cur:
        return False
    cur_fp = cur.get("situation") or greenlight.decisions.situation_fingerprint(cur)
    cand = greenlight.decisions.record(text, "ping", r["id"], [r["id"]], kind)
    return cur_fp == greenlight.decisions.situation_fingerprint(cand, ws=[r["id"]])


def phase_me(rows, cards):
    """Notify once for each new user-owned situation during an unattended tick."""
    sent: list = []
    open_keys = greenlight.pinged()
    try:
        live_snapshot = {w["worktreeId"]: w for w in greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]}
    except Exception:
        return sent  # no live evidence: do not resolve or publish a question from an old scan
    all_decisions = None

    def load_decisions():
        nonlocal all_decisions
        if all_decisions is None:
            all_decisions = greenlight.decisions.load()
        return all_decisions

    asked_repos = _seed_asked_repos(rows, cards, open_keys, live_snapshot, load_decisions)
    for r in rows:
        if r.get("_watchdog") or r["next"].get("asked"):
            continue  # the watchdog, or the stuck-agent fork (greenlight.asking_holds), asked its own keyed question
        if ((r.get("agent") or {}).get("asking") or {}).get("kind") == "trust" and f"@trust:{r['id']}" in open_keys:
            continue  # already notified immediately on dispatch with a dedicated @trust: ping
        if r["next"]["owner"] != "me":
            (greenlight.STATE / "me-pings" / ws_state.safe(r["id"])).unlink(missing_ok=True)
            (greenlight.STATE / "me-pings" / (ws_state.safe(r["id"]) + ".generated")).unlink(missing_ok=True)
            continue
        if me_ping_skipped(r) or _publish_instead(r, cards, live_snapshot):
            continue
        marker, marker_file, already_sent = _me_marker(r, cards)
        generated_file = marker_file.with_name(marker_file.name + ".generated")
        if already_sent:
            continue
        repo = (r.get("forge"), r.get("project")) if r.get("_stale_repo") else None
        if repo in asked_repos and r["id"] not in open_keys:
            continue
        if not _me_live_ok(r, live_snapshot):
            continue
        question_text = _me_question_text(r)
        step = r["next"]["step"]
        kind, text = _me_prompt(r, question_text)
        if r["id"] in open_keys:
            decs = load_decisions()
            if _open_question_matches(r, question_text, generated_file, decs):
                marker_file.parent.mkdir(parents=True, exist_ok=True)
                with marker_file.open("a") as fh:
                    fh.write(marker + "\n")
                continue  # a more specific manual question already asks about this situation
            if not _same_open_situation(r, text, kind, decs):
                greenlight.resolve(r["id"], f"superseded by {step}/me")
                all_decisions = None
                marker_file.unlink(missing_ok=True)  # the old question was closed; clear its marker so recovery re-asks it
                generated_file.unlink(missing_ok=True)
                if repo in asked_repos:
                    continue  # a sibling already holds the repo's error question; don't ping a second time
        sent_ping = greenlight.ping(text, r["id"], [r["id"]], kind)
        if sent_ping is None:
            continue
        if isinstance(sent_ping, dict) and sent_ping.get("deduped"):
            if sent_ping.get("open"):
                marker_file.parent.mkdir(parents=True, exist_ok=True)
                with marker_file.open("a") as fh:
                    fh.write(marker + "\n")
                if repo:
                    asked_repos.add(repo)
            continue
        marker_file.parent.mkdir(parents=True, exist_ok=True)
        with marker_file.open("a") as fh:
            fh.write(marker + "\n")
        generated_file.write_text(question_text.strip())
        if repo:
            asked_repos.add(repo)
        greenlight.note(r["name"], f"{marker} {step}/me pinged by orchestrator")
        sent.append(r["name"])
    return sent


def act(rows, cards, acts):
    by = {r["id"]: r for r in keyed(rows)}
    done, launches, forge_actions, claimed = [], 0, 0, set()
    cap, cap_why = dispatch_cap(list(by.values()), cards)
    try:
        live_snapshot = {w["worktreeId"]: w for w in greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]}
    except Exception:
        live_snapshot = None  # each action will retry its own live read and report failures
    for a in acts:
        r, name = by[a["id"]], a["ws"]
        if r.get("_stale_forge") and a["do"] != "skip":  # belt and braces: plan() already skips stale rows
            done.append(f"left {name}: its forge facts are stale this scan; not acting ({a['do']})")
            continue
        if a["do"] in ("cmd", "ci_retry"):
            if forge_actions >= OPTS["max_forge_actions"]:
                done.append(f"left {name}: forge action cap ({OPTS['max_forge_actions']}) reached this tick")
                continue
        if a["do"] == "skip" and str(a.get("why", "")).startswith("dispatch cap") and launches < cap:
            _REPLAN_CAP.append((cap - launches, cap_why))
            try:
                a = plan([r], cards)[-1]  # an earlier launch failed; give this row the unused slot
            finally:
                _REPLAN_CAP.pop()
        launch_action = a["do"] in ("dispatch", "rereview") or a["do"] == "fork" and not (a.get("verdict") or {}).get("done") and \
            (a.get("verdict") or {}).get("choice") != FORK[-1]
        request = (r.get("forge"), r.get("project"), (r.get("mr") or {}).get("iid")) if (r.get("mr") or {}).get("iid") else None
        if launch_action and request in claimed:
            done.append(f"left {name}: another workspace is acting on this MR this tick")
            continue
        if launch_action and launches >= cap:
            done.append(f"left {name}: {cap_why}")
            continue
        exhausted = exhausted_of(r) if r["next"].get("agent") and "out of tokens" in r["next"]["action"] else ()
        # A passing audit needs no builder. A failed one checks quota in _rereview_dispatch_fix.
        if launch_action and a["do"] != "rereview" and (
                hold := launch_hold(as_push_turn(r, 1) if a.get("publish") else _repair_row(r) if a.get("repair_push") else r,
                                    cards.get(r["card"]) or ws_state.load(r["card"]), exhausted=exhausted)):
            if r["next"].get("agent") and "out of tokens" in r["next"]["action"]:
                reason = "quota_throttle" if hold.startswith("quota throttle") else "all_capped"
                _emit_quota_handoff(r, name, None, "quota_blocked", reason=reason)
            done.append(f"left {name}: {hold}")
            continue
        if launch_action and request:
            claimed.add(request)
        try:
            result = act_one(r, name, a, cards, live_snapshot, rows)
            if (a["do"] == "cmd" and a.get("generation") and a["cmd"][:3] == ["gh", "pr", "ready"]
                    and any(x.startswith("ran ") for x in result) and forge_actions + 1 < OPTS["max_forge_actions"]):
                if follow := _merge_after_ready(r, a["generation"], rows):
                    forge_actions += 1
                    result += follow
            done += result
            chain_after(r, a["do"], result, peers=list(by.values()))
            if a["do"] in ("cmd", "ci_retry") and any(x.startswith(("ran ", "FAILED ", "ci-retried ", "updating ")) for x in result):
                forge_actions += 1
            if a["do"] == "goal" and any(x.startswith("backfilled ") for x in result):
                cards[r["card"]] = ws_state.load(r["card"])
            launches += sum(x.startswith("dispatched ") for x in result)
            if launch_action and request and not any(x.startswith("dispatched ") or "dispatch recording failed" in x for x in result):
                try:
                    pending = any(d.get("pending") for d in ws_state.load(r["card"])["dispatches"])
                except Exception:
                    pending = True
                if not pending:
                    claimed.discard(request)
        except Exception as e:  # noqa: BLE001 - one workspace's failure never stops the tick
            if a["do"] in ("cmd", "ci_retry"):
                forge_actions += 1  # outcome unknown: do not exceed the action cap
            done.append(f"{a['do']} failed on {name}: {type(e).__name__}: {str(e)[:150]}")
    return done


def join_bases(rows):
    """A full-send member stacked on an open MR of yours that isn't in full send: the base joins (it has to land first, and
    left out it parks the whole stack on the user). Names joined."""
    joined = []
    for base, child in fullsend.bases_to_join(rows):
        try:
            import dash  # noqa: PLC0415 - joins as the dashboard's drop does (Steward on, the Full send log)
            if dash.fullsend_op("on", base.get("card") or base["name"]).get("full_send"):
                joined.append(f"joined {base['name']} to full send: {child['name']} is stacked on it")
        except Exception:  # noqa: BLE001,S112 - one base that can't join never stops the tick; it's tried again next tick
            continue
    return joined


# act_one's "left <ws>: …" when the plan went stale: something changed or opened since the scan (or during guard_merge's
# final check). Not "gone" (nothing to re-plan), not "left full send" (the user's again), not "an agent started" (the
# poll queues its workspace when it stops).
STALE = re.compile(r"(changed|opened) (since (the )?scan|during final check)")


def _skill_version():
    """The skill's VERSION, as update.py deploy writes it when it copies a new version over this one."""
    return update.version_info(HERE.parent)["version"]


STARTED_AS = _skill_version()  # the code this process imported


def take_tick_lock(lk, workspace):
    import microtick  # noqa: PLC0415
    return _orch_phases.take_tick_lock(
        lk, workspace,
        scheduled_waiting_fn=microtick.scheduled_waiting,
        want_path=microtick.home() / microtick.WANT,
        lock_wait=microtick.lock_wait(),
        skill_version_fn=_skill_version,
        started_as=STARTED_AS,
        diag_event_fn=diag.event,
    )


def chain_after(r, do, result, peers=()):
    """Queue the micro-tick an act_one result calls for: a mechanical step went through ("step"), or its plan was stale
    ("stale": re-plan from a fresh scan now, not at the next scheduled tick). A CI retry is a step too: its scan sees the
    re-run running, so the row is `ci`-owned and the poll sees it finish (at this head, which the poll forgets now)."""
    if r.get("_merged_now"):
        if peers:
            _wake_deferred_siblings(r, peers)
        return
    if do == "ci_retry" and any(x.startswith("ci-retried ") for x in result):
        with contextlib.suppress(Exception):
            import microtick  # noqa: PLC0415
            microtick.forget_ci(r.get("path"))
        chain_step(r)
    elif do in ("cmd", "rereview", "confirm_drift", "drift") and any(x.startswith(STEP_WENT) for x in result):
        chain_step(r)
    elif any(x.startswith("left ") and STALE.search(x) for x in result):
        chain_step(r, "stale")


def chain_step(r, reason="step"):
    """A mechanical step went through (mark ready, a re-review, a confirmed head, a CI retry), or "stale": a step left
    because the scan went stale. Queue a micro-tick, so it runs within a minute instead of at the next scheduled tick (microtick.CHAIN_MAX in a row)."""
    if not r.get("path"):
        return
    with contextlib.suppress(Exception):  # best effort: the scheduled tick still comes
        import microtick  # noqa: PLC0415
        microtick.enqueue(r["path"], reason=reason, blocking=False, immediate=reason == "step")


def _wake_after_microtick(workspace, merged_now, rows, peers, acts, cards):
    if not workspace or merged_now:
        return []
    dispatched_ids = {a["id"] for a in acts if a["do"] == "dispatch"}
    wakers = [r for r in rows if (r.get("next") or {}).get("owner") != "working"
              and r.get("id") not in dispatched_ids and not r.get("_deferred")]
    if not wakers:
        return []
    row_ids = {r.get("id") for r in rows}
    other_peers = [p for p in peers if p.get("id") not in row_ids]
    if not other_peers:
        return []
    fresh_cards = {k: (ws_state.load(k) if ws_state.path(k).exists() else v) for k, v in (cards or {}).items()}
    still_deferred, _ = _deferrals([dict(p) for p in peers], fresh_cards)
    unblocked = [p for p in other_peers if not still_deferred.get(p.get("id"))]
    if not unblocked:
        return []
    woke = []
    for r in wakers:
        woke.extend(_wake_deferred_siblings(r, unblocked, only_waiting=True, cards=fresh_cards))
    return woke


def _wake_deferred_siblings(r, peers, *, only_waiting=False, cards=None):
    """Wake hunk-overlapping or stacked siblings when a sibling merges or a stack base yields."""
    rid = r.get("id")
    if not rid or not peers:
        return []
    woke = []
    for p in peers:
        pid = p.get("id")
        if not pid or pid == rid or not p.get("path"):
            continue
        if (p.get("next") or {}).get("owner") in ("done", "parked") or (p.get("mr") or {}).get("state") in ("merged", "closed"):
            continue
        overlaps = any(isinstance(o, dict) and o.get("id") == rid and o.get("severity") == conflict_radar.HUNK
                       for o in p.get("overlaps") or ())
        if not (overlaps or conflict_radar._stacked_on(p, r)):
            continue
        if only_waiting:
            card = (cards or {}).get(p.get("card")) or (ws_state.load(p["card"]) if p.get("card") else {})
            if (card.get("full_send_wait") or {}).get("state") != "sibling":
                continue
        if fullsend.is_member(p):
            fullsend.wake(p)
        else:
            chain_step(p, "sibling")
        woke.append(p.get("name") or pid)
    return woke


def _act_goal(r, name, a, ref, snapshot):
    try:
        live = live_worktree(r, snapshot)
    except Exception as e:
        return [f"goal backfill failed on {name}: couldn't re-read comment: {str(e)[:100]}"]
    if live is None or branch_changed(r, live) or link_changed(r, live) or (live.get("comment") or "").strip() != (r.get("comment") or "").strip():
        return [f"left {name}: goal changed since scan; backfill skipped"]
    try:
        old_comment = r.get("comment") or ""
        store_backfill(r, a["goal"])
        greenlight.decisions.backfilled_goal(r["id"], (r.get("mr") or {}).get("ref"), a["goal"], r.get("project"), r.get("forge"))
        r["goal"] = a["goal"]  # a later action sees this generated goal; the user's comment remains untouched
        r["_goal_backfill"] = True
        try:
            ws_state.observe(r, contract(r))  # its first dispatch gets the generated goal without erasing a verdict
        finally:
            r.pop("_goal_backfill", None)
        log({"ws": name, "mr": ref, "did": "backfilled goal", "old_comment": old_comment}, row=r)
        greenlight.note(name, f"{ref} goal backfilled in Greenlight → {a['goal']} (orchestrator)")
        return [f"backfilled {name}: {a['goal'][:80]}"]
    except Exception as e:  # noqa: BLE001
        return [f"goal backfill failed on {name}: {str(e)[:150]}"]


def _is_merge_cmd(cmd):
    return any(tok in ("merge", "checked-merge") for tok in (cmd or ()))


def _merge_after_ready(r, generation, peers):
    """Only fuse an already audited merge. A stale or inconclusive read leaves the usual chained tick."""
    mr = r["mr"]
    try:
        live = greenlight.mr_details(r["project"], mr["iid"], "github")
        if (live.get("draft") is not False or fullsend.generation(r) != generation
                or any(live.get(k) != mr.get(k) for k in ("sha", "target_branch", "source_branch"))):
            return None
        row = {**r, "mr": {**mr, **live}, "_fs_generation": generation}
        nxt = row["next"] = greenlight.evaluate(row, live, None)
        cmd = nxt.get("cmd") or []
        if (nxt["step"] != "merge" or nxt["owner"] != "greenlight" or cmd[2:3] != ["checked-merge"]
                or "semantic audit passed" not in nxt["action"]):
            return None
        actions = plan([row], {}, judge=False)
    except Exception:  # noqa: BLE001 - the ready action succeeded, let the next scan handle mergeability
        return None
    if len(actions) != 1 or actions[0].get("do") != "cmd" or actions[0].get("cmd") != cmd or actions[0].get("generation") != generation:
        return None
    result = act_one(row, row["name"], actions[0], {}, peers=peers)
    if any(x.startswith("ran ") for x in result):
        r["_merged_now"] = True
    return result


def _act_cmd(r, name, a, key, ref, snapshot, peers):
    cmd, why = guard_merge(r, a["cmd"], snapshot, peers)
    if why:
        greenlight.note(name, f"{ref} {a['action']} → not run: {why} (orchestrator)")
        return [f"left {name}: {why}"]
    ok, out = run_cmd(cmd)
    if ok and _is_merge_cmd(a["cmd"]):
        r["_merged_now"] = True
        with contextlib.suppress(Exception):
            _stop_merged_agents([r], force_attached=True)
        if r.get("path"):
            with contextlib.suppress(Exception):
                if cur := fullsend.member(r["path"], wid=r.get("id")):
                    iid = (r.get("mr") or {}).get("iid")
                    result = None
                    if iid and r.get("project") and r.get("forge"):
                        result = task_forge_state("mr", r["project"], iid, r["forge"])
                    if result != "opened":  # a queued or locked merge still belongs to this handoff until the next scan
                        if isinstance(result, tuple) and result[0] == "merged":
                            stamp, is_merged = fullsend.merge_time(result[1]), True
                        else:
                            stamp, is_merged = None, False
                        fullsend.remove_if_same(r["path"], cur, merged_ms=stamp, closed=result == "closed", merged=is_merged)
    # the checkout and project too: the outcome ledger credits this merge to the decision about it alone (decisions.py)
    log({"ws": name, "mr": _merge_ref(ref, cmd), "did": f"ran {' '.join(a['cmd'][:4])}", "ok": ok}
        | {k: v for k, v in (("path", r.get("path") or greenlight.decisions.worktree_path(r.get("id"))), ("id", r.get("id")), ("repo", r.get("project")),
                             ("forge", r.get("forge")), ("branch", r.get("branch"))) if v})
    ws_state.record_activity(
        key, f"{'Ran' if ok else 'Failed'} {a['action']}", kind="cmd",
        step=r["next"].get("step", ""), sha=(r.get("mr") or {}).get("sha") or "",
        target=(r.get("mr") or {}).get("target_branch") or "",
        detail="" if ok else out[-160:], ok=ok,
    )
    greenlight.note(name, f"{ref} {a['action']} → ran `{' '.join(a['cmd'])}` ({'ok' if ok else 'failed: ' + out[-120:]}) (orchestrator)")
    return [f"{'ran' if ok else 'FAILED'} {name}: {a['action']}" + ("" if ok else f" ({out[-120:]})")]


def _act_fork_ask_user(r, name, a, key, ref, v, expected):
    url = (r.get("mr") or {}).get("web_url") or ""
    card = ws_state.load(key)
    ping_key = v.get("ping_key") or stuck_key(r, a["sig"])
    if not set_fork(key, a["sig"], v | {"ping_key": ping_key}, expected):
        return [f"left {name}: card changed before asking; retry from current situation"]
    nonagent = r["next"]["owner"] != "agent"
    said = ""
    if v.get("human_only"):  # only you read this one: a model answering for you keeps judging on the facts alone
        import dash  # noqa: PLC0415
        with contextlib.suppress(Exception):
            said = dash.last_said(r["path"])
    sent_ping = greenlight.ping(
        f"{name}: {a['why']}. Next step: {r['next']['action'][:200]} {url}"
        + (f"\n\nIts agent's last message:\n{said}\n" if said else "")
        + ("" if nonagent else "\nShould Greenlight send another agent to retry this step or leave it paused?")
        + ("\nOptions: continue | leave it" if nonagent else "\nOptions: dispatch again | leave it"),
        key=ping_key, ws=[r["id"]], kind="agent-stuck", dedupe="open", **({"ask": True} if v.get("human_only") else {}),
    )
    if (sent_ping is None or (isinstance(sent_ping, dict) and sent_ping.get("deduped") and not sent_ping.get("open"))) and ping_key not in greenlight.pinged():
        return [f"left {name}: stuck question was not published; pending launch remains unresolved"]
    if isinstance(sent_ping, dict) and sent_ping.get("deduped") and sent_ping.get("open") and sent_ping.get("key"):
        ping_key = sent_ping["key"]
    if isinstance(sent_ping, dict) and sent_ping.get("auto") and sent_ping.get("id"):
        v = v | {"auto_id": sent_ping["id"]}
    if any(d.get("sig") == (a.get("pending_sig") or a["sig"]) and d.get("pending") for d in card["dispatches"]):
        mark_interrupted(r, a.get("pending_sig") or a["sig"])
    by_chief = sent_ping.get("auto") if isinstance(sent_ping, dict) else None
    greenlight.note(name, f"{ref} stuck: {a['why']} → {f'Chief answered: {by_chief}' if by_chief else 'asked the user'} (orchestrator)")
    set_fork(key, a["sig"], v | {"done": True, "ping_key": ping_key, "awaiting_nonagent": nonagent}, expected)
    return [f"asked about {name}: {a['why']}"]


def _dispatch_handoff(r, a, card, v):
    if v and v["choice"] == FORK[1]:
        routed_names = list(dict.fromkeys(ag for ag, _ in guardrails.candidates(r)[0]))
        order = routed_names if len(routed_names) >= 2 else (greenlight.CONFIG.get("agents") or routed_names)
        prev = (card["dispatches"][0]["agent"] if card["dispatches"] else (r.get("agent") or {}).get("type")) or (order[0] if order else None)
        prev = as_listed(prev, order)  # the card's agy is the config's antigravity
        i = order.index(prev) + 1 if prev in order else 0
        turn = [a for a in order[i:] + order[:i] if harness.canonical(a) != harness.canonical(prev)] or order  # the next in turn:
        b = harness.canonical(last_builder(r, card, order)) if fresh_verifier(r) else None  # on a stalled fresh verifier's turn,
        first = min(turn, key=lambda a: harness.canonical(a) == b, default=None)  # the builder's agent only when no other is left
        return first, f"You take over from {prev}, whose attempt didn't move the step. Its card below says what was tried."
    if v:
        return None, f"An earlier attempt didn't move the step ({a['why']}): read the failed approaches below and try something else."
    if "out of tokens" in r["next"]["action"]:
        prev = (r.get("agent") or {}).get("type") or "the last agent"
        role = dispatch_role(r)
        step = r["next"].get("step") or "task"
        reply = ((r.get("agent") or {}).get("user_reply") or "").strip()
        parts = [f"You take over from {prev}, which ran out of tokens mid-task (role: {role}, step: {step})."]
        if reply:
            end = "" if reply[-1] in ".!?" else "."
            parts.append(f"Latest user reply already supplied: {reply}{end}")
        parts.append("Continue from the progress on the card below without repeating completed work. "
                     "The card below has its last message as the hypothesis.")
        return None, " ".join(parts)
    return None, ""


def _check_dispatch_mr_fresh(r, name, current):
    if (r.get("mr") or {}).get("sha"):
        if current is None:
            try:
                current = current_mr_state(r)
            except Exception as e:
                return _dispatch_failure(r, name, f"couldn't re-read MR state: {_failed_preflight_read(r, e)}")
        if current != scanned_mr_state(r):
            return [f"left {name}: MR head or lifecycle step changed since scan; dispatch needs a fresh plan"]
        return None
    if not (r.get("mr") or {}).get("iid"):
        try:
            if branch_has_open_mr(r):
                return [f"left {name}: a new MR opened since scan; dispatch needs a fresh plan"]
        except Exception as e:
            return _dispatch_failure(r, name, f"couldn't recheck branch MR: {_failed_preflight_read(r, e)}")
    return None


def _check_dispatch_mr_and_peers(r, name, a, live, v, current, peers):
    if err := _check_dispatch_mr_fresh(r, name, current):
        return None, err
    if not (r.get("mr") or {}).get("iid"):
        return [], None
    supersede_peers: list[tuple[str, str]] = []
    for peer in _linked_peers(r, peers):
        try:
            other = live_worktree(peer)
        except Exception as e:
            return None, _dispatch_failure(r, name, f"couldn't recheck another workspace: {_failed_preflight_read(r, e)}")
        if other is None or _active_agents(other):
            return None, [f"left {name}: another workspace has an active agent for this MR"]
        peer_card = ws_state.load(peer["card"])
        if any(d.get("pending") for d in peer_card["dispatches"]):
            return None, [f"left {name}: another workspace has a pending launch for this MR"]
        pushes = a.get("publish") or (r["next"].get("step") == "verified" and may_push(r) and bool(local_ahead(r)))
        if left := _peer_left_keys(peer_card, peer, a["sig"], pushes):
            if v and v.get("provider") == "user" and v.get("choice") != FORK[-1]:
                supersede_peers += [(peer["card"], k) for k in left]  # the gate reads each of them: clear each
                continue
            return None, [f"left {name}: another workspace has a user decision about this MR"]
    err = _check_dispatch_newly_linked(r, name, live)
    return (None, err) if err else (supersede_peers, None)


def _check_dispatch_newly_linked(r, name, live):
    try:
        current_worktrees = greenlight.orca("worktree", "ps", "--limit", "10000")["worktrees"]
    except Exception as e:
        return _dispatch_failure(r, name, f"couldn't recheck linked workspaces: {_failed_preflight_read(r, e)}")
    _, err = _check_newly_linked_rows(
        r, current_worktrees, {r["id"]}, live.get("repoId"), None, merging=False, readying=False, fetch_missing=True,
        agent_msg=f"left {name}: a newly linked workspace has an active agent for this MR",
        missing_err=f"left {name}: couldn't identify linked repository",
    )
    if err:
        return _dispatch_failure(r, name, err) if err.startswith("couldn't") else [err]
    return None


def _blocked_push(r, card, status, head, block, tried, ask):
    """One local repair for this diff and gate. Never offer push approval as an audit override."""
    import audit  # noqa: PLC0415
    contracts = ", ".join(block["blocked"])
    why = f"Publication blocked by {contracts}"
    if block["error"]:
        if tried < MAX_AUTO_ATTEMPTS:
            if not audit.fresh(block):
                return None  # a fresh audit only, with all the usual publication guards
            return {"do": "skip", "state": "audit", "why": "Publication audit unavailable · Retry after backoff",
                    "recheck_at": block["ts"] + audit.RETRY + 1}
        why = "Publication audit unavailable · Restore access and retry the audit"
    else:
        # A changed commit message or empty commit does not change the rejected files.
        prefix = f"repair-push@{block['stamp']}:"
        token = f"{prefix}{block.get('tree', '')}:{contracts}"
        repairs = [d for d in card["dispatches"] if str(d.get("sig")).startswith(prefix)
                   and not (d.get("quota") or (not d.get("judged") and ws_state.died_on_quota(d, r, card["dispatches"])))]
        latest = next((d for d in repairs if d.get("sig") == token), None)
        if latest and not latest.get("judged") and time.time() - latest.get("ts", 0) < 120:
            return {"do": "skip", "state": "audit", "why": f"{why} · Recent local repair still settling"}
        sent = [d["sig"] for d in repairs]
        # no repair once the pushes are used up: what it commits couldn't go out
        if token not in sent and len(sent) < MAX_AUTO_ATTEMPTS and tried < MAX_AUTO_ATTEMPTS:
            if not ask and may_push(r) and not held(r) and not open_question(r):
                return {"do": "dispatch", "sig": token, "repair_push": head, "objection": contracts}
            return {"do": "skip", "state": "audit", "why": f"{why} · Awaiting a local repair"}
        why += " · Inspect the failed local repair" if sent else " · Inspect the refused push"
    return {"do": "skip", "state": "audit", "why": why,
            "local_hold": fullsend.hold_key(r, head, status) + f":audit:{block['stamp'][:16]}",
            "hold": {"status": status, "head": head, "audit": contracts, "unavailable": block["error"], "human": True}}


def _carried_ahead_action(r, status, head, token, spent, here, ok, ask):
    """Honor an answered `ahead` publish question across fast-forward follow-up commits without re-asking."""
    if status != "ahead":
        return None
    carried = fullsend.publish_carried_answer(r, head, status)
    if not carried:
        return None
    c_act = asks.chosen(carried)
    if not c_act or c_act.get("id") not in asks.OWN:
        return None
    did = carried.get("did")
    if did is None:
        return {"do": "skip", "why": "your answer is waiting to run"}
    if did == "done" and time.time() - (carried.get("did_at") or 0) < asks.AGAIN_SECS:
        return {"do": "skip", "why": "your answer covers these commits"}
    if (did in ("done", "over") and c_act.get("pushes")
            and carried.get("answer_via") in greenlight.decisions.REPLY):
        parsed = fullsend.parse_publish_key(carried.get("key"), r.get("card"))
        if parsed and parsed[0] != head and time.time() - (carried.get("answered") or 0) <= greenlight.decisions.LATE_SECS:
            spent_after = [d for d in spent if (d.get("ts") or 0) > (carried.get("answered") or 0)]
            if ok and not ask and not open_question(r) and not here and len(spent_after) < MAX_AUTO_ATTEMPTS:
                return {"do": "dispatch", "sig": token, "publish": head, "fast_forward": True}
    return None


def _recover_local(r, card, ask=False):
    """What to do with local work the PR doesn't have: a push dispatch, a hold (its question), a skip, or None.
    ask: its agent waits on you or its row is parked: only your "Push it" launches; a push Full send would make by itself is
    asked about instead (issue 665)."""
    mr = r.get("mr") or {}
    if (not fullsend.is_member(r) or mr.get("role") != "author" or not mr.get("sha")
            or r["next"]["step"] not in ("ci_green", "no_conflicts", "reviewed", "verified", "threads", "ready", "merge")):
        return None
    status = fullsend.relation(r)
    r["_unpublished"] = status in LOCAL_HOLDS if status not in ("", "unknown") else None
    if status == "unknown" and (Path(r["path"]) / ".git").exists():
        return {"do": "skip", "why": "Cannot compare with the PR head · Fetch the PR branch and rescan", "checkout_wait": True}
    if status not in LOCAL_HOLDS:
        return None
    import audit  # noqa: PLC0415
    import local_gates  # noqa: PLC0415
    head = local_gates.head_sha(r["path"])
    target = (local_gates._git(r["path"], "rev-parse", "--verify", greenlight.ade_common.target_ref(r["path"], mr.get("target_branch"))) or "").strip()
    situation = f"publish@{head}:{mr['sha']}"
    token = f"{situation}:{target}"
    if undo := fullsend.publication_undo(r, head, status):
        return {"do": "skip", "state": "approval", "why": "Decision required · Your push answer was withdrawn",
                "local_hold": undo["key"], "hold": {"status": status, "head": head, "human": True, "tried": 0, "undo_of": undo["undo_of"]}}
    sent = [d for d in card["dispatches"] if d.get("sig") == token]
    if sent and time.time() - sent[0].get("ts", 0) < 120:
        return {"do": "skip", "why": "recent push still settling"}
    if fullsend.left_local(r, head, status):
        return {"do": "skip", "why": "you left this local work", "left": status}
    # A moved target earns a fresh audit, within the attempt limit. The limit is per PR head, whatever commits the workers
    # added since: per commit, each round's fix would start the count again. Older workers were told to stop after a fix
    # (no `one_turn`), so theirs count for their own commit only. A worker out of quota before it worked is refunded
    # (once judged, only the quota mark failed_dispatches left on it says so).
    spent = [d for d in card["dispatches"]
             if (str(d.get("sig") or "").startswith(situation + ":") or (d.get("one_turn") and d["sig"].split(":")[1] == mr["sha"]))
             and not (d.get("quota") or (not d.get("judged") and ws_state.died_on_quota(d, r, card["dispatches"])))]
    here = any(d.get("sig") == token for d in spent)
    tried, ok = len(spent), bool(head) and may_push(r) and not held(r)
    block = status in ("ahead", "diverged") and head and audit.push_objection(r, head, target)
    if block and (blocked := _blocked_push(r, card, status, head, block, tried, ask)):
        return blocked
    if not block and (carried := _carried_ahead_action(r, status, head, token, spent, here, ok, ask)):
        return carried
    fresh = ok and (not here or bool(block)) and tried < MAX_AUTO_ATTEMPTS
    key = fullsend.hold_key(r, head, status) + (f":{tried}" if tried else "")  # each push that didn't land is asked about afresh
    if ok and fresh and not ask and status == "ahead":
        return None if open_question(r) else {"do": "dispatch", "sig": token, "publish": head, "fast_forward": True}
    yes = fullsend.push_approval(r, head) if status == "diverged" else None
    if ok and status == "diverged" and (yes["key"] == key and yes.get("choice") == 0 if yes else fresh and not ask) and fullsend.rebase_matches(r, head, target):
        # an unanswered question goes to the step's worker, who asks it again before anything is published
        return None if open_question(r) else {"do": "dispatch", "sig": token, "publish": head}
    if fresh and not ask and not yes and status == "diverged" and not open_question(r):
        return {"do": "skip", "why": LOCAL_HOLDS[status], "local_hold": key,
                "hold": {"status": status, "head": head, "tried": tried, "review_target": target}}
    waiting = ask and fresh and not yes and (status == "ahead" or fullsend.rebase_matches(r, head, target))
    return {"do": "skip", "why": LOCAL_HOLDS[status], "local_hold": key,
            "hold": {"status": status, "head": head, "tried": tried, "waiting": waiting, "human": status == "merging"}}


def _has_open_waiting_ping(r):
    rid = r.get("id")
    if not rid or rid not in greenlight.pinged():
        return False
    return any(d.get("key") == rid and d.get("kind") == "agent-waiting" and greenlight.decisions.is_open(d)
               for d in greenlight.decisions.load())


def waiting_publish(r, card, parked_row=False):
    """Issue 665: while a Full send row's agent waits (not works) on you, or its row is parked, the question about its
    rewritten or unpushed branch still goes out: the push gate reads only that one. On a parked row only your own answer
    counts (never_auto): your "Push it" on a rewritten branch then un-parks it (publish_unparks) and its step's plan
    launches the push. Else None."""
    if (r.get("agent") or {}).get("state") == "working" or not (a := _recover_local(r, card, ask=True)):
        return None
    if not (a.get("local_hold") and a["hold"]["status"] in ("diverged", "ahead")):
        return None
    if a["hold"]["status"] == "ahead" and not _waits_on_push(r) and _has_open_waiting_ping(r):
        return None
    return {**a, "hold": {**a["hold"], "human": True}} if parked_row else a


def publish_unparks(r, card, records=None):
    """Your own "Push it" on the publish question for this rewritten head, answered after your every answer to the row's
    own question and with no re-ask of it (an undone automatic answer) newer than it: the row no longer waits on that
    question, so the push it approved launches and its gate takes it while it runs. The next attempt needs its own yes
    (_recover_local matches the attempt's key). A model's yes never overrides your stop; a re-review hold stays its own.
    Reads the decisions afresh, after the Git checks, so a withdrawal meanwhile counts. records: unused (callers' snapshot)."""
    v = (card.get("forks") or {}).get(sig(r)) if r.get("card") and fullsend.is_member(r) else None
    if not v or fullsend.relation(r) != "diverged":
        return False
    import local_gates  # noqa: PLC0415
    yes = fullsend.push_approval(r, local_gates.head_sha(r["path"]))
    if not yes or yes.get("answer_via") not in greenlight.decisions.REPLY:
        return False
    fresh, at = ws_state.decision_records(), yes.get("answered") or 0
    rec = fork_record(v, fresh) or {}
    if str(rec.get("key") or "").startswith("@undo:") and rec.get("answered") is None and (rec.get("ts") or 0) >= at:
        return False  # its question was asked again at or after your yes: yours to answer first
    ans = fork_answer(v, fresh)
    return not ans or at > (ans.get("answered") or 0)


def _agent_waits(r):
    """Its agent stopped on you: a prompt, or a reply that asks something (not one at work)."""
    ag = r.get("agent") or {}
    return ag.get("state") != "working" and (ag.get("state") == "waiting" or bool(ag.get("asking")))


def _live_prompt(r):
    """Its agent waits on a prompt in its terminal (a picker, a permission), not a reply it ended its turn on."""
    ag = r.get("agent") or {}
    return ag.get("state") == "waiting" and (ag.get("asking") or {}).get("kind") != "reply"


def _flat(x):
    """One line, without the "Next: none" footer: a stored question is flattened, a reply isn't."""
    return re.sub(r"\s*Next: none$", "", " ".join(str(x or "").split())).strip()


def _waits_on_push(r):
    """Its agent stopped on you only to ask whether to push: read from what it shows now (its prompt, else the reply it
    ended on), and the saved question only when neither is there. Both are flattened alike and read as the scan reads them
    (greenlight.push_only): a thank-you after the question is no other question, anything else after it may be."""
    if not _agent_waits(r):
        return False
    ag = r["agent"]
    said = "" if _live_prompt(r) and ag.get("asking") else (ag.get("said") or ag.get("last") or "")
    q = _flat(greenlight.prompt_text(ag) or greenlight.ask_para(said) or _own_saved_ask(r)).lstrip("…")
    return bool(q) and greenlight.push_only(q, _flat(said))


def _own_saved_ask(r):
    """The saved question, only when this agent's session asked it: a later session (a replacement) or another one beside
    it may be waiting on something else entirely, which keeps its own ping."""
    rec, created = greenlight.asked().get(r.get("id")) or {}, (r.get("agent") or {}).get("created")
    if not rec or created is None or rec.get("by") != created:  # a question saved with no session proves no one's
        return ""
    return rec.get("q") or ""


def _close_waiting_ping(r):
    """Close the agent-waiting ping phase_me sent for this row, never another question asked under its id, and forget that
    it was sent, so a prompt that needs you later is pinged again."""
    if any(d.get("key") == r["id"] and d.get("kind") == "agent-waiting" and greenlight.decisions.is_open(d)
           for d in greenlight.decisions.load()):
        greenlight.resolve(r["id"], "superseded by the publish question")
        for name in (ws_state.safe(r["id"]), ws_state.safe(r["id"]) + ".generated"):
            (greenlight.STATE / "me-pings" / name).unlink(missing_ok=True)


def _publish_instead(r, cards, live_snapshot):
    """phase_me: a waiting agent's push question goes out as the publish question (the one the gate reads), and the
    agent-waiting ping about it closes. Your answer stands for the agent's too: after "Leave it", or "Push it" over a reply
    on an agent's step (the next scan hands it back), nothing is asked again; nor while a push you approved settles. A
    live prompt, a reply on a step no agent owns, or a push Full send sent by itself that asks again keep their ping.
    True: no other ping this tick."""
    if not (r.get("card") and fullsend.generation(r) and _waits_on_push(r) and _me_live_ok(r, live_snapshot)):
        return False
    a = _recover_local(r, cards.get(r["card"]) or ws_state.load(r["card"]), ask=True)
    status = (a["hold"]["status"] if a.get("local_hold") else a.get("left")) if a else None
    if not a or status and status not in ("diverged", "ahead"):
        return False  # a question about uncommitted changes or a halfway rebase never answers a push question
    import local_gates  # noqa: PLC0415
    approved = bool(fullsend.push_approval(r, local_gates.head_sha(r["path"])))
    if a["do"] == "skip" and not a.get("local_hold") and not a.get("left") and not (approved and not _live_prompt(r)):
        return False  # a push still settling: only one you approved over a reply is answered already
    if a["do"] == "dispatch" and (_live_prompt(r) or r["next"].get("held_from") != "agent"):
        return False
    if a.get("local_hold"):
        human = parked(r, cards, ws_state.decision_records())  # only your own answer un-parks it: no model answers for you
        _ask_local_hold(r, {**a, "hold": {**a["hold"], "human": True}} if human else a)
    _close_waiting_ping(r)
    return True




def _ask_local_hold(r, a):
    """One question per commit and state; an older one about this workspace's local work closes with it."""
    open_keys = greenlight.pinged()
    if a["local_hold"] in open_keys or (r.get("agent") or {}).get("state") == "working":  # mid-work its tree is its own business
        return
    sit = greenlight.decisions.situation(r)
    publication = {f: sit.get(f) for f in greenlight.decisions.FIELDS} | {"fs_generation": a.get("generation") or fullsend.generation(r)}
    if a["hold"].get("undo_of"):
        publication["undo_of"] = a["hold"]["undo_of"]
    blocked = ("The goal says hold." if held(r) else "" if may_push(r) else "The goal says hold or parked."
               if fullsend.is_member(r) and greenlight.publish_stop(r) else "This repo's Auto-run is set to stop before a push.")
    findings = None
    if not blocked and (target := a["hold"].get("review_target")):
        import rewrite_review  # noqa: PLC0415
        findings = rewrite_review.review(r, a["hold"]["head"], target)
        if findings is rewrite_review.QUOTA_WAIT:
            return  # Leave the key free for the next scheduled review after reset.
        if findings is True:
            fullsend.wake(r)  # re-plan against a fresh scan before dispatching
            return
    if objection := a["hold"].get("audit"):
        action = ("The audit still could not get a verdict after retrying. Restore provider access and rerun the push audit."
                  if a["hold"].get("unavailable") else "Full send has no automatic tries left for it. Inspect the findings, commit a correction within the goal and rerun the push audit.")
        text = (f"{r['name']}: {objection} blocked publication of {a['hold']['head'][:12]}. {action} "
                "The existing PR and local work are intact. Keep this commit local?\nOptions: I'll fix it locally | Leave it")
    else:
        text = fullsend.hold_question(r, a["hold"]["status"], a["hold"]["head"], a["hold"]["tried"], blocked, a["hold"].get("waiting", False))
    for old in [k for k in open_keys if k.startswith(f"@stuck:{r['card']}:publish@")]:
        greenlight.resolve(old, "its local work changed")
    if findings:
        first, rest = text.split("\n", 1)
        text = f"{first}\n\nIndependent review\n{findings}\n{rest}"
    human = bool(findings or a["hold"].get("human"))  # a parked row: only your own answer un-parks it, so no model answers for you
    greenlight.ping(text, key=a["local_hold"], ws=[r["id"]], kind="agent-stuck", ask=True, auto_ok=not human, never_auto=human,
                    verbatim=bool(findings or objection or a["hold"]["status"] == "merging"), publication=publication)
    diag.event("guard", guard="recovery", did="ask")


def _ask_unasked(r):
    """A skip that waits on your answer needs an open question to wait on: a rebase left halfway, or the question an agent
    asked before its session ended. Asked once; again only when an agent sent since your answer left it as it was."""
    stuck, rebase, q = f"@stuck:{r['card']}:", r.get("rebase"), open_question(r)
    if (r.get("agent") or {}).get("state") == "working" or not (rebase or q and not _agent_waits(r)):
        return  # at work, or at its own prompt: phase_me asks that one
    if rebase:
        import local_gates  # noqa: PLC0415
        tip = (local_gates._git(r["path"], "rev-parse", f"refs/heads/{rebase['branch']}") or "").strip()  # stays put until the rebase ends
        key, text = f"{stuck}rebase@{tip}", fullsend.hold_question(r, "rebase", tip)
    else:
        key = f"{stuck}asked@{greenlight.asked()[r['id']]['ts']}"
        text = f"{r['name']}: an agent here asked you this, and its session ended before you answered:\n\n{q}"
    recs = greenlight.decisions.load()
    if any(greenlight.decisions.is_open(d) and (d.get("key") == r["id"] or str(d.get("key")).startswith(stuck)) for d in recs):
        return
    rec = next((d for d in reversed(recs) if d.get("key") == key), None)
    sent = max((d.get("ts", 0) for d in ws_state.load(r["card"])["dispatches"]), default=0)
    if rec and not str(rec.get("closed") or "").startswith(("resolved:", "superseded")) and (
            sent <= (rec.get("answered") or rec["ts"]) or time.time() - sent < 120):
        return  # you answered or dismissed it, or the agent sent for your answer is only starting
    greenlight.ping(text, key=key, ws=[r["id"]], kind="agent-stuck" if rebase else "agent-waiting", ask=True, verbatim=bool(rebase))
    diag.event("guard", guard="recovery", did="ask")


def _prepare_verified_turn(r, name, key, ref, v):
    if r["next"].get("step") != "verified" or ((r.get("mr") or {}).get("verify") or {}).get("phase") == "fix":
        return r, None, [], None
    if may_push(r) and (ahead := local_ahead(r)):
        if not ahead[1]:
            return r, None, [], dirty_ahead(r, name, ahead[0])
        return as_push_turn(r, ahead[0]), None, [], None
    if gate := local_gate_failure(r):
        return as_builder_fix(r, gate), gate, [], None
    if prebake := prebake_tryout(r):
        if prebake.get("pending"):
            return r, None, [], [f"left {name}: tryout running"]
        pb = prebake["bundle"]
        pb_gates = pb.get("gates") if isinstance(pb.get("gates"), list) else []
        pb_tel = pb.get("telemetry") if isinstance(pb.get("telemetry"), dict) else {}
        real_failed = _orch_planner.failed_tryout_gates(pb_gates)
        if real_failed:
            r2, tryout_failed = as_tryout_builder_fix(r, pb)
            return r2, None, tryout_failed, None
        if pb_tel.get("gui_busy") and fullsend.is_member(r):
            with ws_state.lock():
                card = ws_state.load(key)
                sha = r["mr"]["sha"]
                last = card.get("gui_wait") or {}
                tries = last.get("tries", 0) + 1 if last.get("sha") == sha else 1
                card["gui_wait"] = {"sha": sha, "tries": tries, "ts": time.time()}
                ws_state.append_activity(card, "Waiting for test Mac · GUI slot busy", kind="verify", sha=sha)
                ws_state.save(card)
            if tries <= 3:
                fullsend.wake(r, time.time() + 60 * tries)
                return r, None, [], [f"left {name}: waiting for test Mac"]
        if not (not pb.get("ok") or pb.get("error") or pb_tel.get("budget_exceeded")
                or any(isinstance(g, dict) and not g.get("ok") for g in pb_gates)):
            kind = "docs" if prebake.get("pure_docs") else "tests" if prebake.get("tests_only") else ""
            if kind and not left_it(v) and (fast := _try_docs_fasttrack(r, name, key, ref, pb, kind)):
                return r, None, [], fast
            return {**r, "_tryout_prebake": pb}, None, [], None
    return r, None, [], None


def _dispatch_handoff_meta(r, agent):
    """For an out-of-tokens dispatch, return (action_text, handoff_from, routed): action_text names the agent that
    actually launched when a fallback took over; handoff_from and routed preserve the scan's handoff as fields."""
    action = r["next"]["action"]
    if m := greenlight.OUT_OF_TOKENS_RE.search(action):
        handoff_from, routed = m[1], m[2]
        if harness.canonical(agent) != harness.canonical(routed):
            action = action.replace(m[0], f" [{handoff_from} out of tokens: dispatch with {agent}]", 1)
        return action, handoff_from, routed
    return action, "", ""


def _record_dispatch_success(r, name, a, key, ref, agent, v, assignment, gate, tryout_failed, supersede_peers):
    action, handoff_from, routed = _dispatch_handoff_meta(r, agent)
    if gate:
        dispatch_desc = f"fix local gate {gate['failed']['name']} (no verifier)"
    elif tryout_failed:
        dispatch_desc = f"fix tryout gate {tryout_failed[0]} (no verifier)"
    else:
        dispatch_desc = action[:80]
    trust_status = LAST_LAUNCH.get("status") if LAST_LAUNCH.get("waiting") == "trust" else ""
    if trust_status:
        done = [f"dispatched {agent} to {name}: {trust_status} ({dispatch_desc})"]
    else:
        done = [f"dispatched {agent} to {name}: {dispatch_desc}"]
    try:
        if record_dispatch(r, a["sig"], agent, v, expected=assignment) is False:
            done.append(f"dispatch recording failed on {name}: accepted launch belongs to an older card assignment")
            return done
        if v and (v.get("rejudged") or v.get("dial_released")) and (old := v.get("ping_key")) and old in greenlight.pinged():
            greenlight.resolve(old, "full send: confidence dial lowered and acted" if v.get("dial_released") else "full send: its model judged it again and acted")
        if a.get("publish"):  # once it launched: one question open at a time, never a stale one, never none
            for old in [k for k in greenlight.pinged() if k.startswith(f"@stuck:{r['card']}:publish@")]:
                greenlight.resolve(old, "a fresh audit took it over")
        _log_precheck_failure(name, key, ref, r, gate, tryout_failed)
        _clear_superseded_peers(supersede_peers if (r.get("mr") or {}).get("iid") else [])
        model = launched_model(agent)
        sub = LAST_LAUNCH.get("subscription")
        log({"ws": name, "mr": ref, "did": f"dispatched {agent}" + (f" ({trust_status})" if trust_status else ""),
             "step": r["next"]["step"], "model": model, "subscription": sub}, row=r)
        label = subscriptions.label(subscriptions.key(agent, sub)) if sub else agent
        activity_msg = f"Dispatched {label} for {r['next']['step']}" + (f" ({trust_status})" if trust_status else "")
        ws_state.record_activity(
            key, activity_msg, kind="dispatch",
            step=r["next"]["step"], sha=(r.get("mr") or {}).get("sha") or "",
            target=(r.get("mr") or {}).get("target_branch") or "",
            detail=(trust_status or action)[:160], ok=not trust_status, agent=agent,
            model=model, effort=LAST_LAUNCH.get("effort"), subscription=sub, role=dispatch_role(r),
            handoff_from=handoff_from, routed=routed,
        )
        if handoff_from or r["next"].get("quota_agent"):
            _emit_quota_handoff(r, name, agent, "dispatched", model=model)
        note_suffix = f" ({trust_status})" if trust_status else ""
        greenlight.note(name, f"{ref} {r['next']['step']}: {action[:160]} → dispatched {agent} with its state card{note_suffix} (orchestrator)")
    except Exception as e:
        done.append(f"dispatch recording failed on {name}: {type(e).__name__}: {str(e)[:100]}")
    return done


def _log_precheck_failure(name, key, ref, r, gate, tryout_failed):
    sha = (r.get("mr") or {}).get("sha") or ""
    target = (r.get("mr") or {}).get("target_branch") or ""
    if gate:
        log({"ws": name, "mr": ref, "did": "local gate failed before verifier", "ok": False})
        ws_state.record_activity(
            key, f"Local gate {gate['failed']['name']} failed; builder fixes before the verifier",
            kind="local_gate", step="verified", sha=sha, target=target,
            detail=(gate["failed"].get("tail") or "")[-160:], ok=False,
        )
    elif tryout_failed:
        log({"ws": name, "mr": ref, "did": "tryout prebake failed before verifier", "ok": False})
        ws_state.record_activity(
            key, f"Tryout gate {tryout_failed[0]} failed in pre-bake; builder fixes before the verifier",
            kind="local_gate", step="verified", sha=sha, target=target,
            detail=", ".join(tryout_failed[:4]), ok=False,
        )


def _clear_superseded_peers(supersede_peers):
    for peer_key, s in supersede_peers:
        with ws_state.lock():
            current_peer = ws_state.load(peer_key)
            latest_verdict = current_peer.get("forks", {}).get(s) or {}
            if latest_verdict.get("choice") == FORK[-1] and latest_verdict.get("done"):
                current_peer["forks"].pop(s, None)
                ws_state.save(current_peer)
                if latest_verdict.get("ping_key"):
                    greenlight.resolve(latest_verdict["ping_key"], "superseded by retry answer on linked workspace")


def _preflight_dispatch(r, name, v, snapshot, rate_limit_handoff):
    try:
        live = live_worktree(r, snapshot) if v and v.get("choice") == FORK[-1] else live_worktree(r)
    except Exception as e:
        return None, None, _dispatch_failure(r, name, f"couldn't re-read active agents: {_failed_preflight_read(r, e)}")
    if live is None:
        return None, None, [f"dispatch failed on {name}: workspace gone since scan"]
    if branch_changed(r, live) or link_changed(r, live):
        return None, None, [f"left {name}: workspace branch or linked request changed since scan"]
    if (live.get("comment") or "").strip() != (r.get("comment") or "").strip():
        return None, None, [f"left {name}: goal changed since scan"]
    if active_agent_blocks(live, r, rate_limit_handoff):
        return None, None, [f"left {name}: an agent started or is waiting since scan"]
    current = None
    if (r.get("mr") or {}).get("iid"):
        try:
            current = current_mr_state(r)
        except Exception as e:
            return None, None, [f"left {name}: couldn't re-read MR lifecycle: {_failed_preflight_read(r, e)}"]
        if current != scanned_mr_state(r):
            return None, None, [f"left {name}: MR head or lifecycle step changed since scan"]
    return live, current, None


def _act_dispatch_or_fork(r, name, a, key, ref, cards, snapshot, peers):
    v = a.get("verdict")
    rate_limit_handoff = bool(r["next"].get("agent") and "out of tokens" in r["next"]["action"])
    handoff_pane = _handoff_pane_key(r) if rate_limit_handoff else ""
    if v and v.get("done"):
        said = "you left it" if v.get("provider") == "user" or a.get("left") else "waiting on your answer"
        return [f"left {name}: {said} ({a.get('why')})"] if v.get("choice") == FORK[-1] else []
    ag = r.get("agent") or {}
    if (a.get("publish") and ag.get("type") == "codex" and ag.get("pane_key") and ag.get("said") and not ag.get("asking")
            and greenlight.push_only(greenlight.ask_para(ag["said"]), ag["said"])):
        r = {**r, "_publish_reply": True}  # applies at preflight and again immediately before launch
    live, current, err_out = _preflight_dispatch(r, name, v, snapshot, rate_limit_handoff)
    if err_out:
        if rate_limit_handoff:
            _emit_quota_handoff(r, name, r["next"].get("agent"), "stale_skipped")
        return err_out
    if v and _verified_push_drifted(r, a):
        return [f"left {name}: local commits changed since scan; dispatch needs a fresh plan"]
    if v and v.get("dial_released"):
        expected = ws_state.fork_token(cards[key]) if key in cards else None
        if expected is not None and ws_state.fork_token(ws_state.load(key)) != expected:
            return [f"left {name}: card changed while judging; retry from current situation"]
    elif v:
        expected = ws_state.fork_token(cards[key]) if key in cards else None
        # Keep the question on the card until record_dispatch confirms a worker took the retry.
        # Otherwise a late Undo can cancel the launch, then lose its re-ask to close_stale on the next scan.
        retry = v.get("ping_key") and v.get("provider") in ("auto", "deadline", "user") and v["choice"] == FORK[0]
        saved = v | {"choice": FORK[-1], "done": True, "why": a["why"]} if retry else v
        if not set_fork(key, a["sig"], saved, expected,
                        f"greenlight: judged ({v['provider']}, {v.get('confidence')}) → {v['choice']}: {a['why']}"):
            return [f"left {name}: card changed while judging; retry from current situation"]
        if v["choice"] == FORK[-1]:
            return _act_fork_ask_user(r, name, a, key, ref, v, expected)
    card = ws_state.load(key)
    first, handoff = _dispatch_handoff(r, a, card, v)
    supersede_peers, err_out = _check_dispatch_mr_and_peers(r, name, a, live, v, current, peers)
    if err_out:
        return err_out
    if left_it(v):
        return [f"left {name}: the user left it"]
    if a.get("publish") or a.get("repair_push"):
        planned = {k: a[k] for k in ("do", "sig", "publish", "fast_forward", "repair_push", "objection") if k in a}
        if _recover_local(r, card) != planned or parked(r, {key: card}, ws_state.decision_records()):
            return [f"left {name}: local publication evidence changed"]
        before = {"next": r["next"], "mr": r["mr"]}
        if a.get("repair_push"):
            summary = f"{a['objection']} blocked local commit {a['repair_push']}. Preserve its history. Do not rebase or expand scope."
            r = {**_repair_row(r), "_repair": {"source": "Push gate", "summary": summary, "may_push": False, "push_only": False}}
        else:
            field = "_publish_head" if a.get("fast_forward") else "_publish_rebase"
            r = {**as_push_turn(r, 1), field: a["publish"]}
        r["_publish_from"] = before
        if handoff_pane:
            r["_handoff_pane"] = handoff_pane
        return _launch_and_record_dispatch(r, name, a, key, ref, card, first, handoff, v, rate_limit_handoff, None, [], supersede_peers, peers)
    if a.get("generation") and _conflict_turn(r) and fullsend.relation(r) not in ("synchronized", "behind"):
        return [f"left {name}: local work changed before conflict recovery"]
    if _verified_push_drifted(r, a):
        return [f"left {name}: local commits changed since scan; dispatch needs a fresh plan"]
    r, gate, tryout_failed, early = _prepare_verified_turn(r, name, key, ref, v)
    if early:
        return early
    planned_sig = str(a.get("sig") or "")
    if (dispatch_role(r) == "push" and sig(r) != planned_sig) or (planned_sig.startswith("verified-push@") and dispatch_role(r) != "push"):
        return [f"left {name}: local commits changed since scan; dispatch needs a fresh plan"]
    if handoff_pane:
        r = {**r, "_handoff_pane": handoff_pane}
    return _launch_and_record_dispatch(r, name, a, key, ref, card, first, handoff, v, rate_limit_handoff, gate, tryout_failed, supersede_peers, peers)


def _verifier_hold(r, name, card, first):
    """Ask once per workspace, after local checks have had a chance to turn verification into builder work."""
    if not fresh_verifier(r) or not fullsend.is_member(r):
        return None
    key = f"@stuck:{r['card']}:verifier"
    # Check before quota exclusions so a temporary limit never prompts a settings change.
    if route_order(r, card, first):
        if key in greenlight.pinged():
            greenlight.resolve(key, "independent verifier configured")
        return None
    reason = "Choose a verifier model different from the Full send model."
    if key not in greenlight.pinged():
        greenlight.ping(f"{name}: {reason} Verification will resume automatically once configured.",
                        key=key, ws=[r["id"]], kind="agent-stuck", ask=True)
    return [f"left {name}: {reason}"]


def _launch_and_record_dispatch(r, name, a, key, ref, card, first, handoff, v, rate_limit_handoff, gate, tryout_failed, supersede_peers, peers):
    try:
        latest = live_worktree(r)
    except Exception as e:
        return _dispatch_failure(r, name, f"couldn't re-read goal before launch: {_failed_preflight_read(r, e)}")
    if _workspace_changed(r, latest):
        return [f"left {name}: workspace goal or link changed before launch"]
    if active_agent_blocks(latest, r, rate_limit_handoff):
        return [f"left {name}: an agent started before launch"]
    if left_it(v):
        return [f"left {name}: the user left it"]
    if hold := _verifier_hold(r, name, card, first):
        return hold
    assignment = record_dispatch(r, a["sig"], None, v, expected=ws_state.situation_token(card))
    if assignment is False:
        if rate_limit_handoff:
            _emit_quota_handoff(r, name, r["next"].get("agent"), "duplicate_skipped")
        return [f"left {name}: card assignment changed before launch"]
    exhausted = exhausted_of(r) if rate_limit_handoff else set()
    launch_row = r | {"_retry_verdict": v} if v and v.get("ping_key") else r
    agent, err = dispatch(launch_row, card, first, handoff, assignment, exhausted, peers)
    if agent:
        return _record_dispatch_success(r, name, a, key, ref, agent, v, assignment, gate, tryout_failed, supersede_peers)
    if rate_limit_handoff:
        throttled = "quota throttle" in err
        blocked = throttled or "out of quota" in err or "usage limit" in err
        _emit_quota_handoff(r, name, None if blocked else r["next"].get("agent"),
                            "quota_blocked" if blocked else "failed",
                            reason="quota_throttle" if throttled else "all_capped" if blocked else "rate_limit")
    if _launch_rejected(err):
        clear_pending(r, a["sig"], assignment)
    else:
        fullsend.wake(r, time.time() + 120)
    with contextlib.suppress(SystemExit):
        ws_state.update(key, if_situation=assignment, failed=f"launch failed: {err[:200]}")
    return _dispatch_failure(launch_row, name, err[:150])


def _publication_wait(r, a):
    if a.get("state") == "approval":
        return "approval", a["why"]
    if a.get("repair_push"):
        return "audit", f"Publication blocked by {a['objection']} · Repair the local commit"
    if a.get("state") == "audit":
        return "audit", a["why"]
    if a.get("local_hold"):
        status = (a.get("hold") or {}).get("status")
        return "approval" if status in ("ahead", "diverged") else "human", "Decision required · " + a["why"]
    if a.get("left"):
        return "human", "Left local · Waiting for your changes"
    if a.get("checkout_wait"):
        return "other", a["why"]
    if a.get("publish") or a.get("waiting_commit") or a.get("why") == "recent push still settling":
        prefix = "Resolved locally" if r.get("_resolved_locally") else "Ready to publish"
        if a.get("waiting_commit"):
            return "publish", prefix + " · " + a["why"]
        return "publish", prefix + " · Awaiting audited push"
    return None


def _wait_state(r, a):
    return _orch_planner.wait_state(
        r, a, publication_wait=_publication_wait(r, a), agent_waits=_agent_waits(r),
    )


def _describe_plan(rows, acts):
    """Waiting rows need a clock transition even when this tick has no work to dispatch."""
    by = {a["id"]: a for a in acts}
    members = fullsend.members()
    for r in rows:
        if not (gen := fullsend.generation(r, snapshot=members)):
            continue
        a = by.get(r["id"])
        if a is None:
            if r["next"]["owner"] == "working":
                continue
            a = {"ws": r["name"], "id": r["id"], "do": "skip", "generation": gen}
            acts.append(a)
        if "status" in a:
            continue
        commit = a.get("publish") or a.get("waiting_commit")
        if commit and (r.get("mr") or {}).get("conflicts"):
            import local_gates  # noqa: PLC0415
            tip = fullsend.conflict_target(r)
            r["_resolved_locally"] = bool(tip and local_gates._git(r["path"], "merge-base", "--is-ancestor", tip, commit) is not None)
        state, why = _wait_state(r, a)
        a["state"], a["status"] = state, why
        a.setdefault("why", why or r["next"]["action"])


def _record_wait(r, a):
    state, why = (a["state"], a["status"]) if "status" in a else _wait_state(r, a)
    mr = r.get("mr") or {}
    note = {"sha": mr.get("sha"), "step": r["next"]["step"], "why": why, "state": state,
            "generation": a.get("generation") or fullsend.generation(r)} if why else {}
    with ws_state.lock():
        if r.get("_fs_generation") and fullsend.generation(r) != r["_fs_generation"]:
            return False
        card = ws_state.load(r["card"])
        changed = ws_state.record_flow(card, r, state, int(time.time()))
        if (card.get("full_send_wait") or {}) != note:
            card["full_send_wait"] = note
            if why:
                ws_state.append_activity(card, why, kind="full_send", sha=mr.get("sha"), state=state)
            changed = True
        if changed:
            ws_state.save(card)
    return True


def act_one(r, name, a, cards, snapshot=None, peers=()):
    key, ref = r["card"], ref_of(r)
    if a.get("generation"):
        r = {**r, "_fs_generation": a["generation"]}
        if a["do"] == "goal":
            if fullsend.generation(r) != a["generation"]:
                return [f"left {name}: Full send handoff changed before acting"]
        elif not _record_wait(r, a):
            return [f"left {name}: Full send handoff changed before acting"]
    if a["do"] == "confirm_drift":
        return _act_confirm_drift(r, name)
    if a["do"] == "drift":
        return _act_drift(r, name, a)
    if a["do"] == "rereview":
        return _act_rereview(r, name, a, peers)
    if a["do"] == "ci_retry":
        return _act_ci_retry(r, name, a)
    if a["do"] == "ci_hold":
        return _act_ci_hold(r, name, a, peers)
    if a["do"] == "goal":
        return _act_goal(r, name, a, ref, snapshot)
    if a["do"] == "cmd":
        return _act_cmd(r, name, a, key, ref, snapshot, peers)
    if a["do"] == "dispatch" or (a["do"] == "fork" and a.get("verdict")):
        return _act_dispatch_or_fork(r, name, a, key, ref, cards, snapshot, peers)
    if a["do"] in ("skip", "fork"):
        if a.get("ask_review"):
            card = ws_state.load(key)
            if (_steward_plan_guard(r, card) or {}).get("ask_review") == a["ask_review"]:
                sent = _ask_review_retry(r, name, card["rereview_hold"], "Diff re-review blocked")
                if not sent or (isinstance(sent, dict) and sent.get("deduped") and not sent.get("open")):
                    return [f"left {name}: diff re-review retry question could not be delivered"]
                return [f"asked {name}: retry the blocked diff re-review"]
        if a.get("local_hold"):
            _ask_local_hold(r, a)
        if a.get("unasked"):
            _ask_unasked(r)
        if a.get("recheck_at"):
            fullsend.wake(r, a["recheck_at"])
        return [f"left {name}: {a.get('why')}"]
    return []


def phase_ci(rows, cards, full=True, peers=()):
    """ci_intel's tick phase; a failure leaves every red row to the plain Fix CI dispatch. full=False (a micro-tick sees
    one workspace): other groups' outage pings stay open."""
    try:
        res = ci_intel.phase(rows, cards)
    except Exception as e:  # noqa: BLE001 - CI intelligence never stops a tick
        for r in rows:
            r.pop("_ci", None)
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"}
    with contextlib.suppress(Exception):
        if not full:
            for peer in ci_intel.recovered_rows(peers, res.get("recovered")):
                if peer not in rows and not fullsend.peer_hold(peer):
                    fullsend.wake(peer)
        for k in [k for k in (greenlight.pinged() if full else ()) if k.startswith(ci_intel.OUTAGE_PREFIX) and k not in res["outages"]]:
            greenlight.resolve(k, "CI outage cleared: no workspace is held behind it")
    return {"ok": True} | res


def _retry_job(r, cmd):
    if r.get("_fs_generation") and fullsend.generation(r) != r["_fs_generation"]:
        return "unsent", "Full send handoff changed"
    try:
        greenlight.run(cmd, timeout=60)
    except Exception as e:  # noqa: BLE001 - track each job even if its sibling was refused
        cls = getattr(e, "_gl_class", None)
        if isinstance(e, greenlight.SlotBusy) or cls in ("busy", "missing"):
            return "unsent", "request not sent"
        if isinstance(e, (OSError, subprocess.TimeoutExpired)) or cls in ("network", "timeout"):
            return "unknown", "request outcome unknown"
        return "rejected", "retry rejected"
    return "accepted", ""


def _ci_retry_block(r):
    """Why a planned Full send retry must wait, read right before each write: a decision, an agent, a branch switch or an
    edit may have arrived since the plan. The handoff itself is _retry_job's, which records the job it stops as unsent."""
    if fullsend.relation(r) not in ("synchronized", "behind"):
        return "checkout changed or unreadable"
    try:
        live = live_worktree(r)
    except Exception as e:  # noqa: BLE001 - an unread workspace never authorizes a write
        return f"couldn't re-read the workspace ({_failed_preflight_read(r, e)})"
    if _workspace_changed(r, live):
        return "workspace branch, goal or linked request changed"
    if active_agent_blocks(live, r, "out of tokens" in r["next"]["action"]):
        return "an agent started or is waiting"
    card = ws_state.load(r["card"])
    if any(d.get("pending") for d in card["dispatches"]):
        return "another launch is pending"
    if parked(r, {r["card"]: card}, ws_state.decision_records()):
        return "a decision is waiting on you"
    return ""


def _updating_base(row):
    if not row.get("path"):
        return False
    path = _prebake_path(row["path"]).with_suffix(".update")
    if not path.exists():
        return False
    try:
        with path.open() as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    return False


def _base_update_job(row, target, generation):
    return {"generation": generation, "head": row["mr"]["sha"], "target": target,
            "card": row["card"], "identity": fullsend.rebase_identity(row)}


def _base_update_fallback(row, target, generation):
    mr = row.get("mr") or {}
    if not (row.get("path") and generation and target and mr.get("sha")):
        return False
    path = _prebake_path(row["path"]).with_suffix(".update")
    if not path.exists():
        return False
    job = _base_update_job(row, target, generation)
    try:
        with path.open() as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            saved = json.loads(fh.read())
    except (BlockingIOError, OSError, ValueError):
        return False
    return isinstance(saved, dict) and saved.get("fallback") is True and all(saved.get(k) == v for k, v in job.items())


def _ci_gate_action(r, card, generation):
    ci_act = ci_intel.gate({**r, "_fs_generation": generation}, card)
    if (ci_act and ci_act["do"] == "ci_retry" and ci_act.get("recovered_base") and generation
            and _base_update_fallback(r, ci_act["recovered_base"], generation)):
        return None
    return ci_act


def _update_branch(row, target, generation):
    """One update per handoff, PR head and passing base. Never retry an ambiguous write."""
    path = _prebake_path(row["path"]).with_suffix(".update")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    job = _base_update_job(row, target, generation)
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        lock.seek(0)
        saved = lock.read()
        if saved:
            try:
                previous = json.loads(saved)
            except ValueError:
                return False  # damaged receipt: an update may already have gone out
            if not isinstance(previous, dict):
                return False
            if all(previous.get(k) == v for k, v in job.items()):
                if not isinstance(previous.get("retry"), int | float):
                    return False
                if time.time() < previous["retry"]:
                    return True
        _start_worker(lock, job, "update-base", row["path"])
    return True


def _write_update_receipt(lock, payload):
    if lock:
        lock.seek(0)
        lock.truncate()
        json.dump(payload, lock)


def _run_base_update(job, lock=None):
    import audit  # noqa: PLC0415
    path = os.getcwd()
    from _gl.state_io import read_json  # noqa: PLC0415
    peers = read_json(greenlight.STATE / "last.json", {}).get("rows", [])
    row = {**(audit.row_for(path, peers) or {"path": path}), "card": job["card"]}
    gen = job["generation"]
    retry = None
    try:
        if (not gen or fullsend.generation(row) != gen or fullsend.rebase_identity(row) != job["identity"] or not may_push(row)
                or row["mr"].get("sha") != job["head"] or not audit.fetch_mr_refs(path, row)
                or _ci_retry_block(row) or target_unconfirmed(row) or fullsend.peer_hold(row, refresh=True)
                or open_question(row) or row["id"] in _deferrals(peers, {})[0]):
            retry = time.time() + 60
            _write_update_receipt(lock, {**job, "retry": retry})
            return
        try:
            rc = fullsend.integrate(gen, job["head"], recovered_base=job["target"])
        except (RuntimeError, subprocess.TimeoutExpired):
            retry = time.time() + 60
            _write_update_receipt(lock, {**job, "retry": retry})
            return
        except ValueError:
            _write_update_receipt(lock, {**job, "fallback": True})
            return
        if rc == 0:
            audit.main(["gate", "push", "--execute", "--full-send-generation", gen])
    finally:
        if lock:
            lock.flush()
            fcntl.flock(lock, fcntl.LOCK_UN)
        fullsend.wake({**row, "_fs_generation": gen}, retry)


def _resume_base(r, name, a):
    import local_gates  # noqa: PLC0415
    target = a["recovered_base"]
    if local_gates._git(r["path"], "merge-base", "--is-ancestor", target, a["sha"]) == "":
        return None  # a same-SHA rerun is enough
    if (not a.get("generation") or not may_push(r) or r.get("_deferred") or target_unconfirmed(r)
            or fullsend.peer_hold(r, refresh=True) or open_question(r) or fullsend.generation(r) != a["generation"]):
        return [f"left {name}: branch update held after CI recovery"]
    if _update_branch(r, target, a["generation"]):
        fullsend.wake(r, time.time() + 60)
        return [f"updating {name}: branch after CI recovery"]
    update_key = f"@ci-update:{r['card']}:{a['sha']}"
    if update_key not in greenlight.pinged():
        greenlight.ping(
            f"{name}: automatic branch update after target recovery did not finish. Check local work and the push gate.",
            key=update_key, ws=[r["id"]], kind="ci-outage", never_auto=True, verbatim=True, dedupe="open",
        )
    return [f"left {name}: branch update needs attention after CI recovery"]


def _act_ci_retry(r, name, a):
    """Retry the failed jobs once per (sha, job): the counter is on the card before the forge call, so a crash can't loop."""
    if a.get("generation") and (block := _ci_retry_block(r)):
        fullsend.wake(r, time.time() + 60)
        return [f"left {name}: {block} before CI retry"]
    if a.get("recovered_base") and (result := _resume_base(r, name, a)):
        return result
    o, key = ci_intel.opts(), r["card"]
    jobs = {ci_intel.job_ref(j)[1]: j for j in a["jobs"]}
    if not jobs or None in jobs:
        return [f"left {name}: a failed job has no retryable id"]
    keys = {jid: ci_intel.retry_key(a["sha"], j) for jid, j in jobs.items()}
    slots = {jid: ws_state.ci_slot(j) for jid, j in jobs.items()}
    charged = ws_state.record_ci_retry(key, jobs=keys, cap=o["retry_cap"], slots=slots, observed=a.get("observed"))
    if charged is None:
        return [f"left {name}: CI auto-retry cap ({o['retry_cap']}) reached at {a['sha'][:8]}"]
    done: list[str] = []
    outcomes: dict[str, str] = {}
    for jid, j in jobs.items():
        # The first job was just checked. The rest stay queued and uncharged, so the next plan can pick them up.
        if outcomes and a.get("generation") and (block := _ci_retry_block(r)):
            done.append(f"left {name}: {block} before the remaining CI retries")
            fullsend.wake(r, time.time() + 60)
            break
        cmd = ci_intel.retry_cmd(r.get("forge") or "gitlab", r["project"], j)
        if not ws_state.start_ci_job(key, jid, keys, charged, o["retry_cap"]):
            return [*done, f"left {name}: CI retry reservation changed"]
        status, error = _retry_job(r, cmd)
        outcomes[jid] = status
        ws_state.finish_ci_retry(key, keys, charged, outcomes, jid)
        if status == "accepted":
            done.append(f"ci-retried {name}: {j['name']} ({a['why']})")
        else:
            done.append(f"FAILED CI retry of {j['name']} on {name}: {error}")
    if "unknown" in outcomes.values() or "unsent" in outcomes.values():
        fullsend.wake(r, time.time() + 60)
    ok = all(s == "accepted" for s in outcomes.values())
    log({"ws": name, "mr": ref_of(r), "did": "ci-retry", "step": "ci_green", "jobs": [jobs[jid]["name"] for jid in outcomes],
         "sigs": [jobs[jid].get("sig") for jid in outcomes], "why": a["why"], "sha": a["sha"], "ok": ok}, row=r)
    with contextlib.suppress(Exception):
        summary = (f"auto-retried {', '.join(jobs[jid]['name'] for jid in outcomes)} ({a['why']})" if ok else
                   "CI retry " + ", ".join(f"{jobs[jid]['name']} {status}" for jid, status in outcomes.items()))
        ws_state.record_activity(key, summary, kind="ci", step="ci_green", sha=a["sha"], ok=ok)
    return done


def _act_ci_hold(r, name, a, peers=()):
    """Hold this row's Fix CI agent behind the outage; the group's first held row sends its one grouped ping."""
    group = ci_intel.outage_groups(peers or [r]).get(a["group"])
    if group and not ci_intel._keep_holding(a["group"], None):
        # One representative per outage. Other rows wake on a matching green run or their own external event.
        probe = next((p for p in peers or [r] if p["id"] in group["ws"] and fullsend.is_member(p)), None)
        if probe and probe["id"] == r["id"]:
            fullsend.wake(r, time.time() + ci_intel.TARGET_TTL)
    if group and a["group"] not in greenlight.pinged():
        sent = greenlight.ping(ci_intel.ping_text(group), key=a["group"], ws=group["ws"], kind="ci-outage",
                               never_auto=True, verbatim=True)
        if sent is not None and not (isinstance(sent, dict) and sent.get("deduped")):
            log({"ws": name, "did": "ci-outage-ping", "step": "ci_green", "key": a["group"], "n": len(group["ws"]), "class": a["class"]})
            return [f"held {name}: {a['why']} (pinged once for {len(group['ws'])} workspace(s))"]
    return [f"held {name}: {a['why']}"]


def same_path(a, b):
    return _orch_ctx.same_path(a, b)


def scan_args(workspace=None):
    return _orch_ctx.scan_args(workspace, scan_workspace_supported=bool(getattr(greenlight, "SCAN_WORKSPACE", False)))


def target_rows(rows, workspace):
    return _orch_ctx.target_rows(rows, workspace)


def cleanup_ran_lately(secs=300):
    return _orch_phases.cleanup_ran_lately(greenlight.STATE, secs=secs)


def phase_auth(now=None):
    import decide  # noqa: PLC0415 - lazy, as decide_choice
    return _orch_phases.phase_auth(
        now, auth_outage_fn=decide.auth_outage, auth_key=decide.AUTH_KEY,
        pinged_fn=greenlight.pinged, resolve_fn=greenlight.resolve, ping_fn=greenlight.ping,
    )


@contextlib.contextmanager
def _temp_env(**updates):
    prev = {k: os.environ.get(k) for k in updates}
    try:
        for k, v in updates.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, old in prev.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


def _created_worktree(text):
    return any(ln.startswith("- ✓ ") for ln in (text or "").splitlines())


def _scan_tick(out, workspace, generation):
    """Refresh the inventory, then narrow the work without losing linked workspaces needed for live guards."""
    if workspace:
        out["workspace"] = True
    try:  # first, so a failing scan can't hide it
        out["phases"]["auth"] = {"ok": True, "did": phase_auth()}
    except Exception as e:  # noqa: BLE001 - an outage ping that can't be sent never stops the tick
        out["phases"]["auth"] = {"ok": False, "error": str(e)[:200]}
    tick_started = time.time()
    handoffs = fullsend.members() if workspace else {}
    adopt_created = False
    if not workspace:
        code, text = script("adopt.py", "apply")
        out["phases"]["adopt"] = {"ok": code == 0, "out": text[-1500:]}
        adopt_created = _created_worktree(text)
    # intake.py is fleet-wide like adopt: scheduled ticks only. Poll after adopt, so new workspaces are scanned this tick.
    intake_on = not workspace and (greenlight.CONFIG.get("intake") or {}).get("enabled") is True
    intake_created = False
    if intake_on:
        code, text = script("intake.py", "poll")
        out["phases"]["intake"] = {"ok": code == 0, "out": text[-1500:]}
        intake_created = _created_worktree(text)
    # If adopt.py already ran a fresh saved scan during this tick and neither adopt nor intake mutated worktrees,
    # greenlight.py report can reuse that exact snapshot instead of running a duplicate full scan.
    reuse_after = str(tick_started) if (not workspace and not adopt_created and not intake_created) else None
    with _temp_env(GREENLIGHT_SCAN_REUSE_AFTER=reuse_after):
        code, text = script("greenlight.py", *scan_args(workspace))
    out["phases"]["scan"] = {"ok": code == 0, "out": text[-300:]}
    if code:
        if limit := GITHUB_LIMITED.search(text):
            # nothing here can work before the reset: a wait, not a failure (a failed run asks the user to look into it)
            out["skipped"] = f"GitHub's hourly limit is used up until {limit[1]}: nothing dispatched"
            out["limited"] = True
            return [], []
        out["error"] = "scan failed: nothing dispatched"
        return [], []
    if intake_on:  # before cleanup can delete a merged workspace: its ticket hears about the merge first
        code, text = script("intake.py", "sync")
        out["phases"]["intake_sync"] = {"ok": code == 0, "out": text[-1500:]}
    res = json.loads((greenlight.STATE / "last.json").read_text())
    peers = res["rows"]
    if workspace:
        keyed(peers)  # card keys depend on every row's name: assign them fleet-wide before narrowing
    if not workspace and peers:
        with contextlib.suppress(Exception):  # a merged and cleaned-up workspace leaves full send
            fullsend.prune(peers)
        out["phases"]["fs_bases"] = {"ok": True, "joined": join_bases(peers)}
    rows = target_rows(peers, workspace)
    if generation:
        rows = [r for r in rows if fullsend.generation(r) == generation]
        for row in rows:
            row["_fs_generation"] = generation
    if workspace and any((r.get("mr") or {}).get("state") in ("closed", "merged") for r in rows):
        gone = fullsend.prune(rows, targeted=handoffs)
        for row in rows:
            if fullsend.norm(row.get("path")) in gone:
                row.pop("_fs_generation", None)
    for row in rows:
        row["_workspace_tick"] = bool(workspace)
    if workspace and not rows:
        out["skipped"] = "workspace not in the scan"
        diag.event("phase", phase="target", ok=True, n=0)
    return rows, peers


def task_forge_state(kind, project, number, forge):
    """'closed' or 'opened' for an MR ("mr") or issue a Chief task links (tasks.forge_evidence), ("merged", its merge time)
    for a merged MR, None when unknown."""
    try:
        if forge == "github":
            got = json.loads(greenlight.run(["gh", "api", f"repos/{project}/{'pulls' if kind == 'mr' else 'issues'}/{number}"],
                                            timeout=45, tries=2))
            if kind == "mr" and got.get("merged_at"):
                return "merged", got["merged_at"]
            return {"open": "opened"}.get(got.get("state"), got.get("state"))
        got = greenlight.gl(f"projects/{greenlight.pid(project)}/{'merge_requests' if kind == 'mr' else 'issues'}/{number}")
        if got.get("state") == "merged":
            return "merged", got.get("merged_at")
        return {"locked": "opened"}.get(got.get("state"), got.get("state"))
    except Exception:  # noqa: BLE001 - a lookup that fails only means the task is checked again next hour
        return None


def task_judge(state, question):
    import decide  # noqa: PLC0415 - System One, only for a `manual` task's daily recheck
    return decide.bool(state, question)


def phase_tasks(peers, rows, workspace=None, *, skip=None, scan_started=None):
    """Chief's task watch (tasks.check): close done tasks with evidence, one ping per stall. A micro-tick looks only at its
    workspace's tasks and never decides a workspace is gone (its scan is one row)."""
    import tasks  # noqa: PLC0415
    try:
        with contextlib.redirect_stdout(sys.stderr):  # a ping's "skipped: …" line never lands in tick --json's stdout
            done = tasks.check(peers, full=not workspace, only=rows if workspace else None, skip=skip, ping=greenlight.ping,
                               forge=task_forge_state, judge=task_judge, resolve=greenlight.resolve)
            if not workspace:
                try:
                    import ping_reverify  # noqa: PLC0415
                    ping_reverify.reverify_open(rows, judge_fn=task_judge, scan_started=scan_started)
                except Exception as e:  # noqa: BLE001 - re-verification never stops task checks
                    diag.event("phase_tasks", op="reverify", err=type(e).__name__)
        return {"ok": True, "done": done}
    except Exception as e:  # noqa: BLE001 - the task watch never stops the tick
        return {"ok": False, "error": str(e)[:200]}


def _stop_merged_agents(rows, *, force_attached=False):
    """Interrupt Greenlight-launched native agents started before their PR merged."""
    import ade_basement  # noqa: PLC0415
    import cleanup  # noqa: PLC0415
    import session_reaper  # noqa: PLC0415
    return _orch_exec.stop_merged_agents(
        rows, force_attached=force_attached,
        is_local_fn=greenlight.is_local, ms_fn=cleanup._ms,
        tmux_fn=ade_basement.tmux, launched_session_re=session_reaper.LAUNCHED_SESSION_RE,
        log_fn=log,
    )


def _stop_outdated_verifiers(rows, cards):
    """End verifiers still judging a head that now conflicts: they'd hold the conflict fix until they finish."""
    import ade_basement  # noqa: PLC0415
    import session_reaper  # noqa: PLC0415
    return _orch_exec.stop_outdated_verifiers(
        rows, cards, is_local_fn=greenlight.is_local, canonical_fn=harness.canonical,
        tmux_fn=ade_basement.tmux, launched_session_re=session_reaper.LAUNCHED_SESSION_RE,
        log_fn=log,
    )


def _phase_promotions():
    """Apply answered promotion desk items, demote slipping promoted kinds, and propose weekly promotion cases."""
    import autonomy  # noqa: PLC0415
    with contextlib.redirect_stdout(sys.stderr):  # a ping's stdout line must never corrupt tick --json
        res = autonomy.run_promotions(ping=greenlight.ping, resolve=greenlight.resolve)
    return (
        [f"applied: {s}" for s in res["applied"]]
        + [f"demoted: {d['kind']} {d['repo']} ({d['outcome_good']}/{d['outcome_n']})" for d in res["demoted"]]
        + [f"proposed: {c['kind']} {c['repo']} ({c['risk']})" for c in res["proposed"]]
    )


def ours(rows):
    """The rows this host acts on: a PR another host drives in Full send waits, with no launch, push or question about it
    here, whether or not this host's copy is in Full send too."""
    import peers  # noqa: PLC0415
    open_pr = any(r.get("mr") and r["mr"].get("state") not in ("merged", "closed") for r in rows)
    boards_map = peers.boards(refresh=True) if open_pr and peers.peers() else None
    kept, held_back = [], 0
    for r in rows:
        why = fullsend.peer_hold(r, boards_map=boards_map)
        if not why:
            kept.append(r)
            continue
        held_back += 1
        if r.get("card") and fullsend.entry(r):  # only a Full send card shows the note, and clears it
            _record_wait(r, {"state": "sibling", "status": f"Waiting on another host · {why}"})
    if held_back:
        diag.event("guard", guard="concurrency", did="peer_hold", n=held_back)
    return kept


def tick(workspace=None, generation=None):
    """One orchestrator run. A micro-tick only acts on its workspace and runs cleanup if it finished."""
    global _gate_deadline
    _gate_deadline = None  # each tick gets its own TICK_GATE_BUDGET for local gates
    out: dict = {"phases": {}}
    scan_started = int(time.time())
    rows, peers = _scan_tick(out, workspace, generation)
    if "error" in out or "skipped" in out:
        return out
    adopt_failed = not out["phases"].get("adopt", {}).get("ok", True)
    cards, moved = phase_cards(rows)
    card_failures = [r for r in rows if r.get("_card_error")]
    out["phases"]["cards"] = {"ok": not card_failures, "moved": moved}
    mine = ours(rows)
    mine_ids = {r["id"] for r in mine}
    held = [r for r in rows if r["id"] not in mine_ids]
    held_ids = {r["id"] for r in held}
    whole = not workspace
    ci_peers = [p for p in peers if p.get("id") not in held_ids] if held_ids else peers
    try:  # first: an answer moves its workspace off the user before anything asks about it again
        out["phases"]["answers"] = {"ok": True, "done": asks.run_answers(mine, full=whole)}
    except Exception as e:  # noqa: BLE001 - one answer that can't be carried out never stops the tick
        out["phases"]["answers"] = {"ok": False, "error": str(e)[:200]}
    try:  # before `me` and the plan: a stalled agent's workspace is the user's this tick
        with contextlib.redirect_stdout(sys.stderr):  # a ping's "skipped: …" line never lands in tick --json's stdout
            stalled = guardrails.watchdog(mine, cards, OPTS, full=whole, skip=held_ids)
        out["phases"]["watchdog"] = {"ok": True, "done": stalled}
    except Exception as e:  # noqa: BLE001 - a watchdog failure never stops the tick
        out["phases"]["watchdog"] = {"ok": False, "error": str(e)[:200]}
    try:
        out["phases"]["fs_triage"] = {"ok": True, "triaged": fullsend_triage(mine)}
    except Exception as e:  # noqa: BLE001 - a triage failure leaves the verdict the user's, never stops the tick
        out["phases"]["fs_triage"] = {"ok": False, "error": str(e)[:200]}
    try:  # before `me`: a full-send agent stopped on a Claude Code safety prompt is refused, not asked about
        out["phases"]["safety"] = {"ok": True, "done": safety_prompts.run(mine)}
    except Exception as e:  # noqa: BLE001 - a failed refusal leaves the prompt the user's, never stops the tick
        out["phases"]["safety"] = {"ok": False, "error": str(e)[:200]}
    try:  # before `me`: one that needs you comes back with its real step, which its next scan asks about
        out["phases"]["unpark"] = {"ok": True, "done": parking.run(rows, cards, peers, scan_started * 10**9)}
    except Exception as e:  # noqa: BLE001 - a goal that can't be read or written never stops the tick
        out["phases"]["unpark"] = {"ok": False, "error": str(e)[:200]}
    try:
        out["phases"]["me"] = {"ok": True, "pinged": phase_me([r for r in mine if not r.get("_unparked")], cards)}
    except Exception as e:
        out["phases"]["me"] = {"ok": False, "error": str(e)[:200]}
    if whole:
        try:
            out["phases"]["yolo"] = {"ok": True, **yolo.tick(rows)}
        except Exception as e:  # noqa: BLE001 - follow-ups and the digest wait for the next tick
            out["phases"]["yolo"] = {"ok": False, "error": str(e)[:200]}
    out["phases"]["ci"] = phase_ci(mine, cards, full=whole, peers=ci_peers)
    acts = plan_tick(mine, cards, peers=peers)
    done = act(peers, cards, acts)
    failures = [d for d in done if d.startswith("FAILED ") or " failed on " in d]
    out["phases"]["act"] = {"ok": not failures, "done": done}
    out["phases"]["tasks"] = phase_tasks(peers, rows, workspace, skip=held, scan_started=scan_started)  # after the plan acted, before cleanup drops a merged row
    with contextlib.suppress(Exception):
        if stopped := _stop_merged_agents(rows):
            out["phases"]["stop_merged"] = {"ok": True, "stopped": stopped}
    with contextlib.suppress(Exception):
        if stopped := _stop_outdated_verifiers(mine, cards):
            out["phases"]["stop_outdated"] = {"ok": True, "stopped": stopped}
    merged_now = any(r.get("_merged_now") for r in rows)
    _wake_after_microtick(workspace, merged_now, rows, peers, acts, cards)
    code = 0
    if (not workspace or merged_now
            or (any(r["next"]["owner"] == "done" or (r.get("mr") or {}).get("state") == "merged" for r in rows)
                and not cleanup_ran_lately())):
        fresh_paths = [os.path.normpath(r["path"]) for r in rows if r.get("_merged_now") and r.get("path")]
        with _temp_env(GREENLIGHT_CLEANUP_FRESH_PATHS=json.dumps(fresh_paths) if fresh_paths else None,
                       GREENLIGHT_CLEANUP_TICK="1"):
            code, text = script("cleanup.py", "apply")
        out["phases"]["cleanup"] = {"ok": code == 0, "out": text[-1500:]}
    if merged_now:
        with contextlib.suppress(Exception):
            import peers as _peers  # noqa: PLC0415
            if poked := _peers.poke_cleanup():
                out["phases"]["peer_cleanup"] = {"ok": True, "n": len(poked)}
    if not workspace:
        try:  # after cleanup: last.json is this tick's scan, so a workspace gone from it was removed
            out["phases"]["outcomes"] = {"ok": True, "done": [f"{o['kind'] or '-'} {o['outcome']}" for o in greenlight.decisions.record_outcomes()]}
        except Exception as e:  # noqa: BLE001 - the outcome ledger never stops the tick
            out["phases"]["outcomes"] = {"ok": False, "error": str(e)[:200]}
        try:  # after outcomes: apply promotion answers, demote slipping kinds, propose weekly promotion cases
            out["phases"]["promotions"] = {"ok": True, "done": _phase_promotions()}
        except Exception as e:  # noqa: BLE001 - promotion cases never stop the tick
            out["phases"]["promotions"] = {"ok": False, "error": str(e)[:200]}
    if err := _orch_phases.summarize_tick_error(
        adopt_failed=adopt_failed, card_failures=card_failures, failures=failures,
        cleanup_code=code, me_ok=bool(out["phases"]["me"]["ok"]),
    ):
        out["error"] = err
    out["owners"] = _orch_phases.count_owners(rows)
    for k, ph in out["phases"].items():
        diag.event("phase", phase=k, ok=ph["ok"], n=len(ph.get("done") or ()) or None)
    return out


def tick_and_auth(workspace=None, generation=None):
    """tick(), then phase_auth again with the tick's own decide calls in: a quiet 30-min tick pings 30 min in, not 60."""
    out = tick(workspace, generation) if generation else tick(workspace)
    try:
        out["phases"]["auth_end"] = {"ok": True, "did": phase_auth()}
    except Exception as e:  # noqa: BLE001 - an outage ping that can't be sent never stops the tick
        out["phases"]["auth_end"] = {"ok": False, "error": str(e)[:200]}
    diag.event("phase", phase="auth_end", ok=out["phases"]["auth_end"]["ok"])
    if not workspace:
        import peers  # noqa: PLC0415
        with contextlib.suppress(Exception):  # also after a scan that failed, or with no PR open: another host's timer may be dead
            peers.boards()
    try:  # last: over what this tick asked, and a peer's timer found dead just now
        import attention  # noqa: PLC0415
        out["phases"]["attention"] = {"ok": True, "done": attention.check(worked=not workspace and "act" in out["phases"])}
    except Exception as e:  # noqa: BLE001 - an interruption that can't be sent is tried again at the next tick
        out["phases"]["attention"] = {"ok": False, "error": str(e)[:200]}
    diag.event("phase", phase="attention", ok=out["phases"]["attention"]["ok"])
    return out


def show(out):
    print(_orch_briefs.format_show(out, state_dir=greenlight.STATE, owners=greenlight.OWNERS))


def flag_value(argv, name):
    return _orch_ctx.flag_value(argv, name)


def scanned():
    """last.json for `plan`, with a note on stderr when a newer scan failed; with no scan yet, why, and exit."""
    from dash_rpc.snapshot import scan_error  # noqa: PLC0415
    try:
        res = json.loads((greenlight.STATE / "last.json").read_text())
    except (FileNotFoundError, ValueError):  # a damaged one: the next scan writes it again
        res = None
    res = res if isinstance(res, dict) and isinstance(res.get("rows"), list) else None
    err = scan_error((res or {}).get("ts"), (res or {}).get("started"))
    why = f"the last scan failed: {err['msg']}{'; ' + err['fix'] if err['fix'] else ''}" if err else ""
    if res is None:
        sys.exit(f"no scan yet: {why or 'run greenlight.py scan first'}")
    if why:
        print(why, file=sys.stderr)
    return res


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "update-base":
        with _claim_worker_lock() as lock:
            _run_base_update(json.load(lock), lock)
    elif cmd == "prebake":
        with _claim_worker_lock() as lock:
            _run_prebake(json.load(lock), lock)
    elif cmd == "plan":
        workspace = flag_value(sys.argv, "--workspace")
        if workspace == "":
            sys.exit("usage: orchestrate.py plan [--json] [--workspace <path>]")
        res = scanned()
        peers = res["rows"]
        if workspace:
            keyed(peers, migrate=False)
        rows = target_rows(peers, workspace)
        acts = plan_tick(rows, {}, judge=False, peers=peers)
        print(json.dumps(acts, indent=1) if "--json" in sys.argv else "nothing to do" if not acts else "\n".join(
            f"{a['do']:8} {a['ws']}: " + (a.get("goal") or " ".join(a.get("cmd") or []) or a.get("why") or a.get("sig") or "") for a in acts))
    elif cmd == "tick":
        global TICK_LOCK_FD
        workspace = flag_value(sys.argv, "--workspace")
        if workspace == "":
            sys.exit("usage: orchestrate.py tick [--json] [--workspace <path>]")
        greenlight.STATE.mkdir(parents=True, exist_ok=True)
        with open(greenlight.STATE / "orchestrate.lock", "w") as lk:
            if not take_tick_lock(lk, workspace):
                print("another tick is running: skipped")
                # a micro-tick asks to be retried (EX_TEMPFAIL); the scheduled tick's skip stays a success
                sys.exit(LOCK_BUSY if workspace else 0)
            TICK_LOCK_FD = lk.fileno()
            try:
                generation = flag_value(sys.argv, "--full-send-generation") if workspace else None
                out = tick_and_auth(workspace, generation) if generation else tick_and_auth(workspace)
            finally:
                TICK_LOCK_FD = None
        print(json.dumps(out, indent=1) if "--json" in sys.argv else "", end="")
        if "--json" not in sys.argv:
            show(out)
        # a micro-tick that never got to look asks to be kept; the scheduled one comes round again by itself
        sys.exit(LOCK_BUSY if workspace and out.get("limited") else 1 if out.get("error") else 0)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    diag.install("orchestrate")
    import external
    external.TTL = 0  # every live re-check before a dispatch or merge reads the process table afresh
    main()
