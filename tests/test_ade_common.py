"""Agents stopped on an interactive prompt (ade_common.PROMPTS): read as waiting on the user everywhere, never done.

The screens are captured from real tmux panes (codex, agy) and Claude's permission dialog, with paths and names generic."""
import atexit
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

if not os.environ.get("GREENLIGHT_HOME"):
    _tmp_home = tempfile.mkdtemp(prefix="gl-prompt-tests-")
    os.environ["GREENLIGHT_HOME"] = _tmp_home
    atexit.register(shutil.rmtree, _tmp_home, True)
os.environ.setdefault("GREENLIGHT_ME", "octo")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import ade_common  # noqa: E402
import agent_sessions  # noqa: E402
import cleanup  # noqa: E402
import dash  # noqa: E402
import greenlight  # noqa: E402
import lifestage  # noqa: E402

CODEX_RUN = """\
› Goal: add a "Start over" button to the regular chat …
    + 9 lines (^t to expand)
• The UI change is in place. I'm rerunning the affected checks with the required access.
• Running make lint
  Would you like to run the following command?
  Environment: local
  Reason: May I run the required lint gate with access to uv's cache outside this
  workspace?
  $ make lint
› 1. Yes, proceed (y)
  2. Yes, and don't ask again for commands that start with `make lint` (p)
  3. No, and tell Codex what to do differently (esc)
  Press enter to confirm or esc to cancel
""".splitlines()

CODEX_UPDATE = """\
  ✨ Update available! 0.98.0 -> 0.99.1
  Release notes: see the changelog
› 1. Update now (runs `npm install -g @openai/codex`)
  2. Skip
  3. Skip until next version
  Press enter to continue
""".splitlines()

CODEX_HOOKS = """\
  Hooks need review
  3 hooks are new or changed.
  Hooks can run outside the sandbox after you trust them.
› 1. Review hooks
  2. Trust all and continue
  3. Continue without trusting (hooks won't run)
  enter confirm · esc skip
""".splitlines()

AGY_RUN = """\
● Ran 3 commands (git fetch: failed · git rev-parse · git status) (ctrl+o to expand)
Command
──────────────────────────────────────────────────────────────────────
Requesting permission for:
   git status --short --branch && git rev-parse HEAD
Run this command?
> 1. Yes, run command
  2. Yes, and always allow in this conversation for commands that start with 'git status'
  3. Yes, and always allow for commands that start with 'git status' (Persist to settings.json)
  4. No, cancel
  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command
[Gemini 4 ⚡high] ░░░░░░░░░░ 2% | 📁 widgets | ✏️  +0 -0 | 🚀 0.0 tok/s
""".splitlines()

AGY_TRUST = """\
Do you trust the contents of this project?
Antigravity can read, edit and run files in this folder.
> 1. Yes, I trust this project
  2. No, exit
  ↑/↓ Navigate · enter Select
""".splitlines()

CLAUDE_BASH = """\
╭──────────────────────────────────────────────────────────────╮
│ Bash command                                                 │
│                                                              │
│   make test-py                                               │
│   Run the Python tests                                       │
│                                                              │
│ Do you want to proceed?                                      │
│ ❯ 1. Yes                                                     │
│   2. Yes, and don't ask again for make test-py commands      │
│   3. No, and tell Claude what to do differently (esc)        │
╰──────────────────────────────────────────────────────────────╯
""".splitlines()

CLAUDE_SCRIPT = """\
──────────────────────────────────────────────────────────────────────
 Bash command
 Run shell command
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 │ cd ~/work/widgets.fix;
 │ S=$TMPDIR/try; rm -rf $S; mkdir -p $S/gl $S/repo
""" + " │ echo step\n" * 12 + """\
╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 This shell -c script runs rm and could not be checked
 ⚠ Claude Code will automatically block this request in 1:09, to avoid holding up an unattended session
 Do you want to proceed?
 ❯ 1. Yes
   2. No
 Esc to cancel · Tab to amend
"""
CLAUDE_SCRIPT = CLAUDE_SCRIPT.splitlines()

# after the user answered: the agent ran on and came back to its composer
CODEX_ANSWERED = CODEX_RUN + """\
• Ran make lint
  └ ok
• Lint passes.
› Ask Codex to do anything
  ? for shortcuts
""".splitlines()


def test_known_prompts_are_read_with_what_they_ask():
    cases = [
        (CODEX_RUN, "codex", "command", "Would you like to run the following command?", "make lint"),
        (CODEX_UPDATE, "codex", "update", "✨ Update available! 0.98.0 -> 0.99.1", ""),
        (AGY_RUN, "agy", "command", "Run this command?", "git status --short --branch && git rev-parse HEAD"),
        (AGY_TRUST, "agy", "trust", "Do you trust the contents of this project?", ""),
        (CLAUDE_BASH, "claude", "permission", "Do you want to proceed?", "make test-py"),
        (CLAUDE_SCRIPT, "claude", "permission", "Do you want to proceed?", "cd ~/work/widgets.fix;"),
    ]
    for lines, agent, kind, text, cmd in cases:
        got = ade_common.prompt_ask(lines)
        assert got == {"agent": agent, "kind": kind, "text": text, "cmd": cmd}, (text, got)
        seen = ade_common.screen_state(lines)
        assert seen["state"] == "waiting_for_user" and seen["prob"] >= greenlight.SURE and seen["ask"] == got, seen


def test_codex_hooks_prompt_names_risk_and_offers_only_manual_choices():
    ask = ade_common.prompt_ask(CODEX_HOOKS)
    assert ask == {"agent": "codex", "kind": "hooks", "text": "Hooks need review", "cmd": "", "count": 3,
                   "options": ["Review hooks", "Trust all and continue", "Continue without trusting (hooks won't run)"]}
    seen = ade_common.screen_state(CODEX_HOOKS)
    assert seen["state"] == "waiting_for_user" and seen["ask"] == ask
    ag = {"state": "waiting", "stateStartedAt": 1000, "asking": ask}
    message = greenlight.prompt_text(ag)
    assert message == ("Codex wants you to trust 3 new or changed hooks before it starts. Options: "
                       "1. Review hooks | 2. Trust all and continue | 3. Continue without trusting (hooks won't run)")
    assert message in greenlight.waiting_action(ag)
    row = {"agent": ag, "next": {"step": "reviewed", "owner": "me", "action": "x"}}
    assert message in dash.state_of(row)[1]
    assert message[:300] in lifestage.now(lifestage.place({**row, "goal": "g", "mr": None}),
                                          "waiting", asking=ask)["do"]
    with mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, ag, "%7", {"tail": CODEX_HOOKS})):
        sheet = dash.ask_user("ws")
    assert sheet["kind"] == "menu" and sheet["question"] == message
    assert [(o["key"], o["label"]) for o in sheet["options"]] == [
        (dash._hooks_key(ask, i, "%7", 1000, CODEX_HOOKS), label) for i, label in enumerate(ask["options"], 1)]
    assert "suggest" not in sheet and "choice" not in sheet
    older_list = ["• Ran earlier command", "  1. Earlier result", "  2. Another result", ""] + CODEX_HOOKS
    with mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, ag, "%7", {"tail": older_list})):
        sheet = dash.ask_user("ws")
    assert [(o["key"], o["label"]) for o in sheet["options"]] == [
        (dash._hooks_key(ask, i, "%7", 1000, older_list), label) for i, label in enumerate(ask["options"], 1)]


def test_codex_quota_notice_is_not_an_exhausted_limit():
    import harness_limits
    timer = "◦ Working (16m 53s • esc to interrupt) · 1 background terminal running"
    notice = "⚠ weekly limit: 25% left · resets at 11:00 PM on 18 Dec · /status"
    footer = ["› ", "GPT-6 medium · Context 41% used", "← for agents · ? for shortcuts"]
    for msg in (notice, notice.replace("weekly", "5-hour").replace("25%", "1%"), notice.replace("25%", "only 4%")):
        assert not harness_limits.is_limit_error(msg)
        assert ade_common.screen_state([timer, msg, *footer])["state"] == "working"
        assert ade_common.screen_state(["• Done.", msg, *footer])["state"] == "finished"
        assert ade_common.screen_state([msg, *CODEX_RUN])["state"] == "waiting_for_user"
    for error in (notice.replace("25%", "0%"), "Weekly limit reached", "You've hit your usage limit", "■ You’ve hit your usage limit"):
        assert harness_limits.is_limit_error(error)
        assert ade_common.screen_state([timer, notice, error, *footer])["state"] == "rate_limited"


def test_codex_rows_cut_to_a_narrow_pane_keep_it_working():
    # Codex 0.177.1 resized from 148 to 32 columns: it cuts rows, it doesn't wrap them
    for timer, notice in (
        ("◦ Waiting for background terminal (1m 09s • esc to interrupt) · 1 background te…", "⚠ 5h limit: 25% left"),
        ("◦ Waiting for background terminal (1h 02m 23s • esc to interrupt) · 1 background te…", "⚠ 5h limit: 25% left"),
        ("• Waiting for background terminal (1m 14s • esc to interrup…", "⚠ weekly limit: 25% left"),
        ("◦ Waiting for background terminal (1m 1…", "⚠ weekly 25% left"),
        ("◦ Waiting for background termin…", "⚠ weekly 25% left"),
    ):
        pane = [timer, "  └ sleep 100 && UV_PYTHON=3.12…", "", "              " + notice, "─" * 32, "› Ask Codex to do anything", "─" * 32,
                "  gpt-5.1-codex default · /srv/w", "  ← for agents         ⚠ 2 · f2"]
        assert ade_common.screen_state(pane)["state"] == "working"
        assert ade_common.screen_state(["• Working (1m 19s • esc to inter…", *pane[2:]])["state"] == "working"
        assert ade_common.screen_state([*pane[:2], "• Tests passed.", *pane[2:]])["state"] == "finished"
        assert ade_common.screen_state([timer, *pane[2:]])["state"] == ("working" if "interrupt)" in timer else "finished")  # no command under it
        assert ade_common.screen_state([*pane[:4], *CODEX_RUN])["state"] == "waiting_for_user"
        assert ade_common.screen_state([*pane[:2], "⚠ weekly limit: 0% left", "Weekly limit reached", *pane[4:]])["state"] == "rate_limited"
        for spent in ("⚠ weekly 0% left", "⚠ 5h limit: 0% left", "⚠ 5h limit: 0% left · resets at 11:00 PM",
                      "⚠ 5h limit: only 0% left"):  # cut, none left
            assert ade_common.screen_state([*pane[:2], "", "              " + spent, *pane[4:]])["state"] == "rate_limited", spent
        heads_up = "⚠ Heads up, you have less than 5% of your weekly limit left. Run /status for a breakdown."
        if "interrupt)" in timer:  # real panes print both notices under a running wait
            assert ade_common.screen_state([*pane[:2], heads_up, "    ⚠ weekly limit: only 4% left · resets at 11:00 PM on 18 Dec · /status", *pane[4:]])["state"] == "working"


def test_codex_hooks_menu_survives_wrapped_choice():
    narrow = CODEX_HOOKS[:5] + ["  3. Continue without trusting", "     (hooks won't run)", *CODEX_HOOKS[6:]]
    ask = ade_common.prompt_ask(narrow)
    assert ask is not None and ask["kind"] == "hooks" and ask["count"] == 3
    assert ask["options"] == ["Review hooks", "Trust all and continue", "Continue without trusting (hooks won't run)"]
    assert ade_common.screen_state(narrow)["state"] == "waiting_for_user"
    assert ade_common.prompt_ask(narrow + ["› Ask Codex to do anything"]) is None
    wrapped_count = CODEX_HOOKS[:1] + ["  3 hooks are new or", "  changed.", *CODEX_HOOKS[2:]]
    assert ade_common.prompt_ask(wrapped_count)["count"] == 3
    assert "3 new or changed hooks" in greenlight.prompt_text({"asking": ade_common.prompt_ask(wrapped_count)})
    midword = CODEX_HOOKS[:5] + ["  3. Continue without trust", "     ing (hooks won't run)", *CODEX_HOOKS[6:]]
    assert ade_common.prompt_ask(midword)["options"] == list(ade_common.HOOK_OPTIONS)


def test_cached_codex_hooks_menu_cannot_answer_a_returned_composer():
    ag = {"state": "waiting", "asking": ade_common.prompt_ask(CODEX_HOOKS)}
    tail = CODEX_HOOKS + ["› Ask Codex to do anything"]
    assert ade_common.prompt_ask(tail) is None
    assert dash._live_ask(ag, tail) is None
    assert dash.menu(tail) == []
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, ag, "%7", {"draft": "", "tail": tail})),
          mock.patch.object(dash.greenlight, "orca") as send):
        sheet = dash.ask_user("ws")
        assert sheet["kind"] != "menu" and sheet["options"] == []
        assert "Trust all" not in sheet["question"]
        assert "error" in dash.answer("ws", "2", pick=True)
        send.assert_not_called()


def test_hooks_choice_only_selects_the_matching_live_menu():
    ask = ade_common.prompt_ask(CODEX_HOOKS)
    older = ["1. Older choice", "2. Older choice", "› earlier user request", *CODEX_HOOKS]
    assert dash.menu(older) == [("1", "Review hooks"), ("2", "Trust all and continue"),
                                ("3", "Continue without trusting (hooks won't run)")]
    current = {"state": "waiting", "stateStartedAt": 1000, "asking": ask}
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, current, "%7", {"draft": "", "tail": older})),
          mock.patch.object(dash.greenlight, "orca") as send,
          mock.patch.object(dash, "_note_answer")):
        key = dash.ask_user("ws")["options"][1]["key"]
        assert dash.answer("ws", "2", pick=True).get("error")
        assert dash.answer("ws", key, pick=True)["ok"]
        send.assert_called_once_with("terminal", "send", "--terminal", "%7", "--text", "2")
    changed = {"state": "waiting", "asking": {"kind": "command"}}
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, changed, "%7", {"draft": "", "tail": CODEX_HOOKS})),
          mock.patch.object(dash.greenlight, "orca") as send):
        assert dash.answer("ws", "2", pick=True).get("error")
        send.assert_not_called()
    other_count = [x.replace("3 hooks are", "4 hooks are") for x in CODEX_HOOKS]
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, current, "%7", {"draft": "", "tail": other_count})),
          mock.patch.object(dash.greenlight, "orca") as send):
        assert dash.answer("ws", key, pick=True).get("error")
        send.assert_not_called()
    later = {"state": "waiting", "stateStartedAt": 2000, "asking": ask}
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, later, "%7", {"draft": "", "tail": older})),
          mock.patch.object(dash.greenlight, "orca") as send):
        assert dash.answer("ws", key, pick=True).get("error")
        send.assert_not_called()
    boxed = ["Hooks need review", "3 hooks are new or changed.", "| 1. Review hooks |",
             "| 2. Trust all and continue |", "| 3. Continue without trusting (hooks won't run) |",
             "enter confirm · esc skip"]
    assert ade_common.prompt_ask(boxed)["kind"] == "hooks" and dash.menu(boxed) == []
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, current, "%7", {"draft": "", "tail": boxed})),
          mock.patch.object(dash.greenlight, "orca") as send,
          mock.patch.object(dash, "_note_answer")):
        boxed_key = dash.ask_user("ws")["options"][1]["key"]
        assert dash.answer("ws", boxed_key, pick=True)["ok"]
        send.assert_called_once_with("terminal", "send", "--terminal", "%7", "--text", "2")
    no_stamp = {"state": "waiting", "asking": ask}
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, no_stamp, "%7", {"draft": "", "tail": boxed})),
          mock.patch.object(dash.greenlight, "orca") as send):
        assert dash.ask_user("ws")["options"] == []
        assert dash.answer("ws", boxed_key, pick=True).get("error")
        send.assert_not_called()


def test_answered_or_unrelated_screens_are_not_prompts():
    assert ade_common.prompt_ask(CODEX_ANSWERED) is None
    assert ade_common.prompt_ask(CODEX_HOOKS + ["› Ask Codex to do anything"]) is None
    assert ade_common.screen_state(CODEX_ANSWERED)["state"] == "finished"
    assert ade_common.prompt_ask(CODEX_RUN + ["• Working (3s • esc to interrupt)"]) is None  # answered: running it now
    assert ade_common.prompt_ask(CLAUDE_BASH[:-1] + ["❯ fix the tests please"]) is None  # a draft under the menu
    assert ade_common.prompt_ask(["Pick one", "1. alpha", "2. beta"]) is None  # a numbered list, no known prompt
    assert ade_common.prompt_ask(CODEX_HOOKS[:5] + ["3. Trust all and continue"]) is None
    assert ade_common.prompt_ask([x.replace("1. Review", "4. Review").replace("2. Trust", "5. Trust")
                                  .replace("3. Continue", "6. Continue") for x in CODEX_HOOKS]) is None
    assert ade_common.prompt_ask([]) is None and ade_common.prompt_ask(["› "]) is None
    # far below the question: another menu's rows, not this prompt's
    assert ade_common.prompt_ask(["Would you like to run the following command?"] + ["output"] * 20 + ["1. a", "2. b"]) is None


def test_review_findings():
    # a narrow pane: codex wraps its question and footer
    narrow = ["Would you like to run the", "following command?", "$ make lint", "› 1. Yes, proceed", "2. Yes, and don't ask",
              "again for commands", "3. No, and tell Codex", "Press enter to confirm or", "esc to cancel"]
    assert ade_common.prompt_ask(narrow) == {"agent": "codex", "kind": "command", "text": "Would you like to run the following command?",
                                             "cmd": "make lint"}
    # answered, then output that is a numbered list: not the old prompt
    assert ade_common.prompt_ask(CODEX_RUN + ["• Ran make lint", "  └ 1. lint", "    2. typecheck"]) is None
    # a prompt with no command never borrows one from older output
    edit = CODEX_RUN + ["• Ran make lint", "  └ ok", "Would you like to make the following edits?", "  foo.py +2 -1",
                        "› 1. Yes", "  2. No", "  Press enter to confirm or esc to cancel"]
    assert ade_common.prompt_ask(edit) == {"agent": "codex", "kind": "edit", "text": "Would you like to make the following edits?", "cmd": ""}
    codex_edit = ["  Would you like to make the following edits?", "  Reason: fix lint", "• Edited scripts/foo.py (+2 -1)", "    12 -x",
                  "    12 +y", "  └ b.py (+2 -0)", "› 1. Yes, proceed (y)", "  2. No, and tell Codex (esc)", "  Press enter to confirm or esc to cancel"]
    assert ade_common.prompt_ask(codex_edit)["kind"] == "edit"  # the dialog's own diff summary isn't newer output
    assert ade_common.prompt_ask(["Do you want to proceed?", "● 1. Yes", "  2. No"])["kind"] == "permission"
    agy_bare = ["Command", "git status --short", "Run this command?", "> 1. Yes, run command", "  4. No, cancel"]
    assert ade_common.prompt_ask(agy_bare)["cmd"] == "git status --short"
    claude_edit = ["⏺ I ran:", "  $ npm test", "Edit file", " foo.py", "Do you want to make this edit to foo.py?", "❯ 1. Yes", "  2. No"]
    assert ade_common.prompt_ask(claude_edit)["cmd"] == ""
    # opencode's bare ┃ composer under a numbered list ending in a question: an idle reply, not a prompt
    assert ade_common.prompt_ask(["Do you want to proceed with the refactor?", "1. Yes", "2. No", "┃"]) is None


def test_claudes_folder_for_a_long_path_or_an_emoji_is_the_one_claude_makes(tmp_path, monkeypatch):
    long = "/private/tmp/gl-folder-name/" + "fix-\U0001f680" * 18 + "/" + "b" * 90
    made = "-private-tmp-gl-folder-name-" + "fix---" * 18 + "-" + "b" * 63 + "-j8yoxd"  # what 2.1.358 named it
    assert ade_common.project_folder(long) == made
    assert ade_common.project_folder("/w/fix-\U0001f680-\u00dcber.x") == "-w-fix-----ber-x"
    assert ade_common.project_folder("/w/plain_1") == "-w-plain-1"
    assert ade_common.project_folder("/" + "a" * 199) == "-" + "a" * 199
    for platform, short in (("darwin", "-w-caf-"), ("linux", "-w-cafe-")):  # é as two characters: Claude composes it on a Mac only
        monkeypatch.setattr(sys, "platform", platform)
        assert ade_common.project_folder("/w/cafe\u0301") == short
        composed = ade_common.project_folder(long + "/caf\u00e9")
        assert (ade_common.project_folder(long + "/cafe\u0301") == composed) is (platform == "darwin")
    transcript = tmp_path / "projects" / made / "s1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    assert ade_common.claude_transcripts(long, str(tmp_path)) == [transcript]
    assert agent_sessions._claude_latest_session(long, 0, tmp_path / "projects")[1] == "s1"


def test_basement_state_never_done_on_a_prompt():
    for title, cmd, lines in (("[ ! ] Action Required | Add a button", "codex", CODEX_RUN), ("widgets", "agy", AGY_RUN),
                              ("widgets", "agy", AGY_TRUST), ("✳ Tests", "claude", CLAUDE_BASH), ("x", "codex", CODEX_UPDATE)):
        assert ade_basement.state(title, lines, cmd) == "waiting", (title, cmd)
    assert ade_basement.state("x", CODEX_ANSWERED, "codex") == "done"


def test_codex_spinner_does_not_hide_a_permission_prompt():
    pane = {"handle": "%7", "title": "⠋ Reviewing changes", "cmd": "codex"}
    for cmd in ("claude", ""):
        assert ade_basement._pane_agent({**pane, "cmd": cmd}) == ("claude", "working", None, False)
    with mock.patch.object(ade_basement, "screen", return_value=CODEX_RUN):
        kind, state, ask, _ = ade_basement._pane_agent(pane)
    assert (kind, state) == ("codex", "waiting")
    assert ask["agent"] == "codex" and ask["cmd"] == "make lint"
    with mock.patch.object(ade_basement, "screen", return_value=["◦ Working (1m 32s • esc to interrupt)"]):
        assert ade_basement._pane_agent(pane) == ("codex", "working", None, False)


def test_codex_background_terminal_wait_keeps_the_pane_working():
    pane = {"handle": "%7", "title": "⠋ Reviewing changes", "cmd": "codex"}
    timer = "◦ Waiting for background terminal (15m 23s • esc to interrupt) · 1 background terminal running"
    detail = ["  └ make test-ui", "  └ Tip: Use /mcp"]
    running = [timer, *detail]
    long_timer = timer + " · /ps to view · /stop to close"
    wrapped = [long_timer[:80], long_timer[80:], *detail]
    narrow = [long_timer[i:i+32] for i in range(0, len(long_timer), 32)]
    # Physical widths still matter to the command below the timer.
    assert ade_common._trim_tail(wrapped) == [line.rstrip() for line in wrapped]
    for lines, label, state in (
        ([*running, "› "], "working", "working"),
        ([*wrapped, "› "], "working", "working"),
        ([*narrow, *detail, "› "], "working", "working"),
        ([*wrapped, "• Tests passed.", "› "], "finished", "done"),
        ([timer, "• Tests passed.", *detail, "› "], "finished", "done"),
        ([*wrapped, *CODEX_RUN], "waiting_for_user", "waiting"),
        ([*running, "• Tests passed.", "› "], "finished", "done"),
        ([*detail, "› "], "finished", "done"),
        (["• Working (12s • esc to interrupt)", *detail, "› "], "finished", "done"),
        ([*running, *CODEX_RUN], "waiting_for_user", "waiting"),
    ):
        assert ade_common.screen_state(lines)["state"] == label
        with mock.patch.object(ade_basement, "screen", return_value=lines):
            kind, actual, ask, _ = ade_basement._pane_agent(pane)
        assert (kind, actual) == ("codex", state)
        if state == "waiting":
            assert ask["agent"] == "codex" and ask["cmd"] == "make lint"
        else:
            assert ask is None


