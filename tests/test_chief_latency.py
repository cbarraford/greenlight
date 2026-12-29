"""Tests for Chief responsiveness optimizations (disk CLI cap cache, fast process_start, kqueue FileWaiter, import hygiene)."""
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import diag
import harness
from _gl import proc as gl_proc
from chat_core import fast_entry, warm_pool

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def test_takes_flag_disk_cache_avoids_repeat_help(gl_home, tmp_path):
    counter = tmp_path / "count"
    fake = tmp_path / "fake-claude"
    fake.write_text(
        f"#!/bin/sh\necho x >> {counter}\necho '  --system-prompt-snapshot <on|off>'\n"
    )
    fake.chmod(0o700)
    harness._takes_flag.cache_clear()
    assert harness._takes_flag(str(fake), "--system-prompt-snapshot") is True
    assert len(counter.read_text().splitlines()) == 1

    # Clearing the in-process lru_cache must still hit the on-disk cli-caps.json cache.
    harness._takes_flag.cache_clear()
    assert harness._takes_flag(str(fake), "--system-prompt-snapshot") is True
    assert len(counter.read_text().splitlines()) == 1

    # Changing the binary's size/mtime must invalidate the disk cache and re-probe.
    fake.write_text(f"#!/bin/sh\necho x >> {counter}\necho '  --model <model>'\n")
    harness._takes_flag.cache_clear()
    assert harness._takes_flag(str(fake), "--system-prompt-snapshot") is False
    assert len(counter.read_text().splitlines()) == 2


def test_takes_flag_does_not_cache_nonzero_failure(gl_home, tmp_path):
    flag_file = tmp_path / "fail_once"
    flag_file.write_text("1")
    fake = tmp_path / "flaky-claude"
    fake.write_text(
        f"#!/bin/sh\nif [ -f {flag_file} ]; then rm {flag_file}; exit 1; fi\necho '  --system-prompt-snapshot'\n"
    )
    fake.chmod(0o700)
    harness._takes_flag.cache_clear()
    assert harness._takes_flag(str(fake), "--system-prompt-snapshot") is False
    # Transient non-zero failure must NOT be persisted in cli-caps.json; next probe succeeds.
    harness._takes_flag.cache_clear()
    assert harness._takes_flag(str(fake), "--system-prompt-snapshot") is True


def test_fast_entry_constants_match_chat_and_scope(tmp_path):
    import chat
    from chat_core import scope

    assert fast_entry.TURN_GEN == chat.TURN_GEN == "GREENLIGHT_TURN_GEN"
    assert fast_entry.GENERATION == scope.GENERATION == "conversation.gen"
    assert fast_entry.TURN_GRACE == chat.TURN_GRACE == 10
    chat_dir = str(tmp_path / "chat")
    gen, _ = fast_entry._read_markers(chat_dir)
    assert gen
    assert (tmp_path / "chat" / "conversation.gen").read_text().strip() == gen
    assert (tmp_path / "chat" / "conversation.lock").exists()
    assert not (tmp_path / "chat" / "generation").exists()
    assert not (tmp_path / "chat" / "scope.lock").exists()


def test_fast_entry_tells_a_turn_which_stop_came_before_it(tmp_path):
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    stub = tmp_path / "stub_chat.py"
    stub.write_text("import json, os\nprint(json.dumps({'e': 'done', 'stop': os.environ['GREENLIGHT_TURN_STOP']}))\nprint(json.dumps({'e': 'end'}))\n")
    code = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); from chat_core import fast_entry; sys.exit(fast_entry.maybe_run_fast({str(stub)!r}, ['send']))"
    for stop in ("", "s1"):
        if stop:
            (chat_dir / fast_entry.LAST_STOP).write_text(stop)
        out = subprocess.check_output([sys.executable, "-c", code], input="hello", text=True, env=os.environ | {"CHAT_DIR": str(chat_dir)})
        assert next(e for e in map(json.loads, out.splitlines()) if e["e"] == "done")["stop"] == stop


def test_fast_entry_captures_stop_before_stdin_upload(tmp_path):
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    (chat_dir / fast_entry.LAST_STOP).write_text("s1")
    stub = tmp_path / "stub_chat.py"
    stub.write_text("import json, os\nprint(json.dumps({'e': 'done', 'stop': os.environ['GREENLIGHT_TURN_STOP']}))\nprint(json.dumps({'e': 'end'}))\n")
    code = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); from chat_core import fast_entry; sys.exit(fast_entry.maybe_run_fast({str(stub)!r}, ['send']))"
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ | {"CHAT_DIR": str(chat_dir)},
    )
    try:
        # _read_markers snapshots markers and releases conversation.lock before turns/ is created and sys.stdin.read() blocks.
        deadline = time.monotonic() + 5.0
        while not (chat_dir / fast_entry.TURNS).is_dir():
            assert time.monotonic() < deadline, "maybe_run_fast did not snapshot markers before stdin"
            time.sleep(0.01)
        (chat_dir / fast_entry.LAST_STOP).write_text("s2")
        out, err = proc.communicate("hello", timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, err
    assert next(e for e in map(json.loads, out.splitlines()) if e["e"] == "done")["stop"] == "s1"


def test_fast_entry_last_stop_ignores_corrupt_contents(tmp_path):
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    stub = tmp_path / "stub_chat.py"
    stub.write_text("import json, os\nprint(json.dumps({'e': 'done', 'stop': os.environ['GREENLIGHT_TURN_STOP']}))\nprint(json.dumps({'e': 'end'}))\n")
    code = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); from chat_core import fast_entry; sys.exit(fast_entry.maybe_run_fast({str(stub)!r}, ['send']))"
    for raw in (b"\xff\xfe", b"\x00" * 32, b"s1\x00s2", b"a" * 200):
        (chat_dir / fast_entry.LAST_STOP).write_bytes(raw)
        assert fast_entry.last_stop(str(chat_dir)) == ""
        out = subprocess.check_output([sys.executable, "-c", code], input="hello", text=True, env=os.environ | {"CHAT_DIR": str(chat_dir)})
        assert next(e for e in map(json.loads, out.splitlines()) if e["e"] == "done")["stop"] == ""


def test_fast_entry_maybe_run_fast_send_and_follow(tmp_path, monkeypatch):
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    monkeypatch.setenv("CHAT_DIR", str(chat_dir))
    stub = tmp_path / "stub_chat.py"
    stub.write_text(
        "import json, os, sys\n"
        "gen = os.environ.get('GREENLIGHT_TURN_GEN', '')\n"
        "print(json.dumps({'e': 'done', 'ok': True, 'text': f'gen={gen}', 'context': 0, 'window': None, 'ms': 1}), flush=True)\n"
        "print(json.dumps({'e': 'end'}), flush=True)\n"
    )
    out = subprocess.check_output(
        [
            sys.executable, "-c",
            f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); "
            f"from chat_core import fast_entry; "
            f"sys.exit(fast_entry.maybe_run_fast({str(stub)!r}, ['send']))",
        ],
        input="hello",
        text=True,
        env=os.environ | {"CHAT_DIR": str(chat_dir)},
    )
    events = [json.loads(line) for line in out.splitlines() if line.strip()]
    turn_ev = next(e for e in events if e.get("e") == "turn")
    done_ev = next(e for e in events if e.get("e") == "done")
    expected_gen = (chat_dir / "conversation.gen").read_text().strip()
    assert done_ev["ok"] is True
    assert done_ev["text"] == f"gen={expected_gen}"
    # Follow on the completed turn replays the same done event cleanly.
    follow_out = subprocess.check_output(
        [
            sys.executable, "-c",
            f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); "
            f"from chat_core import fast_entry; "
            f"sys.exit(fast_entry.maybe_run_fast({str(stub)!r}, ['follow', {turn_ev['id']!r}]))",
        ],
        text=True,
        env=os.environ | {"CHAT_DIR": str(chat_dir)},
    )
    assert any(json.loads(line).get("e") == "done" for line in follow_out.splitlines() if line.strip())


