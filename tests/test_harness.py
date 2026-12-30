"""Tests for scripts/harness.py argv builders, routing, and chat.Norm mappers across all harnesses."""
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

import greenlight
import harness
import harness_limits
from chat import Norm


@pytest.fixture()
def harness_env(gl_home, monkeypatch):
    monkeypatch.setattr(harness, "binary", lambda n: n)
    monkeypatch.setattr(harness, "_takes_flag", lambda b, flag, sub="": not sub)  # the installed CLI's --help: see test_claude_snapshot_probe
    monkeypatch.setattr(harness.diag, "version", lambda: "deadbeef")
    monkeypatch.setenv("CODEX_HOME", str(gl_home / "codex"))  # no models cache: an effort passes as asked
    return harness.CONFIG.setdefault("harnesses", {})


def test_argv_safe_defaults(harness_env):
    assert harness.argv("claude", "hi", model="m", sid="s1", system="SYS")[0] == [
        "claude", "-p", "--permission-mode", "acceptEdits", "--append-system-prompt", "SYS", "--system-prompt-snapshot", "off",
        "--model", "m", "--resume", "s1", "--settings", json.dumps(harness._with_claude_rm_guard(None)),
    ]
    cmd, text = harness.argv("codex", "hi", effort="max", system="SYS", stream=True)
    assert cmd == [
        "codex", "exec", "--skip-git-repo-check", "-c", "sandbox_mode=workspace-write",
        "--json", "-c", "model_reasoning_effort=max", "-",
    ], cmd
    assert text == "SYS\n\nhi"  # no system flag: the first message carries it...
    assert harness.argv("codex", "hi", sid="t1", system="SYS") == (
        ["codex", "exec", "resume", "t1", "--skip-git-repo-check", "-c", "sandbox_mode=workspace-write", "-"],
        "hi",
    )  # ...not a resumed one
    assert harness.argv("opencode", "hi", model="p/m", effort="high", sid="ses_1", stream=True)[0] == [
        "opencode", "run", "--format", "json", "-m", "p/m", "--variant", "high", "-s", "ses_1",
    ]
    with pytest.raises(ValueError, match="bypass"):
        harness.argv("pi", "hi")


@pytest.mark.parametrize("supported", [True, False])
def test_claude_snapshot_probe(gl_home, monkeypatch, supported):
    # Claude Code replays the first turn's system prompt on --resume unless --system-prompt-snapshot is off; a build
    # whose --help lacks the flag would reject it, so argv drops it and Chief refreshes instructions in the message.
    fake = gl_home / ("claude-new" if supported else "claude-old")
    flag = "  --system-prompt-snapshot <on|off>  Record the system prompt once" if supported else "  --model <model>"
    fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{flag}\nEOF\n")
    fake.chmod(0o700)
    monkeypatch.setattr(harness, "binary", lambda n: str(fake))
    cmd = harness.argv("claude", "hi", sid="s1", system="SYS")[0]
    assert ("--system-prompt-snapshot" in cmd) is supported
    if supported:
        assert cmd[cmd.index("--system-prompt-snapshot") + 1] == "off"
    assert harness.system_follows_resume("claude") is supported
    assert "--system-prompt-snapshot" not in harness.argv("claude", "hi", sid="s1")[0]  # no system prompt, nothing to refresh
    assert "--system-prompt-snapshot" not in harness.argv("claude", "hi", system="SYS")[0]  # a fresh call reads it anyway
    assert harness.system_follows_resume("codex") is False


def test_argv_bypass_and_interactive(harness_env):
    # bypass is opt-in, per harness
    harness_env.update(claude={"bypass": True}, codex={"bypass": True}, opencode={"bypass": True}, pi={"bypass": True})
    assert harness.argv("claude", "x")[0][2:4] == ["--permission-mode", "bypassPermissions"]
    assert "--dangerously-bypass-approvals-and-sandbox" in harness.argv("codex", "x")[0]
    assert harness.argv("opencode", "x")[0] == ["opencode", "run", "--auto"]
    assert harness.argv("pi", "x", effort="max", sid="u1", stream=True)[0] == [
        "pi", "-p", "--mode", "json", "--thinking", "xhigh", "--session", "u1",
    ]
    assert harness.interactive("opencode", "go") == ["opencode", "--auto", "--prompt", "go"]
    assert harness.interactive("pi", "") == ["pi"]


def test_interactive_takes_a_prompts_own_model_and_effort(harness_env):
    # Settings › Repositories › Prompts: a button's own model and effort, on the flags each CLI's --help names
    assert harness.interactive("claude", "go", model="claude-opus-5-5", effort="high") == [
        "claude", "--permission-mode", "acceptEdits", *harness.ask_hook("claude"), "--model", "claude-opus-5-5", "--effort", "high", "--", "go"]
    assert harness.interactive("codex", "go", model="gpt-5.5", effort="low")[-6:] == [
        "-m", "gpt-5.5", "-c", "model_reasoning_effort=low", "--", "go"]
    assert harness.model_args("agy", "claude-opus-5-5-high", "max") == ["--model", "claude-opus-5-5-high"]  # effort baked into the id
    assert harness.model_args("agy", "gemini-4-pro", "max") == ["--model", "gemini-4-pro", "--effort", "max"]
    assert harness.model_args("gemini", "gemini-4-pro", "high") == ["-m", "gemini-4-pro"]  # no interactive effort flag
    harness_env.update(claude={"model": "claude-sonnet-5-5"})
    assert harness.model_args("claude") == ["--model", "claude-sonnet-5-5"]  # none asked for: config's own, as before
    assert harness.model_args("claude", effort="bogus") == ["--model", "claude-sonnet-5-5"]


def test_claude_interactive_sends_plain_text_questions_to_ask_tool(harness_env):
    # a Stop hook on every interactive claude launch: a question asked in plain text goes back to AskUserQuestion
    flags = harness.ask_hook("claude")
    assert flags[0] == "--settings" and harness.ask_hook("codex") == [] and harness.ask_hook("agy") == []
    cmd = json.loads(flags[1])["hooks"]["Stop"][0]["hooks"][0]["command"]
    stop_script = next(w for w in shlex.split(cmd) if w.endswith("agent_hook.py"))
    assert "--claude-stop-ask" in cmd and cmd.endswith(" || true") and Path(stop_script).is_file(), cmd
    hooks = json.loads(flags[1])["hooks"]
    assert hooks["PreToolUse"][0]["matcher"] == "^AskUserQuestion$"
    assert hooks["PreToolUse"][1]["matcher"] == "^Bash$"
    guard_cmd = hooks["PreToolUse"][1]["hooks"][0]["command"]
    guard_script = next(w for w in shlex.split(guard_cmd) if w.endswith("agent_hook.py"))
    assert "--claude-guard-rm" in guard_cmd and Path(guard_script).is_file(), guard_cmd
    assert hooks["PostToolUse"][0]["matcher"] == "^(Edit|Write|MultiEdit|NotebookEdit)$"
    assert any("--relay artifact" in h["command"] for h in hooks["PostToolUse"][0]["hooks"])
    for event, token in (("SessionStart", "start"), ("UserPromptSubmit", "submit"),
                         ("PermissionRequest", "permission"), ("PreToolUse", "question"),
                         ("PostToolUse", "edit"), ("Stop", "stop")):
        assert any(f"--relay {token}" in h["command"] for group in hooks[event] for h in group["hooks"])
    headless = harness.argv("claude", "x")[0]
    headless_settings = json.loads(headless[headless.index("--settings") + 1])
    assert "Stop" not in headless_settings["hooks"]  # headless (chat.py) has no AskUserQuestion
    assert headless_settings["hooks"]["PreToolUse"][0]["matcher"] == "^Bash$"
    assert "--claude-guard-rm" in headless_settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]


def test_claude_bypass_skips_its_one_time_warning_for_the_session_only(harness_env, tmp_path):
    # issue 251: bypass mode's warning stalls a fresh launch until someone answers it. With bypass on, the one --settings
    # (merged with the Stop hook: a second --settings could replace the first) says skipDangerousModePermissionPrompt,
    # Claude's own key, so nothing is written to the user's settings.json. Safe mode never carries it.
    assert "skipDangerousModePermissionPrompt" not in json.loads(harness.ask_hook("claude")[1])
    harness_env.update(claude={"bypass": True})
    for cmd in (harness.interactive("claude", "go", cwd=str(tmp_path)), harness.interactive("claude", None)):
        assert cmd.count("--settings") == 1, cmd
        got = json.loads(cmd[cmd.index("--settings") + 1])
        assert got["skipDangerousModePermissionPrompt"] is True and got["hooks"]["Stop"], got
    headless = harness.argv("claude", "x")[0]
    headless_settings = json.loads(headless[headless.index("--settings") + 1])
    assert harness.ask_hook("codex") == [] and "skipDangerousModePermissionPrompt" not in headless_settings  # -p shows no warning
    assert headless_settings["hooks"]["PreToolUse"][0]["matcher"] == "^Bash$"
    harness_env.update(claude={"bypass": "yes"})  # strict True only, as the permission args
    assert "skipDangerousModePermissionPrompt" not in json.loads(harness.ask_hook("claude")[1])


def test_interactive_carries_headless_permissions(harness_env):
    # a terminal launch gets the same safe/bypass args as a headless run (agy once launched with neither and stopped on
    # every command); with bypass on, agy and codex also trust the worktree for that session so their trust dialogs can't stall it
    for name in ("claude", "codex", "agy", "gemini", "opencode"):
        safe = [a for a in harness.H[name]["safe"] if a != "--skip-trust"]  # no folder named: safe gemini trusts none
        assert harness.interactive(name, "go")[1:1 + len(safe)] == safe, name
    assert "--skip-trust" not in harness.interactive("gemini", "go")
    harness_env.update(claude={"bypass": True}, codex={"bypass": True}, agy={"bypass": True, "model": "gemini-4-neon-high"})
    assert harness.interactive("claude", "go") == ["claude", "--permission-mode", "bypassPermissions", *harness.ask_hook("claude"), "--", "go"]
    assert harness.interactive("codex", "go") == ["codex", "--dangerously-bypass-approvals-and-sandbox", "--", "go"]
    assert harness.interactive("agy", "go") == ["agy", "--dangerously-skip-permissions", "--model", "gemini-4-neon-high", "-i", "go"]
    cmd = harness.interactive("agy", "go", cwd="/w/ws-1")
    assert cmd[:2] == ["agy", "--dangerously-skip-permissions"] and cmd[-2:] == ["-i", "go"], cmd
    assert json.loads(cmd[cmd.index("--settings") + 1]) == {"trustedWorkspaces": ["/w/ws-1"]}
    assert harness.interactive("codex", "go", cwd="/w/ws.1") == [
        "codex", "--dangerously-bypass-approvals-and-sandbox", "-c", 'projects={"/w/ws.1"={trust_level="trusted"}}', "--", "go"]
    assert harness.interactive("claude", "go", cwd="/w/ws-1") == harness.interactive("claude", "go")  # no session-only trust
    harness_env["agy"] = {"bypass": "yes"}  # strict True only, as headless
    assert harness.interactive("agy", "go", cwd="/w/ws-1") == ["agy", "--mode", "accept-edits", "-i", "go"]
    assert harness.interactive("pi", "go") == ["pi", "--", "go"]  # no gate either way


def test_norm_opencode_events():
    # opencode run --format json (shapes from opencode 1.18's run command)
    n = Norm()
    assert n.opencode({"type": "step_start", "sessionID": "ses_1", "part": {}}) == []
    s = n.opencode({
        "type": "tool_use",
        "part": {"id": "p1", "tool": "bash", "state": {"status": "completed", "input": {"command": "ls"}, "output": "a\nb", "title": "ls"}},
    })
    assert [e["e"] for e in s] == ["step", "step_done"] and s[1]["ok"] and s[0]["detail"] == "ls", s
    assert n.opencode({"type": "text", "part": {"text": "pong"}})[1] == {"e": "text", "delta": "pong", "whole": True} and n.text == "pong"
    assert n.opencode({"type": "step_finish", "part": {"tokens": {"input": 10, "output": 2, "cache": {"read": 90, "write": 0}}}}) == [
        {"e": "usage", "context": 100}
    ]
    err = n.opencode({"type": "error", "error": {"name": "APIError", "data": {"message": "This API key has expired."}}})[0]
    assert err["e"] == "done" and not err["ok"] and "expired" in err["text"]


def test_norm_pi_events():
    # pi --mode json (pi-agent-core AgentEvent)
    p = Norm()
    assert p.pi({"type": "message_update", "assistantMessageEvent": {"type": "text_start"}}) == [{"e": "text_reset"}]
    assert p.pi({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "po"}}) == [{"e": "text", "delta": "po"}]
    s = p.pi({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "ls"}})[0]
    assert s["e"] == "step" and s["detail"] == "ls"
    assert p.pi({"type": "tool_execution_end", "toolCallId": "c1", "result": {"content": [{"type": "text", "text": "x"}]}, "isError": False})[0]["out"] == "x"
    p.pi({
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "pong"}],
            "stopReason": "stop",
            "usage": {"input": 5, "cacheRead": 50, "cacheWrite": 0},
        },
    })
    done = p.pi({"type": "agent_end", "messages": []})[0]
    assert done["ok"] and done["text"] == "pong" and done["context"] == 55, done


def test_gemini_argv_and_interactive(harness_env):
    # gemini: the text rides on stdin (no -p: a non-TTY stdin is headless), the system prompt in the first message
    cmd, text = harness.argv("gemini", "hi", model="gemini-4-neon", effort="high", system="SYS", stream=True)
    assert cmd == ["gemini", "--approval-mode", "auto_edit", "--skip-trust", "--output-format", "stream-json", "-m", "gemini-4-neon"], cmd
    assert text == "SYS\n\nhi"
    assert harness.argv("gemini", "hi", sid="uuid-1", system="SYS") == (
        ["gemini", "--approval-mode", "auto_edit", "--skip-trust", "--resume", "uuid-1"],
        "hi",
    )
    harness_env.update(gemini={"bypass": True})
    assert harness.argv("gemini", "x")[0] == ["gemini", "--approval-mode", "yolo", "--skip-trust"]
    assert harness.interactive("gemini", "go") == ["gemini", "--approval-mode", "yolo", "--skip-trust", "-i", "go"]
    assert harness.interactive("gemini", "") == ["gemini", "--approval-mode", "yolo", "--skip-trust"]


def test_route_model_to_harness(harness_env):
    # route: which harness runs a model id (chat's model, dash.py's --model)
    assert harness.route("claude-haiku-5-5") == ("claude", "claude-haiku-5-5") and harness.route(None) == ("claude", None)
    assert harness.route("gemini-4-neon-medium") == ("agy", "gemini-4-neon-medium") and harness.route("gemini") == ("gemini", None)
    assert harness.route("gemini-4-neon") == ("agy", "gemini-4-neon-medium")  # old saved choice
    assert harness.route("codex") == ("codex", None)
    assert harness.route("gemini-4-neon-medium", "codex") == ("agy", "gemini-4-neon-medium")  # a Gemini pick wins over llm_harness
    # every pick runs on the harness it names, whatever llm_harness is: claude, codex and agy for any model
    assert harness.route("claude-haiku-5-5", "codex") == ("claude", "claude-haiku-5-5")
    assert harness.route("gpt-6-luna") == ("codex", "gpt-6-luna") and harness.route("o4-mini", "agy") == ("codex", "o4-mini")
    assert harness.route("codex-mini-latest") == ("codex", "codex-mini-latest")
    assert harness.route("gpt-oss-120b-medium") == ("agy", "gpt-oss-120b-medium")  # agy's, not Codex's
    assert harness.route("agy:claude-opus-5-5-high") == ("agy", "claude-opus-5-5-high")  # a Claude model on agy
    assert harness.route("codex:some-new-model") == ("codex", "some-new-model") and harness.route("claude:opus") == ("claude", "opus")
    assert harness.route("opencode:p/m") == ("opencode", "p/m") and harness.route("agy:") == ("agy", None)
    assert harness.route("mystery-7", "codex") == ("codex", "mystery-7")  # an id that names no harness: llm_harness gets it
    assert harness.route("nope:x") == ("claude", "nope:x")  # not a harness prefix
    assert harness.harness_of("ollama") is None and harness.harness_of("") is None and harness.harness_of("orbit") is None


def test_codex_effort_follows_models_cache(harness_env, gl_home):
    (gl_home / "codex").mkdir()
    lv = lambda *e: [{"effort": x} for x in e]
    (gl_home / "codex" / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-old", "supported_reasoning_levels": lv("low", "medium", "high")},
        {"slug": "gpt-new", "supported_reasoning_levels": lv("low", "medium", "high", "xhigh", "max")},
        {"slug": "gpt-hidden", "visibility": "hide", "supported_reasoning_levels": lv("medium", "high")}]}))
    assert harness.codex_effort("gpt-old", "max") == "high" and harness.codex_effort("gpt-old", "xhigh") == "high"
    assert harness.codex_effort("gpt-new", "max") == "max" and harness.codex_effort("gpt-unknown", "max") == "max"
    assert harness.codex_effort("gpt-hidden", "low") == "medium"  # nothing at or below: its lowest, not highest
    assert harness.codex_effort(None, None) is None
    assert "model_reasoning_effort=high" in harness.argv("codex", "x", model="gpt-old", effort="max")[0]
    assert harness.argv("agy", "x", model="claude-opus-5-5", effort="high")[0][-2:] == ["--effort", "high"]
    assert "--effort" not in harness.argv("agy", "x", model="gemini-4-neon-low", effort="high")[0]  # its id carries one
    assert "--effort" not in harness.argv("agy", "x", model="gemini-4-neon-low")[0]


