"""What an agent asks you reaches the app: Claude's AskUserQuestion picker and plan approval (screens captured from a real
Claude Code TUI, with the demo's text), its question read from the transcript, and a reply that ends its turn on a question."""
import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

if not os.environ.get("GREENLIGHT_HOME"):
    _tmp_home = tempfile.mkdtemp(prefix="gl-question-tests-")
    os.environ["GREENLIGHT_HOME"] = _tmp_home
    atexit.register(shutil.rmtree, _tmp_home, True)
os.environ.setdefault("GREENLIGHT_ME", "octo")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import ade_common  # noqa: E402
import dash  # noqa: E402
import greenlight  # noqa: E402

RULE = "─" * 60
ASK = [RULE, " ☐ Colour theme", "Which colour theme should the demo page use?",
       "❯ 1. Light & minimal", "     A clean white background with dark grey text and a single blue accent colour.",
       "  2. Dark mode", "     A deep charcoal background with soft off-white text and a vivid teal accent.",
       "  3. Warm earth", "     Cream and sand tones with terracotta and olive accents for a friendly feel.",
       "  4. Bold vibrant", "     High-contrast saturated colours such as magenta, yellow and electric blue.",
       "  5. Type something.", RULE, "  6. Chat about this", "Enter to select · ↑/↓ to navigate · Esc to cancel"]
ASK2 = [RULE, "←  ☐ Font size  ☐ Page width  ✔ Submit  →", "What font size should the demo page use?",
        "❯ 1. Small (14px)", "     A compact body size that fits more text on screen.",
        "  2. Medium (16px)", "     The standard web body size.", "  3. Large (18px)", "     A bigger body size.",
        "  4. Type something.", RULE, "  5. Chat about this", "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"]
PLAN = ["  " + RULE, "   Ready to code?", "   Here is Claude's plan:", "  " + "╌" * 60, "   Plan: Add README.md", "   Steps",
        "   1. Create README.md in the repo root with a single line.", "   2. Verify the file exists.", "   3. Commit and open a PR.",
        "  " + "╌" * 60, "  " + RULE, "   Claude has written up a plan and is ready to execute. Would you like to proceed?",
        "   ❯ 1. Yes, and use auto mode", "     2. Yes, manually approve edits", "     3. Tell Claude what to change",
        "        shift+tab to approve with this feedback", "   ctrl+g to edit in Nvim · ~/.claude/plans/plan.md"]
QS = [{"question": "Which colour theme should the demo page use?", "header": "Colour theme", "options": []}]


def test_real_pickers_read_as_waiting_with_their_question():
    for screen in (ASK, ASK2, PLAN):
        assert ade_basement.state("✳ Demo page colour theme", screen, "claude") == "waiting"
    tall = ASK[:4] + ["     a description that wraps", "     onto a second row"] * 4 + ASK[4:]  # 4 options, 2-row descriptions
    assert ade_basement.state("✳ Demo", tall, "claude") == "waiting"
    assert dash.picker(ASK)[0] == "Which colour theme should the demo page use?"  # bare, as Claude Code draws it now
    assert dash.picker(ASK2)[0] == "What font size should the demo page use?"  # under the tab bar
    assert ade_common.prompt_ask(ASK) is None  # a picker isn't a known permission prompt: its words come from the transcript


def test_plan_approval_is_a_known_prompt():
    ask = ade_common.prompt_ask(PLAN)
    assert ask == {"agent": "claude", "kind": "plan", "cmd": "",
                   "text": "Claude has written up a plan and is ready to execute. Would you like to proceed?"}
    assert greenlight.prompt_text({"asking": ask}).endswith("Would you like to proceed?")


def _transcript(home, path, *entries):
    d = home / "projects" / path.replace("/", "-")
    d.mkdir(parents=True, exist_ok=True)
    (d / "s.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))


def _asked(tid="q1", qs=QS):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": "One thing first."},
                                                         {"type": "tool_use", "id": tid, "name": "AskUserQuestion", "input": {"questions": qs}}]}}


