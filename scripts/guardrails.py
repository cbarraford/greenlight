#!/usr/bin/env python3
"""The orchestrator's Agent-Ops guardrails: which agent (and model) a step goes to, how many agents may run at once, when
a harness is too close to its plan limit for background work, and when a running agent has stalled.

    guardrails.py route <step> [<project>]    the candidate list a dispatch for that step would try, in order (JSON)
    guardrails.py headroom                    each configured harness's throttle verdict from the cached usage.json (JSON)

config.json:
  "routing": {"steps": {"threads": ["claude:opus"], "ci_green": ["codex"]},
              "repos": {"my-repo": {"ci_green": ["claude:sonnet"]}}}
      routing.repos[project or its last path part][step] → routing.steps[step] → config `agents`. An entry is a harness
      (`codex`), harness:model (`claude:opus`) or a model id that names its harness (`claude-sonnet-5-5`).
  "orchestrator": {
      "max_concurrent_agents": 4,            live working agents across the fleet (with launches still settling) before
                                             a tick dispatches no more; unset: no fleet cap (max_dispatch still caps a tick)
      "quota_throttle_pct": {"5h": 80, "week": 90},   a harness at or over a window's threshold takes no background
                                             dispatch (the next candidate does, else it waits): a number applies to every
                                             window; {"claude": {...}, "default": {...}} sets it per harness
      "watchdog_minutes": 90,                a working tmux agent with no new commit, no diff change and an unchanged
                                             screen for this long is escalated after one safe Full send retry;
                                             on by default at 90, 0 or null turns it off and closes its open questions
      "watchdog_action": "escalate"}         "kill" also ends legacy, untracked sessions (opt-in)

Nothing here is free text in the diagnostic trail: `guard` events carry tokens (guard, did, reason, harness, model,
step) and counts only.
"""
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_common  # noqa: E402
import diag  # noqa: E402
import greenlight  # noqa: E402
import harness  # noqa: E402
import harness_limits  # noqa: E402
import ws_state  # noqa: E402
from _gl import config_store  # noqa: E402

SETTLE = 120  # a launch this recent may not show as working yet: it counts against the fleet cap
USAGE_STALE = 6 * 3600  # a usage reading older than this says nothing about headroom now
WATCH = "watchdog.json"
WATCH_PREFIX = "@watchdog:"
POOLS = {"opus", "sonnet", "fable", "haiku"}  # model pools: weekly windows
_DIGITS = re.compile(r"\d+")
_SPIN = re.compile(r"^[^\w\s❯>›]\s*")  # a spinner glyph that redraws every frame


# diag helpers -----------------------------------------------------------------------------------------------------------

def step_fields(step):
    """Built-in step token or hashed custom step, matching diag.clean() with zero dropped fields."""
    if not step:
        return {}
    return {"step": step} if step in diag.STEPS else {"step": "custom", "step_h": diag.h(step)}


def model_token(model):
    """A diag-safe model token, or 'custom' when a valid model id can't fit diag.TOKEN."""
    if not model:
        return None
    tok = model.replace("/", ":")
    return tok if diag.token(tok) else "custom"


def _reason_token(reason):
    tok = str(reason or "").strip().replace(" ", "_")
    return tok if tok and diag.token(tok) else "other"


# routing ----------------------------------------------------------------------------------------------------------------

def parse(spec):
    """'codex' | 'claude:opus' | 'claude-sonnet-5-5' → (harness, model or None); None for anything else."""
    if not isinstance(spec, str) or not (s := spec.strip()):
        return None
    if (c := harness.canonical(s)) in harness.H:
        return c, None
    head, sep, rest = s.partition(":")
    if sep:
        h = harness.canonical(head)
        if h not in harness.H or not rest or not harness.MODEL_RE.fullmatch(rest):
            return None
        return h, rest
    if not harness.MODEL_RE.fullmatch(s) or harness.harness_of(s) is None:
        return None
    h, model = harness.route(s)
    if h not in harness.H or (model is not None and not harness.MODEL_RE.fullmatch(model)):
        return None
    return h, model


def _specs(raw):
    items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return list(dict.fromkeys(p for item in items if (p := parse(item))))


def _repo_keys(r):
    project = str(r.get("project") or "")
    return [k for k in dict.fromkeys([project, project.rsplit("/", 1)[-1]]) if k]


