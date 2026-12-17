"""Unit tests for non-Claude (Antigravity / Codex) said extraction and ask_user() multi-paragraph context."""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

_TEMP_HOME = tempfile.mkdtemp(prefix="gl-needs-you-")
os.environ["GREENLIGHT_HOME"] = _TEMP_HOME
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import ade_common  # noqa: E402
import agent_sessions  # noqa: E402
import dash  # noqa: E402


def _make_agy_store(agy_home: Path, ws_path: str, cid: str, lines: list[dict], mtime: float | None = None) -> Path:
    agy_home.mkdir(parents=True, exist_ok=True)
    db_path = agy_home / "conversation_summaries.db"
    db = sqlite3.connect(db_path)
    try:
        db.execute(
            "create table if not exists conversation_summaries "
            "(conversation_id text, workspace_uris text, last_modified_time text, parent_conversation_id text)"
        )
        db.execute(
            "insert into conversation_summaries values (?, ?, ?, ?)",
            (cid, json.dumps([Path(ws_path).as_uri()]), "", ""),
        )
        db.commit()
    finally:
        db.close()
    tr = agy_home / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tr.parent.mkdir(parents=True, exist_ok=True)
    tr.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    if mtime is not None:
        os.utime(tr, (mtime, mtime))
    return tr


def _make_codex_rollout(codex_home: Path, ws_path: str, sid: str, lines: list[dict],
                        *, subagent: bool = False, mtime: float | None = None) -> Path:
    day_dir = codex_home / "sessions" / "2026" / "12" / "17"
    day_dir.mkdir(parents=True, exist_ok=True)
    rollout = day_dir / f"rollout-2026-12-17T10-00-00-{sid}.jsonl"
    meta: dict = {"id": sid, "cwd": ws_path}
    if subagent:
        meta["source"] = {"subagent": {"thread_spawn": {"depth": 1}}}
    records = [{"type": "session_meta", "payload": meta}, *lines]
    rollout.write_text("\n".join(json.dumps(x) for x in records) + "\n")
    if mtime is not None:
        os.utime(rollout, (mtime, mtime))
    return rollout


def _build_single_agent(ws_path: str, kind: str, state: str, created_s: int):
    pane = {"handle": "%1", "session": "mc-1", "cwd": ws_path, "cmd": kind, "at": created_s + 5, "created": created_s}
    status_by_handle = {"%1": (kind, state, None, False, False)}
    ags, _ = ade_basement._build_worktree_agents(
        ws_path, [pane], status_by_handle, {}, [], {}, {}, (created_s + 10) * 1000, {}, {}, {}, set()
    )
    assert len(ags) == 1
    return ags[0]


def test_ade_basement_said_for_agy_waiting_done_and_scoping(tmp_path, monkeypatch):
    ws = tmp_path / "repo"
    ws.mkdir()
    agy_home = tmp_path / "agy-home"
    monkeypatch.setenv("AGY_HOME", str(agy_home))
    ade_common._TURNS.clear()
    agent_sessions._AGY_DB_CACHE.clear()

    now = time.time()
    question = (
        "I found two ways to fix the token refresh bug:\n\n"
        "- Option A: Retry once on 401\n"
        "- Option B: Proactively refresh 60s before expiry\n\n"
        "Which path do you want to take?"
    )
    _make_agy_store(
        agy_home,
        str(ws),
        "11111111-1111-1111-1111-111111111111",
        [
            {"type": "USER_INPUT", "content": "Investigate auth bug"},
            {"type": "PLANNER_RESPONSE", "content": "Old turn reply"},
            {"type": "USER_INPUT", "content": "What are my options?"},
            {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "read_file", "args": {"Path": "auth.py"}}]},
            {"type": "PLANNER_RESPONSE", "content": question},
        ],
        mtime=now,
    )

    with mock.patch.object(ade_basement, "_agent_home", return_value=None):
        ag_waiting = _build_single_agent(str(ws), "agy", "waiting", int(now - 60))
        ag_done = _build_single_agent(str(ws), "agy", "done", int(now - 60))
        ag_working = _build_single_agent(str(ws), "agy", "working", int(now - 60))
        ag_future = _build_single_agent(str(ws), "agy", "waiting", int(now + 60))

    assert ag_waiting["said"] == question
    assert ag_done["said"] == question
    assert "said" not in ag_working
    assert "said" not in ag_future

    # A new USER_INPUT without a subsequent assistant response clears said
    _make_agy_store(
        agy_home,
        str(ws),
        "11111111-1111-1111-1111-111111111111",
        [
            {"type": "PLANNER_RESPONSE", "content": question},
            {"type": "USER_INPUT", "content": "Go with Option A"},
        ],
        mtime=now + 2,
    )
    ade_common._TURNS.clear()
    agent_sessions._AGY_DB_CACHE.clear()
    with mock.patch.object(ade_basement, "_agent_home", return_value=None):
        ag_after_input = _build_single_agent(str(ws), "agy", "waiting", int(now - 60))
    assert "said" not in ag_after_input


