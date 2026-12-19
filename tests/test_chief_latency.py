"""Tests for Chief responsiveness optimizations (disk CLI cap cache, fast process_start, kqueue FileWaiter, import hygiene)."""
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
    gen = fast_entry._read_generation(chat_dir)
    assert gen
    assert (tmp_path / "chat" / "conversation.gen").read_text().strip() == gen
    assert (tmp_path / "chat" / "conversation.lock").exists()
    assert not (tmp_path / "chat" / "generation").exists()
    assert not (tmp_path / "chat" / "scope.lock").exists()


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
    Path(log_b).write_text("")
    fast_entry._write_private(meta_b, "{not-json")
    assert fast_entry._runner_alive(chat_dir, tid_bad)  # fresh log within TURN_GRACE
    old = time.time() - fast_entry.TURN_KEEP - 100
    os.utime(log_b, (old, old))
    assert not fast_entry._runner_alive(chat_dir, tid_bad)

    # _prune_old_turns removes old dead turn, keeps fresh live turn
    fast_entry._prune_old_turns(chat_dir)
    assert not os.path.exists(log_b)
    assert os.path.exists(log)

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
