"""Unit tests for scripts/uitest.py (cross-platform: RPC framing, session lifecycle, CLI, fixtures)."""
import base64
import contextlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import uitest  # noqa: E402


def _start_unix_echo_server(sock_path: Path, responder):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(4)

    def serve():
        try:
            while True:
                conn, _ = srv.accept()
                with conn:
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    if data:
                        req = json.loads(data.decode())
                        resp = responder(req)
                        conn.sendall((json.dumps(resp) + "\n").encode())
        except OSError:
            pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return srv


def test_rpc_roundtrip_and_wait_for(tmp_path):
    # Use /tmp short path for macOS AF_UNIX 104-byte sun_path limit
    with tempfile.TemporaryDirectory(prefix="gl-u-", dir="/tmp") as sdir:
        sock = Path(sdir) / "ctl.sock"
        calls = {"n": 0}
        def respond(req):
            calls["n"] += 1
            if req.get("cmd") == "eval":
                return {"ok": True, "result": calls["n"] >= 2}
            return {"ok": True, "echo": req}

        srv = _start_unix_echo_server(sock, respond)
        try:
            assert uitest.rpc(sock, {"cmd": "ping"})["echo"] == {"cmd": "ping"}
            sess = uitest.UITestSession(fixture="default", binary=tmp_path / "fake")
            sess.socket_path = sock
            assert sess.wait_for("dashboard", "window.ready", timeout=2.0, interval=0.01) is True
        finally:
            srv.close()


def test_wait_for_timeout_raises(tmp_path):
    sess = uitest.UITestSession(fixture="default", binary=tmp_path / "fake")
    with mock.patch.object(sess, "eval", return_value={"ok": True, "result": False}), pytest.raises(TimeoutError, match="timed out"):
        sess.wait_for("dashboard", "false", timeout=0.05, interval=0.01)


def test_session_start_and_stop_lifecycle(tmp_path):
    fake_bin = tmp_path / "Greenlight-fake"
    fake_bin.write_text("#!/bin/sh\nsleep 1\n")
    fake_bin.chmod(0o755)
    sess = uitest.UITestSession(fixture="empty", binary=fake_bin)
    fake_proc = mock.MagicMock()
    fake_proc.pid = 99999
    fake_proc.poll.return_value = None
    fake_proc.wait.side_effect = [subprocess.TimeoutExpired("gl", 5), 0]

    def fake_popen(*_a, **_kw):
        sess.socket_path.write_text("")
        return fake_proc

    with (
        mock.patch.object(uitest.subprocess, "Popen", side_effect=fake_popen),
        mock.patch.object(uitest, "rpc", return_value={"ok": True}),
        mock.patch.object(uitest.subprocess, "run", return_value=subprocess.CompletedProcess(["tmux"], 0, stdout="", stderr="")),
    ):
        assert sess.start() is sess
        assert (sess.root / "meta.json").is_file()
        sess.stop()
    fake_proc.kill.assert_called_once()
    assert not sess.root.exists()


def test_keep_defaults_relaunch_reuses_one_suite_and_stop_removes_it(tmp_path, monkeypatch):
    """keep_defaults: every launch gets the same GREENLIGHT_UITEST_SUITE, relaunch() keeps the home, stop() deletes the suite;
    without it, a suite inherited from the caller's shell is dropped."""
    monkeypatch.setenv("GREENLIGHT_UITEST_SUITE", "dev.greenlight.uitest.inherited")
    fake_bin = tmp_path / "Greenlight-fake"
    fake_bin.write_text("#!/bin/sh\nsleep 1\n")
    fake_bin.chmod(0o755)
    envs, runs = [], []

    def session(**kw):
        sess = uitest.UITestSession(fixture="projects", binary=fake_bin, **kw)

        def fake_popen(*_a, **k):
            envs.append(k["env"])
            sess.socket_path.write_text("")
            p = mock.MagicMock(pid=99999)
            p.poll.return_value = None
            return p
        return sess, fake_popen

    def no_group(_pgid, sig):  # the fake pid is no process group of ours: never signalled, and gone when probed
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(uitest.os, "killpg", no_group)
    sess, fake_popen = session(keep_defaults=True)
    with (
        mock.patch.object(uitest.subprocess, "Popen", side_effect=fake_popen),
        mock.patch.object(uitest, "rpc", return_value={"ok": True}),
        mock.patch.object(uitest.subprocess, "run", side_effect=lambda a, **_k: runs.append(a) or subprocess.CompletedProcess(a, 0, "", "")),
    ):
        sess.start()
        projects = json.loads((sess.home / "app-support" / "projects.json").read_text())
        assert [p["id"] for p in projects] == ["pauth", "pmetrics"], projects
        home = sess.home
        sess.relaunch()
        assert sess.home == home and (home / "app-support" / "projects.json").is_file(), "relaunch keeps the home"
        prefs = tmp_path / "user" / "Library" / "Preferences"
        prefs.mkdir(parents=True)
        (prefs / f"{sess.suite}.plist").write_text("{}")
        monkeypatch.setenv("HOME", str(tmp_path / "user"))
        sess.stop()
        assert not (prefs / f"{sess.suite}.plist").exists(), "stop() removes the empty plist `defaults delete` leaves"
    assert len(envs) == 2 and envs[0]["GREENLIGHT_UITEST_SUITE"] == envs[1]["GREENLIGHT_UITEST_SUITE"] == sess.suite
    assert sess.suite.startswith("dev.greenlight.uitest.s")
    assert ["defaults", "delete", sess.suite] in runs, runs
    assert not sess.root.exists()

    plain, fake_popen = session()
    with (
        mock.patch.object(uitest.subprocess, "Popen", side_effect=fake_popen),
        mock.patch.object(uitest, "rpc", return_value={"ok": True}),
        mock.patch.object(uitest.subprocess, "run", return_value=subprocess.CompletedProcess(["x"], 0, "", "")),
    ):
        plain.start()
        with pytest.raises(AssertionError):
            plain.relaunch()  # relaunch needs keep_defaults
        plain.stop()
    assert "GREENLIGHT_UITEST_SUITE" not in envs[-1], "an inherited suite must not reach a fresh session"


def test_relaunch_crash_kills_without_quit_rpc(tmp_path, monkeypatch):
    """relaunch(crash=True) sends SIGKILL directly (skipping quit RPC / applicationWillTerminate) and relaunches."""
    fake_bin = tmp_path / "Greenlight-fake"
    fake_bin.write_text("#!/bin/sh\nsleep 1\n")
    fake_bin.chmod(0o755)
    procs, rpc_calls = [], []

    def no_group(_pgid, sig):
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(uitest.os, "killpg", no_group)
    sess = uitest.UITestSession(fixture="projects", binary=fake_bin, keep_defaults=True)

    def fake_popen(*_a, **_k):
        sess.socket_path.write_text("")
        p = mock.MagicMock(pid=99998)
        p.poll.return_value = None
        procs.append(p)
        return p

    def fake_rpc(_sock, payload, **_k):
        rpc_calls.append(payload)
        return {"ok": True}

    with (
        mock.patch.object(uitest.subprocess, "Popen", side_effect=fake_popen),
        mock.patch.object(uitest, "rpc", side_effect=fake_rpc),
        mock.patch.object(uitest.subprocess, "run", return_value=subprocess.CompletedProcess(["x"], 0, "", "")),
    ):
        sess.start()
        rpc_calls.clear()
        sess.relaunch(crash=True)
        assert not any(c.get("name") == "quit" for c in rpc_calls), f"crash relaunch must not call quit RPC: {rpc_calls}"
        assert procs[0].kill.called, "crash relaunch must SIGKILL the app process"
        assert len(procs) == 2
        sess.stop()


def test_cli_subcommands(tmp_path, monkeypatch, capsys):
    sock = tmp_path / "ctl.sock"
    (tmp_path / "meta.json").write_text(json.dumps({"pid": 0, "tmux_socket": "gl-test", "root": str(tmp_path / "gl-uitest-x")}))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["uitest.py", *args])
        rc = uitest.main()
        return rc, capsys.readouterr().out

    with (
        mock.patch.object(uitest, "rpc", return_value={"ok": True, "result": True}) as m_rpc,
        mock.patch.object(uitest.subprocess, "run", return_value=subprocess.CompletedProcess(["tmux"], 0, stdout="", stderr="")),
    ):
        for cmd in (
            ("ping", "--socket", str(sock)),
            ("state", "--socket", str(sock)),
            ("action", "--socket", str(sock), "floor", "--to", "center"),
            ("eval", "--socket", str(sock), "--target", "dashboard", "1+1"),
            ("click", "--socket", str(sock), "#btn"),
            ("type", "--socket", str(sock), "#inp", "hello"),
            ("nclick", "--socket", str(sock), "#btn"),
            ("nclick", "--socket", str(sock), "--target", "terminal", "--right", ".ws"),
            ("nclick", "--socket", str(sock), "--count", "2", "#grip"),
            ("nclick", "--socket", str(sock), "--mod", "cmd", "--mod", "alt", ".cell"),
            ("nclick", "--socket", str(sock), "--mod", "cmd", "--count", "2", ".lrow"),
            ("key", "--socket", str(sock), "tab", "--shift"),
            ("ndrag", "--socket", str(sock), "--dy", "-40", "--hold", "#grip"),
            ("ndrag", "--socket", str(sock), "--dy", "30"),
            ("ndrag", "--socket", str(sock), "--dy", "20", "--mod", "shift", "#grip"),
            ("nclick", "--socket", str(sock), "--focus", "#btn2"),
            ("key", "--socket", str(sock), "a", "--ctrl", "--focus"),
            ("nhover", "--socket", str(sock), "#card"),
            ("nhover", "--socket", str(sock), "--dx", "5", "--dy", "-3", "--mod", "alt", "#card"),
            ("nhover", "--socket", str(sock), "--target", "terminal", "--leave"),
            ("nwheel", "--socket", str(sock), "--dy", "120", "#list"),
            ("nwheel", "--socket", str(sock), "--dx", "-40", "--mod", "shift", "#list"),
            ("focus", "--socket", str(sock), "--target", "terminal"),
            ("screenshot", "--socket", str(sock), "--out", str(tmp_path / "s.png")),
            ("wait", "--socket", str(sock), "true", "--timeout", "1"),
            ("stop", "--socket", str(sock)),
        ):
            rc, out = run(*cmd)
            assert rc == 0 and json.loads(out)["ok"] is True
        assert m_rpc.call_count >= 11
        sent = [c.args[1] for c in m_rpc.call_args_list]
        assert {"cmd": "nativeClick", "target": "dashboard", "selector": "#btn", "right": False} in sent
        assert {"cmd": "nativeClick", "target": "terminal", "selector": ".ws", "right": True} in sent
        assert {"cmd": "nativeClick", "target": "dashboard", "selector": "#grip", "right": False, "count": 2} in sent
        assert {"cmd": "nativeClick", "target": "dashboard", "selector": ".cell", "right": False, "mods": ["cmd", "alt"]} in sent
        assert {"cmd": "nativeClick", "target": "dashboard", "selector": ".lrow", "right": False, "mods": ["cmd"], "count": 2} in sent
        assert {"cmd": "nativeKey", "target": "dashboard", "key": "tab", "shift": True} in sent
        assert {"cmd": "nativeDrag", "target": "dashboard", "dy": -40.0, "hold": True, "selector": "#grip"} in sent
        assert {"cmd": "nativeDrag", "target": "dashboard", "dy": 30.0, "hold": False} in sent, "no selector carries on the held press"
        assert {"cmd": "nativeDrag", "target": "dashboard", "dy": 20.0, "hold": False, "selector": "#grip", "mods": ["shift"]} in sent
        assert {"cmd": "nativeClick", "target": "dashboard", "selector": "#btn2", "right": False, "focus": True} in sent
        assert {"cmd": "nativeKey", "target": "dashboard", "key": "a", "shift": False, "ctrl": True, "focus": True} in sent
        assert {"cmd": "nativeHover", "target": "dashboard", "selector": "#card"} in sent, "a plain hover: no offset, mods or focus"
        assert {"cmd": "nativeHover", "target": "dashboard", "selector": "#card", "dx": 5.0, "dy": -3.0, "mods": ["alt"]} in sent
        assert {"cmd": "nativeHover", "target": "terminal", "leave": True} in sent
        assert {"cmd": "nativeWheel", "target": "dashboard", "selector": "#list", "dx": 0.0, "dy": 120.0} in sent
        assert {"cmd": "nativeWheel", "target": "dashboard", "selector": "#list", "dx": -40.0, "dy": 0.0, "mods": ["shift"]} in sent
        assert {"cmd": "focus", "target": "terminal"} in sent
        for bad, why in ((("nhover", "--socket", str(sock)), "a selector, or --leave"),  # a hover needs somewhere to go
                         (("nhover", "--socket", str(sock), "--leave", "#card"), "leave goes off the page"),
                         (("nhover", "--socket", str(sock), "--leave", "--dx", "4"), "leave goes off the page"),
                         (("ndrag", "--socket", str(sock), "--dy", "5", "--mod", "shift"), "keeps its press's mods")):
            n = m_rpc.call_count
            with pytest.raises(SystemExit, match=why):  # refused, not dropped unseen
                run(*bad)
            assert m_rpc.call_count == n, f"{bad} sent a request"

    # wait timeout returns 1
    with mock.patch.object(uitest, "rpc", return_value={"ok": True, "result": False}):
        rc, out = run("wait", "--socket", str(sock), "false", "--timeout", "0.02")
        assert rc == 1 and json.loads(out)["error"] == "timeout"

    # BUG-INFRA-10: stop suppresses missing/timed-out tmux cleanly
    def _fail_tmux(exc):
        def _run(cmd, **_kw):
            if cmd and cmd[0] == "tmux":
                raise exc
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return _run

    with (
        mock.patch.object(uitest, "rpc", return_value={"ok": True}),
        mock.patch.object(uitest.subprocess, "run", side_effect=_fail_tmux(FileNotFoundError("tmux"))),
    ):
        rc, out = run("stop", "--socket", str(sock))
        assert rc == 0 and json.loads(out)["ok"] is True
    with (
        mock.patch.object(uitest, "rpc", return_value={"ok": True}),
        mock.patch.object(uitest.subprocess, "run", side_effect=_fail_tmux(subprocess.TimeoutExpired(["tmux"], 5))),
    ):
        rc, out = run("stop", "--socket", str(sock))
        assert rc == 0 and json.loads(out)["ok"] is True


