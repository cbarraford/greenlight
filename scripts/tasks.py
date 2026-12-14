#!/usr/bin/env python3
"""Chief's private task ledger: what the user hands Chief and what Chief promises.

Stored privately in $GREENLIGHT_HOME/tasks.json (0600, like decisions.jsonl: never in
diag, bug reports, or commits). Each task is:

    {id, ts, source: chat|voice|reply|promise, text,
     status: open|waiting|blocked|done|dropped,
     links: {workspaces, mr, issue, chat},
     done_when, next_check, due, evidence, history: [{ts, note}]}

`done_when` is machine-checkable where possible:
    mr_merged | ci_green | step_reached:<step> | workspace_removed |
    issue_closed | answer_given | time:<iso> | manual

CLI:
    tasks.py add <text> [--done-when COND] [--source S] [--status S] [--ws NAME ...]
             [--mr REF] [--issue REF] [--chat ID] [--links CSV] [--due ISO]
             [--next-check TS|ISO] [--note NOTE] [--json]
    tasks.py list [--status S] [--all] [--source S] [--ws NAME] [--json]
    tasks.py show <id> [--json]
    tasks.py close <id> [--evidence TEXT] [--note TEXT] [--json]
    tasks.py reopen <id> [--status S] [--note TEXT] [--next-check TS|ISO] [--json]
    tasks.py drop <id> [--reason TEXT] [--json]
    tasks.py note <id> <text> [--status S] [--next-check TS|ISO] [--json]

Stdlib only, and never imports greenlight.py.
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

STATE = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
SOURCES = ("chat", "voice", "reply", "promise")
STATUSES = ("open", "waiting", "blocked", "done", "dropped")
ACTIVE_STATUSES = ("open", "waiting", "blocked")
SIMPLE_DONE_WHEN = frozenset({
    "mr_merged", "ci_green", "workspace_removed", "issue_closed", "answer_given", "manual",
})
DIAG_OPS = frozenset({"add", "close", "reopen", "drop"})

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
}
_EMPTY_LINK_TOKENS = frozenset({"", "none", "n/a", "-"})


def file() -> Path:
    return STATE / "tasks.json"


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


def parse_when(value: str | int | float | None) -> int | None:
    """Parse an epoch timestamp or ISO-8601 string into epoch seconds."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("timestamp cannot be a bool")
    if isinstance(value, (int, float)):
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
        "mr_merged, ci_green, step_reached:<step>, workspace_removed, issue_closed, answer_given, time:<iso>, manual"
    )


def done_when_time(done_when: str) -> tuple[str, int] | None:
    """Return (iso, epoch) when done_when is time:<iso>, else None."""
    if isinstance(done_when, str) and done_when.lower().startswith("time:"):
        return parse_iso(done_when.split(":", 1)[1].strip())
    return None


def _board_mr_refs(board_rows: list[dict[str, Any]] | None = None) -> set[str]:
    """MR/PR refs currently known from last.json (used only to disambiguate bare #N refs)."""
    rows = board_rows
    if rows is None:
        f = STATE / "last.json"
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


def _classify_link_token(tok: str, done_when: str, mr_refs: set[str] | None) -> tuple[str, str] | None:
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
        if done_when in ("mr_merged", "ci_green"):
            return "mr", t
        return ("mr", t) if (mr_refs is not None and t in mr_refs) else ("issue", t)
    return "ws", t


def _merge_link_dict(out: dict[str, Any], raw: dict[str, Any]) -> None:
    out["workspaces"].extend(w.strip() for w in (raw.get("workspaces") or ()) if isinstance(w, str) and w.strip())
    for key in ("mr", "issue", "chat"):
        v = raw.get(key)
        if isinstance(v, str) and v.strip():
            out[key] = v.strip()