def _said(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def test_claude_turn_reads_the_pending_question_and_last_reply(tmp_path):
    with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(tmp_path)}):
        _transcript(tmp_path, "/w/a", _said("Done with step one."), _asked())
        pend, said = ade_common.claude_turn("/w/a")
        assert pend["input"]["questions"] == QS and said == "One thing first."
        assert ade_common.claude_ask("/w/a", ASK) == {"agent": "claude", "kind": "question", "cmd": "",
                                                      "text": "Which colour theme should the demo page use?"}
        assert ade_common.claude_ask("/w/a", PLAN) is None  # its question isn't the one on screen: never stands in
        _transcript(tmp_path, "/w/b", _asked("q2", QS + [{"question": "Page width?"}]))
        assert ade_common.claude_ask("/w/b", ASK2)["text"].endswith("(+1 more)")  # the tab bar proves the picker
        answered = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "q1", "content": "Dark"}]}}
        _transcript(tmp_path, "/w/c", _asked(), answered, _said("Dark it is. Should I also restyle the footer?"))
        assert ade_common.claude_turn("/w/c") == (None, "Dark it is. Should I also restyle the footer?")
        typed = {"type": "user", "message": {"content": "now do the header"}}
        meta = {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": "<reminder>"}]}}
        _transcript(tmp_path, "/w/d", _said("Old reply."), meta)
        assert ade_common.claude_turn("/w/d")[1] == "Old reply."  # a harness note isn't you
        _transcript(tmp_path, "/w/e", _said("Old reply."), typed)
        assert ade_common.claude_turn("/w/e")[1] == ""  # your new prompt: that reply no longer stands
        assert ade_common.claude_turn("/w/none") == (None, "")


def test_native_listing_carries_the_picker_question_and_reply(tmp_path):
    pane = {"handle": "%9", "session": "mc-a", "cwd": "/w/a", "title": "✳ Demo page colour theme", "at": "0", "cmd": "claude"}
    with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(tmp_path)}):
        _transcript(tmp_path, "/w/a", _asked())
        with mock.patch.object(ade_basement, "screen", return_value=ASK):
            kind, s, ask, _ = ade_basement._pane_agent(pane, "/w/a")
        assert (kind, s, ask["text"]) == ("claude", "waiting", "Which colour theme should the demo page use?")
        assert dash.state_of({"agent": {"state": s, "asking": ask}, "next": {"step": "x", "owner": "me", "action": ""}})[1] \
            == "agent is waiting on your answer: Which colour theme should the demo page use?"
        with mock.patch.object(ade_basement, "screen", return_value=PLAN):
            assert ade_basement._pane_agent(pane, "/w/a")[2]["kind"] == "plan"  # the screen's own prompt wins


def _ws(said, owner="agent"):
    return {"id": "w", "agent": {"state": "done", "type": "claude", "pane_key": "basement:%9", "terminal": "%9", "last": said[-400:], "said": said},
            "next": {"step": "reviewed", "owner": owner, "action": "run the reviews"}}


ENDS_ON_ASK = "Verified: 2 defects.\n\nRecord it as pass with defect 1 as minor? Or tell me to record fail first."


def test_scan_holds_a_reply_that_asks_you():
    with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.92, "provider": "haiku"}) as d, \
            mock.patch.object(greenlight, "remember_ask") as rem:
        ws = _ws(ENDS_ON_ASK, owner="greenlight")
        greenlight.agent_overlay(ws, {})
    assert d.call_count == 1 and ws["agent"]["state"] == "waiting" and ws["next"]["owner"] == "me"
    assert ws["agent"]["asking"]["kind"] == "reply" and ws["agent"]["asking"]["said_h"] == ade_common.said_hash(ENDS_ON_ASK)
    assert ws["next"]["action"].startswith("agent is waiting on you: Record it as pass")
    rem.assert_called_once_with("w", "Record it as pass with defect 1 as minor? Or tell me to record fail first.")
    with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.9, "provider": "haiku"}):
        assert greenlight.reply_ask({"said": "Fixed it.\n\n**Needs you:** a reset drops 451 commits, so it's your call.\n\nI saved a memory note."}) \
            == "**Needs you:** a reset drops 451 commits, so it's your call."  # the asking paragraph, not the sign-off after it
    for said, prob, provider in ((ENDS_ON_ASK, 0.2, "haiku"), (ENDS_ON_ASK, 0.99, "local"), ("All done. Merged.", 0.99, "haiku")):
        with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": prob, "provider": provider}) as d, \
                mock.patch.object(greenlight, "remember_ask"):
            ws = _ws(said)
            greenlight.agent_overlay(ws, {})
        assert ws["agent"]["state"] == "done" and "asking" not in ws["agent"], (said, prob, provider)
    assert d.call_count == 0  # a reply with no ask in it costs no model call


def test_a_long_closing_paragraph_keeps_its_question():
    para = "I compared both units against the existing dashboards and the alert rules. " * 5 + "Should I use seconds?"
    with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.9, "provider": "haiku"}), \
            mock.patch.object(greenlight, "remember_ask") as rem:
        ws = _ws("Done.\n\n" + para)
        greenlight.agent_overlay(ws, {})
    text = ws["agent"]["asking"]["text"]
    assert len(text) == 200 and text.startswith("…") and text.endswith("Should I use seconds?")  # the card shows the ask, not its start
    assert rem.call_args.args == ("w", greenlight.prompt_text(ws["agent"]))  # the brief keeps what the card shows


def test_dashboard_keeps_a_reply_ask_until_the_agent_says_more():
    reply = {"agent": "claude", "kind": "reply", "text": "Record it as pass?", "cmd": "", "said_h": ade_common.said_hash(ENDS_ON_ASK)}
    row = {"state": "done"}
    dash.hold_reply(row, reply, {"state": "done", "said": ENDS_ON_ASK})
    assert row == {"state": "waiting", "asking": reply}
    for live in ({"state": "done", "said": "Recorded pass."}, {"state": "working", "said": ENDS_ON_ASK}, None):
        row = {"state": "done"}
        dash.hold_reply(row, reply, live)
        assert row == {"state": "done"}, live