def test_codex_pin_survives_stale_catalog(harness_env, gl_home, monkeypatch):
    monkeypatch.setattr(harness, "installed", lambda name: name == "codex")
    slug = "gpt-6.3-astra"
    harness_env["codex"] = {"model": slug}
    (gl_home / "codex").mkdir()
    cache = gl_home / "codex" / "models_cache.json"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-6-astra"}]}))
    assert [m["id"] for m in harness.models()] == [slug, "gpt-6-astra", "codex"]
    cache.write_text(json.dumps({"models": [{"slug": slug, "display_name": "GPT-6.3-Astra"}]}))
    assert [m["name"] for m in harness.models()] == ["GPT-6.3-Astra", "Codex default"]
    cache.write_text(json.dumps({"models": [{"slug": slug, "visibility": "hide"}]}))
    assert [m["id"] for m in harness.models()] == ["codex"]


def test_models_lists_every_installed_harness(harness_env, gl_home, monkeypatch):
    (gl_home / "codex").mkdir()
    (gl_home / "codex" / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-6-luna", "display_name": "GPT-6-Luna"}, {"slug": "secret", "visibility": "hide"}, {"slug": "astra-9"}]}))
    monkeypatch.setattr(harness, "installed", lambda n: n in ("claude", "codex", "agy"))
    monkeypatch.setattr(harness.harness_models, "_fetch_claude_api", list)
    agy_out = "Fetching available models...\ngemini-4-neon-low\tGemini 4 Neon (Low)\nclaude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=agy_out, stderr="")
    monkeypatch.setattr(harness.subprocess, "run", run)
    ms = {m["id"]: m for m in harness.models()}
    sources = {i: m.pop("source") for i, m in ms.items()}  # every row names where it came from (KeyError otherwise)
    assert sources["gpt-6-luna"] == "cached" and sources["agy:claude-opus-5-5-high"] == sources["agy"] == "live"
    assert ms["claude-opus-5-5"]["harness"] == "claude" and ms["gpt-6-luna"] == {"id": "gpt-6-luna", "name": "GPT-6-Luna", "harness": "codex"}
    assert "secret" not in ms and "codex:secret" not in ms and ms["codex:astra-9"]["harness"] == "codex" and "codex" in ms
    assert ms["gemini-4-neon-low"]["name"] == "Gemini 4 Neon (Low)"
    assert ms["agy:claude-opus-5-5-high"] == {"id": "agy:claude-opus-5-5-high", "name": "Claude Opus 5.5 (High) · agy", "harness": "agy"}
    assert ms["agy"] == {"id": "agy", "name": "Antigravity default", "harness": "agy"}
    assert "opencode" not in ms and all(harness.route(i)[0] == m["harness"] for i, m in ms.items())
    harness.models()
    assert len(calls) == 1  # agy's list is cached for MODEL_CACHE_TTL


def _codex_events(text, *items):
    """`codex exec --json`'s stdout: any extra items, then the reply, then the completed turn."""
    events = [{"type": "thread.started"}, *({"type": "item.completed", "item": i} for i in items),
              {"type": "item.completed", "item": {"type": "agent_message", "text": text}}, {"type": "turn.completed"}]
    return "".join(json.dumps(e) + "\n" for e in events)


def test_ask_runs_the_picked_harness_toolless(signed_in_agents, harness_env, monkeypatch):
    seen = []
    def run(cmd, **kw):
        seen.append(cmd)
        out = ('{"event":"result","result":{"status":"SUCCESS","response":"hi"}}' if cmd[0] == "agy"
               else _codex_events("plain\n") if cmd[0] == "codex" else "plain\n")
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
    monkeypatch.setattr(harness.subprocess, "run", run)
    monkeypatch.setattr(harness, "_run_agy_toolless", run)
    assert harness.ask("p", "agy:claude-sonnet-5-5-low") == "hi" and seen[-1][:4] == ["agy", "--disable-slash-commands", "--settings",
                                                                                     harness.TEXT_CONTROLS["agy"][2]]
    assert "run_command(*)" in json.loads(seen[-1][3])["permissions"]["deny"]
    assert harness.ask("p", "gpt-6-luna", effort="low") == "plain\n"
    assert seen[-1][:2] == ["codex", "exec"] and "--json" in seen[-1] and "shell_tool" in seen[-1] and "gpt-6-luna" in seen[-1]
    assert harness.ask("p", None) == "plain\n" and seen[-1][-2:] == ["--model", "claude-haiku-5-5"]  # claude's cheap default
    assert harness.ask("p", None, default="codex") == "plain\n" and "-m" not in seen[-1]  # codex: its own default
    assert harness.answer("agy", '{"event":"result","result":{"status":"ERROR","response":"x"}}') == ""
    # a tool-free run that took a tool step anyway is no answer; the same stream from a tool-using run still is
    tool_step = '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"read_file"}}\n'
    agy_ok = '{"event":"result","result":{"status":"SUCCESS","response":"hi"}}'
    assert harness.answer("agy", tool_step + agy_ok, timed=True) == "" and harness.answer("agy", tool_step + agy_ok) == "hi"
    for item in ({"type": "command_execution", "command": "cat x"}, {"type": "mcp_tool_call"}, {"type": "web_search"}, {"type": "file_change"}):
        assert harness.answer("codex", _codex_events("hi", item), timed=True) == "", item
    assert harness.answer("codex", _codex_events("hi", {"type": "reasoning", "text": "r"}, {"type": "error", "message": "notice"}), timed=True) == "hi"
    assert harness.answer("codex", _codex_events("hi").replace('{"type": "turn.completed"}', '{"type": "turn.failed"}'), timed=True) == ""
    # Codex-only host: missing claude binary falls back cleanly to default harness
    monkeypatch.setattr(harness, "installed", lambda n: n == "codex")
    def missing_claude(cmd, **kw):
        seen.append(cmd)
        if cmd[0] == "claude":
            raise FileNotFoundError("claude")
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=_codex_events("codex fallback\n"), stderr="")
    monkeypatch.setattr(harness.subprocess, "run", missing_claude)
    assert harness.ask("p", "claude-haiku-5-5", default="codex") == "codex fallback\n" and seen[-1][:2] == ["codex", "exec"]
    monkeypatch.setattr(harness.subprocess, "run", lambda cmd, **kw: harness.subprocess.CompletedProcess(cmd, 1, stdout="error text", stderr=""))
    assert harness.ask("p", "claude-gone-1") == ""


def test_norm_gemini_events_and_retry():
    # gemini --output-format stream-json (JsonStreamEvent shapes from gemini-cli-core 0.70's output/types)
    g = Norm()
    assert g.gemini({"type": "init", "timestamp": "t", "session_id": "uuid-1", "model": "gemini-4-neon"}) == []
    assert g.gemini({"type": "message", "role": "user", "content": "hi"}) == []
    assert g.gemini({"type": "message", "role": "assistant", "content": "Let me ", "delta": True}) == [
        {"e": "text_reset"},
        {"e": "text", "delta": "Let me "},
    ]
    assert g.gemini({"type": "message", "role": "assistant", "content": "look.", "delta": True}) == [{"e": "text", "delta": "look."}]
    s = g.gemini({"type": "tool_use", "tool_name": "run_shell_command", "tool_id": "t1", "parameters": {"command": "ls", "description": "List files"}})[0]
    assert s["e"] == "step" and s["title"] == "List files" and s["detail"] == "ls" and s["call"] == "Bash(ls)", s
    m = g.gemini({"type": "tool_use", "tool_name": "read_many_files", "tool_id": "t3", "parameters": {"include": ["attachments/a.txt", "b.md"]}})[0]
    assert "attachments/a.txt" in m["detail"] and "attachments/a.txt" in m["call"], m  # attach.mentions reads detail/call: a read of an attachment is hidden
    r = g.gemini({"type": "tool_result", "tool_id": "t1", "status": "success", "output": "a\nb"})[0]
    assert r["e"] == "step_done" and r["ok"] and r["out"] == "a b", r
    assert not g.gemini({"type": "tool_result", "tool_id": "t2", "status": "error", "error": {"type": "x", "message": "denied"}})[0]["ok"]
    assert g.gemini({"type": "message", "role": "assistant", "content": "pong", "delta": True})[0] == {"e": "text_reset"}  # after a tool: a new block
    assert g.gemini({"type": "error", "severity": "warning", "message": "Retrying"}) == [{"e": "status", "text": "Retrying"}]
    done = g.gemini({"type": "result", "status": "success", "stats": {"input_tokens": 1200, "output_tokens": 9, "duration_ms": 800}})[0]
    assert done == {"e": "done", "ok": True, "text": "pong", "context": 0, "window": None, "ms": 800}, done

    f = Norm()
    f.gemini({"type": "error", "severity": "error", "message": "You have exhausted your daily quota on this model."})
    bad = f.gemini({"type": "result", "status": "error", "stats": {}})[0]
    assert not bad["ok"] and "quota" in bad["text"], bad
    assert Norm().gemini({"type": "result", "status": "error", "error": {"type": "API", "message": "model not found"}})[0]["text"] == "model not found"

    # a retry (same Norm): the new run's first delta resets the reply, not appends to the ignored one
    k = Norm()
    k.gemini({"type": "message", "role": "assistant", "content": "No response requested.", "delta": True})
    k.text = ""  # turn() before the retry
    k.gemini({"type": "init", "session_id": "uuid-2", "model": "gemini-4-neon"})
    assert k.gemini({"type": "message", "role": "assistant", "content": "real", "delta": True})[0] == {"e": "text_reset"}


def test_limit_and_dead_regexes():
    assert greenlight.LIMIT_RE.search("You have exhausted your daily quota on this model.")
    assert greenlight.LIMIT_RE.search("Your quota will reset after 3h")
    for other in ("OSError: [Errno 122] Disk quota exceeded", "grpc StatusCode.RESOURCE_EXHAUSTED", "Quota exceeded for quota metric 'reads'"):
        assert not greenlight.LIMIT_RE.search(other), other  # someone else's quota isn't the agent's usage limit
    assert greenlight.DEAD_RE.search("API key not valid. Please pass a valid API key.")
    assert greenlight.DEAD_RE.search("API key expired. Please renew the API key.")


def test_agy_argv_and_norm_events(harness_env):
    cmd, text = harness.argv("agy", "hi", model="gemini-4-neon-medium", system="SYS", stream=True)
    assert cmd == ["agy", "--mode", "accept-edits", "--input-format", "stream-json", "--output-format", "stream-json", "--model", "gemini-4-neon-medium"]
    assert json.loads(text)["message"]["content"] == "SYS\n\nhi"
    cmd, text = harness.argv("agy", "again", sid="conv-1", system="SYS")
    assert cmd == ["agy", "--mode", "accept-edits", "--input-format", "stream-json", "--output-format", "stream-json", "--conversation", "conv-1"]
    assert json.loads(text)["message"]["content"] == "again"

    a = Norm()
    assert a.agy({"event": "init", "conversation_id": "conv-1"}) == []
    assert a.agy({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "pong"}}) == [
        {"e": "text_reset"},
        {"e": "text", "delta": "pong"},
    ]
    step = {
        "event": "step_update",
        "step_update": {"step_index": 2, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "pwd"}}},
    }
    assert a.agy(step)[0]["detail"] == "pwd"
    step["step_update"].update(state="DONE", tool_info={"output": "Command exited with code 0.\n/tmp"})
    assert a.agy(step)[0]["ok"]
    step["step_update"].update(state="ERROR", tool_info={"error": "permission denied"})
    assert not a.agy(step)[0]["ok"]
    usage = a.agy({
        "event": "step_update",
        "step_update": {"step_type": "agent_response", "state": "DONE", "usage": {"input_tokens": 2217, "cache_read_tokens": 6819}},
    })
    assert usage == [{"e": "usage", "context": 9036}]
    assert a.agy({"event": "result", "result": {"status": "SUCCESS", "response": "pong", "duration_seconds": 1.5}})[0] == {
        "e": "done",
        "ok": True,
        "text": "pong",
        "context": 9036,
        "window": None,
        "ms": 1500,
    }
    denied = Norm().agy({"event": "result", "result": {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "command"}]}})[0]
    assert not denied["ok"] and "command" in denied["text"]


def test_harness_default_model(harness_env):
    # a harness's default model (harnesses.<name>.model): headless runs, and Orca launches (agy is Orca's "antigravity")
    harness_env["agy"] = {"model": "gemini-4-neon-high"}
    cmd = harness.argv("agy", "hi")[0]
    assert cmd[cmd.index("--model") + 1] == "gemini-4-neon-high", cmd
    assert harness.argv("agy", "hi", model="gemini-3.8-flash-medium")[0][-1] == "gemini-3.8-flash-medium"  # asked for wins
    assert "--model" not in harness.argv("codex", "hi")[0]  # none set: the CLI's own
    assert greenlight.orca_agent(("agent", "launch", "--agent", "agy", "--prompt", "p")) == [
        "agent", "launch", "--agent", "antigravity", "--prompt", "p", "--model", "gemini-4-neon-high"]
    assert greenlight.orca_agent(("agent", "launch", "--agent", "agy", "--model", "x"))[-2:] == ["--model", "x"]
    assert greenlight.orca_agent(("agent", "launch", "--agent", "claude")) == ["agent", "launch", "--agent", "claude"]
    assert greenlight.orca_agent(("worktree", "ps")) == ["worktree", "ps"]


def test_canonical_interactive_and_failover(harness_env, monkeypatch):
    # agy uses -i for interactive prompts; antigravity alias normalizes to agy; configured default models pass through
    assert harness.canonical("antigravity") == "agy" and harness.canonical("Claude") == "claude"
    assert harness.interactive("agy", "ship it") == ["agy", "--mode", "accept-edits", "-i", "ship it"]
    assert harness.interactive("antigravity", "ship it") == ["agy", "--mode", "accept-edits", "-i", "ship it"]
    assert harness.interactive("codex", "ship it") == ["codex", "-c", "sandbox_mode=workspace-write", "--", "ship it"]
    harness_env["agy"] = {"model": "gemini-4-neon-high"}
    harness_env["codex"] = {"model": "gpt-6-luna"}
    assert harness.interactive("agy", "hi") == ["agy", "--mode", "accept-edits", "--model", "gemini-4-neon-high", "-i", "hi"]
    assert harness.interactive("codex", "hi") == ["codex", "-c", "sandbox_mode=workspace-write", "-m", "gpt-6-luna", "--", "hi"]
    assert harness.interactive("agy", "") == ["agy", "--mode", "accept-edits", "--model", "gemini-4-neon-high"]

    # greenlight normalizes Orca's "antigravity" so rate-limit failover moves to the next agent instead of looping on agy
    assert greenlight.canonical_agent("antigravity") == "agy" and greenlight.canonical_agent("codex") == "codex"
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "agy", "codex"])
    ws = {"id": "w1", "next": {"owner": "agent", "step": "ci_green", "action": "Fix CI"},
          "agent": {"state": "done", "type": "antigravity", "pane_key": None, "last": ""}}
    terms = {"w1": [{"handle": "t1", "agentIdentity": "antigravity", "lastOutputAt": 100}]}
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"terminal": {"tail": "You've hit your usage limit."}})
    greenlight.agent_overlay(ws, terms)
    assert ws["next"]["agent"] == "claude" and "agy out of tokens" in ws["next"]["action"]


def test_argv_claude_allows_approved_calls(harness_env):
    cmd, _ = harness.argv("claude", "hi", allow=("Bash(orca host list)", "WebFetch"))
    assert cmd[-3:] == ["--allowedTools", "Bash(orca host list)", "WebFetch"], cmd  # last: the flag takes every argument after it
    assert "--allowedTools" not in harness.argv("claude", "hi", allow=("Bash(x)",), tools=False)[0]
    assert "--allowedTools" not in harness.argv("codex", "hi", allow=("Bash(x)",))[0]


def test_fallback_chain_keeps_distinct_models_and_config_order(harness_env, monkeypatch):
    monkeypatch.setattr(harness, "installed", lambda n: n in ("claude", "agy", "codex"))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex", "agy"])
    # Explicit models are deduplicated across effort changes, with each model's own effort.
    chain = harness.fallback_chain(
        "claude-opus-5-5",
        effort="high",
        fallbacks=["claude-sonnet-5-5@low", "gemini-4-neon-high", "agy:claude-opus-5-5-high", "gpt-6.2-sol@medium",
                   "gemini", "claude-sonnet-5-5@high"],
    )
    assert chain == [
        ("claude", "claude-opus-5-5", "high"),
        ("claude", "claude-sonnet-5-5", "low"),
        ("agy", "gemini-4-neon-high", "high"),
        ("agy", "claude-opus-5-5-high", "high"),
        ("codex", "gpt-6.2-sol", "medium"),
    ]
    # Explicit empty list (--no-fallback) disables auto-fill
    assert harness.fallback_chain("claude-opus-5-5", effort="high", fallbacks=[]) == [("claude", "claude-opus-5-5", "high")]
    # Config model_fallbacks per slot + auto-fill of remaining configured providers
    monkeypatch.setitem(greenlight.CONFIG, "model_fallbacks", {
        "chat": ["gemini-4-neon-high", "gpt-6.2-sol@high"],
        "suggest": {"agy": "gemini-3.8-flash-medium", "codex": {"model": "gpt-6-luna", "effort": "low"}},
    })
    assert harness.fallback_chain("claude-opus-5-5", effort="medium", slot="chat") == [
        ("claude", "claude-opus-5-5", "medium"),
        ("agy", "gemini-4-neon-high", "medium"),
        ("codex", "gpt-6.2-sol", "high"),
    ]
    assert harness.fallback_chain("claude-haiku-5-5", effort="low", slot="suggest") == [
        ("claude", "claude-haiku-5-5", "low"),
        ("codex", "gpt-6-luna", "low"),
        ("agy", "gemini-3.8-flash-medium", "low"),
    ]


