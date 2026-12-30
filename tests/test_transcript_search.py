"""Tests for scripts/transcript_search.py: multi-harness indexing, incremental sync, FTS5 search, and CLI."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Point GREENLIGHT_HOME and every harness store into tmp_path so tests never touch real user data."""
    gl_home = tmp_path / "gl"
    claude_dir = tmp_path / "claude"
    codex_dir = tmp_path / "codex"
    agy_dir = tmp_path / "agy"
    opencode_dir = tmp_path / "opencode"
    gemini_dir = tmp_path / "gemini"
    pi_dir = tmp_path / "pi"
    for d in (gl_home, claude_dir, codex_dir, agy_dir, opencode_dir, gemini_dir, pi_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("GREENLIGHT_HOME", str(gl_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("AGY_HOME", str(agy_dir))
    monkeypatch.setenv("OPENCODE_DATA_HOME", str(opencode_dir))
    monkeypatch.setenv("GEMINI_HOME", str(gemini_dir))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))
    monkeypatch.setenv("HOME", str(tmp_path))

    import greenlight
    import transcript_search

    monkeypatch.setattr(greenlight, "CONFIG", {})
    return {
        "tmp": tmp_path,
        "gl": gl_home,
        "claude": claude_dir,
        "codex": codex_dir,
        "agy": agy_dir,
        "opencode": opencode_dir,
        "gemini": gemini_dir,
        "pi": pi_dir,
        "mod": transcript_search,  # type: ignore[dict-item]
    }


def _write_claude_session(claude_dir: Path, ws: Path, sid: str, lines: list[dict]) -> Path:
    proj = claude_dir / "projects" / ("-" + str(ws).lstrip("/").replace("/", "-"))
    proj.mkdir(parents=True, exist_ok=True)
    f = proj / f"{sid}.jsonl"
    with f.open("w", encoding="utf-8") as fh:
        for obj in lines:
            fh.write(json.dumps(obj) + "\n")
    return f


def _write_codex_rollout(codex_dir: Path, ws: Path, sid: str, lines: list[dict]) -> Path:
    now = time.gmtime()
    d = codex_dir / "sessions" / f"{now.tm_year:04d}" / f"{now.tm_mon:02d}" / f"{now.tm_mday:02d}"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"rollout-2026-12-17T10-00-00-{sid}.jsonl"
    head = {"timestamp": "2026-12-17T10:00:00Z", "type": "session_meta", "payload": {"id": sid, "cwd": str(ws)}}
    with f.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(head) + "\n")
        for obj in lines:
            fh.write(json.dumps(obj) + "\n")
    return f


def _write_agy_session(agy_dir: Path, ws: Path, cid: str, title: str, lines: list[dict]) -> Path:
    db_path = agy_dir / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, title TEXT, last_modified_time INTEGER)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?)",
            (cid, json.dumps([ws.as_uri()]), title, int(time.time() * 1000)),
        )
        conn.commit()
    finally:
        conn.close()
    tr = agy_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tr.parent.mkdir(parents=True, exist_ok=True)
    with tr.open("w", encoding="utf-8") as fh:
        for obj in lines:
            fh.write(json.dumps(obj) + "\n")
    return tr