def test_a_reply_ask_holds_while_only_its_background_shells_run():
    reply = {"agent": "claude", "kind": "reply", "text": "Record it as pass?", "cmd": "", "said_h": ade_common.said_hash(ENDS_ON_ASK)}
    row, w = {"state": "waiting", "out_at": 5, "asking": reply}, {"lastOutputAt": 5}
    live = {"state": "working", "shells": True, "said": ENDS_ON_ASK}  # its turn ended on the ask, a background shell still runs
    row["state"] = dash.live_state(row, live, w)  # as dash.snapshot applies them
    dash.live_asking(row, live)
    dash.hold_reply(row, reply, live)
    assert row == {"state": "waiting", "out_at": 5, "asking": reply}  # waiting with its question, not a bare "waiting"


def test_a_long_reply_ask_holds_across_the_scan_and_dashboard_cuts():
    said = "Verified it end to end. " * 140 + "\n\nShould I record it as pass, or fail first?"  # over 3000 chars, as 3 of 39 real ones were
    live = said[-4000:]  # ade_basement's listing keeps 4000; greenlight's scan row keeps 3000 of that
    with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.9, "provider": "haiku"}), \
            mock.patch.object(greenlight, "remember_ask"):
        ws = _ws(live[-3000:])
        greenlight.agent_overlay(ws, {})
    row = {"state": "done"}
    dash.hold_reply(row, ws["agent"]["asking"], {"state": "done", "said": live})
    assert row["state"] == "waiting" and row["asking"]["kind"] == "reply"


def test_a_reply_the_screen_sees_waiting_holds_its_ask_on_the_dashboard():
    said = "Review is one layer of defense in depth. " * 100 + "\n\nShould I choose Light or Dark?"  # the real run: reply_ask 0.65, screen 0.82
    seen = {"state": "waiting_for_user", "prob": 0.82, "provider": "haiku"}
    with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.65, "provider": "haiku"}), \
            mock.patch.object(greenlight, "screen", return_value=seen), mock.patch.object(greenlight, "remember_ask") as rem:
        ws = _ws(said[-3000:])
        greenlight.agent_overlay(ws, {})
    assert ws["agent"]["state"] == "waiting" and ws["next"]["owner"] == "me"
    assert ws["agent"]["asking"]["kind"] == "reply" and ws["agent"]["asking"]["text"] == "Should I choose Light or Dark?"
    assert rem.call_args.args == ("w", "Should I choose Light or Dark?")  # kept past the session, as reply_ask's are
    row = dict(ws["agent"], state="done")  # dash.snapshot: the live listing's state over the scan's
    dash.hold_reply(row, ws["agent"]["asking"], {"state": "done", "said": said})
    assert row["state"] == "waiting" and row["asking"]["text"] == "Should I choose Light or Dark?"
    with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.65, "provider": "haiku"}), \
            mock.patch.object(greenlight, "screen", return_value=seen), mock.patch.object(greenlight, "remember_ask"):
        ws = _ws(said)
        ws["agent"]["state"] = "working"  # mid-turn: its said is the last turn's, never an ask
        greenlight.agent_overlay(ws, {})
    assert ws["agent"]["state"] == "waiting" and "asking" not in ws["agent"]


def test_a_long_reply_ending_on_a_question_waits_on_the_models_yes():
    said = "Seconds suit Prometheus and give a wide range. " * 80 + "\n\nShould I use seconds for queue latency metrics?"
    seen = {"state": "finished", "prob": 0.7, "provider": "haiku", "idle_prompt": True}  # as a live run: reply_ask 0.65, screen finished 0.70
    with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.65, "provider": "haiku"}) as d, \
            mock.patch.object(greenlight, "screen", return_value=seen), mock.patch.object(greenlight, "remember_ask"):
        ws = _ws(said[-3000:])
        greenlight.agent_overlay(ws, {})  # a yes/no question, not a choice: the model's yes holds it (a choice holds on a no too, below)
    assert len(d.call_args.args[0]) <= 1000 and d.call_args.args[0].endswith("latency metrics?")  # the model reads its end, not the essay
    assert ws["agent"]["state"] == "waiting" and ws["next"]["owner"] == "me"
    assert ws["agent"]["asking"]["text"] == "Should I use seconds for queue latency metrics?"
    row = dict(ws["agent"], state="done")  # dash.snapshot: the live listing's "done" over the scan's
    dash.hold_reply(row, ws["agent"]["asking"], {"state": "done", "said": said})
    assert row["state"] == "waiting" and row["asking"]["kind"] == "reply"
    for text, value, prob in ((said, False, 0.35), (said + "\n\nI saved a note.", True, 0.65), ("Should I go on? I'll wait. " * 3, True, 0.65)):
        with mock.patch.object(greenlight.decide, "bool", return_value={"value": value, "prob": prob, "provider": "haiku"}), \
                mock.patch.object(greenlight, "screen", return_value=seen), mock.patch.object(greenlight, "remember_ask"):
            ws = _ws(text[-3000:])
            greenlight.agent_overlay(ws, {})
        assert ws["agent"]["state"] == "done" and "asking" not in ws["agent"], (text[-30:], prob)  # a no, or an ask not at its end, still needs SURE


