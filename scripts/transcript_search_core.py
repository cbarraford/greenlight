#!/usr/bin/env python3
"""transcript_search: fast incremental full-text search over coding-agent transcripts.

    transcript_search.py search [--stdin] [--limit N] [--days D] [--harness H] [--budget S] [QUERY]
    transcript_search.py recent [--limit N] [--days D] [--harness H] [--budget S]
    transcript_search.py index  [--days D] [--budget S]
    transcript_search.py status

Indexes transcripts from Claude Code (~/.claude/projects/*/*.jsonl), Codex (~/.codex/sessions/…/rollout-*.jsonl),
Antigravity ($AGY_HOME/brain/<id>/.system_generated/logs/transcript.jsonl), OpenCode ($OPENCODE_DATA_HOME/opencode.db),
Gemini CLI ($GEMINI_HOME/tmp/*/chats/session-*.json), and Pi ($PI_CODING_AGENT_DIR/sessions/*/*.jsonl) into a local
SQLite FTS5 database at $GREENLIGHT_HOME/dash/transcript-index.db.

Stdlib only.
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import diag  # noqa: E402

SCHEMA_VERSION = 3
DEFAULT_DAYS = 30
DEFAULT_LIMIT = 25
MAX_LIMIT = 100
DEFAULT_SEARCH_BUDGET = 1.2
MAX_INITIAL_BYTES = 2 << 20  # 2 MiB tail cap for giant unindexed JSONL files
MAX_GEMINI_BYTES = 32 << 20  # 32 MiB ceiling for monolithic Gemini JSON sessions
MAX_HEAD_LINE_BYTES = 4 << 20  # 4 MiB ceiling when probing line 1 metadata
MAX_ENTRY_CHARS = 4000
MAX_ENTRIES_PER_SESSION = 2000
SNIPPET_RADIUS = 64
EXCERPT_RADIUS = 240

KNOWN_HARNESSES = frozenset({"claude", "codex", "agy", "opencode", "gemini", "pi"})
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_BIN_RE = re.compile(r"/[\w./@+-]{1,300}")
_UUID_TAIL_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_CLAUDE_CMD_RE = re.compile(r"<command-name>(.*?)</command-name>")
_CLAUDE_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_WORD_RE = re.compile(r"[^\W_]+(?:_+[^\W_]+)*", re.UNICODE)
_QUOTED_RE = re.compile(r'"([^"]+)"')
_AGY_ARG_KEYS = (
    "CommandLine", "Path", "AbsolutePath", "FilePath", "TargetFile", "Query", "Pattern", "Url", "Prompt",
    "command", "file_path", "path", "pattern", "url", "prompt",
)
_CLAUDE_ARG_KEYS = ("command", "file_path", "pattern", "description", "url", "prompt")


class DiscoveredSource:
    __slots__ = (
        "source_key", "harness", "session_id", "cwd", "title", "login_home",
        "mtime_ns", "size", "path", "db_path",
    )

    def __init__(
        self,
        source_key: str,
        harness: str,
        session_id: str,
        cwd: str,
        title: str,
        login_home: str,
        mtime_ns: int,
        size: int,
        path: Path | None = None,
        db_path: Path | None = None,
    ) -> None:
        self.source_key = source_key
        self.harness = harness
        self.session_id = session_id
        self.cwd = cwd
        self.title = title
        self.login_home = login_home
        self.mtime_ns = mtime_ns
        self.size = size
        self.path = path
        self.db_path = db_path

    def with_storable_meta(self) -> DiscoveredSource:
        return DiscoveredSource(
            source_key=self.source_key, harness=self.harness, session_id=self.session_id,
            cwd=_storable(self.cwd), title=_storable(self.title), login_home=self.login_home,
            mtime_ns=self.mtime_ns, size=self.size, path=self.path, db_path=self.db_path,
        )


_LAZY_MODS = frozenset({"agent_sessions", "subscriptions"})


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


def _agent_sessions() -> Any:
    return _mod("agent_sessions")


def _subscriptions() -> Any:
    return _mod("subscriptions")


def index_path() -> Path:
    return diag.home() / "dash" / "transcript-index.db"


def _valid_sid(val: object) -> str:
    return val if isinstance(val, str) and _SESSION_ID_RE.fullmatch(val) else ""


def _norm_cwd(val: object) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if not s:
        return ""
    if s.startswith("file://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(s)
        s = unquote(parsed.path or "")
    if not s.startswith("/"):
        return ""
    return _storable(s.rstrip("/") or "/")


def _storable(s: str) -> str:
    """Text cut in the middle of an emoji leaves half of it: valid JSON, but SQLite can't store it."""
    return s.encode("utf-8", "replace").decode()


def _clean_text(text: str, cap: int = MAX_ENTRY_CHARS) -> str:
    s = _SPACE_RE.sub(" ", _storable(text)).strip()
    s = _BLANK_LINES_RE.sub("\n\n", s)
    return s[:cap]


def _head_hash(path: Path) -> str | None:
    import hashlib

    try:
        with path.open("rb") as fh:
            head = fh.readline(4096)
    except OSError:
        return None
    return hashlib.sha256(head).hexdigest()[:16]


def _login_name(harness_name: str, login_dir: Path) -> str:
    subs = _subscriptions()
    if len(subs.directories(harness_name)) < 2:
        return ""
    return "~" if subs.is_default(harness_name, login_dir) else str(login_dir)


