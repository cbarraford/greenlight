"""Interactive terminal menu parsing, ``ask_user``, ``answer``, and ``answer_batch`` domain module."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import ade_common
from _gl.state_io import write_json_atomic as _write_json
from agent_sessions import _codex_rollout_head, _explicit_session_id, _valid_session_id
from dash_rpc.source import DashDataSource, _load_last_json, dash_dir, resolve, safe
from dash_rpc.transcripts import _agy_transcript_path, _transcript_stem, transcript_files
from prompt_store import _strip_ctrl

MENU_RE = re.compile(r"^\s*(?:[❯›●▸>]\s*)?(\d)\.\s+(\S.*)$")
MENU_KEY_RE = re.compile(r"\d")  # what an option click sends: its digit, nothing else
KEY_HINT_RE = re.compile(r"(?:press\s+)?(?:shift\+tab|ctrl\+\w|esc|tab|enter|↑/↓)\s+to\s", re.I)
TYPE_RE = re.compile(r"type something(?: else)?\.?", re.I)
CHAT_RE = re.compile(r"chat about (?:this|it)\.?", re.I)
_PICKER_FOOT_PREFIXES = ("─", "enter to select", "enter continue", "↑/↓ navigate", "press enter to", "esc to cancel")
PENDING_TAIL = 4 << 20  # bytes of a transcript read for its pending question

_PANE_BOX_RULE_RE = re.compile(r"^\s*[│┃╭╮╰╯─━═╌┄┈]{3,}\s*$")
_PANE_FOOTER_RE = re.compile(
    r"^\s*(?:⏵⏵\s+|(?:esc|enter|tab|ctrl\+\w|shift\+tab)\s+(?:to\s+|for\s+)|\?\s+for\s+shortcuts\b|.*\(shift\+tab to cycle\)\s*$)",
    re.I,
)
_PANE_COMPOSER_RE = re.compile(r"^\s*[❯›>](?:\s+(.*))?$")
_PANE_TOOL_RE = re.compile(
    r"^\s*(?:[⎿└├]|[•●⏺]\s+(?:Edited|Updated|Created|Deleted|Wrote|Executed|Searched|Listed|Viewed|Ran|Running|Read|Explored|Called)\b|[●⏺]\s+\w+\()"
)
_PANE_USER_RE = re.compile(r"^(?:\s*[❯›](?:\s|$)|>\s+\S)")
_PANE_ASSISTANT_MARK_RE = re.compile(r"^([⏺•])\s+(\S.*)")

TABS_RE = ade_common.TABS_RE
_on_screen = ade_common.on_screen


def _default_live_agents() -> dict[str, Any]:
    from dash_rpc.snapshot import live_agents  # noqa: PLC0415

    return live_agents()


def _default_scan_of(wid: str) -> dict[str, Any]:
    from dash_rpc.snapshot import _scan_of  # noqa: PLC0415

    return _scan_of(wid)


def _default_ask(prompt: str, model: Any, effort: str, fallbacks: Any = None, slot: str | None = None) -> str:
    from dash_rpc.page_design import ask  # noqa: PLC0415

    return ask(prompt, model, effort, fallbacks=fallbacks, slot=slot)


def _shared_name(name: str) -> str:
    return f"more than one workspace here is named {name}; answer it in its workspace"


def _is_ws(w: dict[str, Any], name: str, path: str | None, key: str = "displayName") -> bool:
    """The workspace meant: two repos can each have one of this name, so its path decides when the caller knows it."""
    return bool(w.get(key) == name and (not path or w.get("path") == path))


def _waiting_term_fast_native(
    name: str,
    wid: str | None,
    path: str | None = None,
    *,
    source: DashDataSource | None = None,
) -> tuple[Any, Any, Any] | str | None:
    """Single-workspace native lookup via last.json + ade_basement.scan_worktrees; an error string when two workspaces share the name."""
    import greenlight  # noqa: PLC0415

    load_fn = resolve("_load_last_json", _load_last_json, source=source)
    try:
        rows = (load_fn(copy_data=False) or {}).get("rows")
    except (OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    hits = [r.get("path") for r in rows if isinstance(r, dict) and (r.get("id") == wid if wid else _is_ws(r, name, path, "name"))]
    paths = list(dict.fromkeys(p for p in hits if isinstance(p, str) and p and os.path.isdir(p)))
    if not paths:
        return None
    if len(paths) > 1:
        return _shared_name(name)
    path = paths[0]
    try:
        bm = importlib.import_module("ade_basement")
        wts, terms = bm.scan_worktrees(path)
    except Exception:
        return None
    w = next((x for x in wts if x.get("worktreeId") == path or x.get("path") == path), None)
    if not w:
        return None
    return w, greenlight.primary_agent(w.get("agents")), terms


def waiting_term(
    name: str,
    done_ok: bool = False,
    *,
    wid: str | None = None,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> str | tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]]:
    """``(worktree, agent, terminal handle, terminal read)`` for the workspace's waiting agent, or an error string."""
    import greenlight  # noqa: PLC0415
    from dashboard_rows import live_state  # noqa: PLC0415

    fast = _waiting_term_fast_native(name, wid, path, source=source)
    if isinstance(fast, str):
        return fast
    if fast is not None:
        w, ag, all_terms = fast
    else:
        live = resolve("live_agents", _default_live_agents, source=source)()
        if wid:
            w, ag = live.get(wid) or (None, None)
        else:
            named = [(w, ag) for w, ag in live.values() if _is_ws(w, name, path)]
            if len(named) > 1:
                return _shared_name(name)
            w, ag = named[0] if named else (None, None)
        all_terms = None
    if not w:
        return f"no workspace {name}"
    state = (ag or {}).get("state")
    if ag and state == "working" and ag.get("shells"):
        row = resolve("_scan_of", _default_scan_of, source=source)(w["worktreeId"])
        state = live_state(row.get("agent") if isinstance(row.get("agent"), dict) else {}, ag, w)
    if state != "waiting" and not (done_ok and state == "done"):
        return "its agent isn't waiting on you any more"
    pane = (ag or {}).get("paneKey")
    term_list = all_terms if all_terms is not None else greenlight.orca("terminal", "list", "--limit", "10000")["terminals"]
    terms = [
        t
        for t in term_list
        if t.get("worktreeId") == w["worktreeId"]
        and (f'{t.get("tabId")}:{t.get("leafId")}' == pane if pane else t.get("agentIdentity"))
    ]
    if not terms:
        return "no terminal found for its waiting agent"
    h = max(terms, key=lambda t: t.get("lastOutputAt") or 0)["handle"]
    return w, ag, h, greenlight.orca("terminal", "read", "--terminal", h, "--limit", "60")["terminal"]


