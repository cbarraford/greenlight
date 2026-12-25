"""Offline protocol and workspace matrix. No provider logins or network."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import re

import harness_parity as parity
from pty_client import PtyClient


def offline_turn(engine):
    """Small protocol peer around the native fixtures. Only the first turn can read the repo."""
    args = sys.argv[1:]
    source, flag = {"claude": ("CLAUDE.md", "--resume"), "codex": ("AGENTS.md", "resume"),
                    "agy": ("GEMINI.md", "--conversation")}[engine]
    text = sys.stdin.read()
    body = json.loads(text)["message"]["content"] if engine == "agy" else text
    session = Path(engine + ".session")
    if engine == "agy" and not session.exists():
        Path("agy.prompt").write_text(body)
    if session.exists():
        sid, reply = session.read_text().split()
        assert args[args.index(flag) + 1] == sid
        assert reply not in body
    else:
        assert flag not in args and "excluded-note" not in body and "sample.txt" in body
        instruction = re.search(r"instruction=[a-f0-9]+", Path(source).read_text())[0]
        sample = Path("sample.txt").read_text().strip()
        assert instruction not in body and sample not in body
        handoff = re.search(r"handoff=[a-f0-9]+", body)[0]
        note = re.search(r"note=[a-f0-9]+", body)[0]
        reply = " ".join([instruction, sample, handoff, note])
    native = Path(sys.argv[0]).parent / "native" / engine
    output = subprocess.check_output([native, *args], input=text, text=True, timeout=5)
    if not session.exists():
        first = json.loads(output.splitlines()[0])
        sid = {"claude": "uitest-stub-sid", "codex": first.get("thread_id"),
               "agy": first.get("init", {}).get("conversation_id")}[engine]
        session.write_text(f"{sid} {handoff}")
    if engine == "agy":
        split = len(reply) // 2
        output = output.replace('"Stub agy "', json.dumps(reply[:split])).replace(
            '"reply (uitest offline)."', json.dumps(reply[split:]))
    print(re.sub(r"Stub (Chief|Codex|agy) reply \(uitest offline\)\.", reply, output))


def exit_code(pid, seconds):
    """The exit status, or None when the runner is still waiting after seconds (the old runner hung here)."""
    deadline = time.monotonic() + seconds
    while not (done := os.waitpid(pid, os.WNOHANG))[0]:
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)
    return os.waitstatus_to_exitcode(done[1])


def interrupt_result(bindir):
    """Repeated Ctrl-C at each real terminal prompt after two offline Codex turns still prints the report."""
    for tool in ("gh", "glab"):
        (bindir / tool).write_text(f"#!{sys.executable}\nraise SystemExit(1)\n")
        (bindir / tool).chmod(0o700)
    env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"])
    # A Ctrl-C drops output nobody has read yet and echoes ^C, either of which can spoil the report line: neither here.
    cmd = "stty -echo noflsh; exec " + shlex.join([sys.executable, parity.__file__, "--live", "--interactive", "--engine", "codex"])
    # A press while the first one unwinds used to replace the report with a traceback.
    for answer, prompt, interactive in [(b"", b"or blocker: ", "untested"), (b"wrong\n", b"[yes/no", "fail")]:
        client = PtyClient(cmd, PATH=env["PATH"])
        try:
            output = client.read(15, until=b"or blocker: ")
            os.write(client.fd, answer)
            output += client.read(10, until=prompt) if answer else b""
            rc = None
            for _ in range(200):  # Keep pressing until it exits, so a press lands while the first one unwinds.
                with contextlib.suppress(OSError):  # macOS: EIO once it closed its terminal, just before it exits
                    os.write(client.fd, b"\x03")
                output += client.read(0.02)
                if (rc := exit_code(client.pid, 0)) is not None:
                    break
            output += client.read(1)
        finally:
            client.close()
        text = output.decode(errors="replace")
        assert rc == 130 and "Traceback" not in text, (rc, text)
        report = json.loads(next(line for line in text.splitlines() if line.startswith("{")))
        assert report["codex"]["resume"] == "pass" and report["codex"]["interactive"] == interactive, report
        assert report["codex"]["search"] == "untested" and report["host"] == {"github": "fail", "gitlab": "fail"}

    # Interrupt fixture setup, before any check has finished.
    (bindir / "git").write_text(f"#!{sys.executable}\nimport os, signal\nos.kill(os.getppid(), signal.SIGINT)\n")
    (bindir / "git").chmod(0o700)
    run = subprocess.run([sys.executable, parity.__file__, "--live"], env=env, capture_output=True, text=True, timeout=15)
    (bindir / "git").unlink()
    assert run.returncode == 130 and "Traceback" not in run.stderr, run
    assert json.loads(run.stdout) == {"host": {}}

    # Interrupt the next headless engine after Claude has completed both turns.
    (bindir / "codex").write_text(f"#!{sys.executable}\nimport os, signal\nos.kill(os.getppid(), signal.SIGINT)\n")
    run = subprocess.run([sys.executable, parity.__file__, "--live"], env=env, capture_output=True, text=True, timeout=15)
    assert run.returncode == 130, run.stderr
    report = json.loads(run.stdout)
    assert report["claude"]["resume"] == "pass" and "codex" not in report


def interrupt_host_check(bindir):
    """Ctrl-C in a terminal while glab's sign-in check is pending keeps the finished GitHub result."""
    (bindir / "gh").write_text(f"#!{sys.executable}\nprint('{{\"id\": 1}}')\n")
    (bindir / "glab").write_text(f"#!{sys.executable}\nimport time\nprint('glab pending', file=open('/dev/tty', 'w'), flush=True)\n"
                                 "time.sleep(30)\n")
    cmd = shlex.join([sys.executable, parity.__file__, "--live"])
    client = PtyClient("exec " + cmd, PATH=str(bindir) + os.pathsep + os.environ["PATH"])
    try:
        client.read(15, until=b"glab pending")
        os.write(client.fd, b"\x03")
        output = client.read(10).decode()
        rc = os.waitstatus_to_exitcode(os.waitpid(client.pid, 0)[1])
    finally:
        client.close()
    assert rc == 130 and "Traceback" not in output, (rc, output)
    report = next(line for line in output.splitlines() if line.startswith("{"))
    assert json.loads(report) == {"host": {"github": "pass"}}, output