# ---------- database schema & lifecycle ----------


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sources (
            id INTEGER PRIMARY KEY,
            source_key TEXT UNIQUE NOT NULL,
            harness TEXT NOT NULL,
            session_id TEXT NOT NULL,
            cwd TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            login_home TEXT NOT NULL DEFAULT '',
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            byte_offset INTEGER NOT NULL DEFAULT 0,
            first_line_hash TEXT NOT NULL DEFAULT '',
            last_ts_ms INTEGER NOT NULL DEFAULT 0,
            indexed_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_sources_mtime ON sources(mtime_ns DESC);
        CREATE INDEX IF NOT EXISTS idx_sources_cwd ON sources(cwd);
        CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY,
            source_id INTEGER NOT NULL,
            seq INTEGER NOT NULL,
            role TEXT NOT NULL,
            ts_ms INTEGER NOT NULL DEFAULT 0,
            text TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_entries_source_seq ON entries(source_id, seq DESC);
        CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
            text,
            content='entries',
            content_rowid='id',
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
            INSERT INTO entries_fts(rowid, text) VALUES (new.id, new.text);
        END;
        CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
            INSERT INTO entries_fts(entries_fts, rowid, text) VALUES ('delete', old.id, old.text);
        END;
        CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
            INSERT INTO entries_fts(entries_fts, rowid, text) VALUES ('delete', old.id, old.text);
            INSERT INTO entries_fts(rowid, text) VALUES (new.id, new.text);
        END;
    """)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))


def _unlink_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def _chmod_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            with contextlib.suppress(OSError):
                os.chmod(p, 0o600)


def _is_corruption_error(exc: sqlite3.DatabaseError) -> bool:
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return False
    if type(exc) is sqlite3.DatabaseError:
        return True
    return any(tok in msg for tok in ("malformed", "not a database", "corrupt", "file is encrypted"))


def open_db(db_path: Path | None = None) -> sqlite3.Connection:
    target = db_path or index_path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if db_path is None:
        with contextlib.suppress(OSError):
            os.chmod(target.parent, 0o700)
    for attempt in range(2):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(target), timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
            has_meta = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
            ver_row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if has_meta else None
            if ver_row is None or ver_row[0] != str(SCHEMA_VERSION):
                if ver_row is not None:
                    conn.close()
                    _unlink_db_files(target)
                    continue
                conn.execute("PRAGMA journal_mode=WAL")
                _init_schema(conn)
                conn.commit()
            _chmod_db_files(target)
            return conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
            if attempt == 0 and _is_corruption_error(exc):
                _unlink_db_files(target)
                continue
            raise
    raise RuntimeError("failed to open transcript index")


def _rebuilds(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Damage deep in the file only shows once a query reaches it: start a new index, once."""
    @functools.wraps(fn)
    def run(*args: Any, **kw: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kw)
        except sqlite3.DatabaseError as exc:
            if not _is_corruption_error(exc):
                raise
            _unlink_db_files(kw.get("db_path") or index_path())
            return fn(*args, **kw)
    return run


# ---------- source discovery across harnesses ----------


def _discover_claude(cutoff: float) -> list[DiscoveredSource]:
    out: list[DiscoveredSource] = []
    seen_real: set[str] = set()
    for login_dir in _subscriptions().directories("claude"):
        projects = login_dir / "projects"
        try:
            real_proj = os.path.realpath(projects)
            if real_proj in seen_real or not projects.is_dir():
                continue
            seen_real.add(real_proj)
            proj_dirs = list(os.scandir(projects))
        except OSError:
            continue
        lhome = _login_name("claude", login_dir)
        for pdir in proj_dirs:
            if not pdir.is_dir():
                continue
            try:
                ents = list(os.scandir(pdir.path))
            except OSError:
                continue
            for ent in ents:
                if not (ent.name.endswith(".jsonl") and ent.is_file()):
                    continue
                sid = _valid_sid(ent.name[:-6])
                if not sid:
                    continue
                try:
                    st = ent.stat()
                except OSError:
                    continue
                if st.st_mtime <= cutoff or st.st_size <= 0:
                    continue
                out.append(DiscoveredSource(
                    source_key=ent.path, harness="claude", session_id=sid,
                    cwd="", title="", login_home=lhome,
                    mtime_ns=st.st_mtime_ns, size=st.st_size, path=Path(ent.path),
                ))
    return out


def _discover_codex(cutoff: float) -> list[DiscoveredSource]:
    out: list[DiscoveredSource] = []
    seen_real: set[str] = set()
    for login_dir in _subscriptions().directories("codex"):
        sess_root = login_dir / "sessions"
        try:
            real_root = os.path.realpath(sess_root)
            if real_root in seen_real or not sess_root.is_dir():
                continue
            seen_real.add(real_root)
        except OSError:
            continue
        lhome = _login_name("codex", login_dir)
        for day_dir in _agent_sessions()._codex_day_dirs(sess_root, cutoff, prune=False):
            try:
                ents = list(os.scandir(day_dir))
            except OSError:
                continue
            for ent in ents:
                if not (ent.name.startswith("rollout-") and ent.name.endswith(".jsonl") and ent.is_file()):
                    continue
                try:
                    st = ent.stat()
                except OSError:
                    continue
                if st.st_mtime <= cutoff or st.st_size <= 0:
                    continue
                m = _UUID_TAIL_RE.search(Path(ent.name).stem)
                sid = _valid_sid(m.group(1)) if m else _valid_sid(Path(ent.name).stem)
                out.append(DiscoveredSource(
                    source_key=ent.path, harness="codex", session_id=sid,
                    cwd="", title="", login_home=lhome,
                    mtime_ns=st.st_mtime_ns, size=st.st_size, path=Path(ent.path),
                ))
    return out


_AGY_META_SQL = {
    True: "select conversation_id, workspace_uris, title from conversation_summaries",
    False: "select conversation_id, workspace_uris, '' from conversation_summaries",
}


def _load_agy_meta(db_path: Path) -> dict[str, tuple[str, str]]:
    meta: dict[str, tuple[str, str]] = {}
    try:
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            cols = {r[1] for r in db.execute("pragma table_info(conversation_summaries)").fetchall()}
            rows = db.execute(_AGY_META_SQL["title" in cols]).fetchall()
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError):
        return meta
    for cid, uris_raw, title in rows:
        sid = _valid_sid(cid)
        if not sid:
            continue
        cwd = ""
        try:
            uris = json.loads(uris_raw) if isinstance(uris_raw, str) else []
        except ValueError:
            uris = []
        if isinstance(uris, list):
            for u in uris:
                if norm := _norm_cwd(u):
                    cwd = norm
                    break
        meta[sid] = (cwd, str(title or "").strip()[:160])
    return meta


def _discover_agy(cutoff: float) -> list[DiscoveredSource]:
    root = Path(os.environ.get("AGY_HOME") or Path.home() / ".gemini/antigravity-cli")
    brain = root / "brain"
    try:
        if not brain.is_dir():
            return []
        entries = list(os.scandir(brain))
    except OSError:
        return []
    db_path = root / "conversation_summaries.db"
    meta = _load_agy_meta(db_path) if db_path.is_file() else {}
    out: list[DiscoveredSource] = []
    for ent in entries:
        if not ent.is_dir():
            continue
        sid = _valid_sid(ent.name)
        if not sid:
            continue
        tr = Path(ent.path) / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            st = tr.stat()
        except OSError:
            continue
        if st.st_mtime <= cutoff or st.st_size <= 0:
            continue
        cwd, title = meta.get(sid, ("", ""))
        out.append(DiscoveredSource(
            source_key=str(tr), harness="agy", session_id=sid,
            cwd=cwd, title=title, login_home="",
            mtime_ns=st.st_mtime_ns, size=st.st_size, path=tr,
        ))
    return out


_OPENCODE_SESSION_SQL = {
    True: (
        "select id, directory, title, time_updated from session"
        " where (parent_id is null or parent_id = '') and time_archived is null"
    ),
    False: (
        "select id, directory, '', time_updated from session"
        " where (parent_id is null or parent_id = '') and time_archived is null"
    ),
}


def _discover_opencode(cutoff: float) -> tuple[list[DiscoveredSource], bool]:
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    root = Path(os.environ.get("OPENCODE_DATA_HOME") or Path(xdg) / "opencode")
    db_path = root / "opencode.db"
    try:
        if not db_path.is_file():
            return [], True
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            cols = {r[1] for r in db.execute("pragma table_info(session)").fetchall()}
            rows = db.execute(_OPENCODE_SESSION_SQL["title" in cols]).fetchall()
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError):
        return [], False
    out: list[DiscoveredSource] = []
    resolved = str(db_path.resolve())
    for sid_raw, directory, title, updated in rows:
        sid = _valid_sid(sid_raw)
        if not sid:
            continue
        ts_ms = _agent_sessions()._parse_ts_ms(updated) or 0
        if ts_ms / 1000.0 <= cutoff:
            continue
        out.append(DiscoveredSource(
            source_key=f"opencode:{resolved}:{sid}", harness="opencode", session_id=sid,
            cwd=_norm_cwd(directory), title=str(title or "").strip()[:160], login_home="",
            mtime_ns=ts_ms * 1_000_000, size=ts_ms, db_path=db_path,
        ))
    return out, True