def test_warm_pool_key_ignores_system_prompt_snapshot():
    base = ["claude", "-p", "--output-format", "stream-json"]
    k1 = warm_pool.warm_key("claude", base, {"A": "1"})
    k2 = warm_pool.warm_key("claude", [*base, "--resume", "s1", "--system-prompt-snapshot", "off"], {"A": "1"})
    assert k1 == k2


def test_warm_pool_fresh_session_env_and_mid_turn_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "1")
    fake = tmp_path / "fake-claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    text = msg['message']['content']\n"
        "    if text == 'block':\n"
        "        print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-blk'}), flush=True)\n"
        "        time.sleep(30)\n"
        "    val = os.environ.get('TEST_LEAK_VAR', 'unset')\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-1'}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': f'{os.getpid()}:{val}', 'is_error': False, 'session_id': 's-1'}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    cmd = [str(fake), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    base_env = {k: v for k, v in os.environ.items() if k != "TEST_LEAK_VAR"}
    try:
        # Turn 1 with TEST_LEAK_VAR=leaked
        p1 = warm_pool.start_warm_turn(chat_dir, str(SCRIPTS / "chat.py"), "claude", cmd, "t1", env=base_env | {"TEST_LEAK_VAR": "leaked"})
        assert p1 is not None
        r1 = next(x["result"] for x in (json.loads(line) for line in p1.stdout) if x.get("type") == "result")
        p1.close()
        pid1, val1 = r1.split(":", 1)
        assert val1 == "leaked"

        # Turn 2 with sid=None (fresh session) and TEST_LEAK_VAR removed -> MUST spawn a fresh child without TEST_LEAK_VAR!
        p2 = warm_pool.start_warm_turn(chat_dir, str(SCRIPTS / "chat.py"), "claude", cmd, "t2", sid=None, env=base_env)
        assert p2 is not None
        r2 = next(x["result"] for x in (json.loads(line) for line in p2.stdout) if x.get("type") == "result")
        p2.close()
        pid2, val2 = r2.split(":", 1)
        assert pid2 != pid1
        assert val2 == "unset"

        # Turn 3 blocks; calling warm_pool.reset() mid-turn must interrupt it immediately with _warm_eof rc=-15.
        p3 = warm_pool.start_warm_turn(chat_dir, str(SCRIPTS / "chat.py"), "claude", cmd, "block", sid=None, env=base_env)
        assert p3 is not None
        first_line = json.loads(p3.stdout.readline())
        assert first_line.get("session_id") == "s-blk"
        t0 = time.monotonic()
        warm_pool.reset(chat_dir)
        assert time.monotonic() - t0 < 1.5
        rest = [json.loads(line) for line in p3.stdout]
        p3.close()
        assert any(x.get("_warm_eof") and x.get("rc") == -15 for x in rest)
    finally:
        warm_pool.reset(chat_dir)


def test_chat_run_warm_mid_turn_crash_reports_error(gl_home, tmp_path, monkeypatch):
    import chat
    from chat_norm import Norm

    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "1")
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    monkeypatch.setattr(chat, "DIR", chat_dir)
    monkeypatch.setattr(chat, "SCOPE_DIR", None)
    monkeypatch.setattr(chat, "SCOPE_EXPECTED", None)
    monkeypatch.setattr(chat, "SCOPE_TURN_TOKEN", None)
    fake = tmp_path / "crash-claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdin.readline()\n"
        "print(json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'partial'}}}), flush=True)\n"
        "print('fatal boom', file=sys.stderr, flush=True)\n"
        "sys.exit(2)\n"
    )
    fake.chmod(0o700)
    emitted: list[dict] = []
    monkeypatch.setattr(chat, "emit", lambda **kw: emitted.append(kw))
    cmd = [str(fake), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    try:
        res = chat._run_warm(cmd, "claude", "hi", Norm())
        assert res is not None
        _sid, err = res
        assert err is not None and "fatal boom" in err
        assert not any(e.get("e") == "done" and e.get("ok") is True for e in emitted)
    finally:
        warm_pool.reset(chat_dir)


def test_chat_scope_sig_invalidates_on_control_file_change(tmp_path, monkeypatch):
    import chat

    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    monkeypatch.setattr(chat, "DIR", chat_dir)
    s0 = chat._scope_sig()
    (tmp_path / "chat" / chat.ACTIVE_TURN).write_text('{"cancelled":false}')
    s1 = chat._scope_sig()
    assert s1 != s0
    (tmp_path / "chat" / chat.ACTIVE_TURN).write_text('{"cancelled":true}')
    s2 = chat._scope_sig()
    assert s2 != s1


def test_chat_run_warm_scope_cancel_and_concurrent_busy(gl_home, tmp_path, monkeypatch):
    import chat
    from chat_norm import Norm

    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "1")
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    monkeypatch.setattr(chat, "DIR", chat_dir)
    monkeypatch.setattr(chat, "SCOPE_DIR", None)
    monkeypatch.setattr(chat, "SCOPE_EXPECTED", None)
    monkeypatch.setattr(chat, "SCOPE_TURN_TOKEN", None)
    ready_file = tmp_path / "t1_started"
    fake = tmp_path / "slow-claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys, time\n"
        f"ready = pathlib.Path({str(ready_file)!r})\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    text = msg['message']['content']\n"
        "    if text == 'silent':\n"
        "        time.sleep(30)\n"
        "    if text == 'first':\n"
        "        ready.write_text('1')\n"
        "    time.sleep(0.4)\n"
        "    print(json.dumps({'type': 'result', 'result': f'ok:{text}', 'is_error': False, 'session_id': 's-busy'}), flush=True)\n"
    )
    fake.chmod(0o700)
    emitted: list[dict] = []
    monkeypatch.setattr(chat, "emit", lambda **kw: emitted.append(kw))
    cmd = [str(fake), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    try:
        # 1) Concurrent second turn gets "busy" and falls back (returns None) WITHOUT killing Turn 1!
        t1_res: list[object] = []
        t1 = threading.Thread(target=lambda: t1_res.append(chat._run_warm(cmd, "claude", "first", Norm())))
        t1.start()
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready_file.exists()
        res2 = chat._run_warm(cmd, "claude", "second", Norm())
        assert res2 is None  # clean cold fallback on busy
        t1.join(timeout=5)
        assert t1_res and t1_res[0] == (None, None)  # Turn 1 still finished cleanly!

        # 2) Scope cancellation while warm child is silently blocked does not deadlock and returns "Stopped" (not None).
        (tmp_path / "chat" / chat.ACTIVE_TURN).write_text(json.dumps({"token": "tok1", "cancelled": False}))
        monkeypatch.setattr(chat, "SCOPE_DIR", chat_dir)
        monkeypatch.setattr(chat, "SCOPE_TURN_TOKEN", "tok1")

        def cancel_soon():
            time.sleep(0.15)
            (tmp_path / "chat" / chat.ACTIVE_TURN).write_text(json.dumps({"token": "tok1", "cancelled": True}))

        tc = threading.Thread(target=cancel_soon)
        tc.start()
        t0 = time.monotonic()
        res_cancel = chat._run_warm(cmd, "claude", "silent", Norm())
        elapsed = time.monotonic() - t0
        tc.join()
        assert elapsed < 2.0
        assert res_cancel is not None and res_cancel[1] == "Stopped"
    finally:
        warm_pool.reset(chat_dir)


def test_process_start_live_and_missing():
    b1 = gl_proc.process_start(os.getpid())
    b2 = gl_proc.process_start(os.getpid())
    assert b1 and b1 == b2
    assert gl_proc.process_start(999_999_999) is None


def test_chat_import_does_not_pull_greenlight_or_auto():
    code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import chat; "
        "print(json.dumps({'greenlight': 'greenlight' in sys.modules, 'auto': 'auto' in sys.modules}))"
    )
    out = subprocess.check_output([sys.executable, "-c", code], text=True)
    res = json.loads(out)
    assert res == {"greenlight": False, "auto": False}


