#!/usr/bin/env python3
"""Workspaces on the other hosts that run greenlight (#292): Chief sees them on its board and acts on them there.

    peers.py boards [--refresh] [--json] [--all]  every peer's unfinished workspaces (cached PEERS_TTL seconds); in a chat
                                                  window ($GREENLIGHT_ONLY) the text lists only its, --all every one
    peers.py locate <name|path|id>                the peer a workspace lives on (exit 1: none known)
    peers.py run <peer> -- <script> <args…>       an allowlisted greenlight script on the peer, over ssh

Peers are config.json `peers` (ssh host aliases, e.g. ["buildbox"]) plus GREENLIGHT_PEERS (comma-separated; the Mac
app sets its GREENLIGHT_HOST there when Chief runs on the Mac). This host is never its own peer. A peer that doesn't
answer is listed as unreachable, never silently dropped. Nothing here records a host name in diag: counts only.
"""

import concurrent.futures
import contextlib
import json
import math
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import phone_origin
import window_scope
from _gl import state_io
from _gl.config_store import PEER_RE

PEERS_TTL = 120  # seconds a listing is reused; dash.board refreshes it in the background past that
HINT_MAX_AGE = 86400  # a day-old listing still says where a workspace lives; older ones say nothing
SSH = [
    "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
    "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
]
_ERR_REASON = {
    "old": "runs an older greenlight",
    "error": "returned an error",
}
LIST_TIMEOUT = 30
RUN_TIMEOUT = 600
LATE_TICK = 90 * 60  # s without a tick on a host with an automation on, before you're told
REMOTE_SCRIPTS = '"$HOME/.claude/skills/greenlight/scripts"'  # the skill checkout on every host (AGENTS.md); $HOME: the peer's
# ssh's non-login shell finds /usr/bin/python3 on a Mac peer (3.9: can't parse the scripts) and no Homebrew tools. tryout.py's
# dirs, through `env` so a fish login shell runs the line too (it rejects `PATH=…;`)
REMOTE_PATH = 'env PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" '
# What `run` may start on a peer: script -> allowed leading arguments (an empty tuple allows any). Workspace actions
# only: Chief creates workspaces where it runs (greenlight.ELSEWHERE), so `ade worktree create` isn't here.
RUN_OK = {
    "greenlight.py": (("ade", "worktree", "ps"), ("ade", "worktree", "list"), ("ade", "worktree", "set"),
                      ("ade", "worktree", "rm"), ("ade", "agent", "launch"), ("ade", "terminal", "list"),
                      ("ade", "terminal", "read"), ("ade", "terminal", "send"), ("history",), ("note",), ("scan",)),
    "dash.py": (("board",), ("run",)),  # run: `--kind K --saved` (#446); stdin isn't forwarded, so no extra context
    "placement.py": (("list",),),
    "ws_state.py": (("show",), ("brief",), ("top",), ("steward",)),
    "orchestrate.py": ((),),
    "cleanup.py": (("apply", "--rescan"),),
}


def home():
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def here():
    """This machine's short name (greenlight.here(), without importing greenlight: ade_basement imports this module)."""
    return socket.gethostname().split(".")[0].lower()


def _short(h):
    return str(h).split(".")[0].lower()


def _twin(a, b):
    """Two aliases for one host: the same name, or a bare one and its full one (buildbox, buildbox.lan). Two full names, or two IP
    addresses, that only start alike are two hosts."""
    a, b = a.lower(), b.lower()
    return a == b or (_short(a) == _short(b) and not ("." in a and "." in b))


def peers():
    """The configured peers, valid ssh aliases only, this host left out, each once."""
    try:
        conf = json.loads((home() / "config.json").read_text()).get("peers") or []
    except (OSError, ValueError, AttributeError):
        conf = []
    env = [p.strip() for p in os.environ.get("GREENLIGHT_PEERS", "").split(",")]
    out: list[str] = []
    for p in [*(conf if isinstance(conf, list) else []), *env]:
        if isinstance(p, str) and PEER_RE.fullmatch(p) and p != "local" and _short(p) != here() \
                and not any(_twin(p, o) for o in out):
            out.append(p)
    return out


def _cache_path():
    return home() / "peers-cache.json"


def read_cache():
    try:
        c = json.loads(_cache_path().read_text())
        return c if isinstance(c, dict) and isinstance(c.get("peers"), dict) else {"peers": {}}
    except (OSError, ValueError):
        return {"peers": {}}


