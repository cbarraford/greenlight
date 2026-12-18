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
  ci         ci_intel.phase(): classify red ci_green rows' failed jobs (bounded log fetches), record verified flakes;
             in the plan, ci_intel.gate() holds rows behind one grouped `@ci-outage:` ping or retries an infra failure /
             verified flake once per (sha, job) instead of dispatching an agent (never on a verified or audit stage)
  next.cmd   a `greenlight` row's `next.cmd`, run exactly (glab/gh only; a merge is skipped when the goal says hold, or
             while a campaign member it depends on hasn't merged). A stacked MR whose parent merged is retargeted here
             (auto_stack), and its cascade rebase is the next scan's `no_conflicts` agent step (stacks.py)
  backfill   an MR row with no goal gets "Merge !N: <title>" / "Review !N: <title>" (+ --gitlab-mr when Orca has no link),
             carrying "keep draft" / "hold" from the old comment
  radar      overlapping sibling workspaces (conflict_radar.py, on the scan's rows): the further-along acts first, a
             dispatch waits while a sibling it has a hunk conflict with is merging or verifying, and every brief warns
  dispatch   an `agent` row with no agent on it gets one, launched with a templated brief: the repo's own prompt for the
             step (prompts/ci|conflicts|threads.md, as the dashboard's buttons), else a /goal brief (goal, lifecycle file,
             next action, MR, the lifecycle's Rules verbatim), and always the workspace's state card. The agent is
             next.agent or config agents[0]; on a usage limit the next one takes it with the card and a handoff note.
  cleanup    `cleanup.py apply`
`tick --workspace <path>` is a micro-tick (microtick.py queues them on an agent stopping, CI finishing, an answer, a forge webhook): the same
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
import fcntl
import contextlib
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
import safety_prompts  # noqa: E402
import subscriptions  # noqa: E402
import update  # noqa: E402
import ws_state  # noqa: E402

HERE = Path(__file__).resolve().parent
OPTS = {"max_dispatch": 5, "max_forge_actions": 5, "min_confidence": 0.75, "max_concurrent_agents": None, "quota_throttle_pct": None,
        "watchdog_minutes": 90, "watchdog_action": "escalate"} | (greenlight.CONFIG.get("orchestrator") or {})
LOG = greenlight.STATE / "log.jsonl"
TICK_LOCK_FD = None  # inherited by each mutating child so a killed parent cannot release the tick lock early
FIX_KIND = {"ci_green": "ci", "no_conflicts": "conflicts", "threads": "threads", "verified": "verify"}  # step → prompts/<kind>.md
LOCK_BUSY = 75  # EX_TEMPFAIL: `tick --workspace` found another tick holding the lock; microtick.py retries it
GATE_BUDGET = 360  # seconds one workspace's local gates may take in a tick; a gate that doesn't fit is skipped and the step runs
TICK_GATE_BUDGET = 600  # seconds all of a tick's local gates may take (microtick kills a tick at 900, auto.py at 1800)
_gate_deadline = None  # this tick's: set by the first local_gate_failure
MAX_SAME_STEP = 3  # the third dispatch for one step is a fork, whatever the commit (a `verified` one that moved its loop on doesn't count)
MAX_AUTO_ATTEMPTS = 2  # Full send: one initial attempt and one changed approach on unchanged evidence
FORK = ["dispatch again", "hand it to the next agent", "ask the user"]
BRIEF = """/goal {goal}

Workspace {name} ({project}). Follow the lifecycle in {lifecycle} end to end: carry the goal through every agent step in it{custom_hint}.
Next step: {step}: {action}
MR: {url}{extra}

Rules for this task:
{rules}{repo_rules}"""


FULL_SEND_RULE = ("- Full send is on: Greenlight's model answers routine questions and dispatches the next lifecycle step. Don't ask about a step "
                  "the lifecycle already defines (starting a verifier, running the next review round within the lifecycle's limits, "
                  "pushing a commit the gates pass, adding the step's label when its condition holds): finish the step and end your turn. "
                  "Ask only for a product, scope or goal decision, or what the lifecycle says to ask me;")

LOST_STEP_QUESTION = (" Full send is on: if it only asks whether or how to run a step the lifecycle already defines (starting a verifier, the next "
                      "review round within the lifecycle's limits, a push the gates pass, the step's label), don't ask it again: do only "
                      "your own brief's part and end your turn; Greenlight dispatches the next step. Still ask it when the lifecycle says "
                      "to ask me (a review round past its limit) or it's a product, scope or goal decision.")


def _brief_rules(doc, full_send=False):
    """Build default brief rules from the repo's actual lifecycle stages instead of assuming every repo has the same cycle.
    full_send: a Full send member's brief also says not to ask about steps Greenlight runs itself (issue 667)."""
    keys = {s["key"] for s in doc.get("stages") or []}
    lines = []
    if not keys or "threads" in keys:
        lines += ["- verify each review claim with a refuting subagent before acting on it;",
                  "- fix it with a test, or reply inline with evidence, then batch all replies and resolutions in one `audit.py gate post <file> --kind reply --execute` call (always leave a comment);"]
    if not keys or "ci_green" in keys:
        lines.append("- iterate with targeted tests, then run final lint/codegen/test suites concurrently before pushing to get CI green;")
    if not keys or "ready" in keys:
        lines.append("- keep drafts as drafts;")
    lines += ["- if only I can answer something and you can't go on without it, ask me with the AskUserQuestion tool (agy: ask_question; 2-4 options, your recommendation first) and act on my answer; only an agent with neither tool asks in plain text, ending its last message on the question; don't guess;",
              *([FULL_SEND_RULE] if full_send else []),
              "- review your own full `git diff` locally for regressions, dropped guards, or edge cases before running `audit.py gate push --execute`;",
              "- stay ephemeral: once your verified batch is pushed and replies are posted, stop and exit cleanly — never sit in `sleep`/`watch`/`poll` loops waiting for CI or review bots (Greenlight dispatches a fresh worker when new events arrive)."]
    return "\n".join(lines)


def _lifecycle_ref(doc):
    """The lifecycle file a brief names. The parts of your copy that follow its base (greenlight._follow_base) are older text
    in your file, so the brief points at the base for those."""
    ref = doc.get("file") or "(no MR: free-form goal)"
    if parts := doc.get("follows_base"):
        names = [{"stages": "steps", "local_checks": "local checks"}.get(k, k) for k in parts]
        names = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
        ref += f" (take its {names} from {doc['base']['file']} instead: my copy follows that base there)"
    return ref


def _custom_hint(doc):
    custom = [s["key"] for s in doc.get("stages") or []
              if s["key"] not in greenlight.BUILTIN and s.get("done") != "signoff" and (s.get("owner") or "agent") == "agent"]
    if not custom:
        return ""
    return ", including " + ", ".join(f"`{k}`" for k in custom)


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
    else:
        err = None
    p = round(1 / len(options), 3)
    return {"choice": options[-1], "index": len(options) - 1, "probs": {o: p for o in options}, "confidence": p,
            "provider": err or "local"}


KNOWN_STEPS = frozenset(greenlight.BUILTIN) | {"plan", "parked", "done", "automation", "goal", "freeform", "review", "error"}


AGENT_TOKENS = frozenset({"claude", "codex", "opencode", "pi", "gemini", "agy"})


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
    LOG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(LOG.parent, 0o700)
    fd = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as fh:
        fh.write(json.dumps({"ts": int(time.time())} | entry) + "\n")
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


_MERGE_VAL_FLAGS = frozenset({
    "-R", "--repo", "--match-head-commit", "--sha", "-t", "--subject", "-b", "--body",
    "-F", "--body-file", "--author-email", "-m", "--message", "--squash-message",
})


def _merge_ref(ref, cmd):
    """Ensure a logged merge command carries an MR/PR ref even when the scan row omitted mr.ref."""
    if ref:
        return ref
    args = [str(x) for x in (cmd or ())]
    if len(args) >= 6 and args[2] == "checked-merge" and args[3] in ("github", "gitlab"):
        num = args[5].lstrip("#!")
        if num.isdigit():
            return greenlight.ref(args[3], num)
    if len(args) >= 4 and args[:3] in (["gh", "pr", "merge"], ["glab", "mr", "merge"]):
        sigil = "#" if args[0] == "gh" else "!"
        i = 3
        while i < len(args):
            tok = args[i]
            if tok in _MERGE_VAL_FLAGS:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            num = tok.lstrip("#!")
            return (sigil + num) if num.isdigit() else ref
    return ref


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
    for branch in {r["branch"], greenlight.lookup_branch(r)[0]}:  # never the default branch: a fork's open main isn't ours
        if r["forge"] == "github":
            hits = greenlight.gh("pr", "list", "-R", r["project"], "--head", branch, "--state", "open", "--json", "number")
        else:
            query = urllib.parse.urlencode({"source_branch": branch, "state": "opened", "per_page": 1})
            hits = greenlight.gl(f"projects/{greenlight.pid(r['project'])}/merge_requests?{query}")
        if hits:
            return True
    return False


def _terminals_for(r):
    """Fetch terminals for workspace r, avoiding fleet-wide repo discovery on the native backend."""
    if greenlight.ade.is_native() and r.get("path"):
        import ade_basement
        return ade_basement.terminals(worktree=r["path"])
    return greenlight.orca("terminal", "list", "--limit", "10000")["terminals"]


def _active_agents(live):
    return [a for a in live.get("agents") or [] if a.get("state") in ("working", "waiting")]


def _same_push_reply(scanned, agent, seen):
    """Only the same idle Codex turn may yield to its publish worker."""
    return (agent.get("state") in ("waiting", "done") and agent.get("agentType") == "codex"
            and agent.get("createdAt") and agent["createdAt"] == scanned.get("created")
            and not agent.get("asking") and not agent.get("external")
            and seen.get("state") == "waiting_for_user" and seen.get("idle_prompt")
            and not seen.get("ask") and seen.get("reply") == scanned["said"])


def active_agent_blocks(live, r, rate_limit_handoff=False):
    active = _active_agents(live)
    scanned = r.get("agent") or {}
    if not rate_limit_handoff and scanned.get("state") != "done":
        return bool(active)
    publishing = r.get("_publish_reply") and not rate_limit_handoff
    if publishing:  # the shortcut hint can make native inventory call the waiting pane done
        matches = [a for a in live.get("agents") or [] if a.get("paneKey") == scanned.get("pane_key")]
        if len(matches) != 1:
            return True  # a fresh scan can reconsider a closed or replaced pane
        if matches[0] not in active:
            active.append(matches[0])
    if not active:
        return False
    try:
        terminals = _terminals_for(r)
    except Exception:
        return True
    for a in active:
        pane = a.get("paneKey")
        if not pane or a.get("shells"):  # its background shells run on: an idle-looking screen can't clear it
            return True
        probe = r | {"agent": {"state": a["state"], "type": a.get("agentType") or a.get("type"), "pane_key": pane}}
        try:
            seen = greenlight.screen(probe, {r["id"]: terminals})
        except Exception:
            return True
        if not seen or seen.get("prob", 0) < greenlight.SURE:
            return True
        if publishing and pane == scanned.get("pane_key"):
            if not _same_push_reply(scanned, a, seen):
                return True
            continue
        expected = "rate_limited" if rate_limit_handoff and pane == scanned.get("pane_key") else "finished"
        if seen.get("state") == expected and (expected == "rate_limited" or seen.get("idle_prompt")):
            continue
        if pane != scanned.get("pane_key") and seen.get("state") == "rate_limited":
            continue  # an older exhausted pane is not another live worker
        return True
    return False


def merge_agent_blocks(live, r, *, allow_verified_ready=False):
    active = _active_agents(live)
    if not active:
        return False
    if any(a.get("state") == "waiting" for a in active):
        return True  # a stale user prompt is never sufficient evidence to merge
    if any(a.get("shells") for a in active):
        return True  # its background shells run on (ade_basement's process check): an idle-looking screen can't clear it
    pane = (r.get("agent") or {}).get("pane_key")
    if not pane or any(a.get("paneKey") != pane for a in active):
        return True
    try:
        terminals = _terminals_for(r)
        seen = greenlight.screen(r, {r["id"]: terminals})
    except Exception:
        return True
    if not seen:
        return True
    if allow_verified_ready and greenlight._pass_verdict_in_session(r):
        return bool(seen.get("prob", 0) >= greenlight.SURE and seen.get("state") in ("waiting_for_user", "unsent_draft"))
    return not (seen.get("prob", 0) >= greenlight.SURE and seen.get("state") == "finished" and seen.get("idle_prompt"))


def sig(r):
    """The situation a dispatch is for: the step at a commit (a free-form goal: the goal itself)."""
    nxt = r["next"]
    if nxt["step"] == "freeform":
        return f"freeform:{ws_state.digest(r.get('goal') or '')}"
    step = nxt["step"]
    if step == "verified" and ((r.get("mr") or {}).get("verify") or {}).get("phase") == "fix":
        step = "verified-fix"  # the builder fixing a verdict at this commit is a new situation, not a repeat of the verifier that gave it
    return f"{step}@{(r.get('mr') or {}).get('sha') or head(r)}"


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


def fork_superseded(r, f, records, *, allow_conflict_reset=True):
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
        if f.get("ping_key") in greenlight.pinged():
            reason = "the conflict target changed" if f.get("conflict_target") else "the CI run it asked about was re-run and failed again: a new situation"
            greenlight.resolve(f["ping_key"], reason)
        if _human_verdict(f, ws_state.decision_records()):
            return False
        return set_fork(r["card"], s, None, ws_state.fork_token(card))
    except Exception:  # noqa: BLE001 - the outbox or the card couldn't be written: the verdict stays, so the next tick retries
        return False


def keyed(rows, migrate=True):
    return ws_state.keyed(rows, migrate=migrate)


def fork(r, card):
    """Why this dispatch needs judgment, or None when it's mechanical."""
    s, step = sig(r), r["next"]["step"]
    ci = ci_mark(r).get("ci")
    # a CI fix that re-ran its jobs keeps the head: a re-run that failed again is new, not a repeat (MAX_SAME_STEP still bounds it)
    same = [d for d in card["dispatches"] if d.get("sig") == s and not (ci and d.get("ci") and d["ci"] != ci)
            and not ws_state.died_on_quota(d, r, card["dispatches"])]  # a run that ran out of quota proved nothing about the situation
    nxt_agent = r["next"].get("agent")
    if same and "out of tokens" in r["next"]["action"] and nxt_agent and nxt_agent not in {d["agent"] for d in same}:
        return None  # the agent we sent hit its limit mid-task: the next one takes it (SKILL.md), no judgment needed
    if same:
        return f"a {same[0]['agent']} dispatch for this same situation ({s}) didn't move it"
    if sum(d.get("step") == step and not ws_state.moved_on(d, r, card["dispatches"]) and not ws_state.died_on_quota(d, r, card["dispatches"])
           for d in card["dispatches"]) >= MAX_SAME_STEP - 1:
        return f"{MAX_SAME_STEP - 1} dispatches for step {step} haven't passed it"
    return None


def _pin_push(r, text):
    generation = r.get("_fs_generation") or fullsend.generation(r)
    if not generation:
        return text
    return text.replace("gate push --execute", "gate push --execute --full-send-generation " + shlex.quote(generation))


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
            f"Follow {_lifecycle_ref(doc)} and the repository rules.\n{doc.get('rules') or ''}\n"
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
    greenlight.mark_handed(r.get("id"))  # a session started from now on that ends a turn without asking it answered it
    return ("\n\nThe last agent here stopped to ask the user this, and its session ended before an answer reached it:\n"
            f"> {q}\nIf the user's answer isn't in this brief, ask it again with the AskUserQuestion tool (agy: ask_question; in plain text, ending your last message on the question, if you have neither) and act on the answer; don't guess."
            + (LOST_STEP_QUESTION if member else ""))


def brief(r, card, handoff=""):
    """The templated dispatch prompt."""
    if head := r.get("_publish_rebase") or r.get("_publish_head"):
        flags = " --force-with-lease --recorded-rebase" if r.get("_publish_rebase") else ""
        flags += " --full-send-generation " + shlex.quote(fullsend.generation(r))
        return (f"/goal Full send authorizes publishing only {head} without asking for push approval. "
                f"Confirm a clean checkout, unchanged PR head {r['mr']['sha']} and no hold. Never amend or rebase. "
                "Run all repository checks and required independent reviews. Verify findings and fix confirmed "
                "in-scope defects with regression tests. After any repair, repeat checks and reviews, commit normally "
                "and stop for a fresh audited push turn on the new head. Stop on other changes or unresolved failures. "
                "For the unchanged clean head, refresh the workspace scan. "
                f"Use only `python3 {shlex.quote(str(greenlight.HERE / 'audit.py'))} gate push --execute{flags}`. "
                "Report any refusal and stop. Do not merge." + _lost_question(r))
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
        if (v := mr.get("verify") or {}).get("phase") == "fix":  # the verified step's defects, back to the builder: fix and push, don't record a verdict
            raw_g = v.get("grade")
            g = raw_g if isinstance(raw_g, dict) else {}
            if isinstance(g.get("average"), (int, float)):
                extra += f"\nVerification grade: {g['average']:.2f}/5 ({g.get('reason') or 'below bar'})"
            for fg in (g.get("failed_gates") or [])[:10]:
                extra += f"\nFailed hard gate: {fg}"
            for bf in (g.get("below_floor") or [])[:5]:
                if isinstance(bf, dict) and bf.get("dim"):
                    note = ((v.get("scores") or {}).get(bf["dim"]) or {}).get("note") or ""
                    extra += f"\nRubric dimension below floor: {bf['dim']}={bf.get('score')}/5" + (f" ({note})" if note else "")
            extra += "".join(f"\nVerification defect: {d}" for d in (v.get("defects") or [])[:10])
            extra += "".join(f"\nCould not prove: {u}" for u in (v.get("unproven") or [])[:10])
            extra += f"\nVerification evidence: {v['evidence']}" if v.get("evidence") else ""
            if v.get("push"):
                import prompt_store  # noqa: PLC0415
                extra += (f"\nPush those commits as they are; change no code.{prompt_store.PUSH_RULE} The gate refuses untracked files: "
                          "move scratch files out of the worktree; if one looks like part of the change, leave it, stop and report it. "
                          "Then stop: a fresh verifier checks the new head. Don't record a verdict yourself.")
            else:
                extra += "\nPush a fix as a new commit; a fresh verifier checks it. Don't record a verdict yourself."
        body = BRIEF.format(goal=r.get("goal") or mr.get("title") or nxt["action"], name=r["name"], project=r.get("project"),
                            lifecycle=_lifecycle_ref(doc), custom_hint=_custom_hint(doc),
                            step=nxt["step"], action=nxt["action"], url=mr.get("web_url") or "(none yet)",
                            extra=_pin_push(r, extra), rules=_pin_push(r, _brief_rules(doc, fullsend.is_member(r))), repo_rules=f"\n\nThe repo's standing rules:\n{doc['rules']}" if doc["rules"] else "")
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
                 f"the workspace instead of sending another agent: `python3 {shlex.quote(str(Path(greenlight.__file__).resolve()))} "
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
    cmd = shlex.join(["python3", str(Path(lifestage.__file__).resolve()), "reviewed", r["project"], str(iid), sha, target])
    return (f"\nReview scope (it wins over the step's \"whole diff\" for a later round): `git fetch origin {target} && git merge-base "
            f"origin/{target} {sha}` (it prints the base they read: keep it; if it prints nothing, stop and don't review), then give the "
            f"reviewers the step calls for {scope}, with that base in place of `<base>`, and the goal. "
            f"When you're done (fixes pushed, the PR lists what each reviewer found), record the head they read, not the one you "
            f"pushed, and that base, never one taken again now: `{cmd} <base>`.")


NO_PUSH_LINES = (("Don't push, post, resolve or retry anything until I say so.",
                  "The note above says what you may push, post or resolve; nothing else until I say so."),
                 ("When I say so: run", "Skip any step below the note above rules out (it wins over this paragraph): run"))


def _repeat_conflict_prompt(r, text):
    generation = r.get("_fs_generation") or fullsend.generation(r)
    target = r["mr"]["target_branch"]
    command = (f"python3 {shlex.quote(str(greenlight.HERE / 'fullsend.py'))} integrate "
               f"--full-send-generation {shlex.quote(generation)} --head {shlex.quote(r['mr']['sha'])}")
    text = text.replace("OK to git push --force-with-lease", "Use the audited push gate")
    text = text.replace(f"Rebase onto origin/{target}. Merge instead if this repo's rules say so.", f"Run `{command}`.")
    text = text.replace("gate push --execute --force-with-lease", "gate push --execute")
    return (text + f"\nConflicts recurred. For the integration step use only `{command}` once after fetching. "
            "It merges the target when allowed, otherwise uses the managed rebase or stops. Respect stricter repository rules. "
            "On a merge conflict preserve both histories, resolve and commit the merge normally. Push it without force flags. "
            "Only for a managed rebase use fullsend.py rebase --continue, then add --force-with-lease --recorded-rebase "
            "to the push gate. Stop on a policy, audit or lease failure. Never discard local work or skip commits.")


def _fix_prompt(r, m):
    """A fix move's prompt for an unattended dispatch: the Auto-run gate the user picked for it (even "Stop before push"),
    else Auto-run's push gate, unless the goal says hold. The bundled prompt's own "don't push until I say so" lines
    defer to a push gate: left in, they kept fixes local, and the verifier after them found the PR head behind.
    A saved prompt gets the same Full send gate as the bundled one. Never edit the saved file."""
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
    gates = prompt_store.FULL_SEND_AUTO if member else prompt_store._effective_autorun().get(m.get("repo"), {})
    g = gates.get(m["kind"])
    g = g if isinstance(g, int) and 0 <= g < len(prompt_store.AUTO[m["kind"]][1]) else 1
    text = m.get("auto") or prompt_store.auto_prompt(m["kind"], g, m["prompt"])
    for old, new in NO_PUSH_LINES if g else ():
        text = text.replace(old, new)
    if member and not r.get("next", {}).get("cascade"):
        if m["kind"] == "conflicts" and r.get("card") and fullsend.conflict_history(r, ws_state.load(r["card"]))["attempts"]:
            return _pin_push(r, _repeat_conflict_prompt(r, text))
        text += ("\nFull send authorizes audited pushes to this PR without asking for push approval. "
                 f"If rebasing, use the installed `python3 {shlex.quote(str(greenlight.HERE / 'fullsend.py'))} rebase` "
                 "and the same command with --continue after resolving each conflict. Never skip commits. "
                 "Use --force-with-lease --recorded-rebase together only after a rebase recorded by Greenlight or Git. "
                 "For a normal push omit both. Stop if the audit or lease check fails.")
        text = re.sub(r"gate push --execute --force-with-lease(?! --recorded-rebase)", r"\g<0> --recorded-rebase", text)
    return _pin_push(r, text) if member else text


def _tryout_prebake_context(r):
    """Pre-baked deterministic tryout evidence attached to a fresh verifier's brief."""
    pre = r.get("_tryout_prebake")
    if not isinstance(pre, dict):
        return ""
    sha = str(pre.get("sha") or (r.get("mr") or {}).get("sha") or "")[:12]
    lines = [f"Pre-baked try-out evidence (already executed for {sha or 'HEAD'}):"]
    if pre.get("bundle_path"):
        lines.append(f"- Bundle: {pre['bundle_path']}")
    lines.append(f"- Tier: {pre.get('tier') or 'auto'}, runner: {pre.get('runner') or 'local'}")
    gates = [g for g in (pre.get("gates") or ()) if isinstance(g, dict)]
    if gates:
        tags = []
        for g in gates:
            how = "reused CI" if g.get("reused_ci") else ("cached" if g.get("cached") else f"{g.get('secs', 0)}s")
            tags.append(f"{g.get('name')} ({'pass' if g.get('ok') else 'FAIL'}, {how})")
        lines.append(f"- Hard gates: {', '.join(tags)}")
    shots = [str(s) for s in (pre.get("screenshots") or ()) if s]
    if shots:
        lines.append(f"- Screenshots: {', '.join(shots[:10])}")
    unp = [str(u) for u in (pre.get("unproven") or ()) if u]
    if unp:
        lines.append(f"- Unproven gaps: {'; '.join(unp[:6])}")
    bp = pre.get("bundle_path") or "<bundle.json>"
    lines.append(
        f"Skip re-running hard gates that already passed above; jump straight to driving the real user surface, "
        f"inspecting screenshots/edges, and recording the graded verdict with `--grade-file {bp}`."
    )
    return "\n".join(lines)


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
    picked = prompt_store._effective_autorun().get((r.get("project") or "").rsplit("/", 1)[-1], {})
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
    """A fresh verifier's next, for the builder's turn it turned into: without the agent the scan picked to verify (an
    agent other than the builder's), so the builder's work doesn't go to the verifier's pick."""
    return {k: v for k, v in (r.get("next") or {}).items() if k != "agent"}


def as_push_turn(r, n):
    """The row as the builder's turn to push its n committed commits: no verifier runs on a stale PR head."""
    mr = r.get("mr") or {}
    v = {"phase": "fix", "push": n}
    nxt = {**builder_next(r), "action": f"Push {n} local commit{'s' * (n != 1)} via the gate (no verifier ran): "
                                              f"the PR head {(mr.get('sha') or '')[:12]} doesn't have {'them' if n != 1 else 'it'}"}
    return {**r, "mr": {**mr, "verify": v}, "next": nxt}


def as_builder_fix(r, res):
    """The row as the builder's turn: a failed local gate is a verification defect, found at zero model cost."""
    import local_gates  # noqa: PLC0415
    mr = r.get("mr") or {}
    v = {"phase": "fix", "defects": [local_gates.failure_text(res)],
         "evidence": "deterministic local gate before the fresh verifier; no verifier ran"}
    nxt = {**builder_next(r), "action": f"Fix the failing local gate `{res['failed']['name']}` (no verifier ran)"}
    return {**r, "mr": {**mr, "verify": v}, "next": nxt}


def _repo_supports_tryout(path, gates):
    """True when the worktree declares `.greenlight-tryout.json` or a `Makefile` with every required tryout target."""
    import verify_grade  # noqa: PLC0415
    return verify_grade.repo_runs_gates(path, gates)


def as_tryout_builder_fix(r, bundle):
    """Convert a failed deterministic tryout pre-bake into a builder-fix turn at zero verifier LLM cost."""
    mr = r.get("mr") or {}
    failed = [g for g in (bundle.get("gates") or ())
              if isinstance(g, dict) and not g.get("ok") and not g.get("budget_clipped") and not g.get("timed_out") and g.get("rc") != 124]
    names = [str(g.get("name") or "gate") for g in failed] or ["tryout"]
    defects = [f"hard gate `{g.get('name')}` failed: {g.get('detail') or 'failed'}" for g in failed] or list(bundle.get("defects") or ())
    v = {
        "phase": "fix",
        "defects": defects[:10],
        "grade": {"failed_gates": names, "reason": f"hard gate failed: {', '.join(names[:4])}"},
        "evidence": str(bundle.get("bundle_path") or "deterministic tryout pre-bake before the fresh verifier; no verifier ran"),
    }
    nxt = {**builder_next(r), "action": f"Fix failing tryout gate `{names[0]}` (no verifier ran)"}
    return {**r, "mr": {**mr, "verify": v}, "next": nxt}, names


def prebake_tryout(r):
    """Run/reuse deterministic `tryout.py` evidence before launching a fresh LLM verifier (respecting tick budget)."""
    global _gate_deadline
    if OPTS.get("tryout_prebake") is False:
        return None
    path, mr = r.get("path"), r.get("mr") or {}
    sha = mr.get("sha") or ""
    if not path or not os.path.isdir(path):
        return None
    try:
        import local_gates  # noqa: PLC0415
        import tryout  # noqa: PLC0415
        if sha and local_gates.head_sha(path) != sha:
            return None
        if local_gates.dirty(path) is not False:
            return None
        _gate_deadline = _gate_deadline or time.monotonic() + TICK_GATE_BUDGET
        budget = max(0.0, min(GATE_BUDGET, _gate_deadline - time.monotonic()))
        if budget < 30:
            return None
        target = mr.get("target_branch") or ""
        base = local_gates.base_ref(path, target) or (f"origin/{target}" if target else "origin/main")
        plan = tryout.make_plan(path, base=base)
        if not _repo_supports_tryout(path, plan.get("required_gates") or []):
            return None
        pure_docs = bool(plan.get("pure_docs")) and plan.get("tier") == "docs" and not (plan.get("scenarios") or ())
        want_shots = bool(plan.get("ux_required")) and bool(tryout.configured_hosts(tryout.load_config(path))) and not pure_docs
        bundle = tryout.run_tryout(
            cwd=path, base=base, reuse_ci=True, want_screenshots=want_shots,
            fail_fast=True, goal=r.get("goal") or mr.get("title") or "", budget_secs=budget,
        )
        return {"bundle": bundle, "plan": plan, "pure_docs": pure_docs}
    except Exception:  # noqa: BLE001 - pre-bake is best-effort; verifier still runs if it errors
        return None


def _try_docs_fasttrack(r, name, key, ref, bundle):
    """Auto-verify a pure docs-tier diff when hard gates are green, skipping a full LLM verifier session."""
    mr = r.get("mr") or {}
    sha, iid, proj = mr.get("sha") or "", mr.get("iid"), r.get("project")
    gates = [g for g in (bundle.get("gates") or ()) if isinstance(g, dict)]
    if not (proj and iid and sha and gates and all(g.get("ok") for g in gates)
            and bundle.get("ok") and not bundle.get("defects") and not bundle.get("unproven")
            and not (bundle.get("required_scenarios") or bundle.get("scenarios"))
            and bundle.get("revision_verified", True) is True):
        return None
    import verify_grade  # noqa: PLC0415 - a gate it needed that didn't run: a fresh verifier's, never an uncertain receipt
    if verify_grade.evaluate_grade(gates=gates, tier="docs", required_gates=bundle.get("required_gates"),
                                   docs_fasttrack=True)["verdict"] != "pass":
        return None
    rec = greenlight.verify_record(
        proj, iid, "auto", sha=sha,
        summary="docs-only fast-track: all hard gates green",
        gates=bundle.get("gates"), tier="docs", runner=bundle.get("runner") or "local",
        telemetry=bundle.get("telemetry"), provider="docs-fasttrack",
        workspace=r.get("path") or "", required_gates=bundle.get("required_gates"), docs_fasttrack=True,
    )
    if not rec or rec.get("verdict") != "pass":
        return None
    log({"ws": name, "mr": ref, "did": "auto-verified (docs fast-track)", "ok": True, "step": "verified"}, row=r)
    ws_state.record_activity(key, "Auto-verified pure docs diff via tryout fast-track", kind="verify",
                             step="verified", sha=sha, target=mr.get("target_branch") or "", ok=True)
    greenlight.note(name, f"{ref} verified: docs-only fast-track pass (orchestrator)")
    return [f"auto-verified {name} (docs fast-track): pass"]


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
    """A fresh verifier's turn: the `verified` step, not the builder fixing a verdict."""
    return (r.get("next") or {}).get("step") == "verified" and ((r.get("mr") or {}).get("verify") or {}).get("phase") != "fix"


def as_fresh_verifier(r):
    """The row as a fresh verifier's turn, as a Verify you ask for runs: on the `verified` step, over a failed verdict too."""
    mr = r.get("mr") or {}
    return {**r, "next": {**(r.get("next") or {}), "step": "verified"}, "mr": {**mr, "verify": {**(mr.get("verify") or {}), "phase": "verify"}}}


def dispatch_role(r):
    """A dispatch's role on the card: "verify" (a fresh verifier), "push" (pushing the builder's commits, as_push_turn: no
    build of its own) or "build"; last_builder counts only "build"."""
    return "verify" if fresh_verifier(r) else "push" if ((r.get("mr") or {}).get("verify") or {}).get("push") else "build"


STARTED_RE = re.compile(r"Started .+ \((\S+) via \S+\)(?: · \S+)?$")  # ws_state.record_attempt's activity line
STARTED_KIND_RE = re.compile(r"Started (\S+) \(")  # its kind (or step)


def _verifier_entry(e):
    """A fresh verifier's dispatch or launch: its stamped role, else (an entry from before roles) one at the `verified` step
    that isn't a builder fixing a verdict (sig verified-fix@…)."""
    if e.get("role"):
        return e["role"] == "verify"
    launched = m[1] if (m := STARTED_KIND_RE.match(str(e.get("summary") or ""))) else e.get("kind")  # a launch's kind
    if launched == "verify" or launched in ws_state.BUILD_KINDS:  # launched before roles, at any step: a Verify, or a fix
        return launched == "verify"                                # that pushes code (a build)
    return e.get("step") == "verified" and not str(e.get("sig") or "").startswith("verified-fix")


def _build_entry(e):
    """A dispatch or launch that built the MR: role "build", else (no role) one that isn't a fresh verifier's."""
    return e["role"] == "build" if e.get("role") else not _verifier_entry(e)


def as_listed(agent, agents):
    """agent spelled as `agents` spells it: a config alias (antigravity) and its harness name (agy) are one agent, whichever
    the card or the config uses. Else its harness name."""
    if agent in agents:
        return agent
    c = harness.canonical(agent)
    return next((a for a in agents if harness.canonical(a) == c), c)


TRAILER_VENDORS = {"openai": ("codex",), "chatgpt": ("codex",), "gpt": ("codex",), "gemini": ("gemini", "agy")}  # a trailer's
# first word that isn't a harness name (claude, codex, agy) or its alias (antigravity)
_COMMIT_TRAILERS: dict[tuple[str, str], tuple[int, list[str]]] = {}  # (path, head sha): its newest own commit's (time, names)


def _head_commit(r):
    """(commit time, Co-Authored-By names) of the PR head's newest own commit (first parent, no merges: main merged in isn't
    its work), read from the workspace's checkout; None when git can't tell (no checkout, sha not fetched: not cached)."""
    path, sha = r.get("path"), str((r.get("mr") or {}).get("sha") or "")
    if not path or not re.fullmatch(r"[0-9a-f]{7,40}", sha) or not os.path.isdir(path):
        return None
    if (path, sha) not in _COMMIT_TRAILERS:
        try:
            out = greenlight.run(["git", "-C", path, "log", "-1", "--no-merges", "--first-parent",
                                  "--format=%ct%x1f%(trailers:key=Co-authored-by,valueonly,separator=%x1f)", sha, "--"], timeout=10)
        except (RuntimeError, OSError):
            return None
        ts, *names = (str(out or "").strip() or "0").split("\x1f")
        if len(_COMMIT_TRAILERS) > 256:
            _COMMIT_TRAILERS.clear()
        _COMMIT_TRAILERS[(path, sha)] = (int(ts) if ts.isdigit() else 0, [n.strip() for n in names if n.strip()])
    return _COMMIT_TRAILERS[(path, sha)]


def commit_builder(r, agents):
    """(agent, commit time) for the agent the PR head's newest own commit names as its co-author (Co-Authored-By: Claude …),
    as `agents` spells it, a configured agent first (a Gemini trailer is config's agy, not the gemini harness); else
    (None, 0). The code's own evidence of who built it, which a launch that pushed nothing or a push from a session the
    card never recorded can't hide."""
    ts, names = _head_commit(r) or (0, [])
    configured = {harness.canonical(a) for a in greenlight.CONFIG.get("agents") or []}
    for name in names:
        word = (re.match(r"[A-Za-z]+", name) or [""])[0].lower()
        listed = [as_listed(h, agents) for h in TRAILER_VENDORS.get(harness.canonical(word), (harness.canonical(word),))]
        listed = sorted((a for a in listed if a in agents), key=lambda a: harness.canonical(a) not in configured)
        if listed:
            return listed[0], ts
    return None, 0


def _newest_build(entries, agents, launches=False):
    """The newest entry (a list runs newest first) that built the MR, or a launch by an unnamed agent, which stops the
    search (who built it isn't known): (entry, agent), agent "agent" for such a stop; (None, None) for none."""
    for e in entries:
        m = STARTED_RE.match(str(e.get("summary") or "")) if launches and e.get("kind") == "attempt" else None
        agent = e.get("agent") or (m[1] if m else None)  # an older launch line names its agent only in its summary
        agent = as_listed(agent, agents)  # one recorded by its config alias, or the config by it (antigravity: agy)
        if agent == "agent" and (not launches or m):
            return e, agent
        if (not launches or m or e.get("kind") in ("dispatch", "rereview")) and agent in agents and _build_entry(e):
            return e, agent
    return None, None


def last_builder(r, card, agents):
    """The agent that last built this MR: the newest dispatch or activity line (each lists newest first; a step change
    clears the dispatches, not the activity, where a fix run beside Verify leaves its only line) that wasn't a fresh
    verifier's or a push: a builder fixing a verdict or a failed gate, a dashboard launch, a re-review fix. Else the
    row's own agent (also when a launch by an unnamed agent is newest); None when unknown. A head commit made after that
    build names its own builder in a Co-Authored-By trailer (commit_builder): it wins, so a newest launch that pushed
    nothing, or code pushed from a session the card never recorded, doesn't hide who built it; a build still running
    (or recorded over a stale scan) has no newer commit and keeps it."""
    d, da = _newest_build(card.get("dispatches") or [], agents)
    e, ea = _newest_build(card.get("activity") or [], agents, launches=True)
    newest, hit = (e, ea) if e and (not d or int(e.get("ts") or 0) > int(d.get("ts") or 0)) else (d, da)
    committer, committed = commit_builder(r, agents)
    if committer and committed > int((newest or {}).get("ts") or 0):
        return committer
    if hit and hit != "agent":
        return hit
    own = as_listed((r.get("agent") or {}).get("type"), agents)  # also after a launch by an unnamed agent, as before
    return own if own in agents else None


def builder_last(r, card, agents):
    """agents in order, with the last builder moved to the end on a fresh verifier's turn: it never grades its own work
    while another agent can, and only when none is left. Any other step, or an unknown builder: as given."""
    b = harness.canonical(last_builder(r, card, agents)) if fresh_verifier(r) else None
    return sorted(agents, key=lambda a: b is not None and harness.canonical(a) == b)  # stable; antigravity is agy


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


def _rate_limit_handoff(r):
    """The scan's out-of-tokens handoff target (next.agent), or None when this row isn't a token handoff."""
    nxt = r.get("next") or {}
    return nxt.get("agent") if nxt.get("agent") and "out of tokens" in (nxt.get("action") or "") else None


def _fullsend_route_seq(r, seq, first):
    """Apply Full send's model preference on non-verifier steps: explicit `first` (FORK[1]) wins as-is;
    an out-of-tokens handoff keeps its named agent first (upgrading it to Full send's model when they share
    a harness, else keeping Full send's model next as fallback); otherwise Full send's model leads."""
    if first:
        return seq
    fs_pair = fullsend.route()[:2]
    handoff = _rate_limit_handoff(r)
    if not handoff:
        return [fs_pair, *seq]
    handoff_c, fs_c = harness.canonical(handoff), harness.canonical(fs_pair[0])
    if handoff_c == fs_c:
        return [fs_pair, *(fs_pair if harness.canonical(p[0]) == fs_c and p[1] is None else p for p in seq)]
    head = [p for p in seq if harness.canonical(p[0]) == handoff_c]
    return [*head, fs_pair, *(p for p in seq if p not in head)]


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
    if fresh_verify:
        seq = fullsend.verifier_candidates(r, seq)
    elif fullsend.is_member(r):  # full send: its model runs the agents, ahead of routing and prompt picks;
        seq = _fullsend_route_seq(r, seq, first)  # never the fresh verifier (no self-grading) or a token handoff
    tired = {harness.canonical(a) for a in exhausted}  # the row's agy is config's antigravity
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


_BUSY_LAUNCH_RE = re.compile(r"already working|no second agent beside it", re.I)


def _launch_rejected(err):
    """Positive evidence of a refused launch. A timeout, EOF or transport error may have started an agent."""
    if err.startswith(("rejected: could not prepare the brief (", "rejected: could not recheck workspace before quota fallback:")):
        return True  # these timeouts happened before calling the launch adapter
    failure = err.removeprefix("orca agent launch: ")
    if _BUSY_LAUNCH_RE.search(failure):
        return True  # pre-spawn busy-worktree refusal; path may contain "timeout" or "eof"
    if re.search(r"timed? ?out|timeout|\bEOF\b|connection (?:reset|lost)", failure, re.I):
        return False
    return bool(harness.fallback_reason(failure) or re.search(
        r"rejected|invalid agent|unknown agent|not configured|unsupported agent|no such agent|worktree not found|permission denied",
        failure, re.I))


def _peer_left(peer_card, peer, s, pushes):
    """A linked workspace holds your "leave it" on situation s, or, for a turn that pushes, on its own step (a publish has
    its own sig; the decision sits under the peer's). Answering its question "dispatch again" releases it."""
    return bool(_peer_left_keys(peer_card, peer, s, pushes))


def _peer_left_keys(peer_card, peer, s, pushes):
    """The situations in peer_card that hold your "leave it" (see _peer_left): a supersede clears each of them."""
    forks, records = peer_card.get("forks", {}), None
    out = []
    for k in dict.fromkeys([s, *([sig(peer)] if pushes and peer.get("next") else [])]):
        verdict = forks.get(k) or {}
        if verdict.get("choice") == FORK[-1] and verdict.get("done"):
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
    if not order:
        return [], "rejected: all configured agents are exhausted"
    order, capped = harness.split_capped(order)
    step = r["next"].get("step")
    guardrails.emit_quota([(a, m, "cap") for a, m, _ in capped], step)
    if not order:
        return [], "rejected: " + out_of_quota(capped)
    eligible, skips = harness.eligible([(a, m, None) for a, m in order], quota_checked=True, local=greenlight.is_local(r))
    if not eligible:
        return [], "rejected: no eligible agents: " + ", ".join(skips)
    order = [(a, m) for a, m, _ in eligible]
    order, held_back = guardrails.split_throttled(order, OPTS.get("quota_throttle_pct"), step)
    if not order:
        return [], "rejected: quota throttle: " + ", ".join(f"{subscriptions.label(a)} over its {w} threshold" for a, _, w in held_back)
    return order, ""


def _handoff_after_failure(r, order, index, assignment, failure, full_send):
    keyed, model = order[index]
    agent, sub = subscriptions.split(keyed)
    why = harness.fallback_reason(failure)
    if why == "rate_limit":
        harness.record_limit(subscriptions.key(harness.canonical(agent), sub), failure, model=model)
        order[index + 1:], _ = harness.split_capped(order[index + 1:])
    if index + 1 >= len(order) or (why not in ("rate_limit", "auth") and not full_send):
        # Only a fixed reason may reach the workspace card or tick output.
        reason = {"rate_limit": "usage limit reached", "auth": "rejected: login expired"}
        return None, reason.get(why or "", "rejected: agent launch refused")
    following = order[index + 1]
    harness.emit_fallback(agent, subscriptions.split(following[0])[0], following[1], why or "unavailable")
    note = "hit an auth error" if why == "auth" else "hit its usage limit" if why else "failed to launch"
    card = ws_state.update(r["card"], if_situation=assignment,
                           decision=f"greenlight: {subscriptions.label(keyed)} {note}; handed to {_label(following)}")
    why_text = "failed authentication" if why == "auth" else note
    return card, f"You take over from {subscriptions.label(keyed)}, which {why_text} before starting. The card below is what's known."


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
        except Exception as exc:
            return None, f"rejected: could not prepare the brief ({type(exc).__name__})"
        if i and (reason := _fallback_rejection(r, peers, assignment, exhausted)):
            return None, reason
        full_send, rejection = _full_send_for_launch(r, (agent, model))
        if reason := rejection or _launch_guard(r):
            return None, reason
        mine = pick is not None and (agent, model) == pick[:2]
        effort = full_send[2] if full_send else pick[2] if mine else None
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
    pk = (drift or {}).get("ping_key")
    if not pk:
        return False
    ans = next((d for d in reversed(records) if d.get("key") == pk and (d.get("answered") or 0) >= drift.get("ts", 0)), None)
    return bool(ans and ans.get("choice") == 0)


def _steward_drift_action(card, sha, target, drift):
    if ws_state.is_stale_confirmed(card, sha, target):
        return {"do": "skip", "why": "waiting for scan to catch up after drift confirmation"}
    if card.get("steward"):
        if card.get("steward_target") and target and target != card["steward_target"]:
            if drift and drift.get("kind") == "target_changed" and drift.get("target") == target:
                return {"do": "skip", "why": "paused on unconfirmed target_changed"}
            return {"do": "drift", "kind": "target_changed", "old_value": card["steward_target"],
                    "new_value": target, "sha": sha, "target": target}
        if card.get("steward_head") and sha and sha != card["steward_head"] and not card.get("steward_expecting_from_sha"):
            if drift and drift.get("kind") == "head_changed" and drift.get("sha") == sha:
                return {"do": "skip", "why": "paused on unconfirmed head_changed"}
            return {"do": "drift", "kind": "head_changed", "old_value": card["steward_head"],
                    "new_value": sha, "sha": sha, "target": target}
    return {"do": "skip", "why": f"paused on unconfirmed {drift.get('kind', 'drift')}"} if drift else None


def target_unconfirmed(r):
    """The PR's target changed and you haven't confirmed it. Chief takes a new head itself, never a new target."""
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
    """Hold re-review while an interrupted-launch @stuck fork awaits the user's answer."""
    if not any(d.get("sig") == f"rereview@{sha}" and d.get("agent") == "launch interrupted" for d in card.get("dispatches") or []):
        return None
    s = sig(r)
    fork_v = (card.get("forks") or {}).get(s) or {}
    if not (fork_v.get("done") and fork_v.get("choice") == FORK[-1]):
        return None
    recs = ws_state.decision_records() if records is None else records
    ans = fork_answer(fork_v, recs)
    if not ans or ans.get("answer_via") in ("auto", "deadline"):
        return {"do": "skip", "why": "interrupted re-review launch needs the user's answer"}
    if ans.get("choice") != 0:
        return {"do": "skip", "why": "the user left the interrupted re-review launch parked"}
    return {"do": "rereview", "sha": sha, "target": target, "clear_interrupted": s}


def _review_paused(r):
    nxt = r.get("next") or {}
    return (nxt.get("owner") in ("parked", "dependency", "me", "working", "done", "author") or
            nxt.get("step") in ("parked", "plan") or r.get("_watchdog"))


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
        if (asks.chosen(ans) or {}).get("id") not in asks.ACTING:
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


def _act_confirm_drift(r, name):
    """Apply a user's inbox confirmation of a pending head/target drift pause (full send: Chief's, for a head change)."""
    c, pk = ws_state.confirm_drift(r["card"])
    chief = fullsend.is_member(r) and not _drift_confirmed_in_inbox({"ping_key": pk, "ts": 0}, ws_state.decision_records())
    if pk and pk in greenlight.pinged():
        with contextlib.suppress(Exception):
            greenlight.resolve(pk, "confirmed by Chief (full send)" if chief else "confirmed via inbox")
    if chief:  # the Full send log: the new head is taken, and re-reviewed before it can merge
        ws_state.record_activity(r["card"], f"Chief confirmed new head {(c.get('steward_head') or '')[:7]}", kind="decided",
                                 step=(r.get("next") or {}).get("step", ""), detail="re-reviewing the diff before merge",
                                 ok=True, model=fullsend.model())
    log({"ws": name, "mr": ref_of(r), "did": "confirmed drift", "ok": True})
    return [f"confirmed drift on {name}" + (" (full send)" if chief else "")]


def _act_drift(r, name, a):
    """Pause the workspace card and ask the user (merge-held, human-only) when head SHA or target branch drifts. Full send:
    a head change is recorded and confirmed at once, with no ping; a target change still asks."""
    key, ref = r["card"], ref_of(r)
    kind, old_val, new_val = a["kind"], a["old_value"], a["new_value"]
    sha, target = a.get("sha") or "", a.get("target") or ""
    if kind == "head_changed" and fullsend.is_member(r):
        with ws_state.lock():
            c = ws_state.load(key)
            c["steward_drift"] = {"kind": kind, "sha": sha, "target": target, "old_value": old_val, "ping_key": "", "ts": int(time.time())}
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
    """Record a fail-closed diff re-review error/stall and ping the user without advancing steward_reviewed_sha."""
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
        c.update(steward_head=sha, steward_pending_rereview_sha=sha, rereview_hold=hold | {"delivering": True})
        ws_state.append_activity(c, f"{reason} at {sha[:8]} (fail-closed)", kind="rereview",
                                 step=r["next"].get("step", ""), sha=sha, target=target, detail=summary, ok=False)
        ws_state.save(c)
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
        log({"ws": name, "mr": ref, "did": "re-reviewed diff", "ok": True})
        return [f"re-reviewed {name} at {sha[:8]}: ok"]
    summary = audit.summary(verdict) if not verdict.get("unverified") else "audit unverified (local fallback)"
    if verdict.get("inconclusive"):
        return _rereview_fail_closed(r, name, sha, target, summary, "Scope audit inconclusive")
    if verdict.get("failed"):
        return _rereview_dispatch_fix(r, name, sha, target, summary, peers)
    return _rereview_fail_closed(r, name, sha, target, summary, "Diff re-review error")


def dispatch_cap(rows, cards):
    """(launches this tick may make, the skip reason once they're made): max_dispatch, lowered to the free slots under
    max_concurrent_agents when that's set (live agents across the fleet, launches still settling included)."""
    tick = OPTS["max_dispatch"]
    free, live = guardrails.room(rows, cards, OPTS.get("max_concurrent_agents"))
    if free is not None and free < tick:
        return free, f"dispatch cap: {live} live agent(s), max_concurrent_agents {OPTS['max_concurrent_agents']}"
    return tick, f"dispatch cap ({tick}) reached this tick"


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


def out_of_quota(capped):
    """The wait line for candidates a known limit holds: 'out of quota: agy until 12-12 15:04, …'."""
    return "out of quota: " + ", ".join(f"{_label((a, m))} {harness.until_text(u)}" for a, m, u in capped)


def quota_hold(r, card, exhausted=(), order=None):
    """Why every candidate for this launch is out of quota until a known reset (it waits, asking no one), else None."""
    order = subscriptions.expand_order(route_order(r, card, exhausted=exhausted)) if order is None else order
    ready, capped = harness.split_capped(order)
    if not order or ready:
        return None
    guardrails.emit_quota([(a, m, "cap") for a, m, _ in capped], r["next"].get("step"), did="defer")
    if resets := [until for _, _, until in capped if until and until > time.time()]:
        fullsend.wake(r, min(resets) + 1)
    return out_of_quota(capped) + ": waits for the first reset"


def launch_hold(r, card, exhausted=()):
    """Why this launch waits: every candidate out of quota, or over its quota_throttle_pct headroom; else None."""
    order = subscriptions.expand_order(route_order(r, card, exhausted=exhausted))
    ready = harness.split_capped(order)[0]  # as dispatch: capped candidates are dropped before the throttle
    return quota_hold(r, card, order=order) or throttle_hold(r, card, order=ready)


def throttle_hold(r, card, exhausted=(), order=None):
    """Why every candidate for this launch is over its quota_throttle_pct headroom (it waits), else None."""
    cfg = OPTS.get("quota_throttle_pct")
    order = (subscriptions.expand_order(route_order(r, card, exhausted=exhausted)) if order is None else order) if cfg else []
    ready, held_back = guardrails.split_throttled(order, cfg, r["next"].get("step"), did=None)
    if not order or ready:
        return None
    guardrails.emit_quota(held_back, r["next"].get("step"), did="defer")
    return "quota throttle: " + ", ".join(f"{_label((a, m))} over its {w} threshold" for a, m, w in held_back) + \
        ": background dispatch waits, leaving the headroom to you"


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
        tried = "a managed rebase" if repeated["attempts"] == 1 else "a rebase and policy-checked integration"
        why = (f"Conflict recovery tried {tried} without publishing. The PR and target are unchanged. "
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


REJUDGE_TRIES, REJUDGE_EVERY = 6, 600  # a full-send model that's down: tried every 10 min, then (~1 h) the question stays yours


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
    v = (card.get("forks") or {}).get(sig(r)) or {}
    if not (v.get("done") and v.get("choice") == FORK[-1]):
        return False
    answered = fork_answer(v, records)
    return (not (answered and answered.get("choice") == 0) and not stale_for_full_send(r, v, answered)
            and not _released_by_dial(r, v, answered, fullsend.generation(r))
            and not publish_unparks(r, card, records))


def plan_tick(rows, cards, judge=True, peers=None):
    """Order overlapping work before the dispatch cap. Keep deferrals on the rows for act()'s one-row re-plan.
    A micro-tick considers the whole fleet but only consumes a turn for the row it can actually advance."""
    pool = rows if peers is None else list({r["id"]: r for r in [*peers, *rows]}.values())
    deferred, recs = _deferrals(pool, cards)
    for r in rows:
        r["_deferred"] = deferred.get(r.get("id"), "")
        if r["next"]["owner"] == "working" and (r.get("_hunk") or {}).get("behind"):
            # Defer a new turn, without blocking the current worker's own push guard.
            r["_deferred"] = "deferred: current worker still active outside its turn"
    ordered = conflict_radar.order_rows(rows)
    _TICK_RECORDS.append(recs)
    try:
        acts = plan(ordered, cards, judge)
        _describe_plan(rows, acts)
        if judge and conflict_radar.options(greenlight.CONFIG)["defer"]:
            _remember_turns(rows, cards, acts)
        return conflict_radar.order_acts(acts, rows)
    finally:
        _TICK_RECORDS.pop()


def _remember_turns(rows, cards, acts):
    dispatched = {a["id"] for a in acts if a["do"] == "dispatch" or (
        a["do"] == "fork" and (v := a.get("verdict")) and v.get("choice") in FORK[:-1] and not v.get("done"))}
    capped = {a["id"] for a in acts if str(a.get("why")).startswith("dispatch cap")}
    now, members = time.time(), fullsend.members()
    for r in rows:
        if "overlaps" not in r or r.get("_mr_inconclusive") or not r.get("card"):
            continue
        gen = fullsend.generation(r, snapshot=members)
        turn = r.get("_hunk")
        if r.get("_fs_generation", gen) != gen or turn and turn["key"] != conflict_radar.assignment(r, gen):
            continue
        card = cards.get(r["card"]) or ws_state.load(r["card"])
        if turn or card.get("hunk_priority") or card.get("hunk_launch"):
            # Fixes and work behind a waiting sibling get only the launch settling window.
            launch = (turn or {}).get("launch") if not r["_deferred"] else None
            if turn and not launch and r["id"] in dispatched and (turn.get("behind") or not conflict_radar.landing(r)):
                launch = {"key": turn["key"], "sig": sig(r), "ts": now}
            deferred = r["next"]["owner"] != "working" and bool(r["_deferred"] or r["id"] in capped)
            conflict_radar.record_priority(r, card, deferred, now, launch)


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
    if (not generation and card.get("hunk_priority") and nxt["owner"] != "working" or r.get("_fs_generation", generation) != generation
            or r.get("_stale_forge") or r.get("_mr_inconclusive") or r.get("_card_error") or r.get("_watchdog")
            or card.get("steward_drift") or (r.get("campaign") or {}).get("hold") or mr.get("state") in ("merged", "closed")):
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
    """The plan, the merge guard and the leased push gate use the same ordering. Only a live plan writes turns."""
    held_ids = set()
    recs = None
    now, members = time.time(), fullsend.members()
    at_capacity = not OPTS["max_dispatch"] or OPTS.get("max_concurrent_agents") is not None and not dispatch_cap(pool, cards)[0]
    edges = list(conflict_radar.stacked(pool))
    bases = {base["id"] for _, base in edges}
    for r in pool:
        r.pop("_hunk", None)
        r.pop("_defer_merge", None)
        if not r.get("card") or not r.get("id"):
            continue
        gen = fullsend.generation(r, snapshot=members)
        overlaps = conflict_radar.counts(r.get("overlaps"))["hunk"]
        if not overlaps and r["id"] not in bases:
            continue
        card = cards.get(r["card"]) or ws_state.load(r["card"])
        if recs is None:  # a reply landing mid-plan counts for every row next tick
            recs = ws_state.decision_records()
        if _priority_blocked(r, card, gen, recs, at_capacity):
            held_ids.add(r["id"])
        elif overlaps and gen and (r.get("mr") or {}).get("role") == "author":
            r["_hunk"] = conflict_radar.priority(r, card, gen, now)
            launch = card.get("hunk_launch") or {}
            if (launch.get("key") == r["_hunk"]["key"] and r["next"]["owner"] == "agent"
                    and 0 <= now - launch["ts"] < guardrails.SETTLE and launch["sig"] == sig(r)):
                r["_hunk"]["launch"] = launch
            elif not conflict_radar.landing(r) and (r["next"]["owner"] != "agent" or r["_hunk"]["running"]):
                del r["_hunk"]
    deferred = conflict_radar.deferrals(pool, greenlight.CONFIG, held_ids=held_ids, stack_edges=edges)
    return deferred, recs


def _plan_pending_interrupted(r, card, pending):
    """Handle an in-flight/interrupted launch record: wait during grace period, else emit interrupted fork."""
    if time.time() - pending.get("ts", 0) < 120:
        return {"do": "skip", "why": "launch may still be starting; waiting for the next scan", "recheck_at": pending["ts"] + 120}
    why = "a previous launch was interrupted before its result was recorded"
    s = sig(r)
    prior_question = card.get("forks", {}).get(s) or {}
    if prior_question.get("choice") != FORK[-1] or prior_question.get("done"):
        prior_question = {}  # an earlier answer to retry does not authorize a second launch of unknown outcome
    verdict = {
        "choice": FORK[-1], "provider": "rule", "confidence": None, "human_only": True,
        "ts": prior_question.get("ts") or int(time.time()), "why": why,
        **({"ping_key": prior_question["ping_key"]} if prior_question.get("ping_key") else {}),
    }
    return {"do": "fork", "sig": s, "why": why, "pending_sig": pending["sig"], "verdict": verdict}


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
        return waiting_publish(r, card, parked_row=True) or {"do": "skip", "why": "Waiting for your answer", "state": "human"}, records
    recovery = _recover_local(r, card)
    if recovery and working:
        return {"do": "skip", "why": "Agent is still working"}, records
    if recovery and recovery["do"] == "dispatch" and r.get("_deferred"):
        return {"do": "skip", "why": r["_deferred"]}, records
    return recovery, records


def _plan_nonagent(r, card, nxt, records):
    """Plan a non-agent step: check awaiting-nonagent interrupted forks and mechanical greenlight cmds."""
    prior_question = card.get("forks", {}).get(sig(r)) or {}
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
    if "merge" in cmd and (r.get("campaign") or {}).get("hold"):
        return {"do": "skip", "why": f"campaign {r['campaign'].get('id')}: an upstream member hasn't merged"}, records
    if r.get("_deferred") and r.get("_defer_merge") and conflict_radar.merging_cmd(cmd):
        return {"do": "skip", "why": r["_deferred"]}, records
    return {"do": "cmd", "cmd": cmd, "action": nxt["action"]}, records


def _plan_agent_fork(r, card, nxt, s, why, judge, records, attempts, generation):
    """Resolve a non-mechanical agent fork via cached verdict, user answer, full-send rejudge, or decide_choice."""
    cached = card["forks"].get(s)
    if cached and cached.get("ping_key") and records is None:
        records = ws_state.decision_records()
    if cached and cached.get("ping_key"):
        cached = _with_auto_id(cached, records or [])
    answered = fork_answer(cached, records or []) if cached else None
    if cached and not cached.get("done") and cached.get("ping_key") and cached.get("provider") in ("auto", "deadline", "user"):
        cached = cached | {"choice": FORK[-1], "done": True}  # interrupted between planning a retry and launching
    repeated = _same_conflict(r, card) if generation else None
    if limit := _retry_limit(r, s, cached, answered, attempts, repeated):
        return {"do": "fork", "sig": s, "why": limit["why"], "verdict": limit}, False, records
    if cached and cached["choice"] == FORK[-1] and answered and answered.get("choice") == 0:
        via = answered.get("answer_via")
        provider = "auto" if via == "auto" else "deadline" if via == "deadline" else "user"
        cached = {**cached, "choice": FORK[0], "provider": provider, "done": False, "why": f"{provider} chose dispatch again"}
    latest = next((d for d in card["dispatches"] if d.get("sig") == s), None)
    if cached and cached.get("done") and cached["choice"] != FORK[-1] and latest and latest.get("judged"):
        why = f"greenlight's judged '{cached['choice']}' didn't move it either"
        cached = {"choice": FORK[-1], "picked": None, "confidence": None, "provider": "rule", "why": why, "human_only": bool(generation),
                  "ts": int(time.time()), **ci_mark(r)}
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
        cached, skip_act = _judge_new_fork(r, card, nxt, s, why, stale, generation)
        if skip_act is not None:
            return skip_act, False, records
    consumed = cached["choice"] != FORK[-1] and not cached.get("done")
    return {"do": "fork", "sig": s, "why": why, "verdict": cached, "left": bool(answered and answered.get("choice") != 0)}, consumed, records


def _judge_new_fork(r, card, nxt, s, why, stale, generation):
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
              "provider": ans.get("provider"), "why": why, "ts": int(time.time()), **ci_mark(r)}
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


def _plan_agent(r, card, nxt, n, limit, limit_why, judge, records, generation):
    """Plan an agent-owned step: CI superseding, pending launch, settling, fleet cap, or fork."""
    s, why = sig(r), fork(r, card)
    attempts = _attempts(r, card, s, generation)
    if (f := card["forks"].get(s)) and (generation or f.get("ci")) and f.get("ping_key") and records is None:
        records = ws_state.decision_records()
    if fork_superseded(r, f, records or [], allow_conflict_reset=attempts < MAX_AUTO_ATTEMPTS):
        if judge and not drop_superseded(r, s, f, card):
            return {"do": "skip", "why": "the prior decision changed or could not be retired, check again next tick"}, False, records
        card = {**card, "forks": {k: v for k, v in card["forks"].items() if k != s}}
    if pending := next((d for d in card["dispatches"] if d.get("pending")), None):
        return _plan_pending_interrupted(r, card, pending), False, records
    if (hpane := _handoff_pane_key(r)) and any(
            d.get("sig") == s and d.get("handoff_pane") == hpane for d in card["dispatches"]):
        return {"do": "skip", "why": "quota handoff already dispatched for this exhausted session"}, False, records
    waiting = generation and parked(r, {r["card"]: card}, records or [])
    recovery = (waiting_publish(r, card, parked_row=True) if waiting else _recover_local(r, card)) if generation else None
    if not waiting and (ci_act := ci_intel.gate(r, card)):
        if recovery and recovery.get("local_hold"):
            return recovery, False, records
        if ci_act["do"] != "ci_retry" or not generation:
            return ci_act, False, records
        if not recovery:
            relation = fullsend.relation(r)
            if relation in ("synchronized", "behind"):
                return ci_act, False, records
            if relation != "ahead":
                why = "Waiting to compare the checkout with the PR head before retrying CI"
                return {"do": "skip", "why": why, "checkout_wait": True}, False, records
    latest = next((d for d in card["dispatches"] if d.get("sig") == s), None)
    if latest and time.time() - latest.get("ts", 0) < 120 and not latest.get("judged") and not (
            "out of tokens" in nxt["action"] and nxt.get("agent") and nxt["agent"] != latest.get("agent")):
        return _waiting_for_slot(recovery, "recent dispatch still settling"), False, records
    if r.get("_deferred"):
        return {"do": "skip", "why": r["_deferred"]}, False, records
    if recovery:
        if recovery["do"] == "dispatch" and n >= limit:
            return _waiting_for_slot(recovery, limit_why), False, records
        return recovery, recovery["do"] == "dispatch", records
    if generation and _conflict_turn(r):
        if r.get("_unpublished") or open_question(r):
            return {"do": "skip", "state": "human", "why": "Waiting for your answer before touching local work"}, False, records
        if _same_conflict(r, card):
            return _plan_agent_fork(r, card, nxt, s, why, judge, records, max(attempts, 1), generation)
        if not card["forks"].get(s) and fullsend.conflict_history(r, card)["attempts"] and attempts < MAX_AUTO_ATTEMPTS:
            return ({"do": "skip", "why": limit_why}, False, records) if n >= limit else ({"do": "dispatch", "sig": s}, True, records)
    token_switch = (
        latest and "out of tokens" in nxt["action"] and nxt.get("agent")
        and nxt["agent"] not in {d.get("agent") for d in card["dispatches"] if d.get("sig") == s}
        and not (card["forks"].get(s) and card["forks"][s]["choice"] == FORK[-1])
    )
    if token_switch and attempts < MAX_AUTO_ATTEMPTS:
        return ({"do": "skip", "why": limit_why}, False, records) if n >= limit else ({"do": "dispatch", "sig": s}, True, records)
    if not why and (card["forks"].get(s) or attempts):
        why = "an earlier verdict for this situation is still in effect"
    if not why:
        return ({"do": "skip", "why": limit_why}, False, records) if n >= limit else ({"do": "dispatch", "sig": s}, True, records)
    return _plan_agent_fork(r, card, nxt, s, why, judge, records, attempts, generation)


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
        if r.get("rebase"):
            act(do="skip", why="Rebase in progress")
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
    if d.get("step") != r["next"]["step"] or time.time() - d.get("ts", 0) < 120 or ws_state.moved_on(d, r, card["dispatches"]):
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
            if (launch := c.get("hunk_launch")) and launch["sig"] == s and launch["key"] == conflict_radar.assignment(r, generation):
                launch["ts"] = started
            elif generation and (turn := r.get("_hunk")) and turn.get("behind") and turn["key"] == conflict_radar.assignment(r, generation):
                # A failed launch can free a slot for a previously capped sibling during act().
                c["hunk_launch"] = {"key": turn["key"], "sig": s, "ts": started}
            c["dispatches"] = [{"ts": started, "agent": "launch pending", "step": r["next"]["step"], "sig": s,
                                "source": "orchestrate", "sha": mr.get("sha") or "", "mr_iid": mr.get("iid"),
                                "assignment": assignment, "pending": True, "role": role or dispatch_role(r),
                                **({"handoff_pane": hpane} if hpane else {}),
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
            if verdict:
                c["forks"][s] = verdict | {"done": True}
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
            launch = c.get("hunk_launch") or {}
            if (launch.get("sig") == s and launch.get("ts") == d.get("ts")
                    and launch.get("key") == conflict_radar.assignment(r, d.get("generation"))):
                del c["hunk_launch"]
        ws_state.save(c)


def mark_interrupted(r, s, assignment=None):
    with ws_state.lock():
        c = ws_state.load(r["card"])
        for d in c["dispatches"]:
            if d.get("sig") == s and d.get("pending") and (assignment is None or d.get("assignment") == assignment):
                d.update(agent="launch interrupted", pending=False, judged=True)
                break
        ws_state.save(c)


def set_fork(name, s, v, expected=None, decision=None):
    with ws_state.lock():
        c = ws_state.load(name)
        if expected is not None and ws_state.fork_token(c) != expected:
            return False
        if v is None:
            c["forks"].pop(s, None)
        else:
            c["forks"][s] = v
        if decision:
            c["decisions_made"] = ws_state.push(c["decisions_made"], decision)
            c["noted_decisions"] = ws_state.push(c.get("noted_decisions", []), decision)
        ws_state.save(c)
        return True


MERGE = (["pr", "merge"], ["mr", "merge"])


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
    return "branch" in live and (live.get("branch") or "").removeprefix("refs/heads/") != r.get("branch")


def link_changed(r, live):
    field = "linkedPR" if r.get("forge") == "github" else "linkedGitLabMR"
    return greenlight.linked_number(live.get(field)) != r.get("linked_mr")


def _campaign_hold_reason(r, peers):
    """Live check against campaigns.json before running a merge command."""
    if not r.get("path"):
        return None
    import campaigns  # noqa: PLC0415
    h = campaigns.active_hold(r["path"], peers or [r])
    return f"campaign hold: {h['hold']}" if h else None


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
    for peer in matching:
        fresh = by_id.get(peer["id"])
        if _workspace_changed(peer, fresh):
            return goal_msg
        if merge_agent_blocks(fresh, peer, allow_verified_ready=bool(allow_ready_id and peer["id"] == allow_ready_id)):
            return "an agent started on a linked workspace"
        if check_holds and merging and held(peer, fresh.get("comment") or ""):
            return "a linked workspace says hold now"
        if check_holds and readying and stay_draft(peer, fresh.get("comment") or ""):
            return "a linked workspace says keep draft"
    return None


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
    if merging and (camp_why := _campaign_hold_reason(r, peers)):
        return camp_why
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
    if err := _guard_merge_prechecks(r, sha, peers, merging=merging, readying=readying):
        return None, err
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
            cur.get("step") == r["next"]["step"] and cur.get("goal") == r.get("goal") and
            cur.get("sha") == (r.get("mr") or {}).get("sha") and
            cur.get("target_branch") == (r.get("mr") or {}).get("target_branch")):
        return False
    old_generated = generated_file.read_text() if generated_file.exists() else None
    asked = decisions_raw(cur)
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
            done += result
            chain_after(r, a["do"], result, peers=list(by.values()))
            if a["do"] in ("cmd", "ci_retry") and any(x.startswith(("ran ", "FAILED ", "ci-retried ")) for x in result):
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


STEP_WENT = ("ran ", "re-reviewed ", "confirmed drift ")  # act_one's word for a mechanical step that went through
# act_one's "left <ws>: …" when the plan went stale: something changed or opened since the scan (or during guard_merge's
# final check). Not "gone" (nothing to re-plan), not "left full send" (the user's again), not "an agent started" (the
# poll queues its workspace when it stops).
STALE = re.compile(r"(changed|opened) (since (the )?scan|during final check)")


def _skill_version():
    """The skill's VERSION, as update.py deploy writes it when it copies a new version over this one."""
    return update.version_info(HERE.parent)["version"]


STARTED_AS = _skill_version()  # the code this process imported


def take_tick_lock(lk, workspace):
    """orchestrate.lock for a tick. A micro-tick (`workspace`) never waits: the queue retries it, and while a scheduled tick
    is waiting (microtick.WANT) it steps aside. A scheduled tick waits up to microtick.lock_wait() (a micro-tick's p95 is
    ~30 s) for a running one, with WANT set so the queue starts no other, instead of skipping adopt, cleanup and the full
    scan for a whole schedule."""
    import microtick  # noqa: PLC0415
    if workspace and microtick.scheduled_waiting():
        return False
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        if workspace:
            return False
    want = microtick.home() / microtick.WANT
    deadline = time.time() + microtick.lock_wait()
    try:
        while time.time() < deadline:
            want.touch()
            time.sleep(0.5)
            with contextlib.suppress(BlockingIOError):
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if _skill_version() == STARTED_AS:
                    return True
                fcntl.flock(lk, fcntl.LOCK_UN)  # update.py deployed over this code while it waited: the next tick runs it
                diag.event("guard", guard="concurrency", did="tick_skip", status="deployed")
                return False
        diag.event("guard", guard="concurrency", did="tick_skip")  # the micro-tick outlasted the wait: next schedule
        return False
    finally:
        with contextlib.suppress(OSError):
            want.unlink()


def chain_after(r, do, result, peers=()):
    """Queue the micro-tick an act_one result calls for: a mechanical step went through ("step"), or its plan was stale
    ("stale": re-plan from a fresh scan now, not at the next scheduled tick). A CI retry is a step too: its scan sees the
    re-run running, so the row is `ci`-owned and the poll sees it finish (at this head, which the poll forgets now)."""
    if r.get("_merged_now") and peers:
        _wake_deferred_siblings(r, peers)
    if do == "ci_retry" and any(x.startswith("ci-retried ") for x in result):
        with contextlib.suppress(Exception):
            import microtick  # noqa: PLC0415
            microtick.forget_ci(r.get("path"))
        chain_step(r)
    elif do in ("cmd", "rereview", "confirm_drift") and any(x.startswith(STEP_WENT) for x in result):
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
        microtick.enqueue(r["path"], reason=reason, blocking=False)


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
    """Wake hunk-overlapping or stacked siblings when a blocking sibling merges or finishes its turn."""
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
            if (card.get("full_send_wait") or {}).get("state") != "sibling" and not (card.get("hunk_priority") or {}).get("waiting"):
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
        log({"ws": name, "mr": ref, "did": "backfilled goal", "old_comment": old_comment})
        greenlight.note(name, f"{ref} goal backfilled in Greenlight → {a['goal']} (orchestrator)")
        return [f"backfilled {name}: {a['goal'][:80]}"]
    except Exception as e:  # noqa: BLE001
        return [f"goal backfill failed on {name}: {str(e)[:150]}"]


def _is_merge_cmd(cmd):
    return any(tok in ("merge", "checked-merge") for tok in (cmd or ()))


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
            import campaigns  # noqa: PLC0415
            with contextlib.suppress(Exception):
                campaigns.record_merged_path(r["path"])
            with contextlib.suppress(Exception):
                if cur := fullsend.member(r["path"], wid=r.get("id")):
                    fullsend.remove_if_same(r["path"], cur)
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
        if token not in sent and len(sent) < MAX_AUTO_ATTEMPTS:
            if not ask and may_push(r) and not held(r) and not open_question(r):
                return {"do": "dispatch", "sig": token, "repair_push": head, "objection": contracts}
            return {"do": "skip", "state": "audit", "why": f"{why} · Awaiting a local repair"}
        why += " · Inspect the failed local repair"
    return {"do": "skip", "state": "audit", "why": why,
            "local_hold": fullsend.hold_key(r, head, status) + f":audit:{block['stamp'][:16]}",
            "hold": {"status": status, "head": head, "audit": contracts, "unavailable": block["error"], "human": True}}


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
    target = (local_gates._git(r["path"], "rev-parse", "--verify", f"refs/remotes/origin/{mr.get('target_branch')}") or "").strip()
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
    # A moved target earns a fresh audit, within the attempt limit. A worker out of quota before it worked is refunded
    # (once judged, only the quota mark failed_dispatches left on it says so).
    spent = [d for d in card["dispatches"] if str(d.get("sig") or "").startswith(situation + ":")
             and not (d.get("quota") or (not d.get("judged") and ws_state.died_on_quota(d, r, card["dispatches"])))]
    here = any(d.get("sig") == token for d in spent)
    tried, ok = len(spent), bool(head) and may_push(r) and not held(r)
    block = status in ("ahead", "diverged") and head and audit.push_objection(r, head, target)
    if block and (blocked := _blocked_push(r, card, status, head, block, tried, ask)):
        return blocked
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


LOCAL_HOLDS = {"diverged": "Push the local branch? It and the PR have diverged", "ahead": "Push the commits made here? The PR doesn't have them yet", "dirty": "Commit or undo the uncommitted changes in its worktree",
               "rebase": "Finish or abort the rebase left halfway", "merging": "Inspect and finish the merge in progress"}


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
                  if a["hold"].get("unavailable") else "A repair left the same commit. Inspect the findings, commit a correction within the goal and rerun the push audit.")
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
        pb = prebake["bundle"]
        pb_gates = pb.get("gates") if isinstance(pb.get("gates"), list) else []
        pb_tel = pb.get("telemetry") if isinstance(pb.get("telemetry"), dict) else {}
        real_failed = [
            g for g in pb_gates
            if isinstance(g, dict) and not g.get("ok") and not g.get("budget_clipped") and not g.get("timed_out") and g.get("rc") != 124
        ]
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
            if prebake.get("pure_docs") and not left_it(v) and (fast := _try_docs_fasttrack(r, name, key, ref, pb)):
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
    r, gate, tryout_failed, early = _prepare_verified_turn(r, name, key, ref, v)
    if early:
        return early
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
    assignment = record_dispatch(r, a["sig"], expected=ws_state.situation_token(card))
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
    nxt, mr = r["next"], r.get("mr") or {}
    if nxt["owner"] in ("parked", "done"):
        return nxt["owner"], ""
    if wait := _publication_wait(r, a):
        return wait
    if r.get("_deferred") and a.get("why") == r["_deferred"]:
        return "sibling", "Waiting on sibling · " + r["_deferred"].removeprefix("deferred: ")
    if a.get("ask_review") or (str(a.get("why")).startswith("diff re-review")
                               and a.get("why") != "diff re-review waits for the workspace to resume"):
        return "audit", "Audit blocked · " + (a.get("why") or "Review the findings")
    if a.get("do") == "rereview" and nxt["owner"] != "ci":
        return "audit", "Checking published changes · Awaiting the audit"
    if a.get("do") == "ci_hold":
        return "ci", "CI outage · " + a["why"]
    if (r.get("agent") or {}).get("state") == "working":
        return "working", ""
    if (a.get("state") == "human" or nxt["owner"] in ("me", "reviewers") or _agent_waits(r) or a.get("do") == "drift"
            or (a.get("verdict") or {}).get("choice") == FORK[-1]):
        return "human", "Decision required · " + (a.get("why") or nxt["action"])
    if r.get("_mr_inconclusive") or r.get("_stale_forge") or r.get("_card_error"):
        return "other", a.get("why", "")
    if nxt["owner"] == "ci":
        return ("ci", "Waiting on CI · " + nxt["action"]) if nxt["step"] == "ci_green" else ("other", nxt["action"])
    if nxt["step"] == "no_conflicts" and mr.get("conflicts"):
        return "conflicts", "Merge conflicts · Resolve against the target branch"
    if nxt["step"] == "verified":
        return "verify", "Waiting for verification · " + nxt["action"]
    return "other", ""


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
                if peer not in rows:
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


def _act_ci_retry(r, name, a):
    """Retry the failed jobs once per (sha, job): the counter is on the card before the forge call, so a crash can't loop."""
    if a.get("generation") and (block := _ci_retry_block(r)):
        fullsend.wake(r, time.time() + 60)
        return [f"left {name}: {block} before CI retry"]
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
         "sigs": [jobs[jid].get("sig") for jid in outcomes], "why": a["why"], "sha": a["sha"], "ok": ok})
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
        sent = greenlight.ping(ci_intel.ping_text(group), key=a["group"], ws=group["ws"], kind="ci-outage")
        if sent is not None and not (isinstance(sent, dict) and sent.get("deduped")):
            log({"ws": name, "did": "ci-outage-ping", "step": "ci_green", "key": a["group"], "n": len(group["ws"]), "class": a["class"]})
            return [f"held {name}: {a['why']} (pinged once for {len(group['ws'])} workspace(s))"]
    return [f"held {name}: {a['why']}"]


