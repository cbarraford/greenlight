#!/usr/bin/env python3
"""Greenlight's own automations: Orca-style scheduled agent runs, no Orca needed.

  auto.py list
  auto.py add <name> --schedule "<cron>" --prompt "<text>" [--cwd DIR] [--precheck CMD]
              [--provider claude|codex|agy|opencode|pi|gemini] [--model M] [--effort E] [--timeout MIN]
  auto.py add <name> --schedule "<cron>" --orchestrator [--precheck CMD] [--timeout MIN]
                            # a greenlight run with no LLM session: orchestrate.py tick (adopt, scan, next.cmd,
                            # goal backfill, templated dispatch, cleanup; decide.py only at ambiguous forks)
  auto.py edit <name> --orchestrator | --agentic   # switch an automation between the two
  auto.py edit <name> [any add option] [--enabled | --disabled]
  auto.py rm <name>
  auto.py show <name>       # its JSON
  auto.py run <name>        # now, in the background, skipping the schedule (not the precheck)
  auto.py runs [name]       # last 20 runs
  auto.py tick              # the timer calls this every minute (it also polls for and drains micro-ticks, see microtick.py)
  auto.py watch [--interval S]   # micro-ticks within seconds: drain the queue every S s (default 2) until killed
  auto.py install [--if-missing] # writes and starts the timer (systemd user timer or macOS launchd agent)

Automations live in ~/.greenlight/automations.json, runs in ~/.greenlight/auto/.
Schedules are 5-field cron in the machine's local time (*, */n, a-b, a,b; Sunday=0).
A precheck that exits 1 means "nothing to do": the run is skipped. Any other non-zero exit (greenlight.py precheck's 2:
its scan failed) is a failed run, with the precheck's output as its summary.
The provider (default: the harness --model names, see harness.py, else config agents[0]) runs first; on a usage limit the same prompt goes to the next of config agents.
Model and effort apply to the provider only. Permissions follow harness.py: safe unless that harness has bypass set.
An --orchestrator automation ("kind": "orchestrator") runs orchestrate.py tick instead of an agent; its prompt is optional.
"""
import contextlib
import fcntl
import getpass
import json
import os
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import harness  # noqa: E402
import update  # noqa: E402
from _gl import paths as _paths  # noqa: E402
from _gl import state_io  # noqa: E402
from greenlight import CONFIG, ping, pinged, resolve  # noqa: E402


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def _file() -> Path:
    return globals().get("FILE") or (_state() / "automations.json")


def _dir() -> Path:
    return globals().get("DIR") or (_state() / "auto")


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    if name == "FILE":
        return _paths.state_path("automations.json")
    if name == "DIR":
        return _paths.state_path("auto")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
OPTS = ("schedule", "prompt", "cwd", "precheck", "provider", "model", "effort", "timeout")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}\Z")


def valid_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError(f"invalid automation name: {name!r}")
    return name


def load():
    """Every automation as written; ValueError when the file can't be read, so a save never replaces it with less."""
    f = _file()
    if not f.exists():
        return {}
    try:
        autos = json.loads(f.read_text())
    except ValueError:
        autos = None
    if not isinstance(autos, dict):
        raise ValueError(f"{f} is unreadable: fix or move it")
    return autos


def _text(v, errors="strict"):
    """A string a command can take: no NUL, nothing UTF-8 can't write."""
    try:
        return b"\0" not in v.encode(errors=errors)
    except (AttributeError, UnicodeEncodeError):
        return False


def valid_timeout(minutes):
    """Unset, or whole minutes subprocess can wait: it refuses more than 2**31 ms."""
    if minutes is True or isinstance(minutes, list | dict):  # an empty one is damage, not "unset"
        return False
    try:
        return not minutes or 0 < int(minutes) <= 35791
    except (TypeError, ValueError, OverflowError):
        return False


def valid_provider(value):
    """Unset, or a known coding-agent harness name (or alias, see harness.py)."""
    if value is True or isinstance(value, list | dict):
        return False
    if not value:
        return value in (None, False, "")
    return _text(value) and harness.canonical(value) in harness.H


def _unset_or_text(v, errors="strict"):
    """Text, or null or false for unset. An empty list or object is damage, not "unset"."""
    return v in (None, False) or _text(v, errors)


def faults(a):
    """The fields that keep an entry from running, by name (a hand edit can lose one, or leave a value no run can use)."""
    a = a if isinstance(a, dict) else {}
    orch = a.get("kind") == "orchestrator"  # it has no prompt, and ignores the agent's fields
    return [k for k, ok in (
        ("schedule", valid_cron(a.get("schedule"))),
        ("kind", a.get("kind") in (None, False) or isinstance(a["kind"], str)),
        ("prompt", orch or bool(a.get("prompt")) and _text(a["prompt"])),
        ("cwd", _unset_or_text(a.get("cwd"), "surrogateescape")),  # a folder's name may not be UTF-8
        ("precheck", _unset_or_text(a.get("precheck"))),
        ("provider", orch or valid_provider(a.get("provider"))),
        *((k, orch or _unset_or_text(a.get(k))) for k in ("model", "effort")),
        ("timeout", valid_timeout(a.get("timeout")))) if not ok]


def runnable(a):
    return not faults(a)


def eligible(name, entry):
    return bool(NAME_RE.fullmatch(name)) and diag.automation_on(entry) and runnable(entry)


def run_line(r):
    """One line for a saved run; None for a record that isn't one (torn, hand-edited)."""
    try:
        if not (r["name"] and isinstance(r["name"], str) and type(r["ts"]) in (int, float)):
            return None
        return (f"{time.strftime('%m-%d %H:%M', time.localtime(r['ts']))} {r['name']:24} {str(r.get('status') or '?'):8}"
                f" {str(r.get('engine') or ''):6} {r.get('secs') or 0}s  {str(r.get('summary') or '')[-80:]!r}")
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _ensure_private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def save(autos):
    _ensure_private_dir(_state())
    f = _file()
    tmp = f.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(autos, indent=2))
    tmp.replace(f)