def test_a_closing_direct_choice_holds_whatever_the_model_says():
    # verify round of 9126395b, sample 0, replayed byte for byte: real Haiku answered {value: false, prob: 0.40}
    q = "Which units do you choose for queue latency metrics: milliseconds or seconds?"
    said = ("Comparison sample 0. " + "Seconds suit Prometheus and simplify conversions. Milliseconds read better in dashboards; "
            "either works and both fit the alert rules. " * 30 + " Sample 0.\n\n" + q)
    seen = {"state": "finished", "prob": 0.7, "provider": "haiku", "idle_prompt": True}
    for value, prob, provider in ((False, 0.40, "haiku"), (False, 0.99, "local")):
        with mock.patch.object(greenlight.decide, "bool", return_value={"value": value, "prob": prob, "provider": provider}), \
                mock.patch.object(greenlight, "screen", return_value=seen), mock.patch.object(greenlight, "remember_ask") as rem:
            ws = _ws(said[-3000:], owner="greenlight")
            greenlight.agent_overlay(ws, {})
        assert ws["agent"]["state"] == "waiting" and ws["next"]["owner"] == "me", provider
        assert ws["agent"]["asking"]["text"] == q and rem.call_args.args == ("w", q)
        row = dict(ws["agent"], state="done")  # dash.snapshot: the live listing's "done" over the scan's
        dash.hold_reply(row, ws["agent"]["asking"], {"state": "done", "said": said})
        assert row["state"] == "waiting" and row["asking"]["text"] == q
    for text in ("Should I record it as pass, or fail first?", "**Which one do you want?**"):
        with mock.patch.object(greenlight.decide, "bool", return_value={"value": False, "prob": 0.2, "provider": "haiku"}):
            assert greenlight.reply_ask({"said": "Checked both.\n\n" + text}) == text
    for text in ("Implemented the requested feature. Want me to also add a chart?", "Done. All checks passed.",
                 "Which option you pick is up to you; I went with A. Merged.", "Done. Want me to also add a chart or a table?",
                 "Merged. Anything else, or are we good?", "Pushed. What would you like me to work on next?",
                 "All green. Want me to open the PR now or leave it?", "Would you like me to add tests or docs too?",
                 "Shall I bump the version or leave it?"):
        with mock.patch.object(greenlight.decide, "bool", return_value={"value": False, "prob": 0.2, "provider": "haiku"}):
            assert greenlight.reply_ask({"said": text}) == "", text  # an offer, a report, a choice not asked at the end: the model's no stands


def test_an_optional_choice_after_finished_work_stays_done_on_the_models_no():
    # verify of f7a0e7bf (offer.jsonl and a rerun), replayed byte for byte with real Haiku's recorded answers
    seen = {"state": "finished", "prob": 0.7, "provider": "haiku", "idle_prompt": True}
    for said, prob in (("All requested work is complete and every check passed. Would you like a chart or a table?", 0.08),
                       ("All requested work is complete and every check passed. Want a chart or a table?", 0.08),
                       ("I implemented both features and verified them. Would you prefer a chart or a table for an optional follow-up?", 0.15),
                       ("Shipped and verified. Happy to add either, a chart or a table?", 0.3),
                       ("Done, all tests pass. Any preference between a chart or a table if you want one?", 0.2)):
        with mock.patch.object(greenlight.decide, "bool", return_value={"value": False, "prob": prob, "provider": "haiku"}), \
                mock.patch.object(greenlight, "screen", return_value=seen), mock.patch.object(greenlight, "remember_ask"):
            ws = _ws(said, owner="greenlight")
            greenlight.agent_overlay(ws, {})
        assert ws["agent"]["state"] == "done" and "asking" not in ws["agent"], said
        assert ws["next"]["owner"] == "greenlight", said  # Full send goes on
    # the same openers on a choice the work waits on go to the model, whose yes holds them (real Haiku: 0.93, 0.93)
    for q in ("Would you like milliseconds or seconds?", "Do you want milliseconds or seconds?"):
        with mock.patch.object(greenlight.decide, "bool", return_value={"value": True, "prob": 0.93, "provider": "haiku"}):
            assert greenlight.reply_ask({"said": "Either works for the alert rules.\n\n" + q}) == q