def _discover_gemini(cutoff: float) -> list[DiscoveredSource]:
    root = Path(os.environ.get("GEMINI_HOME") or Path.home() / ".gemini") / "tmp"
    try:
        if not root.is_dir():
            return []
        proj_dirs = list(os.scandir(root))
    except OSError:
        return []
    out: list[DiscoveredSource] = []
    for pdir in proj_dirs:
        if not pdir.is_dir():
            continue
        chats = Path(pdir.path) / "chats"
        if not chats.is_dir():
            continue
        cwd = ""
        proj_root = Path(pdir.path) / ".project_root"
        with contextlib.suppress(OSError):
            cwd = _norm_cwd(proj_root.read_text(errors="replace").strip())
        try:
            ents = list(os.scandir(chats))
        except OSError:
            continue
        for ent in ents:
            if not (ent.name.startswith("session-") and ent.name.endswith(".json") and ent.is_file()):
                continue
            try:
                st = ent.stat()
            except OSError:
                continue
            if st.st_mtime <= cutoff or st.st_size <= 0:
                continue
            sid = _valid_sid(Path(ent.name).stem)
            out.append(DiscoveredSource(
                source_key=ent.path, harness="gemini", session_id=sid,
                cwd=cwd, title="", login_home="",
                mtime_ns=st.st_mtime_ns, size=st.st_size, path=Path(ent.path),
            ))
    return out


def _discover_pi(cutoff: float) -> list[DiscoveredSource]:
    root = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent") / "sessions"
    try:
        if not root.is_dir():
            return []
        subdirs = list(os.scandir(root))
    except OSError:
        return []
    out: list[DiscoveredSource] = []
    for sdir in subdirs:
        if not sdir.is_dir():
            continue
        try:
            ents = list(os.scandir(sdir.path))
        except OSError:
            continue
        for ent in ents:
            if not (ent.name.endswith(".jsonl") and ent.is_file()):
                continue
            try:
                st = ent.stat()
            except OSError:
                continue
            if st.st_mtime <= cutoff or st.st_size <= 0:
                continue
            sid = _valid_sid(Path(ent.name).stem)
            out.append(DiscoveredSource(
                source_key=ent.path, harness="pi", session_id=sid,
                cwd="", title="", login_home="",
                mtime_ns=st.st_mtime_ns, size=st.st_size, path=Path(ent.path),
            ))
    return out


def _discover_sources_with_status(
    days: int = DEFAULT_DAYS, harness_filter: str | None = None
) -> tuple[list[DiscoveredSource], set[str]]:
    cutoff = time.time() - max(1, days) * 86400
    scanners = (
        ("claude", _discover_claude),
        ("codex", _discover_codex),
        ("agy", _discover_agy),
        ("gemini", _discover_gemini),
        ("pi", _discover_pi),
    )
    out: list[DiscoveredSource] = []
    failed: set[str] = set()
    for name, fn in scanners:
        if harness_filter and harness_filter != name:
            continue
        out.extend(fn(cutoff))
    if not harness_filter or harness_filter == "opencode":
        oc_sources, oc_ok = _discover_opencode(cutoff)
        if oc_ok:
            out.extend(oc_sources)
        else:
            failed.add("opencode")
    out.sort(key=lambda s: s.mtime_ns, reverse=True)
    return out, failed


# ---------- transcript parsers (byte-offset incremental) ----------


def _read_jsonl_lines(path: Path, offset: int) -> tuple[list[bytes], int] | None:
    """Read complete JSONL lines from `offset`. On first read of giant files, tail the last MAX_INITIAL_BYTES."""
    lines: list[bytes] = []
    try:
        with path.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if offset == 0 and size > MAX_INITIAL_BYTES:
                fh.seek(size - MAX_INITIAL_BYTES)
                offset = size - MAX_INITIAL_BYTES + len(fh.readline())
            else:
                fh.seek(offset)
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                lines.append(raw)
    except OSError:
        return None
    return lines, offset


def _probe_line_meta(raw: bytes, harness_name: str) -> tuple[str, str, bool]:
    if harness_name == "claude" and b'"cwd"' not in raw and b'"sessionId"' not in raw:
        return "", "", False
    try:
        d = json.loads(raw)
    except ValueError:
        return "", "", False
    if not isinstance(d, dict):
        return "", "", False
    if harness_name == "codex":
        p = d.get("payload")
        if isinstance(p, dict):
            cwd = _norm_cwd(p.get("cwd"))
            sid = _valid_sid(p.get("id") or p.get("session_id")) if d.get("type") == "session_meta" else ""
            return cwd, sid, bool(cwd and sid)
    elif harness_name == "claude":
        cwd, sid = _norm_cwd(d.get("cwd")), _valid_sid(d.get("sessionId"))
        return cwd, sid, bool(cwd and sid)
    elif harness_name == "pi" and d.get("type") == "session":
        return _norm_cwd(d.get("cwd")), _valid_sid(d.get("id")), True
    return "", "", False


def _probe_head_meta(path: Path, harness_name: str) -> tuple[str, str]:
    """Read early lines of a JSONL file to discover (cwd, session_id) even when initial read seeks past head."""
    cwd, sid = "", ""
    try:
        with path.open("rb") as fh:
            for _ in range(30):
                raw = fh.readline(MAX_HEAD_LINE_BYTES)
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    while chunk := fh.readline(65536):
                        if chunk.endswith(b"\n"):
                            break
                    continue
                lcwd, lsid, done = _probe_line_meta(raw, harness_name)
                cwd = cwd or lcwd
                sid = sid or lsid
                if done:
                    break
    except OSError:
        pass
    return cwd, sid


def _claude_block_entry(b: dict[str, Any], role: str, ts: int) -> tuple[str, int, str] | None:
    btype = b.get("type")
    if btype == "text":
        t = str(b.get("text") or "")
        if cmd := _CLAUDE_CMD_RE.search(t):
            args_m = _CLAUDE_ARGS_RE.search(t)
            t = cmd.group(1) + (" " + args_m.group(1) if args_m else "")
        elif role == "user" and t.lstrip().startswith("<"):
            return None
        cleaned = _clean_text(t)
        return (role, ts, cleaned) if cleaned else None
    if btype == "tool_use":
        raw_inp = b.get("input")
        inp: dict[str, Any] = raw_inp if isinstance(raw_inp, dict) else {}
        arg = next((inp[k] for k in _CLAUDE_ARG_KEYS if inp.get(k)), "")
        cleaned = _clean_text(f"{b.get('name') or 'tool'} {' '.join(str(arg).split())}", 600)
        return ("tool", ts, cleaned) if cleaned else None
    return None


def _parse_claude_line(raw: bytes) -> tuple[str, str, list[tuple[str, int, str]]]:
    if b'"user"' not in raw and b'"assistant"' not in raw and b'"cwd"' not in raw:
        return "", "", []
    if b'"isSidechain":true' in raw or b'"isMeta":true' in raw:
        return "", "", []
    try:
        d = json.loads(raw)
    except ValueError:
        return "", "", []
    if not isinstance(d, dict):
        return "", "", []
    cwd, sid = _norm_cwd(d.get("cwd")), _valid_sid(d.get("sessionId"))
    if d.get("type") not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
        return cwd, sid, []
    m = d.get("message")
    if not isinstance(m, dict):
        return cwd, sid, []
    ts = _agent_sessions()._parse_ts_ms(d.get("timestamp")) or 0
    role = "user" if d["type"] == "user" else "assistant"
    ct = m.get("content")
    blocks = [{"type": "text", "text": ct}] if isinstance(ct, str) else (ct if isinstance(ct, list) else [])
    entries = [e for b in blocks if isinstance(b, dict) and (e := _claude_block_entry(b, role, ts)) is not None]
    return cwd, sid, entries