def field(spec, lo, hi):
    out = set()
    for part in spec.split(","):
        if not part:
            raise ValueError(f"empty cron field part in {spec!r}")
        rng, slash, step_s = part.partition("/")
        step = int(step_s) if slash else 1
        if step < 1:
            raise ValueError(f"invalid cron step in {spec!r}")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            bits = rng.split("-")
            if len(bits) != 2:
                raise ValueError(f"invalid cron range in {spec!r}")
            a, b = int(bits[0]), int(bits[1])
        else:
            a = int(rng)
            b = hi if slash else a
        if not (lo <= a <= b <= hi):
            raise ValueError(f"cron value out of bounds in {spec!r}")
        out |= set(range(a, b + 1, step))
    return out


def due(cron, t):
    """Does a 5-field cron match struct_time t (to the minute)?"""
    m, h, dom, mon, dow = cron.split()
    minutes, hours, months = field(m, 0, 59), field(h, 0, 23), field(mon, 1, 12)  # all read, so a bad one fails at any time
    dow_vals = field(dow, 0, 7)
    if 7 in dow_vals:
        dow_vals.add(0)
    ok_dom, ok_dow = t.tm_mday in field(dom, 1, 31), (t.tm_wday + 1) % 7 in dow_vals
    day = (ok_dom and ok_dow) if "*" in (dom, dow) else (ok_dom or ok_dow)  # cron: both restricted → either matches
    return t.tm_min in minutes and t.tm_hour in hours and t.tm_mon in months and day


def valid_cron(cron):
    try:
        due(cron, time.localtime())
    except (AttributeError, TypeError, ValueError):
        return False
    return True


def alive(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        return False
    f = _dir() / f"{name}.pid"
    try:
        pid = int(f.read_text())
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, OverflowError):
        return False


def provider(a):
    return harness.canonical(a.get("provider") or harness.harness_of(a.get("model")) or CONFIG["agents"][0])


def own_model(a, engine):
    """The model id `engine` gets: an id that names this harness (agy:claude-opus-5-5-high) loses its prefix."""
    m = a.get("model")
    return harness.route(m, engine)[1] if m and harness.harness_of(m) in (engine, None) else m


PRECHECK_TIMEOUT: float = 300
AGENT_TIMEOUT_UNIT: float = 60
_KILL_DRAIN_TIMEOUT = 5.0
_KILL_REAP_TIMEOUT = 2.0
_PGRP_POLL_INTERVAL = 0.02


