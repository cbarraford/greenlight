#!/usr/bin/env python3
"""Shared Chief chat tabs on this host: kept in chat-tabs.json so Mac and iPhone see the same tabs.

  chat_tabs.py list                       {"tabs": [...], "rev": ..., "selected": ..., "select_seq": ...}
  chat_tabs.py add [--title T] [--select] add a tab and print {"ok": true, "tab": ..., "tabs": ..., "rev": ...}
  chat_tabs.py fork <id> [--title T] [--select]  fork a tab's context and history into a new tab
  chat_tabs.py close <id>                 close a tab, stop/clear its chats, and print {"ok": true, "tabs": ..., "rev": ...}
  chat_tabs.py rename <id> <title>        rename a tab and print {"ok": true, "tabs": ..., "rev": ...}
  chat_tabs.py reorder <id> [<id> ...]    reorder tabs and print {"ok": true, "tabs": ..., "rev": ...}
  chat_tabs.py reset-auto-title <id>      restore an auto-titled tab back to its default label on Clear
  chat_tabs.py select <id>                change the selected tab on Mac and iPhone (and live chat)
  chat_tabs.py auto-title <id> <text>     set an initial title from a tab's first message if still default
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auto
import diag
import greenlight
import window_scope
import _gl.paths as paths
import _gl.state_io as state_io
import chat_core.scope as _cc_scope

MAIN_ID = "main"
DEFAULT_TITLE = "Main"
TAB_ID_RE = re.compile(r"^(?:main|tab-[1-9][0-9]{0,9})$")
ORPHAN_DIR_RE = re.compile(r"^chat(?:-phone)?-(tab-[1-9][0-9]{0,9})$")
SECONDARY_DIR_NAME_RE = re.compile(r"^chat-[1-9][0-9]{0,9}(?:-tab-[1-9][0-9]{0,9})?$")
CLAUDE_SESSION_RE = re.compile(r"^session(?:_claude\.[0-9a-f]+)?(?:\.[0-9a-f]+)?(?:_window)?$")
CLAUDE_OWNER_RE = re.compile(r"^session_owner_claude(?:\.[0-9a-f]+)?(?:_window)?$")
CONTINUATION_RE = re.compile(r"^continuation(?:\.[0-9a-f]+)?(?:_window)?\.json$")
MAX_TABS = 12
MAX_TITLE = 40
AUTO_TITLE_MAX = 24
CLEANUP_SECS = 15
CHAT = Path(__file__).resolve().with_name("chat.py")


def valid_id(tab_id: Any) -> bool:
    """True when `tab_id` is a valid shared tab identifier ('main' or 'tab-<n>')."""
    return isinstance(tab_id, str) and TAB_ID_RE.fullmatch(tab_id) is not None


def default_title_for(tab_id: str) -> str:
    if tab_id == MAIN_ID:
        return DEFAULT_TITLE
    if tab_id.startswith("tab-") and tab_id[4:].isdigit():
        return f"Tab {int(tab_id[4:]) + 1}"
    return DEFAULT_TITLE


def clean_title(raw: Any, default: str = "") -> str:
    if not isinstance(raw, str):
        return default
    cleaned = " ".join("".join(c if c.isprintable() and ord(c) >= 32 else " " for c in raw).split())
    return cleaned[:MAX_TITLE].strip() or default


def auto_title(text: str) -> str:
    """Short label from a tab's first message (first non-empty line, up to AUTO_TITLE_MAX chars)."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    cleaned = clean_title(line, "")
    if not cleaned:
        return ""
    if len(cleaned) <= AUTO_TITLE_MAX:
        return cleaned
    cut = cleaned[: AUTO_TITLE_MAX - 1].rstrip()
    space = cut.rfind(" ")
    if space > 10:
        cut = cut[:space].rstrip() or cut
    return cut + "…"


def registry_path() -> Path:
    return paths.state_path("chat-tabs.json")


def lock_path() -> Path:
    return paths.state_path("chat-tabs.lock")


def close_lock_path() -> Path:
    """Host-wide lock serializing close eligibility checks + stops across tabs (ordered before tab_lock_path)."""
    d = paths.state_path("chat-tab-locks")
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d / "close.lock"


def registry_stat() -> tuple[int, int, int] | None:
    """Fast stat fingerprint of chat-tabs.json (None when absent) so wait() avoids polling under flock."""
    try:
        st = registry_path().stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ino, st.st_size)


def tab_lock_path(tab_id: str) -> Path:
    """Stable per-tab lock outside the removable chat directory so close/send serialize cleanly."""
    if not valid_id(tab_id):
        raise ValueError(f"invalid tab id: {tab_id!r}")
    lock_dir = paths.state_path("chat-tab-locks")
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return lock_dir / f"{tab_id}.lock"