def _apply_link_tokens(
    out: dict[str, Any],
    tokens: list[str],
    done_when: str,
    board_rows: list[dict[str, Any]] | None,
) -> None:
    mr_refs: set[str] | None = None
    for tok in tokens:
        if _HASH_REF_RE.fullmatch(tok.strip().strip("`")) and mr_refs is None and done_when not in ("issue_closed", "mr_merged", "ci_green"):
            mr_refs = _board_mr_refs(board_rows)
        classified = _classify_link_token(tok, done_when, mr_refs)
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
        _apply_link_tokens(out, [p.strip() for p in raw_links.split(",") if p.strip()], done_when, board_rows)
    elif raw_links is not None:
        _apply_link_tokens(out, [str(p).strip() for p in raw_links if str(p).strip()], done_when, board_rows)

    out["workspaces"].extend(w.strip() for w in workspaces if isinstance(w, str) and w.strip())
    for key, val in (("mr", mr), ("issue", issue), ("chat", chat)):
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    out["workspaces"] = list(dict.fromkeys(out["workspaces"]))
    return out


def _parse_marker_body(body: str, board_rows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Parse the inside of one [task: ...] marker. Returns None when malformed."""
    parts = [p.strip() for p in body.split("|")]
    title = parts[0] if parts else ""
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
    return {"text": title, "done_when": done_when, "links": links, "source": source, "status": status, "due": due}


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


def _load_unlocked() -> list[dict[str, Any]]:
    f = file()
    try:
        raw = json.loads(f.read_text()) if f.exists() else {}
    except (OSError, ValueError):
        return []
    items = raw.get("tasks") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    return [dict(t) for t in items if isinstance(t, dict) and isinstance(t.get("id"), str)]


def load() -> list[dict[str, Any]]:
    """Load all tasks from $GREENLIGHT_HOME/tasks.json, oldest first."""
    return _load_unlocked()


def _write_unlocked(recs: list[dict[str, Any]]) -> None:
    f = file()
    tmp = f.with_name(f".{f.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"tasks": recs}, fh, indent=1)
            fh.write("\n")
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, f)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


@contextlib.contextmanager
def _book() -> Iterator[list[dict[str, Any]]]:
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(STATE, 0o700)
    with open(STATE / "tasks.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        recs = _load_unlocked()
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
    matches = [i for i, r in enumerate(recs) if str(r.get("id", "")).startswith(key)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"ambiguous task id prefix {key!r}")
    raise KeyError(f"task not found: {key!r}")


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
) -> dict[str, Any]:
    """Create and persist a task, emitting one token-only diag event."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("task text must be non-empty")
    if source not in SOURCES:
        raise ValueError(f"invalid source {source!r}; expected one of {SOURCES}")
    if status not in STATUSES:
        raise ValueError(f"invalid status {status!r}; expected one of {STATUSES}")
    norm_done_when = validate_done_when(done_when)
    norm_due = parse_iso(due)[0] if due is not None and str(due).strip() else None
    dw_time = done_when_time(norm_done_when)
    if norm_due is None and dw_time is not None:
        norm_due = dw_time[0]
    ts = int(time.time() if now is None else now)
    if next_check is not None:
        norm_next = parse_when(next_check)
    elif status in ACTIVE_STATUSES:
        norm_next = dw_time[1] if dw_time is not None else ts
    else:
        norm_next = None
    norm_links = parse_links(links, done_when=norm_done_when, workspaces=workspaces, mr=mr, issue=issue, chat=chat)
    init_note = note.strip() if isinstance(note, str) and note.strip() else "created"

    with _book() as recs:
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
        recs.append(task)
    _emit_diag("add", source, status)
    return dict(task)


def capture_reply(
    reply: str | None,
    *,
    default_source: str = "chat",
    chat: str | None = None,
    now: int | float | None = None,
) -> list[dict[str, Any]]:
    """Parse any hidden [task: ...] markers from a Chief reply and persist them."""
    specs = parse_markers(reply)
    if not specs:
        return []
    src_fallback = default_source if default_source in SOURCES else "chat"
    created: list[dict[str, Any]] = []
    for spec in specs:
        links = dict(spec["links"])
        if chat and not links.get("chat"):
            links["chat"] = chat
        created.append(add(
            spec["text"],
            source=spec["source"] or src_fallback,
            status=spec["status"],
            done_when=spec["done_when"],
            links=links,
            due=spec["due"],
            now=now,
        ))
    return created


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
) -> list[dict[str, Any]]:
    """List tasks (active by default unless include_all or status is given)."""
    recs = load()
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
    ev = evidence.strip() if isinstance(evidence, str) and evidence.strip() else None
    nt = note.strip() if isinstance(note, str) and note.strip() else None
    with _book() as recs:
        task = recs[_find_index(recs, task_id)]
        task["status"] = "done"
        if ev is not None:
            task["evidence"] = ev
        task["next_check"] = None
        detail = nt or ev
        hist_note = f"closed: {detail}" if detail else "closed"
        task.setdefault("history", []).append({"ts": ts, "note": hist_note})
        out = dict(task)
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
    ts = int(time.time() if now is None else now)
    nt = note.strip() if isinstance(note, str) and note.strip() else None
    with _book() as recs:
        task = recs[_find_index(recs, task_id)]
        task["status"] = status
        task["evidence"] = None
        if next_check is not None:
            task["next_check"] = parse_when(next_check)
        else:
            dw_time = done_when_time(str(task.get("done_when") or ""))
            task["next_check"] = dw_time[1] if dw_time is not None else ts
        hist_note = f"reopened: {nt}" if nt else "reopened"
        task.setdefault("history", []).append({"ts": ts, "note": hist_note})
        out = dict(task)
    _emit_diag("reopen", str(out.get("source") or "chat"), status)
    return out


