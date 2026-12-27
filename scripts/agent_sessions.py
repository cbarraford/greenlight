"""Agent session-ID discovery across Claude Code, Codex, Antigravity (agy), and OpenCode.

Extracted from dash.py to keep session-store scanning modular and independently testable.
"""
import contextlib
from datetime import datetime, timezone
import json
import os
import re
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any

from _gl import config_store as _config_store
from _gl.tmux_screen import PathOwners
from harnesses.claude import project_folder

_LAZY_MODS = frozenset({"diag", "external", "greenlight", "harness", "last_agent", "subscriptions"})
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
BIN_RE = re.compile(r"/[\w./@+-]{1,300}")  # fullmatch  # a harness binary the page may type: App.swift resumeOf, terminal.html BIN_OK


def _mod(name: str) -> Any:
    m = globals().get(name)
    if m is None:
        m = __import__(name)
        globals()[name] = m
    return m


def __getattr__(name: str) -> Any:
    if name in _LAZY_MODS:
        return _mod(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def harness_bin(h):
    """config.json's harnesses.<h>.bin when it's a plain absolute path (the page types it), else None: the PATH's."""
    hs = _config_store.active_config().get("harnesses")
    c = hs.get(h) if isinstance(hs, dict) else None
    b = c.get("bin") if isinstance(c, dict) else None  # a malformed config.json must not take the snapshot down
    return b if isinstance(b, str) and BIN_RE.fullmatch(b) and ".." not in b else None



def _parse_ts_ms(val):
    """Parse an ISO-8601 timestamp string or epoch number into epoch milliseconds, or None."""
    if isinstance(val, int | float) and not isinstance(val, bool) and val > 0:
        return int(val * 1000) if val < 1e12 else int(val)
    if not isinstance(val, str) or not val:
        return None
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)  # noqa: UP017
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None



def created(path):
    """ms: a linked worktree's `.git` is a one-line file `git worktree add` writes and nothing rewrites (ignore a repo's `.git` directory)."""
    try:  # ponytail: `git worktree repair/move` rewrites it too; the branch's first reflog entry if that misleads
        st = os.stat(os.path.join(path, ".git"))
        return int(st.st_mtime * 1000) if stat.S_ISREG(st.st_mode) else None
    except OSError:
        return None



def agent_sessions(panes, paths):
    """{worktree: [our tmux sessions with a pane running an agent's command there]}, by what runs (not a title a quit agent
    leaves behind): the console keeps an attached agent's tab while its session is one of these."""
    if not panes:
        return {}
    la = _mod("last_agent")
    owners = PathOwners.literal(paths)
    names = set().union(*la.CMDS.values())
    out: dict[str, set[str]] = {}
    for p in panes:
        s, w = p.get("session") or "", owners.find(p.get("cwd") or "")
        if w and la.SESSION_RE.fullmatch(s) and la.cmd(p) in names:
            out.setdefault(w, set()).add(s)
    return {w: sorted(v) for w, v in out.items()}


_CACHE_LOCK = threading.Lock()
_CODEX_HEAD_CACHE: dict[tuple[str, int, int], tuple[str, str, str, bool]] = {}  # (cwd, real cwd, id, subagent)
_AGY_DB_CACHE: dict[str, tuple[tuple, list[tuple[str, list[str], float]]]] = {}
_OPENCODE_DB_CACHE: dict[str, tuple[tuple, list[tuple[str, str, float]]]] = {}
_UUID_TAIL_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_SESSION_KEYS = ("sessionId", "session_id", "conversationId", "conversation_id")


def clear_caches() -> None:
    """Clear in-process stat-keyed session discovery caches."""
    with _CACHE_LOCK:
        _CODEX_HEAD_CACHE.clear()
        _AGY_DB_CACHE.clear()
        _OPENCODE_DB_CACHE.clear()


def _db_stamp(db_path: Path) -> tuple | None:
    d_mod = _mod("diag")
    try:
        target = db_path.resolve()
        st = target.stat()
    except OSError:
        return None
    wal = Path(f"{target}-wal")
    try:
        wst = wal.stat()
        wkey: tuple[int, ...] = d_mod.stat_key(wal, wst)
    except OSError:
        wkey = (0, 0, 0, 0)
    return (*d_mod.stat_key(target, st), *wkey)


def _valid_session_id(val: object) -> str | None:
    return val if isinstance(val, str) and _SESSION_ID_RE.fullmatch(val) else None