def routed(r, cfg=None):
    """([(harness, model)], source): routing.repos[repo][step], else routing.steps[step], else ([], None)."""
    rt = greenlight.CONFIG.get("routing") if cfg is None else cfg
    if not isinstance(rt, dict):
        return [], None
    repos, steps = rt.get("repos"), rt.get("steps")
    repos = repos if isinstance(repos, dict) else {}
    steps = steps if isinstance(steps, dict) else {}
    step = (r.get("next") or {}).get("step")
    for key in _repo_keys(r):
        per = repos.get(key)
        if isinstance(per, dict) and (found := _specs(per.get(step))):
            return found, "repo"
    found = _specs(steps.get(step))
    return (found, "step") if found else ([], None)


def candidates(r, cfg=None):
    """The routed list, else config `agents` (each with its own configured model)."""
    found, source = routed(r, cfg)
    if found:
        return found, source
    return [(a, None) for a in greenlight.CONFIG.get("agents") or []], "agents"


# quota headroom ---------------------------------------------------------------------------------------------------------

def _norm(label):
    low = str(label or "").strip().lower()
    return {"weekly": "week", "7d": "week", "daily": "day"}.get(low, low)


def _per_harness(cfg):
    return any(k == "default" or harness.canonical(k) in harness.H for k in cfg)


def thresholds(agent, cfg):
    """{window: pct} for agent from quota_throttle_pct ("*" applies to any window); {} when off."""
    agent = harness.canonical(agent)
    if isinstance(cfg, dict) and _per_harness(cfg):
        cfg = next((v for k, v in cfg.items() if harness.canonical(k) == agent), cfg.get("default"))
        if isinstance(cfg, dict) and _per_harness(cfg):
            return {}
    if isinstance(cfg, bool) or cfg is None:
        return {}
    if isinstance(cfg, (int, float)):
        return {"*": float(cfg)} if math.isfinite(cfg) else {}
    if not isinstance(cfg, dict):
        return {}
    return {_norm(k): float(v) for k, v in cfg.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)}


def windows(agent):
    """(note, [window]) from usage.py's cache, raw (no network; usage.current's view drops agy's `other`, which routing
    needs), the same read harness.is_capped makes; ("", []) when it isn't readable."""
    try:
        entry = harness_limits._usage_entry(harness.canonical(agent))  # noqa: SLF001 - one cache read for both guards
    except Exception:  # noqa: BLE001 - no reading is no throttle, never a blocked dispatch
        return "", []
    if not entry:
        return "", []
    wins, at = harness_limits.usage_windows(entry), entry.get("at")
    if wins is None or not isinstance(at, (int, float)) or isinstance(at, bool) or time.time() - at > USAGE_STALE:
        return "", []
    return str(entry.get("note") or ""), wins


def _limit_for(th, key):
    if key in th:
        return th[key]
    if " " in key and (tail := _norm(key.rsplit(None, 1)[-1])) in th:
        return th[tail]
    if key in POOLS and "week" in th:
        return th["week"]
    return th.get("*")


def throttled(agent, model, cfg, now=None):
    """The window ('5h', 'week', …) that puts agent over its background threshold, else None."""
    import subscriptions  # noqa: PLC0415 - no config dependency when quota throttling is disabled

    agent = harness.canonical(agent)
    if "#" not in agent and (subs := subscriptions.for_harness(agent)) != [{"id": "default", "label": "Default"}]:
        reasons = [throttled(subscriptions.key(agent, sub["id"]), model, cfg, now) for sub in subs]
        return next((reason for reason in reasons if reason), None) if all(reasons) else None
    model = harness.effective_model(agent, model)
    th = thresholds(subscriptions.split(agent)[0], cfg)
    if not th:
        return None
    t = time.time() if now is None else now
    note, wins = windows(agent)
    for w in wins:
        pct, resets, label = w.get("pct"), w.get("resets"), str(w.get("label") or "")
        if not isinstance(pct, (int, float)) or isinstance(pct, bool):
            continue
        if isinstance(resets, (int, float)) and not isinstance(resets, bool) and resets <= t:
            continue  # the window has reset since the reading
        if not harness._window_applies(agent, label, str(w.get("scope") or note), model):  # noqa: SLF001 - the same rule harness.is_capped uses
            continue
        limit = _limit_for(th, _norm(label))
        if limit is not None and pct >= limit:
            return _norm(label)
    return None


def emit_quota(held, step=None, did="skip"):
    """Emit one `guard` diag event per distinct (provider, subscription, reason) in `held`."""
    if not did:
        return
    sf = step_fields(step)
    seen: set[tuple[str, str, str]] = set()
    for agent, model, why in held:
        import subscriptions  # noqa: PLC0415 - a subscription id must be hashed before leaving this process

        provider, sub = subscriptions.split(agent)
        reason = _reason_token(why)
        key = (provider, sub, reason)
        if key in seen:
            continue
        seen.add(key)
        diag.event("guard", guard="quota", did=did, harness=provider, reason=reason,
                   model=model_token(model), sub_h=diag.h(sub), **sf)