# what Codex puts in the user's name: <environment_context>… and the repo's AGENTS.md
_CODEX_INJECTED = ("<", "# AGENTS.md instructions")
_CODEX_TOKENS = (b'"message"', b'"user_message"', b'"agent_message"', b'"function_call"', b'"custom_tool_call"', b'"local_shell_call"', b'"cwd"')


def _codex_payload_entries(p: dict[str, Any], ts: int) -> list[tuple[str, int, str]]:
    ptype = p.get("type")
    entries: list[tuple[str, int, str]] = []
    if ptype == "message" and p.get("role") in ("user", "assistant"):
        role = str(p["role"])
        raw_ct = p.get("content")
        blocks = [{"text": raw_ct}] if isinstance(raw_ct, str) else (raw_ct if isinstance(raw_ct, list) else [])
        for b in blocks:
            t = str(b.get("text") or "") if isinstance(b, dict) else ""
            if t.strip() and (role != "user" or not t.lstrip().startswith(_CODEX_INJECTED)) and (cleaned := _clean_text(t)):
                entries.append((role, ts, cleaned))
    elif ptype in ("user_message", "agent_message"):
        t = str(p.get("message") or "")
        if ptype == "agent_message" or (t.strip() and not t.lstrip().startswith(_CODEX_INJECTED)):
            if cleaned := _clean_text(t):
                entries.append(("user" if ptype == "user_message" else "assistant", ts, cleaned))
    elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
        arg = " ".join(str(p.get("arguments") or p.get("input") or "").split())
        if cleaned := _clean_text(f"{p.get('name') or 'shell'} {arg}", 600):
            entries.append(("tool", ts, cleaned))
    return entries


def _parse_codex_line(raw: bytes) -> tuple[str, str, list[tuple[str, int, str]]]:
    if not any(tok in raw for tok in _CODEX_TOKENS):
        return "", "", []
    try:
        d = json.loads(raw)
    except ValueError:
        return "", "", []
    p = d.get("payload") if isinstance(d, dict) else None
    if not isinstance(p, dict):
        return "", "", []
    cwd = _norm_cwd(p.get("cwd"))
    sid = _valid_sid(p.get("id") or p.get("session_id")) if d.get("type") == "session_meta" else ""
    ts = _agent_sessions()._parse_ts_ms(d.get("timestamp") or p.get("timestamp")) or 0
    return cwd, sid, _codex_payload_entries(p, ts)


def _parse_agy_line(raw: bytes) -> tuple[str, str, list[tuple[str, int, str]]]:
    if b'"USER_INPUT"' not in raw and b'"PLANNER_RESPONSE"' not in raw:
        return "", "", []
    try:
        d = json.loads(raw)
    except ValueError:
        return "", "", []
    if not isinstance(d, dict):
        return "", "", []
    ts = _agent_sessions()._parse_ts_ms(d.get("timestamp")) or 0
    kind = d.get("type")
    entries: list[tuple[str, int, str]] = []
    if kind == "USER_INPUT":
        t = str(d.get("content") or "")
        if t.strip() and not t.lstrip().startswith("<") and (cleaned := _clean_text(t)):
            entries.append(("user", ts, cleaned))
    elif kind == "PLANNER_RESPONSE":
        if cleaned := _clean_text(str(d.get("content") or "")):
            entries.append(("assistant", ts, cleaned))
        tcs = d.get("tool_calls")
        for tc in tcs if isinstance(tcs, list) else ():
            if not isinstance(tc, dict):
                continue
            raw_args = tc.get("args")
            args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            arg = next((args[k] for k in _AGY_ARG_KEYS if args.get(k)), "")
            if cleaned := _clean_text(f"{tc.get('name') or 'tool'} {' '.join(str(arg).split())}", 600):
                entries.append(("tool", ts, cleaned))
    return "", "", entries


def _parse_pi_line(raw: bytes) -> tuple[str, str, list[tuple[str, int, str]]]:
    if b'"message"' not in raw and b'"session"' not in raw:
        return "", "", []
    try:
        d = json.loads(raw)
    except ValueError:
        return "", "", []
    if not isinstance(d, dict):
        return "", "", []
    if d.get("type") == "session":
        return _norm_cwd(d.get("cwd")), _valid_sid(d.get("id")), []
    if d.get("type") != "message":
        return "", "", []
    m = d.get("message")
    if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
        return "", "", []
    ts = _agent_sessions()._parse_ts_ms(d.get("timestamp") or m.get("timestamp")) or 0
    role = str(m["role"])
    ct = m.get("content")
    entries: list[tuple[str, int, str]] = []
    if isinstance(ct, str):
        if cleaned := _clean_text(ct):
            entries.append((role, ts, cleaned))
    elif isinstance(ct, list):
        for b in ct:
            if isinstance(b, dict) and b.get("type") == "text":
                if cleaned := _clean_text(str(b.get("text") or "")):
                    entries.append((role, ts, cleaned))
    return "", "", entries


_JSONL_PARSERS = {
    "claude": _parse_claude_line,
    "codex": _parse_codex_line,
    "agy": _parse_agy_line,
    "pi": _parse_pi_line,
}


def _parse_jsonl_source(src: DiscoveredSource, offset: int) -> tuple[str, str, list[tuple[str, int, str]], int] | None:
    assert src.path is not None
    cwd = src.cwd
    header_sid = ""
    if offset == 0 and src.harness in ("claude", "codex", "pi"):
        h_cwd, h_sid = _probe_head_meta(src.path, src.harness)
        cwd = cwd or h_cwd
        header_sid = h_sid
    read_res = _read_jsonl_lines(src.path, offset)
    if read_res is None:
        return None
    lines, new_offset = read_res
    parser = _JSONL_PARSERS[src.harness]
    entries: list[tuple[str, int, str]] = []
    for raw in lines:
        l_cwd, l_sid, l_entries = parser(raw)
        if not cwd and l_cwd:
            cwd = l_cwd
        if not header_sid and l_sid:
            header_sid = l_sid
        entries.extend(l_entries)
    sid = header_sid or src.session_id
    return cwd, sid, entries, new_offset