def _write_opencode_session(opencode_dir: Path, ws: Path, sid: str, title: str, parts: list[tuple[str, str]]) -> Path:
    db_path = opencode_dir / "opencode.db"
    conn = sqlite3.connect(str(db_path))
    now_ms = int(time.time() * 1000)
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS session (
                id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT,
                time_updated INTEGER, time_archived INTEGER
            );
            CREATE TABLE IF NOT EXISTS message (
                id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT
            );
            CREATE TABLE IF NOT EXISTS part (
                id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT
            );
        """)
        conn.execute("INSERT OR REPLACE INTO session VALUES (?, NULL, ?, ?, ?, NULL)", (sid, str(ws), title, now_ms))
        for i, (role, text) in enumerate(parts):
            mid = f"{sid}-m{i}"
            pid = f"{sid}-p{i}"
            conn.execute("INSERT OR REPLACE INTO message VALUES (?, ?, ?, ?)", (mid, sid, now_ms + i, json.dumps({"role": role})))
            conn.execute("INSERT OR REPLACE INTO part VALUES (?, ?, ?, ?, ?)", (pid, mid, sid, now_ms + i, json.dumps({"type": "text", "text": text})))
        conn.commit()
    finally:
        conn.close()
    return db_path


def _write_gemini_session(gemini_dir: Path, ws: Path, sid: str, messages: list[dict]) -> Path:
    proj = gemini_dir / "tmp" / "hash123"
    chats = proj / "chats"
    chats.mkdir(parents=True, exist_ok=True)
    (proj / ".project_root").write_text(str(ws), encoding="utf-8")
    f = chats / f"session-{sid}.json"
    f.write_text(json.dumps({"sessionId": sid, "messages": messages}), encoding="utf-8")
    return f


def _write_pi_session(pi_dir: Path, ws: Path, sid: str, messages: list[dict]) -> Path:
    d = pi_dir / "sessions" / "proj-a"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    with f.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "session", "id": sid, "cwd": str(ws)}) + "\n")
        for m in messages:
            fh.write(json.dumps(m) + "\n")
    return f


def test_all_six_harnesses_indexed_and_searchable(isolated_env: dict[str, Path]) -> None:
    ts = isolated_env["mod"]
    tmp = isolated_env["tmp"]
    ws_claude = tmp / "ws-claude"
    ws_codex = tmp / "ws-codex"
    ws_agy = tmp / "ws-agy"
    ws_oc = tmp / "ws-opencode"
    ws_gem = tmp / "ws-gemini"
    ws_pi = tmp / "ws-pi"
    for w in (ws_claude, ws_codex, ws_agy, ws_oc, ws_gem, ws_pi):
        w.mkdir()

    _write_claude_session(isolated_env["claude"], ws_claude, "11111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws_claude), "timestamp": "2026-12-17T10:00:00Z",
         "message": {"role": "user", "content": "Fix the OAuth callback redirect loop on login"}},
        {"type": "assistant", "cwd": str(ws_claude), "timestamp": "2026-12-17T10:00:05Z",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "Updated the PKCE verifier and OAuth callback handler."},
             {"type": "tool_use", "name": "Bash", "input": {"command": "pytest tests/test_oauth_pkce.py"}},
         ]}},
        {"type": "user", "cwd": str(ws_claude), "isSidechain": True,
         "message": {"role": "user", "content": "secret-sidechain-noise-token"}},
        {"type": "user", "cwd": str(ws_claude), "isMeta": True,
         "message": {"role": "user", "content": "secret-meta-noise-token"}},
        {"type": "user", "cwd": str(ws_claude),
         "message": {"role": "user", "content": "<system-reminder>ignored boilerplate token</system-reminder>"}},
        {"type": "user", "cwd": str(ws_claude),
         "message": {"role": "user", "content": "<command-name>/review</command-name><command-args>quasar-slash-arg</command-args>"}},
    ])

    _write_codex_rollout(isolated_env["codex"], ws_codex, "22222222-2222-4222-8222-222222222222", [
        {"timestamp": "2026-12-17T11:00:00Z", "payload": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "Investigate websocket backpressure stall"}],
        }},
        {"timestamp": "2026-12-17T11:00:10Z", "payload": {
            "type": "agent_message", "message": "Found unbounded send queue causing websocket backpressure.",
        }},
        {"timestamp": "2026-12-17T11:00:15Z", "payload": {
            "type": "function_call", "name": "shell", "arguments": "cargo test ws_backpressure",
        }},
    ])

    _write_agy_session(isolated_env["agy"], ws_agy, "33333333-3333-4333-8333-333333333333", "Swift palette audit", [
        {"type": "USER_INPUT", "timestamp": "2026-12-17T12:00:00Z", "content": "Check WKWebView focus ring regression"},
        {"type": "PLANNER_RESPONSE", "timestamp": "2026-12-17T12:00:08Z", "content": "Added keyboard focus trap for WKWebView.",
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "make test-webkit"}}]},
    ])

    _write_opencode_session(isolated_env["opencode"], ws_oc, "ses-opencode-444", "DB migration", [
        ("user", "Draft the postgres advisory lock migration"),
        ("assistant", "Created migration 0042 with pg_advisory_xact_lock."),
    ])

    _write_gemini_session(isolated_env["gemini"], ws_gem, "gem555", [
        {"type": "user", "timestamp": "2026-12-17T13:00:00Z", "content": "Refactor terraform remote backend state"},
        {"type": "gemini", "timestamp": "2026-12-17T13:00:05Z", "content": [{"text": "Split terraform state by environment."}]},
    ])

    _write_pi_session(isolated_env["pi"], ws_pi, "pi666", [
        {"type": "message", "timestamp": "2026-12-17T14:00:00Z",
         "message": {"role": "user", "content": "Profile flamegraph allocation hotspot"}},
        {"type": "message", "timestamp": "2026-12-17T14:00:04Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Eliminated per-frame slice allocation."}]}},
    ])

    # Search each harness's unique phrase
    r_claude = ts.search("PKCE verifier")
    assert len(r_claude["hits"]) == 1
    assert r_claude["hits"][0]["harness"] == "claude"
    assert r_claude["hits"][0]["cwd"] == str(ws_claude)
    assert r_claude["hits"][0]["workspace"] == "ws-claude"
    assert r_claude["hits"][0]["exists"] is True
    assert r_claude["hits"][0]["session_id"] == "11111111-1111-4111-8111-111111111111"
    assert "PKCE" in r_claude["hits"][0]["snippet"]

    # Sidechain / meta / system-reminder skipped, slash command-args kept
    assert ts.search("secret-sidechain-noise-token")["hits"] == []
    assert ts.search("secret-meta-noise-token")["hits"] == []
    assert ts.search("ignored boilerplate token")["hits"] == []
    assert len(ts.search("quasar-slash-arg")["hits"]) == 1

    # Codex
    r_codex = ts.search("websocket backpressure")
    assert len(r_codex["hits"]) == 1
    assert r_codex["hits"][0]["harness"] == "codex"
    assert r_codex["hits"][0]["match_count"] == 2  # user + assistant both match

    # Antigravity
    r_agy = ts.search("WKWebView focus")
    assert len(r_agy["hits"]) == 1
    assert r_agy["hits"][0]["harness"] == "agy"
    assert r_agy["hits"][0]["title"] == "Swift palette audit"
    assert r_agy["hits"][0]["cwd"] == str(ws_agy)

    # OpenCode
    r_oc = ts.search("pg_advisory_xact_lock")
    assert len(r_oc["hits"]) == 1
    assert r_oc["hits"][0]["harness"] == "opencode"
    assert r_oc["hits"][0]["session_id"] == "ses-opencode-444"

    # Gemini CLI
    r_gem = ts.search("terraform remote backend")
    assert len(r_gem["hits"]) == 1
    assert r_gem["hits"][0]["harness"] == "gemini"
    assert r_gem["hits"][0]["cwd"] == str(ws_gem)

    # Pi
    r_pi = ts.search("flamegraph allocation")
    assert len(r_pi["hits"]) == 1
    assert r_pi["hits"][0]["harness"] == "pi"
    assert r_pi["hits"][0]["cwd"] == str(ws_pi)

    # Harness filter isolates results
    assert ts.search("PKCE", harness_filter="codex")["hits"] == []
    assert len(ts.search("PKCE", harness_filter="claude")["hits"]) == 1

    # Status reports all 6 harnesses
    st = ts.index_status()
    assert st["exists"] is True
    assert st["sources"] == 6
    assert set(st["by_harness"].keys()) == {"claude", "codex", "agy", "opencode", "gemini", "pi"}


def test_incremental_append_rewrite_and_prune(isolated_env: dict[str, Path]) -> None:
    ts = isolated_env["mod"]
    ws = isolated_env["tmp"] / "ws-inc"
    ws.mkdir()
    sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    f = _write_claude_session(isolated_env["claude"], ws, sid, [
        {"type": "user", "cwd": str(ws), "timestamp": "2026-12-17T10:00:00Z",
         "message": {"role": "user", "content": "Initial alpha-marker prompt"}},
    ])

    r1 = ts.search("alpha-marker")
    assert r1["indexed"] == 1
    assert len(r1["hits"]) == 1

    # Second search with no file changes does zero indexing
    r2 = ts.search("alpha-marker")
    assert r2["indexed"] == 0
    assert len(r2["hits"]) == 1

    # Append a new line: incremental offset read picks it up while keeping old entry
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "assistant", "cwd": str(ws), "timestamp": "2026-12-17T10:01:00Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Appended beta-marker reply"}]},
        }) + "\n")

    r3 = ts.search("beta-marker")
    assert r3["indexed"] == 1
    assert len(r3["hits"]) == 1
    assert len(ts.search("alpha-marker")["hits"]) == 1

    # Replace file completely (different first line): old entries are cleared
    _write_claude_session(isolated_env["claude"], ws, sid, [
        {"type": "user", "cwd": str(ws), "timestamp": "2026-12-17T10:02:00Z",
         "message": {"role": "user", "content": "Replaced gamma-marker session"}},
    ])
    assert ts.search("alpha-marker")["hits"] == []
    assert len(ts.search("gamma-marker")["hits"]) == 1

    # Delete file: pruned from index and FTS
    f.unlink()
    r4 = ts.search("gamma-marker")
    assert r4["pruned"] == 1
    assert r4["hits"] == []


def test_query_sanitization_and_edge_cases(isolated_env: dict[str, Path]) -> None:
    ts = isolated_env["mod"]
    ws = isolated_env["tmp"] / "ws-q"
    ws.mkdir()
    _write_claude_session(isolated_env["claude"], ws, "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "Fix err:429 in app/Sources/CommandPalette.swift with C++ helper"}},
    ])
    ts.search("CommandPalette")  # warm index

    # Special punctuation, unmatched quotes, FTS operators must never raise
    for weird in [
        'err:429',
        'app/Sources/CommandPalette.swift',
        '"unmatched quote',
        'NOT OR NEAR * () [] {}',
        '--- ::: ///',
        '""',
        '   ',
        '"in app" CommandPalette',
    ]:
        res = ts.search(weird)
        assert isinstance(res["hits"], list)

    assert len(ts.search("err:429")["hits"]) == 1
    assert len(ts.search('"in app" CommandPalette')["hits"]) == 1


def test_corrupt_db_recovers_cleanly_and_deleted_ws_marked_exists_false(isolated_env: dict[str, Path]) -> None:
    ts = isolated_env["mod"]
    ws = isolated_env["tmp"] / "ws-gone"
    ws.mkdir()
    _write_claude_session(isolated_env["claude"], ws, "cccccccc-cccc-4ccc-8ccc-cccccccccccc", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "unique-phoenix-recovery"}},
    ])
    ws.rmdir()  # workspace folder removed on disk

    db_file = ts.index_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"not a valid sqlite database file at all")

    res = ts.search("unique-phoenix-recovery")
    assert len(res["hits"]) == 1
    assert res["hits"][0]["exists"] is False
    assert res["hits"][0]["workspace"] == "ws-gone"


def test_recent_sessions_and_sync_ttl_and_cli(isolated_env: dict[str, Path]) -> None:
    ts = isolated_env["mod"]
    ws = isolated_env["tmp"] / "ws-recent"
    ws.mkdir()
    _write_claude_session(isolated_env["claude"], ws, "dddddddd-dddd-4ddd-8ddd-dddddddddddd", [
        {"type": "user", "cwd": str(ws), "timestamp": "2026-12-17T15:00:00Z",
         "message": {"role": "user", "content": "Recent session canary message"}},
    ])

    rec = ts.recent_sessions(limit=5)
    assert len(rec["hits"]) == 1
    assert "canary message" in rec["hits"][0]["snippet"]

    # With sync_ttl active, a brand-new file is deferred until TTL expires
    _write_claude_session(isolated_env["claude"], ws, "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", [
        {"type": "user", "cwd": str(ws), "timestamp": "2026-12-17T15:01:00Z",
         "message": {"role": "user", "content": "Deferred ttl-token message"}},
    ])
    r_ttl = ts.search("ttl-token", sync_ttl=60.0)
    assert r_ttl["indexed"] == 0
    assert r_ttl["hits"] == []

    # With sync_ttl=0, it indexes immediately
    r_now = ts.search("ttl-token", sync_ttl=0.0)
    assert r_now["indexed"] == 1
    assert len(r_now["hits"]) == 1

    # End-to-end CLI test with --stdin
    env = {
        **os.environ,
        "GREENLIGHT_HOME": str(isolated_env["gl"]),
        "CLAUDE_CONFIG_DIR": str(isolated_env["claude"]),
        "CODEX_HOME": str(isolated_env["codex"]),
        "AGY_HOME": str(isolated_env["agy"]),
        "OPENCODE_DATA_HOME": str(isolated_env["opencode"]),
        "GEMINI_HOME": str(isolated_env["gemini"]),
        "PI_CODING_AGENT_DIR": str(isolated_env["pi"]),
        "HOME": str(isolated_env["tmp"]),
    }
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "transcript_search.py"), "search", "--stdin", "--limit", "5"],
        input="canary message", text=True, capture_output=True, env=env, check=True,
    )
    payload = json.loads(proc.stdout)
    assert len(payload["hits"]) == 1
    assert payload["hits"][0]["session_id"] == "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def test_giant_file_head_metadata_preserved(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    ts = isolated_env["mod"]
    ws = isolated_env["tmp"] / "ws-big"
    ws.mkdir()
    monkeypatch.setattr(ts, "MAX_INITIAL_BYTES", 4096)

    sid = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    lines: list[dict] = [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "First line with cwd"}},
    ]
    lines.extend(
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"padding line {i} " + ("x" * 100)}]}}
        for i in range(60)
    )
    lines.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Tail needle-giant-token found here"}]}})
    _write_claude_session(isolated_env["claude"], ws, sid, lines)

    res = ts.search("needle-giant-token")
    assert len(res["hits"]) == 1
    assert res["hits"][0]["cwd"] == str(ws)
    assert res["hits"][0]["session_id"] == sid


def test_cli_in_process_and_edge_cases(isolated_env: dict[str, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    ts = isolated_env["mod"]
    tmp = isolated_env["tmp"]
    ws = tmp / "ws-cli"
    ws.mkdir()

    # Empty status before DB exists
    assert ts.index_status()["exists"] is False

    # Malformed lines + multi-subscription login home + opencode tool parts + codex head probe
    sub2 = tmp / "claude-sub2"
    sub2.mkdir()
    import greenlight
    monkeypatch.setattr(greenlight, "CONFIG", {
        "harnesses": {
            "claude": {
                "bin": "/usr/local/bin/claude",
                "subscriptions": [
                    {"id": "one", "config_dir": str(isolated_env["claude"])},
                    {"id": "two", "config_dir": str(sub2)},
                ],
            }
        }
    })
    f = _write_claude_session(sub2, ws, "12345678-1234-4123-8123-1234567890ab", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "multisub-login-token"}},
    ])
    with f.open("a", encoding="utf-8") as fh:
        fh.write("not valid json\n")
        fh.write("[]\n")

    # OpenCode tool part
    db_path = _write_opencode_session(isolated_env["opencode"], ws, "ses-oc-tool", "Tool test", [("assistant", "ran checks")])
    conn = sqlite3.connect(str(db_path))
    try:
        now_ms = int(time.time() * 1000)
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
            ("ses-oc-tool-pt", "ses-oc-tool-m0", "ses-oc-tool", now_ms + 5,
             json.dumps({"type": "tool", "tool": "bash", "state": {"title": "opencode-tool-canary"}})),
        )
        conn.commit()
    finally:
        conn.close()

    # Run CLI subcommands in-process so coverage covers main/_parse_args
    ts.main(["index", "--days", "30", "--budget", "5"])
    idx_out = json.loads(capsys.readouterr().out)
    assert idx_out["indexed"] >= 2

    ts.main(["search", "multisub-login-token", "--limit", "5", "--no-sync"])
    s_out = json.loads(capsys.readouterr().out)
    assert len(s_out["hits"]) == 1
    assert s_out["hits"][0]["home"] == str(sub2)
    assert s_out["hits"][0]["bin"] == "/usr/local/bin/claude"

    ts.main(["search", "opencode-tool-canary", "--harness", "opencode"])
    oc_out = json.loads(capsys.readouterr().out)
    assert len(oc_out["hits"]) == 1
    assert oc_out["hits"][0]["role"] == "tool"

    ts.main(["recent", "--limit", "5", "--harness", "claude"])
    rec_out = json.loads(capsys.readouterr().out)
    assert len(rec_out["hits"]) >= 1

    ts.main(["status"])
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["exists"] is True and st_out["sources"] >= 2

    ts.main(["search", "anything", "--harness", "bogus"])
    err_out = json.loads(capsys.readouterr().out)
    assert "error" in err_out and err_out["hits"] == []

    # Schema version mismatch triggers clean rebuild
    c = ts.open_db()
    c.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    c.commit()
    c.close()
    rebuilt = ts.search("multisub-login-token")
    assert len(rebuilt["hits"]) == 1

    # Budget=0 stops after indexing at most 1 dirty file when multiple exist
    ws2 = tmp / "ws-budget"
    ws2.mkdir()
    _write_claude_session(isolated_env["claude"], ws2, "22345678-1234-4123-8123-1234567890ab", [
        {"type": "user", "cwd": str(ws2), "message": {"role": "user", "content": "budget-one-token"}},
    ])
    _write_claude_session(isolated_env["claude"], ws2, "32345678-1234-4123-8123-1234567890ab", [
        {"type": "user", "cwd": str(ws2), "message": {"role": "user", "content": "budget-two-token"}},
    ])
    c2 = ts.open_db()
    try:
        res_b = ts.sync_index(c2, budget_secs=0.0)
        assert res_b["indexed"] == 1 and res_b["pending"] == 1
    finally:
        c2.close()


def test_lock_resilience_and_permissions(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    ts = isolated_env["mod"]
    ws = isolated_env["tmp"] / "ws-lock"
    ws.mkdir()
    _write_claude_session(isolated_env["claude"], ws, "41111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "lock-survivor-token"}},
    ])
    assert len(ts.search("lock-survivor-token")["hits"]) == 1

    # Verify permissions: 0o700 dir and 0o600 DB file
    db_file = ts.index_path()
    assert (db_file.parent.stat().st_mode & 0o777) == 0o700
    assert (db_file.stat().st_mode & 0o777) == 0o600

    # A database-is-locked OperationalError in open_db must NEVER unlink the DB
    assert ts._is_corruption_error(sqlite3.OperationalError("database is locked")) is False
    assert ts._is_corruption_error(sqlite3.OperationalError("database table is locked")) is False
    assert ts._is_corruption_error(sqlite3.DatabaseError("file is not a database")) is True

    # If sync_index raises OperationalError("database is locked"), search still serves indexed rows
    def _boom(*_a: object, **_kw: object) -> dict[str, int]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ts, "sync_index", _boom)
    res = ts.search("lock-survivor-token")
    assert len(res["hits"]) == 1
    assert db_file.exists()


def test_rolling_window_past_max_entries_and_partial_jsonl_line(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    ts = isolated_env["mod"]
    ws = isolated_env["tmp"] / "ws-roll"
    ws.mkdir()
    monkeypatch.setattr(ts, "MAX_ENTRIES_PER_SESSION", 4)
    sid = "51111111-1111-4111-8111-111111111111"
    f = _write_claude_session(isolated_env["claude"], ws, sid, [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": f"turn-{i}-marker"}}
        for i in range(4)
    ])
    assert len(ts.search("turn-0-marker")["hits"]) == 1

    # Write a partial line without newline: ignored until completed
    partial_json = json.dumps({"type": "assistant", "cwd": str(ws), "message": {"role": "assistant", "content": [{"type": "text", "text": "turn-4-newest-marker"}]}})
    with f.open("a", encoding="utf-8") as fh:
        fh.write(partial_json[:20])
    assert ts.search("turn-4-newest-marker")["hits"] == []

    # Complete the partial line + append turn-5: rolling window keeps newest 4, evicts oldest 2
    with f.open("a", encoding="utf-8") as fh:
        fh.write(partial_json[20:] + "\n")
        fh.write(json.dumps({"type": "assistant", "cwd": str(ws), "message": {"role": "assistant", "content": [{"type": "text", "text": "turn-5-latest-marker"}]}}) + "\n")

    assert len(ts.search("turn-5-latest-marker")["hits"]) == 1
    assert len(ts.search("turn-4-newest-marker")["hits"]) == 1
    assert ts.search("turn-0-marker")["hits"] == []
    assert ts.search("turn-1-marker")["hits"] == []


def test_unicode_search_large_gemini_and_pi_header_id(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    ts = isolated_env["mod"]
    tmp = isolated_env["tmp"]
    ws = tmp / "ws-uni"
    ws.mkdir()

    # Unicode & diacritic search (both NFC and macOS NFD decomposed) + snippet centering
    import unicodedata
    _write_claude_session(isolated_env["claude"], ws, "61111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": ("padding " * 30) + "naïve café 日本語 ошибка"}},
        {"type": "assistant", "cwd": str(ws), "message": {"role": "assistant", "content": [{"type": "text", "text": "<div>html-assistant-reply</div>"}]}},
    ])
    assert len(ts.search("naïve")["hits"]) == 1
    assert len(ts.search(unicodedata.normalize("NFD", "naïve"))["hits"]) == 1
    assert len(ts.search("日本語")["hits"]) == 1
    assert len(ts.search("ошибка")["hits"]) == 1
    cafe = ts.search("cafe")["hits"]
    assert len(cafe) == 1 and "café" in cafe[0]["snippet"]
    # Assistant reply starting with '<' is preserved
    assert len(ts.search("html-assistant-reply")["hits"]) == 1

    # Large Gemini JSON > MAX_INITIAL_BYTES still parses whole JSON
    monkeypatch.setattr(ts, "MAX_INITIAL_BYTES", 512)
    _write_gemini_session(isolated_env["gemini"], ws, "gem-big", [
        {"type": "user", "content": "filler " * 150},
        {"type": "gemini", "content": "gemini-large-tail-canary"},
    ])
    assert len(ts.search("gemini-large-tail-canary")["hits"]) == 1

    # Timestamp-prefixed Pi filename uses header session id, not filename stem
    pi_dir = isolated_env["pi"] / "sessions" / "proj-ts"
    pi_dir.mkdir(parents=True, exist_ok=True)
    pi_file = pi_dir / "2026-12-17T14-00-00_wrapper.jsonl"
    with pi_file.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "session", "id": "pi-real-header-id", "cwd": str(ws)}) + "\n")
        fh.write(json.dumps({"type": "message", "message": {"role": "user", "content": "pi-header-precedence-token"}}) + "\n")
    pi_hits = ts.search("pi-header-precedence-token")["hits"]
    assert len(pi_hits) == 1 and pi_hits[0]["session_id"] == "pi-real-header-id"

    # Malformed non-list JSON fields never crash indexing
    _write_codex_rollout(isolated_env["codex"], ws, "71111111-1111-4111-8111-111111111111", [
        {"payload": {"type": "message", "id": "msg_fake", "role": "user", "content": 12345}},
        {"payload": {"type": "message", "role": "assistant", "content": "codex-str-content-token"}},
    ])
    codex_hits = ts.search("codex-str-content-token")["hits"]
    assert len(codex_hits) == 1 and codex_hits[0]["session_id"] == "71111111-1111-4111-8111-111111111111"


def test_transient_errors_recent_starvation_ttl_and_meta_updates(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    ts = isolated_env["mod"]
    tmp = isolated_env["tmp"]
    ws = tmp / "ws-resilience"
    ws.mkdir()

    # Seed OpenCode session and index it
    _write_opencode_session(isolated_env["opencode"], ws, "ses-oc-keep", "Keep me", [("user", "opencode-keep-canary")])
    assert len(ts.search("opencode-keep-canary")["hits"]) == 1

    # Simulated transient OpenCode discovery failure must NOT prune already-indexed OpenCode sessions
    orig_discover_oc = ts._discover_opencode
    monkeypatch.setattr(ts, "_discover_opencode", lambda _cutoff: ([], False))
    assert len(ts.search("opencode-keep-canary")["hits"]) == 1

    # Filtered sync must not poison global sync_ttl for other harnesses
    c0 = ts.open_db()
    c0.execute("DELETE FROM meta WHERE key IN ('last_sync_at', 'last_pending')")
    c0.commit()
    c0.close()
    _write_claude_session(isolated_env["claude"], ws, "81111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "filter-claude-only"}},
    ])
    assert len(ts.search("filter-claude-only", harness_filter="claude", sync_ttl=60.0)["hits"]) == 1
    _write_codex_rollout(isolated_env["codex"], ws, "91111111-1111-4111-8111-111111111111", [
        {"payload": {"type": "agent_message", "message": "unpoisoned-codex-token"}},
    ])
    assert len(ts.search("unpoisoned-codex-token", sync_ttl=60.0)["hits"]) == 1

    # Recent sessions must not be starved by newer empty/sidechain-only JSONL files
    for i in range(5):
        ef = _write_claude_session(isolated_env["claude"], ws, f"9999999{i}-1111-4111-8111-111111111111", [
            {"type": "user", "cwd": str(ws), "isSidechain": True, "message": {"role": "user", "content": "sidechain"}},
        ])
        os.utime(ef, (time.time() + 100 + i, time.time() + 100 + i))
    rec = ts.recent_sessions(limit=2)
    assert len(rec["hits"]) == 2

    # Antigravity metadata update in DB propagates even when transcript.jsonl stat is unchanged
    cid = "a1111111-1111-4111-8111-111111111111"
    _write_agy_session(isolated_env["agy"], ws, cid, "Old Title", [
        {"type": "USER_INPUT", "content": "agy-meta-update-token"},
    ])
    assert ts.search("agy-meta-update-token")["hits"][0]["title"] == "Old Title"
    db_path = isolated_env["agy"] / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("UPDATE conversation_summaries SET title = 'Updated Title' WHERE conversation_id = ?", (cid,))
        conn.commit()
    finally:
        conn.close()
    assert ts.search("agy-meta-update-token")["hits"][0]["title"] == "Updated Title"

    # Narrow-window sync (days < DEFAULT_DAYS) must NOT prune older existing files or OpenCode sessions
    old_f = _write_claude_session(isolated_env["claude"], ws, "b1111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "ten-day-old-claude-canary"}},
    ])
    ten_days_ago = time.time() - 10 * 86400
    os.utime(old_f, (ten_days_ago, ten_days_ago))
    oc_db = isolated_env["opencode"] / "opencode.db"
    oc_conn = sqlite3.connect(str(oc_db))
    try:
        oc_conn.execute("UPDATE session SET time_updated = ? WHERE id = 'ses-oc-keep'", (int(ten_days_ago * 1000),))
        oc_conn.commit()
    finally:
        oc_conn.close()
    monkeypatch.setattr(ts, "_discover_opencode", orig_discover_oc)
    assert len(ts.search("ten-day-old-claude-canary", days=30)["hits"]) == 1
    assert len(ts.search("opencode-keep-canary", days=30)["hits"]) == 1
    # Narrow 3-day sync keeps both 10-day-old entries in the shared 30-day cache
    ts.search("filter-claude-only", days=3)
    assert len(ts.search("ten-day-old-claude-canary", days=30, sync=False)["hits"]) == 1
    assert len(ts.search("opencode-keep-canary", days=30, sync=False)["hits"]) == 1

    # Wider window (days=90) must not be skipped by a recent days=30 TTL
    ancient_f = _write_claude_session(isolated_env["claude"], ws, "c1111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "sixty-day-old-canary"}},
    ])
    sixty_days_ago = time.time() - 60 * 86400
    os.utime(ancient_f, (sixty_days_ago, sixty_days_ago))
    ts.search("filter-claude-only", days=30, sync_ttl=0.0)
    assert len(ts.search("sixty-day-old-canary", days=90, sync_ttl=60.0)["hits"]) == 1

    # Budget enforcement & pending accounting when _index_one fails on dirty sources
    f_bad1 = _write_claude_session(isolated_env["claude"], ws, "d1111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "fail-one"}},
    ])
    f_bad2 = _write_claude_session(isolated_env["claude"], ws, "e1111111-1111-4111-8111-111111111111", [
        {"type": "user", "cwd": str(ws), "message": {"role": "user", "content": "fail-two"}},
    ])
    assert f_bad1.exists() and f_bad2.exists()
    monkeypatch.setattr(ts, "_index_one", lambda *_a, **_kw: False)
    c_bud = ts.open_db()
    try:
        res_fail = ts.sync_index(c_bud, budget_secs=0.0)
        assert res_fail["indexed"] == 0 and res_fail["pending"] == 1
    finally:
        c_bud.close()




def _say(text: str, role: str = "user") -> dict:
    return {"type": role, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "message": {"role": role, "content": text}}


def _sid(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000000000"


def test_half_an_emoji_in_one_session_doesnt_stop_search(isolated_env: dict[str, Path]) -> None:
    mod, claude, ws = isolated_env["mod"], isolated_env["claude"], isolated_env["tmp"] / "ws"
    _write_claude_session(claude, ws, _sid(1), [_say("the deploy plan")])
    _write_claude_session(claude, ws, _sid(2), [_say("deploy cut short \ud83d")])
    assert {h["session_id"] for h in mod.search("deploy")["hits"]} == {_sid(1), _sid(2)}


def test_one_long_session_doesnt_hide_the_others_and_counts_are_real(isolated_env: dict[str, Path]) -> None:
    mod, claude, ws = isolated_env["mod"], isolated_env["claude"], isolated_env["tmp"] / "ws"
    _write_claude_session(claude, ws, _sid(1), [_say(f"deploy step {i}") for i in range(450)])
    for n in range(2, 7):
        _write_claude_session(claude, ws, _sid(n), [_say("we should talk about the deploy and what else it needs before Friday")])
    hits = mod.search("deploy", budget_secs=None)["hits"]
    assert {h["session_id"]: h["match_count"] for h in hits} == {_sid(1): 450, **{_sid(n): 1 for n in range(2, 7)}}
    assert len(mod.search("deploy", limit=3)["hits"]) == 3
    assert mod.search("deploy", harness_filter="codex")["hits"] == []


def test_two_searches_index_one_session_once(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Both have listed what's new when one of them gets there first: a first index, then lines added to it."""
    mod, claude, ws = isolated_env["mod"], isolated_env["claude"], isolated_env["tmp"] / "ws"
    f = _write_claude_session(claude, ws, _sid(1), [_say("first deploy")])
    real, busy = mod._sync_meta_updates, []

    def other_search_goes_first(*a: object) -> bool:
        if not busy:
            busy.append(1)
            mod.build_index()
            busy.clear()
        return bool(real(*a))

    monkeypatch.setattr(mod, "_sync_meta_updates", other_search_goes_first)
    assert [h["match_count"] for h in mod.search("deploy")["hits"]] == [1]
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_say("second deploy")) + "\n")
    assert [h["match_count"] for h in mod.search("deploy")["hits"]] == [2]