def split_throttled(order, cfg, step=None, did="skip"):
    """(ready, held): the (agent, model) candidates under their thresholds, in order, and those over them (each held
    one a `guard` event with `did`; None: no event)."""
    ready, held = [], []
    for agent, model in order:
        if (why := throttled(agent, model, cfg)):
            held.append((agent, model, why))
        else:
            ready.append((agent, model))
    emit_quota(held, step, did)
    return ready, held


# fleet concurrency ------------------------------------------------------------------------------------------------------

def live_agents(rows, cards, now=None):
    """Greenlight's working agents across the fleet, with each workspace whose launch is still settling counted once."""
    t = time.time() if now is None else now
    n = 0
    for r in rows:
        ag = r.get("agent") or {}
        if ag.get("state") == "working" and not ag.get("external"):
            n += 1
            continue
        key = r.get("card")
        card = cards.get(key) or (ws_state.load(key) if key else {})
        latest = next(iter(card.get("dispatches") or []), None)
        ts = (latest or {}).get("ts")
        if latest and ((latest.get("pending") and (not ts or t - ts < SETTLE)) or (ts and t - ts < SETTLE)):
            n += 1
    return n


def room(rows, cards, cap):
    """(slots left, live count) under max_concurrent_agents; (None, live) when it's unset."""
    live = live_agents(rows, cards)
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
        return None, live
    return max(0, cap - live), live


# stall watchdog ---------------------------------------------------------------------------------------------------------

def _load_watch():
    try:
        d = json.loads((greenlight.STATE / WATCH).read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}


def _save_watch(d):
    f = greenlight.STATE / WATCH
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(d))
        tmp.replace(f)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _screen_digest(tail):
    """The screen without what changes on its own (spinner glyphs, timers, token counts)."""
    lines = tail.splitlines() if isinstance(tail, str) else [str(x) for x in tail or []]
    plain = [_DIGITS.sub("#", _SPIN.sub("", ade_common.plain(x).strip())) for x in lines]
    return ws_state.digest("\n".join(x for x in plain if x))


def _terminal_for(r, terms):
    pane = (r.get("agent") or {}).get("pane_key")
    return next((t for t in terms if f"{t.get('tabId')}:{t.get('leafId')}" == pane or t.get("handle") == pane), None)


def fingerprint(r, term):
    """{head, diff, screen} digests of the workspace and its agent's pane, or None when any of it can't be read."""
    path = r.get("path")
    if not path or not term:
        return None
    try:
        head = ade_common.git(path, "rev-parse", "HEAD")
        if not head:
            return None
        diff = ade_common.git(path, "status", "--porcelain", "--untracked-files=normal") + "\n" + ade_common.git(path, "diff", "HEAD")
        tail = greenlight.orca("terminal", "read", "--terminal", term["handle"], "--limit", "60")["terminal"].get("tail", "")
    except Exception:  # noqa: BLE001 - an unreadable git tree or pane is no evidence of a stall
        return None
    return {"head": head[:12], "diff": ws_state.digest(diff), "screen": _screen_digest(tail)}


def _started(card, now):
    latest = next(iter(card.get("dispatches") or []), None)
    ts = (latest or {}).get("ts")
    return ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts <= now else now


def _observe(rec, r, card, fp, now, *, progressed=False):
    """The watch record after this observation (a new pane or new progress restarts the stall clock)."""
    pane = (r.get("agent") or {}).get("pane_key")
    if not rec or rec.get("pane") != pane:
        return {"since": _started(card, now), "changed": now, "fp": fp, "pane": pane}
    if progressed or rec.get("fp") != fp:
        if rec.get("pinged"):
            greenlight.resolve(rec["pinged"], "the agent made progress again")
            diag.event("guard", guard="watchdog", did="recovered", **step_fields((r.get("next") or {}).get("step")))
        return {"since": rec.get("since", now), "changed": now, "fp": fp, "pane": pane}
    return {**rec}


def _asleep():
    """Wall time minus the monotonic clock, which stops while the computer sleeps: it grows by exactly the time slept."""
    return time.time() - time.monotonic()