def test_screenshot_finishes_entry_animations_first(tmp_path):
    """A background --uitest window freezes CSS entry animations at frame one: shots of a web window settle them first."""
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        uitest.shoot("s.sock", "dashboard", tmp_path / "a.png")
        uitest.shoot("s.sock", "settings", tmp_path / "b.png")
    sent = [c.args[1] for c in m_rpc.call_args_list]
    assert sent[0] == {"cmd": "eval", "target": "dashboard", "js": uitest.SETTLE_JS}
    assert sent[1]["cmd"] == "screenshot" and sent[1]["window"] == "dashboard"
    assert [c["cmd"] for c in sent[2:]] == ["screenshot"], "a SwiftUI window has no page to settle"
    with mock.patch.object(uitest, "rpc", side_effect=[OSError("gone"), {"ok": True}]):
        assert uitest.shoot("s.sock", "terminal", tmp_path / "c.png") == {"ok": True}, "a failed settle still shoots"


def test_session_native_click_and_key_record_their_steps():
    sess = uitest.UITestSession.__new__(uitest.UITestSession)
    sess.socket_path, sess.record_trace, sess.trace = "s.sock", True, []
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_click("dashboard", "#go")
        sess.key("dashboard", "escape")
        sess.native_click("terminal", ".ws", right=True)
        sess.key("dashboard", "return", cmd=True)  # ⌘↵: "meta", never "cmd" (the RPC's own command field)
    assert [c.args[1]["cmd"] for c in m_rpc.call_args_list] == ["nativeClick", "nativeKey", "nativeClick", "nativeKey"]
    assert m_rpc.call_args_list[0].args[1]["right"] is False and m_rpc.call_args_list[2].args[1]["right"] is True
    assert m_rpc.call_args_list[1].args[1]["meta"] is False and m_rpc.call_args_list[3].args[1]["meta"] is True
    assert [t["op"] for t in sess.trace] == ["nclick", "key", "nclick", "key"]
    assert "chars" not in m_rpc.call_args_list[1].args[1] and m_rpc.call_args_list[1].args[1]["equiv"] is False
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.key("terminal", "[", cmd=True, option=True, chars="\u201c", equiv=True)  # ⌥⌘[: what ⌥ types, routed as a key equivalent
    sent = m_rpc.call_args.args[1]
    assert (sent["key"], sent["meta"], sent["option"], sent["chars"], sent["equiv"]) == ("[", True, True, "\u201c", True)
    assert sess.trace[-1]["args"]["option"] is True
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_click("dashboard", ".cell", mods=("cmd", "alt"))  # #419: a ⌘⌥-click, held on the AppKit event
    assert m_rpc.call_args.args[1]["mods"] == ["cmd", "alt"] and sess.trace[-1]["args"]["mods"] == ["cmd", "alt"]
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_click("dashboard", ".lrow", mods=("cmd",), count=2)  # a double-click: clickCount 1, then 2
    assert m_rpc.call_args.args[1]["count"] == 2 and sess.trace[-1]["args"]["count"] == 2
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_click("dashboard", ".cell")
    assert "count" not in m_rpc.call_args.args[1] and "mods" not in m_rpc.call_args.args[1]  # a plain click's request is as before


def test_session_native_drag_holds_then_carries_on():
    sess = uitest.UITestSession.__new__(uitest.UITestSession)
    sess.socket_path, sess.record_trace, sess.trace = "s.sock", True, []
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_drag("dashboard", "#fs-grip", -40, hold=True)
        sess.native_drag("dashboard", None, 30)
    assert [c.args[1] for c in m_rpc.call_args_list] == [
        {"cmd": "nativeDrag", "target": "dashboard", "dy": -40, "hold": True, "selector": "#fs-grip"},
        {"cmd": "nativeDrag", "target": "dashboard", "dy": 30, "hold": False},
    ]
    assert [t["op"] for t in sess.trace] == ["ndrag", "ndrag"]
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_drag("dashboard", "#row", 30, mods=("shift",))  # a ⇧-drag: held from the press to the release
    assert m_rpc.call_args.args[1]["mods"] == ["shift"] and sess.trace[-1]["args"]["mods"] == ["shift"]
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_drag("dashboard", "#fs-brush", dx=-80, hold=True)
        sess.native_drag("dashboard", None, dx=40)
    assert [c.args[1] for c in m_rpc.call_args_list] == [
        {"cmd": "nativeDrag", "target": "dashboard", "dy": 0, "dx": -80, "hold": True, "selector": "#fs-brush"},
        {"cmd": "nativeDrag", "target": "dashboard", "dy": 0, "dx": 40, "hold": False},
    ]
    with mock.patch.object(uitest, "rpc") as m_rpc, pytest.raises(ValueError, match="keeps its press's mods"):
        sess.native_drag("dashboard", None, 30, mods=("shift",))  # a carry-on keeps its press's mods: none to drop unseen
    m_rpc.assert_not_called()


def test_session_hover_wheel_focus_and_ctrl_key():
    sess = uitest.UITestSession.__new__(uitest.UITestSession)
    sess.socket_path, sess.record_trace, sess.trace = "s.sock", True, []
    with mock.patch.object(uitest, "rpc", return_value={"ok": True}) as m_rpc:
        sess.native_hover("dashboard", "#card")
        sess.native_hover("dashboard", "#card", dx=4, dy=-2, mods=("cmd",))
        sess.native_hover("terminal", leave=True)
        sess.native_wheel("dashboard", "#list", dy=90)
        sess.native_wheel("dashboard", "#list", dx=-30, mods=("shift",))
        sess.focus("terminal")
        sess.key("dashboard", "c", ctrl=True, focus=True)
        sess.native_click("dashboard", "#go", focus=True)
        sess.key("dashboard", "escape")
    assert [c.args[1] for c in m_rpc.call_args_list[:6]] == [
        {"cmd": "nativeHover", "target": "dashboard", "selector": "#card"},
        {"cmd": "nativeHover", "target": "dashboard", "selector": "#card", "dx": 4, "dy": -2, "mods": ["cmd"]},
        {"cmd": "nativeHover", "target": "terminal", "leave": True},
        {"cmd": "nativeWheel", "target": "dashboard", "selector": "#list", "dx": 0, "dy": 90},
        {"cmd": "nativeWheel", "target": "dashboard", "selector": "#list", "dx": -30, "dy": 0, "mods": ["shift"]},
        {"cmd": "focus", "target": "terminal"},
    ]
    ctrl_key, click, plain = (c.args[1] for c in m_rpc.call_args_list[6:])
    assert (ctrl_key["cmd"], ctrl_key["ctrl"], ctrl_key["focus"]) == ("nativeKey", True, True)
    assert click["focus"] is True
    assert "ctrl" not in plain and "focus" not in plain, "a plain key's request is as before: background, no ⌃"
    assert [t["op"] for t in sess.trace] == ["nhover", "nhover", "nhover", "nwheel", "nwheel", "focus", "key", "nclick", "key"]
    assert sess.trace[1]["args"] == {"target": "dashboard", "selector": "#card", "dx": 4, "dy": -2, "mods": ["cmd"]}
    assert sess.trace[6]["args"]["ctrl"] is True and sess.trace[6]["args"]["focus"] is True and "cmd" not in sess.trace[6]["args"]
    with mock.patch.object(uitest, "rpc") as m_rpc, pytest.raises(ValueError, match="leave goes off the page"):
        sess.native_hover("dashboard", "#card", leave=True)
    m_rpc.assert_not_called()
    with mock.patch.object(uitest, "rpc") as m_rpc, pytest.raises(ValueError, match="a selector, or --leave"):
        sess.native_hover("dashboard")
    m_rpc.assert_not_called()


def test_make_fixture_resolves_symlinked_root_for_native_worktrees(tmp_path):
    """On macOS /var is a symlink to /private/var; fixture ids/paths must match git worktree realpaths."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    home, _, _ = uitest._make_fixture(link, "default")
    repos = json.loads((home / "repos.json").read_text())
    goals = json.loads((home / "goals.json").read_text())
    rows = json.loads((home / "last.json").read_text())["rows"]
    resolved_prefix = str(real.resolve())
    assert repos and all(r.startswith(resolved_prefix) for r in repos), repos
    assert goals and all(k.startswith(resolved_prefix) for k in goals), goals
    assert len(rows) == 2
    assert all(r["id"].startswith(resolved_prefix) and r["path"] == r["id"] for r in rows), rows
    porcelain = subprocess.run(["git", "-C", repos[0], "worktree", "list", "--porcelain"],
                               capture_output=True, text=True, check=True).stdout
    listed = {ln[9:] for ln in porcelain.splitlines() if ln.startswith("worktree ")}
    assert {r["id"] for r in rows} <= listed, (rows, listed)
    origin = subprocess.run(["git", "-C", repos[0], "remote", "get-url", "origin"],
                            capture_output=True, text=True, check=True).stdout.strip()
    assert origin == "https://github.com/acme/widgets.git", origin


def test_default_fixture_survives_native_rescan_with_visible_pucks(tmp_path):
    """After greenlight.py scan runs in --uitest, default fixture pucks must remain active (not shelved quiet)."""
    home, bindir, _ = uitest._make_fixture(tmp_path, "default")
    env = {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "GREENLIGHT_HOST": "local",
        "GREENLIGHT_HOME": str(home),
        "GREENLIGHT_CODE": str(ROOT),
        "GREENLIGHT_TMUX_SOCKET": f"gl-unit-none-{tmp_path.name}",
        "GREENLIGHT_ADE": "native",
        "GREENLIGHT_USAGE": "off",
    }
    scan = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), "scan"],
                          env=env, capture_output=True, text=True)
    assert scan.returncode == 0, (scan.stdout, scan.stderr)
    snap = subprocess.run([sys.executable, str(ROOT / "scripts" / "dash.py"), "snapshot"],
                          env=env, capture_output=True, text=True, check=True)
    pucks = json.loads(snap.stdout)["pucks"]
    by_name = {p["name"]: p for p in pucks}
    assert set(by_name) >= {"fix-auth", "add-metrics"}, by_name
    for name in ("fix-auth", "add-metrics"):
        assert by_name[name]["project"] == "acme/widgets", by_name[name]
        assert by_name[name]["state"] not in ("quiet", "done"), by_name[name]


def test_projects_fixture_never_asks_the_forge_who_you_are(tmp_path):
    """The --uitest suites (CI's L1 and palette steps run them straight, with no run_py_tests GREENLIGHT_ME) start the app on a
    fresh home: `import greenlight` must not wait on glab/gh's whoami. Its config's `me` covers it; with glab and gh asleep for
    minutes, the app's snapshot still answers and the trail under its own run has no glab/gh `cmd` event."""
    home, bindir, _ = uitest._make_fixture(tmp_path, "projects")
    sleeper = tmp_path / "sleep-forge"
    sleeper.write_text("#!/bin/sh\nsleep 600\n")
    sleeper.chmod(0o755)
    cfg = json.loads((home / "config.json").read_text())
    (home / "config.json").write_text(json.dumps(cfg | {"bins": {"glab": str(sleeper), "gh": str(sleeper)}}))
    for name in ("glab", "gh"):  # the fixture's own stubs too, in case anything reaches PATH
        (bindir / name).write_text("#!/bin/sh\nsleep 600\n")
    assert not (home / "me.json").exists()
    env = {k: v for k, v in os.environ.items() if k != "GREENLIGHT_ME"} | {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}", "HOME": str(tmp_path), "GREENLIGHT_HOST": "local",
        "GREENLIGHT_HOME": str(home), "GREENLIGHT_CODE": str(ROOT), "GREENLIGHT_TMUX_SOCKET": f"gl-unit-none-{tmp_path.name}",
        "GREENLIGHT_ADE": "native", "GREENLIGHT_USAGE": "off", "GREENLIGHT_RUN": "uitestforge"}
    snap = subprocess.run([sys.executable, str(ROOT / "scripts" / "dash.py"), "snapshot"], env=env, capture_output=True, text=True, timeout=60)
    assert snap.returncode == 0, (snap.stdout[-500:], snap.stderr[-2000:])
    assert json.loads(snap.stdout)["pucks"]
    trail = home / "diag" / "events.jsonl"
    events = [json.loads(ln) for ln in trail.read_text().splitlines()] if trail.exists() else []
    forge = [e for e in events if e.get("run") == "uitestforge" and e.get("kind") == "cmd" and e.get("tool") in ("glab", "gh")]
    assert not forge, forge


def test_adversarial_fixture_seeds_waiting_agent_and_keeps_xss_name_across_rescan(tmp_path):
    """Adversarial fixture must keep its XSS workspace name and waiting agent state after native rescan."""
    if not uitest.shutil.which("tmux"):
        pytest.skip("tmux not installed")
    sess = uitest.UITestSession(fixture="adversarial", binary=tmp_path / "fake")
    try:
        sess.home, bindir, _ = uitest._make_fixture(sess.root, "adversarial")
        sess._seed_fixture_agents()
        env = {
            "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
            "HOME": str(tmp_path),
            "GREENLIGHT_HOST": "local",
            "GREENLIGHT_HOME": str(sess.home),
            "GREENLIGHT_CODE": str(ROOT),
            "GREENLIGHT_TMUX_SOCKET": sess.tmux_socket,
            "GREENLIGHT_ADE": "native",
            "GREENLIGHT_USAGE": "off",
        }
        scan = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), "scan"],
                              env=env, capture_output=True, text=True)
        assert scan.returncode == 0, (scan.stdout, scan.stderr)
        snap = subprocess.run([sys.executable, str(ROOT / "scripts" / "dash.py"), "snapshot"],
                              env=env, capture_output=True, text=True, check=True)
        pucks = json.loads(snap.stdout)["pucks"]
        assert len(pucks) == 1, pucks
        assert 'onerror="window.__pwned=1"' in pucks[0]["name"], pucks[0]
        assert pucks[0]["state"] not in ("quiet", "done"), pucks[0]
        assert pucks[0]["agent"]["state"] == "waiting", pucks[0]
    finally:
        sess.stop()


def test_seed_fixture_agents_handles_missing_rows(tmp_path):
    sess = uitest.UITestSession(fixture="adversarial", binary=tmp_path / "fake")
    try:
        sess.home = sess.root / "home"
        sess.home.mkdir(parents=True, exist_ok=True)
        (sess.home / "last.json").write_text(json.dumps({"rows": []}))
        with mock.patch.object(uitest.subprocess, "run") as m_run:
            sess._seed_fixture_agents()
        m_run.assert_not_called()
    finally:
        sess.stop()