def same_path(a, b):
    """Two workspace paths name the same directory (symlinks, trailing slashes and `~` folded)."""
    if not a or not b:
        return False
    norm = lambda p: os.path.realpath(os.path.expanduser(str(p)))  # noqa: E731
    return norm(a) == norm(b)


def scan_args(workspace=None):
    """greenlight.py's report argv; a micro-tick passes --workspace only when greenlight.py can scan just one."""
    return ("report", "--workspace", str(workspace)) if workspace and getattr(greenlight, "SCAN_WORKSPACE", False) else ("report",)


def target_rows(rows, workspace):
    """The scanned rows a micro-tick acts on: only `workspace`'s (every row for a full tick)."""
    return rows if not workspace else [r for r in rows if same_path(r.get("path"), workspace)]


def cleanup_ran_lately(secs=300):
    """A cleanup.py apply started in the last secs (it opens cleanup.lock first). ponytail: one fleet-wide apply per 5 min
    from micro-ticks, so an agent busy in a finished workspace can't run one every cooldown."""
    try:
        return time.time() - (greenlight.STATE / "cleanup.lock").stat().st_mtime < secs
    except OSError:
        return False


AUTH_FIX = {"jev": "check the TypeSafe key (`decide.py key`)",
            "haiku": "log Claude in again there (run `claude`, then `/login`) or set ANTHROPIC_API_KEY"}


