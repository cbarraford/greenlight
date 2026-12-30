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
    assert text == para and text.startswith("I compared both units") and text.endswith("Should I use seconds?")  # keeps full closing paragraph without mid-sentence truncation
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


# Codex 0.177.1 in an 80-column pane, then a 46-column one: descriptions wrap over three rows, and a label beside its own
CODEX_80 = [
    "› ASKTYP", "", "  Question 1/1 (1 unanswered)", "  How should the sync job handle a failed upload?", "",
    "  › 1. Retry with backoff (Recommended)  Handles brief outages on its own, but",
    "                                         a long outage delays the report by up",
    "                                         to an hour.",
    "    2. Fail fast                         You see the failure right away, but",
    "                                         every network blip needs a manual",
    "                                         rerun.",
    "    3. None of the above                 Optionally, add details in notes",
    "                                         (tab)", "",
    "  tab to add notes | enter to submit answer | esc to interrupt"]
CODEX_46 = [
    "  Question 1/1 (1 unanswered)", "  How should the sync job handle a failed", "  upload?", "",
    "  › 1. Retry with backoff      Handles brief", "       (Recommended)           outages on",
    "                               its own, but", "                               a long outage",
    "                               delays the", "                               report by up",
    "                               to an hour.", "    2. Fail fast               You see the",
    "                               failure right", "                               away, but",
    "                               every network", "                               blip needs a",
    "                               manual rerun.", "    3. None of the above       Optionally,",
    "                               add details", "                               in notes",
    "                               (tab)", "",
    "  tab to add notes | enter to submit answer", "  esc to interrupt"]


def test_codex_labels_survive_hyphens_and_rows_that_look_like_menus():
    # Codex 0.177.1 at 60 columns: a label and a description break at their hyphens
    tail = ["  Question 1/1 (1 unanswered)", "  How should the zero-downtime sync job handle a well-known-", "  failed upload?", "",
            "  › 1. Queue for a well-known-later-     Nothing is lost,", "       date and time                     but back-off-",
            "                                         aware rows stay. Press", "                                         Enter to confirm, or",
            "                                         1. Back up first.", "    2. Keep B                            Drop A",
            "    3. None of the above                 Optionally, add", "                                         details in notes",
            "                                         (tab)", "", "  tab to add notes | enter to submit answer", "  esc to interrupt"]
    queue = {"label": "Queue for a well-known-later-date and time",
             "description": "Nothing is lost, but back-off-aware rows stay. Press Enter to confirm, or 1. Back up first."}
    q = {"question": "How should the zero-downtime sync job handle a well-known-failed upload?", "options": [queue, {"label": "Keep B", "description": "Drop A"}]}
    _, opts, details = dash._codex_labels(dash.menu(tail), [q], tail)
    assert opts == [("1", queue["label"]), ("2", "Keep B"), ("3", "None of the above")] and details["1"] == queue["description"]
    stale = {**q, "options": [queue, {"label": "Keep A", "description": "Drop B"}]}  # another rollout's words, in another order
    assert dash._codex_labels(dash.menu(tail), [stale], tail)[1][1] == ("2", "Keep B                            Drop A")


def test_codex_labels_hold_when_the_first_option_is_out_of_the_menus_reach():
    long = [f"                       word{i}" for i in range(34)]  # menu() reads 30 rows
    tail = ["  Question 1/1 (1 unanswered)", "  Which?", "", "  › 1. Long             start", *long, "    2. Skip             Drop it",
            "    3. Keep             Hold it", "", "  tab to add notes | enter to submit answer | esc to interrupt"]
    q = {"question": "Which?", "options": [{"label": "Long", "description": "start " + " ".join(x.strip() for x in long)},
                                           {"label": "Skip", "description": "Drop it"}, {"label": "Keep", "description": "Hold it"}]}
    assert dash._codex_labels(dash.menu(tail), [q], tail)[1] == [("1", "Long"), ("2", "Skip"), ("3", "Keep")]


def test_codex_labels_drop_descriptions_wrapped_over_many_rows():
    qs = [{"question": "How should the sync job handle a failed upload?", "options": [
        {"label": "Retry with backoff (Recommended)",
         "description": "Handles brief outages on its own, but a long outage delays the report by up to an hour."},
        {"label": "Fail fast", "description": "You see the failure right away, but every network blip needs a manual rerun."}]}]
    for tail in (CODEX_80, CODEX_46):
        question, opts, details = dash._codex_labels(dash.menu(tail), qs, tail)
        assert question == qs[0]["question"]
        assert opts == [("1", "Retry with backoff (Recommended)"), ("2", "Fail fast"), ("3", "None of the above")]
        assert details["2"] == qs[0]["options"][1]["description"]


AGY_BAR = "[Claude Sonnet 5.5 ⚡low] ░░░░░░░░░░ 2% | 🖥 box | 📁 repo (main) | ✏️  +0 -0|"
AGY_TOP = ["> Pick a level", "", "● Explored 1 file (brief.md) (ctrl+o to expand)", "", "? Which log level should it use?", "", "Question", "─" * 80, ""]
AGY_ONE = [*AGY_TOP, "Question 1/1: Which log level should it use?", "", "> 1. Debug", "  2. Warning", "  3. Write-in...", "",
           "  ↑/↓ Navigate · enter Select · esc Skip", AGY_BAR]
AGY_WRITE = [*AGY_TOP, "Question 1/1: Which log level should it use?", "", "  1. Debug", "  2. Warning", "> 3. Write-in...", "",
             "  Your answer:", "", "", "", "", "  enter Submit · esc Back", AGY_BAR]
AGY_DONE = [*AGY_TOP[:5], "> Warning", "", "  CHOSE Warning", "", "─" * 80, ">", "─" * 80, AGY_BAR]
AGY_RETRY = "Which retry policy should the nightly synchronisation job use when the upstream API keeps failing with timeouts?"
AGY_LONG = "Exponential backoff with full jitter and a ceiling of five minutes between any two attempts"
# two questions, the first wrapped to the left edge by an 80-column pane, the second one multi-select
AGY_TWO = ["Question 1/2: Which retry policy should the nightly synchronisation job use when", "the upstream API keeps failing with timeouts?", "",
           "> 1. Exponential backoff with full jitter and a ceiling of five minutes between", "any two attempts", "  2. Fail fast", "  3. Write-in...",
           "", "  ↑/↓ Navigate · → Next · enter Select · esc Skip", AGY_BAR]


