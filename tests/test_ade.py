"""Tests for the non-Orca ADE backends' parsing (remote -> project, orca flags, drafts, T3/basement state)."""
from unittest import mock

import ade_basement
import ade_common
import ade_t3
import dash


def test_project_id_and_flags():
    assert ade_common.project_id("git" + "@gitlab.com:acme/widgets.git") == "git:gitlab.com/acme/widgets"
    assert ade_common.project_id("https://gitlab.com/acme/ops/relay") == "git:gitlab.com/acme/ops/relay"
    assert ade_common.flags(["--terminal", "t1", "--text", "hi", "--enter", "--wait-submit", "10"]) == {
        "terminal": "t1",
        "text": "hi",
        "enter": True,
        "wait-submit": "10",
    }


def test_draft_and_ansi_plain():
    assert ade_common.draft(["───", "❯ ", "───"]) == ""
    assert ade_common.draft(["───", "❯ half typed", "───"]) == "half typed"  # never typed over
    assert ade_common.draft(["Which one?", "❯ 1. Keep it", "  2. Port it"]) == ""  # a menu, not a draft

    # herdr reads ANSI: Claude's dim prompt suggestion isn't a draft, typed text is
    ghost = "\x1b[1m❯\x1b[0m\xa0\x1b[0m\x1b[2mlist both words\x1b[0m\r"
    assert ade_common.plain(ghost) == "❯\xa0list both words"
    assert ade_common.draft([ade_common.plain(ghost, ghost=False)]) == ""
    assert ade_common.draft([ade_common.plain("\x1b[1m❯\x1b[0m half \x1b[32mtyped\x1b[0m", ghost=False)]) == "half typed"


def test_goals_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr(ade_common, "GOALS", tmp_path / "goals.json")
    ade_common.set_goal("/w/a", "Merge !1")
    ade_common.set_goal("/w/b", "Review !2")
    ade_common.set_goal("/w/a", "")  # clearing removes it
    assert ade_common.goals() == {"/w/b": "Review !2"}


def test_t3_state_and_timestamp():
    assert ade_t3.state({"status": "running"}) == "working"
    assert ade_t3.state({"status": "running", "pendingRequestCount": 1}) == "waiting"
    assert ade_t3.state({"status": "completed"}) == "done"
    assert ade_t3.ms("2026-10-27T20:55:40.176Z") == 1793134540176


def test_shim_repo_list_for_dash():
    # shims answer `repo list` in Orca's shape, so dash.py's New task can list their repos
    worktrees = [
        {"repoId": "/r/widgets", "projectId": "git:gitlab.com/acme/widgets"},
        {"repoId": "/r/widgets", "projectId": "git:gitlab.com/acme/widgets"},
        {"repoId": "/r/local", "projectId": None},
        {"repoId": ""},
    ]
    with mock.patch.object(dash.greenlight, "orca", return_value=ade_common.repo_list(worktrees)):
        assert dash.repos() == [{"id": "/r/widgets", "name": "widgets", "host": "gitlab", "path": "acme/widgets"}], dash.repos()


def test_basement_state():
    assert ade_basement.state("⠙ Running tests") == "working"
    assert ade_basement.state("bash") is None
    assert ade_basement.state("✳ Claude", ["Pick one", "❯ 1. Yes", "  2. No"]) == "waiting"
    assert ade_basement.state("✳ Claude", ["❯ "]) == "done"
    # Codex and agy panes are detected by tmux prefix glyph or pane_current_command
    assert ade_basement.agent_type("⌬ review") == "codex" and ade_basement.agent_type("◈ fix") == "agy"
    assert ade_basement.agent_type("zsh", "codex") == "codex" and ade_basement.agent_type("zsh", "agy") == "agy"
    assert ade_basement.agent_type("zsh", "zsh") is None
    assert ade_basement.state("⌬ Codex", ["Working (12s · esc to interrupt)"]) == "working"
    assert ade_basement.state("⌬ Codex", ["› 1. Apply", "  2. Cancel"]) == "waiting"
    assert ade_basement.state("⌬ Codex", ["› "]) == "done"
    assert ade_basement.state("◈ Antigravity", ["Thinking (esc to cancel, 3s)"]) == "working"
    assert ade_basement.state("◈ Antigravity", ["▸ 1. Yes", "  2. No"]) == "waiting"
    assert ade_basement.state("◈ Antigravity", ["> "]) == "done"
    assert ade_common.DEAD_RE.search("Run agy login to continue")
    assert ade_common.BUSY_RE.search("Working (esc to cancel, 2s)")
    assert not ade_common.BUSY_RE.search("Esc to cancel")


