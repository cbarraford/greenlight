"""Tests for chat.py's detached turns: a turn outlives the `send` (and the app or ssh) that started it, and `follow` picks it up."""
import errno
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

import chat

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
TID = "0123456789abcdef0123456789abcdef"


@pytest.fixture()
def turns(gl_home):
    d = Path(chat.DIR) / chat.TURNS
    d.mkdir(parents=True)
    return d


def write(tid, *lines, meta=None, raw=""):
    log, m, _ = chat.turn_paths(tid)
    Path(log).write_text("".join(json.dumps(x) + "\n" for x in lines) + raw)
    if meta is not None:
        Path(m).write_text(json.dumps(meta))
    return log


def followed(tid, capsys, **kw):
    rc = chat.follow(tid, poll=0.01, **kw)
    return rc, [json.loads(x) for x in capsys.readouterr().out.splitlines()]


def test_follow_streams_a_finished_turn_from_its_first_event(turns, capsys):
    write(TID, {"e": "start"}, {"e": "text", "delta": "hi"}, {"e": "done", "ok": True, "text": "hi"}, chat.END)
    rc, out = followed(TID, capsys)
    assert rc == 0 and [e["e"] for e in out] == ["start", "text", "done"]  # END itself never reaches the app


def test_follow_waits_for_a_half_written_line_and_a_running_runner(turns, capsys):
    log = write(TID, {"e": "start"}, raw='{"e": "te')
    alive = iter([True, True, False])
    def later(_):
        with open(log, "a") as fh:
            fh.write('xt", "delta": "x"}\n' + json.dumps({"e": "done", "ok": True, "text": "x"}) + "\n" + json.dumps(chat.END) + "\n")
        return next(alive)
    with mock.patch.object(chat, "runner_alive", side_effect=later):
        rc, out = followed(TID, capsys)
    assert rc == 0 and [e["e"] for e in out] == ["start", "text", "done"]


def test_a_turn_whose_runner_died_without_a_reply_gets_one(turns, capsys):
    write(TID, {"e": "start"}, "not json", meta={"pid": 1, "birth": "gone"})  # a bad line is skipped
    with mock.patch.object(chat.auto, "process_start", return_value="other"):
        rc, out = followed(TID, capsys)
    assert rc == 0 and out[-1]["e"] == "done" and out[-1]["ok"] is False and "stopped" in out[-1]["text"]


def test_an_end_without_done_also_gets_a_failed_reply(turns, capsys):
    write(TID, {"e": "start"}, chat.END)  # the runner crashed in the turn: its finally still wrote END
    rc, out = followed(TID, capsys)
    assert rc == 0 and [e["e"] for e in out] == ["start", "done"] and out[-1]["ok"] is False


@pytest.mark.parametrize("tid", [TID, "../../etc/passwd", "", "ABC"])
def test_follow_of_an_unknown_or_bad_id_is_3(turns, tid):
    assert chat.follow(tid) == 3


def test_turn_paths_and_startup_grace_match_fast_entry(turns):
    assert chat.turn_paths(TID) == tuple(str(turns / (TID + ext)) for ext in (".jsonl", ".json", ".in"))
    assert chat.TURN_GRACE == chat._cc_fast.TURN_GRACE == 10


def test_runner_alive_by_identity_and_a_grace_period_before_it(turns):
    log = write(TID)
    assert chat.runner_alive(TID)  # just started: no identity on file yet
    os.utime(log, (time.time() - chat.TURN_GRACE - 1,) * 2)
    assert not chat.runner_alive(TID)
    write(TID, meta={"pid": os.getpid(), "birth": chat.auto.process_start(os.getpid())})
    assert chat.runner_alive(TID)
    write(TID, meta={"pid": os.getpid(), "birth": "reused-pid"})
    assert not chat.runner_alive(TID)


def test_start_turn_detaches_the_runner_and_keeps_the_message_private(turns):
    with mock.patch.object(chat.subprocess, "Popen", return_value=mock.Mock(pid=4242)) as popen, \
         mock.patch.object(chat.auto, "process_start", return_value="b1"):
        tid, _ = chat.start_turn(["send", "--model", "claude"], "the message")
    argv, kw = popen.call_args.args[0], popen.call_args.kwargs
    assert argv[1:] == [os.path.realpath(chat.__file__), "_run", tid, "send", "--model", "claude"]
    assert kw["start_new_session"] is True and kw["stdin"] is subprocess.DEVNULL
    assert isinstance(kw["stderr"], int) and kw["stderr"] != subprocess.DEVNULL
    log, meta, inp = chat.turn_paths(tid)
    err = chat.turn_err_path(tid)
    assert Path(inp).read_text() == "the message"
    assert all(stat.S_IMODE(os.stat(f).st_mode) == 0o600 for f in (log, meta, inp, err))
    assert stat.S_IMODE(os.stat(turns).st_mode) == 0o700
    assert json.loads(Path(meta).read_text()) == {"pid": 4242, "birth": "b1"}