def test_a_damaged_index_is_built_again(isolated_env: dict[str, Path]) -> None:
    mod, claude, ws = isolated_env["mod"], isolated_env["claude"], isolated_env["tmp"] / "ws"
    for n in range(40):
        _write_claude_session(claude, ws, _sid(n), [_say(f"deploy {n} " + "words " * 200)])
    mod.build_index()
    db = mod.index_path()
    with sqlite3.connect(db) as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    size = db.stat().st_size
    with db.open("r+b") as fh:  # the first pages still open; what's behind them is gone
        fh.seek(size // 3)
        fh.write(b"\xff" * (size // 2))
    assert len(mod.search("deploy", limit=100)["hits"]) == 40


def test_a_clock_set_back_doesnt_stop_syncing(isolated_env: dict[str, Path]) -> None:
    mod, claude, ws = isolated_env["mod"], isolated_env["claude"], isolated_env["tmp"] / "ws"
    mod.build_index()
    with sqlite3.connect(mod.index_path()) as c:
        c.execute("UPDATE meta SET value=? WHERE key='last_sync_at'", (str(time.time() + 86400),))
    c.close()
    _write_claude_session(claude, ws, _sid(1), [_say("deploy")])
    assert len(mod.search("deploy", sync_ttl=5)["hits"]) == 1


def test_codex_agents_md_isnt_something_you_said(isolated_env: dict[str, Path]) -> None:
    mod, ws = isolated_env["mod"], isolated_env["tmp"] / "ws"
    said = [{"timestamp": "2026-12-17T10:00:01Z", "type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": t}]}}
        for t in ("# AGENTS.md instructions for the repo\n\nrun the linter", "fix the login")]
    _write_codex_rollout(isolated_env["codex"], ws, _sid(1), said)
    assert mod.search("linter")["hits"] == []
    assert len(mod.search("login")["hits"]) == 1