def test_ade_basement_said_for_codex_waiting_done_and_scoping(tmp_path):
    ws = tmp_path / "repo"
    ws.mkdir()
    codex_home = tmp_path / "codex-home"
    ade_common._TURNS.clear()
    agent_sessions._CODEX_HEAD_CACHE.clear()

    now = time.time()
    question = (
        "Two migration strategies are viable:\n\n"
        "1. Online dual-write with backfill\n"
        "2. Short maintenance window cutover\n\n"
        "Which path do you want to take?"
    )
    _make_codex_rollout(
        codex_home,
        str(ws),
        "22222222-2222-2222-2222-222222222222",
        [
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": "<environment_context>ok</environment_context>"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"text": "Earlier turn."}]}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "How should we migrate?"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"text": question}]}},
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ],
        mtime=now,
    )
    # Newer subagent rollout must not override the parent session's reply
    _make_codex_rollout(
        codex_home,
        str(ws),
        "33333333-3333-3333-3333-333333333333",
        [{"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"text": "Subagent noise"}]}}],
        subagent=True,
        mtime=now + 5,
    )

    with mock.patch.object(ade_basement, "_agent_home", return_value=None), \
         mock.patch("subscriptions.transcripts", return_value=[codex_home / "sessions"]):
        ag_waiting = _build_single_agent(str(ws), "codex", "waiting", int(now - 60))
        ag_done = _build_single_agent(str(ws), "codex", "done", int(now - 60))
        ag_working = _build_single_agent(str(ws), "codex", "working", int(now - 60))
        ag_future = _build_single_agent(str(ws), "codex", "waiting", int(now + 60))

    assert ag_waiting["said"] == question
    assert ag_done["said"] == question
    assert "said" not in ag_working
    assert "said" not in ag_future


def test_ask_user_returns_full_context_and_suggest_true_for_agy_and_codex():
    full_q = (
        "I found two ways to fix the token refresh bug:\n\n"
        "- Option A: Retry once on 401\n"
        "- Option B: Proactively refresh 60s before expiry\n\n"
        "Which path do you want to take?"
    )
    tail = [
        "I found two ways to fix the token refresh bug:",
        "- Option A: Retry once on 401",
        "- Option B: Proactively refresh 60s before expiry",
        "",
        "Which path do you want to take?",
        "",
        "> Type your message or @path/to/file",
    ]
    for kind in ("agy", "codex"):
        w = {"displayName": "ws", "path": "/tmp/ws"}
        ag = {"state": "waiting", "agentType": kind, "said": full_q}
        with mock.patch.object(dash, "waiting_term", return_value=(w, ag, "%1", {"tail": tail})), \
             mock.patch.object(dash, "pending_questions", return_value=None):
            res = dash.ask_user("ws")
        assert res["kind"] == "prompt"
        assert res["question"] == full_q
        assert res["suggest"] is True
        assert res["options"] == []


def test_ask_user_pane_fallback_captures_full_block_without_earlier_turns_or_chrome():
    agy_tail = [
        "> Earlier user turn asking something?",
        "Earlier assistant answer that should not leak.",
        "",
        "● Read auth.py",
        "  ⎿ 42 lines read",
        "",
        "I found two ways to fix the token refresh bug:",
        "- Option A: Retry once with a fresh token on 401.",
        "- Option B: Proactively refresh 60s before expiry.",
        "",
        "Which path do you want to take?",
        "",
        "────────────────────────────────────────",
        "> Type your message or @path/to/file",
        "────────────────────────────────────────",
        "[Gemini 4 Neon] ████ 12% | /repo",
    ]
    w = {"displayName": "ws", "path": "/tmp/ws"}
    ag = {"state": "waiting", "agentType": "agy"}
    with mock.patch.object(dash, "waiting_term", return_value=(w, ag, "%1", {"tail": agy_tail})), \
         mock.patch.object(dash, "pending_questions", return_value=None):
        res = dash.ask_user("ws")

    assert res["kind"] == "prompt"
    assert res["question"] == (
        "I found two ways to fix the token refresh bug:\n"
        "- Option A: Retry once with a fresh token on 401.\n"
        "- Option B: Proactively refresh 60s before expiry.\n\n"
        "Which path do you want to take?"
    )
    assert "Earlier user turn" not in res["question"]
    assert "Earlier assistant answer" not in res["question"]
    assert "Read auth.py" not in res["question"]
    assert "Type your message" not in res["question"]
    assert "Gemini 4 Neon" not in res["question"]

    # Codex pane format with `• ` assistant marker and footer hints
    codex_tail = [
        "› Fix the auth bug",
        "",
        "• Explored",
        "  └ Read auth.py",
        "",
        "• I found two possible approaches:",
        "  1. Retry on 401",
        "  2. Proactive refresh before expiry",
        "",
        "  Which path do you want to take?",
        "",
        "› Ask Codex to do anything",
        "",
        "  ? for shortcuts · 92% context left",
    ]
    assert dash._pane_question(codex_tail) == (
        "I found two possible approaches:\n"
        "1. Retry on 401\n"
        "2. Proactive refresh before expiry\n\n"
        "Which path do you want to take?"
    )

    # An earlier turn's question must not leak when the latest turn has no question
    no_q_tail = [
        "> First question?",
        "Done, all tests pass.",
        "",
        "> ",
    ]
    assert dash._pane_question(no_q_tail) == ""