def test_run_turn_reads_then_deletes_the_message_and_always_ends(turns, capsys):
    inp = chat.turn_paths(TID)[2]
    Path(inp).write_text("hello")
    seen = {}
    def fake(args):
        seen["args"], seen["stdin"] = args, sys.stdin.read()
        raise RuntimeError("boom")
    with mock.patch.object(chat, "dispatch", side_effect=fake), mock.patch.object(chat.signal, "signal") as sig, \
         pytest.raises(RuntimeError):
        chat.run_turn(TID, ["send"])
    assert seen == {"args": ["send"], "stdin": "hello"} and not os.path.exists(inp)
    assert sig.call_args.args == (signal.SIGHUP, signal.SIG_IGN)
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == chat.END


def test_prune_keeps_live_and_recent_turns(turns):
    old = time.time() - chat.TURN_KEEP - 60
    for tid, meta in (("a" * 32, {"pid": 1, "birth": "dead"}), ("b" * 32, {"pid": 1, "birth": "live"}), ("c" * 32, {"pid": 1, "birth": "dead"})):
        for f in (*chat.turn_paths(tid)[:2], chat.turn_err_path(tid)):
            Path(f).write_text(json.dumps(meta))
        if tid == "a" * 32:
            Path(chat.turn_full_path(tid)).write_text("")
        if tid != "c" * 32:
            os.utime(chat.turn_paths(tid)[0], (old, old))
    with mock.patch.object(chat.auto, "process_start", return_value="live"):
        assert chat.prune_turns() == ["a" * 32]
        assert sorted(chat.prune_turns(everything=True)) == ["c" * 32]  # Clear: every finished one, however new
    assert sorted(p.name for p in turns.iterdir()) == ["b" * 32 + ".err", "b" * 32 + ".json", "b" * 32 + ".jsonl"]


@pytest.mark.parametrize("cmd", sorted(chat.QUICK))
def test_quick_commands_answer_inline(gl_home, monkeypatch, cmd):
    monkeypatch.setattr(sys, "argv", ["chat.py", cmd])
    with mock.patch.object(chat, "dispatch") as d, mock.patch.object(chat, "start_turn") as st:
        chat.main()
    assert d.call_args.args == ([cmd],) and not st.called


@pytest.mark.parametrize("argv,stdin", [(["send", "--model", "m"], "msg"), (["compact"], ""), ([], "msg")])
def test_turns_start_detached_print_their_id_then_follow(gl_home, monkeypatch, capsys, argv, stdin):
    monkeypatch.setattr(sys, "argv", ["chat.py", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO("msg"))
    with mock.patch.object(chat, "start_turn", return_value=(TID, "proc")) as st, mock.patch.object(chat, "follow", return_value=0) as fo, \
         pytest.raises(SystemExit) as e:
        chat.main()
    assert st.call_args.args == (argv, stdin) and fo.call_args == mock.call(TID, child="proc") and e.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"e": "turn", "id": TID}


def test_clear_deletes_finished_turns(gl_home, turns, monkeypatch):
    write(TID, {"e": "done"}, chat.END, meta={"pid": 1, "birth": "dead"})
    monkeypatch.setattr(sys, "argv", ["chat.py", "new"])
    chat.main()
    assert not any(turns.iterdir())