def phase_auth(now=None):
    """System One's model failing its login on this host (decide.auth_outage): one ping per run, keyed by its start, so the
    ping path's 24 h flap guard never swallows a new one. Every other open key resolves: its run answered, went quiet for
    AUTH_GAP_SECS (System One switched off, say) or gave way to a new run. "pinged", "resolved" or None."""
    import decide  # noqa: PLC0415 - lazy, as decide_choice
    import socket  # noqa: PLC0415
    run = decide.auth_outage(now)
    cur = run and f"{decide.AUTH_KEY}:{int(run['since'])}"
    open_keys = [k for k in greenlight.pinged() if k.startswith(decide.AUTH_KEY + ":")]
    gone = [k for k in open_keys if k != cur]
    for k in gone:
        greenlight.resolve(k, "System One answers again, or has had no login failure for 2 h")
    if not run or cur in open_keys:
        return "resolved" if gone else None
    mins = int((run["last"] - run["since"]) // 60)
    fix = AUTH_FIX.get(run.get("provider"), "fix its login there")
    sent = greenlight.ping(f"System One's model ({run.get('provider')}) on {socket.gethostname()} has failed its login for {mins} min: "
                    f"greenlight's judgment calls fall back to local rules (they ask you instead of deciding). To fix it, {fix}; "
                    f"`decide.py test` there shows which provider fails. This clears itself once a call answers again "
                    f"(`decide.py test` counts), or after 2 h with no failure.\n"
                    f"Options: Done | Leave it", key=cur, kind="auth-outage")
    return "pinged" if sent and not (isinstance(sent, dict) and sent.get("deduped")) else None


def _scan_tick(out, workspace, generation):
    """Refresh the inventory, then narrow the work without losing linked workspaces needed for live guards."""
    if workspace:
        out["workspace"] = True
    try:  # first, so a failing scan can't hide it
        out["phases"]["auth"] = {"ok": True, "did": phase_auth()}
    except Exception as e:  # noqa: BLE001 - an outage ping that can't be sent never stops the tick
        out["phases"]["auth"] = {"ok": False, "error": str(e)[:200]}
    if not workspace:
        code, text = script("adopt.py", "apply")
        out["phases"]["adopt"] = {"ok": code == 0, "out": text[-1500:]}
    # intake.py is fleet-wide like adopt: scheduled ticks only. Poll after adopt, so new workspaces are scanned this tick.
    intake_on = not workspace and (greenlight.CONFIG.get("intake") or {}).get("enabled") is True
    if intake_on:
        code, text = script("intake.py", "poll")
        out["phases"]["intake"] = {"ok": code == 0, "out": text[-1500:]}
    code, text = script("greenlight.py", *scan_args(workspace))
    out["phases"]["scan"] = {"ok": code == 0, "out": text[-300:]}
    if code:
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
        return ("merged", got.get("merged_at")) if got.get("state") == "merged" else got.get("state")
    except Exception:  # noqa: BLE001 - a lookup that fails only means the task is checked again next hour
        return None


def task_judge(state, question):
    import decide  # noqa: PLC0415 - System One, only for a `manual` task's daily recheck
    return decide.bool(state, question)


def phase_tasks(peers, rows, workspace=None):
    """Chief's task watch (tasks.check): close done tasks with evidence, one ping per stall. A micro-tick looks only at its
    workspace's tasks and never decides a workspace is gone (its scan is one row)."""
    import tasks  # noqa: PLC0415
    try:
        with contextlib.redirect_stdout(sys.stderr):  # a ping's "skipped: …" line never lands in tick --json's stdout
            done = tasks.check(peers, full=not workspace, only=rows if workspace else None, ping=greenlight.ping,
                               forge=task_forge_state, judge=task_judge, resolve=greenlight.resolve)
            if not workspace:
                with contextlib.suppress(Exception):
                    import ping_reverify  # noqa: PLC0415
                    ping_reverify.reverify_open(rows, judge_fn=task_judge)
        return {"ok": True, "done": done}
    except Exception as e:  # noqa: BLE001 - the task watch never stops the tick
        return {"ok": False, "error": str(e)[:200]}


def _stop_merged_agents(rows, *, force_attached=False):
    """Interrupt Greenlight-launched agents started before their PR merged so they don't make orphaned post-merge commits."""
    import ade  # noqa: PLC0415
    import ade_basement  # noqa: PLC0415
    import cleanup  # noqa: PLC0415
    import session_reaper  # noqa: PLC0415

    if not ade.is_native():
        return []
    stopped = []
    for r in rows:
        if not greenlight.is_local(r):
            continue
        mr = r.get("mr") or {}
        merged_now = bool(r.get("_merged_now"))
        if mr.get("state") != "merged" and not merged_now:
            continue
        ag = r.get("agent") or {}
        pane_key = ag.get("pane_key") or ""
        handle = pane_key.removeprefix("basement:") if pane_key.startswith("basement:") else ag.get("terminal")
        created = ag.get("created")
        merged_ms = cleanup._ms(mr.get("merged_at"))
        if ag.get("state") not in ("working", "waiting") or not handle:
            continue
        if not merged_now and (not created or not merged_ms or created >= merged_ms):
            continue
        try:
            info = ade_basement.tmux("display-message", "-p", "-t", handle, "#{session_name}\t#{session_attached}").strip()
            sess, attached = (info.split("\t", 1) + [""])[:2]
            if not session_reaper.LAUNCHED_SESSION_RE.fullmatch(sess) or (attached != "0" and not force_attached):
                continue
            ade_basement.tmux("send-keys", "-t", handle, "Escape")
            if ag.get("state") == "working" and ag.get("type") == "agy":
                ade_basement.tmux("send-keys", "-t", handle, "C-c")
            log({"ws": r.get("name"), "mr": mr.get("ref"), "did": "interrupted pre-merge agent", "session": sess})
            stopped.append(r.get("name") or sess)
        except Exception:  # noqa: BLE001 - best-effort interrupt never fails a tick
            continue
    return stopped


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


def tick(workspace=None, generation=None):
    """One orchestrator run. A micro-tick only acts on its workspace and runs cleanup if it finished."""
    global _gate_deadline
    _gate_deadline = None  # each tick gets its own TICK_GATE_BUDGET for local gates
    out: dict = {"phases": {}}
    rows, peers = _scan_tick(out, workspace, generation)
    if "error" in out or "skipped" in out:
        return out
    adopt_failed = not out["phases"].get("adopt", {}).get("ok", True)
    cards, moved = phase_cards(rows)
    card_failures = [r for r in rows if r.get("_card_error")]
    out["phases"]["cards"] = {"ok": not card_failures, "moved": moved}
    try:  # first: an answer moves its workspace off the user before anything asks about it again
        out["phases"]["answers"] = {"ok": True, "done": asks.run_answers(rows, full=not workspace)}
    except Exception as e:  # noqa: BLE001 - one answer that can't be carried out never stops the tick
        out["phases"]["answers"] = {"ok": False, "error": str(e)[:200]}
    try:  # before `me` and the plan: a stalled agent's workspace is the user's this tick
        out["phases"]["watchdog"] = {"ok": True, "done": guardrails.watchdog(rows, cards, OPTS, full=not workspace)}
    except Exception as e:  # noqa: BLE001 - a watchdog failure never stops the tick
        out["phases"]["watchdog"] = {"ok": False, "error": str(e)[:200]}
    try:
        out["phases"]["fs_triage"] = {"ok": True, "triaged": fullsend_triage(rows)}
    except Exception as e:  # noqa: BLE001 - a triage failure leaves the verdict the user's, never stops the tick
        out["phases"]["fs_triage"] = {"ok": False, "error": str(e)[:200]}
    try:  # before `me`: a full-send agent stopped on a Claude Code safety prompt is refused, not asked about
        out["phases"]["safety"] = {"ok": True, "done": safety_prompts.run(rows)}
    except Exception as e:  # noqa: BLE001 - a failed refusal leaves the prompt the user's, never stops the tick
        out["phases"]["safety"] = {"ok": False, "error": str(e)[:200]}
    try:
        out["phases"]["me"] = {"ok": True, "pinged": phase_me(rows, cards)}
    except Exception as e:
        out["phases"]["me"] = {"ok": False, "error": str(e)[:200]}
    out["phases"]["ci"] = phase_ci(rows, cards, full=not workspace, peers=peers)
    acts = plan_tick(rows, cards, peers=peers)
    done = act(peers, cards, acts)
    failures = [d for d in done if d.startswith("FAILED ") or " failed on " in d]
    out["phases"]["act"] = {"ok": not failures, "done": done}
    out["phases"]["tasks"] = phase_tasks(peers, rows, workspace)  # after the plan acted, before cleanup drops a merged row
    with contextlib.suppress(Exception):
        if stopped := _stop_merged_agents(rows):
            out["phases"]["stop_merged"] = {"ok": True, "stopped": stopped}
    merged_now = any(r.get("_merged_now") for r in rows)
    _wake_after_microtick(workspace, merged_now, rows, peers, acts, cards)
    code = 0
    if (not workspace or merged_now
            or (any(r["next"]["owner"] == "done" or (r.get("mr") or {}).get("state") == "merged" for r in rows)
                and not cleanup_ran_lately())):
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
    if adopt_failed or card_failures or failures or code or not out["phases"]["me"]["ok"]:
        out["error"] = "; ".join((["adopt failed"] if adopt_failed else []) +
                                  ([f"card refresh failed for {len(card_failures)} workspace(s)"] if card_failures else []) +
                                  failures[:3] + (["cleanup failed"] if code else []) +
                                  (["me notification failed"] if not out["phases"]["me"]["ok"] else []))
    owners: dict = {}
    for r in rows:
        owners[r["next"]["owner"]] = owners.get(r["next"]["owner"], 0) + 1
    out["owners"] = owners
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
    return out


def show(out):
    lines = [f"report: file://{greenlight.STATE / 'report.html'}",
             "owners: " + ", ".join(f"{k} {v}" for k, v in sorted((out.get("owners") or {}).items(), key=lambda kv: greenlight.OWNERS.index(kv[0]) if kv[0] in greenlight.OWNERS else 99))]
    if out.get("error"):
        lines.append(f"ERROR: {out['error']}")
    if out.get("skipped"):
        lines.append(f"skipped: {out['skipped']}")
    ph = out.get("phases", {})
    for k in ("adopt", "intake", "scan", "intake_sync", "cleanup"):
        if k in ph and not ph[k]["ok"]:
            lines.append(f"{k} failed: {ph[k]['out'][-200:]}")
    created = [l for l in (ph.get("adopt", {}).get("out") or "").splitlines() if l.startswith("- ✓")]
    lines += [f"adopted {l[4:]}" for l in created]
    lines += [f"intake created {l[4:]}" for l in (ph.get("intake", {}).get("out") or "").splitlines() if l.startswith("- ✓")]
    lines += ph.get("fs_bases", {}).get("joined", [])
    lines += ph.get("watchdog", {}).get("done", [])
    lines += ph.get("act", {}).get("done", [])
    lines += ph.get("tasks", {}).get("done", [])
    lines += [f"deleted {l[4:]}" for l in (ph.get("cleanup", {}).get("out") or "").splitlines() if l.startswith("- ✓")]
    moved = ph.get("cards", {}).get("moved", [])
    new = [m for m in moved if ": (new) → " in m]
    lines += [f"moved {m}" for m in moved if m not in new][:20] + [f"{len(new)} new state card(s)"] * bool(new)
    print("\n".join(lines))


def flag_value(argv, name):
    """`--name V` or `--name=V` from argv, else None."""
    for i, a in enumerate(argv):
        if a == name:
            return argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else ""
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "plan":
        workspace = flag_value(sys.argv, "--workspace")
        if workspace == "":
            sys.exit("usage: orchestrate.py plan [--json] [--workspace <path>]")
        peers = json.loads((greenlight.STATE / "last.json").read_text())["rows"]
        if workspace:
            keyed(peers, migrate=False)
        rows = target_rows(peers, workspace)
        acts = plan_tick(rows, {}, judge=False, peers=peers)
        print(json.dumps(acts, indent=1) if "--json" in sys.argv else "\n".join(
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
        sys.exit(1 if out.get("error") else 0)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    diag.install("orchestrate")
    import external
    external.TTL = 0  # every live re-check before a dispatch or merge reads the process table afresh
    main()