def test_an_offer_whose_context_sits_before_its_closing_choice_stays_done():
    # verify of 1ebc9df5 (model-probe.jsonl), byte for byte with real Haiku's recorded answers: REPLY_Q said no, and the
    # optional-offer question said yes (0.94, 0.92); the weighed essay's choices read 0.04-0.40 there
    def model(opt, ask):
        return lambda state, q, **_: {"value": (p := opt if q == greenlight.REPLY_OPTIONAL_Q else ask) > 0.5, "prob": p, "provider": "haiku"}
    seen = {"state": "finished", "prob": 0.7, "provider": "haiku", "idle_prompt": True}
    for said, opt, ask in (("All requested work is complete and every check passed. As a bonus, I can add either a chart or a "
                            "table. Which would you prefer?", 0.94, 0.2),
                           ("All requested work is complete and every check passed. I can add a visualization if that would "
                            "help. Chart or table?", 0.92, 0.12)):
        with mock.patch.object(greenlight.decide, "bool", side_effect=model(opt, ask)) as d, \
                mock.patch.object(greenlight, "screen", return_value=seen), mock.patch.object(greenlight, "remember_ask"):
            ws = _ws(said, owner="greenlight")
            greenlight.agent_overlay(ws, {})
        assert ws["agent"]["state"] == "done" and "asking" not in ws["agent"], said
        assert ws["next"]["owner"] == "greenlight", said  # Full send goes on
        assert [c.args[1] for c in d.call_args_list] == [greenlight.REPLY_OPTIONAL_Q, greenlight.REPLY_Q]
        with mock.patch.object(greenlight.decide, "bool", side_effect=model(opt, 0.9)):
            assert greenlight.reply_ask({"said": said}) == said  # an offer the model says waits on you still holds
    q = "Which units do you choose for queue latency metrics: milliseconds or seconds?"
    said = "Seconds suit Prometheus. Milliseconds read better in dashboards; either works. " * 30 + "\n\n" + q
    local = {"value": True, "prob": 0.99, "provider": "local"}
    for side in (model(0.40, 0.2), lambda *_, **__: local, Exception("no model")):
        with mock.patch.object(greenlight.decide, "bool", side_effect=side):
            assert greenlight.reply_ask({"said": said}) == q  # a choice the work waits on, a local answer or none: the hold stands


PLAN80 = [  # a real capture of Claude Code's plan approval in an 80-column pane, the whole screen
    '',
    '  ⎿ \xa0/plan to preview',
    '▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔',
    '',
    '  ────────────────────────────────────────────────────────────────────────────',
    '   Ready to code?',
    "   Here is Claude's plan:",
    '',
    '  ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌',
    '   Plan: add README.md',
    '',
    '   Context',
    '',
    '   Repo has no README. Add a one-line one.',
    '',
    '   Steps',
    '',
    '   1. Create README.md at repo root with a single line: # plan80',
    '',
    '   Verification',
    '',
    '   cat README.md shows the one line.',
    '  ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '',
    '  ────────────────────────────────────────────────────────────────────────────',
    '   Would you like to proceed?',
    '',
    '   ❯ 1. Yes, and switch to BYPASS PERMISSIONS (no further prompts) for this',
    '        session',
    '     2. Yes, manually approve edits',
    '     3. Tell Claude what to change',
    '        shift+tab to approve with this feedback',
    '',
    '   ctrl+g to edit in Nvim · …finch-of-3490ae33-bb6d-4557-968a-437e48be87f2.md',
]


def test_a_plan_at_80_columns_keeps_whole_labels_and_no_key_hints():
    ag = {"state": "waiting", "agentType": "claude", "asking": ade_common.prompt_ask(PLAN80)}
    with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": PLAN80})), \
            mock.patch.object(dash, "pending_questions", return_value=None):
        r = dash.ask_user("a")
    assert [(o["key"], o["label"], o["detail"]) for o in r["options"]] == [
        ("1", "Yes, and switch to BYPASS PERMISSIONS (no further prompts) for this session", ""),
        ("2", "Yes, manually approve edits", ""), ("3", "Tell Claude what to change", "")]
    assert dash.picker(ASK)[1]["1"].startswith("A clean white background")  # a description under a short label stays one
    wide = ["  " + "─" * 30, "Which one?", "❯ 1. Keep the current retry policy and its limits", "  2. Type something.", "  " + "─" * 30, "  3. Chat about this"]
    assert dash.menu(wide)[1] == ("2", "Type something.")  # a rule under an option is never its label's wrap


def test_a_stale_option_click_never_types_into_a_done_agent():
    ag = {"state": "done", "agentType": "claude", "said": ENDS_ON_ASK}
    with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": ["❯ "]})), \
            mock.patch.object(greenlight, "orca") as orca, mock.patch.object(dash, "_note_answer"):
        assert "menu" in dash.answer("a", "2", pick=True)["error"]  # the picker was answered in its terminal; the page's click is stale
        assert orca.call_count == 0
        assert dash.answer("a", "record pass")["ok"]  # words still answer its reply
        assert orca.call_args.args == ("terminal", "send", "--terminal", "%9", "--text", "record pass", "--enter")
        assert dash.answer("a", "3")["ok"]  # a typed "3" answers "How many retries should I configure?": only a click is refused
    assert orca.call_args.args == ("terminal", "send", "--terminal", "%9", "--text", "3", "--enter")
    ag["state"] = "waiting"  # a stale "waiting" (an ADE's own signal, or a plain question since): still no menu on screen
    with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": ["❯ "]})), \
            mock.patch.object(greenlight, "orca") as orca, mock.patch.object(dash, "_note_answer"):
        assert "menu" in dash.answer("a", "2", pick=True)["error"]
        assert orca.call_count == 0


def test_a_numbered_list_in_a_done_reply_is_no_picker():
    done = ["● 1. Ran the suite"] + [f"  {i}. another step of the reply" for i in range(2, 9)] + ["   detail row"] * 10 \
        + [RULE, "❯ ", RULE, "  ? for shortcuts"]  # the reply's list (Linux lead glyph ●) above its empty input box
    assert ade_basement.state("✳ Demo", done, "claude") == "done"
    for box in ('❯ Try "create a util logging.py that…"', "❯ commit and push this"):  # its placeholder, or words you typed
        assert ade_basement.state("✳ Demo", done[:-3] + [box] + done[-2:], "claude") == "done", box