def test_warm_search_and_recent_avoid_heavy_imports_and_git_subprocesses(isolated_env: dict[str, Path]) -> None:
    """Warm Cmd+K search/recent (--sync-ttl) must skip heavy harness/session imports and spawn zero subprocesses."""
    tmp, gl, claude = isolated_env["tmp"], isolated_env["gl"], isolated_env["claude"]
    ws = tmp / "ws"
    ws.mkdir(exist_ok=True)
    (gl / "config.json").write_text(json.dumps({"harnesses": {"claude": {"bin": "/usr/local/bin/claude"}}}), encoding="utf-8")
    _write_claude_session(claude, ws, _sid(1), [_say("warm-fast-path-token")])

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp),
        "GREENLIGHT_HOME": str(gl),
        "CLAUDE_CONFIG_DIR": str(claude),
        "CODEX_HOME": str(isolated_env["codex"]),
        "AGY_HOME": str(isolated_env["agy"]),
        "OPENCODE_DATA_HOME": str(isolated_env["opencode"]),
        "GEMINI_HOME": str(isolated_env["gemini"]),
        "PI_CODING_AGENT_DIR": str(isolated_env["pi"]),
    }
    # Build & warm index so sync_ttl skips discovery/sync
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "transcript_search.py"), "index", "--days", "30", "--budget", "10"],
        env=env, capture_output=True, text=True, check=True,
    )

    # Controlled files-based .git fixture so the zero-subprocess check does not depend on checkout ref format
    fake_repo = tmp / "fake_repo"
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / ".git" / "refs" / "heads").mkdir(parents=True)
    (fake_repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (fake_repo / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n", encoding="utf-8")

    probe = (
        "import io, json, pathlib, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "if sys.argv[2]:\n"
        "    sys.stdin = io.StringIO(sys.argv[2])\n"
        "import diag, transcript_search\n"
        "diag.HERE = pathlib.Path(sys.argv[4])\n"
        "diag._ver = None\n"
        "diag.install('transcript_search')\n"
        "buf = io.StringIO()\n"
        "orig = sys.stdout\n"
        "sys.stdout = buf\n"
        "try:\n"
        "    transcript_search.main(json.loads(sys.argv[3]))\n"
        "finally:\n"
        "    sys.stdout = orig\n"
        "forbidden = ['harness', 'harness_models', 'harness_limits', 'ade_common', 'agent_sessions', 'subscriptions', 'greenlight', 'argparse', 'dataclasses', 'shutil', 'secrets', 'hashlib', 'subprocess', 'typing', 'unicodedata']\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "print(json.dumps({'loaded': loaded, 'out': json.loads(buf.getvalue())}))\n"
    )
    for cmd_args, stdin_text in (
        (["search", "--stdin", "--limit", "25", "--budget", "0.4", "--sync-ttl", "60"], "warm-fast-path-token\n"),
        (["recent", "--sync-ttl", "60"], ""),
    ):
        proc = subprocess.run(
            [sys.executable, "-c", probe, str(ROOT / "scripts"), stdin_text, json.dumps(cmd_args), str(fake_repo / "scripts")],
            env=env, capture_output=True, text=True, check=True,
        )
        res = json.loads(proc.stdout)
        assert res["loaded"] == [], f"{cmd_args[0]} imported heavy/deferred modules: {res['loaded']}"
        assert len(res["out"]["hits"]) == 1
        assert res["out"]["hits"][0]["session_id"] == _sid(1)
        assert res["out"]["hits"][0]["bin"] == "/usr/local/bin/claude"


def test_thin_cli_entrypoint_and_non_ascii_query_and_trailing_slash_cwd(isolated_env: dict[str, Path]) -> None:
    tmp = isolated_env["tmp"]
    ws = tmp / "proj-cafe"
    ws.mkdir()
    _write_claude_session(
        isolated_env["claude"],
        ws,
        _sid(77),
        [{"type": "user", "cwd": f"{ws}/", "sessionId": _sid(77),
          "timestamp": "2026-12-30T10:00:00Z", "message": {"content": "Fix café résumé search pipeline"}}],
    )
    env = {
        **os.environ,
        "HOME": str(tmp),
        "GREENLIGHT_HOME": str(isolated_env["gl"]),
        "CLAUDE_CONFIG_DIR": str(isolated_env["claude"]),
        "CODEX_HOME": str(isolated_env["codex"]),
        "AGY_HOME": str(isolated_env["agy"]),
        "OPENCODE_DATA_HOME": str(isolated_env["opencode"]),
        "GEMINI_HOME": str(isolated_env["gemini"]),
        "PI_CODING_AGENT_DIR": str(isolated_env["pi"]),
    }
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "transcript_search.py"), "index", "--days", "30", "--budget", "10"],
        env=env, capture_output=True, text=True, check=True,
    )
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "transcript_search.py"), "search", "--stdin", "--sync-ttl", "60"],
        input="café\n", env=env, capture_output=True, text=True, check=True,
    )
    out = json.loads(proc.stdout)
    assert len(out["hits"]) == 1
    hit = out["hits"][0]
    assert hit["session_id"] == _sid(77)
    assert hit["workspace"] == "proj-cafe"
    assert hit["exists"] is True
    assert "café" in hit["snippet"]

    # ASCII query matching diacritic text exercises lazy unicodedata fallback in _fold_diacritics
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "transcript_search.py"), "search", "--stdin", "--sync-ttl", "60"],
        input="resume\n", env=env, capture_output=True, text=True, check=True,
    )
    out2 = json.loads(proc2.stdout)
    assert len(out2["hits"]) == 1
    assert "résumé" in out2["hits"][0]["snippet"]