def test_seed_fixture_agents_mocked_adversarial_scale_and_start_cleanup(tmp_path):
    """Deterministic unit test: -f /dev/null passed to tmux, adversarial & scale seeded, and start() cleans up on failure."""
    for fx, expected_sessions in (("adversarial", ["uitest-wait"]), ("scale", ["uitest-wait", "uitest-work"])):
        sess = uitest.UITestSession(fixture=fx, binary=tmp_path / "fake")
        try:
            sess.home = sess.root / "home"
            sess.home.mkdir(parents=True, exist_ok=True)
            ws0, ws1 = sess.root / "ws0", sess.root / "ws1"
            ws0.mkdir()
            ws1.mkdir()
            rows = [{"path": str(ws0)}, {"path": str(ws1)}] if fx == "scale" else [{"path": str(ws0)}]
            (sess.home / "last.json").write_text(json.dumps({"rows": rows}))
            calls: list[list[str]] = []

            def fake_run(cmd, **_kw):
                calls.append(list(cmd))
                out = "  ❯ 1. Proceed\n" if "capture-pane" in cmd else ""
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

            with (
                mock.patch.object(uitest.shutil, "which", return_value="/usr/bin/tmux"),
                mock.patch.object(uitest.subprocess, "run", side_effect=fake_run),
            ):
                sess._seed_fixture_agents()

            new_sessions = [c for c in calls if "new-session" in c]
            assert len(new_sessions) == len(expected_sessions), (fx, new_sessions)
            for cmd, sname in zip(new_sessions, expected_sessions):
                assert cmd[:5] == ["tmux", "-f", "/dev/null", "-L", sess.tmux_socket], cmd
                assert "-s" in cmd and cmd[cmd.index("-s") + 1] == sname, cmd
            select_panes = [c for c in calls if "select-pane" in c]
            assert [c[c.index("-T") + 1] for c in select_panes] == (
                ["✳ Claude"] if fx == "adversarial" else ["✳ Claude", "⠋ Claude"]
            )
        finally:
            with mock.patch.object(uitest.subprocess, "run", return_value=subprocess.CompletedProcess(["tmux"], 0, "", "")):
                sess.stop()

    # UITestSession.start() must invoke stop() if _launch raises so seeded tmux / tempdirs never leak
    sess = uitest.UITestSession(fixture="scale", binary=tmp_path / "fake")
    with (
        mock.patch.object(uitest, "_make_fixture", return_value=(sess.root / "home", sess.root / "bin", sess.root / "web")),
        mock.patch.object(sess, "_seed_fixture_agents") as m_seed,
        mock.patch.object(sess, "_launch", side_effect=RuntimeError("launch boom")),
        mock.patch.object(sess, "stop") as m_stop,
        pytest.raises(RuntimeError, match="launch boom"),
    ):
        sess.start()
    m_seed.assert_called_once()
    m_stop.assert_called_once()
    uitest.shutil.rmtree(sess.root, ignore_errors=True)


def test_chaos_forge_stubs_self_increment_and_rate_limit(tmp_path):
    """Under native mode (without bin/orca), chaos glab/gh stubs self-increment chaos-counter and emit 429 failures."""
    _, bindir, _ = uitest._make_fixture(tmp_path, "chaos")
    assert not (bindir / "orca").exists() and not (tmp_path / "orca-ps.json").exists()
    glab, gh = str(bindir / "glab"), str(bindir / "gh")
    counter = tmp_path / "chaos-counter"
    r1 = subprocess.run([glab, "mr", "list"], capture_output=True, text=True)
    r2 = subprocess.run([gh, "pr", "list"], capture_output=True, text=True)
    r3 = subprocess.run([glab, "mr", "list"], capture_output=True, text=True)
    r4 = subprocess.run([gh, "pr", "list"], capture_output=True, text=True)
    assert counter.read_text().strip() == "4"
    assert r1.returncode == 0 and r1.stdout.strip() == "[]"
    assert r2.returncode == 0 and r2.stdout.strip() == "[]"
    assert r3.returncode == 1 and "429" in r3.stderr
    assert r4.returncode == 0 and r4.stdout.strip() == "[]"


def test_native_worktrees_hardening_and_corrupt_rtl_name(tmp_path):
    """_native_worktrees rejects '@' branch and repo traversal; corrupt fixture keeps RTL dir name."""
    ws = tmp_path / "worktrees" / "at-ws"
    ws.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    wts = [{"worktreeId": "w1", "path": str(ws), "repo": "widgets", "branch": "@", "comment": ""}]
    uitest._native_worktrees(tmp_path, home, wts, [])
    assert wts[0]["branch"] == "fixture-0"

    bad_ws = tmp_path / "worktrees" / "esc-ws"
    bad_ws.mkdir(parents=True)
    with pytest.raises(ValueError, match="escapes repos dir"):
        uitest._native_worktrees(tmp_path, home, [{"worktreeId": "w2", "path": str(bad_ws), "repo": "../escape", "branch": "ok"}], [])

    corrupt_root = tmp_path / "corrupt-root"
    c_home, _, _ = uitest._make_fixture(corrupt_root, "corrupt")
    rows = json.loads((c_home / "last.json").read_text())["rows"]
    assert Path(rows[0]["path"]).name == rows[0]["name"] and "\u202e" in rows[0]["name"]


def test_fixtures_registry_backward_compatible():
    """All legacy fixtures remain registered alongside the new `dual-host` and `rich-forge` fixtures."""
    for fx in ("default", "empty", "adversarial", "scale", "chaos", "corrupt", "projects", "dual-host", "rich-forge"):
        assert fx in uitest.FIXTURES