def test_ask_user_and_answer_reach_a_done_agent_with_its_reply():
    ag = {"state": "done", "agentType": "claude", "said": ENDS_ON_ASK}
    with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": ["❯ "]})):
        assert dash.ask_user("a") == {"name": "a", "question": ENDS_ON_ASK, "kind": "prompt", "options": []}
    with mock.patch.object(dash, "waiting_term", return_value="stop here") as wt:
        assert dash.answer("a", "record pass") == {"error": "stop here"}
    assert wt.call_args.kwargs == {"done_ok": True}  # an answer, not only a chat, reaches an agent at its prompt


def test_plan_approval_offers_only_its_own_options():
    ag = {"state": "waiting", "agentType": "claude", "asking": ade_common.prompt_ask(PLAN)}
    with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": PLAN})), \
            mock.patch.object(dash, "pending_questions", return_value=None):
        r = dash.ask_user("a")
    assert r["question"].endswith("Would you like to proceed?")
    assert [o["label"] for o in r["options"]] == ["Yes, and use auto mode", "Yes, manually approve edits", "Tell Claude what to change"]
    i = PLAN.index(next(x for x in PLAN if "Would you like to proceed?" in x))
    narrow = PLAN[:i] + ["   Claude has written up a plan and is ready to execute. Would you like", "   to proceed?"] + PLAN[i + 1:]
    ag["asking"] = ade_common.prompt_ask(narrow)
    assert ag["asking"]["kind"] == "plan"  # a narrow pane wraps its question
    with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": narrow})), \
            mock.patch.object(dash, "pending_questions", return_value=None):
        r = dash.ask_user("a")
    assert [o["key"] for o in r["options"]] == ["1", "2", "3"]  # never its steps: a click on "1. Create README.md" approves it
    assert r["options"][0]["label"] == "Yes, and use auto mode"


def test_a_permission_prompt_question_is_never_the_screen_above_it():
    codex = ["› Goal: add a button", "• Running make lint", "  Would you like to run the following command?", "  $ make lint",
             "› 1. Yes, proceed (y)", "  2. No, and tell Codex what to do differently (esc)"]
    claude = [RULE, " Bash command", "   rm -rf build", " Do you want to proceed?", " ❯ 1. Yes", "   2. No"]
    for screen in (codex, claude, PLAN):  # their question comes from the prompt (ask_q) or the last reply, as before
        assert dash.picker(screen)[0] == "", screen
    for screen, cmd in ((codex, "make lint"), (claude, "rm -rf build")):  # what it asks to run, never the narration before it
        ag = {"state": "waiting", "agentType": "codex", "lastAssistantMessage": "I'll check the build", "asking": ade_common.prompt_ask(screen)}
        with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": screen})), \
                mock.patch.object(dash, "pending_questions", return_value=None):
            assert cmd in dash.ask_user("a")["question"], screen


def test_a_new_session_never_shows_the_last_ones_reply(tmp_path):
    with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(tmp_path)}):
        _transcript(tmp_path, "/w/f", _said("Should I open the PR now?"))
        f = next((tmp_path / "projects").glob("*/s.jsonl"))
        os.utime(f, (1000, 1000))
        assert ade_common.claude_turn("/w/f", since_ms=2_000_000) == (None, "")  # a claude opened after it: it hasn't said anything
        assert ade_common.claude_turn("/w/f", since_ms=500_000)[1] == "Should I open the PR now?"


ASK339 = [RULE, "  Ask · Font", "  Which font should the demo page use?", "  ❯ 1. Serif", "       Traditional serif typeface",
          "    2. Sans", "       Clean sans-serif typeface", "    3. Mono", "       Monospaced typeface", "    4. Type something else",
          "  ↑/↓ to navigate · Enter to select · Esc to cancel"]  # Claude Code 2.1.339's single question, captured live at 80 columns
CODEX_APPROVAL = ["• I’ll run the command to fetch the response headers from example.com.",
                  "    ▸ 2 tool calls · Running curl -sI https://example.com", "  Would you like to run the following command?",
                  "  Environment: local", "  Reason: May I run this curl command outside the sandbox to access", "  example.com?",
                  "  $ curl -sI https://example.com", "› 1. Yes, proceed (y)",
                  "  2. Yes, and don't ask again for commands that start with `curl -sI https://", "     example.com` (p)",
                  "  3. No, and tell Codex what to do differently (esc)", "  Press enter to confirm or esc to cancel"]  # Codex 0.174, live


def _ask(ag, tail):
    with mock.patch.object(dash, "waiting_term", return_value=({"path": "/w/a"}, ag, "%9", {"tail": tail})), \
            mock.patch.object(dash, "pending_questions", return_value=None):
        return dash.ask_user("a")


def test_a_single_question_picker_offers_only_its_answers():
    assert ade_basement.state("✳ Demo font", ASK339, "claude") == "waiting"
    q, det = dash.picker(ASK339)
    assert q == "Which font should the demo page use?"  # under its "Ask · Font" header: no transcript needed
    r = _ask({"state": "waiting", "agentType": "claude"}, ASK339)
    assert r["question"] == q
    assert [(o["key"], o["label"], o["detail"]) for o in r["options"]] == [
        ("1", "Serif", "Traditional serif typeface"), ("2", "Sans", "Clean sans-serif typeface"), ("3", "Mono", "Monospaced typeface")]
    # never "Type something else" (a second, typed step in its terminal) nor the footer's key hints as an option's detail