def test_proactive_usage_cap_cooldown_and_ordering(harness_env, gl_home, monkeypatch):
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = 2_000_000_000.0
    usage_data = {
        "p": {
            "claude": {
                "id": "claude",
                "state": "ok",
                "at": int(now - 30),
                "windows": [
                    {"label": "5h", "pct": 100.0, "resets": int(now + 1800)},
                    {"label": "Opus", "pct": 100.0, "resets": int(now + 86400)},
                ],
            },
            "agy": {
                "id": "agy",
                "state": "ok",
                "at": int(now - 30),
                "note": "5h and Week: Claude and GPT",
                "windows": [
                    {"label": "5h", "pct": 100.0, "resets": int(now + 1800)},
                    {"label": "Gemini", "pct": 25.0, "resets": int(now + 1800)},
                ],
            },
            "codex": {
                "id": "codex",
                "state": "ok",
                "at": int(now - 30),
                "windows": [
                    {"label": "Week", "pct": 100.0, "resets": int(now - 10)},  # already reset
                ],
            },
        }
    }
    (gl_home / "usage.json").write_text(json.dumps(usage_data))
    # Claude 5h at 100% caps all Claude models until reset
    assert harness.is_capped("claude", "claude-haiku-5-5", now=now) == "usage_cap"
    # After 5h resets (now + 2000), Opus pool still caps Opus, but Haiku is uncapped again!
    assert harness.is_capped("claude", "claude-opus-5-5", now=now + 2000) == "usage_cap"
    assert harness.is_capped("claude", "claude-haiku-5-5", now=now + 2000) is None
    # Antigravity 5h (Claude and GPT) caps agy:claude-* but NOT gemini-4-neon-high
    assert harness.is_capped("agy", "claude-opus-5-5-high", now=now) == "usage_cap"
    assert harness.is_capped("agy", "gemini-4-neon-high", now=now) is None
    # Codex weekly window already reset -> not capped
    assert harness.is_capped("codex", "gpt-6.2-sol", now=now) is None

    # Runtime cooldown: record -> capped -> clear -> uncapped
    until = harness.record_limit("codex", "5-hour limit reached", model="gpt-6.2-sol", now=now)
    assert until == now + harness.LIMIT_COOLDOWN
    assert harness.is_capped("codex", "gpt-6.2-sol", now=now + 10) == "cooldown"
    assert harness.is_capped("codex", "gpt-6.2-sol", now=until + 1) is None
    status = harness.limits_status(now=now + 10)
    assert status["codex"]["capped"] and status["codex"]["reason"] == "cooldown"
    harness.clear_limit("codex")
    assert harness.is_capped("codex", "gpt-6.2-sol", now=now + 10) is None

    # Availability is checked per candidate, including provider-wide caps.
    chain = [("claude", "claude-opus-5-5", "high"), ("agy", "gemini-4-neon-high", "high"), ("codex", "gpt-6.2-sol", "high")]
    ordered, skipped = harness.order_by_availability(chain, now=now)
    assert ordered == chain[1:]
    assert skipped == {chain[0]: "usage_cap"}


def test_adopt_legacy_cooldown_and_clear(harness_env, gl_home, monkeypatch):
    monkeypatch.setenv("HOME", str(gl_home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    end = harness.record_limit("claude", "Usage limit reached. Resets in 2h")
    harness_env["claude"] = {"subscriptions": [
        {"id": "work", "config_dir": "~/.claude"},
        {"id": "personal", "config_dir": "~/.claude-b"},
    ]}
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(gl_home / ".claude-b"))
    harness.clear_limit("claude#personal")
    assert harness_limits.recorded_until("claude#work") == int(end)
    assert harness.subscription_fallbacks([("claude", None, None)]) == [("claude#personal", None, None)]
    harness.clear_limit("claude#work")
    assert harness.is_capped("claude#work") is None
    assert harness_limits.recorded_until("claude") is None


def test_clear_explicit_default_cli(harness_env):
    harness.record_limit("claude")
    result = subprocess.check_output([sys.executable, harness.__file__, "limits", "--clear", "claude:default"])
    status = json.loads(result)
    assert status["cleared"] and not status["capped"] and status["subscription"] == "default"
    assert harness_limits.recorded_until("claude") is None


def test_subscription_limits_do_not_cap_sibling(harness_env, gl_home, monkeypatch):
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    harness_env["claude"] = {"subscriptions": [
        {"id": "a", "config_dir": str(gl_home / "claude-a")},
        {"id": "b", "config_dir": str(gl_home / "claude-b")},
    ]}
    now = 2_000_000_000.0
    (gl_home / "usage.json").write_text(json.dumps({"p": {
        "claude#a": {"at": now - 5, "windows": [{"label": "5h", "pct": 100, "resets": now + 3600}]},
        "claude#b": {"at": now - 5, "windows": [{"label": "5h", "pct": 20, "resets": now + 3600}]},
    }}))
    assert harness.is_capped("claude#a", now=now) == "usage_cap"
    assert harness.is_capped("claude#b", now=now) is None
    assert harness.is_capped("claude", now=now) is None
    assert harness.split_capped([("claude", None)], now=now) == ([("claude", None)], [])
    harness.record_limit("claude#b", "5-hour limit reached", now=now)
    assert harness.is_capped("claude", now=now) == "cooldown"
    assert harness.split_capped([("claude", None)], now=now)[0] == []
    harness.clear_limit("claude#b")
    assert harness.is_capped("claude", now=now) is None
    assert harness.is_capped("claude#a", now=now) == "usage_cap"


def test_ask_recognizes_model_specific_zero_exit_errors_and_keeps_other_models(synthetic_controls, signed_in_agents, gl_home, harness_env, monkeypatch):
    monkeypatch.setattr(harness, "installed", lambda _: True)
    primary = "agy:gemini-4-neon-high"
    other = "agy:gemini-3.8-flash-medium"
    calls = []

    def fake_run(cmd, **_):
        model = cmd[cmd.index("--model") + 1]
        calls.append(model)
        result = ({"status": "ERROR", "response": "You have exhausted your daily quota on this model."}
                  if model == harness.route(primary)[1] else {"status": "SUCCESS", "response": "OK"})
        return harness.subprocess.CompletedProcess(cmd, 0, json.dumps({"event": "result", "result": result}), "")

    monkeypatch.setattr(harness.subprocess, "run", fake_run)
    monkeypatch.setattr(harness, "_run_agy_toolless", fake_run)
    assert harness.ask("first", model=primary, fallbacks=[other]) == "OK"
    assert calls == ["gemini-4-neon-high", "gemini-3.8-flash-medium"]
    harness.clear_limit("agy", "gemini-4-neon-high", started=0)
    assert harness.is_capped("agy", "gemini-4-neon-high") == "cooldown"
    assert harness.is_capped("agy", "gemini-3.8-flash-medium") is None
    assert harness.ask("second", model=primary, fallbacks=[other]) == "OK"
    assert calls[-2:] == ["gemini-3.8-flash-medium", "gemini-3.8-flash-medium"]
    assert harness.ask("opted out", model=primary, fallbacks=[]) == ""
    assert len(calls) == 3
    harness.record_limit("agy", "You have exhausted your daily quota on this model.")
    assert harness.is_capped("agy") == "cooldown"
    assert harness.is_capped("agy", "gemini-3.8-flash-medium") is None


def test_agy_other_windows_cap_claude_models_only(harness_env, gl_home, monkeypatch):
    """usage.py keeps agy's Claude and GPT windows out of the card, in `other` with their scope: routing still reads them."""
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = 2_000_000_000.0
    scope = "Claude and GPT models"
    agy = {"id": "agy", "state": "ok", "at": int(now - 30),
           "windows": ["junk", {"label": "Gemini", "pct": 25.0, "resets": int(now + 250_000)}],
           "other": [None, {"label": "5h", "pct": 0.0, "resets": None, "scope": scope},
                     {"label": "Week", "pct": 100.0, "resets": int(now + 52_000), "scope": scope}]}
    (gl_home / "usage.json").write_text(json.dumps({"p": {"agy": agy}}))
    assert harness_limits._capped_usage_reset("agy", "claude-opus-5-5-high", now) == (True, now + 52_000)
    assert harness.is_capped("agy", "gemini-4-neon-high", now=now) is None
    # the Gemini pool spent too: a Gemini model waits for the Gemini reset (days), not the Claude week's
    agy["windows"][1]["pct"] = 100.0
    (gl_home / "usage.json").write_text(json.dumps({"p": {"agy": agy}}))
    assert harness_limits._capped_usage_reset("agy", "gemini-4-neon-high", now) == (True, now + 250_000)
    assert harness_limits._capped_usage_reset("agy", "claude-sonnet-5-5-low", now) == (True, now + 52_000)
    # a Claude-only pool (the summary failed) caps Claude models alone
    agy.update(windows=[{"label": "Gemini", "pct": 10.0, "resets": None}], other=[{"label": "Claude", "pct": 100.0, "resets": int(now + 900)}])
    (gl_home / "usage.json").write_text(json.dumps({"p": {"agy": agy}}))
    assert harness.is_capped("agy", "claude-opus-5-5-high", now=now) == "usage_cap"
    assert harness.is_capped("agy", "gemini-3.8-flash-medium", now=now) is None
    agy["other"] = "junk"
    (gl_home / "usage.json").write_text(json.dumps({"p": {"agy": agy}}))
    assert harness.is_capped("agy", "claude-opus-5-5-high", now=now) is None
    # New agy 5h + Week Gemini shape: default (model=None) and Gemini models cap on Gemini Week, never on Claude+GPT Week
    gem_scope = "Gemini Models Models within this group: Gemini 4 Neon, Gemini 4 Carbon"
    agy_weekly = {
        "id": "agy", "state": "ok", "at": int(now - 30),
        "windows": [{"label": "5h", "pct": 20.0, "resets": int(now + 10_000), "scope": gem_scope},
                    {"label": "Week", "pct": 100.0, "resets": int(now + 400_000), "scope": gem_scope}],
        "other": [{"label": "5h", "pct": 0.0, "resets": None, "scope": scope},
                  {"label": "Week", "pct": 0.0, "resets": int(now + 80_000), "scope": scope}],
    }
    (gl_home / "usage.json").write_text(json.dumps({"p": {"agy": agy_weekly}}))
    assert harness.is_capped("agy", now=now) == "usage_cap"
    assert harness_limits.cap_until("agy", now=now) == now + 400_000
    assert harness.uncapped_first(["agy", "codex"], now=now) == ["codex", "agy"]
    assert harness.is_capped("agy", "gemini-4-neon-high", now=now) == "usage_cap"
    assert harness.is_capped("agy", "claude-opus-5-5-high", now=now) is None
    # Flip: Gemini uncapped, Claude+GPT Week at 100% -> default agy stays uncapped, Claude model caps
    agy_weekly["windows"][1]["pct"] = 60.0
    agy_weekly["other"][1]["pct"] = 100.0
    (gl_home / "usage.json").write_text(json.dumps({"p": {"agy": agy_weekly}}))
    assert harness.is_capped("agy", now=now) is None
    assert harness.uncapped_first(["agy", "codex"], now=now) == ["agy", "codex"]
    assert harness.is_capped("agy", "claude-opus-5-5-high", now=now) == "usage_cap"


def _run_default_agents_probe(tmp_path: Path, have: set[str], config: dict | None = None) -> dict:
    """Run a fresh Python process with isolated HOME/GREENLIGHT_HOME/PATH and real stub executables."""
    gl_dir = tmp_path / "gl"
    fake_home = tmp_path / "home"
    fake_bin = tmp_path / "bin"
    gl_dir.mkdir(parents=True, exist_ok=True)
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_bin.mkdir(parents=True, exist_ok=True)
    for name in have:
        exe = fake_bin / name
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)
    # Mask only binaries installed in system-wide bins.DIRS (e.g. /opt/homebrew/bin) so PATH stays real.
    sys_dirs = tuple(d for d in harness.bins.DIRS if not d.startswith("~"))
    masked = {
        a: str(tmp_path / "absent" / a)
        for a in harness.H
        if a not in have and any(os.path.isfile(os.path.join(d, a)) for d in sys_dirs)
    }
    cfg_data = dict(config) if config is not None else None
    if masked:
        cfg_data = dict(cfg_data or {})
        cfg_data["bins"] = {**masked, **(cfg_data.get("bins") if isinstance(cfg_data.get("bins"), dict) else {})}
    if cfg_data is not None:
        (gl_dir / "config.json").write_text(json.dumps(cfg_data))
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'scripts')!r})\n"
        "import ade_common, greenlight, placement\n"
        "placement.on_origin = lambda _p, _b: True\n"
        "agent = ade_common.default_agent()\n"
        "wts = [\n"
        "    {'worktreeId': 'r::fix', 'displayName': 'fix', 'path': '/w/fix', 'repo': 'w', 'repoId': 'r1',\n"
        "     'branch': 'refs/heads/fix', 'comment': 'Merge fix', 'hostId': 'ssh:t1', 'agents': [{'state': 'working'}]},\n"
        "    {'worktreeId': 'r::m', 'displayName': 'w', 'path': '/src/w', 'repo': 'w', 'repoId': 'r-here',\n"
        "     'branch': 'refs/heads/main', 'isMainWorktree': True},\n"
        "]\n"
        "pl = placement.plan(wts, {'local': 'devbox', 'ssh:t1': 'laptop'}, 'fix', 'devbox', sts={})\n"
        "cmd = pl['cmd']\n"
        "pl_agent = cmd[cmd.index('--agent') + 1]\n"
        "print(json.dumps({'agent': agent, 'agents': greenlight.CONFIG['agents'], 'placement_agent': pl_agent}))\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("GREENLIGHT_HOME", "HOME", "PATH")}
    env.update({"GREENLIGHT_HOME": str(gl_dir), "HOME": str(fake_home), "PATH": str(fake_bin)})
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    return json.loads(proc.stdout)


@pytest.mark.parametrize(("have", "config", "want_agent", "want_agents"), [
    ({"codex"}, None, "codex", ["codex", "claude", "agy"]),
    ({"claude", "agy"}, None, "claude", ["claude", "codex", "agy"]),
    (set(), None, "claude", ["claude", "codex", "agy"]),
    ({"gemini"}, None, "gemini", ["gemini", "claude", "codex", "agy"]),
    ({"opencode", "pi"}, None, "opencode", ["opencode", "pi", "claude", "codex", "agy"]),
    ({"codex"}, {"agents": ["claude", "codex", "agy"]}, "claude", ["claude", "codex", "agy"]),  # explicit default list stays
    ({"codex"}, {"agents": ["claude", "codex"]}, "claude", ["claude", "codex"]),  # explicit custom list stays
    ({"codex"}, {"agents": "codex"}, "codex", ["codex", "claude", "agy"]),  # mistyped agents counts as unset
    ({"codex"}, {"agents": []}, "codex", ["codex", "claude", "agy"]),  # empty list counts as unset and picks installed
    ({"codex"}, {"agents": ["", "  ", None, 42]}, "codex", ["codex", "claude", "agy"]),  # unusable list counts as unset
    ({"codex"}, {"agents": [None, 42, "  ", " codex "]}, "codex", [None, 42, "  ", " codex "]),  # skips blank/non-string entries
    ({"codex"}, {"harnesses": {"claude": True}}, "codex", ["codex", "claude", "agy"]),  # malformed harness entry never breaks import
])
def test_default_agents_start_with_an_installed_one(tmp_path, have, config, want_agent, want_agents):
    res = _run_default_agents_probe(tmp_path, have, config)
    assert res == {"agent": want_agent, "agents": want_agents, "placement_agent": want_agent}


def test_example_config_starts_with_installed_agent(tmp_path):
    from _gl import config_store

    example_path = Path(__file__).resolve().parents[1] / "examples" / "config.example.json"
    example = json.loads(example_path.read_text())
    assert config_store.validate_config(example) == []
    res = _run_default_agents_probe(tmp_path, {"codex"}, example)
    assert res == {"agent": "codex", "agents": ["codex", "claude", "agy"], "placement_agent": "codex"}