def _skip_sleep(rec, asleep):
    """The watch record with the time slept since its last observation taken off the stall clock."""
    slept = asleep - rec.get("asleep", asleep) if rec else 0
    if slept <= 0:
        return rec
    out = {**rec, "since": rec["since"] + slept, "changed": rec["changed"] + slept}
    if isinstance(out.get("cpu_sample"), dict) and isinstance(out["cpu_sample"].get("ts"), int | float):
        out["cpu_sample"] = {**out["cpu_sample"], "ts": out["cpu_sample"]["ts"] + slept}
    return out


def _kill(term):
    session = str(term.get("session") or "")
    if not re.fullmatch(r"mc-[0-9a-f]{8}", session):
        return False  # only a session Greenlight's own launch named
    import ade_basement  # noqa: PLC0415 - the native backend owns the tmux server
    try:
        ade_basement.tmux("kill-session", "-t", f"={session}")
    except Exception:  # noqa: BLE001
        return False
    return True


def _jobs():
    """One process snapshot for all watched panes. Never persist argv."""
    import external  # noqa: PLC0415
    kids: dict = {}
    for line in external._ps("pid=,ppid=,time=,args="):
        fields = line.split(None, 3)
        if len(fields) == 4:
            pid, parent, cpu, args = fields
            kids.setdefault(int(parent), []).append((int(pid), cpu, args))
    return kids


def _infra_tool(argv):
    exe = os.path.basename(argv[0])
    if exe in ("xcodebuild", "simctl") or (exe == "xcrun" and len(argv) > 1 and argv[1] in ("simctl", "xcodebuild")):
        return True
    if not exe.lower().startswith("python"):
        return False
    for arg in argv[1:]:
        if arg in ("-c", "-m"):
            break
        if arg.endswith(".py"):
            return os.path.basename(arg) in ("tryout.py", "ios.py")
    return False


def _launch_wrappers(root, agent, kids):
    """Single-child bare-shell wrappers between `root` (the pane's /bin/sh) and the harness process."""
    import external  # noqa: PLC0415
    import osc  # noqa: PLC0415
    wrappers: set[int] = set()
    seen, cur = {root}, root
    while True:
        children = kids.get(cur, [])
        if len(children) != 1:
            return set()
        pid, _, args = children[0]
        if pid in seen:
            return set()
        seen.add(pid)
        argv = args.split()
        if not argv:
            return set()
        if external.agent_of(argv) == agent:
            return wrappers
        if not osc.is_bare_shell(argv[0]):
            return set()
        wrappers.add(pid)
        cur = pid


def _claude_helpers(pid, kids):
    """Only direct Claude services. Still walk their children so extra tools veto a restart."""
    watcher = ('/bin/sh -c exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & '
               'stopper=$!; wait $watcher; kill $stopper sh ')
    idle = set()
    for child, _, args in kids.get(pid, []):
        if args in ("caffeinate -i -t 300", "/usr/bin/caffeinate -i -t 300"):
            idle.add(child)
        elif args.startswith(watcher) and args.endswith(" fsmonitor--daemon run"):
            git = args.removeprefix(watcher)
            if os.path.basename(git.split()[0]) == "git":
                idle.add(child)
                for k, _, command in kids.get(child, []):
                    executable, _, rest = command.partition(" ")
                    if command == args or (os.path.basename(executable) == "git" and rest == git.partition(" ")[2]):
                        idle.add(k)
    return idle


def _cpu_secs(cpu):
    """Parse `ps -o time=` preserving fractional seconds when present (macOS centiseconds)."""
    import external  # noqa: PLC0415
    whole, dot, frac = str(cpu).partition(".")
    secs = external.etime_secs(whole) or 0
    if dot and frac.isdigit():
        extra = float(f"0.{frac}")
        if extra:
            return round(secs + extra, 3)
    return secs


def _job_progress(root, agent, kids):
    """Time spent by tools, excluding the launch shell wrapper and the harness itself (redrawing a spinner is work for it)."""
    import external  # noqa: PLC0415
    import session_reaper  # noqa: PLC0415
    wrappers = _launch_wrappers(root, agent, kids)
    idle = wrappers.copy()
    active, waits, seen, todo = {}, [], set(), [(root, False)]
    while todo:
        parent, nested = todo.pop()
        if parent in seen:
            continue
        seen.add(parent)
        for pid, cpu, args in kids.get(parent, []):
            argv = args.split()
            if not argv:
                continue
            infra = _infra_tool(argv)
            todo.append((pid, nested or infra))
            if infra and not nested:
                waits.append(pid)  # only the outer job's exit signals completion
            is_agent = external.agent_of(argv) == agent
            if is_agent and agent == "claude" and (parent == root or parent in wrappers):
                idle.update(_claude_helpers(pid, kids))
            if (pid in idle or is_agent
                    or os.path.basename(argv[0]) in session_reaper.IDLE_HELPER_COMMS
                    or session_reaper._is_mcp_server({"argv": argv})):
                continue
            active[str(pid)] = _cpu_secs(cpu)
    return {"cpu": active, "waits": sorted(waits)}