def test_file_waiter_wakes_promptly_on_append(tmp_path):
    log = tmp_path / "turn.jsonl"
    log.write_bytes(b"")
    with open(log, "rb") as fh:
        waiter = fast_entry.FileWaiter(fh)
        try:
            if sys.platform == "darwin":
                assert waiter._kq is not None

            def writer():
                time.sleep(0.02)
                with open(log, "ab") as w:
                    w.write(b'{"e":"text","delta":"hi"}\n')
                    w.flush()

            t = threading.Thread(target=writer)
            t.start()
            t0 = time.monotonic()
            timeout = 1.0 if waiter._kq is not None else 0.05
            waiter.wait(timeout)
            elapsed = time.monotonic() - t0
            t.join()
            if waiter._kq is not None:
                # kqueue wakes promptly on append instead of waiting out the 1.0s timeout.
                assert elapsed < 0.3
            else:
                # Sleep fallback sleeps for the requested poll interval.
                assert elapsed >= 0.04
            assert fh.readline() == b'{"e":"text","delta":"hi"}\n'
        finally:
            waiter.close()


def test_warm_pool_reuses_live_child_across_turns(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "1")
    fake = tmp_path / "fake-claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    text = msg['message']['content']\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-warm'}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': f'{os.getpid()}:{text}', 'is_error': False, 'session_id': 's-warm'}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    cmd = [str(fake), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    try:
        p1 = warm_pool.start_warm_turn(chat_dir, str(SCRIPTS / "chat.py"), "claude", cmd, "first")
        assert p1 is not None
        lines1 = [json.loads(x) for x in p1.stdout]
        p1.close()
        res1 = next(x["result"] for x in lines1 if x.get("type") == "result")

        p2 = warm_pool.start_warm_turn(chat_dir, str(SCRIPTS / "chat.py"), "claude", [*cmd, "--resume", "s-warm"], "second", sid="s-warm")
        assert p2 is not None
        lines2 = [json.loads(x) for x in p2.stdout]
        p2.close()
        res2 = next(x["result"] for x in lines2 if x.get("type") == "result")

        pid1, pid2 = res1.split(":", 1)[0], res2.split(":", 1)[0]
        assert pid1 == pid2  # exact same live child PID reused across turns!
        assert res1.endswith(":first") and res2.endswith(":second")
    finally:
        warm_pool.reset(chat_dir)


def test_agy_child_is_replaced_after_a_denial(tmp_path, monkeypatch):
    """A live agy process repeats an old denial in every later result, which failed turns that had an answer."""
    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "1")
    fake = tmp_path / "fake-agy"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "denied = []\n"
        "for line in sys.stdin:\n"
        "    denied += [{'action': 'command'}] if 'deny' in line else []\n"
        "    print(json.dumps({'event': 'result', 'conversation_id': 'c1', 'result': {'status': 'SUCCESS', 'response': str(os.getpid()),\n"
        "                      'denied_actions': denied}}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)

    def turn(text, sid):
        p = warm_pool.start_warm_turn(chat_dir, str(SCRIPTS / "chat.py"), "agy", [str(fake), "--output-format", "stream-json"], text, sid=sid)
        assert p is not None
        lines = [json.loads(x) for x in p.stdout]
        p.close()
        return next(x["result"] for x in lines if x.get("event") == "result")

    try:
        denied, clean, again = turn("deny", None), turn("ping", "c1"), turn("ping", "c1")
        assert denied["denied_actions"] and not clean["denied_actions"]
        assert denied["response"] != clean["response"] == again["response"]  # replaced once, then reused
    finally:
        warm_pool.reset(chat_dir)


def test_diag_chief_lat_summary():
    events = [
        {"kind": "chief_lat", "via": "live_gemini", "host_kind": "local", "turn_ms": 40, "first_ms": 180, "tts_ms": 220, "done_ms": 900},
        {"kind": "chief_lat", "via": "live_gemini", "host_kind": "local", "turn_ms": 50, "first_ms": 210, "tts_ms": 255, "done_ms": 1000},
        {"kind": "chief_lat", "via": "live_openai", "host_kind": "remote", "turn_ms": 60, "first_ms": 240, "tts_ms": 290, "done_ms": 1100},
    ]
    res = diag.chief_lat(events)
    assert res["n"] == 3
    assert res["via"] == {"live_gemini": 2, "live_openai": 1}
    assert res["first_ms"]["p50"] == 210.0
    assert res["tts_ms"]["p50"] == 255.0


def test_warm_pool_helpers_and_framing(tmp_path, monkeypatch):
    import socket

    assert warm_pool.sock_path("/tmp/gl-short").endswith("warm.sock")
    long_dir = tmp_path / ("x" * 110)
    long_dir.mkdir(parents=True)
    sp = warm_pool.sock_path(str(long_dir))
    assert len(sp.encode("utf-8")) <= 98 and sp.endswith(".sock")

    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "0")
    assert not warm_pool.enabled()
    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "1")
    assert warm_pool.enabled()

    assert warm_pool._extract_sid("claude", {"session_id": "s1"}) == "s1"
    assert warm_pool._extract_sid("claude", {"session_id": ""}) is None
    assert warm_pool._extract_sid("agy", {"conversation_id": "c1"}) == "c1"
    assert warm_pool._extract_sid("agy", {"session_id": "c2"}) == "c2"
    assert warm_pool._extract_sid("other", {"session_id": "x"}) is None

    assert warm_pool._is_turn_done("claude", {"type": "result"})
    assert not warm_pool._is_turn_done("claude", {"type": "assistant"})
    assert warm_pool._is_turn_done("agy", {"event": "result"})
    assert not warm_pool._is_turn_done("other", {"type": "result"})

    cmd, payload = warm_pool.format_warm_cmd("claude", ["claude", "--output-format", "stream-json"], "hello")
    assert "--input-format" in cmd and json.loads(payload)["message"]["content"] == "hello"
    pre = '{"type":"user","message":{"role":"user","content":"hi"}}'
    _, payload2 = warm_pool.format_warm_cmd("claude", cmd, pre)
    assert payload2 == pre + "\n"
    _, payload3 = warm_pool.format_warm_cmd("agy", ["agy"], "ping")
    assert payload3 == "ping\n"

    k1 = warm_pool.warm_key("claude", ["claude", "--resume", "a"], {"A": "1"})
    k2 = warm_pool.warm_key("claude", ["claude", "--resume", "b"], {"A": "1"})
    assert k1 == k2

    a, b = socket.socketpair()
    with a, b:
        a.sendall(b'{"op":"reset"}\n')
        assert warm_pool._read_req(b) == ({"op": "reset"}, False)
    a, b = socket.socketpair()
    with a, b:
        a.sendall(b"[1,2]\n")
        assert warm_pool._read_req(b) == (None, False)
    a, b = socket.socketpair()
    with a, b:
        a.sendall(b"x" * 64)
        assert warm_pool._read_req(b, limit=32) == (None, True)


