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
    # shims answer `repo list` in Orca's shape, so dash.py task repos (Settings) can list their repos
    worktrees = [
        {"repoId": "/r/widgets", "projectId": "git:gitlab.com/acme/widgets"},
        {"repoId": "/r/widgets", "projectId": "git:gitlab.com/acme/widgets"},
        {"repoId": "/r/local", "projectId": None},
        {"repoId": ""},
    ]
    with mock.patch.object(dash.greenlight, "orca", return_value=ade_common.repo_list(worktrees)):
        assert dash.repos() == [{"id": "/r/widgets", "name": "widgets", "host": "gitlab", "path": "acme/widgets"}], dash.repos()


def test_repo_list_for_dash_has_repos_on_a_self_hosted_server():
    worktrees = [{"repoId": "/r/tools", "projectId": "git:git.example.com/acme/tools"},
                 {"repoId": "/r/other", "projectId": "git:unknown.example.com/acme/other"}]
    with mock.patch.object(dash.greenlight, "orca", return_value=ade_common.repo_list(worktrees)), \
            mock.patch.dict(dash.greenlight.CONFIG, {"forges": {"git.example.com": "github"}}):
        assert dash.repos() == [{"id": "/r/tools", "name": "tools", "host": "github", "path": "acme/tools"}]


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


def _bg_screen(done, chip=" · 2 shells", mode="  -- INSERT -- ⏵⏵ bypass permissions on · PR #12{chip} · ← 1 agent"):
    """Claude's screen after a turn that ended with background shells running (captured 2026-12-03, names scrubbed)."""
    rule = "─" * 100
    return ["⏺ Waiting on the test loop and the coverage rerun.",
            f"✻ Cooked for 14s · done {done} · 2 shells still running",
            rule, "❯ ", rule,
            "  [Opus 5.5 ⚡high] █░░░░░░░░░ 14% | 🖥 dev-host1 | 📁 widgets-fix (widgets-fix) | ✏️ +3 -0 | 🚀 110.0 tok/s",
            mode.format(chip=chip)]


# Claude v2.1.336 after "sleep 600" in the background, tmux resized under it (captured 2026-12-03, host scrubbed): the
# mode line is cut at a word, chip and all, and the turn's "1 shell still running" row wraps.
_NARROW_40 = ["⏺ Waiting.", "✻ Baked for 4s · done 4:29 PM · 1 shell", "  still running", "  tmux focus-events off · add 'set -g…",
              "─" * 40, "❯\xa0", "─" * 40, "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 5% | 🖥…", "  -- INSERT -- ⏵⏵ bypass permissions"]
_NARROW_32 = ["  Ran 1 shell command", "⏺ Waiting.", "✻ Baked for 4s · done 4:29 PM ·", "  1 shell still running",
              "─" * 32, "❯\xa0", "─" * 32, "  [Opus 5.5 ⚡high] ░░░░░░░░░…", "  -- INSERT -- ⏵⏵ bypass"]
_NARROW_AUTO_40 = ["⏺ Waiting for the background shell.", "✻ Cooked for 5s · done 3:03 PM · 1 shell", "  still running",
                   "─" * 40, "❯\xa0", "─" * 40, "  -- INSERT -- ⏵⏵ auto mode on · 1 she"]  # a verifier's capture, auto mode
# Claude v2.1.336 in bypass mode, Shift-Tab into plan mode while "sleep 120" ran (a verifier's capture, 2026-12-04): its
# own notice prints a ⏺ row under the turn's "still running" row, and the cut mode line reads "· 1 shel"
_PLAN_40 = ["⏺ Waiting", "✻ Cooked for 3s · done 7:36 PM · 1 shell", "  still running", "⏺ Session was started with",
            "  bypass permissions, so plan", "  mode won't ask before most", "  edits or commands. Start a new",
            "  session without bypass", "  permissions for prompts in", "  plan mode.", "─" * 40, "❯\xa0", "─" * 40,
            "  -- INSERT -- ⏸ plan mode on · 1 shel", "  ✔ Update installed · /restart to ap…"]
# Claude v2.1.337 in plan mode, then "/plan" typed while "sleep 240" ran (a verifier's capture, 2026-12-05): the turn row
# is redrawn without its "still running" suffix, a ❯ row follows it, and only the cut chip "· 1 shel" is left
_SLASH_PLAN_40 = ["⏺ The background sleep is running", "  (ctrl+c to stop).", "✻ Brewed for 4s · done 10:35 AM",
                  "⏺ Session was started with", "  bypass permissions, so plan", "  mode won't ask before most",
                  "  edits or commands.", "❯ /plan", "  ⎿  Already in plan mode. No plan", "     written yet.",
                  "─" * 40, "❯\xa0", "─" * 40, "  [Sonnet 5.5 ⚡medium] ░░░░░░░░░░ 5%…", "  -- INSERT -- ⏸ plan mode on · 1 shel"]