def test_basement_claude_80col_footer_not_spinner():
    rule = "─" * 80
    title = "✳ Center basement sync brief"
    idle_80col = [
        "✻ Cooked for 26s · done 3:22 PM",
        "  new task? /clear to save 145.9k to… · ✔ Update installed · /restart to apply",
        rule,
        "❯ ",
        rule,
        "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 🖥 dev-host1 | 📁 center-basement-sync (c…",
        "  -- INSERT -- ⏵⏵ bypass permissions on (shift+tab to cycle) · PR #317 · ← 1 …",
    ]
    assert ade_basement.state(title, idle_80col, "claude") == "done"

    # 80-col status line cut before "(" (matched SPIN before the fix)
    cut_status = [
        *idle_80col[:5],
        "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 dev-host1 | 📁 greenlight-…",
        idle_80col[6],
    ]
    assert ade_basement.state(title, cut_status, "claude") == "done"

    # Real timed and timerless spinners above the input box still read working
    for spin_row in (
        "✢ Bootstrapping… (3m 30s · ↓ 18.3k tokens)",
        "✶ Skedaddling…",
    ):
        assert ade_basement.state(title, [spin_row, *idle_80col[2:]], "claude") == "working"

    # Mode line cut before its "(" as the last row reads done
    cut_mode = [
        *idle_80col[:5],
        "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 dev-host1 | 📁 greenlight-…",
        "  -- INSERT -- ⏵⏵ bypass permi…",
    ]
    assert ade_basement.state(title, cut_mode, "claude") == "done"

    # Wide, uncut status line still reads done
    wide_idle = [
        *idle_80col[:5],
        "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 🖥 dev-host1 | 📁 center-basement-sync (center-basement-sync) | ✏️ +0 -0",
        "  -- INSERT -- ⏵⏵ bypass permissions on (shift+tab to cycle) · PR #317",
    ]
    assert ade_basement.state(title, wide_idle, "claude") == "done"

    # Subagent tray row above or below the box keeps working behaviour
    subagent_above = [idle_80col[0], "◯ general-purpose  waiting on 1 shell · …", *idle_80col[2:]]
    assert ade_basement.state(title, subagent_above, "claude") == "working"
    subagent_below = [idle_80col[0], rule, "❯ ", rule, "  ◯ general-purpose  waiting on 1 shell · …", cut_status[5]]
    assert ade_basement.state(title, subagent_below, "claude") == "working"

    # Non-empty ❯ box (prompt suggestion, placeholder, or draft) with cut-short or custom footer reads done
    for prompt_row in ("❯ run greenlight", '❯ Try "fix the tests"', "❯ Type your message"):
        for footer_row in (
            "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 dev-host1 | 📁 greenlight-…",
            "  -- INSERT -- ⏵⏵ bypass permi…",
            "  ★ custom-status · greenlight-…",
            "  [Opus] 📁 greenlight-… (5s-retry)",
        ):
            suggested = [idle_80col[0], rule, prompt_row, rule, footer_row]
            assert ade_basement.state(title, suggested, "claude") == "done"

    # Spinner above a framed non-empty ❯ box (queued message) still reads working
    queued_working = ["✢ Bootstrapping… (3m 30s · ↓ 18.3k tokens)", rule, "❯ next run lint", rule, cut_status[5]]
    assert ade_basement.state(title, queued_working, "claude") == "working"