def test_dual_host_fixture_structure_isolation_and_scans(tmp_path):
    """`dual-host` seeds divergent local vs remote dirs, overlapping !42, grouped `@` question, and offline scans."""
    home, bindir, _ = uitest._make_fixture(tmp_path, "dual-host")
    meta = json.loads((tmp_path / "dual-host.json").read_text())
    remote_home = Path(meta["remote_home"])
    ssh_bin = Path(meta["ssh_bin"])
    assert remote_home == tmp_path.resolve() / "home-remote"
    assert remote_home.is_dir() and ssh_bin.is_file() and os.access(ssh_bin, os.X_OK)
    assert meta["local_prefix"] == "@local" and meta["remote_prefix"] == f"@{uitest.DUAL_HOST_REMOTE}"
    assert meta["overlapping_mr_ref"] == "!42"

    # Grouped `@` question seeded in both isolated homes
    for h in (home, remote_home):
        outbox = [json.loads(ln) for ln in (h / "outbox.jsonl").read_text().splitlines() if ln.strip()]
        assert any(e.get("key") == "@dual-host-sync" and "local-auth" in (e.get("ws") or []) for e in outbox), outbox
        assert "@dual-host-sync" in json.loads((h / "pinged.json").read_text())
        decs = [json.loads(ln) for ln in (h / "decisions.jsonl").read_text().splitlines() if ln.strip()]
        assert any(d.get("key") == "@dual-host-sync" for d in decs)

    base_env = {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "GREENLIGHT_HOST": "local",
        "GREENLIGHT_HOME": str(home),
        "GREENLIGHT_CODE": str(ROOT),
        "GREENLIGHT_TMUX_SOCKET": f"gl-unit-dual-{tmp_path.name}",
        "GREENLIGHT_ADE": "native",
        "GREENLIGHT_USAGE": "off",
    }
    # Local scan + snapshot
    l_scan = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), "scan"],
                            env=base_env, capture_output=True, text=True)
    assert l_scan.returncode == 0, (l_scan.stdout, l_scan.stderr)
    l_snap = json.loads(subprocess.run([sys.executable, str(ROOT / "scripts" / "dash.py"), "snapshot"],
                                       env=base_env, capture_output=True, text=True, check=True).stdout)
    l_by = {p["name"]: p for p in l_snap["pucks"]}
    assert set(l_by) == {"local-auth", "local-mac-ui"}, l_by
    assert l_by["local-auth"]["mr"]["ref"] == "!42" and l_by["local-auth"]["project"] == "acme/widgets"
    assert l_by["local-mac-ui"]["mr"]["ref"] == "!88" and l_by["local-mac-ui"]["mr"]["pipeline"] == "running"

    # Remote scan + snapshot routed strictly through the offline `ssh` shim (even with local GREENLIGHT_HOME prefix)
    remote_cmd = (
        f"GREENLIGHT_HOME={uitest.shlex.quote(str(home))} "
        f"GREENLIGHT_TMUX_SOCKET={uitest.shlex.quote(base_env['GREENLIGHT_TMUX_SOCKET'])} "
        f"{uitest.shlex.quote(sys.executable)} {uitest.shlex.quote(str(ROOT / 'scripts' / 'greenlight.py'))} scan >/dev/null && "
        f"{uitest.shlex.quote(sys.executable)} {uitest.shlex.quote(str(ROOT / 'scripts' / 'dash.py'))} snapshot"
    )
    r_proc = subprocess.run(
        [str(ssh_bin), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", uitest.DUAL_HOST_REMOTE, remote_cmd],
        env=base_env, capture_output=True, text=True,
    )
    assert r_proc.returncode == 0, (r_proc.stdout, r_proc.stderr)
    r_snap = json.loads(r_proc.stdout)
    r_by = {p["name"]: p for p in r_snap["pucks"]}
    assert set(r_by) == {"remote-payments", "remote-sync-worker", "remote-grouped-check"}, r_by
    # Overlapping MR !42 on a different repo + pipeline state than local !42
    assert r_by["remote-payments"]["mr"]["ref"] == "!42"
    assert r_by["remote-payments"]["project"] == "acme/payments"
    assert r_by["remote-payments"]["mr"]["pipeline"] == "failed"
    assert r_by["remote-sync-worker"]["mr"]["ref"] == "!91"
    assert r_by["remote-grouped-check"]["mr"]["ref"] == "!92"


def test_dual_host_ssh_shim_toggles_and_host_allowlist(tmp_path):
    """Offline `ssh` shim supports normal routing, exit-255, flaky, hang+SIGTERM, drop_after_first, and refuses external hosts."""
    home, bindir, _ = uitest._make_fixture(tmp_path, "dual-host")
    ssh_bin = str(bindir / "ssh")
    toggle = tmp_path / uitest.SSH_TOGGLE_NAME
    remote_home = str((tmp_path / "home-remote").resolve())

    # Normal routing to remote vs @local
    ok_r = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "printf '%s' \"$GREENLIGHT_HOME\""], capture_output=True, text=True)
    assert ok_r.returncode == 0 and ok_r.stdout == remote_home
    ok_l = subprocess.run([ssh_bin, "@local", "printf '%s' \"$GREENLIGHT_HOME\""], capture_output=True, text=True)
    assert ok_l.returncode == 0 and ok_l.stdout == str(home)

    # Wrapped remoteShWrap (base64, read straight from Config.swift so drift fails here) unwraps and rewrites local GREENLIGHT_HOME;
    # the child `sh -c` reads its own assigned env so bypassing unwrap/rewrite would print `home` instead of `remote_home`.
    cfg_src = (ROOT / "app/Sources/Config.swift").read_text()
    m_boot = re.search(r'private let remoteShBootstrap = #"(.*?)"#', cfg_src)
    assert m_boot, "remoteShBootstrap missing from Config.swift"
    inner_cmd = f"GREENLIGHT_HOME={uitest.shlex.quote(str(home))} /bin/sh -c 'printf %s \"$GREENLIGHT_HOME\"'"
    b64_payload = base64.b64encode(inner_cmd.encode()).decode()
    wrapped_b64 = m_boot.group(1) + b64_payload + "'"
    ok_b64 = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, wrapped_b64], capture_output=True, text=True)
    assert ok_b64.returncode == 0 and ok_b64.stdout == remote_home, (ok_b64.stdout, ok_b64.stderr)
    # Invalid base64 and non-bootstrap 6-word commands must not crash or mis-decode
    bad_b64 = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, m_boot.group(1) + "!!!'"], capture_output=True, text=True)
    assert bad_b64.returncode != 0 and "Traceback" not in bad_b64.stderr
    other_6 = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "exec /bin/sh -c 'echo base64' gl 'ZXhpdCA3'"], capture_output=True, text=True)
    assert other_6.returncode == 0 and other_6.stdout.strip() == "base64", (other_6.returncode, other_6.stdout, other_6.stderr)
    bad_wrap = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "exec /bin/sh -c 'oops"], capture_output=True, text=True)
    assert bad_wrap.returncode != 0 and "Traceback" not in bad_wrap.stderr

    # Every place a pane's command names the app's tmux server gets the remote's own; a path or text that only looks like it doesn't
    sock = "gl-uitest-0a"
    said = f"tmux -L '{sock}' GREENLIGHT_TMUX_SOCKET='{sock}' --socket '{sock}' /T/{sock}-ab/home {sock}"
    for host, want in ((uitest.DUAL_HOST_REMOTE, f"{sock}-remote"), ("@local", sock)):
        r = subprocess.run([ssh_bin, host, f"printf %s {shlex.quote(said)}"], env={**os.environ, "GREENLIGHT_TMUX_SOCKET": sock},
                           capture_output=True, text=True)
        assert r.stdout == f"tmux -L '{want}' GREENLIGHT_TMUX_SOCKET='{want}' --socket '{want}' /T/{sock}-ab/home {sock}"
        wrapped = m_boot.group(1) + base64.b64encode(f"printf %s {shlex.quote(said)}".encode()).decode() + "'"  # as the app sends it
        w = subprocess.run([ssh_bin, host, wrapped], env={**os.environ, "GREENLIGHT_TMUX_SOCKET": sock}, capture_output=True, text=True)
        assert w.stdout == r.stdout

    # Non-fixture host is refused offline (never touches real SSH or network)
    denied = subprocess.run([ssh_bin, "prod.example.invalid", "echo hi"], capture_output=True, text=True)
    assert denied.returncode == 255 and "refuses non-fixture host" in denied.stderr

    # Inject simulated SSH exit-255 error on demand, then recover
    toggle.write_text("exit255\n")
    err = subprocess.run([ssh_bin, "-o", "BatchMode=yes", "--", uitest.DUAL_HOST_REMOTE, "echo hi"], capture_output=True, text=True)
    assert err.returncode == 255 and "simulated 255" in err.stderr
    toggle.write_text("ok\n")
    rec = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "echo recovered"], capture_output=True, text=True)
    assert rec.returncode == 0 and rec.stdout.strip() == "recovered"

    # Flaky toggle: every 2nd call exits 255
    toggle.write_text("flaky:2\n")
    f1 = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "echo one"], capture_output=True, text=True)
    f2 = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "echo two"], capture_output=True, text=True)
    f3 = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "echo three"], capture_output=True, text=True)
    assert f1.returncode == 0 and f2.returncode == 255 and f3.returncode == 0

    # Hung stream toggle terminates cleanly on SIGTERM
    toggle.write_text("hang:10\n")
    hung = subprocess.Popen([ssh_bin, uitest.DUAL_HOST_REMOTE, "echo never"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    hung.terminate()
    out, _ = hung.communicate(timeout=5)
    assert hung.returncode != 0 and out == ""

    # drop_after_first emits first line then simulates SSH disconnect (255)
    toggle.write_text("drop_after_first\n")
    drop = subprocess.run([ssh_bin, uitest.DUAL_HOST_REMOTE, "printf 'line1\\nline2\\n'"], capture_output=True, text=True)
    assert drop.returncode == 255 and drop.stdout == "line1\n" and "simulated drop" in drop.stderr


@pytest.mark.parametrize("server", [False, True])
def test_dual_host_session_env_toggles_and_cleanup(tmp_path, monkeypatch, server):
    """UITestSession exposes dual-host env vars, set_ssh_mode(), and tears down both local and remote tmux sockets.
    server=True: greenlight's host is the fixture's remote (through its shim) and the app is told so; never otherwise."""
    fake_bin = tmp_path / "Greenlight-fake"
    fake_bin.write_text("#!/bin/sh\nsleep 1\n")
    fake_bin.chmod(0o755)
    with pytest.raises(ValueError):
        uitest.UITestSession(fixture="default", binary=fake_bin, server=True)
    sess = uitest.UITestSession(fixture="dual-host", binary=fake_bin, server=server)
    captured_env: list[dict[str, str]] = []
    runs: list[list[str]] = []

    def fake_popen(*_a, **kw):
        captured_env.append(dict(kw["env"]))
        sess.socket_path.write_text("")
        p = mock.MagicMock(pid=99999)
        p.poll.return_value = None
        return p

    def no_group(_pgid, sig):
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(uitest.os, "killpg", no_group)
    with (
        mock.patch.object(uitest.subprocess, "Popen", side_effect=fake_popen),
        mock.patch.object(uitest, "rpc", return_value={"ok": True}),
        mock.patch.object(uitest.shutil, "which", return_value=None),
        mock.patch.object(uitest.subprocess, "run", side_effect=lambda a, **_k: runs.append(list(a)) or subprocess.CompletedProcess(a, 0, "", "")),
    ):
        sess.start()
        assert sess.remote_home == sess.root / "home-remote"
        assert sess.remote_tmux_socket == f"{sess.tmux_socket}-remote"
        assert captured_env[0]["GREENLIGHT_HOME_REMOTE"] == str(sess.remote_home)
        assert captured_env[0]["GREENLIGHT_REMOTE_HOST"] == uitest.DUAL_HOST_REMOTE
        assert captured_env[0]["GREENLIGHT_SSH_BIN"] == str(sess.root / "bin" / "ssh")
        assert captured_env[0]["GREENLIGHT_HOST"] == (uitest.DUAL_HOST_REMOTE if server else "local")
        assert captured_env[0].get("GREENLIGHT_UITEST_SERVER") == ("1" if server else None)
        sess.set_ssh_mode("exit255")
        assert (sess.root / uitest.SSH_TOGGLE_NAME).read_text().strip() == "exit255"
        meta = json.loads((sess.root / "meta.json").read_text())
        assert meta["remote_tmux_socket"] == sess.remote_tmux_socket
        sess.stop()
    assert ["tmux", "-L", sess.tmux_socket, "kill-server"] in runs
    assert ["tmux", "-L", sess.remote_tmux_socket, "kill-server"] in runs
    assert not sess.root.exists()


def test_rich_forge_fixture_scan_covers_all_mr_states_and_lifestages(tmp_path):
    """`rich-forge` offline glab/gh stubs survive full greenlight.py scan + dash.py snapshot covering all lifestages."""
    home, bindir, _ = uitest._make_fixture(tmp_path, "rich-forge")
    meta = json.loads((tmp_path / "rich-forge.json").read_text())
    assert set(meta["lifestages"]) == {"needs_you", "waiting", "working", "ready", "merged", "parked", "held", "auto_parked"}

    env = {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "GREENLIGHT_HOST": "local",
        "GREENLIGHT_HOME": str(home),
        "GREENLIGHT_CODE": str(ROOT),
        "GREENLIGHT_TMUX_SOCKET": f"gl-unit-rf-{tmp_path.name}",
        "GREENLIGHT_ADE": "native",
        "GREENLIGHT_USAGE": "off",
    }
    scan = subprocess.run([sys.executable, str(ROOT / "scripts" / "greenlight.py"), "scan"],
                          env=env, capture_output=True, text=True)
    assert scan.returncode == 0, (scan.stdout, scan.stderr)
    snap = json.loads(subprocess.run([sys.executable, str(ROOT / "scripts" / "dash.py"), "snapshot"],
                                     env=env, capture_output=True, text=True, check=True).stdout)
    by = {p["name"]: p for p in snap["pucks"]}
    assert len(by) == 9, sorted(by)

    # Draft + pipeline running (waiting)
    assert by["rf-draft-ci"]["mr"]["draft"] is True and by["rf-draft-ci"]["mr"]["pipeline"] == "running"
    assert by["rf-draft-ci"]["life"]["pile"] == "waiting"
    # Pipeline failed + failed jobs
    assert by["rf-ci-failed"]["mr"]["pipeline"] == "failed" and by["rf-ci-failed"]["step"] == "ci_green"
    # Unresolved review threads (2)
    assert by["rf-threads-needs"]["mr"]["threads"] == 2 and by["rf-threads-needs"]["step"] == "threads"
    # Approved + ready-to-merge
    assert by["rf-ready-approved"]["mr"]["approvals"] == 1 and by["rf-ready-approved"]["mr"]["mergeable"] is True
    assert by["rf-ready-approved"]["step"] == "merge"
    # Held + approved (GitHub PR)
    assert by["rf-held-approved"]["mr"]["forge"] == "github" and by["rf-held-approved"]["mr"]["approvals"] == 1
    assert by["rf-held-approved"]["step"] == "merge" and "hold" in by["rf-held-approved"]["action"].lower()
    # Conflicts (GitHub PR)
    assert by["rf-conflicts"]["mr"]["conflicts"] is True and by["rf-conflicts"]["step"] == "no_conflicts"
    # Merged with stale local worktree
    assert by["rf-merged-stale"]["mr"]["state"] == "merged" and by["rf-merged-stale"]["life"]["pile"] == "done"
    assert Path(by["rf-merged-stale"]["path"]).is_dir()
    # Parked draft
    assert by["rf-parked-draft"]["hidden"] is True and by["rf-parked-draft"]["life"]["pile"] == "parked"
    # Stacked on the parked #304 and waiting for it: parked by itself (no "(parked)" in its goal), back once #304 merges
    sw = by["rf-stacked-waits"]
    assert sw["owner"] == "dependency" and sw["hidden"] is True and sw["auto_parked"] is True, sw["owner"]
    assert "auto_parked" not in by["rf-parked-draft"]


def test_rich_forge_harness_stubs_approvals_quota_and_insights(tmp_path):
    """`rich-forge` claude/codex stubs support approval prompts + retry, quota fallback, and Insights/suggestion JSON."""
    _, bindir, _ = uitest._make_fixture(tmp_path, "rich-forge")
    claude, codex = str(bindir / "claude"), str(bindir / "codex")
    toggle = tmp_path / uitest.HARNESS_TOGGLE_NAME

    # 1. Approval prompt -> permission_denials, then approved retry clears denials
    ap_run = subprocess.run([claude, "--output-format", "stream-json"], input="uitest-approval check", capture_output=True, text=True)
    assert ap_run.returncode == 0, ap_run.stderr
    ap_evs = [json.loads(ln) for ln in ap_run.stdout.splitlines() if ln.strip()]
    res_ev = next(e for e in ap_evs if e["type"] == "result")
    assert len(res_ev["permission_denials"]) == 2
    assert res_ev["permission_denials"][0]["tool_name"] == "Bash"

    retry = subprocess.run(
        [claude, "--output-format", "stream-json", "--allowedTools", "Bash(git status --short)"],
        input="uitest-approval check", capture_output=True, text=True,
    )
    assert retry.returncode == 0
    retry_res = next(json.loads(ln) for ln in retry.stdout.splitlines() if json.loads(ln)["type"] == "result")
    assert retry_res["permission_denials"] == [] and "Approved command ran cleanly" in retry_res["result"]

    # 2. Quota / rate-limit fallback (claude fails with 429 limit; codex answers fallback; codex_quota fails codex)
    import harness  # noqa: E402
    toggle.write_text("quota\n")
    q_run = subprocess.run([claude, "--output-format", "stream-json"], input="hello", capture_output=True, text=True)
    assert q_run.returncode == 1
    assert harness.fallback_reason(q_run.stdout + "\n" + q_run.stderr) == "rate_limit"

    fb_run = subprocess.run(
        [codex, "exec"], input="(Primary provider reached its usage cap; you are answering as the configured fallback.)",
        capture_output=True, text=True,
    )
    assert fb_run.returncode == 0
    fb_evs = [json.loads(ln) for ln in fb_run.stdout.splitlines() if ln.strip()]
    assert any("fallback reply" in (e.get("item") or {}).get("text", "") for e in fb_evs)

    toggle.write_text("codex_quota\n")
    cq_run = subprocess.run([codex, "exec"], input="hello", capture_output=True, text=True)
    assert cq_run.returncode == 1 and harness.fallback_reason(cq_run.stderr) == "rate_limit"

    # 3. Insights layout JSON, ask_user JSON array, and 2-line suggestion
    toggle.write_text("ok\n")
    ins = subprocess.run([claude], input="Return ONLY JSON for workspace", capture_output=True, text=True)
    assert ins.returncode == 0
    layout = json.loads(ins.stdout)
    assert layout["puck"]["widget"] == "bar" and len(layout["tiles"]) == 3 and layout["wide"]["widget"] == "list"

    ask = subprocess.run([claude], input="Return a JSON array of strings", capture_output=True, text=True)
    assert ask.returncode == 0 and isinstance(json.loads(ask.stdout), list) and len(json.loads(ask.stdout)) == 3

    sug = subprocess.run([claude], input="Suggest next step", capture_output=True, text=True)
    assert sug.returncode == 0 and len(sug.stdout.strip().splitlines()) == 2


def test_rich_forge_session_toggle_and_agent_seeding(tmp_path, monkeypatch):
    """UITestSession seeds waiting/working panes on `rf-threads-needs`/`rf-ci-failed` and exposes `set_harness_mode()`."""
    fake_bin = tmp_path / "Greenlight-fake"
    fake_bin.write_text("#!/bin/sh\nsleep 1\n")
    fake_bin.chmod(0o755)
    sess = uitest.UITestSession(fixture="rich-forge", binary=fake_bin)
    captured_env: list[dict[str, str]] = []
    tmux_calls: list[list[str]] = []

    def fake_popen(*_a, **kw):
        captured_env.append(dict(kw["env"]))
        sess.socket_path.write_text("")
        p = mock.MagicMock(pid=99999)
        p.poll.return_value = None
        return p

    def no_group(_pgid, sig):
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(uitest.os, "killpg", no_group)

    def dispatch_run(cmd, **_kw):
        if cmd and cmd[0] == "tmux":
            tmux_calls.append(list(cmd))
            out = "  ❯ 1. Proceed\n" if "capture-pane" in cmd else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        mock.patch.object(uitest.subprocess, "Popen", side_effect=fake_popen),
        mock.patch.object(uitest, "rpc", return_value={"ok": True}),
        mock.patch.object(uitest.shutil, "which", return_value="/usr/bin/tmux"),
        mock.patch.object(uitest.subprocess, "run", side_effect=dispatch_run),
    ):
        sess.start()
        assert captured_env[0]["GREENLIGHT_UITEST_HARNESS_TOGGLE"] == str(sess.root / uitest.HARNESS_TOGGLE_NAME)
        sess.set_harness_mode("approval")
        assert (sess.root / uitest.HARNESS_TOGGLE_NAME).read_text().strip() == "approval"
        new_sess = [c for c in tmux_calls if "new-session" in c]
        assert len(new_sess) == 2
        assert any("rf-threads-needs" in c[c.index("-c") + 1] for c in new_sess)
        assert any("rf-ci-failed" in c[c.index("-c") + 1] for c in new_sess)
        sess.stop()
    assert not sess.root.exists()


def test_every_ssh_launch_takes_ssh_bin():
    """A uitest server session's ssh (panes, tunnels, mux, bridge, commands) goes through `sshBin`, its fixture's shim: a
    hard-coded /usr/bin/ssh once let the Basement's first pane reach the real ssh on the test Mac."""
    src = Path(__file__).resolve().parents[1] / "app" / "Sources"
    hits = [f"{p.name}:{n}" for p in sorted(src.glob("*.swift"))
            for n, line in enumerate(p.read_text().splitlines(), 1) if '"/usr/bin/ssh"' in line]
    # sshBinary itself (Config.swift), and localBackendPack's argv (HostRouting.swift, never under --uitest)
    assert len(hits) == 2 and sum(h.startswith("Config.swift:") for h in hits) == 1 and sum(h.startswith("HostRouting.swift:") for h in hits) == 1, hits


# A hung --uitest app: deaf to SIGTERM, answers ping, never answers quit (a timed-out gate usually means one). Like the
# real app's dash.py stream, it starts a child in a session of its own that keeps writing into the session's home
# (its argv doesn't name the tempdir): a tempdir removed under it came back. The child's pid goes to $FAKE_KIDS.
FAKE_APP = r'''
import json, os, signal, socket, subprocess, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.alarm(300)  # a test run killed outright can't stop it: end by itself, not days later
sock = sys.argv[sys.argv.index("--uitest-socket") + 1]
writer = "import os, time\nfor _ in range(1200):\n    os.makedirs(os.environ['GREENLIGHT_HOME'], exist_ok=True)\n    time.sleep(0.05)"
kid = subprocess.Popen([sys.executable, "-c", writer], start_new_session=True)
with open(os.environ["FAKE_KIDS"], "a") as f:
    f.write(f"{kid.pid}\n")
srv = socket.socket(socket.AF_UNIX)
srv.bind(sock)
srv.listen(8)
held = []
while True:
    c, _ = srv.accept()
    if json.loads(c.makefile().readline() or "{}").get("cmd") == "ping":
        c.sendall(b'{"ok": true}\n')
    held.append(c)
'''

# A driver holding two sessions (each with a seeded tmux pane) when it's killed mid-run
DRIVER = r'''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import uitest
with uitest.UITestSession(fixture="adversarial", binary=sys.argv[2]) as a, uitest.UITestSession(fixture="adversarial", binary=sys.argv[2]) as b:
    print(json.dumps([{"sock": s.tmux_socket, "root": str(s.root), "pid": s.proc.pid} for s in (a, b)]), flush=True)
    time.sleep(600)
'''


@pytest.mark.parametrize("how", ["gate", "driver"])
def test_killed_driver_leaves_no_tmux_server_app_or_tempdir(tmp_path, how):
    """A timed-out tryout gate stops its driver with run_py_tests._stop_group (SIGTERM to its tree, SIGKILL after 5 s),
    and make may forward a second SIGTERM. The session's tmux server daemonizes, out of every group and tree kill, so
    only the driver's own teardown reaches it: once a default SIGTERM skipped it and mini piled up 3-day-old servers.
    "driver": only the driver gets SIGTERM, then SIGKILL after 5 s, so nothing but its handler stops the hung apps."""
    if not uitest.shutil.which("tmux"):
        pytest.skip("tmux not installed")
    from run_py_tests import _stop_group

    app = tmp_path / "Greenlight-fake"
    app.write_text(f"#!{sys.executable}\n{FAKE_APP}")
    app.chmod(0o755)
    kids_file = tmp_path / "kids"
    kids_file.touch()
    p = subprocess.Popen([sys.executable, "-c", DRIVER, str(ROOT / "scripts"), str(app)],
                         stdout=subprocess.PIPE, text=True, start_new_session=True, env={**os.environ, "FAKE_KIDS": str(kids_file)})
    up = lambda s: subprocess.run(["tmux", "-L", s["sock"], "has-session"], capture_output=True).returncode == 0  # noqa: E731
    live: list[dict] = []
    try:
        with p.stdout:
            live = json.loads(p.stdout.readline() or "[]")
        started = len(live) == 2 and all(map(up, live))
        assert started, f"driver didn't start two sessions: {[s['sock'] for s in live]}"
        os.kill(p.pid, uitest.signal.SIGTERM)
        if how == "driver":
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(5)
            p.kill()
            p.wait()
    finally:
        _stop_group(p)  # "gate": the second SIGTERM and the tree's SIGKILL; "driver": only a failing run's cleanup
        uitest.time.sleep(0.3)  # a surviving writer would have put a removed tempdir back by now
        kids = [int(x) for x in kids_file.read_text().split()]
        kids = [k for k in kids if subprocess.run(["kill", "-0", str(k)], capture_output=True).returncode == 0]
        for k in kids:
            os.kill(k, uitest.signal.SIGKILL)
        left = [s["sock"] for s in live if up(s)]
        apps = [s["pid"] for s in live if subprocess.run(["kill", "-0", str(s["pid"])], capture_output=True).returncode == 0]
        dirs = [Path(s["root"]).name for s in live if Path(s["root"]).exists()]
        for s in live:  # never leak from a failing run
            subprocess.run(["tmux", "-L", s["sock"], "kill-server"], capture_output=True)
            shutil.rmtree(s["root"], ignore_errors=True)
        for pid in apps:
            os.kill(pid, uitest.signal.SIGKILL)
    assert not left, f"tmux servers outlived their killed driver: {left}"
    assert not apps, f"apps outlived their killed driver: {len(apps)}"
    assert not dirs, f"tempdirs left: {dirs}"
    assert not kids, f"the apps' detached children outlived their killed driver: {len(kids)}"


def test_screenshot_kill_after_start_exits_stops_its_app(tmp_path, monkeypatch):
    """tryout's screenshots: a kill after a real `uitest.py start` exited (the app and its tmux server outlive it) but
    before the collector read its stdout left them running for days on mini. `start` writes the session to the file
    tryout named, and the collector's teardown stops it from there."""
    import run_py_tests
    import tryout

    app = tmp_path / "Greenlight-fake"
    app.write_text(f"#!{sys.executable}\n{FAKE_APP}")
    app.chmod(0o755)
    kids_file = tmp_path / "kids"
    kids_file.touch()
    monkeypatch.setenv("FAKE_KIDS", str(kids_file))
    seen: list[dict] = []
    real = run_py_tests.run_in_group

    def start_then_killed(cmd, **kw):
        res = real(cmd, **kw)
        seen.append(json.loads(res[1]))
        raise SystemExit(143)  # the SIGTERM's unwind, landing before `sock` is assigned

    monkeypatch.setattr(run_py_tests, "run_in_group", start_then_killed)
    monkeypatch.setattr(tryout.sys, "platform", "darwin")
    try:
        with pytest.raises(SystemExit):
            tryout._capture_uitest_shots(ROOT, tmp_path / "out", {"UITEST_BINARY": str(app)})
        uitest.time.sleep(0.3)  # a surviving writer would have put a removed tempdir back by now
    finally:
        kids = [int(x) for x in kids_file.read_text().split()]
        kids = [k for k in kids if subprocess.run(["kill", "-0", str(k)], capture_output=True).returncode == 0]
        apps = [s["pid"] for s in seen if subprocess.run(["kill", "-0", str(s["pid"])], capture_output=True).returncode == 0]
        dirs = [Path(s["root"]).name for s in seen if Path(s["root"]).exists()]
        for pid in kids + apps:  # never leak from a failing run
            os.kill(pid, uitest.signal.SIGKILL)
        for s in seen:
            shutil.rmtree(s["root"], ignore_errors=True)
    assert seen, "start never ran"
    assert not apps, "the app outlived the killed screenshot run"
    assert not kids, f"the app's detached children outlived the killed screenshot run: {len(kids)}"
    assert not dirs, f"tempdirs left: {dirs}"
    assert not (tmp_path / "out" / "screenshots" / ".uitest-start.json").exists()


def test_on_kill_cuts_every_live_session_once(monkeypatch):
    cut = []
    s = mock.MagicMock()
    s._cut = lambda: cut.append(1)
    monkeypatch.setattr(uitest, "_LIVE", {s})
    monkeypatch.setattr(uitest, "_KILLED", False)
    monkeypatch.setattr(uitest, "_kill_servers", lambda names: None)
    with pytest.raises(SystemExit) as e:
        uitest._on_kill(uitest.signal.SIGTERM, None)
    assert e.value.code == 128 + uitest.signal.SIGTERM and cut == [1]
    assert uitest._on_kill(uitest.signal.SIGTERM, None) is None and cut == [1]  # a second signal doesn't cut the unwinding


def test_kill_while_the_main_thread_holds_the_live_lock_still_unwinds():
    """The handler runs on the main thread, so it may interrupt start() or stop() inside `_LIVE_LOCK`: a lock that isn't
    reentrant hung the driver there until its SIGKILL, with every session still up."""
    code = (f"import os, signal, sys; from unittest import mock; sys.path.insert(0, {str(ROOT / 'scripts')!r}); import uitest\n"
            "uitest._kill_servers = lambda names: None\n"
            "uitest._LIVE.add(mock.MagicMock(_cut=lambda: print('cut', flush=True)))\n"
            "uitest._catch_kills()\n"
            "with uitest._LIVE_LOCK:\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    for _ in range(1000): pass\n"
            "sys.exit(3)\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert (r.returncode, r.stdout) == (128 + uitest.signal.SIGTERM, "cut\n"), r.stderr


def test_first_kill_at_the_end_of_stop_still_cuts_the_session(monkeypatch):
    """A first signal as stop() removes the tempdir finds the session still live: it's cut and unwinds (SystemExit),
    never the default death `_on_kill` gives a process with no live session."""
    sess = uitest.UITestSession(fixture="default", binary=Path("/nonexistent"))
    died = []
    monkeypatch.setattr(uitest, "_LIVE", {sess})
    monkeypatch.setattr(uitest, "_KILLED", False)
    monkeypatch.setattr(uitest, "_kill_servers", lambda names: None)
    monkeypatch.setattr(uitest.os, "kill", lambda *a: died.append(a))
    monkeypatch.setattr(uitest.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sess, "_quit", lambda: None)
    real_rmtree = uitest.shutil.rmtree
    monkeypatch.setattr(uitest.shutil, "rmtree", lambda *a, **k: (uitest._on_kill(uitest.signal.SIGTERM, None), real_rmtree(*a, **k)))
    with pytest.raises(SystemExit):
        sess.stop()
    assert not died and not sess.root.exists()  # cut (tempdir gone), never the default death


def test_start_after_kill_starts_nothing(monkeypatch):
    sess = uitest.UITestSession(fixture="default", binary=Path("/nonexistent"))
    monkeypatch.setattr(uitest, "_KILLED", True)
    monkeypatch.setattr(uitest, "_LIVE", set())
    with pytest.raises(RuntimeError, match="killed"):
        sess.start()
    assert not uitest._LIVE and not sess.root.exists()


def test_kill_mid_stop_still_removes_the_session(monkeypatch):
    """A signal while stop() waits on a hung app's quit cuts the session, then stop()'s own cleanup still runs."""
    sess = uitest.UITestSession(fixture="default", binary=Path("/nonexistent"))
    monkeypatch.setattr(uitest, "_LIVE", {sess})
    monkeypatch.setattr(uitest, "_KILLED", False)
    monkeypatch.setattr(uitest, "_kill_servers", lambda names: None)
    monkeypatch.setattr(sess, "_quit", lambda: uitest._on_kill(uitest.signal.SIGTERM, None))
    with pytest.raises(SystemExit):
        sess.stop()
    assert not sess.root.exists() and sess not in uitest._LIVE


def test_on_kill_with_no_live_session_dies_as_the_signal_would():
    """The handler outlives its sessions: once they're all stopped, SIGTERM kills the process as it did before."""
    code = (f"import os, signal, sys, time; sys.path.insert(0, {str(ROOT / 'scripts')!r}); import uitest; "
            "uitest._catch_kills(); os.kill(os.getpid(), signal.SIGTERM); time.sleep(5); sys.exit(3)")
    assert subprocess.run([sys.executable, "-c", code], timeout=20).returncode == -uitest.signal.SIGTERM


def test_kill_during_popen_cuts_the_app_it_returns(tmp_path, monkeypatch):
    """bughunt launches in worker threads: a kill handled while one is inside Popen finds no app to cut, so the launch
    cuts it itself once Popen returns."""
    sess = uitest.UITestSession(fixture="default", binary=tmp_path / "fake")
    proc = mock.MagicMock(pid=4242)
    proc.poll.return_value = None
    killed = []

    real_popen = subprocess.Popen

    def popen(*a, **k):
        if a[0][0] == "ps":  # the cut's own look at what's left
            return real_popen(*a, **k)
        uitest._KILLED = True  # the main thread's handler ran meanwhile
        return proc

    monkeypatch.setattr(uitest, "_KILLED", False)
    monkeypatch.setattr(uitest, "_kill_servers", lambda names: None)
    monkeypatch.setattr(uitest.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))
    monkeypatch.setattr("run_py_tests._tree", lambda pid: [pid])
    monkeypatch.setattr(uitest.subprocess, "Popen", popen)
    with pytest.raises(RuntimeError, match="killed"):
        sess._launch(tmp_path / "fake", tmp_path, tmp_path)
    assert killed == [(4242, uitest.signal.SIGKILL)] and not sess.root.exists()
    sess._log.close()


def test_driver_retries_interrupted_process_tree_snapshot():
    """A second SIGTERM can hit the driver's ps before it lists a detached writer."""
    import run_py_tests

    interrupted = subprocess.CompletedProcess(["ps"], -uitest.signal.SIGTERM, stdout="4242 1\n")
    complete = subprocess.CompletedProcess(["ps"], 0, stdout="4242 1\n4243 4242\n4244 4243\n")
    with mock.patch.object(run_py_tests.subprocess, "run", side_effect=[interrupted, complete]):
        assert run_py_tests._tree(4242) == [4242, 4243, 4244]


def test_cut_survives_a_worker_clearing_proc_mid_tree(monkeypatch):
    """bughunt: a worker's _quit sets proc to None while the main thread's handler waits on _tree's ps; _cut must
    still kill the app it saw and remove the tempdir, never raise out of the handler."""
    sess = uitest.UITestSession(fixture="default", binary=Path("/nonexistent"))
    sess.proc = mock.MagicMock(pid=4242)
    sess.proc.poll.return_value = None
    killed = []

    def tree(pid):
        sess.proc = None
        return [pid]

    monkeypatch.setattr("run_py_tests._tree", tree)
    monkeypatch.setattr(uitest, "_kill_servers", lambda names: None)
    monkeypatch.setattr(uitest.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))
    sess._cut()
    assert killed == [(4242, uitest.signal.SIGKILL)] and not sess.root.exists()


