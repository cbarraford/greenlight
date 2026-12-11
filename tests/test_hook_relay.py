"""The real hook datagram path and the stream's pane-confirmed follow-up."""
import json
import socket
import threading
import time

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


def test_relay_waits_for_pane_confirmation_and_coalesces(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text(json.dumps({"microticks": {"local": True}}))
    session = "mc-1234abcd"
    event = {"event": "permission", "ws": str(tmp_path), "session": session, "seen": time.time(), "at": time.time()}
    pending = {session: event}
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
    pending[session] = event
    dash._relay_frame(frame, pending, seen)
    assert microtick.entries()[0]["n"] == 1
    # Approval returns the pane to work without another relay event. Its next
    # permission prompt must queue a second follow-up.
    frame["basement"]["panes"][session]["state"] = "working"
    dash._relay_frame(frame, pending, seen)
    pending[session] = event | {"seen": time.time()}
    frame["basement"]["panes"][session]["state"] = "waiting"
    dash._relay_frame(frame, pending, seen)
    assert microtick.entries()[0]["n"] == 2
    # Stop is only completion after the pane reader says done, not when the hook fires.
    pending[session] = event | {"event": "stop"}
    dash._relay_frame(frame, pending, seen)
    assert pending
    frame["basement"]["panes"][session]["state"] = "done"
    dash._relay_frame(frame, pending, seen)
    assert microtick.entries()[0]["n"] == 3
