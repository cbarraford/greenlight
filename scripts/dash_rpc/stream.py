"""Long-lived ``dash.py stream`` loop, wakeup/poke handling, and hook-relay integration."""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import time
from typing import Any

from dash_rpc.admin import oops
from dash_rpc.page_design import record
from dash_rpc.snapshot import DisplayFrame, _remember_board_agents, live_agents, snapshot
from dash_rpc.source import DashDataSource, bind_source, current_source, resolve, sync_dash_attr
from dash_rpc.trees import trees_payload
from dashboard_stream import (
    basement_digest as _basement_digest,  # noqa: F401
    encode_delta_frame as _encode_delta_frame,
    frame_digest as _frame_digest,  # noqa: F401
    next_rev as _next_rev,
    stream_state as _stream_state,
)

_STREAM_DROP = frozenset({"overlaps", "overlap_counts"})

_poked = False
_WAKE_R: int | None = None
_POKE_FD: int | None = None
_RELAY_SOCK: Any = None
_RELAY_EVENTS: list[dict[str, Any]] = []
_RELAY_LAST: dict[tuple[str, str, str], float] = {}


def _stream_snapshot(s: Any) -> Any:
    """``s`` with its pucks rebuilt without ``_STREAM_DROP``'s fields."""
    if isinstance(s, dict) and isinstance(s.get("pucks"), list):
        s["pucks"] = [{k: v for k, v in p.items() if k not in _STREAM_DROP} if isinstance(p, dict) else p for p in s["pucks"]]
    return s