def _owned_groups(root: int, tree: bool, known: set[int]) -> set[int]:
    """The process groups of the run led by `root`: every group in its session (`timeout` and job control make their own),
    and with `tree` those of its live descendants and their sessions too, since agent CLIs run each tool command in a
    session of its own. `known`: the groups found so far; a session's id is its first group's, so what a tool command
    started just before it exited still counts."""
    try:
        listing = subprocess.run(["ps", "-e", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=5).stdout
        rows = [(int(pid), int(parent), int(group)) for pid, parent, group in map(str.split, listing.splitlines())]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {root}
    session = {}
    for pid, _, _ in rows:
        with contextlib.suppress(OSError):  # gone since ps
            session[pid] = os.getsid(pid)
    owned, new = set(), {root} | known
    while new:
        owned |= new
        new = {pid for pid, parent, _ in rows if pid not in owned and (session.get(pid) in owned or tree and parent in owned)}
    return {root, *(group for pid, _, group in rows if pid in owned)}


def _signal_group(group: int, sig: int) -> bool:
    """False once the group is gone (macOS answers EPERM for one that's all zombies)."""
    try:
        os.killpg(group, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _kill_run(root: int, tree: bool, groups: set[int]) -> None:
    """Kill the run, adding each group it finds to `groups`. A group is stopped, then the list is read again until it shows
    nothing new: a command still running could start another group while `ps` reads. An interrupt waits until all are killed."""
    found = {root}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    try:
        for _ in range(10):
            for group in found - groups:
                _signal_group(group, signal.SIGSTOP)
            groups |= found
            found = _owned_groups(root, tree, groups)
            if found <= groups:
                break
    finally:  # whatever happens, nothing stays stopped for ever
        groups |= found
        for group in groups:
            _signal_group(group, signal.SIGKILL)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _reap(p: subprocess.Popen[str], groups: set[int]) -> None:
    """Close the pipes and wait, at most _KILL_REAP_TIMEOUT, until every killed group is gone."""
    for stream in (p.stdin, p.stdout, p.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()
    deadline = time.monotonic() + _KILL_REAP_TIMEOUT
    with contextlib.suppress(subprocess.TimeoutExpired):
        p.wait(timeout=_KILL_REAP_TIMEOUT)
    while any(_signal_group(g, 0) for g in groups) and time.monotonic() < deadline:
        time.sleep(_PGRP_POLL_INTERVAL)


def _decode_timeout_output(exc: subprocess.TimeoutExpired) -> tuple[str, str]:
    out, err = (x.decode(errors="replace") if isinstance(x, bytes) else x or "" for x in (exc.stdout, exc.stderr))
    return out, err


def _run_isolated(cmd, *, timeout, input=None, cwd=None, env=None, shell=False, errors="strict", tree=False):
    """subprocess.run in a session of its own: on a timeout or an interrupt, everything the run still owns (_owned_groups)
    is killed and reaped, within a bound, before this returns. A service that detached itself lives on."""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if input is not None else None, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, cwd=cwd, env=env, shell=shell,  # noqa: S602 - only the owner's own precheck
                         text=True, errors=errors, start_new_session=True)
    try:
        out, err = p.communicate(input, timeout=timeout)
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)
    except UnicodeDecodeError:  # it finished, but its output isn't text: what it left in the background may run on
        raise
    except BaseException as e:
        groups: set[int] = set()
        try:
            _kill_run(p.pid, tree, groups)
            if isinstance(e, subprocess.TimeoutExpired):
                p.universal_newlines = False  # drain bytes: strict decoding would lose all of it over one bad byte
                try:
                    e.stdout, e.stderr = p.communicate(timeout=_KILL_DRAIN_TIMEOUT)
                except subprocess.TimeoutExpired as drain:  # a detached service holds the pipes
                    e.stdout, e.stderr = drain.stdout or e.stdout, drain.stderr or e.stderr
        finally:
            _reap(p, groups)
        raise


def agent(a, engine, log):
    """(text, exit code, tokens): the run's step titles, plain lines and reply, and its diag token fields."""
    own = engine == provider(a)  # a model name only means something to its own harness
    use_model = a.get("_fallback_model", own_model(a, engine) if own else False)
    use_effort = a.get("_fallback_effort", a.get("effort") if own else False)
    try:  # stream JSON, as chat does: the same parsers then give the reply and its tokens
        cmd, text = harness.argv(engine, a["prompt"], model=use_model, effort=use_effort, stream=True)
        import subscriptions  # noqa: PLC0415 - each automation attempt uses its own CLI credentials

        env = subscriptions.child_env({**os.environ, "GREENLIGHT_REQUEST": a["prompt"]}, engine, a.get("_subscription") or "default")
        p = _run_isolated(cmd, input=text, cwd=os.path.expanduser(a.get("cwd") or "~"), env=env, tree=True,
                          errors="replace", timeout=int(a.get("timeout") or 120) * AGENT_TIMEOUT_UNIT)
        out, err, code = p.stdout or "", p.stderr or "", p.returncode
        if harness.cli_never_ran(code, out):
            a["_never_ran_rc"] = code
    except subprocess.TimeoutExpired as e:
        out, err = _decode_timeout_output(e)
        err, code = f"{err}\n[timed out]", 124
    except (ValueError, OSError) as e:  # an unusable harness: unknown, pi without bypass, binary missing
        out, err, code = str(e), "", 127
        a["_never_ran_rc"] = 127 if isinstance(e, FileNotFoundError) else 1
    out, tokens, failed, out_detail = _reply_detail(engine, out)
    err, _, _, err_detail = _reply_detail(engine, err)  # stderr's JSON log lines aren't errors: "HTTP 429" in one is no limit
    code = code or int(failed)
    if code:
        detail = "\n".join(x for x in (out_detail, err_detail) if x)
        if detail:
            a["_error_detail"] = detail
    # the summary, ping and error class come from the end of the text: a failed run's error goes there, else its reply
    out = "\n".join(x.strip() for x in ((out, err) if code else (err, out)) if x.strip())
    log.write(f"$ {engine}\n{out}\n[exit {code}]\n")
    return out, code, tokens


def _reply_detail(engine, raw):
    """A stream-JSON run's output → (readable text, token fields, failed, structured failure detail).
    Never raises: a parser that chokes leaves the raw output and no tokens."""
    try:
        import chat  # here, not at the top: chat imports auto
        norm, lines, final, details = chat.Norm(), [], None, []
    except Exception:
        return raw, {}, False, ""
    failed = False
    for line in raw.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            d = None
        if not isinstance(d, dict):
            lines.append(line)
            continue
        try:
            for e in getattr(norm, engine)(d):
                if e.get("e") == "step":
                    lines.append(f"› {e.get('title', '')}")
                elif e.get("e") == "done":
                    if not e["ok"] and norm.last_error and norm.last_error not in details:
                        details.append(norm.last_error)
                    if final is None:  # the first, as chat.run(): codex's turn.failed repeats an error as a dict
                        final, failed = e.get("text") or "", not e["ok"]
        except Exception:
            continue
    return ("\n".join([*lines, final or norm.text or ""]).strip(),
            {k: v for k, v in chat.tokens(norm).items() if v is not None}, failed, "\n".join(details))


def reply(engine, raw):
    """A stream-JSON run's output → (readable text, token fields, failed). Non-JSON lines (stderr: auth, limits) stay as they are."""
    return _reply_detail(engine, raw)[:3]


def orchestrator(a, log):
    """orchestrate.py tick, logged like an agent run."""
    nonce = uuid.uuid4().hex
    secs = int(a.get("timeout") or 30) * 60
    env = {**os.environ, "GREENLIGHT_TICK_NONCE": nonce, "GREENLIGHT_TICK_TIMEOUT": str(secs)}  # microtick.lock_wait
    p = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "orchestrate.py"), "tick"], text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, env=env)
    try:
        out, _ = p.communicate(timeout=secs)
        code = p.returncode
    except subprocess.TimeoutExpired:
        kill_process_tree(p.pid, nonce=nonce)
        try:
            tail, _ = p.communicate(timeout=5)
        except subprocess.TimeoutExpired as drain:
            if p.poll() is None:
                p.kill()
            tail = drain.output or ""  # a surviving orphan must not hold the scheduler indefinitely
            if isinstance(tail, bytes):
                tail = tail.decode(errors="replace")
        out, code = (tail or "") + "\n[timed out]", 124
    log.write(f"$ orchestrate.py tick\n{out}\n[exit {code}]\n")
    return out, code


