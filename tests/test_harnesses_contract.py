"""Tests for the Unified Harness Registry (`contracts/harnesses.json`, `scripts/contracts.py`)
and the `scripts/harnesses/` behavioral adapter package."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from conftest import ROOT

import contracts
import harness
import harness_limits
import harnesses
from _gl import harnesses_gen
from harnesses import agy, claude, codex, generic, protocol, screen_parse


def _copy_contract_root(tmp_path: Path) -> Path:
    dst = tmp_path / "contracts"
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "contracts" / "harnesses.json", dst / "harnesses.json")
    return tmp_path


def test_contracts_check_passes_on_repo() -> None:
    assert contracts.check(ROOT) == []
    assert contracts.main(["check", "--root", str(ROOT)]) == 0


def test_contracts_generate_idempotent_and_detects_drift(tmp_path: Path) -> None:
    work = _copy_contract_root(tmp_path)
    # Missing files fail check
    missing_errs = contracts.check(work)
    assert len(missing_errs) == 3
    assert all("missing" in e for e in missing_errs)
    assert contracts.main(["check", "--root", str(work)]) == 1

    # First generate writes all 3 files; second is a no-op
    first = contracts.generate(work)
    assert sorted(first) == sorted([contracts.PY_OUT_REL, contracts.SWIFT_OUT_REL, contracts.JS_OUT_REL])
    assert contracts.generate(work) == []
    assert contracts.check(work) == []
    assert contracts.main(["generate", "--root", str(work)]) == 0

    # Mutating one generated file is caught by check
    js_path = work / contracts.JS_OUT_REL
    js_path.write_text(js_path.read_text(encoding="utf-8") + "\n// drift\n", encoding="utf-8")
    drift = contracts.check(work)
    assert len(drift) == 1
    assert contracts.JS_OUT_REL in drift[0]


def test_contracts_load_validation_errors(tmp_path: Path) -> None:
    cpath = tmp_path / "contracts" / "harnesses.json"
    cpath.parent.mkdir(parents=True, exist_ok=True)

    cpath.write_text(json.dumps({"schema_version": 2, "harnesses": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="schema_version"):
        contracts.load_contract(tmp_path)

    cpath.write_text(json.dumps({"schema_version": 1, "harnesses": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty"):
        contracts.load_contract(tmp_path)

    cpath.write_text(
        json.dumps({"schema_version": 1, "harnesses": [{"id": "a"}, {"id": "a"}], "fallback_order": ["a"]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        contracts.load_contract(tmp_path)

    cpath.write_text(
        json.dumps({"schema_version": 1, "harnesses": [{"id": "a"}], "fallback_order": ["b"]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="fallback_order"):
        contracts.load_contract(tmp_path)


@pytest.mark.parametrize("args,template", [
    (["--resume", "{id}"], "claude --other {id}"),
    (["--resume"], "claude --resume"),
    (["--resume={id}"], "claude --resume={id}"),
    (["--resume extra", "{id}"], "claude --resume extra {id}"),
])
def test_rejects_resume_drift(tmp_path, args, template):
    path = _copy_contract_root(tmp_path) / contracts.CONTRACT_REL
    data = contracts.load_contract(tmp_path)
    entry = next(h for h in data["harnesses"] if h["id"] == "claude")
    entry.update(resume_args=args, resume_template=template)
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="resume"):
        contracts.load_contract(tmp_path)


def test_resume_uses_generated_tokens(monkeypatch):
    monkeypatch.setitem(harnesses_gen.RESUME_ARGS, "agy", ("open", "{id}", "--existing"))
    assert harness.resume_cmd("antigravity", "session-1", "/my cli") == ["/my cli", "open", "session-1", "--existing"]


def test_harnesses_gen_parity_with_python_swift_and_js() -> None:
    data = contracts.load_contract(ROOT)
    assert tuple(h["id"] for h in data["harnesses"]) == harnesses_gen.HARNESS_IDS
    assert set(harness.H) == set(harnesses_gen.HARNESS_IDS)
    assert harness_limits.KNOWN_HARNESSES == harnesses_gen.HARNESS_IDS
    assert harness.ALIASES == harnesses_gen.ALIASES
    assert harness.CONTINUE == harnesses_gen.CONTINUE_ARGS
    assert harness.EFFORTS == harnesses_gen.EFFORTS
    assert harness.CLAUDE_MODELS == harnesses_gen.CLAUDE_MODELS
    assert harness.HAIKU == harnesses_gen.DEFAULT_FAST_MODEL
    assert harness._CODEX_TOOL_FEATURES == harnesses_gen.CODEX_TOOL_FEATURES
    assert harness._AGY_TOOLS == harnesses_gen.AGY_TOOLS
    assert len(harnesses_gen.CODEX_TOOL_FEATURES) == 23
    assert len(harnesses_gen.AGY_TOOLS) == 63

    swift_text = (ROOT / contracts.SWIFT_OUT_REL).read_text(encoding="utf-8")
    assert "enum HarnessesGen" in swift_text
    assert "static let codexToolFeatures" in swift_text
    assert "static let agyTools" in swift_text

    js_text = (ROOT / contracts.JS_OUT_REL).read_text(encoding="utf-8")
    for sym in ("HARNESS_IDS", "HARNESS_MARKS", "HARNESS_RESUME_ID", "HARNESS_ALIASES_GEN", "HARNESS_LOGIN_VAR"):
        assert f"const {sym} =" in js_text


def test_adapter_protocol_registry_and_identify_agent() -> None:
    adapters = harnesses.all_adapters()
    assert len(adapters) == len(harnesses_gen.HARNESS_IDS)
    assert {adapter.name for adapter in adapters} == set(harnesses_gen.HARNESS_IDS)
    for adapter in adapters:
        assert isinstance(adapter, protocol.HarnessAdapter)

    # Canonical & alias resolution
    assert harnesses.get_adapter("claude").name == "claude"
    assert harnesses.get_adapter("claude-code").name == "claude"
    assert harnesses.get_adapter("antigravity").name == "agy"
    assert harnesses.get_adapter("gemini-cli").name == "gemini"
    fallback = harnesses.get_adapter("unknown-cli")
    assert fallback.name == "generic"
    assert fallback.extract_prompt_cmd(["hello"], 0, 0, 0, "command", "hello") == ""

    # Title glyph and command identification
    assert harnesses.identify_agent("✳ Working") == "claude"
    assert harnesses.identify_agent("⌬ Codex") == "codex"
    assert harnesses.identify_agent("◈ Agy") == "agy"
    assert harnesses.identify_agent("⠋ Spinning") == "claude"
    assert harnesses.identify_agent("⠋ Spinning", "codex") == "codex"
    for cmd in ("node", "2.1.336"):  # what tmux calls a running Claude
        assert harnesses.identify_agent("⠋ Spinning", cmd) == "claude", cmd
    assert harnesses.identify_agent("", "/usr/local/bin/claude-dev") == "claude"
    assert harnesses.identify_agent("", "antigravity") == "agy"
    assert harnesses.identify_agent("", "gemini-2") == "gemini"
    assert harnesses.identify_agent("", "opencode") == "opencode"
    assert harnesses.identify_agent("", "pi") == "pi"
    assert harnesses.identify_agent("bash", "zsh") is None

    # Gemini CLI 0.74.1 runs under `node` and communicates state via its title glyph or static prefix
    for title in (
        "◇  Ready (repo)",
        "◇  Ready (repo (copy))",
        "◇ Ready (repo)",
        "◇  Ready",
        "◇  Ready (very-long-workspace-name…",
        "✦  Working… (repo)",
        "✦  Working… (repo (copy))",
        "✦  Working... (repo)",
        "✦  Working… (repo)   ",
        "✦  Analyzing tests (repo)",
        "✦  Analyzing tests (repo (copy))",
        "✦  Analyzing tests (repo(1))",
        "✦  Analyzing (foo) tests (repo)",
        "✦  Analyzing (foo) tests (repo (copy))",
        "✋  Action Required (repo)",
        "✋  Action Required",
        "⏲  Working… (repo)",
        "⏲  Thinking deeply (repo)",
        "⏲  Thinking deeply (repo (copy))",
        "Gemini CLI (repo)",
        "Gemini CLI (repo (copy))",
        "Gemini CLI (very-long-workspace…",
    ):
        assert harnesses.identify_agent(title, "node") == "gemini", title
        assert harnesses.identify_agent(title) == "gemini", title
    # Explicit harness command wins over a stale title from another harness
    assert harnesses.identify_agent("◇  Ready (repo)", "codex") == "codex"
    # Exited panes sitting at a bare shell must never match a stale agent title
    for title, cmd in (
        ("✦  Working… (repo)", "zsh"),
        ("✋  Action Required (repo)", "-bash"),
        ("◇  Ready (repo)", "/bin/zsh"),
        ("Gemini CLI (repo)", "fish"),
        ("✳ Working", "zsh"),
        ("⠋ Spinning", "-zsh"),
    ):
        assert harnesses.identify_agent(title, cmd) is None, (title, cmd)
    # Plain node processes and unrelated glyph-prefixed titles must never be misidentified as Gemini
    for title in (
        "",
        "   ",
        "node",
        "vite",
        "npm run dev",
        "host.local",
        "Gemini notes",
        "Gemini CLI ()",
        "Gemini CLI (",
        "◇",
        "◇ Dashboard",
        "◇  Dashboard (repo)",
        "◇  Ready ()",
        "✦ Build",
        "✦  Build",
        "✦ Build (dev)",
        "✦  (repo)",
        "✦  Analyzing tests ()",
        "✦  Analyzing tests (repo))",
        "✦  Analyzing tests(repo)",
        "✦  Analyzing tests ((repo)",
        "✋ Stop",
        "⏲ 05:00",
    ):
        assert harnesses.identify_agent(title, "node") is None, title
        assert harnesses.identify_agent(title) is None, title

    # All prompts aggregated
    prompts = harnesses.all_prompts()
    assert list(dict.fromkeys(h for h, _, _ in prompts)) == ["codex", "agy", "claude", "gemini"]
    assert any(h == "claude" for h, _, _ in prompts)
    assert any(h == "codex" for h, _, _ in prompts)
    assert any(h == "agy" for h, _, _ in prompts)
    assert any(h == "gemini" for h, _, _ in prompts)


def test_prompt_ask_prefers_later_registered_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    import re

    import ade_common

    shared = re.compile(r"^\s*Proceed with shared prompt\?", re.I)
    monkeypatch.setattr(ade_common, "PROMPT_RES", [("codex", "command", shared), ("claude", "permission", shared)])
    ask = ade_common.prompt_ask(["Proceed with shared prompt?", "1. Yes", "2. No"])
    assert ask is not None
    assert ask["agent"] == "claude"
    assert ask["kind"] == "permission"


def test_screen_parse_primitives() -> None:
    assert screen_parse.plain("\x1b[32mhello\x1b[0m") == "hello"
    assert screen_parse.plain("❯ \x1b[2mghost\x1b[0m", ghost=False) == "❯ "
    assert screen_parse.screen_line("❯ \x1b[2mplaceholder\x1b[0m") == "❯ "
    assert screen_parse.screen_line("output \x1b[2mdim\x1b[0m") == "output dim"
    assert screen_parse.cells("abc") == 3
    assert screen_parse.cells("漢a") == 3
    assert screen_parse.pane_width(["ab", "abcd"]) == 4
    assert screen_parse.pane_width([]) == 0
    assert screen_parse.wrapped_rest("12345", "rest", 5) == "rest"
    assert screen_parse.wrapped_rest("1234", "rest", 5) == " rest"
    assert screen_parse.wrapped_rest("12", "rest", 5) == ""
    assert screen_parse.wrapped_rest("12345", "• bullet", 5) == ""

    assert screen_parse.is_empty_prompt("❯ ")
    assert screen_parse.is_empty_prompt("│ > Type your message │")
    assert screen_parse.is_empty_prompt("┃")
    assert not screen_parse.is_empty_prompt("❯ run tests")
    assert screen_parse.is_placeholder("Type your message or\n@path/to/file", wrapped_gemini=True)
    assert not screen_parse.is_placeholder("Type your message or\n@path/to/file")
    assert not screen_parse.is_placeholder("Type your message or\nfix the bug", wrapped_gemini=True)
    assert not screen_parse.is_placeholder("Ask  anything")
    assert not screen_parse.is_placeholder("Ask\nanything")
    assert not screen_parse.is_placeholder('Try "run\ntests"')
    assert screen_parse.empty_prompt_spans(['❯ Try "run', '  tests"']) == []
    assert screen_parse.empty_prompt_spans(["❯ Type your message or", "  @path/to/file"]) == []
    assert screen_parse.empty_prompt_spans([
        "╭────────────────────────╮",
        "│ > Type your message or │",
        "│   @path/to/file        │",
        "╰────────────────────────╯",
    ]) == [(1, 2)]
    assert screen_parse.empty_prompt_spans([
        "> old shell prompt",
        "│ > Type your message or │",
        "│   @path/to/file        │",
    ]) == [(1, 2)]
    assert screen_parse.empty_prompt_spans([
        "╭────────────────────────╮",
        "│ > Type your message or │",
        "│   @path/to/file        │",
        "│   extra draft          │",
        "╰────────────────────────╯",
    ]) == []

    rows = screen_parse.prompt_rows(["", "┃", "| boxed |", "───────", "│ inner │"])
    assert rows == ["›", "boxed", "inner"]
    assert screen_parse.menu_restarts(["1. One", "2. Two", "1. Again"], 0, 2) is True
    assert screen_parse.menu_restarts(["1. One", "2. Two"], 0, 1) is False
    assert screen_parse.code_span("echo hi") == "`echo hi`"
    assert screen_parse.code_span("`tick`") == "`` `tick` ``"
    assert screen_parse.clean_prompt_str(None) == ""
    assert screen_parse.clean_prompt_str(True) == ""
    assert screen_parse.clean_prompt_str("  \x1b[31mhi\x1b[0m  there ") == "hi there"


def test_claude_adapter() -> None:
    adapter = claude.ClaudeAdapter()
    lines = [
        "not json",
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Old reply"}]}}),
        json.dumps({"type": "user", "message": {"content": "next turn"}}),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": [{"question": "Ship it?"}]}},
                        {"type": "text", "text": "Waiting on you"},
                    ]
                },
            }
        ),
    ]
    pend, said = claude.claude_scan(lines)
    assert pend is not None and pend["id"] == "q1"
    assert said == "Waiting on you"

    answered = [*lines, json.dumps({"type": "user", "isMeta": True, "message": {"content": [{"type": "tool_result", "tool_use_id": "q1"}]}})]
    pend2, _ = claude.claude_scan(answered)
    assert pend2 is None

    assert claude.on_screen([], ["anything"]) is False
    assert claude.on_screen([{"question": "Pick one"}], ["←  ☐ Topic  ✔ Submit  →"]) is True
    assert claude.on_screen([{"question": "Which database should we use?"}], ["│ Which database should we use?"]) is True

    rows = ["Bash command", "╌╌╌╌", "pytest -q", "Do you want to proceed?", "1. Yes"]
    assert adapter.extract_prompt_cmd(rows, 0, 3, 4, "permission", rows[3]) == "pytest -q"
    assert adapter.extract_prompt_cmd(rows, 0, 3, 4, "permission", "Do you want to make this edit?") == ""
    assert adapter.extract_prompt_cmd(["1. Old", "Do you want to proceed?"], 0, 1, 1, "permission", "Do you want to proceed?") == ""


def test_codex_screen_and_transcript() -> None:
    rows = ["hello", "", "? for shortcuts"]
    assert codex.codex_footer(rows, False) == 1
    assert codex.codex_footer(["draft line", "", "gpt-5 · Context 80% left"], True) == 1
    assert codex.codex_footer(["only text"], True) == 1

    menu_rows = [
        "Question 1/2 (2 unanswered)",
        "› 1. Option A",
        "  2. Option B",
        "tab to add notes | enter to submit answer | ←/→ to navigate questions | esc to interrupt",
    ]
    assert codex.codex_question_menu(menu_rows, None) is True
    assert codex.codex_question_menu(["plain line"], None) is False
    cap = [
        "Question 1/2 (2 unanswered)",
        "\x1b[7m› 1. Option A\x1b[0m",
        "  2. Option B",
        "tab to add notes | enter to submit answer | ←/→ to navigate questions | esc to interrupt",
    ]
    assert codex.codex_question_menu(menu_rows, capture=cap) is True
    assert codex.codex_question_menu(menu_rows, capture=menu_rows) is False

    hook_rows = ["1. Review", "hooks", "2. Trust all and", "continue", "3. Continue without trusting (hooks won't run)"]
    assert codex.hook_menu(hook_rows, 0) == list(enumerate(codex.HOOK_OPTIONS, 1))

    wrapped = ["• Working (1m 12s", "• esc to interrupt)"]
    assert codex.join_codex_timer(wrapped) == ["• Working (1m 12s • esc to interrupt)"]
    assert codex.join_codex_timer(["plain"]) == ["plain"]

    rollout = [
        "bad json",
        json.dumps({"payload": {"type": "agent_message", "message": "first"}}),
        json.dumps({"payload": {"type": "user_message", "message": "next"}}),
        json.dumps({"payload": {"type": "message", "role": "assistant", "content": [{"text": "second"}]}}),
    ]
    assert codex.codex_scan(rollout) == "second"


def test_agy_and_generic_adapters() -> None:
    adapter = agy.AgyAdapter()
    picker = [
        "Question 1/2: Which color?",
        "> 1. [x] Blue",
        "  2. [ ] Green",
        "  3. Write-in...",
        "  ↑/↓ Nav  enter Submit",
    ]
    q = agy.agy_question(picker)
    assert q is not None
    assert q["index"] == 1 and q["total"] == 2
    assert q["question"] == "Which color?"
    assert q["checked"] == {"1"}
    assert q["write"] == "3"
    assert q["cursor"] == "1"

    assert agy.agy_question([*picker, "> composer"]) is None
    assert agy.agy_task_entries(["● [12:00:00] running", "continued", "────"]) == ["● [12:00:00] running continued"]

    agy_rows = ["Command", "git status", "Run this command?", "1. Allow"]
    assert adapter.extract_prompt_cmd(agy_rows, 0, 2, 3, "command", agy_rows[2]) == "git status"
    assert adapter.extract_prompt_cmd(["1. Old", "Run this command?"], 0, 1, 1, "command", "Run this command?") == ""

    transcript = [
        "invalid",
        json.dumps({"type": "PLANNER_RESPONSE", "content": "old"}),
        json.dumps({"type": "USER_INPUT", "content": "hi"}),
        json.dumps({"type": "PLANNER_RESPONSE", "content": "fresh"}),
    ]
    assert agy.agy_scan(transcript) == "fresh"

    gem = generic.GeminiAdapter()
    assert gem.extract_prompt_cmd([], 0, 0, 0, "command", "Allow execution of: ls -la?") == "ls -la"
    assert gem.extract_prompt_cmd([], 0, 0, 0, "command", "Something else") == ""
    assert generic.GenericAdapter().name == "generic"