def menu(tail: list[Any]) -> list[tuple[str, str]]:
    """An agent question menu on screen: ``[(digit, label)]``, or ``[]`` when waiting at its normal prompt."""
    lines = [str(x).rstrip() for x in tail][-30:]

    def composer(x: str) -> bool:
        return bool(
            re.fullmatch(r"(?:[│┃|]\s*)?[❯›>](?:\s*[│┃|])?", x.strip())
            or re.match(r"^[❯›>]\s*(?!\d\.)\S", x.strip())
        )

    last = max((i for i, x in enumerate(lines) if MENU_RE.match(x)), default=-1)
    if any(composer(x) for x in lines[last + 1 :]):
        return []
    start = max((i + 1 for i, x in enumerate(lines[:last]) if composer(x) or ade_common.AGY_FOOT_RE.match(x)), default=0)
    w = rule_width(tail)
    opts = [
        (m[1], m[2].strip() + (" " + lines[i + 1].strip() if wraps(lines, i, w) else ""))
        for i, x in enumerate(lines)
        if i >= start and (m := MENU_RE.match(x))
    ]
    return opts if len(opts) >= 2 else []


def rule_width(tail: list[Any]) -> int:
    """The pane's text width, as the picker's last rule spans it."""
    lines = [str(x).rstrip() for x in tail]
    j = max((i for i, s in enumerate(lines) if is_rule(s)), default=-1)
    if j < 0:
        return max(map(len, lines), default=0)
    return len(lines[j]) if len(lines[j]) >= max(map(len, lines[j:])) else 0


def is_rule(s: Any) -> bool:
    return set(str(s).strip()) == {"─"}


def wraps(lines: list[str], i: int, width: int) -> bool:
    nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
    return bool(
        width
        and nxt
        and lines[i + 1][:1].isspace()
        and not MENU_RE.match(lines[i + 1])
        and not is_rule(nxt)
        and len(lines[i]) + 1 + len(nxt.split()[0]) > width
    )


def chat_key(opts: list[tuple[str, str]]) -> str | None:
    """The digit of the picker's "Chat about this" entry, else None."""
    return next((k for k, label in opts if CHAT_RE.fullmatch(label.strip())), None)


def picker(tail: list[Any]) -> tuple[str, dict[str, str]]:
    """The on-screen question above a menu and each option's description: ``(question, {digit: detail})``."""
    lines = [str(x).rstrip() for x in tail][-30:]
    q: list[str] = []
    details: dict[str, str] = {}
    cur, opts, top, w = None, False, False, rule_width(tail)
    for i, x in enumerate(lines):
        if (i and MENU_RE.match(lines[i - 1]) and wraps(lines, i - 1, w)) or KEY_HINT_RE.match(x.strip()):
            continue
        if x.lstrip().startswith(("☐", "Ask · ")) or TABS_RE.match(x) or (not opts and x.lstrip().startswith("─")):
            q, details, cur, opts, top = [], {}, None, False, not x.lstrip().startswith("─")
        elif m := MENU_RE.match(x):
            cur, opts = m[1], True
        elif not opts and x.strip() and (top or x.startswith("│")):
            q.append(x.strip().removeprefix("│").strip())
        elif not x.strip() or x.lstrip().lower().startswith(_PICKER_FOOT_PREFIXES):
            cur = None if x.strip() else cur
        elif cur and x[:1].isspace() and x.strip():
            details[cur] = (details.get(cur, "") + " " + x.strip()).strip()
    return " ".join(q), details


def _live_ask(ag: dict[str, Any], tail: list[Any]) -> dict[str, Any] | None:
    live = ade_common.prompt_ask(tail)
    cached = ag.get("asking") if isinstance(ag.get("asking"), dict) else None
    ask = live or (cached if cached and cached.get("kind") != "hooks" else None)
    if ag.get("state") == "done":
        return ask if isinstance(ask, dict) and ask.get("kind") == "trust" or live and live["kind"] == "question" else None
    return ask


MOVED_ON = {"error": "the agent is asking something else now; check it before you answer", "moved": True}  # moved: the page fetches what it asks now


def seen_key(ag: dict[str, Any], tail: list[Any]) -> str:
    """What the agent asks on its screen, as a token: the sheet gets it with the question and sends it back with the answer, so "1. Yes"
    to one command never approves the next. "none" when nothing is shown. Spaces don't count: a resize rewraps the same words."""
    if q := ade_common.agy_question(tail):
        shown: Any = [q["index"], q["question"], q["options"]]
    elif opts := [] if ag.get("state") == "done" else menu(tail):
        ask = ade_common.prompt_ask(tail) or {}
        shown = [ask.get("text"), ask.get("cmd"), picker(tail)[0], opts]
    elif prompt_q := (ag.get("lastAssistantMessage") or ag.get("said") or "").strip():
        shown = ["prompt", prompt_q[-4000:]]
    else:
        return "none"
    return hashlib.sha1("".join(json.dumps(shown, ensure_ascii=False).split()).encode()).hexdigest()[:12]


def _hooks_key(ask: dict[str, Any], digit: int, handle: str, started: Any, tail: list[Any]) -> str:
    identity = json.dumps([handle, started, tail, ask.get("text"), ask.get("count"), ask.get("options")], ensure_ascii=True)
    return f"hooks:{hashlib.sha1(identity.encode()).hexdigest()[:12]}:{digit}"


def _ask_user_menu(
    name: str,
    ag: dict[str, Any],
    tail: list[Any],
    opts: list[tuple[str, str]],
    qs: list[dict[str, Any]],
    *,
    plan: bool,
    hooks: bool,
    ask_q: str,
    fallback: str,
    q: str,
) -> dict[str, Any]:
    pq, det = ("", {}) if hooks else picker(tail)
    if ag.get("agentType") == "codex" and qs:
        question, opts, details = _codex_labels(opts, qs, tail)
        pq = question or pq
        det.update(details)
    key = chat_key(opts)
    chat = key if ag.get("stateStartedAt") and "lastAssistantMessage" in ag else None
    return {
        "name": name,
        "question": (ask_q if plan or hooks else pq or ask_q or fallback or q)[-4000:],
        "kind": "menu",
        "chat": chat,
        "said": q[-4000:] if chat else "",
        "questions": qs,
        "options": [{"key": k, "label": label[:200], "detail": det.get(k, "")[:400]} for k, label in opts if not TYPE_RE.fullmatch(label) and k != key],
    }