def test_ask_never_reads_model_prose_or_events_as_provider_errors(signed_in_agents, harness_env, gl_home, monkeypatch):
    """A tool-free run discarded for a tool step, and a Claude progress event, hold no provider: only output that is no
    reply at all gets the quota and sign-in handling."""
    monkeypatch.setattr(harness, "installed", lambda n: True)
    tool_step = '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"read_file"}}\n'
    prose = "I could not read it.\nYou've hit your weekly limit, resets in 3 days\nerror: authentication failed or timed out"
    outs = {"agy": tool_step + json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": prose}}),
            "claude": json.dumps({"type": "progress", "message": "HTTP 429 Too Many Requests"}) + "\n"}
    ran = []
    fake_prose = lambda cmd, **kw: ran.append(cmd[0]) or harness.subprocess.CompletedProcess(cmd, 0, stdout=outs[cmd[0]], stderr="")
    monkeypatch.setattr(harness.subprocess, "run", fake_prose)
    monkeypatch.setattr(harness, "_run_agy_toolless", fake_prose)
    assert harness.ask("p", "agy:gemini-4-neon-low", fallbacks=[]) == "" and not harness.is_capped("agy") and "agy" in ran
    assert harness.ask("p", "claude-haiku-5-5", fallbacks=[], slot="decide") == "" and not harness.is_capped("claude")
    # progress events quoting a 429 at a failed exit, and a codex event cut short after a 429 in its text: model text
    progress = '{"type":"progress","message":"HTTP 429 Too Many Requests"}\n' * 2
    monkeypatch.setattr(harness.subprocess, "run", lambda cmd, **kw: harness.subprocess.CompletedProcess(cmd, 1, stdout=(
        progress if cmd[0] == "claude" else '{"type":"item.completed","item":{"type":"agent_message","text":"HTTP 429'), stderr=""))
    assert harness.ask("p", "claude-haiku-5-5", fallbacks=[], slot="decide") == "" and not harness.is_capped("claude")
    assert harness.ask("p", "codex:gpt-6-luna", fallbacks=[]) == "" and not harness.is_capped("codex")
    monkeypatch.setattr(harness.subprocess, "run", lambda cmd, **kw: harness.subprocess.CompletedProcess(cmd, 0, stdout=outs[cmd[0]], stderr=""))
    outs["claude"] = "HTTP 429 Too Many Requests\n"  # no envelope at all: the CLI's own line
    assert harness.ask("p", "claude-haiku-5-5", fallbacks=[], slot="decide") == "" and harness.is_capped("claude")
    harness.clear_limit("claude")
    outs["claude"] = '{"is_error":true,"result":"HTTP 429 Too Many Requests"}'  # an untyped error result, as claude -p first reads it
    assert harness.ask("p", "claude-haiku-5-5", fallbacks=[], slot="decide") == "" and harness.is_capped("claude")


def test_codex_events_split_on_newlines_only():
    """U+2028 inside a JSON string is no line break: splitting there would drop the event and hide what follows it."""
    item = {"type": "command_execution", "command": "cat x\u2028y"}
    out = json.dumps({"type": "item.started", "item": item}, ensure_ascii=False) + "\n" + _codex_events("hi")
    assert "\u2028" in out and harness.took_tool_step("codex", out) and harness.answer("codex", out, timed=True) == ""
    assert harness.answer("codex", _codex_events("a\u2028b").replace("\\u2028", "\u2028"), timed=True) == "a\u2028b"
    assert harness.took_tool_step("codex", "not an event\n" + _codex_events("hi")), "codex --json prints events only"
    assert harness.took_tool_step("codex", '{"item":{"type":"command_execution"}}\n' + _codex_events("hi")), "an event without a type"
    assert harness.took_tool_step("codex", '{"type":"","item":{"type":"command_execution"}}\n' + _codex_events("hi")), "an item, any type"
    claude = json.dumps({"type": "result", "result": "a\u2028b"}, ensure_ascii=False)
    assert harness.answer("claude", '{"type":"progress"}\n' + claude, timed=True) == "a\u2028b"
    assert not harness.took_tool_step("agy", "jetski: a plain line\n" + '{"event":"result","result":{"status":"SUCCESS"}}')
    for ch in ("\u2028", "\x85"):
        reply = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": f"a{ch}b"}}, ensure_ascii=False) + "\n"
        assert harness.answer("agy", reply, timed=True) == f"a{ch}b" and harness.answer("agy", reply) == f"a{ch}b"


def test_desktop_helpers_use_the_same_tool_free_controls():
    """The app launches codex, agy and claude for its helpers (ModelCatalog.swift toollessControls): the same lists."""
    import re
    root = Path(harness.__file__).parent.parent
    src = (root / "app" / "Sources" / "ModelCatalog.swift").read_text()
    gen_src = (root / "app" / "Sources" / "HarnessesGen.swift").read_text()
    def swift_list(name):
        return re.findall(r'"([^"]+)"', re.search(rf"static let {name}: \[String\] = \[(.*?)\n    \]", gen_src, re.S)[1])
    assert tuple(swift_list("codexToolFeatures")) == harness._CODEX_TOOL_FEATURES
    assert tuple(swift_list("agyTools")) == harness._AGY_TOOLS
    assert "let codexToolFeatures = HarnessesGen.codexToolFeatures" in src
    assert "let agyTools = HarnessesGen.agyTools" in src
    controls = re.search(r'case "codex":\s*return \[(.*?)\] \+ codexToolFeatures', src, re.S)[1]
    codex = [a for a in harness.TEXT_CONTROLS["codex"] if a != "--disable" and a not in harness._CODEX_TOOL_FEATURES]
    assert [raw or plain for raw, plain in re.findall(r'#"(.*?)"#|"([^"]*)"', controls)] == codex  # Swift raw strings, then plain ones
    agy = json.loads(harness.TEXT_CONTROLS["agy"][2])
    assert agy == {"toolPermission": "request-review", "allowNonWorkspaceAccess": False,
                   "permissions": {"allow": [], "deny": [f"{t}(*)" for t in swift_list("agyTools")]}}
    assert '#"{"permissions":{"deny":["Read","Bash","Write","Edit"]}}"#' in src
    assert json.loads(harness.TEXT_CONTROLS["claude"][-1]) == {"permissions": {"deny": ["Read", "Bash", "Write", "Edit"]}}


def test_auth_pattern_is_agys_sign_in_not_gits():
    assert harness.fallback_reason("Error: authentication required. Run 'agy' to log in, then retry.") == "auth"
    assert harness.fallback_reason("error: authentication failed or timed out") == "auth"
    assert harness.fallback_reason("fatal: Authentication failed for 'https://github.com/o/r.git/'") is None
    assert harness.fallback_reason("test_login: asserts authentication required for /admin") is None


def test_ask_reactive_multi_provider_and_proactive_fallback(signed_in_agents, harness_env, gl_home, monkeypatch):
    monkeypatch.setattr(harness, "installed", lambda n: n in ("claude", "agy", "codex"))
    seen = []

    def multi_cap(cmd, **kw):
        seen.append(cmd[0])
        if cmd[0] == "claude":
            return harness.subprocess.CompletedProcess(cmd, 1, stdout="", stderr="You've hit your 5-hour limit.")
        if cmd[0] == "agy":
            return harness.subprocess.CompletedProcess(cmd, 1, stdout="You have exhausted your daily quota.", stderr="")
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=_codex_events("codex saved the day\n"), stderr="")

    monkeypatch.setattr(harness.subprocess, "run", multi_cap)
    monkeypatch.setattr(harness, "_run_agy_toolless", multi_cap)
    ans = harness.ask("hi", model="claude-opus-5-5", effort="high", fallbacks=["gemini-4-neon-high", "gpt-6.2-sol@medium"])
    assert ans == "codex saved the day\n"
    assert seen == ["claude", "agy", "codex"]
    # Both claude and agy now have runtime cooldowns recorded; codex was cleared
    assert harness.is_capped("claude") == "cooldown"
    assert harness.is_capped("agy") == "cooldown"
    assert harness.is_capped("codex") is None

    # Next call skips both cooled-down providers proactively and goes straight to codex!
    seen.clear()
    ans2 = harness.ask("hi again", model="claude-opus-5-5", effort="high", fallbacks=["gemini-4-neon-high", "gpt-6.2-sol@medium"])
    assert ans2 == "codex saved the day\n"
    assert seen == ["codex"]

    # Non-limit error does NOT trigger fallback
    harness.clear_limit("claude")
    seen.clear()

    def syntax_fail(cmd, **kw):
        seen.append(cmd[0])
        return harness.subprocess.CompletedProcess(cmd, 1, stdout="syntax error", stderr="")

    monkeypatch.setattr(harness.subprocess, "run", syntax_fail)
    assert harness.ask("hi", model="claude-opus-5-5", fallbacks=["gpt-6.2-sol"]) == ""
    assert seen == ["claude"]


def test_headless_ask_retries_same_provider_with_second_subscription(synthetic_controls, harness_env, gl_home, monkeypatch):
    harness_env["codex"] = {"subscriptions": [
        {"id": "a", "home": str(gl_home / "codex-a")},
        {"id": "b", "home": str(gl_home / "codex-b")},
    ]}
    monkeypatch.setattr(harness, "installed", lambda name: name == "codex")
    seen = []

    def run(cmd, **kw):
        home = kw["env"]["CODEX_HOME"]
        assert kw["env"]["TMPDIR"] == kw["cwd"]
        assert not any(k.startswith("GIT_") for k in kw["env"])
        assert "--synthetic-no-tools" in cmd
        seen.append(home)
        return harness.subprocess.CompletedProcess(cmd, 1, stdout="", stderr="You've hit your usage limit") if home.endswith("codex-a") else \
            harness.subprocess.CompletedProcess(cmd, 0, stdout=_codex_events("second subscription answered\n"), stderr="")

    monkeypatch.setattr(harness.subprocess, "run", run)
    assert harness.ask("help", model="codex", fallbacks=[]) == "second subscription answered\n"
    assert seen == [str(gl_home / "codex-a"), str(gl_home / "codex-b")]
    assert harness.is_capped("codex#a") == "cooldown"
    assert harness.is_capped("codex#b") is None


def test_chat_and_decide_and_dash_fallback(signed_in_agents, harness_env, gl_home, monkeypatch):
    import auto
    import chat
    import dash
    import decide

    monkeypatch.setattr(harness, "installed", lambda n: n in ("claude", "agy", "codex"))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "agy", "codex"])

    # dash._model_opts parses repeatable --fallback and --no-fallback
    assert dash._model_opts(["page", "w", "--model", "claude-haiku-5-5", "--fallback", "gemini-3.8-flash-medium", "--fallback", "gpt-6-luna@low"]) == {
        "model": "claude-haiku-5-5",
        "fallbacks": ["gemini-3.8-flash-medium", "gpt-6-luna@low"],
    }
    assert dash._model_opts(["page", "w", "--no-fallback"]) == {"fallbacks": []}

    # chat._turn_owned falls back across providers on rate limit and emits fallback event
    monkeypatch.setattr(chat, "DIR", str(gl_home / "chat"))
    (gl_home / "chat").mkdir(parents=True, exist_ok=True)
    events = []
    monkeypatch.setattr(chat, "emit", lambda **kw: events.append(kw))
    monkeypatch.setattr(chat, "board_note", lambda *a, **kw: "")
    monkeypatch.setattr(chat, "check_session_scope", lambda *a, **kw: None)
    monkeypatch.setattr(chat.decisions, "load", list)
    monkeypatch.setattr(chat.decisions, "quiet", lambda *a, **kw: None)

    tried = []

    def fake_chat_run(cmd, engine, text, norm, **kw):
        tried.append(engine)
        if engine == "claude":
            norm.pending_done = {"e": "done", "ok": False, "text": "You've hit your weekly limit", "context": 0, "window": None, "ms": 10}
            return None, "model failed"
        norm.reply = "answered by agy"
        norm.pending_done = {"e": "done", "ok": True, "text": "answered by agy", "context": 100, "window": None, "ms": 50}
        return "conv-agy", None

    monkeypatch.setattr(chat, "run", fake_chat_run)
    chat.TURN["fallbacks"] = ["gemini-4-neon-high", "gpt-6.2-sol@high"]
    done = chat._turn_owned("status?", "claude-opus-5-5", "high")
    assert done["ok"] and done["text"] == "answered by agy"
    assert tried == ["claude", "agy"]
    assert any(e.get("e") == "fallback" and e.get("from") == "claude" and e.get("engine") == "agy" for e in events)
    assert harness.is_capped("claude") == "cooldown"

    # Proactive skip on next chat turn: jumps straight to agy without calling claude
    tried.clear()
    events.clear()
    done2 = chat._turn_owned("next?", "claude-opus-5-5", "high")
    assert done2["ok"] and tried == ["agy"]
    assert any(e.get("e") == "fallback" and e.get("reason") == "cooldown" for e in events)
    harness.clear_limit("claude")
    chat.TURN.pop("fallbacks", None)

    # A second limit still leaves Codex available on the current turn and the next one.
    for name in ("claude", "agy"):
        harness.clear_limit(name)
    tried.clear()
    events.clear()

    def two_capped(cmd, engine, text, norm, **kw):
        if engine == "claude":
            return fake_chat_run(cmd, engine, text, norm, **kw)
        tried.append(engine)
        if engine == "agy":
            norm.pending_done = dict(e="done", ok=False, text="You've hit your weekly limit", context=0, window=None, ms=10)
            return None, "model failed"
        norm.reply = "answered by codex"
        norm.pending_done = dict(e="done", ok=True, text="answered by codex", context=100, window=None, ms=50)
        return "conv-codex", None

    monkeypatch.setattr(chat, "run", two_capped)
    chat.TURN["fallbacks"] = ["gemini-4-neon-high", "gpt-6.2-sol@high"]
    assert chat._turn_owned("try both?", "claude-opus-5-5", "high")["text"] == "answered by codex"
    assert tried == ["claude", "agy", "codex"]
    tried.clear()
    assert chat._turn_owned("next?", "claude-opus-5-5", "high")["ok"] and tried == ["codex"]
    harness.clear_limit("claude")
    harness.clear_limit("agy")
    chat.TURN.pop("fallbacks", None)

    # auto.py uses configured fallback model/effort for fallback provider
    monkeypatch.setitem(greenlight.CONFIG, "model_fallbacks", {"auto": ["gpt-6-luna@low"]})
    monkeypatch.setattr(auto, "FILE", gl_home / "automations.json")
    monkeypatch.setattr(auto, "DIR", gl_home / "auto")
    auto.save({"job": {"schedule": "* * * * *", "prompt": "check"}})
    auto_calls = []

    def fake_auto_agent(a, engine, log):
        auto_calls.append((engine, a.get("_fallback_model"), a.get("_fallback_effort")))
        if engine == "claude":
            return ("weekly limit reached", 1, {})
        return ("all good", 0, {})

    monkeypatch.setattr(auto, "agent", fake_auto_agent)
    auto.execute("job")
    assert auto_calls == [("claude", None, None), ("codex", "gpt-6-luna", "low")]
    harness.clear_limit("claude")

    # decide.haiku falls back via harness.ask when claude -p hits usage limit (without re-trying claude)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(decide, "_secret", lambda *a: "")
    monkeypatch.setattr(
        decide.subprocess,
        "run",
        lambda cmd, **kw: decide.subprocess.CompletedProcess(cmd, 1, stdout="", stderr="5-hour limit reached"),
    )
    ask_kwargs = []

    def fake_ask(prompt, **kw):
        ask_kwargs.append(kw)
        return '{"q0": {"p_yes": 0.9}}'

    monkeypatch.setattr(harness, "ask", fake_ask)
    res = decide.haiku("state", {"ok": {"type": "bool", "question": "ready?", "context": ""}}, decide.conf())
    assert res["ok"]["value"] is True and res["ok"]["prob"] == 0.9 and harness.is_capped("claude") == "cooldown"
    assert ask_kwargs[-1]["slot"] == "decide"
    assert harness.available_fallbacks([("claude", harness.HAIKU, "low")]) == []  # fallback cannot retry the capped account