def _frame(with_trees: bool, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """One stream line; with ``with_trees``, carries Basement's sidebar as ``basement``."""
    with bind_source(source):
        snap_fn = resolve("snapshot", snapshot, source=source)
        if not with_trees:
            return _stream_snapshot(snap_fn())
        at = time.time()
        frame = DisplayFrame(source=source or current_source())
        live = resolve("live_agents", live_agents, source=source)(frame=frame)
        _remember_board_agents(live, at)
        board = _stream_snapshot(snap_fn(live=live, frame=frame))
        try:
            listings = {"native": [w for w, _ in live.values()]}
            tp_fn = resolve("trees_payload", trees_payload, source=source)
            board["basement"] = tp_fn(listings, at, frame=frame, board=board)
        except Exception as e:
            resolve("oops", oops, source=source)(["stream"], e)
        return board


def _poke(*_: Any) -> None:
    global _poked
    _poked = True


def poke_streams() -> None:
    """Send SIGUSR1 to this user's running ``dash.py stream`` processes."""
    with contextlib.suppress(Exception):
        ps = subprocess.run(["ps", "-axo", "pid=,uid=,command="], capture_output=True, text=True, timeout=5).stdout
        for pid, uid, cmd in (r.split(None, 2) for r in ps.splitlines() if len(r.split(None, 2)) == 3):
            argv = cmd.split()
            if (
                int(uid) == os.getuid()
                and os.path.basename(argv[0]).startswith("python")
                and len(argv) > 2
                and argv[1].endswith("dash.py")
                and argv[2] == "stream"
            ):
                os.kill(int(pid), signal.SIGUSR1)


def _take_stdin() -> int | None:
    try:
        fd = os.dup(0)
    except OSError:
        return None
    try:
        null = os.open(os.devnull, os.O_RDONLY)
    except OSError:
        os.close(fd)
        return None
    os.dup2(null, 0)
    os.close(null)
    return fd


def _give_stdin(fd: int | None) -> None:
    if fd is not None:
        with contextlib.suppress(OSError):
            os.dup2(fd, 0)
        with contextlib.suppress(OSError):
            os.close(fd)


def _set_poke_fd(fd: int | None) -> None:
    global _POKE_FD
    _POKE_FD = fd
    sync_dash_attr("_POKE_FD", fd)


def _set_relay_sock(sock: Any) -> None:
    global _RELAY_SOCK
    _RELAY_SOCK = sock
    sync_dash_attr("_RELAY_SOCK", sock)


def _woken(ready: list[int], *, source: DashDataSource | None = None) -> bool:
    import hook_relay  # noqa: PLC0415

    poke_fd = resolve("_POKE_FD", _POKE_FD, source=source)
    relay_sock = resolve("_RELAY_SOCK", _RELAY_SOCK, source=source)
    poked = False
    for fd in ready:
        if relay_sock is not None and fd == relay_sock.fileno():
            events = hook_relay.receive(relay_sock)
            now = time.monotonic()
            if len(_RELAY_LAST) > 512:
                _RELAY_LAST.clear()
            for ev in events:
                key = ev["ws"], ev["session"], ev["event"]
                if ev["event"] == "artifact" or now - _RELAY_LAST.get(key, -1e9) >= 0.25:
                    _RELAY_EVENTS.append(ev)
                    _RELAY_LAST[key] = now
                    poked = True
            continue
        try:
            data = os.read(fd, 256)
        except OSError:
            data = b""
        if fd == poke_fd:
            if data:
                poked = True
            else:
                _set_poke_fd(None)
    return poked


def _nap(every: float, *, source: DashDataSource | None = None) -> None:
    global _poked
    end = time.monotonic() + every
    while not _poked:
        rem = end - time.monotonic()
        if rem <= 0:
            break
        poke_fd = resolve("_POKE_FD", _POKE_FD, source=source)
        relay_sock = resolve("_RELAY_SOCK", _RELAY_SOCK, source=source)
        fds = [fd for fd in (_WAKE_R, poke_fd, relay_sock.fileno() if relay_sock else None) if fd is not None]
        wait = rem if _WAKE_R is not None else min(0.1, rem)
        if not fds:
            time.sleep(wait)
            continue
        try:
            ready, _, _ = select.select(fds, [], [], wait)
        except InterruptedError:
            continue
        except (OSError, ValueError):
            time.sleep(min(0.1, rem))
            continue
        if _woken(ready, source=source):
            break
    _poked = False


def _queue_relay_events(pending: dict[tuple[str, str], dict[str, Any]], received: list[dict[str, Any]]) -> None:
    for ev in received:
        pending[(ev["session"], ev["event"])] = ev | {"seen": time.time()}


def _relay_frame(s: dict[str, Any], pending: dict[tuple[str, str], dict[str, Any]], seen: dict[str, str]) -> None:
    import diag  # noqa: PLC0415

    if "basement" not in s:
        return
    basement = s.get("basement") or {}
    panes = basement.get("panes") or {}
    rows = {r.get("path"): r for r in basement.get("trees") or [] if isinstance(r, dict)}
    now = time.time()
    for key, ev in list(pending.items()):
        session = ev["session"]
        if ev["ws"] not in rows:
            pending.pop(key, None)
            continue
        if ev["event"] == "artifact":
            if session in panes and session in (rows[ev["ws"]].get("agentSessions") or []):
                basement.setdefault("pane_events", []).append({"op": "preview", "path": ev["ws"], "ts": int(now * 1000)})
                pending.pop(key, None)
            elif now - ev["seen"] >= 1.5:
                pending.pop(key, None)
            continue
        state = (panes.get(session) or {}).get("state")
        if state in ("working", "waiting", "done"):
            previous = seen.get(session)
            seen[session] = state
            wanted = "waiting" if ev["event"] in ("permission", "question") else "done" if ev["event"] == "stop" else None
            if wanted == state and previous != state:
                diag.event("relay", op="confirmed", reason=ev["event"], ws_h=diag.h(ev["ws"]), secs=max(0.0, now - ev.get("at", now)))
                try:
                    import microtick  # noqa: PLC0415

                    if microtick.local_enabled():
                        microtick.enqueue(ev["ws"], f"agent_{state}", blocking=False)
                except Exception as err:  # noqa: BLE001
                    diag.event("relay", op="enqueue", **diag.failure(err))
            if wanted is None or wanted == state:
                pending.pop(key, None)
        if now - ev["seen"] >= 1.5:
            pending.pop(key, None)
    seen.clear()
    seen.update({
        session: pane["state"]
        for session, pane in panes.items()
        if isinstance(pane, dict) and pane.get("state") in ("working", "waiting", "done")
    })


def _setup_wakeup_pipe() -> tuple[int | None, int | None, int]:
    global _WAKE_R
    wake_r = wake_w = None
    prev_wake = -1
    with contextlib.suppress(OSError, ValueError):
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        prev_wake = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        _WAKE_R = wake_r
    return wake_r, wake_w, prev_wake


def _teardown_wakeup_pipe(wake_r: int | None, wake_w: int | None, prev_wake: int) -> None:
    global _WAKE_R
    _WAKE_R = None
    if prev_wake >= 0 or wake_w is not None:
        with contextlib.suppress(OSError, ValueError):
            signal.set_wakeup_fd(prev_wake)
    for fd in (wake_r, wake_w):
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _stream_tick(
    with_trees: bool,
    delta_mode: bool,
    st: dict[str, Any],
    pending: dict[tuple[str, str], dict[str, Any]],
    seen: dict[str, str],
    *,
    source: DashDataSource | None = None,
) -> bool:
    """Emit one stream frame. Return False when stdout is broken and the loop should exit."""
    import diag  # noqa: PLC0415

    received = list(_RELAY_EVENTS)
    _queue_relay_events(pending, received)
    _RELAY_EVENTS.clear()
    with bind_source(source):
        frame_fn = resolve("_frame", _frame, source=source)
        oops_fn = resolve("oops", oops, source=source)
        record_fn = resolve("record", record, source=source)
        try:
            s = frame_fn(with_trees)
            if isinstance(s, dict) and "ts" in s:
                _relay_frame(s, pending, seen)
            wire = s
            if isinstance(s, dict) and "ts" in s:
                if delta_mode:
                    wire = _encode_delta_frame(s, st, with_trees=with_trees)
                else:
                    s["rev"] = _next_rev(s, st)[0]
                    wire = s
            print(json.dumps(wire, separators=(",", ":")), flush=True)
            for ev in received:
                diag.event("relay", op="visible", reason=ev["event"], ws_h=diag.h(ev["ws"]), secs=max(0.0, time.time() - ev.get("at", time.time())))
        except BrokenPipeError:
            return False
        except Exception as e:
            st["sent_full"] = False
            st["sent_thumbs"].clear()
            oops_fn(["stream"], e)
            try:
                print(json.dumps({"error": str(e)[:300]}, separators=(",", ":")), flush=True)
            except BrokenPipeError:
                return False
        else:
            try:
                record_fn(s["pucks"])
            except Exception as e:
                oops_fn(["stream"], e)
    return True


def _stream(every: float, with_trees: bool = False, *, source: DashDataSource | None = None) -> None:
    import hook_relay  # noqa: PLC0415

    with bind_source(source):
        signal.signal(signal.SIGUSR1, _poke)
        poke_fd = _take_stdin()
        _set_poke_fd(poke_fd)
        delta_mode = os.environ.get("GREENLIGHT_STREAM_DELTA") == "1"
        st = _stream_state()
        _set_relay_sock(hook_relay.listen() if with_trees else None)
        pending: dict[tuple[str, str], dict[str, Any]] = {}
        seen: dict[str, str] = {}
        wake_r, wake_w, prev_wake = _setup_wakeup_pipe()
        nap_fn = resolve("_nap", _nap, source=source)
        try:
            while _stream_tick(with_trees, delta_mode, st, pending, seen, source=source):
                nap_fn(min(every, 0.35) if pending else every)
        finally:
            hook_relay.close(resolve("_RELAY_SOCK", _RELAY_SOCK, source=source))
            _set_relay_sock(None)
            _set_poke_fd(None)
            _give_stdin(poke_fd)
            _teardown_wakeup_pipe(wake_r, wake_w, prev_wake)