def process_start(pid):
    """Process birth identity for verifying a phase marker despite PID reuse."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
    except (OSError, IndexError):
        from _gl import proc as _gl_proc  # noqa: PLC0415

        if birth := _gl_proc.darwin_process_start(pid):
            return birth
        try:
            return subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                                  text=True, timeout=2, check=True).stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None


def kill_process_tree(root, nonce=None):
    """Stop child phase groups before the timed-out tick releases its lock."""
    if root != os.getpgrp():
        try:
            os.killpg(root, signal.SIGSTOP)  # freeze the tick before it can start another phase
        except ProcessLookupError:
            pass
    marker = _state() / f"orchestrator-phase-{root}.pid"
    try:
        record = json.loads(marker.read_text())
        phase = int(record["phase"])
    except (OSError, ValueError, KeyError, TypeError):
        record, phase = {}, None
    descendants = []
    try:
        listing = subprocess.run(["ps", "-e", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=5).stdout
        children: dict = {}
        groups: dict = {}
        for line in listing.splitlines():
            pid, parent, group = map(int, line.split()[:3])
            children.setdefault(parent, []).append(pid)
            groups[pid] = group
        pending = [root]
        while pending:
            pid = pending.pop()
            descendants.append(pid)
            pending.extend(children.get(pid, []))
        targets = [groups[pid] for pid in reversed(descendants) if pid in groups]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        targets = [root]
    verified_birth = phase and record.get("root_start") and record.get("phase_start") and \
        process_start(root) == record["root_start"] and process_start(phase) == record["phase_start"]
    try:
        verified_nonce = bool(verified_birth and phase is not None and nonce and record.get("nonce") == nonce and os.getpgid(phase) == phase)
    except ProcessLookupError:
        verified_nonce = False
    if phase not in descendants and not verified_nonce:
        phase = None  # a stale marker cannot authorize killing a reused process group
    for group in dict.fromkeys([*([phase] if phase else []), *targets, root]):
        if group != os.getpgrp():
            try:
                os.killpg(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    marker.unlink(missing_ok=True)


def _auto_chain(a):
    lead = provider(a)
    primary_model = own_model(a, lead)
    spec = f"{lead}:{primary_model}" if primary_model else lead
    return harness.fallback_chain(spec, a.get("effort"), default=lead, slot="auto",
                                  agents=[*CONFIG["agents"], *(CONFIG.get("harnesses") or {})])


def _run_candidates(a, log):
    import subscriptions  # noqa: PLC0415 - fallback stays on the provider while another plan has quota

    chain = _auto_chain(a)
    candidates, skips = harness.subscription_eligible(chain, record=True, headless=True)
    for reason in skips:
        print(f"Skipping {reason}", file=log)
    rec = {"status": "failed", "engine": chain[0][0], "summary": harness.none_ready(skips)}
    for idx, (keyed, model, effort) in enumerate(candidates):
        engine, sub = subscriptions.split(keyed)
        primary = (engine, model, effort) == chain[0]
        args = {**a, "_subscription": sub, **({} if primary else {"_fallback_model": model, "_fallback_effort": effort})}
        started = time.time()
        out, code, tokens = agent(args, engine, log)
        rec = {"status": "ok" if code == 0 else "failed", "engine": engine, "subscription": sub, "summary": tail(out, 300), **tokens}
        used_model = a.get("model") if primary else model
        if used_model:
            rec["model"] = used_model
        if code == 0:
            harness.clear_limit(keyed, model, started=started)
            break
        err_text = "\n".join(x for x in (out, args.get("_error_detail") or "") if x)
        why = harness.fallback_reason(err_text, returncode=args.get("_never_ran_rc"), stdout="")
        if why == "rate_limit":
            harness.record_limit(keyed, err_text, model=model)
            candidates[idx + 1:], _ = harness.order_by_availability(candidates[idx + 1:])
        if not why or idx + 1 == len(candidates):
            break
        nxt_keyed, nxt_model, _ = candidates[idx + 1]
        nxt_engine = subscriptions.split(nxt_keyed)[0]
        harness.emit_fallback(engine, nxt_engine, nxt_model, why)
    return rec


def execute(name):
    """One run, start to finish: precheck, agent (the next of config agents on a limit), log, record."""
    valid_name(name)
    a = load()[name]
    _ensure_private_dir(_state())
    d = _dir()
    _ensure_private_dir(d)
    lock_file = d / f"{name}.lock"
    pid_file = d / f"{name}.pid"
    with lock_file.open("a+") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        pid_file.write_text(str(os.getpid()))
        try:
            start = time.time()
            logf = _dir() / name / f"{time.strftime('%Y%m%d-%H%M%S')}.log"
            _ensure_private_dir(logf.parent)
            rec = {"name": name, "ts": int(start), "log": str(logf)}
            fd = os.open(logf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as log:
                if a.get("precheck"):
                    # shell on purpose: prechecks are the owner's own commands (`a || b`), like Orca's
                    try:
                        p = _run_isolated(a["precheck"], shell=True, cwd=os.path.expanduser(a.get("cwd") or "~"),  # noqa: S602, S604
                                          timeout=PRECHECK_TIMEOUT)
                        log.write(f"$ precheck: {a['precheck']}\n{p.stdout}{p.stderr}[exit {p.returncode}]\n")
                        if p.returncode:  # 1: nothing to do; anything else: the precheck itself broke
                            rec |= {"status": "skipped" if p.returncode == 1 else "failed",
                                    "summary": tail(p.stdout or p.stderr, 200) or f"precheck exited {p.returncode}"}
                    except subprocess.TimeoutExpired as e:
                        out, err = _decode_timeout_output(e)
                        partial = f"{out}{err}"
                        sep = "\n" if partial and not partial.endswith("\n") else ""
                        log.write(f"$ precheck: {a['precheck']}\n{partial}{sep}[timed out]\n")
                        rec |= {"status": "failed", "summary": "precheck timed out"}
                    except (OSError, ValueError) as e:  # its folder is gone, or its output isn't text
                        log.write(f"$ precheck: {a['precheck']}\n{e}\n")
                        rec |= {"status": "failed", "summary": f"precheck didn't finish: {e}"}
                if "status" not in rec and a.get("kind") == "orchestrator":
                    out, code = orchestrator(a, log)
                    rec |= {"status": "ok" if code == 0 else "failed", "engine": "orchestrator", "summary": tail(out, 300)}
                if "status" not in rec:
                    rec.update(_run_candidates(a, log))
            rec["secs"] = int(time.time() - start)
            if a.get("cwd") and (repo_h := diag.h(diag.repo_of(os.path.expanduser(a["cwd"])))):
                rec["repo_h"] = repo_h  # its repo, hashed: diag.py bench's spend by repo
            diag.event("automation", name_h=diag.h(name), status=rec["status"], engine=rec.get("engine"), model=rec.get("model"),
                       sub_h=diag.h(rec.get("subscription") or "default"),
                       repo_h=rec.get("repo_h"),
                       in_tokens=rec.get("in_tokens"), out_tokens=rec.get("out_tokens"), cost_cents=rec.get("cost_cents"), secs=time.time() - start,
                       msg_class=diag.classify(rec.get("summary", "")) if rec["status"] == "failed" else None)
            with (_dir() / "runs.jsonl").open("a") as fh:
                fh.write(json.dumps(rec) + "\n")
            fail_key = f"@auto-fail:{name}"
            if rec["status"] == "failed":
                ping(
                    f"Automation {name} failed: {tail(rec['summary'], 200)}\nLog: {logf}\nOptions: look into it | ignore",
                    key=fail_key,
                    kind="automation-failed",
                    dedupe=False,
                    meta={"valid_while": {"automation": name, "failed_ts": rec.get("ts") or int(time.time())}},
                )
                if a.get("kind") == "orchestrator":  # a tick that crashed never got to its own check
                    with contextlib.suppress(Exception), diag.span("attention", op="check"):
                        import attention  # noqa: PLC0415
                        attention.check()
            elif rec["status"] == "ok":
                _resolve_fail_ping(name, f"automation {name} succeeded")
        finally:
            pid_file.unlink(missing_ok=True)


def tail(text, n):
    """The last `n` characters of a run's output, from the start of a line or a word: it goes to a person."""
    text = text.strip()
    if len(text) <= n:
        return text
    cut = text[-n:]
    line = cut.find("\n")
    return cut[line:].strip() if 0 <= line < n // 2 else "…" + (cut.partition(" ")[2] or cut)