def _agy_multi(marks, cursor=1):
    rows = [f"[{m}] {o}" for m, o in zip(marks, ("Lint", "Unit tests", "Types"), strict=True)] + ["Write-in..."]
    return ["Question 2/2: Which checks should run?", "", *(f"{'>' if i == cursor else ' '} {i}. {r}" for i, r in enumerate(rows, 1)), "",
            "  ↑/↓ Navigate · ← Back · space Toggle · enter Submit All · esc Skip", AGY_BAR]


class FakeAgy:
    """Antigravity 1.5.30's picker as it took keys live: a digit picks (or toggles) and moves the cursor, Esc skips the question."""
    def __init__(self, *screens):
        self.screens, self.sent, self.got = list(screens), [], []
        self.marks, self.cursor, self.writing, self.box = [" "] * 3, 1, False, ""

    def tail(self):
        if not self.screens:
            return AGY_DONE
        s = _agy_multi(self.marks, self.cursor) if self.screens[0] == "multi" else self.screens[0]
        if not self.writing:
            return s
        foot = max(i for i, x in enumerate(s) if ade_common.AGY_FOOT_RE.match(x))  # a live capture may end at its footer
        return [*(("> " if "Write-in" in x else "  ") + x[2:] if ade_common.AGY_OPTION_RE.fullmatch(x) else x for x in s[:foot]),
                "  Your answer:", f"  {self.box}", "  enter Submit · esc Back", *s[foot + 1:]]

    def next(self, value):
        self.got.append(value)
        self.screens.pop(0)
        self.writing = False

    def orca(self, *args):
        if args[1] == "read":
            return {"terminal": {"tail": self.tail(), "draft": ade_common.draft(self.tail())}}
        text, multi = args[args.index("--text") + 1], self.screens[0] == "multi"
        self.sent.append(text)
        picked = [o for m, o in zip(self.marks, ("Lint", "Unit tests", "Types"), strict=True) if m == "x"] if multi else []
        if self.writing:
            assert "--enter" in args
            self.next([*picked, text] if multi else text)
        elif text == "\r" and multi and self.cursor == 4:
            self.writing = True
        elif text == "\r" and multi:
            self.next(picked)
        elif dict(ade_common.agy_question(self.tail())["options"]).get(text) is None:
            assert text == ade_common.agy_question(self.tail())["write"], f"{text!r} typed into an open picker"
            self.writing = True
        elif multi:
            self.cursor = int(text)
            self.marks[self.cursor - 1] = " " if self.marks[self.cursor - 1] == "x" else "x"
        else:
            self.next(text)
        return {}


def _agy(monkeypatch, gl_home, *screens, state="waiting", qs=None):
    import decisions
    monkeypatch.setattr(decisions, "STATE", gl_home)
    fake = FakeAgy(*screens)
    monkeypatch.setattr(greenlight, "orca", fake.orca)
    monkeypatch.setattr(dash.time, "sleep", lambda _s: None)
    monkeypatch.setattr(dash, "pending_questions", lambda *_a: qs)
    monkeypatch.setattr(dash, "waiting_term", lambda _n, done_ok=False: "its agent isn't waiting" if state == "done" and not done_ok else (
        {"path": str(gl_home)}, {"state": state, "agentType": "agy"}, "%1", fake.orca("terminal", "read")["terminal"]))
    return fake, decisions


def test_agy_question_reads_as_waiting():
    for tail in (AGY_ONE, AGY_WRITE, AGY_TWO, _agy_multi("x  "), AGY_ONE[-7:], [x for x in AGY_ONE if x],
                 [*AGY_TWO[:-2], "  ↑/↓ Navigate · → Next · en", AGY_BAR[:28]],  # a short pane, no blank rows, a 28-column one
                 [*AGY_WRITE[:-2], "  enter Submit · es", AGY_BAR[:19]]):
        assert ade_common.screen_state(tail)["state"] == "waiting_for_user", tail
        assert ade_basement.state("◈ repo", tail) == "waiting"
    assert ade_common.prompt_ask(AGY_ONE) == {"agent": "agy", "kind": "question", "text": "Which log level should it use?", "cmd": ""}
    two = ade_common.agy_question(AGY_TWO)
    assert two["question"] == AGY_RETRY and two["options"] == [("1", AGY_LONG), ("2", "Fail fast")] and two["write"] == "3"
    assert two["checked"] is None and ade_common.agy_question(_agy_multi("x x"))["checked"] == {"1", "3"}
    assert ade_common.draft([*AGY_WRITE[:17], "  my note", *AGY_WRITE[-2:]]) == "my note"
    working = [*AGY_ONE[:5], "> Warning", "⣽  Working...", "─" * 80, ">", "─" * 80, AGY_BAR]
    quoted = [*AGY_ONE[:-1], "● That is how the picker looks.", "─" * 80, ">", "─" * 80, AGY_BAR]
    for tail in (AGY_DONE, working, quoted):
        assert ade_common.agy_question(tail) is None and ade_basement.state("◈ repo", tail) != "waiting"


def test_agy_question_is_never_read_into_another_prompt():
    command = ["Requesting permission for:", "  git status", "Run this command?", "> 1. Yes, run command", "  2. No, cancel", "",
               "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command", AGY_BAR]
    trust = ["● Ran git status", "Do you trust the contents of this project?", "> Yes, I trust this folder", "  No, exit"]
    for above in ([], AGY_ONE, AGY_ONE[:-1]):  # an answered picker left in the scrollback
        assert ade_common.prompt_ask([*above, *command])["kind"] == "command" and ade_common.agy_question([*above, *command]) is None
        assert dash.menu([*above, *command]) == [("1", "Yes, run command"), ("2", "No, cancel")]
        assert ade_common.prompt_ask([*above, *trust])["kind"] == "trust"
        short = ade_common.agy_question([*above, "  1. a step in its reply", "  2. another", *AGY_ONE[-7:]])
        assert (short["question"], short["options"]) == ("", [("1", "Debug"), ("2", "Warning")])


def test_agy_reply_reaches_the_agent_as_given(gl_home, monkeypatch):
    for state in ("waiting", "done"):  # an ADE may still call it done: the picker is open all the same
        for reply, pick, sent, recorded in (("2", True, ["2"], "Warning"), ("Warning", False, ["3", "Warning"], "Warning"),
                                            ("Trace, 1 host only", False, ["3", "Trace, 1 host only"], "Trace, 1 host only")):
            fake, decisions = _agy(monkeypatch, gl_home, AGY_ONE, state=state)
            sheet = dash.ask_user("demo")
            assert (sheet["kind"], sheet["question"]) == ("menu", "Which log level should it use?")
            assert [(o["key"], o["label"]) for o in sheet["options"]] == [("1", "Debug"), ("2", "Warning")]
            assert dash.answer("demo", reply, pick=pick)["ok"]
            assert fake.sent == sent and fake.got == [sent[-1]]
            rec = decisions.load()[-1]
            assert (rec["question"], rec["answer"], rec["options"]) == ("Which log level should it use?", recorded, ["Debug", "Warning"])