def _parse_gemini_source(src: DiscoveredSource) -> tuple[str, str, list[tuple[str, int, str]]] | None:
    assert src.path is not None
    if src.size > MAX_GEMINI_BYTES:
        return src.cwd, src.session_id, []
    try:
        raw = src.path.read_bytes()
        d = json.loads(raw.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return src.cwd, src.session_id, []
    sid = _valid_sid(d.get("sessionId")) or src.session_id
    cwd = src.cwd or _norm_cwd(d.get("cwd"))
    entries: list[tuple[str, int, str]] = []
    msgs = d.get("messages")
    for msg in msgs if isinstance(msgs, list) else ():
        if not isinstance(msg, dict):
            continue
        mtype = str(msg.get("type") or msg.get("role") or "").lower()
        role = "user" if mtype == "user" else "assistant" if mtype in ("gemini", "model", "assistant") else ""
        if not role:
            continue
        ts = _agent_sessions()._parse_ts_ms(msg.get("timestamp")) or 0
        content = msg.get("content")
        if isinstance(content, str):
            if cleaned := _clean_text(content):
                entries.append((role, ts, cleaned))
        elif isinstance(content, list):
            parts = [str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("text")]
            if cleaned := _clean_text("\n".join(parts)):
                entries.append((role, ts, cleaned))
    return cwd, sid, entries


def _parse_opencode_source(src: DiscoveredSource) -> list[tuple[str, int, str]] | None:
    assert src.db_path is not None
    entries: list[tuple[str, int, str]] = []
    try:
        db = sqlite3.connect(f"{src.db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            msg_roles: dict[str, tuple[str, int]] = {}
            for mid, mdata, mcreated in db.execute(
                "select id, data, time_created from message where session_id = ? order by time_created asc",
                (src.session_id,),
            ).fetchall():
                try:
                    md = json.loads(mdata) if isinstance(mdata, str) else {}
                except ValueError:
                    md = {}
                role = md.get("role") if isinstance(md, dict) else ""
                if role in ("user", "assistant"):
                    msg_roles[str(mid)] = (str(role), _agent_sessions()._parse_ts_ms(mcreated) or 0)
            for mid, pdata, pcreated in db.execute(
                "select message_id, data, time_created from part where session_id = ? order by time_created asc",
                (src.session_id,),
            ).fetchall():
                role, mts = msg_roles.get(str(mid), ("", 0))
                if not role:
                    continue
                try:
                    pd = json.loads(pdata) if isinstance(pdata, str) else {}
                except ValueError:
                    continue
                if not isinstance(pd, dict):
                    continue
                ts = _agent_sessions()._parse_ts_ms(pcreated) or mts
                ptype = pd.get("type")
                if ptype == "text" and (cleaned := _clean_text(str(pd.get("text") or ""))):
                    entries.append((role, ts, cleaned))
                elif ptype == "tool" and pd.get("tool"):
                    raw_state = pd.get("state")
                    state: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
                    title = state.get("title") or ""
                    if cleaned := _clean_text(f"{pd['tool']} {title}", 600):
                        entries.append(("tool", ts, cleaned))
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError):
        return None
    return entries


# ---------- incremental index sync ----------


def _delete_source(conn: sqlite3.Connection, source_id: int) -> None:
    conn.execute("DELETE FROM entries WHERE source_id = ?", (source_id,))
    conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))


def _upsert_entries(
    conn: sqlite3.Connection,
    source_id: int,
    entries: list[tuple[str, int, str]],
    start_seq: int,
    replace: bool,
) -> None:
    if replace:
        conn.execute("DELETE FROM entries WHERE source_id = ?", (source_id,))
        start_seq = 0
    if not entries:
        return
    batch = entries[-MAX_ENTRIES_PER_SESSION:]
    rows = [(source_id, start_seq + i, role, ts, text) for i, (role, ts, text) in enumerate(batch)]
    conn.executemany("INSERT INTO entries(source_id, seq, role, ts_ms, text) VALUES (?, ?, ?, ?, ?)", rows)
    if not replace:
        total = int(conn.execute("SELECT COUNT(*) FROM entries WHERE source_id = ?", (source_id,)).fetchone()[0])
        overflow = total - MAX_ENTRIES_PER_SESSION
        if overflow > 0:
            conn.execute(
                "DELETE FROM entries WHERE id IN ("
                "SELECT id FROM entries WHERE source_id = ? ORDER BY seq ASC LIMIT ?)",
                (source_id, overflow),
            )


def _read_source_entries(
    src: DiscoveredSource, existing: dict[str, Any] | None, append_ok: bool
) -> tuple[str, str, list[tuple[str, int, str]], int] | None:
    if src.harness in _JSONL_PARSERS:
        offset = int(existing["byte_offset"]) if (append_ok and existing is not None) else 0
        return _parse_jsonl_source(src, offset)
    if src.harness == "gemini":
        parsed_g = _parse_gemini_source(src)
        return (*parsed_g, src.size) if parsed_g is not None else None
    parsed_oc = _parse_opencode_source(src)
    return (src.cwd, src.session_id, parsed_oc, src.size) if parsed_oc is not None else None


def _index_one(
    conn: sqlite3.Connection,
    src: DiscoveredSource,
    existing: dict[str, Any] | None,
    now_s: int,
) -> bool:
    is_jsonl = src.harness in _JSONL_PARSERS
    hhash = ""
    if is_jsonl and src.path:
        h = _head_hash(src.path)
        if h is None:
            return False
        hhash = h
    append_ok = (
        is_jsonl
        and existing is not None
        and existing["first_line_hash"] == hhash
        and hhash != ""
        and 0 < existing["byte_offset"] <= src.size
    )
    parsed = _read_source_entries(src, existing, append_ok)
    if parsed is None:
        return False
    cwd, sid, entries, new_offset = parsed

    if not cwd and existing:
        cwd = str(existing["cwd"] or "")
    if existing and (not sid or (append_ok and existing.get("session_id"))):
        sid = str(existing["session_id"] or sid)
    last_ts = max((ts for _, ts, _ in entries), default=0) or (int(existing["last_ts_ms"] or 0) if existing else 0) or (src.mtime_ns // 1_000_000)

    if existing is None:
        cur = conn.execute(
            "INSERT INTO sources(source_key, harness, session_id, cwd, title, login_home,"
            " mtime_ns, size, byte_offset, first_line_hash, last_ts_ms, indexed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (src.source_key, src.harness, sid, cwd, src.title, src.login_home,
             src.mtime_ns, src.size, new_offset, hhash, last_ts, now_s),
        )
        source_id, start_seq = int(cur.lastrowid or 0), 0
    else:
        source_id = int(existing["id"])
        conn.execute(
            "UPDATE sources SET session_id=?, cwd=?, title=?, login_home=?,"
            " mtime_ns=?, size=?, byte_offset=?, first_line_hash=?, last_ts_ms=?, indexed_at=?"
            " WHERE id=?",
            (sid, cwd, src.title or existing["title"], src.login_home,
             src.mtime_ns, src.size, new_offset, hhash, last_ts, now_s, source_id),
        )
        row = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM entries WHERE source_id=?", (source_id,)).fetchone() if append_ok else None
        start_seq = int(row[0]) if row else 0

    _upsert_entries(conn, source_id, entries, start_seq, replace=not append_ok)
    return True


def _should_skip_sync(conn: sqlite3.Connection, sync_ttl: float, harness_filter: str | None, days: int) -> tuple[bool, int]:
    if sync_ttl <= 0 or harness_filter is not None:
        return False, 0
    rows = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('last_sync_at', 'last_pending', 'last_sync_days')").fetchall())
    if "last_sync_at" not in rows:
        return False, 0
    try:
        last_at = float(rows["last_sync_at"])
        last_pending = int(rows.get("last_pending") or 0)
        last_days = int(rows.get("last_sync_days") or DEFAULT_DAYS)
    except ValueError:
        return False, 0
    if days > last_days:
        return False, 0
    return 0 <= time.time() - last_at < sync_ttl, last_pending  # a clock set back must not stop syncing


def _sync_meta_updates(conn: sqlite3.Connection, discovered: list[DiscoveredSource], existing_rows: dict[str, dict[str, Any]]) -> bool:
    changed = False
    for src in discovered:
        ex = existing_rows.get(src.source_key)
        if ex is None or ex["mtime_ns"] != src.mtime_ns or ex["size"] != src.size:
            continue
        new_cwd = src.cwd or str(ex["cwd"] or "")
        new_title = src.title or str(ex["title"] or "")
        if new_cwd != ex["cwd"] or new_title != ex["title"] or src.login_home != ex["login_home"]:
            conn.execute(
                "UPDATE sources SET cwd=?, title=?, login_home=? WHERE id=?",
                (new_cwd, new_title, src.login_home, int(ex["id"])),
            )
            changed = True
    return changed