def spawn(name):
    valid_name(name)
    if alive(name):
        return print(f"{name}: still running, skipped")
    _ensure_private_dir(_state())
    d = _dir()
    _ensure_private_dir(d)
    with (d / "errors.log").open("a") as err:  # a crash before the run log exists lands here
        subprocess.Popen([sys.executable, __file__, "exec", name], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=err)
    print(f"{name}: started")


CATCH_UP = 5  # minutes


def _minutes(last, now):
    """The minutes this tick answers for: each one since the last tick. launchd counts 60 s from start to start, so its ticks
    drift through the minute and step over one now and then, and a busy machine can hold one back."""
    # ponytail: a longer gap (asleep, off) isn't caught up: nobody expects the night's agents to start when a lid opens
    cur = int(now // 60)
    first = int(last // 60) + 1 if last else cur
    return [time.localtime(m * 60) for m in range(first if 0 < cur + 1 - first <= CATCH_UP else cur, cur + 1)]


def sweep_pids():
    """A killed run leaves its pid file. Hold an automation's lock so a concurrent run's fresh pid file isn't removed."""
    for f in diag.dead_pid_files():
        if f.parent == diag.home():
            with contextlib.suppress(OSError):
                f.unlink()
            continue
        with contextlib.suppress(OSError), f.with_suffix(".lock").open("a") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not alive(f.stem):
                f.unlink()


def tick(now=None):
    at, last = time.time() if now is None else now, 0.0
    try:
        _ensure_private_dir(_state())
        d = _dir()
        _ensure_private_dir(d)
        beat = d / "last_tick"  # diag.py doctor: a timer that stopped firing shows as a stale file
        last = beat.stat().st_mtime if beat.exists() else 0.0
        beat.touch()
        os.utime(beat, (at, at))
    except OSError:
        pass  # a heartbeat never stops the tick
    minutes = _minutes(last, at)
    sweep_pids()
    try:
        autos = load()
    except (OSError, ValueError) as e:  # micro-ticks and self-update below don't need it
        diag.event("automation", status="failed", **diag.failure(e))
        autos = {}
    for name, a in autos.items():
        try:
            if eligible(name, a) and any(due(a["schedule"], t) for t in minutes):
                spawn(name)
        except Exception as e:
            diag.event("automation", name_h=diag.h(name), status="failed", **diag.failure(e))
    if not poll_microticks():
        drain_microticks(now)
    deploy_copy(now)


DEPLOY_EVERY = 600  # s between self-update checks (a git fetch each)


def deploy_copy(now=None):
    """config.json "self_update": {"source": <checkout>}: every DEPLOY_EVERY s, `update.py deploy` in the background, so a
    copied skill runs what merged instead of whatever was rsynced last (Full send once ran 9 h on code from before its fixes)."""
    if not (_state() / "config.json").exists():
        return False
    try:
        conf = json.loads((_state() / "config.json").read_text()).get("self_update")
        if not (isinstance(conf, dict) and conf.get("source")):
            return False
        mark, t = _state() / "deploy.mark", time.time() if now is None else now
        if mark.exists() and t - mark.stat().st_mtime < DEPLOY_EVERY:
            return False
        mark.touch()
        subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "update.py"), "deploy"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception as e:  # noqa: BLE001 - a self-update never stops the scheduled tick
        diag.event("update_apply", op="deploy", **diag.failure(e))
        return False


def poll_microticks():
    """`microtick.py poll` in the background: an agent that stopped working or a pipeline that finished queues its workspace's
    micro-tick, and the poll drains the queue itself. False when the poll is off (config "microticks": {"poll": false}, or no
    enabled orchestrator automation: microtick.poll_enabled) or couldn't start."""
    try:
        import microtick
        if not microtick.poll_enabled():
            return False
        subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "microtick.py"), "poll"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception as e:  # noqa: BLE001 - the poll never stops the scheduled tick
        diag.event("microtick", op="poll", **diag.failure(e))
        return False