def test_warm_worker_lifecycle_errors_and_control(tmp_path):
    import socket

    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    worker = warm_pool._WarmWorker(chat_dir)

    # 1) Spawn failure
    c1, s1 = socket.socketpair()
    with c1, s1:
        worker.handle_turn(s1, {"engine": "claude", "key": "k", "cmd": ["/nonexistent/bin/nope"], "payload": "hi\n"})
        assert json.loads(c1.recv(4096).decode()) == {"_warm_err": "spawn_failed"}

    # 2) Happy path + reuse + _WarmWorker._handle_conn + WarmStreamProc facade
    fake = tmp_path / "echo-claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "for line in sys.stdin:\n"
        "    if 'die' in line:\n"
        "        sys.stderr.write('boom-err\\n'); sys.stderr.flush(); sys.exit(7)\n"
        "    if 'slow' in line:\n"
        "        print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's1'}), flush=True)\n"
        "        time.sleep(5)\n"
        "    print(json.dumps({'type': 'result', 'result': str(os.getpid()), 'session_id': 's1'}), flush=True)\n"
    )
    fake.chmod(0o700)

    def _run_pair(req):
        cli, srv_conn = socket.socketpair()

        def _serve():
            with srv_conn:
                warm_pool._handle_conn(srv_conn, worker)

        t = threading.Thread(target=_serve)
        t.start()
        cli.sendall((json.dumps(req) + "\n").encode())
        wp = warm_pool.WarmStreamProc(cli)
        assert wp.poll() is None and wp.wait() == 1
        lines = [json.loads(x) for x in wp.stdout]
        wp.returncode = 0
        assert wp.poll() == 0 and wp.wait() == 0
        wp.abort()
        wp.close()
        t.join(timeout=5)
        return lines

    try:
        l1 = _run_pair({"op": "turn", "engine": "claude", "key": "k1", "cmd": [str(fake)], "payload": "one\n"})
        l2 = _run_pair({"op": "turn", "engine": "claude", "key": "k1", "sid": "s1", "cmd": [str(fake)], "payload": "two\n"})
        assert l1[0]["result"] == l2[0]["result"]  # reused same child

        # Early EOF with stderr
        l3 = _run_pair({"op": "turn", "engine": "claude", "key": "k1", "sid": "s1", "cmd": [str(fake)], "payload": "die\n"})
        assert l3[-1]["_warm_eof"] is True and l3[-1]["rc"] == 7 and "boom-err" in l3[-1]["stderr"]

        # _handle_conn reset and invalid JSON
        cli, srv_conn = socket.socketpair()
        with cli, srv_conn:
            cli.sendall(b'{"op":"reset"}\n')
            warm_pool._handle_conn(srv_conn, worker)
            assert json.loads(cli.recv(1024).decode()) == {"ok": True}

        cli, srv_conn = socket.socketpair()
        with cli:
            cli.sendall(b"not-json\n")
            with srv_conn:
                warm_pool._handle_conn(srv_conn, worker)
            assert cli.recv(1024) == b""

        # Mid-turn control socket: busy turn + reset abort
        ctrl_dir = tmp_path / "ctrl"
        ctrl_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        sp = warm_pool.sock_path(str(ctrl_dir))
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sp)
        srv.listen(4)
        t: threading.Thread | None = None
        try:
            cli, srv_conn = socket.socketpair()

            def _serve_ctrl():
                with srv_conn:
                    worker.handle_turn(
                        srv_conn, {"engine": "claude", "key": "k2", "cmd": [str(fake)], "payload": "slow\n"}, srv
                    )

            t = threading.Thread(target=_serve_ctrl)
            t.start()
            with cli:
                first_line = cli.recv(4096)
                assert b"init" in first_line
                # Concurrent turn on control socket gets busy
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c_busy:
                    c_busy.connect(sp)
                    c_busy.sendall(b'{"op":"turn"}\n')
                    assert json.loads(c_busy.recv(1024).decode()) == {"_warm_err": "busy"}
                # Reset on control socket aborts the slow turn
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c_rst:
                    c_rst.connect(sp)
                    c_rst.sendall(b'{"op":"reset"}\n')
                    assert json.loads(c_rst.recv(1024).decode()) == {"ok": True}
                tail = cli.recv(4096)
                assert json.loads(tail.decode())["rc"] == -15
        finally:
            if t is not None:
                worker.kill_child()
                t.join(timeout=5)
            srv.close()
            if os.path.exists(sp):
                os.unlink(sp)
    finally:
        worker.kill_child()


def test_warm_pool_serve_forever_and_lock(tmp_path, monkeypatch):
    chat_dir = str(tmp_path / "serve")
    os.makedirs(chat_dir, exist_ok=True)
    monkeypatch.setattr(warm_pool, "IDLE_TIMEOUT", 0.5)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    errors: list[Exception] = []

    def _client():
        try:
            try:
                probe = None
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    probe = warm_pool._connect(chat_dir, timeout=0.05)
                    if probe is not None:
                        break
                    time.sleep(0.01)
                assert probe is not None
                probe.close()
                assert warm_pool._acquire_daemon_lock(chat_dir) is None  # held by serve_forever
            finally:
                warm_pool.reset(chat_dir)
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=_client)
    t.start()
    try:
        assert warm_pool.serve_forever(chat_dir) == 0
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        t.join(timeout=3.0)
    assert not errors, f"client thread failed: {errors[0]!r}"
    assert not t.is_alive()
    assert not os.path.exists(warm_pool.sock_path(chat_dir))
    assert warm_pool.start_warm_turn(chat_dir, str(SCRIPTS / "chat.py"), "codex", ["codex"], "hi") is None


def test_fast_entry_helpers_and_stream_edges(tmp_path, monkeypatch, capsys):
    chat_dir = str(tmp_path / "fe")
    turns = tmp_path / "fe" / fast_entry.TURNS
    turns.mkdir(parents=True)

    # _runner_alive: live pid without birth, dead pid, bad meta fallback
    tid_live = "a" * 32
    log, meta, _ = fast_entry._turn_paths(chat_dir, tid_live)
    Path(log).write_text("")
    fast_entry._write_private(meta, json.dumps({"pid": os.getpid()}))
    assert fast_entry._runner_alive(chat_dir, tid_live)

    tid_dead = "b" * 32
    log_d, meta_d, _ = fast_entry._turn_paths(chat_dir, tid_dead)
    Path(log_d).write_text("")
    fast_entry._write_private(meta_d, json.dumps({"pid": 999_999_999}))
    assert not fast_entry._runner_alive(chat_dir, tid_dead)

    tid_bad = "c" * 32
    log_b, meta_b, _ = fast_entry._turn_paths(chat_dir, tid_bad)
    err_b = fast_entry._turn_err_path(chat_dir, tid_bad)
    full_b = fast_entry._turn_full_path(chat_dir, tid_bad)
    err_live = fast_entry._turn_err_path(chat_dir, tid_live)
    Path(log_b).write_text("")
    Path(err_b).write_text("")
    Path(full_b).write_text("")
    stopped_b, stopped_live = (Path(fast_entry._turn_stopped_path(chat_dir, t)) for t in (tid_bad, tid_live))
    stopped_b.touch()
    stopped_live.touch()
    Path(err_live).write_text("")
    fast_entry._write_private(meta_b, "{not-json")
    assert fast_entry._runner_alive(chat_dir, tid_bad)  # fresh log within TURN_GRACE
    old = time.time() - fast_entry.TURN_KEEP - 100
    os.utime(log_b, (old, old))
    assert not fast_entry._runner_alive(chat_dir, tid_bad)

    # _prune_old_turns removes old dead turn (including .err/.full), keeps fresh live turn
    fast_entry._prune_old_turns(chat_dir)
    assert not os.path.exists(log_b) and not os.path.exists(err_b) and not os.path.exists(full_b)
    assert os.path.exists(log) and os.path.exists(err_live)
    assert not stopped_b.exists() and stopped_live.exists()

    # FileWaiter fallback when kqueue is unavailable or fails
    with open(log, "rb") as fh:
        monkeypatch.setattr(fast_entry.select, "kqueue", None, raising=False)
        w = fast_entry.FileWaiter(fh)
        assert w._kq is None
        w.wait(0.005)
        w.close()

    # follow_stream: invalid tid / missing file -> 3
    assert fast_entry.follow_stream(chat_dir, "bad-id") == 3
    assert fast_entry.follow_stream(chat_dir, "f" * 32) == 3

    # follow_stream: skips bad JSON / non-dict, emits ended when END arrives before done
    tid_end = "d" * 32
    log_e, _, _ = fast_entry._turn_paths(chat_dir, tid_end)
    with open(log_e, "w") as fh:
        fh.write("not-json\n[1,2]\n" + json.dumps(fast_entry.END) + "\n")
    assert fast_entry.follow_stream(chat_dir, tid_end, poll=0.01, alive_fn=lambda _t: False) == 0
    out = capsys.readouterr().out
    assert "This reply stopped before it finished." in out

    # follow_stream: runner dies before END triggers last_look and _emit_ended
    tid_die = "e" * 32
    log_die, _, _ = fast_entry._turn_paths(chat_dir, tid_die)
    with open(log_die, "w") as fh:
        fh.write(json.dumps({"e": "text", "delta": "partial"}) + "\n")
    assert fast_entry.follow_stream(chat_dir, tid_die, poll=0.01, alive_fn=lambda _t: False) == 0
    out2 = capsys.readouterr().out
    assert "partial" in out2 and "This reply stopped before it finished." in out2

    # maybe_run_fast: QUICK -> None, follow -> follow_stream, _warm -> serve_forever
    assert fast_entry.maybe_run_fast(str(SCRIPTS / "chat.py"), ["new"]) is None
    monkeypatch.setenv("CHAT_DIR", chat_dir)
    assert fast_entry.maybe_run_fast(str(SCRIPTS / "chat.py"), ["follow", "bad"]) == 3
    monkeypatch.setattr(warm_pool, "serve_forever", lambda d: 42)
    assert fast_entry.maybe_run_fast(str(SCRIPTS / "chat.py"), ["_warm", chat_dir]) == 42


