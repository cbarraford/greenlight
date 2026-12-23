"""Regression, concurrency, cache-invalidation, and protocol tests for backend performance optimizations."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import agent_sessions  # noqa: E402
import dash  # noqa: E402
import greenlight  # noqa: E402
import ios  # noqa: E402
import ios_bridge  # noqa: E402
import microtick  # noqa: E402
import pane  # noqa: E402
import pane_log  # noqa: E402
import term_bridge  # noqa: E402
import ws_state  # noqa: E402


@pytest.fixture()
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(dash, "DASH", home / "dash")
    monkeypatch.setattr(ws_state, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "state")
    dash.clear_caches()
    ws_state.clear_caches()
    agent_sessions.clear_caches()
    pane_log.clear_caches()
    ios.clear_caches()
    yield home
    dash.clear_caches()
    ws_state.clear_caches()
    agent_sessions.clear_caches()
    pane_log.clear_caches()
    ios.clear_caches()


def test_dash_delta_stream_protocol_and_thumbs_hash(isolated_home, monkeypatch):
    puck_base = {
        "name": "alpha",
        "state": "raised",
        "step": "review",
        "owner": "me",
        "action": "review it",
        "mr": {"verify": {"thumbs": [{"label": "shot", "data_uri": "data:image/png;base64,AAAA"}], "thumbs_hash": "h1"}},
    }
    basement_base = {"trees": [{"path": "/w/alpha", "agent": "done"}], "panes": {}, "ts": 100, "listedAt": 100.0}
    frames_in = [
        # 1: initial full frame
        {"ts": 100, "scanned": 90, "pucks": [puck_base], "trees": [], "usage": [], "hostMetrics": {"cpu": 10}, "basement": dict(basement_base)},
        # 2: identical board, only ts + hostMetrics changed -> heartbeat
        {"ts": 105, "scanned": 90, "pucks": [puck_base], "trees": [], "usage": [], "hostMetrics": {"cpu": 42}, "basement": {**basement_base, "ts": 105, "pane_events": [{"op": "split"}]}},
        # 3: center changed, same thumbs_hash -> delta without thumbs and without basement
        {"ts": 110, "scanned": 90, "pucks": [{**puck_base, "state": "working"}], "trees": [], "usage": [], "hostMetrics": {"cpu": 45}, "basement": {**basement_base, "ts": 110}},
        # 4: center thumbs_hash changed -> delta WITH new thumbs
        {"ts": 115, "scanned": 90, "pucks": [{**puck_base, "state": "working", "mr": {"verify": {"thumbs": [{"label": "shot", "data_uri": "data:image/png;base64,BBBB"}], "thumbs_hash": "h2"}}}], "trees": [], "usage": [], "basement": {**basement_base, "ts": 115}},
        # 5: only basement changed -> delta with basement, without pucks
        {"ts": 120, "scanned": 90, "pucks": [{**puck_base, "state": "working", "mr": {"verify": {"thumbs": [{"label": "shot", "data_uri": "data:image/png;base64,BBBB"}], "thumbs_hash": "h2"}}}], "trees": [], "usage": [], "basement": {**basement_base, "trees": [{"path": "/w/alpha", "agent": "working"}], "ts": 120}},
        # 6: error -> resets sent_full
        RuntimeError("transient"),
        # 7: recovery -> full snapshot again with thumbs restored
        {"ts": 130, "scanned": 90, "pucks": [puck_base], "trees": [], "usage": [], "basement": dict(basement_base)},
    ]
    it = iter(frames_in)

    def next_frame(_with_trees):
        v = next(it)
        if isinstance(v, Exception):
            raise v
        return v

    out = io.StringIO()
    monkeypatch.setenv("GREENLIGHT_STREAM_DELTA", "1")
    with (
        mock.patch.object(dash, "_frame", side_effect=next_frame),
        mock.patch.object(dash, "record"),
        mock.patch.object(dash, "oops"),
        mock.patch.object(dash, "_nap", side_effect=[None, None, None, None, None, None, StopIteration]),
        mock.patch.object(sys, "stdout", out),
        pytest.raises(StopIteration),
    ):
        dash._stream(1, with_trees=True)

    emitted = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert len(emitted) == 7

    # rev is "<stream process>:<n>": one prefix for the whole stream, n bumped when the board changes
    boots = {str(f.get("rev", "")).rpartition(":")[0] for f in emitted if "rev" in f}
    assert len(boots) == 1 and all(boots), boots
    rev_n = lambda f: int(str(f["rev"]).rpartition(":")[2])  # noqa: E731
    assert emitted[0]["kind"] == "full" and emitted[0]["seq"] == 1 and rev_n(emitted[0]) == 1 and emitted[0]["basement_rev"] == 1
    assert emitted[0]["pucks"][0]["mr"]["verify"]["thumbs_hash"] == "h1"
    assert "thumbs" in emitted[0]["pucks"][0]["mr"]["verify"]

    assert emitted[1]["kind"] == "heartbeat" and emitted[1]["seq"] == 2 and rev_n(emitted[1]) == 1 and emitted[1]["basement_rev"] == 1
    assert "pucks" not in emitted[1] and "basement" not in emitted[1]
    assert emitted[1]["hostMetrics"] == {"cpu": 42}
    assert emitted[1]["pane_events"] == [{"op": "split"}]

    assert emitted[2]["kind"] == "delta" and emitted[2]["seq"] == 3 and emitted[2]["base_seq"] == 2 and rev_n(emitted[2]) == 2 and emitted[2]["basement_rev"] == 1
    assert "basement" not in emitted[2]
    assert emitted[2]["pucks"][0]["mr"]["verify"]["thumbs_hash"] == "h1"
    assert "thumbs" not in emitted[2]["pucks"][0]["mr"]["verify"]

    assert emitted[3]["kind"] == "delta" and emitted[3]["seq"] == 4 and rev_n(emitted[3]) == 3
    assert emitted[3]["pucks"][0]["mr"]["verify"]["thumbs"][0]["data_uri"].endswith("BBBB")

    assert emitted[4]["kind"] == "delta" and emitted[4]["seq"] == 5 and rev_n(emitted[4]) == 3 and emitted[4]["basement_rev"] == 2
    assert "pucks" not in emitted[4] and "basement" in emitted[4]

    assert "error" in emitted[5]

    assert emitted[6]["kind"] == "full" and "thumbs" in emitted[6]["pucks"][0]["mr"]["verify"]

    # Delta clears removed top-level keys (scan_error, hostMetrics) and forwards basement_error
    st: dict = dash._stream_state()
    f1 = dash._encode_delta_frame(
        {"ts": 1, "scanned": 1, "pucks": [puck_base], "trees": [], "usage": [], "hostMetrics": {"cpu": 5}, "scan_error": {"msg": "boom", "fix": "", "ts": 1}, "basement": dict(basement_base)},
        st, with_trees=True,
    )
    assert f1["kind"] == "full" and f1["scan_error"]["msg"] == "boom"
    f2 = dash._encode_delta_frame(
        {"ts": 2, "scanned": 1, "pucks": [puck_base], "trees": [], "usage": []},
        st, with_trees=True,
    )
    assert f2["kind"] == "delta" and f2["scan_error"] is None and f2["hostMetrics"] is None and f2["basement_error"] is True
    f3 = dash._encode_delta_frame(
        {"ts": 3, "scanned": 1, "pucks": [puck_base], "trees": [], "usage": []},
        st, with_trees=True,
    )
    assert f3["kind"] == "heartbeat" and f3["basement_error"] is True and "hostMetrics" not in f3

    # #482 review: a frame whose listing is unchanged says when it listed it (listedAt), so the app can put the stream's
    # listing back over a stale one-off fetch; a frame with a new basement carries its own
    st = dash._stream_state()
    bt = {"trees": [{"path": "/w/a"}], "listOk": True}
    frame = lambda ts, pucks, b: dash._encode_delta_frame(  # noqa: E731
        {"ts": ts, "scanned": 1, "pucks": pucks, "trees": [], "usage": [], "basement": b}, st, with_trees=True)
    assert frame(1, [puck_base], bt | {"listedAt": 1.5})["kind"] == "full"
    hb = frame(2, [puck_base], bt | {"listedAt": 2.5})
    assert hb["kind"] == "heartbeat" and hb["listedAt"] == 2.5
    dl = frame(3, [], bt | {"listedAt": 3.5})
    assert dl["kind"] == "delta" and "basement" not in dl and dl["listedAt"] == 3.5
    nb = frame(4, [], {"trees": [], "listOk": True, "listedAt": 4.5})
    assert nb["kind"] == "delta" and nb["basement"]["listedAt"] == 4.5 and "listedAt" not in nb

    # _load_last_json shallow clone isolates row/agent/next mutations from cache
    last_f = isolated_home / "last.json"
    last_f.write_text(json.dumps({"ts": 1, "rows": [{"id": "w1", "name": "a", "agent": {"state": "done"}, "next": {"step": "merge"}}]}))
    d1 = dash._load_last_json(copy_data=True)
    d1["rows"][0]["agent"]["state"] = "mutated"
    d1["rows"][0]["next"]["step"] = "mutated"
    d2 = dash._load_last_json(copy_data=True)
    assert d2["rows"][0]["agent"]["state"] == "done" and d2["rows"][0]["next"]["step"] == "merge"


def test_dash_caches_record_skip_and_untracked_diff(isolated_home, tmp_path):
    # record() skips rewriting state.json when puck signatures did not change
    p1 = {"name": "alpha", "state": "raised", "step": "review", "owner": "me", "action": "review"}
    dash.record([p1])
    sf = isolated_home / "dash" / "state.json"
    ino1 = sf.stat().st_ino
    dash.record([p1])
    assert sf.stat().st_ino == ino1  # no redundant temp-file + os.replace

    # _verify_thumbs_with_hash caches PNG reads & invalidates on overwrite
    vdir = isolated_home / "verify" / "web" / ios.workspace_slug(tmp_path)
    vdir.mkdir(parents=True)
    png = vdir / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n1111")
    t1, h1 = dash._verify_thumbs_with_hash(str(tmp_path))
    assert len(t1) == 1 and h1
    t2, h2 = dash._verify_thumbs_with_hash(str(tmp_path))
    assert t2 == t1 and h2 == h1
    png.write_bytes(b"\x89PNG\r\n\x1a\n22222222")
    t3, h3 = dash._verify_thumbs_with_hash(str(tmp_path))
    assert h3 != h1 and t3[0]["data_uri"] != t1[0]["data_uri"]

    # Pure-Python _untracked_diff handles normal, empty, binary, no-newline, and >DIFF_CAP
    (tmp_path / "empty.txt").write_bytes(b"")
    (tmp_path / "normal.txt").write_text("a\nb\n")
    (tmp_path / "nonl.txt").write_text("only")
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02")
    (tmp_path / "huge.txt").write_text("x\n" * (dash.DIFF_CAP // 2 + 10))
    assert dash._untracked_diff(tmp_path, "empty.txt", True) == ("0", "0", "")
    a, d, patch = dash._untracked_diff(tmp_path, "normal.txt", True)
    assert (a, d) == ("2", "0") and "@@ -0,0 +1,2 @@\n+a\n+b\n" in patch
    a2, d2, patch2 = dash._untracked_diff(tmp_path, "nonl.txt", True)
    assert (a2, d2) == ("1", "0") and "\\ No newline at end of file" in patch2
    assert dash._untracked_diff(tmp_path, "bin.dat", True)[:2] == ("-", "-")
    ah, dh, ph = dash._untracked_diff(tmp_path, "huge.txt", True)
    assert int(ah) > 100000 and dh == "0" and "exceeds diff size limit" in ph


def test_untracked_diff_matches_git_no_index(tmp_path):
    """#482 review: the pure-Python diff followed symlinks (showing a file outside the worktree), split on \\f and \\r,
    and always said 100644. Each case must match `git diff --no-index` byte for byte, header lines past `index` included."""
    outside = tmp_path / "secret.txt"
    outside.write_text("do not show\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "link").symlink_to(outside)
    (wt / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (wt / "run.sh").chmod(0o755)
    (wt / "ff.c").write_bytes("a\x0cb\nc\r\nd\u2028e".encode())
    (wt / "one.txt").write_text("x\n")
    for rel in ("link", "run.sh", "ff.c", "one.txt"):
        git = subprocess.run(["git", "-c", "core.autocrlf=false", "diff", "--no-index", "--numstat", "--", "/dev/null", rel], cwd=wt,
                             capture_output=True, text=True).stdout.split("\t")[:2]
        patch = subprocess.run(["git", "-c", "core.autocrlf=false", "diff", "--no-index", "--", "/dev/null", rel], cwd=wt, capture_output=True).stdout
        # core.autocrlf off: a Mac's global `input` would show git's \r\n as \n (the raw bytes are what's compared)
        want = [ln for ln in patch.decode().splitlines(keepends=True) if not ln.startswith("index ")]
        want[0] = f"diff --git a/{rel} b/{rel}\n"  # git names the /dev/null side a/<rel> too, but spell it out
        a, d, got = dash._untracked_diff(wt, rel, True)
        assert [a, d] == git, (rel, a, d, git)
        assert got == "".join(want), (rel, got, want)
    assert "do not show" not in dash._untracked_diff(wt, "link", True)[2]


def test_ws_state_cache_invalidation_concurrency_and_git_v2(isolated_home, tmp_path):
    # Card cache returns isolated copies and invalidates on save and out-of-process rewrite
    c = ws_state.blank("ws-cache")
    c["goal_contract"] = "v1"
    ws_state.save(c)
    loaded1 = ws_state.load("ws-cache")
    loaded1["open_risks"].append("mutated-locally")
    loaded2 = ws_state.load("ws-cache")
    assert loaded2["open_risks"] == []  # mutation did not corrupt cache

    # Out-of-process overwrite invalidates stat key
    raw = json.loads(ws_state.path("ws-cache").read_text())
    raw["goal_contract"] = "v2-external"
    tmp_f = ws_state.path("ws-cache").with_suffix(".ext")
    tmp_f.write_text(json.dumps(raw))
    os.replace(tmp_f, ws_state.path("ws-cache"))
    assert ws_state.load("ws-cache")["goal_contract"] == "v2-external"

    # Concurrent save + load + top under WAL SQLite
    errs: list[Exception] = []

    def worker(i: int):
        try:
            card = ws_state.blank(f"concurrent-{i}")
            card["goal_contract"] = f"fix perf issue token{i}"
            ws_state.save(card)
            got = ws_state.load(f"concurrent-{i}")
            assert got["goal_contract"] == f"fix perf issue token{i}"
            hits = ws_state.top(f"token{i}", k=3, kinds=("card",))
            assert any(h["name"] == f"concurrent-{i}" for h in hits)
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errs == []

    # Real git repo local_work() v2 single-fork fast path + invalidation
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    (repo / "f.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=git_env)
    sha1 = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    assert ws_state.local_work(str(repo), mr_sha=sha1) == {}
    (repo / "f.txt").write_text("two\n")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True, capture_output=True)
    assert ws_state.local_work(str(repo), mr_sha=sha1) == {"dirty": 1, "ahead": 0}
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "second"], check=True, capture_output=True, env=git_env)
    assert ws_state.local_work(str(repo), mr_sha=sha1) == {"dirty": 0, "ahead": 1}


def test_agent_sessions_sqlite_cache_invalidation(isolated_home, tmp_path, monkeypatch):
    agy_home = tmp_path / "agy"
    agy_home.mkdir()
    monkeypatch.setenv("AGY_HOME", str(agy_home))
    ws = str(tmp_path / "ws1")
    db_path = agy_home / "conversation_summaries.db"
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time INTEGER, parent_conversation_id TEXT)")
    now_ms = int(time.time() * 1000)
    db.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)", ("11111111-1111-1111-1111-111111111111", json.dumps([ws]), now_ms, ""))
    db.commit()
    db.close()

    res1 = agent_sessions._agy_latest_sessions({ws}, time.time() - 3600)
    assert res1[ws][1] == "11111111-1111-1111-1111-111111111111"

    # Insert newer session (even in WAL) -> stat stamp changes, cache invalidates immediately
    db2 = sqlite3.connect(db_path)
    db2.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)", ("22222222-2222-2222-2222-222222222222", json.dumps([ws]), now_ms + 5000, ""))
    db2.commit()
    db2.close()
    res2 = agent_sessions._agy_latest_sessions({ws}, time.time() - 3600)
    assert res2[ws][1] == "22222222-2222-2222-2222-222222222222"


def test_pane_log_run_parser_parity_and_incremental_cache(isolated_home, tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    cur = log_dir / "mc-inc.jsonl"
    header = json.dumps({"ts": 1000, "meta": {"session": "mc-inc", "cwd": str(tmp_path), "gen": 3}}) + "\n"
    rec1 = json.dumps({"ts": 1001, "d": "\x1b[32mhello\x1b[0m\x08O world\r\nspin 1\rspin 2\r\n"}) + "\n"
    cur.write_text(header + rec1)
    r1 = pane_log.read_session("mc-inc", log_dir=log_dir)
    assert [e["text"] for e in r1["entries"]] == ["hellO world", "spin 2"]
    assert [e["id"] for e in r1["entries"]] == ["mc-inc.g3:0", "mc-inc.g3:1"]

    # Append more lines: incremental cache advances from offset without reparsing from 0
    rec2 = json.dumps({"ts": 5000, "d": "third line\r\npartial"}) + "\n"
    with cur.open("a") as fh:
        fh.write(rec2)
    r2 = pane_log.read_session("mc-inc", log_dir=log_dir)
    assert [e["text"] for e in r2["entries"]] == ["hellO world", "spin 2", "third line", "partial"]
    assert r2["entries"][2]["id"] == "mc-inc.g3:2" and r2["entries"][3]["partial"] is True

    # Truncate/rewrite same path: cache resets cleanly
    cur.write_text(header + json.dumps({"ts": 9000, "d": "fresh\r\n"}) + "\n")
    r3 = pane_log.read_session("mc-inc", log_dir=log_dir)
    assert [e["text"] for e in r3["entries"]] == ["fresh"]


def test_term_bridge_coalesce_priority_and_idle_timeout(tmp_path):
    r_in, w_in = os.pipe()
    r_out, w_out = os.pipe()
    try:
        bridge = term_bridge.TermBridge(socket=f"gl-perf-{os.getpid()}", in_fd=r_in, out_fd=w_out)
        assert bridge._select_timeout() is None  # 0 idle wakeups when nothing pending
        assert bridge._event_priority((mock.Mock(data="stdin"), 1)) < bridge._event_priority((mock.Mock(data=object()), 1))

        # Coalesces multiple non-blocking reads in one _read_pane pass
        pr, pw = os.pipe()
        term_bridge._set_nonblock(pr)
        fake_proc = mock.Mock()
        fake_proc.poll.return_value = None
        pane_obj = term_bridge.PaneProc("0:1", "mc-c1", pr, fake_proc)
        bridge.panes["0:1"] = pane_obj
        emitted: list[bytes] = []
        bridge._emit_out = lambda _pid, data, mark=False: emitted.append(data)  # type: ignore[method-assign]
        os.write(pw, b"chunk-1|")
        os.write(pw, b"chunk-2|")
        bridge._read_pane(pane_obj)
        os.close(pw)
        pane_obj.close_master()
        assert emitted == [b"chunk-1|chunk-2|"]
        fake_proc.poll.return_value = 0
        bridge.shutdown()
    finally:
        for fd in (r_in, w_in, r_out, w_out):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_pane_drain_fast_path_and_microtick_parallel_ci(isolated_home):
    # pane.drain_events does not create .pane-events.lock when pane-events.jsonl is absent
    assert pane.drain_events(home=isolated_home) == []
    assert not (isolated_home / ".pane-events.lock").exists()

    # microtick.run_due skips acquiring .drain.lock when queue is empty
    assert microtick.run_due() == []
    assert not (isolated_home / "microticks" / ".drain.lock").exists()

    # microtick._ci_edges runs multiple CI checks cleanly and isolates errors
    rows = {
        "/w/a": {"next": {"owner": "ci"}, "mr": {"iid": 1}},
        "/w/b": {"next": {"owner": "ci"}, "mr": {"iid": 2}},
        "/w/c": {"next": {"owner": "ci"}, "mr": {"iid": 3}},
    }

    def fake_settled(r):
        iid = r["mr"]["iid"]
        if iid == 2:
            raise RuntimeError("forge hiccup")
        return f"sha-{iid}"

    out, fired = microtick._ci_edges(rows, {}, fake_settled)
    assert sorted(out) == [("/w/a", "ci"), ("/w/c", "ci")]
    assert fired == {"/w/a": "sha-1", "/w/c": "sha-3"}


def test_ios_find_crashes_header_filter_and_bridge_tar_pull(isolated_home, tmp_path, monkeypatch):
    # find_crashes with explicit bundle_id skips inspect_project and skips non-matching bodies
    cdir = tmp_path / "DiagnosticReports"
    cdir.mkdir()
    monkeypatch.setattr(ios, "crash_reports_dir", lambda: cdir)
    (cdir / "other.ips").write_text(json.dumps({"bundleID": "com.other.app", "app_name": "Other"}) + "\n{INVALID_BODY_SHOULD_NOT_PARSE")
    (cdir / "mine.ips").write_text(
        json.dumps({"bundleID": "com.me.app", "app_name": "MyApp", "timestamp": "2026-01-01"}) + "\n"
        + json.dumps({"exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"}, "faultingThread": 0, "threads": [{"frames": [{"symbol": "boom"}]}]})
    )
    with mock.patch.object(ios, "inspect_project", side_effect=AssertionError("should not inspect when bundle_id given")):
        res = ios.find_crashes(tmp_path, bundle_id="com.me.app", since_mins=60)
    assert res["count"] == 1 and res["crashes"][0]["file"] == "mine.ips"

    # ios_bridge._pull_files_batch pulls multiple screenshots in 1 SSH tar call
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        for name, data in (("a.png", b"PNG_A"), ("b.png", b"PNG_B")):
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    fake_cp = subprocess.CompletedProcess(["ssh"], 0, buf.getvalue(), b"")
    dest = tmp_path / "pulled"
    with mock.patch.object(ios_bridge, "_ssh_run", return_value=fake_cp) as m_ssh:
        ok_map = ios_bridge._pull_files_batch("macbox", [("/remote/a.png", dest / "a.png"), ("/remote/b.png", dest / "b.png")])
    assert m_ssh.call_count == 1
    assert ok_map == {"/remote/a.png": True, "/remote/b.png": True}
    assert (dest / "a.png").read_bytes() == b"PNG_A" and (dest / "b.png").read_bytes() == b"PNG_B"


def test_review_regressions_pane_log_term_bridge_ws_state_ios(isolated_home, tmp_path):
    # 1 & 2. pane_log: unterminated trailing line doesn't double-feed, and in-place rewrite invalidates cache
    log_dir = tmp_path / "pl-rev"
    log_dir.mkdir()
    cur = log_dir / "mc-rev.jsonl"
    hdr = json.dumps({"ts": 1000, "meta": {"session": "mc-rev", "cwd": str(tmp_path), "gen": 1}}) + "\n"
    line1 = json.dumps({"ts": 1001, "d": "hello\r\n"}) + "\n"
    partial_rec = json.dumps({"ts": 1002, "d": "partial-abc"})  # no trailing newline
    cur.write_text(hdr + line1 + partial_rec)
    r_a = pane_log.read_session("mc-rev", log_dir=log_dir)
    assert [e["text"] for e in r_a["entries"]] == ["hello", "partial-abc"]
    cur.write_text(hdr + line1 + partial_rec + "\n")
    r_b = pane_log.read_session("mc-rev", log_dir=log_dir)
    assert [e["text"] for e in r_b["entries"]] == ["hello", "partial-abc"]  # not duplicated!

    # Same-size in-place overwrite on same inode invalidates via mtime_ns/anchor
    old_st = cur.stat()
    cur.write_text(hdr + json.dumps({"ts": 1001, "d": "WORLD\r\n"}) + "\n" + json.dumps({"ts": 1002, "d": "partial-xyz"}) + "\n")
    os.utime(cur, ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 1_000_000))
    r_c = pane_log.read_session("mc-rev", log_dir=log_dir)
    assert [e["text"] for e in r_c["entries"]] == ["WORLD", "partial-xyz"]

    # Larger in-place overwrite on same inode (different prefix) invalidates anchor instead of mid-file seek
    cur.write_text(hdr + json.dumps({"ts": 2000, "d": "completely-new-prefix-line\r\n"}) + "\n" + json.dumps({"ts": 2001, "d": "second-line\r\n"}) + "\n")
    r_d = pane_log.read_session("mc-rev", log_dir=log_dir)
    assert [e["text"] for e in r_d["entries"]] == ["completely-new-prefix-line", "second-line"]

    # 3 & 4. term_bridge: pending kills wait on open + cleanup (not SIGTERMed), and _flush_out flushes on stop
    pool = term_bridge.StandbyPool("/usr/bin/tmux", f"gl-rev-{os.getpid()}", {})
    fake_kill = mock.Mock()
    fake_kill.wait.return_value = 0
    pool._pending_kills.append((fake_kill, "mc-k1", time.monotonic()))
    assert pool.has_pending_work() is True
    pool.wait_pending_kills(session="mc-other")
    assert len(pool._pending_kills) == 1
    pool.wait_pending_kills(session="mc-k1")
    assert len(pool._pending_kills) == 0 and fake_kill.wait.called

    # cleanup() waits for pending kills instead of SIGTERMing them
    fake_kill2 = mock.Mock()
    fake_kill2.wait.return_value = 0
    pool._pending_kills.append((fake_kill2, "mc-k2", time.monotonic()))
    pool.cleanup()
    assert fake_kill2.wait.called and not fake_kill2.terminate.called

    # 5 & 6. ws_state: reindex cleans stale -wal/-shm, and truncated index.sqlite rebuilds schema cleanly
    c1 = ws_state.blank("keep-ws")
    c1["goal_contract"] = "keep unique alpha"
    ws_state.save(c1)
    idx = ws_state.DIR / "index.sqlite"
    Path(f"{idx}-wal").write_bytes(b"stale-wal")
    Path(f"{idx}-shm").write_bytes(b"stale-shm")
    ws_state.reindex()
    assert not Path(f"{idx}-wal").exists() and not Path(f"{idx}-shm").exists()
    # In-place truncate of index.sqlite (size == 0, same inode) must still re-initialize schema
    idx.write_bytes(b"")
    with ws_state.index() as db:
        assert db.execute("SELECT count(*) FROM docs").fetchone()[0] == 0

    # 8. ws_state.local_work immediately sees working-tree edits & untracked files (no 5s stale TTL)
    repo = tmp_path / "live-git"
    repo.mkdir()
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    (repo / "a.txt").write_text("v1\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=git_env)
    assert ws_state.local_work(str(repo)) == {}
    (repo / "a.txt").write_text("v2\n")
    (repo / "untracked.txt").write_text("hi\n")
    assert ws_state.local_work(str(repo)) == {"dirty": 2, "ahead": 0}

    # 9. ios.inspect_project handles empty {"ios": {}} and keeps secondary schemes when cfg.scheme is set
    app_dir = tmp_path / "ios-empty"
    app_dir.mkdir()
    (app_dir / ".greenlight.json").write_text(json.dumps({"ios": {}}))
    assert ios.is_ios_project(app_dir) is True
    assert ios.inspect_project(app_dir)["is_ios"] is True



def test_fast_cli_turn_shares_turn(isolated_home, capsys, monkeypatch):
    """#482 review: `dash.py turn`'s fast path was a copy of turn(); it now calls it, so both answer alike."""
    import ade_basement
    import ade_common

    calls = []

    def tmux(*a):
        calls.append(a[0])
        if a[0] == "capture-pane":
            return "screen\n"
        return "codex\tnode"

    monkeypatch.setattr(ade_basement, "tmux", tmux)
    monkeypatch.setattr(ade_basement, "agent_type", lambda title, cmd: "codex")
    seen = {}
    monkeypatch.setattr(ade_common, "agent_state", lambda lines, label: seen.setdefault("r", {"provider": "local", "state": "done", "prob": 0.9, "label": label}))
    assert dash._fast_cli_turn(["turn", "mc-abc"]) is True
    assert json.loads(capsys.readouterr().out) == {"session": "mc-abc", "state": "done", "prob": 0.9}
    assert seen["r"]["label"] == "Codex" and dash.turn("mc-abc") == {"state": "done", "prob": 0.9}
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "")
    assert dash._fast_cli_turn(["turn", "mc-abc"]) is True
    assert json.loads(capsys.readouterr().out) == {"session": "mc-abc", "state": "gone", "prob": 1.0}
    assert dash._fast_cli_turn(["turn", "not-a-session"]) is False