def _job_sample(r, card, term, kids):
    """Only monitor the detached native session returned by this exact dispatch."""
    import ade_basement  # noqa: PLC0415
    import fullsend  # noqa: PLC0415
    d: dict = next(iter(card.get("dispatches") or []), {})
    if not d.get("generation") or d.get("generation") != fullsend.generation(r) or d.get("pending"):
        return None
    if not greenlight.is_local(r) or not term or not ade_basement.LAUNCHED_RE.fullmatch(term.get("session") or ""):
        return None
    if (d.get("session"), d.get("handle")) != (term["session"], term["handle"]) or term.get("worktreeId") != r["id"]:
        return None
    agent = harness.canonical(d.get("agent"))
    if d.get("source") != "orchestrate" or agent != harness.canonical(r["agent"].get("type")):
        return None
    fmt = "#{session_name} #{session_attached} #{session_windows} #{window_panes} #{pane_pid}"
    stamp = ade_basement.tmux("display-message", "-p", "-t", term["handle"], fmt).split()
    if len(stamp) != 5 or stamp[:4] != [term["session"], "0", "1", "1"]:
        return None
    root = int(stamp[-1])
    if root <= 1 or os.getpgid(root) != root:
        return None
    if not kids:
        kids.update(_jobs())
    if not kids:
        return None
    return {"root": root, "path": r["path"], "generation": d["generation"], **_job_progress(root, agent, kids)}


def _read_job(r, card, term, kids):
    try:
        return _job_sample(r, card, term, kids)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def _job_observation(r, card, term, kids, prior, now):
    """Return (job, progressed): whether a tracked pane's root changed or a child tool made real CPU progress."""
    job = _read_job(r, card, term, kids)
    if not job or not prior:
        return job, False
    if prior.get("root") is not None and job["root"] != prior["root"]:
        return job, True
    baseline = prior.get("cpu_base") or {}
    # A tool must actually advance. A loop spawning the same failed command isn't progress.
    elapsed = max(0, now - prior.get("changed", now))
    advanced = any(seconds - baseline.get(pid, seconds) >= max(2, elapsed / 100) for pid, seconds in job["cpu"].items())
    return job, advanced


MIN_CHILD_CPU_SPAN = 30  # s of zero CPU growth across two readings before a leftover child counts as idle


def _busy_children(job, rec):
    """True when any child tool is new since the prior reading, grew in CPU, or was sampled too recently."""
    cpu = job.get("cpu") or {}
    if not cpu:
        return False
    sample = rec.get("cpu_sample")
    if not isinstance(sample, dict) or not isinstance(sample.get("cpu"), dict):
        return True
    sampled_at, now = sample.get("ts"), rec.get("sampled")
    if not isinstance(sampled_at, int | float) or not isinstance(now, int | float):
        return True
    if now - sampled_at < MIN_CHILD_CPU_SPAN:
        return True
    prev = sample["cpu"]
    return any(pid not in prev or seconds > prev[pid] for pid, seconds in cpu.items())


def _child_cpu_settling(job, rec, now, mins):
    """True while a stalled job's child CPU is inside a bounded confirmation window before escalating."""
    if not job or job.get("waits") or not job.get("cpu"):
        return False
    if now - rec["changed"] >= mins * 60 + 2 * MIN_CHILD_CPU_SPAN:
        return False
    sample = rec.get("cpu_sample")
    if not isinstance(sample, dict) or not isinstance(sample.get("cpu"), dict):
        return True
    if sample["cpu"] != job["cpu"]:
        return True
    ts = sample.get("ts")
    return not isinstance(ts, int | float) or now - ts < MIN_CHILD_CPU_SPAN