def _explicit_session_id(ag: object) -> str | None:
    if not isinstance(ag, dict):
        return None
    for k in _SESSION_KEYS:
        if sid := _valid_session_id(ag.get(k)):
            return sid
    return None


def _path_variants(path: str) -> list[str]:
    norm = path.rstrip("/") or "/"
    real = _mod("external").real(path).rstrip("/") or "/"
    return [norm] if real == norm else [norm, real]


def _path_alias_map(paths: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in paths:
        for v in _path_variants(p):
            out.setdefault(v, p)
    return out


def _claude_latest_session(path: str, cutoff: float, projects: Path) -> tuple[float, str] | None:
    best: tuple[float, str] | None = None
    for variant in _path_variants(path):
        proj = projects / project_folder(variant)
        try:
            with os.scandir(proj) as it:
                for ent in it:
                    if not ent.name.endswith(".jsonl") or not ent.is_file():
                        continue
                    sid = _valid_session_id(ent.name[:-6])
                    if not sid:
                        continue
                    with contextlib.suppress(OSError):
                        mt = ent.stat().st_mtime
                        if mt > cutoff and (best is None or mt > best[0]):
                            best = (mt, sid)
        except OSError:
            continue
    return best


def _codex_rollout_head(path: Path, ino: int, size: int, subagents: bool = False) -> tuple[str, str, str]:
    """A rollout's (cwd, real cwd, session id) off its first line; all "" for none, and for a subagent's rollout unless
    `subagents` (the latest-session pick skips them; the transcript list shows them, as it always has)."""
    if size <= 0:
        return "", "", ""
    key = (str(path), ino, size)
    with _CACHE_LOCK:
        hit = _CODEX_HEAD_CACHE.get(key)
    if hit is None:
        hit = _read_codex_rollout_head(path)
        with _CACHE_LOCK:
            _CODEX_HEAD_CACHE[key] = hit
    cwd, real_cwd, sid, sub = hit
    return ("", "", "") if sub and not subagents else (cwd, real_cwd, sid)


def _read_codex_rollout_head(path: Path) -> tuple[str, str, str, bool]:
    cwd, real_cwd, sid, sub = "", "", "", False
    try:
        with path.open(errors="replace") as fh:
            first = fh.readline()
        payload = (json.loads(first).get("payload") or {}) if first else {}
        if isinstance(payload, dict):
            src = payload.get("source")
            sub = isinstance(src, dict) and "subagent" in src
            raw_cwd = str(payload.get("cwd") or "")
            cwd = (raw_cwd.rstrip("/") or "/") if raw_cwd else ""
            sid = _valid_session_id(payload.get("id") or payload.get("session_id")) or ""
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    if cwd and not sid and (m := _UUID_TAIL_RE.search(path.stem)):
        sid = m.group(1)
    if cwd:
        real_cwd = _mod("external").real(cwd).rstrip("/") or "/"
    return (cwd, real_cwd, sid, sub) if cwd else ("", "", "", sub)


def _safe_subdirs(p: Path) -> list[Path]:
    try:
        return [c for c in p.iterdir() if c.is_dir()]
    except OSError:
        return []


def _codex_day_dirs(root: Path, cutoff: float, prune: bool = True) -> list[Path]:
    """Codex's sessions/Y/M/D dirs. prune: skip a day older than cutoff whose dir hasn't changed since (a rollout appended
    to, as a resumed session's, leaves its dir's mtime alone: a caller that must see those passes prune=False)."""
    out: list[Path] = []
    try:
        if not root.is_dir():
            return out
    except OSError:
        return out
    for y in _safe_subdirs(root):
        for m in _safe_subdirs(y):
            for d in _safe_subdirs(m):
                with contextlib.suppress(OSError):
                    dt = _parse_day_dir(y.name, m.name, d.name)
                    if prune and dt is not None and dt < cutoff - 86400 and d.stat().st_mtime < cutoff - 86400:
                        continue
                    out.append(d)
    return out


def _parse_day_dir(y: str, m: str, d: str) -> float | None:
    if not (y.isdigit() and m.isdigit() and d.isdigit()):
        return None
    try:
        return datetime(int(y), int(m), int(d), tzinfo=timezone.utc).timestamp()  # noqa: UP017
    except ValueError:
        return None


def _prune_codex_cache(seen_keys: set[tuple[str, int, int]]) -> None:
    with _CACHE_LOCK:
        if len(_CODEX_HEAD_CACHE) <= max(len(seen_keys) * 2, 4096):
            return
        for k in list(_CODEX_HEAD_CACHE):
            if k not in seen_keys:
                _CODEX_HEAD_CACHE.pop(k, None)


_CODEX_DAY_CACHE: dict[str, tuple[int, float, list[tuple[str, int, int, float]]]] = {}
_CODEX_DAY_TTL = 60.0


def _codex_day_entries(d: Path, is_today: bool, now: float) -> list[tuple[str, int, int, float]]:
    """List (path, ino, size, mtime) for rollout JSONL files in one Codex day dir; quiescent past days (>24h) cache by dir mtime_ns with a 60s TTL."""
    key = str(d)
    cacheable = False
    mtime_ns = 0
    if not is_today:
        try:
            st_dir = d.stat()
            mtime_ns = st_dir.st_mtime_ns
            cacheable = (now - st_dir.st_mtime) > 86400
        except OSError:
            with _CACHE_LOCK:
                _CODEX_DAY_CACHE.pop(key, None)
            return []
        if cacheable:
            with _CACHE_LOCK:
                hit = _CODEX_DAY_CACHE.get(key)
            if hit is not None and hit[0] == mtime_ns and (now - hit[1]) < _CODEX_DAY_TTL:
                return hit[2]
    rows: list[tuple[str, int, int, float]] = []
    try:
        entries = list(os.scandir(d))
    except OSError:
        return []
    for ent in entries:
        if not (ent.name.startswith("rollout-") and ent.name.endswith(".jsonl") and ent.is_file()):
            continue
        try:
            st = ent.stat()
        except OSError:
            continue
        if st.st_size > 0:
            rows.append((ent.path, st.st_ino, st.st_size, st.st_mtime))
    if cacheable and all((now - r[3]) > 86400 for r in rows):
        with _CACHE_LOCK:
            if len(_CODEX_DAY_CACHE) >= 256:
                _CODEX_DAY_CACHE.clear()
            _CODEX_DAY_CACHE[key] = (mtime_ns, now, rows)
    return rows


def _codex_latest_sessions(paths: set[str], cutoff: float) -> dict[str, tuple[float, str, Path]]:
    """Each path's newest session over every login: (mtime, id, the login's directory)."""
    want = _path_alias_map(paths)
    best: dict[str, tuple[float, str, Path]] = {}
    seen_keys: set[tuple[str, int, int]] = set()
    now = time.time()
    today_parts = time.strftime("%Y/%m/%d").split("/")
    for home, d in [(h, d) for h in _mod("subscriptions").directories("codex") for d in _codex_day_dirs(h / "sessions", cutoff)]:
        is_today = list(d.parts[-3:]) == today_parts
        for ent_path, ino, size, mtime in _codex_day_entries(d, is_today, now):
            if mtime <= cutoff:
                continue
            seen_keys.add((ent_path, ino, size))
            cwd, real_cwd, sid = _codex_rollout_head(Path(ent_path), ino, size)
            if not sid or not cwd:
                continue
            orig = want.get(cwd) or (real_cwd and want.get(real_cwd))
            if orig and (orig not in best or mtime > best[orig][0]):
                best[orig] = (mtime, sid, home)
    _prune_codex_cache(seen_keys)
    return best


_AGY_SESSION_SQL = {
    (True, True): "select conversation_id, workspace_uris, last_modified_time from conversation_summaries where (parent_conversation_id is null or parent_conversation_id = '')",
    (True, False): "select conversation_id, workspace_uris, last_modified_time from conversation_summaries",
    (False, True): "select conversation_id, workspace_uris from conversation_summaries where (parent_conversation_id is null or parent_conversation_id = '')",
    (False, False): "select conversation_id, workspace_uris from conversation_summaries",
}


def _agy_uri_map(paths: set[str]) -> dict[str, str]:
    uri_map: dict[str, str] = {}
    for p in paths:
        for norm in _path_variants(p):
            enc = Path(norm).as_uri().rstrip("/") if norm.startswith("/") else f"file://{norm}"
            for k in (norm, f"file://{norm}", enc):
                uri_map.setdefault(k, p)
    return uri_map


def _load_agy_rows(db_path: Path) -> list[tuple[str, list[str], float]]:
    from urllib.parse import unquote

    stamp = _db_stamp(db_path)
    if stamp is None:
        return []
    pk = str(db_path)
    with _CACHE_LOCK:
        hit = _AGY_DB_CACHE.get(pk)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            cols = {r[1] for r in db.execute("pragma table_info(conversation_summaries)").fetchall()}
            rows = db.execute(_AGY_SESSION_SQL[("last_modified_time" in cols, "parent_conversation_id" in cols)]).fetchall()
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError):
        return []
    parsed: list[tuple[str, list[str], float]] = []
    for row in rows:
        sid = _valid_session_id(row[0])
        if not sid:
            continue
        try:
            uris = json.loads(row[1]) if isinstance(row[1], str) else []
        except ValueError:
            uris = []
        if not isinstance(uris, list):
            continue
        keys = [k for u in uris if isinstance(u, str) for k in (u.rstrip("/") or "/", unquote(u).rstrip("/") or "/")]
        ts_ms = _parse_ts_ms(row[2]) if len(row) > 2 else None
        parsed.append((sid, keys, (ts_ms / 1000.0) if ts_ms else 0.0))
    with _CACHE_LOCK:
        if len(_AGY_DB_CACHE) >= 32:
            _AGY_DB_CACHE.clear()
        _AGY_DB_CACHE[pk] = (stamp, parsed)
    return parsed