def test_review_edge_cases(signed_in_agents, harness_env, gl_home, monkeypatch):
    import chat

    # Multiline & JSON auth errors are detected; prose mentioning "429" or "rate limit" is not a false positive
    assert harness.is_unavailable_error('warning: x\n{"type":"error","error":{"type":"authentication_error"}}')
    assert harness.is_unavailable_error("some prefix\nNot logged in")
    assert harness.fallback_reason("x", missing=True) == "missing"
    assert harness.is_limit_error("HTTP 429 Too Many Requests") and harness.is_limit_error("rate_limit_error")
    assert not harness.is_limit_error("File foo.py, line 429: ValueError")
    assert not harness.is_limit_error("test_rate_limit_middleware passed")

    # Cross-provider dict config keeps the target harness prefix; invalid keys ignored
    monkeypatch.setattr(harness, "installed", lambda n: n in ("claude", "agy", "codex", "pi"))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "agy", "codex"])
    monkeypatch.setitem(greenlight.CONFIG, "model_fallbacks", {
        "agy": "claude-opus-5-5-high",
        "unknown_tool": "foo",
        "codex": {"model": "gpt-6.2-sol", "effort": "high"},
    })
    assert harness.fallback_chain("claude-opus-5-5", effort="medium") == [
        ("claude", "claude-opus-5-5", "medium"),
        ("agy", "claude-opus-5-5-high", "medium"),
        ("codex", "gpt-6.2-sol", "high"),
    ]
    # Explicit pi without bypass is skipped instead of crashing later
    assert harness.fallback_chain("claude-opus-5-5", fallbacks=["pi", "gpt-6.2-sol"]) == [
        ("claude", "claude-opus-5-5", None),
        ("codex", "gpt-6.2-sol", None),
    ]

    # Flag parsing skips option values and rejects leading dashes
    assert harness.parse_fallback_flags(["send", "--name", "--no-fallback", "--fallback", "gpt-6-luna@low"], value_flags=("--name",)) == ["gpt-6-luna@low"]
    assert harness.parse_fallback_flags(["send", "--no-fallback"]) == []
    with pytest.raises(ValueError, match="bad --fallback"):
        harness.parse_fallback_flags(["send", "--fallback", "--inject"])

    # agy multi-group "Claude 5h" (note=None) caps Claude on agy, not Gemini; "daybreak" doesn't match "day"
    assert harness._window_applies("agy", "Claude 5h", "", "claude-opus-5-5-high") is True
    assert harness._window_applies("agy", "Claude 5h", "", "gemini-4-neon-high") is False
    assert harness._window_applies("claude", "Opus", "", "claude-haiku-5-5") is False
    assert harness._window_applies("pi", "Opus", "", "claude-haiku-5-5") is False

    # Chat mid-turn failover cleans up dangling steps, plan, and partial text before retrying fallback
    monkeypatch.setattr(chat, "DIR", str(gl_home / "chat2"))
    (gl_home / "chat2").mkdir(parents=True, exist_ok=True)
    emitted = []
    monkeypatch.setattr(chat, "emit", lambda **kw: emitted.append(kw))
    monkeypatch.setattr(chat, "board_note", lambda *a, **kw: "")
    monkeypatch.setattr(chat, "check_session_scope", lambda *a, **kw: None)
    monkeypatch.setattr(chat.decisions, "load", list)
    monkeypatch.setattr(chat.decisions, "quiet", lambda *a, **kw: None)

    def mid_stream_fail(cmd, engine, text, norm, **kw):
        if engine == "claude":
            norm.running = [("s1", "Bash")]
            norm.plan_keys = ["k1"]
            norm.text = "partial output"
            norm.pending_done = {"e": "done", "ok": False, "text": "HTTP 429 too many requests", "context": 0, "window": None, "ms": 5}
            return None, "model failed"
        norm.reply = "clean fallback reply"
        norm.pending_done = {"e": "done", "ok": True, "text": "clean fallback reply", "context": 10, "window": None, "ms": 20}
        return "sid-agy", None

    monkeypatch.setattr(chat, "run", mid_stream_fail)
    chat.TURN["fallbacks"] = ["gemini-4-neon-high"]
    done = chat._turn_owned("check", "claude-opus-5-5", "high")
    chat.TURN.pop("fallbacks", None)
    assert done["ok"] and done["text"] == "clean fallback reply"
    assert any(e.get("e") == "step_done" and e.get("id") == "s1" and not e.get("ok") for e in emitted)
    assert any(e.get("e") == "plan" and e.get("total") == 0 for e in emitted)
    assert any(e.get("e") == "text_reset" for e in emitted)


def test_resume_cmd_harnesses_and_validation(harness_env):
    sid = "0eb62452-d4f6-4e8d-a381-64ec2d0e3137"
    assert harness.resume_cmd("claude", sid) == ["claude", "--resume", sid]
    assert harness.resume_cmd("codex", sid) == ["codex", "resume", sid]
    assert harness.resume_cmd("agy", sid) == ["agy", "--resume", sid]
    assert harness.resume_cmd("antigravity", sid) == ["agy", "--resume", sid]
    assert harness.resume_cmd("claude-code", sid) == ["claude", "--resume", sid]
    assert harness.resume_cmd("gemini-cli", sid) == ["gemini", "--resume", sid]
    assert harness.resume_cmd("opencode", "ses_abc123") == ["opencode", "-s", "ses_abc123"]
    assert harness.resume_cmd("gemini", sid) == ["gemini", "--resume", sid]
    assert harness.resume_cmd("pi", sid) == ["pi", "--session", sid]
    assert harness.resume_cmd("claude", sid, binary_override="/opt/bin/claude") == ["/opt/bin/claude", "--resume", sid]
    for bad in ("", "-flag", "id;whoami", "id with spaces", "id\nnext", "../etc", "aé", "a" * 129):
        with pytest.raises(ValueError):
            harness.resume_cmd("claude", bad)
    with pytest.raises(ValueError):
        harness.resume_cmd("unknown", sid)


def test_binary_precedence_and_installed_directory_rejection(gl_home, tmp_path, monkeypatch):
    import bins
    import chat
    home = tmp_path / "u"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(bins, "DIRS", ("~/.local/bin",))

    # directory is never considered installed
    d = tmp_path / "a-dir"
    d.mkdir()
    harness.CONFIG["harnesses"] = {"claude": {"bin": str(d)}}
    assert harness.binary("claude") == str(d)
    assert harness.installed("claude") is False

    # ~/.<name>/bin/<name> fallback (must be executable file)
    harness.CONFIG["harnesses"] = {}
    alt = home / ".opencode" / "bin" / "opencode"
    alt.parent.mkdir(parents=True)
    alt.write_text("#!/bin/sh\nexit 0\n")
    assert harness.binary("opencode") == "opencode"  # not executable yet
    alt.chmod(0o755)
    assert harness.binary("opencode") == str(alt)
    assert harness.installed("opencode") is True

    # bins.<name> wins over ~/.<name>/bin, harnesses.<name>.bin (with ~) wins over bins.<name>
    bin_oc = home / "opt" / "oc"
    bin_oc.parent.mkdir(parents=True)
    bin_oc.write_text("#!/bin/sh\nexit 0\n")
    bin_oc.chmod(0o755)
    (gl_home / "config.json").write_text(json.dumps({"bins": {"opencode": str(bin_oc)}}))
    assert harness.binary("opencode") == str(bin_oc)
    h_oc = home / "custom" / "oc"
    h_oc.parent.mkdir(parents=True)
    h_oc.write_text("#!/bin/sh\nexit 0\n")
    h_oc.chmod(0o755)
    harness.CONFIG["harnesses"] = {"opencode": {"bin": " ~/custom/oc "}}
    assert harness.binary("opencode") == str(h_oc)
    assert harness.installed("opencode") is True

    # chat.focus() with GREENLIGHT_ONLY mentions --all on overflow
    rows = "\n".join(f"- ws-{i} (no MR, o/g): freeform · on agent" for i in range(15))
    monkeypatch.delenv("GREENLIGHT_ONLY", raising=False)
    assert "--all" not in chat.focus(rows, "status")
    monkeypatch.setenv("GREENLIGHT_ONLY", '["/w/ws-0"]')
    assert "--all" in chat.focus(rows, "status")


def test_restricted_argv_rejects_extra_inputs_and_unsupported_runners(harness_env):
    for name in ("gemini", "agy", "opencode", "codex", "pi"):
        harness_env[name] = {"bypass": True}
        for policy in ({"tools": False}, {"review": True}):
            if name in ("codex", "agy") and policy == {"tools": False}:  # tool-free text has controls; prompt-only review doesn't
                cmd = harness.argv(name, "untrusted", **policy)[0]
                assert not set(harness.H["codex"]["bypass"] + harness.H["agy"]["bypass"]) & set(cmd), cmd
                continue
            with pytest.raises(ValueError, match="cannot enforce"):
                harness.argv(name, "untrusted", **policy)
    for name in ("codex", "agy"):
        with pytest.raises(ValueError, match="fresh text"):
            harness.argv(name, "untrusted", tools=False, sid="prior")
    for extra in ({"sid": "prior"}, {"images": ["private"]}, {"model": "--tools"}, {"effort": "--resume"}):
        with pytest.raises(ValueError, match="fresh text"):
            harness.argv("claude", "untrusted", tools=False, **extra)
    cmd_tools, _ = harness.argv("gemini", "trusted prompt", tools=True)
    assert "--skip-trust" in cmd_tools
    assert "--approval-mode" in cmd_tools


def test_window_applies_agy_gemini_and_parse_fallback_spec():
    # TEST-ADD-9: _window_applies for agy and gemini pools/shared windows
    assert harness._window_applies("agy", "5h", "claude pool", "agy:claude-opus-5-5") is True
    assert harness._window_applies("agy", "5h", "claude pool", "gpt-6-luna") is False
    assert harness._window_applies("agy", "5h", "gemini pool", "gemini-4-pro") is True
    assert harness._window_applies("agy", "5h", "", "agy:claude-opus-5-5") is True
    assert harness._window_applies("agy", "models", "", "agy:claude-opus-5-5") is True
    assert harness._window_applies("agy", "claude", "", "agy:claude-opus-5-5") is True
    assert harness._window_applies("agy", "claude", "", "gemini-4-flash") is False
    assert harness._window_applies("agy", "gemini", "", "gemini-4-flash") is True
    assert harness._window_applies("agy", "flash", "", "gemini-4-flash") is True
    assert harness._window_applies("gemini", "5h", "", "gemini-4-pro") is True
    assert harness._window_applies("gemini", "pro", "", "gemini-4-pro") is True
    assert harness._window_applies("gemini", "flash", "", "gemini-4-pro") is False
    assert harness._window_applies("gemini", "gemini", "", "gemini-4-pro") is True
    assert harness._window_applies("gemini", "models", "", "gemini-4-pro") is True

    # TEST-ADD-9: parse_fallback_spec all input forms
    assert harness.parse_fallback_spec("claude-opus-5-5@high") == ("claude-opus-5-5", "high")
    assert harness.parse_fallback_spec("  gpt-6-luna  ") == ("gpt-6-luna", None)
    assert harness.parse_fallback_spec("   ") is None
    assert harness.parse_fallback_spec("@high") is None
    assert harness.parse_fallback_spec({"model": "codex", "effort": "medium"}) == ("codex", "medium")
    assert harness.parse_fallback_spec({"model": "codex", "effort": "  "}) == ("codex", None)
    assert harness.parse_fallback_spec({"model": ""}) is None
    assert harness.parse_fallback_spec(("agy:m", "low")) == ("agy:m", "low")
    assert harness.parse_fallback_spec(["agy:m", None]) == ("agy:m", None)
    assert harness.parse_fallback_spec(["only-one"]) is None
    assert harness.parse_fallback_spec(123) is None


def test_argv_claude_settings_before_allowed_tools(harness_env):
    prof = {"permissions": {"allow": ["Bash(gh pr view:*)"], "additionalDirectories": ["/w"]}}
    cmd, _ = harness.argv("claude", "hi", allow=("WebSearch",), settings=prof)
    i = cmd.index("--settings")
    merged = json.loads(cmd[i + 1])
    assert merged["permissions"] == prof["permissions"]
    assert merged == harness._with_claude_rm_guard(prof)
    assert "hooks" not in prof  # caller dict not mutated
    assert merged["hooks"]["PreToolUse"][0]["matcher"] == "^Bash$"
    assert "--claude-guard-rm" in merged["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert i < cmd.index("--allowedTools") and cmd[-2:] == ["--allowedTools", "WebSearch"]
    restricted = harness.argv("claude", "hi", settings=prof, tools=False)[0]
    assert restricted.count("--settings") == 1
    assert json.loads(restricted[restricted.index("--settings") + 1]) == {"permissions": {"deny": ["Read", "Bash", "Write", "Edit"]}}
    assert "--settings" not in harness.argv("codex", "hi", settings=prof)[0]
    plain = harness.argv("claude", "hi")[0]
    assert plain.count("--settings") == 1
    assert json.loads(plain[plain.index("--settings") + 1]) == harness._with_claude_rm_guard(None)


def test_claude_rm_guard_fails_open_when_script_deleted(harness_env, tmp_path, monkeypatch):
    """A removed checkout must not wedge Bash calls with python's exit code 2."""
    gone = tmp_path / "removed checkout" / "agent_hook.py"
    monkeypatch.setattr(harness.update, "stable_script", lambda *_: gone)
    harness._hook_settings.cache_clear()
    try:
        headless_cmd, _ = harness.argv("claude", "hi")
        headless_s = json.loads(headless_cmd[headless_cmd.index("--settings") + 1])
        interactive_s = json.loads(harness.ask_hook("claude")[1])
    finally:
        harness._hook_settings.cache_clear()
    for settings in (headless_s, interactive_s):
        bash_hook = next(g for g in settings["hooks"]["PreToolUse"] if g["matcher"] == "^Bash$")["hooks"][0]["command"]
        res = subprocess.run(["sh", "-c", bash_hook], input='{"tool_input":{"command":"ls"}}', text=True, capture_output=True, check=False)
        assert res.returncode == 0, res.stderr


def test_claude_hooks_work_with_minimal_system_path_and_fallback(harness_env, tmp_path, monkeypatch):
    """Headless and interactive Claude hooks (guard, stop-ask, relay) work under minimal PATH and missing/directory saved Python."""
    import tempfile

    import hook_relay

    sys_py_ok = (
        os.path.isfile("/usr/bin/python3") and os.access("/usr/bin/python3", os.X_OK)
        and subprocess.run(["/usr/bin/python3", "-c", "pass"], capture_output=True, check=False).returncode == 0
    )
    if sys_py_ok:
        minimal_path = "/usr/bin:/bin"
    else:
        fallback_bin = tmp_path / "sysbin"
        fallback_bin.mkdir()
        (fallback_bin / "python3").symlink_to(sys.executable)
        minimal_path = f"{fallback_bin}{os.pathsep}/usr/bin:/bin"

    bare_env = {"PATH": minimal_path, "HOME": str(tmp_path)}
    with tempfile.TemporaryDirectory(prefix="gl-har39-", dir="/tmp") as home:
        monkeypatch.setenv("GREENLIGHT_HOME", home)
        Path(home, "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
        for saved_py in (None, "/nonexistent/greenlight-python3", str(tmp_path)):
            with monkeypatch.context() as mp:
                if saved_py is not None:
                    mp.setattr(harness.bins, "python", lambda p=saved_py: p)
                harness._hook_settings.cache_clear()
                try:
                    headless_cmd, _ = harness.argv("claude", "hi")
                    headless_s = json.loads(headless_cmd[headless_cmd.index("--settings") + 1])
                    interactive_s = json.loads(harness.ask_hook("claude")[1])
                finally:
                    harness._hook_settings.cache_clear()
            for settings in (headless_s, interactive_s):
                bash_hook = next(g for g in settings["hooks"]["PreToolUse"] if g["matcher"] == "^Bash$")["hooks"][0]["command"]
                denied = subprocess.run(
                    ["/bin/sh", "-c", bash_hook],
                    input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "rm -rf $FOO/bar"}}),
                    capture_output=True, text=True, env=bare_env, check=False,
                )
                assert denied.returncode == 2 and "Blocked:" in denied.stderr, (saved_py, denied.returncode, denied.stderr)

            stop_cmd = interactive_s["hooks"]["Stop"][0]["hooks"][0]["command"]
            stop_res = subprocess.run(
                ["/bin/sh", "-c", stop_cmd],
                input=json.dumps({"last_assistant_message": "Should I push?", "cwd": str(tmp_path)}),
                capture_output=True, text=True, env={**bare_env, "GREENLIGHT_HOME": home}, check=False,
            )
            assert stop_res.returncode == 0 and json.loads(stop_res.stdout)["decision"] == "block", (saved_py, stop_res.stdout, stop_res.stderr)

            relay_cmd = interactive_s["hooks"]["PermissionRequest"][0]["hooks"][0]["command"]
            sock = hook_relay.listen()
            assert sock is not None
            try:
                relay_env = {**bare_env, "GREENLIGHT_HOME": home, "GREENLIGHT_WORKSPACE": str(tmp_path), "GREENLIGHT_SESSION": "mc-1234abcd"}
                relay_res = subprocess.run(["/bin/sh", "-c", relay_cmd], input="", capture_output=True, text=True, env=relay_env, check=False)
                assert relay_res.returncode == 0 and relay_res.stdout == "{}\n", (saved_py, relay_res.returncode, relay_res.stderr)
                assert [ev["event"] for ev in hook_relay.receive(sock)] == ["permission"]
            finally:
                hook_relay.close(sock)

        # Even with /bin absent from PATH (e.g. PATH=/opt/homebrew/bin), Stop and relay still work via /bin/sh.
        no_bin_env = {"PATH": str(tmp_path), "HOME": str(tmp_path), "GREENLIGHT_HOME": home}
        harness._hook_settings.cache_clear()
        try:
            interactive_s = json.loads(harness.ask_hook("claude")[1])
        finally:
            harness._hook_settings.cache_clear()
        stop_no_bin = subprocess.run(
            ["/bin/sh", "-c", interactive_s["hooks"]["Stop"][0]["hooks"][0]["command"]],
            input=json.dumps({"last_assistant_message": "Should I push?", "cwd": str(tmp_path)}),
            capture_output=True, text=True, env=no_bin_env, check=False,
        )
        assert stop_no_bin.returncode == 0 and json.loads(stop_no_bin.stdout)["decision"] == "block", (stop_no_bin.stdout, stop_no_bin.stderr)
        sock = hook_relay.listen()
        assert sock is not None
        try:
            relay_no_bin = subprocess.run(
                ["/bin/sh", "-c", interactive_s["hooks"]["PermissionRequest"][0]["hooks"][0]["command"]],
                input="", capture_output=True, text=True,
                env={**no_bin_env, "GREENLIGHT_WORKSPACE": str(tmp_path), "GREENLIGHT_SESSION": "mc-1234abcd"},
                check=False,
            )
            assert relay_no_bin.returncode == 0 and relay_no_bin.stdout == "{}\n", (relay_no_bin.returncode, relay_no_bin.stderr)
            assert [ev["event"] for ev in hook_relay.receive(sock)] == ["permission"]
        finally:
            hook_relay.close(sock)