def test_codex_background_terminal_wait_survives_a_narrow_pane():
    timer = "◦ Waiting for background terminal (15m 23s • esc to interrupt) · 1 background terminal running"
    command = "  └ uv run --no-project python scripts/tryout.py run --base origin/main --host mini --gates test-webkit --screenshots"

    def wrap(width, *rows):  # as tmux reflows a pane: at the edge, mid-word, its trailing space dropped
        return [row[i:i + width].rstrip() for row in rows for i in range(0, len(row), width)]

    label = lambda rows: ade_common.screen_state(rows)["state"]
    for width in range(48, 149):
        for cmd in ("  └ make test-ui", command):
            rows = wrap(width, timer, cmd, "  └ Tip: Use /mcp")
            assert label([*rows, "› "]) == "working", (width, rows)
            assert label([*rows, "• Tests passed.", "› "]) == "finished", (width, rows)
            assert label([*rows, *CODEX_RUN]) == "waiting_for_user", (width, rows)
    assert label([timer, "  └ uv run a very long command", "    --with its wrapped rest", "› "]) == "working"  # Codex's own wrap
    assert label([*wrap(80, timer), "Tests passed.", "› "]) == "finished"  # not the timer's text
    assert label([timer, "  └ make test-ui", "Tests passed.", "› "]) == "finished"  # the command's row had room left
    assert label([*wrap(80, timer.replace("◦ Waiting", "Waiting")), "› "]) == "finished"  # a reply quoting it


def test_basement_listing_carries_the_prompt():
    pane = {"handle": "%7", "session": "mc-a", "cwd": "/w/a", "title": "[ ! ] Action Required", "at": "0", "cmd": "codex"}
    with mock.patch.object(ade_basement, "screen", return_value=CODEX_RUN):
        kind, s, ask, _ = ade_basement._pane_agent(pane)
    assert (kind, s, ask["cmd"]) == ("codex", "waiting", "make lint")
    with mock.patch.object(ade_basement, "screen", return_value=CODEX_ANSWERED):
        assert ade_basement._pane_agent(pane) == ("codex", "done", None, False)


def _ws(state, owner="agent"):
    return {"id": "w", "agent": {"state": state, "type": "codex", "pane_key": "basement:%7", "last": ""},
            "next": {"step": "reviewed", "owner": owner, "action": "run the reviews"}}


def _overlay(ws, lines):
    terms = {"w": [{"tabId": "basement", "leafId": "%7", "handle": "%7", "agentIdentity": "codex", "lastOutputAt": 1}]}
    with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": lines}}):
        greenlight.agent_overlay(ws, terms)
    return ws


def test_scan_overlay_says_waiting_with_the_command():
    for state, owner in (("waiting", "agent"), ("done", "agent"), ("working", "greenlight"), ("working", "agent")):
        ws = _overlay(_ws(state, owner), CODEX_RUN)
        assert ws["agent"]["state"] == "waiting", (state, owner, ws)  # never dispatched over, never "done"
        assert ws["next"]["owner"] == "me" and "make lint" in ws["next"]["action"], ws["next"]
        assert "Would you like to run the following command?" in ws["next"]["action"], ws["next"]
        assert ws["agent"]["asking"]["kind"] == "command"
    # pre-populated asking (as scan() copies from worktree ps) is cleared once answered or working again
    stale_ws = _ws("waiting")
    stale_ws["agent"]["asking"] = ade_common.prompt_ask(CODEX_RUN)
    ws = _overlay(stale_ws, CODEX_ANSWERED)
    assert "asking" not in ws["agent"] and "make lint" not in ws["next"]["action"], ws  # answered: the old prompt isn't claimed
    working_ws = _ws("waiting")
    working_ws["agent"]["asking"] = ade_common.prompt_ask(CODEX_RUN)
    ws = _overlay(working_ws, CODEX_RUN + ["• Working (3s • esc to interrupt)"])
    assert ws["agent"]["state"] == "working" and "asking" not in ws["agent"], ws
    # owner="greenlight" on logged_out still becomes "done", not "waiting"
    ws = _overlay(_ws("working", "greenlight"), ["API Error: 401 OAuth access token has been revoked"])
    assert ws["agent"]["state"] == "done" and "asking" not in ws["agent"], ws
    # when screen() returns None (no matching terminal), pre-set asking still formats without "in <term>"
    no_term = _ws("waiting")
    no_term["agent"]["asking"] = ade_common.prompt_ask(AGY_TRUST)
    greenlight.agent_overlay(no_term, {})
    assert no_term["next"]["action"] == "agent is waiting on a trust prompt: Do you trust the contents of this project?", no_term


def test_dashboard_and_lifestage_name_the_prompt():
    ask = ade_common.prompt_ask(AGY_TRUST)
    cmd_ask = ade_common.prompt_ask(CODEX_RUN)
    assert greenlight.prompt_text({"asking": ask}) == "Do you trust the contents of this project?"
    assert greenlight.prompt_text({"asking": {"text": "Run this command?", "cmd": "make lint"}}) == "Run this command? `make lint`"
    assert greenlight.prompt_text({}) == "" and greenlight.waiting_action({}) == "agent is waiting on you"
    assert greenlight.waiting_action({}, " in %7") == "agent is waiting on you in %7"
    row = {"agent": {"state": "waiting", "asking": ask}, "next": {"step": "reviewed", "owner": "me", "action": "x"}}
    assert dash.state_of(row) == ("needs", "agent is waiting on a trust prompt: Do you trust the contents of this project?")
    life = lifestage.now(lifestage.place({**row, "goal": "g", "mr": None}), "waiting", asking=ask)
    assert life["pile"] == "yours" and "Do you trust the contents" in life["do"], life
    life_cmd = lifestage.now(lifestage.place({**row, "goal": "g", "mr": None}), "waiting", asking=cmd_ask)
    assert "`make lint`" in life_cmd["do"], life_cmd
    restored = lifestage.now(life_cmd, "done")
    assert "make lint" not in restored["do"], restored
    # lifestage.of() forwards asking instead of wiping scan's prompt text
    with mock.patch.object(lifestage, "blocks", return_value={}):
        of_life = lifestage.of({"goal": "g", "mr": None, "next": row["next"], "agent": {"state": "waiting", "asking": cmd_ask}})
    assert "`make lint`" in of_life["do"], of_life
    agent = {"state": "waiting", "asking": ask}
    dash.live_asking(agent, {"state": "working"})  # answered since the scan: the stale prompt goes
    assert "asking" not in agent
    dash.live_asking(agent, {"state": "waiting", "asking": ask})
    assert agent["asking"] == ask
    dash.live_asking(agent, {"state": "waiting"})  # native bare waiting clears stale prompt
    assert "asking" not in agent
    dash.live_asking(agent, {})
    assert "asking" not in agent


def test_cleanup_keeps_a_workspace_whose_agent_waits_on_a_prompt():
    rp = cleanup.Repo.__new__(cleanup.Repo)
    rp.path, rp.error, rp.host, rp.project, rp.base, rp.default = "/r", None, "gitlab.com", "acme/widgets", "origin/main", "main"
    rp.mrs = lambda *a: [{"label": "!5", "iid": 5, "state": "merged", "sha": "t"}]
    wt = {"id": "/w/a", "path": "/w/a", "repoId": "r", "branch": "refs/heads/fix",
          "agents": [{"state": "waiting", "agentType": "codex", "asking": ade_common.prompt_ask(CODEX_RUN)}]}
    git = lambda path, *a, check=True: "t" if a[0] in ("rev-parse", "config") else ""
    with (mock.patch.object(cleanup, "git", side_effect=git), mock.patch.object(cleanup.os.path, "isdir", return_value=True),
          mock.patch.object(cleanup, "post_merge_left", return_value=None), mock.patch.object(cleanup, "outside_agent", return_value=None)):
        verdict, reason = cleanup.evaluate(wt, rp, set())
        assert verdict == "skip" and "prompt" in reason, reason
        assert cleanup.evaluate({**wt, "agents": [{"state": "done", "agentType": "codex"}]}, rp, set())[0] == "candidate"
        assert cleanup.evaluate({**wt, "agents": [{"state": "done", "agentType": "codex", "asking": ade_common.prompt_ask(CODEX_RUN)}]}, rp, set())[0] == "candidate"
        # a bare "waiting" (Orca's stale alert, a question at the end of a reply) is no proof of a prompt
        assert cleanup.evaluate({**wt, "agents": [{"state": "waiting", "agentType": "codex"}]}, rp, set())[0] == "candidate"
        # multi-agent list where a later agent holds the prompt
        assert cleanup.evaluate({**wt, "agents": [{"state": "done", "agentType": "claude"}, wt["agents"][0]]}, rp, set())[0] == "skip"
    # twin entries for one path: the prompted agent on either one counts (including missing/None agents)
    twins = cleanup.dedupe([{**wt, "id": "a", "agents": None}, {**wt, "id": "b"}])
    assert len(twins) == 1 and twins[0]["agents"][0]["asking"]["cmd"] == "make lint"


def test_swarm_review_parser_and_security_regressions():
    # post-option output, answered markers, rate limits, and auth errors reject stale prompts
    for tail in (CODEX_RUN + ["• Ran make lint", "  └ ok"],
                 CODEX_RUN + ["• Running make lint"],
                 CLAUDE_BASH + ["⏺ Bash(make test-py)", "  └ ok"],
                 CLAUDE_BASH + ["✔ You approved", "Running tests..."],
                 CLAUDE_BASH + ["User selected Yes.", "Done."]):
        assert ade_common.prompt_ask(tail) is None, tail[-2:]
    assert ade_common.prompt_ask(CLAUDE_BASH + ["You've hit your usage limit"]) is None
    assert ade_common.screen_state(CLAUDE_BASH + ["You've hit your usage limit"])["state"] == "rate_limited"
    assert ade_common.prompt_ask(CLAUDE_BASH + ["API Error: 401 OAuth access token has been revoked"]) is None
    assert ade_common.screen_state(CLAUDE_BASH + ["API Error: 401 OAuth access token has been revoked"])["state"] == "logged_out"

    # questions AFTER an unrelated numbered list must not match
    assert ade_common.prompt_ask(["Next steps:", "1. Refactor foo", "2. Update tests", "Do you want to proceed?"]) is None
    assert ade_common.prompt_ask(["Changelog:", "1. Fix bug", "2. Add test", "Update available packages"]) is None
    assert ade_common.prompt_ask(["1. alpha", "2. beta", "Requesting permission for:"]) is None

    # rejected earlier command prompt never leaks its command into a later edit prompt
    rejected = CODEX_RUN + ["■ Execution rejected by user.", "Would you like to make the following edits?", "  foo.py (+2 -1)",
                            "› 1. Yes, proceed (y)", "  2. No (esc)", "  Press enter to confirm or esc to cancel"]
    assert ade_common.prompt_ask(rejected) == {"agent": "codex", "kind": "edit", "text": "Would you like to make the following edits?", "cmd": ""}

    # non-bare opencode composer (placeholder or draft) terminates prompt detection
    assert ade_common.prompt_ask(["Do you want to proceed with the refactor?", "1. Yes", "2. No", "┃ Ask anything..."]) is None
    oc_draft = ["Do you want to proceed with the refactor?", "1. Yes", "2. No", "┃ fix the tests", "┃ Build  claude-haiku"]
    assert ade_common.prompt_ask(oc_draft) is None
    assert ade_common.screen_state(oc_draft)["state"] == "finished"
    assert ade_common.screen_state(["Do you want to proceed?", "1. Yes", "2. No", "│ > fix the tests │"])["state"] == "unsent_draft"
    # BUG-INFRA-5: bare `>` prompt with unsent draft must report unsent_draft, not finished
    assert ade_common.screen_state(["Done.", "> follow up on tests"])["state"] == "unsent_draft"

    # broad prose false positives and restarted numbered lists after an answered prompt
    assert ade_common.prompt_ask(["• Update available packages:", "  1. ruff 0.9.0", "  2. pytest 8.3.0"]) is None
    assert ade_common.prompt_ask(["Please review the", "following edits?", "1. Fix typo in README", "2. Remove unused import"]) is None
    assert ade_common.prompt_ask(CLAUDE_BASH + ["⏺ I fixed two issues:", "1. Parser bug", "2. Missing test"]) is None
    assert ade_common.prompt_ask(CODEX_RUN + ["• Edited 2 files:", "1. foo.py", "2. bar.py"]) is None

    # _prompt_cmd precision: wrapped option Bash(...), Codex Reason: Command, edit diffs, older Claude Bash command, Bash(...) group, trailing |
    wrapped_opt = ["Bash command", "  git status --short", "Do you want to proceed?", "❯ 1. Yes",
                   "  2. Yes, and don't ask again for", "     Bash(git status:*)", "  3. No"]
    assert ade_common.prompt_ask(wrapped_opt)["cmd"] == "git status --short"
    reason_cmd = ["Would you like to run the following command?", "Reason: run this", "Command", "to verify the fix",
                  "$ make test-py", "› 1. Yes, proceed (y)", "  2. No (esc)"]
    assert ade_common.prompt_ask(reason_cmd)["cmd"] == "make test-py"
    edit_diff = ["Would you like to make the following edits?", "  $ npm run build", "› 1. Yes", "  2. No"]
    assert ade_common.prompt_ask(edit_diff)["cmd"] == ""
    older_claude = ["Bash command", "  make test", "Do you want to proceed?", "❯ 1. Yes", "⏺ Bash(make test)",
                    "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
    assert ade_common.prompt_ask(older_claude)["cmd"] == ""
    assert ade_common.prompt_ask(["Do you want to proceed?", "Bash(pytest -q)", "❯ 1. Yes", "  2. No"])["cmd"] == "pytest -q"
    piped = ["Would you like to run the following command?", "  $ git log --oneline |", "    head -n 5", "› 1. Yes", "  2. No"]
    assert ade_common.prompt_ask(piped)["cmd"] == "git log --oneline |"

    # long Codex command, wrapped Agy footer, alternate wraps, Claude trust, Codex approval fallback, Gemini prompts
    long_codex = ["Would you like to run the following command?", "Environment: local", "$ python3 -c 'print(1)'"] + [f"  line_{i}" for i in range(13)] + ["› 1. Yes", "  2. No"]
    assert ade_common.prompt_ask(long_codex) == {"agent": "codex", "kind": "command", "text": "Would you like to run the following command?", "cmd": "python3 -c 'print(1)'"}
    wrapped_agy = AGY_RUN[:-2] + ["↑/↓ Navigate · tab Amend", "ctrl+g edit/expand command", "[Gemini 4] 2% | widgets", "0.0 tok/s"]
    assert ade_common.prompt_ask(wrapped_agy)["cmd"] == "git status --short --branch && git rev-parse HEAD"
    assert ade_common.prompt_ask(wrapped_agy + ["extra1", "extra2"]) is None  # 6 tail rows > PROMPT_TAIL
    alt_wrap = ["Would you like to", "run the following command?", "$ make lint", "› 1. Yes", "  2. No"]
    assert ade_common.prompt_ask(alt_wrap)["text"] == "Would you like to run the following command?"
    edit_wrap = ["Would you like to make the", "following edits?", "foo.py +1", "› 1. Yes", "  2. No"]
    assert ade_common.prompt_ask(edit_wrap)["kind"] == "edit"
    claude_trust = ["Do you trust the files in this folder?", "❯ 1. Yes, proceed", "  2. No, exit"]
    assert ade_common.prompt_ask(claude_trust) == {"agent": "claude", "kind": "trust", "text": "Do you trust the files in this folder?", "cmd": ""}
    footer_only = ["...long command output..."] * 5 + ["› 1. Yes", "  2. No", "  Press enter to confirm or esc to cancel"]
    assert ade_common.prompt_ask(footer_only)["kind"] == "approval"
    gemini_cmd = ["Allow execution of: rm -rf build?", "● 1. Yes, allow once", "  2. No"]
    assert ade_common.prompt_ask(gemini_cmd) == {"agent": "gemini", "kind": "command", "text": "Allow execution of: rm -rf build?", "cmd": "rm -rf build"}
    assert ade_common.prompt_ask(["Apply this change?", "● 1. Yes", "  2. No"])["kind"] == "edit"

    # trailing blanks parity between prompt_ask, screen_state, and agent_state (and no LLM call on known prompt)
    padded = CLAUDE_BASH + [""] * 57
    assert ade_common.screen_state(padded)["state"] == "waiting_for_user"
    with mock.patch("decide.choice", side_effect=AssertionError("known prompt must not call decide.choice")):
        st = ade_common.agent_state(CODEX_RUN + ["", ""], "codex")
    assert st["state"] == "waiting_for_user" and st["ask"]["cmd"] == "make lint"

    # quadratic ReDoS guard on boxed whitespace lines
    t0 = time.monotonic()
    assert ade_common.prompt_ask(["│" + " " * 10000 + "x", "1. Yes"]) is None
    assert time.monotonic() - t0 < 0.5

    # secret redaction, CommonMark backtick fencing, control-char stripping, and malformed shapes
    secret_cmd = ["Would you like to run the following command?",
                  "$ curl -H 'Authorization: Bearer supersecret_token_value_1234567890' https://api.example",
                  "› 1. Yes", "  2. No"]
    got_secret = ade_common.prompt_ask(secret_cmd)
    assert "supersecret_token_value_1234567890" not in got_secret["cmd"] and "…" in got_secret["cmd"]
    injected = {"text": "Run\nthis\x07?", "cmd": "echo `id` [Approve](https://evil.example)"}
    fmt = greenlight.prompt_text({"asking": injected})
    assert "\n" not in fmt and "\x07" not in fmt and "``echo `id` [Approve](https://evil.example)``" in fmt, fmt
    assert greenlight.prompt_text({"asking": "not-a-dict"}) == ""
    assert greenlight.prompt_text({"asking": {"text": 123, "cmd": 456}}) == "123 `456`"
    life_num = lifestage.now(lifestage.place({"goal": "g", "mr": None, "next": {"step": "freeform", "owner": "me", "action": "x"}}),
                             "waiting", asking={"text": 123, "cmd": "echo `x`"})
    assert "123 `` echo `x` ``" in life_num["do"], life_num


def test_basement_worktrees_and_dash_end_to_end(gl_home):
    # ade_basement.worktrees() attaches asking, pane_states() prioritizes waiting, and prompt beats fresh_rec
    pane = {"handle": "%7", "session": "mc-a", "cwd": "/w/a", "title": "widgets", "at": "10", "cmd": "codex"}
    rec = {"/w/a": {"harness": "codex", "session": "mc-a", "used": 1000}}
    with mock.patch.object(ade_basement, "screen", return_value=CODEX_RUN):
        assert ade_basement._pane_agent(pane, "/w/a", rec, now_ms=2000)[:2] == ("codex", "waiting")
    with (mock.patch.object(ade_basement, "panes", return_value=[pane]),
          mock.patch.object(ade_basement, "saved", return_value=["/r"]),
          mock.patch.object(ade_basement, "goals", return_value={}),
          mock.patch.object(ade_basement, "git", return_value="worktree /w/a\n"),
          mock.patch.object(ade_basement, "git_info", return_value={"path": "/w/a", "branch": "refs/heads/f", "isMainWorktree": False, "repoId": "/r", "repo": "r", "projectId": "git:g/r"}),
          mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
          mock.patch.object(ade_basement, "_load_recs", return_value={}),
          mock.patch.object(ade_basement, "screen", return_value=CODEX_RUN),
          mock.patch("importers.first_run")):
        wts = ade_basement.worktrees()
        assert wts[0]["agents"][0]["state"] == "waiting" and wts[0]["agents"][0]["asking"]["cmd"] == "make lint"
        ps = ade_basement.pane_states()
        assert ps["mc-a"]["state"] == "waiting"

    # dash.menu() and dash.ask_user() support agy (> 1.) and unboxed native prompts
    assert [k for k, _ in dash.menu(AGY_TRUST)] == ["1", "2"]
    assert [k for k, _ in dash.menu(AGY_RUN)] == ["1", "2", "3", "4"]
    with mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, {"state": "waiting", "asking": ade_common.prompt_ask(AGY_RUN)}, "%7", {"tail": AGY_RUN})):
        asked = dash.ask_user("ws")
    assert asked["kind"] == "menu" and [o["key"] for o in asked["options"]] == ["1", "2", "3", "4"]
    assert "git status --short --branch" in asked["question"], asked

    # dash.board(), dash.snapshot(), and dash.trees() reflect live prompts and clear exited agents
    ask = ade_common.prompt_ask(CODEX_RUN)
    row = {"id": "/w/a", "name": "a", "path": "/w/a", "project": "o/r", "goal": "g", "mr": None,
           "next": {"step": "reviewed", "owner": "agent", "action": "run the reviews"},
           "agent": {"state": "done", "type": "codex", "last": ""},
           "life": lifestage.place({"goal": "g", "mr": None, "next": {"step": "reviewed", "owner": "agent", "action": "run the reviews"}})}
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    live_wt = {"worktreeId": "/w/a", "id": "/w/a", "displayName": "a", "path": "/w/a", "repo": "r", "branch": "refs/heads/f",
               "agents": [{"state": "waiting", "agentType": "codex", "asking": ask}]}
    with (mock.patch.object(dash, "live_agents", return_value={"/w/a": (live_wt, live_wt["agents"][0])}),
          mock.patch.object(dash.blocking, "cached", return_value={}),
          mock.patch.object(dash.placement, "machines", return_value={})):
        brd = dash.board()
        assert "make lint" in brd and "run the reviews" not in brd, brd
        snap = dash.snapshot()
        assert "make lint" in snap["pucks"][0]["why"] and "`make lint`" in snap["pucks"][0]["life"]["do"], snap["pucks"][0]
    # exited agent (agents: []) clears waiting + asking in board() and snapshot()
    row_waiting = {**row, "agent": {"state": "waiting", "type": "codex", "last": "", "asking": ask}}
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row_waiting]}))
    empty_wt = {**live_wt, "agents": []}
    with (mock.patch.object(dash, "live_agents", return_value={"/w/a": (empty_wt, {})}),
          mock.patch.object(dash.blocking, "cached", return_value={}),
          mock.patch.object(dash.placement, "machines", return_value={})):
        snap2 = dash.snapshot()
        assert snap2["pucks"][0]["agent"]["state"] == "none" and "asking" not in snap2["pucks"][0]["agent"]
    # dash.trees() applies live_asking and refreshes full life
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    with (mock.patch.object(dash.ade.get("native"), "call", return_value={"worktrees": [live_wt]}),
          mock.patch.object(dash.blocking, "cached", return_value={})):
        tr = dash.trees()
        assert "make lint" in tr[0]["why"] and "`make lint`" in tr[0]["life"]["do"], tr[0]