def _restart(r, rec, term, card):
    """Reserve one recovery before ending the pane. Only a new scan can authorize the replacement."""
    import ade_basement  # noqa: PLC0415
    import auto  # noqa: PLC0415
    import conflict_radar  # noqa: PLC0415
    import fullsend  # noqa: PLC0415
    import orchestrate  # noqa: PLC0415
    job, mr = rec.get("job"), r.get("mr") or {}
    if (not job or job["waits"] or _busy_children(job, rec) or rec.get("root") != job["root"]
            or rec.get("pinged") or rec.get("answered") or r.get("rebase") or r["agent"].get("asking")):
        return False
    d = card["dispatches"][0]
    if (d.get("step") != r["next"]["step"] or d.get("assignment") != ws_state.situation_token(card)
            or d.get("sha") != (mr.get("sha") or "") or d.get("mr_iid") != mr.get("iid")
            or d.get("role") not in ("build", "verify") or d.get("waiting") or d.get("stalled")):
        return False
    if (not orchestrate.can_restart_stall(r, card, job["generation"])
            or fullsend.peer_hold(r, refresh=True) or greenlight.asked().get(r["id"])):
        return False
    key = ws_state.digest(json.dumps([conflict_radar.assignment(r, d["generation"]), d["step"], d.get("sha") or rec["fp"]["head"]]))
    if key in card.get("stall_retries", []) or not ade_basement._session_launched(term["session"]):
        return False
    if not ade_basement._runs_harness(job["root"], harness.canonical(d["agent"])):
        return False
    current = fingerprint(r, term)
    if not current or rec["fp"] != current:
        return False
    if _read_job(r, card, term, {}) != job:
        return False
    with ws_state.lock():
        fresh = ws_state.load(r["card"])
        if (fresh["dispatches"][:1] != [d] or key in fresh.get("stall_retries", [])
                or ws_state.situation_token(fresh) != d["assignment"] or fullsend.generation(r) != job["generation"]
                or any(fresh.get(k) != card.get(k) for k in orchestrate.STALL_RESTART_CARD_FIELDS)):
            return False
        fresh["stall_retries"] = [*fresh.get("stall_retries", []), key]
        fresh["dispatches"][0].update(stalled=True, judged=True)
        ws_state.save(fresh)
    auto.kill_process_tree(job["root"])
    fullsend.wake({**r, "_fs_generation": d["generation"]})
    diag.event("guard", guard="watchdog", did="restart", **step_fields(d["step"]))
    greenlight.note(r["name"], "watchdog: ended stalled session, rechecking before retry (orchestrator)")
    return True


def _question(key):
    """The stall question's state: "open", "answered" (dismissing it is an answer too), "closed" (nobody answered it) or "" (no
    record, or the store can't be read)."""
    import decisions  # noqa: PLC0415
    rec = next((d for d in reversed(decisions.load()) if d.get("key") == key), None)
    if rec is None:
        return ""
    if decisions.is_open(rec):
        return "open"
    closed = str(rec.get("closed") or "")
    return "closed" if rec.get("answer") is None and closed.startswith(("resolved:", "superseded")) else "answered"


def _escalate(r, rec, term, opts, mins, card=None):
    """Retry a proven Full send stall once. Otherwise ask, retaining opt-in kills for legacy panes."""
    import fullsend  # noqa: PLC0415
    card = card or {}
    member = fullsend.is_member(r)
    if rec.get("pinged") and (asked := _question(rec["pinged"])) != "open":
        stale_key = rec.pop("pinged")
        if asked == "":
            greenlight.release_closed_key(stale_key)
        if asked != "closed":  # answered, or no way to tell: never end the session by itself
            rec["answered"] = True
        if asked == "answered":  # you saw it: ask again only after another full stall
            rec["changed"] = rec["sampled"]
            rec.pop("reported", None)
            return []
    if member and _restart(r, rec, term, card):
        rec["changed"] = rec["sampled"]  # teardown may still be visible on the immediate rescan
        return [f"ended stalled agent on {r['name']} for one retry"]
    tracked = any(d.get("generation") and d.get("session") for d in card.get("dispatches", [])[:1])
    ended = (not tracked and opts.get("watchdog_action") == "kill" and not any(rec.get(k) for k in ("pinged", "answered", "killed"))
             and _kill(term))
    killed = bool(rec.get("killed") or ended)
    action = (f"agent stalled in {term.get('handle')}: no commit, diff or screen change for {mins}+ min"
              + (": greenlight ended its session, look at it before re-dispatching" if killed else ": look at it, then stop or redirect it"))
    r["next"] = {**r["next"], "owner": "me", "action": action}
    r["_watchdog"] = True
    rec.update(stalled=action, killed=killed)
    if rec.get("pinged"):
        return []
    key = f"{WATCH_PREFIX}{r.get('card') or r['id']}"
    sent = greenlight.ping(f"{r['name']}: {action}", key, [r["id"]], "agent-stalled", ask=True, never_auto=member, verbatim=member)
    if (asked := _question(key)) == "open" or (not asked and isinstance(sent, dict) and sent.get("asked")):
        rec["pinged"] = key
    if rec.get("reported") and not ended:  # each pass tries to ask until a question opens; one stall is reported once, and its end
        return []
    rec["reported"] = True
    diag.event("guard", guard="watchdog", did="kill" if ended else "escalate",
               harness=harness.canonical((r.get("agent") or {}).get("type")) or None, mins=mins,
               **step_fields((r.get("next") or {}).get("step")))
    greenlight.note(r["name"], f"watchdog: {action} (orchestrator)")
    return [f"{'killed' if ended else 'escalated'} stalled agent on {r['name']}"]