def test_stop_of_a_hung_app_leaves_no_detached_child(tmp_path):
    """No signal: a test's `with` block ends on a hung app (deaf to SIGTERM, never answers quit). stop() kills it after
    its grace, and must take its detached children with it: their argv doesn't name the tempdir, so only the app's
    tree links them, and a plain kill left them running (writing the removed tempdir back)."""
    if not uitest.shutil.which("tmux"):
        pytest.skip("tmux not installed")
    app = tmp_path / "Greenlight-fake"
    app.write_text(f"#!{sys.executable}\n{FAKE_APP}")
    app.chmod(0o755)
    kids_file = tmp_path / "kids"
    kids_file.touch()
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import uitest\n"
            "with uitest.UITestSession(fixture='adversarial', binary=sys.argv[2]) as s:\n"
            "    print(json.dumps({'sock': s.tmux_socket, 'root': str(s.root), 'pid': s.proc.pid}), flush=True)")
    p = subprocess.Popen([sys.executable, "-c", code, str(ROOT / "scripts"), str(app)], stdout=subprocess.PIPE, text=True,
                         env={**os.environ, "FAKE_KIDS": str(kids_file)})
    s: dict = {}
    try:
        with p.stdout:
            s = json.loads(p.stdout.readline() or "{}")
        rc = p.wait(60)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        uitest.time.sleep(0.3)  # a surviving writer would have put the removed tempdir back by now
        alive = lambda pid: subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode == 0  # noqa: E731
        kids = [k for k in map(int, kids_file.read_text().split()) if alive(k)]
        for pid in [*kids, *([s["pid"]] if s and alive(s["pid"]) else [])]:  # never leak from a failing run
            os.kill(pid, uitest.signal.SIGKILL)
        root_left = bool(s) and Path(s["root"]).exists()
        if s:
            subprocess.run(["tmux", "-L", s["sock"], "kill-server"], capture_output=True)
            shutil.rmtree(s["root"], ignore_errors=True)
    assert rc == 0 and s, "driver didn't start and stop a session"
    assert not kids, f"the hung app's detached children outlived stop(): {len(kids)}"
    assert not root_left, "tempdir left"


def test_find_session_pids_sees_a_root_past_an_inherited_terminal_width(tmp_path, monkeypatch):
    """`uitest.py stop` finds the app only by the root in its argv. Run from pytest on Linux it inherited COLUMNS=80
    (`import readline` exports it), ps cut every argv at 80 columns, the root behind a long interpreter and app path
    was gone, and the app's detached child outlived the run (CI, #409)."""
    root = tmp_path / ("x" * 100) / "gl-uitest-wide-0000"
    root.mkdir(parents=True)
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(root)])
    try:
        monkeypatch.setenv("COLUMNS", "80")
        assert p.pid in uitest._find_session_pids(root)
    finally:
        p.kill()
        p.wait()


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_reap_spares_a_kept_tmux_server_and_its_shells(tmp_path):
    """relaunch(keep_tmux=True), as a real quit: the reap after the app quits ends what names the session's root, but not
    the tmux server (its first session's argv names the root) nor a pane's process under it that names the root too."""
    root = tmp_path / f"gl-uitest-keep-{os.getpid()}"  # the reap goes by this name: another run on this host has its own
    (root / "ws").mkdir(parents=True)
    sock, sock_file = f"gl-uitest-unit-keep-{os.getpid()}", ""
    app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(root)], start_new_session=True)
    try:
        subprocess.run(["tmux", "-f", "/dev/null", "-L", sock, "new-session", "-d", "-s", "shell", "-c", str(root / "ws"),
                        sys.executable, "-c", "import time; time.sleep(60)", str(root)], check=True, capture_output=True)  # a pane naming the root
        server = uitest._tmux_server_pid(sock)
        sock_file = subprocess.run(["tmux", "-L", sock, "list-sessions", "-F", "#{socket_path}"], capture_output=True, text=True).stdout.split()[0]
        assert server and server in uitest._find_session_pids(root), "the server names the root: an unspared reap ends it"
        uitest._reap_session_processes(root, None, frozenset({server}))
        app.wait(timeout=5)  # the app's leftover went with the reap (TimeoutExpired if not)
        alive = subprocess.run(["tmux", "-L", sock, "list-panes", "-a", "-F", "#{pane_dead}"], capture_output=True, text=True)
        assert alive.returncode == 0 and alive.stdout.split() == ["0"], ("the kept server or its shell went", alive)
        uitest._reap_session_processes(root, None)
        assert uitest._tmux_server_pid(sock) is None, "unspared, the reap ends the server"
    finally:
        app.kill()
        app.wait()
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)
        if sock_file:  # the unspared reap killed the server, which leaves its socket file
            Path(sock_file).unlink(missing_ok=True)