def test_a_codex_approval_keeps_its_wrapped_label_and_no_footer():
    ag = {"state": "waiting", "agentType": "codex", "lastAssistantMessage": "I’ll run the command to fetch the response headers.",
          "asking": ade_common.prompt_ask(CODEX_APPROVAL)}
    r = _ask(ag, CODEX_APPROVAL)
    assert "curl -sI https://example.com" in r["question"] and "fetch" not in r["question"]  # the command, not the narration
    assert [(o["key"], o["label"], o["detail"]) for o in r["options"]] == [
        ("1", "Yes, proceed (y)", ""),
        ("2", "Yes, and don't ask again for commands that start with `curl -sI https:// example.com` (p)", ""),  # no rule: its width is its longest line
        ("3", "No, and tell Codex what to do differently (esc)", "")]


# Codex 0.177.1, request_user_input before any assistant output.
CODEX_QUESTION = [
    "› ASK", "", "", "", "  Question 1/1 (1 unanswered)", "  Which color should the header use?", "",
    "  › 1. Blue (Recommended)  Calm", "    2. Green               Fresh",
    "    3. None of the above   Optionally, add details in notes (tab)", "",
    "  tab to add notes | enter to submit answer | esc to interrupt", "",
]


def test_codex_wrapped_duplicate_question_uses_visible_index():
    tail = [*CODEX_QUESTION[:4], "  Question 2/2 (1 unanswered)", "  Which color should", "  the header use?",
            "", CODEX_QUESTION[7], "    2. Green               Fresh?", *CODEX_QUESTION[9:]]
    question = CODEX_QUESTION[5].strip()
    qs = [{"question": question, "options": []},
          {"question": question, "options": [{}, {"label": "Green", "description": "Fresh?"}]}]
    title, opts, details = dash._codex_labels(dash.menu(tail), qs, tail)
    assert title == question and opts[1] == ("2", "Green") and details["2"] == "Fresh?"
    assert dash._codex_labels(dash.menu(tail), qs[:1], tail) == ("", dash.menu(tail), {})


def test_codex_question_before_output(gl_home, monkeypatch):
    import decisions
    monkeypatch.setattr(decisions, "STATE", gl_home)
    monkeypatch.setenv("CODEX_HOME", str(gl_home))
    root = gl_home / "sessions/2026/01/01"
    root.mkdir(parents=True)
    q = {"question": CODEX_QUESTION[5].strip(), "options": [{"label": "Blue (Recommended)", "description": "Calm"},
                                                           {"label": "Green", "description": "Fresh"}]}
    meta = {"cwd": str(gl_home), "source": "cli", "id": "mine"}
    call = {"type": "function_call", "name": "request_user_input", "call_id": "c", "arguments": json.dumps({"questions": [q]})}
    (root / "rollout-mine.jsonl").write_text("".join(json.dumps({"type": ty, "payload": data}) + "\n"
                                                    for ty, data in [("session_meta", meta), ("response_item", call)]))
    assert not ade_common.draft(CODEX_QUESTION)
    assert not ade_common.draft(CODEX_QUESTION[:-2] + [
        "  tab to add notes | enter to submit all | ←/→ to navigate questions", "  esc to interrupt"])
    assert ade_common.draft(CODEX_QUESTION + ["› keep this"]) == "keep this"
    footer = "  \x1b[1mtab\x1b[0m to add notes\x1b[2m | \x1b[0;1menter\x1b[0m to submit answer\x1b[2m | \x1b[0;1mesc\x1b[0m to interrupt"
    capture = "\n".join([*CODEX_QUESTION[:-2], footer])
    with mock.patch.object(ade_basement, "tmux", return_value=capture):
        assert ade_basement.read("%1", 60)["terminal"]["draft"]  # pasted text lacks a highlighted cursor
    capture = capture.replace("› 1.", "\x1b[1;7m› 1.\x1b[0m")
    with mock.patch.object(ade_basement, "tmux", return_value=capture):
        rd = ade_basement.read("%1", 60)["terminal"]
    ag = {"agentType": "codex", "sessionId": "mine", "state": "waiting"}
    term = ({"path": str(gl_home)}, ag, "%1", rd)
    with mock.patch.object(dash, "waiting_term", return_value=term), mock.patch.object(greenlight, "orca") as send:
        sheet = dash.ask_user("demo")
        assert sheet["options"][1] == {"key": "2", "label": "Green", "detail": "Fresh"}
        assert sheet["options"][2]["label"] == "None of the above"
        assert dash.answer("demo", "2", pick=True)["ok"]
        send.assert_called_once_with("terminal", "send", "--terminal", "%1", "--text", "2")
        assert decisions.load()[-1]["answer"] == "Green"
        assert dash.answer("demo", "3", pick=True)["ok"]
        assert decisions.load()[-1]["answer"] == "None of the above"
        send.return_value = {"terminal": {"tail": ["› "]}}
        assert dash.answer("demo", "Teal")["ok"]
        assert dash.answer_batch("demo", [{**q, "text": "Teal"}])["ok"]
        rd["draft"] = ade_common.draft(CODEX_QUESTION[:-2] + ["  › my note", "  tab or esc to clear notes | enter to submit answer"])
        send.reset_mock()
        assert "unsent" in dash.answer("demo", "2", pick=True)["error"]
        assert "unsent" in dash.answer_batch("demo", [{**q, "text": "Teal"}])["error"]
        send.assert_not_called()


