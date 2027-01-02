#!/usr/bin/env python3
"""Chief's internal TODO: what the user hands Chief and what Chief promises.

Stored privately in $GREENLIGHT_HOME/tasks.json (0600, like decisions.jsonl: never in
diag, bug reports, or commits). Each task is:

    {id, ts, ts_ns (when not a whole second), source: chat|voice|reply|promise, text,
     status: open|waiting|blocked|done|dropped,
     links: {workspaces, mr, issue, chat},
     done_when, next_check, due, evidence, history: [{ts, note} (a reopen's also ts_ns)],
     watch: {sig, moved_at, since_ns, stalled_at, due_pinged, gone_at, judged_at, paths, project, project_forge, issue_project, issue_forge, mr, mr_forge, mr_host, asked}}   # check()'s own bookkeeping

`done_when` is machine-checkable where possible:
    mr_merged | ci_green | step_reached:<step> | workspace_removed |
    issue_closed | answer_given | time:<iso> | manual

CLI:
    tasks.py add <text> [--done-when COND] [--source S] [--status S] [--ws NAME ...]
             [--mr REF] [--issue REF] [--chat ID] [--links CSV] [--project P ...]
             [--global] [--due ISO] [--next-check TS|ISO] [--note NOTE] [--json]
    tasks.py list [--status S] [--all] [--all-projects] [--source S] [--ws NAME] [--json]
    tasks.py show <id> [--json]
    tasks.py close <id> [--evidence TEXT] [--note TEXT] [--json]
    tasks.py reopen <id> [--status S] [--note TEXT] [--next-check TS|ISO] [--json]
    tasks.py drop <id> [--reason TEXT] [--json]
    tasks.py note <id> <text> [--status S] [--next-check TS|ISO] [--json]

orchestrate.tick calls check(rows) after its plan: it closes tasks whose done_when holds (with evidence), notes
movement, and raises one `task-stalled` ping per stall (or one ask when a task's workspaces are gone); a `time:` task
pings its reminder (`task-due`) at its time.

Stdlib only, and never imports greenlight.py.
"""
import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import secrets
import sys
import time
import urllib.parse
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import window_scope  # noqa: E402

from _gl import paths as _paths
from gl_core.forge import LIVE_PIPELINE, TERMINAL_PIPELINE


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
SOURCES = ("chat", "voice", "reply", "promise")
STATUSES = ("open", "waiting", "blocked", "done", "dropped")
ACTIVE_STATUSES = ("open", "waiting", "blocked")
SIMPLE_DONE_WHEN = frozenset({
    "mr_merged", "ci_green", "ci_done", "agent_stopped", "workspace_removed", "issue_closed", "answer_given", "manual",
})
TELL_NOTE_MAX = 500
DIAG_OPS = frozenset({"add", "close", "reopen", "drop", "stall", "gone"})
INITIAL_CLOSED_SECS = 24 * 3600   # fresh chat session mentions tasks closed within the last day
TASKS_CONTEXT_CHARS = 1600        # ~400-token cap on chat.context_note's TASKS block

STEP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
ISO_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\Z", re.I)
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_MARKER_RE = re.compile(r"\[task:((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]", re.I)
_ANY_MARKER_RE = re.compile(r"\[[a-z]+:(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]", re.I)
_MD_LINK_RE = re.compile(r"^\[([^\]]*)\]\(([^)]+)\)\Z")
_GH_PR_RE = re.compile(r"^https?://(?:www\.)?github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)(?:[/?#].*)?\Z", re.I)
_GH_ISSUE_RE = re.compile(r"^https?://(?:www\.)?github\.com/([^/\s]+/[^/\s]+)/issues/(\d+)(?:[/?#].*)?\Z", re.I)
_GL_MR_RE = re.compile(r"^https?://(?:www\.)?gitlab\.com/(.+?)/-/merge_requests/(\d+)(?:[/?#].*)?\Z", re.I)
_GL_ISSUE_RE = re.compile(r"^https?://(?:www\.)?gitlab\.com/(.+?)/-/issues/(\d+)(?:[/?#].*)?\Z", re.I)
_MR_REF_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)?!\d+\Z")
_HASH_REF_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)?#\d+\Z")
_FIELD_ALIASES = {
    "done when": "done_when",
    "done_when": "done_when",
    "links": "links",
    "link": "links",
    "source": "source",
    "status": "status",
    "due": "due",
    "tell": "tell",
}
_EMPTY_LINK_TOKENS = frozenset({"", "none", "n/a", "-"})


def file() -> Path:
    return _state() / "tasks.json"


def parse_iso(value: str) -> tuple[str, int]:
    """Validate an ISO-8601 date or datetime string and return (trimmed, epoch_secs)."""
    if not isinstance(value, str):
        raise ValueError("ISO timestamp must be a string")
    raw = value.strip()
    if not raw or not ISO_PREFIX_RE.fullmatch(raw):
        raise ValueError(f"invalid ISO-8601 timestamp: {value!r}")
    norm = raw[:-1] + "+00:00" if raw[-1] in ("Z", "z") else raw
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return raw, int(dt.timestamp())


def _date_at(value: str, clock: str) -> tuple[str, int]:
    """parse_iso, with a bare date taken as `clock` that day on this machine: midnight is a whole day early."""
    raw, at = parse_iso(value)
    return raw, parse_iso(f"{raw}T{clock}")[1] if len(raw) == 10 else at


def due_time(value: str) -> int:
    """Epoch seconds from which a due date is overdue: a bare date lasts to the end of that day."""
    return _date_at(value, "23:59:59")[1]


def parse_when(value: str | int | float | None) -> int | None:
    """Parse an epoch timestamp or ISO-8601 string into epoch seconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("timestamp cannot be a bool")
    if isinstance(value, int | float):
        return int(value)
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+", raw):
        return int(raw)
    return parse_iso(raw)[1]


def validate_done_when(value: str | None) -> str:
    """Validate and normalize a machine-checkable done_when condition."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("done_when must be non-empty")
    raw = value.strip()
    low = raw.lower()
    if low in SIMPLE_DONE_WHEN:
        return low
    if low.startswith("step_reached:"):
        step = raw.split(":", 1)[1].strip()
        if not STEP_RE.fullmatch(step):
            raise ValueError(f"invalid step_reached condition: {value!r}")
        return f"step_reached:{step}"
    if low.startswith("time:"):
        iso, _ = parse_iso(raw.split(":", 1)[1].strip())
        return f"time:{iso}"
    raise ValueError(
        f"invalid done_when {value!r}; expected one of: "
        "mr_merged, ci_green, ci_done, agent_stopped, step_reached:<step>, workspace_removed, issue_closed, answer_given, time:<iso>, manual"
    )


def done_when_time(done_when: str) -> tuple[str, int] | None:
    """Return (iso, epoch) when done_when is time:<iso>, else None. A bare date reminds at 9 in the morning."""
    if isinstance(done_when, str) and done_when.lower().startswith("time:"):
        return _date_at(done_when.split(":", 1)[1].strip(), "09:00")
    return None


def _board_mr_refs(board_rows: list[dict[str, Any]] | None = None) -> set[str]:
    """MR/PR refs currently known from last.json (used only to disambiguate bare #N refs)."""
    rows = board_rows
    if rows is None:
        f = _state() / "last.json"
        try:
            loaded = json.loads(f.read_text()) if f.exists() else {}
            rows = loaded.get("rows", []) if isinstance(loaded, dict) else []
        except (OSError, ValueError):
            rows = []
    refs: set[str] = set()
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        mr = row.get("mr")
        ref = mr.get("ref") if isinstance(mr, dict) else None
        if isinstance(ref, str) and ref:
            refs.add(ref)
            proj = row.get("project")
            if isinstance(proj, str) and proj:
                refs.add(f"{proj}{ref}")
    return refs


def _clean(value: str | None) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _split_csv_links(raw: str) -> list[str]:
    """Split comma-separated links while preserving commas inside [...] or (...)."""
    parts: list[str] = []
    cur: list[str] = []
    bracket = 0
    paren = 0
    for ch in raw:
        if ch == "[":
            bracket += 1
        elif ch == "]" and bracket > 0:
            bracket -= 1
        elif ch == "(":
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
        elif ch == "," and bracket == 0 and paren == 0:
            tok = "".join(cur).strip()
            if tok:
                parts.append(tok)
            cur = []
            continue
        cur.append(ch)
    tok = "".join(cur).strip()
    if tok:
        parts.append(tok)
    return parts


def _classify_link_token(
    tok: str,
    done_when: str,
    mr_refs_cache: list[set[str] | None],
    board_rows: list[dict[str, Any]] | None,
) -> tuple[str, str] | None:
    """Classify one link token into ('mr'|'issue'|'chat'|'ws', normalized_value), or None."""
    t = tok.strip().strip("`")
    if t.lower() in _EMPTY_LINK_TOKENS:
        return None
    md = _MD_LINK_RE.fullmatch(t)
    if md:
        t = md.group(2).strip()
    low = t.lower()
    for pfx, kind in (("mr:", "mr"), ("pr:", "mr"), ("issue:", "issue"), ("chat:", "chat"), ("ws:", "ws"), ("workspace:", "ws")):
        if low.startswith(pfx):
            val = t[len(pfx):].strip()
            return (kind, val) if val and val.lower() not in _EMPTY_LINK_TOKENS else None
    for rx, kind, sep in ((_GH_PR_RE, "mr", "#"), (_GH_ISSUE_RE, "issue", "#"),
                          (_GL_MR_RE, "mr", "!"), (_GL_ISSUE_RE, "issue", "#")):
        if m := rx.fullmatch(t):
            return kind, f"{m.group(1)}{sep}{m.group(2)}"
    if _MR_REF_RE.fullmatch(t):
        return "mr", t
    if _HASH_REF_RE.fullmatch(t):
        if done_when == "issue_closed":
            return "issue", t
        if done_when in ("mr_merged", "ci_green", "ci_done"):
            return "mr", t
        refs = mr_refs_cache[0]
        if refs is None:
            refs = _board_mr_refs(board_rows)
            mr_refs_cache[0] = refs
        return ("mr", t) if t in refs else ("issue", t)
    return "ws", t


def _url_issue_forge(raw: str | Iterable[str] | dict[str, Any] | None, issue: str | None) -> dict[str, str] | None:
    """The forge of the issue URL parse_links read the task's 'project#N' issue from ('#' alone doesn't tell GitHub's
    issues from GitLab's), as the watch's issue_forge; None when the issue didn't come from such a URL."""
    if not issue or raw is None or isinstance(raw, dict):
        return None
    for tok in _split_csv_links(raw) if isinstance(raw, str) else [str(p) for p in raw]:
        t = tok.strip().strip("`")
        if md := _MD_LINK_RE.fullmatch(t):
            t = md.group(2).strip()
        for rx, forge in ((_GH_ISSUE_RE, "github"), (_GL_ISSUE_RE, "gitlab")):
            if (m := rx.fullmatch(t)) and f"{m.group(1)}#{m.group(2)}" == issue:
                return {"project": m.group(1).lower(), "forge": forge}
    return None


def _merge_link_dict(out: dict[str, Any], raw: dict[str, Any]) -> None:
    out["workspaces"].extend(w.strip() for w in (raw.get("workspaces") or ()) if isinstance(w, str) and w.strip())
    for key in ("mr", "issue", "chat"):
        if v := _clean(raw.get(key)):
            out[key] = v


def _apply_link_tokens(
    out: dict[str, Any],
    tokens: list[str],
    done_when: str,
    board_rows: list[dict[str, Any]] | None,
) -> None:
    mr_refs_cache: list[set[str] | None] = [None]
    for tok in tokens:
        classified = _classify_link_token(tok, done_when, mr_refs_cache, board_rows)
        if not classified:
            continue
        kind, val = classified
        if kind == "ws":
            out["workspaces"].append(val)
        elif out[kind] is None:
            out[kind] = val


