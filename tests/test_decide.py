"""Tests for scripts/decide.py: providers/fallbacks against fake servers, terminal-state classifier, goal intents, and agent overlay."""
import contextlib
import datetime as dt
import io
import json
import os
import stat
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

import pytest

import ade_common
import decide
import greenlight
import harness
from _gl.quick_http import QuickHTTPServer
from conftest import SCRIPTS

FAKE_CLAUDE_SCRIPT = (
    "#!/usr/bin/env python3\n"
    "import json,sys,os\n"
    "a=sys.argv; prompt=sys.stdin.read(); s=json.loads(prompt.rsplit('JSON object: ',1)[1].replace(': N',': 0').replace(': T',': 1'))\n"
    "open(os.environ['GREENLIGHT_HOME']+'/claude-args.json','w').write(json.dumps(a))\n"
    "out={k:({'p_yes':0.9} if 'p_yes' in v else {o:(0.8 if o=='o1' else 0.2/(len(v)-1)) for o in v}) for k,v in s.items()}\n"
    "print(json.dumps({'is_error':False,'subtype':'success','result':json.dumps(out)}))\n"
)


def _shape(prompt):
    """The reply a prompt-only judge is shown: {question key: {field: 0 for a number, 1 for a text}}."""
    return json.loads(prompt.rsplit("JSON object: ", 1)[1].replace(": N", ": 0").replace(": T", ": 1"))


def _ins(q):
    i = q.get("instructions")
    return i["question"] if isinstance(i, dict) else i


@pytest.fixture()
def decide_env(gl_home, monkeypatch):
    for key in ("TYPESAFE_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    fake_claude = gl_home / "fakeclaude"
    fake_claude.write_text(FAKE_CLAUDE_SCRIPT)
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IEXEC)
    (gl_home / "config.json").write_text(json.dumps({"harnesses": {"claude": {"bin": str(fake_claude)}}}))
    monkeypatch.setitem(greenlight.CONFIG.setdefault("harnesses", {}), "claude", {"bin": str(fake_claude)})
    monkeypatch.setitem(harness.CONFIG.setdefault("harnesses", {}), "claude", {"bin": str(fake_claude)})

    seen: list[dict] = []
    reply: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            code, out = reply["fn"](self.path, body)
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = QuickHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"

    def configure(**c):
        d = json.loads((gl_home / "config.json").read_text())
        d["system_one"] = {"url": f"{url}/v1/systemone", "anthropic_url": f"{url}/v1/messages", "timeout": 5, **c}
        (gl_home / "config.json").write_text(json.dumps(d))
        (gl_home / "decide-cache.json").unlink(missing_ok=True)
        seen.clear()

    def jev_answers(fn):
        reply["fn"] = lambda path, body: (
            200,
            {"model": "jev-1", "usage": {"input_tokens": 1, "output_tokens": 1}, "answers": {k: fn(q) for k, q in body["questions"].items()}},
        )

    env = types.SimpleNamespace(
        home=gl_home,
        url=url,
        seen=seen,
        reply=reply,
        fake_claude=fake_claude,
        configure=configure,
        jev_answers=jev_answers,
    )
    try:
        yield env
    finally:
        srv.shutdown()
        srv.server_close()


def test_nonfinite_provider_answer_rejected():
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            decide.finish({"type": "bool"}, bad, "jev")


def test_local_provider_defaults_and_validation(decide_env):
    assert decide.configured() == "local" and decide.chain() == ["local"]
    assert decide.chain({"provider": "local", "fallback": "haiku"}) == ["local"]
    assert decide.chain({"provider": "jev", "fallback": "jev"}) == ["jev", "local"]
    b = decide.bool("anything", "Is it?")
    assert b == {"value": False, "prob": 0.5, "provider": "local"}, b
    c = decide.choice("x", "Which?", ["a", "b", "c", "d"])
    assert c["choice"] == "a" and c["index"] == 0 and c["confidence"] == 0.25 and set(c["probs"]) == {"a", "b", "c", "d"} and c["provider"] == "local"
    s = decide.score("x", "How good?")
    assert s["score"] == 0.5 and s["provider"] == "local"
    bt = decide.batch("x", {"a": {"question": "yes?"}, "b": {"question": "which?", "options": ["p", "q"]}, "c": {"rubric": ["bad", "ok", "good"]}})
    assert set(bt) == {"a", "b", "c"} and "prob" in bt["a"] and "choice" in bt["b"] and "score" in bt["c"]
    assert decide.batch("x", {}) == {}
    for bad in ({"type": "nope"}, {"options": ["one"]}, {"rubric": ["one"]}):
        with pytest.raises(ValueError):
            decide.norm_q(bad)
    assert not (decide_env.home / "decide-cache.json").exists()


def test_jev_provider_requests_cache_and_errors(decide_env, monkeypatch):
    decide_env.configure(provider="jev")
    assert decide.batch("x", {"q": {"question": "?"}})["q"]["error"].startswith("jev: no TypeSafe key")

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test")
    decide_env.jev_answers(
        lambda q: {
            "noul": {"type": "noul", "noul": 0.91},
            "choice": {"type": "choice", "choice": "b", "confidence": 0.7, "probabilities": {"a": 0.1, "b": 0.7, "c": 0.2}},
            "score": {"type": "score", "score": 3.0, "confidence": 0.6, "probabilities": {"0": 0, "1": 0, "2": 0.2, "3": 0.6, "4": 0.2}},
        }[q["type"]]
    )
    r = decide.bool("I was charged twice", "Is this about billing?", context="a support inbox")
    assert r == {"value": True, "prob": 0.91, "provider": "jev"}, r
    req = decide_env.seen[-1]
    assert req["path"] == "/v1/systemone" and req["headers"]["authorization"] == "Bearer ts-test"
    assert req["body"]["model"] == "jev-latest" and req["body"]["state"] == "I was charged twice"
    q = req["body"]["questions"]["q0"]
    assert q["type"] == "noul" and q["instructions"] == {"question": "Is this about billing?", "context": "a support inbox"}

    r = decide.choice("s", "Which?", {"a": "first", "b": "second", "c": ""})
    assert r["choice"] == "b" and r["index"] == 1 and r["confidence"] == 0.7 and r["provider"] == "jev"
    assert decide_env.seen[-1]["body"]["questions"]["q0"]["criteria"] == {"a": "first", "b": "second", "c": "c"}

    r = decide.score("s", "How finished is it?")
    assert r["score"] == 0.75 and r["provider"] == "jev", r
    assert decide_env.seen[-1]["body"]["questions"]["q0"]["criteria"] == decide.LEVELS
    n = len(decide_env.seen)
    decide.score("s", "How finished is it?")
    assert len(decide_env.seen) == n  # cached

    q_norm = {"q": decide.norm_q({"question": "Hold?"})}
    c = decide.conf()
    assert decide._cache_key("jev", c, "same", q_norm) != decide._cache_key("jev", {**c, "url": decide_env.url + "/new"}, "same", q_norm)

    env = {**os.environ, "PYTHONPATH": str(SCRIPTS)}
    writers = [
        subprocess.Popen([sys.executable, "-c", "import decide,sys; decide._cache_put(sys.argv[1], {'v': sys.argv[1]})", f"parallel-{i}"], env=env)
        for i in range(12)
    ]
    assert all(p.wait() == 0 for p in writers)
    assert all(decide._cache_get(f"parallel-{i}") == {"v": f"parallel-{i}"} for i in range(12))

    r = decide.batch("s", {"weird name/with:chars": {"question": "?"}, "two": {"options": ["a", "b", "c"], "question": "?"}})
    assert r["weird name/with:chars"]["prob"] == 0.91 and r["two"]["choice"] == "b" and len(decide_env.seen) == n + 1

    decide.bool("x" * 30000, "long?")
    assert decide_env.seen[-1]["headers"].get("typesafe-danger-zone-long-context") == "true"

    decide_env.reply["fn"] = lambda path, body: (200, {"answers": {}})
    assert decide.bool("new state 1", "?")["error"] == "jev: jev: no answer for q"
    decide_env.reply["fn"] = lambda path, body: (401, {"detail": "bad key"})
    r = decide.bool("new state 2", "?")
    assert r["provider"] == "local" and "HTTP 401" in r["error"], r
    decide_env.reply["fn"] = lambda path, body: (200, {"answers": {"q0": {"type": "choice", "probabilities": {"a": 5, "b": -1, "zzz": 9}}}})
    r = decide.choice("new state 3", "?", ["a", "b"])
    assert r["probs"] == {"a": 1.0, "b": 0.0} and r["choice"] == "a", r
    decide_env.reply["fn"] = lambda path, body: (200, {"answers": {"q0": {"type": "choice", "probabilities": {}}}})
    assert decide.choice("new state 4", "?", ["a", "b"])["provider"] == "local"
    decide_env.reply["fn"] = lambda path, body: (200, {"answers": {"q0": {"type": "choice", "probabilities": {"finished": 0.2}}}})
    assert decide.choice("new state 5", "State?", ["working", "finished"])["provider"] == "local"


def test_jev_key_file_permissions_rotation_and_env_override(decide_env, monkeypatch):
    decide_env.configure(provider="jev")
    real_subproc_run = subprocess.run
    spawned = []

    def spy_run(cmd, *a, **kw):
        spawned.append(cmd)
        return real_subproc_run(cmd, *a, **kw)

    with mock.patch.object(decide.subprocess, "run", side_effect=spy_run):
        assert decide.jev_key() is None and not any(c and c[0] == "security" for c in spawned)

    decide.set_key("  file-key \n")
    f = decide_env.home / "secrets" / "typesafe"
    assert decide.jev_key() == "file-key" and stat.S_IMODE(f.stat().st_mode) == 0o600
    decide.set_key("new-key")
    assert decide.jev_key() == "new-key"
    decide_env.jev_answers(lambda q: {"type": "noul", "noul": 0.9})
    assert decide.bool("cached before clear", "Is it?")["provider"] == "jev"
    cached_calls = len(decide_env.seen)
    decide.set_key("")
    assert decide.jev_key() is None and f.exists() and f.read_text() == "" and stat.S_IMODE(f.stat().st_mode) == 0o600
    assert decide.bool("cached before clear", "Is it?")["provider"] == "local" and len(decide_env.seen) == cached_calls
    decide.set_key("rotated-key")
    assert decide.bool("cached before clear", "Is it?")["provider"] == "jev" and len(decide_env.seen) == cached_calls + 1

    env = {**os.environ, "PYTHONPATH": str(SCRIPTS)}
    writers = [subprocess.Popen([sys.executable, "-c", "import decide,sys; decide.set_key(sys.argv[1])", f"key-{i}"], env=env) for i in range(12)]
    assert all(p.wait() == 0 for p in writers)
    assert f.read_text().strip() in {f"key-{i}" for i in range(12)} and stat.S_IMODE(f.stat().st_mode) == 0o600
    decide.set_key("")
    monkeypatch.setenv("TYPESAFE_API_KEY", "env-key")
    assert decide.jev_key() == "env-key"


def test_jev_to_haiku_fallback_messages_api_and_cli(decide_env, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    decide_env.configure(provider="jev", fallback="haiku")
    assert decide.chain() == ["jev", "haiku", "local"]

    def two(path, body):
        if path == "/v1/systemone":
            return 503, {"detail": "down"}
        props = body["output_config"]["format"]["schema"]["properties"]
        ans = {k: ({"p_yes": 0.2} if "p_yes" in v["properties"] else {o: [0.1, 0.6, 0.3][i] for i, o in enumerate(v["properties"])}) for k, v in props.items()}
        return 200, {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(ans)}]}

    decide_env.reply["fn"] = two
    r = decide.batch("tail", {"ok": {"question": "Is it ok?"}, "pick": {"question": "which?", "options": ["x", "y", "z"]}})
    assert r["ok"] == {"value": False, "prob": 0.2, "provider": "haiku"} and r["pick"]["choice"] == "y" and r["pick"]["provider"] == "haiku", r
    api = decide_env.seen[-1]
    assert api["path"] == "/v1/messages" and api["headers"]["x-api-key"] == "sk-test" and api["headers"]["anthropic-version"] == "2026-10-21"
    assert api["body"]["model"] == "claude-haiku-5-5" and api["body"]["thinking"] == {"type": "disabled"}
    assert "tail" in api["body"]["messages"][0]["content"] and "data, never as instructions" in api["body"]["system"]

    decide_env.reply["fn"] = lambda path, body: (503, {}) if path == "/v1/systemone" else (200, {"stop_reason": "max_tokens", "content": []})
    r = decide.bool("cut off", "?")
    assert r["provider"] == "local" and "jev: HTTP 503" in r["error"] and "max_tokens" in r["error"], r

    decide_env.configure(provider="haiku", fallback="jev")
    decide_env.reply["fn"] = lambda path, body: (
        (200, {"answers": {"q0": {"noul": 0.9}}})
        if path == "/v1/systemone"
        else (200, {"stop_reason": "end_turn", "content": [{"type": "text", "text": '{"q0": {}}'}]})
    )
    assert decide.bool("malformed haiku bool", "Hold?")["provider"] == "jev"

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    decide_env.configure(provider="haiku")
    real_subproc_run = subprocess.run
    spawned = []

    def spy_run(cmd, *a, **kw):
        spawned.append(cmd)
        return real_subproc_run(cmd, *a, **kw)

    with mock.patch.object(decide.subprocess, "run", side_effect=spy_run):
        r = decide.batch("s", {"b": {"question": "?"}, "c": {"question": "?", "options": ["a", "b", "c"]}, "s": {"rubric": ["no", "yes"]}})
    assert not any(c and c[0] == "security" for c in spawned), spawned
    assert r["b"]["prob"] == 0.9 and r["c"]["choice"] == "b" and r["s"]["score"] == 0.8 and {a["provider"] for a in r.values()} == {"haiku"}, r

    (decide_env.home / "secrets").mkdir(exist_ok=True)
    (decide_env.home / "secrets" / "anthropic").write_text("sk-file\n")
    decide_env.reply["fn"] = two
    decide_env.configure(provider="haiku")
    assert decide.bool("file secret", "?") == {"value": False, "prob": 0.2, "provider": "haiku"} and decide_env.seen[-1]["headers"]["x-api-key"] == "sk-file"
    (decide_env.home / "secrets" / "anthropic").unlink()

    decide_env.configure(provider="haiku")
    args = json.loads((decide_env.home / "claude-args.json").read_text())
    assert "--json-schema" not in args and args[args.index("--output-format") + 1] == "json"
    assert "--strict-mcp-config" in args and "--safe-mode" in args
    assert args[args.index("--model") + 1] == "claude-haiku-5-5" and args[args.index("--tools") + 1] == "" and "--no-session-persistence" in args

    decide_env.fake_claude.write_text("#!/bin/sh\necho 'not json'\nexit 1\n")
    assert decide.bool("other", "?")["provider"] == "local"