def _write_cache(c):
    state_io.write_private_atomic(_cache_path(), json.dumps(c), mode=0o600)


@contextlib.contextmanager
def _cache_lock():
    """Exclusive lock around peers-cache.json read-merge-ping-write; yields False if locking failed."""
    with contextlib.ExitStack() as stack:
        locked = False
        try:
            stack.enter_context(state_io.file_lock(_cache_path().with_suffix(".lock"), mode=0o600))
            locked = True
        except OSError as e:
            import diag  # noqa: PLC0415
            diag.event("peers", op="lock", **diag.failure(e))
        yield locked


def _at(entry):
    """Finite float timestamp from a peer cache entry, else 0.0."""
    raw = entry.get("at") if isinstance(entry, dict) else None
    if isinstance(raw, bool) or raw is None:
        return 0.0
    try:
        val = float(raw)
        return val if math.isfinite(val) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _fresh(entry, now):
    """True when a cached peer entry is a dict stamped within PEERS_TTL of `now` (and not future-dated)."""
    return isinstance(entry, dict) and 0 <= now - _at(entry) <= PEERS_TTL


_BOOT_ID: str | None = None


def _boot_id():
    """Stable identifier for the current OS boot (empty if unavailable; only non-empty IDs are cached)."""
    global _BOOT_ID
    if _BOOT_ID:
        return _BOOT_ID
    boot = ""
    with contextlib.suppress(OSError):
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not boot and sys.platform == "darwin":
        with contextlib.suppress(OSError, AttributeError, ValueError):
            import ctypes  # noqa: PLC0415
            fn = ctypes.CDLL(None).sysctlbyname
            fn.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
            fn.restype = ctypes.c_int
            buf = ctypes.create_string_buffer(64)
            size = ctypes.c_size_t(len(buf))
            if fn(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, 0) == 0:
                boot = buf.value.decode("ascii", errors="ignore").strip()
    if boot:
        _BOOT_ID = boot
    return boot


