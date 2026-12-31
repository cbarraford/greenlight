"""Agent transcript, pane log, and log-extras domain module."""

from __future__ import annotations

import calendar
import contextlib
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from _gl.tmux_screen import PathOwners
from agent_sessions import _codex_day_dirs, _codex_rollout_head, _parse_ts_ms, _valid_session_id
from dash_rpc.source import DashDataSource, bind_source, resolve, same_path

_AGY_ARG_KEYS = (
    "CommandLine", "Path", "AbsolutePath", "FilePath", "TargetFile", "Query", "Pattern", "Url", "Prompt",
    "command", "file_path", "path", "pattern", "url", "prompt",
)
RECENT = 300  # seconds


def _agy_home() -> Path:
    return Path(os.environ.get("AGY_HOME") or Path.home() / ".gemini/antigravity-cli")


def _agy_transcript_path(sid: str) -> Path:
    return _agy_home() / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"


def _claude_entries_ts(f: Path) -> list[tuple[str, str, int | None]]:
    out: list[tuple[str, str, int | None]] = []
    try:
        with f.open(errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                m = d.get("message") or {}
                if not isinstance(m, dict) or d.get("type") not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
                    continue
                ts = _parse_ts_ms(d.get("timestamp"))
                ct = m.get("content")
                for b in [{"type": "text", "text": ct}] if isinstance(ct, str) else ct or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text":
                        t = b.get("text") or ""
                        cmd = re.search(r"<command-name>(.*?)</command-name>", t)
                        if cmd:
                            t = cmd[1] + " " + (re.search(r"<command-args>(.*?)</command-args>", t, re.S) or ["", " "])[1]
                        elif t.lstrip().startswith("<"):  # caveats, reminders, local command output
                            continue
                        out.append(("user" if d["type"] == "user" else "assistant", t.strip(), ts))
                    elif b.get("type") == "tool_use":
                        i = b.get("input") or {}
                        if not isinstance(i, dict):
                            i = {}
                        arg = next((i[k] for k in ("command", "file_path", "pattern", "description", "url", "prompt") if i.get(k)), "")
                        out.append(("tool", f"{b.get('name')} {' '.join(str(arg).split())}", ts))
    except OSError:
        pass
    return out


def _claude_entries(f: Path) -> list[tuple[str, str]]:
    return [(r, t) for r, t, _ in _claude_entries_ts(f)]


def _codex_entries_ts(f: Path) -> list[tuple[str, str, int | None]]:
    out: list[tuple[str, str, int | None]] = []
    try:
        with f.open(errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                    p = (d.get("payload") or {}) if isinstance(d, dict) else {}
                except (ValueError, AttributeError):
                    continue
                if not isinstance(d, dict) or not isinstance(p, dict):
                    continue
                ts = _parse_ts_ms(d.get("timestamp") or p.get("timestamp"))
                if p.get("type") == "message" and p.get("role") in ("user", "assistant"):
                    for b in p.get("content") or []:
                        if not isinstance(b, dict):
                            continue
                        t = b.get("text") or ""
                        if t.strip() and not t.lstrip().startswith("<"):
                            out.append((p["role"], t.strip(), ts))
                elif p.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
                    out.append(("tool", f"{p.get('name') or 'shell'} {' '.join(str(p.get('arguments') or p.get('input') or '').split())}", ts))
    except OSError:
        pass
    return out


def _codex_entries(f: Path) -> list[tuple[str, str]]:
    return [(r, t) for r, t, _ in _codex_entries_ts(f)]


def _agy_entries_ts(f: Path) -> list[tuple[str, str, int | None]]:
    out: list[tuple[str, str, int | None]] = []
    try:
        with f.open(errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                ts = _parse_ts_ms(d.get("timestamp"))
                kind = d.get("type")
                if kind == "USER_INPUT":
                    t = str(d.get("content") or "").strip()
                    if t and not t.startswith("<"):
                        out.append(("user", t, ts))
                elif kind == "PLANNER_RESPONSE":
                    t = str(d.get("content") or "").strip()
                    if t:
                        out.append(("assistant", t, ts))
                    for tc in d.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        raw_args = tc.get("args")
                        args = raw_args if isinstance(raw_args, dict) else {}
                        arg = next((args[k] for k in _AGY_ARG_KEYS if args.get(k)), "")
                        label = f"{tc.get('name') or 'tool'} {' '.join(str(arg).split())}".strip()
                        out.append(("tool", label, ts))
    except OSError:
        pass
    return out


def _agy_entries(f: Path) -> list[tuple[str, str]]:
    return [(r, t) for r, t, _ in _agy_entries_ts(f)]


def _agy_transcript_files(path: str, cutoff: float) -> list[tuple[float, Path, str]]:
    root = _agy_home()
    db_path = root / "conversation_summaries.db"
    if not db_path.is_file():
        return []
    norm = path.rstrip("/")
    encoded_uri = Path(norm).as_uri().rstrip("/") if norm.startswith("/") else f"file://{norm}"
    want = {norm, f"file://{norm}", encoded_uri}
    out: list[tuple[float, Path, str]] = []
    try:
        db = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            rows = db.execute(
                "select conversation_id, workspace_uris from conversation_summaries "
                "where workspace_uris like ? or workspace_uris like ?",
                (f"%{norm}%", f"%{encoded_uri}%"),
            ).fetchall()
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return []
    for cid, uris_raw in rows:
        cid_s = _valid_session_id(cid)
        if not cid_s:
            continue
        try:
            uris = json.loads(uris_raw) if isinstance(uris_raw, str) else []
        except ValueError:
            uris = []
        if not any(isinstance(u, str) and (u.rstrip("/") in want or unquote(u).rstrip("/") in want) for u in uris):
            continue
        tr = _agy_transcript_path(cid_s)
        try:
            mt = tr.stat().st_mtime
            if mt > cutoff:
                out.append((mt, tr, "agy"))
        except OSError:
            pass
    return out


def _transcript_stem(path: Path, kind: str) -> str:
    if kind == "agy" and path.stem == "transcript" and len(path.parents) >= 3:
        return path.parents[2].name
    return path.stem


_ORIG_CLAUDE_ENTRIES = _claude_entries
_ORIG_CODEX_ENTRIES = _codex_entries
_ORIG_AGY_ENTRIES = _agy_entries


def _entries_with_ts(path: Path, kind: str, *, source: DashDataSource | None = None) -> list[tuple[str, str, int | None]]:
    """Call ``_claude_entries``/``_codex_entries``/``_agy_entries`` (respecting test mocks), keeping timestamps."""
    dispatch = {
        "claude": (resolve("_claude_entries", _claude_entries, source=source), _ORIG_CLAUDE_ENTRIES, _claude_entries_ts),
        "codex": (resolve("_codex_entries", _codex_entries, source=source), _ORIG_CODEX_ENTRIES, _codex_entries_ts),
        "agy": (resolve("_agy_entries", _agy_entries, source=source), _ORIG_AGY_ENTRIES, _agy_entries_ts),
    }
    fn, orig, base_fn = dispatch.get(kind, dispatch["claude"])
    if fn is orig:
        return base_fn(path)
    return [(r, t, None) for r, t in fn(path)]


def _entry_dict(stem: str, n: int, role: str, text: str, kind: str, ts: int | None) -> dict[str, Any]:
    d: dict[str, Any] = {"id": f"{stem}:{n}", "role": role, "text": text[:8000], "kind": kind}
    if ts is not None:
        d["ts"] = ts
    return d


def _claude_transcript_files(path: str) -> list[tuple[float, Path, str]]:
    import ade_common  # noqa: PLC0415

    fs: list[tuple[float, Path, str]] = []
    for f in ade_common.claude_transcripts(path):
        with contextlib.suppress(OSError):
            fs.append((f.stat().st_mtime, f, "claude"))
    return fs


def _codex_transcript_files(path: str, cutoff: float, *, sid: str | None = None) -> list[tuple[float, Path, str]]:
    import subscriptions  # noqa: PLC0415

    fs: list[tuple[float, Path, str]] = []
    codex_days = [d for root in subscriptions.transcripts("codex") for d in _codex_day_dirs(root, cutoff, prune=False)]
    want_path = path.rstrip("/") or "/"
    suffix = f"-{sid}.jsonl" if sid else None
    for day_dir in codex_days:  # by file mtime, below: a resumed rollout's day dir is old
        try:
            ents = list(os.scandir(day_dir))
        except OSError:
            continue
        for ent in ents:
            if not (ent.name.startswith("rollout-") and ent.name.endswith(".jsonl") and ent.is_file()):
                continue
            if suffix is not None and not ent.name.endswith(suffix):
                continue
            try:
                st = ent.stat()
            except OSError:
                continue
            if st.st_mtime <= cutoff or st.st_size <= 0:
                continue
            ep = Path(ent.path)
            cwd, _, head_sid = _codex_rollout_head(ep, st.st_ino, st.st_size, subagents=True)
            if cwd == want_path and (sid is None or head_sid == sid):
                fs.append((st.st_mtime, ep, "codex"))
    return fs


def _direct_session_files(path: str, kind: str, sid: str) -> list[tuple[Path, str]]:
    """Look up a known session transcript directly without scanning other harnesses or unrelated sessions."""
    sid_s = _valid_session_id(sid)
    if not sid_s:
        return []
    if kind == "claude":
        import ade_common  # noqa: PLC0415

        folder = ade_common.project_folder(path)
        found: list[tuple[float, Path]] = []
        for root in ade_common.claude_projects():
            cand = root / folder / f"{sid_s}.jsonl"
            with contextlib.suppress(OSError):
                st = cand.stat()
                if stat.S_ISREG(st.st_mode):
                    found.append((st.st_mtime, cand))
        found.sort(key=lambda x: x[0], reverse=True)
        return [(f, "claude") for _, f in found]
    if kind == "agy":
        tr = _agy_transcript_path(sid_s)
        with contextlib.suppress(OSError):
            if tr.is_file():
                return [(tr, "agy")]
        return []
    if kind == "codex":
        cutoff = time.time() - 30 * 86400
        found_codex = _codex_transcript_files(path, cutoff, sid=sid_s)
        found_codex.sort(key=lambda x: x[0], reverse=True)
        return [(f, k) for _, f, k in found_codex]
    return []


def transcript_files(path: str, kind: str | None = None) -> list[tuple[Path, str]]:
    """Every agent session that ran in ``path``, newest first: Claude Code transcripts, Codex rollouts, and agy transcripts."""
    fs: list[tuple[float, Path, str]] = []
    if kind in (None, "claude"):
        fs.extend(_claude_transcript_files(path))
    cutoff = time.time() - 30 * 86400
    if kind in (None, "codex"):
        fs.extend(_codex_transcript_files(path, cutoff))
    if kind in (None, "agy"):
        fs.extend(_agy_transcript_files(path, cutoff))
    return [(f, k) for _, f, k in sorted(fs, key=lambda x: x[0], reverse=True)[:40]]


_ORIG_TRANSCRIPT_FILES = transcript_files
TRANSCRIPT_KINDS = frozenset({"claude", "codex", "agy"})


_STAMP = re.compile(rb'"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)[\d.]*(?:Z|\+00:00)"')


def busy_string(path: str, t0: float, t1: float) -> str:
    """How busy an agent's run in ``path`` was: ten digits from its start to its end, 9 its busiest tenth and 0 a silent one.

    Counted from the times its transcript lines carry; "" when they say too little to tell.
    """
    if t1 - t0 < 60 or not Path(path).is_dir():
        return ""
    bins = [0] * 10
    try:
        for f, _ in transcript_files(path):
            st = f.stat()
            if st.st_mtime < t0:
                break  # newest first
            with f.open("rb") as fh:
                fh.seek(max(0, st.st_size - (8 << 20)))  # ponytail: the last 8 MB; a run that writes more reads quiet at its start
                for m in _STAMP.finditer(fh.read()):
                    t = calendar.timegm(time.strptime(m[1].decode(), "%Y-%m-%dT%H:%M:%S"))
                    if t0 <= t < t1:
                        bins[min(9, int((t - t0) / (t1 - t0) * 10))] += 1
    except (OSError, ValueError):
        return ""
    return "" if sum(bins) < 10 else "".join(str(math.ceil(9 * n / max(bins))) for n in bins)


def _transcript_id(f: Path, kind: str) -> str | None:
    if kind == "codex":
        with contextlib.suppress(OSError):
            st = f.stat()
            return _codex_rollout_head(f, st.st_ino, st.st_size)[2]
        return None
    return _transcript_stem(f, kind)


def last_said(
    path: str,
    limit: int | None = 700,
    *,
    kind: str | None = None,
    sid: str | None = None,
    source: DashDataSource | None = None,
) -> str:
    """The last reply of the newest matching agent session in ``path``, as plain text.

    When ``kind`` or ``sid`` is given, only matching harness/session transcripts are read.
    When ``limit`` is ``None`` or ``<= 0``, returns the whole reply (all paragraphs) without slicing.
    Otherwise keeps whole trailing paragraphs within ``limit`` characters.
    """
    if kind and kind not in TRANSCRIPT_KINDS:
        return ""
    files_fn = resolve("transcript_files", transcript_files, source=source)
    fs: list[tuple[Path, str]] = []
    if kind in ("claude", "codex") and sid and files_fn is _ORIG_TRANSCRIPT_FILES:
        fs = _direct_session_files(path, kind, sid)
    elif kind == "agy" and sid and files_fn is _ORIG_TRANSCRIPT_FILES:
        cutoff = time.time() - 30 * 86400
        fs = [
            (f, k)
            for _, f, k in sorted(_agy_transcript_files(path, cutoff), key=lambda x: x[0], reverse=True)
            if _transcript_id(f, k) == sid
        ]
    else:
        if files_fn is _ORIG_TRANSCRIPT_FILES:
            raw_files = transcript_files(path, kind=kind)
        else:
            try:
                raw_files = files_fn(path, kind=kind)
            except TypeError:
                raw_files = files_fn(path)
        fs = [
            (f, k)
            for f, k in raw_files
            if (not kind or k == kind) and (not sid or _transcript_id(f, k) == sid)
        ]
    for f, k in fs[:1]:
        said = next((t for role, t, _ in reversed(_entries_with_ts(f, k, source=source)) if role == "assistant"), "")
        said = re.sub(r"\[([^\]\n]+)\]\([^)\s]+\)", r"\1", re.sub(r"```\w*|\*\*|`", "", said))
        paras = [p.strip() for p in re.split(r"\n\s*\n", re.sub(r"\s*\bNext: none\.?\s*$", "", said, flags=re.I)) if p.strip()]
        if not paras:
            return ""
        if limit is None or limit <= 0:
            return "\n\n".join(paras)
        out = paras.pop()
        while paras and len(out) + len(paras[-1]) + 2 <= limit:
            out = paras.pop() + "\n\n" + out
        return out if len(out) <= limit else "…" + out[-(limit - 1):]
    return ""


def _agent_pane_sessions(path: str, live_panes: list[dict[str, Any]], worktree_paths: list[str] | None) -> set[str]:
    """Tmux sessions in ``path`` known to run an agent (last_agent record or active agent pane)."""
    import last_agent  # noqa: PLC0415

    out: set[str] = set()
    with contextlib.suppress(Exception):
        rec = last_agent.load().get(path)
        if isinstance(rec, dict) and rec.get("session"):
            out.add(str(rec["session"]))
    try:
        import ade_basement  # noqa: PLC0415
    except Exception:
        return out
    all_cmds = {c for cmds in last_agent.CMDS.values() for c in cmds}
    owners = PathOwners.literal(worktree_paths) if worktree_paths and live_panes else None
    for p in live_panes:
        s = p.get("session") or ""
        if not s:
            continue
        owner = owners.find(p.get("cwd") or "") if owners else path
        if owner != path:
            continue
        if ade_basement.state(p.get("title") or "") or last_agent.cmd(p) in all_cmds:
            out.add(s)
    return out


def _pane_transcript(
    path: str | None,
    before: str | None = None,
    limit: int = 120,
    worktree_paths: list[str] | None = None,
) -> dict[str, Any] | None:
    """Read recorded tmux pane log for an agent session in ``path``, else None."""
    if not path:
        return None
    try:
        import ade_basement  # noqa: PLC0415
        import pane_log  # noqa: PLC0415

        if before and not pane_log.CURSOR_RE.fullmatch(before):
            return None
        try:
            live_panes = ade_basement.panes(cmd=True)
        except Exception:
            live_panes = []
        agent_sessions = _agent_pane_sessions(path, live_panes, worktree_paths)
        res = pane_log.read_workspace(
            path,
            live_panes=live_panes,
            before=before,
            limit=limit,
            worktree_paths=worktree_paths,
            agent_sessions=agent_sessions,
        )
        if res:
            return res
        fallback = pane_log.read_workspace(
            path,
            live_panes=live_panes,
            before=before,
            limit=limit,
            worktree_paths=worktree_paths,
        )
        if fallback and (before or fallback.get("tool")):
            return fallback
        return None
    except Exception:
        return None


def _default_live_agents() -> dict[str, Any]:
    from dash_rpc.snapshot import live_agents  # noqa: PLC0415

    return live_agents()


def _default_tree_diff(path: str, mode: str) -> dict[str, Any]:
    from dash_rpc.trees import tree_diff  # noqa: PLC0415

    return tree_diff(path, mode)


def _find_live_ws(agents_map: dict[str, Any], name: str, path: str | None = None) -> dict[str, Any] | None:
    matches = [
        w
        for w, _ in agents_map.values()
        if w["displayName"] == name and (not path or same_path(w.get("path"), path))
    ]
    if len(matches) > 1:
        raise ValueError(f"ambiguous workspace {name!r}: pass --path")
    return matches[0] if matches else None


def transcript(
    name: str,
    before: str | None = None,
    limit: int = 60,
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """A page of the agent's log in the workspace, oldest first, ending just before ``before`` ("<stem>:<index>")."""
    agents_map = resolve("live_agents", _default_live_agents, source=source)()
    files_fn = resolve("transcript_files", transcript_files, source=source)
    try:
        w = _find_live_ws(agents_map, name, path)
    except ValueError as e:
        return {"error": str(e), "before": before}
    if not w:
        return {"error": f"no workspace {name}", "before": before}
    all_paths = [ww["path"] for ww, _ in agents_map.values() if ww.get("path")]
    if pane := _pane_transcript(w.get("path"), before=before, limit=max(limit, 120), worktree_paths=all_paths):
        if pane.get("more") is None and (older_files := files_fn(w["path"])):
            pane["more"] = f"{_transcript_stem(*older_files[0])}:999999999"
        return pane
    files = files_fn(w["path"])
    f, i = 0, None
    if before:
        stem, _, idx = before.rpartition(":")
        f = next((n for n, (x, k) in enumerate(files) if _transcript_stem(x, k) == stem), len(files))
        i = int(idx)
    page: list[dict[str, Any]] = []
    last_ts = None
    while f < len(files) and len(page) < limit:
        fpath, kind = files[f]
        st = _transcript_stem(fpath, kind)
        es = _entries_with_ts(fpath, kind, source=source)
        i = len(es) if i is None else min(i, len(es))
        take = max(0, i - (limit - len(page)))
        page[:0] = [_entry_dict(st, n, r, t, kind, ts) for n, (r, t, ts) in enumerate(es[take:i], take)]
        if last_ts is None:
            last_ts = next((ts for _, _, ts in reversed(es) if ts is not None), None)
        if take == 0:
            page.insert(
                0,
                {
                    "id": f"{st}:start",
                    "role": "sep",
                    "text": f"{kind} session · {time.strftime('%b %-d %H:%M', time.localtime(fpath.stat().st_ctime))}",
                },
            )
            f, i = f + 1, None
        else:
            i = take
            break
    more = f"{_transcript_stem(*files[f])}:{999999999 if i is None else i}" if f < len(files) else None
    recent = [] if before else [
        _entry_dict(_transcript_stem(fpath, kind), n, r, t, kind, ts)
        for fpath, kind in files[1:]
        if time.time() - fpath.stat().st_mtime < RECENT
        for es in [_entries_with_ts(fpath, kind, source=source)]
        for n, (r, t, ts) in enumerate(es[-20:], max(0, len(es) - 20))
    ]
    if last_ts is None and files:
        with contextlib.suppress(OSError):
            last_ts = int(files[0][0].stat().st_mtime * 1000)
    return {
        "entries": page,
        "more": more,
        "before": before,
        "recent": recent,
        "source": "transcript",
        "last_output_ts": last_ts,
    }


def _ws_path(name: str, *, path: str | None = None, source: DashDataSource | None = None) -> str | None:
    agents_map = resolve("live_agents", _default_live_agents, source=source)()
    w = _find_live_ws(agents_map, name, path)
    return w.get("path") if w else None


def log_extras(name: str, *, path: str | None = None, source: DashDataSource | None = None) -> dict[str, Any]:
    """All output's side data: the sessions' usage and the files touched (what the branch changes, uncommitted included)."""
    import log_view  # noqa: PLC0415

    with bind_source(source):
        ws_path_fn = resolve("_ws_path", _ws_path, source=source)
        files_fn = resolve("transcript_files", transcript_files, source=source)
        diff_fn = resolve("tree_diff", _default_tree_diff, source=source)
        try:
            ws_path = ws_path_fn(name, path=path) if path else ws_path_fn(name)
        except ValueError as e:
            return {"error": str(e)}
        if not ws_path:
            return {"error": f"no workspace {name}"}
        files = files_fn(ws_path)
        subs = [(f, "claude-sub") for x, k in files if k == "claude" for f in (x.with_suffix("") / "subagents").glob("*.jsonl")]
        out: dict[str, Any] = {"usage": log_view.usage(files + subs)}
        try:
            d = diff_fn(ws_path, "branch")
            if d.get("error"):  # no trunk to compare with: what's uncommitted
                d = diff_fn(ws_path, "head")
        except (OSError, subprocess.SubprocessError) as e:
            d = {"error": str(e)[:200]}
        out["files"] = d
        return out