def test_dual_host_seed_writes_decisions_every_reader_can_open(tmp_path):
    """The dual-host fixture's grouped question is a whole decisions record: is_open, a later asked() and dismiss() read it
    without KeyError (a handwritten one lacked answer/closed/via), and it carries that home's workspace."""
    _, _, _, remote_rows = uitest._dual_host_spec(tmp_path / "l", tmp_path / "r")
    (tmp_path / "last.json").write_text(json.dumps({"ts": 1, "rows": remote_rows}))
    uitest._seed_dual_host_outbox(tmp_path)
    check = (
        "import json, decisions\n"
        "recs = decisions.load()\n"
        "assert len(recs) == 1 and all(decisions.is_open(r) for r in recs), recs\n"
        "r = recs[0]\n"
        "assert r['via'] == 'ping' and r['key'] == '@dual-host-sync' and r['kind'] == 'merge', r\n"
        "assert r['options'] == ['Merge local first', 'Merge remote first', 'Hold both'] and 'Options:' not in r['question'], r\n"
        "assert r['worktree_id'] == 'wt-rem-grp', r\n"
        "decisions.asked('another?', key='@other')\n"
        "assert decisions.dismiss(r['question'] + '\\nOptions: x', key='@dual-host-sync')['closed'] == 'dismissed'\n"
        "print('ok')\n"
    )
    out = subprocess.run([sys.executable, "-c", check], cwd=ROOT / "scripts", env={**os.environ, "GREENLIGHT_HOME": str(tmp_path)},
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stderr
    # decisions.dismiss() in `check` above now broadcasts a 2nd JSONL line (resolve_record) on outbox.jsonl.
    outbox = [json.loads(ln) for ln in (tmp_path / "outbox.jsonl").read_text().splitlines() if ln.strip()]
    assert len(outbox) == 2 and outbox[0]["key"] == "@dual-host-sync"
    assert outbox[1]["dismissed"] is True and outbox[1]["reason"] == "dismissed" and outbox[1]["resolve_record"]


def _proc_alive(pid: int) -> bool:
    return subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode == 0


def test_find_session_pids_matches_symlinked_root_and_tmux_socket(tmp_path):
    """_find_session_pids matches symlinked paths (e.g. /var vs /private/var) and socket helpers (pane_log.py)
    without matching sibling sessions."""
    real_base = tmp_path / "private" / "gl-uitest-a1b2c3d4-xyz12345"
    real_base.mkdir(parents=True)
    sym_dir = tmp_path / "alias"
    sym_dir.symlink_to(tmp_path / "private")
    sym_root = sym_dir / real_base.name
    sibling = tmp_path / "private" / "gl-uitest-a1b2c3d4-xyz123456"
    sock = "gl-uitest-a1b2c3d4"
    p_sym = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(sym_root / "home" / "outbox.jsonl")])
    p_sock = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--socket", sock])
    p_sib = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(sibling / "home" / "outbox.jsonl")])
    try:
        found = uitest._find_session_pids(real_base, sockets=(sock,))
        assert p_sym.pid in found, "missed process referencing symlinked root"
        assert p_sock.pid in found, "missed helper referencing tmux socket"
        assert p_sib.pid not in found, "matched unrelated sibling root prefix"
    finally:
        for p in (p_sym, p_sock, p_sib):
            p.kill()
            p.wait()


def test_cut_and_reap_kill_orphaned_outbox_sh_and_tail_in_own_pgid(tmp_path):
    """An orphaned `/bin/sh` + `tail -F` watching an isolated `gl-uitest-*` outbox in its own process group (as macOS
    Foundation.Process spawns) must be killed by both `_cut()` (even after the app exited) and `_reap_session_processes`."""
    for mode in ("cut", "reap"):
        sess = uitest.UITestSession(fixture="default", binary=tmp_path / "fake")
        home = sess.root / "home"
        home.mkdir(parents=True, exist_ok=True)
        outbox = home / "outbox.jsonl"
        outbox.touch()
        pid_file = sess.root / "tail.pid"
        # Spawn `/bin/sh -c` in its own session (PGID == sh.pid), running `tail -F` as a child (pre-exec shape too).
        sh_cmd = f"tail -n +1 -F {uitest.shlex.quote(str(outbox))} 2>/dev/null & echo $! > {uitest.shlex.quote(str(pid_file))}; wait"
        sh_proc = subprocess.Popen(["/bin/sh", "-c", sh_cmd], start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tail_pid = 0
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                txt = pid_file.read_text().strip() if pid_file.exists() else ""
                if txt.isdigit():
                    tail_pid = int(txt)
                    break
                time.sleep(0.02)
            assert tail_pid > 1 and _proc_alive(sh_proc.pid) and _proc_alive(tail_pid)
            if mode == "cut":
                sess.proc = None  # app already died/exited before _cut ran
                sess._cut()
                assert not sess.root.exists()
            else:
                uitest._reap_session_processes(sess.root, None, sockets=sess._sockets())
                shutil.rmtree(sess.root, ignore_errors=True)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and (sh_proc.poll() is None or _proc_alive(tail_pid)):
                time.sleep(0.05)
            assert sh_proc.poll() is not None, f"{mode} left orphaned /bin/sh alive"
            assert not _proc_alive(tail_pid), f"{mode} left orphaned tail -F alive"
        finally:
            if sh_proc.poll() is None:
                with contextlib.suppress(OSError):
                    os.killpg(sh_proc.pid, uitest.signal.SIGKILL)
                sh_proc.wait()
            if tail_pid > 1 and _proc_alive(tail_pid):
                with contextlib.suppress(OSError):
                    os.kill(tail_pid, uitest.signal.SIGKILL)
            shutil.rmtree(sess.root, ignore_errors=True)


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_relaunch_crash_kills_detached_child_while_sparing_tmux(tmp_path):
    """`relaunch(keep_tmux=True, crash=True)` must kill the app AND its detached children (whose argv omits root),
    while leaving the kept tmux server and its pane running."""
    app = tmp_path / "Greenlight-fake"
    app.write_text(f"#!{sys.executable}\n{FAKE_APP}")
    app.chmod(0o755)
    kids_file = tmp_path / "kids"
    kids_file.touch()
    sess = uitest.UITestSession(fixture="adversarial", binary=app, keep_defaults=True)
    kids: list[int] = []
    try:
        with mock.patch.dict(os.environ, {"FAKE_KIDS": str(kids_file)}):
            sess.start()
            server = uitest._tmux_server_pid(sess.tmux_socket)
            assert server, "adversarial fixture should start tmux server"
            kids = [int(x) for x in kids_file.read_text().split()]
            assert kids and all(_proc_alive(k) for k in kids)
            sess._quit(spare=frozenset({server}), crash=True)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and any(_proc_alive(k) for k in kids):
                time.sleep(0.05)
            assert not any(_proc_alive(k) for k in kids), f"crash quit leaked detached child: {kids}"
            assert uitest._tmux_server_pid(sess.tmux_socket) == server, "crash quit killed spared tmux server"
    finally:
        for k in kids:
            with contextlib.suppress(OSError):
                os.kill(k, uitest.signal.SIGKILL)
        sess.stop()


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
@pytest.mark.parametrize("drop_meta", [False, True])
def test_stop_cli_cleans_up_hung_app_with_and_without_meta_json(tmp_path, drop_meta):
    """`uitest.py stop` must stop a hung app, its detached child, an orphaned outbox tail, and its tmux server,
    even when `meta.json` was missing."""
    app = tmp_path / "Greenlight-fake"
    app.write_text(f"#!{sys.executable}\n{FAKE_APP}")
    app.chmod(0o755)
    kids_file = tmp_path / "kids"
    kids_file.touch()
    env = {**os.environ, "FAKE_KIDS": str(kids_file)}
    started = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "uitest.py"), "start", "--fixture", "adversarial", "--binary", str(app)],
        capture_output=True, text=True, timeout=30, env=env,
    )
    assert started.returncode == 0, started.stderr
    info = json.loads(started.stdout)
    root = Path(info["root"])
    sock = Path(info["socket"])
    outbox = root / "home" / "outbox.jsonl"
    outbox.touch()
    tail_proc = subprocess.Popen(["tail", "-n", "+1", "-F", str(outbox)], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    kids = [int(x) for x in kids_file.read_text().split()]
    try:
        if drop_meta:
            (root / "meta.json").unlink(missing_ok=True)
        stopped = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "uitest.py"), "stop", "--socket", str(sock)],
            capture_output=True, text=True, timeout=30,
        )
        assert stopped.returncode == 0, stopped.stderr
        uitest.time.sleep(0.3)
        assert not _proc_alive(info["pid"]), "hung app survived uitest.py stop"
        assert not any(_proc_alive(k) for k in kids), f"detached child survived uitest.py stop: {kids}"
        assert tail_proc.poll() is not None, "outbox tail survived uitest.py stop"
        assert uitest._tmux_server_pid(info["tmux_socket"]) is None, "tmux server survived uitest.py stop"
        assert not root.exists(), "tempdir survived uitest.py stop"
    finally:
        for pid in [info["pid"], *kids]:
            with contextlib.suppress(OSError):
                os.kill(pid, uitest.signal.SIGKILL)
        if tail_proc.poll() is None:
            tail_proc.kill()
            tail_proc.wait()
        subprocess.run(["tmux", "-L", info["tmux_socket"], "kill-server"], capture_output=True)
        shutil.rmtree(root, ignore_errors=True)


def test_stop_cli_leaves_a_reused_pid_and_a_foreign_suite_or_symlinked_root_alone(tmp_path, monkeypatch):
    """A watchdog-ended app leaves meta.json behind, and its pid may be another process's by the time someone runs `stop`:
    that one isn't touched. Nor is a suite that isn't a session's, nor what a `gl-uitest-*` symlink points to."""
    root = tmp_path / f"gl-uitest-{os.urandom(4).hex()}-stale"
    root.mkdir()
    dropped = []
    monkeypatch.setattr(uitest, "_drop_suite", dropped.append)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        meta = {"pid": other.pid, "pgid": other.pid, "root": str(root), "tmux_socket": "gl-uitest-none", "suite": "com.apple.finder"}
        (root / "meta.json").write_text(json.dumps(meta))
        uitest._stop_cli(root / "ui.sock")
        with pytest.raises(subprocess.TimeoutExpired):
            other.wait(0.3)
        assert not root.exists() and dropped == []
    finally:
        other.kill()
        other.wait()
    # its number may also be a group's whose leader has exited: that group isn't the app's either
    code = "import subprocess, sys; print(subprocess.Popen(['sleep', '60'], stdout=subprocess.DEVNULL).pid, flush=True)"
    leader = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True)
    child = int(leader.communicate(timeout=10)[0])
    try:
        root.mkdir()
        (root / "meta.json").write_text(json.dumps({"pid": leader.pid, "pgid": leader.pid, "root": str(root)}))
        uitest._stop_cli(root / "ui.sock")
        time.sleep(0.2)
        assert _proc_alive(child)
    finally:
        with contextlib.suppress(OSError):
            os.kill(child, uitest.signal.SIGKILL)
    root.mkdir()
    (root / "meta.json").write_text(json.dumps({"root": str(root), "suite": "dev.greenlight.uitest.s0123abcd"}))
    uitest._stop_cli(root / "ui.sock")
    assert dropped == ["dev.greenlight.uitest.s0123abcd"]
    keep = tmp_path / "keep"
    keep.mkdir()
    link = tmp_path / f"gl-uitest-{os.urandom(4).hex()}-link"
    link.symlink_to(keep)
    uitest._stop_cli(link / "ui.sock")
    assert keep.is_dir()