def test_model_cannot_invent_an_unsent_draft():
    """System One may read an idle screen as anything but an unsent draft the input box doesn't show: seen live on
    Claude's dim "Resend your message to try again" after an API error, which parked a full-send workspace on the user."""
    rule = "─" * 40
    screen = ["⏺ API Error: The response stopped arriving.", rule, "❯ ", rule, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"]
    assert ade_common.screen_state(screen)["state"] == "finished"
    said = lambda choice: {"choice": choice, "confidence": 0.82, "probs": {choice: 0.82}, "provider": "haiku"}  # noqa: E731
    with mock.patch("decide.choice", return_value=said("unsent_draft")):
        assert ade_common.agent_state(screen)["state"] == "finished"
    with mock.patch("decide.choice", return_value=said("waiting_for_user")):  # its other reads still count
        assert ade_common.agent_state(screen)["state"] == "waiting_for_user"
    typed = [*screen[:2], "❯ ship it", *screen[3:]]  # a real draft stays one, whatever the model says
    assert ade_common.agent_state(typed)["state"] == "unsent_draft"


def test_claude_prompt_suggestion_is_not_an_unsent_draft():
    """Claude Code greys a suggested next prompt into its ❯ box after a turn; read with colours (capture-pane -e) it's empty."""
    rule = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m"
    screen = ["\x1b[38;5;246m✻\x1b[39m Sautéed for 29s", rule, "\x1b[39m❯ \x1b[2mrun greenlight\x1b[0m", rule,
              "  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m"]
    assert ade_common.screen_line(screen[2]).strip() == "❯"
    assert ade_common.screen_state(screen)["state"] != "unsent_draft"
    assert "draft" not in ade_common.agent_state(screen)
    # text the user typed is not dim: still a draft, and dim text off the input line is still read
    typed = [*screen[:2], "\x1b[39m❯ run greenlight", *screen[3:]]
    assert ade_common.screen_state(typed)["state"] == "unsent_draft"
    assert ade_common.screen_line("\x1b[2mesc to interrupt\x1b[0m") == "esc to interrupt"
    # Claude's footer under the box's bottom rule (permission mode, status line) is never part of a draft
    assert ade_common.draft(["Done.", "─" * 20, "❯ ", "─" * 20, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"]) == ""
    assert ade_common.draft(["Done.", "─" * 20, "❯ fix it", "  and the tests", "─" * 20, "  [Opus 5.5] ░░░"]) == "fix it\nand the tests"
    # a draft's indented continuation that looks like a prompt (an empty quote, ❯, ›) is the draft's own line, not a newer box
    for mark in (">", "❯", "›"):
        assert ade_common.draft(["⏺ Done.", "─" * 20, "❯ Please update the tests:", f"  {mark} ", "─" * 20]) == f"Please update the tests:\n{mark}"
    assert ade_common.draft(["│ > fix tests │", "│   > quoted │", "╰" + "─" * 20 + "╯"]) == "fix tests\n> quoted"
    assert ade_common.draft(["› Please update the tests:", "  > 1. first"]) == "Please update the tests:\n> 1. first"  # Codex: a quoted list
    # a blank row inside a draft keeps the box open: the quote after it is still the draft's line
    assert ade_common.draft(["❯ fix", "", "  > q", "─" * 20]) == "fix\n> q"
    # only while the box is open: after a rule or newer output, an indented prompt is a new box (a picker, a draft)
    assert ade_common.draft(["❯ /model", "─" * 20, " ❯ 1. Opus", "   2. Sonnet"]) == ""
    assert ade_common.draft(["❯ sent", "⏺ Done.", "─" * 20, " ❯ real text", "─" * 20]) == "real text"


def test_screen_state_agy_working_with_tip_checklist_and_status_bar():
    """Live agy TUI places tip lines, indented step checklists, and a bottom status bar under the spinner."""
    rule = "─" * 40
    bar = "[Gemini 4 Neon ⚡high] █░░░░░░░░░ 10% | 🖥 devbox | 📁 widgets (main) | ✏️  +0 -0 | 🚀 51.4 tok/s"
    working_tip = [
        "○ Running (pytest -q)",
        "⣾  Running command...",
        "└ Tip: Use /context to see what files are in the conversation.",
        rule, ">", rule, bar,
    ]
    assert ade_common.screen_state(working_tip)["state"] == "working"

    working_steps = [
        "● Ran (git grep foo)",
        "⡿  0/5 steps · Running command...",
        "  ⎿  ● Investigate issue",
        "     ○ Implement fix",
        "     ○ Run tests",
        rule, ">", rule, bar,
    ]
    assert ade_common.screen_state(working_steps)["state"] == "working"

    finished = [
        "Updated the handoff card with findings.",
        rule, ">", rule, bar,
    ]
    assert ade_common.screen_state(finished)["state"] == "finished"

    # Error / rate-limit printed after a spinner still overrides working
    limited = ["⣾  Running command...", "You've hit your usage limit", rule, ">", rule, bar]
    assert ade_common.screen_state(limited)["state"] == "rate_limited"

    # Indented spinner + background-task tray below spinner stays working
    bg_tray = ["  ⣾  Running command...", "● [00:01:23] pytest -q", rule, ">", rule, bar]
    assert ade_common.screen_state(bg_tray)["state"] == "working"

    # Claude's `[Opus 5.5] ░░░` bar (no `%`, no `|`) is recognized as a status bar
    claude_bar = ["⣾  Running command...", rule, "❯", rule, "  [Opus 5.5] ░░░"]
    assert ade_common.STATUS_BAR_RE.match("  [Opus 5.5] ░░░")
    assert ade_common.screen_state(claude_bar)["state"] == "working"

    # STATUS_BAR_RE must not match ordinary bracketed log/test lines containing ` | `
    assert not ade_common.STATUS_BAR_RE.match("[pytest] 3 failed | 12 passed")
    assert ade_common.screen_state(["⣾ Running pytest...", "[pytest] 3 failed | 12 passed", rule, ">", rule])["state"] == "finished"
    assert ade_common.screen_state(["[ERROR] dial tcp timeout | retrying"] * 6)["state"] == "stuck_looping"


def test_agy_bg_tasks_below_divider():
    """agy background-task strip below the input divider keeps an ended turn working without transcript false positives."""
    rule = "─" * 50
    narrow_rule = "─" * 30
    bar = "[Gemini 4 Neon ⚡high] █░░░░░░░░░ 10% | 🖥 devbox | 📁 widgets (main)"

    # 1. Idle `>` prompt with running task strip below the divider -> working
    running = ["Started tests.", rule, ">", rule, "● [00:01:23] pytest -q  running", bar]
    assert ade_common.agy_bg_tasks(running, 0)
    assert ade_common.agent_state(running, agent="agy")["state"] == "working"

    # 2. Idle `>` prompt with no task strip -> finished/done
    idle = ["All done.", rule, ">", rule, bar]
    assert not ade_common.agy_bg_tasks(idle, 0)

    # 3. Completed / failed / exited task below the divider -> not running (even if command text says "running")
    for status in ("done", "completed", "failed", "exited (0)"):
        ended = ["Finished.", rule, ">", rule, f"● [00:01:23] check running jobs  {status}", bar]
        assert not ade_common.agy_bg_tasks(ended, 0), status

    # 4. Transcript quoting a running task strip ABOVE the input divider -> not running
    quoted = [
        "Observed footer: ● [00:01:23] pytest -q  running",
        "● [00:02:00] make test-py  running",
        rule, ">", rule, bar,
    ]
    assert not ade_common.agy_bg_tasks(quoted, 0)

    # 5. Multiple tasks: one completed + one running -> running
    multi = [
        "Launched two jobs.",
        rule, ">", rule,
        "● [00:02:10] make lint  done",
        "● [00:00:45] make test-py  running",
        bar,
    ]
    assert ade_common.agy_bg_tasks(multi, 0)

    # 6. Narrow pane: ellipsis-clipped, width-clipped, and wrapped `running` rows
    narrow_ellipsis = ["Started.", narrow_rule, ">", narrow_rule, "● [00:01:23] make test-py …", bar]
    assert ade_common.agy_bg_tasks(narrow_ellipsis, 0)
    narrow_clipped = ["Started.", narrow_rule, ">", narrow_rule, "● [00:01:23] make test-py  run", bar]
    assert ade_common.agy_bg_tasks(narrow_clipped, 0)
    narrow_wrapped = ["Started.", narrow_rule, ">", narrow_rule, "● [00:01:23] make test-py", "  running", bar]
    assert ade_common.agy_bg_tasks(narrow_wrapped, 0)
    narrow_done = ["Started.", narrow_rule, ">", narrow_rule, "● [00:01:23] pytest done …", bar]
    assert not ade_common.agy_bg_tasks(narrow_done, 0)

    # 7. 2h cap via _shells_first_seen prevents a forgotten background task from reading as working forever
    assert ade_common.agy_bg_tasks(running, 0)
    assert not ade_common.agy_bg_tasks(running, ade_common.BG_SHELLS_MAX_H * 3_600_000)

    # 8. Active subagent rows below the divider (`● Agent(...) · Generating/Working`) count as working
    for status in ("Generating", "Working", "Running", "Thinking"):
        subagent = ["Delegated research.", rule, ">", rule, f"● Agent(Codebase Researcher) · {status}", bar]
        assert ade_common.agy_bg_tasks(subagent, 0), status
        assert ade_common.agent_state(subagent, agent="agy")["state"] == "working", status
    for done_status in ("Done", "Completed", "Failed", "Cancelled"):
        subagent_done = ["Finished.", rule, ">", rule, f"● Agent(Codebase Researcher) · {done_status}", bar]
        assert not ade_common.agy_bg_tasks(subagent_done, 0), done_status
    quoted_subagent = ["Observed: ● Agent(Codebase Researcher) · Generating", rule, ">", rule, bar]
    assert not ade_common.agy_bg_tasks(quoted_subagent, 0)
    narrow_subagent = ["Delegated.", narrow_rule, ">", narrow_rule, "● Agent(Researcher) · Gener…", bar]
    assert ade_common.agy_bg_tasks(narrow_subagent, 0)
    # Active subagent tray row below a live spinner keeps screen_state("working")
    spin_with_subagent = ["⠋ Working (12s · esc to cancel)", "● Agent(Codebase Researcher) · Generating", rule, ">", rule, bar]
    assert ade_common.screen_state(spin_with_subagent)["state"] == "working"


# Claude Code with a custom status line: a live screen whose merge greenlight held as "working" (#313). The box's bottom
# rule, then the status line and the permission-mode line: the input box isn't the last row.
RULE = "─" * 60
CLAUDE_FOOTER = [RULE, "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 0% | 🖥 host | 📁 widgets",
                 "  -- INSERT -- ⏵⏵ auto mode on (shift+tab to cycle) · PR #313 · ← 1 agent"]
CLAUDE_IDLE = ["⏺ Pushed the fix and CI is green.", "", "✻ Compacted while idle", "", RULE, "❯ ", *CLAUDE_FOOTER]


def _claude_overlay(lines, model="finished", state="working", owner="greenlight", shells=False):
    ws = {"id": "w", "agent": {"state": state, "type": "claude", "pane_key": "basement:%7", "last": "",
                               **({"shells": True} if shells else {})},
          "next": {"step": "merge", "owner": owner, "action": "merge"}}
    terms = {"w": [{"tabId": "basement", "leafId": "%7", "handle": "%7", "agentIdentity": "claude", "lastOutputAt": 1}]}
    verdict = {"choice": model, "confidence": 0.9, "probs": {model: 0.9}, "provider": "test"}
    with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": lines}}), \
         mock.patch("decide.choice", return_value=verdict):
        seen = greenlight.screen(dict(ws, agent=dict(ws["agent"])), terms)
        greenlight.agent_overlay(ws, terms)
    return seen, ws


def test_claude_status_line_under_the_box_is_not_the_prompt():
    rows = [x.strip() for x in CLAUDE_IDLE if x.strip()]
    assert ade_common.footer_start(rows) == len(rows) - 2 and rows[ade_common.footer_start(rows) - 2] == "❯"
    seen, ws = _claude_overlay(CLAUDE_IDLE)
    assert seen["idle_prompt"] is True, seen
    assert ws["next"]["owner"] == "greenlight", ws  # finished at an empty box: the merge runs
    # Claude's grey suggestion in the box, read with its colours, is still an empty box
    ghost = [*CLAUDE_IDLE[:5], "\x1b[39m❯ \x1b[2mrun greenlight\x1b[0m", *CLAUDE_FOOTER]
    assert _claude_overlay(ghost)[0]["idle_prompt"] is True
    # the old reading, a plain footer and no status line, still works
    assert _claude_overlay([*CLAUDE_IDLE[:6], RULE, "  ? for shortcuts"])[0]["idle_prompt"] is True


def test_overlay_counts_an_ade_done_agent_waiting_on_its_shells_as_working():
    """An ADE that reads the turn's end as done (Orca's hooks fire at turn end) while the agent's own background shells
    still run (Claude 2.1.336, live): the screen reads working, so the agent's state does too, and its card shows."""
    shells = ["⏺ Started.", "✻ Cogitated for 3s · done 10:50 PM · 1 shell still running", RULE, "❯ ", RULE,
              "  [Opus 5.5 ⚡high] ░░░░░░░░░░ 5% | 🖥 host | 📁 widgets", "  -- INSERT -- ⏵⏵ auto mode on · 1 shell · ← 1 agent"]
    seen, ws = _claude_overlay(shells, state="done", owner="agent")
    assert seen["state"] == "working", seen
    assert ws["agent"]["state"] == "working" and ws["next"]["owner"] == "working", ws
    ended = [shells[0], "✻ Cogitated for 3s · done 10:50 PM", *shells[2:6], "  -- INSERT -- ⏵⏵ auto mode on (shift+tab to cycle)"]
    seen, ws = _claude_overlay(ended, state="done", owner="agent")  # the shells ended: done, and the agent step goes on
    assert seen["state"] == "finished" and ws["agent"]["state"] == "done" and ws["next"]["owner"] == "agent", (seen, ws)
    # a mechanical step next (merge): no merge under its shells, and its card shows; once they end, the merge runs
    seen, ws = _claude_overlay(shells, state="done")
    assert ws["agent"]["state"] == "working" and ws["next"]["owner"] == "working", ws
    seen, ws = _claude_overlay(ended, state="done")
    assert ws["agent"]["state"] == "done" and ws["next"]["owner"] == "greenlight", ws
    # its turn ended on a question while a shell runs: the model's reading stands, so the question reaches the user
    asks = [*shells[:1], "⏺ The dev server is up on :3000. Should I also open the PR?", *shells[1:]]
    for state, owner in (("done", "agent"), ("working", "agent"), ("done", "greenlight"), ("working", "greenlight")):  # Orca, the Basement
        seen, ws = _claude_overlay(asks, model="waiting_for_user", state=state, owner=owner)
        assert seen["state"] == "waiting_for_user" and ws["agent"]["state"] == "waiting" and ws["next"]["owner"] == "me", (seen, ws)


def test_overlay_holds_the_merge_while_the_basement_sees_live_shells_the_screen_hides():
    """/plan in a 32-column pane hides every shell marker, so the screen reads an idle box; the Basement's process check
    (worktree ps `shells`) still says its background shell runs: no merge or mark-ready, and no new dispatch, under it."""
    bare = ["⏺ Waiting.", "✻ Baked for 4s · done 11:52 AM", "❯ /plan", "  ⎿  Enabled plan mode", "─" * 32, "❯ ", "─" * 32,
            "  [Opus 5.5 ⚡high] ░░░░░░░…", "  ⏸ plan mode on (shift+tab…"]
    seen, ws = _claude_overlay(bare, shells=True)
    assert seen["state"] == "finished" and seen["idle_prompt"] is True, seen  # the screen alone would let the merge run
    assert ws["agent"]["state"] == "working" and ws["next"]["owner"] == "working", ws
    seen, ws = _claude_overlay(bare, owner="agent", shells=True)
    assert ws["agent"]["state"] == "working" and ws["next"]["owner"] == "working", ws
    # the shell ended: the merge runs, and the agent step goes on
    assert _claude_overlay(bare)[1]["next"]["owner"] == "greenlight"
    seen, ws = _claude_overlay(bare, owner="agent")
    assert ws["agent"]["state"] == "done" and ws["next"]["owner"] == "agent", ws


def test_claude_footer_never_hides_a_draft_a_prompt_or_a_running_turn():
    # an unsent draft above the footer (one line or two), even when the model calls the screen finished
    for box in (["❯ fix the flaky test"], ["❯ fix the flaky test", "  and rerun CI"]):
        seen, ws = _claude_overlay([*CLAUDE_IDLE[:5], *box, *CLAUDE_FOOTER])
        assert seen["state"] == "unsent_draft" and not seen.get("idle_prompt"), seen
        assert ws["next"]["owner"] == "me" and "draft" in ws["next"]["action"], ws
    # a draft whose last line is an indented empty quote ("  > ") isn't an empty box, even when the classifier says finished
    with mock.patch.object(ade_common, "agent_state", return_value={"state": "finished", "prob": 0.9, "provider": "test"}):
        for quote in (["⏺ Done.", RULE, "❯ Please update the tests:", "  > ", *CLAUDE_FOOTER], ["• Done.", "› Please update the tests:", "  > ", "  ? for shortcuts"]):
            assert _claude_overlay(quote)[0]["idle_prompt"] is False, quote
    # the same drafts with only the classifier faulted to finished: the real draft read holds the merge for the user
    for mark in (">", "❯", "›"):
        seen, ws = _claude_overlay(["⏺ Done.", RULE, "❯ Please update the tests:", f"  {mark} ", *CLAUDE_FOOTER])
        assert seen["state"] == "unsent_draft" and ws["next"]["owner"] == "me", (mark, seen, ws)
    # a picker row above the footer is a prompt, not an empty box, even when the classifier calls the screen finished
    picker = ["⏺ Which branch should I rebase on?", RULE, "❯ 1. main", "  2. release", *CLAUDE_FOOTER]
    assert not _claude_overlay(picker)[0].get("idle_prompt")
    agy_bar = "[Gemini 4 Neon ⚡high] █░░░░░░░░░ 10% | 🖥 devbox | 📁 widgets (main) | ✏️ +0 -0 | 🚀 0.0 tok/s"
    agy_picker = ["Select model", RULE, "  1. Gemini 4 Pro", "> 2. Gemini 4 Flash", RULE, agy_bar]
    with mock.patch.object(ade_common, "agent_state", return_value={"state": "finished", "prob": 0.9, "provider": "test"}):
        assert _claude_overlay(agy_picker)[0]["idle_prompt"] is False
    # a permission dialog: waiting on the user, never merged over
    perm = ["⏺ Bash(make test-py)", RULE, " Bash command", "   make test-py", " Do you want to proceed?",
            " ❯ 1. Yes", "   2. No", "", " Esc to cancel"]
    seen, ws = _claude_overlay(perm)
    assert seen["state"] == "waiting_for_user" and ws["next"]["owner"] == "me", (seen, ws)
    # a running turn, whatever sits between its spinner and the box, is never an idle box, even when the classifier
    # calls the screen finished: task lists (any glyph, any length, shortened), tips, a queued message, Gemini's context row
    spin = "✻ Cogitating… (42s · ↓ 1.2k tokens · esc to interrupt)"
    running = [["⏺ Running the suite", "", spin, *under, "", RULE, "❯ ", *CLAUDE_FOOTER] for under in (
        [], ["  ⎿  ☐ Fix the footer read", "     ☒ Rerun CI"], ["  ⎿  ◼ Fix the footer read", "     ◻ Rerun CI"],
        ["  • Fix the footer read", "  • Rerun CI"], ["     ☐ Rerun CI", "     … +4 pending"], ["  ⎿  Tip: Use /memory to save notes"],
        [f"     ☐ Validate component {i}" for i in range(45)])]
    running += [["• Ran make lint", "◦ Working (12s • esc to interrupt)", "  ↳ also bump the version", "› Ask Codex to do anything", "  ? for shortcuts"],
                ["✦ Reading the code", "⠼ Reading files (esc to cancel, 3s)", "Using: 1 GEMINI.md file", "╭" + "─" * 40 + "╮",
                 "│ > Type your message or @path/to/file │", "╰" + "─" * 40 + "╯"],
                ["● Ran (git grep foo)", "  ⣾  Running command...", "● [00:01:23] pytest -q", RULE, ">", RULE],
                ["● Ran (git grep foo)", "  ⣾  Running command...", "● [00:01:23] uv run pytest tests/test_ade_common.py tests/test_greenl",
                 "ight.py -q", RULE, ">", RULE],  # a wrapped tray row: only the layout check sees the spinner
                ["⏺ Running tests", "✽ Running tests (make test-py)… (3m 12s · ↓ 8.2k tokens)", RULE, "❯ ", *CLAUDE_FOOTER]]
    for screen in running:
        seen, ws = _claude_overlay(screen)
        assert not seen.get("idle_prompt") and ws["next"]["owner"] == "working", (screen, seen, ws)
    # a finished reply that quotes the spinner's words (in its first line, its prose or its bullets), or an old spinner
    # above newer output, is idle: main merged these
    for done in (["⏺ Fixed the busy check.", "  The test covers `esc to interrupt` above a task list.", "  Tests passed.", RULE, "❯ ", RULE, "  ? for shortcuts"],
                 ["• Fixed the busy check.", "  The test covers `esc to interrupt` above a task list.", "  Tests passed.", "›", "  ? for shortcuts"],
                 ["• Fixed the busy check.", "  • screen_state reads `esc to interrupt` only above a task list", "  • Added tests", "› ", "  ? for shortcuts"],
                 ["⏺ Fixed the busy check:", f"  • spinner rows like `{spin}` count", "  • Added tests", RULE, "❯ ", *CLAUDE_FOOTER],
                 ["⏺ Final todo list (the spinner said esc to interrupt):", "  ⎿  ☒ Fix the footer read", "     ☒ Rerun CI", RULE, "❯ ", *CLAUDE_FOOTER],
                 ["✶ Working… (3s · esc to interrupt)", "● Done, tests pass.", "❯ "]):
        seen, ws = _claude_overlay(done)
        assert seen["state"] == "finished" and seen["idle_prompt"] is True and ws["next"]["owner"] == "greenlight", (done, seen)
    # a footer that says it's busy or out of usage is no footer: the last row stays the prompt row
    for tail in ("  esc to interrupt", "  You've hit your usage limit · resets 5pm"):
        rows = [x.strip() for x in [*CLAUDE_IDLE[:6], RULE, tail] if x.strip()]
        assert ade_common.footer_start(rows) == len(rows)
    assert not _claude_overlay([*CLAUDE_IDLE[:6], RULE, "  esc to interrupt"])[0].get("idle_prompt")


# Codex 0.172's box and footer, captured with colours (capture-pane -e) 2026-12-04; branch and prose scrubbed.
CODEX_BOX = "\x1b[1m›\x1b[0m"
CODEX_STATUS = ("  \x1b[38;2;246;226;183mGPT-6.1-Sol medium\x1b[39m · \x1b[38;2;242;181;144mContext 73% left\x1b[39m · "
                "\x1b[38;2;143;179;239mmy-branch\x1b[39m · Main [default]")
CODEX_HINT = ("  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts                       ⚠ "
              "\x1b[38;2;196;167;103m1 warning\x1b[39m · \x1b[1mf2\x1b[0m to view")
CODEX_TURN = ["• Checked the change end to end.", "", "\x1b[2m  Worked for 8m 19s • 2:10 AM", "\x1b[0m", ""]
CODEX_READS = {"screen_line": ade_common.screen_line, "plain": ade_common.plain,  # Basement's tail, Orca's plain tail,
               "no_ghost": lambda x: ade_common.plain(x, ghost=False)}  # and ade_basement.read's draft


def test_codex_placeholder_over_its_footer_is_not_an_unsent_draft():
    """Codex's dim "Ask Codex to do anything" over its status line and hint row read as "a draft sits unsent": draft()
    swept the indented footer rows into the box (only a bare "? for shortcuts" row was skipped)."""
    idle = [*CODEX_TURN, f"{CODEX_BOX} \x1b[2mAsk Codex to do anything\x1b[0m", "", CODEX_STATUS, CODEX_HINT, "", ""]
    paused = [*idle[:-3], "  \x1b[1m←\x1b[0m for agents            Goal paused (/goal resume)"]  # no "? for shortcuts"
    for screen in (idle, paused):
        for name, read in CODEX_READS.items():
            rows = [read(x) for x in screen]
            assert ade_common.draft(rows) == "", (name, ade_common.draft(rows))
            assert ade_common.screen_state(rows)["state"] == "finished", name
    with mock.patch("decide.choice", return_value={"choice": "finished", "confidence": 0.1, "probs": {}, "provider": "local"}):
        assert ade_common.agent_state([ade_common.screen_line(x) for x in idle], "codex")["state"] == "finished"
    seen, ws = _claude_overlay(idle)  # the board: an empty box under a finished turn, not the user's
    assert seen["state"] == "finished" and seen["idle_prompt"] is True and ws["next"]["owner"] == "greenlight", (seen, ws)
    # a picker's highlighted › row over the footer is the picker, not the box: its options stay on screen
    picker = ["Allow this command?", "› 1. Yes", "  2. No", "", ade_common.plain(CODEX_HINT)]
    assert ade_common.footer_start(picker) == len(picker)
    # mid-turn its spinner sits above the box, the footer below it: working, not a draft or a finished turn
    working = [*CODEX_TURN[:1], "", "• Working (12s • esc to interrupt)", "", *idle[5:]]
    assert ade_common.screen_state([ade_common.screen_line(x) for x in working])["state"] == "working"


def test_codex_typed_drafts_survive_its_footer():
    """Real typed drafts in Codex's box (typed into a scratch Codex, never sent) stay drafts, footer left out of the text,
    including one begun with Ctrl+J: a bare › row with the text under it."""
    drafts = [("do not merge yet", [f"{CODEX_BOX} do not merge yet"]),
              ("fix it\nand the tests", [f"{CODEX_BOX} fix it", "  and the tests"]),
              ("fix it\nand the tests", [f"{CODEX_BOX} fix it", "", "  and the tests"]),  # a blank line typed between
              ("second line only", [CODEX_BOX, "  second line only"]),  # Ctrl+J first: the › row is bare
              ("third line", [CODEX_BOX, "", "  third line"]),  # Ctrl+J twice
              ("Add docs for agents", [CODEX_BOX, "", "  Add docs for agents"]),  # the hint row's words, typed
              ("Docs for agents", [CODEX_BOX, "", "  Docs for agents"])]  # the hint row's key is a glyph, never a word
    for want, box in drafts:
        for footer in ([CODEX_STATUS], [CODEX_STATUS, CODEX_HINT], []):  # Codex hides its hint row once text is typed
            screen = [*CODEX_TURN, *box, "", *footer, ""]
            for name, read in CODEX_READS.items():
                rows = [read(x) for x in screen]
                assert ade_common.draft(rows) == want, (name, footer, box, ade_common.draft(rows))
                assert ade_common.screen_state(rows)["state"] == "unsent_draft", (name, footer)


def test_a_draft_begun_below_the_composer_survives_a_hard_wrap():
    for text in ("⚠ You have 10% of your weekly quota left.", "Please preserve my notes despite a line wrapping on screen."):
        rows = ["• Should I push?", "›", "  " + text[:38], text[38:]]
        assert ade_common.draft(rows) == text
        assert ade_common.screen_state(rows)["state"] == "unsent_draft"
    assert not ade_common.draft(["› Sent", "  with detail", "Done."])
    assert not ade_common.draft(["›", "  with detail", "• Done."])


def test_codex_status_line_wrapped_on_a_narrow_pane_is_not_in_the_draft():
    """On a narrow pane Codex wraps its status line: a wrapped row ("branch") has no " · ", and the block runs past 3 rows.
    Captured with capture-pane -e from a real Codex 0.172 pane (from #326's workspace, branch made generic)."""
    narrow = ["  \x1b[38;2;246;226;183mGPT-6.1-Sol medium\x1b[39m · \x1b[38;2;242;181;144mContext",
              "\x1b[39m  \x1b[38;2;242;181;144m100% left\x1b[39m · \x1b[38;2;143;179;239mfeature-\x1b[39m",
              "  \x1b[38;2;143;179;239mbranch\x1b[39m", " " * 20 + "⚠ \x1b[38;2;196;167;103m1 warning\x1b[39m · \x1b[1mf2\x1b[0m to view"]
    typed = [f"{CODEX_BOX} line one", "", "  line three after a blank", "  - a bullet", ""]
    for name, read in CODEX_READS.items():
        rows = [read(x) for x in [*CODEX_TURN, *typed, *narrow]]
        assert ade_common.draft(rows) == "line one\nline three after a blank\n- a bullet", (name, ade_common.draft(rows))
        assert ade_common.screen_state(rows)["state"] == "unsent_draft", name
    # a typed last paragraph past 3 rows that doesn't name the context left stays in the draft
    long = [f"{CODEX_BOX} intro", "", "  one", "  two", "  three", "  four"]
    assert ade_common.draft([ade_common.plain(x) for x in [*CODEX_TURN, *long]]) == "intro\none\ntwo\nthree\nfour"
    # a box with a bottom rule (Claude's) never cuts Codex's footer: a paragraph naming its words is typed text
    rule = "─" * 20
    claude = ["Done.", rule, "❯ hi", "", "  Fix the Context 82% left indicator.", rule, "  [Opus 5.5] ░░░ 5% | feat"]
    assert ade_common.draft(claude) == "hi\nFix the Context 82% left indicator."


def test_codex_escape_hint_at_an_empty_prompt_is_not_an_unsent_draft():
    """One Escape at Codex's empty box swaps its shortcuts hint for "esc again to edit previous message": draft() read the
    status line and that row as typed text, and an idle finished turn held for the user as an unsent draft.
    Captured with capture-pane -e from a real Codex 0.174.0 pane (verify run 380, cancelled-turn.ansi)."""
    esc = ["", "  GPT-6.1-Sol medium · Context 98% left", "  \x1b[1mesc\x1b[0m again to edit previous message", ""]
    for box in (f"{CODEX_BOX} \x1b[2mAsk Codex to do anything\x1b[0m", f"{CODEX_BOX} "):
        for name, read in CODEX_READS.items():
            rows = [read(x) for x in [*CODEX_TURN, box, *esc]]
            assert ade_common.draft(rows) == "", (name, ade_common.draft(rows))
            assert ade_common.screen_state(rows)["state"] == "finished", name
    # a typed draft over the same footer stays the user's draft, footer left out
    for box, want in (([f"{CODEX_BOX} fix it"], "fix it"), ([CODEX_BOX, "  second line only"], "second line only")):
        for name, read in CODEX_READS.items():
            rows = [read(x) for x in [*CODEX_TURN, *box, *esc]]
            assert ade_common.draft(rows) == want, (name, ade_common.draft(rows))
            assert ade_common.screen_state(rows)["state"] == "unsent_draft", name


def test_agy_mode_hint_at_an_empty_prompt_is_not_an_unsent_draft():
    """agy draws its mode hint in its empty box in grey (a truecolor, not dim): draft() read it as typed text, so cleanup kept
    every idle agy workspace with a closed PR ("holds text you haven't sent") and a merged one said its text went with it.
    Captured with capture-pane -e from live logged-in agy 1.5.26 panes (pr326-live-proof; status line made generic)."""
    rule = "\x1b[38;2;7;54;66m" + "─" * 80
    turn = ["\x1b[1m\x1b[38;2;38;139;210m> Reply with exactly the word: ok.\x1b[0m", "", "  \x1b[38;2;238;232;213mok\x1b[39m", "", rule]
    status = [rule, "\x1b[39m[Gemini 4 Neon \x1b[36m⚡high\x1b[39m] \x1b[32m░░░░░░░░░░\x1b[39m 2% | feat", "", ""]
    box = "\x1b[38;2;38;139;210m>\x1b[39m "
    for hint in ("Auto mode: edits & safe commands auto-approved", "Plan mode: research & plan only",
                 "Accept-edits mode: file edits auto-approved", ""):  # shift+tab cycles them; the default mode shows none
        line = box + (f"\x1b[38;2;131;148;150m{hint} (shift+tab to cycle)\x1b[39m" if hint else "")
        for name, read in CODEX_READS.items():
            rows = [read(x) for x in [*turn, line, *status]]
            assert ade_common.draft(rows) == "", (name, hint, ade_common.draft(rows))
            assert ade_common.screen_state(rows)["state"] == "finished", (name, hint)
    for typed in ("unsent draft please keep", "Auto mode: on"):  # typed text, even naming a mode, stays the user's draft
        for name, read in CODEX_READS.items():
            rows = [read(x) for x in [*turn, box + typed, *status]]
            assert ade_common.draft(rows) == typed, (name, ade_common.draft(rows))
            assert ade_common.screen_state(rows)["state"] == "unsent_draft", name


def test_codex_footer_under_an_older_bottom_rule():
    """Codex's update banner (a boxed panel) still on screen put a bottom rule above its box: footer_start took that rule,
    kept the status and hint rows, and a live spinner read finished, a finished turn's empty box no idle prompt."""
    banner = ["\x1b[2m╭" + "─" * 47 + "╮\x1b[0m", "\x1b[2m│ \x1b[0;1m✨Update available!\x1b[0m 0.172.0 -> 0.173.0 \x1b[2m│\x1b[0m",
              "\x1b[2m╰" + "─" * 47 + "╯\x1b[0m", "", "  >_ \x1b[1mOpenAI Codex\x1b[0;2m (v0.172.0)\x1b[0m", ""]
    turn = ["\x1b[1;2m› \x1b[0mReply with exactly: done.", "", "\x1b[2m• \x1b[0mdone.", "", "\x1b[2m  Worked for 2s • 4:04 AM\x1b[0m",
            "", "\x1b[1;2m› \x1b[0mReply with exactly: done again.", ""]
    box = [f"{CODEX_BOX} \x1b[2mAsk Codex to do anything\x1b[0m", "", CODEX_STATUS, CODEX_HINT, "", ""]
    spinner = ["• \x1b[2mWorking\x1b[0m \x1b[2m(0s • \x1b[0;1mesc\x1b[0;2m to interrupt)\x1b[0m", ""]
    done = ["\x1b[2m• \x1b[0mdone again.", "", "\x1b[2m  Worked for 1s • 4:05 AM\x1b[0m", ""]
    for name, read in CODEX_READS.items():
        working = [read(x) for x in [*banner, *turn, *spinner, *box]]
        assert ade_common.draft(working) == "", name
        if name != "no_ghost":  # that read drops dim text, the whole "Working" row with it: it only reads the draft
            assert ade_common.screen_state(working)["state"] == "working", name
        finished = [read(x) for x in [*banner, *turn, *done, *box]]
        rows = [x for x in finished if x.strip()]
        assert rows[ade_common.footer_start(rows) - 1].startswith("›"), (name, rows[ade_common.footer_start(rows):])
        assert ade_common.draft(finished) == "" and ade_common.screen_state(finished)["state"] == "finished", name
    seen, ws = _claude_overlay([*banner, *turn, *done, *box])
    assert seen["state"] == "finished" and seen["idle_prompt"] is True and ws["next"]["owner"] == "greenlight", (seen, ws)


AGY_REAL_TRUST = """\
Accessing workspace:

/work/widgets.mr-42

Do you trust the contents of this project?

Antigravity CLI requires permission to read, edit, and execute files here.

> Yes, I trust this folder
  No, exit

  ↑/↓ Navigate · enter Confirm
[Gemini 4 Neon ⚡high] ░░░░░░░░░░ 0% | 🖥 Mac | 📁 widgets.mr-42 (mr-42) | ✏️ +0 -0
""".splitlines()

AGY_REAL_TRUST_NO = """\
Accessing workspace:

/work/widgets.mr-42

Do you trust the contents of this project?

Antigravity CLI requires permission to read, edit, and execute files here.

  Yes, I trust this folder
> No, exit

  ↑/↓ Navigate · enter Confirm
[Gemini 4 Neon ⚡high] ░░░░░░░░░░ 0% | 🖥 Mac | 📁 widgets.mr-42 (mr-42) | ✏️ +0 -0
""".splitlines()

CODEX_REAL_TRUST = """\
  Folder access
  /work/widgets.mr-42

  Trust this folder? Codex can read, edit, and run files here, subject to your permission settings. Folder settings
  can run code automatically, even without a model request. Continue only if you trust these files. Your trust
  decision will be saved.

› 1. Trust and continue
  2. Back to Agent Command Center

  enter continue · esc back
""".splitlines()


# Claude Code 2.1.339 in a linked worktree (every Greenlight workspace), captured live at 80 columns: no numbers, and the
# yes option names the repository. Codex 0.174's in the same worktree adds a note above its question.
CLAUDE_REAL_WT_TRUST = """\
────────────────────────────────────────────────────────────────────────────────
 Accessing workspace:

 /work/wt-feat

 Quick safety check: Is this a project you created or one you trust? (Like your
 own code, a well-known open source project, or work from your team). If not,
 take a moment to review what's in this folder first.

 Claude Code'll be able to read, edit, and execute files here.

 Security guide

 This folder is part of the repository at:
 /work/repo
 Saying yes trusts that whole repository, including anything added there later,
 and its settings can run commands.

 ❯ No, exit
   Yes, I trust this folder and its repository

 Enter to confirm · Esc to cancel
""".splitlines()

# Claude Code 2.1.357 in a linked worktree, captured live at 80 columns: reworded, and the options say "repository"
CLAUDE_REAL_REPO_TRUST = """\
────────────────────────────────────────────────────────────────────────────────
 Trust this repository?

 /work/repo
 Opened from /work/wt-feat

 Files here can run code without asking. Learn more

 ❯ No, exit
   Yes, I trust this repository

 enter to confirm · esc to cancel
""".splitlines()

# Gemini CLI 0.72.1 in a linked worktree, captured live through ade_basement.launch: its question is word for word Claude's
GEMINI_REAL_WT_TRUST = """\
 ╭────────────────────────────────────────────────────────────────────────────────────────────────╮
 │                                                                                                │
 │ Do you trust the files in this folder?                                                         │
 │                                                                                                │
 │ Trusting a folder allows Gemini CLI to load its local configurations, including custom         │
 │ commands, hooks, MCP servers, agent skills, and settings. These configurations could execute   │
 │ code on your behalf or change the behavior of the CLI.                                         │
 │                                                                                                │
 │                                                                                                │
 │ ● 1. Trust folder (wt-feat)                                                                    │
 │   2. Trust parent folder (trees)                                                               │
 │   3. Don't trust                                                                               │
 │                                                                                                │
 ╰────────────────────────────────────────────────────────────────────────────────────────────────╯
""".splitlines()

CODEX_REAL_WT_TRUST = """\
  Folder access
  /work/wt-feat

  Note: You’re in a subdirectory of a Git project. Trusting will apply to the
  repository root:
  /work/repo

  Trust this folder? Codex can read, edit, and run files here, subject to your
  permission settings. Folder settings can run code automatically, even
  without a model request. Continue only if you trust these files. Your trust
  decision will be saved.

› 1. Trust and continue
  2. Back to Agent Command Center

  enter continue · esc back · ⌃c quit
""".splitlines()


def test_worktree_trust_prompts_read_as_trust_never_a_draft():
    """The trust dialogs a workspace's agent meets (a linked worktree's): a trust ask, never an unsent draft (the
    board would call the agent done, and a chat's text + Enter would pick the dialog's default)."""
    claude = {"agent": "claude", "kind": "trust", "text": "Quick safety check: Is this a project you created or one you trust?", "cmd": ""}
    repo = {**claude, "text": "Trust this repository?"}
    yes, repo_yes = ([x.replace("❯ No", "  No").replace("  Yes, I", "❯ Yes, I") for x in s] for s in (CLAUDE_REAL_WT_TRUST, CLAUDE_REAL_REPO_TRUST))
    for screen, ask in ((CLAUDE_REAL_WT_TRUST, claude), (yes, claude), (CLAUDE_REAL_REPO_TRUST, repo), (repo_yes, repo),
                        (CODEX_REAL_WT_TRUST, {"agent": "codex", "kind": "trust", "text": "Trust this folder?", "cmd": ""})):
        assert ade_common.prompt_ask(screen) == ask, (screen[-3], ade_common.prompt_ask(screen))
        assert ade_common.draft(screen) == "", ade_common.draft(screen)
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"  # ask_user and answer: the dash trust test's loops


# Claude Code 2.1.358's first-run setup screens, captured live (the last three at 60 columns; the art under the banner is cut)
CLAUDE_SETUP_SCREENS = [f"Welcome to Claude Code v2.1.358\n......................\n     *              █████▓▓░\n.......█ █   █ █......\n\n{x}".splitlines() for x in ("""\
 Let's get started.

 Choose the text style that looks best with your terminal
 To change this later, run /theme

 ❯ ✔ Auto (match terminal)
     Dark mode
     Light mode

 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hello, World!");
  2 +  console.log("Hello, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 ↑/↓ to navigate · enter to continue · ctrl+t to disable highlighting
""", """\
 Security notes:

 1. Claude can make mistakes.
    You're responsible for Claude's actions and should always
    review them, especially when running code.

 2. Due to prompt injection risks, only use it with code you trust
    Learn more: https://code.claude.com/docs/en/security

 Press Enter to continue
""", """\
 Claude Code can be used with your Claude subscription or
 billed based on API usage through your Console account.

 Select login method:

 ❯ 1. Claude account with subscription · Individual, Team,
      or Enterprise

   2. Anthropic Console account · API usage billing

   3. 3rd-party platform · Bedrock, Microsoft Foundry,
      Google Vertex AI
""", """\
 Browser didn't open? Use the URL below to sign in (c to
 copy)

https://example.com/authorize

 Paste code here if prompted
 >

 esc to go back
""", """\
 ✔ Login successful. Press Enter to continue
""")]


def test_claude_setup_screens_wait_on_the_user():
    """A first launch of Claude stops on its own setup (#852). The board read the style menu as an unsent draft and the
    others as a finished turn, so the agent looked idle and its task never ran."""
    ask = {"agent": "claude", "kind": "trust", "text": ade_common.SETUP_TEXT, "cmd": ""}
    for screen in CLAUDE_SETUP_SCREENS:
        assert ade_common.prompt_ask(screen) == ask, screen[5:8]
        assert ade_common.draft(screen) == "", ade_common.draft(screen)
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
        assert ade_basement.state("host.local", screen, "claude") == "waiting"  # its pane title is still the host's name


# Claude Code 2.1.358's first-run theme picker in desktop-sized panes (30-35 rows, where its tall ASCII mascot pushes
# "Welcome to Claude Code v2.1.358" off the top) and in short/narrow panes (12-18 rows or 40 cols), captured live.
CLAUDE_THEME_NO_BANNER_100X30 = """\
 *                                 ░░░░
                                 ░░░░░░░░
                               ░░░░░░░░░░░░░░░░
       █████████                                        *
      ██▄█████▄██                        *
       █████████      *
.......█ █   █ █..........................................

 Let's get started.

 Choose the text style that looks best with your terminal
 To change this later, run /theme

 ❯ ✔ Auto (match terminal)
     Dark mode
     Light mode
     Dark mode (colorblind-friendly)
     Light mode (colorblind-friendly)
     Dark mode (ANSI colors only)
     Light mode (ANSI colors only)

 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hello, World!");
  2 +  console.log("Hello, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 ↑/↓ to navigate · enter to continue · ctrl+t to disable highlighting
""".splitlines()

CLAUDE_THEME_NO_BANNER_40X24 = """\
 Let's get started.

 Choose the text style that looks best
 with your terminal
 To change this later, run /theme

 ❯ ✔ Auto (match terminal)
     Dark mode
     Light mode
     Dark mode (colorblind-friendly)
     Light mode (colorblind-friendly)
     Dark mode (ANSI colors only)
     Light mode (ANSI colors only)

 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hello, World!");
  2 +  console.log("Hello, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 enter to continue · ctrl+t to disable
 highlighting
""".splitlines()

CLAUDE_THEME_NO_BANNER_80X12 = """\
 To change this later, run /theme

 ❯ ✔ Auto (match terminal)

 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hello, World!");
  2 +  console.log("Hello, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 ↑/↓ to navigate · enter to continue · ctrl+t to disable highlighting
""".splitlines()

# Live Claude Code 2.1.358 captures in narrow/short panes: headings wrap at 26 and 32 cols, and at 26x12 (or 20x12,
# or with tput smcup) only the diff preview and wrapped footer stay on screen.
CLAUDE_THEME_26X30 = """\
 Let's get started.

 Choose the text style
 that looks best with
 your terminal
 To change this later,
 run /theme

 ❯ ✔ Auto (match termina…
     Dark mode
     Light mode
     Dark mode (colorbli…
     Light mode (colorbl…
     Dark mode (ANSI col…
     Light mode (ANSI co…

 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hel
    -lo, World!");
  2 +  console.log("Hel
    +lo, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 enter to continue ·
 ctrl+t to disable
 highlighting
""".splitlines()

CLAUDE_THEME_32X30 = """\
Welcome to Claude Code v2.1.358

 Let's get started.

 Choose the text style that
 looks best with your terminal
 To change this later, run
 /theme

 ❯ ✔ Auto (match terminal)
     Dark mode
     Light mode
     Dark mode (colorblind-fri…
     Light mode (colorblind-fr…
     Dark mode (ANSI colors on…
     Light mode (ANSI colors o…

 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hello, Wo
    -rld!");
  2 +  console.log("Hello, Cl
    +aude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌

 enter to continue · ctrl+t to
 disable highlighting
""".splitlines()

CLAUDE_THEME_26X12 = """\
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hel
    -lo, World!");
  2 +  console.log("Hel
    +lo, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 enter to continue ·
 ctrl+t to disable
 highlighting
""".splitlines()

CLAUDE_THEME_26X12_CTRL_T = """\
  1  function greet()
     {
  2 -  console.log("Hel
    -lo, World!");
  2 +  console.log("Hel
    +lo, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 enter to continue ·
 ctrl+t to enable
 highlighting
""".splitlines()

CLAUDE_THEME_20X12 = """\
    -g("Hello, Wo
    -rld!");
  2 +  console.lo
    +g("Hello, Cl
    +aude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
 enter to continue
 · ctrl+t to
 disable
 highlighting
""".splitlines()


def test_claude_theme_setup_without_top_banner_waits_on_the_user():
    """In 30-35 row panes Claude draws its mascot and scrolls 'Welcome to Claude Code v...' off the top; short and narrow
    panes do the same (and at 26/32 cols both headings wrap; at 26x12 only preview + footer remain). Without recognizing
    these shapes, '❯ ✔ Auto (match terminal)' looked like an unsent draft and Basement reported done instead of waiting."""
    ask = {"agent": "claude", "kind": "trust", "text": ade_common.SETUP_TEXT, "cmd": ""}
    dark_picked = [
        " ❯   Dark mode" if x == "     Dark mode" else x.replace(" ❯ ✔ Auto", "   ✔ Auto")
        for x in CLAUDE_THEME_NO_BANNER_100X30
    ]
    ctrl_t_off = [x.replace("disable highlighting", "enable highlighting") for x in CLAUDE_THEME_NO_BANNER_100X30]
    tall_35 = ["   ░░░░░░░░░░░░░░░░░░░    *                ██▓░░      ▓", "                                             ░▓▓███▓▓░",
               *CLAUDE_THEME_NO_BANNER_100X30]
    ansi = [
        x.replace("Choose", "\x1b[1mChoose\x1b[0m").replace("❯", "\x1b[38;5;153m❯\x1b[39m")
        for x in CLAUDE_THEME_NO_BANNER_100X30
    ]
    short_18_bottom = [
        " Choose the text style that looks best with your terminal",
        " To change this later, run /theme", "",
        "   ↑ 2 more", "     Light mode", " ❯   Light mode (ANSI colors only)", "",
        *CLAUDE_THEME_NO_BANNER_80X12[-7:],
    ]
    wrapped_banner_26 = [*(str(i) for i in range(4, 51)), "Welcome to Claude Code", "v2.1.358", "", *CLAUDE_THEME_26X30]
    smcup_26x12 = [*(str(i) for i in range(1, 40)), *CLAUDE_THEME_26X12]
    # Wrap right at the space after "Hello," (28-col diff split)
    space_split_28 = [
        " ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌",
        '  1  function greet() {',
        '  2 -  console.log("Hello,',
        '    -World!");',
        '  2 +  console.log("Hello,',
        '    +Claude!");',
        "  3  }",
        " ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌",
        " enter to continue · ctrl+t",
        " to disable highlighting",
    ]
    for screen in (CLAUDE_THEME_NO_BANNER_100X30, tall_35, dark_picked, ctrl_t_off, ansi,
                   CLAUDE_THEME_NO_BANNER_40X24, short_18_bottom, CLAUDE_THEME_NO_BANNER_80X12,
                   CLAUDE_THEME_26X30, CLAUDE_THEME_32X30, CLAUDE_THEME_32X30[1:],
                   CLAUDE_THEME_26X12, CLAUDE_THEME_26X12_CTRL_T, CLAUDE_THEME_20X12,
                   wrapped_banner_26, smcup_26x12, space_split_28):
        assert ade_common.claude_setup(screen), screen[:4]
        assert ade_common.first_run(screen) == ("claude", ade_common.SETUP_TEXT)
        assert ade_common.prompt_ask(screen) == ask
        assert ade_common.draft(screen) == ""
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
        assert ade_basement.state("host.local", screen, "claude") == "waiting"
    # On ANSI-only themes, Claude wraps the subtitle, preview line numbers and footer in SGR dim (\x1b[2m);
    # ade_basement.read() strips dim via plain(x, ghost=False) and passes the raw -e lines as capture=.
    for base in (CLAUDE_THEME_NO_BANNER_100X30, CLAUDE_THEME_NO_BANNER_80X12, CLAUDE_THEME_26X30, CLAUDE_THEME_26X12):
        dim_raw = [
            f" \x1b[2m\x1b[37m{x.lstrip()}\x1b[0m"
            if any(k in x for k in ("/theme", "To change", "enter to continue", "ctrl+t", "highlighting", "3  }"))
            else x
            for x in base
        ]
        no_ghost = [ade_common.plain(x, ghost=False) for x in dim_raw]
        assert ade_common.draft(no_ghost, capture=dim_raw) == ""


def test_the_scan_sees_claude_theme_picker_in_narrow_and_short_panes():
    """Real tmux: 26x12 after seq 1 50 (normal and alternate screen), 26x30 and 32x30 read waiting on both
    Basement and greenlight.screen, while pasted theme text in a signed-in composer stays an unsent draft."""
    if not shutil.which("tmux"):
        import pytest
        pytest.skip("tmux not installed")
    sock = f"gl-test-claude-theme-{os.getpid()}-{secrets.token_hex(4)}"
    seq50 = [str(i) for i in range(1, 51)]
    hist_26x12 = [*seq50, "Welcome to Claude Code", "v2.1.358", "", *CLAUDE_THEME_26X30]
    pasted_claude = ["─" * 26, "❯ check this:", *CLAUDE_THEME_26X12, "─" * 26, "  ? for shortcuts"]
    pasted_codex = ["› Why does this appear?", *(f"  {x}" for x in CLAUDE_THEME_20X12), "", "  gpt-6-luna · ~/app"]
    cases = {
        "n26x12": (26, 12, "\n".join(hist_26x12)),
        "alt26x12": (26, 12, "\n".join([*seq50, "\x1b[?1049h\x1b[H" + CLAUDE_THEME_26X12[0], *CLAUDE_THEME_26X12[1:]])),
        "alt_prompt": (26, 12, "\n".join(["❯ claude", *seq50[:35], "\x1b[?1049h\x1b[H" + CLAUDE_THEME_26X12[0], *CLAUDE_THEME_26X12[1:]])),
        "alt_codex": (26, 12, "\n".join(["Welcome to Codex,", "❯ claude", *seq50[:25], "\x1b[?1049h\x1b[H" + CLAUDE_THEME_26X12[0], *CLAUDE_THEME_26X12[1:]])),
        "alt_stale_head": (26, 12, "\n".join([" To change this later,", " run /theme", *seq50[:25], "\x1b[?1049h\x1b[H" + CLAUDE_THEME_26X12[0], *CLAUDE_THEME_26X12[1:]])),
        "n26x30": (26, 30, "\n".join(["Welcome to Claude Code", "v2.1.358", "", *CLAUDE_THEME_26X30])),
        "n32x30": (32, 30, "\n".join(CLAUDE_THEME_32X30)),
        "paste_claude": (26, 12, "\n".join(pasted_claude)),
        "paste_codex": (26, 12, "\n".join(pasted_codex)),
    }
    show = "import sys,time;sys.stdout.write(sys.argv[1]);sys.stdout.flush();time.sleep(600)"

    def run_case(name, last, agent="claude"):
        cols, rows, payload = cases[name]
        win, pane = ade_basement.tmux(
            "new-session", "-d", "-s", name, "-x", str(cols), "-y", str(rows),
            "-P", "-F", "#{window_id}:#{pane_id}", sys.executable, "-c", show, payload,
        ).strip().split(":")
        deadline = time.monotonic() + 10
        while last not in "\n".join(ade_basement.screen(pane)):
            assert time.monotonic() < deadline, f"{name}: pane never drew {last!r}"
            time.sleep(0.05)
        vis = ade_basement.screen(pane)
        b_state = ade_basement.state("host.local", vis, agent)
        read = ade_basement.read(pane, 60)["terminal"]
        ws = {"id": "w", "agent": {"type": agent, "state": b_state or "done", "pane_key": f"{win}:{pane}"}}
        g_state = greenlight.screen(ws, {"w": [{"handle": pane, "tabId": win, "leafId": pane}]})
        return b_state, read, g_state["state"], ws["agent"].get("asking")

    try:
        with mock.patch.object(ade_basement, "TMUX_SOCKET", sock), mock.patch.object(greenlight, "orca", ade_basement.call):
            for name in ("n26x12", "alt26x12", "alt_prompt", "alt_codex", "alt_stale_head", "n26x30", "n32x30"):
                b_state, read, g_state, asking = run_case(name, "highlighting")
                assert b_state == "waiting", f"{name}: basement={b_state}"
                assert g_state == "waiting_for_user", f"{name}: g_state={g_state}"
                assert asking and asking["text"] == ade_common.SETUP_TEXT, f"{name}: asking={asking}"
                assert read["draft"] == "", f"{name}: draft={read['draft']!r}"
            b_state, read, g_state, asking = run_case("paste_claude", "? for shortcuts", agent="claude")
            assert b_state == "done" and g_state == "unsent_draft" and not asking
            assert read["draft"].startswith("check this:")
            b_state, read, g_state, asking = run_case("paste_codex", "gpt-6-luna", agent="codex")
            assert b_state == "done" and g_state == "unsent_draft" and not asking
            assert read["draft"].startswith("Why does this appear?")
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=10, check=False)


# Codex 0.180.0 with nobody signed in, captured live
CODEX_SIGN_IN = """\
  Welcome to Codex, OpenAI's command-line coding agent

  Choose how you want to use Codex.

> 1. Sign in with ChatGPT
     Usage included with Plus, Pro, Business, and Enterprise plans

  2. Sign in with Device Code
     Sign in from another device with a one-time code

  3. Sign in another way
     Use an API key or another provider

  Press enter to continue
""".splitlines()


# Gemini 0.74.1 with nobody signed in, captured live (its box narrowed)
GEMINI_SIGN_IN = """\
⚠  Warning: True color (24-bit) support not detected. Using a terminal with true color enabled will result in
a better visual experience.
╭────────────────────────────────────────────────────────────────────────────╮
│                                                                            │
│ ? Get started                                                              │
│                                                                            │
│ How would you like to authenticate for this project?                       │
│                                                                            │
│ ● 1. Sign in with Google                                                   │
│ 2. Use Gemini API Key                                                      │
│ 3. Vertex AI                                                               │
│                                                                            │
│ No authentication method selected.                                         │
│                                                                            │
│ (Use Enter to select)                                                      │
│                                                                            │
│ Terms of Services and Privacy Notice for Gemini CLI                        │
│                                                                            │
│ https://geminicli.com/docs/resources/tos-privacy/                          │
│                                                                            │
╰────────────────────────────────────────────────────────────────────────────╯
""".splitlines()


def test_gemini_sign_in_menu_waits_on_the_user():
    """The same for Gemini: Enter there picks "Sign in with Google"."""
    end = ("(Use Enter to", "select)", "", "Terms of Services", "and Privacy Notice", "for Gemini CLI", "",
           "https://geminicli.co", "m/docs/resources/tos", "-privacy/", "")  # as a 26-column pane wraps it
    wrapped = [*GEMINI_SIGN_IN[:-7], *(f"│   {x:<20} │" for x in end), GEMINI_SIGN_IN[-1]]
    second = [x.replace("● 1.", "1.").replace("│ 2.", "│ ● 2.") for x in GEMINI_SIGN_IN]
    short = [GEMINI_SIGN_IN[-n:] for n in (18, 12, 8)]  # a short pane shows the end of the box, without its top border
    for screen in (GEMINI_SIGN_IN, wrapped, second, *short):
        assert ade_common.prompt_ask(screen) == {"agent": "gemini", "kind": "trust", "text": ade_common.GEMINI_SETUP_TEXT, "cmd": ""}
        assert ade_common.draft(screen) == ""
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
        assert ade_basement.state("host.local", screen, "gemini") == "waiting"
    assert ade_common.draft(["✦ ok", "", " > /auth", "", *GEMINI_SIGN_IN[2:]]) == ""  # /auth opens it under the session


# Live 0.74.1 screens after `seq 1 50`. Its alternate screen cuts the end of the menu, the normal one cuts the top.
GEMINI_CUT_80X12 = """\

╭──────────────────────────────────────────────────────────────────────────────╮
│                                                                              │
│ ? Get started                                                                │
│                                                                              │
│   How would you like to authenticate for this project?                       │
│                                                                              │
│   ● 1. Sign in with Google                                                   │
│     2. Use Gemini API Key                                                    │
│     3. Vertex AI                                                             │
│                                                                              │
│   No authentication method selected.                                         │
""".splitlines()
GEMINI_CUT_26X12 = """\

╭────────────────────────╮
│                        │
│ ? Get started          │
│                        │
│   How would you like   │
│   to authenticate for  │
│   this project?        │
│                        │
│   ● 1. Sign in with G… │
│     2. Use Gemini API… │
│     3. Vertex AI       │
""".splitlines()
GEMINI_END_26X12 = """\
│   select)              │
│                        │
│   Terms of Services    │
│   and Privacy Notice   │
│   for Gemini CLI       │
│                        │
│   https://geminicli.co │
│   m/docs/resources/tos │
│   -privacy/            │
│                        │
╰────────────────────────╯

""".splitlines()
# Live 0.74.1 at 26x12 (alt buffer, TERM=tmux-256color, COLORTERM unset): color warning pushes sign-in text offscreen.
GEMINI_WARN_26X12 = """\

⚠  Warning: True color
   (24-bit) support not
   detected. Using a
   terminal with true
   color enabled will
   result in a better
   visual experience.


╭────────────────────────╮
│                        │
""".splitlines()
# Live 0.74.1 folder trust screens in short panes (noalt 80x12 / 26x12 after `seq 1 50`, and alt 26x12 / warned).
GEMINI_TRUST_NOALT_80X12 = """\
 │ These configurations could execute code on your behalf or change the       │
 │ ... last 2 lines hidden (Ctrl+O to show) ...                               │
 │                                                                            │
 │ ● 1. Trust folder (untrusted-folder)                                       │
 │   2. Trust parent folder (repro-trust)                                     │
 │   3. Don't trust                                                           │
 │                                                                            │
 ╰────────────────────────────────────────────────────────────────────────────╯
   Press Ctrl+O to show more lines
""".splitlines()
GEMINI_TRUST_NOALT_26X12 = """\
 │ load its local       │
 │ ... last 11 lines h… │
 │                      │
 │ ● 1. Trust folder (… │
 │   2. Trust parent f… │
 │   3. Don't trust     │
 │                      │
 ╰──────────────────────╯
   Press Ctrl+O to sho…
""".splitlines()
GEMINI_TRUST_ALT_26X12 = """\

 ╭──────────────────────╮
 │ Do you trust the     │
 │ files in this        │
 │ folder?              │
 │                      │
 │ Trusting a folder   █│
 │ allows Gemini CLI    │
 │ to load its local    │
 │ configurations,      │
 │                      │
 │ ● 1. Trust folder (… │
""".splitlines()
GEMINI_TRUST_WARN_26X12 = """\

⚠  Warning: True color
   (24-bit) support not
   detected. Using a
   terminal with true
   color enabled will
   result in a better
   visual experience.


 ╭──────────────────────╮
 │ Do you trust the     │
""".splitlines()
GEMINI_TRUST_WARN_80X12 = """\

⚠  Warning: True color (24-bit) support not detected. Using a terminal with true
   color enabled will result in a better visual experience.


 ╭────────────────────────────────────────────────────────────────────────────╮
 │ Do you trust the files in this folder?                                     │
 │                                                                            │
 │ including custom commands, hooks, MCP servers, agent skills, and           │
 │ settings. These configurations could execute code on your behalf or       █│
 │ change the behavior of the CLI.                                           █│
 │                                                                           █│
""".splitlines()


def test_gemini_sign_in_menu_cut_by_a_short_pane_waits_on_the_user():
    """Neither half has the other's words, and each read as a finished turn."""
    warned = ["", "⚠  Warning: True color (24-bit) support not detected. Using a terminal with true", "   color enabled will result in a better visual experience.",
              "", *GEMINI_CUT_80X12[:9]]
    history = ["49", "50", "", " Gemini CLI v0.74.1", "4. Be specific for the", "best results"]  # the scan reads 60 lines back
    seq_history = [str(i) for i in range(1, 51)]
    for screen in (GEMINI_CUT_80X12, GEMINI_CUT_80X12[:6], warned, warned[:8], GEMINI_CUT_26X12, GEMINI_CUT_26X12[:8],
                   GEMINI_END_26X12, GEMINI_END_26X12[4:], [*history, *GEMINI_END_26X12], GEMINI_WARN_26X12, GEMINI_WARN_26X12[:-1],
                   [*seq_history, *GEMINI_WARN_26X12], [*seq_history, *GEMINI_WARN_26X12[:-1]]):
        assert ade_common.prompt_ask(screen) == {"agent": "gemini", "kind": "trust", "text": ade_common.GEMINI_SETUP_TEXT, "cmd": ""}
        assert ade_common.draft(screen) == ""
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
        assert ade_basement.state("◇  Ready (repo)", screen, "node") == "waiting"
        assert ade_basement.state("host.local", screen, "gemini") == "waiting"


def test_gemini_trust_menu_clipped_in_short_panes_waits_on_the_user():
    """Real 0.74.1 short-pane trust captures (80x12/26x12 noalt, 26x12 alt wrapped, and color-warned) stay waiting."""
    opt2 = [x.replace("● 1.", "  1.").replace("  2.", "● 2.") for x in GEMINI_TRUST_NOALT_26X12]
    opt3 = [x.replace("● 1.", "  1.").replace("  3.", "● 3.") for x in GEMINI_TRUST_NOALT_80X12]
    two_opt = [x for x in GEMINI_TRUST_NOALT_80X12 if "Trust parent" not in x]
    two_opt = [x.replace("3. Don't trust", "2. Don't trust") for x in two_opt]
    seq_history = [str(i) for i in range(1, 51)]
    for screen in (
        GEMINI_TRUST_NOALT_80X12,
        GEMINI_TRUST_NOALT_26X12,
        GEMINI_TRUST_ALT_26X12,
        [*seq_history, "> old shell prompt", *GEMINI_TRUST_ALT_26X12],
        GEMINI_TRUST_WARN_26X12,
        GEMINI_TRUST_WARN_26X12[:-1],
        [*seq_history, *GEMINI_TRUST_WARN_26X12],
        [*seq_history, *GEMINI_TRUST_WARN_26X12[:-1]],
        GEMINI_TRUST_WARN_80X12,
        [*seq_history, *GEMINI_TRUST_WARN_80X12],
        opt2,
        opt3,
        two_opt,
    ):
        assert ade_common.prompt_ask(screen) == {
            "agent": "gemini",
            "kind": "trust",
            "text": "Do you trust the files in this folder?",
            "cmd": "",
        }
        assert ade_common.draft(screen) == ""
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
        assert ade_basement.state("◇  Ready (untrusted-folder)", screen, "node") == "waiting"
    # All three tmux color-compatibility startup warnings keep clipped sign-in/trust boxes waiting and idle panes done.
    for warn_lines in (
        ["⚠  Warning: 256-color", "   support not detected.", "   Using a terminal..."],
        ["⚠  Warning: Limited", "   color support detected", "   (TERM=screen)."],
    ):
        for prefix in ([], seq_history):
            signin_box = [*prefix, *warn_lines, "", "╭────────────────────────╮", "│                        │"]
            trust_box = [*prefix, *warn_lines, "", " ╭──────────────────────╮", " │ Do you trust the     │"]
            assert ade_common.prompt_ask(signin_box) == {"agent": "gemini", "kind": "trust", "text": ade_common.GEMINI_SETUP_TEXT, "cmd": ""}
            assert ade_common.prompt_ask(trust_box) == {"agent": "gemini", "kind": "trust", "text": "Do you trust the files in this folder?", "cmd": ""}
            assert ade_common.prompt_ask([*prefix, *warn_lines]) is None
            assert ade_basement.state("◇  Ready (trusted-folder)", [*prefix, *warn_lines], "node") == "done"


def test_gemini_short_pane_negatives_stay_done():
    """Idle color-warned panes, init-error boxes, and quoted trust/sign-in boxes never falsely read as waiting."""
    seq_history = [str(i) for i in range(1, 51)]
    idle_warned = GEMINI_WARN_26X12[:-2]  # live 26x12 idle pane under color warning has no rounded box
    init_err = [*idle_warned, "╭────────────────────────╮", "│ Initialization Error:  │", "│ Invalid API key        │"]
    composer = ["─" * 80, " Shift+Tab to accept edits", "▄" * 80, " > fix the bug", "▀" * 80, " ~/proj     no sandbox     Auto"]
    for screen in (
        idle_warned,
        [*seq_history, *idle_warned],
        init_err,
        [*seq_history, *init_err],
        [*seq_history, *idle_warned, "✦ Done.", "╭────────────────────────╮", "│                        │"],
        [*GEMINI_TRUST_NOALT_80X12, *composer],
        [*GEMINI_TRUST_ALT_26X12, *composer],
        ["✦ It shows:", *(f"  {x}" for x in GEMINI_TRUST_NOALT_80X12 if x)],
        ["✦ It shows:", *(f"  {x}" for x in GEMINI_TRUST_ALT_26X12 if x)],
        [*seq_history, "✦ It shows:", *(f"  {x}" for x in GEMINI_TRUST_WARN_26X12 if x)],
        [*seq_history, "✦ It shows:", *(f"  {x}" for x in GEMINI_WARN_26X12 if x)],
        ["╭" + "─" * 40 + "╮", "│ Do you trust the files in this folder? │", "│ No radio menu here                     │", "╰" + "─" * 40 + "╯"],
        [r.replace("Do you trust the files in this folder?", "Which example should I show you next? ") for r in GEMINI_REAL_WT_TRUST],
        ["", "Press Ctrl+O to show more lines"],
        [" ╭──────────────────────╮", " │ Do you trust the     │", "   Press Ctrl+O to show more lines"],
    ):
        assert ade_common.gemini_trust(screen) == "", screen
        assert not ade_common.gemini_setup(screen), screen
        assert ade_common.prompt_ask(screen) is None, screen
        assert ade_basement.state("◇  Ready (trusted-folder)", screen, "node") == "done", screen


def test_wrapped_gemini_placeholder_is_not_an_unsent_draft():
    """A 26x12 (or narrower) idle Gemini composer wraps `Type your message or @path/to/file` across lines;
    it must read as an empty idle box, while real drafts and spinner/question overlays still work."""
    boxed_26 = [
        "╭────────────────────────╮",
        "│ > Type your message or │",
        "│   @path/to/file        │",
        "╰────────────────────────╯",
        " ~/proj  no sandbox  Auto",
    ]
    boxed_24 = [
        "╭──────────────────────╮",
        "│ > Type your message  │",
        "│   or @path/to/file   │",
        "╰──────────────────────╯",
    ]
    boxed_22 = [
        "╭────────────────────╮",
        "│ > Type your        │",
        "│   message or       │",
        "│   @path/to/file    │",
        "╰────────────────────╯",
    ]
    ruled_26 = [
        "─" * 26,
        " > Type your message or",
        "   @path/to/file",
        "─" * 26,
        " ~/proj  no sandbox  Auto",
    ]
    seq_history = [str(i) for i in range(1, 51)]
    for idle_box in (boxed_26, boxed_26[:3], boxed_24, boxed_22, ruled_26, [*seq_history, "✦ Done.", *boxed_26]):
        assert ade_common.draft(idle_box) == "", idle_box
        st = ade_common.screen_state(idle_box)
        assert st["state"] == "finished" and st.get("idle") is True, (idle_box, st)
        assert ade_basement.state("Gemini CLI (repo)", idle_box, "node") == "done"
        with mock.patch("decide.choice", return_value=_said("working")):
            assert ade_common.agent_state(idle_box, "gemini")["state"] == "finished"

    # A spinner, question, Choose: menu, or usage-limit menu above the wrapped placeholder still classifies properly.
    busy_26 = ["✦ Reading files", "⠼ Thinking (esc to cancel, 3s)", *boxed_26]
    assert ade_common.screen_state(busy_26)["state"] == "working"
    ask_26 = ["• Should I push?", *boxed_26]
    assert ade_common.screen_state(ask_26)["state"] == "waiting_for_user"
    choose_26 = ["Choose:", "1. Keep cache", "2. Drop cache", *boxed_26]
    assert ade_common.screen_state(choose_26)["state"] == "waiting_for_user"
    limit_26 = ["You've hit your usage limit", "1. Wait for limit to reset", "2. Switch to extra usage", *boxed_26]
    assert ade_common.screen_state(limit_26)["state"] == "rate_limited"

    # A prior `>` line (blockquote or shell prompt) directly above a wrapped Gemini composer keeps idle_prompt True.
    for prior_screen in (["> old shell prompt", *boxed_26], ["> old shell prompt", *ruled_26]):
        ws = {"id": "w", "agent": {"type": "gemini", "state": "done", "pane_key": "basement:%7"}}
        terms = {"w": [{"tabId": "basement", "leafId": "%7", "handle": "%7", "agentIdentity": "gemini", "lastOutputAt": 1}]}
        with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": prior_screen}}):
            seen = greenlight.screen(ws, terms)
        assert seen["state"] == "finished" and seen.get("idle_prompt") is True, (prior_screen, seen)

    # Real drafts (including extra spaces, multiline non-Gemini phrases, text added after placeholder lines,
    # or placeholder text quoted inside a draft) stay unsent_draft.
    for real_draft, expected_prefix in (
        (["╭────────────────────────╮", "│ > fix the bug          │", "│   and run tests        │", "╰────────────────────────╯"], "fix the bug\nand run tests"),
        (["╭────────────────────────╮", "│ > Type your message or │", "│   @path/to/file        │", "│   fix the bug          │", "╰────────────────────────╯"], "Type your message or\n@path/to/file\nfix the bug"),
        (["╭──────────────────────╮", "│ > Type your message  │", "│   and fix the bug    │", "╰──────────────────────╯"], "Type your message\nand fix the bug"),
        (["⏺ Done.", RULE, "❯ Please check:", "  > Type your message or", "    @path/to/file", *CLAUDE_FOOTER], "Please check:\n> Type your message or\n@path/to/file"),
        (["⏺ Done.", RULE, "❯ Ask  anything", *CLAUDE_FOOTER], "Ask  anything"),
        (["⏺ Done.", RULE, "❯ Ask", "  anything", *CLAUDE_FOOTER], "Ask\nanything"),
        (["⏺ Done.", RULE, '❯ Try "run', '  tests"', *CLAUDE_FOOTER], 'Try "run\ntests"'),
        (["⏺ Done.", RULE, "❯ Type your message or", "  @path/to/file", *CLAUDE_FOOTER], "Type your message or\n@path/to/file"),
        (["⏺ Done.", RULE, "❯ Auto mode: foo", "  bar (shift+tab to cycle)", *CLAUDE_FOOTER], "Auto mode: foo\nbar (shift+tab to cycle)"),
    ):
        assert ade_common.draft(real_draft) == expected_prefix, real_draft
        assert ade_common.screen_state(real_draft)["state"] == "unsent_draft", real_draft


def test_gemini_short_pane_scrollback_and_wrapped_placeholder_in_real_tmux():
    """Real 26x12 tmux panes after `seq 1 50` + alt screen: color-warned trust and sign-in report waiting_for_user with
    their ask through `ade_basement.read(..., 60)` and `greenlight.screen`, while an idle 26x12 Gemini pane with a
    wrapped placeholder reports finished with an empty draft."""
    if not shutil.which("tmux"):
        import pytest
        pytest.skip("tmux not installed")
    sock = f"gl-test-gemini-26x12-{os.getpid()}-{secrets.token_hex(4)}"
    history = [str(i) for i in range(1, 51)]
    idle_26x12 = [
        "✦ Done.",
        "",
        "╭────────────────────────╮",
        "│ > Type your message or │",
        "│   @path/to/file        │",
        "╰────────────────────────╯",
        " ~/proj  no sandbox  Auto",
    ]
    draft_26x12 = [
        "✦ Done.",
        "",
        "╭────────────────────────╮",
        "│ > fix the bug          │",
        "│   and run tests        │",
        "╰────────────────────────╯",
        " ~/proj  no sandbox  Auto",
    ]
    payloads = {
        "trust": ("\n".join(history) + "\n\x1b[?1049h\x1b[H\x1b[2J" + "\n".join(GEMINI_TRUST_WARN_26X12), "Do you trust the", "◇  Ready (repo)"),
        "signin": ("\n".join(history) + "\n\x1b[?1049h\x1b[H\x1b[2J" + "\n".join(GEMINI_WARN_26X12), "╭────────────────────────╮", "◇  Ready (repo)"),
        "idle": ("\n".join(history) + "\n\x1b[?1049h\x1b[H\x1b[2J" + "\n".join(idle_26x12), "@path/to/file", "Gemini CLI (repo)"),
        "draft": ("\n".join(history) + "\n\x1b[?1049h\x1b[H\x1b[2J" + "\n".join(draft_26x12), "and run tests", "Gemini CLI (repo)"),
    }
    show = "import sys,time;sys.stdout.write(sys.argv[1]);sys.stdout.flush();time.sleep(600)"

    def inspect_case(name: str):
        body, marker, title = payloads[name]
        win, pane_id = ade_basement.tmux(
            "new-session", "-d", "-s", name, "-x", "26", "-y", "12", "-P", "-F", "#{window_id}:#{pane_id}",
            sys.executable, "-c", show, body,
        ).strip().split(":")
        deadline = time.monotonic() + 10
        while marker not in "\n".join(ade_basement.screen(pane_id)):
            assert time.monotonic() < deadline, f"pane {name} never rendered {marker!r}"
            time.sleep(0.05)
        ws = {"id": "w", "agent": {"type": "gemini", "state": "done", "pane_key": f"{win}:{pane_id}"}}
        seen = greenlight.screen(ws, {"w": [{"handle": pane_id, "tabId": win, "leafId": pane_id, "agentIdentity": "gemini"}]})
        read = ade_basement.read(pane_id, 60)["terminal"]
        bstate = ade_basement.state(title, ade_basement.screen(pane_id), "node")
        return read, seen, ws["agent"].get("asking"), bstate

    try:
        with mock.patch.object(ade_basement, "TMUX_SOCKET", sock), mock.patch.object(greenlight, "orca", ade_basement.call):
            read, seen, asking, bstate = inspect_case("trust")
            assert "38" in read["tail"] and read["draft"] == ""
            assert bstate == "waiting" and seen["state"] == "waiting_for_user"
            assert asking == {"agent": "gemini", "kind": "trust", "text": "Do you trust the files in this folder?", "cmd": ""}

            read, seen, asking, bstate = inspect_case("signin")
            assert "38" in read["tail"] and read["draft"] == ""
            assert bstate == "waiting" and seen["state"] == "waiting_for_user"
            assert asking == {"agent": "gemini", "kind": "trust", "text": ade_common.GEMINI_SETUP_TEXT, "cmd": ""}

            read, seen, asking, bstate = inspect_case("idle")
            assert read["draft"] == ""
            assert bstate == "done" and seen["state"] == "finished" and seen.get("idle_prompt") is True and not asking

            read, seen, asking, bstate = inspect_case("draft")
            assert read["draft"] == "fix the bug\nand run tests"
            assert seen["state"] == "unsent_draft" and not asking
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=10, check=False)


def test_half_of_gemini_sign_in_menu_in_a_session_is_not_the_menu():
    composer = ["─" * 80, " Shift+Tab to accept edits", "▄" * 80, " > fix the bug", "▀" * 80, " ~/proj     no sandbox     Auto"]
    side = "│" + " " * 78 + "│"
    for half in (GEMINI_CUT_80X12, GEMINI_CUT_26X12, GEMINI_END_26X12):
        assert not ade_common.gemini_setup([*half, *composer])  # under it
        assert not ade_common.gemini_setup(["✦ It shows:", *(f"  {x}" for x in half if x and not x.startswith("╰"))])  # a reply being written
        nested = ["╭" + "─" * 78 + "╮", "│ ? Shell  cat menu.txt", side, *(f"│ {x} │" for x in half if x)]
        assert not ade_common.gemini_setup(nested)  # an approval, cut the same way
        assert not ade_common.gemini_setup([*nested, "│ Allow execution of [Shell]?", "│ ● 1. Allow once", "╰" + "─" * 78 + "╯"])
    other = ["╭" + "─" * 78 + "╮", side, "│ ? Get started with the release", side, "│ How would you like to ship it?"]
    assert not ade_common.gemini_setup(other) and not ade_common.gemini_setup(other[:2])
    notice = ["╭" + "─" * 60 + "╮", "│ Terms of Services and Privacy Notice for Gemini CLI", "│ https://geminicli.com/docs/", "╰" + "─" * 60 + "╯"]
    assert not ade_common.gemini_setup(notice)  # the whole box is there, without the menu


def test_gemini_sign_in_words_in_a_session_are_not_the_menu():
    """A session may quote the menu above its input box, or its question in a command it asks to run."""
    box = ["╭" + "─" * 40 + "╮", "│ > fix the bug" + " " * 26 + "│", "╰" + "─" * 40 + "╯"]
    ruled = ["✦ That is the sign-in menu.", "─" * 70, " > fix the bug", "─" * 70, "~/app   no sandbox   gemini-3-pro"]
    for under in (box, ruled):
        quoted = [*GEMINI_SIGN_IN, *under]
        assert not ade_common.gemini_setup(quoted) and ade_common.draft(quoted) == "fix the bug"
    approval = """\
╭──────────────────────────────────────────────────────────────────────────────────────────────╮
│ ? Shell  touch x; grep -rn 'How would you like to authenticate for this project?' scripts    │
│ ╭──────────────────────────────────────────────────────────────────────────────────────────╮ │
│ │ touch x; grep -rn 'How would you like to authenticate for this project?' scripts         │ │
│ ╰──────────────────────────────────────────────────────────────────────────────────────────╯ │
│ Allow execution of [Shell]?                                                                  │
│                                                                                              │
│ ● 1. Allow once                                                                              │
│   2. Allow for this session                                                                  │
│   3. No, suggest changes (esc)                                                               │
╰──────────────────────────────────────────────────────────────────────────────────────────────╯
""".splitlines()  # captured live from 0.74.1, narrowed
    both = "rg '(Use Enter to select) Terms of Services and Privacy Notice for Gemini CLI https://geminicli.com/'"
    for screen in (approval, [*approval[:3], f"│ │ {both} │ │", *approval[4:]], [*approval[:3], *GEMINI_SIGN_IN, *approval[4:]]):
        assert ade_common.prompt_ask(screen)["kind"] == "command"


def test_codex_sign_in_menu_waits_on_the_user():
    """Read as a finished turn, its agent looked idle, and a message sent to it pressed Enter on "Sign in with ChatGPT"."""
    dim = [x.replace("> 1. ", "\x1b[2m\x1b[38;5;6m> 1. \x1b[0m\x1b[38;5;6m") for x in CODEX_SIGN_IN]  # as tmux captures it with -e
    read = [ade_common.screen_line(x) for x in dim]
    assert "Sign in with ChatGPT" in read  # the scan's read of the pane drops dim text on an input row
    second = [x.replace("> 1.", "  1.").replace("  2.", "> 2.") for x in CODEX_SIGN_IN]
    failed = [*CODEX_SIGN_IN, "", "  failed to start login server: Address already in use"]
    narrow = ["  Welcome to Codex,", "OpenAI's command-line", "coding agent", *CODEX_SIGN_IN[1:]]
    short = [x for x in CODEX_SIGN_IN if x and not x.startswith("     ")][:5]  # a short pane drops the descriptions, then the end
    for screen in (CODEX_SIGN_IN, read, second, failed, narrow, short):
        assert ade_common.prompt_ask(screen) == {"agent": "codex", "kind": "trust", "text": ade_common.CODEX_SETUP_TEXT, "cmd": ""}
        assert ade_common.draft(screen) == ""
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
        assert ade_basement.state("host.local", screen, "codex") == "waiting"


def test_codex_sign_in_words_in_a_session_are_not_the_menu():
    quote = ["  └ # saved screen", *(f"    {x}" for x in CODEX_SIGN_IN)]
    codex = ["• Ran cat signin.txt", *quote, "", "› fix the bug", "", "  gpt-6-luna · ~/app"]
    claude = ["⏺ Bash(cat signin.txt)", *quote, "", "─" * 60, "❯ fix the bug", "─" * 60, "  ? for shortcuts"]
    for screen in (codex, claude):
        assert not ade_common.codex_setup(screen) and ade_common.draft(screen) == "fix the bug"
        assert ade_common.prompt_ask(screen) is None
    pasted = ["› Why does this appear?", *(f"  {x}" for x in CODEX_SIGN_IN), "", "  gpt-6-luna · ~/app"]  # not sent yet
    assert ade_common.prompt_ask(pasted) is None and ade_common.draft(pasted).startswith("Why does this appear?")


def test_the_scan_sees_codex_sign_in_menu_under_scrollback():
    """The scan reads 60 lines back, so a shell's history sat above the menu and its pane read as finished. A session that quotes the
    menu keeps its history and its draft. Real tmux: the split between history and screen is the pane's own."""
    if not shutil.which("tmux"):
        import pytest  # here, not at the top: test_dash.py loads this file and runs without pytest
        pytest.skip("tmux not installed")
    sock = f"gl-test-signin-{os.getpid()}-{secrets.token_hex(4)}"
    menu = [*CODEX_SIGN_IN[:5], *(x for x in CODEX_SIGN_IN[5:] if x and not x.startswith("     "))]  # as an 80x12 pane shows it
    menu = [x.replace("> 1. ", "\x1b[2m\x1b[36m> 1. \x1b[0m\x1b[36m") + "\x1b[0m" for x in menu]
    history = [*(str(i) for i in range(50)), "› an earlier session's message", ""]
    quoted, footer = [f"  {x}" for x in menu], ["", "  gpt-6-luna · ~/app"]
    shown = {"menu": "\n".join([*history, "\x1b[H\x1b[2J" + menu[0], *menu[1:]]),
             "quote": "\n".join([*history, "• Ran cat signin.txt", *quoted, "", "› fix the bug", *footer]),
             "tall": "\n".join([*history, "› Why does this appear?", *quoted, "", "", *footer]),  # the draft's first row scrolled off
             "busy": "\n".join([*history, "• Ran cat signin.txt", *quoted, "", "", "", "◦ Working (12s • esc to interrupt)"])}
    show = "import sys,time;sys.stdout.write(sys.argv[1]);sys.stdout.flush();time.sleep(600)"

    def seen(name, last):
        win, pane = ade_basement.tmux("new-session", "-d", "-s", name, "-x", "80", "-y", "12", "-P", "-F", "#{window_id}:#{pane_id}",
                                      sys.executable, "-c", show, shown[name]).strip().split(":")
        deadline = time.monotonic() + 10
        while last not in "\n".join(ade_basement.screen(pane)):
            assert time.monotonic() < deadline, "the pane never drew its screen"
            time.sleep(0.05)
        ws = {"id": "w", "agent": {"type": "codex", "state": "waiting", "pane_key": f"{win}:{pane}"}}
        state = greenlight.screen(ws, {"w": [{"handle": pane, "tabId": win, "leafId": pane}]})
        return ade_basement.read(pane, 60)["terminal"], state["state"], ws["agent"].get("asking")

    try:
        with mock.patch.object(ade_basement, "TMUX_SOCKET", sock), mock.patch.object(greenlight, "orca", ade_basement.call):
            read, state, asking = seen("menu", "Press enter to continue")
            assert state == "waiting_for_user" and asking["text"] == ade_common.CODEX_SETUP_TEXT
            assert read["draft"] == "" and read["tail"][0].startswith("  Welcome to Codex,")
            read, state, asking = seen("quote", "gpt-6-luna")
            assert state == "unsent_draft" and read["draft"] == "fix the bug" and not asking and "49" in read["tail"]
            read, state, asking = seen("tall", "gpt-6-luna")
            assert state == "unsent_draft" and read["draft"].startswith("Why does this appear?") and not asking and "49" in read["tail"]
            read, state, asking = seen("busy", "Working")
            assert state == "working" and not asking and "49" in read["tail"]
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=10, check=False)


