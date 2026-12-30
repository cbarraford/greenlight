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

import pytest

TMP = tempfile.mkdtemp(prefix="gl-pane-test-")
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))
os.environ["GREENLIGHT_HOME"] = TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import app_ui  # noqa: E402
import osc  # noqa: E402
import pane  # noqa: E402
import term_bridge  # noqa: E402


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


def _launch_env(tmp_path, monkeypatch, sock, sh):
    """A real tmux server of its own, an empty shell setup, and an "agent" that says it ran, then ends."""
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setattr(ade_basement, "outside", lambda _path: None)
    monkeypatch.setattr(ade_basement, "_wait_trust_prompt", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement.last_agent, "note", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement.harness, "interactive", lambda *_a, **_kw: ["/bin/sh", "-c", "echo ran > ran; sleep 0.5; echo last words"])
    for k, v in {"HOME": str(tmp_path), "ZDOTDIR": str(tmp_path), "SHELL": sh}.items():
        monkeypatch.setenv(k, v)
    (tmp_path / ".zshrc").touch()
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _tmux_out(sock, *args):
    return subprocess.run(["tmux", "-L", sock, *args], capture_output=True, text=True).stdout


@pytest.mark.parametrize("sh", ["/bin/zsh", "/bin/bash"])
def test_a_launched_agent_runs_and_its_tab_outlives_it(tmp_path, monkeypatch, sh):
    """Under `zsh -c`, set -m left the agent's shell stopped before the agent ran, in a tab that looked alive (issue 958)."""
    if not (shutil.which("tmux") and Path(sh).exists()):
        pytest.skip(f"needs tmux and {sh}")
    sock = f"gl-launch-{os.getpid()}"
    ws = _launch_env(tmp_path, monkeypatch, sock, sh)
    try:
        t = ade_basement.launch(str(ws), "claude", "go")["terminal"]
        deadline = time.monotonic() + 20
        while "last words" not in (text := _tmux_out(sock, "capture-pane", "-p", "-t", t["handle"])) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert (ws / "ran").exists() and "last words" in text
        while ade_basement._session_launched(t["session"]) and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(1)  # the shell after the agent has started, or died
        assert t["session"] in _tmux_out(sock, "list-sessions", "-F", "#{session_name}").split()
        assert not ade_basement._session_launched(t["session"]), "the tab is back at a shell of its own"
        assert "no job control" not in _tmux_out(sock, "capture-pane", "-p", "-t", t["handle"])
    finally:
        _tmux_out(sock, "kill-server")


def test_a_command_in_a_new_pane_runs_when_zsh_is_the_shell(tmp_path, monkeypatch):
    """Under `zsh -c`, set -m leaves the command's shell stopped before it runs (issue 958), in pane.py's own launch too."""
    if not (shutil.which("tmux") and Path("/bin/zsh").exists()):
        pytest.skip("needs tmux and /bin/zsh")
    sock = f"gl-zsh-{os.getpid()}"
    ws = _launch_env(tmp_path, monkeypatch, sock, "/bin/zsh")
    try:
        pane._spawn_session(str(ws), ["touch", str(ws / "command")])
        deadline = time.monotonic() + 20
        while not (ws / "command").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (ws / "command").exists()
    finally:
        _tmux_out(sock, "kill-server")


def test_a_startup_file_that_asks_to_update_itself_never_holds_up_a_run(tmp_path, monkeypatch):
    """With an update due, oh-my-zsh and oh-my-bash ask "Would you like to update? [Y/n]" in every new shell: no agent started."""
    if not shutil.which("tmux"):
        pytest.skip("needs tmux")
    sock = f"gl-asks-{os.getpid()}"
    ws = _launch_env(tmp_path, monkeypatch, sock, "/bin/bash")
    monkeypatch.delenv("DISABLE_AUTO_UPDATE", raising=False)
    (tmp_path / ".bash_profile").write_text('[ "$DISABLE_AUTO_UPDATE" = true ] || read -r -n 1 -p "Would you like to update? [Y/n] " x\n')
    runs = [ws / "agent", ws / "command", ws / "tab"]
    try:
        ade_basement._spawn("mc-agent", str(ws), "claude", ["touch", str(runs[0])])
        pane._spawn_session(str(ws), ["touch", str(runs[1])])
        _tmux_out(sock, "new-session", "-d", "-s", "tab", term_bridge._run_shell_cmd("/bin/bash", "$1", f"touch {runs[2]}"))
        deadline = time.monotonic() + 20
        while not all(r.exists() for r in runs) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert [r.name for r in runs if not r.exists()] == []
    finally:
        _tmux_out(sock, "kill-server")