def drop(
    task_id: str,
    *,
    reason: str | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """Drop a task without completing it."""
    ts = int(time.time() if now is None else now)
    rs = reason.strip() if isinstance(reason, str) and reason.strip() else None
    with _book() as recs:
        task = recs[_find_index(recs, task_id)]
        task["status"] = "dropped"
        task["next_check"] = None
        hist_note = f"dropped: {rs}" if rs else "dropped"
        task.setdefault("history", []).append({"ts": ts, "note": hist_note})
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
    clean = (text or "").strip()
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
    if task.get("evidence"):
        lines.append(f"evidence:   {task['evidence']}")
    hist = task.get("history") or []
    if hist:
        lines.append("history:")
        lines.extend(f"  - [{h.get('ts')}] {h.get('note')}" for h in hist)
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tasks.py", description="Chief's private task ledger.")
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
    p_add.add_argument("--due", help="ISO-8601 due date/time")
    p_add.add_argument("--next-check", help="Next check time (epoch or ISO-8601)")
    p_add.add_argument("--note", help="Initial history note")
    p_add.add_argument("--json", action="store_true", help="Output JSON")

    p_list = sub.add_parser("list", help="List tasks")
    p_list.add_argument("--status", choices=(*STATUSES, "all"), help="Filter by status")
    p_list.add_argument("--all", dest="include_all", action="store_true", help="Include done and dropped tasks")
    p_list.add_argument("--open", dest="only_open", action="store_true", help="Only active tasks (default)")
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
        task = add(
            args.text, source=args.source, status=args.status, done_when=args.done_when,
            links=args.links, workspaces=args.ws, mr=args.mr, issue=args.issue, chat=args.chat,
            due=args.due, next_check=args.next_check, note=args.note,
        )
        print(json.dumps(task) if args.json else f"added {_format_line(task)}")
        return 0
    if args.cmd == "list":
        rows = list_tasks(
            status=args.status, include_all=args.include_all and not args.only_open,
            source=args.source, workspace=args.ws,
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
    if args.cmd == "note":
        task = add_note(args.id, args.text, status=args.status, next_check=args.next_check)
        print(json.dumps(task) if args.json else f"noted {_format_line(task)}")
        return 0
    raise ValueError(f"unknown command: {args.cmd}")


def main(argv: list[str] | None = None) -> int:
    diag.install("tasks")
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
