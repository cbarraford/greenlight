"""Tests for chat_norm.py resilience across all harness JSONL schemas and chat.py stream guards."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any

import attach
import auto
import chat
import diag
import harness
from chat_core.runner import ChatAttempt, mask_attachment_events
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
    assert step_title("Read", {"file_path": 123}) == ("Read 123", "123")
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
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    script = (
        "import json\n"
        "print(json.dumps({'type': 'future_weird_event'}), flush=True)\n"
        "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'Survived quirk.'}), flush=True)\n"
    )
    _, err = chat.run([sys.executable, "-c", script], "claude", "", norm)

    assert err is None
    assert events[-1]["e"] == "done" and events[-1]["ok"] is True
    assert events[-1]["text"] == "Survived quirk."
    diag_evs = [ev for ev in diag.read() if ev.get("kind") == "dash_error" and ev.get("phase") == "norm"]
    assert diag_evs and diag_evs[-1].get("engine") == "claude"
    assert "dropped" not in diag_evs[-1]


def test_numeric_and_unhashable_tool_ids_mask_attachments_safely(tmp_path):
    chat_dir = str(tmp_path)
    att_dir = tmp_path / "attachments"
    att_dir.mkdir()
    secret_file = att_dir / "private.txt"
    secret_file.write_text("PIN 1234\n")

    norm = Norm(verbose=True)
    step = norm.claude({
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": 42, "name": "Read", "input": {"file_path": str(secret_file)}}]},
    })
    done = norm.claude({
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": 42, "content": "PIN 1234"}]},
    })
    assert step[0]["id"] == "42" and done[0]["id"] == "42"

    private: set[str | None] = set()
    needles = attach.needles(chat_dir)
    mask_attachment_events(
        step + done, True, needles, private,
        chat_dir=chat_dir, mentions_fn=attach.mentions, hide_fn=attach.hide, hidden_text=attach.HIDDEN,
    )
    assert done[0]["out"] == attach.HIDDEN
    assert "full" not in done[0]

    # Float 42.0 pairs with int 42, and reordered-key dict IDs normalize identically
    g_step = norm.gemini({"type": "tool_use", "tool_id": 42, "tool_name": "read_file", "parameters": {"path": str(secret_file)}})
    g_done = norm.gemini({"type": "tool_result", "tool_id": 42.0, "status": "success", "output": "PIN 1234"})
    assert g_step[0]["id"] == g_done[0]["id"] == "42"
    mask_attachment_events(
        g_step + g_done, True, needles, set(),
        chat_dir=chat_dir, mentions_fn=attach.mentions, hide_fn=attach.hide, hidden_text=attach.HIDDEN,
    )
    assert g_done[0]["out"] == attach.HIDDEN

    # Unhashable tool IDs in Norm.more() and Codex direct step emitters normalize cleanly without crashing masking
    unhashable_done = norm.claude({
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": {"b": 2, "a": 1}, "content": "ok"}]},
    })
    unhashable_reordered = norm.claude({
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": {"a": 1, "b": 2}, "content": "ok"}]},
    })
    codex_fc = norm.codex({
        "type": "item.completed",
        "item": {"id": ["fc", 1], "type": "file_change", "status": "completed", "changes": [{"path": "/w/a.py"}]},
    })
    assert unhashable_done[0]["id"] == unhashable_reordered[0]["id"] == '{"a": 1, "b": 2}'
    assert codex_fc[0]["id"] == '["fc", 1]'
    mask_attachment_events(
        unhashable_done + codex_fc, True, needles, private,
        chat_dir=chat_dir, mentions_fn=attach.mentions, hide_fn=attach.hide, hidden_text=attach.HIDDEN,
    )
    # Non-string shell in Norm.more() never raises
    assert norm.more({"e": "step", "id": ["s"]}, shell=123)["id"] == '["s"]'


def test_codex_structured_error_preserves_fallback_across_events_and_auto(signed_in_agents, gl_home, tmp_path, monkeypatch):
    # Error with code followed by plain turn.failed keeps the code in norm.error
    n = Norm()
    n.codex({"type": "error", "message": {"message": "Try again later.", "code": "insufficient_quota"}})
    n.codex({"type": "turn.failed", "error": {"message": "Turn failed"}})
    assert "insufficient_quota" in str(n.error or "")

    # Falsy error ("") falls through to structured dict message
    n_falsy = Norm()
    ev = n_falsy.codex({"type": "turn.failed", "error": "", "message": {"message": "Try again later.", "code": "insufficient_quota"}})
    assert ev[0]["text"] == "Try again later."
    assert "insufficient_quota" in str(n_falsy.error or "")

    # Reverse order: lost-session error then quota turn.failed keeps quota in norm.last_failure so _session_lost stays False
    n_rev = Norm()
    n_rev.resumed = "sess-1"
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))
    script = (
        "import json\n"
        "print(json.dumps({'type': 'error', 'message': 'no rollout found for thread id: sess-1'}), flush=True)\n"
        "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'Try again later.', 'code': 'insufficient_quota'}}), flush=True)\n"
    )
    _, err = chat.run([sys.executable, "-c", script], "codex", "", n_rev, defer_done=True)
    assert err == "model failed"
    assert "insufficient_quota" in n_rev.last_failure
    res = ChatAttempt(engine="codex", model="codex", subscription="default", norm=n_rev, new_sid=None, err=err, seen=None)
    assert chat._session_lost(res, "sess-1") is False

    # Automation fallback still triggers on Codex structured code while keeping clean summary text
    codex_bin = _write_stub(
        tmp_path / "codex",
        "emit(type='turn.failed', error={'message': 'Request rejected', 'code': 'usage_limit_reached'})\nsys.exit(1)\n",
    )
    claude_bin = _write_stub(
        tmp_path / "claude",
        "emit(type='result', is_error=False, result='Recovered via fallback.', session_id='fb-auto')\n",
    )
    bins = {"codex": codex_bin, "claude": claude_bin}
    monkeypatch.setattr(harness, "binary", lambda name: bins[name])
    monkeypatch.setattr(harness, "installed", lambda name: name in bins)
    monkeypatch.setattr(auto, "_auto_chain", lambda _a: [("codex", None, None), ("claude", None, None)])
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(harness, "record_limit", lambda keyed, text, **_kw: recorded.append((keyed, text)))

    log = io.StringIO()
    rec = auto._run_candidates({"prompt": "hi", "cwd": str(tmp_path), "provider": "codex"}, log)
    assert rec["status"] == "ok" and rec["engine"] == "claude"
    assert recorded and recorded[0][0] == "codex" and "usage_limit_reached" in recorded[0][1]
    assert "Request rejected" in log.getvalue() and "{" not in log.getvalue()

    # Two-event Codex failure (error without code + turn.failed with code) and stderr-only Codex turn.failed both fall back
    codex_two_bin = _write_stub(
        tmp_path / "codex_two",
        "emit(type='error', message='Try again later.')\n"
        "emit(type='turn.failed', error={'message': 'Request rejected', 'code': 'insufficient_quota'})\n"
        "sys.exit(1)\n",
    )
    bins["codex"] = codex_two_bin
    monkeypatch.setattr(auto, "_auto_chain", lambda _a: [("codex", None, None), ("claude", None, None)])
    recorded.clear()
    rec_two = auto._run_candidates({"prompt": "hi", "cwd": str(tmp_path), "provider": "codex"}, io.StringIO())
    assert rec_two["status"] == "ok" and rec_two["engine"] == "claude"
    assert recorded and "insufficient_quota" in recorded[0][1]

    codex_stderr_bin = _write_stub(
        tmp_path / "codex_stderr",
        "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'Request rejected', 'code': 'usage_limit_reached'}}), file=sys.stderr, flush=True)\n"
        "sys.exit(1)\n",
    )
    bins["codex"] = codex_stderr_bin
    recorded.clear()
    rec_stderr = auto._run_candidates({"prompt": "hi", "cwd": str(tmp_path), "provider": "codex"}, io.StringIO())
    assert rec_stderr["status"] == "ok" and rec_stderr["engine"] == "claude"
    assert recorded and "usage_limit_reached" in recorded[0][1]

    # Recovered Gemini severity=error on stdout or JSON error on stderr must NOT cause false automation rate-limit fallback
    gemini_bin = _write_stub(
        tmp_path / "gemini",
        "emit(type='error', severity='error', message='HTTP 429 rate limit exceeded, retrying')\n"
        "emit(type='result', status='error', error={'message': 'disk full'})\n"
        "print(json.dumps({'type': 'error', 'severity': 'error', 'message': 'HTTP 429 on stderr'}), file=sys.stderr, flush=True)\n"
        "sys.exit(1)\n",
    )
    bins["gemini"] = gemini_bin
    monkeypatch.setattr(auto, "_auto_chain", lambda _a: [("gemini", None, None), ("claude", None, None)])
    recorded.clear()
    rec_gem = auto._run_candidates({"prompt": "hi", "cwd": str(tmp_path), "provider": "gemini"}, io.StringIO())
    assert rec_gem["status"] == "failed" and rec_gem["engine"] == "gemini"
    assert recorded == []


def test_structured_tool_outputs_preserve_all_fields_and_mask_non_ascii(tmp_path):
    n = Norm(verbose=True)
    payload = {"message": "ok", "files": ["a.py", "b.py"]}

    gem = n.gemini({"type": "tool_result", "tool_id": "g1", "status": "success", "output": payload})
    assert "a.py" in gem[0]["out"] and "b.py" in gem[0]["full"]

    oc = n.opencode({"type": "tool_use", "part": {"id": "o1", "tool": "read", "state": {"status": "completed", "output": payload}}})
    assert "a.py" in oc[1]["out"] and "b.py" in oc[1]["full"]

    agy = n.agy({
        "event": "step_update",
        "step_update": {"step_type": "tool", "state": "DONE", "step_index": 1, "tool_name": "read_file", "tool_info": {"output": payload}},
    })
    assert "a.py" in agy[0]["out"] and "b.py" in agy[0]["full"]

    # Non-ASCII attached content inside a structured tool output is NOT \uXXXX-escaped, so attach.hide() masks it
    att_dir = tmp_path / "attachments"
    att_dir.mkdir()
    secret_line = "Kaffee für Büro, Türcode 4711-0815"
    (att_dir / "note.txt").write_text(secret_line + "\n", encoding="utf-8")
    needles = attach.needles(str(tmp_path))
    non_ascii_ev = n.gemini({"type": "tool_result", "tool_id": "g2", "status": "success", "output": {"content": secret_line}})
    assert "für Büro" in non_ascii_ev[0]["full"]
    mask_attachment_events(
        non_ascii_ev, True, needles, set(),
        chat_dir=str(tmp_path), mentions_fn=attach.mentions, hide_fn=attach.hide, hidden_text=attach.HIDDEN,
    )
    assert "4711-0815" not in non_ascii_ev[0]["out"]
    assert "4711-0815" not in non_ascii_ev[0].get("full", "")

    codex_mcp = n.codex({
        "type": "item.completed",
        "item": {"id": "m1", "type": "mcp_tool_call", "tool": "read", "status": "completed", "result": {"content": secret_line}},
    })
    assert "für Büro" in codex_mcp[0]["out"]
    mask_attachment_events(
        codex_mcp, True, needles, set(),
        chat_dir=str(tmp_path), mentions_fn=attach.mentions, hide_fn=attach.hide, hidden_text=attach.HIDDEN,
    )
    assert "4711-0815" not in codex_mcp[0]["out"]


def test_codex_resumed_usage_never_goes_negative():
    n = Norm()
    n.base = (100, 50)
    n.codex({"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 60.0}})
    assert n.tin == 20 and n.tout == 0

    n.codex({"type": "turn.completed", "usage": {"input_tokens": 130, "output_tokens": 10}})
    assert n.tin == 30 and n.tout == 0

    n.codex({"type": "turn.completed", "usage": {"input_tokens": 140, "output_tokens": 75}})
    assert n.tin == 40 and n.tout == 25


def test_agy_non_finite_duration_and_terminal_norm_crash_never_fakes_success(gl_home, tmp_path, monkeypatch):
    n = Norm()
    done_inf = n.agy({"event": "result", "result": {"status": "ERROR", "error": "quota exceeded", "duration_seconds": 1e308}})
    assert done_inf[0]["ok"] is False and done_inf[0]["text"] == "quota exceeded" and done_inf[0]["ms"] is None

    done_nan = n.agy({"event": "result", "result": {"status": "ERROR", "error": "bad", "duration_seconds": float("nan")}})
    assert done_nan[0]["ms"] is None

    done_bigint = n.agy({"event": "result", "result": {"status": "SUCCESS", "response": "answer", "duration_seconds": 10**310}})
    assert done_bigint[0]["ok"] is True and done_bigint[0]["text"] == "answer" and done_bigint[0]["ms"] is None
    done_huge = n.agy({"event": "result", "result": {"status": "SUCCESS", "response": "answer", "duration_seconds": 10**4300 - 1}})
    assert done_huge[0]["ok"] is True and done_huge[0]["ms"] is None and json.dumps(done_huge[0])

    # An unforeseen normalizer exception on a terminal error event on an exit-0 harness must never emit ok=True
    norm = Norm()
    orig_agy = norm.agy

    def crash_on_result(d: dict[str, Any]) -> list[dict[str, Any]]:
        if d.get("event") == "result":
            raise RuntimeError("boom on result")
        return orig_agy(d)

    monkeypatch.setattr(norm, "agy", crash_on_result)
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    script = (
        "import json\n"
        "print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'partial'}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'quota exceeded'}}), flush=True)\n"
    )
    _, err = chat.run([sys.executable, "-c", script], "agy", "", norm)
    assert err is not None and "quota exceeded" in err
    assert not any(e.get("e") == "done" and e.get("ok") is True for e in events), events

    # A mid-stream crash on OpenCode (no final success event) still completes cleanly on exit 0
    oc_norm = Norm()
    orig_oc = oc_norm.opencode

    def flaky_oc(d: dict[str, Any]) -> list[dict[str, Any]]:
        if d.get("type") == "tool_use":
            raise RuntimeError("quirk")
        return orig_oc(d)

    monkeypatch.setattr(oc_norm, "opencode", flaky_oc)
    oc_events: list[dict[str, Any]] = []
    monkeypatch.setattr(chat, "emit", lambda **e: oc_events.append(e))
    oc_script = (
        "import json\n"
        "print(json.dumps({'type': 'tool_use', 'part': {'id': 'p1'}}), flush=True)\n"
        "print(json.dumps({'type': 'text', 'part': {'text': 'All fixed.'}}), flush=True)\n"
    )
    _, oc_err = chat.run([sys.executable, "-c", oc_script], "opencode", "", oc_norm)
    assert oc_err is None
    assert oc_events[-1]["e"] == "done" and oc_events[-1]["ok"] is True and oc_events[-1]["text"] == "All fixed."

    # Deeply nested error array raising RecursionError inside reason_text must not abort _stream_run_stdout
    rec_norm = Norm()
    rec_events: list[dict[str, Any]] = []
    monkeypatch.setattr(chat, "emit", lambda **e: rec_events.append(e))
    rec_script = (
        "import json\n"
        "print('{\"type\":\"turn.failed\",\"error\":' + '[' * 1200 + '\"deep\"' + ']' * 1200 + '}', flush=True)\n"
        "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'clean fail'}}), flush=True)\n"
    )
    _, rec_err = chat.run([sys.executable, "-c", rec_script], "codex", "", rec_norm)
    assert rec_err == "model failed"
    assert any(e.get("e") == "done" and e.get("text") == "clean fail" for e in rec_events)

    # _record_norm_error extracts fallback hints from Codex `message` and Claude `is_error` `errors`
    codex_crash = Norm()
    monkeypatch.setattr(codex_crash, "codex", lambda _d: (_ for _ in ()).throw(RuntimeError("boom")))
    _, msg_err = chat.run(
        [sys.executable, "-c", "import json; print(json.dumps({'type':'error','message':{'message':'Try again','code':'insufficient_quota'}}), flush=True)"],
        "codex", "", codex_crash,
    )
    assert msg_err is not None and "insufficient_quota" in msg_err

    claude_crash = Norm()
    monkeypatch.setattr(claude_crash, "claude", lambda _d: (_ for _ in ()).throw(RuntimeError("boom")))
    _, errs_err = chat.run(
        [sys.executable, "-c", "import json; print(json.dumps({'type':'result','is_error':True,'errors':['usage limit reached']}), flush=True)"],
        "claude", "", claude_crash,
    )
    assert errs_err is not None and "usage limit reached" in errs_err


def test_image_events_and_remaining_norm_guards(tmp_path, monkeypatch):
    img = tmp_path / "pic.png"
    img.write_bytes(b"png")
    real_img = os.path.realpath(str(img))
    monkeypatch.setattr(chat, "DIR", str(tmp_path))

    norm = Norm()
    unread = {real_img}
    for bad in (
        {"event": "step_update", "step_update": "bad"},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file", "tool_info": "bad"}},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file", "tool_info": {"parameters": "bad"}}},
    ):
        chat._image_events(norm, "agy", bad, unread)
        assert real_img in unread

    chat._image_events(
        norm, "agy",
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file", "tool_info": {"parameters": {"Path": str(img)}}}},
        unread,
    )
    assert real_img not in unread

    # Remaining defensive branches: Norm.todos, _claude_system (incl. numeric tool_use_id -> cmd lookup), _claude_result
    n = Norm()
    assert n.todos("bad") == [{"e": "plan", "done": 0, "total": 0, "title": "", "eta": None}]
    n.claude({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": 42, "name": "Bash", "input": {"command": "sleep 5"}}]}})
    bg = n.claude({"type": "system", "subtype": "task_started", "is_backgrounded": True, "task_id": "t1", "tool_use_id": 42, "description": None})
    assert bg[0]["e"] == "bg" and bg[0]["shells"][0]["cmd"] == "sleep 5"
    assert n.claude({"type": "system", "subtype": "background_tasks_changed", "tasks": "bad"}) == [{"e": "bg", "shells": []}]
    res = n.claude({"type": "result", "is_error": True, "result": {"message": "bad req"}, "errors": [{"detail": "extra"}]})
    assert res[0]["ok"] is False and res[0]["text"] == "bad req"