def _agy_latest_sessions(paths: set[str], cutoff: float) -> dict[str, tuple[float, str]]:
    root = Path(os.environ.get("AGY_HOME") or Path.home() / ".gemini/antigravity-cli")
    db_path = root / "conversation_summaries.db"
    try:
        if not db_path.is_file():
            return {}
    except OSError:
        return {}
    uri_map = _agy_uri_map(paths)
    parsed = _load_agy_rows(db_path)
    best: dict[str, tuple[float, str]] = {}
    for sid, keys, mt in parsed:
        matched = {uri_map[k] for k in keys if k in uri_map}
        if not matched:
            continue
        if mt <= 0 or mt > cutoff:
            tr = root / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
            with contextlib.suppress(OSError):
                mt = max(mt, tr.stat().st_mtime)
        if mt <= cutoff:
            continue
        for orig in matched:
            prev = best.get(orig)
            if prev is None or mt > prev[0]:
                best[orig] = (mt, sid)
    return best


def _load_opencode_rows(db_path: Path) -> list[tuple[str, str, float]]:
    stamp = _db_stamp(db_path)
    if stamp is None:
        return []
    pk = str(db_path)
    with _CACHE_LOCK:
        hit = _OPENCODE_DB_CACHE.get(pk)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            rows = db.execute(
                "select id, directory, time_updated from session"
                " where (parent_id is null or parent_id = '') and time_archived is null"
                " order by time_updated desc"
            ).fetchall()
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError):
        return []
    parsed: list[tuple[str, str, float]] = []
    for sid_raw, directory, updated in rows:
        dnorm = (str(directory or "").rstrip("/") or "/") if directory else ""
        sid = _valid_session_id(sid_raw) if dnorm else None
        if not sid:
            continue
        ts_ms = _parse_ts_ms(updated)
        parsed.append((sid, dnorm, (ts_ms / 1000.0) if ts_ms else 0.0))
    with _CACHE_LOCK:
        if len(_OPENCODE_DB_CACHE) >= 32:
            _OPENCODE_DB_CACHE.clear()
        _OPENCODE_DB_CACHE[pk] = (stamp, parsed)
    return parsed