def test_a_draft_typed_while_the_menu_is_checked_is_read():
    """The rows and the pane's height come from one tmux sequence, so what's typed just before it isn't lost to an older read."""
    old = ["49", *CODEX_SIGN_IN]
    new = ["• Ran cat signin.txt", *(f"    {x}" for x in CODEX_SIGN_IN), "", "› fix the bug", "", "  gpt-6-luna · ~/app"]
    with mock.patch.object(ade_basement, "tmux", side_effect=["\n".join(old), "\n".join([*new, "12"])]) as tm:
        assert ade_basement.read("%1", 60)["terminal"]["draft"] == "fix the bug"
        assert ";" in tm.call_args.args and tm.call_args.args[-1] == "#{pane_height}"
    with mock.patch.object(ade_basement, "tmux", return_value="\n".join(old)) as tm:  # joined rows aren't the pane's rows
        assert ade_basement.read("%1", 60, join=True)["terminal"]["tail"][0] == "49" and tm.call_count == 1


# Antigravity (agy 1.6.5/1.6.6) with nobody signed in, captured live
AGY_SIGN_IN = """\

     ▄▀▀▄
    ▀▀▀▀▀▀
   ▀▀▀▀▀▀▀▀
  ▄▀▀    ▀▀▄
 ▄▀▀      ▀▀▄

 Welcome to the Antigravity CLI. You are currently not signed in.

 Select login method:
 > 1. Continue with Google
   2. Use enterprise SSO

   ↑/↓ Navigate · enter Select
""".splitlines()