def drain_microticks(now=None):
    """A micro-tick already due (and no watcher to run it) is drained in the background: minute latency, no watcher needed."""
    try:
        if os.environ.get("GREENLIGHT_NO_MICROTICK") or os.environ.get("PYTEST_CURRENT_TEST"):
            return False  # a test that answers a question must not leave a real tick running behind it
        import microtick
        nd = microtick.next_due()
        if nd is None or nd > (time.time() if now is None else now):
            return False
        subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "microtick.py"), "drain"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception as e:  # noqa: BLE001 - the queue never stops the scheduled tick
        diag.event("microtick", op="drain", **diag.failure(e))
        return False


UNIT = """[Unit]
Description=Greenlight automations tick
[Service]
Type=oneshot
KillMode=process
Environment={env_path}
ExecStart={exe} {path} tick
"""
TIMER = """[Unit]
Description=Run greenlight automations every minute
[Timer]
OnCalendar=*-*-* *:*:00
AccuracySec=1s
[Install]
WantedBy=timers.target
"""
PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>greenlight-auto</string>
  <key>ProgramArguments</key><array><string>{exe}</string><string>{path}</string><string>tick</string></array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>{env_path}</string>{home}</dict>
  <key>StartInterval</key><integer>60</integer>
</dict></plist>
"""


_HOME_CONFLICT = "A timer is already installed for another state folder; run `auto.py tick` for this one from cron."
_SYSTEMD_ERR = ("The timer needs systemd's user services, and `systemctl --user` doesn't work here. Turn systemd on (WSL: "
                "systemd=true under [boot] in /etc/wsl.conf), or have cron run `auto.py tick` every minute.")
LINGER_DIR = Path("/var/lib/systemd/linger")


def _sd_quote(s: object) -> str:
    text = str(s)
    if any(c in text for c in ("\n", "\r", "\0")):
        raise ValueError(f"control char in systemd ExecStart path: {text!r}")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _default_home() -> Path:
    return (Path.home() / ".greenlight").resolve()


def _own_home() -> str:
    """GREENLIGHT_HOME to embed in generated timer units (matching #911 when env or STATE differs from ~/.greenlight)."""
    return str(_state().absolute()) if os.environ.get("GREENLIGHT_HOME") or _state().resolve() != _default_home() else ""


def _plist_home(path: Path) -> str | None:
    """GREENLIGHT_HOME from a launchd plist (XML or binary): '' if unset, None if unreadable."""
    try:
        pl = plistlib.loads(path.read_bytes())
    except Exception:  # noqa: BLE001 - corrupt/unreadable plist: fail closed
        return None
    if not isinstance(pl, dict):
        return None
    env = pl.get("EnvironmentVariables")
    if env is None:
        return ""
    if not isinstance(env, dict):
        return None
    val = env.get("GREENLIGHT_HOME")
    return "" if val is None else val if isinstance(val, str) else None


def _systemd_home(path: Path) -> str | None:
    """GREENLIGHT_HOME from a systemd [Service] section: '' if unset, None if unparseable or EnvironmentFile."""
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    in_service, found = False, ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_service = line == "[Service]"
            continue
        if not in_service or "=" not in line:
            continue
        key, val = (p.strip() for p in line.split("=", 1))
        if key == "EnvironmentFile":
            return None
        if key != "Environment":
            continue
        if not val:
            found = ""
            continue
        try:
            tokens = shlex.split(val)
        except ValueError:
            return None
        for tok in tokens:
            if tok.startswith("GREENLIGHT_HOME="):
                found = tok.split("=", 1)[1].replace("%%", "%")
    return found


def _unit_state_dir(got: str | None) -> Path | None:
    if got is None:
        return None
    return Path(got).expanduser().resolve() if got else _default_home()


def _home_matches(got: str | None) -> bool:
    return _unit_state_dir(got) == _state().resolve()


def _ticking_recently() -> bool:
    tick_file = _dir() / "last_tick"
    with contextlib.suppress(OSError):
        if tick_file.exists() and time.time() - tick_file.stat().st_mtime < 600:
            print("greenlight-auto already ticking")
            return True
    return False


def _restore_files(prev: dict[Path, bytes | None]) -> None:
    for p, old in prev.items():
        if old is None:
            p.unlink(missing_ok=True)
        else:
            p.write_bytes(old)


def _systemd_service_unit() -> str:
    own_home = _own_home()
    env = " ".join(_sd_quote(v) for v in (f"PATH={os.environ.get('PATH', '')}", own_home and f"GREENLIGHT_HOME={own_home}") if v)
    return UNIT.format(exe=_sd_quote(sys.executable), path=_sd_quote(update.stable_script("auto.py", __file__)), env_path=env)


def _install_launchd(if_missing: bool) -> None:
    f = Path.home() / "Library/LaunchAgents/greenlight-auto.plist"
    if if_missing and f.exists():
        if not _home_matches(_plist_home(f)):
            sys.exit(_HOME_CONFLICT)
        if not _paths.own_home():
            print(f"{f} is already there. {_paths.FILES_ONLY}")
            return
        try:
            if subprocess.run(["launchctl", "list", "greenlight-auto"], capture_output=True).returncode == 0:
                print("greenlight-auto already installed")
                return
            subprocess.run(["launchctl", "load", "-w", str(f)], check=True)
        except (OSError, subprocess.CalledProcessError):
            sys.exit(f"Couldn't load the launch agent ({f}).")
        print(f"greenlight-auto launch agent loaded ({f})")
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    prev = {f: f.read_bytes() if f.exists() else None}
    own_home = _own_home()
    # launchd starts with a bare PATH: keep this shell's, so glab/gh/orca and the agents are found
    plist = PLIST.format(exe=xml_escape(sys.executable), path=xml_escape(str(update.stable_script("auto.py", __file__))),
                         env_path=xml_escape(os.environ.get("PATH", "")),
                         home=f"<key>GREENLIGHT_HOME</key><string>{xml_escape(own_home)}</string>" if own_home else "")
    f.write_text(plist)
    if not _paths.own_home():
        print(f"{f} written. {_paths.FILES_ONLY}")
        return
    unloaded = False
    try:
        unloaded = subprocess.run(["launchctl", "unload", str(f)], capture_output=True).returncode == 0
        subprocess.run(["launchctl", "load", "-w", str(f)], check=True)
    except (OSError, subprocess.CalledProcessError):
        _restore_files(prev)
        if unloaded and prev[f] is not None:
            with contextlib.suppress(OSError):
                subprocess.run(["launchctl", "load", "-w", str(f)], capture_output=True)
        sys.exit(f"Couldn't load the launch agent ({f}).")
    print(f"greenlight-auto launch agent loaded ({f})")


def _install_systemd(if_missing: bool) -> None:
    d = Path.home() / ".config/systemd/user"
    svc, tmr = d / "greenlight-auto.service", d / "greenlight-auto.timer"
    if if_missing and svc.exists() and not _home_matches(_systemd_home(svc)):
        sys.exit(_HOME_CONFLICT)
    if if_missing and svc.exists() and tmr.exists():
        if not _paths.own_home():
            print(f"{tmr} is already there. {_paths.FILES_ONLY}")
            return
        try:
            if subprocess.run(["systemctl", "--user", "is-active", "--quiet", "greenlight-auto.timer"],
                              capture_output=True).returncode == 0:
                print("greenlight-auto already installed")
                return
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "--user", "enable", "--now", "greenlight-auto.timer"], check=True)
        except (OSError, subprocess.CalledProcessError):
            sys.exit(_SYSTEMD_ERR)
        print("greenlight-auto.timer enabled")
        return
    d.mkdir(parents=True, exist_ok=True)
    prev: dict[Path, bytes | None] = {}
    if not (if_missing and svc.exists()):
        prev[svc] = svc.read_bytes() if svc.exists() else None
        svc.write_text(_systemd_service_unit())
    if not (if_missing and tmr.exists()):
        prev[tmr] = tmr.read_bytes() if tmr.exists() else None
        tmr.write_text(TIMER)
    if not _paths.own_home():
        print(f"{tmr} written. {_paths.FILES_ONLY}")
        return
    reloaded = False
    try:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        reloaded = True
        subprocess.run(["systemctl", "--user", "enable", "--now", "greenlight-auto.timer"], check=True)
    except (OSError, subprocess.CalledProcessError):  # a container, or WSL without systemd
        _restore_files(prev)
        if reloaded:
            with contextlib.suppress(OSError):
                subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        sys.exit(_SYSTEMD_ERR)
    print("greenlight-auto.timer enabled")
    if not (LINGER_DIR / getpass.getuser()).exists():
        print("It stops when you log out of this machine. To keep it running: loginctl enable-linger")