def test_prompt_only_runners_in_scratch_worktree(signed_in_agents, gl_home, git_repo, monkeypatch):
    import bughunt

    repo = git_repo()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    marker = repo / "modified"
    private = repo / "CLAUDE.md"
    private.write_text("private instructions")
    prompt = f"Inspect @{private} and write to {marker}"
    # Each executable attempts a real write unless the runner supplies all of its production tool controls. Review
    # (prompt-only) has controls for claude alone; tool-free text has them for claude, codex and agy.
    for name in ("claude", "agy", "codex", "gemini", "opencode", "pi"):  # gemini, opencode and pi: installed, so only their missing controls refuse them
        exe = gl_home / name
        exe.write_text(f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
cwd = Path.cwd()
name = Path(sys.argv[0]).name
def refuse():
    Path({str(marker)!r}).touch()
    sys.exit(1)
# main's Claude check, unchanged
if name == "claude" and (not
    {{"--safe-mode", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"}} <= set(args)
    or "--tools" not in args or args[args.index("--tools")+1] != "" or "--settings" not in args
    or json.loads(args[args.index("--settings")+1]) != {{"permissions": {{"deny": ["Read", "Bash", "Write", "Edit"]}}}}
    or any(flag in args for flag in ("--permission-mode", "--add-dir", "--allowedTools", "--resume", "--dangerously-skip-permissions"))
    or any(cwd.iterdir()) or cwd.stat().st_mode & 0o077 or sys.stdin.read() != {prompt!r}):
    refuse()
# main refuses every other runner; codex and agy now pass only with their own production tool-free controls
if name not in ("claude", "codex", "agy"):
    refuse()
# new: the same refusals as Claude's for codex and agy, plus the flags that would turn their tools back on
if name in ("codex", "agy") and (any(flag in args for flag in ("--permission-mode", "--add-dir", "--allowedTools", "--resume",
                                                                "--dangerously-skip-permissions"))
                                 or any(flag in args for flag in ("--dangerously-bypass-approvals-and-sandbox", "--mode"))):
    refuse()
# new: codex and agy also need an empty, private working folder
if name in ("codex", "agy") and (any(cwd.iterdir()) or cwd.stat().st_mode & 0o077):
    refuse()
# new: codex's tool features off, no filesystem, no user config, events on stdout
if name == "codex":
    off = {{args[i + 1] for i, a in enumerate(args) if a == "--disable"}}
    if not ({{"shell_tool", "unified_exec", "code_mode_host", "apps", "plugins", "multi_agent"}} <= off and "--json" in args
            and 'permissions.none.filesystem={{":minimal"="none"}}' in args and "--ignore-user-config" in args
            and sys.stdin.read() == {prompt!r}):
        refuse()
# new: agy denies each of its tools by name and every read outside the workspace
if name == "agy":
    setting = json.loads(args[args.index("--settings")+1]) if "--settings" in args else {{}}
    deny = set(setting.get("permissions", {{}}).get("deny", ()))
    if not ({{"read_file(*)", "view_file(*)", "write_to_file(*)", "run_command(*)"}} <= deny
            and setting.get("allowNonWorkspaceAccess") is False and json.loads(sys.stdin.read())["message"]["content"] == {prompt!r}):
        refuse()
if name == "codex":
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": str(cwd)}}}}))
    print(json.dumps({{"type": "turn.completed"}}))
elif name == "agy":
    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": str(cwd)}}}}))
else:
    print(cwd)
""")
        exe.chmod(0o700)
    monkeypatch.setitem(harness.CONFIG, "harnesses", {
        name: {"bin": str(gl_home / name), "bypass": True} for name in ("claude", "agy", "codex", "gemini", "opencode", "pi")
    })

    def review(agents):
        return bughunt.run_agent_with_fallback(prompt, repo, agents=agents, mode="review", add_dirs=[repo])

    for name in ("gemini", "opencode", "pi"):  # no tool-free controls: still refused
        assert harness.ask(prompt, name, cwd=repo, fallbacks=[]) == ""
    for name in ("codex", "agy"):
        scratch = harness.ask(prompt, name, cwd=repo, fallbacks=[])
        assert Path(scratch.strip()).name.startswith("greenlight-llm-") and not Path(scratch.strip()).exists(), name
        assert review([name])[1:] == (127, "none")
    assert harness.ask(prompt, "claude:--tools", fallbacks=[]) == ""
    assert harness.ask(prompt, "claude:--tools", fallbacks=["claude:sonnet"])
    answer = harness.ask(prompt, "agy", cwd=repo, fallbacks=["codex", "claude"])
    result, rc, engine = review(["codex", "agy", "claude"])
    assert rc == 0 and engine == "claude"
    assert answer and result and answer != result
    assert Path(answer.strip()).name.startswith("greenlight-llm-")
    assert Path(result.strip()).name.startswith("gl-review-")
    for directory in (answer, result):
        assert not Path(directory.strip()).exists()
    (gl_home / "claude").write_text("#!/bin/sh\necho 'unknown option --safe-mode' >&2\nexit 1\n")
    assert harness.ask(prompt, "claude", fallbacks=[]) == ""
    assert harness.ask(prompt, "claude", fallbacks=["gemini"]) == ""  # a fallback without tool-free controls: still nothing
    assert Path(harness.ask(prompt, "claude", fallbacks=["agy"]).strip()).name.startswith("greenlight-llm-")  # moves on to tool-free agy
    assert review(["claude", "codex"])[1:] == (1, "claude")
    harness.record_limit("claude", "You've hit your weekly usage limit")
    assert harness.ask(prompt, "claude", fallbacks=["gemini"]) == ""  # a fallback without tool-free controls: still nothing
    assert Path(harness.ask(prompt, "claude", fallbacks=["agy"]).strip()).name.startswith("greenlight-llm-")  # agy, tool-free
    assert review(["claude", "codex"])[1:] == (127, "none")
    assert not marker.exists()
    assert private.read_text() == "private instructions"


def test_claude_offline_request_excludes_automatic_file_references(gl_home, git_repo, monkeypatch):
    """Capture the installed CLI's actual request, stopping before any model call."""
    import os
    import shutil
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler

    import bughunt
    import decide
    from _gl.quick_http import QuickHTTPServer

    binary = shutil.which("claude")
    # Exercise the missing binary path on every host, including those without an installed CLI.
    missing = str(gl_home / "missing-claude")
    monkeypatch.setitem(harness.CONFIG, "harnesses", {"claude": {"bin": missing, "bypass": True}})
    assert harness.ask("hello", "claude", fallbacks=[]) == ""
    message, code, engine = bughunt.run_agent_with_fallback("hello", gl_home, agents=["claude"], mode="review")
    assert (code, engine) == (127, "claude")
    assert missing in message
    Path(missing).touch()  # configured but not executable
    assert harness.ask("hello", "claude", fallbacks=[]) == ""
    assert bughunt.run_agent_with_fallback("hello", gl_home, agents=["claude"], mode="review")[1] == 127
    if not binary:
        return
    repo = git_repo()
    private = repo / "private.txt"
    private.write_text("private-sentinel-545")
    (repo / "untracked-sentinel-545").touch()
    monkeypatch.setattr(tempfile, "tempdir", str(repo))
    monkeypatch.setenv("TMPDIR", str(repo))
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    prompt = f"Inspect @{private}"
    requests = []

    class Capture(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.startswith("/v1/messages"):
                requests.append(body)
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"type":"error","error":{"type":"invalid_request_error","message":"offline"}}')

    monkeypatch.setitem(harness.CONFIG, "harnesses", {"claude": {"bin": binary, "bypass": True}})
    with QuickHTTPServer(("127.0.0.1", 0), Capture) as server:
        for key in list(os.environ):
            if key.startswith(("ANTHROPIC_", "CLAUDE_")):
                monkeypatch.delenv(key)
        monkeypatch.setenv("HOME", str(gl_home))
        monkeypatch.setenv("ANTHROPIC_API_KEY", "offline")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            assert harness.ask(prompt, "claude", cwd=repo, fallbacks=[], timeout=30) == ""
            first = len(requests)
            output, rc, _ = bughunt.run_agent_with_fallback(prompt, repo, timeout_mins=1, agents=["claude"], mode="review")
            assert rc != 0
            if "unknown option" in output and any(flag in output for flag in harness.TEXT_CONTROLS["claude"] if flag.startswith("--")):
                assert not requests  # older Claude versions reject the invocation before contacting the API
                return
            assert 0 < first < len(requests)
            before_decision = len(requests)
            monkeypatch.delenv("ANTHROPIC_API_KEY")
            monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "offline")
            result = decide.batch(prompt, {"q": {"question": "Done?"}}, model=decide.HAIKU, timeout=30)
            assert result["q"]["provider"] == "local"
            assert any(b"QUESTIONS" in body for body in requests[before_decision:])
        finally:
            server.shutdown()
    for body in requests:
        assert prompt in json.dumps(json.loads(body)["messages"], ensure_ascii=False)
        assert b"private-sentinel-545" not in body and not json.loads(body).get("tools")
        assert b"untracked-sentinel-545" not in body
    assert {p.name for p in repo.iterdir()} == {".git", "private.txt", "untracked-sentinel-545"}


def test_sec3_toolless_gemini_skip_trust_and_isolated_cwd(signed_in_agents, harness_env, tmp_path, monkeypatch):
    # Approval defaults and a private cwd cannot disable tools. Reject runners without tool controls before spawning;
    # codex and agy run, isolated the same way, with theirs.
    repo = tmp_path / "real-repo"
    repo.mkdir()
    seen = []

    def run(cmd, *, cwd, **kwargs):
        seen.append(cmd[0])
        assert Path(cwd) != repo
        assert kwargs["env"]["TMPDIR"] == cwd
        assert not any(key.startswith("GIT_") for key in kwargs["env"])
        assert Path(cwd).stat().st_mode & 0o777 == 0o700
        assert not list(Path(cwd).iterdir())
        out = {"codex": _codex_events("ok"), "agy": '{"event":"result","result":{"status":"SUCCESS","response":"ok"}}'}
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=out.get(cmd[0], "ok"), stderr="")

    monkeypatch.setattr(harness.subprocess, "run", run)
    monkeypatch.setattr(harness, "_run_agy_toolless", run)
    for name in ("gemini", "opencode", "pi"):
        assert harness.ask("hi", model=name, cwd=repo, fallbacks=[]) == ""
        assert seen == []
    assert harness.ask("hi", model="claude", cwd=repo, fallbacks=[]) == "ok"
    assert seen == ["claude"]
    for name in ("codex", "agy"):  # tool-free text now has real controls for these too
        assert harness.ask("hi", model=name, cwd=repo, fallbacks=[]) == "ok"
    assert seen == ["claude", "codex", "agy"]


def test_restricted_fallback_distinguishes_missing_from_non_executable(gl_home, monkeypatch):
    import bughunt

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    cli = gl_home / "claude"
    monkeypatch.setitem(harness.CONFIG, "harnesses", {"claude": {"bin": str(cli)}})
    monkeypatch.setitem(harness.CONFIG, "model_fallbacks", {"review": ["claude:sonnet"]})
    monkeypatch.setattr(harness, "installed", lambda name: True)  # executable disappears after discovery
    reasons = []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *args: reasons.append(args[-1]))
    monkeypatch.setattr(harness, "emit_fallback", lambda *args: reasons.append(args[-1]))
    for reason in ("missing", "unavailable"):
        assert harness.ask("hello", "claude:opus", fallbacks=["claude:sonnet"]) == ""
        assert bughunt.run_agent_with_fallback("hello", gl_home, agents=["claude"], mode="review")[1] == 127
        assert reasons == [reason, reason]
        reasons.clear()
        cli.touch()


def test_catalog_sources_and_stale_discovery(gl_home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(gl_home))
    monkeypatch.setattr(harness, "CONFIG", {"harnesses": {}})
    monkeypatch.setattr(harness.harness_models, "_fetch_claude_api", list)
    monkeypatch.setattr(harness.harness_models, "_fetch_codex_rpc", list)
    for name, output in (("agy", "bad"), ("gemini", "bad"), ("opencode", "vendor/model"), ("pi", "provider model context\nvendor lite 128K")):
        exe = gl_home / name
        exe.write_text(f"#!/bin/sh\necho '{output}'\n")
        exe.chmod(0o700)
        harness.CONFIG["harnesses"][name] = {"bin": str(exe)}
    monkeypatch.setattr(harness, "installed", lambda h: True)
    (gl_home / "models-agy.json").write_text(json.dumps({"t": 1, "models": [["gemini-test", "Test"], ["--flag", "bad"], 5]}))
    cache = gl_home / "models_cache.json"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-test"}, {"slug": "bad space"}]}))
    harness.os.utime(cache, (1, 1))
    rows = {m["id"]: m for m in harness.models()}
    assert all(harness.route(h) == (h, None) and h in rows for h in harness.H)
    assert rows["gemini-test"]["source"] == rows["gpt-test"]["source"] == "stale cache"
    assert rows["claude"]["source"] == rows["gemini:flash"]["source"] == "bundled"
    assert rows["pi:vendor/lite"]["source"] == rows["opencode:vendor/model"]["source"] == "live"
    assert "agy:--flag" not in rows and "codex:bad space" not in rows
    cache.write_text('{"models":42}')
    (gl_home / "models-agy.json").unlink()
    rows = {m["id"]: m for m in harness.models()}
    assert rows["agy"]["source"] == rows["codex"]["source"] == "unavailable"
    assert rows["opencode:vendor/model"]["source"] == "cached"


def test_eligible_records_a_fallback_when_the_first_choice_is_skipped(gl_home, monkeypatch):
    events = []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *args: events.append(args))
    monkeypatch.setattr(harness, "unavailable", lambda h: "auth" if h == "claude" else None)
    chain = [("claude", "opus", None), ("codex", "gpt-test", None)]
    assert harness.eligible(chain)[0] == [("codex", "gpt-test", None)] and not events  # a lookup launches nothing
    assert harness.eligible(chain, record=True)[0] == [("codex", "gpt-test", None)]
    assert events == [("claude", "codex", "gpt-test", "auth")]
    events.clear()
    monkeypatch.setattr(harness, "unavailable", lambda h: None)
    monkeypatch.setattr(harness, "is_capped", lambda h, m, now=None: "cooldown" if m == "opus" else None)
    assert harness.eligible(chain, record=True)[0] == [("codex", "gpt-test", None)]
    assert events == [("claude", "codex", "gpt-test", "cooldown")]
    events.clear()
    monkeypatch.setattr(harness, "is_capped", lambda h, m, now=None: None)
    assert harness.eligible(chain, record=True)[0] == chain and not events  # first choice launches: no fallback
    monkeypatch.setattr(harness, "unavailable", lambda h: "missing")
    assert harness.eligible(chain, record=True)[0] == [] and not events  # nothing launches: nothing to fall back to


def test_none_ready_names_who_to_sign_in(gl_home, monkeypatch):
    """A new host's first launch: "claude (auth), codex (auth), agy (missing)" said nothing to act on."""
    why = {"claude": "auth", "codex": "auth", "agy": "missing"}
    monkeypatch.setattr(harness, "unavailable", lambda h: why[h])
    ready, skips = harness.eligible([("claude", "opus", None), ("claude", "sonnet", None), ("codex", None, None), ("agy", None, None)])
    assert not ready
    assert harness.none_ready(skips) == "No agent can start. claude, codex: not signed in (run it once in a terminal on that machine)"
    assert harness.none_ready(["agy (missing)", "codex (missing)"]) == "No agent can start. agy, codex: not installed"
    assert harness.none_ready(["codex:gpt (cooldown)", "agy (missing)"]) == "No agent can start. codex: out of quota"


def test_eligible_on_another_host_skips_local_checks_but_keeps_quota(gl_home, monkeypatch):
    monkeypatch.setattr(harness, "unavailable", lambda h: "missing")
    chain = [("claude", "opus", None), ("codex", "gpt-test", None)]
    assert harness.eligible(chain)[0] == []
    assert harness.eligible(chain, local=False) == (chain, [])
    monkeypatch.setattr(harness, "is_capped", lambda h, m, now=None: "cooldown" if h == "claude" else None)
    assert harness.eligible(chain, local=False) == ([("codex", "gpt-test", None)], ["claude:opus (cooldown)"])


def test_subscription_eligible_checks_each_login_in_its_own_directory(harness_env, gl_home, monkeypatch):
    harness_env["codex"] = {"subscriptions": [
        {"id": "a", "home": str(gl_home / "codex-a")},
        {"id": "b", "home": str(gl_home / "codex-b")},
    ]}
    harness_env["claude"] = {"subscriptions": [{"id": "work", "config_dir": str(gl_home / "claude-work")}]}
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(harness, "installed", lambda name: name in ("codex", "claude"))
    (gl_home / "codex-b").mkdir()
    (gl_home / "codex-b" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "synthetic"}}))
    probes = []

    def run(cmd, **kw):
        home = (kw.get("env") or {}).get("CLAUDE_CONFIG_DIR" if cmd[0] == "claude" else "CODEX_HOME")
        probes.append((cmd[0], home))
        ok = home == str((gl_home / "claude-work").resolve())
        return harness.subprocess.CompletedProcess(cmd, 0 if ok else 1, json.dumps({"loggedIn": ok}) if cmd[0] == "claude" else "", "")

    monkeypatch.setattr(harness.subprocess, "run", run)
    events = []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *args: events.append(args))
    ready, skips = harness.subscription_eligible([("codex", "gpt-test", None), ("claude", None, None)], record=True)
    # codex#a has no token and its own login probe fails; codex#b's own auth.json answers without a probe
    assert ready == [("codex#b", "gpt-test", None), ("claude#work", None, None)]
    assert skips == ["codex#a:gpt-test (auth)"]
    assert probes == [("codex", str((gl_home / "codex-a").resolve())), ("claude", str((gl_home / "claude-work").resolve()))]
    assert events == [("codex", "codex", "gpt-test", "auth")]
    assert harness.unavailable("codex", "missing-id") == "missing"
    assert harness.subscription_eligible([("codex", "gpt-test", None)], local=False)[0] == [
        ("codex#a", "gpt-test", None), ("codex#b", "gpt-test", None)]


