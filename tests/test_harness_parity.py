"""Offline protocol and workspace matrix. No provider logins or network."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import re

import harness_parity as parity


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


def interrupt_result(bindir):
    """Interrupt the real hidden prompt after two offline Codex turns."""
    for tool in ("gh", "glab"):
        (bindir / tool).write_text(f"#!{sys.executable}\nraise SystemExit(1)\n")
        (bindir / tool).chmod(0o700)
    env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"])
    master, slave = os.openpty()
    try:
        cmd = [sys.executable, parity.__file__, "--live", "--interactive", "--engine", "codex"]
        with subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True) as proc:
            output = b""
            try:
                while b"Observed result" not in output:
                    if not select.select([master], [], [], 10)[0]:
                        raise AssertionError(output)
                    output += os.read(master, 4096)
                proc.send_signal(signal.SIGINT)
                rc = proc.wait(timeout=5)
                assert rc == 130
                while select.select([master], [], [], 0)[0]:
                    output += os.read(master, 4096)
            finally:
                if proc.poll() is None:
                    proc.kill()
        report = json.loads(output.splitlines()[-1])
        assert report["codex"]["resume"] == "pass"
        assert report["codex"]["interactive"] == "untested"
    finally:
        os.close(master)
        os.close(slave)

    # Interrupt the next headless engine after Claude has completed both turns.
    (bindir / "codex").write_text(f"#!{sys.executable}\nimport os, signal\nos.kill(os.getppid(), signal.SIGINT)\n")
    run = subprocess.run([sys.executable, parity.__file__, "--live"], env=env, capture_output=True, text=True, timeout=15)
    assert run.returncode == 130, run.stderr
    report = json.loads(run.stdout)
    assert report["claude"]["resume"] == "pass" and "codex" not in report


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
            wrapper.write_text(f"#!{sys.executable}\n" + "import sys\n"
                               + "if sys.stdin.isatty(): sys.exit(0)\n"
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
        assert "Use your file reading tool, no shell commands." in sent
        assert "inside.md" not in sent and "org/inside" not in sent
        assert "already included" in sent
        interrupt_result(bindir)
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