def test_format_hit_dot_cwd_and_per_query_isdir_cache(
    isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp = isolated_env["tmp"]
    ts = isolated_env["mod"]
    ws_live = tmp / "proj-live"
    ws_live.mkdir()
    ws_gone = tmp / "proj-gone"

    for i, cwd_val in enumerate((f"{ws_live}/.", f"{ws_live}/.", str(ws_gone), str(ws_gone)), start=80):
        _write_claude_session(
            isolated_env["claude"],
            ws_live,
            _sid(i),
            [{"type": "user", "cwd": cwd_val, "sessionId": _sid(i),
              "timestamp": "2026-12-30T10:00:00Z", "message": {"content": f"shared-cache-token session {i}"}}],
        )

    ts.build_index(days=30)

    calls: list[str] = []
    real_isdir = os.path.isdir

    def counting_isdir(p: str | os.PathLike[str]) -> bool:
        calls.append(os.fspath(p))
        return real_isdir(p)

    monkeypatch.setattr(ts.os.path, "isdir", counting_isdir)

    ws_targets = {f"{ws_live}/.", str(ws_gone)}
    res1 = ts.search("shared-cache-token", limit=10, sync=False)
    assert len(res1["hits"]) == 4
    # Two sessions share ws_live/. and two share ws_gone -> exactly 1 stat per distinct cwd
    assert sorted(c for c in calls if c in ws_targets) == sorted(ws_targets)
    by_cwd = {h["cwd"]: (h["workspace"], h["exists"]) for h in res1["hits"]}
    assert by_cwd[f"{ws_live}/."] == ("proj-live", True)
    assert by_cwd[str(ws_gone)] == ("proj-gone", False)

    # Removing ws_live must be observed on the next query (cache is per-query, never stale across calls)
    ws_live.rmdir()
    calls.clear()
    res2 = ts.recent_sessions(limit=10, sync=False)
    assert len(res2["hits"]) == 4
    assert sorted(c for c in calls if c in ws_targets) == sorted(ws_targets)
    assert all(h["exists"] is False for h in res2["hits"])


def test_local_regexes_match_canonical_definitions() -> None:
    import agent_sessions
    import harness
    import transcript_search

    assert transcript_search._SESSION_ID_RE.pattern == harness.SESSION_ID_RE.pattern
    assert transcript_search._BIN_RE.pattern == agent_sessions.BIN_RE.pattern


def test_harness_bins_respects_shared_config_tilde_and_rejects_bad_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import _gl.config_store as config_store
    import transcript_search as ts

    # Shared config override when greenlight/harness aren't overriding CONFIG
    monkeypatch.delitem(sys.modules, "greenlight", raising=False)
    monkeypatch.delitem(sys.modules, "harness", raising=False)
    monkeypatch.setattr(
        config_store,
        "_SHARED_CONFIG",
        {
            "harnesses": {
                "claude": {"bin": "/opt/bin/claude"},
                "codex": {"bin": "/opt/../evil/codex"},
                "agy": {"bin": "relative/agy"},
                "gemini": {"bin": "/bin/sh;id"},
            }
        },
    )
    assert ts._harness_bins({"claude", "codex", "agy", "gemini"}) == {"claude": "/opt/bin/claude"}

    # Fallback to config.json expands ~ in GREENLIGHT_HOME and tolerates unresolvable ~user
    monkeypatch.setattr(config_store, "_SHARED_CONFIG", None)
    fake_home = tmp_path / "home"
    gl_dir = fake_home / ".gl-custom"
    gl_dir.mkdir(parents=True)
    (gl_dir / "config.json").write_text(json.dumps({"harnesses": {"codex": {"bin": "/usr/bin/codex"}}}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("GREENLIGHT_HOME", "~/.gl-custom")
    assert ts._harness_bins({"codex"}) == {"codex": "/usr/bin/codex"}
    assert ts._harness_bins(set()) == {}
    monkeypatch.setenv("GREENLIGHT_HOME", "~nonexistent_greenlight_user_xyz/.gl")
    assert ts._harness_bins({"codex"}) == {}


def test_lazy_module_getattr_and_unknown_attr() -> None:
    probe = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import transcript_search as ts\n"
        "before = [m for m in ('agent_sessions', 'subscriptions') if m in sys.modules]\n"
        "a = ts.agent_sessions\n"
        "s = ts.subscriptions\n"
        "same = (a is sys.modules['agent_sessions']) and (s is sys.modules['subscriptions']) and (ts.agent_sessions is a)\n"
        "try:\n"
        "    _ = ts.nonexistent_lazy_attr_xyz\n"
        "    err = ''\n"
        "except AttributeError as e:\n"
        "    err = str(e)\n"
        "print(json.dumps({'before': before, 'same': same, 'err': err}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(ROOT / "scripts")],
        capture_output=True, text=True, check=True,
    )
    res = json.loads(proc.stdout)
    assert res["before"] == []
    assert res["same"] is True
    assert "nonexistent_lazy_attr_xyz" in res["err"]


def test_fast_parse_args_matches_argparse_and_falls_back() -> None:
    import transcript_search as ts

    valid_cases = [
        ["search", "--stdin", "--limit=12", "--days", "7", "--budget=0.4", "--sync-ttl=5", "--no-sync", "--", "-dash"],
        ["search", "foo", "--", "-dash"],
        ["search", "--limit", "5", "foo", "--no-sync"],
        ["search", "--harness=-h", "--budget=-1e3"],
        ["recent", "--limit=5", "--harness=claude", "--sync-ttl", "5"],
        ["index", "--days", "14", "--budget", "12.5", "--harness", "codex"],
        ["status"],
    ]
    for argv in valid_cases:
        fast = ts._parse_args(argv)
        ref = ts._parse_args_argparse(argv)
        for attr, expected in vars(ref).items():
            assert getattr(fast, attr) == expected, (argv, attr)

    error_cases = [
        ["--help"],
        ["search", "--limit=notanint"],
        ["search", "--stdin=1"],
        ["search", "--limit"],
        ["search", "--harness", "--no-sync"],
        ["index", "--harness", "-h"],
        ["search", "foo", "--limit", "5", "bar"],
        ["search", "foo", "--limit", "5", "--", "-dash"],
        ["search", "--budget", "-inf"],
        ["recent", "--"],
        ["status", "extra"],
    ]
    for argv in error_cases:
        with pytest.raises(SystemExit) as fast_exc:
            ts._parse_args(argv)
        with pytest.raises(SystemExit) as ref_exc:
            ts._parse_args_argparse(argv)
        assert fast_exc.value.code == ref_exc.value.code, argv

    # Python 3.12 rejects `-1e3` in argparse while 3.13+ accepts it; fast parser must match argparse either way
    for argv in (["search", "--budget", "-1e3"], ["search", "--limit", "-5"]):
        try:
            ref = ts._parse_args_argparse(argv)
        except SystemExit as ref_exc:
            with pytest.raises(SystemExit) as fast_exc:
                ts._parse_args(argv)
            assert fast_exc.value.code == ref_exc.code, argv
        else:
            fast = ts._parse_args(argv)
            for attr, expected in vars(ref).items():
                assert getattr(fast, attr) == expected, (argv, attr)