def test_warm_pool_real_chat_send_reuses_child_and_updates_request(tmp_path):
    """Real `chat.py send` turns reuse one warm claude child while updating per-turn create_refused."""
    home = tmp_path / "home"
    chat_dir = tmp_path / "chat"
    home.mkdir()
    chat_dir.mkdir()
    fake = tmp_path / "fake-claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('--system-prompt-snapshot --input-format --output-format')\n"
        "    sys.exit(0)\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "import greenlight\n"
        "for line in sys.stdin:\n"
        "    json.loads(line)\n"
        "    refused = bool(greenlight.create_refused(['worktree', 'create']))\n"
        "    has_req = 'GREENLIGHT_REQUEST' in os.environ\n"
        "    has_run = 'GREENLIGHT_RUN' in os.environ\n"
        "    reply = f'{os.getpid()}|refused={refused}|req={has_req}|run={has_run}'\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-real'}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': reply, 'is_error': False, 'session_id': 's-real'}), flush=True)\n"
    )
    fake.chmod(0o700)
    (home / "config.json").write_text(json.dumps({
        "agents": ["claude"],
        "harnesses": {"claude": {"bin": str(fake), "bypass": True}},
    }))
    base_env = {k: v for k, v in os.environ.items() if k not in ("GREENLIGHT_RUN", "GREENLIGHT_REQUEST", "GREENLIGHT_REQUEST_FILE")}
    base_env.update({
        "GREENLIGHT_HOME": str(home),
        "CHAT_DIR": str(chat_dir),
        "GREENLIGHT_WARM_CHIEF": "1",
    })

    def send(msg: str) -> str:
        r = subprocess.run(
            [sys.executable, str(SCRIPTS / "chat.py"), "send", "--model", "claude", "--no-fallback"],
            input=msg, text=True, capture_output=True, env=base_env, timeout=20,
        )
        assert r.returncode == 0, f"stderr={r.stderr}\nstdout={r.stdout}"
        done = [json.loads(ln) for ln in r.stdout.splitlines() if ln.strip().startswith("{")]
        return next(e["text"] for e in done if e.get("e") == "done")

    try:
        t1 = send("How much did GPT-Live cost in the last 24h?")
        t2 = send("Fix the flaky test in foo.py")
        t3 = send("What is the status of PR 42?")
        p1, rest1 = t1.split("|", 1)
        p2, rest2 = t2.split("|", 1)
        p3, rest3 = t3.split("|", 1)
        assert p1 == p2 == p3, f"expected reused child PID across real turns, got {p1}, {p2}, {p3}"
        assert rest1 == "refused=True|req=False|run=False"
        assert rest2 == "refused=False|req=False|run=False"
        assert rest3 == "refused=True|req=False|run=False"
        assert os.path.exists(warm_pool.request_path(str(chat_dir)))
    finally:
        warm_pool.reset(str(chat_dir))
    assert not os.path.exists(warm_pool.request_path(str(chat_dir)))


def test_warm_pool_daemon_exits_immediately_on_sigterm(tmp_path):
    """`chat.py _warm` exits promptly on SIGTERM instead of waiting 600 s in select()."""
    chat_dir = str(tmp_path / "sigterm-chat")
    os.makedirs(chat_dir, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPTS / "chat.py"), "_warm", chat_dir],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 3.0
        probe = None
        while time.monotonic() < deadline:
            probe = warm_pool._connect(chat_dir, timeout=0.05)
            if probe is not None:
                break
            time.sleep(0.02)
        assert probe is not None, "warm daemon did not start listening"
        probe.close()
        proc.terminate()
        assert proc.wait(timeout=2.0) == 0
        assert not os.path.exists(warm_pool.sock_path(chat_dir))
        lock_fd = warm_pool._acquire_daemon_lock(chat_dir)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


def test_warm_pool_daemon_stops_when_sigterm_lands_just_before_it_waits(tmp_path):
    """Python runs a signal's handler between bytecodes, so one that lands as select() starts hasn't run yet. A handler that
    never runs stands in for that: the signal itself must wake the loop."""
    code = """if 1:
        import signal, sys
        sys.path.insert(0, sys.argv[1])
        from chat_core import warm_pool
        real = signal.signal
        signal.signal = lambda sig, h: real(sig, h if sig != signal.SIGTERM else (lambda *_: None))
        sys.exit(warm_pool.serve_forever(sys.argv[2]))
    """
    chat_dir = str(tmp_path / "c")
    os.makedirs(chat_dir)
    proc = subprocess.Popen([sys.executable, "-c", code, str(SCRIPTS), chat_dir], stdin=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while (probe := warm_pool._connect(chat_dir)) is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert probe is not None, "warm daemon did not start listening"
        probe.close()
        proc.terminate()
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_harness_and_greenlight_share_config_when_harness_imported_first(tmp_path):
    """Importing `harness` before `greenlight` keeps `harness.CONFIG is greenlight.CONFIG`."""
    home = tmp_path / "cfg-home"
    home.mkdir()
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    code = (
        f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import harness, greenlight; "
        "assert harness.CONFIG is greenlight.CONFIG; "
        "greenlight.CONFIG['routing'] = {'probe': True}; "
        "assert harness.CONFIG['routing'] == {'probe': True}"
    )
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"stderr={r.stderr}"


def test_greenlight_create_refused_reads_request_file(tmp_path, monkeypatch):
    """`greenlight.create_refused` falls back to `GREENLIGHT_REQUEST_FILE` when `GREENLIGHT_REQUEST` is unset."""
    import greenlight

    req_file = tmp_path / ".warm_request"
    req_file.write_text("How much did GPT-Live cost?", encoding="utf-8")
    monkeypatch.delenv("GREENLIGHT_REQUEST", raising=False)
    monkeypatch.setenv("GREENLIGHT_REQUEST_FILE", str(req_file))
    assert greenlight.create_refused(["worktree", "create"]) == greenlight.READ_ONLY_REFUSAL

    req_file.write_text("Fix the flaky test", encoding="utf-8")
    assert greenlight.create_refused(["worktree", "create"]) is None

    # Explicit GREENLIGHT_REQUEST in env takes precedence over GREENLIGHT_REQUEST_FILE.
    req_file.write_text("How much did GPT-Live cost?", encoding="utf-8")
    monkeypatch.setenv("GREENLIGHT_REQUEST", "")
    assert greenlight.create_refused(["worktree", "create"]) is None

    # Missing request file when GREENLIGHT_REQUEST_FILE is set fails closed.
    monkeypatch.delenv("GREENLIGHT_REQUEST", raising=False)
    req_file.unlink()
    assert greenlight.create_refused(["worktree", "create"]) == greenlight.READ_ONLY_REFUSAL


def test_harness_limits_lazy_greenlight_compat(tmp_path):
    """`harness_limits` avoids eager `greenlight` import but still exposes `.greenlight` lazily."""
    home = tmp_path / "hl-home"
    home.mkdir()
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    code = (
        f"import sys\nsys.path.insert(0, {str(SCRIPTS)!r})\n"
        "import harness_limits\n"
        "assert 'greenlight' not in sys.modules\n"
        "gl = harness_limits.greenlight\n"
        "assert gl is sys.modules['greenlight']\n"
        "try:\n"
        "    _ = harness_limits.nonexistent_attr_xyz\n"
        "    raise AssertionError('expected AttributeError')\n"
        "except AttributeError:\n"
        "    pass\n"
    )
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"stderr={r.stderr}"


def _warm_chat_env(tmp_path: Path, fake: Path) -> tuple[Path, dict[str, str]]:
    home = tmp_path / "gl-home"
    chat_dir = tmp_path / "chat"
    home.mkdir(exist_ok=True)
    chat_dir.mkdir(exist_ok=True)
    (home / "config.json").write_text(json.dumps({
        "agents": ["claude"],
        "harnesses": {"claude": {"bin": str(fake), "bypass": True}},
    }))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GREENLIGHT_", "CLAUDE", "ORCA", "ANTHROPIC"))}
    env.update(
        GREENLIGHT_HOME=str(home),
        CHAT_DIR=str(chat_dir),
        GREENLIGHT_WARM_CHIEF="1",
        GREENLIGHT_ADE="native",
        GREENLIGHT_USAGE="off",
    )
    return chat_dir, env


def _run_chat_cli(env: dict[str, str], *args: str, stdin_text: str | None = None) -> list[dict]:
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "chat.py"), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert r.returncode == 0, f"chat.py {args} failed rc={r.returncode} stderr={r.stderr}"
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]