def mac_dir(tab_id: str) -> Path:
    if not valid_id(tab_id):
        raise ValueError(f"invalid tab id: {tab_id!r}")
    return paths.state_path("chat" if tab_id == MAIN_ID else f"chat-{tab_id}")


def phone_dir(tab_id: str) -> Path:
    if not valid_id(tab_id):
        raise ValueError(f"invalid tab id: {tab_id!r}")
    return paths.state_path("chat-phone" if tab_id == MAIN_ID else f"chat-phone-{tab_id}")


def main_closed_marker() -> Path:
    """Durable marker written when `main` is explicitly closed so corrupt-registry recovery never drops a live Main."""
    d = paths.state_path("chat-tab-locks")
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d / "main.closed"


def _scan_disk_tabs() -> tuple[set[int], list[int]]:
    """Single scan of state_path returning `(all_tab_nums, live_tab_nums)`.
    Every matching filename (including regular files) reserves its number in `all_tab_nums`.
    Per-entry OSError during `is_dir()`/`.closed` inspection never truncates later entries."""
    all_nums: set[int] = set()
    dir_nums: set[int] = set()
    closed_nums: set[int] = set()
    home = paths.state_path()
    try:
        entries = list(home.iterdir()) if home.is_dir() else []
    except OSError:
        return all_nums, []
    for entry in entries:
        m = ORPHAN_DIR_RE.fullmatch(entry.name)
        if not m:
            continue
        n = int(m[1][4:])
        all_nums.add(n)
        try:
            if not entry.is_dir():
                continue
            dir_nums.add(n)
            if (entry / ".closed").exists():
                closed_nums.add(n)
        except OSError:
            continue
    return all_nums, sorted(dir_nums - closed_nums)


def _disk_tab_numbers() -> set[int]:
    """Numbers of existing chat-tab-<n> / chat-phone-tab-<n> entries on disk so IDs are never reused onto orphans."""
    return _scan_disk_tabs()[0]


def _default_doc(now: int | None = None, *, recover_live: bool = False) -> dict[str, Any]:
    ts = int(time.time()) if now is None else now
    disk, live = _scan_disk_tabs()
    nxt = (max(disk) + 1) if disk else 1
    main_closed = recover_live and main_closed_marker().exists() and bool(live)
    cap = MAX_TABS if main_closed else MAX_TABS - 1
    kept = live[-cap:] if recover_live and cap > 0 else []
    tabs: list[dict[str, Any]] = []
    if not main_closed:
        tabs.append({"id": MAIN_ID, "title": DEFAULT_TITLE, "created": ts, "updated": ts})
        if recover_live:
            with contextlib.suppress(OSError):
                main_closed_marker().unlink()
    for n in kept:
        tid = f"tab-{n}"
        tabs.append({"id": tid, "title": default_title_for(tid), "created": ts, "updated": ts})
    return {
        "next": nxt,
        "rev": 0,
        "tabs": tabs,
        "selected": str(tabs[0]["id"]),
        "select_seq": 0,
    }