def _prune_stale_sources(
    conn: sqlite3.Connection,
    existing_rows: dict[str, dict[str, Any]],
    discovered_keys: set[str],
    harness_filter: str | None,
    failed_harnesses: set[str],
    days: int,
) -> int:
    pruned = 0
    for sk, row in existing_rows.items():
        h = str(row["harness"])
        if (harness_filter and h != harness_filter) or h in failed_harnesses or sk in discovered_keys:
            continue
        if days < DEFAULT_DAYS and (sk.startswith("opencode:") or os.path.isfile(sk)):
            continue
        _delete_source(conn, int(row["id"]))
        pruned += 1
    return pruned


def _index_current(conn: sqlite3.Connection, src: DiscoveredSource, now_s: int) -> bool:
    """Index one session against its row as it is now: another search may have just added or extended it."""
    conn.execute("BEGIN IMMEDIATE")
    done = False
    try:
        row = conn.execute("SELECT * FROM sources WHERE source_key = ?", (src.source_key,)).fetchone()
        if row is None or (row["mtime_ns"], row["size"]) != (src.mtime_ns, src.size):
            done = _index_one(conn, src, dict(row) if row else None, now_s)
    finally:
        if done:
            conn.commit()
        else:
            conn.rollback()
    return done


def sync_index(
    conn: sqlite3.Connection,
    days: int = DEFAULT_DAYS,
    harness_filter: str | None = None,
    budget_secs: float | None = DEFAULT_SEARCH_BUDGET,
    sync_ttl: float = 0.0,
) -> dict[str, int]:
    skip, last_pending = _should_skip_sync(conn, sync_ttl, harness_filter, days)
    if skip:
        total = int(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        return {"indexed": 0, "pending": last_pending, "pruned": 0, "total_sources": total}
    found, failed_harnesses = _discover_sources_with_status(days=days, harness_filter=harness_filter)
    discovered = [s.with_storable_meta() for s in found]
    deadline = (time.monotonic() + budget_secs) if budget_secs is not None else None
    existing_rows = {
        row["source_key"]: dict(row)
        for row in conn.execute(
            "SELECT id, source_key, harness, session_id, cwd, title, login_home, mtime_ns, size, byte_offset, first_line_hash, last_ts_ms FROM sources"
        ).fetchall()
    }
    discovered_keys = {s.source_key for s in discovered}
    pruned = _prune_stale_sources(conn, existing_rows, discovered_keys, harness_filter, failed_harnesses, days)
    meta_changed = _sync_meta_updates(conn, discovered, existing_rows)
    if pruned or meta_changed:
        conn.commit()

    dirty = [
        s for s in discovered
        if (ex := existing_rows.get(s.source_key)) is None
        or ex["mtime_ns"] != s.mtime_ns
        or ex["size"] != s.size
    ]
    indexed = 0
    attempted = 0
    now_s = int(time.time())
    for src in dirty:
        if attempted > 0 and deadline is not None and time.monotonic() >= deadline:
            break
        attempted += 1
        indexed += _index_current(conn, src, now_s)
    pending = max(0, len(dirty) - attempted)
    if harness_filter is None and days >= DEFAULT_DAYS:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync_at', ?)", (f"{time.time():.3f}",))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_pending', ?)", (str(pending),))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync_days', ?)", (str(days),))
        conn.commit()
    return {
        "indexed": indexed,
        "pending": pending,
        "pruned": pruned,
        "total_sources": len(discovered),
    }


# ---------- FTS5 query construction, snippets & ranking ----------


def build_fts_query(raw: str) -> tuple[str, list[str]]:
    """Convert arbitrary user text into a safe FTS5 MATCH expression and highlight terms."""
    stripped = raw.strip()
    if not stripped:
        return "", []
    if stripped.isascii():
        text = stripped
    else:
        import unicodedata

        text = unicodedata.normalize("NFC", stripped)
    parts: list[str] = []
    terms: list[str] = []

    def _collect_quoted(m: re.Match[str]) -> str:
        phrase = " ".join(_WORD_RE.findall(m.group(1)))
        if phrase:
            parts.append(f'"{phrase}"')
            terms.append(phrase.lower())
        return " "

    remainder = _QUOTED_RE.sub(_collect_quoted, text) if text.count('"') >= 2 else text
    tokens = _WORD_RE.findall(remainder)[:16]
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        terms.append(low)
        use_prefix = len(tok) >= 2 and (idx == len(tokens) - 1 or len(tok) >= 3)
        parts.append(f'"{tok}"*' if use_prefix else f'"{tok}"')
    return " ".join(parts), terms


def _fold_diacritics(s: str) -> str:
    import unicodedata

    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn").lower()


def _find_match_span(text: str, terms: list[str]) -> tuple[int, int]:
    if not terms:
        return -1, 0
    low = text.lower()
    best_pos = -1
    best_len = 0
    for term in terms:
        if not term:
            continue
        pos = low.find(term)
        if pos >= 0 and (best_pos < 0 or pos < best_pos):
            best_pos = pos
            best_len = len(term)
    if best_pos >= 0:
        return best_pos, best_len
    folded_chars: list[str] = []
    orig_idx: list[int] = []
    for i, ch in enumerate(text):
        fch = _fold_diacritics(ch)
        for c in fch:
            folded_chars.append(c)
            orig_idx.append(i)
    folded = "".join(folded_chars)
    for term in terms:
        ft = _fold_diacritics(term)
        if not ft:
            continue
        pos = folded.find(ft)
        if pos >= 0:
            start = orig_idx[pos]
            end = orig_idx[min(pos + len(ft) - 1, len(orig_idx) - 1)] + 1
            return start, end - start
    return -1, 0


def _make_window(text: str, pos: int, match_len: int, radius: int, single_line: bool) -> str:
    if pos < 0:
        out = text[: radius * 2]
        out = " ".join(out.split()) if single_line else out.strip()
        return out + ("…" if len(text) > radius * 2 else "")
    lo = max(0, pos - radius)
    hi = min(len(text), pos + max(match_len, 1) + radius)
    if lo > 0:
        sp = text.find(" ", lo, pos)
        if 0 <= sp < pos:
            lo = sp + 1
    if hi < len(text):
        sp = text.rfind(" ", pos + match_len, hi)
        if sp > pos + match_len:
            hi = sp
    chunk = text[lo:hi]
    chunk = " ".join(chunk.split()) if single_line else chunk.strip()
    return ("…" if lo > 0 else "") + chunk + ("…" if hi < len(text) else "")