def test_a_turn_outlives_its_killed_send_and_follow_gets_the_reply(gl_home, tmp_path):
    """The real thing: the app quits (its send is killed) mid-turn, and after relaunch `follow` brings the reply."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text("#!" + sys.executable + "\nimport json, sys, time\nsys.stdin.read()\n"
                    "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-1'}), flush=True)\ntime.sleep(2)\n"
                    "print(json.dumps({'type': 'result', 'result': 'survived', 'is_error': False, 'session_id': 's-1'}), flush=True)\n")
    fake.chmod(0o755)
    env = os.environ | {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CHAT_DIR": str(tmp_path / "chat")}
    send = subprocess.Popen([sys.executable, str(SCRIPTS / "chat.py"), "send", "--model", "claude"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, env=env)
    send.stdin.write("hello")
    send.stdin.close()
    tid = json.loads(send.stdout.readline())["id"]
    send.terminate()  # what applicationWillTerminate does to the app's ssh
    send.wait(10)
    out = subprocess.run([sys.executable, str(SCRIPTS / "chat.py"), "follow", tid], capture_output=True, text=True, env=env, timeout=60)
    done = [json.loads(x) for x in out.stdout.splitlines()][-1]
    assert out.returncode == 0 and done["e"] == "done" and done["ok"] is True and done["text"] == "survived"


def test_a_runner_killed_while_its_own_send_follows_is_reaped_and_gets_a_reply(turns, capsys, tmp_path):
    """send is the runner's parent: a SIGKILLed runner stays its zombie (same pid, same start time) until reaped."""
    stub = tmp_path / "runner.py"
    stub.write_text("import json, time\nprint(json.dumps({'e': 'start'}), flush=True)\ntime.sleep(60)\n")
    with mock.patch.object(chat, "__file__", str(stub)):
        tid, child = chat.start_turn([], "hi")
    pid = json.loads(Path(chat.turn_paths(tid)[1]).read_text())["pid"]
    deadline = time.time() + 10
    while not Path(chat.turn_paths(tid)[0]).read_text() and time.time() < deadline:
        time.sleep(0.02)
    os.kill(pid, signal.SIGKILL)
    got = {}
    t = threading.Thread(target=lambda: got.update(rc=chat.follow(tid, poll=0.01, child=child)), daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive(), "follow kept waiting on its dead runner's zombie"
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert got["rc"] == 0 and [e["e"] for e in out] == ["start", "done"] and out[-1]["ok"] is False and "stopped" in out[-1]["text"]


def test_a_runner_without_a_start_time_is_judged_by_its_pid(turns):
    write(TID, meta={"pid": os.getpid(), "birth": None})  # ps failed when it started: alive while the pid is
    assert chat.runner_alive(TID)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    write(TID, meta={"pid": proc.pid, "birth": None})
    assert not chat.runner_alive(TID)


@pytest.mark.parametrize("cleared", [True, False])
def test_a_turn_cleared_after_send_started_it_never_runs(gl_home, turns, capsys, monkeypatch, cleared):
    """The check is inside turn()'s reservation lock: no Clear can land between it and the reservation."""
    monkeypatch.setenv(chat.TURN_GEN, chat.generation_unlocked())
    if cleared:
        with chat.scope_lock():
            chat.rotate_generation_unlocked()  # Clear, after send started the runner
    with mock.patch.object(chat, "_turn_owned", return_value=None) as owned:
        chat.turn("old request", "claude", None)
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert owned.called is not cleared and chat.TURN_GEN not in os.environ  # the harness it starts doesn't inherit it
    assert (out[:1] == [{"e": "done", "ok": False, "text": "Cleared before it started.", "context": 0, "window": None, "ms": None}]) is cleared


@pytest.mark.parametrize("when", ["before", "after", "second"])
def test_a_turn_stopped_while_it_starts_never_runs(gl_home, turns, capsys, monkeypatch, when):
    if when in {"before", "second"}:
        chat.stop_chat()  # an earlier Stop is not about this one
    with mock.patch.object(chat.subprocess, "Popen", return_value=mock.Mock(pid=4242)) as popen, mock.patch.object(chat.auto, "process_start", return_value="b1"):
        chat.start_turn(["send"], "m")
    key = chat._cc_fast.TURN_STOP
    monkeypatch.setenv(key, popen.call_args.kwargs["env"][key])
    if when in {"after", "second"}:
        chat.stop_chat()
    with mock.patch.object(chat, "_turn_owned", return_value=None) as owned:
        chat.turn("hello", "claude", None)
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    stopped = when in {"after", "second"}
    assert owned.called is (not stopped) and key not in os.environ
    assert (out[:1] == [{"e": "done", "ok": False, "text": "Stopped", "context": 0, "window": None, "ms": None}]) is stopped


def test_stop_during_start_turn_preparation_still_stops_it(gl_home, turns, capsys, monkeypatch):
    """A Stop arriving while start_turn prunes still invalidates the starting turn."""
    chat.stop_chat()
    pre_stop = chat._cc_fast.last_stop(chat.DIR)
    with mock.patch.object(chat, "prune_turns", side_effect=chat.stop_chat), \
         mock.patch.object(chat.subprocess, "Popen", return_value=mock.Mock(pid=4242)) as popen, \
         mock.patch.object(chat.auto, "process_start", return_value="b1"):
        chat.start_turn(["send"], "m")
    key = chat._cc_fast.TURN_STOP
    assert popen.call_args.kwargs["env"][key] == pre_stop
    assert chat._cc_fast.last_stop(chat.DIR) != pre_stop
    monkeypatch.setenv(key, popen.call_args.kwargs["env"][key])
    with mock.patch.object(chat, "_turn_owned", return_value=None) as owned:
        chat.turn("hello", "claude", None)
    assert not owned.called
    assert [json.loads(x) for x in capsys.readouterr().out.splitlines()][:1] == [
        {"e": "done", "ok": False, "text": "Stopped", "context": 0, "window": None, "ms": None}
    ]


def test_stop_during_main_stdin_read_still_stops_it(gl_home, turns, monkeypatch):
    """A Stop arriving while main() reads stdin still gives the runner the pre-Stop marker."""
    chat.stop_chat()
    pre_stop = chat._cc_fast.last_stop(chat.DIR)

    class _SlowStdin:
        def read(self):
            chat.stop_chat()
            return "hello"

    monkeypatch.setattr(sys, "argv", ["chat.py", "send"])
    monkeypatch.setattr(sys, "stdin", _SlowStdin())
    with mock.patch.object(chat.subprocess, "Popen", return_value=mock.Mock(pid=4242)) as popen, \
         mock.patch.object(chat.auto, "process_start", return_value="b1"), \
         mock.patch.object(chat, "follow", return_value=0), \
         pytest.raises(SystemExit):
        chat.main()
    key = chat._cc_fast.TURN_STOP
    assert popen.call_args.kwargs["env"][key] == pre_stop
    assert chat._cc_fast.last_stop(chat.DIR) != pre_stop


@pytest.mark.parametrize("active_exists,fail_all_writes", [(True, False), (True, True), (False, False)])
def test_stop_chat_cancels_running_turn_before_surfacing_last_stop_write_failure(gl_home, turns, active_exists, fail_all_writes):
    """A full disk or last.stop write failure still runs live cancellation, then raises so an unregistered turn's failure is not silent."""
    active_path = Path(chat.DIR) / chat.ACTIVE_TURN
    if active_exists:
        active_path.write_text(json.dumps({"pid": 4242, "birth": "b1", "cancelled": False}))
    real_write = chat._write_private

    def flaky_write(path, text):
        if fail_all_writes or os.path.basename(path) == chat._cc_fast.LAST_STOP:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(path, text)

    with mock.patch.object(chat, "_write_private", side_effect=flaky_write), \
         mock.patch.object(chat, "cancel_running_unlocked") as cancel, \
         mock.patch.object(chat._cc_warm, "reset") as warm_reset, \
         pytest.raises(OSError):
        chat.stop_chat()
    assert cancel.called and warm_reset.call_args == mock.call(chat.DIR)
    if active_exists:
        assert json.loads(active_path.read_text())["cancelled"] is (not fail_all_writes)


def test_start_turn_passes_the_conversation_generation_to_its_runner(turns):
    proc = mock.Mock(pid=4242)
    with mock.patch.object(chat.subprocess, "Popen", return_value=proc) as popen, \
         mock.patch.object(chat.auto, "process_start", return_value="b1"):
        _, child = chat.start_turn(["send"], "m")
    assert popen.call_args.kwargs["env"][chat.TURN_GEN] == chat.generation_unlocked() and child is proc


def test_a_running_reply_can_find_its_own_log_for_app_requests(turns, monkeypatch, capsys):
    """What Chief's `pane.py app …` runs with: the env the harness gets, and turn.active naming the turn the runner started."""
    import app_ui
    logs = []
    Path(chat.turn_paths(TID)[2]).write_text("hi")

    def run(cmd, engine, text, norm, **kw):
        with mock.patch.dict(os.environ, chat.TURN["run_env"]):
            logs.append(app_ui._turn_log())
        norm.reply, norm.pending_done = "ok", {"e": "done", "ok": True, "text": "ok"}
        return "s1", None

    monkeypatch.setattr(chat, "run", run)
    monkeypatch.setattr(chat, "RUN_TID", None)
    monkeypatch.setattr(chat, "TURN", {})
    monkeypatch.setattr(chat, "dispatch", lambda args: chat.turn("hi", "codex", None, fallbacks=[]))
    monkeypatch.setattr(chat.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sys, "stdin", sys.stdin)
    chat.run_turn(TID, [])
    capsys.readouterr()
    assert [os.path.realpath(x) for x in logs] == [os.path.realpath(chat.turn_paths(TID)[0])]
    monkeypatch.setenv("GREENLIGHT_CHAT_DIR", chat.DIR)
    with pytest.raises(RuntimeError, match="only Chief"):
        app_ui._turn_log()  # the reply is over


def test_runner_enospc_after_turn_start_reports_disk_full_not_stopped(gl_home, tmp_path):
    """#1129: runner stderr is captured so a disk filling after turn start reports disk full on live send and follow."""
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    # A real runner script that simulates ENOSPC inside chat.py _run after start_turn/maybe_run_fast launched it.
    runner = tmp_path / "enospc_chat.py"
    runner.write_text(
        f"#!{sys.executable}\n"
        "import errno, os, sys\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "from chat_core import fast_entry\n"
        "if sys.argv[1:2] != ['_run']:\n"
        "    rc = fast_entry.maybe_run_fast(os.path.realpath(__file__), sys.argv[1:])\n"
        "    sys.exit(0 if rc is None else rc)\n"
        "import chat, diag\n"
        "diag.install('chat')\n"
        "real_write = chat._write_private\n"
        "def full(path, text):\n"
        "    if os.path.basename(path) == chat.ACTIVE_TURN:\n"
        "        raise OSError(errno.ENOSPC, 'No space left on device', path)\n"
        "    return real_write(path, text)\n"
        "chat._write_private = full\n"
        "chat.main()\n"
    )
    env = os.environ | {"GREENLIGHT_HOME": str(tmp_path), "CHAT_DIR": str(chat_dir)}
    send = subprocess.run([sys.executable, str(runner), "send", "--model", "claude"],
                          input="hello", capture_output=True, text=True, env=env, timeout=60)
    lines = [json.loads(x) for x in send.stdout.splitlines()]
    assert send.returncode == 0 and lines[0]["e"] == "turn", send
    assert lines[-1]["e"] == "done" and lines[-1]["ok"] is False
    assert lines[-1]["text"] == chat._cc_fast.DISK_FULL_TEXT and "stopped before it finished" not in lines[-1]["text"]
    tid = lines[0]["id"]
    err_file = chat_dir / chat.TURNS / f"{tid}.err"
    assert err_file.exists() and "No space left on device" in err_file.read_text()
    # A subsequent `follow` (e.g. after app restart) also reports disk full from the captured .err file.
    followed_run = subprocess.run([sys.executable, str(SCRIPTS / "chat.py"), "follow", tid],
                                  capture_output=True, text=True, env=env, timeout=60)
    flines = [json.loads(x) for x in followed_run.stdout.splitlines()]
    assert followed_run.returncode == 0 and flines[-1]["text"] == chat._cc_fast.DISK_FULL_TEXT


def test_runner_enospc_with_unwritable_stdio_exits_74_and_marks_follow(gl_home, tmp_path):
    """#1129: on a 0-free-byte disk where stdout/stderr both hit ENOSPC, real `_run` exits 74 (not CPython 120) and marks `.full` for follow."""
    chat_dir = tmp_path / "chat"
    turns_dir = chat_dir / chat.TURNS
    turns_dir.mkdir(parents=True)
    tid = "f" * 32
    (turns_dir / f"{tid}.jsonl").write_text("")
    (turns_dir / f"{tid}.err").write_text("")
    (turns_dir / f"{tid}.in").write_text("hello")
    (turns_dir / f"{tid}.json").write_text(json.dumps({"pid": 1, "birth": "dead"}))
    runner = tmp_path / "zero_free_run.py"
    runner.write_text(
        f"#!{sys.executable}\n"
        "import errno, os, sys\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "import chat, diag\n"
        "diag.install('chat')\n"
        "real_write = chat._write_private\n"
        "def full(path, text):\n"
        "    if os.path.basename(path) == chat.ACTIVE_TURN:\n"
        "        raise OSError(errno.ENOSPC, 'No space left on device', path)\n"
        "    return real_write(path, text)\n"
        "chat._write_private = full\n"
        "chat.main()\n"
    )
    env = os.environ | {"GREENLIGHT_HOME": str(tmp_path), "CHAT_DIR": str(chat_dir)}
    sink = "/dev/full" if os.path.exists("/dev/full") else os.devnull
    with open(sink, "wb") as sink_fh:
        proc = subprocess.Popen(
            [sys.executable, str(runner), "_run", tid, "send", "--model", "claude"],
            stdin=subprocess.DEVNULL,
            stdout=sink_fh,
            stderr=sink_fh,
            env=env,
        )
        rc = proc.wait(timeout=60)
    # Must be 74 (not CPython's 120 shutdown-flush error) and have renamed empty .err -> .full for subsequent `follow`.
    assert rc == chat._cc_fast.DISK_FULL_RC
    assert (turns_dir / f"{tid}.full").exists() and not (turns_dir / f"{tid}.err").exists()
    # A separate `follow` (with child=None, e.g. after app restart) reports disk full from the 0-byte `.full` marker.
    followed_run = subprocess.run([sys.executable, str(SCRIPTS / "chat.py"), "follow", tid],
                                  capture_output=True, text=True, env=env, timeout=60)
    flines = [json.loads(x) for x in followed_run.stdout.splitlines()]
    assert followed_run.returncode == 0 and flines[-1]["text"] == chat._cc_fast.DISK_FULL_TEXT
    # Even without `.full` (e.g. CoW FS where rename also failed), live `send` still reports disk full via `child` rc == 74.
    (turns_dir / f"{tid}.full").unlink()
    assert chat._cc_fast.ended_text(str(chat_dir), tid, child=proc) == chat._cc_fast.DISK_FULL_TEXT
    # And ended_text waits briefly when child has not exited yet.
    waited = mock.Mock()
    waited.wait.return_value = chat._cc_fast.DISK_FULL_RC
    assert chat._cc_fast.ended_text(str(chat_dir), tid, child=waited) == chat._cc_fast.DISK_FULL_TEXT


def test_run_turn_marks_full_before_printing_end_for_concurrent_follow(turns, monkeypatch):
    """#1129: `.err -> .full` rename happens before `END` is flushed so a concurrent `follow` (child=None) never races."""
    log, _, inp = chat.turn_paths(TID)
    Path(log).write_text("")
    Path(chat.turn_err_path(TID)).write_text("")
    Path(inp).write_text("hello")
    seen_when_end_printed = []

    class _SpyStdout:
        def write(self, s):
            if '"end"' in s:
                seen_when_end_printed.append((
                    os.path.exists(chat.turn_full_path(TID)),
                    chat._cc_fast.ended_text(chat.DIR, TID, child=None),
                ))
            return len(s)

        def flush(self):
            pass

    class _FullStderr:
        def write(self, _s):
            raise OSError(errno.ENOSPC, "No space left on device")

        def flush(self):
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(chat, "RUN_TID", None)
    monkeypatch.setattr(sys, "stdin", sys.stdin)
    monkeypatch.setattr(sys, "stdout", _SpyStdout())
    monkeypatch.setattr(sys, "stderr", _FullStderr())
    with mock.patch.object(chat, "dispatch", side_effect=OSError(errno.ENOSPC, "No space left on device")), \
         mock.patch.object(chat.signal, "signal"), pytest.raises(OSError):
        chat.run_turn(TID, ["send"])
    assert seen_when_end_printed == [(True, chat._cc_fast.DISK_FULL_TEXT)]


def test_runner_non_disk_crash_captures_stderr_and_still_reports_stopped(turns, capsys, tmp_path):
    """#1129: non-disk crashes still capture runner stderr in .err and report the standard stopped message."""
    stub = tmp_path / "boom_runner.py"
    stub.write_text("import sys\nsys.stderr.write('RuntimeError: boom\\n')\nsys.exit(1)\n")
    with mock.patch.object(chat, "__file__", str(stub)):
        tid, child = chat.start_turn([], "hi")
    rc, out = followed(tid, capsys, child=child)
    assert rc == 0 and out[-1]["ok"] is False and out[-1]["text"] == chat._cc_fast.ENDED_TEXT
    assert "RuntimeError: boom" in Path(chat.turn_err_path(tid)).read_text()
    # Oversized .err files read the tail so a noisy runner before an ENOSPC crash still classifies as disk_full.
    Path(chat.turn_err_path(tid)).write_text("x" * (chat._cc_fast.ERR_READ_LIMIT + 1024) + "\nOSError: [Errno 28] No space left on device\n")
    assert chat._cc_fast.ended_text(chat.DIR, tid) == chat._cc_fast.DISK_FULL_TEXT