def _whole(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    nxt, tabs = doc.get("next"), doc.get("tabs")
    if type(nxt) is not int or nxt < 1 or not isinstance(tabs, list) or not (1 <= len(tabs) <= MAX_TABS):
        return False
    seen: set[str] = set()
    for t in tabs:
        if not isinstance(t, dict) or not valid_id(t.get("id")) or t["id"] in seen:
            return False
        if not isinstance(t.get("title"), str) or not t["title"].strip():
            return False
        if type(t.get("created")) not in (int, float) or type(t.get("updated")) not in (int, float):
            return False
        if "auto" in t and not isinstance(t["auto"], bool):
            return False
        if "forked_from" in t and not valid_id(t["forked_from"]):
            return False
        seen.add(t["id"])
    sel, seq, rev = doc.get("selected"), doc.get("select_seq"), doc.get("rev")
    if sel is not None and (not valid_id(sel) or sel not in seen):
        return False
    if seq is not None and (type(seq) is not int or seq < 0):
        return False
    return rev is None or (type(rev) is int and rev >= 0)


def _read_unlocked(f: Path) -> dict[str, Any]:
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_doc()
    except ValueError:
        doc = None
    if not _whole(doc):
        state_io.set_aside(f, _whole)
        recovered = _default_doc(recover_live=True)
        seed = max(1, time.time_ns() // 1_000_000)
        recovered["rev"] = seed
        recovered["select_seq"] = seed
        state_io.write_private_atomic(f, json.dumps(recovered))
        return recovered
    assert isinstance(doc, dict)
    doc.setdefault("selected", str(doc["tabs"][0]["id"]))
    doc.setdefault("select_seq", 0)
    doc.setdefault("rev", 0)
    return doc


@contextlib.contextmanager
def _store() -> Iterator[dict[str, Any]]:
    paths.ensure_home()
    f = registry_path()
    with state_io.file_lock(lock_path()):
        yield _read_unlocked(f)


def _public_tabs(tabs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tabs:
        rec: dict[str, Any] = {"id": t["id"], "title": t["title"], "created": t["created"], "updated": t["updated"]}
        if valid_id(t.get("forked_from")):
            rec["forked_from"] = t["forked_from"]
        out.append(rec)
    return out


def state() -> tuple[list[dict[str, Any]], str, int, int]:
    """Atomic snapshot `(tabs, selected, select_seq, rev)` from one lock/read pass."""
    f = registry_path()
    if not f.exists():
        d = _default_doc()
        return _public_tabs(d["tabs"]), MAIN_ID, 0, 0
    with _store() as doc:
        tabs = _public_tabs(doc["tabs"])
        return tabs, str(doc.get("selected") or tabs[0]["id"]), int(doc.get("select_seq") or 0), int(doc.get("rev") or 0)


def load() -> list[dict[str, Any]]:
    """Current host tabs in order (always at least one)."""
    return state()[0]


def selection() -> tuple[str, int]:
    """`(selected_tab_id, select_seq)` reflecting Chief's latest tab selection on this host."""
    _, sel, seq, _ = state()
    return sel, seq


def rev() -> int:
    """Monotonic registry revision incremented on every tab mutation."""
    return state()[3]


def has_tab(tab_id: str) -> bool:
    return valid_id(tab_id) and any(t["id"] == tab_id for t in load())


def resolve(tab_id: str | None) -> tuple[str, list[dict[str, Any]]]:
    """Return `(resolved_id, tabs)`. Raises ValueError if `tab_id` is non-None with invalid syntax."""
    if tab_id is not None and not valid_id(tab_id):
        raise ValueError("Unknown tab id.")
    tabs = load()
    if tab_id is not None and any(t["id"] == tab_id for t in tabs):
        return tab_id, tabs
    return str(tabs[0]["id"]), tabs


def _notify(tabs: list[dict[str, Any]], *, rev: int = 0, selected: tuple[str, int] | None = None) -> None:
    payload: dict[str, Any] = {"chat_tabs": tabs, "chat_tabs_rev": rev}
    if selected is not None:
        payload["chat_tab_select"] = {"id": selected[0], "seq": selected[1]}
    with contextlib.suppress(OSError):
        greenlight.outbox(payload)


def _commit_and_notify(doc: dict[str, Any], *, selected: tuple[str, int] | None = None) -> tuple[list[dict[str, Any]], int]:
    """Bump rev, persist chat-tabs.json, and emit outbox notification while still holding chat-tabs.lock."""
    doc["rev"] = int(doc.get("rev") or 0) + 1
    out_tabs = _public_tabs(doc["tabs"])
    state_io.write_private_atomic(registry_path(), json.dumps(doc))
    _notify(out_tabs, rev=int(doc["rev"]), selected=selected)
    return out_tabs, int(doc["rev"])


def _runner_alive_in(folder: Path) -> bool:
    """True when `folder` has a live chat.py runner according to turn.active or turns/*.json pid+birth records."""
    if not folder.is_dir():
        return False
    records: list[Path] = []
    active = folder / "turn.active"
    if active.is_file():
        records.append(active)
    turns = folder / "turns"
    if turns.is_dir():
        with contextlib.suppress(OSError):
            records.extend(turns.glob("*.json"))
    for p in records:
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(rec, dict):
                continue
            pid = int(rec.get("pid") or 0)
            if pid <= 0:
                continue
            birth = rec.get("birth")
            if birth:
                cur = auto.process_start(pid)
                if state_io.pid_alive(pid) if cur is None else cur == birth:
                    return True
            elif state_io.pid_alive(pid):
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def _run_chat_cmd(folder: Path, cmd: str) -> bool:
    env = {k: v for k, v in os.environ.items() if k != "GREENLIGHT_ONLY"} | {"CHAT_DIR": str(folder)}
    try:
        r = subprocess.run([sys.executable, str(CHAT), cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env=env, timeout=CLEANUP_SECS, check=False)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def sweep_orphans() -> None:
    """Clean up closed tab directories (including self-closed tabs) once their runner has exited."""
    active_ids = {t["id"] for t in load()}
    home = paths.state_path()
    if not home.is_dir():
        return
    candidates: list[tuple[str, Path]] = []
    with contextlib.suppress(OSError):
        for entry in home.iterdir():
            if not entry.is_dir():
                continue
            if m := ORPHAN_DIR_RE.fullmatch(entry.name):
                tid = m[1]
                if tid not in active_ids:
                    candidates.append((tid, entry))
    for tid, folder in candidates:
        if not (folder / ".closed").exists() or _is_self_chat_dir(folder) or _runner_alive_in(folder):
            continue
        with state_io.file_lock(tab_lock_path(tid)):
            if has_tab(tid) or _runner_alive_in(folder):
                continue
            _run_chat_cmd(folder, "new")
            shutil.rmtree(folder, ignore_errors=True)
    _sweep_pending_main_clear(active_ids)


def _sweep_pending_main_clear(active_ids: set[str]) -> None:
    """Finish deferred `chat.py new` for a self-closed main tab once its runner exits."""
    if MAIN_ID in active_ids:
        return
    for folder in (mac_dir(MAIN_ID), phone_dir(MAIN_ID)):
        marker = folder / ".pending-clear"
        if not marker.exists() or _is_self_chat_dir(folder) or _runner_alive_in(folder):
            continue
        with state_io.file_lock(tab_lock_path(MAIN_ID)):
            if has_tab(MAIN_ID) or _runner_alive_in(folder):
                continue
            _run_chat_cmd(folder, "new")
            for name in ("thread.json", "thread.lock", ".pending-clear"):
                with contextlib.suppress(OSError):
                    (folder / name).unlink()


def add(title: str | None = None, *, select: bool = False) -> dict[str, Any]:
    """Create a new shared tab on this host. With `select=True`, also switch Mac & iPhone to it."""
    sweep_orphans()
    now = int(time.time())
    with _store() as doc:
        if len(doc["tabs"]) >= MAX_TABS:
            return {"ok": False, "error": f"You can have up to {MAX_TABS} chat tabs."}
        used = {t["id"] for t in doc["tabs"]}
        disk = _disk_tab_numbers()
        nxt = max(int(doc["next"]), (max(disk) + 1) if disk else 1)
        while f"tab-{nxt}" in used or nxt in disk:
            nxt += 1
        tid = f"tab-{nxt}"
        doc["next"] = nxt + 1
        label = clean_title(title, "")
        tab: dict[str, Any] = {
            "id": tid,
            "title": label or default_title_for(tid),
            "created": now,
            "updated": now,
        }
        doc["tabs"].append(tab)
        sel_event: tuple[str, int] | None = None
        if select:
            seq = int(doc.get("select_seq") or 0) + 1
            doc["selected"], doc["select_seq"] = tid, seq
            sel_event = (tid, seq)
        out_tabs, cur_rev = _commit_and_notify(doc, selected=sel_event)
        out_tab = _public_tabs([tab])[0]
        cur_sel, cur_seq = str(doc.get("selected") or out_tabs[0]["id"]), int(doc.get("select_seq") or 0)
    return {"ok": True, "tab": out_tab, "tabs": out_tabs, "rev": cur_rev, "selected": cur_sel, "select_seq": cur_seq}


def _fork_title(source_title: str) -> str:
    base = re.sub(r"\s*\(fork\)$", "", source_title.strip()) or DEFAULT_TITLE
    suffix = " (fork)"
    return clean_title(f"{base[: MAX_TITLE - len(suffix)].rstrip()}{suffix}", DEFAULT_TITLE)


def _session_digest(sid: str) -> str:
    """Match `chat._session_digest(sid, '')` so Claude's copied continuation `seen` hashes remain valid."""
    return hashlib.sha256(json.dumps([sid, ""]).encode()).hexdigest()


def _sanitize_continuation(raw: bytes, claude_sids: set[str]) -> bytes | None:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    # Keep seen hashes only for copied Claude sessions (which use --fork-session); clear all others so Codex/Agy/etc. get recent exchanges.
    keep_hashes = {_session_digest(sid) for sid in claude_sids if sid}
    for key in ("recent", "questions"):
        rows = doc.get(key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("seen"), dict):
                    row["seen"] = {k: v for k, v in row["seen"].items() if v in keep_hashes}
    doc["sessions"] = {}
    return json.dumps(doc).encode("utf-8")


def _sanitize_phone_thread(raw: bytes) -> bytes | None:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("messages"), list):
        return None
    copied_msgs: list[dict[str, Any]] = []
    for m in doc["messages"]:
        if not isinstance(m, dict) or not isinstance(m.get("reply"), dict):
            continue
        r = dict(m["reply"])
        if r.get("state") not in ("done", "failed"):
            continue
        r["approvals"] = []
        r["options"] = []
        r["asks"] = False
        msg_copy = {k: v for k, v in m.items() if k != "stopped"}
        msg_copy["denied"] = []
        msg_copy["reply"] = r
        copied_msgs.append(msg_copy)
    if not copied_msgs:
        return None
    out = {"messages": copied_msgs, "ids": [str(m["id"]) for m in copied_msgs if m.get("id")], "denied": [], "stopped_untaken": []}
    return json.dumps(out).encode("utf-8")


def _materialize_phone_thread(source_id: str) -> None:
    """Flush any completed turn logs into `thread.json` before forking (caller holds `tab_lock_path(source_id)`)."""
    if not (phone_dir(source_id) / "thread.json").is_file():
        return
    import phone_chief
    with phone_chief._thread_inner(source_id):
        pass


def _merge_source_fork_marker(src: Path, fork_claude: dict[str, str]) -> None:
    """Mark `src` so its next Claude turn also runs `--fork-session`, freezing the shared snapshot for all forks."""
    marker = src / ".fork-claude"
    with _cc_scope.scope_lock(str(src)):
        existing_sids: dict[str, str] = {}
        role = "source"
        if marker.exists():
            try:
                raw = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
                role = "fork"
            if isinstance(raw, dict):
                if "sids" in raw:
                    if isinstance(raw.get("sids"), dict):
                        existing_sids = {str(k): str(v) for k, v in raw["sids"].items()}
                        if raw.get("role") == "fork":
                            role = "fork"
                    else:
                        role = "fork"
                else:
                    existing_sids = {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
                    role = "fork"
            elif raw is not None:
                role = "fork"
        existing_sids.update(fork_claude)
        state_io.write_private_atomic(marker, json.dumps({"sids": existing_sids, "role": role}))


def _scan_fork_sources(src: Path) -> tuple[dict[str, str], dict[str, str], dict[str, bytes]]:
    """Read Claude session, owner, and continuation files from `src` (ignoring vanished entries, propagating other OSErrors)."""
    sessions: dict[str, str] = {}
    owners: dict[str, str] = {}
    continuations: dict[str, bytes] = {}
    for entry in src.iterdir():
        try:
            if not entry.is_file():
                continue
            name = entry.name
            if CLAUDE_SESSION_RE.fullmatch(name):
                if sid := entry.read_text(encoding="utf-8").strip():
                    sessions[name] = sid
            elif CLAUDE_OWNER_RE.fullmatch(name):
                owners[name] = entry.read_text(encoding="utf-8")
            elif CONTINUATION_RE.fullmatch(name):
                continuations[name] = entry.read_bytes()
        except FileNotFoundError:
            continue
    return sessions, owners, continuations


def _fork_chat_dir(src: Path, dst: Path, *, phone: bool = False) -> None:
    """Copy Claude sessions (marked for one-shot --fork-session), continuation context, and (for phone) thread history.
    Raises OSError on I/O failure so callers never commit a half-copied fork."""
    if not src.is_dir():
        return
    dst.mkdir(mode=0o700, parents=True, exist_ok=True)
    sessions, owners, continuations = _scan_fork_sources(src)
    # Write `.fork-claude` markers BEFORE copying session files so a crash can never leave a bare copied source SID.
    if sessions:
        state_io.write_private_atomic(dst / ".fork-claude", json.dumps({"sids": sessions, "role": "fork"}))
        _merge_source_fork_marker(src, sessions)
    for name, sid in sessions.items():
        state_io.write_private_atomic(dst / name, sid)
    for name, owner in owners.items():
        state_io.write_private_atomic(dst / name, owner)
    sids = set(sessions.values())
    for name, raw in continuations.items():
        if clean := _sanitize_continuation(raw, sids):
            state_io.write_private_atomic(dst / name, clean.decode("utf-8"))
    if phone and (tf := src / "thread.json").is_file():
        try:
            raw_thread = tf.read_bytes()
        except FileNotFoundError:
            raw_thread = b""
        if raw_thread and (clean_thread := _sanitize_phone_thread(raw_thread)):
            state_io.write_private_atomic(dst / "thread.json", clean_thread.decode("utf-8"))


def _window_prefix(dir_name: str) -> str:
    parts = dir_name.split("-")
    return f"{parts[0]}-{parts[1]}" if len(parts) >= 2 else ""


def fork_dir(src_name: str, dst_name: str) -> dict[str, Any]:
    """Fork a secondary Center window's chat directory (`chat-<n>` -> `chat-<n>-tab-<k>`) safely on this host."""
    if (
        not SECONDARY_DIR_NAME_RE.fullmatch(src_name)
        or not SECONDARY_DIR_NAME_RE.fullmatch(dst_name)
        or src_name == dst_name
        or _window_prefix(src_name) != _window_prefix(dst_name)
    ):
        return {"ok": False, "error": "Invalid chat directory name."}
    lock_dir = paths.state_path("chat-tab-locks")
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dst = paths.state_path(dst_name)
    with state_io.file_lock(lock_dir / f"dir-{_window_prefix(src_name)}.lock"):
        if dst.exists():
            return {"ok": False, "error": "Destination directory already exists."}
        try:
            _fork_chat_dir(paths.state_path(src_name), dst, phone=False)
        except (OSError, ValueError):
            shutil.rmtree(dst, ignore_errors=True)
            return {"ok": False, "error": "Couldn't copy tab context."}
    return {"ok": True}


def fork(source_id: str, title: str | None = None, *, select: bool = False) -> dict[str, Any]:
    """Create a new shared tab beside `source_id`, copying its context and history without mutating the source."""
    if not valid_id(source_id):
        return {"ok": False, "error": "Unknown tab id."}
    sweep_orphans()
    now = int(time.time())
    with state_io.file_lock(tab_lock_path(source_id)):
        try:
            _materialize_phone_thread(source_id)
        except OSError:
            return {"ok": False, "error": "Couldn't read tab history."}
        with _store() as doc:
            src_idx = next((i for i, t in enumerate(doc["tabs"]) if t["id"] == source_id), None)
            if src_idx is None:
                return {"ok": False, "error": "That tab does not exist.", "gone": True, "tabs": _public_tabs(doc["tabs"]), "rev": int(doc.get("rev") or 0)}
            if len(doc["tabs"]) >= MAX_TABS:
                return {"ok": False, "error": f"You can have up to {MAX_TABS} chat tabs."}
            used = {t["id"] for t in doc["tabs"]}
            disk = _disk_tab_numbers()
            nxt = max(int(doc["next"]), (max(disk) + 1) if disk else 1)
            while f"tab-{nxt}" in used or nxt in disk:
                nxt += 1
            tid = f"tab-{nxt}"
            doc["next"] = nxt + 1
            label = clean_title(title, "") or _fork_title(str(doc["tabs"][src_idx]["title"]))
            mac_dst, phone_dst = mac_dir(tid), phone_dir(tid)
            try:
                _fork_chat_dir(mac_dir(source_id), mac_dst, phone=False)
                _fork_chat_dir(phone_dir(source_id), phone_dst, phone=True)
            except (OSError, ValueError):
                shutil.rmtree(mac_dst, ignore_errors=True)
                shutil.rmtree(phone_dst, ignore_errors=True)
                return {"ok": False, "error": "Couldn't copy tab context."}
            tab: dict[str, Any] = {"id": tid, "title": label, "created": now, "updated": now, "forked_from": source_id}
            doc["tabs"].insert(src_idx + 1, tab)
            sel_event: tuple[str, int] | None = None
            if select:
                seq = int(doc.get("select_seq") or 0) + 1
                doc["selected"], doc["select_seq"] = tid, seq
                sel_event = (tid, seq)
            out_tabs, cur_rev = _commit_and_notify(doc, selected=sel_event)
            out_tab = _public_tabs([tab])[0]
            cur_sel, cur_seq = str(doc.get("selected") or out_tabs[0]["id"]), int(doc.get("select_seq") or 0)
    return {"ok": True, "tab": out_tab, "tabs": out_tabs, "rev": cur_rev, "selected": cur_sel, "select_seq": cur_seq}


def select(tab_id: str) -> dict[str, Any]:
    """Select an existing tab as the active tab on Mac and iPhone (and live chat)."""
    if not valid_id(tab_id):
        return {"ok": False, "error": "Unknown tab id."}
    with _store() as doc:
        if not any(t["id"] == tab_id for t in doc["tabs"]):
            return {"ok": False, "error": "That tab does not exist.", "gone": True, "tabs": _public_tabs(doc["tabs"]), "rev": int(doc.get("rev") or 0)}
        seq = int(doc.get("select_seq") or 0) + 1
        doc["selected"], doc["select_seq"] = tab_id, seq
        out_tabs, cur_rev = _commit_and_notify(doc, selected=(tab_id, seq))
    return {"ok": True, "selected": tab_id, "select_seq": seq, "tabs": out_tabs, "rev": cur_rev}


def _is_self_chat_dir(folder: Path) -> bool:
    cur = os.environ.get("GREENLIGHT_CHAT_DIR") or ""
    if not cur:
        return False
    try:
        return os.path.realpath(cur) == os.path.realpath(str(folder))
    except OSError:
        return False


def _stop_phone_tab(tab_id: str) -> bool:
    """Verified stop for a phone tab before unregistering it (caller holds tab_lock_path(tab_id))."""
    pdir = phone_dir(tab_id)
    if not pdir.exists() or _is_self_chat_dir(pdir):
        return True
    try:
        import phone_chief
        return phone_chief.stop_for_close(tab_id)
    except Exception:
        return _run_chat_cmd(pdir, "stop")


def _cleanup_dir(folder: Path, *, remove_dir: bool, stop: bool = True) -> None:
    if not folder.exists():
        return
    if _is_self_chat_dir(folder):
        marker = ".closed" if remove_dir else ".pending-clear"
        with contextlib.suppress(OSError):
            (folder / marker).touch(mode=0o600)
        return
    if remove_dir:
        with contextlib.suppress(OSError):
            (folder / ".closed").touch(mode=0o600)  # durable before stop/new/rmtree so interrupted closes never resurrect on recovery
    if stop:
        _run_chat_cmd(folder, "stop")
    _run_chat_cmd(folder, "new")
    if remove_dir:
        shutil.rmtree(folder, ignore_errors=True)
    else:
        for name in ("thread.json", "thread.lock", ".pending-clear"):
            with contextlib.suppress(OSError):
                (folder / name).unlink()


def close(tab_id: str) -> dict[str, Any]:
    """Close a tab and stop/remove its conversations on this host. Refuses to close the last tab."""
    if not valid_id(tab_id):
        return {"ok": False, "error": "Unknown tab id."}
    with state_io.file_lock(close_lock_path()), state_io.file_lock(tab_lock_path(tab_id)):
        tabs, _, _, cur_rev = state()
        if not any(t["id"] == tab_id for t in tabs):
            return {"ok": False, "error": "That tab was already closed.", "gone": True, "tabs": tabs, "rev": cur_rev}
        if len(tabs) <= 1:
            return {"ok": False, "error": "You can't close the last tab.", "tabs": tabs, "rev": cur_rev}
        if not _stop_phone_tab(tab_id):
            return {"ok": False, "error": "Chief couldn't be stopped on that tab.", "tabs": tabs, "rev": cur_rev}
        with _store() as doc:
            idx = next((i for i, t in enumerate(doc["tabs"]) if t["id"] == tab_id), None)
            if idx is None:
                return {"ok": False, "error": "That tab was already closed.", "gone": True, "tabs": _public_tabs(doc["tabs"]), "rev": int(doc.get("rev") or 0)}
            if len(doc["tabs"]) <= 1:
                return {"ok": False, "error": "You can't close the last tab.", "tabs": _public_tabs(doc["tabs"]), "rev": int(doc.get("rev") or 0)}
            doc["tabs"] = [t for t in doc["tabs"] if t["id"] != tab_id]
            fallback = str(doc["tabs"][max(0, idx - 1)]["id"])
            sel_event: tuple[str, int] | None = None
            if doc.get("selected") == tab_id:
                seq = int(doc.get("select_seq") or 0) + 1
                doc["selected"], doc["select_seq"] = fallback, seq
                sel_event = (fallback, seq)
            out_tabs, cur_rev = _commit_and_notify(doc, selected=sel_event)
            if tab_id == MAIN_ID:
                with contextlib.suppress(OSError):
                    main_closed_marker().touch(mode=0o600)
            cur_sel, cur_seq = str(doc.get("selected") or out_tabs[0]["id"]), int(doc.get("select_seq") or 0)
        remove_dir = tab_id != MAIN_ID
        _cleanup_dir(mac_dir(tab_id), remove_dir=remove_dir)
        _cleanup_dir(phone_dir(tab_id), remove_dir=remove_dir, stop=False)
    sweep_orphans()
    return {"ok": True, "tabs": out_tabs, "rev": cur_rev, "selected": cur_sel, "select_seq": cur_seq}


def rename(tab_id: str, title: str, *, auto: bool = False) -> dict[str, Any]:
    """Rename an existing tab. With `auto=True`, only fills a non-main tab still wearing its default title."""
    if not valid_id(tab_id):
        return {"ok": False, "error": "Unknown tab id."}
    label = auto_title(title) if auto else clean_title(title, "")
    if not label:
        return {"ok": False, "error": "Tab title can't be empty."}
    with _store() as doc:
        tab = next((t for t in doc["tabs"] if t["id"] == tab_id), None)
        if tab is None:
            return {"ok": False, "error": "That tab was already closed.", "gone": True, "tabs": _public_tabs(doc["tabs"]), "rev": int(doc.get("rev") or 0)}
        cur_rev = int(doc.get("rev") or 0)
        if auto:
            if tab_id == MAIN_ID or tab["title"] != default_title_for(tab_id):
                return {"ok": True, "tabs": _public_tabs(doc["tabs"]), "rev": cur_rev}
            tab["title"] = label
            tab["auto"] = True
            tab["updated"] = int(time.time())
            out_tabs, cur_rev = _commit_and_notify(doc)
        elif tab["title"] != label or tab.get("auto"):
            tab["title"] = label
            tab.pop("auto", None)
            tab["updated"] = int(time.time())
            out_tabs, cur_rev = _commit_and_notify(doc)
        else:
            out_tabs = _public_tabs(doc["tabs"])
    return {"ok": True, "tabs": out_tabs, "rev": cur_rev}


def reorder(order: list[str]) -> dict[str, Any]:
    """Reorder existing tabs according to `order`, keeping any concurrently added tabs in their relative order."""
    if not isinstance(order, list) or not order or len(order) > MAX_TABS or not all(valid_id(tid) for tid in order):
        return {"ok": False, "error": "Invalid tab order."}
    wanted: list[str] = []
    seen: set[str] = set()
    for tid in order:
        if tid not in seen:
            seen.add(tid)
            wanted.append(tid)
    with _store() as doc:
        by_id = {t["id"]: t for t in doc["tabs"]}
        placed = [by_id[tid] for tid in wanted if tid in by_id]
        if not placed:
            return {"ok": False, "error": "None of those tabs exist.", "tabs": _public_tabs(doc["tabs"]), "rev": int(doc.get("rev") or 0)}
        placed_ids = {t["id"] for t in placed}
        new_tabs = placed + [t for t in doc["tabs"] if t["id"] not in placed_ids]
        if [t["id"] for t in new_tabs] != [t["id"] for t in doc["tabs"]]:
            doc["tabs"] = new_tabs
            out_tabs, cur_rev = _commit_and_notify(doc)
        else:
            out_tabs, cur_rev = _public_tabs(doc["tabs"]), int(doc.get("rev") or 0)
    return {"ok": True, "tabs": out_tabs, "rev": cur_rev}


def reset_auto_title(tab_id: str) -> dict[str, Any]:
    """On Clear / Start over, restore an auto-generated title back to the tab's default label."""
    if not valid_id(tab_id):
        return {"ok": False, "error": "Unknown tab id."}
    if tab_id == MAIN_ID:
        tabs, _, _, cur_rev = state()
        return {"ok": True, "tabs": tabs, "rev": cur_rev}
    with _store() as doc:
        tab = next((t for t in doc["tabs"] if t["id"] == tab_id), None)
        if tab is None:
            return {"ok": False, "error": "That tab was already closed.", "gone": True, "tabs": _public_tabs(doc["tabs"]), "rev": int(doc.get("rev") or 0)}
        if tab.get("auto"):
            tab["title"] = default_title_for(tab_id)
            tab.pop("auto", None)
            tab["updated"] = int(time.time())
            out_tabs, cur_rev = _commit_and_notify(doc)
        else:
            out_tabs, cur_rev = _public_tabs(doc["tabs"]), int(doc.get("rev") or 0)
    return {"ok": True, "tabs": out_tabs, "rev": cur_rev}


def _parse_add_args(args: list[str]) -> tuple[str | None, bool] | None:
    title: str | None = None
    do_select = False
    i = 0
    while i < len(args):
        if args[i] == "--title":
            if i + 1 >= len(args):
                return None
            title = args[i + 1]
            i += 2
        elif args[i] == "--select":
            do_select = True
            i += 1
        else:
            return None
    return title, do_select


def main(argv: list[str]) -> int:
    if argv in (["-h"], ["--help"]):
        print(__doc__, file=sys.stderr)
        return 0
    if err := window_scope.shared_tabs_scope_error(str(paths.state_path())):
        print(json.dumps({"ok": False, "error": err}))
        return 1
    try:
        if argv == ["list"]:
            tabs, sel, seq, cur_rev = state()
            print(json.dumps({"tabs": tabs, "rev": cur_rev, "selected": sel, "select_seq": seq}))
            return 0
        if argv and argv[0] == "add":
            parsed = _parse_add_args(argv[1:])
            if parsed is None:
                print(__doc__, file=sys.stderr)
                return 2
            res = add(title=parsed[0], select=parsed[1])
            print(json.dumps(res))
            return 0 if res.get("ok") else 1
        if len(argv) >= 2 and argv[0] == "fork":
            parsed = _parse_add_args(argv[2:])
            if parsed is None:
                print(__doc__, file=sys.stderr)
                return 2
            res = fork(argv[1], title=parsed[0], select=parsed[1])
            print(json.dumps(res))
            return 0 if res.get("ok") else 1
        if len(argv) == 3 and argv[0] == "fork-dir":
            res = fork_dir(argv[1], argv[2])
            print(json.dumps(res))
            return 0 if res.get("ok") else 1
        if len(argv) == 2 and argv[0] in ("close", "select", "reset-auto-title"):
            fn = {"close": close, "select": select, "reset-auto-title": reset_auto_title}[argv[0]]
            res = fn(argv[1])
            print(json.dumps(res))
            return 0 if res.get("ok") else 1
        if len(argv) >= 2 and argv[0] == "reorder":
            res = reorder(argv[1:])
            print(json.dumps(res))
            return 0 if res.get("ok") else 1
        if len(argv) >= 3 and argv[0] in ("rename", "auto-title"):
            res = rename(argv[1], " ".join(argv[2:]), auto=argv[0] == "auto-title")
            print(json.dumps(res))
            return 0 if res.get("ok") else 1
    except OSError as exc:
        print(json.dumps({"ok": False, "error": exc.strerror or str(exc)}))
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    diag.install("chat_tabs")
    sys.exit(main(sys.argv[1:]))