def test_warm_pool_idle_unsolicited_turn_does_not_shift_replies(tmp_path):
    """Unsolicited stdout between turns (e.g. a background task finishing) must never shift later replies."""
    fake = tmp_path / "fake-claude-bg"
    late = tmp_path / "late"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, threading, time\n"
        "if '--help' in sys.argv:\n"
        "    print('  --input-format <fmt>  --output-format <fmt>  --system-prompt-snapshot <on|off>')\n"
        "    sys.exit(0)\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    raw = msg['message']['content']\n"
        "    tag = raw.strip().splitlines()[-1].split()[-1].strip()\n"
        "    sid = 's-bg-sync'\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': sid}), flush=True)\n"
        "    if 'BG_TRIGGER' in raw:\n"
        "        print(json.dumps({'type': 'result', 'result': f'BRAVO:{os.getpid()}', 'is_error': False, 'session_id': sid}), flush=True)\n"
        "        def late():\n"
        "            time.sleep(0.12)\n"
        "            try:\n"
        "                print(json.dumps({'type': 'system', 'subtype': 'task_notification', 'task_id': 't1', 'status': 'completed'}), flush=True)\n"
        "                print(json.dumps({'type': 'result', 'result': 'LATE_UNSOLICITED', 'is_error': False, 'session_id': sid}), flush=True)\n"
        "            except OSError:\n"
        "                pass\n"
        f"            open({str(late)!r}, 'w').close()\n"
        "        threading.Thread(target=late, daemon=True).start()\n"
        "    elif 'TRAILING_TRIGGER' in raw:\n"
        "        out = (\n"
        "            json.dumps({'type': 'result', 'result': f'TANGO:{os.getpid()}', 'is_error': False, 'session_id': sid}) + '\\n'\n"
        "            + json.dumps({'type': 'result', 'result': 'STRAY_TRAILING', 'is_error': False, 'session_id': sid}) + '\\n'\n"
        "        )\n"
        "        sys.stdout.write(out)\n"
        "        sys.stdout.flush()\n"
        "    else:\n"
        "        print(json.dumps({'type': 'result', 'result': f'{tag}:{os.getpid()}', 'is_error': False, 'session_id': sid}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir, env = _warm_chat_env(tmp_path, fake)
    try:
        ev1 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="ALPHA")
        done1 = next(e for e in ev1 if e.get("e") == "done")
        assert done1["ok"] and done1["text"].startswith("ALPHA:")

        ev2 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="BG_TRIGGER")
        done2 = next(e for e in ev2 if e.get("e") == "done")
        assert done2["ok"] and done2["text"].startswith("BRAVO:")

        # Wait past the unsolicited background completion written while idle.
        deadline = time.monotonic() + 30
        while not late.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert late.exists(), "the fake never wrote its late line"
        time.sleep(0.1)

        ev3 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="CHARLIE")
        done3 = next(e for e in ev3 if e.get("e") == "done")
        assert done3["ok"] and done3["text"].startswith("CHARLIE:"), f"got shifted reply: {done3}"

        ev4 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="DELTA")
        done4 = next(e for e in ev4 if e.get("e") == "done")
        assert done4["ok"] and done4["text"].startswith("DELTA:")
        # Turn 4 reuses the fresh warm child spawned on Turn 3.
        assert done4["text"].split(":")[1] == done3["text"].split(":")[1]

        # Trailing line packed in the same read after `result` must also invalidate reuse cleanly.
        ev5 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="TRAILING_TRIGGER")
        done5 = next(e for e in ev5 if e.get("e") == "done")
        assert done5["ok"] and done5["text"].startswith("TANGO:")

        ev6 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="ECHO")
        done6 = next(e for e in ev6 if e.get("e") == "done")
        assert done6["ok"] and done6["text"].startswith("ECHO:"), f"got trailing reply: {done6}"
    finally:
        warm_pool.reset(str(chat_dir))


def test_warm_chat_writes_pid_and_supports_bg_and_bgstop(tmp_path):
    """Warm turns must write chat/pid with the child PID so `chat.py bg` and `chat.py bgstop` work."""
    bg_pid_file = tmp_path / "bg_child.pid"
    marker = "gl_warm_bgstop_marker_991"
    fake = tmp_path / "fake-claude-bgstop"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys, time\n"
        "if '--help' in sys.argv:\n"
        "    print('  --input-format <fmt>  --output-format <fmt>  --system-prompt-snapshot <on|off>')\n"
        "    sys.exit(0)\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    raw = msg['message']['content']\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-bgstop'}), flush=True)\n"
        "    if 'START_BG' in raw:\n"
        f"        bg_cmd = {f'import time; time.sleep(60)  # {marker}'!r}\n"
        "        child = subprocess.Popen([sys.executable, '-c', bg_cmd])\n"
        f"        open({str(bg_pid_file)!r}, 'w').write(str(child.pid))\n"
        "        print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'tu1', 'name': 'Bash', 'input': {'command': bg_cmd}}]}}), flush=True)\n"
        "        print(json.dumps({'type': 'system', 'subtype': 'task_started', 'task_id': 'bgtask1', 'tool_use_id': 'tu1', 'is_backgrounded': True, 'description': 'Sleep marker'}), flush=True)\n"
        "        child.wait(timeout=15)\n"
        "        print(json.dumps({'type': 'result', 'result': 'BG_ENDED', 'is_error': False, 'session_id': 's-bgstop'}), flush=True)\n"
        "    else:\n"
        "        print(json.dumps({'type': 'result', 'result': 'QUICK_OK', 'is_error': False, 'session_id': 's-bgstop'}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir, env = _warm_chat_env(tmp_path, fake)
    bg_proc_pid: int | None = None
    p: subprocess.Popen[str] | None = None
    try:
        p = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "chat.py"), "send", "--model", "haiku", "--no-fallback"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write("START_BG")
        p.stdin.close()
        p.stdin = None  # Python 3.12 communicate() flushes self.stdin unless cleared

        shells: list[dict] = []
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            r_bg = subprocess.run(
                [sys.executable, str(SCRIPTS / "chat.py"), "bg"],
                capture_output=True, text=True, env=env, timeout=10,
            )
            assert r_bg.returncode == 0
            shells = json.loads(r_bg.stdout)["shells"]
            if shells:
                break
            time.sleep(0.1)

        assert shells and shells[0]["id"] == "bgtask1"
        assert (chat_dir / "pid").exists()
        bg_proc_pid = int(bg_pid_file.read_text().strip())

        r_stop = subprocess.run(
            [sys.executable, str(SCRIPTS / "chat.py"), "bgstop", "bgtask1"],
            capture_output=True, text=True, env=env, timeout=10,
        )
        assert r_stop.returncode == 0
        assert json.loads(r_stop.stdout)["ok"] is True

        # Killing the background shell lets the turn finish cleanly and remove chat/pid + bg.json.
        out, err = p.communicate(timeout=15)
        assert p.returncode == 0, f"stderr={err}"
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        assert any(e.get("e") == "done" and e.get("ok") and e.get("text") == "BG_ENDED" for e in events)
        assert not (chat_dir / "pid").exists()
        assert not (chat_dir / "bg.json").exists()

        # Verify the background subprocess is actually gone.
        ps_check = subprocess.run(["ps", "-p", str(bg_proc_pid), "-o", "pid="], capture_output=True, text=True, timeout=5)
        assert ps_check.stdout.strip() == ""

        # Subsequent quick warm turn also cleans up chat/pid when done.
        ev_q = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="QUICK")
        assert any(e.get("e") == "done" and e.get("text") == "QUICK_OK" for e in ev_q)
        assert not (chat_dir / "pid").exists()
    finally:
        if p is not None and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=3)
        if bg_proc_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(bg_proc_pid, signal.SIGKILL)
        warm_pool.reset(str(chat_dir))