def stalls():
    """{workspace id: watch record} of the agents the watchdog holds as stalled."""
    return {wid: rec for wid, rec in _load_watch().items() if isinstance(rec.get("stalled"), str)}


def mark_stalled(r, stalled, live=None):
    """Make a saved scan's row yours while its agent is stalled, as the watchdog does in its own tick's rows. Call it once the row
    has its live agent state. live: the live agent, whose pane may be newer than the scan's."""
    if not stalled:
        return
    rid = r.get("id")
    rec = stalled.get(rid) if isinstance(rid, str) or (isinstance(rid, int) and not isinstance(rid, bool)) else None
    ag, nxt = r.get("agent") or {}, r.get("next") or {}
    if not rec or nxt.get("owner") == "done" or nxt.get("step") == "error" or "logged out" in (nxt.get("action") or ""):
        return
    if ag.get("state") == "working":
        if ((live or {}).get("paneKey") or ag.get("pane_key")) != rec.get("pane"):
            return  # another agent took over
    elif not rec.get("killed") or ag.get("state") not in ("none", "done"):
        return
    r.update(_watchdog=True, _scan_owner=nxt.get("owner"))
    r["next"] = {**nxt, "owner": "me", "action": rec["stalled"]}


def _minutes(opts):
    m = opts.get("watchdog_minutes")
    return m if isinstance(m, (int, float)) and not isinstance(m, bool) and math.isfinite(m) and m > 0 else None


def _watched(r):
    ag = r.get("agent") or {}
    return ag.get("state") == "working" and not ag.get("external") and ag.get("pane_key") and r.get("path")


def _clear_takeovers(rows, state, observed):
    """A new pane took over: close the old agent's stall question and drop its watch record before any pane read can skip."""
    changed = False
    for r in rows:
        if r["id"] in observed and _watched(r):
            rec = state.get(r["id"])
            if rec and rec.get("pane") != (r.get("agent") or {}).get("pane_key"):
                if rec.get("pinged"):  # its question was about the agent that was there before
                    greenlight.resolve(rec["pinged"], "another agent took over")
                del state[r["id"]]
                changed = True
    return changed


def _switched_off():
    """The watchdog is off: nothing will see its agents recover, so close its open questions (attention and the board count
    those workspaces as yours) and forget its clocks. One you reopened yourself stays, as in every other cleanup."""
    import decisions  # noqa: PLC0415
    asked = [r for r in decisions.load() if decisions.is_open(r) and str(r.get("key") or "").startswith(WATCH_PREFIX)
             and not r.get("user_reopened")]
    for rec in asked:
        greenlight.resolve(rec["key"], "the stall watchdog was turned off", only=rec)
    (greenlight.STATE / WATCH).unlink(missing_ok=True)
    return [f"closed {len(asked)} stalled-agent question{'s' if len(asked) != 1 else ''}: the watchdog is off"] if asked else []


