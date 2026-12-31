#!/usr/bin/env python3
"""Event-driven micro-ticks: a debounced, file-backed queue of single-workspace orchestrator runs.

    microtick.py enqueue <path> [--reason R]   queue a micro-tick for the workspace at <path>
    microtick.py drain                          run every due micro-tick now, then exit
    microtick.py watch [--interval S]           the local watcher: drain due micro-ticks every S seconds (default 2)
    microtick.py poll                           queue one for each agent that stopped working or pipeline that finished, then drain
    microtick.py list                           the queue, as JSON (paths shown: it's your own machine)

Triggers (a local agent pane going working → done/waiting or exiting, see pane_log.py; poll(), which auto.py runs every
minute: any scanned workspace's agent going working → done/waiting, whatever its ADE or harness, and a `ci`-owned row's
pipeline finishing; the user answering a question, decisions.py;
and greenlight's own re-queues, at most CHAIN_MAX in a row: a mechanical step or CI retry the orchestrator just ran,
"step", a step or dispatch it left because the scan went stale, "stale", and an answer greenlight gave itself,
"auto_answer") call enqueue(). The poll and the answer triggers need an enabled orchestrator automation
(orchestrator_enabled); a micro-tick already queued drains either way, as a verify one always has.
Each workspace has one entry in $GREENLIGHT_HOME/microticks/<key>.json, changed
only under its flock:
  - debounce: a trigger is due `debounce` seconds after the last one; a burst (pane redraws) folds into
    one run, but never waits more than `max_wait` past its first trigger.
  - cooldown: a workspace never runs twice within `cooldown` seconds of its last run's start.
drain()/run_due() runs due entries one at a time (one drainer at a time, .drain.lock) as
`orchestrate.py tick --workspace <path>`. A run never collides with a scheduled tick: when orchestrate.lock is held,
or the tick exits 75 because it was, the entry stays queued and is retried `retry` seconds later.
The drainer journals each claim until the tick succeeds. Failures trigger bounded fresh scans with backoff.
While GitHub's hourly allowance is used up (_gl/forge_limit.py), its workspaces' entries wait for the reset, uncounted.

config.json "microticks": {"local": false, "poll": true, "settle": 120, "debounce": 8, "max_wait": 60, "cooldown": 30,
                           "retry": 10, "timeout": 900, "lock_wait": 600}
"local" turns on pane_log.py's triggers, "poll": false turns off poll(); enqueue() itself always queues.
"lock_wait": how long a scheduled tick waits for a running micro-tick (orchestrate.take_tick_lock, at most a third of its
automation's timeout) before skipping to the next schedule.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
from _gl import forge_limit  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULTS: dict[str, Any] = {"local": False, "debounce": 8, "max_wait": 60, "cooldown": 30, "retry": 10, "timeout": 900, "settle": 120,
                           "lock_wait": 600}
REASONS = frozenset({"pane_done", "pane_waiting", "pane_exit", "ci", "mr", "verify", "manual", "step",
                     "stale", "agent_done", "agent_waiting", "answer", "auto_answer", "deadline", "full_send", "recheck", "sibling", "job_done"})
CHAINED = frozenset({"step", "stale", "auto_answer", "recheck", "sibling"})  # greenlight's own re-queues are bounded
CHAIN_MAX = 6  # CHAINED: a step that went through (or went stale, or greenlight answered itself) queues the next; this many in
               # a row, then a real trigger must come
POLL_FORGET = 600  # s: agent states older than this (the poll off, the machine asleep, the ADE down) are first sight again
LOCK_BUSY = 75  # orchestrate.py's exit when another tick holds orchestrate.lock
MAX_FAILURES = 4  # after four failed scans, wait for a new event or the scheduled tick
KEEP_SECS = 7 * 86400  # an idle entry (no trigger for a week) is pruned on drain
_CFG_LOCK = threading.Lock()
_cfg_cache: tuple[tuple[str, int, int, int], dict[str, Any]] | None = None


def home() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def qdir() -> Path:
    return home() / "microticks"


def config() -> dict[str, Any]:
    """config.json's "microticks" over DEFAULTS, re-read only when the file changes (pane_log calls this often)."""
    global _cfg_cache
    f = home() / "config.json"
    try:
        st = f.stat()
        mt = (str(f), st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        with _CFG_LOCK:
            _cfg_cache = None
        return dict(DEFAULTS)
    with _CFG_LOCK:
        if _cfg_cache and _cfg_cache[0] == mt:
            return dict(_cfg_cache[1])
    try:
        with open(f, encoding="utf-8") as fh:
            raw = json.load(fh).get("microticks") or {}
    except (OSError, ValueError, AttributeError):
        raw = {}
    out = dict(DEFAULTS) | (raw if isinstance(raw, dict) else {})
    with _CFG_LOCK:
        _cfg_cache = (mt, out)
    return dict(out)


def local_enabled() -> bool:
    return config().get("local") is True


def _num(cfg: dict[str, Any], k: str) -> float:
    v = cfg.get(k)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else float(DEFAULTS[k])


def workspace_root(path: str) -> str:
    """The worktree holding `path`: the nearest ancestor with a .git entry (stat only, no git call), else the path."""
    p = Path(os.path.realpath(os.path.expanduser(path)))
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return str(d)
    return str(p)


def key(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:16]


def _ensure_dir() -> Path:
    d = qdir()
    if d.is_symlink():
        raise OSError("refusing a symlinked microticks dir")
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


@contextlib.contextmanager
def _locked(name: str, blocking: bool = True, tries: int = 5):
    """flock on <qdir>/.<name>.lock; yields False when non-blocking and still contended after `tries` 10 ms waits."""
    d = _ensure_dir()
    fd = os.open(str(d / f".{name}.lock"), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        got = False
        for i in range(tries if not blocking else 1):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                got = True
                break
            except BlockingIOError:
                if i + 1 < tries:
                    time.sleep(0.01)
        yield got
    finally:
        os.close(fd)


def _read(k: str) -> dict[str, Any]:
    f = qdir() / f"{k}.json"
    if f.is_symlink():
        return {}
    try:
        with open(f, encoding="utf-8") as fh:
            rec = json.load(fh)
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(k: str, rec: dict[str, Any]) -> None:
    d = _ensure_dir()
    tmp = d / f".{k}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, separators=(",", ":"))
        os.replace(tmp, d / f"{k}.json")
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def schedule(rec: dict[str, Any], now: float, cfg: dict[str, Any]) -> dict[str, Any]:
    """Fold one trigger at `now` into an entry: the debounced, capped, cooled-down due time. Pure."""
    rec = dict(rec)
    coalesced = bool(rec.get("pending"))
    if not coalesced:
        rec["first"] = now
        rec["n"] = 0
    rec["pending"], rec["last"], rec["n"] = True, now, int(rec.get("n") or 0) + 1
    due = min(now + _num(cfg, "debounce"), float(rec["first"]) + max(_num(cfg, "max_wait"), _num(cfg, "debounce")))
    if rec.get("last_run") is not None:
        due = max(due, float(rec["last_run"]) + _num(cfg, "cooldown"))
    if rec.get("retry_at") is not None:
        due = max(due, float(rec["retry_at"]))
    rec["due"] = due
    rec["coalesced"] = coalesced
    return rec


def enqueue(path: str, reason: str = "manual", now: float | None = None, blocking: bool = True, immediate: bool = False,
            *, due_at: float | None = None, generation: str = "") -> dict[str, Any] | None:
    """Queue (or fold into the queued) micro-tick for the workspace at `path`. Returns the entry, or None when it
    couldn't take the lock without waiting (blocking=False: pane_log never stalls its stream on the queue).
    `immediate=True` bypasses debounce so callers like `greenlight.py verify` advance the PR without delay."""
    if not path:
        return None
    reason = reason if reason in REASONS else "manual"
    root = workspace_root(path)
    k, now = key(root), time.time() if now is None else now
    with _locked(k, blocking=blocking) as got:
        if not got:
            diag.event("microtick", op="enqueue", reason=reason, ws_h=diag.h(root), ok=False, status="busy")
            return None
        prev = _read(k)
        if generation:
            import fullsend  # noqa: PLC0415
            if not fullsend.queued_member(root, generation):
                return None  # a late wake must not replace a newer enrollment
            if prev.get("generation") and prev["generation"] != generation:
                prev = {k: prev[k] for k in ("claim", "last_run") if k in prev}
        duplicate = reason == "recheck" and prev.get("pending") and reason in prev.get("reasons", {})
        chain = int(prev.get("chain") or 0) + int(not duplicate) if reason in CHAINED else 0
        if chain > CHAIN_MAX:  # a step that "succeeds" without moving the row would otherwise re-queue itself forever
            diag.event("microtick", op="enqueue", reason=reason, ws_h=diag.h(root), ok=False, status="chain_cap")
            return None
        rec = schedule(prev | {"path": root, "chain": chain}, now, config())
        if reason == "job_done":
            rec["job_done_at"] = now
        if due_at is not None:
            rec["due"] = max(rec["due"], due_at)
            if prev.get("pending"):
                rec["due"] = min(rec["due"], prev["due"])  # never postpone an earlier trigger
        if immediate:
            rec["due"] = max(now, float(rec["retry_at"])) if rec.get("retry_at") is not None else now
        if generation and (not prev.get("pending") or prev.get("generation")):
            rec["generation"] = generation
        else:
            rec.pop("generation", None)  # independent events still run if membership is revoked
        reasons: dict[str, Any] = rec["reasons"] if isinstance(rec.get("reasons"), dict) else {}
        rec["reasons"] = reasons | {reason: int(reasons.get(reason) or 0) + 1}
        _write(k, rec)
    diag.event("microtick", op="enqueue", reason=reason, ws_h=diag.h(root), ok=True,
               status="coalesced" if rec["coalesced"] else "queued", secs=max(0.0, rec["due"] - now))
    return rec


def entries() -> list[dict[str, Any]]:
    d = qdir()
    if not d.is_dir() or d.is_symlink():
        return []
    recs = ((f.stem, _read(f.stem)) for f in sorted(d.glob("*.json")))
    return [rec | {"key": k} for k, rec in recs if rec.get("path")]


WANT = "orchestrate.want"  # touched every 0.5 s by a scheduled tick waiting for orchestrate.lock (orchestrate.take_tick_lock)


def lock_wait() -> float:
    """config "lock_wait": how long a scheduled tick waits for a running micro-tick (orchestrate.take_tick_lock), at most a
    third of its automation's timeout (auto.py's GREENLIGHT_TICK_TIMEOUT), so the wait never leaves it no time to act."""
    try:
        cap = float(os.environ.get("GREENLIGHT_TICK_TIMEOUT") or "inf") / 3
    except ValueError:
        cap = float("inf")
    return min(_num(config(), "lock_wait"), cap)


def scheduled_waiting(now: float | None = None) -> bool:
    """A scheduled tick is waiting for orchestrate.lock: micro-ticks give it the lock first. A marker its owner stopped
    touching (killed mid-wait) counts for 10 s only."""
    try:
        return (time.time() if now is None else now) - (home() / WANT).stat().st_mtime < 10
    except OSError:
        return False


def orchestrator_busy() -> bool:
    """True while a tick (scheduled or micro) holds orchestrate.lock, or a scheduled one is waiting for it. The probe never
    keeps or creates the lock."""
    if scheduled_waiting():
        return True
    f = home() / "orchestrate.lock"
    try:
        fd = os.open(str(f), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    return False


def run_tick(path: str, timeout: float, *, generation: str = "") -> int:
    """`orchestrate.py tick --workspace <path>` in its own session, killed whole on timeout. Its exit code."""
    scope = ["--full-send-generation", generation] if generation else []
    p = subprocess.Popen([sys.executable, str(HERE / "orchestrate.py"), "tick", "--workspace", path, *scope],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            import auto  # noqa: PLC0415 - heavy, and only a timed-out tick needs it
            auto.kill_process_tree(p.pid)  # every descendant's group too: a local gate runs in its own session
        except Exception:  # noqa: BLE001 - the tick's own group still dies
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        return 124


def _claim(k: str, now: float) -> dict[str, Any] | None:
    """Keep the claimed triggers on disk until acknowledged. Concurrent enqueues get a separate pending batch."""
    with _locked(k) as _:
        rec = _read(k)
        if rec.get("claim") or not rec.get("pending") or float(rec.get("due") or 0) > now:
            return None
        claimed = dict(rec)
        rec.update(pending=False, last_run=now, reasons={}, n=0, claim=claimed)
        rec.pop("job_done_at", None)
        rec.pop("retry_at", None)
        rec.pop("generation", None)
        _write(k, rec)
    return claimed


def _finish(k: str, rc: int, now: float, cfg: dict[str, Any]) -> None:
    """Acknowledge success or restore triggers for a fresh scan. Only lock contention means no run took place."""
    with _locked(k) as _:
        rec = _read(k)
        claimed = rec.pop("claim", None)
        if not claimed:
            return
        failures = int(claimed.get("failures") or 0) + int(rc != LOCK_BUSY)
        replaced = claimed.get("generation") and rec.get("generation") and claimed["generation"] != rec["generation"]
        if not rc or replaced or failures >= MAX_FAILURES:
            rec.pop("failures", None)
            _write(k, rec)  # preserve even a trigger delivered while the last attempt was running
            return
        delay = _num(cfg, "retry")
        if rc == LOCK_BUSY:
            if claimed.get("last_run") is None:
                rec.pop("last_run", None)
            else:
                rec["last_run"] = claimed["last_run"]
        else:
            delay = max(1, _num(cfg, "cooldown"), delay) * 2 ** (failures - 1)
        if claimed.get("generation") and not rec.get("pending"):
            rec["generation"] = claimed["generation"]
        elif not claimed.get("generation"):
            rec.pop("generation", None)
        fresh = rec.get("reasons") if rec.get("pending") else {}
        reasons = dict(claimed.get("reasons") or {})
        for r, c in (fresh or {}).items():
            reasons[r] = int(reasons.get(r) or 0) + int(c or 0)
        rec.update(pending=True, first=claimed.get("first", now), last=max(float(rec.get("last") or 0), now),
                   n=int(claimed.get("n") or 0) + (int(rec.get("n") or 0) if rec.get("pending") else 0),
                   reasons=reasons, failures=failures, retry_at=now + delay)
        rec["due"] = rec["retry_at"]
        _write(k, rec)


def _github_hold(path: str, rows: dict[str, dict[str, Any]], now: float | None = None) -> dict[str, float] | None:
    """forge_limit.held() for the GitHub server this workspace's project is on; None when it isn't on GitHub."""
    r = rows.get(path) or {}
    if ((r.get("mr") or {}).get("forge") or r.get("forge")) != "github":
        return None
    import greenlight  # noqa: PLC0415 - heavy, as in ci_settled
    return forge_limit.held(greenlight.forge_host(r.get("project")) or forge_limit.HOST, now)


def _wait_for_reset(k: str, until: float) -> None:
    """Keep a queued micro-tick for when GitHub answers again: run now, it could only fail, and MAX_FAILURES drops it."""
    with _locked(k) as _:
        rec = _read(k)
        if rec.get("pending") and not rec.get("claim"):
            rec["retry_at"] = rec["due"] = max(float(rec.get("retry_at") or 0), until)
            _write(k, rec)


def _top_reason(rec: dict[str, Any]) -> str:
    reasons = rec.get("reasons") or {}
    return max(reasons, key=lambda r: reasons[r]) if reasons else "manual"


def _prune(rec: dict[str, Any], now: float) -> None:
    if not rec.get("pending") and now - float(rec.get("last") or 0) > KEEP_SECS:
        with _locked(rec["key"]) as _:
            if not _read(rec["key"]).get("pending"):
                (qdir() / f"{rec['key']}.json").unlink(missing_ok=True)


def _has_queue_files() -> bool:
    d = qdir()
    if not d.is_dir() or d.is_symlink():
        return False
    try:
        with os.scandir(d) as it:
            return any(not ent.name.startswith(".") and ent.name.endswith(".json") for ent in it)
    except OSError:
        return False


def _drain_entries(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Holding the exclusive drain lock proves any prior claim was abandoned. A surviving child still holds
    orchestrate.lock, so it blocks the next scan as usual."""
    batch = entries()
    for rec in batch:
        if rec.get("claim"):
            _finish(rec["key"], 1, float(rec["last_run"]), cfg)
            rec.update(_read(rec["key"]))
    return sorted(batch, key=lambda e: float(e.get("due") or 0))


def _run_claim(claimed, runner, cfg, reason):
    try:
        with diag.span("microtick", op="run", reason=reason, ws_h=diag.h(claimed["path"]), n=claimed.get("n")) as d:
            if completed := claimed.get("job_done_at"):
                d["wait_secs"] = max(0, time.time() - completed)
            scope = {}
            if gen := claimed.get("generation"):
                import fullsend  # noqa: PLC0415
                if not orchestrator_enabled() or not fullsend.queued_member(claimed["path"], gen):
                    d["status"] = "revoked"
                    return 0
                if runner is run_tick:
                    scope["generation"] = gen
            rc = runner(claimed["path"], _num(cfg, "timeout"), **scope)
            d["rc"] = rc
            return rc
    except Exception:  # noqa: BLE001 - the span recorded the error, other workspaces can still run
        return 1


def run_due(now: float | None = None, runner=None) -> list[dict[str, Any]]:
    """Run every due micro-tick, oldest due first, one at a time. [{key, rc, reason, n}] for each one tried.
    Returns [] at once when another drainer is at it."""
    if not _has_queue_files():
        return []
    runner = runner or run_tick
    cfg, done = config(), []
    with _locked("drain", blocking=False, tries=1) as got:
        if not got:
            return []
        ordered, rows = _drain_entries(cfg), {os.path.realpath(r["path"]): r for r in scanned_rows()}
        for rec in ordered:
            t = time.time() if now is None else now
            if not rec.get("pending"):
                _prune(rec, t)
                continue
            if float(rec.get("due") or 0) > t:
                continue
            if hold := _github_hold(rec["path"], rows, t):
                _wait_for_reset(rec["key"], hold["until"])
                continue
            if orchestrator_busy():  # a scheduled tick is running: everything waits for it
                for e in [e for e in entries() if e.get("pending") and float(e.get("due") or 0) <= t]:
                    if claimed := _claim(e["key"], t):
                        _finish(e["key"], LOCK_BUSY, t, cfg)
                        done.append({"key": e["key"], "rc": LOCK_BUSY, "reason": _top_reason(claimed), "n": claimed.get("n")})
                break
            if not (claimed := _claim(rec["key"], t)):
                continue
            reason = _top_reason(claimed)
            rc = _run_claim(claimed, runner, cfg, reason)
            _finish(rec["key"], rc, time.time() if now is None else now, cfg)
            done.append({"key": rec["key"], "rc": rc, "reason": reason, "n": claimed.get("n")})
    return done


def drain(now: float | None = None, runner=None) -> list[dict[str, Any]]:
    return run_due(now, runner)


def next_due() -> float | None:
    due = [float(e.get("due") or 0) for e in entries() if e.get("pending")]
    return min(due) if due else None


def _wake_finished_jobs() -> None:
    """The watch loop sees simulator/tryout exits quickly. The minute poll catches missed exits."""
    try:
        _check_jobs()
    except Exception as e:  # noqa: BLE001 - job tracking cannot prevent unrelated queue entries from draining
        diag.event("microtick", op="jobs", **diag.failure(e))


def _check_jobs() -> None:
    import guardrails  # noqa: PLC0415
    jobs = [j for r in guardrails._load_watch().values() if (j := r.get("job")) and j.get("waits")]
    if not jobs:
        if not (qdir() / ".jobs.json").exists():
            return
    elif not poll_enabled():
        return
    with _locked("jobs", blocking=False, tries=1) as got:
        if not got:
            return
        prior = _read(".jobs")
        fired = {}
        for job in jobs:
            key = job["generation"]
            if prior.get(key) == job["waits"]:
                fired[key] = job["waits"]
                continue
            for pid in job["waits"]:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    if enqueue(job["path"], "job_done", immediate=True, generation=key):
                        fired[key] = job["waits"]
                    break
                except (OSError, ValueError):
                    continue
        if not fired and prior:
            (qdir() / ".jobs.json").unlink(missing_ok=True)
        elif prior != fired:
            _write(".jobs", fired)


def watch(interval: float = 2.0, once: bool = False) -> None:
    """The local watcher loop: drain due micro-ticks, then sleep until the next one is due (at most `interval`)."""
    while True:
        try:
            _wake_finished_jobs()
            run_due()
        except Exception as e:  # noqa: BLE001 - one bad entry never stops the watcher
            diag.event("microtick", op="watch", **diag.failure(e))
        if once:
            return
        nd = next_due()
        time.sleep(max(0.2, min(interval, (nd - time.time()) if nd else interval)))


def scanned_rows() -> list[dict[str, Any]]:
    """The last scan's workspace rows that have a path, or [] when there's no readable scan."""
    try:
        with open(home() / "last.json", encoding="utf-8") as fh:
            rows = json.load(fh).get("rows") or []
        return [r for r in rows if isinstance(r, dict) and r.get("path")]
    except (OSError, ValueError, AttributeError):
        return []


def poll_enabled() -> bool:
    """config "poll" isn't false, and orchestrator_enabled()."""
    return config().get("poll") is not False and orchestrator_enabled()


def orchestrator_enabled() -> bool:
    """An orchestrator automation (auto.py --orchestrator) is enabled. A micro-tick acts like a scheduled tick, so the poll
    and the answer trigger queue one only where a scheduled tick would run (not after `auto.py edit … --disabled`, the
    app's interval 0, or with an agentic greenlight automation only)."""
    try:
        autos = json.loads((home() / "automations.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    import auto  # noqa: PLC0415 - the scheduler also uses microtick

    return isinstance(autos, dict) and any(
        isinstance(a, dict) and a.get("kind") == "orchestrator" and auto.eligible(name, a)
        for name, a in autos.items()
    )


def _ask_together(items: list[tuple[str, dict[str, Any]]]):
    """ci_settled() with the GitHub PRs of these rows read in one question per repo, not one each."""
    by_repo: dict[str, set[int]] = {}
    for _, r in items:
        mr, project = r.get("mr") or {}, r.get("project")
        if (mr.get("forge") or r.get("forge")) == "github" and mr.get("iid") and project:
            by_repo.setdefault(project, set()).add(int(mr["iid"]))
    live: dict[tuple[str, int], dict[str, Any]] = {}
    for project, iids in by_repo.items():
        if len(iids) > 1:
            import greenlight  # noqa: PLC0415 - heavy, as in ci_settled
            for n, p in greenlight.gh_live(project, iids).items():
                roll = ((p["commits"]["nodes"] or [{}])[0].get("commit") or {}).get("statusCheckRollup") or {}
                ctx = roll.get("contexts") or {}
                if not (ctx.get("pageInfo") or {}).get("hasNextPage"):  # over 100 checks: `gh pr view` reads every page
                    live[project, n] = p | {"statusCheckRollup": ctx.get("nodes") or []}
    return lambda r: ci_settled(r, live.get((r.get("project"), int((r.get("mr") or {}).get("iid") or 0))))


def ci_settled(r: dict[str, Any], live: dict[str, Any] | None = None) -> str | None:
    """The head SHA once the pipeline or GitHub conflict check the row waits on has finished, else None. `live`: the GitHub PR,
    when _ask_together() already read it."""
    import greenlight  # noqa: PLC0415 - heavy (reads config, may call the forge); pane_log imports this module
    mr, project = r.get("mr") or {}, r.get("project")
    if not (mr.get("iid") and project):
        return None
    if (mr.get("forge") or r.get("forge")) == "github":
        if (r.get("next") or {}).get("step") == "no_conflicts":
            p = live or greenlight.gh("pr", "view", str(mr["iid"]), "-R", project, "--json", "mergeable,mergeStateStatus,headRefOid")
            return p.get("headRefOid") if greenlight.gh_conflicts(p) is not None else None
        p = live or greenlight.gh("pr", "view", str(mr["iid"]), "-R", project, "--json", "statusCheckRollup,headRefOid")
        checks = p.get("statusCheckRollup") or []  # CheckRun: status/conclusion (GitHub can leave status!=COMPLETED after conclusion); StatusContext: state
        busy = any(((c.get("status") or "COMPLETED") != "COMPLETED" and not c.get("conclusion"))
                   or c.get("state") in ("PENDING", "EXPECTED") for c in checks)
        return p.get("headRefOid") if checks and not busy else None
    m = greenlight.gl(f"projects/{greenlight.pid(project)}/merge_requests/{mr['iid']}")
    st = (m.get("head_pipeline") or {}).get("status")
    return m.get("sha") if st and st not in greenlight.LIVE_PIPELINE else None  # the set the scan's `ci` owner uses


def _agent_states() -> dict[str, set[str]] | None:
    """{workspace path: its agents' states} from the ADE (every harness), or None when the ADE can't say."""
    try:
        import greenlight  # noqa: PLC0415
        ps = greenlight.orca("worktree", "ps", "--limit", "10000", "--display")["worktrees"]
        ps = ps.values() if isinstance(ps, dict) else ps
        return {w["path"]: {str(a.get("state")) for a in w.get("agents") or []} for w in ps if w.get("path")}
    except Exception as e:  # noqa: BLE001 - the CI half still runs; the scheduled tick still comes
        diag.event("microtick", op="poll", **diag.failure(e))
        return None


def _agent_edges(rows: dict[str, Any], states: dict[str, set[str]], prev: dict[str, Any], now: float, settle: float):
    """([(path, reason)] whose agent stopped working and stayed stopped `settle` s, the paths working now, the paths still
    settling {path: since}). The wait keeps a pause (an agent idle at its prompt on a background shell, #346) from
    reading as finished; one that resumes is dropped."""
    working = sorted(p for p in rows if "working" in states.get(p, ()))
    idle = {p: float(t) for p, t in (prev.get("idle") or {}).items() if p in rows and p not in working}
    idle |= {p: now for p in prev.get("busy") or [] if p in rows and p not in working and p not in idle}
    due = [p for p, t in idle.items() if now - t >= settle]
    out = [(p, "agent_waiting" if "waiting" in states.get(p, ()) else "agent_done") for p in due]
    return out, working, {p: t for p, t in idle.items() if p not in due}


def _check_one_ci(item: tuple[str, dict[str, Any]], settled) -> tuple[str, str | None, Exception | None]:
    p, r = item
    try:
        return p, settled(r), None
    except Exception as e:  # noqa: BLE001 - one forge hiccup never stops the others
        return p, None, e


def _ci_edges(rows: dict[str, Any], prev: dict[str, Any], settled=None) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """([(path, "ci")] for each `ci`-owned row whose pipeline finished at a head not queued for yet, {path: that head})."""
    fired, out = {p: s for p, s in (prev.get("ci") or {}).items() if p in rows}, []
    ci_items: list[tuple[str, dict[str, Any]]] = []
    for p, r in rows.items():
        nxt = r.get("next") or {}
        if nxt.get("owner") != "ci" or (nxt.get("step") == "merge" and "semantic audit" in str(nxt.get("action") or "").lower()):
            fired.pop(p, None)  # not waiting on CI now: when it is again (a retry at the same head), its finish queues
        elif not _github_hold(p, rows):  # held: GitHub can't say before its reset, so nothing is asked or changed
            ci_items.append((p, r))
    settled = settled or _ask_together(ci_items)
    if len(ci_items) > 1:
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
        with ThreadPoolExecutor(max_workers=min(4, len(ci_items))) as pool:
            results = list(pool.map(lambda it: _check_one_ci(it, settled), ci_items))
    else:
        results = [_check_one_ci(it, settled) for it in ci_items]
    for p, sha, err in results:
        if err is not None:
            diag.event("microtick", op="poll", **diag.failure(err))
            continue
        if sha and (rows[p].get("next") or {}).get("step") == "no_conflicts":
            sha = "no_conflicts@" + sha  # The pipeline can finish on the same head between polls.
        if not sha:
            fired.pop(p, None)  # running (again): a re-run at the same head queues once more when it finishes
        elif fired.get(p) != sha:
            fired[p] = sha
            out.append((p, "ci"))
    return out, fired


def forget_ci(path: str | None) -> None:
    """Forget the head poll() last queued a `ci` micro-tick for at `path`: a CI retry re-runs that head, and its finish
    must queue again even if no poll saw it running (a watcher's micro-tick can rescan it `ci`-owned first)."""
    if not path:
        return
    with _locked("poll"):
        prev = _read(".poll")
        if path in (prev.get("ci") or {}):
            prev["ci"].pop(path)
            _write(".poll", prev)


def _reconcile_active_pings(rows: dict[str, dict[str, Any]], busy: list[str], prev_busy: list[str]) -> None:
    """Fast local invalidation when an agent resumes working or local HEAD advances on a workspace with open pings."""
    try:
        import decisions  # noqa: PLC0415
        import greenlight  # noqa: PLC0415
        import ping_validity  # noqa: PLC0415
        open_recs = [r for r in decisions.load() if decisions.is_open(r) and r.get("via") == "ping"]
        if not open_recs:
            return
        open_pings = greenlight.pinged()
        newly_busy = set(busy) - set(prev_busy)
        targets = {p for p in newly_busy if p in rows}
        targets |= {p for p, r in rows.items() if (r.get("next") or {}).get("owner") == "me"}
        for p in sorted(targets):
            ping_validity.reconcile_workspace_fast(
                p, working=(p in newly_busy), open_recs=open_recs, open_pings=open_pings,
            )
    except Exception as e:  # noqa: BLE001 - fast reconciliation never stops microtick polling
        diag.event("microtick", op="reconcile_pings", err=type(e).__name__)
        return


def poll(states: dict[str, set[str]] | None = None, settled=None, now: float | None = None) -> list[tuple[str, str]]:
    """Queue a micro-tick for each scanned workspace whose agent stopped working (and stayed stopped config "settle" s,
    default 120), or whose `ci`-owned pipeline finished. [(path, reason)] queued. auto.py runs it every minute, so the next
    step starts within a few minutes instead of at the next scheduled tick (an average 15 min of a 30 min one)."""
    if not poll_enabled():
        return []
    _wake_finished_jobs()
    cfg, now = config(), time.time() if now is None else now
    with _locked("poll", blocking=False, tries=1) as got:
        if not got:
            return []
        rows, prev = {r["path"]: r for r in scanned_rows()}, _read(".poll")
        if now - float(prev.get("ts") or 0) > POLL_FORGET:  # an old "busy" would fire for agents that stopped long ago
            prev = {"ci": prev.get("ci")}
        prev_busy = list(prev.get("busy") or [])
        states = _agent_states() if states is None else states
        out, busy, idle = ([], prev.get("busy") or [], prev.get("idle") or {}) if states is None else \
            _agent_edges(rows, states, prev, now, _num(cfg, "settle"))
        ci, fired = _ci_edges(rows, prev, settled)
        _write(".poll", {"busy": busy, "idle": idle, "ci": fired, "ts": now if states is not None else prev.get("ts")})
    _reconcile_active_pings(rows, busy, prev_busy)
    for p, reason in out + ci:
        enqueue(p, reason, immediate=True)  # blocking: the poll state already moved on, so a lost enqueue is a lost edge
    return out + ci


def _arg(argv: list[str], name: str, default: str = "") -> str:
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "help"
    if cmd == "enqueue" and len(argv) > 1:
        rec = enqueue(argv[1], _arg(argv, "--reason", "manual"))
        print(json.dumps(rec, indent=1))
        return 0 if rec else 1
    if cmd == "drain":
        print(json.dumps(run_due(), indent=1))
        return 0
    if cmd == "poll":
        try:
            queued = poll()
        except Exception as e:  # noqa: BLE001 - auto.py leaves the draining to this command: drain whatever the poll did
            diag.event("microtick", op="poll", **diag.failure(e))
            queued = []
        print(json.dumps({"queued": queued, "ran": run_due()}, indent=1))
        return 0
    if cmd == "watch":
        with contextlib.suppress(KeyboardInterrupt):
            watch(float(_arg(argv, "--interval", "2")))
        return 0
    if cmd == "list":
        print(json.dumps(entries(), indent=1))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    diag.install("microtick")
    sys.exit(main(sys.argv[1:]))
