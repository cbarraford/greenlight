#!/usr/bin/env python3
"""Tests for scripts/pane.py (agent-facing Basement pane CLI and live split events)."""
from __future__ import annotations

import atexit
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

TMP = tempfile.mkdtemp(prefix="gl-pane-test-")
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))
os.environ["GREENLIGHT_HOME"] = TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import app_ui  # noqa: E402
import osc  # noqa: E402
import pane  # noqa: E402


def _capture_main(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = pane.main(argv)
    return rc, buf.getvalue()


def _chief_turn(td: str, tid: str = "ab" * 16) -> Path:
    """A chat folder with a reply running, as chat.py leaves it: its log, and which turn is live."""
    log = Path(td) / "turns" / f"{tid}.jsonl"
    log.parent.mkdir()
    log.write_text('{"e": "start"}\n')
    (Path(td) / "turn.active").write_text(json.dumps({"id": "x", "pid": 1, "turn": tid}))
    return log


def _fake_app(log: Path, answer: dict | None, seen: list) -> threading.Thread:
    """The Mac app: sees the ui line in the reply's log, claims the request, answers it (None: takes it and says nothing)."""
    def go() -> None:
        end = time.time() + 5
        while time.time() < end:
            last = json.loads(log.read_text().splitlines()[-1])
            if last["e"] == "ui":
                buf = io.StringIO()
                with redirect_stdout(buf):
                    seen.append(app_ui._app_side("claim", last["id"]))
                seen.append(json.loads(buf.getvalue()))
                seen.append(app_ui._app_side("claim", last["id"]))  # the same line read again after a relaunch
                if answer is not None:
                    app_ui._write(app_ui._dir() / f"{last['id']}.reply", json.dumps(answer))
                return
            time.sleep(0.01)
    t = threading.Thread(target=go)
    t.start()
    return t


def test_app_asks_through_the_reply_and_gets_the_answer():
    with tempfile.TemporaryDirectory(prefix="gl-ui-") as td, mock.patch.dict(os.environ, {"GREENLIGHT_CHAT_DIR": td}):
        log, seen = _chief_turn(td), []
        t = _fake_app(log, {"ok": True, "now": {"tab": "0:3"}}, seen)
        res = app_ui.ask({"op": "rename", "arg": "0:3", "opt": "secret name"}, timeout=5)
        t.join()
        assert res == {"ok": True, "now": {"tab": "0:3"}}
        assert seen[0] == 0 and seen[1]["opt"] == "secret name" and seen[2] == 3  # claimed once, never twice
        assert "secret name" not in log.read_text() and len(log.read_text().splitlines()) == 2
        assert list(app_ui._dir().iterdir()) == []


def test_app_unanswered_says_whether_anything_was_done():
    with tempfile.TemporaryDirectory(prefix="gl-ui-") as td, mock.patch.dict(os.environ, {"GREENLIGHT_CHAT_DIR": td}):
        log = _chief_turn(td)
        res = app_ui.ask({"op": "ls"}, timeout=0.1)
        assert not res["ok"] and "nothing was done" in res["error"]
        rid = json.loads(log.read_text().splitlines()[-1])["id"]
        assert app_ui._app_side("claim", rid) == 3 and app_ui._app_side("reply", rid) == 3  # too late: it can't act on it now
        log.write_text('{"e": "start"}\n')  # past the first request's line
        t = _fake_app(log, None, [])
        res = app_ui.ask({"op": "ls"}, timeout=0.5)
        t.join()
        assert not res["ok"] and "look" in res["error"]


def test_app_only_from_a_chief_reply():
    with tempfile.TemporaryDirectory(prefix="gl-ui-") as td:
        for env, active in (({}, None), ({"GREENLIGHT_CHAT_DIR": td}, None), ({"GREENLIGHT_CHAT_DIR": td}, {"id": "x"}),
                            ({"GREENLIGHT_CHAT_DIR": td}, {"turn": "../../etc/passwd"})):
            if active:
                (Path(td) / "turn.active").write_text(json.dumps(active))
            with mock.patch.dict(os.environ, env):
                if not env:
                    os.environ.pop("GREENLIGHT_CHAT_DIR", None)
                try:
                    pane.main(["app", "ls"])
                except RuntimeError as e:
                    assert "only Chief" in str(e)
                else:
                    raise AssertionError("asked without a reply running")
    assert app_ui._app_side("claim", "../x") == 2


def test_app_and_on_requests():
    asked: list = []
    def ask(req):
        asked.append(req)
        return {"ok": True, "out": "screen\n", "windows": []} if req["op"] in ("on", "ls") else {"ok": False, "error": "no tab"}
    with mock.patch.object(app_ui, "ask", ask):
        assert _capture_main(["on", "local", "send", "mc-1", "--text", "hi"]) == (0, "screen\n")
        rc, out = _capture_main(["app", "ls"])
        assert rc == 0 and json.loads(out)["windows"] == []
        try:
            _capture_main(["app", "split", "mc-1", "--down"])
        except RuntimeError as e:
            assert str(e) == "no tab"
        else:
            raise AssertionError("a failed request must fail the command")
    assert asked[0] == {"op": "on", "host": "local", "argv": ["send", "mc-1", "--text", "hi"]}
    assert asked[2] == {"op": "split", "arg": "mc-1", "opt": "down"}


def test_events_enqueue_and_drain():
    with tempfile.TemporaryDirectory(prefix="gl-pane-ev-") as td:
        home = Path(td)
        assert pane.drain_events(home=home) == []
        pane.enqueue_event({"op": "split", "target": "mc-1", "session": "mc-2", "direction": "right"}, home=home)
        pane.enqueue_event({"op": "split", "target": "mc-1", "session": "mc-3", "direction": "down"}, home=home)
        ev = pane.drain_events(home=home)
        assert len(ev) == 2
        assert ev[0]["session"] == "mc-2" and ev[1]["direction"] == "down"
        assert ev[0].get("id") and ev[1].get("id") and ev[0]["id"] != ev[1]["id"]
        # drained atomically
        assert pane.drain_events(home=home) == []
        # expired events dropped
        pane.enqueue_event({"op": "split", "target": "mc-1", "session": "mc-old"}, home=home)
        assert pane.drain_events(home=home, now=time.time() + 600) == []


def test_list_panes_and_osc7501():
    with tempfile.TemporaryDirectory(prefix="gl-pane-ls-") as td:
        home = Path(td) / "home"
        real_ws = Path(td) / "real-app"
        real_ws.mkdir()
        link_ws = Path(td) / "link-app"
        link_ws.symlink_to(real_ws)
        osc.save_session_state("mc-aa11", {"status": {"state": "working", "app": "claude"}}, home=home)
        fake_panes = [
            {"handle": "%1", "session": "mc-aa11", "cwd": str(real_ws), "title": "✳ Build", "at": "1700000000", "cmd": "claude"},
            {"handle": "%2", "session": "mc-bb22", "cwd": "/w/other", "title": "zsh", "at": "1700000001", "cmd": "zsh"},
        ]
        with (
            mock.patch.object(ade_basement, "panes", return_value=fake_panes),
            mock.patch.dict(os.environ, {"GREENLIGHT_HOME": str(home), "GREENLIGHT_SESSION": "mc-aa11"}),
        ):
            rows = pane.list_panes(home=home)
            assert len(rows) == 2
            assert rows[0]["current"] is True and rows[0]["state"] == "working" and rows[0]["agent"] == "claude"
            assert rows[1]["current"] is False and rows[1]["state"] == "shell"
            # Symlinked workspace filter matches canonical cwd
            filtered = pane.list_panes(workspace=str(link_ws), home=home)
            assert [r["session"] for r in filtered] == ["mc-aa11"]

            rc, out = _capture_main(["ls", "--json"])
            assert rc == 0 and len(json.loads(out)) == 2
            rc2, out2 = _capture_main(["ls"])
            assert rc2 == 0 and "mc-aa11" in out2


def test_split_send_capture_and_wait():
    with tempfile.TemporaryDirectory(prefix="gl-pane-ops-") as td:
        home = Path(td)
        fake_panes = [
            {"handle": "%1", "session": "mc-cur", "cwd": "/tmp", "title": "✳ Agent", "at": "1700000000", "cmd": "claude"},
            {"handle": "%2", "session": "mc-run", "cwd": "/tmp", "title": "pytest", "at": "1700000000", "cmd": "pytest"},
        ]
        tmux_calls: list[tuple[str, ...]] = []

        def fake_tmux(*args: str) -> str:
            tmux_calls.append(args)
            if args[:1] == ("display-message",):
                return "%5\n"
            if args[:1] == ("capture-pane",):
                return "line 1\nlistening on :3000\n"
            return ""

        with (
            mock.patch.object(ade_basement, "panes", return_value=fake_panes),
            mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
            mock.patch.object(ade_basement, "send") as send_mock,
            mock.patch.dict(os.environ, {"GREENLIGHT_HOME": str(home), "GREENLIGHT_SESSION": "mc-cur"}),
        ):
            res = pane.split_pane(direction="right", cmd=["echo", "hi"], home=home)
            assert res["pane_id"] == "%5" and res["target"] == "mc-cur" and res["direction"] == "right"
            evs = pane.drain_events(home=home)
            assert len(evs) == 1 and evs[0]["op"] == "split" and evs[0]["session"] == res["session"]

            # Invalid explicit --target raises instead of silently falling back
            try:
                pane.split_pane(target="mc-nonexistent", direction="right", home=home)
                raise AssertionError("expected RuntimeError for missing target")
            except RuntimeError:
                pass

            sres = pane.send_pane("mc-cur", "hello", enter=True)
            assert sres["ok"] is True
            send_mock.assert_called_once_with("%1", "hello", True)

            pane.key_pane("mc-cur", ["Down", "C-c", "Enter"])
            assert tmux_calls[-1] == ("send-keys", "-t", "%1", "--", "Down", "C-c", "Enter")
            n = len(tmux_calls)
            for bad in (lambda: pane.key_pane("mc-cur", ["Down", "rm -rf"]), lambda: pane.send_pane("mc-cur", "ls\n")):
                try:
                    bad()
                    raise AssertionError("expected ValueError")
                except ValueError:
                    pass
            assert len(tmux_calls) == n and send_mock.call_count == 1  # neither reached the pane
            rc, out = _capture_main(["key", "mc-cur", "Up", "--json"])
            assert rc == 0 and json.loads(out)["ok"] is True

            cap = pane.capture_pane("mc-cur", lines=50, unwrap=True, ansi=True)
            assert cap["lines"] == 2 and "listening on :3000" in cap["text"]
            assert "-J" in tmux_calls[-1] and "-e" in tmux_calls[-1]

            wpat = pane.wait_pane("mc-cur", want="pattern", pattern=r"listening on :\d+", timeout=2, interval=0.05, home=home)
            assert wpat["matched"] is True and wpat["reason"] == "pattern"

            # Empty / invalid pattern rejected
            for bad_pat in ("", "[unclosed"):
                try:
                    pane.wait_pane("mc-cur", want="pattern", pattern=bad_pat, timeout=1, interval=0.05, home=home)
                    raise AssertionError(f"expected ValueError for pattern {bad_pat!r}")
                except ValueError:
                    pass

            # Non-agent running foreground command is "working", NOT immediately "done"
            wrun = pane.wait_pane("mc-run", want="done", timeout=0.12, interval=0.04, home=home)
            assert wrun["matched"] is False and wrun["reason"] == "timeout"

            osc.save_session_state("mc-cur", {"status": {"state": "blocked", "kind": "question"}}, home=home)
            wblk = pane.wait_pane("mc-cur", want="blocked", timeout=2, interval=0.05, home=home)
            assert wblk["matched"] is True and wblk["state"] == "blocked"
            wwait = pane.wait_pane("mc-cur", want="waiting", timeout=2, interval=0.05, home=home)
            assert wwait["matched"] is True and wwait["reason"] == "waiting"

            osc.save_session_state("mc-cur", {"status": {"state": "done"}}, home=home)
            wdone = pane.wait_pane("mc-cur", want="done", timeout=2, interval=0.05, home=home)
            assert wdone["matched"] is True and wdone["state"] == "done"

            # CLI subcommands
            rc, out = _capture_main(["capture", "mc-cur", "--json"])
            assert rc == 0 and json.loads(out)["session"] == "mc-cur"
            rc, out = _capture_main(["send", "mc-cur", "--text", "ok", "--json"])
            assert rc == 0 and json.loads(out)["ok"] is True
            rc, out = _capture_main(["wait", "mc-cur", "--for", "done", "--timeout", "1", "--json"])
            assert rc == 0 and json.loads(out)["matched"] is True
            rc, out = _capture_main(["split", "--direction", "down", "--json", "--", "echo", "x"])
            assert rc == 0 and json.loads(out)["direction"] == "down"
            rc, out = _capture_main(["new", "--cwd", "/tmp", "--json"])
            assert rc == 0 and json.loads(out)["pane_id"] == "%5"

        # wait --for exit when session disappears
        with mock.patch.object(ade_basement, "panes", return_value=[]):
            wexit = pane.wait_pane("mc-gone", want="exit", timeout=1, interval=0.05, home=home)
            assert wexit["matched"] is True and wexit["reason"] == "exit"


def test_status_and_skill_cli():
    rc, out = _capture_main(["status", "--state", "working", "--app", "claude", "--msg", "Running tests"])
    assert rc == 0 and out.startswith("\x1b]7501;")
    evs, _ = osc.extract_osc_events(out)
    assert evs and evs[0]["state"] == "working" and evs[0]["msg"] == "Running tests"

    rc, out = _capture_main(["skill"])
    assert rc == 0 and "greenlight.py pane" in out

    # Every gl_pane example in prompts/pane-skill.md must parse cleanly with --json before --
    parser = pane._build_parser()
    examples = [line.strip() for line in out.splitlines() if line.strip().startswith("gl_pane ")]
    assert len(examples) >= 6
    for ex in examples:
        argv = shlex.split(ex)[1:]
        ns = parser.parse_args(argv)
        if "--json" in argv:
            assert getattr(ns, "json", False) is True, f"--json not parsed in: {ex}"

    with tempfile.TemporaryDirectory(prefix="gl-skill-home-") as td:
        fake_home = Path(td)
        res = pane.install_skill("all", home_dir=fake_home)
        assert len(res["installed"]) == 3
        for p in res["installed"]:
            assert Path(p).is_file() and "greenlight.py pane" in Path(p).read_text(encoding="utf-8")


def test_wait_for_rc_completion_and_timeout():
    with tempfile.TemporaryDirectory(prefix="gl-rc-") as td:
        done = Path(td) / "done.rc"
        done.write_text("0\n", encoding="utf-8")
        with mock.patch.object(pane, "capture_pane", return_value={"text": "all green\n"}):
            r = pane._wait_for_rc(done, "%1", timeout=1.0)
        assert r["exit_code"] == 0 and r["timed_out"] is False and "all green" in r["output"]

        missing = Path(td) / "never.rc"
        live = [{"handle": "%1", "session": "mc-live"}]
        with (
            mock.patch.object(ade_basement, "panes", return_value=live),
            mock.patch.object(pane, "capture_pane", return_value={"text": "still running"}),
        ):
            r2 = pane._wait_for_rc(missing, "%1", timeout=0.12)
        assert r2["exit_code"] is None and r2["timed_out"] is True

        # Dead pane exits early without waiting for full timeout
        with (
            mock.patch.object(ade_basement, "panes", return_value=[]),
            mock.patch.object(pane, "capture_pane", side_effect=RuntimeError("gone")),
        ):
            r3 = pane._wait_for_rc(missing, "%1", timeout=5.0)
        assert r3["exit_code"] is None and r3["timed_out"] is False and r3["exited"] is True


def test_a_pane_outlives_its_command_in_a_plain_shell(tmp_path):
    """With an empty setup zsh and bash exec the last command, so nothing hands the terminal back to the shell that follows."""
    if not shutil.which("tmux"):
        return
    sock = f"gl-pane-{os.getpid()}"
    env = {"HOME": str(tmp_path), "ZDOTDIR": str(tmp_path)}
    (tmp_path / ".zshrc").touch()  # empty: with no file at all, Debian's zsh stops on its questions for new users
    with mock.patch.object(ade_basement, "TMUX_SOCKET", sock), mock.patch.object(pane, "_attach_recorder_args", return_value=[]):
        try:
            for sh in [x for x in ("/bin/zsh", "/bin/bash") if Path(x).exists()]:
                with mock.patch.dict(os.environ, {**env, "SHELL": sh}):
                    subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)  # the server keeps its first SHELL
                    rc = tmp_path / f"{Path(sh).name}.rc"
                    asked = [pane._spawn_session(str(tmp_path), ["/bin/sh", "-c", "sleep 0.3; echo why it failed; exit 3"], rc_file=rc),
                             pane._spawn_session(str(tmp_path), ["/bin/sleep", "0.3"])]
                    ade_basement._spawn("mc-aaaabbbb", str(tmp_path), "claude", ["/bin/sleep", "0.3"])
                    deadline = time.monotonic() + 20
                    while not (rc.exists() and rc.read_text()) and time.monotonic() < deadline:
                        time.sleep(0.1)
                    time.sleep(2)  # the shell after the command has started, or died
                    live = subprocess.run(["tmux", "-L", sock, "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True).stdout.split()
                    assert rc.read_text() == "3\n" and {x["session"] for x in asked} | {"mc-aaaabbbb"} <= set(live), (sh, live)
                    assert "why it failed" in pane.capture_pane(asked[0]["pane_id"])["text"]
        finally:
            subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def test_vanished_pane_mid_read():
    """A pane that closes between panes() and capture-pane is skipped in list_panes() and reported missing in wait_pane()."""
    with tempfile.TemporaryDirectory(prefix="gl-pane-gone-") as td:
        home = Path(td)
        fake_panes = [
            {"handle": "%1", "session": "mc-gone", "cwd": "/tmp", "title": "✳ Done", "at": "1700000000", "cmd": "claude"},
            {"handle": "%2", "session": "mc-live", "cwd": "/tmp", "title": "⠋ Working", "at": "1700000001", "cmd": "claude"},
        ]

        def gone_tmux(*args: str) -> str:
            if args[:1] == ("capture-pane",):
                raise ade_basement.TargetGone("tmux capture-pane: can't find pane: %1")
            return ""

        with (
            mock.patch.object(ade_basement, "panes", return_value=fake_panes),
            mock.patch.object(ade_basement, "tmux", side_effect=gone_tmux),
        ):
            rows = pane.list_panes(home=home)
            assert [r["session"] for r in rows] == ["mc-live"]
            wdone = pane.wait_pane("mc-gone", want="done", timeout=1, interval=0.05, home=home)
            assert wdone == {"matched": False, "reason": "missing", "state": "missing"}
            wpat = pane.wait_pane("mc-gone", want="pattern", pattern="ok", timeout=1, interval=0.05, home=home)
            assert wpat == {"matched": False, "reason": "missing", "state": "missing"}

        def bad_tmux(*args: str) -> str:
            if args[:1] == ("capture-pane",):
                raise RuntimeError("tmux capture-pane: unknown flag -Z")
            return ""

        with (
            mock.patch.object(ade_basement, "panes", return_value=fake_panes),
            mock.patch.object(ade_basement, "tmux", side_effect=bad_tmux),
        ):
            for call in (
                lambda: pane.list_panes(home=home),
                lambda: pane.wait_pane("mc-gone", want="done", timeout=1, interval=0.05, home=home),
                lambda: pane.wait_pane("mc-gone", want="pattern", pattern="ok", timeout=1, interval=0.05, home=home),
            ):
                try:
                    call()
                    raise AssertionError("expected non-missing tmux error to propagate")
                except RuntimeError as exc:
                    assert "unknown flag" in str(exc)