def test_agy_question_without_options_takes_words(gl_home, monkeypatch):
    fake, _ = _agy(monkeypatch, gl_home, ["Question 1/1: What should it be called?", "", "> 1. Write-in...", "",
                                          "  ↑/↓ Navigate · enter Write-in · esc Skip", AGY_BAR])
    assert (dash.ask_user("demo")["kind"], dash.ask_user("demo")["options"]) == ("prompt", [])
    assert dash.answer("demo", "Mirror")["ok"] and fake.got == ["Mirror"]


def test_agy_refuses_what_its_picker_cannot_take(gl_home, monkeypatch):
    note = [*AGY_WRITE[:17], "  my note", *AGY_WRITE[-2:]]
    for screen, reply, kw, why in ((AGY_ONE, "9", {"pick": True}, "isn't showing"), (AGY_ONE, "3", {"pick": True}, "isn't showing"),
                                   (AGY_ONE, "why?", {"chat": True}, "answer that first"), (AGY_WRITE, "Warning", {}, "Write-in box is open"),
                                   (note, "2", {"pick": True}, "unsent text"), (AGY_ONE[-7:], "2", {"pick": True}, "too short")):
        for state in ("waiting", "done"):
            fake, decisions = _agy(monkeypatch, gl_home, screen, state=state)
            assert why in dash.answer("demo", reply, **kw)["error"]
            assert not fake.sent and not decisions.load()
    many = ["Question 1/1: Which one?", "", "> 1. o1", *(f"  {i}. o{i}" for i in range(2, 11)), "  11. Write-in...", "", *AGY_ONE[-2:]]
    for reply, kw in (("10", {"pick": True}), ("10", {}), ("another", {})):  # two digits are two keys: "1" would pick o1
        fake, decisions = _agy(monkeypatch, gl_home, many)
        assert "can't take" in dash.answer("demo", reply, **kw)["error"] and not fake.sent and not decisions.load()
    monkeypatch.setattr(FakeAgy, "orca", lambda self, *a, real=FakeAgy.orca: self.sent.append(a[5]) or {} if a[1] == "send" else real(self, *a))
    fake, decisions = _agy(monkeypatch, gl_home, AGY_ONE)  # its box never opened: the words stay unsent
    assert "didn't take" in dash.answer("demo", "Trace")["error"] and fake.sent == ["3"]
    monkeypatch.undo()
    fake, decisions = _agy(monkeypatch, gl_home, AGY_ONE)
    fake.box = "left over"
    assert "didn't take" in dash.answer("demo", "Trace")["error"] and fake.sent == ["3"] and not decisions.load()
    fake, decisions = _agy(monkeypatch, gl_home, AGY_ONE)
    monkeypatch.setattr(greenlight, "orca", lambda *a: {} if a[1] == "send" else fake.orca(*a))  # the key is lost
    assert "didn't take" in dash.answer("demo", "Warning")["error"] and not decisions.load()


def test_agy_batch_answers_each_question_in_its_picker(gl_home, monkeypatch):
    checks = "Which checks should run?"
    qs = [{"question": AGY_RETRY, "options": [AGY_LONG, "Fail fast"]}, {"question": checks, "options": ["Lint", "Unit tests", "Types"], "multiSelect": True}]
    one = {"question": AGY_RETRY, "keys": ["2"], "labels": ["Fail fast"]}
    two = {"question": checks, "keys": ["1", "3"], "labels": ["Lint", "Types"], "multi": True}
    for state, answers, sent, got in (("waiting", [one, two], ["2", "1", "3", "\r"], ["2", ["Lint", "Types"]]),
                               ("done", [{"question": AGY_RETRY, "text": "Twice"}, {**two, "text": "Docs"}],
                                ["3", "Twice", "1", "3", "4", "Docs"], ["Twice", ["Lint", "Types", "Docs"]])):
        fake, decisions = _agy(monkeypatch, gl_home, AGY_TWO, "multi", qs=qs, state=state)
        assert dash.ask_user("demo")["questions"] == qs
        assert dash.answer_batch("demo", answers)["via"] == "keys"
        assert fake.sent == sent and fake.got == got
        assert [r["question"] for r in decisions.load()[-2:]] == [AGY_RETRY, checks]
    fake, _ = _agy(monkeypatch, gl_home, "multi", qs=qs)  # the first one was answered in the workspace
    fake.marks[1] = "x"  # and a box ticked there
    assert dash.ask_user("demo")["questions"] == qs[1:]
    assert "something else" in dash.answer_batch("demo", [one, two])["error"] and not fake.sent
    for odd in ({"labels": ["Types", "Lint"]}, {"labels": ["Lint", "Types", "opt10"]}, {"keys": ["1", "9"]}):
        assert "can't take" in dash.answer_batch("demo", [{**two, **odd}])["error"] and not fake.sent
    assert dash.answer_batch("demo", [two])["ok"] and fake.got == [["Lint", "Types"]]
    fake, _ = _agy(monkeypatch, gl_home, "multi")  # no transcript: its boxes still come as a multi-select
    assert dash.ask_user("demo")["questions"] == [qs[1]]
    many = ["Question 1/1: Which?", "", "> 1. [x] o1", *(f"  {i}. [{'x' if i == 10 else ' '}] o{i}" for i in range(2, 11)), "  11. Write-in...", "", *AGY_ONE[-2:]]
    tens, _ = _agy(monkeypatch, gl_home, many)  # clearing the tenth box takes two keys, the first of them the first box's
    assert "can't take" in dash.answer_batch("demo", [{"question": "Which?", "keys": ["1"], "labels": ["o1"], "multi": True}])["error"] and not tens.sent
    fake, _ = _agy(monkeypatch, gl_home, "multi")
    fake.marks, fake.cursor = ["x", " ", "x"], 4  # ticked there, its cursor left on Write-in: Enter would open the box
    assert "didn't take" in dash.answer_batch("demo", [two])["error"] and not fake.sent


def test_agy_batch_refuses_what_no_picker_shows(gl_home, monkeypatch):
    fake, _ = _agy(monkeypatch, gl_home, AGY_ONE)
    both = {"question": "Which log level should it use?", "keys": ["1"], "labels": ["Debug"], "text": "but quiet"}  # one can be picked
    assert "can't take" in dash.answer_batch("demo", [both])["error"] and not fake.sent
    fake, _ = _agy(monkeypatch, gl_home, AGY_DONE, state="done")
    assert "isn't waiting" in dash.answer_batch("demo", [{**both, "text": ""}])["error"] and not fake.sent