def _opencode_latest_sessions(paths: set[str], cutoff: float) -> dict[str, tuple[float, str]]:
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    root = Path(os.environ.get("OPENCODE_DATA_HOME") or Path(xdg) / "opencode")
    db_path = root / "opencode.db"
    try:
        if not db_path.is_file():
            return {}
    except OSError:
        return {}
    ext = _mod("external")
    want = _path_alias_map(paths)
    has_symlink = any((p.rstrip("/") or "/") != (ext.real(p).rstrip("/") or "/") for p in paths)
    best: dict[str, tuple[float, str]] = {}
    for sid, dnorm, mt in _load_opencode_rows(db_path):
        orig = want.get(dnorm) or (has_symlink and want.get(ext.real(dnorm).rstrip("/") or "/"))
        if not orig or orig in best or mt <= cutoff:
            continue
        best[orig] = (mt, sid)
    return best


def _pick_session(
    path: str, ag: dict, live_ag: dict | None, cands: dict[str, tuple[Any, ...]], native: bool = True
) -> tuple[str | None, str | None]:
    want = _mod("last_agent").harness_of((live_ag or {}).get("agentType") or ag.get("type"))
    if sid := _explicit_session_id(live_ag):
        return want, sid
    if not native or not cands:
        return None, None
    born = created(path)
    fresh = {h: v for h, v in cands.items() if not (born and v[0] and v[0] * 1000 < born)}
    if want is not None:
        return (want, fresh[want][1]) if want in fresh else (None, None)
    if not fresh:
        return None, None
    picked_h, hit = max(fresh.items(), key=lambda kv: kv[1][0])
    return picked_h, hit[1]