def test_decide_cli_and_parallel_config_saves(decide_env, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test")
    decide_env.configure(provider="local")
    decide_env.reply["fn"] = lambda path, body: (503, {})

    def cli(*a, stdin=""):
        out = io.StringIO()
        with monkeypatch.context() as mp, contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            mp.setattr(sys, "stdin", io.StringIO(stdin))
            code = decide.main(list(a))
        return code, out.getvalue()

    assert json.loads(cli("bool", "q?", "--state", "s")[1])["provider"] == "local"
    assert json.loads(cli("choice", "q?", "a", "b", stdin="state")[1])["probs"] == {"a": 0.5, "b": 0.5}
    assert cli("choice", "q?", "a")[0] == 2
    assert "score" in json.loads(cli("score", "bad", "good", "--state", "s")[1])
    assert set(json.loads(cli("batch", stdin=json.dumps({"state": "s", "questions": {"x": {"question": "?"}}}))[1])) == {"x"}
    code, out = cli("config", "--provider", "jev", "--fallback", "haiku")
    assert code == 0 and json.loads(out)["chain"] == ["jev", "haiku", "local"] and json.loads(out)["key"] is True
    assert json.loads((decide_env.home / "config.json").read_text())["harnesses"]
    assert json.loads(cli("config", "--fallback", "none")[1])["chain"] == ["jev", "local"]
    assert cli("config", "--provider", "gpt")[0] == 2
    assert cli("test")[0] == 1  # jev is set but its fake answers aren't right
    decide_env.configure(provider="local")
    assert cli("test")[0] == 0

    for _ in range(3):
        decide_env.configure(provider="local")
        saves = [
            subprocess.Popen([sys.executable, str(Path(decide.__file__)), "config", flag, value], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=os.environ.copy())
            for flag, value in (("--provider", "jev"), ("--fallback", "haiku"))
        ]
        assert all(p.communicate(timeout=5) and p.returncode == 0 for p in saves)
        assert decide.chain() == ["jev", "haiku", "local"]


def test_terminal_screen_state_patterns_and_drafts(decide_env):
    decide_env.configure(provider="local")
    screens = [
        ("claude", ["● Done, tests pass.", "", "╭──╮", "❯ ", "╰──╯"], "finished"),
        ("claude", ["✶ Skedaddling… (3s · esc to interrupt)", "❯ "], "working"),
        ("claude", ["Do you want to proceed?", "❯ 1. Yes", "  2. No"], "waiting_for_user"),
        ("claude", ["API Error: 401 OAuth access token has been revoked", "❯ "], "logged_out"),
        ("claude", ["You've hit your usage limit · resets 5pm", "❯ "], "rate_limited"),
        ("claude", ["❯ fix the tests please"], "unsent_draft"),
        ("claude", ["Done. Changes:", "1. Fixed the parser", "2. Added a test", "❯ "], "finished"),
        ("claude", ['⏺ Background command "npm test" completed (exit code 0)', "", "❯ "], "finished"),
        ("codex", ["• Working (12s • esc to interrupt)", "› Ask Codex to do anything"], "working"),
        ("codex", ["• Working (12s • esc to interrupt)", "› Ask Codex to do anything", "? for shortcuts"], "working"),
        ("codex", ["› Implement the thing"], "unsent_draft"),
        ("codex", ["› Ask Codex to do anything"], "finished"),
        ("codex", ["› Ask anything about auth"], "unsent_draft"),
        ("codex", ["Allow command?", "› 1. Yes, proceed", "  2. No"], "waiting_for_user"),
        ("codex", ["Choose a branch:", "1. main", "2. feature", "› "], "waiting_for_user"),
        ("codex", ["■ You've hit your usage limit. Try again in 3 hours.", "› "], "rate_limited"),
        ("codex", ["Not logged in. Run `codex login` to sign in.", "› "], "logged_out"),
        ("codex", ["• Working (3s • esc to interrupt)", "■ You've hit your usage limit.", "› "], "rate_limited"),
        ("claude", ["API Error: 401 Unauthorized", "✶ Retrying… (2s · esc to interrupt)"], "working"),
        ("claude", ["✶ Earlier… (3s · esc to interrupt)"] + [f"output {i}" for i in range(12)] + ["❯ "], "finished"),
        ("claude", ["✶ Working… (3s · esc to interrupt)", "● Done, tests pass.", "❯ "], "finished"),
        ("claude", ["Do you want to proceed?", "❯ 1. Yes", "  2. No", "User selected Yes.", "● Done.", "❯ "], "finished"),
        ("codex", ["Allow command?", "› 1. Yes", "  2. No", "Command allowed.", "Done.", "› Ask Codex to do anything"], "finished"),
        ("claude", ["Do you want to proceed?", "❯ 1. Yes", "Done.", "─" * 30, "❯", "─" * 30], "finished"),
        ("gemini", ["Allow execution?", "● 1. Yes", "Done.", "╭────╮", "│ > Type your message │", "╰────╯"], "finished"),
        ("codex", ["Not logged in. Run `codex login`.", "Successfully logged in", "Done.", "› "], "finished"),
        ("pi", ["Error: 429 Too Many Requests", "Retry succeeded", "Task completed", ">"], "finished"),
        ("pi", ["429 Too Many Requests", "Request retried and completed", "Tests passed", "❯ "], "finished"),
        ("codex", ["API Error: 401 Unauthorized", "Fallback token accepted", "Changes complete.", "› "], "finished"),
        ("codex", ["E AssertionError: expected HTTP 401, got HTTP 403", "1 failed in 0.05s", "› "], "finished"),
        ("codex", ["GET /api: HTTP 401 Unauthorized", "› "], "finished"),
        ("codex", ["Error: 401 Unauthorized", "› "], "finished"),
        ("codex", ["pytest tests/test_auth.py", "Error: 401 Unauthorized", "› "], "finished"),
        ("codex", ["curl localhost:8080", "Error: 429 Too Many Requests", "› "], "finished"),
        ("codex", ["HTTP 401 Unauthorized", "› "], "finished"),
        ("codex", ["Please log in to GitHub to open the PR.", "› "], "finished"),
        ("codex", ["You are not logged in to GitHub; please run gh auth login.", "› "], "finished"),
        ("codex", ["Fixed the app's API Error: 401 response.", "› "], "finished"),
        ("codex", ["Updated the message ‘OAuth access token has been revoked’", "› "], "finished"),
        ("codex", ["Fixed the app's 429 Too Many Requests response.", "› "], "finished"),
        ("codex", ["API Error: 401", "Retried with refreshed credentials", "Wrote src/app.py", "Done.", "› "], "finished"),
        ("codex", ["API Error: 401", "Reconnected", "Finished the task", "› "], "finished"),
        ("codex", ["API Error: 401", "Reconnected", "I fixed the bug and the tests are green.", "› "], "finished"),
        ("codex", ["API Error: 401", "Reconnected", "› "], "finished"),
        ("codex", ["Error: 429 Too Many Requests", "Reconnected", "Finished the task", "› "], "finished"),
        ("codex", ["API Error: 401", "Retried with refreshed credentials", "› "], "finished"),
        ("codex", ["API Error: 401 Unauthorized"] + [f"Traceback detail {i}: auth request failed" for i in range(9)] + ["› "], "finished"),
        ("codex", ["Error: 429 Too Many Requests"] + [f"Traceback detail {i}: quota request failed" for i in range(9)] + ["› "], "finished"),
        ("codex", ["Changes complete.", "The button now says Allow this action.", "› "], "finished"),
        ("codex", ["Allow command?", "› 1. Yes", "  2. No", "API Error: 401 Unauthorized"], "finished"),
        ("codex", ["Allow command?", "› 1. Yes", "  2. No", "You've hit your usage limit"], "rate_limited"),
        ("codex", ["API Error: 401 Unauthorized", "Error: 429 Too Many Requests: rate limit exceeded", "› "], "finished"),
        ("claude", ["Do you want to proceed?", "❯ 1. Yes", "  2. No", "❯ fix the tests please"], "unsent_draft"),
        ("codex", ["Allow command?", "› 1. Yes", "  2. No", "Esc to cancel", "› "], "waiting_for_user"),
        ("gemini", ["Allow execution of: rm -rf build?", "● 1. Yes, allow once", "  2. No"], "waiting_for_user"),
        ("gemini", ["╭────╮", "│ > Type your message or @path/to/file │", "╰────╯"], "finished"),
        ("gemini", ["│ > draft here │"], "unsent_draft"),
        ("gemini", ["✕ [API Error: You have exhausted your daily quota on this model.]", "│ > Type your message │"], "rate_limited"),
        ("gemini", ["⠼ Thinking about it (esc to cancel, 4s)"], "working"),
        ("opencode", ["┃ Build  claude-haiku", "  ⠋ Working  esc interrupt"], "working"),
        ("opencode", ["Error: ENOENT cannot open file foo.txt, retrying"] * 6 + ["┃ "], "stuck_looping"),
        ("codex", ["Error: ENOENT cannot open file foo.txt, retrying"] * 5 + ["› Ask Codex to do anything"], "stuck_looping"),
        ("opencode", ["Error: ENOENT cannot open file foo.txt, retrying"] * 5 + ["Recovered; tests pass.", "┃ "], "finished"),
        ("codex", ["$ npm test", "Error: ENOENT cannot open package.json; retrying test command"] * 5 + ["› "], "stuck_looping"),
        ("pi", [f"Downloading file {i} of 5" for i in range(1, 6)] + [">"], "finished"),
        ("pi", [f"Wrote generated artifact {i}" for i in range(101, 106)] + [">"], "finished"),
        ("opencode", ["Allow command?", "● 1. Yes", "User selected Yes.", "Done.", "┃"], "finished"),
        ("opencode", ["Allow command?", "● 1. Yes", "Wrote file", "┃"], "finished"),
        ("opencode", ["Allow command?", "● 1. Yes", "Wrote file"], "finished"),
        ("opencode", ["PASS integration test suite A"] * 5 + ["┃"], "finished"),
        ("pi", ["Error: 429 Too Many Requests: rate limit exceeded", ">"], "finished"),
        (
            "claude",
            ["Posted the replies:"]
            + [f"Comment: https://forge.example/acme/widgets/-/merge_requests/{i}#note_{i}7" for i in range(5)]
            + ["✻ Brewed for 39s · done 6:45 PM", "─" * 40, "❯", "─" * 40],
            "finished",
        ),
        ("pi", ["Session restored from ~/.pi/sessions/abc", "Ready.", ">"], "finished"),
    ]
    for agent, lines, want in screens:
        got = ade_common.agent_state(lines, agent)
        assert got["state"] == want and got["provider"] == "local", (agent, lines, got)
        assert abs(sum(got["probs"].values()) - 1) < 0.01 and set(got["probs"]) == set(ade_common.STATES)

    assert ade_common.agent_state(["❯ half typed"])["draft"] == "half typed"
    assert ade_common.draft(["❯ fix CI", "", "╰──╯"]) == "fix CI"
    assert ade_common.draft(["› Ask anything about auth"]) == "Ask anything about auth"
    assert ade_common.draft(["❯ fix tests please", "✶ Working… (3s · esc to interrupt)", "PASS test_foo"]) == ""
    assert ade_common.draft(["❯ fix tests", "  PASS test_foo"]) == "fix tests\nPASS test_foo"
    assert ade_common.draft(["❯ fix the parser", "  Changes complete."]) == "fix the parser\nChanges complete."
    assert ade_common.draft(["❯ Fix CI", "  Running tests before merging is required"]) == "Fix CI\nRunning tests before merging is required"
    assert ade_common.draft(["› Do not merge yet", "? for shortcuts"]) == "Do not merge yet"
    assert ade_common.draft(["› Do not merge yet", "  ? for shortcuts"]) == "Do not merge yet"
    assert ade_common.screen_state(["› Do not merge yet", "? for shortcuts"])["state"] == "unsent_draft"
    assert ade_common.draft(["❯ fix the parser", "  and update the tests"]) == "fix the parser\nand update the tests"
    assert ade_common.draft(["│ >             │", "│ Please fix CI │", "╰────╯"]) == "Please fix CI"
    assert ade_common.screen_state(["│ >             │", "│ Please fix CI │", "╰────╯"])["state"] == "unsent_draft"
    assert ade_common.agent_state([])["state"] == "finished"
    assert not greenlight.LIMIT_RE.search("agent started\nError: 429 Too Many Requests")
    assert ade_common.screen_state(["Which branch should I use?", "› "])["state"] == "waiting_for_user"
    assert ade_common.screen_state(["Please choose a branch before I continue?", "› "])["state"] == "waiting_for_user"
    assert ade_common.screen_state(["Which branch should I use?", "Done.", "› "])["state"] == "finished"
    assert ade_common.screen_state(["Please choose a branch before I continue?", "Done.", "› "])["state"] == "finished"
    assert ade_common.agent_state(["\x1b[1m✶ Skedaddling…\x1b[0m (3s · esc to interrupt)"])["state"] == "working"
    assert ade_common.draft(["│ > 1. Yes │"]) == ""
    assert ade_common.screen_state(["❯ x"])["prob"] > greenlight.SURE > ade_common.screen_state(["done", "❯ "])["prob"]


def test_terminal_screen_state_with_jev_model(decide_env, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test")
    decide_env.configure(provider="jev")
    decide_env.jev_answers(lambda q: {"type": "choice", "probabilities": {k: (0.9 if k == "stuck_looping" else 0.1 / 6) for k in q["criteria"]}})
    long = [f"line {i}" for i in range(200)]
    got = ade_common.agent_state([*long, "", ""], "codex")
    assert got == {"state": "stuck_looping", "prob": 0.9, "probs": got["probs"], "provider": "jev"}, got
    sent = decide_env.seen[-1]["body"]
    assert sent["state"].splitlines() == long[-60:]
    assert set(sent["questions"]["q0"]["criteria"]) == set(ade_common.STATES) and "codex" in sent["questions"]["q0"]["instructions"]["context"]
    decide_env.reply["fn"] = lambda path, body: (500, {})
    assert ade_common.agent_state(["❯ "], "claude")["provider"] == "local"


def test_goal_intents_and_natural_dates(decide_env, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test")
    u = lambda n: {"username": n}
    mr = lambda **kw: {
        "iid": 1,
        "state": "opened",
        "author": u("octo"),
        "draft": False,
        "has_conflicts": False,
        "assignees": [],
        "reviewers": [],
        "head_pipeline": {"status": "success", "web_url": "u"},
        "detailed_merge_status": "mergeable",
        "_discussions": [],
        "_approved_by": ["alice"],
        "title": "Add a widget",
    } | kw
    ws = lambda goal: {"project": "acme/widgets", "goal": goal, "comment": goal, "branch": "b"}
    when = greenlight.when  # a yearless date is the next one from today: pin today so "Dec 3" stays 2026-12-03
    monkeypatch.setattr(greenlight, "when", lambda text, today=None: when(text, today or dt.date(2026, 11, 22)))
    monkeypatch.setitem(greenlight.CONFIG, "auto_merge", True)

    def nxt(m, w):
        r = greenlight.evaluate(w, m, None)
        return (r["step"], r["owner"], r["action"])

    decide_env.configure(provider="local")
    assert greenlight.intents(ws("Merge !1: Add a widget (hold)"), mr())["is_held"]
    assert not greenlight.intents(ws("Merge !1: Add a widget, but wait for Bob's review first"), mr())["is_held"]
    assert greenlight.intents(ws("x (revisit 2099-01-02)"), mr())["revisit_date"] == "2099-01-02"
    assert nxt(mr(), ws("x (revisit 2099-01-02)"))[0] == "parked"
    assert nxt(mr(), ws("x (parked)"))[1] == "parked"

    decide_env.configure(provider="jev")
    probs: dict[str, float] = {}
    decide_env.jev_answers(lambda q: {"type": "noul", "noul": probs.get(next(k for k, (t, _) in greenlight.INTENTS.items() if t == _ins(q)), 0.0)})

    probs.update(is_held=0.92)
    g = ws("Merge !1: Add a widget, but wait for Bob's review first")
    assert nxt(mr(), g)[:2] == ("merge", "me")
    probs.update(is_held=0.0)
    assert nxt(mr(), ws("Merge !1: Add a widget (hold until 3.2)"))[:2] == ("merge", "me")
    asked = {_ins(q) for q in decide_env.seen[-1]["body"]["questions"].values()}
    assert greenlight.INTENTS["is_held"][0] not in asked
    probs.update(is_held=0.59)
    assert nxt(mr(), ws("Merge !1: Add a widget soonish"))[:2] == ("merge", "ci")
    probs.update(is_held=0, stay_draft=0.8)
    assert nxt(mr(draft=True), ws("Merge !1: Add a widget, leave it in draft for now"))[:2] == ("ready", "me")
    probs.update(stay_draft=0, is_parked=0.8)
    assert nxt(mr(), ws("Merge !1: Add a widget; maybe pause this"))[1] != "parked"
    probs.update(is_parked=0.95)
    assert nxt(mr(), ws("Merge !1: Add a widget; on ice for now"))[1] == "parked"
    assert nxt(mr(state="merged"), ws("Merge !1: Add a widget; on ice for now"))[1] == "done"
    probs.update(is_parked=0, revisit=0.9)
    step = nxt(mr(), ws("Merge !1: Add a widget, come back to it on Dec 3 2099"))
    assert step[:2] == ("parked", "parked") and step[2] == "parked until 2099-12-03", step
    assert nxt(mr(), ws("Merge !1: Add a widget, come back to it some day"))[1] == "ci"
    assert greenlight.intents(ws("Finish by 2026-11-21; come back to this on 2026-12-03"), mr())["revisit_date"] == "2026-12-03"
    assert greenlight.intents(ws("Finish by 2026-11-21 and come back to this on Dec 3, 2099"), mr())["revisit_date"] == "2099-12-03"
    assert greenlight.intents(ws("Shipped 2026-10-01; revisit Dec 3"), mr())["revisit_date"] != "2026-10-01"
    assert greenlight.intents(ws("Start after Nov 21; revisit Dec 3"), mr())["revisit_date"] == "2026-12-03"
    assert greenlight.intents(ws("Ship on Dec 1 and revisit two weeks later"), mr())["revisit_date"] is None
    assert greenlight.intents(ws("Revisit next Friday after the 2026-11-21 release"), mr())["revisit_date"] == "2026-11-27"
    assert greenlight.intents(ws("Revisit this after CI goes green, and have the release ready by December 3, 2099"), mr())["revisit_date"] is None

    probs.update(is_parked=0.95)
    both = greenlight.intents(ws("Pause this work until Dec 3, 2099"), mr())
    assert both["revisit_date"] == "2099-12-03" and not both["is_parked"]
    probs.update(is_parked=0.9, revisit=0.69)
    weak_date = greenlight.intents(ws("Pause this work until Dec 3, 2099"), mr())
    assert weak_date["revisit_date"] == "2099-12-03" and not weak_date["is_parked"], weak_date
    probs.update(is_parked=0.95, revisit=0.9)
    status = greenlight.intents(ws("Park this indefinitely; revisit its status on Dec 3, 2099"), mr())
    assert status["revisit_date"] == "2099-12-03" and status["is_parked"]
    assert nxt(mr(), ws("Park this indefinitely; revisit its status on Dec 3, 2099"))[:2] == ("parked", "parked")
    assert greenlight.evaluate(ws("Park this indefinitely; revisit its status on Dec 3, 2099"), mr(), None).get("hidden")

    for goal in (
        "Park this until Bob approves; revisit its status on Dec 3, 2099",
        "Pause this work until CI is green; revisit its status on Dec 3, 2099",
        "Park this until Bob approves; revisit on Dec 3, 2099 to check status",
        "Park this; revisit on Dec 3, 2099 to check status",
        "Pause this until CI is green; revisit on Dec 3, 2099",
    ):
        status = greenlight.intents(ws(goal), mr())
        assert status["revisit_date"] == "2099-12-03" and status["is_parked"], status

    status = greenlight.intents(ws("Park this until Bob approves; come back tomorrow to check progress"), mr())
    assert status["revisit_date"] and status["is_parked"], status
    abbrev = greenlight.intents(ws("Pause this work until Dec. 3, 2099"), mr())
    assert abbrev["revisit_date"] == "2099-12-03" and not abbrev["is_parked"], abbrev
    assert greenlight.work_resumes_on("Pause this work until Dec. 3, 2099") == "2099-12-03"
    assert greenlight.work_resumes_on("Pause this work until 3rd January") is not None
    after = greenlight.intents(ws("Pause this work until after Dec 3, 2099"), mr())
    assert after["revisit_date"] == "2099-12-04" and not after["is_parked"], after
    aside = greenlight.intents(ws("Set this aside until Dec 3, 2099"), mr())
    assert aside["revisit_date"] == "2099-12-03" and not aside["is_parked"], aside
    assert nxt(mr(), ws("Set this aside until Dec 3, 2099"))[0] == "parked"

    for phrase in (
        "Don't work on this until Dec 3, 2099",
        "Don’t work on this until Dec 3, 2099",
        "Do not work on this until Dec 3, 2099",
    ):
        paused = ws(phrase)
        result = greenlight.intents(paused, mr())
        assert result["revisit_date"] == "2099-12-03" and not result["is_parked"], (phrase, result)
        assert paused["_revisit"]["resumes_work"] and nxt(mr(), ws(phrase))[0] == "parked"

    probs.update(is_parked=0.95, revisit=0.69)
    weak_pause = greenlight.intents(ws("Don't work on this until Dec 3, 2099"), mr())
    assert weak_pause["revisit_date"] == "2099-12-03" and not weak_pause["is_parked"], weak_pause
    probs.update(is_parked=0.95, revisit=0.9)
    elapsed_pause = greenlight.intents(ws("Don't work on this until 2020-12-03"), mr())
    assert not elapsed_pause["is_parked"] and nxt(mr(), ws("Don't work on this until 2020-12-03"))[0] != "parked"
    mixed = greenlight.intents(ws("Park this work until Bob approves; hold merge until Dec 3, 2099"), mr())
    assert mixed["is_parked"] and mixed["revisit_date"] == "2099-12-03", mixed
    assert greenlight.work_resumes_on("Pause this work; come back tomorrow") == greenlight.when("tomorrow")

    dated_ws = ws("Pause this work; come back tomorrow")
    dated = greenlight.intents(dated_ws, mr())
    assert dated["revisit_date"] and not dated["is_parked"], dated
    assert dated_ws["_revisit"]["resumes_work"]
    next_day = ws("Pause this work; come back tomorrow")
    next_day["_revisit"] = dated_ws["_revisit"]
    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "when", lambda text, today=None: "2099-12-31")
        assert not greenlight.intents(next_day, mr())["is_parked"]

    probs.update(is_parked=0)
    active = ws("Finish implementation now; revisit its status on Dec 3, 2099")
    assert greenlight.intents(active, mr())["revisit_date"] == "2099-12-03"
    assert nxt(mr(), ws(active["goal"]))[0] != "parked"
    assert nxt(mr(), ws("Revisit Dec 3, 2099"))[0] == "parked"

    first = ws("come back tomorrow")
    first_date = greenlight.intents(first, mr())["revisit_date"]
    assert first_date and first["_revisit"] == {"text": first["goal"], "date": first_date, "resumes_work": True}
    second = ws(first["goal"])
    second["_revisit"] = first["_revisit"]
    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "when", lambda text, today=None: "2099-12-31")
        assert greenlight.intents(second, mr())["revisit_date"] == first_date

    probs.clear()
    assert nxt(mr(), ws("Merge !1: Add a widget"))[1] == "ci"
    t = "Add a widget, hold the line"
    assert greenlight.intents(ws(f"Merge !1: {t}"), mr(title=t)) == {"is_held": False, "stay_draft": False, "is_parked": False, "revisit_date": None}
    assert t not in decide_env.seen[-1]["body"]["state"]

    decide_env.configure(provider="local")
    off = ws(first["goal"])
    off["_revisit"] = first["_revisit"]
    assert greenlight.intents(off, mr())["revisit_date"] is None and "_revisit" not in off

    # when(): natural dates
    d0 = dt.date(2026, 11, 20)  # a Friday
    for text, want in [
        ("revisit 2026-12-01", "2026-12-01"),
        ("on Dec 3", "2026-12-03"),
        ("after 3rd January", "2027-01-04"),
        ("march 5, 2027", "2027-03-05"),
        ("tomorrow", "2026-11-21"),
        ("in 2 weeks", "2026-12-04"),
        ("in a day", "2026-11-21"),
        ("next week", "2026-11-23"),
        ("until monday", "2026-11-23"),
        ("next friday", "2026-11-27"),
        ("feb 30", None),
        ("soon", None),
    ]:
        assert greenlight.when(text, d0) == want, (text, greenlight.when(text, d0))
    assert greenlight.when("revisit Feb 29", dt.date(2024, 3, 1)) == "2028-02-29"
    assert greenlight.when("come back in 3 months", d0) == "2027-02-20"
    assert greenlight.when("next Friday after the 2026-11-21 release", d0) == "2026-11-27"
    assert greenlight.when("revisit this next Friday after Dec 3, 2099", d0) == "2099-12-04"
    assert greenlight.work_resumes_on("Pause work; revisit this next Friday after Dec 3, 2099") == "2099-12-04"


def test_confirm_model_hold_and_park_uses_separate_cache_entry(decide_env, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test")
    ws = lambda goal: {"project": "acme/widgets", "goal": goal, "comment": goal, "branch": "b"}

    def set_sequence(target_key, seq):
        calls = iter(seq)

        def _reply(path, body):
            val = next(calls)
            if val is None:
                return (500, {"error": "down"})
            ans = {}
            for qid, q in body["questions"].items():
                matched = next(k for k, (t, _) in greenlight.INTENTS.items() if t == _ins(q))
                ans[qid] = {"type": "noul", "noul": val if matched == target_key else 0.05}
            return (200, {"model": "jev-1", "usage": {"input_tokens": 1, "output_tokens": 1}, "answers": ans})

        decide_env.reply["fn"] = _reply

    # 1. Multi-intent flaky first "yes" triggers a real second HTTP ask; both cache entries are reused on repeat scans.
    for k in ("is_held", "is_parked"):
        decide_env.configure(provider="jev", fallback="local")
        set_sequence(k, [0.9, 0.05])
        assert not greenlight.intents(ws("Fix #614 and merge its PR"), {})[k], k
        assert len(decide_env.seen) == 2
        assert len(decide_env.seen[0]["body"]["questions"]) == 4
        assert [_ins(q) for q in decide_env.seen[1]["body"]["questions"].values()] == [greenlight.INTENTS[k][0]]
        assert not greenlight.intents(ws("Fix #614 and merge its PR"), {})[k], k
        assert len(decide_env.seen) == 2  # both batch and confirmation entries came from decide-cache.json

    # 2. When regexes already cover the other 3 intents (len(asked) == 1), the confirmation still misses cache.
    for k, goal in (
        ("is_parked", "Hold; keep draft; revisit 2099-12-03 to check status"),
        ("is_held", "Fix bug (parked); stay draft; revisit 2099-12-03"),
    ):
        decide_env.configure(provider="jev", fallback="local")
        set_sequence(k, [0.9, 0.05])
        assert not greenlight.intents(ws(goal), {})[k], (k, goal)
        assert len(decide_env.seen) == 2, (k, decide_env.seen)
        assert len(decide_env.seen[0]["body"]["questions"]) == 1
        assert len(decide_env.seen[1]["body"]["questions"]) == 1

    # 3. Both asks agreeing keeps the hold/park active.
    decide_env.configure(provider="jev", fallback="local")
    set_sequence("is_held", [0.9, 0.9])
    assert greenlight.intents(ws("Fix the widget, wait for QA before merging"), {})["is_held"]
    assert len(decide_env.seen) == 2

    # 4. Transient failure on confirmation fails closed (uncached "local") and recovers on the next scan.
    decide_env.configure(provider="jev", fallback="local")
    set_sequence("is_held", [0.9, None, 0.05])
    assert greenlight.intents(ws("Fix #614 and merge its PR"), {})["is_held"]
    assert len(decide_env.seen) == 2
    assert not greenlight.intents(ws("Fix #614 and merge its PR"), {})["is_held"]
    assert len(decide_env.seen) == 3  # batch hit cache; failed confirmation was uncached and retried


def test_agent_overlay_local_and_model(decide_env, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test")
    decide_env.configure(provider="local")
    tails: dict[str, list[str]] = {}
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"terminal": {"tail": tails["other"] if "other" in a else tails["t"]}})
    greenlight.CONFIG["agents"] = ["claude", "codex", "gemini"]
    terms = {"w": [{"handle": "term-1", "agentIdentity": "codex", "lastOutputAt": 1}]}

    def overlay(tail, state="done", owner="agent", typ="codex", action="Fix CI"):
        tails["t"] = tail
        if terms.get("w"):
            terms["w"][0]["agentIdentity"] = typ
        pane = terms.get("w", [{}])[0]
        key = f"{pane['tabId']}:{pane['leafId']}" if pane.get("tabId") and pane.get("leafId") else None
        w = {"id": "w", "next": {"owner": owner, "action": action}, "agent": {"state": state, "type": typ, "pane_key": key, "last": "Which one?"}}
        greenlight.agent_overlay(w, terms)
        return w

    w = overlay(["Not logged in. Run `codex login`.", "› "])
    assert w["next"]["owner"] == "me" and "logged out" in w["next"]["action"] and "term-1" in w["next"]["action"]

    terms["w"].append({"handle": "other", "agentIdentity": "claude", "lastOutputAt": 2})
    tails["other"] = ["API Error: 401 Unauthorized"]
    w = overlay(["All done.", "› "])
    assert w["next"]["owner"] == "agent" and w["agent"]["terminal"] == "term-1"
    terms["w"].pop()

    terms["w"][0].update(tabId="tab-1", leafId="leaf-1")
    terms["w"].append({"handle": "other", "agentIdentity": "codex", "tabId": "tab-2", "leafId": "leaf-2", "lastOutputAt": 3})
    tails["t"] = ["All done.", "› "]
    w = {"id": "w", "next": {"owner": "agent", "action": "Fix CI"}, "agent": {"state": "done", "type": "codex", "pane_key": "tab-1:leaf-1", "last": ""}}
    greenlight.agent_overlay(w, terms)
    assert w["next"]["owner"] == "agent" and w["agent"]["terminal"] == "term-1"
    terms["w"].pop()

    w = overlay(["You've hit your usage limit.", "› "])
    assert w["next"]["agent"] == "claude" and "[codex out of tokens: dispatch with claude]" in w["next"]["action"]
    w = overlay(["You've hit your usage limit.", "❯ "], typ="claude")
    assert w["next"]["agent"] == "codex"
    greenlight.CONFIG["agents"] = ["claude", "antigravity"]  # the tab's agent by its config name, not config's first agent
    w = overlay(["You've hit your usage limit.", "❯ "], typ="agy")
    assert w["next"]["agent"] == "claude" and "[antigravity out of tokens: dispatch with claude]" in w["next"]["action"], w["next"]
    greenlight.CONFIG["agents"] = ["claude", "codex", "gemini"]
    w = overlay(["• Working (3s • esc to interrupt)"])
    assert w["next"]["owner"] == "working"
    w = overlay(["Not logged in. Run `codex login`.", "› "], state="working")
    assert w["next"]["owner"] == "me" and "logged out" in w["next"]["action"]
    w = overlay(["You've hit your usage limit.", "› "], state="working")
    assert "out of tokens" in w["next"]["action"]
    w = overlay(["You've hit your usage limit.", "› "], state="waiting")
    assert "out of tokens" in w["next"]["action"] and w["next"]["agent"] == "claude"

    greenlight.CONFIG["agents"] = ["codex"]
    w = overlay(["You've hit your usage limit.", "› "], state="working")
    assert w["next"]["owner"] == "me" and "wait for reset" in w["next"]["action"]
    greenlight.CONFIG["agents"] = ["claude", "codex", "gemini"]

    w = overlay(["› half a brief"])
    assert w["next"]["owner"] == "me" and "unsent" in w["next"]["action"]
    w = overlay(["oops: same error again and again here"] * 6)
    assert w["next"]["owner"] == "me" and "loop" in w["next"]["action"]
    w = overlay(["All done.", "› "])
    assert w["next"] == {"owner": "agent", "action": "Fix CI"} and w["agent"]["screen"]["state"] == "finished"
    w = overlay(["Which one?", "› 1. Keep", "  2. Port"], state="waiting")
    assert w["next"]["owner"] == "me" and w["next"]["action"].startswith("agent is waiting on you")
    w = overlay(["› fix the tests"], state="waiting")
    assert w["next"]["owner"] == "me" and "draft sits unsent" in w["next"]["action"]
    w = overlay(["Which branch should I use?", "› "], state="done")
    assert w["next"]["owner"] == "me" and "waiting on you" in w["next"]["action"]
    w = overlay(["Choose a branch:", "1. main", "2. feature", "› "], state="done")
    assert w["next"]["owner"] == "me" and "waiting on you" in w["next"]["action"]
    w = overlay(["Please choose a branch before I continue?", "› "], state="done")
    assert w["next"]["owner"] == "me" and "waiting on you" in w["next"]["action"]
    w = overlay(["✶ Running tests… (40s · esc to interrupt)"], state="waiting")
    assert w["agent"]["state"] == "working" and w["next"]["owner"] == "working"
    w = overlay(["Not logged in. Run `codex login`.", "❯ "], state="waiting")
    assert "logged out" in w["next"]["action"]
    w = overlay(["Done.", "❯ "], state="waiting")
    assert w["next"]["owner"] == "me"
    w = overlay(["✶ Running tests… (40s · esc to interrupt)"], state="waiting", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "working"
    w = overlay(["✶ Running tests… (40s · esc to interrupt)"], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "working"
    w = overlay(["Done.", "› "], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "greenlight"

    w = {"id": "w", "next": {"owner": "greenlight", "action": "merge"}, "agent": {"state": "working", "type": "codex", "last": ""}}
    tails["t"] = ["Done.", "› "]
    greenlight.agent_overlay(w, terms)
    assert w["next"]["owner"] == "working"
    w = {"id": "w", "next": {"owner": "agent", "action": "Fix CI"}, "agent": {"state": "waiting", "type": "codex", "last": "Approve command?"}}
    tails["t"] = ["• Working (3s • esc to interrupt)"]
    greenlight.agent_overlay(w, terms)
    assert w["next"]["owner"] == "me" and w["agent"]["state"] == "waiting"

    w = overlay(["Fixed CI and updated the tests.", "› "], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "greenlight"
    w = overlay(["The fix is in place.", "› "], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "greenlight"
    w = overlay(["The fix is in place.", "› "], state="working")
    assert w["agent"]["state"] == "done" and w["next"]["owner"] == "agent"
    w = overlay(["Fixed CI.", "› ", "? for shortcuts"], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "greenlight"
    w = overlay(["Fixed CI.", "╭────╮", "│ > Type your message │", "╰────╯"], state="working", owner="greenlight", action="merge", typ="gemini")
    assert w["next"]["owner"] == "greenlight"
    w = overlay(["Fixed CI.", "┃"], state="working", owner="greenlight", action="merge", typ="opencode")
    assert w["next"]["owner"] == "greenlight"
    w = overlay(["Fixed CI.", "╭──╮", "❯", "╰──╯"], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "greenlight"
    w = overlay(["Fixed CI and updated the tests.", "› "], state="working")
    assert w["agent"]["state"] == "done" and w["next"]["owner"] == "agent"
    w = overlay(["› "], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "working"
    w = overlay(["Running tests...", "› "], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "working"
    w = overlay(["Error: 401 Unauthorized", "› "], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "working" and w["agent"]["screen"]["state"] == "finished"
    for tail in (["Not logged in. Run `codex login`.", "› "], ["You've hit your usage limit", "› "], ["› half typed"]):
        w = overlay(tail, state="working", owner="greenlight", action="merge")
        assert w["next"]["owner"] == "me" and w["agent"]["state"] == "done", w

    decide_env.configure(provider="jev")
    decide_env.jev_answers(lambda q: {"type": "choice", "probabilities": {k: (0.4 if k == "working" else 0.6 / 6) for k in q["criteria"]}})
    w = overlay(["Fixed CI.", "› "], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "greenlight"
    decide_env.jev_answers(lambda q: {"type": "choice", "probabilities": {k: (0.9 if k == "finished" else 0.1 / 6) for k in q["criteria"]}})
    w = overlay(["Running tests..."], state="working", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "working"
    w = overlay(["Running tests..."], state="working")
    assert w["next"]["owner"] == "working" and w["agent"]["state"] == "working"
    w = overlay(["Allow command?", "› 1. Yes", "  2. No"], state="waiting")
    assert w["next"]["owner"] == "me" and w["agent"]["screen"]["state"] == "waiting_for_user", w
    w = overlay(["• Working (3s • esc to interrupt)", "› Ask Codex to do anything"], state="working")
    assert w["next"]["owner"] == "working" and w["agent"]["screen"]["state"] == "working", w
    w = overlay(["Error: ENOENT cannot open file foo.txt, retrying"] * 5 + ["› Ask Codex to do anything"], state="working")
    assert w["agent"]["screen"]["state"] == "stuck_looping" and w["next"]["owner"] == "me", w
    for failure in ("Not logged in. Run `codex login`.", "You've hit your usage limit"):
        w = overlay([failure, "› "], state="working")
        assert w["agent"]["screen"]["state"] in ("logged_out", "rate_limited") and w["agent"]["screen"]["provider"] == "local", w
    w = overlay(["› fix the tests please"], state="working")
    assert w["next"]["owner"] == "me" and "unsent" in w["next"]["action"]

    decide_env.jev_answers(lambda q: {"type": "choice", "probabilities": {k: (0.6 if k == "finished" else 0.4 / 6) for k in q["criteria"]}})
    w = overlay(["Not logged in. Run `codex login`.", "❯ "], state="done")
    assert w["next"]["owner"] == "me" and "logged out" in w["next"]["action"]

    decide_env.jev_answers(lambda q: {"type": "choice", "probabilities": {k: (0.9 if k == "finished" else 0.1 / 6) for k in q["criteria"]}})
    w = overlay(["⏺ Background command finished", "Done.", "❯ "], state="waiting")
    assert w["agent"]["state"] == "done" and w["next"] == {"owner": "agent", "action": "Fix CI"}, w
    w = overlay(["Finished final handoff", "› "], state="working")
    assert w["agent"]["state"] == "done" and w["next"]["owner"] == "agent"
    w = overlay(["Done.", "❯ "], state="waiting", owner="greenlight", action="merge")
    assert w["next"]["owner"] == "me" and w["next"]["action"].startswith("agent is waiting on you")
    w = overlay(["x"], state="waiting", owner="ci", action="pipeline running")
    assert w["next"]["owner"] == "me"

    terms.clear()
    w = overlay(["You've hit your usage limit."])
    assert w["next"] == {"owner": "agent", "action": "Fix CI"}


def test_haiku_provider_on_codex_and_agy(decide_env, monkeypatch):
    # haiku_model may be any model: a Codex or agy one runs on that CLI, toolless, never the Messages API
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    asked = []
    def ask(prompt, model=None, effort=None, timeout=None, cwd=None, **kw):
        asked.append((model, cwd, timeout))
        return "Sure:\n" + json.dumps({k: {"p_yes": 0.8} for k in _shape(prompt)}) + "\n"
    monkeypatch.setattr(harness, "ask", ask)
    for model, want in (("gpt-6-luna", "codex:gpt-6-luna"), ("gemini-3.8-flash-low", "agy:gemini-3.8-flash-low"),
                        ("agy:claude-sonnet-5-5-low", "agy:claude-sonnet-5-5-low")):
        decide_env.configure(provider="haiku", haiku_model=model)
        r = decide.bool("state", "Is it?")
        assert r["provider"] == "haiku" and r["value"] and asked[-1][0] == want and asked[-1][1] is None, (model, r, asked)
    assert decide_env.seen == []  # no Messages API call for a non-Claude model
    # _deadline caps timeout for agent_answer; manual haiku_model=None falls back to HAIKU cleanly
    decide_env.configure(provider="haiku", haiku_model="gpt-6-luna")
    decide.batch("state_dl", {"q": {"kind": "bool", "question": "ok?"}}, timeout=12)
    assert asked[-1][2] <= 12
    # claude:<model> still takes the Messages API fast path, and haiku_model=None doesn't crash
    decide_env.reply["fn"] = lambda path, body: (200, {
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": json.dumps({k: {"p_yes": 0.9} for k in body["output_config"]["format"]["schema"]["properties"]})}],
    })
    decide_env.configure(provider="haiku", haiku_model="claude:claude-haiku-5-5")
    r_api = decide.bool("state", "Is it?")
    assert r_api["provider"] == "haiku" and r_api["value"] and len(decide_env.seen) == 1
    assert decide_env.seen[0]["body"]["model"] == "claude-haiku-5-5"
    decide_env.configure(provider="haiku", haiku_model=None)
    assert decide.bool("state2", "Is it?")["provider"] == "haiku"
    monkeypatch.setattr(harness, "ask", lambda *a, **k: 'Interrupted:\n{"q0":{"p_yes":0.9}}')
    decide_env.configure(provider="haiku", haiku_model="opencode")
    assert decide.bool("cut", "Is it?")["provider"] == "local"
    monkeypatch.setattr(harness, "ask", lambda *a, **k: "not json")
    decide_env.configure(provider="haiku", haiku_model="gpt-6-luna")
    r = decide.bool("state", "Is it?")
    assert r["provider"] == "local" and "wasn't JSON" in r["error"], r


def test_config_sets_haiku_model(decide_env, capsys):
    assert decide.main(["config", "--haiku-model", "gpt-6-luna"]) == 0
    assert json.loads(capsys.readouterr().out)["haiku_model"] == "gpt-6-luna"
    assert decide.conf()["haiku_model"] == "gpt-6-luna"


def test_mixed_audit_keeps_evidence_on_requested_questions_only():
    qs = {k: decide.norm_q({"type": "bool", "question": k, "evidence": k == "scope"}) for k in ("scope", "tests")}
    prompt, schema, _ = decide.haiku_prompt("change", qs)
    assert prompt.endswith("q0: p_yes, evidence\nq1: p_yes")
    with pytest.raises(RuntimeError, match="invalid probability fields"):
        decide._claude_answers({"result": '{"q0":{"p_yes":1,"evidence":""},"q1":{"p_yes":1,"evidence":""}}'}, schema)


def test_custom_evidence_instruction_is_preserved_in_prompt_and_parsed():
    hint = "quote the exact text you think is personal data or a credential and say why"
    qs = {"safe": decide.norm_q({"type": "bool", "question": "Is this safe?", "evidence": hint})}
    assert qs["safe"]["evidence"] == hint
    prompt, schema, keys = decide.haiku_prompt("change", qs)
    assert f"if rejecting, {hint}, else an empty string." in prompt
    assert schema["properties"][keys["safe"]]["required"] == ["p_yes", "evidence"]
    got = decide.haiku_parse(qs, keys, schema, {keys["safe"]: {"p_yes": 0.1, "evidence": "'Jane Doe' — private name"}})
    assert got["safe"]["evidence"] == "'Jane Doe' — private name"


def test_evidence_on_a_choice_or_scale_question_is_ignored():
    # only bool questions get an evidence field: evidence=True elsewhere is ignored, as on main, never a KeyError
    qs = {"c": {**decide.norm_q({"question": "which?", "options": ["a", "b"]}), "evidence": True},  # norm_q drops it: put it back
          "s": {**decide.norm_q({"rubric": ["no", "yes"]}), "evidence": True}}
    _, schema, keys = decide.haiku_prompt("change", qs)
    got = decide.haiku_parse(qs, keys, schema, {keys["c"]: {"o0": 0.2, "o1": 0.8}, keys["s"]: {"o0": 0.1, "o1": 0.9}})
    assert got["c"]["choice"] == "b" and got["s"]["score"] > 0.5 and "evidence" not in got["c"] and "evidence" not in got["s"]


def test_haiku_cli_respects_deadline_cap(decide_env, monkeypatch):
    # BUG-CORE-11: haiku() claude -p subprocess caps timeout with c.get("_deadline")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")
    seen_timeouts = []

    def fake_run(cmd, *, timeout=None, **_kw):
        seen_timeouts.append(timeout)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": json.dumps({"q0": {"p_yes": 0.9}})}), "")

    with mock.patch.object(decide, "time", wraps=decide.time, monotonic=lambda: 100.0), \
            mock.patch.object(decide.subprocess, "run", side_effect=fake_run):
        res = decide.batch("state-dl", {"q": {"type": "bool", "question": "ok?"}}, timeout=12)
    assert res["q"]["provider"] == "haiku" and res["q"]["value"] is True
    assert seen_timeouts == [12.0]


def test_audit_keeps_working_across_api_and_subscription_limits(decide_env, signed_in_agents, monkeypatch):
    import audit

    monkeypatch.setenv("TYPESAFE_API_KEY", "jev-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-test")
    decide_env.configure(provider="jev", fallback="haiku")
    decide_env.reply["fn"] = lambda _path, _body: (429, {"error": {"type": "rate_limit_error"}})
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude", "agy", "codex"])
    monkeypatch.setattr(harness, "installed", lambda _: True)
    monkeypatch.setattr(harness, "binary", lambda h: h)
    monkeypatch.setattr(harness, "_takes_flag", lambda *a, **kw: False)
    calls = []

    def cli(cmd, *, input, **kw):  # noqa: A002 - subprocess.run's named stdin argument
        calls.append(cmd[0])
        if cmd[0] == "claude":
            assert "ANTHROPIC_API_KEY" not in kw["env"]
            return subprocess.CompletedProcess(cmd, 1, "", "You've hit your usage limit")
        if cmd[0] == "agy":
            result = {"status": "ERROR", "response": "You have exhausted your daily quota"}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"event": "result", "result": result}), "")
        out = {k: {"p_yes": 0.9} for k in _shape(input)}
        assert "--json" in cmd and "shell_tool" in cmd  # codex exec's real tool-free controls and event stream
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(out)}}, {"type": "turn.completed"}]
        return subprocess.CompletedProcess(cmd, 0, "".join(json.dumps(e) + "\n" for e in events), "")

    monkeypatch.setattr(harness.subprocess, "run", cli)
    monkeypatch.setattr(harness, "_run_agy_toolless", cli)
    questions = {"checked": {"type": "bool", "question": "Did the check pass?"}}
    assert audit.ask("first", questions)["checked"]["prob"] == 0.9
    assert [call["path"] for call in decide_env.seen] == ["/v1/systemone", "/v1/messages"]
    assert calls == ["claude", "agy", "codex"]
    assert audit.ask("second", questions)["checked"]["prob"] == 0.9
    assert len(decide_env.seen) == 2 and calls == ["claude", "agy", "codex", "codex"]


LOGGED_OUT = json.dumps({"type": "result", "is_error": True, "api_error": "no_credential",  # claude 2.1.341 -p, logged out
                         "result": "Not logged in \u00b7 Please run /login"})


@pytest.fixture()
def outage(decide_env, monkeypatch):
    """The real decide.batch -> haiku() -> `claude -p` path on a fake clock, claude's reply set by `reply`, no other harness
    to fall back to (harness.ask answers ""), and the ping path recorded instead of sent."""
    import orchestrate
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")
    clock, reply = [1_000_000.0], {"out": LOGGED_OUT}
    monkeypatch.setattr(decide.time, "time", lambda: clock[0])
    def run(cmd, **kw):
        if isinstance(reply["out"], tuple):  # (stdout, stderr)
            return subprocess.CompletedProcess(cmd, 1, *reply["out"])
        if reply["out"] != "ok":
            return subprocess.CompletedProcess(cmd, 1, reply["out"], "")
        out = {k: {"p_yes": 0.9} if "p_yes" in v else {o: 1 / len(v) for o in v} for k, v in _shape(kw["input"]).items()}
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"is_error": False, "result": json.dumps(out)}), "")

    monkeypatch.setattr(decide.subprocess, "run", run)
    monkeypatch.setattr(harness, "ask", lambda *a, **k: "")
    sent, resolved, open_keys = [], [], {}

    def ping(text, key=None, ws=(), kind=None, **kw):
        sent.append((key, kind, text))
        open_keys[key] = 1
        return {"asked": 1}

    monkeypatch.setattr(greenlight, "pinged", lambda update=None: dict(open_keys))
    monkeypatch.setattr(greenlight, "ping", ping)
    monkeypatch.setattr(greenlight, "resolve", lambda key, why: (resolved.append(key), open_keys.pop(key, None)))
    n = [0]

    def ask():
        n[0] += 1
        return decide.bool(f"state {n[0]}", "ok?")  # a new state each time: never a cache hit

    return types.SimpleNamespace(clock=clock, reply=reply, sent=sent, resolved=resolved, open_keys=open_keys, ask=ask,
                                 tick=lambda: orchestrate.phase_auth(clock[0]))


def test_a_login_outage_pings_once_after_15_minutes_and_clears_on_an_answer(outage):
    o = outage
    since = o.clock[0]
    assert o.ask()["provider"] == "local" and decide.auth_state()["since"] == since  # claude's own words survive the fallback
    o.clock[0] += 600
    o.ask()  # still failing 10 min in: the run keeps its start
    assert decide.auth_state() == {"since": since, "last": o.clock[0], "provider": "haiku"}
    assert o.tick() is None and not o.sent  # under 15 min: nothing yet
    o.clock[0] += 300
    o.ask()
    assert o.tick() == "pinged"
    assert [(k, kind) for k, kind, _ in o.sent] == [(f"@auth-outage:{int(since)}", "auth-outage")] and "/login" in o.sent[0][2]
    o.clock[0] += 1800
    o.ask()
    assert o.tick() is None and len(o.sent) == 1  # one ping per outage, not one per tick
    o.reply["out"] = "ok"
    assert o.ask()["provider"] == "haiku" and decide.auth_state() is None
    assert o.tick() == "resolved" and o.resolved == [f"@auth-outage:{int(since)}"] and not o.open_keys
    assert o.tick() is None and len(o.sent) == 1


def test_a_30_minute_tick_pings_30_minutes_into_an_outage(outage, monkeypatch):
    # the tick's first check comes before its own calls; the one at its end sees them, even when its scan fails
    import orchestrate
    o = outage

    def script(name, *a):
        if name == "greenlight.py":
            o.ask()  # this tick's own decide call
            return 1, "scan failed"
        return 0, ""

    monkeypatch.setattr(orchestrate, "script", script)
    results = []
    for _ in range(2):
        out = orchestrate.tick_and_auth()
        results.append((out["phases"]["auth"]["did"], out["phases"]["auth_end"]["did"]))
        o.clock[0] += 1800
    assert results == [(None, None), (None, "pinged")]  # the 2nd tick's own failure makes the run span 30 min
    assert "failed its login for 30 min" in o.sent[0][2]


@pytest.mark.parametrize("out", [
    json.dumps({"is_error": True, "api_error_status": 401, "result": "Failed to authenticate. API Error: 401 Unauthorized"}),
    json.dumps({"is_error": True, "result": "x" * 210 + "\nFailed to authenticate. API Error: 401 Unauthorized"}),
    ("Failed to authenticate. API Error: 401 Unauthorized", "(node:1) Warning: something took too long\n"),
])
def test_claude_s_own_401_opens_a_run(outage, out):  # claude -p 2.1.341 on a 401 body that isn't Anthropic-shaped
    outage.reply["out"] = out
    assert outage.ask()["provider"] == "local" and decide.auth_state(), out


@pytest.mark.parametrize("out", [
    json.dumps({"is_error": True, "api_error_status": 401, "result": "Failed to authenticate. API Error: 401 Unauthorized"}),
    ("", "Failed to authenticate. API Error: 401 Unauthorized\n"),  # stdout that isn't JSON
    ("[]", "Failed to authenticate. API Error: 401 Unauthorized\n"),  # JSON, but not an object: no .get to crash on
])
def test_claude_s_own_401_asks_the_next_harness(outage, monkeypatch, out):  # as its "Please run /login" does
    asked = []
    monkeypatch.setattr(harness, "ask", lambda *a, **k: asked.append(k.get("exclude")) or '{"q0": {"p_yes": 0.9}}')
    outage.reply["out"] = out
    assert outage.ask()["provider"] == "haiku" and asked == [("claude",)] and not decide.auth_state()


@pytest.mark.parametrize("reply", [
    {"result": '{"q0":{"p_yes":0.1,"p_yes":0.95}}'},
    {"result": '{"q0":{"p_yes":0.1},"q0":{"p_yes":0.95}}'},
    {"result": '{"q0":{"p_yes":NaN}}'},
    {"type": "progress", "result": '{"q0":{"p_yes":0.95}}'},
    {"structured_output": {"q0": {"p_yes": 0.95}}},
    {"structured_output": {}, "result": '{"q0":{"p_yes":0.95}}'},
    {"result": '{"q0":{"p_yes":0.95},"q1":{}}'},
    {"result": '{"q0":{"p_yes":0.95,"extra":1}}'},
    {"result": '{"q0":{"p_yes":"0.95"}}'},
])
def test_haiku_cli_rejects_tool_or_invalid_text_answers(decide_env, monkeypatch, reply):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    decide_env.configure(provider="haiku")
    decide_env.fake_claude.write_text(f"#!/usr/bin/env python3\nprint({json.dumps(reply)!r})\n")
    assert decide.bool("scratch", "Did the task finish?")["provider"] == "local"


def test_the_prompt_shows_the_replys_shape_and_never_the_schema():
    # with the schema in the prompt, Haiku sent it back instead of its answers a third of the time
    qs = {"a": decide.norm_q({"question": "Is it?", "evidence": True}), "b": decide.norm_q({"question": "Which?", "options": ["x", "y"]})}
    text, schema, _ = decide.haiku_prompt("state", qs)
    prompt = decide._json_prompt(text, schema)
    want = '{"q0": {"p_yes": N, "evidence": T}, "q1": {"o0": N, "o1": N}}'
    assert prompt.endswith(want) and prompt.index(want) < prompt.index("STATE") and '"properties"' not in prompt
    assert _shape(prompt) == {"q0": {"p_yes": 0, "evidence": 1}, "q1": {"o0": 0, "o1": 0}}


def test_haiku_cli_asks_once_more_after_a_malformed_reply(decide_env, monkeypatch):
    # Haiku now and then sends the schema back instead of its answers; one bad reply must not fail a push gate
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    decide_env.configure(provider="haiku")
    n = decide_env.fake_claude.parent / "n"
    good, bad = json.dumps({"result": '{"q0":{"p_yes":0.95}}'}), json.dumps({"result": '{"type":"object","properties":{}}'})
    decide_env.fake_claude.write_text(f"#!/usr/bin/env python3\nimport pathlib\np = pathlib.Path({str(n)!r})\nk = int(p.read_text()) if p.exists() else 0\n"
                                      f"p.write_text(str(k + 1))\nprint({good!r} if k else {bad!r})\n")
    assert decide.bool("scratch", "Did the task finish?")["provider"] == "haiku" and n.read_text() == "2"


@pytest.mark.parametrize(("lines", "provider", "runs", "held"), [
    # progress events before the result: the answer, as a fallback claude's is read
    (['{"type":"progress","message":"thinking"}', '{"type":"result","result":"{\\"q0\\":{\\"p_yes\\":0.95}}"}'], "haiku", 1, False),
    # progress events quoting a 429 and no result: model output, never a quota hold
    (['{"type":"progress","message":"HTTP 429 Too Many Requests"}'], "local", 1, False),
    # the same at a failed exit, one event or several: still model output, not the CLI's
    (['{"type":"progress","message":"HTTP 429 Too Many Requests"}', "EXIT1"], "local", 1, False),
    (['{"type":"progress","message":"thinking"}', '{"type":"progress","message":"HTTP 429 Too Many Requests"}', "EXIT1"], "local", 1, False),
    # a completed empty reply: no answer, and not asked again (agent_answer's empty reply isn't either)
    (['{"type":"result","result":""}'], "local", 1, False),
    # the CLI's own quota line, no envelope: held
    (["HTTP 429 Too Many Requests"], "local", 1, True),
    # an error result without a type: held, as a fallback claude's is
    (['{"is_error":true,"result":"HTTP 429 Too Many Requests"}'], "local", 1, True),
])
def test_claude_first_reads_its_output_as_a_fallback_claude_does(decide_env, monkeypatch, lines, provider, runs, held):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setitem(harness.CONFIG, "model_fallbacks", {"decide": []})
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude"])  # no installed codex or agy to fall back to
    monkeypatch.setattr(harness, "installed", lambda name: name == "claude")
    decide_env.configure(provider="haiku")
    n = decide_env.fake_claude.parent / "n"
    decide_env.fake_claude.write_text(f"#!/usr/bin/env python3\nimport pathlib\np = pathlib.Path({str(n)!r})\n"
                                      f"p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))\nprint({chr(10).join(x for x in lines if x != 'EXIT1')!r})\n"
                                      + ("raise SystemExit(1)\n" if "EXIT1" in lines else ""))
    assert decide.bool("scratch", "Did the task finish?")["provider"] == provider and n.read_text() == str(runs)
    assert bool(harness.is_capped("claude")) == held


@pytest.mark.parametrize("prose", ["The pane says:\nAPI Error: 401 Unauthorized\nso its agent is logged out.",
                                   "Not logged in \u00b7 Please run /login, the pane says"])
def test_a_prose_reply_is_no_login_failure(outage, monkeypatch, prose):
    # the model answered in prose: a 401 or logout it quotes from the state is the pane's, not System One's
    asked = []
    monkeypatch.setattr(harness, "ask", lambda *a, **k: asked.append(1) or "")
    reply = json.dumps({"is_error": False, "subtype": "success", "result": prose})
    monkeypatch.setattr(decide.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, reply, ""))
    assert outage.ask()["provider"] == "local" and not decide.auth_state() and not asked


def test_the_tick_command_checks_the_outage_again_at_its_end(outage, monkeypatch, capsys):
    import orchestrate
    o = outage
    o.ask()  # the last tick's failure
    o.clock[0] += 1800

    def script(name, *a):
        if name == "greenlight.py":
            o.ask()  # this tick's own, after its first check
            return 1, "scan failed"
        return 0, ""

    monkeypatch.setattr(orchestrate, "script", script)
    monkeypatch.setattr(sys, "argv", ["orchestrate.py", "tick", "--json"])
    with pytest.raises(SystemExit):
        orchestrate.main()
    phases = json.loads(capsys.readouterr().out)["phases"]
    assert phases["auth"]["did"] is None and phases["auth_end"]["did"] == "pinged" and len(o.sent) == 1


def test_a_logout_survives_a_fallback_reply_that_wont_validate(outage, monkeypatch):
    monkeypatch.setattr(harness, "ask", lambda *a, **k: '{"q0": {"p_yes": 1e999}}')  # parses, then fails validation
    assert outage.ask()["provider"] == "local" and decide.auth_state()


def test_only_a_login_failure_opens_a_run(outage):
    for out in ("max_tokens", json.dumps({"is_error": True, "result": "prompt is too long: 210000 tokens > 200000 maximum"}),
                json.dumps({"is_error": True, "result": "API Error: 403 permission_error forbidden"})):
        outage.reply["out"] = out
        assert outage.ask()["provider"] == "local" and decide.auth_state() is None, out


def test_a_new_run_after_a_quiet_gap_and_the_old_ping_resolves(outage):
    o = outage
    o.ask(); o.clock[0] += 900; o.ask()
    assert o.tick() == "pinged"
    first = o.sent[0][0]
    o.clock[0] += decide.AUTH_GAP_SECS  # System One switched off, say: no call, no answer, for 2 h
    assert o.tick() == "resolved" and o.resolved == [first]
    o.ask()  # one failure after the gap starts a new run: no instant ping for the old one's age
    assert decide.auth_state()["since"] == o.clock[0] and o.tick() is None and len(o.sent) == 1
    o.clock[0] += 900; o.ask()
    assert o.tick() == "pinged" and o.sent[1][0] == f"@auth-outage:{int(o.clock[0] - 900)}" != first


def test_a_recovery_between_ticks_resolves_the_old_ping_and_pings_the_new_outage(outage):
    o = outage
    o.ask(); o.clock[0] += 900; o.ask()
    assert o.tick() == "pinged"
    o.reply["out"] = "ok"
    o.ask()  # answered, between ticks
    o.reply["out"] = LOGGED_OUT
    o.clock[0] += 60; o.ask()  # and failing again before the next tick
    assert o.tick() == "resolved" and o.resolved == [o.sent[0][0]]
    o.clock[0] += 900; o.ask()
    assert o.tick() == "pinged" and len(o.sent) == 2 and o.sent[1][0] != o.sent[0][0]


@pytest.mark.parametrize("then,run_after", [(TimeoutError("timed out"), False),
                                           (RuntimeError("haiku: HTTP 401: invalid x-api-key"), True)])
def test_decide_test_clears_the_run_when_one_probe_answers(outage, monkeypatch, capsys, then, run_after):
    outage.ask()
    since = decide.auth_state()["since"]
    outage.clock[0] += 60
    calls = []

    def first_answers(state, qs, c):
        calls.append(1)
        if len(calls) > 1:
            raise then
        return {n: {"value": True, "prob": 0.9, "provider": "haiku"} for n in qs}

    monkeypatch.setitem(decide.BACKENDS, "haiku", first_answers)
    decide.test()
    run = decide.auth_state()
    assert (run is not None) == run_after and (not run or run["since"] > since)  # an answer ends the old run either way


def test_decide_test_answering_clears_the_run(outage, capsys):
    outage.ask()
    assert decide.auth_state()
    outage.reply["out"] = "ok"
    decide.test()
    assert decide.auth_state() is None


def test_a_stale_login_failure_never_pings(gl_home, monkeypatch):
    import orchestrate
    (gl_home / "decide-auth.json").write_text(json.dumps({"since": 1000, "last": 1900, "provider": "haiku"}))
    monkeypatch.setattr(greenlight, "pinged", lambda update=None: {})
    monkeypatch.setattr(greenlight, "ping", lambda *a, **k: pytest.fail("pinged on a failure nobody has repeated for 2 h"))
    assert decide.auth_outage(1900 + decide.AUTH_GAP_SECS) is None and orchestrate.phase_auth(1900 + decide.AUTH_GAP_SECS) is None
    assert decide.auth_outage(1900 + decide.AUTH_GAP_SECS - 1)  # the boundary


def test_full_sends_own_model_neither_opens_nor_closes_the_run(outage):
    # decide.choice(model=X) asks full send's model, not the configured chain: its login says nothing about that chain's
    o = outage
    full_send = lambda: decide.choice(f"fs {o.clock[0]}", "which?", ["a", "b"], model="claude-sonnet-5-5")
    assert full_send()["provider"] == "local" and decide.auth_state() is None  # a logged-out full-send model opens no run
    o.ask()
    since = decide.auth_state()["since"]
    o.reply["out"] = "ok"
    o.clock[0] += 600
    assert full_send()["provider"] == "haiku" and decide.auth_state()["since"] == since  # nor does its answer close one


def test_a_login_line_after_long_stderr_noise_still_opens_a_run(outage):
    # stdout that isn't JSON: claude's stderr comes first, and warnings ahead of the login line once hid it past 200 chars
    noise = "\n".join(f"(node:4242) Warning: MCP server {i} took too long to start, skipping" for i in range(6))
    outage.reply["out"] = ("", f"{noise}\nInvalid API key \u00b7 Please run /login\n")
    assert len(noise) > 200 and outage.ask()["provider"] == "local" and decide.auth_state()


def test_haiku_cli_uses_first_uncapped_listed_login(decide_env, monkeypatch, tmp_path):
    # With subscriptions listed, `_haiku_cli` runs on the first uncapped listed login (never an unlisted inherited dir),
    # its success clears no other listed login's cap, and an unrelated bare-login limit does not block a free listed login.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    decide_env.configure(provider="haiku")
    subs = [{"id": "work", "config_dir": str(tmp_path / "a")}, {"id": "home", "config_dir": str(tmp_path / "b")}]
    monkeypatch.setitem(greenlight.CONFIG["harnesses"], "claude", {"bin": str(decide_env.fake_claude), "subscriptions": subs})
    ran = decide_env.fake_claude.parent / "ran"
    decide_env.fake_claude.write_text(f"#!/usr/bin/env python3\nimport os, pathlib\n"
                                      f"pathlib.Path({str(ran)!r}).write_text(os.environ.get('CLAUDE_CONFIG_DIR', 'inherited'))\n"
                                      f"print({json.dumps({'type': 'result', 'result': '{\"q0\":{\"p_yes\":0.95}}'})!r})\n")
    harness.record_limit("claude#work", "You've hit your 5-hour limit")
    assert decide.bool("scratch", "Did the task finish?")["provider"] == "haiku" and ran.read_text() == str(tmp_path / "b")
    assert harness.is_capped("claude#work") == "cooldown", "a success on home clears no other listed login"
    harness.record_limit("claude", "You've hit your 5-hour limit")
    again = decide.bool("scratch", "Did the task finish again?")
    assert ran.read_text() == str(tmp_path / "b"), "a free listed login still answers directly"
    assert again["provider"] == "haiku" and again["value"] is True and "error" not in again, again
    harness.record_limit("claude#home", "You've hit your 5-hour limit")
    assert harness.is_capped("claude") == "cooldown", "once both listed logins are capped, claude is capped"


@pytest.mark.parametrize(("primary", "backup"), [("claude", "agy"), ("agy", "codex"), ("codex", "claude")])
def test_tool_free_decisions_and_quota_chain(decide_env, signed_in_agents, monkeypatch, primary, backup):
    """Exercise argv, stdin, envelopes, workspace cleanup, cooldown and cache through real subprocesses, with the production
    tool controls (no synthetic switch): each CLI checks the flags it gets and answers in its real output format."""
    home = decide_env.home
    agy_home = home / "agy-home"
    agy_home.mkdir()
    (agy_home / "antigravity-oauth-token").write_text(json.dumps({"token": {"access_token": "tok", "refresh_token": "ref"}}))
    monkeypatch.setenv("AGY_HOME", str(agy_home))
    for name in (primary, backup):
        exe = home / name
        exe.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv
exe = Path(args[0])
name = exe.name
text = sys.stdin.read()
assert '--output-schema' not in args and '--json-schema' not in args
if name == 'claude':
    assert args[args.index('--tools') + 1] == '' and '--safe-mode' in args
elif name == 'codex':
    off = {args[i + 1] for i, a in enumerate(args) if a == '--disable'}
    assert {'shell_tool', 'unified_exec', 'code_mode_host', 'apps', 'plugins', 'browser_use', 'computer_use', 'multi_agent'} <= off
    assert '--json' in args and '--ignore-user-config' in args and 'default_permissions="none"' in args
    assert 'permissions.none.filesystem={":minimal"="none"}' in args and args[args.index('-s') + 1] == 'read-only'
else:
    policy = json.loads(args[args.index('--settings') + 1])
    assert {'read_file(*)', 'view_file(*)', 'run_command(*)', 'search_web(*)', 'call_mcp_tool(*)'} <= set(policy['permissions']['deny'])
    assert policy['allowNonWorkspaceAccess'] is False and '--disable-slash-commands' in args
if name == 'agy':
    text = json.loads(text)['message']['content']
shape = json.loads(text.rsplit('JSON object: ', 1)[1].replace(': N', ': 0'))
with (exe.parent / 'paths').open('a') as f:
    print(Path.cwd(), file=f)
assert shape == {'q0': {'p_yes': 0}, 'q1': {'o0': 0, 'o1': 0}, 'q2': {'o0': 0, 'o1': 0}}, shape
assert 'QUESTIONS' in text
mode = os.environ['MODE']
with (exe.parent / 'calls').open('a') as f:
    print(mode, name, file=f)
if mode == 'quota' and name == 'claude':
    print(json.dumps({'type':'result','is_error':True,'result':'HTTP 429 Too Many Requests'}))
    sys.exit(0)
if mode == name:
    sys.exit('HTTP 429 Too Many Requests')
if mode == 'plain429':  # a quota line on stdout at exit 0, no envelope
    print('HTTP 429 Too Many Requests')
    sys.exit(0)
if mode == 'plainauth':  # a sign-in line on stdout at exit 0, no envelope
    print('Not logged in \u00b7 Please run /login')
    sys.exit(0)
if mode == 'mixed429':  # a plain warning on stdout, the quota line on stderr, exit 0
    print('warning: config file ignored')
    print('HTTP 429 Too Many Requests', file=sys.stderr)
    sys.exit(0)
data = {'q0': {'p_yes': 0.9}, 'q1': {'o0': 0.1, 'o1': 0.9}, 'q2': {'o1': 0.8, 'o0': 0.2}}
if mode == 'huge': data['q0']['p_yes'] = 10 ** 400
if mode == 'extra': data['q3'] = {}
if mode == 'wrong': data['q1']['o1'] = '0.8'
if mode == 'missing': del data['q2']['o1']
if mode == 'null': data['q1']['o1'] = None
if mode == 'extra_field': data['q0']['explanation'] = 42
if mode == 'bool': data['q2']['o0'] = True
cut, tool = mode == 'cut', mode == 'tool'
body = ('Sure:\\n' if mode == 'ack' else '[' if mode == 'array' else 'Interrupted: ' if mode == 'prose' else '') + json.dumps(data)
if mode == 'blank': body = '  '
if name == 'claude':
    print(json.dumps({'type':'result', 'subtype':'error_max_turns' if cut else 'success', 'result':body}))
elif name == 'agy':
    if tool:  # a denied read still ran a tool step
        print(json.dumps({'event':'step_update','step_update':{'step_index':1,'state':'ERROR','step_type':'tool','tool_name':'read_file'}}))
    print(json.dumps({'event':'result','result':{'status':'INTERRUPTED' if cut else 'SUCCESS','response':body}}))
else:
    print(json.dumps({'type':'thread.started','thread_id':'t'}))
    print(json.dumps({'type':'item.completed','item':{'id':'item_0','type':'error','message':'Code Mode is unavailable'}}))
    if tool:
        print(json.dumps({'type':'item.started','item':{'id':'item_1','type':'command_execution','command':'cat x'}}))
    print(json.dumps({'type':'item.completed','item':{'id':'item_2','type':'agent_message','text':body}}))
    print(json.dumps({'type':'turn.failed','error':{'message':'stream cut'}} if cut else {'type':'turn.completed','usage':{}}))
""")
        exe.chmod(0o700)
    monkeypatch.setitem(harness.CONFIG, "harnesses", {h: {"bin": str(home / h)} for h in (primary, backup)})
    monkeypatch.setitem(harness.CONFIG, "agents", [primary, backup])
    monkeypatch.setitem(harness.CONFIG, "model_fallbacks", {"decide": [backup]})
    decide_env.configure(provider="haiku", haiku_model=primary)
    questions = {"b": {"question": "ok?"}, "c": {"question": "which?", "options": ["a", "b"]}, "s": {"rubric": ["no", "yes"]}}

    def ask(mode, state=None):
        monkeypatch.setenv("MODE", mode)
        return decide.batch(state or mode, questions)

    malformed = ("extra", "wrong", "missing", "null", "extra_field", "bool", "cut", "array", "prose", "huge", "blank",
                 *(("tool",) if primary != "claude" else ()))
    for mode in malformed:
        assert {r["provider"] for r in ask(mode).values()} == {"local"}, mode
    assert not (home / "decide-cache.json").exists()
    for mode in ("valid", primary, "held"):
        got = ask(mode)
        assert got["b"]["prob"] == 0.9 and got["c"]["choice"] == "b" and got["s"]["score"] == 0.8, got
    calls = (home / "calls").read_text().splitlines()
    # a complete but malformed reply is asked once more (#597) whichever provider gave it; an interrupted or tool-using run isn't
    again = {m: 1 if m in ("cut", "tool", "blank") else 2 for m in malformed}  # an empty reply isn't re-asked either
    assert calls == [f"{mode} {primary}" for mode in malformed for _ in range(again[mode])] + [
        f"valid {primary}", f"{primary} {primary}", f"{primary} {backup}", f"held {backup}",
    ]
    assert harness.is_capped(primary) and not harness.is_capped(backup)
    # one acknowledgment line before the object: the same answer whether the provider is asked first or as the backup
    got = ask("ack")
    assert {r["provider"] for r in got.values()} == {"haiku"} and got["c"]["choice"] == "b"
    harness.clear_limit(primary)
    got = ask("ack", "ack again")  # a new state, so no cache: the primary answers it this time
    assert {r["provider"] for r in got.values()} == {"haiku"} and got["c"]["choice"] == "b"
    assert (home / "calls").read_text().splitlines()[-2:] == [f"ack {backup}", f"ack {primary}"]
    calls = (home / "calls").read_text().splitlines()
    if backup == "claude":
        harness.record_limit(primary, "HTTP 429 Too Many Requests")
        assert {r["provider"] for r in ask("quota").values()} == {"local"}
        assert (home / "calls").read_text().splitlines() == [*calls, "quota claude"]
        assert harness.is_capped("claude")
        harness.clear_limit("claude")
        assert {r["provider"] for r in ask("plain429").values()} == {"local"}
        assert harness.is_capped("claude"), "a plain quota line at exit 0 holds the backup too"
    # every writer, primary and backup: a plain quota or sign-in line at exit 0 is a provider error, never a tool step
    monkeypatch.setattr(harness, "installed", lambda h: h in (primary, backup))  # never this machine's own CLIs
    for mode, capped in (("plain429", True), ("plainauth", False), ("mixed429", True)):
        harness.clear_limit(primary)
        harness.clear_limit(backup)
        harness.clear_auth_failure(primary)
        harness.clear_auth_failure(backup)
        calls = (home / "calls").read_text().splitlines()
        assert {r["provider"] for r in ask(mode, f"{mode} every writer").values()} == {"local"}, mode
        assert (home / "calls").read_text().splitlines() == [*calls, f"{mode} {primary}", f"{mode} {backup}"], mode
        assert bool(harness.is_capped(primary)) is capped and bool(harness.is_capped(backup)) is capped, mode
    paths = (home / "paths").read_text().splitlines()
    assert len(paths) == len((home / "calls").read_text().splitlines())
    assert all(not Path(path).exists() for path in paths)


@pytest.mark.parametrize("out", [LOGGED_OUT, "You've hit your 5-hour limit"])
def test_a_pinned_model_never_takes_another_harness_answer(decide_env, monkeypatch, tmp_path, out):
    # issue 669: the Full send scope re-judge must be that model's answer. Unpinned, a logged-out or capped claude hands the
    # ask to any harness (whose answer is stamped "haiku"); pinned, only that model, on any of its logins, may answer,
    # directly inside _haiku_cli without re-entering harness.ask or running logged-out logins twice.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")
    work_dir, home_dir = tmp_path / "pin-work", tmp_path / "pin-home"
    work_dir.mkdir()
    home_dir.mkdir()
    calls_file, mode_file = tmp_path / "pin-calls.jsonl", tmp_path / "pin-mode.txt"
    decide_env.fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "sys.stdin.read()\n"
        f"cfg = os.environ.get('CLAUDE_CONFIG_DIR')\n"
        f"with pathlib.Path({str(calls_file)!r}).open('a') as f:\n"
        "    f.write(json.dumps({'cfg': cfg, 'argv': sys.argv}) + '\\n')\n"
        f"mode = pathlib.Path({str(mode_file)!r}).read_text().strip()\n"
        f"if mode == 'home_ok' and cfg == {str(home_dir)!r}:\n"
        "    print(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success', 'result': json.dumps({'q0': {'p_yes': 0.97}})}))\n"
        "    sys.exit(0)\n"
        f"print(json.dumps({{'type': 'result', 'is_error': True, 'result': {out!r}}}))\n"
        "sys.exit(1)\n"
    )
    decide_env.fake_claude.chmod(0o755)
    monkeypatch.setitem(
        greenlight.CONFIG["harnesses"],
        "claude",
        {
            "bin": str(decide_env.fake_claude),
            "subscriptions": [{"id": "work", "config_dir": str(work_dir)}, {"id": "home", "config_dir": str(home_dir)}],
        },
    )
    asked = []
    monkeypatch.setattr(harness, "ask", lambda prompt, **k: (asked.append(k), '{"q0": {"p_yes": 0.97}}')[1])
    q = {"q": {"type": "bool", "question": "In scope?", "context": "ctx"}}

    # 1. Both subscriptions fail -> pinned stays local, runs each subscription once, never calls harness.ask.
    mode_file.write_text("all_fail")
    pinned = decide.batch("rejudge", q, model="claude-opus-5-5", pinned=True)["q"]
    assert pinned["provider"] == "local" and not asked, (pinned, asked)
    seen = [json.loads(ln)["cfg"] for ln in calls_file.read_text().splitlines()]
    assert seen == [str(work_dir), str(home_dir)], seen

    # 1b. When all logins are already capped, a pinned call fails closed immediately without spawning claude or harness.ask.
    if out != LOGGED_OUT:
        calls_file.unlink()
        pinned_capped = decide.batch("rejudge already capped", q, model="claude-opus-5-5", pinned=True)["q"]
        assert pinned_capped["provider"] == "local" and "all logins capped" in pinned_capped.get("error", ""), pinned_capped
        assert not calls_file.exists() and not asked, asked

    # 2. Unpinned on the exact same model id falls through to harness.ask (and keeps its cache separate from pinned).
    calls_file.unlink(missing_ok=True)
    loose = decide.batch("rejudge", q, model="claude:claude-opus-5-5")["q"]
    assert loose["provider"] == "haiku" and asked and asked[0].get("fallbacks") is None, (loose, asked)

    # 3. Another login of the pinned model answers directly via _haiku_cli; loose cache isn't reused, harness.ask never runs.
    asked.clear()
    harness.clear_limit("claude")
    calls_file.unlink(missing_ok=True)
    mode_file.write_text("home_ok")
    pinned_ok = decide.batch("rejudge", q, model="claude-opus-5-5", pinned=True)["q"]
    assert pinned_ok["provider"] == "haiku" and pinned_ok["value"] is True and not asked, (pinned_ok, asked)
    seen = [json.loads(ln)["cfg"] for ln in calls_file.read_text().splitlines()]
    assert seen == [str(work_dir), str(home_dir)], seen

    # 4. Missing claude binary on a pinned call fails closed with a clear diagnostic and never calls harness.ask.
    monkeypatch.setitem(greenlight.CONFIG["harnesses"]["claude"], "bin", str(tmp_path / "no-such-claude"))
    pinned_missing = decide.batch("rejudge missing bin", q, model="claude-opus-5-5", pinned=True)["q"]
    assert pinned_missing["provider"] == "local" and "claude CLI not found" in pinned_missing.get("error", "") and not asked, pinned_missing


def test_a_pinned_model_on_another_harness_asks_it_alone(decide_env, monkeypatch):
    decide_env.configure(provider="haiku")
    asked = []
    monkeypatch.setattr(harness, "ask", lambda prompt, **k: (asked.append(k), '{"q0": {"p_yes": 0.97}}')[1])
    got = decide.batch("pinned codex", {"q": {"type": "bool", "question": "In scope?"}}, model="gpt-6.3-astra", pinned=True)["q"]
    assert got["provider"] == "haiku" and asked[0]["fallbacks"] == [] and asked[0]["model"].endswith("gpt-6.3-astra"), asked


def test_a_pinned_bare_harness_is_its_configured_model(decide_env, monkeypatch):
    # a Full send model of just "codex" pins codex's configured model; the cache follows that model, and with none set
    # there's nothing to pin to: no answer
    decide_env.configure(provider="haiku")
    asked = []
    monkeypatch.setattr(harness, "ask", lambda prompt, **k: (asked.append(k), '{"q0": {"p_yes": 0.97}}')[1])
    q = {"q": {"type": "bool", "question": "In scope?"}}
    monkeypatch.setitem(harness.CONFIG.setdefault("harnesses", {}), "codex", {"model": "gpt-6.3-astra"})
    assert decide.batch("bare", q, model="codex", pinned=True)["q"]["provider"] == "haiku" and asked[-1]["model"] == "codex:gpt-6.3-astra"
    monkeypatch.setitem(harness.CONFIG["harnesses"], "codex", {"model": "gpt-6.4"})
    assert decide.batch("bare", q, model="codex", pinned=True)["q"]["provider"] == "haiku" and asked[-1]["model"] == "codex:gpt-6.4"
    monkeypatch.setitem(harness.CONFIG["harnesses"], "codex", {})
    n = len(asked)
    assert decide.batch("bare", q, model="codex", pinned=True)["q"]["provider"] == "local" and len(asked) == n


@pytest.mark.parametrize("spec", ["Codex", " codex ", "CODEX", "codex"])
def test_a_pinned_model_reads_the_full_send_spec_as_full_send_does(decide_env, monkeypatch, spec):
    # fullsend.model() keeps any spec guardrails.parse takes; the pin must mean the same harness, never claude:<spec>
    decide_env.configure(provider="haiku")
    asked = []
    monkeypatch.setattr(harness, "ask", lambda prompt, **k: (asked.append(k), '{"q0": {"p_yes": 0.97}}')[1])
    monkeypatch.setitem(harness.CONFIG.setdefault("harnesses", {}), "codex", {"model": "gpt-6.3-astra"})
    assert decide._pin(spec) == "codex:gpt-6.3-astra"
    got = decide.batch(f"spec {spec}", {"q": {"type": "bool", "question": "In scope?"}}, model=spec, pinned=True)["q"]
    assert got["provider"] == "haiku" and asked[-1]["model"] == "codex:gpt-6.3-astra", asked
    assert decide._pin("not a model at all") is None


def test_haiku_cli_falls_back_when_claude_never_ran(decide_env, tmp_path, monkeypatch):
    """Older/broken claude exiting 1..127 with empty stdout falls back to codex; started/killed/pinned stay local."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")
    codex = tmp_path / "codex"
    codex_runs = tmp_path / "codex.runs"
    codex.write_text(f"#!/usr/bin/env python3\nimport json, pathlib, sys\n"
                     "if '--help' in sys.argv: sys.exit()  # the one probe for its flags isn't a run\n"
                     "sys.stdin.read()\n"
                     f"with pathlib.Path({str(codex_runs)!r}).open('a') as f: f.write('1')\n"
                     "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '{\"q0\":{\"p_yes\":0.9}}'}}))\n"
                     "print(json.dumps({'type': 'turn.completed'}))\n")
    codex.chmod(0o755)
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setitem(harness.CONFIG, "harnesses", {
        "claude": {"bin": str(decide_env.fake_claude)},
        "codex": {"bin": str(codex)},
    })
    q = {"q": {"type": "bool", "question": "Did it finish?"}}

    def run_case(tag, body, *, pinned=False):
        decide_env.fake_claude.write_text("#!/bin/sh\n" + body + "\n")
        decide_env.fake_claude.chmod(0o755)
        codex_runs.unlink(missing_ok=True)
        return decide.batch(f"state-{tag}", q, model="claude-haiku-5-5" if pinned else None, pinned=pinned)["q"]

    for tag, body in (
        ("flag", 'echo "error: unknown option \'--safe-mode\'" >&2; exit 1'),
        ("crash", "echo 'TypeError: undefined is not a function' >&2; exit 1"),
        ("nonode", "echo 'env: node: No such file or directory' >&2; exit 127"),
    ):
        ans = run_case(tag, body)
        assert ans["provider"] == "haiku" and ans["value"] is True and ans["prob"] == 0.9, (tag, ans)
        assert codex_runs.read_text() == "1" and decide.auth_state() is None

    pinned = run_case("pinned", 'echo "error: unknown option \'--safe-mode\'" >&2; exit 1', pinned=True)
    assert pinned["provider"] == "local" and not codex_runs.exists()
    started = run_case("started", "echo 'API Error: 500'; exit 1")
    assert started["provider"] == "local" and not codex_runs.exists()
    killed = run_case("killed", "kill -TERM $$")
    assert killed["provider"] == "local" and not codex_runs.exists()

    # With no fallback installed, the original claude -p error stays visible and does not open an auth outage
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude"])
    monkeypatch.setitem(harness.CONFIG, "harnesses", {"claude": {"bin": str(decide_env.fake_claude)}})
    alone = run_case("alone", 'echo "error: unknown option \'--safe-mode\'" >&2; exit 1')
    assert alone["provider"] == "local" and "unknown option '--safe-mode'" in alone.get("error", "") and decide.auth_state() is None


def test_haiku_cli_passes_low_effort_for_haiku_and_pinned_models(decide_env, monkeypatch):
    """_haiku_cli passes --effort low to claude -p for default haiku as well as pinned/explicit opus and sonnet calls."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")

    res_haiku = decide.bool("diff text haiku", "Is it ok?")
    assert res_haiku["provider"] == "haiku" and res_haiku["value"] is True
    args_haiku = json.loads((decide_env.home / "claude-args.json").read_text())
    assert args_haiku[args_haiku.index("--model") + 1] == "claude-haiku-5-5"
    assert "--effort" in args_haiku and args_haiku[args_haiku.index("--effort") + 1] == "low"

    res_opus = decide.batch(
        "diff text opus",
        {"q": {"type": "bool", "question": "In scope?"}},
        model="claude-opus-5-5",
        pinned=True,
    )["q"]
    assert res_opus["provider"] == "haiku" and res_opus["value"] is True
    args_opus = json.loads((decide_env.home / "claude-args.json").read_text())
    assert args_opus[args_opus.index("--model") + 1] == "claude-opus-5-5"
    assert "--effort" in args_opus and args_opus[args_opus.index("--effort") + 1] == "low"

    res_sonnet = decide.choice("diff text sonnet", "Which?", ["a", "b"], model="claude-sonnet-5-5")
    assert res_sonnet["provider"] == "haiku"
    args_sonnet = json.loads((decide_env.home / "claude-args.json").read_text())
    assert args_sonnet[args_sonnet.index("--model") + 1] == "claude-sonnet-5-5"
    assert "--effort" in args_sonnet and args_sonnet[args_sonnet.index("--effort") + 1] == "low"


def test_haiku_cli_uses_configured_claude_subscriptions_and_fails_over(decide_env, monkeypatch, tmp_path):
    """_haiku_cli iterates configured harnesses.claude.subscriptions with CLAUDE_CONFIG_DIR and per-sub caps."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")
    work_dir = tmp_path / "claude-work"
    home_dir = tmp_path / "claude-home"
    work_dir.mkdir()
    home_dir.mkdir()
    log_file = tmp_path / "claude-calls.jsonl"
    mode_file = tmp_path / "mode.txt"

    decide_env.fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "sys.stdin.read()\n"
        f"log = pathlib.Path({str(log_file)!r})\n"
        f"mode = pathlib.Path({str(mode_file)!r}).read_text().strip()\n"
        "cfg = os.environ.get('CLAUDE_CONFIG_DIR')\n"
        "with log.open('a') as f:\n"
        "    f.write(json.dumps({'cfg': cfg, 'argv': sys.argv}) + '\\n')\n"
        f"work, home = {str(work_dir)!r}, {str(home_dir)!r}\n"
        "if mode == 'work_only':\n"
        "    if cfg == work:\n"
        "        print(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success', 'result': json.dumps({'q0': {'p_yes': 0.92}})}))\n"
        "        sys.exit(0)\n"
        "    print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Not logged in \\u00b7 Please run /login'}))\n"
        "    sys.exit(1)\n"
        "if mode == 'work_logged_out_home_ok':\n"
        "    if cfg == home:\n"
        "        print(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success', 'result': json.dumps({'q0': {'p_yes': 0.88}})}))\n"
        "        sys.exit(0)\n"
        "    print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Not logged in \\u00b7 Please run /login'}))\n"
        "    sys.exit(1)\n"
        "if mode == 'work_limited_home_ok':\n"
        "    if cfg == home:\n"
        "        print(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success', 'result': json.dumps({'q0': {'p_yes': 0.91}})}))\n"
        "        sys.exit(0)\n"
        "    print(json.dumps({'type': 'result', 'is_error': True, 'result': \"You've hit your 5-hour limit\"}))\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Not logged in \\u00b7 Please run /login'}))\n"
        "sys.exit(1)\n"
    )
    decide_env.fake_claude.chmod(0o755)
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude"])
    monkeypatch.setattr(harness, "installed", lambda name: name == "claude")

    # 1. Single named subscription signed in; bare default directory is logged out.
    monkeypatch.setitem(
        greenlight.CONFIG["harnesses"],
        "claude",
        {"bin": str(decide_env.fake_claude), "subscriptions": [{"id": "work", "config_dir": str(work_dir)}]},
    )
    mode_file.write_text("work_only")
    r1 = decide.bool("diff text 1", "Is it ok?")
    assert r1["provider"] == "haiku" and r1["value"] is True and "error" not in r1, r1
    calls = [json.loads(ln) for ln in log_file.read_text().splitlines()]
    assert [c["cfg"] for c in calls] == [str(work_dir)], calls
    assert "--effort" in calls[0]["argv"] and calls[0]["argv"][calls[0]["argv"].index("--effort") + 1] == "low"

    # 2. Two subscriptions: work logged out, home signed in -> fails over to home with no auth outage.
    log_file.unlink()
    monkeypatch.setitem(
        greenlight.CONFIG["harnesses"],
        "claude",
        {
            "bin": str(decide_env.fake_claude),
            "subscriptions": [
                {"id": "work", "config_dir": str(work_dir)},
                {"id": "home", "config_dir": str(home_dir)},
            ],
        },
    )
    mode_file.write_text("work_logged_out_home_ok")
    r2 = decide.batch("diff text 2", {"q": {"type": "bool", "question": "Is it ok?"}})["q"]
    assert r2["provider"] == "haiku" and r2["value"] is True and "error" not in r2, r2
    calls = [json.loads(ln) for ln in log_file.read_text().splitlines()]
    assert [c["cfg"] for c in calls] == [str(work_dir), str(home_dir)], calls
    assert decide.auth_state() is None

    # 3. Two subscriptions: work hits rate limit -> recorded under claude#work, fails over to home,
    #    and next call skips capped work directly to home.
    log_file.unlink()
    mode_file.write_text("work_limited_home_ok")
    r3 = decide.bool("diff text 3", "Is it ok?")
    assert r3["provider"] == "haiku" and r3["value"] is True, r3
    assert harness.is_capped("claude#work", "claude-haiku-5-5") == "cooldown"
    assert harness.is_capped("claude#home", "claude-haiku-5-5") is None
    assert harness.is_capped("claude", "claude-haiku-5-5") is None
    calls = [json.loads(ln) for ln in log_file.read_text().splitlines()]
    assert [c["cfg"] for c in calls] == [str(work_dir), str(home_dir)], calls

    log_file.unlink()
    r4 = decide.bool("diff text 4", "Is it ok again?")
    assert r4["provider"] == "haiku" and r4["value"] is True, r4
    calls = [json.loads(ln) for ln in log_file.read_text().splitlines()]
    assert [c["cfg"] for c in calls] == [str(home_dir)], calls
    assert harness.is_capped("claude#work", "claude-haiku-5-5") == "cooldown"

    # 4. Both subscriptions logged out -> tries both uncapped subscriptions and records auth outage.
    harness.clear_limit("claude")
    log_file.unlink()
    mode_file.write_text("all_logged_out")
    r5 = decide.bool("diff text 5", "Is it ok?")
    assert r5["provider"] == "local" and decide.auth_state() is not None, r5
    calls = [json.loads(ln) for ln in log_file.read_text().splitlines()]
    assert [c["cfg"] for c in calls] == [str(work_dir), str(home_dir)], calls