def test_agy_batch_never_answers_a_twin_of_its_question(gl_home, monkeypatch):
    def where(i, *opts):
        return [f"Question {i}/2: Where?", "", f"> 1. {opts[0]}", f"  2. {opts[1]}", "  3. Write-in...", "", *AGY_ONE[-2:]]
    fake, _ = _agy(monkeypatch, gl_home, where(2, "prod", "dev"))  # the first "Where?" was answered in the workspace
    first, second = ({"question": "Where?", "keys": [k], "labels": ["dev"]} for k in "12")
    assert "something else" in dash.answer_batch("demo", [first, second])["error"] and not fake.sent


def test_agy_ignores_another_conversations_options(gl_home, monkeypatch):
    fake, decisions = _agy(monkeypatch, gl_home, AGY_ONE, qs=[{"question": "Which log level should it use?", "options": ["Warning", "Debug"]}])
    assert dash.ask_user("demo")["questions"] == [{"question": "Which log level should it use?", "options": ["Debug", "Warning"], "multiSelect": False}]
    assert dash.answer("demo", "2", pick=True)["ok"] and decisions.load()[-1]["answer"] == "Warning"


def test_agy_batch_records_what_the_picker_took(gl_home, monkeypatch):
    fake, decisions = _agy(monkeypatch, gl_home, AGY_TWO, "multi")
    one = {"question": AGY_RETRY, "keys": ["2"], "labels": ["Fail fast"]}
    assert "can't take" in dash.answer_batch("demo", [one, {"question": "Which checks should run?", "keys": ["1"], "labels": ["Lint", "opt10"]}])["error"]
    assert not fake.sent and not decisions.load()
    assert "something else" in dash.answer_batch("demo", [one, {"question": "Which shape?", "text": "Round"}])["error"]
    assert fake.got == ["2"] and [r["answer"] for r in decisions.load()] == ["Fail fast"]
    fake, _ = _agy(monkeypatch, gl_home, AGY_TWO, "multi")  # no transcript: the sheet knows only the question on screen
    assert dash.answer_batch("demo", [one])["ok"] and fake.got == ["2"]


def test_agy_question_may_hold_a_numbered_list():
    q = ade_common.agy_question(["Question 1/1: Pick a plan:", "  1. fast", "  2. slow", "Which one?", "", "> 1. Plan A", "  2. Plan B", "  3. Write-in...",
                                 "", *AGY_ONE[-2:]])
    assert (q["question"], q["options"]) == ("Pick a plan: 1. fast 2. slow Which one?", [("1", "Plan A"), ("2", "Plan B")])


def test_agy_batch_goes_as_far_as_the_sheet_could(gl_home, monkeypatch):
    def ask(i, q, *opts):
        rows = [*opts, "Write-in..."]
        return [f"Question {i}/3: {q}", "", *(f"{' ' if n > 1 else '>'} {n}. {r}" for n, r in enumerate(rows, 1)), "", *AGY_ONE[-2:]]
    fake, decisions = _agy(monkeypatch, gl_home, ask(1, "Where?", "dev", "prod"), ask(2, "Its name?"), ask(3, "When?", "now", "later"))
    answers = [{"question": "Where?", "keys": ["2"], "labels": ["prod"]}, {"question": "When?", "keys": ["1"], "labels": ["now"]}]  # the sheet has no tab for "Its name?"
    assert "check the answers" in dash.answer_batch("demo", answers)["error"]
    assert fake.sent == ["2"] and [r["answer"] for r in decisions.load()] == ["prod"]
    assert dash.ask_user("demo")["question"] == "Its name?" and dash.answer("demo", "Mirror")["ok"] and dash.answer("demo", "1", pick=True)["ok"]


def test_agy_reads_a_nineteen_column_pane():
    q = ade_common.agy_question(["Question 1/1:", "Integration-first?", "> 1. [ ]", "Integration tests", "  2. [x] Lint", "  3. Write-in...", "  ↑/↓ Navigate · sp"])
    assert (q["question"], q["options"], q["checked"]) == ("Integration-first?", [("1", "Integration tests"), ("2", "Lint")], {"2"})
    q = ade_common.agy_question(["Question 1/1: Why?", "> 1.", "Instrumentation", "  2. Lint", "  3. Write-in...", "  ↑/↓ Navigate · sp"])
    assert (q["options"], q["checked"]) == ([("1", "Instrumentation"), ("2", "Lint")], None)


def test_question_broken_at_a_hyphen_is_on_screen():
    assert ade_common.on_screen([{"question": "How should we configure the new zero-downtime setup?"}], ["  How should we configure the new zero-", "  downtime setup?"])


def test_agy_sheet_and_record_keep_the_transcripts_words(gl_home, monkeypatch):
    # Antigravity breaks a row at a hyphen, where a join can't tell there was no space
    tail = ["Question 1/1: Which approach should the mirror use for its well-known-", "hosts?", "", "> 1. A zero-downtime deploy with a well-",
            "known-fallback path", "  2. Skip", "  3. Write-in...", "", *AGY_ONE[-2:]]
    question, label = "Which approach should the mirror use for its well-known-hosts?", "A zero-downtime deploy with a well-known-fallback path"
    _, decisions = _agy(monkeypatch, gl_home, tail, qs=[{"question": question, "options": [label, "Skip"]}])
    sheet = dash.ask_user("demo")
    assert (sheet["question"], sheet["options"][0]["label"]) == (question, label)
    assert dash.answer("demo", "1", pick=True)["ok"]
    assert (decisions.load()[-1]["question"], decisions.load()[-1]["answer"]) == (question, label)


def test_agy_batch_takes_a_question_longer_than_the_sheet_sends(gl_home, monkeypatch):
    long = " ".join(f"word{i}" for i in range(90)) + "?"
    fake, _ = _agy(monkeypatch, gl_home, [f"Question 1/1: {long}", *AGY_ONE[-7:]])
    assert dash.answer_batch("demo", [{"question": long, "keys": ["2"], "labels": ["Warning"]}])["ok"] and fake.sent == ["2"]


def test_agy_multi_select_flag_reaches_the_sheet(tmp_path):
    f = tmp_path / "transcript.jsonl"
    f.write_text(json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "ask_question", "args": {"questions": [
        {"question": "Which checks?", "options": ["Lint"], "is_multi_select": True}, {"question": "Which shape?", "options": ["Round"]}]}}]}) + "\n")
    assert [q.get("multiSelect") for q in dash._agy_pending_questions(f)] == [True, None]