def _pair_live_agents(pucks: list[dict], agents: list[tuple[str, dict | None]]) -> list[dict | None]:
    if len(agents) == len(pucks) and all(agents[i][0] == pucks[i].get("path") for i in range(len(pucks))):
        return [ag for _, ag in agents]
    by_path = dict(agents)
    return [by_path.get(p.get("path", "")) for p in pucks]


def _needed_session_paths(pucks: list[dict], live_list: list[dict | None]) -> dict[str, set[str]]:
    la = _mod("last_agent")
    need: dict[str, set[str]] = {"claude": set(), "codex": set(), "agy": set(), "opencode": set()}
    for puck, live_ag in zip(pucks, live_list):
        path, ag = puck.get("path"), puck.get("agent")
        if puck.get("nativeHost") is False or not isinstance(path, str) or not path or not isinstance(ag, dict):
            continue
        if _explicit_session_id(live_ag):
            continue
        want = la.harness_of((live_ag or {}).get("agentType") or ag.get("type"))
        for h in (want,) if want is not None else tuple(need):
            if h in need:
                need[h].add(path)
    return need


def _discover_sessions(need: dict[str, set[str]], cutoff: float) -> dict[str, dict[str, tuple[Any, ...]]]:
    """{path: {harness: (mtime, session id[, its login's directory: claude and codex])}}"""
    by_path: dict[str, dict[str, tuple[Any, ...]]] = {}
    homes = [h for h in _mod("subscriptions").directories("claude") if os.path.isdir(h / "projects")] if need["claude"] else []
    for ws_path in need["claude"] if homes else ():
        hits = [(*found, h) for h in homes if (found := _claude_latest_session(ws_path, cutoff, h / "projects"))]
        if hits:
            by_path.setdefault(ws_path, {})["claude"] = max(hits, key=lambda x: x[0])
    for h_name, fn in (("codex", _codex_latest_sessions), ("agy", _agy_latest_sessions), ("opencode", _opencode_latest_sessions)):
        if need[h_name]:
            for ws_path, hit in fn(need[h_name], cutoff).items():
                if ws_path in need[h_name]:
                    by_path.setdefault(ws_path, {})[h_name] = hit
    return by_path


def _login_to_name(name, home):
    """The login directory a resume command names when there are several, as the tab's shell may export another: "~" for the
    CLI's own default, whose real name opens Claude's first-run setup."""
    subs = _mod("subscriptions")
    if len(subs.directories(name)) < 2:
        return ""
    return "~" if subs.is_default(name, home) else str(home)


def add_sessions(pucks: list[dict], agents: list[tuple[str, dict | None]]) -> None:
    """Attach each puck's latest agent session_id (and harness/bin) so the Agents view can copy it or open a terminal."""
    live_list = _pair_live_agents(pucks, agents)
    need = _needed_session_paths(pucks, live_list)
    by_path = _discover_sessions(need, time.time() - 30 * 86400)
    for puck, live_ag in zip(pucks, live_list):
        path, ag = puck.get("path"), puck.get("agent")
        if not isinstance(path, str) or not path or not isinstance(ag, dict):
            continue
        native = puck.get("nativeHost") is not False
        picked_h, sid = _pick_session(path, ag, live_ag, by_path.get(path, {}), native=native)
        if sid:
            ag["session_id"] = sid
            if picked_h:
                ag["session_harness"] = picked_h
                if native and (b := harness_bin(picked_h)):
                    ag["session_bin"] = b
                hit = by_path.get(path, {}).get(picked_h, ())
                if hit[1:2] == (sid,) and len(hit) > 2 and (home := _login_to_name(picked_h, hit[2])):
                    ag["session_home"] = home