def _mono_ns(entry):
    """Non-negative monotonic nanosecond timestamp from a peer entry, else None."""
    raw = entry.get("mono_ns") if isinstance(entry, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if 0 <= raw < 10**24 else None


def _entry_boot(entry):
    raw = entry.get("boot") if isinstance(entry, dict) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _stamp(entry, at, mono_ns, boot):
    out = {"at": at, **entry}
    if boot:
        out["boot"] = boot
        out["mono_ns"] = mono_ns
    return out


def _prefer_prev(prev, got, now, mono_now, boot):
    """True when `prev` is newer than `got`, using same-boot monotonic ordering with wall-clock fallback."""
    prev_boot, got_boot = _entry_boot(prev), _entry_boot(got)
    prev_mono, got_mono = _mono_ns(prev), _mono_ns(got)
    prev_cur = bool(boot) and prev_boot == boot and prev_mono is not None and prev_mono <= mono_now
    got_cur = bool(boot) and got_boot == boot and got_mono is not None and got_mono <= mono_now
    if prev_cur and got_cur and prev_mono is not None and got_mono is not None:
        return got_mono < prev_mono
    if got_cur and ("boot" in prev or "mono_ns" in prev):
        return False
    if prev_cur and ("boot" in got or "mono_ns" in got):
        return True
    prev_at, got_at = _at(prev), _at(got)
    if prev_at <= 0:
        return False
    if (prev_at > now) != (got_at > now):
        return got_at > now
    return got_at < prev_at


def _merge_peer(prev, got, now, *, mono_now=None, boot=None):
    """Merge a fetched entry with a cached one, preserving newer entries and previously learned hostnames."""
    if not isinstance(prev, dict):
        return got, True
    cur_boot = _boot_id() if boot is None else boot
    cur_mono = time.monotonic_ns() if mono_now is None else mono_now
    keep_prev = _prefer_prev(prev, got, now, cur_mono, cur_boot)
    winner, fallback = (prev, got) if keep_prev else (got, prev)
    if not winner.get("host"):
        learned = _short(str(fallback.get("host") or ""))
        if learned:
            winner = {**winner, "host": learned}
    return winner, not keep_prev


SCOPED_RUNS = {("dash.py", "board")}  # what reads the chat window's pick there too


def remote(script, args):
    """The shell line ssh hands the peer: every argument quoted; only $HOME and $PATH expand there. A read the chat window
    scopes here (SCOPED_RUNS) carries the window's pick ($GREENLIGHT_ONLY), quoted, so the peer keeps to it too."""
    only = os.environ.get("GREENLIGHT_ONLY") if (script, args[0] if args else "") in SCOPED_RUNS else None
    env = f"GREENLIGHT_ONLY={shlex.quote(only)} " if only else ""
    if phone_origin.here():
        env += f"{phone_origin.ENV}=phone "
    return REMOTE_PATH + env + " ".join(["python3", f"{REMOTE_SCRIPTS}/{script}", *map(shlex.quote, args)])


def poke_cleanup():
    """Fire-and-forget `cleanup.py apply --rescan` on each configured peer right after a merge.
    Never blocks the caller; a peer already running a tick skips via rescan_lock()."""
    poked = []
    for host in peers():
        with contextlib.suppress(OSError):
            subprocess.Popen(
                [*SSH, host, remote("cleanup.py", ["apply", "--rescan"])],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            poked.append(host)
    return poked


def _full_send_field(value):
    """Normalized full_send board value: '' for explicit non-membership, non-empty str otherwise; raises on null/bool/container."""
    if value == "":
        return ""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("malformed full_send")
    out = " ".join(str(value).split())
    if not out:
        raise ValueError("malformed full_send")
    return out


def _rows(data):
    """A peer's `dash.py board --all --json` rows, only the fields the board uses, as one-line strings."""
    keys = ("name", "id", "path", "repo", "branch", "project", "ref", "url", "step", "owner", "detail", "agent")
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("no rows")
    one_line = lambda v: " ".join(str(v or "").split())  # noqa: E731 - a peer's text can't add lines to Chief's board
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = one_line(r.get("name"))
        if not name:
            if "full_send" in r and _full_send_field(r["full_send"]):
                raise ValueError("missing name on full_send row")
            continue
        row = {k: one_line(r.get(k)) for k in keys}
        if r.get("source_project"):
            row["source_project"] = one_line(r.get("source_project"))
        row |= {k: "yes" for k in ("parked", "wakes", "stalled") if r.get(k) is True}
        if "full_send" in r:
            row["full_send"] = _full_send_field(r["full_send"])
        out.append(row)
    return out


def _as_text(val):
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val or ""


def _is_old_dash_usage(p):
    """True when a peer's dash.py rejected `board --all --json` with CLI usage (an older greenlight)."""
    if p.returncode not in (1, 2):
        return False
    combined = f"{_as_text(p.stdout)}\n{_as_text(p.stderr)}"
    if "Traceback (" in combined or "can't open file" in combined:
        return False
    return "usage: dash.py" in combined or "dash.py snapshot" in combined


def _parse_board_entry(at, data):
    """Parse a peer's `dash.py board --all --json` dict into a cache entry."""
    if not isinstance(data, dict):
        return {"at": at, "err": "old"}
    has_peers, listed = "peers" in data, data.get("peers")
    has_peer_hosts, peer_hosts = "peer_hosts" in data, data.get("peer_hosts")
    raw_rows = data.get("rows")
    has_inc = "full_send_incomplete" in data
    raw_inc = data["full_send_incomplete"] if has_inc else None
    parsed = _rows(data)
    entry = {
        "at": at, "host": _short(str(data.get("host") or "")), "rows": parsed,
        "peers": [str(x) for x in listed] if isinstance(listed, list) else [],
        "peer_hosts": [str(x) for x in peer_hosts] if isinstance(peer_hosts, list) else [],
    }
    if isinstance(raw_inc, bool):
        entry["incomplete"] = raw_inc
    elif has_inc:
        entry["malformed"] = True
    if ((has_peers and not isinstance(listed, list)) or (has_peer_hosts and not isinstance(peer_hosts, list))
            or (isinstance(raw_rows, list) and any(not isinstance(r, dict) for r in raw_rows))
            or (not parsed and not isinstance(raw_inc, bool))):
        entry["malformed"] = True
    if "tick_age" in data:  # a peer on an older version doesn't say
        entry["tick_age"] = _epoch(data["tick_age"])
    return entry


def fetch(peer):
    """{"at", "rows", "peers"} for one peer, or {"at", "err"}: unreachable (ssh failed), timeout, error (remote command
    failed), or old (its greenlight has no `board --json` yet, or answered something else)."""
    at = time.time()
    mono_ns = time.monotonic_ns()
    boot = _boot_id()
    try:
        p = subprocess.run([*SSH, peer, remote("dash.py", ["board", "--all", "--json"])], capture_output=True,
                           timeout=LIST_TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return _stamp({"err": "timeout"}, at, mono_ns, boot)
    except OSError:
        return _stamp({"err": "unreachable"}, at, mono_ns, boot)
    if p.returncode == 255:
        return _stamp({"err": "unreachable"}, at, mono_ns, boot)
    if p.returncode != 0:
        return _stamp({"err": "old" if _is_old_dash_usage(p) else "error"}, at, mono_ns, boot)
    try:
        # one line of JSON, the last printed: a peer's .bashrc may print its own (even non-UTF-8) before it
        out = p.stdout if isinstance(p.stdout, bytes) else (p.stdout or "")
        sep = b"\n" if isinstance(out, bytes) else "\n"
        return _stamp(_parse_board_entry(at, json.loads(out.rstrip().rpartition(sep)[2])), at, mono_ns, boot)
    except (ValueError, TypeError):
        return _stamp({"err": "old"}, at, mono_ns, boot)


def _late(got):
    raw = got.get("tick_age") if isinstance(got, dict) else None
    return isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= LATE_TICK


def _told_by_another(peer, got, known):
    """Whether another host that ticks and lists this late one tells you, as its name comes before ours: one ping, not one per watcher."""
    names = {_short(peer), _short(got.get("host") or peer)}
    for q, g in known.items():
        if q == peer or not isinstance(g, dict) or _short(g.get("host") or q) >= here():
            continue
        age = g.get("tick_age")
        if not (isinstance(age, (int, float)) and not isinstance(age, bool) and math.isfinite(age)) or age >= LATE_TICK:
            continue
        raw_listed, raw_hosts = g.get("peers"), g.get("peer_hosts")
        listed = raw_listed if isinstance(raw_listed, list) else []
        hosts = raw_hosts if isinstance(raw_hosts, list) else []
        if names & {_short(x) for x in (*listed, *hosts)}:
            return True
    return False


def _reconcile_peer(p, marker, recs, sent_ids, told, fresh, known, decisions_mod):
    """Reconcile one pending peer entry; returns 'drop', 'keep', or 'retire'."""
    key = f"@timer:{p}"
    if marker == "resolve":
        if any(r.get("key") == key and decisions_mod.is_open(r) for r in recs):
            return "retire"
        told.discard(p)
        return "drop"
    matched = [r for r in recs if r.get("key") == key and r.get("timer_token") == marker]
    if any(r.get("id") in sent_ids or r.get("answer") is not None for r in matched):
        told.add(p)
        return "drop"
    has_open_undelivered = any(
        r.get("key") == key and r.get("timer_token") and decisions_mod.is_open(r) and r.get("id") not in sent_ids
        for r in recs
    )
    if has_open_undelivered:
        got = fresh.get(p)
        if not (isinstance(got, dict) and "tick_age" in got):
            return "keep"
        if not _late(got) or _told_by_another(p, got, known):
            return "retire"
        return "drop"
    return "drop"


def _reconcile_pending(pending, told, fresh, known):
    """Reconcile interrupted timer pings/resolves against decisions + outbox; returns peers with open alerts to retire."""
    if not pending:
        return []
    import decisions  # noqa: PLC0415
    recs = [r for r in decisions.load() if isinstance(r, dict)]
    sent_ids = {e.get("record") for e in _gl().outbox_events() if isinstance(e, dict) and e.get("record") and "text" in e}
    retire = []
    for p, marker in list(pending.items()):
        action = _reconcile_peer(p, marker, recs, sent_ids, told, fresh, known, decisions)
        if action == "drop":
            pending.pop(p, None)
        elif action == "retire":
            retire.append(p)
    return retire


def _plan_ticks(fresh, known, told, skip=()):
    """Return `(to_resolve, to_ping)` for peer timer state changes without mutating `told`."""
    to_resolve, to_ping = [], []
    for p, got in fresh.items():
        if p in skip or "tick_age" not in got or (p in told) == _late(got):
            continue
        if p in told:
            to_resolve.append(p)
        elif not _told_by_another(p, got, known):
            to_ping.append((p, got))
    return to_resolve, to_ping


def _apply_ticks(to_resolve, to_ping, markers, told, remaining):
    """Deliver planned timer resolves/pings, updating `told` and `remaining` after each completed side effect."""
    for p in to_resolve:
        _gl().resolve(f"@timer:{p}", f"{p} ticks again, or has no automation on")
        told.discard(p)
        remaining.pop(p, None)
    for p, got in to_ping:
        _gl().ping(f"{got.get('host') or p} hasn't run its automations for {got['tick_age'] / 3600:.3g} h, though one is on: nothing "
                   "moves there until its timer runs again. On it, `diag.py doctor` says what's wrong and `auto.py install` "
                   "starts the timer.\nOptions: look into it | ignore", key=f"@timer:{p}", kind="automation-failed",
                   dedupe=False, meta={"timer_token": markers[p]})
        told.add(p)
        remaining.pop(p, None)


def _load_tick_state(disk):
    was = disk.get("told")
    told = {p for p in was if isinstance(p, str)} if isinstance(was, list) else set()
    raw = disk.get("pending")
    pending = {p: t for p, t in raw.items() if isinstance(p, str) and isinstance(t, str) and t} if isinstance(raw, dict) else {}
    return told, pending


def _save_cache(saved_peers, told, pending):
    payload = {"peers": saved_peers, "told": sorted(told)}
    if pending:
        payload["pending"] = dict(sorted(pending.items()))
    try:
        _write_cache(payload)
        return True
    except OSError as e:
        import diag  # noqa: PLC0415
        diag.event("peers", op="cache", **diag.failure(e))
        return False


def _gl():
    import greenlight  # noqa: PLC0415 - here: it's large, and only a host that stopped or came back needs it
    return greenlight


def _run_tick_phase(saved_peers, told_set, pending, to_resolve, to_ping, *, resolve_only=()):
    """Persist pending markers, deliver resolves/pings, and commit updated tick state. Returns True if final save succeeded."""
    new_pending = {p: "resolve" for p in to_resolve} | {p: secrets.token_hex(8) for p, _ in to_ping}
    all_resolve = [*to_resolve, *resolve_only]
    staged = pending | new_pending
    if not _save_cache(saved_peers, told_set, staged):
        return False
    if not (all_resolve or to_ping):
        return True
    remaining = dict(staged)
    try:
        with contextlib.redirect_stdout(sys.stderr):  # what a ping prints isn't this listing
            _apply_ticks(all_resolve, to_ping, new_pending, told_set, remaining)
    except Exception as e:  # noqa: BLE001 - a ping that can't be sent never stops the listing
        import diag  # noqa: PLC0415
        diag.event("peers", op="ticks", **diag.failure(e))
    pending.clear()
    pending.update(remaining)
    return _save_cache(saved_peers, told_set, pending)


def _commit_boards(ps, got):
    """Lock peers-cache.json, merge fresh fetches without regressing newer entries, persist before pinging, and check timers."""
    with _cache_lock() as locked:
        disk = read_cache()
        now = time.time()
        mono_now = time.monotonic_ns()
        boot = _boot_id()
        disk_peers = disk["peers"]
        merged = dict(disk_peers)
        fresh = {}
        for p, entry in got.items():
            best, is_fresh = _merge_peer(disk_peers.get(p), entry, now=now, mono_now=mono_now, boot=boot)
            merged[p] = best
            if is_fresh:
                fresh[p] = best
        if not locked:
            return merged
        told_set, pending = _load_tick_state(disk)
        known = {p: g for p, g in merged.items() if p in ps and isinstance(g, dict)}
        to_resolve, to_ping, retire = [], [], []
        try:
            retire = _reconcile_pending(pending, told_set, fresh, known)
            if fresh:
                to_resolve, to_ping = _plan_ticks(fresh, known, told_set, skip=pending)
        except Exception as e:  # noqa: BLE001 - a timer check error never stops the listing
            import diag  # noqa: PLC0415
            diag.event("peers", op="ticks", **diag.failure(e))
        saved_peers = {p: merged[p] for p in merged if p in ps}
        if _run_tick_phase(saved_peers, told_set, pending, to_resolve, to_ping, resolve_only=retire):
            follow_fresh = {p: fresh[p] for p in retire if p in fresh and p not in pending and p not in told_set and _late(fresh[p])}
            if follow_fresh:
                try:
                    _, follow_ping = _plan_ticks(follow_fresh, known, told_set)
                except Exception as e:  # noqa: BLE001 - a timer check error never stops the listing
                    import diag  # noqa: PLC0415
                    diag.event("peers", op="ticks", **diag.failure(e))
                    follow_ping = []
                if follow_ping:
                    _run_tick_phase(saved_peers, told_set, pending, [], follow_ping)
        return merged


def boards(refresh=False):
    """{peer: {"at", "rows"} | {"at", "err"}} for every peer, from the cache when it's under PEERS_TTL old."""
    ps = peers()
    cache = read_cache()["peers"]
    now = time.time()
    stale = [p for p in ps if refresh or not _fresh(cache.get(p), now)]
    if stale:
        import diag  # noqa: PLC0415 - here: dash.board imports this module on every board
        with diag.span("peers", op="boards") as sp, concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            got = dict(zip(stale, pool.map(fetch, stale)))
            sp.update(n=len(stale), unreachable=sum("err" in g for g in got.values()))
        cache = _commit_boards(ps, got)
    return {p: cache[p] for p in ps if isinstance(cache.get(p), dict)}


def peer_hosts():
    """Short hostnames of configured peers learned from cached board fetches (resolves SSH aliases != hostnames)."""
    ps = set(peers())
    cache = read_cache()["peers"]
    return sorted({h for p, g in cache.items() if p in ps and isinstance(g, dict) and (h := _short(str(g.get("host") or "")))})


def _epoch(value):
    """Non-negative integer timestamp (bounded length so huge strings cannot crash int()), or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value < 10**18 else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def _pr_ident(url, project, ref, extra_project=""):
    """Normalized (url, projects, ref) for cross-host PR matching across URL-only and project+ref rows."""
    from urllib.parse import urlsplit  # noqa: PLC0415
    u_raw = str(url or "").strip()
    norm_url = u_proj = u_ref = ""
    if u_raw and not any(ch.isspace() for ch in u_raw):
        try:
            u = urlsplit(u_raw)
            port = u.port
        except ValueError:
            u, port = None, None
        if u and u.scheme in ("http", "https") and u.hostname and not u.netloc.endswith(":") and not u.query and not u.fragment:
            m = re.fullmatch(r"/([^/]+(?:/[^/]+)+?)/(?:(?:-/)?(merge_requests)|(pull))/([0-9]+)/?", u.path)
            if m:
                scheme = u.scheme.casefold()
                default_port = 443 if scheme == "https" else 80
                host = f"{u.hostname.casefold()}:{port}" if port and port != default_port else u.hostname.casefold()
                kind = "merge_requests" if m.group(2) else "pull"
                u_proj, u_ref = m.group(1).casefold(), ("!" if m.group(2) else "#") + m.group(4)
                norm_url = f"{scheme}://{host}/{u_proj}/{kind}/{m.group(4)}"
    projs = {p for p in (u_proj, str(project or "").strip().casefold(), str(extra_project or "").strip().casefold()) if p}
    norm_ref = u_ref or str(ref or "").strip()
    return norm_url, projs, norm_ref


def valid_pr_url(url):
    """True when `url` parses as a canonical GitHub/GitLab PR/MR URL."""
    return bool(_pr_ident(url, "", "")[0])


def _same_pr(row, url, project, ref):
    a_url, a_projs, a_ref = _pr_ident(row.get("url"), row.get("project"), row.get("ref"), row.get("source_project"))
    b_url, b_projs, b_ref = _pr_ident(url, project, ref)
    if a_url and b_url:
        return a_url == b_url
    return bool(a_projs and b_projs and (a_projs & b_projs) and a_ref and a_ref == b_ref)


def has_live_copy(row, boards_map):
    """True when a peer's last board has this workspace (its PR, or its name in the same project) and not parked there, or parked and
    about to come back (parking.wakes) on a host before this one by name: of two copies that need you, one host's comes back."""
    mr, project = row.get("mr") or {}, str(row.get("project") or "")
    ref = str(mr.get("ref") or "")
    return any(
        (not (r.get("step") == "parked" or r.get("parked")) or r.get("wakes") and _short(str(got.get("host") or p)) < here())
        and (_same_pr(r, mr.get("web_url") or "", project, ref) or bool(project) and (r.get("name"), r.get("project")) == (row.get("name"), project))
        for p, got in boards_map.items() for r in got.get("rows") or ())


def _valid_driver_row(row):
    """True when a cached or fetched peer board row has valid full_send shape and a name if active."""
    if not isinstance(row, dict) or "full_send" not in row:
        return False
    try:
        fs = _full_send_field(row["full_send"])
    except ValueError:
        return False
    return not fs or bool(" ".join(str(row.get("name") or "").split()))


def driver(url, since=None, *, refresh=False, project="", ref="", boards_map=None):
    """Which peer keeps this host off a Full send PR: (peer, "drives"), or (peer, "unreachable" | "old" | "error" | "incomplete")
    when one can't say, or None when the PR is this host's. since: when this host took it (None: it's only about to).
    A peer that can't see this host never knows to yield, so this one does. Between two that list each other the earlier handoff wins."""
    unknown = None
    # A listing is up to PEERS_TTL old, so a handoff within it can overlap one tick; the push gate asks afresh.
    ours_at = _epoch(since)
    ident = bool(url or (project and ref))
    all_boards = boards(refresh) if boards_map is None else boards_map
    for p, got in all_boards.items() if ident else ():
        rows = got.get("rows")
        listed = got.get("peers")
        peer_hosts = got.get("peer_hosts")
        inc = got.get("incomplete")
        if (got.get("malformed") or not isinstance(rows, list)
                or (listed is not None and not isinstance(listed, list))
                or (peer_hosts is not None and not isinstance(peer_hosts, list))
                or (inc is not None and not isinstance(inc, bool))
                or (not rows and not isinstance(inc, bool))
                or any(not _valid_driver_row(r) for r in rows)):
            err = got.get("err")
            state = "old" if rows is not None or err == "old" else ("error" if err == "error" else "unreachable")
            unknown = unknown or (p, state)
            continue
        theirs_all = [r["full_send"] for r in rows if r["full_send"] != "" and _same_pr(r, url, project, ref)]
        if theirs_all:
            seen = set(map(_short, [*(listed or []), *(peer_hosts or [])]))
            sees_us = here() in seen
            peer_host = _short(str(got.get("host") or p))
            if (ours_at is None or not sees_us
                    or any((their_at := _epoch(t)) is None or (their_at, peer_host) <= (ours_at, here()) for t in theirs_all)):
                return p, "drives"
        if inc:
            unknown = unknown or (p, "incomplete")
    return unknown


def refresh_later():
    """A stale or missing listing refreshed in the background (dash.board never waits on ssh); one at a time."""
    ps = peers()
    cache = read_cache()["peers"]
    now = time.time()
    if not ps or all(_fresh(cache.get(p), now) for p in ps):
        return
    mark = home() / "peers-refresh.mark"
    try:
        if 0 <= now - mark.stat().st_mtime < LIST_TIMEOUT + 10:
            return
    except OSError:
        pass
    try:
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()
        subprocess.Popen([sys.executable, os.path.realpath(__file__), "boards", "--refresh", "--quiet"],  # noqa: S603 - our own script
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def cached_rows():
    """Every configured peer's rows from its last listing (no ssh): what a chat window's projects are checked against."""
    cache = read_cache()["peers"]
    return [r for p in peers() if isinstance(cache.get(p), dict) for r in cache[p].get("rows") or [] if isinstance(r, dict)]


def board_lines(only=None):
    """The board's lines for other hosts' workspaces, from the cache only (no ssh): each like a local line, ending
    `· lives on <peer>`, then one `(<peer> unreachable: …)` line per peer that didn't answer. only: the window's scope,
    as dash.board takes it ({"paths", "repos"} or a list of paths); None: every workspace."""
    ps = peers()
    if not ps:
        return []
    refresh_later()
    cache = read_cache()["peers"]
    scope = window_scope.window_only(only) if only is not None else None
    lines = []
    for p in ps:
        got = cache.get(p)
        if not isinstance(got, dict):
            lines.append(f"({p}: not listed yet; `python3 {Path(__file__).resolve()} boards` lists its workspaces)")
            continue
        if err := got.get("err"):
            reason = _ERR_REASON.get(err, "unreachable") if isinstance(err, str) else "unreachable"
            lines.append(f"({p} {reason}: its workspaces aren't listed)")
            continue
        for r in got.get("rows") or []:
            if scope is not None and not window_scope.in_window(r, scope):
                continue
            ref = f"[{r['ref']}]({r['url']})" if r["ref"] and r["url"].startswith("https://") else r["ref"] or "no MR"
            lines.append(f"- {r['name']} ({ref}, {r['project']}): {r['step']} · on {r['owner']} · {r['detail'][:110]}"
                         + (" · agent working" if r["agent"] == "working" else "") + f" · lives on {p}")
    return lines


def locate(key):
    """The peer whose last listing (under HINT_MAX_AGE old) has a workspace named, at or with id `key`, else None."""
    key = str(key or "").removeprefix("id:").removeprefix("path:")
    if not key:
        return None
    cache = read_cache()["peers"]
    for p in peers():
        got = cache.get(p)
        if isinstance(got, dict) and time.time() - _at(got) < HINT_MAX_AGE:
            if any(key in (r.get("name"), r.get("path"), r.get("id")) for r in got.get("rows") or []):
                return p
    return None


def hint(key):
    """What a "no workspace" error adds: where it lives when a peer has it, a pointer to the peers when there are some."""
    try:
        if p := locate(key):
            return (f": it lives on {p}, not here ({here()}); act on it there with "
                    f"`python3 {Path(__file__).resolve()} run {p} -- <script> <args>`")
        if ps := peers():
            return f" on this host ({here()}); `python3 {Path(__file__).resolve()} boards` lists {', '.join(ps)}'s"
    except Exception:  # noqa: BLE001 - the error it decorates matters more than the hint
        pass
    return ""


def allowed(script, args):
    """None when RUN_OK lets the peer run `script args`, else why not."""
    if script not in RUN_OK:
        return f"{script} isn't one peers.py runs on a peer (only {', '.join(sorted(RUN_OK))})"
    if not any(tuple(args[:len(pre)]) == pre for pre in RUN_OK[script]):
        firsts = sorted(" ".join(pre) for pre in RUN_OK[script])
        return f"{script} {' '.join(args[:3])} isn't allowed on a peer (only: {'; '.join(firsts)})"
    return None


def run(peer, script, args):
    """The allowlisted script on the peer, its output passed through; the exit code is ssh's (255: ssh failed)."""
    if peer not in peers():
        print(f"{peer} isn't a peer: config.json `peers` lists them ({', '.join(peers()) or 'none'})", file=sys.stderr)
        return 2
    if why := allowed(script, args):
        print(why, file=sys.stderr)
        return 2
    import diag  # noqa: PLC0415
    with diag.span("peers", op="run") as sp:
        try:
            rc = subprocess.run([*SSH, peer, remote(script, args)], timeout=RUN_TIMEOUT, stdin=subprocess.DEVNULL).returncode
        except subprocess.TimeoutExpired:
            print(f"{peer} didn't finish in {RUN_TIMEOUT} s", file=sys.stderr)
            rc = 124
        sp.update(rc=rc)
    if rc == 255:
        print(f"ssh to {peer} failed: it's unreachable, or needs a key ssh can use without asking", file=sys.stderr)
    return rc


def _print_boards(got, every=False):
    """The listing as text; in a chat window ($GREENLIGHT_ONLY) only its workspaces, unless `every` (--all). A malformed
    pick lists every one, as before there was a window here."""
    try:
        scope = window_scope.window_only(False if every else None)
    except ValueError:
        scope = None
    for p, b in got.items():
        if b.get("err"):
            print(f"{p}: {b['err']}")
            continue
        rows = [r for r in b["rows"] if scope is None or window_scope.in_window(r, scope)]
        hidden = len(b["rows"]) - len(rows)
        print(f"{p} ({len(rows)} unfinished" + (f"; {hidden} outside this window: --all lists them" if hidden else "") + "):")
        for r in rows:
            print(f"- {r['name']} ({r['ref'] or 'no MR'}, {r['project']}): {r['step']} · on {r['owner']} · {r['path']}")


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    cmd = a[0] if a else "boards"
    if cmd == "boards" and set(a[1:]) <= {"--refresh", "--json", "--quiet", "--all"}:
        got = boards(refresh="--refresh" in a)
        if "--quiet" not in a:
            print(json.dumps(got, indent=1)) if "--json" in a else _print_boards(got, every="--all" in a)
            if not got:
                print("no peers: add ssh host aliases to config.json `peers`", file=sys.stderr)
        return 0
    if cmd == "locate" and len(a) == 2:
        p = locate(a[1])
        print(p or f"{a[1]} isn't on any peer's last listing")
        return 0 if p else 1
    if cmd == "run" and len(a) >= 4 and a[2] == "--":
        return run(a[1], a[3], a[4:])
    print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    import diag
    diag.install("peers")
    sys.exit(main())