def _format_hit(
    row: sqlite3.Row,
    terms: list[str],
    match_count: int,
    score: float,
    bins: dict[str, str],
    isdir_cache: dict[str, bool],
) -> dict[str, Any]:
    text = str(row["text"] or "")
    pos, mlen = _find_match_span(text, terms)
    cwd = str(row["cwd"] or "")
    workspace = Path(cwd).name if cwd else ""
    if not cwd:
        exists = False
    else:
        cached = isdir_cache.get(cwd)
        if cached is None:
            cached = os.path.isdir(cwd)
            isdir_cache[cwd] = cached
        exists = cached
    h_name = str(row["harness"])
    ts_ms = int(row["ts_ms"] or row["last_ts_ms"] or (int(row["mtime_ns"]) // 1_000_000))
    hit: dict[str, Any] = {
        "harness": h_name,
        "session_id": str(row["session_id"]),
        "cwd": cwd,
        "workspace": workspace,
        "exists": exists,
        "title": str(row["title"] or ""),
        "role": str(row["role"] or "assistant"),
        "snippet": _make_window(text, pos, mlen, SNIPPET_RADIUS, single_line=True),
        "excerpt": _make_window(text, pos, mlen, EXCERPT_RADIUS, single_line=False),
        "ts_ms": ts_ms,
        "match_count": match_count,
        "score": round(score, 4),
    }
    if b := bins.get(h_name):
        hit["bin"] = b
    if lh := str(row["login_home"] or ""):
        hit["home"] = lh
    return hit


def _active_harnesses_cfg() -> dict[str, Any]:
    """Read `harnesses` from an already-loaded runtime CONFIG override, or directly from config.json."""
    for mod_name, attr in (("greenlight", "CONFIG"), ("harness", "CONFIG"), ("_gl.config_store", "_SHARED_CONFIG")):
        mod = sys.modules.get(mod_name)
        cfg = getattr(mod, attr, None) if mod is not None else None
        if isinstance(cfg, dict):
            hs = cfg.get("harnesses")
            return hs if isinstance(hs, dict) else {}
    try:
        raw = json.loads((diag.home().expanduser() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return {}
    hs = raw.get("harnesses") if isinstance(raw, dict) else None
    return hs if isinstance(hs, dict) else {}


def _harness_bins(harnesses: set[str] | None = None) -> dict[str, str]:
    if harnesses is not None and not harnesses:
        return {}
    hs = _active_harnesses_cfg()
    if not hs:
        return {}
    out: dict[str, str] = {}
    for h in (harnesses if harnesses is not None else KNOWN_HARNESSES):
        c = hs.get(h)
        b = c.get("bin") if isinstance(c, dict) else None
        if isinstance(b, str) and _BIN_RE.fullmatch(b) and ".." not in b:
            out[h] = b
    return out


def _safe_sync(
    conn: sqlite3.Connection,
    *,
    days: int,
    harness_filter: str | None,
    budget_secs: float | None,
    sync_ttl: float,
) -> dict[str, int]:
    try:
        return sync_index(conn, days=days, harness_filter=harness_filter, budget_secs=budget_secs, sync_ttl=sync_ttl)
    except sqlite3.OperationalError:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()
        total = 0
        with contextlib.suppress(sqlite3.Error):
            total = int(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        return {"indexed": 0, "pending": 0, "pruned": 0, "total_sources": total}


# One row per session: its best line, and how many of its lines match.
_SEARCH_SQL = """
WITH m AS MATERIALIZED (
    SELECT rowid AS id, bm25(entries_fts) AS rank FROM entries_fts WHERE entries_fts MATCH :q
), scored AS (
    SELECT e.id, s.harness, CASE WHEN s.session_id != '' THEN s.session_id ELSE s.id END AS session, s.mtime_ns,
        -m.rank  -- bm25 is negative: more negative is a stronger match
        + 1.5 / (1.0 + 0.35 * max(0.0, (:now_ms
            - COALESCE(NULLIF(e.ts_ms, 0), NULLIF(s.last_ts_ms, 0), s.mtime_ns / 1000000)) / 86400000.0))
        + CASE WHEN e.role IN ('user', 'assistant') THEN 0.25 ELSE 0.0 END AS score
    FROM m JOIN entries e ON e.id = m.id JOIN sources s ON s.id = e.source_id
    WHERE s.mtime_ns >= :cutoff_ns AND (:harness IS NULL OR s.harness = :harness)
), best AS (  -- with MAX(), SQLite takes the other columns from the row that has it
    SELECT id, MAX(score) AS score, mtime_ns, COUNT(*) AS matches FROM scored GROUP BY harness, session
)
SELECT b.score, b.matches, e.role, e.ts_ms, e.text,
    s.harness, s.session_id, s.cwd, s.title, s.login_home, s.mtime_ns, s.last_ts_ms
FROM best b JOIN entries e ON e.id = b.id JOIN sources s ON s.id = e.source_id
ORDER BY b.score DESC, b.mtime_ns DESC LIMIT :limit
"""


@_rebuilds
def search(
    query: str,
    *,
    limit: int = DEFAULT_LIMIT,
    days: int = DEFAULT_DAYS,
    harness_filter: str | None = None,
    budget_secs: float | None = DEFAULT_SEARCH_BUDGET,
    sync: bool = True,
    sync_ttl: float = 0.0,
    db_path: Path | None = None,
) -> dict[str, Any]:
    limit = max(1, min(limit, MAX_LIMIT))
    fts_query, terms = build_fts_query(query)
    conn = open_db(db_path)
    try:
        stats = (
            _safe_sync(conn, days=days, harness_filter=harness_filter, budget_secs=budget_secs, sync_ttl=sync_ttl)
            if sync
            else {"indexed": 0, "pending": 0, "pruned": 0, "total_sources": 0}
        )
        if not fts_query:
            return {"query": query, "hits": [], **stats}
        cutoff_ns = int((time.time() - max(1, days) * 86400) * 1_000_000_000)
        params = {"q": fts_query, "now_ms": time.time() * 1000.0, "cutoff_ns": cutoff_ns, "harness": harness_filter, "limit": limit}
        try:
            rows = conn.execute(_SEARCH_SQL, params).fetchall()
        except sqlite3.OperationalError:
            return {"query": query, "hits": [], **stats}
        bins = _harness_bins({str(row["harness"]) for row in rows})
        isdir_cache: dict[str, bool] = {}
        hits = [_format_hit(row, terms, int(row["matches"]), float(row["score"]), bins, isdir_cache) for row in rows]
        return {"query": query, "hits": hits, **stats}
    finally:
        conn.close()


@_rebuilds
def recent_sessions(
    *,
    limit: int = DEFAULT_LIMIT,
    days: int = DEFAULT_DAYS,
    harness_filter: str | None = None,
    budget_secs: float | None = DEFAULT_SEARCH_BUDGET,
    sync: bool = True,
    sync_ttl: float = 0.0,
    db_path: Path | None = None,
) -> dict[str, Any]:
    limit = max(1, min(limit, MAX_LIMIT))
    conn = open_db(db_path)
    try:
        stats = (
            _safe_sync(conn, days=days, harness_filter=harness_filter, budget_secs=budget_secs, sync_ttl=sync_ttl)
            if sync
            else {"indexed": 0, "pending": 0, "pruned": 0, "total_sources": 0}
        )
        cutoff_ns = int((time.time() - max(1, days) * 86400) * 1_000_000_000)
        sql = (
            "SELECT s.id, s.harness, s.session_id, s.cwd, s.title, s.login_home, s.mtime_ns, s.last_ts_ms,"
            " e.text AS text, e.role AS role, e.ts_ms AS ts_ms"
            " FROM sources s"
            " LEFT JOIN entries e ON e.id = ("
            "   SELECT e2.id FROM entries e2"
            "   WHERE e2.source_id = s.id AND e2.role IN ('user', 'assistant')"
            "   ORDER BY e2.seq DESC LIMIT 1"
            " )"
            " WHERE s.mtime_ns >= ?"
            " AND (s.title != '' OR e.id IS NOT NULL)"
        )
        params: list[Any] = [cutoff_ns]
        if harness_filter:
            sql += " AND s.harness = ?"
            params.append(harness_filter)
        sql += " ORDER BY s.mtime_ns DESC LIMIT ?"
        params.append(min(MAX_LIMIT * 2, limit * 2))
        rows = conn.execute(sql, params).fetchall()
        deduped: list[sqlite3.Row] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            sid = str(row["session_id"] or "")
            key = (str(row["harness"]), sid if sid else f"src:{row['id']}")
            if key in seen:
                continue
            seen.add(key)
            deduped.append(row)
            if len(deduped) >= limit:
                break
        bins = _harness_bins({str(row["harness"]) for row in deduped})
        isdir_cache: dict[str, bool] = {}
        hits = [_format_hit(row, [], 0, 0.0, bins, isdir_cache) for row in deduped]
        return {"query": "", "hits": hits, **stats}
    finally:
        conn.close()


def index_status(db_path: Path | None = None) -> dict[str, Any]:
    target = db_path or index_path()
    if not target.is_file():
        return {"exists": False, "sources": 0, "entries": 0, "by_harness": {}}
    conn = open_db(target)
    try:
        sources = int(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        entries = int(conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
        by_h = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT harness, COUNT(*) FROM sources GROUP BY harness").fetchall()
        }
        return {"exists": True, "sources": sources, "entries": entries, "by_harness": by_h}
    finally:
        conn.close()


@_rebuilds
def build_index(*, days: int = DEFAULT_DAYS, harness_filter: str | None = None, budget_secs: float | None = None,
                db_path: Path | None = None) -> dict[str, Any]:
    conn = open_db(db_path)
    try:
        return sync_index(conn, days=days, harness_filter=harness_filter, budget_secs=budget_secs)
    finally:
        conn.close()


# ---------- CLI ----------


_FLAG_SPECS: dict[str, dict[str, tuple[str, Callable[[str], Any] | None, Any]]] = {
    "search": {
        "--stdin": ("stdin", None, False),
        "--limit": ("limit", int, DEFAULT_LIMIT),
        "--days": ("days", int, DEFAULT_DAYS),
        "--harness": ("harness", str, None),
        "--budget": ("budget", float, DEFAULT_SEARCH_BUDGET),
        "--sync-ttl": ("sync_ttl", float, 0.0),
        "--no-sync": ("no_sync", None, False),
    },
    "recent": {
        "--limit": ("limit", int, DEFAULT_LIMIT),
        "--days": ("days", int, DEFAULT_DAYS),
        "--harness": ("harness", str, None),
        "--budget": ("budget", float, DEFAULT_SEARCH_BUDGET),
        "--sync-ttl": ("sync_ttl", float, 0.0),
        "--no-sync": ("no_sync", None, False),
    },
    "index": {
        "--days": ("days", int, DEFAULT_DAYS),
        "--harness": ("harness", str, None),
        "--budget": ("budget", float, 30.0),
    },
    "status": {},
}


class _Args:
    __slots__ = ("cmd", "query", "stdin", "limit", "days", "harness", "budget", "sync_ttl", "no_sync")

    def __init__(self, cmd: str) -> None:
        self.cmd = cmd
        self.query: list[str] = []
        self.stdin = False
        self.limit = DEFAULT_LIMIT
        self.days = DEFAULT_DAYS
        self.harness: str | None = None
        self.budget = DEFAULT_SEARCH_BUDGET
        self.sync_ttl = 0.0
        self.no_sync = False
        for attr, _conv, default in _FLAG_SPECS[cmd].values():
            setattr(self, attr, default)


def _parse_args_argparse(argv: list[str]) -> Any:
    import argparse

    p = argparse.ArgumentParser(prog="transcript_search.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd_name, specs in _FLAG_SPECS.items():
        p_cmd = sub.add_parser(cmd_name)
        if cmd_name == "search":
            p_cmd.add_argument("query", nargs="*")
        for flag, (_attr, conv, default) in specs.items():
            if conv is None:
                p_cmd.add_argument(flag, action="store_true")
            elif conv is str:
                p_cmd.add_argument(flag, default=default)
            else:
                p_cmd.add_argument(flag, type=conv, default=default)
    return p.parse_args(argv)


def _consume_flag(
    argv: list[str],
    i: int,
    specs: dict[str, tuple[str, Callable[[str], Any] | None, Any]],
    out: _Args,
) -> int | None:
    flag, eq, val = argv[i].partition("=")
    spec = specs.get(flag)
    if spec is None:
        return None
    attr, conv, _default = spec
    if conv is None:
        if eq:
            return None
        setattr(out, attr, True)
        return i + 1
    if not eq:
        if i + 1 >= len(argv) or argv[i + 1].startswith("-"):
            return None
        val = argv[i + 1]
        nxt = i + 2
    else:
        nxt = i + 1
    try:
        setattr(out, attr, conv(val))
    except ValueError:
        return None
    return nxt


def _parse_args(argv: list[str]) -> Any:
    """Fast CLI parser avoiding `argparse` import (~4ms) on the hot Cmd+K path; falls back for --help/errors."""
    if not argv or argv[0] not in _FLAG_SPECS:
        return _parse_args_argparse(argv)
    cmd = argv[0]
    specs = _FLAG_SPECS[cmd]
    out = _Args(cmd)
    flag_after_pos = False
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            if cmd != "search" or flag_after_pos:
                return _parse_args_argparse(argv)
            out.query.extend(argv[i + 1:])
            break
        if tok.startswith("-"):
            nxt = _consume_flag(argv, i, specs, out)
            if nxt is None:
                return _parse_args_argparse(argv)
            if out.query:
                flag_after_pos = True
            i = nxt
        elif cmd == "search" and not flag_after_pos:
            out.query.append(tok)
            i += 1
        else:
            return _parse_args_argparse(argv)
    return out


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    h_filter = getattr(args, "harness", None)
    if h_filter and h_filter not in KNOWN_HARNESSES:
        print(json.dumps({"error": f"unknown harness {h_filter!r}", "hits": []}))
        return

    with diag.span("transcript_search", op=args.cmd, harness=h_filter) as sp:
        if args.cmd == "search":
            q = sys.stdin.read(4096).strip() if args.stdin else " ".join(args.query).strip()
            res = search(
                q, limit=args.limit, days=args.days, harness_filter=h_filter,
                budget_secs=None if args.budget <= 0 else args.budget,
                sync=not args.no_sync, sync_ttl=max(0.0, args.sync_ttl),
            )
            sp["hits"] = len(res["hits"])
            sp["indexed"] = res["indexed"]
            sp["pending"] = res["pending"]
        elif args.cmd == "recent":
            res = recent_sessions(
                limit=args.limit, days=args.days, harness_filter=h_filter,
                budget_secs=None if args.budget <= 0 else args.budget,
                sync=not args.no_sync, sync_ttl=max(0.0, args.sync_ttl),
            )
            sp["hits"] = len(res["hits"])
            sp["indexed"] = res["indexed"]
            sp["pending"] = res["pending"]
        elif args.cmd == "index":
            res = build_index(days=args.days, harness_filter=h_filter, budget_secs=None if args.budget <= 0 else args.budget)
            sp["indexed"] = res["indexed"]
            sp["pending"] = res["pending"]
        else:
            res = index_status()
        print(json.dumps(res, separators=(",", ":")), flush=True)