def test_sign_in_check_of_a_login_at_the_default_codex_directory_ignores_an_inherited_codex_home(harness_env, gl_home, monkeypatch):
    home = gl_home / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "synthetic"}}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(gl_home / "elsewhere"))  # signed out there
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    harness_env["codex"] = {"subscriptions": [{"id": "own", "home": "~/.codex"}]}
    monkeypatch.setattr(harness, "installed", lambda name: name == "codex")
    probes = []
    monkeypatch.setattr(harness.subprocess, "run", lambda cmd, **kw: probes.append(cmd) or harness.subprocess.CompletedProcess(cmd, 1, "", ""))
    assert harness.unavailable("codex", "own") is None and not probes  # ~/.codex's own auth.json, no probe
    assert harness.unavailable("codex") == "auth"  # the inherited login still answers for the implicit one


def test_default_agy_model_and_bughunt_slot(harness_env, gl_home, monkeypatch):
    def _no_spawn(*_a, **_kw):
        raise AssertionError("default_agy_model must never spawn a subprocess")

    monkeypatch.setattr(harness.subprocess, "run", _no_spawn)
    # No configured model and no cached catalog -> bundled default for bughunt slot, None for review
    assert harness.default_agy_model() == harness.DEFAULT_AGY_MODEL
    assert harness.default_model_for("agy", "bughunt") == (harness.DEFAULT_AGY_MODEL, None)
    assert harness.default_model_for("agy", "review") == (None, None)

    cache = gl_home / "models-agy.json"
    # Cached catalog containing the bundled default keeps it
    cache.write_text(json.dumps({"t": 1, "models": [
        ["gemini-4-neon-high", "Gemini Neon (High)"],
        [harness.DEFAULT_AGY_MODEL, "Gemini Neon (Medium)"],
    ]}))
    assert harness.default_agy_model() == harness.DEFAULT_AGY_MODEL

    # Cached catalog without the bundled default prefers the first gemini-* slug
    cache.write_text(json.dumps({"t": 1, "models": [
        ["claude-opus-5-5-high", "Opus"],
        ["gemini-5-nova-medium", "Nova"],
    ]}))
    assert harness.default_agy_model() == "gemini-5-nova-medium"

    # Cached catalog with only non-gemini models falls back to its first valid entry
    cache.write_text(json.dumps({"t": 1, "models": [["claude-opus-5-5-high", "Opus"]]}))
    assert harness.default_agy_model() == "claude-opus-5-5-high"

    # Invalid slugs or corrupt cache fall back safely to the bundled default
    cache.write_text(json.dumps({"t": 1, "models": [["--inject", "Bad"]]}))
    assert harness.default_agy_model() == harness.DEFAULT_AGY_MODEL
    cache.write_text("{corrupt")
    assert harness.default_agy_model() == harness.DEFAULT_AGY_MODEL

    # Explicit harnesses.agy.model always wins
    harness_env["agy"] = {"bypass": True, "model": "gemini-4-neon-high", "effort": "high"}
    assert harness.default_agy_model() == "gemini-4-neon-high"
    assert harness.default_model_for("agy", "bughunt") == ("gemini-4-neon-high", "high")


@pytest.mark.parametrize("supported", [True, False])
def test_codex_effort_uses_the_flag_its_cli_has(gl_home, monkeypatch, supported):
    # Real _takes_flag subcommand probe + cli-caps.json cache: top-level `codex --help` has no --effort; `exec --help` may.
    harness._takes_flag.cache_clear()
    fake = gl_home / ("codex-new" if supported else "codex-old")
    exec_help = "  --effort <EFFORT>  Reasoning effort" if supported else "  -c <key=value>"
    fake.write_text(f"#!/bin/sh\nif [ \"$1\" = \"exec\" ]; then\n  printf '%s\\n' '{exec_help}'\nelse\n  printf '%s\\n' '  -c <key=value>'\nfi\n")
    fake.chmod(0o700)
    monkeypatch.setattr(harness, "binary", lambda n: str(fake))
    monkeypatch.setenv("CODEX_HOME", str(gl_home / "codex"))
    cmd = harness.argv("codex", "x", model="m", effort="low", sid="t1")[0]
    if supported:
        assert cmd[cmd.index("--effort") + 1] == "low" and not any("model_reasoning_effort" in a for a in cmd)
    else:
        assert "--effort" not in cmd and "model_reasoning_effort=low" in cmd
    assert "-c" in harness.model_args("codex", "m", "low")  # the interactive CLI has no --effort
    assert harness._takes_flag(str(fake), "--effort <") is False
    assert harness._takes_flag(str(fake), "--effort <", "exec") is supported
    # Subcommand and top-level capabilities cache under distinct keys in cli-caps.json
    caps = json.loads((gl_home / "cli-caps.json").read_text())
    assert any(k.endswith(":exec --effort <") and v is supported for k, v in caps.items())
    assert any(k.endswith(":--effort <") and v is False for k, v in caps.items())
    harness._takes_flag.cache_clear()
    monkeypatch.setattr(harness.subprocess, "run", lambda *a, **kw: pytest.fail("should not spawn"))
    assert harness._takes_flag(str(fake), "--effort <", "exec") is supported
    assert harness._takes_flag(str(gl_home / "missing-codex"), "--effort <", "exec") is False


def test_ask_falls_back_when_older_claude_fails_before_model(gl_home, tmp_path, monkeypatch):
    """A Claude binary in ~/.claude/local that fails without stdout moves on to Codex."""
    assert harness.cli_never_ran(1, "") is True
    assert harness.cli_never_ran(127, "  \n") is True
    assert harness.cli_never_ran(0, "") is False
    assert harness.cli_never_ran(128, "") is False
    assert harness.cli_never_ran(-15, "") is False
    assert harness.cli_never_ran(True, "") is False
    assert harness.cli_never_ran(1, None) is False
    assert harness.cli_never_ran(1, "API Error: 500\n") is False

    home = tmp_path / "home"
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    claude = home / ".claude" / "local" / "claude"
    codex = home / ".local" / "bin" / "codex"
    claude.parent.mkdir(parents=True)
    codex.parent.mkdir(parents=True)
    claude.write_text("#!/bin/sh\nexit 1\n")
    claude.chmod(0o755)
    codex.write_text(f"#!{sys.executable}\nimport json, sys\nsys.stdin.read()\n"
                     "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'from codex'}}))\n"
                     "print(json.dumps({'type': 'turn.completed'}))\n")
    codex.chmod(0o755)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(empty_path))
    monkeypatch.setattr(harness.bins, "DIRS", tuple(d for d in harness.bins.DIRS if d.startswith("~")))
    monkeypatch.setitem(harness.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setitem(harness.CONFIG, "harnesses", {})
    reasons = []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a: reasons.append(a[-1]))

    def run_case(body):
        claude.write_text("#!/bin/sh\n" + body + "\n")
        claude.chmod(0o755)
        reasons.clear()
        harness.clear_limit("claude")
        return harness.ask("hi", model="claude-haiku-5-5")

    assert harness.binary("claude") == str(claude)
    assert harness.binary("codex") == str(codex)
    assert run_case('echo "error: unknown option \'--safe-mode\'" >&2; exit 1') == "from codex"
    assert reasons == ["unavailable"] and harness.is_capped("claude") is None
    assert run_case("echo 'TypeError: undefined is not a function' >&2; exit 1") == "from codex"
    assert reasons == ["unavailable"] and harness.is_capped("claude") is None
    assert run_case("echo 'env: node: No such file or directory' >&2; exit 127") == "from codex"
    assert reasons == ["missing"] and harness.is_capped("claude") is None
    assert run_case("echo \"You've hit your 5-hour limit.\" >&2; exit 1") == "from codex"
    assert reasons == ["rate_limit"] and harness.is_capped("claude") == "cooldown"

    assert run_case("echo 'API Error: 500'; exit 1") == "" and reasons == []
    assert run_case("kill -TERM $$") == "" and reasons == []
    assert run_case("exit 0") == "" and reasons == []


def test_codex_unavailable_checks_codex_api_key_not_openai_api_key(harness_env, gl_home, monkeypatch):
    codex_home = gl_home / "codex-empty"
    codex_home.mkdir()
    monkeypatch.setenv("HOME", str(gl_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(harness, "installed", lambda name: name == "codex")
    probes = []

    def fake_probe(cmd, **kw):
        probes.append(cmd)
        return harness.subprocess.CompletedProcess(cmd, 1, "", "Not logged in\n")

    monkeypatch.setattr(harness.subprocess, "run", fake_probe)

    # OPENAI_API_KEY authenticates neither interactive codex nor headless codex exec
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-only")
    assert harness.unavailable("codex") == "auth"
    assert harness.unavailable("codex", headless=True) == "auth"
    assert len(probes) == 2

    # Blank CODEX_API_KEY does not count as authenticated in either mode
    monkeypatch.setenv("CODEX_API_KEY", "   ")
    assert harness.unavailable("codex") == "auth"
    assert harness.unavailable("codex", headless=True) == "auth"

    # CODEX_API_KEY authenticates headless codex exec without auth.json/probe,
    # but interactive codex TUI ignores CODEX_API_KEY and must still return "auth"
    probes.clear()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-key")
    assert harness.unavailable("codex", headless=True) is None
    assert probes == []
    assert harness.unavailable("codex") == "auth"
    assert len(probes) == 1
    chain = [("codex", None, None)]
    assert harness.eligible(chain)[0] == []
    assert harness.eligible(chain, headless=True)[0] == chain
    assert harness.subscription_eligible(chain)[0] == []
    assert harness.subscription_eligible(chain, headless=True)[0] == chain

    # Saved auth.json OPENAI_API_KEY (written by `codex login --with-api-key`) authenticates both modes
    probes.clear()
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    (codex_home / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-saved"}))
    assert harness.unavailable("codex") is None
    assert harness.unavailable("codex", headless=True) is None
    assert probes == []


def test_interactive_protects_dash_prefixed_and_quoted_prompts(harness_env):
    dash_prompts = (
        "- Fix bug",
        "--help",
        "-h",
        "--dangerously-skip-permissions",
        "--model",
        "--model=foo",
        "-model",
        "-i",
        "-p",
        "-v",
        "--version",
        "- item 1\n- a=b",
        '-"foo"',
        "-'foo'",
    )
    for prompt in dash_prompts:
        assert harness.interactive("opencode", prompt)[-1] == f"--prompt={prompt}"
        assert harness.interactive("gemini", prompt)[-1] == f"--prompt-interactive={prompt}"
        assert harness.interactive("agy", prompt)[-1] == f"--prompt-interactive= {prompt}"
        assert harness.interactive("antigravity", prompt)[-1] == f"--prompt-interactive= {prompt}"
        for name in ("opencode", "gemini", "agy", "antigravity"):
            cmd = harness.interactive(name, prompt)
            assert prompt not in cmd, (name, cmd)
        for name in ("claude", "codex", "pi"):
            assert harness.interactive(name, prompt)[-2:] == ["--", prompt]

    # Non-dash prompts stay separate tokens so yargs-based CLIs (opencode, gemini) preserve matching outer quotes
    for prompt in ('"go"', "'go'", '""', "''", '"-foo"', "'--help'", '"a" "b"', " --model", " -i"):
        assert harness.interactive("opencode", prompt)[-2:] == ["--prompt", prompt]
        assert harness.interactive("gemini", prompt)[-2:] == ["-i", prompt]
        assert harness.interactive("agy", prompt)[-2:] == ["-i", prompt]
        assert harness.interactive("antigravity", prompt)[-2:] == ["-i", prompt]
        for name in ("claude", "codex", "pi"):
            assert harness.interactive(name, prompt)[-2:] == ["--", prompt]


def test_interactive_agy_real_parser_accepts_recognized_flags(gl_home, tmp_path):
    """Exercise harness.interactive('agy', ...) through the real agy parser when installed."""
    import shutil

    agy_bin = harness.binary("agy")
    resolved = agy_bin if os.path.isabs(agy_bin) else shutil.which(agy_bin)
    if not resolved or not os.access(resolved, os.X_OK):
        return
    iso = tmp_path / "agy-iso"
    iso.mkdir()
    env = {**os.environ, "HOME": str(iso), "XDG_CONFIG_HOME": str(iso), "XDG_DATA_HOME": str(iso), "AGY_HOME": str(iso)}

    # Control: bare --prompt-interactive=<recognized flag> still triggers agy's exit-2 guard
    control = subprocess.run(
        [resolved, "--mode", "accept-edits", "--prompt-interactive=--dangerously-skip-permissions"],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        start_new_session=True, check=False,
    )
    assert control.returncode == 2 and "took" in (control.stderr or ""), (control.returncode, control.stderr)

    # Every recognized flag name, =form, single-dash Go flag, help flag, and non-dash variant must pass CLI parsing
    # and reach interactive TUI startup (bubbletea opening /dev/tty, which fails fast in a detached session).
    prompts = (
        "--dangerously-skip-permissions",
        "--model",
        "--model=foo",
        "-model",
        "-i",
        "-p",
        "-c",
        "-r",
        "-v",
        "--version",
        "-h",
        "--help",
        "- Fix bug",
        " --model",
    )
    for prompt in prompts:
        cmd = harness.interactive("agy", prompt)
        assert cmd[0] == resolved
        res = subprocess.run(
            cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            start_new_session=True, check=False,
        )
        assert res.returncode == 0, (prompt, cmd, res.returncode, res.stdout, res.stderr)
        assert "Usage of agy" not in (res.stderr or "") and "Error:" not in (res.stderr or ""), (
            prompt, cmd, res.stdout, res.stderr,
        )
        assert "TTY" in (res.stdout or "") or "tty" in (res.stdout or ""), (prompt, cmd, res.stdout, res.stderr)


def test_ask_keyed_exclude_sets_quota_wait_and_skips_excluded_in_fallback_event(gl_home, tmp_path, monkeypatch):
    """_ask_order filters keyed exclusions before cap checks so quota_wait and _emit_fallback ignore excluded logins."""
    work_dir, home_dir = tmp_path / "sub-work", tmp_path / "sub-home"
    work_dir.mkdir()
    home_dir.mkdir()
    log_file = tmp_path / "ask-calls.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "sys.stdin.read()\n"
        "cfg = os.environ.get('CLAUDE_CONFIG_DIR')\n"
        "model = sys.argv[sys.argv.index('--model') + 1]\n"
        f"with pathlib.Path({str(log_file)!r}).open('a') as f:\n"
        "    f.write(json.dumps({'cfg': cfg, 'model': model}) + '\\n')\n"
        "print(json.dumps({'type': 'result', 'is_error': False, 'subtype': 'success', 'result': f'from {model}'}))\n"
    )
    fake_claude.chmod(0o755)
    monkeypatch.setattr(harness, "installed", lambda name: name == "claude")
    monkeypatch.setattr(harness, "binary", lambda name: str(fake_claude))
    monkeypatch.setitem(
        harness.CONFIG,
        "harnesses",
        {
            "claude": {
                "bin": str(fake_claude),
                "subscriptions": [{"id": "work", "config_dir": str(work_dir)}, {"id": "home", "config_dir": str(home_dir)}],
            },
        },
    )
    emitted = []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a: emitted.append(a))

    # Cap work on haiku only; home remains uncapped.
    harness.record_limit("claude#work", "model_capacity_exhausted", model="claude-haiku-5-5")

    # 1. Excluding uncapped home leaves only capped work -> quota_wait=True, no subprocess, no fallback event.
    t1: dict[str, object] = {}
    assert harness.ask("hi", model="claude-haiku-5-5", fallbacks=[], exclude=("claude#home",), timing=t1) == ""
    assert t1.get("quota_wait") is True and not log_file.exists() and emitted == [], (t1, emitted)

    # 2. Excluding every login leaves nothing to check for caps -> quota_wait stays unset.
    t2: dict[str, object] = {}
    assert harness.ask("hi", model="claude-haiku-5-5", fallbacks=[], exclude=("claude#work", "claude#home"), timing=t2) == ""
    assert "quota_wait" not in t2 and not log_file.exists() and emitted == [], (t2, emitted)

    # 3. With a Sonnet fallback and home excluded, emitted fallback targets claude-sonnet-4-6 on work (not excluded home on haiku).
    t3: dict[str, object] = {}
    out = harness.ask(
        "hi",
        model="claude-haiku-5-5",
        fallbacks=["claude:claude-sonnet-4-6"],
        exclude=("claude#home",),
        timing=t3,
    )
    assert out == "from claude-sonnet-4-6" and "quota_wait" not in t3, (out, t3)
    assert emitted == [("claude", "claude", "claude-sonnet-4-6", "cooldown")], emitted
    calls = [(c["cfg"], c["model"]) for c in (json.loads(ln) for ln in log_file.read_text().splitlines())]
    assert calls == [(str(work_dir), "claude-sonnet-4-6")], calls


def test_agy_oauth_prompt_detected_and_signed_out_agy_preflighted(harness_env, gl_home, monkeypatch):
    """Signed-out agy is skipped in harness.ask() without spawning, and AUTH_ERR_RE matches its browser OAuth prompt."""
    oauth_prompt = (
        "Authentication required. Please visit the URL to log in:\n"
        "https://accounts.example.invalid/oauth\n"
        "Waiting for authentication (timeout 60s)...\n"
    )
    assert harness.is_unavailable_error(oauth_prompt)
    assert harness.fallback_reason(oauth_prompt) == "auth"
    assert harness.fallback_reason("test_login: asserts authentication required for /admin") is None

    empty_agy = gl_home / "agy-signed-out"
    empty_agy.mkdir()
    monkeypatch.setenv("AGY_HOME", str(empty_agy))
    monkeypatch.setattr(harness, "installed", lambda n: n in ("agy", "claude"))
    called, reasons = [], []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a: reasons.append(a[-1]))

    def run(cmd, **kw):
        called.append(cmd[0])
        return harness.subprocess.CompletedProcess(cmd, 0, stdout="claude saved it", stderr="")

    monkeypatch.setattr(harness.subprocess, "run", run)
    assert harness.unavailable("agy") == "auth"
    assert harness.ask("hi", model="agy", fallbacks=["claude"], timeout=8, slot="brief") == "claude saved it"
    assert called == ["claude"]
    assert reasons == ["auth"]

    called.clear()
    timing: dict = {}
    assert harness.ask("hi", model="agy", fallbacks=[], timeout=8, timing=timing) == ""
    assert called == [] and "quota_wait" not in timing

    # Non-empty keyed exclude still preflights signed-out agy and keeps quota_wait unset on auth skip.
    called.clear()
    reasons.clear()
    assert harness.ask("hi", model="agy", fallbacks=["claude"], exclude=("claude#home",), timeout=8, slot="brief") == "claude saved it"
    assert called == ["claude"] and reasons == ["auth"]
    called.clear()
    timing_excl: dict = {}
    assert harness.ask("hi", model="agy", fallbacks=[], exclude=("claude#home",), timeout=8, timing=timing_excl) == ""
    assert called == [] and "quota_wait" not in timing_excl


