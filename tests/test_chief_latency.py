"""Tests for Chief responsiveness optimizations (disk CLI cap cache, fast process_start, kqueue FileWaiter, import hygiene)."""
import json
import os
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
            def writer():
                time.sleep(0.02)
                with open(log, "ab") as w:
                    w.write(b'{"e":"text","delta":"hi"}\n')
                    w.flush()

            t = threading.Thread(target=writer)
            t.start()
            t0 = time.monotonic()
            waiter.wait(1.0)
            elapsed = time.monotonic() - t0
            t.join()
            # With kqueue on macOS this wakes in ~20-30ms instead of waiting out the 1.0s timeout.
            if sys.platform == "darwin":
                assert elapsed < 0.3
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