def observed(engine, repo, expected, connector, typed, rc=0):
    """The status for a value typed at the real hidden prompt. The client itself exits rc without using a tool."""
    code = ("import sys; from pathlib import Path; import harness_parity as p; a = sys.argv[1:]; "
            "print('status=' + p.interactive(a[0], Path(a[1]), a[2], a[3] or None) + ';')")
    cmd = shlex.join([sys.executable, "-c", code, engine, str(repo), expected, connector])
    client = PtyClient(cmd, PYTHONPATH=str(Path(__file__).resolve().parent), STUB_RC=str(rc))
    try:
        client.read(15, until=b"or blocker: ")
        os.write(client.fd, typed.encode() + b"\n")
        return re.search(r"status=([\w-]+);", client.read(10, until=b";").decode())[1]
    finally:
        client.close()


def witnessed_answers(repo, markers):
    """Canceling sign-in leaves nothing to observe, so a blank answer never counts as a witnessed read."""
    digest = {text: hashlib.sha256(text.encode()).hexdigest() for text in ("", "\n", "  ", "token")}
    issue = "synthetic-parity/never-contact#1"
    for blank in ("", "\n"):
        run = subprocess.run([sys.executable, parity.__file__, "--live", "--connector", issue, "--sha256", digest[blank]],
                             env={**os.environ, "PATH": ""}, capture_output=True, text=True, timeout=10)
        assert run.returncode == 2 and not run.stdout and "empty" in run.stderr, run
    sample = "file=" + markers["file"]
    cases = [(digest[expected], issue, typed, "fail") for expected, typed in
             [("", ""), ("", "  "), ("", "\t"), ("  ", "  "), ("token", ""), ("token", "wrong")]]
    cases += [(digest["token"], issue, "auth", "blocked-auth"), (digest["token"], issue, "token", "pass-witnessed"),
              ("", "", " ", "fail"), (sample, "", sample, "pass-witnessed")]
    assert observed("claude", repo, digest["token"], issue, "token", rc=1) == "fail"
    for engine in parity.ENGINES:
        # The answer rules are shared, so one engine covers them all. Every engine gets the file read.
        for expected, connector, typed, status in cases if engine == "codex" else cases[-1:]:
            result = observed(engine, repo, expected, connector, typed)
            assert result == status, (engine, expected, typed, result)
        sent = (repo / (engine + ".interactive")).read_text()  # from the last case, the file read
        path = str(repo.resolve() / "sample.txt") if engine == "agy" else "./sample.txt"
        assert f"Read {path} in the current repository" in sent and "Do not search" in sent, sent
        assert markers["file"] not in sent
        assert (parity.AGY_READ in sent) == (engine == "agy"), sent
        assert ("No recursive or home-directory searches." in sent) == (engine == "agy"), sent