def parse_links(
    raw_links: str | Iterable[str] | dict[str, Any] | None = None,
    *,
    done_when: str = "manual",
    workspaces: Iterable[str] = (),
    mr: str | None = None,
    issue: str | None = None,
    chat: str | None = None,
    board_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Normalize links into {workspaces: [...], mr: str|None, issue: str|None, chat: str|None}."""
    out: dict[str, Any] = {"workspaces": [], "mr": None, "issue": None, "chat": None}
    if isinstance(raw_links, dict):
        _merge_link_dict(out, raw_links)
    elif isinstance(raw_links, str):
        _apply_link_tokens(out, _split_csv_links(raw_links), done_when, board_rows)
    elif raw_links is not None:
        _apply_link_tokens(out, [str(p).strip() for p in raw_links if str(p).strip()], done_when, board_rows)

    out["workspaces"].extend(w.strip() for w in workspaces if isinstance(w, str) and w.strip())
    for key, val in (("mr", mr), ("issue", issue), ("chat", chat)):
        if cleaned := _clean(val):
            out[key] = cleaned
    out["workspaces"] = list(dict.fromkeys(out["workspaces"]))
    return out


def _parse_marker_body(body: str, board_rows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Parse the inside of one [task: ...] marker. Returns None when malformed."""
    parts = [p.strip() for p in body.split("|")]
    title = parts[0]
    if not title:
        return None
    fields: dict[str, str] = {}
    for seg in parts[1:]:
        if ":" not in seg:
            return None
        raw_k, raw_v = seg.split(":", 1)
        key = _FIELD_ALIASES.get(raw_k.strip().lower())
        if not key or key in fields:
            return None
        fields[key] = raw_v.strip()

    try:
        done_when = validate_done_when(fields["done_when"]) if "done_when" in fields else "manual"
    except ValueError:
        return None
    source: str | None = None
    if "source" in fields:
        s = fields["source"].lower()
        if s not in SOURCES:
            return None
        source = s
    status = "open"
    if "status" in fields:
        st = fields["status"].lower()
        if st not in ACTIVE_STATUSES:
            return None
        status = st
    due: str | None = None
    if "due" in fields:
        try:
            due, _ = parse_iso(fields["due"])
        except ValueError:
            return None
    links = parse_links(fields.get("links"), done_when=done_when, board_rows=board_rows)
    spec = {"text": title, "done_when": done_when, "links": links, "source": source, "status": status, "due": due}
    if "tell" in fields:
        spec["tell"] = "" if fields["tell"].lower() in ("", "yes", "true") else fields["tell"]
    if held := _url_issue_forge(fields.get("links"), links.get("issue")):
        spec["issue_forge"] = held  # the URL's forge, for capture_reply's task
    return spec


def parse_markers(reply: str | None, *, board_rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Extract valid hidden [task: ...] marker lines from Chief's reply, ignoring code fences and malformed markers."""
    if not isinstance(reply, str) or not reply:
        return []
    out: list[dict[str, Any]] = []
    fence_char = ""
    fence_len = 0
    for line in reply.splitlines():
        fm = _FENCE_RE.match(line)
        if fm:
            tok = fm.group(1)
            if not fence_char:
                fence_char, fence_len = tok[0], len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len and not line[fm.end():].strip():
                fence_char, fence_len = "", 0
            continue
        if fence_char:
            continue
        stripped = line.strip()
        if not stripped or "[task:" not in stripped.lower():
            continue
        # Only marker lines (one or more [tag: ...] markers with no surrounding prose or backticks).
        if _ANY_MARKER_RE.sub("", stripped).strip():
            continue
        for m in _MARKER_RE.finditer(stripped):
            parsed = _parse_marker_body(m.group(1), board_rows=board_rows)
            if parsed is not None:
                out.append(parsed)
    return out


def _is_task(item: Any) -> bool:
    return isinstance(item, dict) and isinstance(item.get("id"), str)


def _usable_links(links: Any) -> dict[str, Any]:
    if not isinstance(links, dict):  # names listed without the {workspaces: ...} around them
        links = {"workspaces": links} if isinstance(links, list) else {}
    out = {k: v for k, v in links.items() if k not in ("mr", "issue", "chat") or not isinstance(v, dict | list)}
    if "workspaces" in out:
        names = out["workspaces"]
        names = [names] if isinstance(names, str) else names if isinstance(names, list) else []
        out["workspaces"] = [w for w in names if isinstance(w, str)]
    return out


def _usable(items: list[Any]) -> list[dict[str, Any]]:
    """The ledger's tasks, each with every field its readers count on (a hand-written one can lack some)."""
    out = []
    for t in filter(_is_task, items):
        defaults: dict[str, Any] = {"text": "", "source": "chat", "status": "open", "done_when": "manual", "history": []}
        out.append({**t, **{k: v for k, v in defaults.items() if not isinstance(t.get(k), type(v))},
                    "links": _usable_links(t.get("links"))})
        out[-1]["history"] = [h for h in out[-1]["history"] if isinstance(h, dict)]
        if "projects" in t:  # one name on its own counts; a number or an object names none
            out[-1]["projects"] = _norm_projects(t["projects"] if isinstance(t["projects"], str | list) else None)
    return out


def _as_written(rec: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    """`rec` for the file: a field nobody changed keeps the value it had there, and an odd value that a change
    replaces (see _usable) is kept under `unreadable`."""
    shown = _usable([raw])[0]
    out, odd = dict(rec), {}
    for k, v in raw.items():
        if k in rec and rec[k] == shown[k]:
            out[k] = v
        elif shown[k] != v and v is not None:
            odd[k] = v
    if odd:
        was = rec.get("unreadable")
        out["unreadable"] = [*(was if isinstance(was, list) else [] if was is None else [was]), odd]
    return out


def _norm_rev(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _ledger(recs: list[dict[str, Any]]) -> dict[str, Any]:
    """tasks.json with `recs` in it, and whatever else it holds (other keys, entries that aren't tasks) as it was.
    Raises when the file can't be read again: the caller holds the lock, and a write would lose those."""
    try:
        raw = json.loads(file().read_text())
    except FileNotFoundError:
        raw = {}
    items = raw.get("tasks") or []
    was: dict[str, list[dict[str, Any]]] = {}
    for t in filter(_is_task, items):
        was.setdefault(t["id"], []).append(t)
    tasks = [_as_written(r, was[r["id"]].pop(0)) if was.get(r["id"]) else r for r in recs]
    prev_rev = _norm_rev(raw.get("asked_rev"))
    asked_changed = asked_to_be_told(recs) != asked_to_be_told(_usable(items))
    asked_rev = prev_rev + 1 if asked_changed else prev_rev
    return {**raw, "asked_rev": asked_rev, "tasks": [*tasks, *(t for t in items if not _is_task(t))]}


_TASKS_CACHE: tuple[str, tuple[int, int, int, int], str, list[dict[str, Any]], int] | None = None


def _load_strict_with_rev(*, copy_data: bool = True) -> tuple[list[dict[str, Any]], int]:
    """Read tasks.json and its monotonic asked_rev for writing or snapshots; raises on unreadable or malformed files."""
    global _TASKS_CACHE
    f = file()
    try:
        st = f.stat()
    except FileNotFoundError:
        _TASKS_CACHE = None
        return [], 0
    key = (st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns)
    if _TASKS_CACHE is not None and _TASKS_CACHE[0] == str(f) and _TASKS_CACHE[1] == key:
        if not copy_data:
            return _TASKS_CACHE[3], _TASKS_CACHE[4]
        return _usable(json.loads(_TASKS_CACHE[2])["tasks"]), _TASKS_CACHE[4]
    try:
        text = f.read_text()
        raw = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{f} is damaged ({exc}): repair it, or move it away to start a new list") from exc
    items = raw.get("tasks") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"corrupt task ledger: {f.name} must contain a JSON object with a 'tasks' list")
    rev = _norm_rev(raw.get("asked_rev"))
    recs = _usable(items)
    _TASKS_CACHE = (str(f), key, text, recs, rev)
    if copy_data:
        return _usable(json.loads(text)["tasks"]), rev
    return recs, rev


def _load_strict(*, copy_data: bool = True) -> list[dict[str, Any]]:
    """Read tasks.json for writing; raises on unreadable or malformed existing files so writes never wipe data."""
    return _load_strict_with_rev(copy_data=copy_data)[0]


def load_strict() -> list[dict[str, Any]]:
    """Read tasks.json strictly; raises on unreadable or malformed files so callers don't mistake corruption for empty."""
    return _load_strict()


def load(*, copy_data: bool = True) -> list[dict[str, Any]]:
    """Load all tasks from $GREENLIGHT_HOME/tasks.json, oldest first (tolerant of missing or corrupt files)."""
    try:
        return _load_strict(copy_data=copy_data)
    except (OSError, ValueError):
        return []


def _write_unlocked(recs: list[dict[str, Any]]) -> None:
    global _TASKS_CACHE
    _TASKS_CACHE = None
    f = file()
    data = _ledger(recs)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=1)
            fh.write("\n")
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)  # guard against a restrictive umask
        os.replace(tmp, f)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


@contextlib.contextmanager
def _book() -> Iterator[list[dict[str, Any]]]:
    st = _state()
    st.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(st, 0o700)
    with open(st / "tasks.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        recs = _load_strict()
        before = json.dumps(recs, sort_keys=True)
        yield recs
        if json.dumps(recs, sort_keys=True) != before:
            _write_unlocked(recs)


def _emit_diag(op: str, source: str, status: str) -> None:
    """Emit a token-only task lifecycle event (counts only; never task text, links, or notes)."""
    if op in DIAG_OPS and source in SOURCES and status in STATUSES:
        diag.event("task", op=op, source=source, status=status)


def _new_id(existing: Iterable[dict[str, Any]]) -> str:
    seen = {t.get("id") for t in existing}
    while True:
        tid = f"t-{secrets.token_hex(4)}"
        if tid not in seen:
            return tid


def _find_index(recs: list[dict[str, Any]], task_id: str) -> int:
    key = (task_id or "").strip()
    if not key:
        raise KeyError("task id is required")
    for i, r in enumerate(recs):
        if r.get("id") == key:
            return i
    if len(key.removeprefix("t-")) < 4:
        raise KeyError(f"task not found: {key!r} (use full id or at least 4 hex chars after 't-')")
    matches = [i for i, r in enumerate(recs) if str(r.get("id", "")).startswith(key)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"ambiguous task id prefix {key!r}")
    raise KeyError(f"task not found: {key!r}")


def _task_dedupe_key(task: dict[str, Any]) -> tuple[Any, ...]:
    links = task.get("links") or {}
    return (
        str(task.get("text") or "").strip().casefold(),
        str(task.get("done_when") or ""),
        tuple(sorted(links.get("workspaces") or ())),
        links.get("mr"),
        links.get("issue"),
        task.get("due"),
    )


def _watch_mr_differs(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """True when both tasks pin an MR identity on watch and disagree on PR, forge, or host."""
    ew, cw = existing.get("watch") or {}, candidate.get("watch") or {}
    emr, cmr = ew.get("mr"), cw.get("mr")
    if not (isinstance(emr, str) and emr and isinstance(cmr, str) and cmr):
        return False
    if emr.lower() != cmr.lower():
        return True
    if ew.get("mr_forge") and cw.get("mr_forge") and str(ew["mr_forge"]).strip().lower() != str(cw["mr_forge"]).strip().lower():
        return True
    return bool(ew.get("mr_host") and cw.get("mr_host") and ew["mr_host"] != cw["mr_host"])


def _task_same_active(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """True when candidate duplicates an active task: identical base fields, plus compatible project scope
    (disjoint explicit projects on bare refs or shared workspace names stay distinct; legacy/unscoped links dedupe).
    Tell watches and ordinary tasks never merge into each other."""
    if _tell_kind(existing) != _tell_kind(candidate):
        return False
    ek, ck = _task_dedupe_key(existing), _task_dedupe_key(candidate)
    if _tell_kind(existing) and _tell_kind(candidate) and existing.get("done_when") != "manual":
        if ek[1:] != ck[1:]:
            return False
    elif ek != ck:
        return False
    links = candidate.get("links") or {}
    if (existing.get("done_when") in ("mr_merged", "ci_done", "ci_green")
            and len(links.get("workspaces") or ()) <= 1 and _watch_mr_differs(existing, candidate)):
        return False
    has_links = bool((links.get("workspaces") or ()) or links.get("mr") or links.get("issue"))
    epaths = (existing.get("watch") or {}).get("paths") or {}
    cpaths = (candidate.get("watch") or {}).get("paths") or {}
    if epaths and cpaths and any(k in cpaths and epaths[k] != cpaths[k] for k in epaths):
        return False
    ep = {p.lower() for p in task_projects(existing)}
    cp = {p.lower() for p in task_projects(candidate)}
    if not has_links:
        return ep == cp
    return not ep or not cp or bool(ep & cp)


def _norm_projects(projects: Iterable[str] | str | None) -> list[str]:
    """Normalize optional project/repo names into a case-insensitively deduplicated list."""
    if projects is None:
        return []
    raw = [projects] if isinstance(projects, str) else list(projects)
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        p = item.strip()
        if p and p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return out


def _norm_path(path: str) -> str:
    s = path.strip()
    if not s:
        return ""
    return s.rstrip("/") or "/"


def _ref_project(ref: str | None) -> str | None:
    """Extract a forge project path from a qualified MR/issue ref or URL; None for bare #N/!N or invalid values."""
    if not isinstance(ref, str) or not ref.strip():
        return None
    s = ref.strip()
    if "://" in s:
        try:
            path = urllib.parse.urlsplit(s).path
        except ValueError:
            return None
        if m := re.fullmatch(r"/(.+)/(merge_requests|pulls?|issues)/\d+(?:\.[A-Za-z]+)?(?:/.*)?", path):
            proj = m.group(1).removesuffix("/-") if m.group(2) in ("merge_requests", "issues") else m.group(1)
            proj = proj.strip("/")
            return None if not proj or proj == "-" else proj
        return None
    if m := re.fullmatch(r"(.+?)[#!]\d+", s):
        return m.group(1).strip() or None
    return None


def task_projects(task: dict[str, Any]) -> list[str]:
    """Deduplicated project/repo identifiers for a task (watch, qualified MR/issue, explicit creation scope)."""
    links = _links(task)
    raw_w = task.get("watch")
    w: dict[str, Any] = raw_w if isinstance(raw_w, dict) else {}
    raw = [w[k].strip() for k in ("project", "issue_project") if isinstance(w.get(k), str) and w[k].strip()]
    if isinstance(w.get("issue_forge"), dict) and isinstance(w["issue_forge"].get("project"), str):
        raw.append(w["issue_forge"]["project"].strip())
    raw.extend(p for ref in (w.get("mr"), links.get("mr"), links.get("issue")) if (p := _ref_project(ref if isinstance(ref, str) else None)))
    if isinstance(task.get("projects"), list):
        raw.extend(p for p in task["projects"] if isinstance(p, str))
    return _norm_projects(raw)


def task_paths(task: dict[str, Any]) -> list[str]:
    """Deduplicated worktree paths remembered for a task (watch.paths and absolute workspace links)."""
    links = _links(task)
    raw_w = task.get("watch")
    w: dict[str, Any] = raw_w if isinstance(raw_w, dict) else {}
    raw: list[str] = []
    w_paths = w.get("paths")
    if isinstance(w_paths, dict):
        raw.extend(v for v in w_paths.values() if isinstance(v, str) and v.strip())
    raw.extend(ws for ws in (links.get("workspaces") or ()) if isinstance(ws, str) and ws.strip().startswith("/"))
    seen: set[str] = set()
    out: list[str] = []
    for p in raw:
        norm = _norm_path(p)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def project_matches(project: str, inside: Iterable[str]) -> bool:
    """True when a task's project/repo matches a window's `inside` projects (window_scope.window_projects)."""
    p = (project or "").strip().lower()
    if not p:
        return False
    ins = [x.strip() for x in inside if isinstance(x, str) and x.strip()]
    if "/" in p:
        return window_scope.project_in(p, ins)
    return any(x.lower().rsplit("/", 1)[-1] == p for x in ins)


def _scan_rows() -> list[dict[str, Any]]:
    """Read local scan rows (last.json) and cached peer rows (peers-cache.json) for window-scope resolution."""
    rows: list[dict[str, Any]] = []
    try:
        loaded = json.loads((_state() / "last.json").read_text())
        if isinstance(loaded, dict) and isinstance(loaded.get("rows"), list):
            rows.extend(r for r in loaded["rows"] if isinstance(r, dict))
    except (OSError, ValueError):
        pass
    try:
        peers_raw = json.loads((_state() / "peers-cache.json").read_text())
        peers_map = peers_raw.get("peers") if isinstance(peers_raw, dict) else None
        if isinstance(peers_map, dict):
            for entry in peers_map.values():
                if isinstance(entry, dict) and isinstance(entry.get("rows"), list):
                    rows.extend(r for r in entry["rows"] if isinstance(r, dict))
    except (OSError, ValueError):
        pass
    return rows


def _matching_rows(ws: str, rows: list[dict[str, Any]], seen: Any = None) -> list[dict[str, Any]]:
    """All scan rows matching a workspace link (exact pinned folder first, else id/path, name, branch, folder basename)."""
    if isinstance(seen, str) and seen.strip():
        norm = _norm_path(seen)
        return [r for r in rows if norm in (_norm_path(str(r.get("id") or "")), _norm_path(str(r.get("path") or "")))]
    key = _norm_path(ws) if ws.startswith("/") else ws
    for keys in (("id", "path"), ("name",), ("branch",)):
        hits = [r for r in rows if any(_norm_path(str(r.get(k) or "")) == key for k in keys)]
        if hits:
            return hits
    if "/" in ws:
        return []
    base = os.path.basename(ws.rstrip("/"))
    return [r for r in rows if os.path.basename(str(r.get("path") or "").rstrip("/")) == base]


def task_in_scope(task: dict[str, Any], scope: dict[str, Any] | None, rows: list[dict[str, Any]] | None = None) -> bool:
    """True when task belongs to a GREENLIGHT_ONLY window scope (truly project-less tasks show everywhere)."""
    if scope is None:
        return True
    scan = _scan_rows() if rows is None else rows
    inside, _ = window_scope.window_projects(scan, scope)
    scope_paths = {_norm_path(str(p)) for p in (scope.get("paths") or ()) if isinstance(p, str) and p.strip()}
    has_signal = False
    for p in task_paths(task):
        has_signal = True
        if p in scope_paths:
            return True
        if any(_norm_path(str(r.get("path") or "")) == p and window_scope.in_window(r, scope) for r in scan):
            return True
    raw_w = task.get("watch")
    raw_paths = raw_w.get("paths") if isinstance(raw_w, dict) else None
    w_paths: dict[str, Any] = raw_paths if isinstance(raw_paths, dict) else {}
    for ws in _links(task).get("workspaces") or ():
        ws_s = str(ws).strip()
        if not ws_s or ws_s.startswith("/"):
            continue
        hits = _matching_rows(ws_s, scan, w_paths.get(ws_s))
        if hits:
            has_signal = True
            if any(window_scope.in_window(r, scope) for r in hits):
                return True
    t_projects = task_projects(task)
    if t_projects:
        has_signal = True
        if any(project_matches(p, inside) for p in t_projects):
            return True
    return not has_signal


def _scope_projects_for_links(
    links: dict[str, Any],
    scope_projects: list[str],
    scan: list[dict[str, Any]] | None = None,
) -> list[str] | None:
    """Creation-scope projects for a task: None when an explicit MR/issue already pins its project; only the matched
    workspace project(s) when a linked workspace resolves in the scan; full scope_projects for unlinked/unscanned tasks."""
    if not scope_projects:
        return None
    if any(_ref_project(ref) for ref in (links.get("mr"), links.get("issue"))):
        return None
    ws_list = [str(w).strip() for w in (links.get("workspaces") or ()) if isinstance(w, str) and w.strip()]
    if ws_list:
        rows = _scan_rows() if scan is None else scan
        ws_projects = _norm_projects(
            str(p) for w in ws_list for r in _matching_rows(w, rows)
            if (p := r.get("project") or window_scope.repo_of(r))
        )
        if ws_projects:
            matched: list[str] = []
            for p in ws_projects:
                if not project_matches(p, scope_projects):
                    continue
                if "/" not in p:
                    qual = [s for s in scope_projects if "/" in s and s.rsplit("/", 1)[-1].lower() == p.lower()]
                    matched.append(qual[0] if len(qual) == 1 else p)
                else:
                    matched.append(p)
            return _norm_projects(matched) or None
    return scope_projects


def _build_task(
    recs: list[dict[str, Any]],
    text: str,
    *,
    source: str,
    status: str,
    done_when: str,
    links: str | Iterable[str] | dict[str, Any] | None,
    workspaces: Iterable[str],
    mr: str | None,
    issue: str | None,
    chat: str | None,
    due: str | None,
    next_check: str | int | float | None,
    note: str | None,
    now: int | float | None,
    issue_forge: dict[str, str] | None = None,
    projects: Iterable[str] | str | None = None,
    tell: str | None = None,
) -> dict[str, Any]:
    clean_text = _clean(text)
    if not clean_text:
        raise ValueError("task text must be non-empty")
    if source not in SOURCES:
        raise ValueError(f"invalid source {source!r}; expected one of {SOURCES}")
    if status not in STATUSES:
        raise ValueError(f"invalid status {status!r}; expected one of {STATUSES}")
    norm_done_when = validate_done_when(done_when)
    clean_due = _clean(due)
    norm_due = parse_iso(clean_due)[0] if clean_due else None
    dw_time = done_when_time(norm_done_when)
    if norm_due is None and dw_time is not None:
        norm_due = dw_time[0]
    ts, ts_ns = _clock(now)
    if next_check is not None:
        norm_next = parse_when(next_check)
    elif status in ACTIVE_STATUSES:
        norm_next = dw_time[1] if dw_time is not None else ts
    else:
        norm_next = None
    if links is not None and not isinstance(links, str | dict):
        links = list(links)  # read twice: parse_links, then _url_issue_forge
    norm_links = parse_links(links, done_when=norm_done_when, workspaces=workspaces, mr=mr, issue=issue, chat=chat)
    init_note = _clean(note) or "created"
    task: dict[str, Any] = {
        "id": _new_id(recs),
        "ts": ts,
        "source": source,
        "text": clean_text,
        "status": status,
        "links": norm_links,
        "done_when": norm_done_when,
        "next_check": norm_next,
        "due": norm_due,
        "evidence": None,
        "history": [{"ts": ts, "note": init_note}],
    }
    if ts_ns % 1_000_000_000:  # orders an answer given within the same second (decisions.jsonl's answered_ns); a
        task["ts_ns"] = ts_ns  # whole-second time has nothing to add, so its order in that second stays unknown
    if held := issue_forge or _url_issue_forge(links, norm_links.get("issue")):
        task["watch"] = {"issue_forge": held}  # forge_evidence asks the URL's forge, never a namesake project's
    if norm_projects := _norm_projects(projects):
        task["projects"] = norm_projects
    if tell is not None:  # you asked to be told once, with this note to yourself ("" for none): never in a diag event or a push
        task["tell"] = {"note": " ".join(tell.split())[:TELL_NOTE_MAX]}
    return task


def add(
    text: str,
    *,
    source: str = "chat",
    status: str = "open",
    done_when: str = "manual",
    links: str | Iterable[str] | dict[str, Any] | None = None,
    workspaces: Iterable[str] = (),
    mr: str | None = None,
    issue: str | None = None,
    chat: str | None = None,
    due: str | None = None,
    next_check: str | int | float | None = None,
    note: str | None = None,
    now: int | float | None = None,
    projects: Iterable[str] | str | None = None,
    tell: str | None = None,
) -> dict[str, Any]:
    """Create and persist a task, emitting one token-only diag event."""
    with _book() as recs:
        task = _build_task(
            recs, text, source=source, status=status, done_when=done_when,
            links=links, workspaces=workspaces, mr=mr, issue=issue, chat=chat,
            due=due, next_check=next_check, note=note, now=now, projects=projects, tell=tell,
        )
        recs.append(task)
    _emit_diag("add", source, status)
    return dict(task)


def capture_reply(
    reply: str | None,
    *,
    default_source: str = "chat",
    chat: str | None = None,
    now: int | float | None = None,
    projects: Iterable[str] | str | None = None,
) -> list[dict[str, Any]]:
    """Parse hidden [task: ...] markers from a Chief reply and persist new active tasks (deduping active duplicates)."""
    specs = parse_markers(reply)
    if not specs:
        return []
    src_fallback = default_source if default_source in SOURCES else "chat"
    scope_projects = _norm_projects(projects)
    scan_cache: list[dict[str, Any]] | None = None
    created: list[dict[str, Any]] = []
    with _book() as recs:
        active_recs = [r for r in recs if r.get("status") in ACTIVE_STATUSES]
        for spec in specs:
            links = dict(spec["links"])
            if chat and not links.get("chat"):
                links["chat"] = chat
            if ((scope_projects and links.get("workspaces"))
                    or (spec["done_when"] in ("agent_stopped", "ci_done") and (links.get("workspaces") or links.get("mr")))
                    or (spec.get("tell") is not None and spec["done_when"] in ("mr_merged", "ci_green")
                        and (links.get("workspaces") or links.get("mr")))) and scan_cache is None:
                scan_cache = _scan_rows()
            use_projects = _scope_projects_for_links(links, scope_projects, scan_cache)
            task = _build_task(
                recs, spec["text"], source=spec["source"] or src_fallback, status=spec["status"],
                done_when=spec["done_when"], links=links, workspaces=(), mr=None, issue=None,
                chat=None, due=spec["due"], next_check=None, note=None, now=now,
                issue_forge=spec.get("issue_forge"), projects=use_projects, tell=spec.get("tell"),
            )
            if scan_cache:
                _seed_capture_watch(task, scan_cache)
            if same := next((r for r in active_recs if _task_same_active(r, task)), None):
                if task.get("tell"):  # asked again, now to be told, or with another note
                    same["tell"] = (dict(same["tell"]) if isinstance(same.get("tell"), dict) else {}) | task["tell"]
                if scan_cache:
                    _seed_capture_watch(same, scan_cache)
                continue
            active_recs.append(task)
            recs.append(task)
            created.append(dict(task))
    for task in created:
        _emit_diag("add", task["source"], task["status"])
    return created


TELL_WHEN = {"agent": "agent_stopped", "ci": "ci_done", "merge": "mr_merged"}  # the page's three choices
_TELL_TEXT = {"agent_stopped": "{} agent stops", "ci_done": "CI finishes on {}", "mr_merged": "{} merges"}


def _infer_forge(forge: Any, ref: str) -> str:
    """Normalize an explicit forge name or infer it from a ref prefix ('!' -> gitlab, '#' -> github)."""
    f = str(forge or "").strip().lower()
    if f:
        return f
    return "gitlab" if ref.startswith("!") else "github" if ref.startswith("#") else ""


def _row_mr_ident(row: dict[str, Any]) -> tuple[str, str, str] | None:
    """Return (project, ref, forge) for a row with a complete MR identity, else None."""
    mr = row.get("mr") or {}
    project = str(row.get("project") or "").strip()
    ref = str(mr.get("ref") or "").strip()
    if not project or not ref:
        return None
    forge = _infer_forge(mr.get("forge") or row.get("forge"), ref)
    return (project, ref, forge) if forge else None


def _ci_live(row: dict[str, Any]) -> bool:
    return not row.get("_stale_forge") and _row_mr_ident(row) is not None and (row.get("mr") or {}).get("pipeline") in LIVE_PIPELINE


def _mr_open_for_tell(row: dict[str, Any]) -> bool:
    mr = row.get("mr") or {}
    return not row.get("_stale_forge") and _row_mr_ident(row) is not None and mr.get("state") in ("opened", "open", "locked")


def _pin_row_mr(row: dict[str, Any], w: dict[str, Any]) -> None:
    """Bind a tell watch to the exact forge, project, host, and PR ref carried by row at creation time."""
    ident = _row_mr_ident(row)
    if ident is None:
        return
    project, ref, forge = ident
    w["mr"] = f"{project}{ref}"
    w["mr_forge"] = forge
    if host := _row_host(row):
        w["mr_host"] = host
    else:
        w.pop("mr_host", None)
    w["mr_pinned"] = True


def _row_forge(row: dict[str, Any]) -> str:
    """The forge of a row's MR (explicit forge first, else inferred from '#' vs '!')."""
    mr = row.get("mr") or {}
    return _infer_forge(mr.get("forge") or row.get("forge"), str(mr.get("ref") or "").strip())


def _row_matches_pinned_mr(row: dict[str, Any], w: dict[str, Any], *, stale: bool = False) -> bool:
    """True when row carries the exact pinned forge/project/host/PR recorded in w."""
    pinned_mr = str(w.get("mr") or "")
    if not pinned_mr:
        return False
    on = w.get("mr_forge")
    if on and _row_forge(row) != str(on).strip().lower():
        return False
    return _mr_matches(row, pinned_mr, None, any_host=True) and _on_seen_host(row, w, unknown=stale)


def _tell_matches_workspace(task: dict[str, Any], path: str, row: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """True when an active tell task targets this exact single workspace (and pinned PR when bound)."""
    links = _links(task)
    ws = list(links.get("workspaces") or ())
    if len(ws) != 1 or links.get("mr") or links.get("issue") or task.get("due") is not None:
        return False
    w = task.get("watch") or {}
    if (w.get("mr_pinned") or task.get("done_when") in ("mr_merged", "ci_done", "ci_green")) and w.get("mr"):
        if not _row_matches_pinned_mr(row, w, stale=True):
            return False
    paths = w.get("paths") or {}
    if paths:
        return paths.get(str(ws[0])) == path
    projs = {p.lower() for p in task_projects(task)}
    row_proj = str(row.get("project") or "").lower()
    if projs and (not row_proj or row_proj not in projs):
        return False
    matched, missing = linked_rows(task, rows)
    return not missing and len(matched) == 1 and matched[0].get("path") == path


def _expected_mr_host(expected_mr: dict[str, Any]) -> str:
    """Extract the expected forge host using the same _host/_canonical_host rules as scan rows."""
    has_url, has_host = "web_url" in expected_mr, "host" in expected_mr
    if not has_url and not has_host:
        raise ValueError("invalid MR target")
    url_host: str | None = None
    if has_url:
        raw_url = expected_mr["web_url"]
        if not isinstance(raw_url, str):
            raise ValueError("invalid MR target")
        try:
            url_host = _host(raw_url)
        except ValueError as exc:
            raise ValueError("invalid MR target") from exc
        if raw_url.strip() and not url_host:
            raise ValueError("invalid MR target")
    raw_host_val: str | None = None
    if has_host:
        raw_host = expected_mr["host"]
        if not isinstance(raw_host, str):
            raise ValueError("invalid MR target")
        raw_host_val = _canonical_host(raw_host.strip().strip("[]"))
    if url_host is not None and raw_host_val is not None and url_host != raw_host_val:
        raise ValueError("invalid MR target")
    return url_host if url_host is not None else (raw_host_val or "")


def _norm_expected_mr(expected_mr: dict[str, Any]) -> tuple[str, str, str, str]:
    """Validate and normalize a caller's displayed MR target: (project, ref, forge, host)."""
    if not isinstance(expected_mr, dict):
        raise ValueError("invalid MR target")
    project, ref, forge = expected_mr.get("project"), expected_mr.get("ref"), expected_mr.get("forge")
    if not isinstance(project, str) or not isinstance(ref, str):
        raise ValueError("invalid MR target")
    if forge is not None and not isinstance(forge, str):
        raise ValueError("invalid MR target")
    project, ref = project.strip(), ref.strip()
    if not project or not ref:
        raise ValueError("invalid MR target")
    host = _expected_mr_host(expected_mr)
    norm_forge = _infer_forge(forge, ref)
    if norm_forge not in ("github", "gitlab"):
        raise ValueError("invalid MR target")
    return project, ref, norm_forge, host


def _validate_tell_mr_target(dw: str, row: dict[str, Any], expected_mr: dict[str, Any] | None) -> None:
    """Reject a CI or merge tell whose displayed MR no longer matches the workspace's current scan row."""
    if dw not in ("ci_done", "mr_merged") or expected_mr is None:
        return
    exp_project, exp_ref, exp_forge, exp_host = _norm_expected_mr(expected_mr)
    ident = _row_mr_ident(row)
    if ident is None:
        raise ValueError(f"Workspace no longer shows {exp_ref} — refresh and try again")
    act_project, act_ref, act_forge = ident
    raw_row_url = (row.get("mr") or {}).get("web_url")
    act_host = _row_host(row)
    if act_ref != exp_ref:
        raise ValueError(f"Workspace now shows {act_ref}, not {exp_ref} — refresh and try again")
    if act_project.lower() != exp_project.lower():
        raise ValueError(f"Workspace now shows {act_project}{act_ref}, not {exp_project}{exp_ref} — refresh and try again")
    bad_row_url = raw_row_url is not None and (not isinstance(raw_row_url, str) or (bool(raw_row_url.strip()) and not act_host))
    if bad_row_url or act_forge.lower() != exp_forge or act_host != exp_host:
        raise ValueError(f"Workspace’s MR changed ({act_project}{act_ref}) — refresh and try again")


def _validate_new_tell(dw: str, row: dict[str, Any]) -> None:
    """Reject a new dashboard tell whose condition already ended or lacks a complete identity."""
    if dw == "agent_stopped" and not _working(row):
        raise ValueError("No agent is working right now")
    if dw == "ci_done" and not _ci_live(row):
        pipe = str((row.get("mr") or {}).get("pipeline") or "")
        if pipe in TERMINAL_PIPELINE and not row.get("_stale_forge"):
            raise ValueError(f"CI already finished ({pipe})")
        raise ValueError("No CI is running right now")
    if dw == "mr_merged" and not _mr_open_for_tell(row):
        mr = row.get("mr") or {}
        if mr.get("state") in ("merged", "closed"):
            raise ValueError(f"MR is already {mr['state']}")
        raise ValueError("No open MR to watch right now")


def ask_to_be_told(
    path: str,
    when: str,
    note: str = "",
    *,
    now: int | float | None = None,
    expected_mr: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """"Tell me when" from a workspace's page: one task per workspace and condition; asking again only changes the note."""
    dw = TELL_WHEN.get(when)
    if dw is None:
        raise ValueError("pick what to be told about: its agent, CI or the merge")
    rows = _scan_rows()
    row = next((r for r in rows if r.get("path") == path), None)
    if row is None:
        raise LookupError("that workspace isn't in the last scan yet")
    _validate_tell_mr_target(dw, row, expected_mr)
    name = str(row.get("name") or os.path.basename(path))
    with _book() as recs:
        task = next(
            (t for t in recs if t.get("status") in ACTIVE_STATUSES and _tell_kind(t) and t.get("done_when") == dw
             and _tell_matches_workspace(t, path, row, rows)),
            None,
        )
        if task:
            task["tell"] = dict(task["tell"]) | {"note": " ".join(note.split())[:TELL_NOTE_MAX]}
            ws = _links(task).get("workspaces") or ()
            w = task.setdefault("watch", {})
            w.setdefault("paths", {})[str(ws[0]) if ws else name] = path
            if dw in ("ci_done", "mr_merged") and not w.get("mr_pinned") and not row.get("_stale_forge"):
                if dw == "ci_done" or _mr_open_for_tell(row):
                    _pin_row_mr(row, w)
            if dw == "agent_stopped" and _working(row):
                w["ran"] = True
            elif dw == "ci_done":
                _seed_ci_watch(task, [row], w)
            return dict(task)
        _validate_new_tell(dw, row)
        text = f"Tell me when {_TELL_TEXT[dw].format(name + ('’s' if dw == 'agent_stopped' else ''))}"
        task = _build_task(recs, text, source="chat", status="open", done_when=dw, links=None, workspaces=[name], mr=None, issue=None,
                           chat=None, due=None, next_check=None, note=None, now=now, tell=note)
        task["watch"] = {"paths": {name: path}, **({"ran": True} if dw == "agent_stopped" else {})}
        if dw in ("ci_done", "mr_merged"):
            _pin_row_mr(row, task["watch"])
        task["watch"], _ = _progress(task, [row], rows, task["ts"])
        recs.append(task)
    _emit_diag("add", "chat", "open")
    return dict(task)


def asked_to_be_told(recs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """What you're still waiting to be told, newest first, for the snapshot (the workspace's page and the menu bar's glance)."""
    out = []
    for t in reversed(load(copy_data=False) if recs is None else recs):
        if t.get("status") not in ACTIVE_STATUSES or not _tell_kind(t):
            continue
        links = _links(t)
        spaces = [str(w) for w in links.get("workspaces") or ()]
        raw_w = t.get("watch")
        w: dict[str, Any] = raw_w if isinstance(raw_w, dict) else {}
        raw_paths = w.get("paths")
        paths: dict[str, Any] = raw_paths if isinstance(raw_paths, dict) else {}
        mr = str(w.get("mr") or links.get("mr") or "")
        mr_host = str(w.get("mr_host") or "")
        out.append({"id": str(t.get("id")), "text": _clip(str(t.get("text")), 200), "note": str(t["tell"].get("note") or ""), "ts": t.get("ts"),
                    "when": next((k for k, v in TELL_WHEN.items() if v == t.get("done_when")), ""), "path": str(paths.get(spaces[0]) or "") if spaces else "",
                    **({"mr": mr} if mr else {}), **({"mr_host": mr_host} if mr and mr_host else {})})
    return out


def asked_state() -> tuple[list[dict[str, Any]], int]:
    """(asked_to_be_told, tasks.json asked_rev) from one consistent read so clients can order RPC replies against snapshots."""
    try:
        recs, rev = _load_strict_with_rev(copy_data=False)
    except (OSError, ValueError):
        return [], 0
    return asked_to_be_told(recs), rev


def quiet(fn_name: str, *args: Any, **kwargs: Any) -> Any:
    """Best-effort call for chat.py so ledger failures never break a Chief reply."""
    try:
        return globals()[fn_name](*args, **kwargs)
    except Exception as exc:
        diag.event("dash_error", comp="tasks", err=type(exc).__name__, msg_class=diag.classify(str(exc)))
        return None


def show(task_id: str) -> dict[str, Any]:
    """Return one task by exact id or unambiguous prefix."""
    recs = load()
    return dict(recs[_find_index(recs, task_id)])


def list_tasks(
    *,
    status: str | None = None,
    include_all: bool = False,
    source: str | None = None,
    workspace: str | None = None,
    only: Any = None,
) -> list[dict[str, Any]]:
    """List tasks (active by default unless include_all or status is given; respects GREENLIGHT_ONLY unless only=False or include_all)."""
    recs = load()
    effective_only = False if (only is False or (only is None and include_all)) else only
    scope = window_scope.window_only(effective_only)
    if scope is not None:
        scan = _scan_rows()
        recs = [r for r in recs if task_in_scope(r, scope, scan)]
    if status and status != "all":
        if status not in STATUSES:
            raise ValueError(f"invalid status {status!r}")
        recs = [r for r in recs if r.get("status") == status]
    elif not include_all and status != "all":
        recs = [r for r in recs if r.get("status") in ACTIVE_STATUSES]
    if source:
        if source not in SOURCES:
            raise ValueError(f"invalid source {source!r}")
        recs = [r for r in recs if r.get("source") == source]
    if workspace:
        ws = workspace.strip()
        recs = [
            r for r in recs
            if any(w == ws or os.path.basename(w) == ws for w in ((r.get("links") or {}).get("workspaces") or ()))
        ]
    return recs


def close(
    task_id: str,
    *,
    evidence: str | None = None,
    note: str | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """Mark a task done with optional evidence."""
    ts = int(time.time() if now is None else now)
    ev, nt = _clean(evidence), _clean(note)
    with _book() as recs:
        task = recs[_find_index(recs, task_id)]
        prev = task.get("status")
        task["status"] = "done"
        if ev is not None:
            task["evidence"] = ev
        task["next_check"] = None
        if prev != "done" or ev is not None or nt is not None:
            detail = nt or ev
            task.setdefault("history", []).append({"ts": ts, "note": f"closed: {detail}" if detail else "closed"})
        out = dict(task)
    if prev != "done":
        _emit_diag("close", str(out.get("source") or "chat"), "done")
    return out


def reopen(
    task_id: str,
    *,
    status: str = "open",
    note: str | None = None,
    next_check: str | int | float | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """Reopen a closed or dropped task."""
    if status not in ACTIVE_STATUSES:
        raise ValueError(f"reopen status must be one of {ACTIVE_STATUSES}")
    ts, ts_ns = _clock(now)
    nt = _clean(note)
    with _book() as recs:
        task = recs[_find_index(recs, task_id)]
        prev = task.get("status")
        task["status"] = status
        task["evidence"] = None
        # a new run: the old stall, due and gone marks don't carry over; its idle and judge clocks start now ("asked"
        # stays: those questions are still to settle when it closes)
        watch = task["watch"] if isinstance(task.get("watch"), dict) else {}
        for k in ("stalled_at", "due_pinged", "gone_at", "mrs", "ran", "ci_ran", "ci_before", "mr_closed", "left_checked"):  # prior run's triggers don't close it again
            watch.pop(k, None)
        task["watch"] = watch | {"moved_at": ts, "judged_at": ts, "since_ns": ts_ns}  # since_ns: _since, even with no note
        if isinstance(task.get("tell"), dict):
            task["tell"].pop("pending", None)
            prev_seq = task["tell"].get("seq")
            task["tell"]["seq"] = (prev_seq if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) else 0) + 1
        if next_check is not None:
            task["next_check"] = parse_when(next_check)
        else:
            dw_time = done_when_time(str(task.get("done_when") or ""))
            task["next_check"] = dw_time[1] if dw_time is not None else ts
        if prev not in ACTIVE_STATUSES or prev != status or nt is not None:
            task.setdefault("history", []).append({"ts": ts, "ts_ns": ts_ns, "note": f"reopened: {nt}" if nt else "reopened"})
        out = dict(task)
    if prev not in ACTIVE_STATUSES:
        _emit_diag("reopen", str(out.get("source") or "chat"), status)
    return out


def _mark_dropped(task: dict[str, Any], ts: int, rs: str | None) -> bool:
    """Mark a task dropped in place; return True if it transitioned from a non-dropped status."""
    prev = task.get("status")
    task["status"] = "dropped"
    task["next_check"] = None
    if prev != "dropped" or rs is not None:
        task.setdefault("history", []).append({"ts": ts, "note": f"dropped: {rs}" if rs else "dropped"})
    return prev != "dropped"


def drop(
    task_id: str,
    *,
    reason: str | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """Drop a task without completing it."""
    ts = int(time.time() if now is None else now)
    rs = _clean(reason)
    with _book() as recs:
        task = recs[_find_index(recs, task_id)]
        changed = _mark_dropped(task, ts, rs)
        out = dict(task)
    if changed:
        _emit_diag("drop", str(out.get("source") or "chat"), "dropped")
    return out


def cancel_tell(
    task_id: str,
    *,
    reason: str = "cancelled by you",
    now: int | float | None = None,
) -> dict[str, Any]:
    """Cancel an active 'tell me when' task atomically, refusing one already done or cancelled."""
    ts = int(time.time() if now is None else now)
    rs = _clean(reason)
    with _book() as recs:
        task = next((r for r in recs if r.get("id") == task_id and r.get("status") in ACTIVE_STATUSES and _tell_kind(r)), None)
        if task is None:
            raise LookupError("you were already told, or it was cancelled")
        _mark_dropped(task, ts, rs)
        out = dict(task)
    _emit_diag("drop", str(out.get("source") or "chat"), "dropped")
    return out


def add_note(
    task_id: str,
    text: str,
    *,
    status: str | None = None,
    next_check: str | int | float | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """Append a history note to a task (and optionally update active status or next_check)."""
    clean = _clean(text)
    if not clean:
        raise ValueError("note text must be non-empty")
    if status is not None and status not in ACTIVE_STATUSES:
        raise ValueError(f"note status must be one of {ACTIVE_STATUSES}")
    ts = int(time.time() if now is None else now)
    with _book() as recs:
        task = recs[_find_index(recs, task_id)]
        if status is not None:
            task["status"] = status
        if next_check is not None:
            task["next_check"] = parse_when(next_check)
        task.setdefault("history", []).append({"ts": ts, "note": clean})
        return dict(task)


# ---- The watch (#641): orchestrate.tick calls check() after its plan has run ----------------------------------------

STALL_AFTER = 24 * 3600  # no movement on a task's linked workspaces this long (or past `due`): one task-stalled ping
RECHECK = 3600           # a checked task's next full check: forge lookups and stall/gone pings at most hourly
JUDGE_EVERY = 24 * 3600  # a `manual` task's System One recheck, at most daily
JUDGE_P = 0.8            # how sure System One must be that a `manual` task is done before Chief closes it
STALL_KIND, DUE_KIND = "task-stalled", "task-due"


def ping_key(task: dict[str, Any], what: str = "") -> str:
    """A task's ping key: '@'-prefixed so it names no workspace. The gone ask has its own (a day's dedupe per key)."""
    return f"@task:{task['id']}" + (f":{what}" if what else "")


def _links(task: dict[str, Any]) -> dict[str, Any]:
    links = task.get("links")
    return links if isinstance(links, dict) else {}


def _find_ws(ws: str, rows: list[dict[str, Any]], seen: str | None = None) -> dict[str, Any] | None:
    """The row a workspace link names: its id or path, else its name, else its branch; a path link names only that
    folder, and a bare name may last match a unique folder name. seen: the folder the watch saw it in, which then pins it
    (once its workspace is gone, another one with that name or branch is not it)."""
    if seen:
        return next((r for r in rows if seen in (str(r.get("id") or "").rstrip("/"), str(r.get("path") or "").rstrip("/"))), None)
    ws = ws.rstrip("/") if ws.startswith("/") and len(ws) > 1 else ws
    for keys in (("id", "path"), ("name",), ("branch",)):
        hits = [r for r in rows if any(str(r.get(k) or "").rstrip("/") == ws for k in keys)]
        if len(hits) == 1 or (hits and keys[0] == "id"):
            return hits[0]
        if hits:  # a name or branch two workspaces share: not resolved (never pinned to whichever the scan listed first)
            return None
    if "/" in ws:
        return None
    base = os.path.basename(ws.rstrip("/"))
    by_base = [r for r in rows if os.path.basename(str(r.get("path") or "").rstrip("/")) == base]
    return by_base[0] if len(by_base) == 1 else None


_PUBLIC_HOST = {"#": "github.com", "!": "gitlab.com"}  # where a qualified project#N / project!N lives


def _mr_matches(row: dict[str, Any], ref: str, projects: set[str] | None, *, any_host: bool = False) -> bool:
    """Does row carry the MR ref? A bare #N/!N only in a linked workspace's project (None: any project). A qualified
    project#N / project!N is on github.com / gitlab.com, never a self-hosted row with that path (any_host: a pin the
    watch took from the row itself, whose forge the caller checks)."""
    mr = row.get("mr") or {}
    own = mr.get("ref")
    if not isinstance(own, str) or not own:
        return False
    if ref == own:
        return projects is None or row.get("project") in projects
    label, url = f"{row.get('project')}{own}".lower(), str(mr.get("web_url") or "")
    if not ref.strip().lower().startswith(("http://", "https://")):  # project#N / project!N in any case ('#' ≠ '!')
        return ref.strip().lower() == label and (any_host or _on_public_host(row, own[0]))
    key = _norm_mr(ref)
    if key == ref.strip():  # a URL on another host: that exact URL
        return ref.strip() == url
    # a github.com / gitlab.com URL, any case, query or fragment: the row's project ref, on that host
    return key.lower() == label and (not url or _host(url) == _host(ref))


def _canonical_host(host: str) -> str:
    h = host.strip().lower()
    return h.removeprefix("www.") if h in ("www.github.com", "www.gitlab.com") else h


def _host(url: str) -> str:
    u = urllib.parse.urlsplit(url.strip())
    if u.netloc.endswith(":"):
        raise ValueError("empty port")
    _ = u.port
    return _canonical_host(u.hostname or "")


def _row_host(row: dict[str, Any]) -> str:
    """The host of a row's MR web_url ("" with none, or a malformed one)."""
    try:
        return _host(str((row.get("mr") or {}).get("web_url") or ""))
    except ValueError:
        return ""


def _on_seen_host(row: dict[str, Any], w: dict[str, Any], *, unknown: bool = False) -> bool:
    """Is the row's MR on the host the watch saw the task's bare #N/!N on (any, before it recorded one)? unknown: a row
    with no host (no web_url) counts too (ci_green: its pipeline can still hold a close back)."""
    host = _row_host(row)
    return not w.get("mr_host") or host == w["mr_host"] or (unknown and not host)


def _public_lookup(w: dict[str, Any]) -> bool:
    """Can the forge lookup (github.com / gitlab.com only) reach the MR the watch saw? Not one seen on another host."""
    return not w.get("mr_host") or w["mr_host"] in _PUBLIC_HOST.values()


def _on_public_host(row: dict[str, Any], sep: str) -> bool:
    """Is the row's MR on the public host its ref kind names (its web_url's host; with no web_url, its forge)?"""
    url = str((row.get("mr") or {}).get("web_url") or "")
    if url:
        try:
            return _host(url) == _PUBLIC_HOST.get(sep)
        except ValueError:  # a malformed web_url names no host
            return False
    return ((row.get("mr") or {}).get("forge") or row.get("forge")) == ("gitlab" if sep == "!" else "github")


def linked_rows(task: dict[str, Any], rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """(scan rows a task's workspaces name, the names no row matched). A row also counts when it carries the linked MR."""
    links = _links(task)
    found: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    paths = (task.get("watch") or {}).get("paths") or {}
    for ws in links.get("workspaces") or ():
        if hit := _find_ws(str(ws), rows, paths.get(str(ws))):
            found.setdefault(str(hit.get("id") or hit.get("name")), hit)
        else:
            missing.append(str(ws))
    if mr := links.get("mr"):
        seen_mr = (task.get("watch") or {}).get("mr")
        pinned = bool(seen_mr and re.fullmatch(r"[#!]\d+", str(mr).strip()) and str(seen_mr).endswith(str(mr).strip()))
        if pinned:
            mr = str(seen_mr)  # a bare #N the watch saw on a workspace: that project's, nobody else's (on whatever host)
        w = task.get("watch") or {}
        want = "gitlab" if str(links["mr"]).strip().startswith("!") else "github"  # a bare ref's forge
        seen_project = None if w.get("project_stale") or w.get("project_forge") != want else w.get("project")
        known = {str(r["project"]) for r in found.values() if r.get("project") and r.get("forge") == want and not r.get("_stale_forge")}
        known |= {str(seen_project)} if seen_project else set()  # a stale row's, or another forge's: never a bare MR's
        projects: set[str] | None = known if known or links.get("workspaces") else None  # a bare ref: where it was seen
        hits = [r for r in rows if _mr_matches(r, mr, projects, any_host=pinned) and (not pinned or _on_seen_host(r, w, unknown=True))]
        bare = re.fullmatch(r"[#!]\d+", str(mr).strip())
        if projects is not None or not bare or len({r.get("project") for r in hits}) == 1:  # bare, no workspace: one project
            for r in hits:
                found.setdefault(str(r.get("id") or r.get("name")), r)
    return list(found.values()), missing


def _mr_rows(task: dict[str, Any], found: list[dict[str, Any]], *, stale: bool = False) -> list[dict[str, Any]]:
    """The found rows whose MR is the task's: the linked MR's when one is linked, else every found row with an MR. A row
    whose forge read failed (_stale_forge: the last good scan's MR, maybe another PR's) counts only with stale=True
    (ci_green: so its old pipeline still holds a close back). A bare #N/!N is the
    one the watch pinned (the project and forge it was first seen in), never another linked project's namesake."""
    links = _links(task)
    ref = links.get("mr")
    with_mr = [r for r in found if (r.get("mr") or {}).get("ref") and (stale or not r.get("_stale_forge"))]
    w = task.get("watch") or {}
    if not ref:
        if w.get("mr") and (w.get("mr_pinned") or len(links.get("workspaces") or ()) <= 1):
            return [r for r in with_mr if _row_matches_pinned_mr(r, w, stale=stale)]
        return with_mr
    if re.fullmatch(r"[#!]\d+", str(ref).strip()) and w.get("mr") and str(w["mr"]).endswith(str(ref).strip()):
        return [r for r in with_mr if _row_matches_pinned_mr(r, w, stale=stale)]
    return [r for r in with_mr if _mr_matches(r, ref, None)]


def _step_rows(task: dict[str, Any], found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The found rows whose step speaks for the task: never one whose forge read failed (its step and MR state are the
    last good scan's, maybe another PR's), and when the task links an MR, only rows carrying that MR (a row with
    another MR, or none: mid-rebase or its branch deleted, says nothing about it)."""
    if _links(task).get("mr"):
        return _mr_rows(task, found)
    return [r for r in found if not r.get("_stale_forge")]


def _mr_label(row: dict[str, Any]) -> str:
    mr = row.get("mr") or {}
    return f"{row.get('project') or ''}{mr.get('ref') or ''}" or str(row.get("name") or "the MR")


def _gone(task: dict[str, Any], missing: list[str]) -> list[str]:
    """The missing workspaces whose folder is gone too (a detached or mid-rebase worktree leaves the scan, not the disk).
    A name the watch never saw a folder for (a typo, or off the scan since the task was made) never counts as gone."""
    if os.environ.get("ORCA_ENVIRONMENT"):  # the scan is a paired runtime's: its folders aren't on this disk
        return []
    paths = (task.get("watch") or {}).get("paths") or {}
    out = []
    for ws in missing:
        path = paths.get(ws) or (ws if ws.startswith("/") else None)
        if path and not os.path.exists(path):
            out.append(ws)
    return out


def _all_gone(task: dict[str, Any], missing: list[str]) -> bool:
    """Every linked workspace left the scan and its folder too (a row that only carries the linked MR doesn't count)."""
    return bool(missing) and len(missing) == len(_links(task).get("workspaces") or ()) and len(_gone(task, missing)) == len(missing)


_MAX_EPOCH = 10**11  # seconds: past it (or before 1970) a recorded time is malformed, not a time


def _secs(t: Any) -> int | float | None:
    """A recorded epoch in seconds (an int, a float, or a numeric string from a hand edit), else None."""
    if isinstance(t, str):
        with contextlib.suppress(ValueError):
            t = float(t) if t.strip() else None
    if not isinstance(t, int | float) or isinstance(t, bool):
        return None
    return t if 0 <= t < _MAX_EPOCH else None  # inf and NaN fail it; an int compares exactly (no float overflow)


def _to_ns(t: Any) -> int | None:
    """An epoch in seconds as nanoseconds, without float rounding of the whole value; None if not a time."""
    if (t := _secs(t)) is None:
        return None
    if isinstance(t, int):
        return t * 1_000_000_000
    whole = math.floor(t)
    return int(whole) * 1_000_000_000 + round((t - whole) * 1_000_000_000)


def _clock(now: int | float | None) -> tuple[int, int]:
    """(seconds, nanoseconds) of now, or of the given time: one reading, so both name the same instant (time.time: what
    decisions.settle reads too). A given time that isn't one raises ValueError, before anything is written."""
    ns = _to_ns(time.time() if now is None else now)
    if ns is None:
        raise ValueError(f"invalid time {now!r}")
    return ns // 1_000_000_000, ns


def _ns(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < _MAX_EPOCH * 1_000_000_000 else None


def _since(task: dict[str, Any]) -> tuple[int, int | None] | None:
    """When the task last (re)started, as (seconds, nanoseconds): its ts, its last reopen (a history note other than its
    creation entry, or the watch's since_ns, which every reopen sets). Nanoseconds None when a start in that second
    didn't record them (which came first can't be told). None when a recorded start isn't a time (a hand edit, a
    millisecond ts): then no answer can be placed after it."""
    history = [h for h in task.get("history") or () if isinstance(h, dict)]
    if history and history[0].get("ts") == task.get("ts"):  # its creation entry, whatever its note says (a reopen in
        history = history[1:]  # that same second starts nothing later); a ledger missing it keeps its first reopen
    starts = [(task.get("ts"), task.get("ts_ns"))] + [
        (h.get("ts"), h.get("ts_ns")) for h in history if str(h.get("note") or "").startswith("reopened")]
    w = task.get("watch") or {}
    if w.get("since_ns") is not None:
        if (wns := _ns(w["since_ns"])) is None:
            return None
        starts.append((wns // 1_000_000_000, wns))
    secs: list[tuple[int, int | None]] = []
    for s, ns in starts:
        if (t := _secs(s)) is None:
            return None
        n = _ns(ns)
        secs.append((int(t), n if n is not None and n // 1_000_000_000 == int(t) else None))
    top = max(s for s, _ in secs)
    tied = [ns for s, ns in secs if s == top]
    return top, None if any(ns is None for ns in tied) else max(n for n in tied if n is not None)


def _answered_after(rec: dict[str, Any], since: tuple[int, int | None] | None) -> bool:
    """Was the record answered after the task (re)started? Within the same second, only when both sides carry
    nanoseconds (answered_ns agreeing with answered, or a fractional answered) and the answer's are later: an answer in
    that second whose order can't be told never counts."""
    raw, answer = rec.get("answered"), rec.get("answer")
    if not isinstance(raw, int | float) or not isinstance(answer, str) or not answer.strip():  # a bool: _secs's
        return False  # no answer text (null, empty) or a time that isn't a number (a string, a hand edit): no answer
    answered = _secs(raw)
    at = _to_ns(answered) if answered else None  # None: unanswered, or no time
    if at is None or answered is None or since is None:
        return False
    ns = _ns(rec.get("answered_ns"))
    if ns is not None and ns // 1_000_000_000 != at // 1_000_000_000:
        ns = None  # nanoseconds that disagree with the recorded second: only the second is trusted
    if ns is None and isinstance(answered, float) and not answered.is_integer():
        ns = at
    secs = at // 1_000_000_000
    if secs != since[0]:
        return secs > since[0]
    return since[1] is not None and ns is not None and ns > since[1]


def _url_mr(url: str) -> str | None:
    """A self-hosted MR/PR URL's ref, #N or !N, from the last merge_requests/pull segment of its path (a .diff or .patch
    view too); None if it has none."""
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:  # a malformed URL
        return None
    hits = re.findall(r"/(merge_requests|pulls?)/(\d+)(?:\.[A-Za-z]+)?(?=/|$)", path)
    return ("!" if hits[-1][0] == "merge_requests" else "#") + hits[-1][1] if hits else None


def _url_project(url: str) -> str | None:
    """A self-hosted MR/PR URL's project: its path before the last merge_requests/pull segment (lowercase); None if none."""
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return None
    m = re.fullmatch(r"/(.+)/(merge_requests|pulls?)/\d+(?:\.[A-Za-z]+)?(?:/.*)?", path)
    if not m:
        return None
    project = m.group(1).removesuffix("/-") if m.group(2) == "merge_requests" else m.group(1)  # GitLab's /-/ separator
    return project.strip("/").lower() or None


# (the projects it may be in, lowercase: empty for any; its ref #N/!N, "" when the link can't be read)
MrPin = tuple[set[str], str]


def _mr_pin(task: dict[str, Any], found: list[dict[str, Any]]) -> MrPin | None:
    """The linked MR a decision record must name; None when the task links no MR (a workspace-only task follows whatever
    its workspace carries). A link that can't be read pins nothing a record could name. A qualified link is its own
    project; a self-hosted URL or a bare ref is where the watch saw it, else a URL's own path, else a bare ref's linked
    workspaces fresh on its forge (any of them), else the project the watch remembers on that forge. No project: no
    record naming an MR is it."""
    link = _links(task).get("mr")
    if not link:
        return None
    w = task.get("watch") or {}
    ref = _norm_mr(str(link))
    num = _url_mr(ref) if "://" in ref else (m.group(1) if (m := re.search(r"([#!]\d+)$", ref)) else None)
    if num is None:
        return set(), ""
    forge = "gitlab" if num.startswith("!") else "github"  # a bare ref's workspaces count only on its forge
    if "://" not in ref and (project := ref[: -len(num)]):
        return {project.lower()}, num
    seen = re.fullmatch(r"(.+?)([#!]\d+)", str(w.get("mr") or ""))
    if seen and seen.group(2) == num:  # where the watch saw it: _mr_rows only ever pins the linked MR
        return {seen.group(1).lower()}, num
    if "://" in ref:  # never seen: the project its URL's path names (none: no record can name it)
        return ({p} if (p := _url_project(ref)) else set()), num
    projects = {str(r["project"]).lower() for r in found
                if r.get("project") and r.get("forge") == forge and not r.get("_stale_forge")}
    remembered = w.get("project") and w.get("project_forge") == forge and not w.get("project_stale")  # fresh, its forge
    return projects or ({str(w["project"]).lower()} if remembered else set()), num


def _names_other_mr(subject: dict[str, Any], pin: MrPin | None) -> bool:
    """Does a decision record (or one of its workspaces) name an MR other than the task's linked one (_mr_pin)? A record
    naming an MR must name the pinned one in a pinned project: with no project to hold it to, or no repo, it's not it. One
    with no MR must not name another repo (or forge); one naming neither (a legacy record) speaks for its workspace."""
    if pin is None:
        return False
    mr, repo, forge = subject.get("mr"), str(subject.get("repo") or "").lower(), subject.get("forge")
    if forge and pin[1] and forge != ("gitlab" if pin[1].startswith("!") else "github"):
        return True  # another forge's namesake project
    if not isinstance(mr, str) or not mr:  # no MR: its repo (when it names one) must be the pinned one
        return bool(repo) and repo not in pin[0]
    return mr != pin[1] or not repo or repo not in pin[0]


def _norm_mr(ref: str) -> str:
    """A PR/MR URL as project#N (GitHub) or project!N (GitLab); any other ref as it is."""
    for rx, sep in ((_GH_PR_RE, "#"), (_GL_MR_RE, "!")):
        if m := rx.fullmatch(ref.strip()):
            return f"{m.group(1)}{sep}{m.group(2)}"
    return ref.strip()


def _answer_host(task: dict[str, Any]) -> str:
    """A URL fixes its own host, a qualified ref the public one, a bare ref the host seen by the watch."""
    ref = str(_links(task).get("mr") or "").strip()
    if "://" in ref:
        try:
            return _host(ref)
        except ValueError:
            return ""
    if match := re.fullmatch(r".+([#!])\d+", ref):
        return _PUBLIC_HOST[match.group(1)]
    return (task.get("watch") or {}).get("mr_host") or ""


def _answer_subjects(rec: dict[str, Any], host: str) -> list[dict[str, Any]]:
    """A group's shared fields can hide different hosts. Match only individual situations."""
    subjects = [s for s in rec.get("workspaces") or () if isinstance(s, dict)] or [rec]
    # Legacy records have no host. New MR situations carry "" if the scan URL was unreadable.
    return [s for s in subjects if not s.get("_stale_forge") and (
        not host or not s.get("mr") or s.get("mr_host") is None or _canonical_host(s["mr_host"]) == host)]


def _answered_since(task: dict[str, Any], found: list[dict[str, Any]], decisions_recs: list[dict[str, Any]],
                    rows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The first decision answered after the task (re)started, about one of its workspaces, or in its chat when it names
    no workspace (the main chat's records carry no chat id). Never an answer to the task's own pings."""
    links = _links(task)
    paths = (task.get("watch") or {}).get("paths") or {}
    ids: set[Any] = set()
    names: set[str] = set()
    for ws in links.get("workspaces") or ():  # each link by its row's id; one off the scan by its folder, else its name
        row = _find_ws(str(ws), found, paths.get(str(ws)))
        if row is not None:
            ids.add(row.get("id"))
        elif paths.get(str(ws)) or str(ws).startswith("/"):
            ids.add(paths.get(str(ws)) or str(ws).rstrip("/"))
        elif sum(r.get("name") == ws for r in rows or ()) < 2:  # a name two scanned workspaces share says neither
            names.add(str(ws))
    ids |= {r.get("id") for r in found}
    ids.discard(None)
    mr_ref = _norm_mr(str((task.get("watch") or {}).get("mr") or links.get("mr") or ""))
    carriers = {r.get("project") for r in rows or () if (r.get("mr") or {}).get("ref") == mr_ref}
    chat = links.get("chat")
    chat = None if chat == "main" else chat
    since, own, pin = _since(task), (ping_key(task), ping_key(task, "gone")), _mr_pin(task, found)
    host = _answer_host(task) if pin else ""
    for rec in decisions_recs:
        if not isinstance(rec, dict) or not _answered_after(rec, since) or rec.get("key") in own:
            continue
        subjects = _answer_subjects(rec, host)
        if links.get("workspaces"):
            if any((s.get("worktree_id") in ids or s.get("workspace") in names) and not _names_other_mr(s, pin)
                   for s in subjects):
                return rec
        elif mr_ref:
            if pin and pin[0] and any(s.get("mr") == pin[1] and not _names_other_mr(s, pin) for s in subjects):
                return rec
            if mr_ref.startswith(("#", "!")) and any(s.get("mr") == mr_ref and carriers <= {s.get("repo")} for s in subjects):
                return rec  # a bare ref: only when the scan doesn't put it in another project
        elif links.get("chat") and rec.get("via") == "chat" and rec.get("chat") == chat:
            return rec
    return None


def _past_step(r: dict[str, Any], step: str) -> bool:
    """At the step, or finished by a merge (a closed MR, a deleted branch or a met goal is done too, but past nothing)."""
    nxt = r.get("next") or {}
    return nxt.get("step") == step or (nxt.get("owner") == "done" and (r.get("mr") or {}).get("state") == "merged")


def _working(row: dict[str, Any]) -> bool:
    ag = row.get("agent") or {}
    return ag.get("state") == "working" or bool(ag.get("settling"))


def row_evidence(
    task: dict[str, Any],
    found: list[dict[str, Any]],
    missing: list[str],
    *,
    full: bool,
    decisions_recs: list[dict[str, Any]] | None = None,
    rows: list[dict[str, Any]] | None = None,
) -> str | None:
    """Evidence that a task's done_when holds, from the scan rows (and decisions.jsonl) alone, else None. No forge or model."""
    dw = str(task.get("done_when") or "")
    w = task.get("watch") or {}
    mr_rows = _mr_rows(task, found, stale=dw in ("ci_green", "ci_done"))
    merged = [r for r in mr_rows if (r.get("mr") or {}).get("state") == "merged" and r["mr"].get("merged_at")]
    if dw == "mr_merged" and merged:  # a merged row with no merge time (a scan from before it kept one): the forge's check
        return f"{_mr_label(merged[0])} merged at {merged[0]['mr']['merged_at']}"
    if dw == "ci_green" and mr_rows and all((r["mr"].get("pipeline") == "success" and not r.get("_stale_forge")) for r in mr_rows) \
            and any(_on_seen_host(r, w) for r in mr_rows):  # a row with no host only vetoes
        # every row on the MR agrees (a micro-tick refreshes one row; another may still hold an older head), and none
        # carries a pipeline over a forge outage
        mr = mr_rows[0]["mr"]
        return f"CI green on {_mr_label(mr_rows[0])} at {str(mr.get('sha') or '')[:8] or 'its head'}"
    if dw == "ci_done" and mr_rows and all(not r.get("_stale_forge") for r in mr_rows) and any(_on_seen_host(r, w) for r in mr_rows) \
            and all(r["mr"].get("pipeline") in TERMINAL_PIPELINE for r in mr_rows):
        before = w.get("ci_before")
        new_sha = isinstance(before, list) and bool(before) and bool(before[0]) and all(
            (sha := str(r["mr"].get("sha") or "")) and sha != before[0] for r in mr_rows
        )
        was_non_terminal = isinstance(before, list) and len(before) >= 2 and before[1] not in TERMINAL_PIPELINE
        if w.get("ci_ran") or new_sha or was_non_terminal:
            ended = "passed" if all(r["mr"]["pipeline"] == "success" for r in mr_rows) else "failed" if any(r["mr"]["pipeline"] == "failed" for r in mr_rows) \
                else "stopped"
            return f"CI {ended} on {_mr_label(mr_rows[0])}"
    if dw == "agent_stopped" and found and w.get("ran") and not any(_working(r) for r in found):
        return f"its agent stopped working on {found[0].get('name')}"
    if dw.startswith("step_reached:"):
        step = dw.split(":", 1)[1]
        for r in _step_rows(task, found):
            if _past_step(r, step):
                return f"{r.get('name')} reached {step}" if (r.get("next") or {}).get("step") == step else f"{r.get('name')} finished, past {step}"
    if dw == "workspace_removed" and full and _all_gone(task, missing):
        return f"workspace removed: {', '.join(missing)}"
    if dw == "answer_given" and decisions_recs is not None:
        rec = _answered_since(task, found, decisions_recs, rows)
        if rec:
            at = datetime.fromtimestamp(_secs(rec['answered']) or 0).isoformat(timespec='minutes')
            return f"answered at {at}: {str(rec.get('answer'))[:80]}"
    return None


def _ref_parts(ref: str, found: list[dict[str, Any]], rows: list[dict[str, Any]], seen_project: str | None = None,
               kind: str = "issue", seen_forge: str | None = None) -> tuple[str, str, str | None] | None:
    """(project, number, forge) for an MR/issue ref or URL; a bare #N/!N takes its linked workspace's project. The forge is
    the URL's, a scanned row's for that project, or GitLab for '!'; None when it can't be told (no lookup then). A bare
    MR ref (#N: GitHub, !N: GitLab) takes a project only from a fresh row on its forge, or one the watch saw there
    (seen_project on seen_forge): never a GitLab workspace's for a GitHub #N, nor a row whose forge read failed."""
    for rx, forge_name in ((_GH_PR_RE, "github"), (_GH_ISSUE_RE, "github"), (_GL_MR_RE, "gitlab"), (_GL_ISSUE_RE, "gitlab")):
        if m := rx.fullmatch(ref.strip()):
            return m.group(1), m.group(2), forge_name
    m = re.fullmatch(r"(.*?)([#!])(\d+)", ref.strip())
    if not m:
        return None
    want = "gitlab" if m.group(2) == "!" else "github" if kind == "mr" else None  # an issue's #N: either forge
    project = m.group(1) or next((str(r["project"]) for r in found if r.get("project") and (
        want is None or (r.get("forge") == want and not r.get("_stale_forge")))), "") or (
        seen_project if want is None or seen_forge == want else "") or ""
    if not project:
        return None
    if m.group(2) == "!":
        return project, m.group(3), "gitlab"
    if kind == "mr":  # a '#' MR is a GitHub PR (GitLab's are '!')
        return project, m.group(3), "github"
    # its own workspaces': spelled the same first, then in any case (paths ignore case)
    return project, m.group(3), _project_forge(project, found, exact=True) or _project_forge(project, found, exact=False)


def _project_forge(project: str, rows: list[dict[str, Any]], *, exact: bool) -> str | None:
    """The forge of a scanned row in that project (spelled exactly so, or in any case)."""
    key = project if exact else project.lower()
    return next((str(r["forge"]) for r in rows
                 if (r.get("project") if exact else str(r.get("project") or "").lower()) == key and r.get("forge")), None)


def forge_evidence(
    task: dict[str, Any],
    found: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    forge: Any,
) -> str | None:
    """Evidence from one forge lookup the scan can't give: an issue's state, or an MR no scanned workspace carries any more
    (the linked one, else the one the task's workspace carried when the watch last saw it)."""
    dw, links = str(task.get("done_when") or ""), _links(task)
    seen_mr = (task.get("watch") or {}).get("mr")
    if dw == "issue_closed" and links.get("issue"):
        kind, ref = "issue", links["issue"]
    elif dw == "mr_merged" and (links.get("mr") or seen_mr) and not _mr_rows(task, found):
        bare = not links.get("mr") or re.fullmatch(r"[#!]\d+", str(links["mr"]).strip())
        kind, ref = "mr", (seen_mr if bare and seen_mr else links.get("mr"))  # a bare #N: the project it was seen in
    else:
        return None
    watch: dict[str, Any] = task["watch"] if isinstance(task.get("watch"), dict) else {}
    pinned = watch.get("issue_project") if kind == "issue" and re.fullmatch(r"[#!]\d+", str(ref).strip()) else None
    seen_project = None if kind == "mr" and watch.get("project_stale") else watch.get("project")  # an MR: a fresh row's
    parts = _ref_parts(f"{pinned}{ref}" if pinned else str(ref), found, rows, seen_project, kind, watch.get("project_forge"))
    if parts and not parts[2] and parts[0].lower() == str(watch.get("project") or "").lower() and watch.get("project_forge"):
        parts = (parts[0], parts[1], watch["project_forge"])  # the forge its workspace was on (any case), after cleanup
    if parts and not parts[2]:  # another scanned workspace's: spelled the same first, then in any case (paths ignore case)
        on = _project_forge(parts[0], rows, exact=True) or _project_forge(parts[0], rows, exact=False)
        parts = (parts[0], parts[1], on)
    held = watch.get("issue_forge") if kind == "issue" and "://" not in str(ref) else None
    if parts and isinstance(held, dict) and str(held.get("project")) == parts[0].lower() and held.get("forge"):
        parts = (parts[0], parts[1], str(held["forge"]))  # the forge its first answered lookup used, from then on
    if parts and parts[2] and kind == "issue" and re.fullmatch(r"[#!]\d+", str(ref).strip()):
        watch["issue_project"] = parts[0]  # a bare #N is the project its first lookup used, from then on
    seen_forge = (task.get("watch") or {}).get("mr_forge")
    if parts and seen_forge and kind == "mr" and "!" not in str(ref):  # the forge its workspace was on, over a namesake's
        parts = (parts[0], parts[1], seen_forge)
    if parts and kind == "mr" and ref == seen_mr and not _public_lookup(watch):
        parts = None  # seen on a self-hosted host: a github.com / gitlab.com namesake isn't it
    state = forge(kind, *parts) if parts and parts[2] else None
    if parts and kind == "issue" and state is not None and "://" not in str(ref):
        watch["issue_forge"] = {"project": parts[0].lower(), "forge": parts[2]}
    state, at = state if isinstance(state, tuple) else (state, None)  # a merged MR: ("merged", its merge time)
    if kind == "issue" and state == "closed":
        return f"issue {ref} closed"
    if kind == "mr" and state == "merged":
        return f"{ref} merged at {at}" if at else f"{ref} merged (its merge time unknown)"
    if kind == "mr" and state == "closed":
        watch["mr_closed"] = str(ref)
    return None


def untimed_merge_evidence(task: dict[str, Any], found: list[dict[str, Any]], forge: Any) -> str | None:
    """A scanned row shows the task's MR merged without its merge time (a last.json from before rows kept one): the forge
    is asked for that row's MR every tick until it answers (never the row's updated_at as the time). Only this lookup:
    the task's schedule and stall check stay as they are."""
    if task.get("done_when") != "mr_merged" or forge is None:
        return None
    for r in _mr_rows(task, found):
        mr = r.get("mr") or {}
        if mr.get("state") != "merged" or mr.get("merged_at") or not r.get("project"):
            continue
        ref = str(mr["ref"])
        on = mr.get("forge") or r.get("forge") or ("gitlab" if ref.startswith("!") else "github")  # the MR's own forge first
        if not _public_lookup({"mr_host": _row_host(r)}):
            continue  # a self-hosted row: the public lookup would ask a namesake
        got = forge("mr", str(r["project"]), ref.lstrip("#!"), on)
        state, at = got if isinstance(got, tuple) else (got, None)
        if state == "merged":
            return f"{_mr_label(r)} merged at {at}" if at else f"{_mr_label(r)} merged (its merge time unknown)"
    return None


def signature(found: list[dict[str, Any]]) -> str:
    """What counts as movement on a task's workspaces: step, owner, MR state, head SHA and CI per row."""
    parts = sorted(
        (str(r.get("name")), str((r.get("next") or {}).get("step")), str((r.get("next") or {}).get("owner")),
         str((r.get("mr") or {}).get("state")), str((r.get("mr") or {}).get("sha")), str((r.get("mr") or {}).get("pipeline")))
        for r in found
    )
    return json.dumps(parts)


def _situation(found: list[dict[str, Any]], missing: list[str]) -> str:
    """One line per linked workspace for a ping or System One: where it is and what the tick does about it."""
    lines = [f"{r.get('name')} at {(r.get('next') or {}).get('step')}: {str((r.get('next') or {}).get('action') or '')[:160]}"
             for r in found]
    lines += [f"{name}: no longer scanned" for name in missing]
    return "\n".join(lines)


def _send(ping: Any, task: dict[str, Any], text: str, key: str, kind: str) -> bool:
    """One task ping, only for a task still active right now. ws stays empty: a Full send workspace's question would go
    through asks.compose, which may rewrite it or answer it for you; the text names the workspaces instead."""
    if ping is None or not any(t.get("id") == task["id"] and _unchanged(t, task) for t in load()):
        return False
    try:
        res = ping(text, key, [], kind)
    except Exception as exc:  # noqa: BLE001 - an outbox that can't be written: retried at the next check
        diag.event("dash_error", comp="tasks", err=type(exc).__name__, msg_class=diag.classify(str(exc)))
        return False
    return isinstance(res, dict) and ("asked" in res or "auto" in res)  # not skipped (a day's dedupe) or held by a gate


def _unchanged(fresh: dict[str, Any], seen: dict[str, Any]) -> bool:
    """The task as the watch read it: still active, same next_check and history (nobody postponed, noted or reopened it)."""
    return fresh.get("status") in ACTIVE_STATUSES and all(
        fresh.get(k) == seen.get(k) for k in ("status", "next_check", "history"))


def _apply(seen: dict[str, Any], fn: Any) -> dict[str, Any] | None:
    """Run fn under the ledger lock on the task as the watch read it; None when chat or the CLI changed it meanwhile
    (the next tick looks again)."""
    with _book() as recs:
        try:
            task = recs[_find_index(recs, seen["id"])]
        except (KeyError, ValueError):
            return None
        if not _unchanged(task, seen):
            return None
        fn(task)
        return dict(task)


def _clear_asked(task_id: str, settled: set[str], *, prune_invalid: bool = False) -> None:
    """Prune settled (and malformed) ask keys from a closed/dropped task's watch.asked under the ledger lock."""
    if not settled and not prune_invalid:
        return
    with _book() as recs:
        try:
            task = recs[_find_index(recs, task_id)]
        except (KeyError, ValueError):
            return
        if task.get("status") not in ("done", "dropped"):
            return
        w = task.get("watch")
        if not isinstance(w, dict) or not isinstance(w.get("asked"), list):
            return
        kept = [k for k in w["asked"] if isinstance(k, str) and k and k not in settled]
        if kept:
            w["asked"] = kept
        else:
            w.pop("asked", None)


def _is_closed_ask_live(task_id: str, key: str) -> bool:
    """Re-read tasks.json right before calling resolve(key, why) to avoid withdrawing a reopened or already-settled ask."""
    cur = next((t for t in load() if t.get("id") == task_id), None)
    if cur is None or cur.get("status") not in ("done", "dropped"):
        return False
    raw_w = cur.get("watch")
    asked = raw_w.get("asked") if isinstance(raw_w, dict) else None
    return isinstance(asked, list) and any(isinstance(k, str) and k == key for k in asked)


def _resolve_asked(task: dict[str, Any], why: str, resolve: Any) -> None:
    """Resolve open watch.asked keys for a closed/dropped task and prune settled or malformed entries."""
    if resolve is None:
        return
    raw_w = task.get("watch")
    asked = raw_w.get("asked") if isinstance(raw_w, dict) else None
    if not isinstance(asked, list) or not asked:
        return
    task_id = str(task.get("id") or "")
    settled: set[str] = set()
    has_invalid = False
    for key in asked:
        if not isinstance(key, str) or not key:
            has_invalid = True
            continue
        if key in settled or not _is_closed_ask_live(task_id, key):
            continue
        try:
            resolve(key, why)
        except Exception:  # noqa: BLE001 - retry unresolved ask on the next tick
            continue
        settled.add(key)
    _clear_asked(task_id, settled, prune_invalid=has_invalid)


def _settle_closed_asks(all_recs: list[dict[str, Any]], resolve: Any) -> None:
    """Settle lingering watch.asked pings on manually closed or dropped tasks; one broken record never stops the tick."""
    if resolve is None:
        return
    for task in all_recs:
        status = task.get("status")
        if status not in ("done", "dropped"):
            continue
        raw_w = task.get("watch")
        if not isinstance(raw_w, dict) or not raw_w.get("asked"):
            continue
        if status == "done":
            ev = str(task.get("evidence") or "").strip()
            why = f"task done: {ev}" if ev else "task closed"
        else:
            why = "task dropped"
        try:
            _resolve_asked(task, why, resolve)
        except Exception as exc:  # noqa: BLE001 - one broken closed task never stops the tick
            diag.event("dash_error", comp="tasks", err=type(exc).__name__, msg_class=diag.classify(str(exc)))


def _end(
    task: dict[str, Any],
    now: int,
    evidence: str,
    resolve: Any,
    *,
    pending_tell: bool = False,
    cant: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    """Close a task the watch looked at, only if it is still active, and settle any question it had asked about it."""
    def fn(t: dict[str, Any]) -> None:
        t.update(status="done", next_check=None, evidence=evidence)
        if isinstance(task.get("watch"), dict):
            t["watch"] = task["watch"]
        if pending_tell and _tell_kind(t):
            t["tell"] = dict(t["tell"]) | {"pending": told_notice(t, evidence, cant=cant)}
        t.setdefault("history", []).append({"ts": now, "note": f"closed: {evidence}"})
    closed = _apply(task, fn)
    if closed is None:
        return None
    _emit_diag("close", str(closed.get("source") or "chat"), "done")
    _resolve_asked(closed, f"task done: {evidence}", resolve)
    return f"task {closed['id']}: closed ({evidence})", closed


def _tell_kind(task: dict[str, Any]) -> bool:
    return isinstance(task.get("tell"), dict)


def _outbox_has_told(told_id: str) -> bool:
    """True when outbox.jsonl already contains a told notice for told_id. Raises OSError if unreadable (except missing)."""
    path = _state() / "outbox.jsonl"
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if told_id not in line:
                    continue
                with contextlib.suppress(ValueError):
                    ev = json.loads(line)
                    if isinstance(ev, dict) and ev.get("told") == told_id:
                        return True
    except FileNotFoundError:
        return False
    return False


def _valid_pending_tell(pending: Any, task_id: str) -> bool:
    told_id = pending.get("told") if isinstance(pending, dict) else None
    owned = isinstance(told_id, str) and (told_id == task_id or told_id.startswith(f"{task_id}:"))
    return owned and isinstance(pending.get("title"), str) and bool(pending["title"])


def _clear_pending_tell(task_id: str, told_id: str | None = None) -> None:
    with _book() as recs:
        try:
            task = recs[_find_index(recs, task_id)]
        except (KeyError, ValueError):
            return
        if isinstance(task.get("tell"), dict):
            pending = task["tell"].get("pending")
            if told_id is None or (isinstance(pending, dict) and str(pending.get("told") or task_id) == told_id):
                task["tell"].pop("pending", None)


def _deliver_pending_tell(task: dict[str, Any], tell: Any) -> bool:
    if tell is None or task.get("status") != "done" or not _tell_kind(task):
        return False
    if "pending" not in task["tell"]:
        return False
    task_id = str(task.get("id") or "")
    if not task_id:
        return False
    try:
        st = _state()
        st.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(st / "tell_deliver.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            live = next((r for r in load() if r.get("id") == task_id), None)
            if live is None or live.get("status") != "done" or not _tell_kind(live):
                return False
            pending = live["tell"].get("pending")
            if pending is None:
                return False
            if not _valid_pending_tell(pending, task_id):
                _clear_pending_tell(task_id)
                return False
            told_id = str(pending["told"])
            payload = {k: pending[k] for k in ("told", "title", "body", "ws") if k in pending}
            if _outbox_has_told(told_id):
                _clear_pending_tell(task_id, told_id)
                return True
            tell(payload)
            _clear_pending_tell(task_id, told_id)
            return True
    except Exception as exc:  # noqa: BLE001 - retry on the next tick; never abort the rest of check()
        diag.event("dash_error", comp="tasks", err=type(exc).__name__, msg_class=diag.classify(str(exc)))
        return False


def _deliver_pending_tells(all_recs: list[dict[str, Any]], tell: Any) -> list[str]:
    if tell is None:
        return []
    return [f"task {task['id']}: told" for task in all_recs if _deliver_pending_tell(task, tell)]


def told_notice(task: dict[str, Any], evidence: str, *, cant: bool = False) -> dict[str, Any]:
    """The one notification of something you asked to be told: the news as its title, your note first in its body."""
    dw, spaces = str(task.get("done_when") or ""), [str(w) for w in _links(task).get("workspaces") or ()]
    who = os.path.basename(spaces[0].rstrip("/")) if spaces else str(_links(task).get("mr") or "")
    if cant:
        title = {"mr_merged": f"{who} won’t merge", "ci_green": f"CI won’t pass on {who}", "ci_done": f"CI won’t finish on {who}",
                 "agent_stopped": f"{who} is gone"}.get(dw, "This can’t happen any more") if who else "This can’t happen any more"
    elif who and dw in ("mr_merged", "agent_stopped", "ci_done", "ci_green"):
        title = {"mr_merged": f"{who} merged", "agent_stopped": f"{who}’s agent stopped"}.get(dw) or f"{evidence.split(' on ')[0]} on {who}"
    else:
        title = f"Done: {task['text']}"
    tell = task.get("tell") or {}
    note = str(tell.get("note") or "")
    seq = tell.get("seq")
    told_id = f"{task['id']}:{seq}" if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0 else str(task["id"])
    said = (evidence[:1].upper() + evidence[1:] if evidence.split(" ")[0].isalpha() else evidence) + "."  # never a repo's name
    return {"told": told_id, "title": _clip(title, 120), "body": f"Your note: {note}\n{said}" if note else said, **({"ws": spaces} if spaces else {})}


def _finish(task: dict[str, Any], now: int, evidence: str, hooks: dict[str, Any], *, cant: bool = False) -> str | None:
    """Close a task; when you asked to be told, persist pending delivery and deliver it (retrying safely on later ticks)."""
    tell_hook = hooks.get("tell")
    res = _end(task, now, evidence, hooks.get("resolve"), pending_tell=_tell_kind(task) and tell_hook is not None, cant=cant)
    if not res:
        return None
    line, closed = res
    _deliver_pending_tell(closed, tell_hook)
    return line


def _cant_happen(task: dict[str, Any], found: list[dict[str, Any]], missing: list[str], *, full: bool) -> str | None:
    """Why what you asked to be told about can no longer happen, else None. A PR whose workspace is gone may still merge."""
    dw, w = str(task.get("done_when") or ""), task.get("watch") or {}
    on_mr = dw in ("mr_merged", "ci_green", "ci_done") or dw.startswith("step_reached:")
    mrs = _mr_rows(task, found) if on_mr else []
    if mrs and all(r["mr"].get("state") == "closed" for r in mrs) and not (
        dw in ("ci_green", "ci_done") and any(r["mr"].get("pipeline") in LIVE_PIPELINE for r in mrs)
    ):
        return f"{_mr_label(mrs[0])} was closed without merging"
    if dw == "mr_merged" and w.get("mr_closed"):
        return f"{w['mr_closed']} was closed without merging"
    if not (on_mr or dw == "agent_stopped") or not full or found or not _all_gone(task, missing):
        return None
    if dw == "mr_merged" and (_links(task).get("mr") or w.get("mr")) and _public_lookup(w):
        return None
    return "its workspace was removed first"


def _remind(task: dict[str, Any], at: tuple[str, int], ping: Any, now: int) -> str | None:
    """A time:<iso> task at its time: one reminder ping, then the task is done (the reminder was the outcome)."""
    if now < at[1] or not _send(ping, task, f"Reminder from Chief: {task['text']} (you asked for {at[0]}).",
                                ping_key(task, "due"), DUE_KIND):
        return None
    ev = f"reminded at {datetime.fromtimestamp(now).isoformat(timespec='minutes')}"
    return f"task {task['id']}: reminded" if _end(task, now, ev, None) else None


def _judge(task: dict[str, Any], found: list[dict[str, Any]], missing: list[str], judge: Any, now: int) -> tuple[str | None, bool]:
    """(evidence, asked) for a `manual` task: one System One yes/no on its linked state, a day after it was made and at most
    daily after that, only with something to see."""
    w = task.get("watch") or {}
    if judge is None or not (found or missing) or now - int(w.get("judged_at") or task.get("ts") or now) < JUDGE_EVERY:
        return None, False
    ans = judge(_situation(found, missing), f"Is this task the user handed Chief done? Task: {task['text']}") or {}
    prob = ans.get("prob")
    if ans.get("value") and isinstance(prob, int | float) and prob >= JUDGE_P:
        return f"System One judged it done (P {prob:.2f}) from: {_situation(found, missing)[:200]}", True
    return None, True


def _stall_why(task: dict[str, Any], w: dict[str, Any], now: int) -> tuple[str, str] | None:
    """(why, which) when the task is stalled, at most one ping per stall: 'due' once per due date, else 'idle'."""
    due = task.get("due")
    with contextlib.suppress(ValueError):
        if due and not w.get("stalled_at") and w.get("due_pinged") != due and due_time(str(due)) < now:
            return f"It was due {due}", "due"
    after = task.get("stall_after")
    limit = int(after) if isinstance(after, int | float) and not isinstance(after, bool) and after > 0 else STALL_AFTER
    moved_at = int(w.get("moved_at") or task.get("ts") or now)
    if not w.get("stalled_at") and now - moved_at >= limit:
        idle = now - moved_at
        span = f"{idle // 3600} h" if idle >= 3600 else f"{idle // 60} min" if idle >= 60 else f"{idle} s"
        return f"Nothing moved for {span}", "idle"
    return None


def _stall_or_gone(task: dict[str, Any], found: list[dict[str, Any]], missing: list[str], w: dict[str, Any], *,
                   full: bool, ping: Any, now: int) -> str | None:
    """One ask when every linked workspace is gone, else one task-stalled ping per stall. Updates w; returns the line."""
    tried = "; ".join(str(h.get("note")) for h in (task.get("history") or [])[-3:] if isinstance(h, dict))
    source, status = str(task.get("source") or "chat"), str(task.get("status"))
    if full and task.get("done_when") != "workspace_removed" and _all_gone(task, missing) and not found:
        if w.get("gone_at") or not _send(ping, task, f"Chief's task lost its workspaces before it was done: {task['text']}\n"
                                         f"{_situation(found, missing)}\nLast notes: {tried}\nOptions: Drop the task | Redo it",
                                         ping_key(task, "gone"), STALL_KIND):
            return None
        w["gone_at"] = now
        w["asked"] = sorted({*(w.get("asked") or ()), ping_key(task, "gone")})
        _emit_diag("gone", source, status)
        return f"task {task['id']}: asked (workspaces gone)"
    stall = _stall_why(task, w, now)
    if not stall or not _send(ping, task, f"Chief's task stalled: {task['text']}. {stall[0]}.\n"
                              f"{_situation(found, missing) or 'No linked workspace to watch.'}\nLast notes: {tried}\n"
                              "Options: Keep waiting | Drop the task | Tell Chief what to do", ping_key(task), STALL_KIND):
        return None
    w["stalled_at"] = now
    w["asked"] = sorted({*(w.get("asked") or ()), ping_key(task)})
    if stall[1] == "due":
        w["due_pinged"] = task.get("due")
    _emit_diag("stall", source, status)
    return f"task {task['id']}: stalled ({stall[0].lower()})"


def _seed_ci_watch(task: dict[str, Any], found: list[dict[str, Any]], w: dict[str, Any]) -> None:
    """Record live CI execution or initial finished-pipeline baseline so ci_done neither misses fast runs nor fires on stale results."""
    fresh_mrs = _mr_rows(task, found)
    if any(r["mr"].get("pipeline") in LIVE_PIPELINE for r in fresh_mrs):
        w["ci_ran"] = True
        w.pop("ci_before", None)
    elif fresh_mrs and not w.get("ci_ran") and "ci_before" not in w:
        if fin := [r for r in fresh_mrs if r["mr"].get("pipeline")]:
            w["ci_before"] = [str(fin[0]["mr"].get("sha") or ""), str(fin[0]["mr"].get("pipeline") or "")]
        else:
            w["ci_before"] = ["", ""]


def _pin_mr_watch(task: dict[str, Any], found: list[dict[str, Any]], w: dict[str, Any]) -> None:
    """Record the MR identity (project+ref, forge, host) on `w`, preserving an existing single-workspace pin."""
    carried = _mr_rows(task | {"watch": w}, [r for r in found if r.get("project")])
    if not carried:
        return
    single_ws = len(_links(task).get("workspaces") or ()) <= 1
    if not w.get("mr") or (not single_ws and not w.get("mr_pinned")):
        before, w["mr"] = w.get("mr"), f"{carried[0]['project']}{carried[0]['mr']['ref']}"
        if forge_val := _row_forge(carried[0]):
            w["mr_forge"] = forge_val
        if host := next((h for r in carried if r["project"] == carried[0]["project"] and (h := _row_host(r))), ""):
            w["mr_host"] = host  # a self-hosted row's: no public row or lookup stands in for it
        elif w["mr"] != before:
            w.pop("mr_host", None)  # another MR's host never pins this one (no row shows one: kept as it was)
    else:
        if not w.get("mr_forge") and (forge_val := _row_forge(carried[0])):
            w["mr_forge"] = forge_val
        if not w.get("mr_host") and (host := next((h for r in carried if r["project"] == carried[0]["project"] and (h := _row_host(r))), "")):
            w["mr_host"] = host


def _seed_capture_watch(target: dict[str, Any], scan_cache: list[dict[str, Any]]) -> None:
    """Seed initial agent/CI/PR watch state and pin resolved workspace paths without overwriting existing pins."""
    dw = target.get("done_when")
    if not scan_cache:
        return
    if dw not in ("agent_stopped", "ci_done") and not (_tell_kind(target) and dw in ("mr_merged", "ci_green")):
        return
    matched, _ = linked_rows(target, scan_cache)
    if dw == "agent_stopped":
        if any(_working(r) for r in matched):
            w = target.setdefault("watch", {})
            w["ran"] = True
            _remember_paths(target, scan_cache, w)
        return
    prev = target.get("watch") or {}
    w_init = dict(prev)
    if dw == "ci_done":
        _seed_ci_watch(target, matched, w_init)
    if len(_links(target).get("workspaces") or ()) <= 1:
        _pin_mr_watch(target, matched, w_init)
    if matched:
        _remember_paths(target, scan_cache, w_init)
    if w_init != prev:
        target["watch"] = w_init


def _progress(task: dict[str, Any], found: list[dict[str, Any]], rows: list[dict[str, Any]], now: int) -> tuple[dict[str, Any], str | None]:
    """(the task's new watch state, a history note when its workspaces moved since the last look). It also remembers each
    workspace's folder and the MR it carried, for after the scan stops listing them."""
    w = dict(task.get("watch") or {})
    sig = signature(found)
    note = None
    if "sig" not in w:
        w["moved_at"] = int(w.get("moved_at") or task.get("ts") or now)  # a reopen before its first look set it
    elif w["sig"] != sig:
        w["moved_at"] = now
        w.pop("stalled_at", None)
        if any(_find_ws(str(ws), found, (w.get("paths") or {}).get(str(ws))) for ws in _links(task).get("workspaces") or ()):
            w.pop("gone_at", None)  # a linked workspace came back (not just a row carrying its MR)
            w.pop("left_checked", None)
        note = "moved: " + ("; ".join(f"{r.get('name')} at {(r.get('next') or {}).get('step')}" for r in found) or "its workspaces left the scan")
    w["sig"] = sig
    if any(_working(r) for r in found):
        w["ran"] = True  # an agent that never worked while watched can't have stopped
    if task.get("done_when") == "ci_done":
        _seed_ci_watch(task, found, w)
    _remember_paths(task, rows, w)
    _remember_mrs(task, rows, w)
    _remember_project(task, found, w)
    _pin_mr_watch(task, found, w)
    return w, note


def _remember_paths(task: dict[str, Any], rows: list[dict[str, Any]], w: dict[str, Any]) -> None:
    """Remember each linked workspace's folder, as linked_rows resolved it, for after the scan stops listing it."""
    paths = dict(w.get("paths") or {})
    for ws in _links(task).get("workspaces") or ():
        if (r := _find_ws(str(ws), rows, paths.get(str(ws)))) and r.get("path"):
            paths[str(ws)] = str(r["path"])
    if paths:
        w["paths"] = paths


def _remember_mrs(task: dict[str, Any], rows: list[dict[str, Any]], w: dict[str, Any]) -> None:
    """Remember the PR each linked workspace carries, for after its cleanup (_all_merged). Public hosts only: nothing else is looked up."""
    mrs = dict(w.get("mrs") or {})
    for ws in _links(task).get("workspaces") or ():
        r = _find_ws(str(ws), rows, (w.get("paths") or {}).get(str(ws)))
        ref = str(((r or {}).get("mr") or {}).get("ref") or "")
        if r and not r.get("_stale_forge") and re.fullmatch(r"[#!]\d+", ref) and r.get("project") and _on_public_host(r, ref[0]):
            mrs[str(ws)] = f"{r['project']}{ref}"
    if mrs:
        w["mrs"] = mrs


def _all_merged(task: dict[str, Any], found: list[dict[str, Any]], missing: list[str], w: dict[str, Any], forge: Any) -> str | None:
    """Evidence that a manual task's work landed: its workspaces are gone because every PR they carried merged.
    None when it also links an issue or another PR: those may still be open."""
    refs = [(w.get("mrs") or {}).get(ws) for ws in missing]
    links = _links(task)
    if task.get("done_when") != "manual" or found or links.get("issue") or not _all_gone(task, missing) or not all(refs):
        return None
    if links.get("mr"):  # a PR it names itself has to be one of them
        parts = _ref_parts(str(links["mr"]), [], [], w.get("project"), "mr", w.get("project_forge"))
        if not parts or f"{parts[0]}{'!' if parts[2] == 'gitlab' else '#'}{parts[1]}".lower() not in {str(r).lower() for r in refs}:
            return None
    for ref in dict.fromkeys(map(str, refs)):
        project, sep, number = re.split(r"([#!])", ref)
        state = forge("mr", project, int(number), "gitlab" if sep == "!" else "github")
        if (state[0] if isinstance(state, tuple) else state) != "merged":
            return None
    return f"{', '.join(dict.fromkeys(map(str, refs)))} merged"


def _remember_project(task: dict[str, Any], found: list[dict[str, Any]], w: dict[str, Any]) -> None:
    """Remember where a bare #N link lives (_home_row's project and forge), for after its workspace leaves the scan. A
    stale row naming the project and forge a fresh row showed leaves that fresh memory as it is; one naming another
    project (its remote changed) replaces it, marked project_stale."""
    first = _home_row(task, found)
    if not first:
        return
    if first.get("_stale_forge") and not w.get("project_stale") and w.get("project") == str(first["project"]) \
            and w.get("project_forge") == (str(first["forge"]) if first.get("forge") else w.get("project_forge")):
        return  # the same project a fresh row showed: that stands
    if w.get("project") != str(first["project"]):
        w.pop("project_forge", None)  # never another project's forge
    w["project"] = str(first["project"])
    if first.get("forge"):
        w["project_forge"] = str(first["forge"])
    if first.get("_stale_forge"):
        w["project_stale"] = True  # an issue may still look it up; a bare MR ref never borrows it
    else:
        w.pop("project_stale", None)


def _home_row(task: dict[str, Any], found: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The row whose project the watch remembers: the linked MR's carrier, else a fresh row on a bare MR link's forge (not
    for an issue task), else any fresh row, else one whose forge read failed (kept for an issue's lookup, marked
    project_stale; it never downgrades the same project a fresh row showed)."""
    with_project = [r for r in found if r.get("project")]
    link = str(_links(task).get("mr") or "").strip()
    bare_mr = re.fullmatch(r"[#!]\d+", link) and task.get("done_when") != "issue_closed"  # an issue: either forge
    want = ("gitlab" if link.startswith("!") else "github") if bare_mr else None
    fresh = [r for r in with_project if not r.get("_stale_forge")]
    order = [*_mr_rows(task, with_project), *(r for r in fresh if want and r.get("forge") == want), *fresh, *with_project]
    return order[0] if order else None


def _save(task: dict[str, Any], w: dict[str, Any], note: str | None, next_check: int | None, now: int) -> None:
    """Write the watch state and its movement note while the task is active (a ping it records was sent), unless a
    reopen reset the watch meanwhile; its next_check only when nobody postponed the task meanwhile."""
    with _book() as recs:
        try:
            t = recs[_find_index(recs, task["id"])]
        except (KeyError, ValueError):
            return
        if t.get("status") not in ACTIVE_STATUSES or t.get("watch") != task.get("watch"):  # a reopen reset it: that stands
            return
        unchanged = _unchanged(t, task)  # before its own note: changed meanwhile (a ping held back) → look again next tick
        t["watch"] = w
        if note:
            t.setdefault("history", []).append({"ts": now, "note": note})
        if next_check is not None and unchanged:
            t["next_check"] = next_check


def _check_due(task: dict[str, Any], found: list[dict[str, Any]], missing: list[str], rows: list[dict[str, Any]],
               w: dict[str, Any], note: str | None, *, full: bool, hooks: dict[str, Any], now: int) -> str | None:
    """The full check of a task whose next_check has passed: forge, System One, then a stall or gone ask."""
    if at := done_when_time(str(task.get("done_when") or "")):
        reminded = _remind(task, at, hooks.get("ping"), now)
        if reminded is None and (w != (task.get("watch") or {}) or note):
            _save(task, w, note, None, now)
        return reminded
    watched = task | {"watch": w}
    ev = forge_evidence(watched, found, rows, hooks["forge"]) if hooks.get("forge") is not None else None
    if ev is None and full and hooks.get("forge") is not None:
        ev = _all_merged(watched, found, missing, w, hooks["forge"])
    if ev is None and task.get("done_when") == "manual":
        ev, judged = _judge(watched, found, missing, hooks.get("judge"), now)
        if judged:
            w["judged_at"] = now
    if ev:
        return _finish(watched, now, ev, hooks)
    if _tell_kind(task):  # it waits in silence: never a stall or a gone question about something you only asked to hear of
        if why := _cant_happen(watched, found, missing, full=full):
            return _finish(watched, now, why, hooks, cant=True)
        line = None
    else:
        line = _stall_or_gone(watched, found, missing, w, full=full, ping=hooks.get("ping"), now=now)
    _save(task, w, note, now + RECHECK, now)
    return line


def _check_task(task: dict[str, Any], rows: list[dict[str, Any]], *, full: bool, hooks: dict[str, Any],
                now: int, decisions_recs: list[dict[str, Any]] | None) -> str | None:
    found, missing = linked_rows(task, rows)
    w, note = _progress(task, found, rows, now)
    if ev := row_evidence(task | {"watch": w}, found, missing, full=full, decisions_recs=decisions_recs, rows=rows):
        return _finish(task | {"watch": w}, now, ev, hooks)
    if ev := untimed_merge_evidence(task | {"watch": w}, found, hooks.get("forge")):
        return _finish(task | {"watch": w}, now, ev, hooks)
    if _tell_kind(task) and (why := _cant_happen(task | {"watch": w}, found, missing, full=full)):
        return _finish(task | {"watch": w}, now, why, hooks, cant=True)
    nc = task.get("next_check")
    left = _tell_kind(task) and full and missing and not found and not w.get("left_checked")  # check forge once on disappearance, then honor next_check
    if left:
        w["left_checked"] = True
    if isinstance(nc, int | float) and nc > now and not left:  # movement is seen every tick, not only at the hourly check
        if w != (task.get("watch") or {}):
            _save(task, w, note, None, now)
        return f"task {task['id']}: {note}" if note else None
    line = _check_due(task, found, missing, rows, w, note, full=full, hooks=hooks, now=now)
    return line or (f"task {task['id']}: {note}" if note else None)


def _is_reminder(task: dict[str, Any]) -> bool:
    """A time:<iso> task, or one you asked to be told about: news you asked this host for, never a question about the PR it links."""
    return _tell_kind(task) or str(task.get("done_when") or "").lower().startswith("time:")


def _about(task: dict[str, Any], rows: list[dict[str, Any]], only: list[dict[str, Any]]) -> bool:
    """Is the task about one of a micro-tick's rows (its links resolved over the whole scan, as the check will)?"""
    mine = {id(r) for r in only} | {r.get("id") for r in only}
    try:
        return any(id(r) in mine or r.get("id") in mine for r in linked_rows(task, rows)[0])
    except Exception:  # noqa: BLE001 - a malformed task is the full tick's to report
        return False


def check(
    rows: list[dict[str, Any]],
    *,
    full: bool = True,
    only: list[dict[str, Any]] | None = None,
    skip: list[dict[str, Any]] | None = None,
    ping: Any = None,
    forge: Any = None,
    judge: Any = None,
    resolve: Any = None,
    tell: Any = None,
    now: int | float | None = None,
) -> list[str]:
    """Watch every active task against the scan rows; one line per thing done. No active task: no reads past tasks.json.

    rows: the whole scan (last.json's rows). full: a full tick (a micro-tick never decides a workspace is gone).
    only: a micro-tick's own rows: only tasks about them are looked at. skip: rows held back (e.g. peer-driven PRs):
    tasks about them are skipped so this host never asks about them (a time: reminder still fires: only this host has
    it). Every looked-at task's done_when and movement are tested on the rows each tick (free); a task whose next_check
    passed also gets forge lookups, System One (`manual`, daily) and the stall/gone check. ping(text, key, ws, kind),
    forge(kind, project, number, forge) -> state, judge(state, question) -> {value, prob} resolve(key, why) and tell(notice: told_notice) come
    from orchestrate.py (left out: that part is skipped)."""
    all_recs = load()
    _settle_closed_asks(all_recs, resolve)
    delivered = _deliver_pending_tells(all_recs, tell)
    active = [t for t in all_recs if t.get("status") in ACTIVE_STATUSES]
    if only is not None:
        active = [t for t in active if _about(t, rows, only)]
    if skip:
        active = [t for t in active if _is_reminder(t) or not _about(t, rows, skip)]
    if not active:
        return delivered
    ts = int(time.time() if now is None else now)
    recs = None
    if any(t.get("done_when") == "answer_given" for t in active):
        import decisions  # noqa: PLC0415 - stdlib + diag only, and only read when a task waits on an answer
        recs = decisions.load()
    hooks = {"ping": ping, "forge": forge, "judge": judge, "resolve": resolve, "tell": tell}
    out: list[str] = list(delivered)
    for task in active:
        try:
            line = _check_task(task, rows, full=full, hooks=hooks, now=ts, decisions_recs=recs)
        except Exception as exc:  # noqa: BLE001 - one task that can't be checked never stops the others or the tick
            diag.event("dash_error", comp="tasks", err=type(exc).__name__, msg_class=diag.classify(str(exc)))
            continue
        if line:
            out.append(line)
    return out


# ---- Chat context: chat.context_note TASKS block for Chief's internal TODO ----------------


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value):
        return None
    return int(value)


def _clip(text: str, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: max(0, limit - 1)].rstrip() + "…"


def due_epoch(task: dict[str, Any]) -> int | None:
    """Epoch seconds for a task's due date (or time:<iso> done_when), or None if absent/malformed."""
    due = task.get("due")
    if isinstance(due, str) and due.strip():
        with contextlib.suppress(ValueError):
            return due_time(due)
    with contextlib.suppress(ValueError):
        if dw := done_when_time(str(task.get("done_when") or "")):
            return dw[1]
    return None


def is_stalled(task: dict[str, Any], now: int | float | None = None) -> bool:
    """True when an active task is blocked, overdue, marked stalled/gone by the watch, or idle past stall_after."""
    if task.get("status") not in ACTIVE_STATUSES:
        return False
    if task.get("status") == "blocked":
        return True
    if _tell_kind(task):
        return False  # it waits for as long as it takes
    ts = int(time.time() if now is None else now)
    raw_w = task.get("watch")
    w: dict[str, Any] = raw_w if isinstance(raw_w, dict) else {}
    if _safe_int(w.get("stalled_at")) or _safe_int(w.get("gone_at")):
        return True
    due = due_epoch(task)
    if due is not None and due < ts:
        return True
    with contextlib.suppress(ValueError):
        if (at := done_when_time(str(task.get("done_when") or ""))) is not None and at[1] >= ts:
            return False  # future time:<iso> reminders wait quietly until their reminder time
    after = _safe_int(task.get("stall_after"))
    limit = after if after is not None and after > 0 else STALL_AFTER
    moved = _safe_int(w.get("moved_at")) or _safe_int(task.get("ts")) or ts
    return (ts - moved) >= limit


def closed_at(task: dict[str, Any]) -> int | None:
    """Epoch seconds when a done task was closed (from its history, else task.ts), or None when not done."""
    if task.get("status") != "done":
        return None
    raw_hist = task.get("history")
    hist: list[Any] = raw_hist if isinstance(raw_hist, list) else []
    fallback: int | None = None
    for entry in reversed(hist):
        if not isinstance(entry, dict):
            continue
        ts = _safe_int(entry.get("ts"))
        if ts is None:
            continue
        if fallback is None:
            fallback = ts
        if str(entry.get("note") or "").strip().lower().startswith("closed"):
            return ts
    return fallback if fallback is not None else _safe_int(task.get("ts"))


def last_note(task: dict[str, Any]) -> tuple[int | None, str]:
    """Latest (ts, note) from a task's history."""
    raw_hist = task.get("history")
    hist: list[Any] = raw_hist if isinstance(raw_hist, list) else []
    for entry in reversed(hist):
        if not isinstance(entry, dict):
            continue
        note = _clean(entry.get("note"))
        if note:
            return _safe_int(entry.get("ts")), note
    return _safe_int(task.get("ts")), ""


def _active_sort_key(task: dict[str, Any], now: int) -> tuple[Any, ...]:
    """Priority order for active tasks: stalled first, then due soon, then open before waiting, then next_check/ts."""
    stalled = is_stalled(task, now)
    due = due_epoch(task)
    raw_w = task.get("watch")
    w: dict[str, Any] = raw_w if isinstance(raw_w, dict) else {}
    nc = _safe_int(task.get("next_check"))
    ts = _safe_int(task.get("ts")) or 0
    status_rank = 0 if task.get("status") == "blocked" else 1 if task.get("status") == "open" else 2
    return (
        0 if stalled else 1,
        0 if due is not None else 1,
        due if due is not None else 0,
        status_rank,
        nc if nc is not None else 10**18,
        _safe_int(w.get("stalled_at")) or _safe_int(w.get("moved_at")) or ts,
        ts,
    )


def _ctx_open_line(task: dict[str, Any], now: int) -> str:
    tag = "STALLED" if is_stalled(task, now) else str(task.get("status") or "open")
    title = _clip(str(task.get("text") or ""), 80)
    bits: list[str] = []
    if due := task.get("due"):
        bits.append(f"due {due}")
    links = _links(task)
    ws = [str(w).strip() for w in (links.get("workspaces") or ()) if isinstance(w, str) and w.strip()]
    if ws:
        bits.append("ws: " + ", ".join(ws[:3]))
    if links.get("mr"):
        bits.append(str(links["mr"]))
    elif links.get("issue"):
        bits.append(str(links["issue"]))
    _, note = last_note(task)
    if note and note != "created":
        bits.append(_clip(note, 70))
    tail = f" ({'; '.join(bits)})" if bits else ""
    return f"- [{tag}] {task['id']} {title}{tail}"


def _ctx_closed_line(task: dict[str, Any], ca: int) -> str:
    try:
        when = time.strftime("%H:%M", time.localtime(ca))
    except (OSError, OverflowError, ValueError):
        when = "recently"
    title = _clip(str(task.get("text") or ""), 70)
    ev = _clip(str(task.get("evidence") or last_note(task)[1] or "done"), 90)
    return f"- [DONE {when}] {task['id']} {title}: {ev}"


def _pack_lines(lines: list[str], budget: int, more_label: str) -> tuple[list[str], int]:
    """Keep as many leading lines as fit within budget chars, appending '(+N more ...)' only after at least one line."""
    kept: list[str] = []
    used = 0
    total = len(lines)
    for i, line in enumerate(lines):
        rem = total - i - 1
        reserve = len(f"(+{rem} more {more_label})\n") if rem > 0 else 0
        need = len(line) + 1
        if used + need + reserve <= budget:
            kept.append(line)
            used += need
            continue
        if i == 0:
            # Always keep at least one line when possible so cap carry-over makes forward progress.
            if need <= budget:
                return [line], 1
            if budget >= 24:
                return [_clip(line, budget - 1)], 1
            return [], 0
        tail = f"(+{total - i} more {more_label})"
        if used + len(tail) + 1 <= budget:
            kept.append(tail)
        return kept, i
    return kept, total


def format_context_with_pending(
    recs: list[dict[str, Any]],
    *,
    since: int | None = None,
    reported: dict[str, int] | None = None,
    cap: int = TASKS_CONTEXT_CHARS,
    now: int | float | None = None,
) -> tuple[str, dict[str, int], bool]:
    """Like format_context(), also returning whether any eligible closed tasks remain un-emitted due to the cap."""
    ts_now = int(time.time() if now is None else now)
    rep = dict(reported or {})
    active = sorted((t for t in recs if t.get("status") in ACTIVE_STATUSES), key=lambda t: _active_sort_key(t, ts_now))
    closed_pairs: list[tuple[int, dict[str, Any]]] = []
    for t in recs:
        if t.get("status") != "done":
            continue
        ca = closed_at(t)
        if ca is None or rep.get(str(t.get("id") or "")) == ca:
            continue
        if (since is not None and ca >= since) or (since is None and 0 <= ts_now - ca <= INITIAL_CLOSED_SECS):
            closed_pairs.append((ca, t))
    closed_pairs.sort(key=lambda pair: pair[0], reverse=True)
    if not active and not closed_pairs:
        return "", {}, False
    header = "TASKS (Chief's internal TODO — open items and recent closures; mention closures unprompted, e.g. \"Done: <title> <evidence>\"):\n"
    closed_hdr = "Closed since last turn:\n"
    avail = max(0, cap - len(header) - 1)  # trailing extra newline for block separation
    if avail < 24:
        return "", {}, bool(closed_pairs)
    open_lines = [_ctx_open_line(t, ts_now) for t in active]
    closed_lines = [_ctx_closed_line(t, ca) for ca, t in closed_pairs]
    closed_reserve = 0
    if closed_lines:
        closed_need = len(closed_hdr) + sum(len(x) + 1 for x in closed_lines)
        closed_reserve = closed_need if not open_lines else min(closed_need, avail // 3)
    open_budget = max(0, avail - closed_reserve) if open_lines else 0
    kept_open, n_open = _pack_lines(open_lines, open_budget, "open") if open_lines else ([], 0)
    open_text = ("\n".join(kept_open) + "\n") if n_open > 0 else ""
    rem_budget = max(0, avail - len(open_text))
    emitted_closed: dict[str, int] = {}
    closed_text = ""
    n_closed = 0
    if closed_lines and rem_budget > len(closed_hdr):
        kept_closed, n_closed = _pack_lines(closed_lines, rem_budget - len(closed_hdr), "closed")
        if n_closed > 0:
            closed_text = closed_hdr + "\n".join(kept_closed) + "\n"
            for ca, t in closed_pairs[:n_closed]:
                emitted_closed[str(t["id"])] = ca
    has_more_closed = n_closed < len(closed_pairs)
    if not open_text and not closed_text:
        return "", {}, has_more_closed
    out = header + open_text + closed_text + "\n"
    return out[:cap], emitted_closed, has_more_closed


def format_context(
    recs: list[dict[str, Any]],
    *,
    since: int | None = None,
    reported: dict[str, int] | None = None,
    cap: int = TASKS_CONTEXT_CHARS,
    now: int | float | None = None,
) -> tuple[str, dict[str, int]]:
    """Format the capped TASKS block for chat.context_note: open tasks first (stalled, then due soon), then closures
    since the last turn with their evidence. Returns (block_text, {task_id: closed_ts} emitted as closed)."""
    block, emitted, _ = format_context_with_pending(recs, since=since, reported=reported, cap=cap, now=now)
    return block, emitted


def _format_links(links: dict[str, Any]) -> str:
    parts: list[str] = []
    parts.extend(links.get("workspaces") or ())
    if links.get("mr"):
        parts.append(f"mr:{links['mr']}")
    if links.get("issue"):
        parts.append(f"issue:{links['issue']}")
    if links.get("chat"):
        parts.append(f"chat:{links['chat']}")
    return ", ".join(parts)


def _format_line(task: dict[str, Any]) -> str:
    bits = [f"done_when: {task.get('done_when')}"]
    if task.get("due"):
        bits.append(f"due: {task['due']}")
    linked = _format_links(task.get("links") or {})
    if linked:
        bits.append(f"links: {linked}")
    return f"{task['id']}  [{task['status']}]  {task['text']}  ({'; '.join(bits)})"


def _format_detail(task: dict[str, Any]) -> str:
    lines = [
        f"id:         {task['id']}",
        f"status:     {task['status']}",
        f"source:     {task['source']}",
        f"text:       {task['text']}",
        f"done_when:  {task['done_when']}",
    ]
    if task.get("due"):
        lines.append(f"due:        {task['due']}")
    if task.get("next_check") is not None:
        lines.append(f"next_check: {task['next_check']}")
    linked = _format_links(task.get("links") or {})
    if linked:
        lines.append(f"links:      {linked}")
    if projs := _norm_projects(task.get("projects")):
        lines.append(f"projects:   {', '.join(projs)}")
    if task.get("evidence"):
        lines.append(f"evidence:   {task['evidence']}")
    hist = task.get("history") or []
    if hist:
        lines.append("history:")
        lines.extend(f"  - [{h.get('ts')}] {h.get('note')}" for h in hist)
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tasks.py", description="Chief's internal TODO.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Add a task")
    p_add.add_argument("text", help="Short task title or description")
    p_add.add_argument("--done-when", default="manual", help="Completion condition")
    p_add.add_argument("--source", choices=SOURCES, default="chat", help="Task source")
    p_add.add_argument("--status", choices=ACTIVE_STATUSES, default="open", help="Initial status")
    p_add.add_argument("--ws", "--workspace", dest="ws", action="append", default=[], help="Linked workspace (repeatable)")
    p_add.add_argument("--mr", help="Linked MR/PR ref")
    p_add.add_argument("--issue", help="Linked issue ref")
    p_add.add_argument("--chat", help="Linked chat id")
    p_add.add_argument("--links", help="Comma-separated link refs")
    p_add.add_argument("--project", dest="projects", action="append", default=[], help="Project/repo scope (repeatable)")
    p_add.add_argument("--global", dest="global_scope", action="store_true", help="Keep task unscoped even when GREENLIGHT_ONLY is set")
    p_add.add_argument("--due", help="ISO-8601 due date/time")
    p_add.add_argument("--next-check", help="Next check time (epoch or ISO-8601)")
    p_add.add_argument("--note", help="Initial history note")
    p_add.add_argument("--json", action="store_true", help="Output JSON")

    p_list = sub.add_parser("list", help="List tasks")
    p_list.add_argument("--status", choices=(*STATUSES, "all"), help="Filter by status")
    p_list.add_argument("--all", dest="include_all", action="store_true", help="Include done/dropped tasks and all projects (ignore GREENLIGHT_ONLY)")
    p_list.add_argument("--all-projects", dest="all_projects", action="store_true", help="Include tasks from all projects (ignore GREENLIGHT_ONLY)")
    p_list.add_argument("--source", choices=SOURCES, help="Filter by source")
    p_list.add_argument("--ws", "--workspace", dest="ws", help="Filter by linked workspace")
    p_list.add_argument("--json", action="store_true", help="Output JSON")

    p_show = sub.add_parser("show", help="Show one task")
    p_show.add_argument("id", help="Task id or unambiguous prefix")
    p_show.add_argument("--json", action="store_true", help="Output JSON")

    p_close = sub.add_parser("close", help="Mark a task done")
    p_close.add_argument("id", help="Task id or unambiguous prefix")
    p_close.add_argument("--evidence", help="Evidence proving completion")
    p_close.add_argument("--note", help="Closing history note")
    p_close.add_argument("--json", action="store_true", help="Output JSON")

    p_reopen = sub.add_parser("reopen", help="Reopen a closed or dropped task")
    p_reopen.add_argument("id", help="Task id or unambiguous prefix")
    p_reopen.add_argument("--status", choices=ACTIVE_STATUSES, default="open", help="Status after reopening")
    p_reopen.add_argument("--note", help="Reopen note")
    p_reopen.add_argument("--next-check", help="Next check time (epoch or ISO-8601)")
    p_reopen.add_argument("--json", action="store_true", help="Output JSON")

    p_drop = sub.add_parser("drop", help="Drop a task")
    p_drop.add_argument("id", help="Task id or unambiguous prefix")
    p_drop.add_argument("--reason", "--note", dest="reason", help="Reason for dropping")
    p_drop.add_argument("--json", action="store_true", help="Output JSON")

    p_note = sub.add_parser("note", help="Append a history note to a task")
    p_note.add_argument("id", help="Task id or unambiguous prefix")
    p_note.add_argument("text", help="Note text")
    p_note.add_argument("--status", choices=ACTIVE_STATUSES, help="Optional status update")
    p_note.add_argument("--next-check", help="Optional next check time (epoch or ISO-8601)")
    p_note.add_argument("--json", action="store_true", help="Output JSON")
    return p


def _dispatch(args: argparse.Namespace) -> int:
    if args.cmd == "add":
        projs: list[str] | None = _norm_projects(args.projects) or None
        if projs is None and not args.global_scope and os.environ.get("GREENLIGHT_ONLY"):
            scope = None
            with contextlib.suppress(ValueError):
                scope = window_scope.window_only()
            if scope is not None:
                scan = _scan_rows()
                inside, _ = window_scope.window_projects(scan, scope)
                if inside:
                    norm_links = parse_links(
                        args.links, done_when=validate_done_when(args.done_when),
                        workspaces=args.ws, mr=args.mr, issue=args.issue, chat=args.chat,
                    )
                    projs = _scope_projects_for_links(norm_links, inside, scan)
        task = add(
            args.text, source=args.source, status=args.status, done_when=args.done_when,
            links=args.links, workspaces=args.ws, mr=args.mr, issue=args.issue, chat=args.chat,
            due=args.due, next_check=args.next_check, note=args.note, projects=projs,
        )
        print(json.dumps(task) if args.json else f"added {_format_line(task)}")
        return 0
    if args.cmd == "list":
        rows = list_tasks(
            status=args.status, include_all=args.include_all,
            source=args.source, workspace=args.ws,
            only=False if args.all_projects else None,
        )
        if args.json:
            print(json.dumps(rows))
        elif not rows:
            print("(no tasks)")
        else:
            print("\n".join(_format_line(r) for r in rows))
        return 0
    if args.cmd == "show":
        task = show(args.id)
        print(json.dumps(task) if args.json else _format_detail(task))
        return 0
    if args.cmd == "close":
        task = close(args.id, evidence=args.evidence, note=args.note)
        print(json.dumps(task) if args.json else f"closed {_format_line(task)}")
        return 0
    if args.cmd == "reopen":
        task = reopen(args.id, status=args.status, note=args.note, next_check=args.next_check)
        print(json.dumps(task) if args.json else f"reopened {_format_line(task)}")
        return 0
    if args.cmd == "drop":
        task = drop(args.id, reason=args.reason)
        print(json.dumps(task) if args.json else f"dropped {_format_line(task)}")
        return 0
    task = add_note(args.id, args.text, status=args.status, next_check=args.next_check)
    print(json.dumps(task) if args.json else f"noted {_format_line(task)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (KeyError, ValueError, OSError) as exc:
        msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        print(f"error: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    diag.install("tasks")
    sys.exit(main())
