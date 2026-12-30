"""Tests for chat_norm.py resilience across all harness JSONL schemas and chat.py stream guards."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import auto
import chat
import diag
from chat_norm import Norm, call, shell_command, step_title


def _write_stub(path: Path, body: str) -> str:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if '--help' in sys.argv:\n"
        "    sys.exit(0)\n"
        "def emit(**d):\n"
        "    print(json.dumps(d), flush=True)\n"
        + body
    )
    path.chmod(0o755)
    return str(path)


def test_gemini_string_error_normalizes_cleanly():
    n = Norm()
    done = n.gemini({"type": "result", "status": "error", "error": "rate limit exceeded (429)"})
    assert done == [{"e": "done", "ok": False, "text": "rate limit exceeded (429)", "context": 0, "window": None, "ms": None}]

    step_done = n.gemini({"type": "tool_result", "tool_id": "t1", "status": "error", "error": "permission denied"})
    assert len(step_done) == 1
    assert step_done[0]["e"] == "step_done"
    assert step_done[0]["ok"] is False
    assert step_done[0]["out"] == "permission denied"

    # Malformed non-dict stats/parameters/content never raise
    assert n.gemini({"type": "message", "role": "assistant", "content": None, "delta": True})[0]["e"] == "text_reset"
    assert n.gemini({"type": "tool_use", "tool_id": "t2", "tool_name": None, "parameters": "bad"})[0]["e"] == "step"
    ok_done = n.gemini({"type": "result", "status": "success", "stats": "bad"})
    assert ok_done[0]["ok"] is True


def test_opencode_string_error_and_malformed_fields():
    n = Norm()
    err = n.opencode({"type": "error", "error": "rate limit exceeded"})
    assert err == [{"e": "done", "ok": False, "text": "rate limit exceeded", "context": 0, "window": None, "ms": None}]

    err_bad_data = n.opencode({"type": "error", "error": {"name": "APIError", "data": "upstream 503"}})
    assert err_bad_data[0]["ok"] is False and err_bad_data[0]["text"] == "APIError"

    # Null/non-dict nested fields in step_finish and tool_use never crash
    usage = n.opencode({"type": "step_finish", "part": {"tokens": {"input": None, "output": None, "cache": None}}})
    assert usage == [{"e": "usage", "context": 0}]
    assert n.tin == 0 and n.tout == 0

    tool_evs = n.opencode({"type": "tool_use", "part": {"id": "p1", "tool": None, "state": {"status": "completed", "input": "bad"}}})
    assert [e["e"] for e in tool_evs] == ["step", "step_done"]


def test_claude_tool_result_null_text_and_malformed_fields():
    n = Norm()
    evs = n.claude({
        "type": "user",
        "message": {
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": None}]},
                {"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": None}, {"type": "text", "text": "ok"}]},
            ]
        },
    })
    assert len(evs) == 2
    assert evs[0]["e"] == "step_done" and evs[0]["out"] == ""
    assert evs[1]["e"] == "step_done" and evs[1]["out"] == "ok"

    # Malformed non-dict message/compact_metadata/modelUsage/usage never crash
    assert n.claude({"type": "system", "subtype": "compact_boundary", "compact_metadata": "bad"}) == [{"e": "usage", "context": 0}]
    assert n.claude({"type": "stream_event", "event": {"type": "message_start", "message": "bad"}}) == [{"e": "usage", "context": 0}]
    assert n.claude({"type": "assistant", "message": "bad"}) == []
    res = n.claude({"type": "result", "is_error": False, "result": "Finished.", "modelUsage": "bad", "usage": "bad"})
    assert res[0]["ok"] is True and res[0]["text"] == "Finished."


def test_codex_file_change_null_path_and_turn_failed_dict_formatting():
    n = Norm()
    fc = n.codex({
        "type": "item.completed",
        "item": {"id": "fc1", "type": "file_change", "status": "completed", "changes": [{"path": None}]},
    })
    assert [e["e"] for e in fc] == ["step", "step_done"]
    assert fc[0]["title"] == "Edited files"

    fc_mixed = n.codex({
        "type": "item.completed",
        "item": {"id": "fc2", "type": "file_change", "status": "completed", "changes": [{"path": None}, {"path": "/w/app.py"}]},
    })
    assert fc_mixed[0]["title"] == "Edited app.py"

    failed = n.codex({"type": "turn.failed", "error": {"message": "stream cut"}})
    assert failed == [{"e": "done", "ok": False, "text": "stream cut", "context": 0, "window": None, "ms": None}]
    assert "{" not in failed[0]["text"]

    empty_failed = n.codex({"type": "turn.failed"})
    assert empty_failed[0]["ok"] is False
    assert empty_failed[0]["text"] != "None"
    assert empty_failed[0]["text"] == "Codex failed"


def test_auto_reply_codex_turn_failed_formats_message_cleanly():
    raw = "\n".join([
        json.dumps({"type": "error", "message": "Reconnecting... 1/5"}),
        json.dumps({"type": "turn.failed", "error": {"message": "stream cut"}}),
    ]) + "\n"
    text, tokens, failed = auto.reply("codex", raw)
    assert text == "stream cut"
    assert tokens == {}
    assert failed is True


def test_pi_null_token_counts_and_malformed_fields():
    n = Norm()
    evs = n.pi({
        "type": "message_end",
        "message": {
            "role": "assistant",
            "usage": {"input": None, "cacheRead": None, "cacheWrite": None, "output": None},
            "content": [{"type": "text", "text": None}, "bad", {"type": "text", "text": "hello"}],
        },
    })
    assert evs == [{"e": "usage", "context": 0}]
    assert n.tin == 0 and n.tout == 0 and n.text == "hello"

    start = n.pi({"type": "tool_execution_start", "toolCallId": "c1", "toolName": None, "args": "bad"})
    assert start[0]["e"] == "step"

    end = n.pi({
        "type": "tool_execution_end",
        "toolCallId": "c1",
        "isError": False,
        "result": {"content": [{"type": "text", "text": None}, {"type": "text", "text": "done"}]},
    })
    assert end[0]["e"] == "step_done" and end[0]["out"] == "done"


def test_agy_malformed_fields_and_dict_error():
    n = Norm()
    assert n.agy({"event": "step_update", "step_update": "bad"}) == []
    assert n.agy({
        "event": "step_update",
        "step_update": {"step_type": "agent_response", "text_delta": None, "usage": {"input_tokens": None, "cache_read_tokens": None, "output_tokens": None}},
    }) == [{"e": "usage", "context": 0}]
    assert n.agy({
        "event": "step_update",
        "step_update": {"step_type": "tool", "state": "ACTIVE", "step_index": 1, "tool_name": None, "tool_info": "bad"},
    })[0]["e"] == "step"
    done = n.agy({"event": "result", "result": {"status": "ERROR", "response": "", "error": {"message": "quota exceeded"}}})
    assert done[0]["ok"] is False and done[0]["text"] == "quota exceeded"


def test_step_helpers_handle_non_dict_and_non_str():
    assert step_title(None, "bad")[0] == "tool"
    assert step_title("Read", {"file_path": 123}) == ("Read 123", 123)
    assert shell_command("Bash", "bad") == ""
    assert call(None, "bad") == "tool()"


def test_gemini_string_error_triggers_fallback(gl_home, tmp_path, monkeypatch):
    gemini_bin = _write_stub(
        tmp_path / "gemini",
        "emit(type='result', status='error', error='rate limit exceeded (429)')\nsys.exit(1)\n",
    )
    claude_bin = _write_stub(
        tmp_path / "claude",
        "emit(type='result', is_error=False, result='Fallback reply.', session_id='fb-1')\n",
    )
    bins = {"gemini": gemini_bin, "claude": claude_bin}
    monkeypatch.setattr(chat.harness, "binary", lambda name: bins[name])
    monkeypatch.setattr(chat.harness, "installed", lambda name: name in bins)
    monkeypatch.setattr(chat, "DIR", str(tmp_path))
    monkeypatch.setattr(chat, "PIDFILE", str(tmp_path / "pid"))
    monkeypatch.setattr(chat, "TURN", {})
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    chat.turn("hello", "gemini:gemini-2.5-pro", None, fallbacks=["claude-sonnet-4-6"])

    assert any(e["e"] == "fallback" and e.get("model") == "claude-sonnet-4-6" for e in events), events
    assert events[-1]["e"] == "done" and events[-1]["ok"] is True, events
    assert events[-1]["text"] == "Fallback reply.", events


def test_claude_null_tool_result_preserves_completed_reply(gl_home, tmp_path, monkeypatch):
    claude_bin = _write_stub(
        tmp_path / "claude",
        "emit(type='user', message={'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'content': [{'type': 'text', 'text': None}]}]})\n"
        "emit(type='result', is_error=False, result='Completed cleanly.', session_id='ok-1')\n",
    )
    monkeypatch.setattr(chat.harness, "binary", lambda name: claude_bin)
    monkeypatch.setattr(chat.harness, "installed", lambda name: name == "claude")
    monkeypatch.setattr(chat, "DIR", str(tmp_path))
    monkeypatch.setattr(chat, "PIDFILE", str(tmp_path / "pid"))
    monkeypatch.setattr(chat, "TURN", {})
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    chat.turn("hello", "claude-sonnet-4-6", None)

    assert events[-1]["e"] == "done" and events[-1]["ok"] is True, events
    assert events[-1]["text"] == "Completed cleanly.", events


def test_stream_run_stdout_survives_unforeseen_normalizer_exception(gl_home, tmp_path, monkeypatch):
    norm = Norm()
    orig_claude = norm.claude

    def flaky_claude(d: dict[str, Any]) -> list[dict[str, Any]]:
        if d.get("type") == "future_weird_event":
            raise KeyError("unexpected schema")
        return orig_claude(d)

    monkeypatch.setattr(norm, "claude", flaky_claude)
    events: list[dict[str, Any]] = []
    diag_events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))
    monkeypatch.setattr(diag, "event", lambda kind, **kw: diag_events.append((kind, kw)))

    script = (
        "import json\n"
        "print(json.dumps({'type': 'future_weird_event'}), flush=True)\n"
        "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'Survived quirk.'}), flush=True)\n"
    )
    _, err = chat.run([sys.executable, "-c", script], "claude", "", norm)

    assert err is None
    assert events[-1]["e"] == "done" and events[-1]["ok"] is True
    assert events[-1]["text"] == "Survived quirk."
    assert any(kind == "dash_error" and kw.get("phase") == "norm" and kw.get("engine") == "claude" for kind, kw in diag_events), diag_events