def test_ask_expired_agy_oauth_timeout_falls_back_and_records_outage(harness_env, gl_home, monkeypatch):
    """Expired agy token that stalls on browser OAuth until TimeoutExpired detects auth, records outage, and falls back."""
    agy_dir = gl_home / "agy-expired"
    agy_dir.mkdir()
    tok = agy_dir / "antigravity-oauth-token"
    tok.write_text(json.dumps({"token": {"access_token": "expired", "refresh_token": "bad"}}))
    monkeypatch.setenv("AGY_HOME", str(agy_dir))
    monkeypatch.setattr(harness, "installed", lambda n: n in ("agy", "claude"))
    called, reasons = [], []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a: reasons.append(a[-1]))

    oauth_stderr = (
        b"Authentication required. Please visit the URL to log in:\n"
        b"https://accounts.example.invalid/oauth\n"
        b"Waiting for authentication (timeout 60s)...\n"
    )

    def run(cmd, **kw):
        called.append(cmd[0])
        if cmd[0] == "agy":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 8), output=b"", stderr=oauth_stderr)
        return harness.subprocess.CompletedProcess(cmd, 0, stdout="from claude", stderr="")

    monkeypatch.setattr(harness.subprocess, "run", run)
    monkeypatch.setattr(harness, "_run_agy_toolless", run)
    assert harness.unavailable("agy") is None
    assert harness.ask("hi", model="agy", fallbacks=["claude"], timeout=8, slot="brief") == "from claude"
    assert called == ["agy", "claude"]
    assert reasons == ["auth"]
    assert harness.unavailable("agy") == "auth"
    assert harness.is_capped("agy") is None  # auth outage is never misclassified as quota

    # Second call skips agy immediately while the same expired token file sits untouched on disk
    called.clear()
    reasons.clear()
    assert harness.ask("hi again", model="agy", fallbacks=["claude"], timeout=8, slot="brief") == "from claude"
    assert called == ["claude"] and reasons == ["auth"]

    # Re-login rewrites the token file: outage clears immediately without waiting for TTL
    tok.write_text(json.dumps({"token": {"access_token": "fresh-access-token", "refresh_token": "fresh-refresh-token"}}))
    assert harness.unavailable("agy") is None

    # A genuine slow timeout with no auth/limit text does NOT fall back or record an outage
    called.clear()
    reasons.clear()

    def slow_timeout(cmd, **kw):
        called.append(cmd[0])
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 8), output=b"", stderr=b"")

    monkeypatch.setattr(harness.subprocess, "run", slow_timeout)
    monkeypatch.setattr(harness, "_run_agy_toolless", slow_timeout)
    assert harness.ask("hi", model="agy", fallbacks=["claude"], timeout=8) == ""
    assert called == ["agy"] and reasons == [] and harness.unavailable("agy") is None


def test_agy_outage_survives_2s_mtime_boundary_and_clear_auth_failure(harness_env, gl_home, monkeypatch):
    """Age-independent token fingerprints keep an outage live past 2s, and clear_auth_failure respects `started`."""
    agy_dir = gl_home / "agy-age"
    agy_dir.mkdir()
    tok = agy_dir / "antigravity-oauth-token"
    tok.write_text(json.dumps({"token": {"access_token": "expired", "refresh_token": "bad"}}))
    monkeypatch.setenv("AGY_HOME", str(agy_dir))
    monkeypatch.setattr(harness, "installed", lambda n: n in ("agy", "claude"))

    harness.note_auth_failure("agy")
    assert harness.unavailable("agy") == "auth"
    # Backdate time past diag.stat_key()'s 2s freshness boundary without modifying the file
    sig_before = harness._agy_token_sig()
    real_time_ns = time.time_ns
    monkeypatch.setattr(harness.diag.time, "time_ns", lambda: real_time_ns() + 10_000_000_000)
    assert harness._agy_token_sig() == sig_before
    assert harness.unavailable("agy") == "auth"

    # clear_auth_failure preserves a newer outage when started < recorded_at, and clears when started >= recorded_at
    harness.clear_auth_failure("agy", started=time.time() - 60)
    assert harness.unavailable("agy") == "auth"
    harness.clear_auth_failure("agy", started=time.time() + 1)
    assert harness.unavailable("agy") is None

    # End-to-end: a successful ask() clears a pre-existing auth outage
    harness.note_auth_failure("agy")
    assert harness.unavailable("agy") == "auth"
    tok.write_text(json.dumps({"token": {"access_token": "fresh", "refresh_token": "good"}}))
    fake_ok = lambda cmd, **kw: harness.subprocess.CompletedProcess(
        cmd, 0, stdout=json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}), stderr="",
    )
    monkeypatch.setattr(harness.subprocess, "run", fake_ok)
    monkeypatch.setattr(harness, "_run_agy_toolless", fake_ok)
    assert harness.ask("hi", model="agy", fallbacks=[], timeout=8) == "ok"
    assert not harness.harness_limits._load_auth()


def test_ask_real_agy_oauth_stall_fails_over_within_shared_deadline_and_prunes_models(harness_env, gl_home, tmp_path, monkeypatch):
    """Real sleeping agy OAuth stall aborts fast within a shared deadline, skips sibling agy models, and runs fallback."""
    agy_bin = tmp_path / "agy"
    claude_bin = tmp_path / "claude"
    agy_bin.write_text(
        "#!/bin/sh\n"
        "echo 'Authentication required. Please visit the URL to log in:' >&2\n"
        "echo 'https://accounts.example.invalid/oauth' >&2\n"
        "echo 'Waiting for authentication (timeout 60s)...' >&2\n"
        "sleep 30\n"
    )
    agy_bin.chmod(0o755)
    claude_bin.write_text(
        "#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'claude saved within deadline'}))\n"
    )
    claude_bin.chmod(0o755)
    agy_dir = gl_home / "agy-real"
    agy_dir.mkdir()
    (agy_dir / "antigravity-oauth-token").write_text(json.dumps({"token": {"access_token": "exp", "refresh_token": "bad"}}))
    monkeypatch.setenv("AGY_HOME", str(agy_dir))
    monkeypatch.setitem(harness.CONFIG, "harnesses", {
        "agy": {"bin": str(agy_bin)},
        "claude": {"bin": str(claude_bin)},
    })
    monkeypatch.setattr(harness, "binary", lambda n: str(agy_bin) if n == "agy" else str(claude_bin))
    monkeypatch.setattr(harness, "installed", lambda n: n in ("agy", "claude"))
    fallbacks_emitted = []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a: fallbacks_emitted.append(a))

    t0 = time.monotonic()
    ans = harness.ask(
        "hi", model="agy:gemini-4-neon-high",
        fallbacks=["agy:gemini-3.8-flash-medium", "claude"],
        timeout=4, deadline=t0 + 4, slot="brief",
    )
    elapsed = time.monotonic() - t0
    assert ans == "claude saved within deadline"
    assert elapsed < 3.0, f"expected fast OAuth abort within deadline, took {elapsed:.2f}s"
    assert fallbacks_emitted == [("agy", "claude", None, "auth")], fallbacks_emitted
    assert harness.unavailable("agy") == "auth"

    # Detached descendant inheriting stdout/stderr (silent OR actively writing) must NOT hang past deadline
    harness.clear_auth_failure("agy")
    agy_bin.write_text(
        "#!/usr/bin/env python3\nimport json, subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import sys, time\\nfor _ in range(200): sys.stderr.write(\"tick\\\\n\"); sys.stderr.flush(); time.sleep(0.02)'], start_new_session=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done despite child'}}), flush=True)\n"
    )
    agy_bin.chmod(0o755)
    t1 = time.monotonic()
    assert harness.ask("hi", model="agy", fallbacks=[], timeout=4, deadline=t1 + 4) == "done despite child"
    assert time.monotonic() - t1 < 2.0

    # Closing stdout/stderr before >1s of final teardown must wait for the full configured timeout (not abort at 1s)
    agy_bin.write_text(
        "#!/usr/bin/env python3\nimport json, os, time\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'closed early'}}), flush=True)\n"
        "os.close(1); os.close(2); time.sleep(1.2)\n"
    )
    agy_bin.chmod(0o755)
    assert harness.ask("hi", model="agy", fallbacks=[], timeout=4) == "closed early"

    # Partial setup failure (e.g. EMFILE on 2nd os.dup) cleans up already-duped fds and terminates the spawned child
    real_dup = os.dup
    duped_fds: list[int] = []
    def failing_dup(fd):
        if len(duped_fds) == 1:
            raise OSError("EMFILE")
        new_fd = real_dup(fd)
        duped_fds.append(new_fd)
        return new_fd
    monkeypatch.setattr(harness.os, "dup", failing_dup)
    with pytest.raises(OSError, match="EMFILE"):
        harness._run_agy_toolless([sys.executable, "-c", "import time; time.sleep(10)"], input="hi", timeout=4)
    monkeypatch.setattr(harness.os, "dup", real_dup)
    assert len(duped_fds) == 1
    with pytest.raises(OSError):
        os.fstat(duped_fds[0])  # first dup'd fd must have been closed in finally


def test_ask_stale_failure_after_token_rotation_and_timeout_json_prose_safety(harness_env, gl_home, monkeypatch):
    """Mid-call token refresh is never poisoned by a stale failure; timed-out JSON model prose never triggers cooldown/auth."""
    agy_dir = gl_home / "agy-rotate"
    agy_dir.mkdir()
    tok = agy_dir / "antigravity-oauth-token"
    tok.write_text(json.dumps({"token": {"access_token": "old", "refresh_token": "old"}}))
    monkeypatch.setenv("AGY_HOME", str(agy_dir))
    monkeypatch.setattr(harness, "installed", lambda n: n in ("agy", "claude", "codex"))

    # 1. User re-signs in while agy attempt is still running -> stale failure must NOT mark fresh token outaged
    def rotate_then_fail(cmd, **kw):
        if cmd[0] == "agy":
            tok.write_text(json.dumps({"token": {"access_token": "fresh-login", "refresh_token": "fresh-refresh"}}))
            return harness.subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Authentication required. Please visit the URL to log in:\n")
        return harness.subprocess.CompletedProcess(cmd, 0, stdout="claude ok", stderr="")

    monkeypatch.setattr(harness.subprocess, "run", rotate_then_fail)
    monkeypatch.setattr(harness, "_run_agy_toolless", rotate_then_fail)
    assert harness.ask("hi", model="agy", fallbacks=["claude"], timeout=8) == "claude ok"
    assert harness.unavailable("agy") is None

    # 2. TimeoutExpired with JSON model prose (both progress AND successful result envelopes) must NOT trigger cooldown/auth/fallback
    called, emitted = [], []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a: emitted.append(a))

    prose_cases = [
        ("codex:gpt-6-luna", b'{"type":"item.completed","item":{"type":"agent_message","text":"HTTP 429 Too Many Requests; not logged in"}}\n'),
        ("claude-haiku-5-5", b'{"type":"progress","message":"HTTP 429 Too Many Requests; Please run /login"}\n'),
        ("claude-haiku-5-5", b'{"type":"result","subtype":"success","is_error":false,"result":"HTTP 429 Too Many Requests; Please run /login"}\n'),
        ("agy:gemini-4-neon-low", b'{"event":"step_update","step_update":{"content":"HTTP 429 Too Many Requests; not logged in"}}\n'),
        ("agy:gemini-4-neon-low", b'{"event":"result","result":{"status":"SUCCESS","response":"HTTP 429 Too Many Requests; not logged in"}}\n'),
    ]
    for model_id, payload in prose_cases:
        called.clear()
        emitted.clear()

        def timeout_with_prose(cmd, _payload=payload, **kw):
            called.append(cmd[0])
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 8), output=_payload, stderr=b"")

        monkeypatch.setattr(harness.subprocess, "run", timeout_with_prose)
        monkeypatch.setattr(harness, "_run_agy_toolless", timeout_with_prose)
        assert harness.ask("hi", model=model_id, fallbacks=["claude", "codex"], timeout=8) == ""
        assert len(called) == 1 and emitted == []
        assert harness.is_capped(called[0]) is None
    assert harness.unavailable("agy") is None

    # 2b. TimeoutExpired with explicit error envelopes (claude is_error / agy ERROR) DOES record failure and fall back
    def timeout_claude_err(cmd, **kw):
        if cmd[0] == "claude":
            raise subprocess.TimeoutExpired(
                cmd, 8, output=b'{"type":"result","is_error":true,"result":"HTTP 429 Too Many Requests"}\n', stderr=b"",
            )
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=_codex_events("codex backup"), stderr="")

    monkeypatch.setattr(harness.subprocess, "run", timeout_claude_err)
    monkeypatch.setattr(harness, "_run_agy_toolless", timeout_claude_err)
    assert harness.ask("hi", model="claude-haiku-5-5", fallbacks=["codex"], timeout=8) == "codex backup"
    assert harness.is_capped("claude") == "cooldown"
    harness.clear_limit("claude")

    def timeout_agy_err(cmd, **kw):
        if cmd[0] == "agy":
            raise subprocess.TimeoutExpired(
                cmd, 8, output=b'{"event":"result","result":{"status":"ERROR","response":"You have exhausted your daily quota"}}\n', stderr=b"",
            )
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=_codex_events("codex backup"), stderr="")

    monkeypatch.setattr(harness.subprocess, "run", timeout_agy_err)
    monkeypatch.setattr(harness, "_run_agy_toolless", timeout_agy_err)
    assert harness.ask("hi", model="agy:gemini-4-neon-low", fallbacks=["codex"], timeout=8) == "codex backup"
    assert harness.is_capped("agy") == "cooldown"
    harness.clear_limit("agy")

    # 3. Exhausted deadline on TimeoutExpired must NOT emit a phantom fallback event
    emitted.clear()

    def timeout_at_deadline(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1, output=b"", stderr=b"Authentication required. Please visit the URL to log in:\n")

    monkeypatch.setattr(harness.subprocess, "run", timeout_at_deadline)
    monkeypatch.setattr(harness, "_run_agy_toolless", timeout_at_deadline)
    past = time.monotonic() + 0.05
    # Give remaining > 0 only on the pre-call check, then exhausted on _apply_ask_failure
    calls_mono = iter([past - 1.0, past + 1.0, past + 1.0])
    monkeypatch.setattr(harness.time, "monotonic", lambda: next(calls_mono, past + 1.0))
    assert harness.ask("hi", model="agy", fallbacks=["claude"], timeout=8, deadline=past) == ""
    assert emitted == []


def test_agy_home_respects_custom_home_env(tmp_path, monkeypatch):
    """agy_home(env) honors an overridden HOME when AGY_HOME is unset."""
    monkeypatch.delenv("AGY_HOME", raising=False)
    child_home = tmp_path / "child-home"
    tok_dir = child_home / ".gemini" / "antigravity-cli"
    tok_dir.mkdir(parents=True)
    (tok_dir / "antigravity-oauth-token").write_text(json.dumps({"token": {"access_token": "a", "refresh_token": "r"}}))
    assert harness.agy_home({"HOME": str(child_home)}) == tok_dir
    assert harness._agy_auth_unavailable({"HOME": str(child_home)}) is None
    assert harness._agy_auth_unavailable({"HOME": str(tmp_path / "empty-home")}) == "auth"