def _install_timer(if_missing: bool) -> None:
    if if_missing and _ticking_recently():
        return
    (_install_launchd if sys.platform == "darwin" else _install_systemd)(if_missing)


def _forget_tick(unit_home: Path | None) -> None:
    if unit_home is not None:
        with contextlib.suppress(OSError):
            (unit_home / "auto/last_tick").unlink(missing_ok=True)


def _uninstall_launchd() -> None:
    f = Path.home() / "Library/LaunchAgents/greenlight-auto.plist"
    if f.exists():
        unit_home = _unit_state_dir(_plist_home(f))
        if _paths.own_home():
            subprocess.run(["launchctl", "unload", str(f)], capture_output=True)
        f.unlink(missing_ok=True)
        _forget_tick(unit_home)
        print(f"greenlight-auto launch agent removed ({f})")
    else:
        print("greenlight-auto launch agent not installed")
    import tmux_server
    if said := tmux_server.uninstall(f.parent):
        print(said)


def _uninstall_systemd() -> None:
    d = Path.home() / ".config/systemd/user"
    svc, tmr = d / "greenlight-auto.service", d / "greenlight-auto.timer"
    unit_home = _unit_state_dir(_systemd_home(svc)) if svc.exists() else None
    if _paths.own_home():
        with contextlib.suppress(OSError):  # no systemd: only the files are left to remove
            subprocess.run(["systemctl", "--user", "disable", "--now", "greenlight-auto.timer"], capture_output=True)
    if not (svc.exists() or tmr.exists()):
        print("greenlight-auto.timer not installed")
        return
    tmr.unlink(missing_ok=True)
    svc.unlink(missing_ok=True)
    _forget_tick(unit_home)
    if _paths.own_home():
        with contextlib.suppress(OSError):
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    print("greenlight-auto.timer removed")