# the same pane at 40 columns once the shell ended: the shell's notice, then a new turn row without "· 1 shell still running"
_NARROW_ENDED_40 = ["⏺ Background command \"Sleep for 10", "  minutes\" failed with exit code 143", "⏺ The sleep 600 didn't finish.",
                    "✻ Sautéed for 2s · done 4:30 PM", "─" * 40, "❯\xa0", "─" * 40, "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 5% | 🖥…",
                    "  -- INSERT -- ⏵⏵ bypass permissions"]


def test_claude_in_a_narrow_pane_waiting_on_its_background_shells_is_working(gl_home):
    assert ade_common.bg_shells(_NARROW_40, 0) and not ade_common.bg_shells(_NARROW_40, 2 * 3_600_000)  # capped at 2h here too
    # another agent's turn under the same plan-mode notice has its own clock: the turn row is in the key
    other = [_PLAN_40[0], _PLAN_40[1].replace("3s", "9s"), *_PLAN_40[2:]]
    assert ade_common.bg_shells(_PLAN_40, 0) and not ade_common.bg_shells(_PLAN_40, 3 * 3_600_000)
    assert ade_common.bg_shells(other, 3 * 3_600_000)
    # the shell's own notice under the turn's row, with no new turn row (its follow-up interrupted): the shell is done
    notice = [*_NARROW_40[:3], "⏺ Background command \"Sleep for 10 minutes\" completed (exit code 0)", *_NARROW_40[3:]]
    assert not ade_common.bg_shells(notice, 0)
    # after /plan the cut chip alone decides, capped like the rest; the same screen with no chip (the shell ended) is done
    assert ade_common.bg_shells(_SLASH_PLAN_40, 0) and not ade_common.bg_shells(_SLASH_PLAN_40, 2 * 3_600_000)
    for gone in ("  -- INSERT -- ⏸ plan mode on", "  -- INSERT -- ⏸ plan mode on · 1", "  -- INSERT -- ⏸ plan mode on · 1 s"):
        assert not ade_common.bg_shells([*_SLASH_PLAN_40[:-1], gone], 0), gone
    assert not ade_common.bg_shells([*_SLASH_PLAN_40[:-1], "  -- INSERT -- · 1 shel"], 0)  # not cut: no chip says "shel"
    for live in (_NARROW_32, _NARROW_AUTO_40, _PLAN_40, _SLASH_PLAN_40):  # the real clock from here on
        assert ade_common.bg_shells(live), live[-1]
        assert ade_basement.state("✳ Sleep", live, "claude") == "working"
        assert ade_common.agent_state(live, "claude")["state"] == "working"
    assert not ade_common.bg_shells(_NARROW_ENDED_40, 0)
    # the user spoke after that turn: its "still running" row is history, not the live shells
    spoke = [*_NARROW_40[:4], "❯ thanks", "⏺ You're welcome.", *_NARROW_40[4:]]
    assert not ade_common.bg_shells(spoke, 0)
    assert ade_basement.state("✳ Sleep", _NARROW_ENDED_40, "claude") == "done"
    with mock.patch("decide.choice", return_value={"choice": "finished", "confidence": 0.9, "probs": {}, "provider": "local"}):
        assert ade_common.agent_state(_NARROW_ENDED_40, "claude")["state"] == "finished"