def watchdog(rows, cards, opts, now=None, *, full=True, skip=()):
    """A partial scan can report an exit only for an agent it actually observed."""
    mins = _minutes(opts)
    if mins is None:
        return _switched_off()
    t, asleep = time.time() if now is None else now, _asleep()
    state, terms = _load_watch(), None
    kids: dict = {}
    seen: set[str] = set()
    skip_ids = set(skip)
    out: list[str] = []
    observed = {r["id"] for r in rows if not (r.get("_stale_forge") or r.get("_mr_inconclusive") or r.get("_card_error"))}
    complete = full and len(observed) == len(rows)
    taken_over = _clear_takeovers(rows, state, observed)
    for r in rows:
        if r["id"] not in observed or not _watched(r):
            continue
        if terms is None:
            try:
                terms = greenlight.orca("terminal", "list", "--limit", "10000")["terminals"]
            except Exception:  # noqa: BLE001 - no terminals, no evidence: keep killed holds, drop no watch records
                _hold_killed(rows, state, seen)
                if taken_over:
                    _save_watch(state)
                return out
        seen.add(r["id"])
        term = _terminal_for(r, terms)
        fp = fingerprint(r, term)
        if fp is None:
            continue
        key = r.get("card")
        card = cards.get(key) or (ws_state.load(key) if key else {})
        prior = _skip_sleep(state.get(r["id"]), asleep)
        same_pane = bool(prior and prior.get("pane") == (r.get("agent") or {}).get("pane_key"))
        job, progressed = _job_observation(r, card, term, kids, prior if same_pane else None, t)
        was_waiting = bool(same_pane and ((prior or {}).get("job") or {}).get("waits"))
        rec = _observe(prior, r, card, fp, t, progressed=progressed)
        if job and was_waiting and not job["waits"] and rec["changed"] != t:
            rec["changed"] = t  # waiting for infrastructure wasn't idle agent time
            rec.pop("cpu_base", None)
        rec["job"] = prior["job"] if (was_waiting and not job) else job
        rec["sampled"] = t
        rec["asleep"] = asleep
        rec.pop("stalled", None)  # _escalate says so again while it lasts
        waiting_job = bool((rec.get("job") or {}).get("waits"))
        if t - rec["since"] >= mins * 60 and t - rec["changed"] >= mins * 60:
            if (not waiting_job or t - rec["changed"] >= mins * 120) and not _child_cpu_settling(job, rec, t, mins):
                out += _escalate(r, rec, term, opts, mins, card)
        if job:
            rec["root"] = job["root"]
            baseline = rec.get("cpu_base") or {}
            rec["cpu_base"] = {pid: baseline.get(pid, seconds) for pid, seconds in job["cpu"].items()}
            sample = rec.get("cpu_sample")
            if not (isinstance(sample, dict) and sample.get("cpu") == job["cpu"]):
                rec["cpu_sample"] = {"ts": t, "cpu": dict(job["cpu"])}
        else:
            rec.pop("cpu_sample", None)
        state[r["id"]] = rec
    _hold_killed(rows, state, seen)
    for wid in [w for w in state if w not in seen and w not in skip_ids and (complete or w in observed)]:
        if (key := state[wid].get("pinged")) and not state[wid].get("killed"):
            greenlight.resolve(key, "the agent is no longer working")
        del state[wid]
    _save_watch(state)
    return out


def _hold_killed(rows, state, seen):
    """A workspace whose agent the watchdog killed stays the user's while its question is open: nothing re-dispatches."""
    import fullsend  # noqa: PLC0415
    killed = {r["id"]: r for r in rows if r["id"] not in seen and (state.get(r["id"]) or {}).get("killed")}
    for wid, r in killed.items():
        key = state[wid].get("pinged") or f"{WATCH_PREFIX}{r.get('card') or r['id']}"
        try:
            asked = _question(key)
        except OSError:
            asked, unreadable = "", True
        else:
            unreadable = False
        if asked in ("answered", "closed") and greenlight.release_closed_key(key):
            continue
        action = "greenlight ended a stalled agent's session here: look at it, then answer to let greenlight re-dispatch"
        r["next"] = {**r["next"], "owner": "me", "action": action}
        r["_watchdog"] = True
        seen.add(wid)
        if asked == "" and not unreadable:
            greenlight.release_closed_key(key)
            member = fullsend.is_member(r)
            sent = greenlight.ping(f"{r['name']}: {action}", key, [r["id"]], "agent-stalled", ask=True, never_auto=member, verbatim=member)
            if (now_asked := _question(key)) == "open" or (not now_asked and isinstance(sent, dict) and sent.get("asked")):
                state[wid]["pinged"] = key


def main(argv):
    opts = config_store.orchestrator_opts(greenlight.CONFIG.get("orchestrator"))
    if argv[:1] == ["route"] and len(argv) >= 2:
        found, source = candidates({"project": argv[2] if len(argv) > 2 else "", "next": {"step": argv[1]}})
        print(json.dumps({"source": source, "candidates": [f"{a}:{m}" if m else a for a, m in found]}, indent=1))
        return 0
    if argv[:1] == ["headroom"]:
        agents = [a for a in greenlight.CONFIG.get("agents") or [] if isinstance(a, str)]
        print(json.dumps({a: throttled(a, None, opts.get("quota_throttle_pct")) for a in agents}, indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    diag.install("guardrails")
    with diag.span("guardrails", op=(sys.argv[1:2] or ["help"])[0]):
        rc = main(sys.argv[1:])
    sys.exit(rc)