# Antigravity 1.5.30's picker as the live drive captured it at 7cf10efb (read as "done" then; ask came back empty)
AGY_LIVE = ["Question 1/1: Which log level should it use?", "> 1. Debug", "  2. Warning", "  3. Write-in...",
            "  ↑/↓ Navigate · enter Select · esc Skip"]


def test_agy_live_picker_is_waiting_and_answered_inside_it(gl_home, monkeypatch):
    assert ade_common.screen_state(AGY_LIVE)["state"] == "waiting_for_user"
    assert ade_basement.state("◈ repo", AGY_LIVE) == "waiting"
    for state in ("waiting", "done"):
        for reply, pick, sent, recorded in (("1", True, ["1"], "Debug"), ("Warning", False, ["3", "Warning"], "Warning")):
            fake, decisions = _agy(monkeypatch, gl_home, AGY_LIVE, state=state)
            sheet = dash.ask_user("demo")
            assert sheet["question"] == "Which log level should it use?"
            assert [(o["key"], o["label"]) for o in sheet["options"]] == [("1", "Debug"), ("2", "Warning")]
            res = dash.answer("demo", reply, pick=pick)
            assert res.get("ok"), res
            assert fake.sent == sent and fake.got == [sent[-1]]  # words go into Write-in, never past the open picker
            assert decisions.load()[-1]["answer"] == recorded


def test_codex_80_column_labels_reach_the_sheet_and_the_record(gl_home, monkeypatch):
    import decisions
    monkeypatch.setattr(decisions, "STATE", gl_home)
    monkeypatch.setenv("CODEX_HOME", str(gl_home))
    root = gl_home / "sessions/2026/01/01"
    root.mkdir(parents=True)
    opts = [{"label": "Retry with backoff (Recommended)",
             "description": "Handles brief outages on its own, but a long outage delays the report by up to an hour."},
            {"label": "Fail fast", "description": "You see the failure right away, but every network blip needs a manual rerun."}]
    q = {"question": "How should the sync job handle a failed upload?", "options": opts}
    meta = {"cwd": str(gl_home), "source": "cli", "id": "mine"}
    call = {"type": "function_call", "name": "request_user_input", "call_id": "c", "arguments": json.dumps({"questions": [q]})}
    (root / "rollout-mine.jsonl").write_text("".join(json.dumps({"type": ty, "payload": data}) + "\n"
                                                    for ty, data in [("session_meta", meta), ("response_item", call)]))
    ag = {"agentType": "codex", "sessionId": "mine", "state": "waiting"}
    term = ({"path": str(gl_home)}, ag, "%1", {"tail": CODEX_80, "draft": ade_common.draft(CODEX_80)})
    with mock.patch.object(dash, "waiting_term", return_value=term), mock.patch.object(greenlight, "orca"):
        sheet = dash.ask_user("demo")
        assert [o["label"] for o in sheet["options"]] == ["Retry with backoff (Recommended)", "Fail fast", "None of the above"]
        assert sheet["options"][1]["detail"] == opts[1]["description"]  # three rows of description, none in the label
        for key, label, choice in (("2", "Fail fast", 1), ("3", "None of the above", 2)):  # three rows, then two
            assert dash.answer("demo", key, pick=True)["ok"]
            rec = decisions.load()[-1]
            assert (rec["answer"], rec["choice"]) == (label, choice)
            assert rec["options"][:2] == ["Retry with backoff (Recommended)", "Fail fast"]


def test_a_picker_question_from_the_transcript_is_kept_for_the_next_worker():
    """The screen classifier can read a Claude picker without a structured ask: the transcript's question still stands, so it
    holds the step and Full send publication (orchestrate.open_question) after the session ends."""
    import orchestrate  # noqa: PLC0415
    ask = {"agent": "claude", "kind": "question", "text": "Which colour theme should the demo page use?", "cmd": ""}
    ws = {"id": "wt-picker", "agent": {"state": "waiting", "type": "claude", "pane_key": "t:l", "asking": dict(ask), "last": ""},
          "next": {"step": "ci_green", "owner": "agent", "action": "fix ci"}}
    terms = {"wt-picker": [{"tabId": "t", "leafId": "l", "handle": "%9", "agentIdentity": "claude", "lastOutputAt": 1}]}
    with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": "\n".join(ASK)}}), \
            mock.patch.object(ade_common, "agent_state", return_value={"state": "finished", "prob": .5, "provider": "regex"}):
        greenlight.agent_overlay(ws, terms)
    assert ws["agent"]["asking"] == ask and ws["next"]["owner"] == "me"
    assert orchestrate.open_question({"id": "wt-picker"}) == ask["text"]