def test_reap_still_kills_when_ps_stops_answering(tmp_path, monkeypatch):
    """On a loaded Mac `ps` can run past its timeout: that isn't "nothing left", so a child that ignores SIGTERM still goes."""
    root = tmp_path / f"gl-uitest-{os.urandom(4).hex()}-slowps"
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"
    p = subprocess.Popen([sys.executable, "-c", code, str(root)], stdout=subprocess.PIPE, start_new_session=True)
    real, calls = uitest._find_session_pids, []

    def find(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            raise subprocess.TimeoutExpired("ps", 5)
        return real(*a, **k)

    monkeypatch.setattr(uitest, "_find_session_pids", find)
    try:
        with p.stdout:
            p.stdout.readline()
        uitest._reap_session_processes(root)
        assert p.wait(3) == -uitest.signal.SIGKILL and len(calls) > 2
    finally:
        p.kill()
        p.wait()


def test_find_session_pids_reads_undecodable_argv(tmp_path, monkeypatch):
    """One process on the host with bytes in its argv that aren't text must not stop a killed driver's cleanup."""
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\nprintf '4242 1 app /tmp/gl-uitest-bytes-0000/x\\n4243 1 \\377\\n'\n")
    ps.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert uitest._find_session_pids(Path("/tmp/gl-uitest-bytes-0000")) == {4242}


def test_reap_kills_what_a_dying_process_started_last(tmp_path, monkeypatch):
    """A helper started between the last look and the SIGKILL is caught by one more look."""
    late, looks = 4243, iter([{4242}, {4242}, {4242}, {4243}])
    sent = []
    clock = iter([0.0, 0.0, 1.0])
    monkeypatch.setattr(uitest, "_find_session_pids", lambda *a, **k: next(looks))
    monkeypatch.setattr(uitest, "_signal_pids", lambda pids, sig, *_a, **_k: sent.append((set(pids), sig)))
    monkeypatch.setattr(uitest.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(uitest.time, "sleep", lambda s: None)
    uitest._reap_session_processes(tmp_path / "gl-uitest-late-0000")
    assert sent[-1] == ({late}, uitest.signal.SIGKILL)


def test_kill_before_popen_launches_nothing_and_drops_the_suite(tmp_path, monkeypatch):
    """Killed while the fixture was being seeded: no app starts, and the kept defaults go with the session."""
    sess = uitest.UITestSession(fixture="default", binary=tmp_path / "fake", keep_defaults=True)
    dropped = []
    monkeypatch.setattr(uitest, "_KILLED", True)
    monkeypatch.setattr(uitest, "_kill_servers", lambda names: None)
    monkeypatch.setattr(uitest, "_drop_suite", dropped.append)
    monkeypatch.setattr(uitest.subprocess, "Popen", mock.Mock(side_effect=AssertionError("launched")))
    monkeypatch.setattr(uitest, "_kill_session_pids_now", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="killed"):
        sess._launch(tmp_path / "fake", tmp_path, tmp_path)
    assert dropped == [sess.suite] and not sess.root.exists()


def test_detached_launch_names_its_session_before_the_app_answers(tmp_path, monkeypatch):
    """A `start` killed while the app comes up: the start file and meta.json already say what to stop."""
    out = tmp_path / "start.json"
    monkeypatch.setenv("GREENLIGHT_UITEST_START_OUT", str(out))
    sess = uitest.UITestSession(fixture="default", binary=tmp_path / "fake", detached=True, timeout=5)
    seen = {}

    def ping():
        seen.update(start=json.loads(out.read_text()), meta=json.loads((sess.root / "meta.json").read_text()))
        return {"ok": True}

    monkeypatch.setattr(uitest.subprocess, "Popen", lambda *a, **k: mock.MagicMock(pid=4242, poll=lambda: None))
    monkeypatch.setattr(sess, "ping", ping)
    sess.socket_path.touch()
    try:
        sess._launch(tmp_path / "fake", tmp_path, tmp_path)
        assert seen["start"]["socket"] == seen["meta"]["socket"] == str(sess.socket_path)
        assert seen["start"]["pid"] == seen["meta"]["pid"] == 4242
    finally:
        sess._log.close()
        shutil.rmtree(sess.root, ignore_errors=True)


@pytest.mark.parametrize("when", ["running", "starting"])
def test_exec_local_sigterm_stops_parallel_gates(tmp_path, when):
    """Two gates run in worker threads, which the main thread's unwind can't reach by itself: it waited out each gate's own
    timeout, and the SIGKILL that came first orphaned both trees."""
    code = (
        "import pathlib, sys\n"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
        "import tryout\n"
        "gate = lambda f: [sys.executable, '-c', 'import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)', f]\n"
        f"d = pathlib.Path({str(tmp_path)!r})\n"
        "tryout.GATE_CMDS.update({'lint': gate(str(d / 'a')), 'test-py': gate(str(d / 'b'))})\n"
        f"if {when!r} == 'starting':\n"  # the signal lands between the two gates' submissions
        "    import os, signal, time\n"
        "    class Pool(tryout.ThreadPoolExecutor):\n"
        "        def submit(self, *a, **kw):\n"
        "            f = super().submit(*a, **kw)\n"
        "            while not ((d / 'a').exists() and (d / 'a').read_text()): time.sleep(0.02)\n"
        "            (d / 'b').write_text((d / 'a').read_text())\n"
        "            os.kill(os.getpid(), signal.SIGTERM)\n"
        "            return f\n"
        "    tryout.ThreadPoolExecutor = Pool\n"
        "with tryout._unwind_on_kill():\n"
        "    tryout._run_gate_batch(d, ['lint', 'test-py'], fail_fast=False)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    pids: list[int] = []
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(pids) < 2:
            exited = p.poll() is not None
            pids = [int(t) for f in ("a", "b") if (tmp_path / f).exists() and (t := (tmp_path / f).read_text())]
            if len(pids) >= 2 or exited:
                break
            time.sleep(0.05)
        err = p.stderr.read().strip() if len(pids) < 2 and p.poll() is not None and p.stderr else ""
        assert len(pids) == 2, f"the gates never started{f': {err}' if err else ''}"
        if when == "running":
            os.kill(p.pid, uitest.signal.SIGTERM)
        assert p.wait(timeout=15) == 128 + uitest.signal.SIGTERM
        assert not any(map(_proc_alive, pids)), "a gate outlived SIGTERM to its runner"
    finally:
        p.kill()
        p.communicate()
        for pid in filter(_proc_alive, pids):
            os.kill(pid, uitest.signal.SIGKILL)


def test_exec_local_sigterm_stops_running_gate_tree(tmp_path):
    """`tryout.py _exec-local` must unwind on SIGTERM so `run_in_group` stops its active gate process tree."""
    pid_file = tmp_path / "child.pid"
    ready_file = tmp_path / "ready"
    code = (
        "import os, pathlib, subprocess, sys, time\n"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
        "import run_py_tests, tryout\n"
        "def fake_exec(*_a, **_k):\n"
        "    cmd = [sys.executable, '-c', "
        "           'import os, pathlib, time; pathlib.Path(os.environ[\"PIDF\"]).write_text(str(os.getpid())); "
        "            pathlib.Path(os.environ[\"READYF\"]).write_text(\"1\"); time.sleep(60)']\n"
        "    run_py_tests.run_in_group(cmd, timeout=60)\n"
        "    return {'ok': True}\n"
        "tryout.exec_local = fake_exec\n"
        f"sys.exit(tryout.main(['_exec-local', '--cwd', {str(tmp_path)!r}, '--out', {str(tmp_path / 'out')!r}, "
        f"'--slot-dir', {str(tmp_path / 'slots')!r}, '--tier', 'code', '--gates', 'lint']))\n"
    )
    p = subprocess.Popen(
        [sys.executable, "-c", code],
        env={**os.environ, "PIDF": str(pid_file), "READYF": str(ready_file)},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    child_pid = 0
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not ready_file.exists():
            time.sleep(0.05)
        assert ready_file.exists(), "gate child never started"
        child_pid = int(pid_file.read_text().strip())
        assert _proc_alive(child_pid)
        os.kill(p.pid, uitest.signal.SIGTERM)
        p.wait(timeout=10)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and _proc_alive(child_pid):
            time.sleep(0.05)
        assert not _proc_alive(child_pid), f"gate child {child_pid} outlived SIGTERM to _exec-local"
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        if child_pid > 1 and _proc_alive(child_pid):
            with contextlib.suppress(OSError):
                os.kill(child_pid, uitest.signal.SIGKILL)


def test_runner_health_awk_flags_orphaned_helpers_without_leaking_paths():
    """The real awk script in `.github/workflows/runner-health.yml` flags old gl-uitest tmux servers, apps,
    mirrors, and orphaned `/bin/sh` + `tail -F` / `pane_log.py` helpers, while ignoring fresh runs and the real app,
    and emitting only socket names and counts (never paths)."""
    wf = (ROOT / ".github" / "workflows" / "runner-health.yml").read_text()
    m = uitest.re.search(r"strays=\$\(ps -axwwo etime=,command= \| awk '([^']+)'\)", wf)
    assert m, "runner-health.yml stray awk block not found"
    awk_src = m.group(1)
    box_tail = "/".join(("home", "outbox.jsonl"))
    sample_ps = "\n".join([
        # Should be flagged:
        "08-02:30:06 tmux -L gl-uitest-38817 -f /dev/null start-server",
        "   05:00:52 /var/folders/mz/x/T/greenlight-uitest-bin-502/Greenlight-4fdc68d3 --uitest --uitest-socket /private/var/folders/mz/x/T/gl-uitest-6db8af1c-jgoakl0n/ui.sock",
        "20-01:00:15 /bin/sh -c f='/private/var/folders/mz/x/T/gl-uitest-34073f1f-x9usjp8k/home'/outbox.jsonl; tail -n +1 -F \"$f\"",
        f"20-01:00:15 tail -n +1 -F /private/var/folders/mz/x/T/gl-uitest-34073f1f-x9usjp8k/{box_tail}",
        f"02-16:51:26 tail -n +1 -F /private/var/folders/mz/x/T/gl-uitest-aa16c395-xiuevd8a/{box_tail}",
        "08-02:30:06 /opt/homebrew/bin/python3 /opt/runner/.claude/skills/greenlight/scripts/pane_log.py record --pane %0 --socket gl-uitest-38817",
        "   03:00:00 python3 /opt/runner/.greenlight-tryout/mirrors/slot1/scripts/tryout.py",
        # Should be ignored (<= 2h, real Greenlight, or Greenlight-ci handled by pgrep):
        "   01:59:59 tmux -L gl-uitest-fresh -f /dev/null start-server",
        f"   00:15:00 tail -n +1 -F /private/var/folders/mz/x/T/gl-uitest-fresh-abcd/{box_tail}",
        "   05:00:00 /tmp/Greenlight-ci --uitest --uitest-socket /tmp/gl-uitest-ci-1234/ui.sock",
        "25-16:29:21 tmux -L greenlight -f /dev/null start-server",
        "   04:35:54 tail -n +7 -F /opt/runner/.greenlight/outbox.jsonl",
    ]) + "\n"
    res = subprocess.run(["awk", awk_src], input=sample_ps, capture_output=True, text=True, check=True)
    lines = dict(line.split(None, 1) for line in res.stdout.strip().splitlines())
    assert lines == {"tmux": "gl-uitest-38817", "app": "1", "mirror": "1", "helper": "4"}, res.stdout
    assert "runner" not in res.stdout and "/var/" not in res.stdout and "outbox" not in res.stdout


def test_tab_to_id_waits_for_async_focus_and_reports_trail():
    """Issue 846: native Tab reaches WebKit asynchronously, so tab_to_id waits for both the Tab keydown and focus
    move before reading again (ignoring intervening focus resets while a Tab is still pending), reports the visited
    activeElement trail on stalls/misses, and lets non-wait_for socket timeouts propagate."""
    sys.path.insert(0, str(ROOT / "tests"))
    import test_uitest as tu  # noqa: PLC0415

    # Verify the real JS predicate against intervening focus resets, anonymous replacements, and legitimate Tab wrap.
    if shutil.which("node"):
        check_js = f"""
const pred = () => ({tu.TAB_WAIT_PRED});
const body = {{id: "", tagName: "BODY"}};
const btn1 = {{id: "fsgt-a", tagName: "BUTTON"}};
const anon1 = {{id: "", tagName: "BUTTON"}};
const anon2 = {{id: "", tagName: "BUTTON"}};
const bug = {{id: "bug-btn", tagName: "BUTTON"}};
const sameIdNew = {{id: "fsgt-a", tagName: "BUTTON"}};
globalThis.window = {{__tabSeq: 5, __tabBefore: 5, __prev: btn1}};
globalThis.document = {{activeElement: body}};
// 1. Focus reset to body while Tab is still pending (__tabSeq === __tabBefore): must NOT satisfy wait.
if (pred()) throw new Error("focus reset to body satisfied wait before Tab landed");
// 2. Focus reset to null while Tab is pending: must NOT satisfy wait.
document.activeElement = null;
if (pred()) throw new Error("focus reset to null satisfied wait before Tab landed");
// 3. Anonymous button replaced by another anonymous button before Tab lands: must NOT satisfy wait.
window.__prev = anon1; document.activeElement = anon2;
if (pred()) throw new Error("anonymous replacement satisfied wait before Tab landed");
// 4. Same-id element rebuilt even after Tab keydown: must NOT satisfy wait.
window.__prev = btn1; window.__tabSeq = 6; document.activeElement = sameIdNew;
if (pred()) throw new Error("same-id rebuild satisfied wait");
// 5. Legitimate Tab wrap from #bug-btn to body (with Tab keydown delivered): MUST satisfy wait.
window.__prev = bug; window.__tabBefore = 6; window.__tabSeq = 7; document.activeElement = body;
if (!pred()) throw new Error("legitimate Tab wrap to body did not satisfy wait");
// 6. Legitimate Tab from anonymous button to next anonymous button (with Tab keydown): MUST satisfy wait.
window.__prev = anon1; window.__tabBefore = 7; window.__tabSeq = 8; document.activeElement = anon2;
if (!pred()) throw new Error("legitimate Tab between anonymous buttons did not satisfy wait");
console.log("ok");
"""
        r = subprocess.run(["node", "-e", check_js], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout

    class FakeUI:
        def __init__(self, stops, *, stall_at=None, socket_err_at=None):
            self.stops = stops
            self.idx = 0
            self.pending_tabs = 0
            self.stall_at = stall_at
            self.socket_err_at = socket_err_at
            self.waits = 0
            self.keys = 0

        def eval(self, target, js):
            assert target == "dashboard"
            cid, desc = self.stops[self.idx]
            if "window.__prev" in js:
                return {"ok": True, "result": [cid, desc]}
            return {"ok": True, "result": desc}

        def key(self, target, k):
            assert target == "dashboard" and k == "tab"
            self.keys += 1
            # Simulate async WebKit IPC: focus does NOT move yet during key(); it lands during wait_for().
            self.pending_tabs += 1
            return {"ok": True}

        def wait_for(self, target, pred, timeout=3):
            assert target == "dashboard" and pred == tu.TAB_WAIT_PRED
            self.waits += 1
            if self.socket_err_at is not None and self.waits == self.socket_err_at:
                raise TimeoutError("timed out")
            if self.stall_at is not None and self.idx == self.stall_at:
                raise TimeoutError(f"wait_for({target}, {pred!r}) timed out")
            self.idx = (self.idx + self.pending_tabs) % len(self.stops)
            self.pending_tabs = 0
            return True

    # 1. Async delivery: reaches fs-logtog without skipping even though key() never moves focus synchronously.
    stops = [("", "BODY.hasdock"), ("rescan-btn", "rescan-btn"), ("", "BUTTON"), ("fsret-a", "fsret-a"), ("fs-logtog", "fs-logtog")]
    ui = FakeUI(stops)
    visited = tu.tab_to_id(ui, "dashboard", "fs-logtog", limit=10, what="the log's toggle")
    assert visited == ["BODY.hasdock", "rescan-btn", "BUTTON", "fsret-a", "fs-logtog"]
    assert ui.keys == 4 and ui.waits == 4

    # 2. Exact boundary: lands on target on the final (limit-th) Tab press.
    ui_edge = FakeUI(stops)
    assert tu.tab_to_id(ui_edge, "dashboard", "fs-logtog", limit=4, what="the log's toggle")[-1] == "fs-logtog"

    # 3. Stalled focus reports both the stalled element and the full visited activeElement trail.
    ui_stall = FakeUI(stops, stall_at=2)
    with pytest.raises(AssertionError, match=r"Tab stalled on 'BUTTON'.*visited: \['BODY\.hasdock', 'rescan-btn', 'BUTTON'\]"):
        tu.tab_to_id(ui_stall, "dashboard", "fs-logtog", limit=10, what="the log's toggle")

    # 4. Exhausting limit without reaching target reports the visited trail.
    ui_miss = FakeUI([("", "BODY"), ("q", "q"), ("fs-a", "fs-a")])
    with pytest.raises(AssertionError, match=r"Tab never reaches the log's toggle after 3 presses.*visited: \['BODY', 'q', 'fs-a', 'BODY'\]"):
        tu.tab_to_id(ui_miss, "dashboard", "fs-logtog", limit=3, what="the log's toggle")

    # 5. Non-wait_for TimeoutError (e.g. hung app socket) propagates instead of becoming AssertionError.
    ui_sock = FakeUI(stops, socket_err_at=1)
    with pytest.raises(TimeoutError, match="^timed out$"):
        tu.tab_to_id(ui_sock, "dashboard", "fs-logtog", limit=10, what="the log's toggle")


def test_prune_stale_uitest_roots_removes_only_dead_stale_dirs(tmp_path: Path) -> None:
    """prune_stale_uitest_roots prunes only stale verified-dead gl-uitest-* dirs and preserves live/fresh/symlinks."""
    now = time.time()
    self_ps = [f"{os.getpid()} 1 python3 test"]

    def _mk(name: str, age_secs: float, *, meta: bool = False) -> Path:
        d = tmp_path / name
        d.mkdir()
        if meta:
            (d / "meta.json").write_text(json.dumps({"pid": 999999, "root": str(d)}))
        ts = now - age_secs
        os.utime(d, (ts, ts))
        return d

    stale_dead_meta = _mk("gl-uitest-dead0001-a1b2c3d4", 120.0, meta=True)
    stale_dead_old = _mk("gl-uitest-dead0002-b2c3d4e5", 7200.0, meta=False)
    building_empty = _mk("gl-uitest-b0000003-c3d4e5f6", 120.0, meta=False)  # < max_age_secs and no meta/ui.sock
    fresh_meta = _mk("gl-uitest-f0000004-d4e5f6a7", 5.0, meta=True)  # within 60s grace window
    live_pid_dir = _mk("gl-uitest-10000005-e5f6a7b8", 7200.0, meta=True)
    ps_failed_dir = _mk("gl-uitest-a0000006-f6a7b8c9", 7200.0, meta=True)
    excluded_dir = _mk("gl-uitest-e0000007-a7b8c9d0", 7200.0, meta=True)
    unrelated_dir = _mk("other-tempdir-999", 7200.0, meta=True)
    shots_dir = _mk("gl-uitest-shots-1234", 7200.0, meta=False)
    backup_dir = _mk("gl-uitest-backup", 7200.0, meta=False)

    nonempty_markerless = _mk("gl-uitest-dead0003-c1d2e3f4", 7200.0, meta=False)
    (nonempty_markerless / "notes.txt").write_text("keep me")
    os.utime(nonempty_markerless, (now - 7200.0, now - 7200.0))

    bogus_meta_dir = _mk("gl-uitest-dead0004-d1e2f3a4", 7200.0, meta=False)
    (bogus_meta_dir / "meta.json").write_text(json.dumps({"hello": "world", "root": "/some/other/dir"}))
    os.utime(bogus_meta_dir, (now - 7200.0, now - 7200.0))

    # Copied backup with matching tmux_socket but contradictory root (both non-8-char and 8-char suffix) must survive.
    copied_long_backup = _mk("gl-uitest-deadbeef-original-backup", 7200.0, meta=False)
    (copied_long_backup / "meta.json").write_text(
        json.dumps({"pid": 999999, "root": str(tmp_path / "gl-uitest-deadbeef-11111111"), "tmux_socket": "gl-uitest-deadbeef"}),
    )
    os.utime(copied_long_backup, (now - 7200.0, now - 7200.0))

    copied_short_backup = _mk("gl-uitest-deadbeef-backup01", 7200.0, meta=False)
    (copied_short_backup / "meta.json").write_text(
        json.dumps({"pid": 999999, "root": str(tmp_path / "gl-uitest-deadbeef-22222222"), "tmux_socket": "gl-uitest-deadbeef"}),
    )
    os.utime(copied_short_backup, (now - 7200.0, now - 7200.0))

    # Symlink loop inside meta.json root (raises RuntimeError on Python <= 3.12; 3.13+ returns path unresolved) must preserve that dir and not abort cleanup.
    loop_dir = _mk("gl-uitest-deadbeef-loop0001", 7200.0, meta=False)
    loop_a = loop_dir / "a"
    loop_b = loop_dir / "b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    (loop_dir / "meta.json").write_text(json.dumps({"pid": 999999, "root": str(loop_a), "tmux_socket": "gl-uitest-deadbeef"}))
    os.utime(loop_dir, (now - 7200.0, now - 7200.0))

    # Exercise RuntimeError on Path.resolve() directly so Python 3.13+ also covers the handler.
    orig_resolve = Path.resolve

    def _resolve_loop_raises(self: Path, strict: bool = False) -> Path:
        if self == loop_a:
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, strict=strict)

    with mock.patch.object(Path, "resolve", _resolve_loop_raises):
        assert uitest._has_uitest_marker(loop_dir, "gl-uitest-deadbeef") is False

    # Trailing newline in dir name must not match _UITEST_ROOT_RE (\Z vs $).
    newline_dir = _mk("gl-uitest-deadbeef-nl000001\n", 7200.0, meta=True)

    symlink_target = tmp_path / "real-target"
    symlink_target.mkdir()
    symlink_dir = tmp_path / "gl-uitest-c0000008-h8i9j0k1"
    symlink_dir.symlink_to(symlink_target)

    def fake_try_pids(root_dir: Path, spare=frozenset(), sockets=(), ps_lines=None):  # noqa: ARG001
        if root_dir.name == live_pid_dir.name:
            return {4242}
        if root_dir.name == ps_failed_dir.name:
            return None
        return set()

    # Empty or malformed ps snapshot (missing our own PID) must delete nothing.
    for bad_ps in ([], ["not a ps line", "999999 1 some-other-proc"]):
        with mock.patch.object(uitest, "_ps_snapshot", return_value=bad_ps):
            assert uitest.prune_stale_uitest_roots(
                tmp_root=tmp_path, max_age_secs=3600.0, grace_secs=60.0, exclude=excluded_dir,
            ) == []
    assert stale_dead_meta.exists() and stale_dead_old.exists()

    with mock.patch.object(uitest, "_ps_snapshot", return_value=self_ps), mock.patch.object(
        uitest, "_try_session_pids", side_effect=fake_try_pids
    ):
        removed = uitest.prune_stale_uitest_roots(
            tmp_root=tmp_path, max_age_secs=3600.0, grace_secs=60.0, exclude=excluded_dir,
        )

    assert set(removed) == {stale_dead_meta.name, stale_dead_old.name}
    assert not stale_dead_meta.exists() and not stale_dead_old.exists()
    for kept in (
        building_empty, fresh_meta, live_pid_dir, ps_failed_dir, excluded_dir, unrelated_dir,
        shots_dir, backup_dir, nonempty_markerless, bogus_meta_dir, copied_long_backup, copied_short_backup,
        loop_dir, newline_dir, symlink_dir, symlink_target,
    ):
        assert kept.exists(), f"{kept.name} should have been preserved"

    # Batches a single `ps` snapshot across many stale dirs instead of shelling out per dir.
    batch_root = tmp_path / "batch"
    batch_root.mkdir()
    for i in range(10):
        d = batch_root / f"gl-uitest-ba000{i:03x}-x00000{i:02d}"
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"pid": 999999, "root": str(d)}))
        old_ts = now - 7200.0
        os.utime(d, (old_ts, old_ts))
    ps_calls = 0

    def counting_ps() -> list[str]:
        nonlocal ps_calls
        ps_calls += 1
        return list(self_ps)

    with mock.patch.object(uitest, "_ps_snapshot", side_effect=counting_ps):
        assert len(uitest.prune_stale_uitest_roots(tmp_root=batch_root, max_age_secs=3600.0, grace_secs=60.0)) == 10
    assert ps_calls == 1, f"expected single batched ps call, got {ps_calls}"

    # Active reachable AF_UNIX ui.sock is preserved; once closed/unreachable, the same stale dir is pruned.
    with tempfile.TemporaryDirectory(prefix="gl-sp-", dir="/tmp") as sdir:
        sock_root = Path(sdir) / "gl-uitest-50cc0009-i0000009"
        sock_root.mkdir()
        sock_path = sock_root / "ui.sock"
        srv = _start_unix_echo_server(sock_path, lambda req: {"ok": True, "echo": req})
        old_ts = now - 7200.0
        os.utime(sock_root, (old_ts, old_ts))
        try:
            with mock.patch.object(uitest, "_ps_snapshot", return_value=self_ps), mock.patch.object(
                uitest, "_try_session_pids", return_value=set()
            ):
                assert uitest.prune_stale_uitest_roots(tmp_root=Path(sdir), max_age_secs=3600.0, grace_secs=60.0) == []
                assert sock_root.exists()
        finally:
            with contextlib.suppress(OSError):
                srv.shutdown(socket.SHUT_RDWR)
            srv.close()
        deadline = time.monotonic() + 2.0
        while uitest._socket_reachable(sock_path) and time.monotonic() < deadline:
            time.sleep(0.02)
        with mock.patch.object(uitest, "_ps_snapshot", return_value=self_ps), mock.patch.object(
            uitest, "_try_session_pids", return_value=set()
        ):
            assert uitest.prune_stale_uitest_roots(tmp_root=Path(sdir), max_age_secs=3600.0, grace_secs=60.0) == [sock_root.name]
            assert not sock_root.exists()


def test_run_py_tests_alive_delegates_to_state_io_pid_alive() -> None:
    """run_py_tests._alive delegates to state_io.pid_alive(pid, allow_eperm=False) with exact semantics."""
    import run_py_tests
    from _gl import state_io

    assert state_io.pid_alive(os.getpid()) is True
    assert run_py_tests._alive(os.getpid()) is True
    assert state_io.pid_alive(0) is False and state_io.pid_alive(-1) is False
    assert run_py_tests._alive(0) is False and run_py_tests._alive(-1) is False

    with mock.patch.object(state_io.os, "kill", side_effect=PermissionError("not ours")):
        assert state_io.pid_alive(12345, allow_eperm=True) is True
        assert state_io.pid_alive(12345, allow_eperm=False) is False
        assert run_py_tests._alive(12345) is False

    with mock.patch.object(state_io.os, "kill", side_effect=ProcessLookupError("gone")):
        assert state_io.pid_alive(12345) is False
        assert run_py_tests._alive(12345) is False


def test_prewarm_macos_ptmx(tmp_path, monkeypatch) -> None:
    """_prewarm_macos_ptmx pre-grows /dev/ptmx once on Darwin, tolerates transient ENXIO, and runs on start()."""
    import errno as errno_mod

    monkeypatch.setattr(uitest, "_PTMX_PREWARMED", False)
    opened_flags: list[int] = []
    closed_fds: list[int] = []
    next_fd = iter(range(100, 200))

    def fake_open(path: str, flags: int) -> int:
        assert path == "/dev/ptmx"
        opened_flags.append(flags)
        return next(next_fd)

    # Non-Darwin is a no-op.
    monkeypatch.setattr(uitest.sys, "platform", "linux")
    with mock.patch.object(uitest.os, "open", side_effect=fake_open), mock.patch.object(uitest.os, "close", side_effect=closed_fds.append):
        assert uitest._prewarm_macos_ptmx(slots=4) == 0
    assert opened_flags == [] and closed_fds == [] and not uitest._PTMX_PREWARMED

    # Darwin opens requested slots with O_CLOEXEC, closes all of them, and runs once per process.
    monkeypatch.setattr(uitest.sys, "platform", "darwin")
    with mock.patch.object(uitest.os, "open", side_effect=fake_open), mock.patch.object(uitest.os, "close", side_effect=closed_fds.append):
        assert uitest._prewarm_macos_ptmx(slots=4) == 4
        assert uitest._prewarm_macos_ptmx(slots=4) == 0
    expected_flags = os.O_RDWR | os.O_NOCTTY | getattr(os, "O_CLOEXEC", 0)
    assert opened_flags == [expected_flags] * 4 and closed_fds == [100, 101, 102, 103] and uitest._PTMX_PREWARMED

    # Transient ENXIO retries without shortchanging slots; EMFILE stops early, closes fds, and leaves prewarm retryable.
    monkeypatch.setattr(uitest, "_PTMX_PREWARMED", False)
    closed_fds.clear()
    seq = iter([OSError(errno_mod.ENXIO, "Device not configured"), 201, 202, OSError(errno_mod.EMFILE, "Too many open files")])
    def seq_open(_path: str, _flags: int) -> int:
        nxt = next(seq)
        if isinstance(nxt, OSError):
            raise nxt
        return nxt
    with mock.patch.object(uitest.os, "open", side_effect=seq_open), mock.patch.object(uitest.os, "close", side_effect=closed_fds.append):
        assert uitest._prewarm_macos_ptmx(slots=4) == 2
    assert closed_fds == [201, 202] and not uitest._PTMX_PREWARMED
    # Subsequent call retries and marks prewarmed once full capacity is reached (even after a transient ENXIO).
    closed_fds.clear()
    retry_seq = iter([OSError(errno_mod.ENXIO, "Device not configured"), 301, 302, 303, 304])
    def retry_open(_path: str, _flags: int) -> int:
        nxt = next(retry_seq)
        if isinstance(nxt, OSError):
            raise nxt
        return nxt
    with mock.patch.object(uitest.os, "open", side_effect=retry_open), mock.patch.object(uitest.os, "close", side_effect=closed_fds.append):
        assert uitest._prewarm_macos_ptmx(slots=4) == 4
    assert closed_fds == [301, 302, 303, 304] and uitest._PTMX_PREWARMED

    # Persistent ENXIO stops after bounded retries and leaves _PTMX_PREWARMED False.
    monkeypatch.setattr(uitest, "_PTMX_PREWARMED", False)
    calls = 0
    def always_enxio(_path: str, _flags: int) -> int:
        nonlocal calls
        calls += 1
        raise OSError(errno_mod.ENXIO, "Device not configured")
    with mock.patch.object(uitest.os, "open", side_effect=always_enxio):
        assert uitest._prewarm_macos_ptmx(slots=10) == 0
    assert calls == 3 and not uitest._PTMX_PREWARMED

    # UITestSession.start() calls _prewarm_macos_ptmx().
    fake_bin = tmp_path / "Greenlight-fake"
    fake_bin.write_text("#!/bin/sh\nsleep 1\n")
    fake_bin.chmod(0o755)
    sess = uitest.UITestSession(fixture="empty", binary=fake_bin)
    with (
        mock.patch.object(uitest, "_prewarm_macos_ptmx", return_value=0) as prewarm,
        mock.patch.object(sess, "_launch", side_effect=RuntimeError("stop-early")),
        pytest.raises(RuntimeError, match="stop-early"),
    ):
        sess.start()
    prewarm.assert_called_once_with()