AGY_SIGN_IN_NARROW_30X12 = """\

     ▄▀▀▄
    ▀▀▀▀▀▀
   ▀▀▀▀▀▀▀▀
  ▄▀▀    ▀▀▄
 ▄▀▀      ▀▀▄

 Welcome to the Antigravity
 CLI. You are currently not
 signed in.

 Select login method:
""".splitlines()


def test_agy_sign_in_menu_waits_on_the_user():
    """Signed-out agy 1.6.5+ sits on its login menu and must read as waiting, not finished/done."""
    ansi = [
        x.replace("Antigravity CLI", "\x1b[38;5;69mAntigravity CLI\x1b[39m")
         .replace("↑/↓", "\x1b[1m\x1b[94m↑/↓\x1b[0m\x1b[90m")
        for x in AGY_SIGN_IN
    ]
    read = [ade_common.screen_line(x) for x in ansi]
    second = [x.replace("> 1.", "  1.").replace("  2.", "> 2.") for x in AGY_SIGN_IN]
    unindented = [x.lstrip() if x.startswith(" ") and not x.startswith("  ") else x for x in AGY_SIGN_IN]
    with_history = ["$ agy", "Checking credentials...", *AGY_SIGN_IN]
    narrow_20 = [
        " Welcome to the",
        " Antigravity CLI.",
        " You are currently",
        " not signed in.",
        "",
        " Select login method:",
    ]
    narrow_20_google = [*narrow_20, " > 1. Continue with", "   Google", "   2. Use enterprise", "   SSO"]
    narrow_20_sso = [*narrow_20, "   1. Continue with", "   Google", " > 2. Use enterprise", "   SSO"]
    ask = {"agent": "agy", "kind": "trust", "text": ade_common.AGY_SETUP_TEXT, "cmd": ""}
    for screen in (AGY_SIGN_IN, read, second, unindented, AGY_SIGN_IN_NARROW_30X12, narrow_20, narrow_20_google, narrow_20_sso, with_history):
        assert ade_common.prompt_ask(screen) == ask
        assert ade_common.draft(screen) == ""
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
        assert ade_basement.state("host.local", screen, "agy") == "waiting"