def test_codex_batch_records_each_choice_against_its_structured_options(gl_home, monkeypatch):
    """A batch's picked labels are recorded with their question's options and index, read before the answer closes it."""
    import decisions
    monkeypatch.setattr(decisions, "STATE", gl_home)
    monkeypatch.setenv("CODEX_HOME", str(gl_home))
    root = gl_home / "sessions/2026/01/01"
    root.mkdir(parents=True)
    qs = [{"id": "color", "header": "Color", "question": "Which color should the header use?",
           "options": [{"label": "Blue (Recommended)", "description": "Calm"}, {"label": "Green", "description": "Fresh"}]},
          {"id": "size", "header": "Size", "question": "Which size should it be?",
           "options": [{"label": "Small", "description": "Compact"}, {"label": "Large", "description": "Roomy"}]}]
    meta = {"cwd": str(gl_home), "source": "cli", "id": "mine"}
    call = {"type": "function_call", "name": "request_user_input", "call_id": "c", "arguments": json.dumps({"questions": qs})}
    rollout = root / "rollout-mine.jsonl"
    rollout.write_text("".join(json.dumps({"type": ty, "payload": data}) + "\n" for ty, data in [("session_meta", meta), ("response_item", call)]))
    tail = [*CODEX_QUESTION[:4], "  Question 1/2 (2 unanswered)", *CODEX_QUESTION[5:-2],
            "  tab to add notes | enter to submit answer | ←/→ to navigate questions", "  esc to interrupt"]
    term = ({"path": str(gl_home)}, {"agentType": "codex", "sessionId": "mine", "state": "waiting"}, "%1", {"tail": tail})

    def send(*args):  # the answer closes the question, as Codex writes its output
        with rollout.open("a") as f:
            f.write(json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c"}}) + "\n")
        return {"terminal": {"tail": ["› "]}}

    with mock.patch.object(dash, "waiting_term", return_value=term), mock.patch.object(greenlight, "orca", side_effect=send):
        r = dash.answer_batch("demo", [{"question": qs[0]["question"], "keys": ["2"], "labels": ["Green"]},
                                       {"question": qs[1]["question"], "text": "Medium"}])
    assert r["ok"]
    assert [(x["answer"], x["choice"], x["options"]) for x in decisions.load()] == [
        ("Green", 1, ["Blue (Recommended)", "Green"]), ("Medium", None, ["Small", "Large"])]
    # the sheet sends the recommended option without its tag: the record keeps the structured label and its index
    rollout.write_text("".join(json.dumps({"type": ty, "payload": data}) + "\n" for ty, data in [("session_meta", meta), ("response_item", call)]))
    with mock.patch.object(dash, "waiting_term", return_value=term), mock.patch.object(greenlight, "orca", side_effect=send):
        assert dash.answer_batch("demo", [{"question": qs[0]["question"], "keys": ["1"], "labels": ["Blue"]},
                                          {"question": qs[1]["question"], "keys": ["2"], "labels": ["Large"]}])["ok"]
    assert [(x["answer"], x["choice"]) for x in decisions.load()[-2:]] == [("Blue (Recommended)", 0), ("Large", 1)]
    # a transcript with malformed options never costs the answer: it goes, recorded without options
    bad = {**call, "arguments": json.dumps({"questions": [qs[0], {**qs[1], "options": 5}]})}
    rollout.write_text("".join(json.dumps({"type": ty, "payload": data}) + "\n" for ty, data in [("session_meta", meta), ("response_item", bad)]))
    with mock.patch.object(dash, "waiting_term", return_value=term), mock.patch.object(greenlight, "orca", side_effect=send) as sent:
        assert dash.answer_batch("demo", [{"question": qs[0]["question"], "keys": ["2"], "labels": ["Green"]},
                                          {"question": qs[1]["question"], "text": "Medium"}])["ok"]
        assert sent.called
    assert [(x["answer"], x["choice"], x["options"]) for x in decisions.load()[-2:]] == [
        ("Green", 1, ["Blue (Recommended)", "Green"]), ("Medium", None, [])]


def test_agy_batch_records_each_choice_against_its_picker(gl_home, monkeypatch):
    checks = "Which checks should run?"
    qs = [{"question": AGY_RETRY, "options": [AGY_LONG, "Fail fast"]}, {"question": checks, "options": ["Lint", "Unit tests", "Types"], "multiSelect": True}]
    fake, decisions = _agy(monkeypatch, gl_home, AGY_TWO, "multi", qs=qs)
    assert dash.answer_batch("demo", [{"question": AGY_RETRY, "keys": ["2"], "labels": ["Fail fast"]},
                                      {"question": checks, "keys": ["1"], "labels": ["Lint"], "multi": True}])["via"] == "keys"
    assert [(x["answer"], x["choice"], x["options"]) for x in decisions.load()] == [
        ("Fail fast", 1, [AGY_LONG, "Fail fast"]), ("Lint", 0, ["Lint", "Unit tests", "Types"])]


def test_agy_explicit_sid_reads_transcript_when_workspace_uris_empty(gl_home, monkeypatch):
    """A live Antigravity session whose summary row has empty workspace_uris still loads its transcript by explicit sid."""
    import sqlite3
    import decisions
    monkeypatch.setattr(decisions, "STATE", gl_home)
    monkeypatch.setenv("AGY_HOME", str(gl_home))
    ws = gl_home / "repo"
    ws.mkdir()
    sid = "1a3b562e-a076-4d84-926c-f02d3de95359"
    db_path = gl_home / "conversation_summaries.db"
    with sqlite3.connect(db_path) as db:
        db.execute("create table conversation_summaries (conversation_id text, workspace_uris text)")
        db.execute("insert into conversation_summaries values (?, ?)", (sid, ""))
    checks = "Which checks should run?"
    raw_qs = [
        {"question": AGY_RETRY, "options": [AGY_LONG, "Fail fast"], "is_multi_select": False},
        {"question": checks, "options": ["Lint", "Unit tests", "Types"], "is_multi_select": True},
    ]
    tr = gl_home / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
    tr.parent.mkdir(parents=True)
    planner = {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps(raw_qs)}}]}
    tr.write_text(json.dumps(planner) + "\n")

    fake = FakeAgy(AGY_TWO, "multi")
    monkeypatch.setattr(greenlight, "orca", fake.orca)
    monkeypatch.setattr(dash.time, "sleep", lambda _s: None)
    monkeypatch.setattr(dash, "waiting_term", lambda _n, done_ok=False: (
        {"path": str(ws)}, {"state": "waiting", "agentType": "agy", "sessionId": sid, "sessionCwd": str(ws)}, "%1",
        fake.orca("terminal", "read")["terminal"]))

    sheet = dash.ask_user("demo")
    assert [q["question"] for q in sheet["questions"]] == [AGY_RETRY, checks]
    assert sheet["questions"][1]["options"] == ["Lint", "Unit tests", "Types"]
    assert sheet["questions"][1]["multiSelect"] is True

    res = dash.answer_batch("demo", [{"question": AGY_RETRY, "text": "Custom retry"},
                                     {"question": checks, "keys": ["2"], "labels": ["Unit tests"], "multi": True}])
    assert res["ok"] and res["via"] == "keys"
    assert [(x["answer"], x["choice"], x["options"]) for x in decisions.load()] == [
        ("Custom retry", None, [AGY_LONG, "Fail fast"]), ("Unit tests", 1, ["Lint", "Unit tests", "Types"])]

    # Malformed session IDs are rejected without reading disk (even when an escaped path exists).
    escaped = gl_home / "escape" / ".system_generated" / "logs" / "transcript.jsonl"
    escaped.parent.mkdir(parents=True)
    escaped.write_text(json.dumps(planner) + "\n")
    reads = []
    orig_reader = dash._agy_pending_questions
    monkeypatch.setattr(dash, "_agy_pending_questions", lambda f: (reads.append(f), orig_reader(f))[1])
    for bad in ("../escape", "bad/id", ""):
        assert dash.pending_questions(str(ws), "agy", bad) is None
    assert reads == []

    # A transcript already matched through workspace_uris is never read twice, even when no question is pending.
    with sqlite3.connect(db_path) as db:
        db.execute("update conversation_summaries set workspace_uris = ? where conversation_id = ?",
                   (json.dumps([ws.as_uri()]), sid))
    tr.write_text(json.dumps(planner) + "\n" + json.dumps({"type": "GENERIC", "content": "A1: Fail fast"}) + "\n")
    assert dash.pending_questions(str(ws), "agy", sid) is None
    assert reads == [tr]