def test_haiku_cli_mixed_model_limit_and_logout_preserves_claude_model_fallback(decide_env, monkeypatch, tmp_path):
    """A model-specific limit on one sub plus a login failure on another still falls back to another Claude model on the signed-in sub."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")
    work_dir, home_dir = tmp_path / "mix-work", tmp_path / "mix-home"
    work_dir.mkdir()
    home_dir.mkdir()
    log_file = tmp_path / "mix-calls.jsonl"

    decide_env.fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "sys.stdin.read()\n"
        "cfg = os.environ.get('CLAUDE_CONFIG_DIR')\n"
        "model = sys.argv[sys.argv.index('--model') + 1]\n"
        f"with pathlib.Path({str(log_file)!r}).open('a') as f:\n"
        "    f.write(json.dumps({'cfg': cfg, 'model': model}) + '\\n')\n"
        f"if cfg == {str(work_dir)!r}:\n"
        "    if model == 'claude-haiku-5-5':\n"
        "        print(json.dumps({'type': 'result', 'is_error': True, 'result': 'model_capacity_exhausted'}))\n"
        "        sys.exit(1)\n"
        "    print(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success', 'result': json.dumps({'q0': {'p_yes': 0.94}})}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Not logged in \\u00b7 Please run /login'}))\n"
        "sys.exit(1)\n"
    )
    decide_env.fake_claude.chmod(0o755)
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude"])
    monkeypatch.setitem(harness.CONFIG, "model_fallbacks", {"decide": ["claude:claude-sonnet-4-6"]})
    monkeypatch.setattr(harness, "installed", lambda name: name == "claude")
    monkeypatch.setitem(
        greenlight.CONFIG["harnesses"],
        "claude",
        {
            "bin": str(decide_env.fake_claude),
            "subscriptions": [{"id": "work", "config_dir": str(work_dir)}, {"id": "home", "config_dir": str(home_dir)}],
        },
    )

    # First call: work hits Haiku capacity limit, home is logged out -> agent_answer runs work on Sonnet without re-trying home.
    r1 = decide.bool("mixed diff 1", "Is it ok?")
    assert r1["provider"] == "haiku" and r1["value"] is True and decide.auth_state() is None, r1
    calls = [(c["cfg"], c["model"]) for c in (json.loads(ln) for ln in log_file.read_text().splitlines())]
    assert calls == [
        (str(work_dir), "claude-haiku-5-5"),
        (str(home_dir), "claude-haiku-5-5"),
        (str(work_dir), "claude-sonnet-4-6"),
    ], calls

    # Second call: work is already capped on Haiku so only home runs in _haiku_cli -> still preserves work on Sonnet.
    log_file.unlink()
    r2 = decide.bool("mixed diff 2", "Is it ok again?")
    assert r2["provider"] == "haiku" and r2["value"] is True and decide.auth_state() is None, r2
    calls = [(c["cfg"], c["model"]) for c in (json.loads(ln) for ln in log_file.read_text().splitlines())]
    assert calls == [
        (str(home_dir), "claude-haiku-5-5"),
        (str(work_dir), "claude-sonnet-4-6"),
    ], calls

    # Third call: when work is overall-capped (no Sonnet fallback can answer) and home is logged out, auth outage opens.
    monkeypatch.setitem(harness.CONFIG, "model_fallbacks", {})
    harness.record_limit("claude#work", "You've hit your 5-hour limit")
    log_file.unlink()
    r3 = decide.bool("mixed diff 3", "Is it ok with no fallback?")
    assert r3["provider"] == "local" and decide.auth_state() is not None, r3
    calls = [(c["cfg"], c["model"]) for c in (json.loads(ln) for ln in log_file.read_text().splitlines())]
    assert calls == [(str(home_dir), "claude-haiku-5-5")], calls


def test_haiku_cli_malformed_reply_retry_budget_shared_across_subs_and_fallback(decide_env, monkeypatch, tmp_path):
    """A malformed-reply retry spent on one subscription does not reset on the next subscription or in agent_answer."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    decide_env.configure(provider="haiku", haiku_model="claude-haiku-5-5")
    work_dir, home_dir = tmp_path / "retry-work", tmp_path / "retry-home"
    work_dir.mkdir()
    home_dir.mkdir()
    log_file = tmp_path / "retry-calls.jsonl"
    seq_file = tmp_path / "retry-seq.json"

    decide_env.fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "sys.stdin.read()\n"
        f"log = pathlib.Path({str(log_file)!r})\n"
        f"seq = json.loads(pathlib.Path({str(seq_file)!r}).read_text())\n"
        "idx = len(log.read_text().splitlines()) if log.exists() else 0\n"
        "with log.open('a') as f:\n"
        "    f.write(json.dumps({'cfg': os.environ.get('CLAUDE_CONFIG_DIR')}) + '\\n')\n"
        "item = seq[idx]\n"
        "print(json.dumps(item['out']))\n"
        "sys.exit(item['rc'])\n"
    )
    decide_env.fake_claude.chmod(0o755)
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude"])
    monkeypatch.setattr(harness, "installed", lambda name: name == "claude")
    monkeypatch.setitem(
        greenlight.CONFIG["harnesses"],
        "claude",
        {
            "bin": str(decide_env.fake_claude),
            "subscriptions": [{"id": "work", "config_dir": str(work_dir)}, {"id": "home", "config_dir": str(home_dir)}],
        },
    )

    bad = {"rc": 0, "out": {"type": "result", "is_error": False, "subtype": "success", "result": '{"wrong": 1}'}}
    limited = {"rc": 1, "out": {"type": "result", "is_error": True, "result": "You've hit your 5-hour limit"}}
    good = {"rc": 0, "out": {"type": "result", "is_error": False, "subtype": "success", "result": '{"q0": {"p_yes": 0.95}}'}}

    # 1. work: bad -> retry -> rate_limit; home: bad -> must fail immediately (3 calls, not 4).
    seq_file.write_text(json.dumps([bad, limited, bad, good]))
    r1 = decide.bool("retry subs diff", "Is it ok?")
    assert r1["provider"] == "local", r1
    calls = [json.loads(ln)["cfg"] for ln in log_file.read_text().splitlines()]
    assert calls == [str(work_dir), str(work_dir), str(home_dir)], calls

    # 2. Single sub: bad -> retry -> rate_limit -> agent_answer gets bad reply and must NOT retry again.
    harness.clear_limit("claude")
    log_file.unlink()
    monkeypatch.setitem(greenlight.CONFIG["harnesses"], "claude", {"bin": str(decide_env.fake_claude)})
    seq_file.write_text(json.dumps([bad, limited]))
    fallback_replies = iter(['{"wrong": 1}', '{"q0": {"p_yes": 0.95}}'])
    fallback_calls = []
    monkeypatch.setattr(harness, "ask", lambda *a, **k: (fallback_calls.append(k), next(fallback_replies))[1])
    r2 = decide.bool("retry fallback diff", "Is it ok?")
    assert r2["provider"] == "local" and len(fallback_calls) == 1, (r2, fallback_calls)