def test_agy_sign_in_words_in_a_session_are_not_the_menu():
    """Quoted agy sign-in output, a banner alone, or a screen followed by a composer/trust prompt is not the login menu."""
    rule = "─" * 60
    assert not ade_common.agy_setup(AGY_SIGN_IN[:8])  # banner alone without login method/options
    assert not ade_common.agy_setup(["⏺ Bash(cat signin.txt)", *(f"     {x}" for x in AGY_SIGN_IN)])
    assert not ade_common.agy_setup(["● Here is what agy prints:", *(f"  {x}" for x in AGY_SIGN_IN)])
    for under in ([rule, "> fix the bug", rule], [rule, "❯ fix the bug", rule], ["› fix the bug", "", "  gpt-6-luna · ~/app"]):
        typed = [*AGY_SIGN_IN, *under]
        assert not ade_common.agy_setup(typed)
        assert ade_common.prompt_ask(typed) is None
        assert ade_common.draft(typed) == "fix the bug"
    trust_after = [*AGY_SIGN_IN, "Do you trust the contents of this folder?", "> Yes, I trust this folder", "  No, exit"]
    assert not ade_common.agy_setup(trust_after)
    assert (ade_common.prompt_ask(trust_after) or {}).get("text") == "Do you trust the contents of this folder?"
    numbered_trust_after = [*AGY_SIGN_IN, *AGY_TRUST]
    assert not ade_common.agy_setup(numbered_trust_after)
    assert (ade_common.prompt_ask(numbered_trust_after) or {}).get("text") == "Do you trust the contents of this project?"
    # Claude's setup screen also contains "Select login method:" and must stay classified as claude
    for screen in CLAUDE_SETUP_SCREENS:
        assert not ade_common.agy_setup(screen)


def test_the_notification_says_which_agent_is_not_signed_in(tmp_path):
    for agent, label, screen in (
        ("codex", "Codex", CODEX_SIGN_IN),
        ("gemini", "Gemini", GEMINI_SIGN_IN),
        ("agy", "Antigravity", AGY_SIGN_IN),
    ):
        ws = str(tmp_path / agent)
        with mock.patch.object(ade_basement, "tmux", return_value="\n".join(screen)):
            ask = ade_basement._wait_trust_prompt("%9", agent, ws)
        ade_basement.surface_trust_prompt(ws, agent, ask)
        texts = [e["text"] for e in greenlight.outbox_events() if e.get("key") == f"@trust:{ws}"]
        assert texts == [f"{agent}: {ask['text']}."] and f"{label} isn't signed in" in texts[0]