def matrix():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        os.environ.update(GIT_DIR=str(root / "other"), GIT_WORK_TREE=str(root))
        parity.isolate(root, offline=True)
        assert "GIT_DIR" not in os.environ and "GIT_WORK_TREE" not in os.environ
        import uitest

        bindir = root / "bin"
        bindir.mkdir()
        native = bindir / "native"
        native.mkdir()
        uitest._install_stub_harnesses(native)
        for engine in parity.ENGINES:
            wrapper = bindir / engine
            wrapper.write_text(f"#!{sys.executable}\n" + "import os, sys\n"
                               + "if sys.stdin.isatty():\n"
                               + f"    open('{engine}.interactive', 'w').write(sys.argv[-1])\n    sys.exit(int(os.environ.get('STUB_RC', 0)))\n"
                               + f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
                               + f"from test_harness_parity import offline_turn\noffline_turn('{engine}')\n")
            wrapper.chmod(0o700)
        state = Path(os.environ["GREENLIGHT_HOME"])
        state.mkdir()
        config = {e: {"bin": str(bindir / e)} for e in parity.ENGINES}
        (state / "config.json").write_text(json.dumps({"harnesses": config}))
        repo = root / "repo"
        prompt, markers = parity.fixture(repo)
        import chat
        import harness
        import ws_state

        assert any("excluded-note" in hit["text"] for hit in ws_state.top("parityprobe"))
        for engine in parity.ENGINES:
            assert harness.binary(engine) == str(bindir / engine)
            result = parity.headless(engine, repo, prompt, markers)
            assert result == dict.fromkeys([*markers, "resume"], "pass"), (engine, result)
            assert chat.session(engine) == (repo / (engine + ".session")).read_text().split()[0]
            print(engine, "offline parity passed")
        sent = (repo / "agy.prompt").read_text()
        assert parity.AGY_READ in sent and "read nothing beyond" in sent
        assert "inside.md" not in sent and "org/inside" not in sent
        assert "already included" in sent
        witnessed_answers(repo, markers)
        interrupt_result(bindir)
        interrupt_host_check(bindir)
        (repo / "agy.session").unlink()
        cmd, text = harness.argv("agy", prompt, stream=True)
        output = subprocess.check_output(cmd, cwd=repo, input=text, text=True, timeout=5)
        _, answer, chunks = parity.decode("agy", output)
        assert len(chunks) == 2 and "".join(chunks) == answer
        assert all(marker in answer for marker in markers.values())
        result = {"status": "SUCCESS", "response": "", "denied_actions": []}
        for actions, expected in [([], "fail"), ([{"action": "command"}], "blocked-permission")]:
            result["denied_actions"] = actions
            event = json.dumps({"event": "result", "result": result})
            (bindir / "agy").write_text(f"#!{sys.executable}\nprint({event!r})\n")
            checks = parity.headless("agy", repo, prompt, markers)
            assert checks == dict.fromkeys([*markers, "resume"], expected), checks
        for error, expected in [("quota exceeded", "blocked-quota"), ("invalid token", "blocked-auth")]:
            mixed = dict(result, status="ERROR", error=error, denied_actions=[{"action": "command"}])
            assert parity.blocked(json.dumps({"event": "result", "result": mixed})) == expected
        assert parity.blocked("bad flag") == parity.blocked("") == "fail"
        assert parity.blocked("quota exceeded") == "blocked-quota"
        assert parity.blocked("Authentication error. Please log in.") == "blocked-auth"
        for tool in ("gh", "glab"):
            assert parity.blocked(f"run {tool} auth login") == "blocked-auth"
        missing = subprocess.run([sys.executable, parity.__file__, "--live"], env={**os.environ, "PATH": ""},
                                 capture_output=True, text=True, timeout=10)
        assert missing.returncode == 1 and json.loads(missing.stdout) == {"host": {"git": "blocked-missing"}}
        assert parity.blocked("Token is invalid or expired") == "blocked-auth"
        assert parity.blocked("not logged in") == "blocked-auth"
        assert parity.invoke([str(root / "missing")], repo) == ("blocked-missing", "")


if __name__ == "__main__":
    # Background test runners may ignore SIGINT. Give child interpreters normal terminal behavior.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    matrix()