def test_warm_worker_stdout_dirty_and_bg_tasks_force_respawn(tmp_path):
    """Directly exercise `_stdout_dirty()`, `_drain_bg_turn()`, and `_bg_tasks` in `_WarmWorker`."""
    import socket

    bg_marker = tmp_path / "bg_open_marker"
    fake = tmp_path / "fake-claude-dirty"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys, threading, time\n"
        "bg_proc = None\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    text = msg['message']['content']\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-d'}), flush=True)\n"
        "    if text == 'bg_open':\n"
        f"        bg_proc = subprocess.Popen([sys.executable, '-c', 'import sys, time; time.sleep(0.2); open(sys.argv[1], \"w\").write(\"done\")', {str(bg_marker)!r}])\n"
        "        print(json.dumps({'type': 'system', 'subtype': 'task_started', 'task_id': 't-open', 'is_backgrounded': True}), flush=True)\n"
        "        print(json.dumps({'type': 'result', 'result': f'bg:{os.getpid()}', 'is_error': False, 'session_id': 's-d'}), flush=True)\n"
        "    elif text == 'emit_late':\n"
        "        print(json.dumps({'type': 'result', 'result': f'ok:{os.getpid()}', 'is_error': False, 'session_id': 's-d'}), flush=True)\n"
        "        threading.Timer(0.05, lambda: print(json.dumps({'type': 'result', 'result': 'LATE'}), flush=True)).start()\n"
        "    else:\n"
        "        print(json.dumps({'type': 'result', 'result': f'{text}:{os.getpid()}', 'is_error': False, 'session_id': 's-d'}), flush=True)\n"
        "if bg_proc is not None:\n"
        "    bg_proc.wait(timeout=5)\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'task_notification', 'task_id': 't-open', 'status': 'completed'}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': 'POST_BG_LEAK', 'is_error': False, 'session_id': 's-d'}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    wcmd, _ = warm_pool.format_warm_cmd("claude", [str(fake), "-p", "--output-format", "stream-json"], "x")
    key = warm_pool.warm_key("claude", wcmd, {})
    worker = warm_pool._WarmWorker(chat_dir)

    def run_turn(text: str, sid: str | None) -> list[dict]:
        _, payload = warm_pool.format_warm_cmd("claude", [str(fake), "-p", "--output-format", "stream-json"], text)
        s_srv, s_cli = socket.socketpair()
        req = {"op": "turn", "engine": "claude", "key": key, "sid": sid, "cmd": wcmd, "env": {}, "cwd": chat_dir, "payload": payload}
        try:
            worker.handle_turn(s_srv, req)
            s_srv.close()
            data = b""
            while chunk := s_cli.recv(4096):
                data += chunk
        finally:
            s_srv.close()
            s_cli.close()
        return [json.loads(x) for x in data.decode("utf-8").splitlines() if x.strip()]

    def turn_result(text: str, sid: str | None) -> str:
        lines = run_turn(text, sid)
        results = [x["result"] for x in lines if x.get("type") == "result"]
        assert len(results) == 1, f"expected 1 result line, got {results}"
        return results[0]

    try:
        # 1) Unread bytes sitting on proc.stdout right before _ensure_child trigger _stdout_dirty() -> respawn.
        r1 = turn_result("emit_late", None)
        pid1 = r1.split(":")[1]
        time.sleep(0.2)
        assert worker._stdout_dirty() is True
        r2 = turn_result("clean", "s-d")
        pid2 = r2.split(":")[1]
        assert r2.startswith("clean:") and pid2 != pid1

        # 2) Active task_started drains the child to exit so the bg job finishes without leaking output.
        r3 = turn_result("bg_open", "s-d")
        assert r3 == f"bg:{pid2}"
        assert bg_marker.read_text() == "done"
        assert worker.proc is None and not worker._bg_tasks

        # 3) Next turn spawns a fresh child cleanly aligned.
        r4 = turn_result("after_bg", "s-d")
        pid4 = r4.split(":")[1]
        assert r4.startswith("after_bg:") and pid4 != pid2

        # 4) Defense-in-depth: residual _bg_tasks forces respawn in _ensure_child even with quiet stdout.
        worker._bg_tasks.add("t-stale")
        assert worker._stdout_dirty() is False
        r5 = turn_result("after_stale", "s-d")
        pid5 = r5.split(":")[1]
        assert r5.startswith("after_stale:") and pid5 != pid4
    finally:
        worker.kill_child()


def test_warm_chat_drains_auto_backgrounded_task_to_completion(tmp_path):
    """Warm turns with an active background task must let it finish (like cold) without shifting later replies."""
    marker = tmp_path / "bg-marker"
    out_file = tmp_path / "bg-out.txt"
    fake = tmp_path / "fake-claude-autobg"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('  --input-format <fmt>  --output-format <fmt>  --system-prompt-snapshot <on|off>')\n"
        "    sys.exit(0)\n"
        "bg_proc = None\n"
        "sid = 's-autobg'\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    raw = msg['message']['content']\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': sid}), flush=True)\n"
        "    if 'RUN_BG' in raw:\n"
        "        code = 'import sys, time; time.sleep(0.35); open(sys.argv[1], \"w\").write(\"done\"); open(sys.argv[2], \"w\").write(\"RESULT-CODE 7319\")'\n"
        f"        bg_proc = subprocess.Popen([sys.executable, '-c', code, {str(marker)!r}, {str(out_file)!r}])\n"
        "        print(json.dumps({'type': 'system', 'subtype': 'background_tasks_changed', 'tasks': [{'task_id': 'bgt1'}]}), flush=True)\n"
        "        print(json.dumps({'type': 'system', 'subtype': 'task_started', 'task_id': 'bgt1', 'is_backgrounded': True}), flush=True)\n"
        "        print(json.dumps({'type': 'result', 'result': f'RUNNING:{os.getpid()}', 'is_error': False, 'session_id': sid}), flush=True)\n"
        "    elif 'CHECK_OUT' in raw:\n"
        f"        val = open({str(out_file)!r}).read().strip() if os.path.exists({str(out_file)!r}) else 'MISSING'\n"
        "        print(json.dumps({'type': 'result', 'result': f'{val}:{os.getpid()}', 'is_error': False, 'session_id': sid}), flush=True)\n"
        "    else:\n"
        "        tag = raw.strip().splitlines()[-1].split()[-1].strip()\n"
        "        print(json.dumps({'type': 'result', 'result': f'{tag}:{os.getpid()}', 'is_error': False, 'session_id': sid}), flush=True)\n"
        "if bg_proc is not None:\n"
        "    bg_proc.wait(timeout=10)\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'task_notification', 'task_id': 'bgt1', 'status': 'completed'}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': 'LATE_BG_TURN', 'is_error': False, 'session_id': sid}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir, env = _warm_chat_env(tmp_path, fake)
    try:
        ev1 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="ALPHA")
        done1 = next(e for e in ev1 if e.get("e") == "done")
        assert done1["ok"] and done1["text"].startswith("ALPHA:")
        pid1 = done1["text"].split(":")[1]

        ev2 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="RUN_BG")
        dones2 = [e for e in ev2 if e.get("e") == "done"]
        assert len(dones2) == 1 and dones2[0]["ok"] and dones2[0]["text"] == f"RUNNING:{pid1}"
        assert marker.exists() and marker.read_text().strip() == "done"
        assert out_file.exists() and out_file.read_text().strip() == "RESULT-CODE 7319"

        ev3 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="CHECK_OUT")
        done3 = next(e for e in ev3 if e.get("e") == "done")
        assert done3["ok"] and done3["text"].startswith("RESULT-CODE 7319:")
        pid3 = done3["text"].split(":")[1]
        assert pid3 != pid1

        ev4 = _run_chat_cli(env, "send", "--model", "haiku", "--no-fallback", stdin_text="DELTA")
        done4 = next(e for e in ev4 if e.get("e") == "done")
        assert done4["ok"] and done4["text"] == f"DELTA:{pid3}"
    finally:
        warm_pool.reset(str(chat_dir))