def test_remember_ask_keeps_long_closing_paragraph_without_600_char_cut(gl_home):
    """A closing paragraph over 600 chars keeps its opening and closing question across remember_ask, _keeps, and _lost_question."""
    import orchestrate

    para = (
        "OPENING_LAYOUT_SUMMARY: "
        + "I checked the existing append layout and compared it against the block layout across every consumer. " * 8
        + "Should I use the append layout?"
    )
    assert len(para) > 850
    greenlight.remember_ask("ws-long", para, 1_700_000_000_000)
    saved = greenlight.asked()["ws-long"]["q"]
    assert saved == para and saved.startswith("OPENING_LAYOUT_SUMMARY:") and saved.endswith("Should I use the append layout?")
    # Repeating the exact same long question in the same session keeps the saved timestamp without rewriting
    ts_before = greenlight.asked()["ws-long"]["ts"]
    with mock.patch.object(greenlight.time, "time", return_value=ts_before + 60):
        greenlight.remember_ask("ws-long", para, 1_700_000_000_000)
    assert greenlight.asked()["ws-long"]["ts"] == ts_before
    # orchestrate.open_question and _lost_question both carry the full question (never cut mid-word at 600 chars)
    row = {"id": "ws-long", "name": "layout-ws", "card": "layout-ws", "agent": {"state": "none"}}
    assert orchestrate.open_question(row) == para
    brief_tail = orchestrate._lost_question(row)
    assert "OPENING_LAYOUT_SUMMARY:" in brief_tail and "Should I use the append layout?" in brief_tail
    # However long the question is, it's saved whole
    huge = "HUGE_OPENING: " + ("context detail sentence. " * 1000) + "Should I use the append layout?"
    greenlight.remember_ask("ws-huge", huge, 1_700_000_000_000)
    saved_huge = greenlight.asked()["ws-huge"]["q"]
    assert saved_huge == huge and saved_huge.startswith("HUGE_OPENING:") and saved_huge.endswith("Should I use the append layout?")


def test_waiting_action_closing_question_never_splits_abbrevs_dates_quotes_or_code():
    """_closing_question / waiting_action keeps whole closing questions even past the 300-char one-line limit."""
    pad = "Audited every migration path and verified all snapshots across hosts. " * 6
    cases = [
        "Deploy at 5 p.m. UTC or wait until Monday?",
        "Should I schedule the cutover for Jan. 5 or wait for the freeze to end?",
        "Ask J. Smith at Acme Inc. Legal before merging?",
        'Should I rename “Are you sure? Yes” to “OK”?',
        "Should I rename 'Are you sure? Yes' to 'OK'?",
        "Should I run git add . && git commit before pushing?",
    ]
    for ask in cases:
        ag = {"state": "waiting", "asking": {"kind": "reply", "text": f"{pad}{ask}"}}
        action = greenlight.waiting_action(ag)
        assert action == f"agent is waiting on you: {ask}", (ask, action)
    # Bounded abbreviation lookback keeps repeated lowercase dots strictly linear (no quadratic blowup)
    import re
    import time
    t0 = time.monotonic()
    big = "word. " * 5000 + "Ship now?"
    assert greenlight._closing_question(big, 300) == "Ship now?"
    assert time.monotonic() - t0 < 0.5
    # Numbered-list questions over 420 chars (plain, inline-code, and bold items) never split at a list number or end on a bare "4."
    for style, items in [
        ("plain", [f"{i}. Keep compatibility layer item {i} across every host so we stop paying for it" for i in range(1, 8)]),
        ("code", [f"{i}. Run `migrate --step={i}` across every host so we stop paying for it" for i in range(1, 8)]),
        ("bold", [f"{i}. **Keep item {i}** across every host so we stop paying for it" for i in range(1, 8)]),
    ]:
        msg = "Which of these should I do first?\n" + "\n".join(items)
        assert len(msg) > 420
        assert greenlight._closing_question(msg, 300) == "Which of these should I do first?", style
        for lim in (110, 200, 260, 300, 360):
            clipped = greenlight._clip_words(msg, lim)
            assert clipped.endswith("…") and not re.search(r"\b\d+[.)]…\Z", clipped), (style, lim, clipped)
    # Ordinary sentence-ending number ("Deploy version 42. Should we proceed?") still splits and is never stripped on clip,
    # while inline 3-digit sequential markers ("99. ... 100. ...") are recognized as list markers.
    num_end = f"{pad}Deploy version 42. Should we proceed?"
    assert greenlight._closing_question(num_end, 300) == "Should we proceed?"
    keep_42 = "Ready to deploy version 42. Following up with full verification checks across hosts"
    assert greenlight._clip_words(keep_42, 33).startswith("Ready to deploy version 42.")
    inline_100 = f"{pad}Which item? 99. Keep legacy state 100. Drop legacy state"
    assert greenlight._closing_question(inline_100, 300) == "Which item?"
    assert not greenlight._clip_words("Which item? 99. Keep legacy state 100. Drop legacy state", 41).endswith("100.…")
    # Blank-line-separated list whose last item contains "?" still returns the introducing question from ask_para()
    blank_list_q = "Audited the scripts.\n\nWhich of these should I do first?\n\n1. Option A\n\n2. Option B (or defer it?)"
    assert greenlight.ask_para(blank_list_q) == "Which of these should I do first?"