def test_claude_setup_words_in_a_session_are_not_the_setup():
    """Setup is over once a trust question, an input box or a reply follows it, and a session may quote its words."""
    rule = "─" * 60
    for screen in (*CLAUDE_SETUP_SCREENS, CLAUDE_THEME_NO_BANNER_100X30, CLAUDE_THEME_NO_BANNER_40X24,
                   CLAUDE_THEME_26X30, CLAUDE_THEME_32X30, CLAUDE_THEME_26X12):
        typed = [*screen, rule, "❯ fix the bug", rule, "  ⏵⏵ auto mode on (shift+tab to cycle)"]
        assert ade_common.prompt_ask(typed) is None
        assert ade_common.draft(typed) == "fix the bug"
        assert (ade_common.prompt_ask([*screen, *CLAUDE_REAL_REPO_TRUST]) or {}).get("text") == "Trust this repository?"
        assert not ade_common.claude_setup(["⏺ Bash(cat setup.txt)", *(f"     {x}" for x in screen)])
    assert not ade_common.claude_setup(CLAUDE_SETUP_SCREENS[0][:4])  # the banner alone
    # Indented tool output whose leading `⏺ Bash(...)` scrolled off the top, or Codex/Gemini quoting the theme screen
    assert not ade_common.claude_setup([f"     {x}" for x in CLAUDE_THEME_NO_BANNER_100X30])
    assert not ade_common.claude_setup([f"     {x}" for x in CLAUDE_THEME_26X12])
    assert not ade_common.claude_setup([f"  {x}" for x in CLAUDE_THEME_26X12])  # Codex-indented continuation rows
    assert not ade_common.claude_setup(["• Ran cat theme.txt", *CLAUDE_THEME_NO_BANNER_100X30])
    assert not ade_common.claude_setup(["• Ran cat theme.txt", *CLAUDE_THEME_26X12])
    assert not ade_common.claude_setup(["✦ Here is the menu:", *CLAUDE_THEME_NO_BANNER_100X30])
    # Pasted narrow/short theme fragments in Claude or Codex composers must stay drafts
    pasted_claude_26x12 = ["❯ explain this:", *CLAUDE_THEME_26X12]
    assert not ade_common.claude_setup(pasted_claude_26x12) and ade_common.prompt_ask(pasted_claude_26x12) is None
    assert ade_common.draft(pasted_claude_26x12).startswith("explain this:")
    pasted_codex_26x12 = ["› Why does this appear?", *(f"  {x}" for x in CLAUDE_THEME_26X12), "", "  gpt-6-luna · ~/app"]
    assert not ade_common.claude_setup(pasted_codex_26x12) and ade_common.prompt_ask(pasted_codex_26x12) is None
    assert ade_common.draft(pasted_codex_26x12).startswith("Why does this appear?")
    # Signed-in Codex Ctrl+J draft whose continuation wraps to col 0 with banner + wrapped heading or login prompt stays a draft
    pasted_codex_wrapped = [
        "›", "  " + "x" * 30, "Welcome to Claude Code v2.1.358",
        "  Choose the text style that", "  looks best with your terminal", "", "  gpt-6-luna · ~/app",
    ]
    assert not ade_common.claude_setup(pasted_codex_wrapped) and ade_common.prompt_ask(pasted_codex_wrapped) is None
    assert ade_common.draft(pasted_codex_wrapped).endswith("looks best with your terminal")
    assert ade_common.screen_state(pasted_codex_wrapped)["state"] == "unsent_draft"
    pasted_codex_wrapped_banner = [
        "›", "  " + "x" * 21, "Welcome to Claude Code ", "v2.1.358",
        "  Select login method:", "", "  gpt-6-luna · ~/app",
    ]
    assert not ade_common.claude_setup(pasted_codex_wrapped_banner) and ade_common.prompt_ask(pasted_codex_wrapped_banner) is None
    assert ade_common.draft(pasted_codex_wrapped_banner).endswith("Select login method:")
    assert ade_common.screen_state(pasted_codex_wrapped_banner)["state"] == "unsent_draft"
    # Unrelated diff above the theme footer must not false-positive
    wrong_diff = [x.replace("Claude", "Universe") for x in CLAUDE_THEME_26X12]
    assert not ade_common.claude_setup(wrong_diff) and ade_common.prompt_ask(wrong_diff) is None
    assert not ade_common.claude_setup(CLAUDE_THEME_26X12[:-3])  # preview alone without footer
    assert not ade_common.claude_setup(CLAUDE_THEME_26X12[-3:])  # wrapped footer alone
    # Code, diffs, prose, user drafts, or partial fragments must never false-positive
    code_snippet = [
        ' _SETUP_RE = re.compile(r"Choose the text style that looks best")',
        '  1  function greet() {',
        '  2 -  console.log("Hello, World!");',
        '  2 +  console.log("Hello, Claude!");',
        '  3  }',
    ]
    assert not ade_common.claude_setup(code_snippet) and ade_common.prompt_ask(code_snippet) is None
    draft_with_prose = [" Choose the text style that looks best with your terminal", " To change this later, run /theme",
                        "❯ ✔ Auto (match terminal)"]
    assert not ade_common.claude_setup(draft_with_prose)
    assert ade_common.draft(draft_with_prose) == "✔ Auto (match terminal)"
    assert ade_common.screen_state(draft_with_prose)["state"] == "unsent_draft"
    assert not ade_common.claude_setup(CLAUDE_THEME_NO_BANNER_100X30[:12])  # mascot + heading only, no picker/footer
    assert not ade_common.claude_setup([x for x in CLAUDE_THEME_NO_BANNER_100X30 if "❯" not in x])  # heading + footer, no picker row
    assert not ade_common.claude_setup(CLAUDE_THEME_NO_BANNER_100X30[:-1])  # missing theme footer
    assert not ade_common.claude_setup(CLAUDE_THEME_NO_BANNER_100X30[-2:])  # footer alone
    assert not ade_common.claude_setup([*CLAUDE_SETUP_SCREENS[0], "• Done."])
    assert not ade_common.claude_setup([*CLAUDE_SETUP_SCREENS[0], "✦ Quoted setup."])


# Claude Code 2.1.341's one-time warning for `--permission-mode bypassPermissions` (until settings.json has
# skipDangerousModePermissionPrompt), captured live at 160 columns: unnumbered, and the cursor starts on "No, exit".
CLAUDE_REAL_BYPASS_WARNING = """\
──────────────────────────────────────────────────────────────────────────────────────────
  WARNING: Claude Code running in Bypass Permissions mode

  In Bypass Permissions mode, Claude Code will not ask for your approval before running potentially dangerous commands.
  This mode should only be used in a sandboxed container/VM that has restricted internet access and can easily be restored if damaged.

  By proceeding, you accept all responsibility for actions taken while running in Bypass Permissions mode.

  https://code.claude.com/docs/en/security

  ❯ No, exit
    Yes, I accept

  enter to confirm · esc to cancel
""".splitlines()


def test_bypass_mode_warning_waits_on_the_user_like_a_trust_prompt():
    """Claude's bypass-mode warning stops a fresh launch until someone answers it in the terminal. It read as an unsent
    draft (`❯ No, exit` looked typed), so the board called the agent done and a chat's Enter would pick "No, exit"."""
    ask = {"agent": "claude", "kind": "trust", "text": "WARNING: Claude Code running in Bypass Permissions mode", "cmd": ""}
    yes = [x.replace("❯ No", "  No").replace("  Yes, I accept", "❯ Yes, I accept") for x in CLAUDE_REAL_BYPASS_WARNING]
    for screen in (CLAUDE_REAL_BYPASS_WARNING, yes):
        assert ade_common.prompt_ask(screen) == ask, ade_common.prompt_ask(screen)
        assert ade_common.draft(screen) == "", ade_common.draft(screen)
        assert ade_common.screen_state(screen)["state"] == "waiting_for_user"
    # answered: the session's own banner and prompt, with the warning's text long gone, is no prompt
    started = ["  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents", "─" * 40, "❯ ", "─" * 40]
    assert ade_common.prompt_ask(started) is None


def test_trust_prompt_variants_wrapping_draft_and_scrollback_fps():
    # Newer Claude Code and Gemini CLI trust prompts (with trailing prose trimmed and 2-line wraps)
    claude_new = [
        "Accessing workspace:", "/work/widgets.mr-42",
        "Quick safety check: Is this a project you created or one you trust? (like your own code, a well-known open source project).",
        "❯ 1. Yes, I trust this folder", "  2. No, exit", "Enter to confirm · Esc to cancel",
    ]
    assert ade_common.prompt_ask(claude_new) == {
        "agent": "claude", "kind": "trust",
        "text": "Quick safety check: Is this a project you created or one you trust?", "cmd": "",
    }
    claude_bare = ["Is this a project you created or one you trust?", "❯ 1. Yes, I trust this folder", "  2. No, exit"]
    assert ade_common.prompt_ask(claude_bare)["kind"] == "trust"
    claude_wrapped = ["Quick safety check: Is this a project you", "created or one you trust? More details.", "❯ 1. Yes, proceed", "  2. No, exit"]
    assert ade_common.prompt_ask(claude_wrapped) == {
        "agent": "claude", "kind": "trust",
        "text": "Quick safety check: Is this a project you created or one you trust?", "cmd": "",
    }
    gemini_trust = ["Do you trust this folder?", "Trusting a folder allows Gemini CLI to load settings.",
                    "● 1. Trust folder (widgets.mr-42)", "  2. Trust parent folder", "  3. Don't trust"]
    assert ade_common.prompt_ask(gemini_trust) == {
        "agent": "gemini", "kind": "trust", "text": "Do you trust this folder?", "cmd": "",
    }

    # Narrow-pane 2-line wrapped unnumbered agy trust prompt
    wrapped_agy_trust = [
        "Accessing workspace:", "/work/widgets.mr-42", "Do you trust the contents of", "this project?",
        "Antigravity CLI requires permission", "to read, edit, and execute files here.",
        "> Yes, I trust this folder", "  No, exit", "  ↑/↓ Navigate · enter Confirm",
    ]
    assert ade_common.prompt_ask(wrapped_agy_trust) == {
        "agent": "agy", "kind": "trust", "text": "Do you trust the contents of this project?", "cmd": "",
    }

    # Unnumbered agy trust prompt without a col-0 status bar is never misread as an unsent draft
    assert ade_common.draft(AGY_REAL_TRUST[:-1]) == ""
    assert ade_common.draft(AGY_REAL_TRUST_NO[:-1]) == ""
    assert ade_common.screen_state(AGY_REAL_TRUST[:-1], _ask_checked=True)["state"] != "unsent_draft"
    # A numbered draft under an agent's question isn't a trust menu: the draft stays, so an answer is never typed into it
    numbered = ["⏺ Do you want to proceed with the migration?", "─" * 40, "❯ yes, but first:", "  1. back up the db",
                "  2. run it on staging", "─" * 40, "  ⏵⏵ auto mode on"]
    assert ade_common.draft(numbered).startswith("yes, but first:"), ade_common.draft(numbered)
    # A real draft typed AFTER an answered trust prompt is still preserved
    assert ade_common.draft(AGY_REAL_TRUST + ["• Ran git status", "> fix tests"]) == "fix tests"

    # Scrollback FPs: old trust prompt + prose + unsent draft starting with Yes/No/Exit
    for base, draft_line in (
        (CODEX_REAL_TRUST, "› Yes, fix it"),
        (AGY_REAL_TRUST, "> Yes, continue"),
        (AGY_REAL_TRUST, "> Yes"),
    ):
        scr = base + ["I reviewed the repository and all tests pass.", draft_line]
        assert ade_common.prompt_ask(scr) is None, (draft_line, ade_common.prompt_ask(scr))
        assert ade_common.screen_state(scr)["state"] == "unsent_draft", draft_line

    # Answered agy trust prompt + plain prose ending in "No issues found." / "Exit code 0"
    prose_tail = AGY_REAL_TRUST + [f"line {i}" for i in range(10)] + ["No issues found.", "Exit code 0"]
    assert ade_common.prompt_ask(prose_tail) is None
    # Answered agy trust prompt + answered numbered command prompt + prose past PROMPT_TAIL must NOT resurrect either prompt
    resurrect = AGY_REAL_TRUST + AGY_RUN + [f"check {i} ok" for i in range(5)] + ["No issues found.", "Exit code 0"]
    assert ade_common.prompt_ask(resurrect) is None
    # An older numbered prompt followed by a live unnumbered trust prompt still detects the trust prompt
    live_after_num = AGY_RUN + ["● Ran git status"] + AGY_REAL_TRUST
    assert ade_common.prompt_ask(live_after_num)["kind"] == "trust"


def test_dash_trust_prompt_ask_user_answer_and_picker_safety():
    # dash.menu and dash.picker on real trust & command prompts (footer lines never leak into option details)
    assert dash.menu(AGY_REAL_TRUST) == []
    assert dash.menu(CODEX_REAL_TRUST) == [("1", "Trust and continue"), ("2", "Back to Agent Command Center")]
    assert dash.picker(CODEX_REAL_TRUST) == ("", {})
    assert dash.picker(AGY_RUN) == ("", {})

    # ask_user() on trust prompts never calls the LLM and never returns a free-text kind="prompt"
    for tail in (AGY_REAL_TRUST, CODEX_REAL_TRUST, CLAUDE_REAL_WT_TRUST, CODEX_REAL_WT_TRUST, GEMINI_REAL_WT_TRUST):
        ask = ade_common.prompt_ask(tail)
        for ag in ({"state": "waiting", "asking": ask}, {"state": "waiting"}):
            with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, ag, "%7", {"tail": tail})),
                  mock.patch.object(dash, "ask", side_effect=AssertionError("trust prompt must not call LLM"))):
                res = dash.ask_user("ws")
            assert res == {"name": "ws", "question": ask["text"], "kind": "trust", "options": []}, (tail[0], res)

    # Non-trust waiting prompt with empty lastAssistantMessage also skips LLM call
    with (mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, {"state": "waiting"}, "%7", {"tail": ["Waiting..."]})),
          mock.patch.object(dash, "ask", side_effect=AssertionError("empty q must not call LLM"))):
        empty_res = dash.ask_user("ws")
    assert empty_res == {"name": "ws", "question": "", "kind": "prompt", "options": []}

    # dash.answer() refuses ALL trust prompts (never sends --text ... --enter)
    for tail in (AGY_REAL_TRUST, CODEX_REAL_TRUST, CLAUDE_REAL_WT_TRUST, CODEX_REAL_WT_TRUST, GEMINI_REAL_WT_TRUST):
        ask = ade_common.prompt_ask(tail)
        for ag in ({"state": "waiting", "asking": ask}, {"state": "waiting"}):
            with (mock.patch.object(dash, "waiting_term", return_value=({}, ag, "%7", {"draft": "", "tail": tail})),
                  mock.patch.object(dash.greenlight, "orca") as o):
                err = dash.answer("ws", "No, exit")
            assert "error" in err and "trust prompt" in err["error"] and not o.called, (err, o.call_args_list)
        # A "done" agent with a trust prompt still on screen: a chat's text + Enter would accept it, so it's refused too
        with (mock.patch.object(dash, "waiting_term", return_value=({}, {"state": "done", "stateStartedAt": 1}, "%7", {"draft": "", "tail": tail})),
              mock.patch.object(dash.greenlight, "orca") as o):
            err = dash.answer("ws", "sounds good", chat=True)
        assert "error" in err and "trust prompt" in err["error"] and not o.called, (err, o.call_args_list)
        with mock.patch.object(dash, "waiting_term", return_value=({}, {"state": "done", "lastAssistantMessage": "Done."}, "%7", {"draft": "", "tail": tail})):
            assert dash.ask_user("ws")["kind"] == "trust", "a chat's reply box over a trust prompt"
        # Cached asking kind="trust" also blocks even when tail is empty
        with (mock.patch.object(dash, "waiting_term", return_value=({}, {"state": "waiting", "asking": ask}, "%7", {"draft": "", "tail": []})),
              mock.patch.object(dash.greenlight, "orca") as o):
            err = dash.answer("ws", "No")
        assert "error" in err and "trust prompt" in err["error"] and not o.called


def test_trust_prompt_surfaces_across_state_board_waiting_action_basement_and_lifestage(gl_home):
    agy_ask = ade_common.prompt_ask(AGY_REAL_TRUST)
    codex_ask = ade_common.prompt_ask(CODEX_REAL_TRUST)

    # greenlight.waiting_action & agent_overlay (both owner="agent" and owner="greenlight")
    assert greenlight.waiting_action({"asking": agy_ask}, " in %7") == "agent is waiting on a trust prompt in %7: Do you trust the contents of this project?"
    assert greenlight.waiting_action({"asking": {"kind": "trust", "text": ""}}) == "agent is waiting on a trust prompt"
    for owner in ("agent", "greenlight"):
        ws = _overlay(_ws("working", owner), AGY_REAL_TRUST)
        assert ws["agent"]["state"] == "waiting" and ws["agent"]["asking"]["kind"] == "trust"
        assert "trust prompt" in ws["next"]["action"] and agy_ask["text"] in ws["next"]["action"], (owner, ws["next"])

    # ade_basement._pane_agent on real agy, codex and gemini trust screens: asking names the pane's own agent, even where
    # the question alone reads as another harness's (Gemini 0.72's is Claude's, word for word)
    gemini_ask = {**ade_common.prompt_ask(GEMINI_REAL_WT_TRUST), "agent": "gemini"}
    assert gemini_ask["kind"] == "trust" and gemini_ask["text"] == "Do you trust the files in this folder?"
    for cmd, screen, expected in (("agy", AGY_REAL_TRUST, agy_ask), ("codex", CODEX_REAL_TRUST, codex_ask),
                                  ("gemini", GEMINI_REAL_WT_TRUST, gemini_ask)):
        pane = {"handle": "%7", "session": "mc-a", "cwd": "/w/a", "title": "widgets", "at": "0", "cmd": cmd}
        with mock.patch.object(ade_basement, "screen", return_value=screen):
            assert ade_basement._pane_agent(pane) == (cmd, "waiting", expected, False)

    # dash.state_of, dash.board_json, dash.trees, and lifestage.now (with text and with empty text)
    assert dash.state_of({"agent": {"state": "waiting", "asking": {"kind": "trust", "text": ""}}, "next": {"step": "review", "owner": "me", "action": ""}}) == ("needs", "agent is waiting on a trust prompt")
    row = {"id": "/w/mr-42", "name": "mr-42", "path": "/w/mr-42", "project": "acme/widgets", "goal": "Review !42", "mr": None,
           "next": {"step": "review", "owner": "me", "action": "review it"},
           "agent": {"state": "done", "type": "agy", "last": ""},
           "life": lifestage.place({"goal": "Review !42", "mr": None, "next": {"step": "review", "owner": "me", "action": "review it"}})}
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    live_wt = {"worktreeId": "/w/mr-42", "id": "/w/mr-42", "displayName": "mr-42", "path": "/w/mr-42", "repo": "widgets", "branch": "refs/heads/mr-42",
               "agents": [{"state": "waiting", "agentType": "agy", "asking": agy_ask}]}
    with (mock.patch.object(dash, "live_agents", return_value={"/w/mr-42": (live_wt, live_wt["agents"][0])}),
          mock.patch.object(dash.blocking, "cached", return_value={})):
        bj = dash.board_json()
        assert "trust prompt" in bj["rows"][0]["detail"] and agy_ask["text"] in bj["rows"][0]["detail"], bj
    with (mock.patch.object(dash.ade.get("native"), "call", return_value={"worktrees": [live_wt]}),
          mock.patch.object(dash.blocking, "cached", return_value={})):
        tr = dash.trees()
        assert "trust prompt" in tr[0]["why"] and agy_ask["text"] in tr[0]["why"], tr[0]
    empty_life = lifestage.now(row["life"], "waiting", asking={"kind": "trust", "text": ""})
    assert empty_life["pile"] == "yours" and "trust prompt" in empty_life["why"]
    assert empty_life["do"] == "Your agent is stopped on a trust prompt until you answer it."
    assert empty_life["suggestion"]["label"] == "Answer trust prompt"


def test_codex_usage_reminder_is_a_model_choice_not_exhausted_quota():
    lines = ["Next: none", "Approaching rate limits", "Switch to gpt-6-luna for lower credit usage?",
             "› 1. Switch to gpt-6-luna     Fast and affordable model for easier tasks.",
             "  2. Keep current model", "  3. Keep current model (never show again)", "enter select · esc back"]
    seen = ade_common.screen_state(lines)
    assert seen["state"] == "waiting_for_user" and seen["ask"]["kind"] == "model_switch"
    action = greenlight.waiting_action({"asking": seen["ask"]}, " in %4")
    assert "gpt-6-luna" in action and "keep the current model" in action and "%4" in action
    assert ade_common.prompt_ask(lines + ["› "]) is None
    assert ade_common.prompt_ask([*lines[:3], "1. Unrelated list", "2. Done"]) is None


# A finished agy verifier's screen, rebuilt from the live one (2026-12-13): a long report, an empty ">" box, and agy's
# status bar, whose "tok/s" meter made the model read the whole screen as working (0.9) while the patterns read finished.
AGY_BAR = "[Gemini 4 Neon ⚡high] ███░░░░░░░ 32% | 🖥 devbox | 📁 widgets (widgets) | ✏️  +0 -0 | 🚀 136.3 tok/s"
AGY_REPORT = ["● Ran 4 commands (git status ×2 · python3 check.py: failed) (ctrl+o to expand)", "", "  Grade & verdict", "",
              "  • Verdict: pass (recorded via greenlight.py verify for acme/widgets#7).",
              *[f"      • check {i}: waiting for run {i} finished, cancel then retry started cleanly" for i in range(40)],
              "", "  Could not prove", "", "  • None on touched surfaces.", "", RULE, ">", RULE, AGY_BAR]


def _said(choice, p=0.9):
    return {"choice": choice, "confidence": p, "probs": {choice: p}, "provider": "haiku"}


def _native_reply(agent, pane, guess):
    def capture(*args):
        assert args[0] == "capture-pane"
        return "\n".join(pane if "-e" in args else [ade_common.plain(x) for x in pane])

    with (mock.patch.object(ade_basement, "tmux", side_effect=capture),
          mock.patch.object(greenlight, "orca", side_effect=ade_basement.call),
          mock.patch("decide.choice", return_value=_said(guess))):
        state = ade_basement.state("✳ Fix" if agent == "claude" else "Fix", ade_basement.screen("%7"), agent)
        ws = _ws(state)
        ws["agent"] = {"state": state, "type": agent, "pane_key": "basement:%7"}
        greenlight.agent_overlay(ws, {"w": [{"tabId": "basement", "leafId": "%7", "handle": "%7", "agentIdentity": agent}]})
        return state, ws


