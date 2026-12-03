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
    idle_80col = [
        "✻ Cooked for 26s · done 3:22 PM",
        "  new task? /clear to save 145.9k to… · ✔ Update installed · /restart to apply",
        rule,
        "❯ ",
        rule,
        "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 🖥 cb-mbp-m2 | 📁 center-basement-sync (c…",
        "  -- INSERT -- ⏵⏵ bypass permissions on (shift+tab to cycle) · PR #317 · ← 1 …",
    ]
    assert ade_basement.state("✳ Center basement sync brief", idle_80col, "claude", _ask_checked=True) == "done"

    # 80-col status line cut before "(" (matched SPIN before the fix)
    cut_status = [
        *idle_80col[:5],
        "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 cb-mbp-m2 | 📁 greenlight-…",
        idle_80col[6],
    ]
    assert ade_basement.state("✳ Center basement sync brief", cut_status, "claude", _ask_checked=True) == "done"

    # Real spinner above the input box still reads working
    working_80col = [
        "✢ Bootstrapping… (3m 30s · ↓ 18.3k tokens)",
        *idle_80col[2:],
    ]
    assert ade_basement.state("✳ Center basement sync brief", working_80col, "claude", _ask_checked=True) == "working"

    # Mode line cut before its "(" as the last row reads done
    cut_mode = [
        *idle_80col[:5],
        "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 cb-mbp-m2 | 📁 greenlight-…",
        "  -- INSERT -- ⏵⏵ bypass permi…",
    ]
    assert ade_basement.state("✳ Center basement sync brief", cut_mode, "claude", _ask_checked=True) == "done"

    # Wide, uncut status line still reads done
    wide_idle = [
        *idle_80col[:5],
        "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 🖥 cb-mbp-m2 | 📁 center-basement-sync (center-basement-sync) | ✏️ +0 -0",
        "  -- INSERT -- ⏵⏵ bypass permissions on (shift+tab to cycle) · PR #317",
    ]
    assert ade_basement.state("✳ Center basement sync brief", wide_idle, "claude", _ask_checked=True) == "done"

    # Subagent tray row above the box keeps working behaviour unchanged
    subagent_tray = [
        idle_80col[0],
        "◯ general-purpose  waiting on 1 shell · …",
        *idle_80col[2:],
    ]
    assert ade_basement.state("✳ Center basement sync brief", subagent_tray, "claude", _ask_checked=True) == "working"

    # Non-empty ❯ box (prompt suggestion or draft) with cut-short or custom footer reads done
    for footer_row in (
        "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 9% | 🖥 cb-mbp-m2 | 📁 greenlight-…",
        "  -- INSERT -- ⏵⏵ bypass permi…",
        "  ★ custom-status · greenlight-…",
    ):
        suggested = [idle_80col[0], rule, "❯ run greenlight", rule, footer_row]
        assert ade_basement.state("✳ Center basement sync brief", suggested, "claude", _ask_checked=True) == "done"

    # Spinner above a framed non-empty ❯ box (queued message) still reads working
    queued_working = ["✢ Bootstrapping… (3m 30s · ↓ 18.3k tokens)", rule, "❯ next run lint", rule, cut_status[5]]
    assert ade_basement.state("✳ Center basement sync brief", queued_working, "claude", _ask_checked=True) == "working"

    # Menu screen with cut-short footer (no empty ❯ composer) stays waiting, not working
    menu_with_footer = ["Pick one", "❯ 1. Yes", "  2. No", rule, cut_status[5], "  -- INSERT -- ⏵⏵ bypass permi…"]
    assert ade_basement.state("✳ Center basement sync brief", menu_with_footer, "claude", _ask_checked=True) == "waiting"

    # Old sent prompt in scrollback followed by a rule and timerless spinner (no bottom box) stays working
    no_box_working = ["❯ fix the bug", "⏺ Output:", rule, "✶ Skedaddling…"]
    assert ade_basement.state("✳ Center basement sync brief", no_box_working, "claude", _ask_checked=True) == "working"