def test_pending_questions_direct_lookup_bounds_file_opens(gl_home, monkeypatch):
    """When agent_type and sid are known, pending_questions reads the target transcript directly
    instead of scanning all three harnesses' transcript stores."""
    import sqlite3
    import time
    import agent_sessions

    claude_dir = gl_home / "claude"
    codex_dir = gl_home / "codex"
    agy_dir = gl_home / "agy"
    ws = gl_home / "ws"
    for d in (claude_dir, codex_dir, agy_dir, ws):
        d.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("AGY_HOME", str(agy_dir))

    now = time.time()
    older = now - 60

    # Populate Claude project dir with unrelated sessions + 1 target session
    c_sid = "11111111-2222-3333-4444-555555555555"
    c_proj = claude_dir / "projects" / ade_common.project_folder(str(ws))
    c_proj.mkdir(parents=True)
    for i in range(30):
        dummy = c_proj / f"00000000-0000-0000-0000-{i:012d}.jsonl"
        dummy.write_text(
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}}) + "\n"
        )
        os.utime(dummy, (older, older))
    c_q = [{"question": "Ship Claude?", "options": [{"label": "Yes"}]}]
    c_file = c_proj / f"{c_sid}.jsonl"
    c_file.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": c_q}}
    ]}}) + "\n")
    os.utime(c_file, (now, now))

    # Populate Codex with 40 unrelated rollouts + 1 target rollout
    x_sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    day = codex_dir / "sessions" / time.strftime("%Y/%m/%d", time.gmtime())
    day.mkdir(parents=True)
    for i in range(40):
        u_sid = f"c0de0000-0000-0000-0000-{i:012d}"
        dummy = day / f"rollout-2026-12-30T10-00-00-{u_sid}.jsonl"
        dummy.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": f"/other/ws/{i}", "source": "cli", "id": u_sid}}) + "\n"
        )
        os.utime(dummy, (older, older))
    x_q = [{"question": "Ship Codex?", "options": [{"label": "Yes"}]}]
    x_file = day / f"rollout-2026-12-30T11-00-00-{x_sid}.jsonl"
    x_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": str(ws), "source": "cli", "id": x_sid}}) + "\n"
        + json.dumps({"type": "response_item", "payload": {
            "type": "function_call", "name": "request_user_input", "call_id": "c1",
            "arguments": json.dumps({"questions": x_q}),
        }}) + "\n"
    )
    os.utime(x_file, (now, now))

    # Populate agy SQLite DB + 1 target transcript
    a_sid = "99999999-8888-7777-6666-555555555555"
    db_path = agy_dir / "conversation_summaries.db"
    with sqlite3.connect(db_path) as db:
        db.execute("create table conversation_summaries (conversation_id text, workspace_uris text)")
        for i in range(20):
            db.execute("insert into conversation_summaries values (?, ?)", (f"a9000000-0000-0000-0000-{i:012d}", json.dumps([f"file:///other/{i}"])))
        db.execute("insert into conversation_summaries values (?, ?)", (a_sid, json.dumps([ws.as_uri()])))
    a_q = [{"question": "Ship Agy?", "options": ["Yes", "No"]}]
    a_file = agy_dir / "brain" / a_sid / ".system_generated" / "logs" / "transcript.jsonl"
    a_file.parent.mkdir(parents=True)
    a_file.write_text(json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [
        {"name": "ask_question", "args": {"questions": json.dumps(a_q)}}
    ]}) + "\n")
    os.utime(a_file, (now, now))

    def measure(fn):
        agent_sessions.clear_caches()
        opens, sqls = [], []
        orig_open = Path.open
        orig_connect = sqlite3.connect

        def counted_open(self, *a, **kw):
            opens.append(self)
            return orig_open(self, *a, **kw)

        def counted_connect(*a, **kw):
            sqls.append(a[0] if a else "")
            return orig_connect(*a, **kw)

        monkeypatch.setattr(Path, "open", counted_open)
        monkeypatch.setattr(sqlite3, "connect", counted_connect)
        try:
            res = fn()
        finally:
            monkeypatch.setattr(Path, "open", orig_open)
            monkeypatch.setattr(sqlite3, "connect", orig_connect)
        return res, opens, sqls

    # 1. Direct Claude lookup: 1 file open, 0 SQLite, no claude_transcripts directory glob
    with mock.patch.object(ade_common, "claude_transcripts", side_effect=AssertionError("should not glob")):
        got, opens, sqls = measure(lambda: dash.pending_questions(str(ws), "claude", c_sid))
    assert got == c_q
    assert len(opens) == 1 and opens[0] == c_file
    assert sqls == []

    # 2. Direct agy lookup: 1 file open, 0 SQLite
    got, opens, sqls = measure(lambda: dash.pending_questions(str(ws), "agy", a_sid))
    assert got == a_q
    assert len(opens) == 1 and opens[0] == a_file
    assert sqls == []

    # 3. Direct Codex lookup: bounded opens (only the 1 matching rollout, not 40 unrelated ones), 0 SQLite
    got, opens, sqls = measure(lambda: dash.pending_questions(str(ws), "codex", x_sid))
    assert got == x_q
    assert len(opens) <= 2
    assert sqls == []

    # 4. Harness-scoped Claude lookup (no sid): never opens 40 Codex rollouts or agy SQLite
    got, opens, sqls = measure(lambda: dash.pending_questions(str(ws), "claude"))
    assert got == c_q
    assert len(opens) <= 5
    assert sqls == []

    # 5. Direct Claude lookup when question was already answered returns None in 1 open (no fallback scan)
    c_file.write_text(
        c_file.read_text()
        + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "q1"}]}}) + "\n"
    )
    got, opens, sqls = measure(lambda: dash.pending_questions(str(ws), "claude", c_sid))
    assert got is None
    assert len(opens) == 1 and sqls == []


def test_pending_questions_direct_lookup_fallback_and_safety(gl_home, monkeypatch):
    """When the direct session file doesn't exist, pending_questions falls back cleanly without
    scanning unrelated harnesses, and rejects path-traversal session IDs."""
    import sqlite3
    import time

    claude_dir = gl_home / "claude"
    codex_dir = gl_home / "codex"
    agy_dir = gl_home / "agy"
    ws = gl_home / "ws"
    for d in (claude_dir, codex_dir, agy_dir, ws):
        d.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("AGY_HOME", str(agy_dir))

    # Fallback when direct Claude file is absent but transcript_files provides a match
    custom_q = [{"question": "Fallback question?", "options": []}]
    custom_file = gl_home / "fallback-sid.jsonl"
    custom_file.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": custom_q}}
    ]}}) + "\n")
    with mock.patch.object(dash, "transcript_files", return_value=[(custom_file, "claude")]):
        assert dash.pending_questions(str(ws), "claude", "fallback-sid") == custom_q

    # Fallback when direct Claude file is absent on real disk returns None without touching agy SQLite
    db_path = agy_dir / "conversation_summaries.db"
    with sqlite3.connect(db_path) as db:
        db.execute("create table conversation_summaries (conversation_id text, workspace_uris text)")
    with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("should not open agy db")):
        assert dash.pending_questions(str(ws), "claude", "missing-sid-123") is None

    # Fallback for Codex rollout whose filename does not include its payload session id
    day = codex_dir / "sessions" / time.strftime("%Y/%m/%d", time.gmtime())
    day.mkdir(parents=True)
    non_matching_q = [{"question": "Custom rollout name?", "options": []}]
    (day / "rollout-custom-name.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": str(ws), "source": "cli", "id": "payload-only-sid"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": {
            "type": "function_call", "name": "request_user_input", "call_id": "c1",
            "arguments": json.dumps({"questions": non_matching_q}),
        }}) + "\n"
    )
    with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("should not open agy db")):
        assert dash.pending_questions(str(ws), "codex", "payload-only-sid") == non_matching_q

    # Path-traversal session IDs for Claude never escape the project directory
    escaped = claude_dir / "projects" / "escape.jsonl"
    escaped.parent.mkdir(parents=True, exist_ok=True)
    escaped.write_text(custom_file.read_text())
    for bad in ("../escape", "bad/id"):
        assert dash.pending_questions(str(ws), "claude", bad) is None