def test_warm_chat_reset_aborts_draining_bg_task(tmp_path):
    """`warm_pool.reset` during post-result draining kills the child and bg job promptly."""
    bg_pid_file = tmp_path / "drain_bg.pid"
    draining_file = tmp_path / "draining"
    fake = tmp_path / "fake-claude-drain-abort"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('  --input-format <fmt>  --output-format <fmt>  --system-prompt-snapshot <on|off>')\n"
        "    sys.exit(0)\n"
        "bg_proc = None\n"
        "for line in sys.stdin:\n"
        "    json.loads(line)\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-abort'}), flush=True)\n"
        "    bg_proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=subprocess.DEVNULL)\n"
        f"    open({str(bg_pid_file)!r}, 'w').write(str(bg_proc.pid))\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'task_started', 'task_id': 't-long', 'is_backgrounded': True}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': 'STARTED_LONG', 'is_error': False, 'session_id': 's-abort'}), flush=True)\n"
        f"open({str(draining_file)!r}, 'w').write('1')\n"
        "if bg_proc is not None:\n"
        "    bg_proc.wait(timeout=60)\n"
    )
    fake.chmod(0o700)
    chat_dir, env = _warm_chat_env(tmp_path, fake)
    p: subprocess.Popen[str] | None = None
    bg_pid: int | None = None
    try:
        p = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "chat.py"), "send", "--model", "haiku", "--no-fallback"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write("START")
        p.stdin.close()
        p.stdin = None
        # Wait until _drain_bg_turn closed stdin and fake-claude entered post-result drain.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not (draining_file.exists() and bg_pid_file.exists()):
            time.sleep(0.05)
        assert draining_file.exists() and bg_pid_file.exists()
        bg_pid = int(bg_pid_file.read_text().strip())

        t0 = time.monotonic()
        warm_pool.reset(str(chat_dir))
        out, err = p.communicate(timeout=5)
        assert time.monotonic() - t0 < 4.0
        assert p.returncode == 0, f"stderr={err}"
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        assert any(e.get("e") == "done" and e.get("ok") and e.get("text") == "STARTED_LONG" for e in events)

        # Poll briefly for grandchild exit (ignoring unreaped zombies).
        gone = False
        kill_deadline = time.monotonic() + 3.0
        while time.monotonic() < kill_deadline:
            ps = subprocess.run(["ps", "-p", str(bg_pid), "-o", "stat="], capture_output=True, text=True, timeout=5)
            st = ps.stdout.strip()
            if not st or st.startswith("Z"):
                gone = True
                break
            time.sleep(0.05)
        assert gone, f"bg_pid {bg_pid} still alive after reset"
    finally:
        if p is not None and p.poll() is None:
            p.kill()
            p.wait(timeout=3)
        if bg_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(bg_pid, signal.SIGKILL)
        warm_pool.reset(str(chat_dir))


def test_warm_worker_client_disconnect_aborts_draining_bg_task(tmp_path):
    """Closing the client socket during `_drain_bg_turn` kills the draining child promptly."""
    import socket

    draining_file = tmp_path / "disc_draining"
    fake = tmp_path / "fake-claude-disc"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    json.loads(line)\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-disc'}), flush=True)\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'task_started', 'task_id': 't-disc', 'is_backgrounded': True}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': 'DISC_OK', 'is_error': False, 'session_id': 's-disc'}), flush=True)\n"
        f"open({str(draining_file)!r}, 'w').write('1')\n"
        "time.sleep(30)\n"
    )
    fake.chmod(0o700)
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    wcmd, payload = warm_pool.format_warm_cmd("claude", [str(fake), "-p", "--output-format", "stream-json"], "go")
    worker = warm_pool._WarmWorker(chat_dir)
    s_srv, s_cli = socket.socketpair()
    req = {"op": "turn", "engine": "claude", "key": warm_pool.warm_key("claude", wcmd, {}), "sid": None, "cmd": wcmd, "env": {}, "cwd": chat_dir, "payload": payload}
    t = threading.Thread(target=worker.handle_turn, args=(s_srv, req))
    t.start()
    try:
        s_cli.settimeout(5.0)
        buf = b""
        while b'"result"' not in buf:
            chunk = s_cli.recv(4096)
            assert chunk, "warm worker closed before emitting result"
            buf += chunk
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not draining_file.exists():
            time.sleep(0.02)
        assert draining_file.exists()
        t0 = time.monotonic()
        s_cli.close()
        t.join(timeout=5.0)
        assert not t.is_alive() and time.monotonic() - t0 < 3.0
        assert worker.proc is None
    finally:
        s_cli.close()
        s_srv.close()
        worker.kill_child()
        t.join(timeout=3.0)


def test_warm_pool_key_ignores_volatile_ssh_env(tmp_path, monkeypatch):
    """Per-connection SSH env vars must not invalidate warm_key or respawn the warm child."""
    base = ["claude", "-p", "--output-format", "stream-json"]
    env1 = {
        "PATH": "/usr/bin",
        "SSH_CONNECTION": "192.0.2.1 40001 198.51.100.2 22",
        "SSH_CLIENT": "192.0.2.1 40001 22",
        "SSH_TTY": "/dev/pts/1",
        "SHLVL": "1",
        "_": "/usr/bin/env",
        "XDG_SESSION_ID": "101",
        "MOTD_SHOWN": "pam",
    }
    env2 = {
        "PATH": "/usr/bin",
        "SSH_CONNECTION": "192.0.2.1 51234 198.51.100.2 22",
        "SSH_CLIENT": "192.0.2.1 51234 22",
        "SSH_TTY": "/dev/pts/9",
        "SHLVL": "2",
        "_": "/usr/bin/python3",
        "XDG_SESSION_ID": "202",
        "MOTD_SHOWN": "yes",
    }
    assert warm_pool.warm_key("claude", base, env1) == warm_pool.warm_key("claude", base, env2)

    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "1")
    fake = tmp_path / "fake-claude-ssh"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    text = msg['message']['content']\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-ssh'}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'result': f'{os.getpid()}:{text}', 'is_error': False, 'session_id': 's-ssh'}), flush=True)\n"
    )
    fake.chmod(0o700)
    chat_dir = str(tmp_path / "chat")
    os.makedirs(chat_dir, exist_ok=True)
    cmd = [str(fake), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    base_env = {k: v for k, v in os.environ.items() if k not in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")}
    try:
        p1 = warm_pool.start_warm_turn(
            chat_dir, str(SCRIPTS / "chat.py"), "claude", cmd, "t1",
            env=base_env | {"SSH_CONNECTION": "192.0.2.1 40001 198.51.100.2 22", "SSH_CLIENT": "192.0.2.1 40001 22"},
        )
        assert p1 is not None
        r1 = next(x["result"] for x in (json.loads(line) for line in p1.stdout) if x.get("type") == "result")
        p1.close()

        p2 = warm_pool.start_warm_turn(
            chat_dir, str(SCRIPTS / "chat.py"), "claude", [*cmd, "--resume", "s-ssh"], "t2",
            sid="s-ssh",
            env=base_env | {"SSH_CONNECTION": "192.0.2.1 59999 198.51.100.2 22", "SSH_CLIENT": "192.0.2.1 59999 22"},
        )
        assert p2 is not None
        r2 = next(x["result"] for x in (json.loads(line) for line in p2.stdout) if x.get("type") == "result")
        p2.close()

        assert r1.split(":")[0] == r2.split(":")[0]
    finally:
        warm_pool.reset(chat_dir)