def test_basement_claude_scrollback_prompt_does_not_hide_spinner():
    rule = "─" * 80
    title = "✳ Claude"
    cut_status = "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 dev-host1 | 📁 greenlight-…"
    working_cases = [
        # Scrollback empty ❯ above live timerless spinner or subagent tray + lower framed ❯ box
        ["❯ ", "✶ Skedaddling…", rule, "❯ queued", rule, cut_status],
        ["❯ ", "◯ general-purpose  waiting on 1 shell · …", rule, "❯ next run lint", rule, cut_status],
        ["  ❯", "✶ Thinking…", rule, "❯ next task", rule, "  [Opus 5.5] ░░░ 10%"],
        ["  ❯", "◯ general-purpose  waiting on 1 shell · …", rule, "❯ next task", rule, "  [Opus 5.5] ░░░ 10%"],
        # Scrollback ❯ (empty or framed) + agent output + markdown rule + timerless spinner / subagent tray
        ["❯ fix the bug", "⏺ Output:", rule, "✶ Skedaddling…"],
        ["❯ ", "⏺ Output:", rule, "✶ Skedaddling…"],
        ["❯ ", "⏺ Working on it", "✶ Skedaddling…"],
        [rule, "❯ fix the bug", "⏺ Output:", rule, "✶ Skedaddling…"],
        [rule, "❯ fix the bug", "⏺ Output:", rule, "◯ general-purpose  waiting on 1 shell · …"],
        # BUSY_RE / esc to interrupt below an older ❯ prompt
        ["❯ ", "✶ Skedaddling… (3s · esc to interrupt)"],
        ["❯ ", "  esc to interrupt", "✶ Skedaddling…"],
        # Real Claude spinner frames (`·`, `*`, skipped space, multi-word) below a rule
        [rule, "❯ fix the bug", rule, "· Skedaddling…"],
        [rule, "❯ fix the bug", rule, "✶Skedaddling…"],
        [rule, "❯ fix the bug", rule, "✶ Running tests…"],
        ["Pick one", "❯ 1. Yes", "  2. No", "User selected Yes.", rule, "· Skedaddling…"],
    ]
    for tail in working_cases:
        assert ade_basement.state(title, tail, "claude") == "working", tail


def test_basement_claude_menu_footers_stay_waiting():
    rule = "─" * 80
    title = "✳ Claude"
    cut_status = "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 dev-host1 | 📁 greenlight-…"
    for footer_rows in (
        [cut_status, "  -- INSERT -- ⏵⏵ bypass permi…"],
        ["  ★ custom-status · greenlight-…"],
        ["  -- NORMAL -- ⏵⏵ accept edits…"],
        ["  -- VISUAL -- ⏵⏵ bypass permi…"],
        ["  -- VISUAL LINE -- ⏵⏵ bypass permi…"],
        ["  -- VISUAL BLOCK -- ⏵⏵ bypass permi…"],
        ["  -- REPLACE -- ⏵⏵ bypass permi…"],
        ["  ⏵⏵ accept edits on…"],
        ["  ⏸ plan mode on…"],
        ["  ⏸ plan mo…"],
        ["  ⏸ plan m…"],
        ["  ⏸\ufe0f plan mode on…"],
        ["  ? for shor…"],
        ["  ? for shortc…"],
        ["  [Opus 5.5 ⚡h…"],
        ["  [Opus 5.5 ⚡high] █░░░░░░░░░ 14%", "  | 📁 greenlight-…"],
        ["  ✔ Update installed · /restart to …"],
    ):
        tail = ["Pick one", "❯ 1. Yes", "  2. No", rule, *footer_rows]
        assert ade_basement.state(title, tail, "claude") == "waiting", footer_rows

    # Known Claude footer lines without a rule also keep menu waiting
    for footer_row in (
        "  -- NORMAL -- ⏵⏵ accept edits…",
        "  -- VISUAL LINE -- ⏵⏵ bypass permi…",
        "  -- REPLACE -- ⏵⏵ bypass permi…",
        "  ⏵⏵ accept edits on…",
        "  ⏸ plan m…",
        "  ⏸\ufe0f plan mode on…",
        "  ? for shortc…",
        "  [Opus 5.5 ⚡h…",
        "  | 📁 greenlight-…",
    ):
        assert ade_basement.state(title, ["Pick one", "❯ 1. Yes", "  2. No", footer_row], "claude") == "waiting", footer_row

    # Default _ask_checked=False catches a known permission prompt even with a truncated footer
    perm = ["Do you want to proceed?", "❯ 1. Yes", "  2. No", rule, "  ★ custom-status · greenlight-…"]
    assert ade_basement.state(title, perm, "claude") == "waiting"

    # Answered menu in scrollback followed by output, rule, and live spinner reads working
    answered_working = ["Pick one", "❯ 1. Yes", "  2. No", "User selected Yes.", "⏺ Running tests", rule, "✶ Skedaddling…"]
    assert ade_basement.state(title, answered_working, "claude") == "working"