def test_codex_question_and_decision(gl_home, monkeypatch):
    import decisions
    monkeypatch.setattr(decisions, "STATE", gl_home)
    monkeypatch.setenv("CODEX_HOME", str(gl_home))
    root = gl_home / "sessions/2026/01/01"
    root.mkdir(parents=True)
    qs = [{"id": "color", "header": "Color", "question": "Which color?", "options": [{"label": "Blue"}, {"label": "Green"}]}]
    for sid in ("mine", "sibling"):
        f = root / f"rollout-{sid}.jsonl"
        meta = {"cwd": str(gl_home), "source": "cli", "id": sid}
        call = {"type": "function_call", "name": "request_user_input", "call_id": "c",
                "arguments": json.dumps({"questions": qs if sid == "mine" else [{"question": "Sibling?"}]})}
        f.write_text("".join(json.dumps({"type": ty, "payload": data}) + "\n"
                             for ty, data in [("session_meta", meta), ("response_item", call)]))
    tail = ["Which color?", "› 1. Blue", "  2. Green"]
    assert ade_basement.state("", tail, "codex") == "waiting"
    ag = {"agentType": "codex", "sessionId": "mine", "state": "waiting"}
    term = ({"path": str(gl_home)}, ag, "%1", {"tail": tail})
    with mock.patch.object(dash, "waiting_term", return_value=term), mock.patch.object(greenlight, "orca") as send:
        sheet = dash.ask_user("demo")
        assert sheet["question"] == "Which color?" and sheet["questions"] == qs
        assert dash.answer("demo", "2", pick=True)["ok"]
        send.assert_called_once_with("terminal", "send", "--terminal", "%1", "--text", "2")
    rec = decisions.load()[-1]
    assert (rec["workspace"], rec["question"], rec["answer"], rec["choice"]) == ("demo", "Which color?", "Green", 1)
    with (root / "rollout-mine.jsonl").open("a") as out:
        for call_id in ("other", "c"):
            out.write(json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": call_id}}) + "\n")
            out.flush()
            assert dash.pending_questions(str(gl_home), "codex", "mine") == (qs if call_id == "other" else None)
    assert dash.pending_questions(str(gl_home), "agy") is None
    with mock.patch.object(dash, "waiting_term", return_value=term):
        assert dash.ask_user("demo")["questions"] == []
        tail[:] = ["Continue? [y/N]"]
        assert dash.ask_user("demo")["question"] == tail[0]


def test_workspace_batch_records_every_answer_only_on_success(gl_home, monkeypatch):
    import decisions
    monkeypatch.setattr(decisions, "STATE", gl_home)
    answers = [{"question": "Which colors?", "labels": ["Red", "Blue"], "multi": True, "text": "Gold"},
               {"question": "Which shape?", "text": "Circle"}]
    term = ({"path": str(gl_home)}, {"state": "waiting", "agentType": "agy"}, "%2", {"tail": ["Which colors?"]})
    with mock.patch.object(dash, "waiting_term", return_value=term), mock.patch.object(greenlight, "orca") as send:
        term[-1]["draft"] = "unsent"
        assert "error" in dash.answer_batch("demo", answers)
        assert not send.called and not decisions.load()
        term[-1]["draft"] = ""
        assert dash.answer_batch("demo", answers)["via"] == "text"
        assert "Red, Blue, Gold" in send.call_args.args[-2]
    assert [(r["question"], r["answer"]) for r in decisions.load()] == [
        ("Which colors?", "Red, Blue, Gold"), ("Which shape?", "Circle")]


def test_batch_rechecks_the_pane_and_draft_before_sending():
    tail = ["Which color?"]
    initial = ({}, {"state": "waiting"}, "%1", {"tail": tail})
    for handle, rd in [("%1", {"tail": tail, "draft": "unfinished"}), ("%2", {"tail": tail}), ("%1", {"tail": ["New?"]})]:
        fresh = (*initial[:2], handle, rd)
        with mock.patch.object(dash, "waiting_term", side_effect=[initial, fresh]), mock.patch.object(greenlight, "orca") as send:
            assert "error" in dash.answer_batch("demo", [{"question": tail[0], "text": "blue"}])
            send.assert_not_called()


def test_codex_update_prompt_keeps_the_title():
    title = "Update available · 0.177.1 → 0.177.3"
    tail = [title, "› 1. Update now", "  2. Skip", "  3. Skip until next version", "Press enter to continue"]
    assert ade_common.prompt_ask(tail)["kind"] == "update"
    assert _ask({"state": "waiting", "agentType": "codex"}, tail)["question"] == title