def test_transcript_files_keeps_resumed_and_subagent_codex_rollouts(isolated_home, tmp_path, monkeypatch):
    """#482 review: the transcript list pruned old day dirs by the dir's mtime (a resumed rollout, appended to, left it
    old) and dropped subagent rollouts; it lists both again, while the latest-session pick still skips subagents."""
    ws = str(tmp_path / "ws")
    sess = tmp_path / "codex" / "sessions"
    old_day, new_day = sess / "2020" / "01" / "02", sess / time.strftime("%Y/%m/%d", time.gmtime())
    old_day.mkdir(parents=True)
    new_day.mkdir(parents=True)
    resumed = old_day / "rollout-2020-01-02T00-00-00-11111111-1111-1111-1111-111111111111.jsonl"
    resumed.write_text(json.dumps({"payload": {"cwd": ws, "id": "11111111-1111-1111-1111-111111111111"}}) + "\n")
    sub = new_day / "rollout-sub-22222222-2222-2222-2222-222222222222.jsonl"
    sub.write_text(json.dumps({"payload": {"cwd": ws, "source": {"subagent": "review"}}}) + "\n")
    long_ago = time.time() - 400 * 86400
    os.utime(old_day, (long_ago, long_ago))  # the dir: untouched since its day; the file: appended to just now
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(dash.ade_common, "claude_projects", lambda: [tmp_path / "no-claude"])
    monkeypatch.setenv("AGY_HOME", str(tmp_path / "no-agy"))
    found = {f.name for f, kind in dash.transcript_files(ws) if kind == "codex"}
    assert found == {resumed.name, sub.name}, found
    st = sub.stat()
    assert agent_sessions._codex_rollout_head(sub, st.st_ino, st.st_size) == ("", "", "")  # the latest-session pick: still skipped


def test_lazy_cold_imports_avoid_heavy_modules():
    """Importing usage, agent_sessions, and dash_rpc.trees must not eagerly pull in greenlight, harness,
    harness_limits, or ade_common at module import time."""
    heavy = ("greenlight", "harness", "harness_limits", "ade_common")
    for mod in ("usage", "agent_sessions", "dash_rpc.trees"):
        code = (
            f"import json, sys; sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
            f"import {mod}; "
            f"print(json.dumps([m for m in {heavy!r} if m in sys.modules]))"
        )
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=15)
        loaded = json.loads(p.stdout.strip())
        assert loaded == [], f"importing {mod} eagerly loaded heavy modules: {loaded}"