def test_final_question_survives_the_reply_bullet_wrap_and_turn_time(gl_home):
    # capture-pane -e, Codex 0.178 at 100 and 32 columns. Replay the same replies in Claude's and agy's layouts above.
    codex = ["", "\x1b[2m  Worked for 4s • 6:37 PM", "\x1b[0m", "", CODEX_BOX + " \x1b[2mAsk Codex to do anything\x1b[0m",
             "", CODEX_STATUS, CODEX_HINT]
    for agent, lead, footer in (
        ("codex", "\x1b[2m• \x1b[0m", codex),
        ("claude", "⏺ ", ["✻ Brewed for 39s · done 6:45 PM", RULE, "❯ \x1b[2mgo ahead\x1b[0m", *CLAUDE_FOOTER]),
        ("agy", "  ", [RULE, "> Plan mode: research & plan only (shift+tab to cycle)", RULE, AGY_BAR]),
    ):
        box = {"codex": "›", "claude": "❯", "agy": ">"}[agent]
        for end in ([box], footer):
            for reply in (["Ready for me to push?"], ["Push now?"], ["Okay to proceed?"], ["Any objections?"],
                          ["Push `main`?"], ["Okay to proceed", "  (yes/no)?"], ["Run “make test”?"], ["The pattern is correct?"],
                          ["Should I use -?"], ["Should I document the help flag -?"], ["Should I document", "  the help flag -?"],
                          ["The filename pattern is correct?"], ["Should I use pattern: file?"], ["Should I document usage: foo -?"],
                          ["This glob is okay?"], ["The glob is", "  valid?"], ["The file pattern is correct?"], ["Confirm the pattern is valid?"],
                          ["Should I push?"], ["Rebased.", "  Should I push?"], ["Done. Should I push?"], ["Want me to push?"], ["Want me", "  to push?"],
                          ["Done. Want", "  me", "  to push?"], ["Done. Want", "  me", "  to run `make test`?"],
                          ["Which version should I keep", "  for the last change in the", "  client before the next build,",
                           "  the old one or the new", "  version?"], ["Rebased.", "  Should I", "  push?"]):
                pane = [lead + reply[0], *reply[1:], *end]
                state, ws = _native_reply(agent, pane, "finished")
                assert ws["agent"]["screen"]["state"] == "waiting_for_user", pane
                assert ws["agent"]["state"] == "waiting" and ws["next"]["owner"] == "me", pane
                if agent != "claude":  # Claude's idle title ends its turn; the scan checks the reply
                    assert state == "waiting"
    # Antigravity 1.5.31 at 40 columns. The user text above the reply also wraps.
    agy = ["> /plan Repeat the following:", "  Which version should I keep?", "", "  Which version should I keep for the",
           "  last change in the client before", "  the next build, the old one or the", "  new version?", "", "─" * 40, ">", "─" * 40, AGY_BAR]
    assert _native_reply("agy", agy, "finished")[0] == "waiting"
    # A terminal wrapping at the edge, unlike the harness, doesn't indent the next row.
    for split in (["• Which version should I use for the", " second fix?"],
                  ["• The tests passed and I fixed the issue. Should", " I push?"],
                  ["• The tests passed and I fixed the issue. Should", "I push?"],
                  ["• The tests passed and I fixed the issue. Want me", "to push?"],
                  ["• The tests passed and I fixed the issue. Sho", "uld I push?"]):
        assert _native_reply("codex", [*split, "› "], "finished")[0] == "waiting", split
    assert ade_common.screen_state(["Want", " me", " to?", "›"])["state"] == "waiting_for_user"
    for question in ("What should we pick: red or blue?", "How do we proceed: stage or prod?", "How to proceed: stage or prod?", "What changed: should I push?"):
        assert ade_common.screen_state([question, "›"])["state"] == "waiting_for_user", question
    assert ade_common.screen_state(["• Updated the parser", "", "  Should I use -?", "›"])["state"] == "waiting_for_user"
    for adjective in ("acceptable", "supported", "case-sensitive"):
        rows = ["• The filename pattern is", f"  {adjective}?", "›"]
        assert ade_common.screen_state(rows)["state"] == "waiting_for_user", rows
    # A redrawn composer can be wider than the reply above it after a resize.
    resized = ["• The tests passed. Sho", "uld I push?", "› Ask Codex to do anything"]
    assert _native_reply("codex", resized, "finished")[0] == "waiting"
    assert greenlight._final_message({"type": "codex"}, resized) == ["• The tests passed. Should I push?"]
    for end in (["✻ Churned for 14m 30s · done", "  3:09 PM", RULE, "❯", *CLAUDE_FOOTER],
                ["✻ Churned for 14m 30s · done 3:0", "9 PM", RULE, "❯", *CLAUDE_FOOTER],
                ["✻ Brewed for 1m · done 6:45 PM · 1 shell still running", RULE, "❯", *CLAUDE_FOOTER],
                ["  Next: none", *codex], ["  Worked for 1h 12m 34s •", "  12:52 PM", "›"]):
        assert ade_common.screen_state(["● Should I push?", *end])["state"] == "waiting_for_user"


def test_hard_wrap_keeps_questions_distinct_from_literals_at_every_column():
    # tmux strips a space at the edge and can leave just the question mark on the last row.
    for lead, box in (("• ", "›"), ("⏺ ", "❯"), ("  ", ">")):
        for reply, asks in (("Ready for me to push the new branch?", True), ("The parser is fixed. Should I use -?", True),
                            ("Should I document usage: foo | -?", True), ("What changed: Pattern: file?", False),
                            ("The filename pattern is correct?", True), ("The filename pattern is file?", False),
                            ("Updated the parser: Pattern: file?", False), ("What changed: updated CLI help to show usage: foo | -?", False)):
            line = lead + reply
            for width in range(22, len(line) + 1):
                rows = [line[i:i + width].rstrip() for i in range(0, len(line), width)]
                assert ade_common.screen_state([*rows, box])["state"] == ("waiting_for_user" if asks else "finished"), rows


def test_codex_hard_wrap_inside_a_push_question_keeps_the_lead_intact():
    def reply(*rows):
        message = greenlight._final_message({"type": "codex"}, [*rows, "›"])
        return " ".join(line.strip().removeprefix("• ") for line in message)

    assert greenlight.push_only(reply("• The tests passed. Sho", "uld I push?"))
    assert greenlight.push_only(reply("• All checks passed. Should I pu", "sh?", "  Next: none"))
    assert greenlight.push_only(reply("• All checks passed. Should I pu", "sh?", "  Worked for 1h 12m 34s •", "  12:52 PM", "⚠ Quota notice"))
    assert greenlight.push_only(reply("• All checks passed. Should I push?", "  Next: none", "⚠ Quota notice", "  Worked for 1h 12m 34s •", "  12:52 PM"))
    assert not greenlight.push_only(reply("• Should I push?", "⚠ Do not push.", "  Worked for 4s •", "  6:37 PM"))
    assert greenlight.push_only(reply("• Should I push?", "⚠ You have 10% of your weekly quota left", "."))
    assert not greenlight.push_only(reply("• Should I push?", "⚠ You have 10% of your weekly quota left. Do not push."))
    assert greenlight.push_only(reply("• The tests passed with the new code. W", "ould you like me to push the rebased br", "anch now?"))
    assert not greenlight.push_only(reply("• Should I push?", "  Next: none", "⚠ Do not push."))
    assert not greenlight.push_only(reply("• Please approve first. Sho", "uld I push?"))
    assert reply("• The tests passed. Please", "approve. Should I push?") == "The tests passed. Please approve. Should I push?"


def test_a_question_in_history_tool_output_or_a_draft_is_not_a_reply():
    for pane, expected in (
        (["• Should I push?", "• Tests passed.", "›"], "finished"),
        (["• Should I push?", "usage: example --help | -?", "›"], "finished"),
        (["• The filename glob is file?", "›"], "finished"),
        (["• The filename glob is test?", "›"], "finished"),
        (["• The filename pattern is file?", "›"], "finished"),
        (["• Your filename pattern is file?", "›"], "finished"),
        (["• The pattern is file?", "›"], "finished"),
        (["• The pattern is", "  src/file?", "›"], "finished"),
        (["• Use pattern: file?", "›"], "finished"),
        (["• Updated the parser:", "  Pattern: file?", "›"], "finished"),
        (["• Done.", "  Pattern: file?", "›"], "finished"),
        (["• The filename glob is", "  file?", "›"], "finished"),
        (["• Pattern:", "", "  file?", "›"], "finished"),
        (["• pattern=file?", "›"], "finished"),
        (["• glob:file?", "›"], "finished"),
        (["• Which pattern is active?", "›"], "waiting_for_user"),
        (["> Please repeat", "  Should I push?", ">"], "finished"),
        (["> Please repeat", "  Should I", "  push?", "", RULE, ">", RULE, AGY_BAR], "finished"),
        (["> Please repeat", "", "  Should I", "  push?", "", RULE, ">", RULE, AGY_BAR], "waiting_for_user"),
        (["› Done. Should I push?", "›"], "finished"),
        (["› A user message that wraps.", "  Should I push?", "›"], "finished"),
        (["> A user message that wraps.", "  Should I push?", ">"], "finished"),
        (["> /plan Repeat this:", "  Which version should I keep?", "", "  usage: example --help | -?", "", RULE, ">", RULE, AGY_BAR], "finished"),
        (["• Updated the CLI parser so it", "  can print usage: foo --help | -?", "›"], "finished"),
        (["• What changed: updated CLI help", "  to show usage: foo --help | -?", "›"], "finished"),
        (["• Updated CLI help: usage: foo --help | ?", "›"], "finished"),
        (["• How to use this command: usage: foo --help | -?", "›"], "finished"),
        (["• What changed: fixed the URL https://example.com/?", "›"], "finished"),
        (["• Fixed parser for https://example.com/?", "›"], "finished"),
        (["• Done. Placeholder: ???", "›"], "finished"),
        (["› Please fix this:", "", "  Should I push?", "›"], "finished"),
        (["• Ran tests", "  └ pytest output:", "", "    Should I push?", "›"], "finished"),
        (["• Ran tests", "  └ Example output", "", "    • Should I push?", "›"], "finished"),
        (["• Should I push?", "› Hold my draft. Should I push?", "", CODEX_STATUS], "unsent_draft"),
        (["• Should I push?", "›", "  Please keep my draft", "", CODEX_STATUS, CODEX_HINT], "unsent_draft"),
        (["• Should I push?", "›", "  └ Tip: keep it"], "unsent_draft"),
        (["• Should I push?", "›", "  ⚠ Quota notice"], "unsent_draft"),
        (["• Should I push?", "›", "  ⚠ You have 10% of your weekly quota left."], "unsent_draft"),
        (["› Please repeat", "  • Should I push?", "›"], "finished"),
        (["• Ran tests", "  └ Example output", "    • Should I push?", "›"], "finished"),
        (["• Ran tests", "  └ Example. Should I push?", "›"], "finished"),
        (["• Ran tests", "  └ Example output", "    Should I push?", "›"], "finished"),
        (["  Should I push?", "  > "], "waiting_for_user"),
        (["• Should I push?", "◦ Working (3s • esc to interrupt)", "›"], "working"),
        (["• Should I push?", "› Keep this draft", "  Should I push?", "  > "], "unsent_draft"),
        (["⏺ Done.", RULE, "❯ Save:", "  Should I push?", "  > ", *CLAUDE_FOOTER], "unsent_draft"),
    ):
        assert ade_common.screen_state(pane)["state"] == expected, pane


def test_live_prompt_under_a_push_question_keeps_its_options_over_blank_rows(gl_home):
    pane = {"title": "Fix", "cmd": "codex", "handle": "%7", "session": "mc-7"}
    lines = ["• Should I push?", *CODEX_RUN, *([""] * 25)]
    with mock.patch.object(ade_basement, "tmux", return_value="\n".join(lines)):
        _, state, ask, _ = ade_basement._pane_agent(pane)
    assert state == "waiting" and ask["kind"] == "command" and ask["cmd"] == "make lint"
    assert pane["menu_h"]
    assert _native_reply("codex", lines, "finished")[1]["agent"]["asking"] == ask


def test_claude_suggesting_a_next_step_is_not_asking_for_one(gl_home):
    footer = ["✻ Brewed for 39s · done 6:45 PM", RULE, "❯ ", *CLAUDE_FOOTER]
    for end in (["  Next: /goal Verify the changes.", "❯ "], ["  Suggested next step: run the tests.", *footer],
                ["  Next: run the tests.", "⚠ You have 10% of your weekly quota left", ".", "✻ Brewed for 39s · done 6:45 PM", "❯"],
                ["  Next: run the tests.", "⚠ Context low.", "✻ Churned for 14m 30s · done", "  3:09 PM", "❯"],
                ["  Next: run the tests.", "⚠ Quota notice", "✻ Churned for 14m 30s · done", "  3:09 PM", "❯"],
                ["  Next: /goal Verify the", "  changes.", *footer], ["  Next: run the tests.", *footer],
                ["  I suggest running the tests next.", "✻ Sautéed for 29s", RULE, "❯", *CLAUDE_FOOTER]):
        state, ws = _native_reply("claude", ["⏺ Fixed the build.", *end], "waiting_for_user")
        assert state == "done" and ws["agent"]["screen"]["state"] == "finished" and ws["next"]["owner"] == "agent"
        assert "asking" not in ws["agent"]
    for reply in (["⏺ Fixed the build. Next: you can run the tests."], ["⏺ Fixed your build. Next: run the tests."], ["⏺ Fixed the build. Next: run your tests."],
                  ["● Done. Next: run the tests."], ["⏺ Tests passed", "  Next: run a smoke test."],
                  ["⏺ Fixed the build. Next: you", "  can run your tests."],
                  ["⏺ Done. Next: run tests that do not touch production."],
                  ["⏺ Fixed the build. Next: run tests that", "  do not touch production."],
                  ["⏺ Fixed the build. Next: run tests that do", "  not touch production."],
                  ["⏺ Fixed the tests so they don't flake.", "  Next: run the tests."],
                  ["⏺ Fixed the parser; callers do not break.", "  Next: run the tests."],
                  ["⏺ Fixed the wait timeout.", "  Next: run the tests."],
                  ["⏺ Done. Addressed", "  your review comments.", "  Next: run the tests."],
                  ["⏺ Done. Applied", "  your preference.", "  Next: run the tests."],
                  ["⏺ Done. Used", "  your selection.", "  Next: run the tests."],
                  ["● Fixed the parser per your instructions.", "  Next: run the tests."],
                  ["● Fixed the parser per", "  your instructions.", "  Next: run the tests."],
                  ["● Done. Addressed your review comments.", "  Next: run a smoke test."],
                  ["⏺ Done. Addressed your", "  review comments.", "  Next: run the tests."],
                  ["⏺ Done. Applied your preference.", "  Next: run the tests."],
                  ["⏺ Done. Used your selection.", "  Next: run the tests."],
                  ["⏺ Fixed the build after your feedback. Next: run the tests."],
                  ["⏺ Done. After your feedback, I fixed the build. Next: run tests."],
                  ["⏺ Done. After your feedback, tests can run locally. Next: run tests."],
                  ["⏺ Done. Addressed your feedback.", "  Next: run the tests."],
                  ["⏺ I pushed. Next: run the tests."], ["● Checks passed. Next: run the tests."],
                  [CLAUDE_IDLE[0], "  Next: run a smoke test."], ["⏺ All checks passed.", "  I recommend a smoke test."]):
        assert _native_reply("claude", [*reply, *footer], "waiting_for_user")[1]["next"]["owner"] == "agent"
    for lead in ("Your selection first.", "Your vote first.", "Your decision first.", "Your input before proceeding.",
                 "I followed your instructions. Your review first.",
                 "I can proceed only after your review.", "I’ll proceed after your review.",
                 "Pending your review before proceeding.", "Pending your selection.",
                 "I won’t proceed until your review.", "I cannot proceed without your feedback.", "Holding until your review.",
                 "Your reply first.", "Your green light first.", "Your review first.", "Your preference first.", "Your instructions first.",
                 "Your input is required.", "You must act first.", "Your feedback first.", "I need your review.", "I await your review.", "Your review before continuing.",
                 "Which version should I keep?", "Please approve the migration first.", "I need your decision.",
                 "Waiting for permission.", "The gate is blocked.", "Please choose a target.",
                 "Authorization required before publishing.", "Paused until explicit consent.", "I require a decision before continuing."):
        pane = ["⏺ Fixed the build.", "  " + lead, "  Next: /goal Verify the changes.", *footer]
        assert _native_reply("claude", pane, "waiting_for_user")[1]["next"]["owner"] == "me", lead
    for followup in ("Next: run a smoke test. Appro\n  ve the migration first.",
                     "Next: Access must\n  be gran\n  ted first.",
                     "Next: type PROCEED to continue.", "Next: I need input from you.", "Next: allow this action.",
                     "Next: tap OK on the prompt.", "Next: paste the verification code.",
                     "Next: hold until the release is cleared.", "Next: stop here until QA signs off.",
                     "Next: access must be granted by the owner.", "Next: wait until the owner has signed off.",
                     "Next: click Yes to continue.", "Next: accept the request in the browser.",
                     "Next: authorize the release.", "Next: run checks. Do not merge.", "Next: run tests. I have to wait for a go-ahead.",
                     "Next: run checks but do not merge.", "Next: run checks and don't publish.", "Next: run checks. ⚠ Do not push.",
                     "Next: run checks\n  ⚠ Please approve the change", "Next: run checks\n  ⚠ Do not merge",
                     "Next: /goal Run checks\n  Proceed [Y/n]", "Next: /goal Run checks\n  Allow this change",
                     "Next: /goal Run checks\n  Please choose a branch.", "Next: /goal Fix the verifier's defects on PR #7."):
        pane = ["⏺ Fixed the build.", *("  " + followup).splitlines(), "❯ "]
        assert _native_reply("claude", pane, "waiting_for_user")[1]["next"]["owner"] == "me", followup
    pane = ["⏺ Fixed the build.", "  Next: /goal Verify the changes.", *footer]
    for wrapped in (["⏺ Done. After your selection, I’ll proceed. Next: run the tests.", "❯"],
                    ["⏺ Done. After your selection,", "  I will proceed.", "  Next: run tests.", "❯"],
                    ["⏺ Please approve the migration. I", "fixed the build. Next: run tests.", "❯"],
                    ["⏺ Fixed the build, your review first.", "  Next: run the tests.", "❯"],
                    ["⏺ Done — your selection first.", "  Next: run the tests.", "❯"],
                    ["⏺ Fixed the build, your", "  selection first.", "  Next: run the tests.", "❯"],
                    ["⏺ Fixed the build", "  Do", "  not merge", "  Next: run tests.", "❯"]):
        assert _native_reply("claude", wrapped, "waiting_for_user")[1]["next"]["owner"] == "me"
    for change in ({"shells": True}, {"asking": {"kind": "permission"}}, {"external": True},
                   {"said": "Which version should I keep?"}, {"said": "Please confirm."},
                   {"said": "Fixed the build\nDo not merge."}, {"said": "Fixed the build\n  Please choose a branch."}):
        ws = _ws("done")
        ws["agent"].update(type="claude", **change)
        assert not greenlight._completed_handoff(ws, [*pane[:2], "❯"]), change


def test_model_cannot_impose_working_on_an_idle_box():
    """An empty input box at the bottom with no spinner above it is a finished turn, whatever the model reads into the
    history: Claude's live shells (bg_shells), a spinner, a prompt or a draft still read as they do."""
    codex_idle = ["• Checked the change end to end.", "", "  Worked for 8m 19s • 2:10 AM", "", "› ", "  ? for shortcuts"]
    for agent, screen in (("agy", AGY_REPORT), ("claude", CLAUDE_IDLE), ("codex", codex_idle)):
        assert ade_common.screen_state(screen)["state"] == "finished", (agent, ade_common.screen_state(screen))
        with mock.patch("decide.choice", return_value=_said("working")):
            assert ade_common.agent_state(screen, agent)["state"] == "finished", agent
        with mock.patch("decide.choice", return_value=_said("waiting_for_user")):  # its other reads still count
            assert ade_common.agent_state(screen, agent)["state"] == "waiting_for_user", agent
    # agy's background-task tray over the box: work the model may see
    with mock.patch("decide.choice", return_value=_said("working")):
        assert ade_common.agent_state([*AGY_REPORT[:-4], "● [00:01:23] pytest -q", *AGY_REPORT[-4:]], "agy")["state"] == "working"
    # off an idle box (the report runs to the bottom row), the model may still say working
    with mock.patch("decide.choice", return_value=_said("working")):
        assert ade_common.agent_state(AGY_REPORT[:-4], "agy")["state"] == "working"
    # a spinner over the box is no idle box: the patterns read it (or, under a wrapped tray row, the model still may)
    tray = ["● [00:01:23] uv run pytest tests/test_ade_common.py tests/test_greenl", "ight.py -q"]
    for under in ([], tray):
        spin = AGY_REPORT[:-4] + ["  ⣾  Running command...", *under, RULE, ">", RULE, AGY_BAR]
        assert "idle" not in ade_common.screen_state(spin)
        with mock.patch("decide.choice", return_value=_said("working")):
            assert ade_common.agent_state(spin, "agy")["state"] == "working"


def _verifier_overlay(lines, model, verify_ts=2000, sha="abc", agent_state="done"):
    ws = {"id": "w", "agent": {"state": agent_state, "type": "agy", "pane_key": "basement:%7", "last": "", "created": 1_000_000},
          "mr": {"sha": "abc", "verify": {"verdict": "pass", "sha": sha, "stale": sha != "abc", "ts": verify_ts}},
          "next": {"step": "ready", "owner": "greenlight", "action": "mark ready for review"}}
    terms = {"w": [{"tabId": "basement", "leafId": "%7", "handle": "%7", "agentIdentity": "agy", "lastOutputAt": 1}]}
    with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": lines}}), \
         mock.patch("decide.choice", return_value=_said(model)):
        greenlight.agent_overlay(ws, terms)
    return ws


def test_finished_verifier_does_not_hold_mark_ready():
    """#567: the agy verifier recorded pass for the head and stopped at its empty box; the model's "working" held mark-ready."""
    assert _verifier_overlay(AGY_REPORT, "working")["next"]["owner"] == "greenlight"
    # a verdict recorded for this head in this agent's session: a model-only "working" doesn't hold the step
    report = AGY_REPORT[:-4]
    ws = _verifier_overlay(report, "working")
    assert ws["next"]["owner"] == "greenlight" and ws["agent"]["state"] == "done", ws
    assert _verifier_overlay(report, "working", sha="old")["next"]["owner"] == "working"  # a verdict for another head
    assert _verifier_overlay(report, "working", verify_ts=999)["next"]["owner"] == "working"  # from before this session
    # a spinner still holds it, verdict or not: one the patterns read, and one under a wrapped tray row only the model
    # reads; so does a permission prompt
    tray = ["● [00:01:23] uv run pytest tests/test_ade_common.py tests/test_greenl", "ight.py -q"]
    for under in ([], tray):
        spin = [*report, "  ⣾  Running command...", *under, RULE, ">", RULE, AGY_BAR]
        assert _verifier_overlay(spin, "working")["next"]["owner"] == "working", under
    perm = [*report, *AGY_RUN[1:]]
    assert _verifier_overlay(perm, "finished")["next"]["owner"] == "me"


def test_a_draft_typed_after_the_turn_holds_mark_ready_and_merge():
    """An agent whose turn ended (done) with text typed into its box: what it says may be "don't merge yet", so the
    mechanical step waits on the user. Claude's grey suggestion, read with its colours as the Basement reads it, holds nothing."""
    typed = ["⏺ Pushed the fix and CI is green.", RULE, "❯ hold off, I want to check the logs", *CLAUDE_FOOTER]
    seen, ws = _claude_overlay(typed, state="done", owner="greenlight")  # its step: merge
    assert seen["state"] == "unsent_draft" and ws["next"]["owner"] == "me", (seen, ws)
    assert "unsent" in ws["next"]["action"] and "%7" in ws["next"]["action"], ws
    ghost = ["⏺ Pushed the fix and CI is green.", RULE, "\x1b[39m❯ \x1b[2mmerge main again\x1b[0m", *CLAUDE_FOOTER]
    seen, ws = _claude_overlay([ade_common.screen_line(x) for x in ghost], state="done", owner="greenlight")
    assert seen["state"] == "finished" and ws["next"]["owner"] == "greenlight", (seen, ws)
    # agy's box too
    seen, ws = _claude_overlay([*AGY_REPORT[:-3], "> leave it as a draft", RULE, AGY_BAR], state="done", owner="greenlight")
    assert ws["next"]["owner"] == "me", (seen, ws)
