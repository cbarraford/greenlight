"""The real hook datagram path and the stream's pane-confirmed follow-up."""
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_hook
import dash
import hook_relay
import microtick


def test_hook_wakes_stream_without_payload(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    (tmp_path / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
    sock = hook_relay.listen()
    assert sock is not None
    try:
        dash._RELAY_SOCK = sock
        dash._RELAY_EVENTS.clear()
        start = time.monotonic()
        sender = threading.Thread(target=lambda: (time.sleep(0.03), agent_hook.main(["--relay", "permission"])))
        sender.start()
        dash._nap(3)
        sender.join()
        assert capsys.readouterr().out == "{}\n"
        assert time.monotonic() - start < 1
        assert dash._RELAY_EVENTS[0]["event"] == "permission"
        assert dash._RELAY_EVENTS[0]["ws"] == str(tmp_path)
        assert hook_relay.receive(sock) == []
        assert not hook_relay.artifact_ready(tmp_path / "other-workspace")
        assert hook_relay.receive(sock) == []
        assert not hook_relay.send("untrusted-event")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as bad:
            bad.sendto(b'{"event":[],"ws":"/tmp","session":"mc-1234abcd"}', sock.getsockname())
        assert hook_relay.receive(sock) == []
        (tmp_path / "config.json").write_text("{}")
        assert not hook_relay.send("permission")
    finally:
        dash._RELAY_SOCK = None
        dash._RELAY_EVENTS.clear()
        hook_relay.close(sock)


def test_long_home_uses_short_private_socket_and_real_config(tmp_path, monkeypatch):
    home = tmp_path / ("long-home-" + "x" * 90)
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(home))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    (home / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
    with tempfile.TemporaryDirectory(prefix="gl-", dir="/tmp") as short_home:
        alias = Path(short_home) / "alias"
        alias.symlink_to(short_home, target_is_directory=True)
        monkeypatch.setattr(hook_relay.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(alias)))
        root = hook_relay.directory()
        monkeypatch.setenv("TMPDIR", "/tmp")
        assert hook_relay.directory() == root
        assert root.parent == Path(short_home).resolve()
        assert root != home / "relay"
        sock = hook_relay.listen()
        assert sock is not None
        try:
            assert len(str(sock.getsockname()).encode()) < 100
            assert root.stat().st_mode & 0o777 == 0o700
            assert hook_relay.send("question")
            assert [event["event"] for event in hook_relay.receive(sock)] == ["question"]
            (home / "config.json").write_text("{}")
            assert not hook_relay.send("question"), "the fallback socket must not change which config is read"
        finally:
            hook_relay.close(sock)
            root.rmdir()


def test_relay_waits_for_pane_confirmation_and_coalesces(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text(json.dumps({"microticks": {"local": True}}))
    session = "mc-1234abcd"
    event = {"event": "permission", "ws": str(tmp_path), "session": session, "seen": time.time(), "at": time.time()}
    pending = {(session, "permission"): event}
    seen = {}
    frame = {"basement": {"trees": [{"path": str(tmp_path)}], "panes": {session: {"state": "working"}}}}
    other = "mc-8765dcba"
    frame["basement"]["panes"][other] = {"state": "waiting"}
    dash._relay_frame(frame, pending, seen)
    assert pending and microtick.entries() == []
    frame["basement"]["panes"][session]["state"] = "waiting"
    dash._relay_frame(frame, pending, seen)
    assert not pending
    assert len(microtick.entries()) == 1
    # A repeated permission hook while the same pane is waiting cannot queue another follow-up.
    pending[(session, "permission")] = event
    dash._relay_frame(frame, pending, seen)
    assert microtick.entries()[0]["n"] == 1
    # Approval returns the pane to work without another relay event. Its next
    # permission prompt must queue a second follow-up.
    frame["basement"]["panes"][session]["state"] = "working"
    dash._relay_frame(frame, pending, seen)
    pending[(session, "permission")] = event | {"seen": time.time()}
    frame["basement"]["panes"][session]["state"] = "waiting"
    dash._relay_frame(frame, pending, seen)
    assert microtick.entries()[0]["n"] == 2
    # Stop is only completion after the pane reader says done, not when the hook fires.
    pending[(session, "stop")] = event | {"event": "stop"}
    dash._relay_frame(frame, pending, seen)
    assert pending
    frame["basement"]["panes"][session]["state"] = "done"
    dash._relay_frame(frame, pending, seen)
    assert microtick.entries()[0]["n"] == 3


def test_artifact_event_targets_live_workspace_preview(tmp_path):
    session = "mc-1234abcd"
    other = "mc-8765dcba"
    event = {"event": "artifact", "ws": str(tmp_path), "session": session,
             "seen": time.time(), "at": time.time()}
    frame = {"basement": {"trees": [{"path": str(tmp_path), "agentSessions": [session]},
                                      {"path": "/other", "agentSessions": [other]}],
                          "panes": {session: {"state": "working"}, other: {"state": "working"}}}}
    pending = {(session, "artifact"): event}
    dash._relay_frame(frame, pending, {})
    assert pending == {}
    preview = frame["basement"]["pane_events"]
    assert len(preview) == 1 and preview[0]["op"] == "preview" and preview[0]["path"] == str(tmp_path)
    assert isinstance(preview[0]["ts"], int)
    assert microtick.entries() == []
    # No matching live session means a forged or stale event cannot refresh another workspace.
    frame["basement"]["pane_events"].clear()
    stale = {("mc-dead", "artifact"): event | {"session": "mc-dead", "seen": time.time() - 2}}
    dash._relay_frame(frame, stale, {})
    assert stale == {}
    assert frame["basement"]["pane_events"] == []
    # A real session from another listed workspace cannot refresh this preview.
    wrong = {(other, "artifact"): event | {"session": other, "seen": time.time()}}
    dash._relay_frame(frame, wrong, {})
    assert frame["basement"]["pane_events"] == []


def test_edit_and_artifact_hooks_reach_preview_without_losing_stop(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    (tmp_path / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
    sock = hook_relay.listen()
    assert sock is not None
    try:
        dash._RELAY_SOCK = sock
        dash._RELAY_EVENTS.clear()
        for token in ("artifact", "edit", "stop"):
            assert agent_hook.main(["--relay", token]) == 0
        dash._nap(0.1)
        assert capsys.readouterr().out == "{}\n" * 3
        received = list(dash._RELAY_EVENTS)
        assert [ev["event"] for ev in received] == ["artifact", "edit", "stop"]
        pending = {}
        dash._queue_relay_events(pending, received)
        assert len(pending) == 3
        frame = {"ts": time.time(), "pucks": [],
                 "basement": {"trees": [{"path": str(tmp_path), "agentSessions": ["mc-1234abcd"]}],
                              "panes": {"mc-1234abcd": {"state": "done"}}}}
        stream = dash._stream_state()
        assert dash._encode_delta_frame(frame, stream, with_trees=True)["kind"] == "full"
        dash._relay_frame(frame, pending, {})
        assert pending == {}
        assert frame["basement"]["pane_events"][0]["path"] == str(tmp_path)
        wire = dash._encode_delta_frame(frame, stream, with_trees=True)
        assert wire["kind"] == "heartbeat"
        assert wire["pane_events"][0]["path"] == str(tmp_path)
    finally:
        dash._RELAY_SOCK = None
        dash._RELAY_EVENTS.clear()
        hook_relay.close(sock)


def test_second_artifact_after_fast_preview_is_not_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    (tmp_path / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
    sock = hook_relay.listen()
    assert sock is not None
    try:
        dash._RELAY_SOCK = sock
        dash._RELAY_EVENTS.clear()
        dash._RELAY_LAST.clear()
        assert hook_relay.send("artifact")
        assert dash._woken([sock.fileno()])
        assert [ev["event"] for ev in dash._RELAY_EVENTS] == ["artifact"]
        dash._RELAY_EVENTS.clear()  # first event already rendered and its status request finished
        assert hook_relay.send("artifact")
        assert dash._woken([sock.fileno()])
        assert [ev["event"] for ev in dash._RELAY_EVENTS] == ["artifact"]
    finally:
        dash._RELAY_SOCK = None
        dash._RELAY_EVENTS.clear()
        dash._RELAY_LAST.clear()
        hook_relay.close(sock)


def test_artifact_capture_accepts_launch_path_symlink(tmp_path, monkeypatch):
    link = tmp_path.parent / f"{tmp_path.name}-link"
    link.symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(link))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    (tmp_path / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
    sock = hook_relay.listen()
    assert sock is not None
    try:
        assert hook_relay.artifact_ready(tmp_path)
        assert [ev["event"] for ev in hook_relay.receive(sock)] == ["artifact"]
    finally:
        hook_relay.close(sock)
        link.unlink()


def test_poke_wakes_stream_even_when_hook_relay_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text("{}")  # external hook_relay opt-in is off
    sock = hook_relay.listen()
    assert sock is not None
    try:
        dash._RELAY_SOCK = sock
        dash._RELAY_EVENTS.clear()
        dash._RELAY_LAST.clear()
        assert not hook_relay.send("permission")
        start = time.monotonic()
        sender = threading.Thread(target=lambda: (time.sleep(0.03), hook_relay.poke(str(tmp_path), "mc-1234abcd")))
        sender.start()
        dash._nap(3)
        sender.join()
        assert time.monotonic() - start < 1
        assert [ev["event"] for ev in dash._RELAY_EVENTS] == ["start"]
        assert dash._RELAY_EVENTS[0]["ws"] == str(tmp_path)
    finally:
        dash._RELAY_SOCK = None
        dash._RELAY_EVENTS.clear()
        dash._RELAY_LAST.clear()
        hook_relay.close(sock)


def test_listen_sweeps_dead_sockets_and_old_test_folders(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="gl-", dir="/tmp") as top:
        top_p = Path(top).resolve()
        root = top_p / "gl-relay-0000000000000001"
        other, young = top_p / "gl-relay-0000000000000002", top_p / "gl-relay-0000000000000003"
        kept, s_file = top_p / "gl-relay-0000000000000004", top_p / "gl-relay-0000000000000005"
        unrelated = top_p / "gl-relay-backups"
        for d in (root, other, young, kept, s_file, unrelated):
            d.mkdir(mode=0o700)
        (kept / "notes.txt").write_text("not ours")
        (s_file / "s-notes.txt").write_text("regular file matching s-*")
        (s_file / "s-link").symlink_to(s_file / "s-notes.txt")
        (root / "s-keep.txt").write_text("regular file in root")
        for d in (root, other, unrelated):
            dead = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            dead.bind(str(d / "s-1-dead"))
            dead.close()
        live = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        live.bind(str(root / "s-2-live"))
        for d in (other, kept, s_file, unrelated):
            os.utime(d, (1, 1))
        monkeypatch.setattr(hook_relay, "directory", lambda: root)
        sock = hook_relay.listen()
        try:
            assert sock is not None
            assert sorted(p.name for p in root.iterdir()) == sorted(["s-2-live", "s-keep.txt", Path(sock.getsockname()).name])
            assert not other.exists() and young.exists() and (kept / "notes.txt").exists()
            assert (s_file / "s-notes.txt").exists() and (s_file / "s-link").is_symlink()
            assert unrelated.exists() and (unrelated / "s-1-dead").exists()
        finally:
            hook_relay.close(sock)
            live.close()


def test_listen_from_normal_relay_dir_sweeps_home_fallback_folders(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="gl-", dir="/tmp") as top:
        top_p = Path(top).resolve()
        root = top_p / "gl-home" / "relay"
        fb_home = top_p / "fake-home"
        fb_home.mkdir(mode=0o700)
        stale = fb_home / "gl-relay-deadbeef01234567"
        unrelated = fb_home / "gl-relay-backups"
        for d in (stale, unrelated):
            d.mkdir(mode=0o700)
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        dead.bind(str(stale / "s-1-dead"))
        dead.close()
        for d in (stale, unrelated):
            os.utime(d, (1, 1))
        monkeypatch.setattr(hook_relay, "directory", lambda: root)
        monkeypatch.setattr(hook_relay, "_fallback_parent", lambda: fb_home)
        sock = hook_relay.listen()
        try:
            assert sock is not None
            assert not stale.exists() and unrelated.exists()
        finally:
            hook_relay.close(sock)


@pytest.mark.parametrize("when", ["during_mkdir", "before_lstat", "before_chmod", "before_bind"])
def test_listen_recovers_if_dir_removed_during_setup(monkeypatch, when):
    with tempfile.TemporaryDirectory(prefix="gl-", dir="/tmp") as top:
        root = Path(top).resolve() / "gl-relay-0123456789abcdef"
        root.mkdir(mode=0o700)
        monkeypatch.setattr(hook_relay, "directory", lambda: root)
        real_mkdir, real_is_dir, real_chmod = Path.mkdir, Path.is_dir, os.chmod
        removed = False

        if when == "during_mkdir":
            def race_is_dir(self, *a, **kw):
                nonlocal removed
                if not removed and self == root:
                    removed = True
                    root.rmdir()
                return real_is_dir(self, *a, **kw)
            monkeypatch.setattr(Path, "is_dir", race_is_dir)
        elif when == "before_lstat":
            def race_mkdir(self, *a, **kw):
                nonlocal removed
                real_mkdir(self, *a, **kw)
                if not removed and self == root:
                    removed = True
                    root.rmdir()
            monkeypatch.setattr(Path, "mkdir", race_mkdir)
        else:
            def race_chmod(path, mode, *a, **kw):
                nonlocal removed
                if not removed and when == "before_chmod" and Path(path) == root:
                    removed = True
                    root.rmdir()
                real_chmod(path, mode, *a, **kw)
                if not removed and when == "before_bind" and Path(path) == root:
                    removed = True
                    root.rmdir()
            monkeypatch.setattr(os, "chmod", race_chmod)

        sock = hook_relay.listen()
        try:
            assert removed and sock is not None and Path(sock.getsockname()).exists()
        finally:
            hook_relay.close(sock)