def _one_editor(fn):
    """Two changes saved together (two switches in Settings, the app and the chat) both stay."""
    def run():
        edits = sys.argv[1:2] in (["add"], ["edit"], ["rm"])
        with state_io.file_lock(_file().with_suffix(".lock"), mode=0o600) if edits else contextlib.nullcontext():
            fn()
    return run


def _resolve_fail_ping(name: str, why: str) -> None:
    fail_key = f"@auto-fail:{name}"
    if fail_key in pinged():
        resolve(fail_key, why)


def _cmd_add_edit(cmd: str, name: str, args: list[str], autos: dict, opt) -> None:
    try:
        valid_name(name)
    except ValueError as e:
        sys.exit(str(e))
    if (cmd == "add") == (name in autos):
        sys.exit(f"{name}: {'already exists' if cmd == 'add' else 'no such automation'}")
    had = autos.get(name)
    on = cmd == "add" or (runnable(had) and diag.automation_on(had))  # a broken one never ran: only --enabled starts it once repaired
    a = (had if isinstance(had, dict) else {}) | {k: opt(k) for k in OPTS if opt(k) is not None} | {"enabled": on}
    if "--enabled" in args or "--disabled" in args:
        a["enabled"] = "--enabled" in args
    if "--orchestrator" in args:
        a["kind"] = "orchestrator"
    elif "--agentic" in args:
        a.pop("kind", None)
    if not a.get("schedule") or not (a.get("prompt") or a.get("kind") == "orchestrator"):
        sys.exit("--schedule and --prompt (or --orchestrator) are required")
    if not valid_cron(a["schedule"]):
        sys.exit(f"{name}: invalid schedule {a['schedule']!r}: use five cron fields, like '0 3 * * *'")
    if not valid_timeout(opt("timeout")):
        sys.exit(f"{name}: invalid timeout {opt('timeout')!r}: use whole minutes, 1 to 35791")
    if not valid_provider(opt("provider")):
        sys.exit(f"{name}: invalid provider {opt('provider')!r}: use one of {', '.join(harness.H)}")
    autos[name] = a
    save(autos)
    if not a["enabled"]:
        _resolve_fail_ping(name, f"automation {name} disabled")
    print(json.dumps({name: a}, indent=2))
    if bad := faults(a):
        print(f"{name} is broken and won't run: check its {', '.join(bad)}", file=sys.stderr)
    elif cmd == "edit" and not runnable(had) and not a["enabled"]:
        print(f"{name} was broken, so it is now off: auto.py edit {name} --enabled turns it on", file=sys.stderr)


@_one_editor
def main():
    args = sys.argv[1:]
    cmd, name = (args or ["list"])[0], (args[1] if len(args) > 1 else None)
    if cmd in ("-h", "--help", "help"):
        print(__doc__.strip())
        return
    if cmd in ("show", "run", "rm", "edit", "add") and not name:
        sys.exit(f"usage: auto.py {cmd} <name>{' --schedule ...' if cmd == 'add' else ''} (see `auto.py --help`)")
    opt = lambda k: args[i + 1] if f"--{k}" in args and (i := args.index(f"--{k}")) + 1 < len(args) else None
    try:
        autos = load() if cmd not in ("tick", "install", "uninstall") else {}  # tick reads it itself, and goes on without it
    except ValueError as e:
        sys.exit(str(e))
    if cmd == "list":
        if not autos:
            print("no automations yet: `auto.py add` makes one (see `auto.py --help`)")
        for n, a in autos.items():
            if bad := faults(a):
                print(f"{n:24} broken: check its {', '.join(bad)} (auto.py show {n})")
                continue
            orch = a.get("kind") == "orchestrator"
            print(f"{n:24} {'on ' if diag.automation_on(a) else 'off'}  {a['schedule']:15} {'tick' if orch else provider(a):8}"
                  f" {'running' if alive(n) else ''}\n    {'orchestrate.py tick' if orch else a['prompt'][:100]}")
    elif cmd in ("add", "edit"):
        assert name is not None
        _cmd_add_edit(cmd, name, args, autos, opt)
    elif cmd == "show":
        a = autos[name] if name in autos else sys.exit(f"{name}: no such automation")
        # the app reads this: an odd "enabled" says what the tick makes of it
        print(json.dumps(a | {"enabled": diag.automation_on(a)} if isinstance(a, dict) and "enabled" in a else a))
    elif cmd == "rm":
        assert name is not None
        autos.pop(name) if name in autos else sys.exit(f"{name}: no such automation")
        save(autos)
        _resolve_fail_ping(name, f"automation {name} removed")
        print(f"removed {name}")
    elif cmd == "run":
        if name not in autos:
            sys.exit(f"{name}: no such automation")
        if bad := faults(autos[name]):
            sys.exit(f"{name} is broken: check its {', '.join(bad)} (auto.py show {name})")
        spawn(name)
    elif cmd == "exec":
        execute(name)
    elif cmd == "runs":
        f = _dir() / "runs.jsonl"
        shown = []
        for line in f.read_text(errors="replace").splitlines() if f.exists() else ():
            with contextlib.suppress(ValueError):
                r = json.loads(line)
                if (text := run_line(r)) and (not name or r["name"] == name):
                    shown.append(text)
        print("\n".join(shown[-20:]) or (f"no runs of {name} yet" if name else "no runs yet"))
    elif cmd == "tick":
        tick()
    elif cmd == "watch":
        import microtick
        with contextlib.suppress(KeyboardInterrupt):
            microtick.watch(float(microtick._arg(sys.argv[2:], "--interval", "2")))
    elif cmd == "install":
        _install_timer("--if-missing" in args)
    elif cmd == "uninstall":
        (_uninstall_launchd if sys.platform == "darwin" else _uninstall_systemd)()
        if not _paths.own_home():
            print(_paths.FILES_ONLY)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    diag.install("auto")
    main()