def test_a_hash_in_a_folder_name_is_never_a_tmux_format(tmp_path, monkeypatch):
    """A branch can be called x#(cmd) and Worktrunk names the folder after it: tmux ran the cmd, and #H opened the home folder."""
    if not shutil.which("tmux"):
        pytest.skip("needs tmux")
    sock = f"gl-hash-{os.getpid()}"
    _launch_env(tmp_path, monkeypatch, sock, "/bin/sh")
    monkeypatch.setenv("GL_RAN", str(tmp_path / "job-ran"))
    ws = tmp_path / "fix-#H-#(date>$GL_RAN)"
    ws.mkdir()
    pool = term_bridge.StandbyPool(shutil.which("tmux"), sock, dict(os.environ))
    try:
        subprocess.run(["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "first", "sleep 60"], check=True, timeout=10)
        ade_basement._spawn("mc-agent", str(ws), "claude", ["sleep", "60"])
        ran = pane._spawn_session(str(ws), ["sleep", "60"])["session"]
        pool.warm(str(ws))
        pool.warm_proc.wait(timeout=20)
        # tmux 3.4 opens the right folder but prints its $ as \$
        starts = dict(ln.replace("\\$", "$").split("\t")
                      for ln in _tmux_out(sock, "-u", "list-panes", "-a", "-F", "#{session_name}\t#{pane_start_path}").splitlines())
        assert {starts[s] for s in ("mc-agent", ran, pool.warm_name)} == {str(ws)}
        ade_basement._spawn("mc-agent", str(ws), "claude", ["sleep", "60"], respawn=True)
        assert _tmux_out(sock, "display-message", "-p", "-t", "=mc-agent:", "#{pane_start_path}").strip().replace("\\$", "$") == str(ws)
        time.sleep(0.5)
        assert not (tmp_path / "job-ran").exists(), "tmux ran a command from the folder's name"
    finally:
        _tmux_out(sock, "kill-server")
    bridge = term_bridge.TermBridge(socket=sock, in_fd=0, out_fd=1)
    argv = bridge._build_launch_argv("mc-new", str(ws), "")[0]
    assert argv[argv.index("-c") + 1] == str(ws).replace("#", "##")


@pytest.mark.parametrize("cmd", ["exec sleep 60", "exec /bin/zsh -c 'set -m; /bin/zsh -lic \"sleep 60\"; true'"], ids=["never-ran", "stopped"])
def test_a_launch_whose_shell_never_gets_going_fails_and_closes_its_tab(tmp_path, monkeypatch, cmd):
    if not shutil.which("tmux") or ("zsh" in cmd and not Path("/bin/zsh").exists()):
        pytest.skip("needs tmux, and zsh for a shell that stops")
    sock = f"gl-stuck-{os.getpid()}"
    ws = _launch_env(tmp_path, monkeypatch, sock, "/bin/bash")
    monkeypatch.setattr(ade_basement, "_START_SECS", 1.5)
    noted = []
    monkeypatch.setattr(ade_basement.last_agent, "note", lambda *a, **_kw: noted.append(a))
    monkeypatch.setattr(ade_basement, "_spawn", lambda s, path, *_a, **_kw: ade_basement.tmux(
        "new-session", "-d", "-s", s, "-c", path, "-e", "GREENLIGHT_LAUNCH=1", "/bin/sh", "-c", cmd))
    try:
        _tmux_out(sock, "-f", "/dev/null", "new-session", "-d", "-s", "other", "sleep 60")
        with pytest.raises(RuntimeError, match="claude didn't start"):
            ade_basement.launch(str(ws), "claude", "go")
        assert _tmux_out(sock, "list-sessions", "-F", "#{session_name}").split() == ["other"], "only its own tab is closed"
        assert not noted, "a dead tab is nobody's last agent"
    finally:
        _tmux_out(sock, "kill-server")


def test_an_agent_that_ends_at_once_was_launched(tmp_path, monkeypatch):
    if not shutil.which("tmux"):
        pytest.skip("needs tmux")
    sock = f"gl-quick-{os.getpid()}"
    ws = _launch_env(tmp_path, monkeypatch, sock, "/bin/bash")
    monkeypatch.setattr(ade_basement.harness, "interactive", lambda *_a, **_kw: ["/bin/false"])
    took = ade_basement._took_terminal
    looks = []

    def after_it_ended(handle):  # the first look comes once the tab is back at its own shell
        while not looks and ade_basement._session_launched(session()):
            time.sleep(0.05)
        looks.append(took(handle))
        return False  # as seen between two commands of that shell

    def session():
        return _tmux_out(sock, "list-sessions", "-F", "#{session_name}").strip()

    monkeypatch.setattr(ade_basement, "_took_terminal", after_it_ended)
    try:
        assert ade_basement.launch(str(ws), "claude", "go")["terminal"]["session"] == session() != ""
        assert len(looks) == 1, "no wait for an agent that has come and gone"
    finally:
        _tmux_out(sock, "kill-server")


def test_only_a_late_look_calls_a_launch_stuck(monkeypatch):
    """A tmux that answers slowly must not condemn an agent last seen at its very start, nor may a look that can't tell."""
    clock = [0.0]
    looks = iter([False, True])
    monkeypatch.setattr(ade_basement.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ade_basement.time, "sleep", lambda _s: None)
    monkeypatch.setattr(ade_basement, "_took_terminal", lambda _h: next(looks))

    def slow(_session):
        clock[0] += 60
        return True

    monkeypatch.setattr(ade_basement, "_session_launched", slow)
    assert ade_basement._launch_stuck("mc-1", "%1") is False
    assert next(looks, None) is None, "it looked again"


@pytest.mark.parametrize("ps", [OSError("no ps"), subprocess.CompletedProcess([], 1, "", "")], ids=["no-ps", "no-rows"])
def test_a_look_that_cannot_tell_leaves_the_launch_alone(monkeypatch, ps):
    monkeypatch.setattr(ade_basement, "tmux", lambda *_a: "/dev/pts/9 123\n")
    monkeypatch.setattr(ade_basement.subprocess, "run", mock.Mock(side_effect=[ps]))
    monkeypatch.setattr(ade_basement, "_session_launched", lambda _s: True)
    assert ade_basement._launch_stuck("mc-1", "%1") is False


def test_a_typed_semicolon_reaches_the_pane():
    """tmux takes a `;` at the end of an argument for the end of its own command: it never arrived, and what came after it ran as a tmux command."""
    if not shutil.which("tmux"):
        return
    sock = f"gl-semi-{os.getpid()}"
    with mock.patch.object(ade_basement, "TMUX_SOCKET", sock):
        try:
            subprocess.run(["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "mc-semi", "-x", "80", "-y", "10", "/bin/cat"], check=True)
            for text in ("cd /srv;", "find . -exec ls {} \\;"):
                pane.send_pane("mc-semi", text)
                pane.key_pane("mc-semi", ["Enter"])
            pane.key_pane("mc-semi", ["a", ";", "b", "Enter"])
            deadline = time.monotonic() + 10
            while (seen := pane.capture_pane("mc-semi")["text"].split("\n")).count("a;b") < 2 and time.monotonic() < deadline:
                time.sleep(0.1)
            assert {"cd /srv;", "find . -exec ls {} \\;", "a;b"} <= set(seen), seen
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


def test_gemini_node_panes_list_and_wait():
    """Gemini CLI under `node` reports agent='gemini' and waiting/done/working states; plain `node` stays non-agent."""
    trust_screen = "\n".join([
        " ╭──────────────────────────────────────────────────────────────────────────╮",
        " │ Do you trust the files in this folder?                                   │",
        " │ ● 1. Trust folder (repo)                                                 │",
        " │   2. Don't trust                                                         │",
        " ╰──────────────────────────────────────────────────────────────────────────╯",
    ])
    signin_screen = "\n".join([
        "╭────────────────────────────────────────────────────────────────────────────╮",
        "│ ? Get started                                                              │",
        "│ How would you like to authenticate for this project?                       │",
        "│ ● 1. Sign in with Google                                                   │",
        "│   2. Use Gemini API Key                                                    │",
        "│ (Use Enter to select)                                                      │",
        "│ Terms of Services and Privacy Notice for Gemini CLI                        │",
        "│ https://geminicli.com/docs/resources/tos-privacy/                          │",
        "╰────────────────────────────────────────────────────────────────────────────╯",
    ])
    idle_screen = "╭──────────────────────────────╮\n│ > Type your message          │\n╰──────────────────────────────╯\n"

    with tempfile.TemporaryDirectory(prefix="gl-pane-gemini-") as td:
        home = Path(td)
        fake_panes = [
            {"handle": "%1", "session": "mc-gtrust", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000000", "cmd": "node"},
            {"handle": "%2", "session": "mc-gauth", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000001", "cmd": "node"},
            {"handle": "%3", "session": "mc-gidle", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000002", "cmd": "node"},
            {"handle": "%4", "session": "mc-gwork", "cwd": "/w/repo", "title": "✦  Working… (repo)", "at": "1700000003", "cmd": "node"},
            {"handle": "%5", "session": "mc-vite", "cwd": "/w/repo", "title": "vite", "at": "1700000004", "cmd": "node"},
            {"handle": "%6", "session": "mc-gexited", "cwd": "/w/repo", "title": "✦  Working… (repo)", "at": "1700000005", "cmd": "zsh"},
            {"handle": "%7", "session": "mc-glyph", "cwd": "/w/repo", "title": "◇ Dashboard", "at": "1700000006", "cmd": "node"},
        ]
        screens = {"%1": trust_screen, "%2": signin_screen, "%3": idle_screen, "%4": ""}

        def fake_tmux(*args: str) -> str:
            if args[:1] == ("capture-pane",):
                return screens.get(args[-1], "")
            return ""

        with (
            mock.patch.object(ade_basement, "panes", return_value=fake_panes),
            mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        ):
            by_sess = {r["session"]: (r["agent"], r["state"]) for r in pane.list_panes(home=home)}
            assert by_sess == {
                "mc-gtrust": ("gemini", "waiting"),
                "mc-gauth": ("gemini", "waiting"),
                "mc-gidle": ("gemini", "done"),
                "mc-gwork": ("gemini", "working"),
                "mc-vite": ("", "working"),
                "mc-gexited": ("", "shell"),
                "mc-glyph": ("", "working"),
            }
            wtrust = pane.wait_pane("mc-gtrust", want="waiting", timeout=0.3, interval=0.05, home=home)
            assert wtrust["matched"] is True and wtrust["state"] == "waiting"
            wauth = pane.wait_pane("mc-gauth", want="blocked", timeout=0.3, interval=0.05, home=home)
            assert wauth["matched"] is True and wauth["state"] == "waiting"
            widle = pane.wait_pane("mc-gidle", want="done", timeout=0.3, interval=0.05, home=home)
            assert widle["matched"] is True and widle["state"] == "done"
            wexited = pane.wait_pane("mc-gexited", want="idle", timeout=0.3, interval=0.05, home=home)
            assert wexited["matched"] is True and wexited["state"] == "idle"


def test_gemini_short_pane_trust_and_warned_signin_stay_waiting():
    """Short/clipped Gemini 0.74.1 trust and color-warned sign-in screens stay waiting across resize in pane ls/wait."""
    trust_80x12_noalt = "\n".join([
        " │ These configurations could execute code on your behalf or change the       │",
        " │ ... last 2 lines hidden (Ctrl+O to show) ...                               │",
        " │                                                                            │",
        " │ ● 1. Trust folder (repo)                                                   │",
        " │   2. Trust parent folder (parent)                                          │",
        " │   3. Don't trust                                                           │",
        " │                                                                            │",
        " ╰────────────────────────────────────────────────────────────────────────────╯",
        "   Press Ctrl+O to show more lines",
    ])
    trust_26x12_noalt = "\n".join([
        " │ load its local       │",
        " │ ... last 11 lines h… │",
        " │                      │",
        " │ ● 1. Trust folder (… │",
        " │   2. Trust parent f… │",
        " │   3. Don't trust     │",
        " │                      │",
        " ╰──────────────────────╯",
        "   Press Ctrl+O to sho…",
    ])
    trust_26x12_alt = "\n".join([
        " ╭──────────────────────╮",
        " │ Do you trust the     │",
        " │ files in this        │",
        " │ folder?              │",
        " │                      │",
        " │ Trusting a folder   █│",
        " │ allows Gemini CLI    │",
        " │                      │",
        " │ ● 1. Trust folder (… │",
    ])
    trust_80x25 = "\n".join([
        " ╭────────────────────────────────────────────────────────────────────────────╮",
        " │ Do you trust the files in this folder?                                     │",
        " │ ● 1. Trust folder (repo)                                                   │",
        " │   2. Trust parent folder (parent)                                          │",
        " │   3. Don't trust                                                           │",
        " ╰────────────────────────────────────────────────────────────────────────────╯",
    ])
    signin_26x12_warned = "\n".join([
        "",
        "⚠  Warning: True color",
        "   (24-bit) support not",
        "   detected. Using a",
        "   terminal with true",
        "   color enabled will",
        "   result in a better",
        "   visual experience.",
        "",
        "",
        "╭────────────────────────╮",
        "│                        │",
    ])
    idle_26x12_warned = "\n".join(signin_26x12_warned.splitlines()[:-2])

    with tempfile.TemporaryDirectory(prefix="gl-pane-gemini-short-") as td:
        home = Path(td)
        fake_panes = [
            {"handle": "%1", "session": "mc-t80", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000000", "cmd": "node"},
            {"handle": "%2", "session": "mc-t26", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000001", "cmd": "node"},
            {"handle": "%3", "session": "mc-t26a", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000002", "cmd": "node"},
            {"handle": "%4", "session": "mc-sw26", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000003", "cmd": "node"},
            {"handle": "%5", "session": "mc-iw26", "cwd": "/w/repo", "title": "◇  Ready (repo)", "at": "1700000004", "cmd": "node"},
        ]
        screens = {
            "%1": trust_80x12_noalt,
            "%2": trust_26x12_noalt,
            "%3": trust_26x12_alt,
            "%4": signin_26x12_warned,
            "%5": idle_26x12_warned,
        }

        def fake_tmux(*args: str) -> str:
            if args[:1] == ("capture-pane",):
                return screens.get(args[-1], "")
            return ""

        with (
            mock.patch.object(ade_basement, "panes", return_value=fake_panes),
            mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        ):
            by_sess = {r["session"]: (r["agent"], r["state"]) for r in pane.list_panes(home=home)}
            assert by_sess == {
                "mc-t80": ("gemini", "waiting"),
                "mc-t26": ("gemini", "waiting"),
                "mc-t26a": ("gemini", "waiting"),
                "mc-sw26": ("gemini", "waiting"),
                "mc-iw26": ("gemini", "done"),
            }
            for sess in ("mc-t80", "mc-t26", "mc-t26a", "mc-sw26"):
                ww = pane.wait_pane(sess, want="waiting", timeout=0.6, interval=0.05, home=home)
                assert ww["matched"] is True and ww["state"] == "waiting", sess
                wd = pane.wait_pane(sess, want="done", timeout=0.55, interval=0.1, home=home)
                assert wd["matched"] is False and wd["state"] == "waiting", sess
            # Simulate resize 80x12 -> 80x25 -> 80x12 without answering: never flips to done.
            screens["%1"] = trust_80x25
            assert ade_basement.pane_states(fake_panes)["mc-t80"]["state"] == "waiting"
            screens["%1"] = trust_80x12_noalt
            assert ade_basement.pane_states(fake_panes)["mc-t80"]["state"] == "waiting"