def _ask_user_suggest(
    name: str,
    q: str,
    ask_q: str,
    model: str | None,
    effort: str,
    fallbacks: Any,
    suggest: bool,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    cache = dash_dir(source=source) / "ask" / f"{safe(name)}.json"
    key = hashlib.sha1(q.encode()).hexdigest()[:12]
    try:
        c = json.loads(cache.read_text())
        if c.get("key") == key:
            return c["out"]
    except (OSError, ValueError):
        pass
    out: dict[str, Any] = {"name": name, "question": (q or ask_q)[-4000:], "kind": "prompt", "options": []}
    if not suggest:
        return {**out, "suggest": bool(q)}
    try:
        ask_fn = resolve("ask", _default_ask, source=source)
        raw = ask_fn(
            "A coding agent ended its turn with this message to the developer. If it asks the developer to choose or confirm "
            "something, list up to 3 short replies (each under 12 words, in the developer's voice) that answer it. "
            "If it asks nothing answerable that way, return []. Return ONLY a JSON array of strings.\n\n" + q[-6000:],
            model,
            effort,
            fallbacks=fallbacks,
            slot="page",
        )
        m = re.search(r"\[.*\]", raw, re.S)
        out["options"] = [{"key": "", "label": str(o)[:200]} for o in (json.loads(m[0]) if m else []) if str(o).strip()][:3]
        _write_json(cache, {"key": key, "out": out})
    except Exception:
        pass
    return out


def ask_user(
    name: str,
    model: str | None = None,
    effort: str = "low",
    fallbacks: Any = None,
    suggest: bool = False,
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """The waiting agent's question for the answer sheet, and `seen` to send back with the answer."""
    wt_fn = resolve("waiting_term", waiting_term, source=source)
    t = wt_fn(name, done_ok=True, **({"path": path} if path else {}))
    if isinstance(t, str):
        return {"name": name, "error": t}
    out = _ask_sheet(name, t, model, effort, fallbacks, suggest, source=source)
    return out if out["kind"] == "trust" else {**out, "seen": seen_key(t[1], t[3].get("tail") or [])}


def _ask_sheet(
    name: str,
    t: tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]],
    model: str | None,
    effort: str,
    fallbacks: Any,
    suggest: bool,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    w, ag, h, rd = t
    q = (ag.get("lastAssistantMessage") or ag.get("said") or "").strip()
    tail = rd.get("tail") or []
    asking = _live_ask(ag, tail)
    ask_q = ade_common.format_prompt_text(asking)
    if isinstance(asking, dict) and asking.get("kind") == "trust":
        return {"name": name, "question": (ask_q or q)[-4000:], "kind": "trust", "options": []}
    if sheet := _agy_sheet(name, w, ag, tail, source=source):
        return sheet
    if ag.get("state") == "done":
        return {"name": name, "question": q[-4000:], "kind": "prompt", "options": []}
    plan = isinstance(asking, dict) and asking.get("kind") == "plan"
    hooks = isinstance(asking, dict) and asking.get("kind") == "hooks" and asking.get("options") == list(ade_common.HOOK_OPTIONS)
    if plan:
        i = max((i for i, x in enumerate(tail) if (m := MENU_RE.match(ade_common.plain(str(x)))) and m[1] == "1"), default=0)
        tail = ["─" * rule_width(tail)] + tail[i:]
    started = ag.get("stateStartedAt")
    opts = (
        [(_hooks_key(asking, i, h, started, tail), label) for i, label in enumerate(asking["options"], 1)]
        if hooks and started and isinstance(asking, dict)
        else ([] if hooks else menu(tail))
    )
    qs = _workspace_questions(w, ag, tail, asking, source=source)
    fallback = (qs[0]["question"] if qs else "") or _pane_question(tail)
    if opts:
        return _ask_user_menu(name, ag, tail, opts, qs, plan=plan, hooks=hooks, ask_q=ask_q, fallback=fallback, q=q)
    if qs:
        return {"name": name, "question": fallback[-4000:], "questions": qs, "kind": "prompt", "options": []}
    if ask_q or not q:
        return {"name": name, "question": (ask_q or q or fallback)[-4000:], "kind": "prompt", "options": []}
    return _ask_user_suggest(name, q, ask_q, model, effort, fallbacks, suggest, source=source)


def _tail_lines(fh: Any, *, source: DashDataSource | None = None) -> list[str]:
    """The lines in the last ``PENDING_TAIL`` bytes of an open file; a line cut by the seek is dropped."""
    tail_bytes = resolve("PENDING_TAIL", PENDING_TAIL, source=source)
    size = fh.seek(0, os.SEEK_END)
    fh.seek(max(0, size - tail_bytes))
    lines = [x.decode("utf-8", "replace").rstrip("\r") for x in fh.read().split(b"\n")]
    lines = lines[1:] if size > tail_bytes else lines
    return [x for x in lines if x]


def _claude_pending_questions(f: Path, *, source: DashDataSource | None = None) -> list[dict[str, Any]] | None:
    try:
        with f.open("rb") as fh:
            pend = ade_common.claude_scan(_tail_lines(fh, source=source))[0]
    except OSError:
        return None
    qs = ((pend or {}).get("input") or {}).get("questions")
    return qs if isinstance(qs, list) and qs else None


def _agy_pending_questions(f: Path, *, source: DashDataSource | None = None) -> list[dict[str, Any]] | None:
    pend = None
    try:
        with f.open("rb") as fh:
            for line in _tail_lines(fh, source=source):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                kind = d.get("type")
                if kind in ("USER_INPUT", "GENERIC"):
                    pend = None
                elif kind == "PLANNER_RESPONSE":
                    asked = next(
                        (tc for tc in (d.get("tool_calls") or []) if isinstance(tc, dict) and tc.get("name") == "ask_question"),
                        None,
                    )
                    args = asked.get("args") if asked else None
                    raw_qs = args.get("questions") if isinstance(args, dict) else None
                    if isinstance(raw_qs, str):
                        try:
                            raw_qs = json.loads(raw_qs)
                        except ValueError:
                            raw_qs = None
                    pend = (
                        [
                            {**q, "multiSelect": True} if isinstance(q, dict) and q.get("is_multi_select") is True else q
                            for q in raw_qs
                        ]
                        if isinstance(raw_qs, list)
                        else None
                    )
    except OSError:
        return None
    return pend if isinstance(pend, list) and pend else None


def _codex_pending_questions(f: Path, *, source: DashDataSource | None = None) -> list[dict[str, Any]] | None:
    """A rollout pairs ``request_user_input`` with its own ``function_call_output`` by ``call_id``."""
    try:
        with f.open("rb") as fh:
            lines = _tail_lines(fh, source=source)
    except OSError:
        return None
    pending = None
    for line in lines:
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            item = json.loads(line).get("payload") or {}
            kind = item.get("type")
            if kind == "function_call" and item.get("name") == "request_user_input":
                pending = item
            elif kind in ("turn_aborted", "task_complete", "task_started", "user_message") or (
                kind == "function_call_output" and pending and item.get("call_id") == pending.get("call_id")
            ):
                pending = None
    if pending:
        args = pending.get("arguments")
        with contextlib.suppress(ValueError, AttributeError):
            data = json.loads(args) if isinstance(args, str) else args
            return data.get("questions") if isinstance(data, dict) else None
    return None


def _transcript_id(f: Path, kind: str) -> str | None:
    if kind == "codex":
        with contextlib.suppress(OSError):
            st = f.stat()
            return _codex_rollout_head(f, st.st_ino, st.st_size)[2]
        return None
    return _transcript_stem(f, kind)


def pending_questions(
    path: str | None,
    agent_type: str | None = None,
    sid: str | None = None,
    *,
    source: DashDataSource | None = None,
) -> list[dict[str, Any]] | None:
    """Only the waiting pane's harness and, when known, its exact conversation."""
    import greenlight  # noqa: PLC0415

    readers = {
        "claude": resolve("_claude_pending_questions", _claude_pending_questions, source=source),
        "agy": resolve("_agy_pending_questions", _agy_pending_questions, source=source),
        "codex": resolve("_codex_pending_questions", _codex_pending_questions, source=source),
    }
    want = greenlight.canonical_agent(agent_type) if agent_type else None
    if not path or (want and want not in readers):
        return None
    files_fn = resolve("transcript_files", transcript_files, source=source)
    fs = [
        (f, kind)
        for f, kind in files_fn(path)
        if kind in readers and (not want or kind == want) and (not sid or _transcript_id(f, kind) == sid)
    ]
    if want == "agy" and not fs and (sid_s := _valid_session_id(sid)):
        fs = [(_agy_transcript_path(sid_s), "agy")]
    for f, kind in fs[:5]:
        qs = readers[kind](f)
        if isinstance(qs, list) and qs and all(isinstance(q, dict) and isinstance(q.get("question"), str) for q in qs):
            return qs
    return None


def _workspace_questions(
    w: dict[str, Any],
    ag: dict[str, Any],
    tail: list[Any],
    asking: dict[str, Any] | None,
    *,
    source: DashDataSource | None = None,
) -> list[dict[str, Any]]:
    if asking and asking.get("kind") != "question":
        return []
    pq_fn = resolve("pending_questions", pending_questions, source=source)
    qs = pq_fn(ag.get("sessionCwd") or w.get("path"), ag.get("agentType"), _explicit_session_id(ag))
    return qs if _on_screen(qs, tail) else []


def _same_text(a: str, b: str) -> bool:
    a, b = ("".join(x.split()) for x in (a, b))
    return bool(a and b) and (a == b or min(len(a), len(b)) >= 200 and (a.startswith(b) or b.startswith(a)))


def _agy_live(
    w: dict[str, Any],
    ag: dict[str, Any],
    tail: list[Any],
    *,
    source: DashDataSource | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    agy = ade_common.agy_question(tail)
    if not agy:
        return None, []
    pq_fn = resolve("pending_questions", pending_questions, source=source)
    qs = pq_fn(ag.get("sessionCwd") or w.get("path"), ag.get("agentType"), _explicit_session_id(ag)) or []
    if qs and len(qs) == agy["total"] and _same_text(qs[agy["index"] - 1]["question"], agy["question"]):
        qs = qs[agy["index"] - 1 :]
        opts = [o if isinstance(o, str) else "" for o in qs[0].get("options") or []]
        if len(opts) == len(agy["options"]) and all(_same_text(o, v) for o, (_, v) in zip(opts, agy["options"], strict=True)):
            agy["question"], agy["options"] = qs[0]["question"], [(k, o) for o, (k, _) in zip(opts, agy["options"], strict=True)]
            return agy, qs
    return agy, [{"question": agy["question"], "options": [v for _, v in agy["options"]], "multiSelect": agy["checked"] is not None}]


def _agy_sheet(
    name: str,
    w: dict[str, Any],
    ag: dict[str, Any],
    tail: list[Any],
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any] | None:
    agy, qs = _agy_live(w, ag, tail, source=source)
    if not agy:
        return None
    return {
        "name": name,
        "question": ade_common.clean_prompt_str(agy["question"])[-4000:],
        "kind": "menu" if agy["options"] else "prompt",
        "chat": None,
        "said": "",
        "questions": qs,
        "options": [{"key": k, "label": ade_common.clean_prompt_str(v)[:200], "detail": ""} for k, v in agy["options"]],
    }


def _codex_rows(tail: list[Any]) -> dict[str, list[str]]:
    rows: dict[str, list[str]] = {}
    cur, cell = None, 0
    for x in map(str, tail):
        if m := re.match(r"\s{0,4}(?:› )?(\d)\. (\S.*)", x):
            cur, cell = rows.setdefault(m[1], ["", ""]), m.start(2)
            x = " " * cell + m[2]
        elif cur is None or len(x) - len(x.lstrip()) < cell:
            cur = None
            continue
        label, _, detail = x[cell:].partition("  ")
        cur[0] += "".join(label.split())
        cur[1] += "".join(detail.split())
    return rows


def _codex_labels(
    opts: list[tuple[str, str]],
    qs: list[dict[str, Any]],
    tail: list[Any],
) -> tuple[str, list[tuple[str, str]], dict[str, str]]:
    current = next(((i, m) for i, line in reversed(list(enumerate(tail))) if (m := ade_common.CODEX_QUESTION_RE.fullmatch(line.strip()))), None)
    if not current:
        return "", opts, {}
    start, match = current
    index = int(match[1]) - 1
    end = next((i for i in range(start + 1, len(tail)) if MENU_RE.match(tail[i])), len(tail))
    if len(qs) != int(match[2]) or not 0 <= index < len(qs):
        return "", opts, {}
    question = qs[index]["question"]
    options = qs[index].get("options")
    if not isinstance(options, list) or not _same_text(question, " ".join(tail[start + 1 : end])):
        return "", opts, {}
    options = [*options, {"label": "None of the above", "description": "Optionally, add details in notes (tab)"}]
    details: dict[str, str] = {}
    labels: list[tuple[str, str]] = []
    rows, shown = _codex_rows(tail[end:]), dict(reversed(opts))
    for key, seen in rows.items():
        opt = options[int(key) - 1] if int(key) <= len(options) else None
        row = shown.get(key)
        if isinstance(opt, dict) and isinstance(opt.get("label"), str) and isinstance(opt.get("description"), str):
            label, detail = opt["label"], opt["description"]
            if label.strip() and not (CHAT_RE.fullmatch(label) or TYPE_RE.fullmatch(label)) and seen == ["".join(label.split()), "".join(detail.split())]:
                row = label
                details[key] = detail
        if row:
            labels.append((key, row))
    return ade_common.clean_prompt_str(question), labels, details


def _pane_chrome_line(raw: str) -> bool:
    s = raw.strip()
    if not s:
        return True
    return bool(
        _PANE_BOX_RULE_RE.fullmatch(s)
        or ade_common.STATUS_BAR_RE.match(raw)
        or ade_common.CODEX_STATUS_RE.search(s)
        or ade_common.CODEX_HINT_RE.match(raw)
        or ade_common.TIP_RE.match(raw)
        or _PANE_FOOTER_RE.match(raw)
        or ade_common.PLACEHOLDER_RE.fullmatch(s)
    )


def _pane_composer_line(raw: str) -> bool:
    inner = ade_common.BOX_RE.sub("", raw.strip()).strip()
    m = _PANE_COMPOSER_RE.fullmatch(inner)
    if not m:
        return False
    body = (m[1] or "").strip()
    return not body or bool(ade_common.PLACEHOLDER_RE.fullmatch(body))


def _pane_turn_boundary(raw: str) -> bool:
    return bool(
        _PANE_USER_RE.match(raw)
        or ade_common.OUTPUT_RE.match(raw)
        or ade_common.BUSY_TAIL_RE.match(raw)
        or _PANE_TOOL_RE.match(raw)
        or (_pane_chrome_line(raw) and raw.strip())
    )


def _strip_pane_picker(rows: list[str], end: int) -> int:
    i = end
    has_cursor = False
    while i > 0 and (not rows[i - 1].strip() or ade_common.OPTION_RE.match(rows[i - 1])):
        if ade_common.MENU_ITEM_RE.search(rows[i - 1]):
            has_cursor = True
        i -= 1
    return i if has_cursor else end


def _collect_pane_block(rows: list[str], end: int) -> list[str]:
    block: list[str] = []
    for i in range(end - 1, -1, -1):
        raw = rows[i]
        if _pane_turn_boundary(raw):
            break
        if m := _PANE_ASSISTANT_MARK_RE.match(raw):
            block.append(m[2])
            if m[1] == "⏺" or i == 0 or not _PANE_ASSISTANT_MARK_RE.match(rows[i - 1]):
                break
            continue
        block.append(raw)
    block.reverse()
    while block and not block[0].strip():
        block.pop(0)
    while block and not block[-1].strip():
        block.pop()
    return block


def _pane_question(tail: list[Any]) -> str:
    """Plain TUI questions without an ADE message or a known permission header."""
    rows = [ade_common.plain(str(raw)).rstrip() for raw in tail]
    end = len(rows)
    while end > 0 and (_pane_chrome_line(rows[end - 1]) or _pane_composer_line(rows[end - 1])):
        end -= 1
    end = _strip_pane_picker(rows, end)
    while end > 0 and _pane_chrome_line(rows[end - 1]):
        end -= 1
    block = _collect_pane_block(rows, end)
    if not any(x.strip().endswith(("?", "(y/n)", "[y/N]", "[Y/n]")) for x in block):
        return ""
    cleaned: list[str] = []
    for line in block:
        if not line.strip():
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
        elif s := ade_common.clean_prompt_str(line):
            cleaned.append(s)
    return "\n".join(cleaned).strip()


def _tail(h: str) -> list[Any]:
    import greenlight  # noqa: PLC0415

    return greenlight.orca("terminal", "read", "--terminal", h, "--limit", "60")["terminal"].get("tail") or []


def _picker_closed(h: str, *, source: DashDataSource | None = None) -> bool:
    """Polls ~8s for the agent's picker to close; False when it's still up."""
    tail_fn = resolve("_tail", _tail, source=source)
    for _ in range(20):
        time.sleep(0.4)
        if not menu(tail_fn(h)):
            return True
    return False


def _turn_ended(name: str, before: Any, secs: int = 90, *, path: str | None = None, source: DashDataSource | None = None) -> dict[str, Any] | str:
    live_fn = resolve("live_agents", _default_live_agents, source=source)
    worked = False
    for _ in range(secs):
        time.sleep(1)
        ag = next((ag or {} for w, ag in live_fn().values() if _is_ws(w, name, path)), {})
        st, new = ag.get("state"), worked or (before and ag.get("stateStartedAt") not in (None, before))
        worked = worked or st == "working"
        if st in ("done", "waiting") and new:
            return ag if st == "done" else "asked"
    return "busy"


def _tab_bar(tail: list[Any]) -> str | None:
    return next((str(x) for x in tail if TABS_RE.match(str(x))), None)


def _answered_tabs(tail: list[Any]) -> int | None:
    bar = _tab_bar(tail)
    return None if bar is None else bar.count("☒")


def clean_batch(answers: Any) -> list[dict[str, Any]] | None:
    if not isinstance(answers, list) or not 1 <= len(answers) <= 4:
        return None
    out: list[dict[str, Any]] = []
    for a in answers:
        if not isinstance(a, dict):
            return None
        keys = [str(k) for k in a.get("keys") or [] if re.fullmatch(r"[1-9]", str(k))]
        labels = [" ".join(_strip_ctrl(str(x)).split())[:200] for x in a.get("labels") or [] if str(x).strip()]
        text = " ".join(_strip_ctrl(str(a.get("text") or "")).split())[:1000]
        if not (labels or text):
            return None
        out.append({
            "header": " ".join(_strip_ctrl(str(a.get("header") or "")).split())[:60],
            "question": " ".join(_strip_ctrl(str(a.get("question") or "")).split())[:400],
            "keys": keys,
            "labels": labels,
            "text": text,
            "multi": bool(a.get("multi")),
        })
    return out


def _batch_value(a: dict[str, Any]) -> str:
    return ", ".join([*a["labels"], *([a["text"]] if a["text"] else [])])


def batch_text(answers: list[dict[str, Any]]) -> str:
    def one(a: dict[str, Any]) -> str:
        val = _batch_value(a)
        return f"{(a['header'] or a['question'] or 'Answer').rstrip('?:. ')}: {val.rstrip('.')}."

    return "Answers to your questions. " + " ".join(one(a) for a in answers)


def _picker_tail(tail: list[Any]) -> list[Any]:
    """The current picker block at the bottom of `tail`, never scrolled-up text from an earlier question."""
    pq = picker(tail)[0]
    if pq:
        return [pq]
    lines = [str(x) for x in tail][-30:]
    cut = max((i + 1 for i, x in enumerate(lines) if TABS_RE.match(x) or x.lstrip().startswith("─")), default=0)
    return lines[cut:]


def _asks_now(a: dict[str, Any], tail: list[Any]) -> bool:
    """Whether the current picker on screen shows the question `a` answers. One sent with only its header goes by the tab bar."""
    if not menu(tail) and any(_pane_composer_line(ade_common.plain(str(x)).rstrip()) for x in tail[-3:]):
        return False
    bar = "".join((_tab_bar(tail) or "").split())
    if bar and not a["question"]:
        return bool(a["header"]) and "".join(a["header"].split()) in bar
    return bool(_on_screen([a], _picker_tail(tail)))


def _same_picker(answers: list[dict[str, Any]], tail: list[Any]) -> bool:
    """Whether these answers are to the picker on screen: one of its questions shows, or its review tab with each one's header."""
    bar = _tab_bar(tail)
    review = bool(bar) and "☐" not in str(bar)
    return any(_asks_now(a, tail) for a in answers) or (review and all(_asks_now({**a, "question": ""}, tail) for a in answers))


def _press_picker(h: str, keys: list[str], *, source: DashDataSource | None = None) -> bool | None:
    import greenlight  # noqa: PLC0415

    tail_fn = resolve("_tail", _tail, source=source)
    closed_fn = resolve("_picker_closed", _picker_closed, source=source)
    bar = _tab_bar(tail_fn(h))
    if len(keys) < 2 or bar is None or "☒" in bar or bar.count("☐") != len(keys):
        return None
    tail: list[Any] = []
    for i, k in enumerate(keys):
        greenlight.orca("terminal", "send", "--terminal", h, "--text", k)
        for _ in range(15):
            time.sleep(0.2)
            tail = tail_fn(h)
            if (_answered_tabs(tail) or 0) > i:
                break
        else:
            return False
    sub = next((d for d, label in menu(tail) if label.strip() == "Submit answers"), None)
    if not sub:
        return False
    greenlight.orca("terminal", "send", "--terminal", h, "--text", sub)
    return closed_fn(h)


def _agy_wait(h: str, done: Any, *, source: DashDataSource | None = None) -> bool:
    tail_fn = resolve("_tail", _tail, source=source)
    for _ in range(20):
        time.sleep(0.2)
        if done(ade_common.agy_question(tail_fn(h))):
            return True
    return False


def _agy_one(h: str, q: dict[str, Any], a: dict[str, Any], *, source: DashDataSource | None = None) -> str:
    import greenlight  # noqa: PLC0415

    tail_fn = resolve("_tail", _tail, source=source)

    def same(now: dict[str, Any] | None) -> bool:
        return now is not None and (now["index"], now["question"]) == (q["index"], q["question"])

    def press(key: str, done: Any, *enter: str) -> bool:
        greenlight.orca("terminal", "send", "--terminal", h, "--text", key, *enter)
        return _agy_wait(h, done, source=source)

    def moved(now: dict[str, Any] | None) -> bool:
        return not same(now)

    keys, text, one = a["keys"], a["text"], q["checked"] is None
    ticked = q["checked"] or set()
    presses = sorted(ticked ^ set(keys))
    shown = {k: "".join(v.split()) for k, v in q["options"]}
    if (
        (one and len(keys) + bool(text) != 1)
        or not all(shown.get(k, "").startswith("".join(v.split())) for k, v in zip(keys, a["labels"], strict=True))
        or any(len(k) > 1 for k in [*presses, *([q["write"]] if text else [])])
    ):
        return "its picker can't take that answer from here; answer it in its workspace"
    stuck = "the agent's picker didn't take the answer; check it in its workspace"
    if one and not text:
        return "" if press(keys[0], moved) else stuck
    for k in presses:
        ticked = ticked ^ {k}
        if not press(k, lambda now, want=ticked: bool(now) and same(now) and now["checked"] == want):
            return stuck
    if text:
        ok = press(q["write"], lambda now: bool(now) and same(now) and now["writing"] and not now["typed"]) and press(text, moved, "--enter")
    else:
        ok = (ade_common.agy_question(tail_fn(h)) or {}).get("cursor") not in (None, q["write"]) and press("\r", moved)
    return "" if ok else stuck


def _agy_press(h: str, answers: list[dict[str, Any]], *, source: DashDataSource | None = None) -> tuple[int, str]:
    tail_fn = resolve("_tail", _tail, source=source)
    if any(len(a["keys"]) != len(a["labels"]) for a in answers):
        return 0, "its picker can't take that answer from here; answer it in its workspace"
    for n, a in enumerate(answers):
        q = ade_common.agy_question(tail_fn(h))
        err = ""
        if q and not q["question"]:
            err = "its pane is too short to show the question; answer it in its workspace"
        elif not q or not _same_text(a["question"], q["question"]):
            err = "the agent is asking something else now; " + ("check the answers in its workspace" if n else "open it again to answer that")
        elif q["writing"]:
            err = "its Write-in box is open; answer it in its workspace"
        if q is None:
            return n, err
        if err := err or _agy_one(h, q, a, source=source):
            return n, err
    return len(answers), ""


def _agy_answer(
    name: str,
    w: dict[str, Any],
    ag: dict[str, Any],
    h: str,
    tail: list[Any],
    text: str,
    pick: bool,
    chat: bool,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any] | None:
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    q, _ = _agy_live(w, ag, tail, source=source)
    if not q:
        return None
    text, opts = " ".join(_strip_ctrl(text).split()), dict(q["options"])
    if chat or not text:
        return {"error": "the agent is asking something else now; answer that first" if chat else "no answer to send"}
    if pick and text not in opts and text.isdigit():
        return {"error": "its agent isn't showing that menu any more; answer it in words"}
    on = text in opts
    _, err = _agy_press(
        h,
        [{"question": q["question"], "labels": [opts[text]] if on else [], "keys": [text] if on else [], "text": "" if on else text}],
        source=source,
    )
    if err:
        return {"error": err}
    decisions.quiet("workspace_answers", name, [(q["question"], list(opts.values()), opts.get(text, text))])
    greenlight.remember_ask(w.get("worktreeId"), None, ag.get("createdAt"), finished=True)
    resolve("_note_answer", _note_answer, source=source)(name, "answered the agent", text)
    return {"ok": True, "since": ag.get("stateStartedAt")}


def _answer_batch_agy(
    name: str,
    w: dict[str, Any],
    ag: dict[str, Any],
    h: str,
    agy: dict[str, Any],
    answers: list[dict[str, Any]],
    shown: list[tuple[str, list[str]]],
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415

    if len(answers) > max(1, agy["total"] - agy["index"] + 1):
        return dict(MOVED_ON)
    sent, err = _agy_press(h, answers, source=source)
    if sent:
        greenlight.remember_ask(w.get("worktreeId"), None, ag.get("createdAt"), finished=True)
        resolve("_note_answer", _note_answer, source=source)(name, "answered the agent", batch_text(answers[:sent]))
        _record_batch(name, answers[:sent], shown)
    return {"error": err} if err else {"ok": True, "since": ag.get("stateStartedAt"), "via": "keys"}


def _answer_batch_text(
    name: str,
    h: str,
    tail: list[Any],
    answers: list[dict[str, Any]],
    shown: list[tuple[str, list[str]]],
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    if not _same_picker(answers, tail):
        return dict(MOVED_ON)
    wt_fn = resolve("waiting_term", waiting_term, source=source)
    fresh = wt_fn(name, **({"path": path} if path else {}))
    if isinstance(fresh, str):
        return {"error": fresh}
    if fresh[2] != h or not _same_picker(answers, fresh[3].get("tail") or []):
        return dict(MOVED_ON)
    ans_fn = resolve("answer", answer, source=source)
    r = ans_fn(name, batch_text(answers), batch_term=fresh)
    if r.get("ok"):
        _record_batch(name, answers, shown)
    return {**r, "via": "text"} if r.get("ok") else r


def answer_batch(name: str, answers: Any, *, path: str | None = None, source: DashDataSource | None = None) -> dict[str, Any]:
    """Answer every question of one picker."""
    import greenlight  # noqa: PLC0415

    cleaned = clean_batch(answers)
    if not cleaned:
        return {"error": "no answers to send"}
    wt_fn = resolve("waiting_term", waiting_term, source=source)
    t = wt_fn(name, done_ok=True, **({"path": path} if path else {}))
    if isinstance(t, str):
        return {"error": t}
    w, ag, h, rd = t
    tail = rd.get("tail") or []
    agy = ade_common.agy_question(tail)
    if ag.get("state") == "done" and not agy:
        return {"error": "its agent isn't waiting on you any more"}
    if (rd.get("draft") or "").strip():
        return {"error": "there's unsent text in that agent's input box; answer it in its workspace"}
    if (_live_ask(ag, tail) or {}).get("kind") == "trust":
        return {"error": "confirm or decline this trust prompt in the workspace terminal"}
    shown = _batch_options(w, ag, tail, agy, source=source)
    if agy:
        return _answer_batch_agy(name, w, ag, h, agy, cleaned, shown, source=source)
    keys = [a["keys"][0] if len(a["keys"]) == 1 and not a["text"] and not a["multi"] else None for a in cleaned]
    first = all(keys) and menu(tail) and _asks_now(cleaned[0], tail)
    pressed = _press_picker(h, [k for k in keys if k is not None], source=source) if first else None
    if pressed is not None:
        if not pressed:
            return {"error": "the agent's picker didn't take every answer; check it in its workspace"}
        greenlight.remember_ask(w.get("worktreeId"), None, ag.get("createdAt"), finished=True)
        resolve("_note_answer", _note_answer, source=source)(name, "answered the agent", batch_text(cleaned))
        _record_batch(name, cleaned, shown)
        return {"ok": True, "since": ag.get("stateStartedAt"), "via": "keys"}
    return _answer_batch_text(name, h, tail, cleaned, shown, path=path, source=source)


def _note_answer(name: str, what: str, text: str) -> None:
    import greenlight  # noqa: PLC0415

    hf = greenlight.history_file(name)
    hf.parent.mkdir(parents=True, exist_ok=True)
    with hf.open("a") as f:
        f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} you {what}: {' '.join(text.split())[:300]}\n")


def _batch_options(
    w: dict[str, Any],
    ag: dict[str, Any],
    tail: list[Any],
    agy: dict[str, Any] | None,
    *,
    source: DashDataSource | None = None,
) -> list[tuple[str, list[str]]]:
    try:
        qs = _agy_live(w, ag, tail, source=source)[1] if agy else _workspace_questions(w, ag, tail, None, source=source)
        return [
            (
                q["question"],
                [o if isinstance(o, str) else str(o.get("label") or "") if isinstance(o, dict) else "" for o in q["options"]],
            )
            for q in qs
            if isinstance(q.get("options"), list) and q["options"]
        ]
    except Exception:  # noqa: BLE001
        return []


def _picked_labels(a: dict[str, Any], opts: list[str]) -> list[str]:
    if len(a["keys"]) != len(a["labels"]):
        return a["labels"]
    return [opts[int(k) - 1] if int(k) <= len(opts) and opts[int(k) - 1] else lb for k, lb in zip(a["keys"], a["labels"], strict=True)]


def _record_batch(name: str, answers: list[dict[str, Any]], shown: list[tuple[str, list[str]]]) -> None:
    import decisions  # noqa: PLC0415

    rest, rows = list(shown), []
    for a in answers:
        q = a["question"] or a["header"]
        at = next((i for i, (text, _) in enumerate(rest) if _same_text(text, q)), None)
        opts = rest[at][1] if at is not None else []
        rest = rest[at + 1 :] if at is not None else rest
        rows.append((q, opts, _batch_value({**a, "labels": _picked_labels(a, opts)})))
    decisions.quiet("workspace_answers", name, rows)


def _special_answer(
    name: str,
    text: str,
    pick: bool,
    ag: dict[str, Any],
    h: str,
    tail: list[Any],
    asking: dict[str, Any] | None,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any] | None:
    import greenlight  # noqa: PLC0415

    hooks = isinstance(asking, dict) and asking.get("kind") == "hooks"
    if pick and hooks and isinstance(asking, dict):
        started = ag.get("stateStartedAt")
        keys = {_hooks_key(asking, i, h, started, tail): str(i) for i in range(1, 4)} if started else {}
        if text not in keys:
            return {"error": "the hooks choice changed; open the question again"}
        text = keys[text]
        greenlight.orca("terminal", "send", "--terminal", h, "--text", text)
        _record_choice(name, ag, asking, tail, [(str(i), label) for i, label in enumerate(asking["options"], 1)], text)
        resolve("_note_answer", _note_answer, source=source)(name, "answered the agent", text)
        return {"ok": True, "since": started}
    if pick and text.startswith("hooks:"):
        return {"error": "the hooks menu is no longer on screen; open the question again"}
    if pick and isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "hooks" and not hooks:
        return {"error": "the hooks menu is no longer on screen; answer it in its workspace"}
    if isinstance(asking, dict) and asking.get("kind") == "trust":
        return {"error": "confirm or decline this trust prompt in the workspace terminal"}
    return None


def _answer_menu(
    w: dict[str, Any],
    ag: dict[str, Any],
    asking: dict[str, Any] | None,
    tail: list[Any],
    *,
    source: DashDataSource | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    if ag.get("state") == "done":
        return "", []
    opts = menu(tail)
    if opts and ag.get("agentType") == "codex":
        question, opts, _ = _codex_labels(opts, _workspace_questions(w, ag, tail, asking, source=source), tail)
        return question, opts
    return "", opts


def _record_choice(
    name: str,
    ag: dict[str, Any],
    asking: dict[str, Any] | None,
    tail: list[Any],
    opts: list[tuple[str, str]],
    text: str,
    question: str = "",
) -> None:
    import decisions  # noqa: PLC0415

    q_text = (
        question
        or ade_common.format_prompt_text(asking)
        or picker(tail)[0]
        or _pane_question(tail)
        or ag.get("said")
        or ag.get("lastAssistantMessage")
    )
    if q_text:
        decisions.quiet("workspace_answers", name, [(q_text, [label for _, label in opts], dict(opts).get(text, text))])


def _send_answer_input(
    name: str,
    ag: dict[str, Any],
    h: str,
    opts: list[tuple[str, str]],
    text: str,
    chat: bool,
    key: str | None,
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    import greenlight  # noqa: PLC0415

    if opts and not chat and text in {k for k, _ in opts}:
        greenlight.orca("terminal", "send", "--terminal", h, "--text", text)
        return ag, None
    if opts:
        greenlight.orca("terminal", "send", "--terminal", h, "--text", key or "\x1b")
        if not resolve("_picker_closed", _picker_closed, source=source)(h):
            return ag, {"error": "the agent's menu didn't close; answer it in its workspace"}
        if chat:
            ended = _turn_ended(name, ag.get("stateStartedAt"), path=path, source=source)
            if isinstance(ended, str):
                msg = "the agent asked something again; answer that first" if ended == "asked" else "the agent is still busy; send it again in a moment"
                return ag, {"error": msg}
            ag = ended
        greenlight.orca("terminal", "send", "--terminal", h, "--text", text, "--enter")
        return ag, None
    greenlight.orca("terminal", "send", "--terminal", h, "--text", text, "--enter")
    return ag, None


def answer(
    name: str,
    text: str,
    chat: bool = False,
    pick: bool = False,
    batch_term: Any = None,
    *,
    path: str | None = None,
    seen: str | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """Answer the waiting agent. Never types over text the user left unsent in that terminal, nor (with `seen`, from ask_user) to
    another question than the one the user read."""
    import greenlight  # noqa: PLC0415

    wt_fn = resolve("waiting_term", waiting_term, source=source)
    t = batch_term or wt_fn(name, done_ok=True, **({"path": path} if path else {}))
    if isinstance(t, str):
        return {"error": t}
    w, ag, h, rd = t
    if (rd.get("draft") or "").strip():
        return {"error": "there's unsent text in that agent's input box; answer it in its workspace"}
    tail = rd.get("tail") or []
    asking = _live_ask(ag, tail)
    if handled := _special_answer(name, text, pick, ag, h, tail, asking, source=source):
        return handled
    if seen and seen != seen_key(ag, tail):
        return dict(MOVED_ON)
    if handled := _agy_answer(name, w, ag, h, tail, text, pick, chat, source=source):
        return handled
    question, opts = _answer_menu(w, ag, asking, tail, source=source)
    lines = [x.rstrip() for x in _strip_ctrl(text).strip().splitlines()]
    text = " ".join(" ".join(lines).split()) if opts else "\n".join(lines)  # at its input box a reply keeps its lines (ade_basement.send pastes it)
    if pick and MENU_KEY_RE.fullmatch(text) and text not in {k for k, _ in opts}:
        return {"error": "its agent isn't showing that menu any more; answer it in words"}
    key = chat_key(opts) if chat else None
    if chat and opts and not key:
        return {"error": "the agent is asking something else now; answer that first"}
    ag, err = _send_answer_input(name, ag, h, opts, text, chat, key, path=path, source=source)
    if err:
        return err
    if not chat and not batch_term:
        _record_choice(name, ag, asking, tail, opts, text, question)
    if not chat:
        greenlight.remember_ask(w.get("worktreeId"), None, ag.get("createdAt"), finished=True)
    resolve("_note_answer", _note_answer, source=source)(name, "asked the agent about its question" if chat else "answered the agent", text)
    return {"ok": True, "since": ag.get("stateStartedAt")}