def test_basement_claude_layout_and_ansi_edge_cases():
    rule = "─" * 80
    title = "✳ Claude"

    # Narrow 40-col wrapped footer (> 7 footer rows)
    narrow_idle = [
        "✻ Cooked",
        "─" * 40,
        "❯ ",
        "─" * 40,
        "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14%",
        "  | 🖥 dev-host1",
        "  | 📁 greenlight-…",
        "  -- INSERT -- ⏵⏵ bypass permissions",
        "  on (shift+tab to cycle)",
        "  · PR #317 · ← 1 …",
        "  ? for shortcuts",
    ]
    assert ade_basement.state(title, narrow_idle, "claude") == "done"

    # Tall 12-line draft pushing top rule past [-15:] (both full tail and caller-truncated 15-line tail)
    tall_draft = [
        rule,
        "❯ line 1",
        *[f"  line {k}" for k in range(2, 13)],
        rule,
        "  ★ custom-status · greenlight-…",
        "  -- INSERT -- ⏵⏵ bypass permi…",
    ]
    assert ade_basement.state(title, tall_draft, "claude") == "done"
    assert ade_basement.state(title, tall_draft[-15:], "claude") == "done"
    assert ade_basement.state(title, ["✶ Skedaddling…", *tall_draft], "claude") == "working"

    # Rounded box corners ╭───╮ / ╰───╯ and NBSP inside rules
    rounded = ["✻ Cooked", "╭" + "─" * 78 + "╮", "❯ run greenlight", "╰" + "─" * 78 + "╯", "  ★ custom-status · greenlight-…"]
    assert ade_basement.state(title, rounded, "claude") == "done"
    nbsp_rule = "─\xa0" * 20
    assert ade_basement.state(title, ["✻ Cooked", nbsp_rule, "❯ run greenlight", nbsp_rule, "  ★ custom-status · greenlight-…"], "claude") == "done"

    # Draft quoting an indented ❯ below a spinner-like line
    quoted_draft = ["✻ Cooked", rule, "❯ why does this line match?", "  ✶ Skedaddling…", "  ❯ ", rule, "  [Opus 5.5] ░░░ 9%"]
    assert ade_basement.state(title, quoted_draft, "claude") == "done"

    # Raw capture with trailing blank lines does not overflow footer cap
    with_blanks = ["✻ Cooked", rule, "❯ ", rule, "  ★ custom-status · greenlight-…", "", "", "", "", "", "", ""]
    assert ade_basement.state(title, with_blanks, "claude") == "done"

    # ANSI escapes, dim ghost suggestions, and dimmed ❯ prompt glyphs
    for prompt_row in (
        "\x1b[1m❯\x1b[0m\xa0\x1b[0m\x1b[2mlist both words\x1b[0m\r",
        "\x1b[2m❯\x1b[0m ",
        "\x1b[2m❯\x1b[0m\xa0\x1b[2mlist both words\x1b[0m",
        "\x1b[2m❯\x1b[0m typed text",
    ):
        ansi_idle = ["✻ Cooked", rule, prompt_row, rule, "  ★ custom-status · greenlight-…"]
        assert ade_basement.state(title, ansi_idle, "claude") == "done", repr(prompt_row)

    # Indented ✔ / ● status rows in footer do not trip col-0 output rejection
    assert ade_basement.state(
        title,
        ["✻ Cooked for 26s", rule, "❯ ", rule, "  [Opus 5.5] ░░░ 9%", "  ✔ Update installed · /restart to …"],
        "claude",
    ) == "done"
    assert ade_basement.state(
        title,
        ["✻ Cooked for 26s", rule, "❯ ", rule, "  ● 1 MCP server · …"],
        "claude",
    ) == "done"