def test_claude_waiting_on_its_background_shells_is_working(gl_home):
    h = 3_600_000
    live, stale = _bg_screen("11:52 AM"), _bg_screen("11:52 AM", chip="")
    assert ade_common.bg_shells(live, 0) and not ade_common.bg_shells(stale, 0)
    # singular, an 80-col mode line
    assert ade_common.bg_shells(_bg_screen("11:53 AM", mode="  -- INSERT -- ⏵⏵ bypass permissions on{chip} · ← 1 agent", chip=" · 1 shell"), 0)
    # a mode line cut at the chip: the turn's "2 shells still running" row decides (a whole mode line with no chip, `stale`, doesn't)
    assert ade_common.bg_shells(_bg_screen("11:54 AM", mode="  -- INSERT -- ⏵⏵ bypass permissions on (shift+tab to cycle) · PR #12 · 2 sh…"), 0)
    # a dev server left running: work for BG_SHELLS_MAX_H from the turn's first sighting, then done, and an unchanged
    # screen stays done a day or two later (no time-of-day clock to wrap)
    for t in (h, 2 * h - 1):
        assert ade_common.bg_shells(live, t)
    for t in (2 * h, 3 * h, 24 * h, 26 * h, 48 * h):
        assert not ade_common.bg_shells(live, t), t
    assert ade_common.bg_shells(_bg_screen("1:52 PM"), 48 * h)  # a new turn, its own clock
    # another agent whose turn ended the same minute after the same time: its own output, its own clock
    other = ["⏺ Started the dev server on :3000.", *live[1:]]
    assert ade_common.bg_shells(other, 48 * h) and not ade_common.bg_shells(other, 50 * h)
    # nobody looked for two days: still the first sighting's clock, never re-armed
    quiet = ["⏺ Watching the deploy.", *live[1:]]
    assert ade_common.bg_shells(quiet, h) and not ade_common.bg_shells(quiet, 49 * h)
    # no turn-end row on screen: the output above the box is the turn, capped the same way; a draft in the box isn't
    no_row = [r for r in live if "Cooked" not in r]
    assert ade_common.bg_shells(no_row, 0) and not ade_common.bg_shells(no_row, 2 * h) and not ade_common.bg_shells(no_row, 24 * h)
    drafted = [("❯ how are the runs looking?" if r == "❯ " else r) for r in no_row]
    assert not ade_common.bg_shells(drafted, 2 * h)
    # mid-turn (a spinner over the box) with the chip: plain working, never a shells clock keyed on its ticking seconds
    before = (gl_home / "bg-shells.json").read_text()
    for sec in range(3):
        spin = [live[0], f"✶ Cooking… ({sec + 5}s · esc to interrupt)", *live[2:]]
        assert not ade_common.bg_shells(spin, 0)
    assert (gl_home / "bg-shells.json").read_text() == before
    stored = (gl_home / "bg-shells.json").read_text()
    assert "Cooked" not in stored and "widgets" not in stored  # hashes only, never screen text
    # the chip only counts under the box, and a subagent tray's "waiting on 1 shell" isn't it
    assert not ade_common.bg_shells(["❯ ask about · 2 shells · please", "─" * 40, "  ? for shortcuts"], 0)
    assert not ade_common.bg_shells(["─" * 40, "  ◯ general-purpose  waiting on 1 shell · …"], 0)
    (gl_home / "bg-shells.json").write_text("[1, 2]")  # a corrupt store: start over
    assert ade_common.bg_shells(_bg_screen("2:00 PM"), 0)
    ade_common.bg_shells(_bg_screen("2:01 PM"), 10 ** 15)  # first seen in the future (a broken clock): dropped, so capped
    assert ade_common.bg_shells(_bg_screen("2:01 PM"), 0) and not ade_common.bg_shells(_bg_screen("2:01 PM"), 3 * h)
    # a reply that says how to stop its server isn't a running turn's spinner, nor is a rule drawn with nbsp a row of text
    served = _bg_screen("2:02 PM")
    served[0] = "⏺ The dev server runs on :3000 (ctrl+c to stop, esc to interrupt)."
    assert ade_common.bg_shells(served, 0)
    assert ade_common.bg_shells([r.replace("──", "─\xa0") if r.startswith("─") else r for r in _bg_screen("2:03 PM")], 0)

    # trailing notice below the mode line never fools the cut check (wide ended + truncated notice = False; narrow cut + short notice = True)
    assert not ade_common.bg_shells([*stale, "  ✔ Update installed · /restart to …"], 0)
    assert ade_common.bg_shells([*_NARROW_40, "  ✔ Update installed"], 0)
    # mid-turn spinner above >= 8 indented task rows still beats the footer chip and never pollutes bg-shells.json
    before_tall = (gl_home / "bg-shells.json").read_text()
    tall_spin = [live[0], "✶ Cooking… (9s · esc to interrupt)", *[f"     ☐ step {i}" for i in range(12)], *live[2:]]
    assert not ade_common.bg_shells(tall_spin, 0)
    assert (gl_home / "bg-shells.json").read_text() == before_tall
    # bg_shells is Claude-only: non-Claude harnesses (Codex markdown rule + "1 shell") and non-finished states never trigger it
    codex_rule = ["• Checked scripts.", "─" * 40, "1 shell", "› "]
    assert ade_common.agent_state(codex_rule, "codex")["state"] == "finished"
    assert ade_basement.state("⌬ fix", codex_rule, "codex") == "done"
    now = _bg_screen("3:00 PM")
    rate_lim = ["You've hit your usage limit · resets 5pm (UTC)", *now[2:]]
    assert ade_common.screen_state(rate_lim)["state"] == "rate_limited"
    assert ade_basement.state("widgets", rate_lim, "claude") == "done"
    assert ade_basement.state("✳ Widgets fix", now, "claude") == "working"
    assert ade_basement.state("✳ Widgets fix", _bg_screen("3:00 PM", chip=""), "claude") == "done"
    assert ade_basement.state("widgets", now, "claude") == "working"  # a wrapped pane's own title
    seen = ade_common.agent_state(now, "claude")
    assert (seen["state"], seen["provider"]) == ("working", "local") and seen["prob"] >= 0.7
    with mock.patch("decide.choice", return_value={"choice": "finished", "confidence": 0.9, "probs": {}, "provider": "local"}):
        assert ade_common.agent_state(_bg_screen("3:00 PM", chip=""), "claude")["state"] == "finished"
