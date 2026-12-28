"""uv run python test_dash.py: the state table and layout validation (the page trusts both)."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import os, tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo", GREENLIGHT_TMUX_SOCKET=f"gl-test-{os.getpid()}", GREENLIGHT_USAGE="off")  # before greenlight: never the real ~/.greenlight, glab or usage APIs
with open(os.path.join(os.environ["GREENLIGHT_HOME"], "config.json"), "w") as _f:
    _f.write('{"agents": ["claude", "codex", "agy"]}')  # claude first, whichever CLIs this computer has
import dash


def row(owner="reviewers", step="approved", agent="done", action=""):
    return {"next": {"owner": owner, "step": step, "action": action}, "agent": {"state": agent}}


assert dash.state_of(row(agent="waiting"))[0] == "needs"
assert dash.state_of(row(owner="me", step="error"))[0] == "crashed"
assert dash.state_of(row(owner="me", action="agent logged out: /login"))[0] == "crashed"
assert dash.state_of(row(agent="working"))[0] == "working"
assert dash.state_of(row(owner="ci", step="ci_green"))[0] == "working"
assert dash.state_of(row(owner="ci", step="no_conflicts", action="Checking conflicts")) == ("working", "Checking conflicts")
assert dash.state_of(row(owner="me", step="ready"))[0] == "raised"
assert dash.state_of(row(owner="greenlight", step="review_bot"))[0] == "queued"
assert dash.state_of(row(owner="done", step="done"))[0] == "done"
assert dash.state_of(row())[0] == "quiet"
# nobody is called "parked" or "dependency": those rows say what the step says
assert dash.state_of(row(owner="parked", action="no lifecycle: goal only")) == ("quiet", "no lifecycle: goal only")
assert dash.state_of(row(owner="dependency", action="waiting on !12 to merge first")) == ("quiet", "waiting on !12 to merge first")
assert dash.state_of(row(owner="reviewers", action="waiting on approvals")) == ("quiet", "waiting on reviewers")
# an open MR I'm blocking (blocking.py's scan) needs me, after a waiting agent and a crash; a merged one doesn't
BLK = {"acme/widgets!7": {"reason": "discussion", "why": "2 threads are waiting on you"}}
blk_row = lambda state="opened", **k: row(**k) | {"project": "acme/widgets", "mr": {"iid": 7, "state": state}}
assert dash.state_of(blk_row(owner="ci"), BLK) == ("needs", "You're blocking: 2 threads are waiting on you")
assert dash.state_of(blk_row(state="merged"), BLK)[0] == "quiet" and dash.state_of(blk_row(owner="ci"))[0] == "working"
assert dash.state_of(blk_row(step="error"), BLK)[0] == "crashed"
assert dash.state_of(blk_row(agent="waiting"), BLK) == ("needs", "agent is waiting on your answer")  # its answer box stays
# merged with nothing left: done (the shelf, not a hex) even while its agent is still mid-turn; a question still needs you,
# and a merged MR with post-merge steps left, or an open one, stays working while its agent works
assert dash.state_of(blk_row(state="merged", owner="done", step="done", agent="working")) == ("done", "goal reached")
assert dash.state_of(blk_row(state="merged", owner="done", step="done", agent="waiting"))[0] == "needs"
assert dash.state_of(blk_row(state="merged", owner="agent", step="deploy", agent="working"))[0] == "working"
assert dash.state_of(blk_row(owner="done", step="done", agent="working"))[0] == "working"
# stale scan owner="working" after the agent finished must not stay blue as "CI running"
assert dash.state_of(row(owner="working", step="mr_open", agent="done")) == ("queued", dash.dashboard_rows.NEXT_SCAN if hasattr(dash, "dashboard_rows") else "Waiting for the next scan")
assert dash.state_of(row(owner="working", step="freeform", agent="none", action="run by an Orca automation")) == ("working", "run by an Orca automation")
assert dash.state_of(row(owner="working", step="mr_open", agent="none", action="claude runs here outside Greenlight: waiting")) == ("working", "claude runs here outside Greenlight: waiting")
# live_state preserves scan's confident screen.state="working" on an unchanged pane when fast inventory reports "done"
_sc_work = {"state": "working", "screen": {"state": "working", "prob": 0.9, "provider": "anthropic"}, "read_at": 5000, "pane_key": "basement:%9"}
assert dash.live_state(_sc_work, {"state": "done", "paneKey": "basement:%9"}, {"lastOutputAt": 5000}) == "working"
assert dash.live_state(_sc_work, {"state": "done", "paneKey": "basement:%9"}, {"lastOutputAt": 6000}) == "done"
assert dash.live_state(_sc_work, {"state": "done", "paneKey": "basement:%10"}, {"lastOutputAt": 5000}) == "done"
_sc_low = {**_sc_work, "screen": {"state": "working", "prob": 0.5, "provider": "local"}}
assert dash.live_state(_sc_low, {"state": "done", "paneKey": "basement:%9"}, {"lastOutputAt": 5000}) == "done"

v = dash.validate({"puck": {"widget": "files", "props": {}},  # files can't sit in a puck
                   "tiles": [{"widget": "stat", "props": {"value": "1"}}, {"widget": "script", "props": {}},
                             {"widget": "note", "props": "x"}, {"widget": "kv", "props": {"rows": []}},  # kv repeats the fixed facts
                             {"widget": "spark", "props": {}}, {"widget": "grid", "props": {}}, {"widget": "meter", "props": {}}],
                   "wide": {"widget": "log", "props": {}}})
assert v["puck"] is None and v["wide"] is None
assert [c["widget"] for c in v["tiles"]] == ["stat", "spark", "grid"]  # at most 3
assert dash.validate({"wide": {"widget": "files", "props": {}}})["wide"]["widget"] == "files"
assert dash.validate({"puck": {"widget": "meter", "props": {"value": 5}}})["puck"]["widget"] == "meter"
# answering: a menu only when no empty input box is on screen
assert dash.menu(["Which one?", "❯ 1. Wait for !5187", "  2. Drop the dependency", "  3. Type something."]) == [("1", "Wait for !5187"), ("2", "Drop the dependency"), ("3", "Type something.")]
assert dash.picker([" ☐ Plan", "│ Which way", "│ now?", "❯ 1. Keep it (Recommended)", "     Leave it as is.", "  2. Port it", "     New MR,", "     more review.",
                    "────", "  3. Chat about this", "Enter to select"]) == ("Which way now?", {"1": "Leave it as is.", "2": "New MR, more review."})
assert dash.menu(["  - 1. a list in a message", "  2. more", "────", "❯", "────"]) == []
import json
import tempfile
from pathlib import Path
from unittest import mock
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", {"draft": "half typed", "tail": ["❯"]})), \
        mock.patch.object(dash.greenlight, "orca") as o:
    assert "unsent" in dash.answer("ws", "yes")["error"] and not o.called
# over a menu: a key is pressed as is; anything else is Esc, wait for the picker to close, then one line + Enter
MENU = {"draft": "", "tail": ["❯ 1. FIFO", "  2. Drag"]}
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", MENU)), mock.patch.object(dash.greenlight, "history_file", return_value=Path(tempfile.mkdtemp()) / "h.md"), \
        mock.patch.object(dash.time, "sleep"), mock.patch.object(dash.greenlight, "orca", side_effect=[None, {"terminal": {"tail": MENU["tail"]}}, {"terminal": {"tail": ["❯"]}}, None]) as o:
    assert dash.answer("ws", "Queue order: FIFO.\nCap: 3.")["ok"]
    sent = [c.args for c in o.call_args_list]
    assert sent[0][-1] == "\x1b" and sent[1][1] == "read" and sent[3][-3:] == ("--text", "Queue order: FIFO. Cap: 3.", "--enter")
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", MENU)), mock.patch.object(dash.greenlight, "history_file", return_value=Path(tempfile.mkdtemp()) / "h.md"), \
        mock.patch.object(dash.greenlight, "orca") as o:
    assert dash.answer("ws", "2")["ok"] and o.call_args.args[-2:] == ("--text", "2")
# "Chat about this" (#173): the page offers it as a chat, not as an answer; a chat message picks it, then goes in as a message
CHAT = {"draft": "", "tail": ["│ Which way?", "❯ 1. Keep it", "  2. Port it", "────", "  3. Chat about this", "Enter to select"]}
assert dash.chat_key(dash.menu(CHAT["tail"])) == "3" and dash.chat_key(dash.menu(MENU["tail"])) is None
with mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, {"lastAssistantMessage": "x", "stateStartedAt": 1}, "t1", CHAT)):
    asked = dash.ask_user("ws")
    assert asked["chat"] == "3" and [o["key"] for o in asked["options"]] == ["1", "2"] and asked["said"] == "x", asked  # said: its message before the picker
with mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, {"lastAssistantMessage": "x", "stateStartedAt": None}, "t1", CHAT)):
    asked = dash.ask_user("ws")  # an ADE that can't say when a turn ends or what was said (herdr): no chat, and still no "Chat about this" answer
    assert asked["chat"] is None and [o["key"] for o in asked["options"]] == ["1", "2"], asked
with mock.patch.object(dash, "waiting_term", return_value=({"path": ""}, {"stateStartedAt": 1}, "t1", CHAT)):
    assert dash.ask_user("ws")["chat"] is None  # an ADE that never says what the agent said (basement): no chat
hist = Path(tempfile.mkdtemp()) / "h.md"
PICK, PROMPT = {"stateStartedAt": 1}, {"terminal": {"tail": ["❯"]}}
ps = lambda *states: [{"w1": ({"displayName": "ws"}, {"state": st, "stateStartedAt": at})} for st, at in states]
def chat_send(text, live, orca_calls, pick=PICK, term=CHAT):
    with mock.patch.object(dash, "waiting_term", return_value=({}, pick, "t1", term)), mock.patch.object(dash.greenlight, "history_file", return_value=hist), \
            mock.patch.object(dash.time, "sleep"), mock.patch.object(dash, "live_agents", side_effect=live), \
            mock.patch.object(dash.greenlight, "orca", side_effect=orca_calls) as o:
        return dash.answer("ws", text, chat=True), [c.args for c in o.call_args_list]
# the chat digit, the picker closing, the agent's own "what would you like to clarify?" turn ending, then the message as its own turn
r, sent = chat_send("Why not both?", ps(("waiting", 1), ("working", 2), ("done", 5)), [None, PROMPT, None])
assert r == {"ok": True, "since": 5} and sent[0][-2:] == ("--text", "3") and sent[2][-3:] == ("--text", "Why not both?", "--enter"), (r, sent)
assert "asked the agent about its question" in hist.read_text()
r, sent = chat_send("1", ps(("done", 5)), [None, PROMPT, None])
assert r["ok"] and sent[0][-1] == "3"  # a chat message that's only a digit is still a chat, not option 1
r, sent = chat_send("hm?", ps(("waiting", 7)), [None, PROMPT])
assert "asked something again" in r["error"] and len(sent) == 2  # it asked again (or hit a permission prompt) in its own turn: nothing typed
r, sent = chat_send("Why?", ps(*[("working", 2)] * 90), [None, PROMPT])
assert "still busy" in r["error"] and len(sent) == 2  # never typed into a working agent
r, sent = chat_send("Why?", ps(("waiting", None), ("working", None), ("done", None)), [None, PROMPT, None], pick={"stateStartedAt": None})
assert r == {"ok": True, "since": None} and sent[2][-1] == "--enter"  # no state times (herdr): "working" seen, then "done"
r, sent = chat_send("hm?", [], [], term=MENU)
assert "something else" in r["error"] and not sent  # a picker with no "Chat about this": never Esc it
with mock.patch.object(dash, "waiting_term", return_value=({}, {"state": "done", "stateStartedAt": 9}, "t1", {"draft": "", "tail": ["Two ways:", "1. Keep the cache", "2. Drop it", "❯ try \"keep it\""]})), \
        mock.patch.object(dash.greenlight, "history_file", return_value=hist), mock.patch.object(dash.greenlight, "orca") as o:
    assert dash.answer("ws", "Drop it.", chat=True) == {"ok": True, "since": 9}  # at its prompt, a numbered list in its reply isn't a picker
    assert o.call_args.args[-3:] == ("--text", "Drop it.", "--enter")
    assert dash.answer("ws", " Do both:\r\n- keep the cache  \n\n- log misses\n", chat=True)["ok"]
    assert o.call_args.args[-2] == "Do both:\n- keep the cache\n\n- log misses"  # at its prompt, a reply keeps its lines
with mock.patch.object(dash, "waiting_term", return_value=({}, {"state": "done", "lastAssistantMessage": "x" * 5000}, "t1", {"tail": ["❯"]})):
    assert dash.ask_user("ws") == {"name": "ws", "question": "x" * 5000, "kind": "prompt", "options": []}  # a chat's reply, in full and with no suggestions
with mock.patch.object(dash, "waiting_term", return_value=({}, {"state": "done", "lastAssistantMessage": "OPENING " + "x" * 25000 + " CLOSING_TAIL?"}, "t1", {"tail": ["❯"]})):
    assert dash.ask_user("ws")["question"] == "OPENING " + "x" * 25000 + " CLOSING_TAIL?"  # however long, whole
# a chat's reply ends the agent's turn at its prompt ("done"): only a chat message may go to it, never a plain answer
DONE = {"w1": ({"displayName": "ws", "worktreeId": "w1"}, {"state": "done"})}
TERMS = {"terminals": [{"worktreeId": "w1", "agentIdentity": "claude", "handle": "t1"}]}
with mock.patch.object(dash, "live_agents", return_value=DONE), mock.patch.object(dash.greenlight, "orca", side_effect=[TERMS, {"terminal": {"tail": ["❯"]}}]):
    assert dash.waiting_term("ws", done_ok=True)[2] == "t1"
with mock.patch.object(dash, "live_agents", return_value=DONE):
    assert "isn't waiting" in dash.waiting_term("ws")
# the pending AskUserQuestion comes from the newest transcript, and goes once it has a result
d = tempfile.mkdtemp()
Q = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": [{"question": "Which?", "options": []}]}}]}}
Path(d, "s.jsonl").write_text(json.dumps(Q) + "\n")
with mock.patch.object(dash, "transcript_files", return_value=[(Path(d, "s.jsonl"), "claude")]):
    assert dash.pending_questions("/w")[0]["question"] == "Which?"
    Path(d, "s.jsonl").write_text(json.dumps(Q) + "\n" + json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "q1"}]}}) + "\n")
    assert dash.pending_questions("/w") is None
# a pending question is read from the transcript's tail; a line cut by the seek is skipped
with mock.patch.object(dash, "PENDING_TAIL", 64):
    big = Path(d, "big.jsonl")
    big.write_text("x" * 200 + "\n" + json.dumps(Q) + "\n")
    with mock.patch.object(dash, "transcript_files", return_value=[(big, "claude")]):
        assert dash.pending_questions("/w") is None  # the question's own line is longer than the tail: cut, never half-parsed
    big.write_text(json.dumps({"pad": "y" * 200}) + "\n" + json.dumps({"type": "x"}) + "\n")
    with big.open("rb") as fh:
        assert dash._tail_lines(fh) == ['{"type": "x"}']
sep = Path(d, "sep.jsonl")  # JSON.stringify leaves U+2028 and NEL raw: only \n ends a line
sep.write_text(json.dumps({"t": "a\u2028b\u0085c"}, ensure_ascii=False) + "\n", encoding="utf-8")
with sep.open("rb") as fh:
    assert [json.loads(x)["t"] for x in dash._tail_lines(fh)] == ["a\u2028b\u0085c"]
# answering every question of a picker at once (#answer-sheet)
B = [{"header": "Backoff", "question": "How?", "keys": ["1"], "labels": ["Exponential"]},
     {"header": "Tests", "question": "Which?", "keys": ["1", "2"], "labels": ["Unit", "Integration"], "multi": True},
     {"header": "Other", "question": "Anything else?", "keys": [], "labels": [], "text": "Ship\nit"}]
assert dash.clean_batch([]) is None and dash.clean_batch("x") is None and dash.clean_batch([{"keys": ["1"]}]) is None  # an answer needs a label or text
assert dash.clean_batch([{"keys": ["0", "x", "3"], "labels": ["A"]}])[0]["keys"] == ["3"]
assert dash.batch_text(dash.clean_batch(B)) == "Answers to your questions. Backoff: Exponential. Tests: Unit, Integration. Other: Ship it."
assert dash._answered_tabs(["x", "←  ☒ Repo  ☐ Mechanism  ✔ Submit  →"]) == 1 and dash._answered_tabs(["❯ 1. a"]) is None
TAB0 = ["←  ☐ Repo  ☐ Mechanism  ✔ Submit  →", "│ Which repo?", "❯ 1. api", "  2. greenlight"]
TAB1 = ["←  ☒ Repo  ☐ Mechanism  ✔ Submit  →", "│ How?", "❯ 1. Hook", "  2. Settings"]
REVIEW = ["←  ☒ Repo  ☒ Mechanism  ✔ Submit  →", "Review your answers", "❯ 1. Submit answers", "  2. Cancel"]
two = [{"header": "Repo", "keys": ["2"], "labels": ["greenlight"]}, {"header": "Mechanism", "keys": ["1"], "labels": ["Hook"]}]
with mock.patch.object(dash, "waiting_term", return_value=({}, {"stateStartedAt": 4}, "t1", {"draft": "", "tail": TAB0})), \
        mock.patch.object(dash.greenlight, "history_file", return_value=hist), mock.patch.object(dash.time, "sleep"), \
        mock.patch.object(dash, "_tail", side_effect=[TAB0, TAB1, REVIEW, ["❯"]]), mock.patch.object(dash.greenlight, "orca") as o:
    assert dash.answer_batch("ws", two) == {"ok": True, "since": 4, "via": "keys"}
    assert [c.args[-1] for c in o.call_args_list] == ["2", "1", "1"]  # each pick, then Submit answers
    assert "Repo: greenlight. Mechanism: Hook." in hist.read_text()
# Submit went but the picker didn't close: an error, never a second answer by text
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", {"draft": "", "tail": TAB0})), \
        mock.patch.object(dash.time, "sleep"), mock.patch.object(dash, "_tail", side_effect=[TAB0, TAB1, REVIEW]), \
        mock.patch.object(dash, "_picker_closed", return_value=False), mock.patch.object(dash, "answer") as an, mock.patch.object(dash.greenlight, "orca"):
    assert "didn't take" in dash.answer_batch("ws", two)["error"] and not an.called
# a key went in but the tab bar didn't move: an error, never Esc and a line on top of a half-answered picker
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", {"draft": "", "tail": TAB0})), \
        mock.patch.object(dash.time, "sleep"), mock.patch.object(dash, "_tail", return_value=TAB0), \
        mock.patch.object(dash, "answer") as an, mock.patch.object(dash.greenlight, "orca") as o:
    assert "didn't take" in dash.answer_batch("ws", two)["error"] and not an.called and len(o.call_args_list) == 1
# the picker on screen has a different number of questions: nothing pressed, the text answer instead
TAB3 = ["←  ☐ A  ☐ B  ☐ C  ✔ Submit  →", "│ Which?", "❯ 1. x", "  2. y"]
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", {"draft": "", "tail": TAB3})), \
        mock.patch.object(dash, "_tail", return_value=TAB3), mock.patch.object(dash, "answer", return_value={"ok": True}) as an, \
        mock.patch.object(dash.greenlight, "orca") as o:
    assert dash.answer_batch("ws", two)["via"] == "text" and not [c for c in o.call_args_list if "send" in c.args]
    assert an.call_args.args[1].startswith("Answers to your questions. Repo: greenlight.")
# stale questions (a session that died waiting) over a permission prompt: never Esc it away
PERM = ["Do you want to proceed?", "❯ 1. Yes", "  2. No"]
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", {"draft": "", "tail": PERM})), \
        mock.patch.object(dash, "answer") as an, mock.patch.object(dash.greenlight, "orca") as o:
    assert "something else" in dash.answer_batch("ws", two)["error"] and not an.called
    assert not [c for c in o.call_args_list if "send" in c.args]  # it read the screen, sent nothing
# a trust prompt: never pressed from the sheet, it's confirmed in the workspace
with mock.patch.object(dash, "waiting_term", return_value=({}, {"asking": {"kind": "trust"}}, "t1", {"draft": "", "tail": TAB0})), \
        mock.patch.object(dash, "answer") as an, mock.patch.object(dash.greenlight, "orca") as o:
    assert "trust prompt" in dash.answer_batch("ws", two)["error"] and not an.called and not o.called
assert dash._on_screen([{"question": "Which repo should it go in?"}], ["│ Which repo should it go in?", "❯ 1. a"])
assert not dash._on_screen([{"question": "Which repo?"}], PERM) and not dash._on_screen([], TAB0) and dash._on_screen([{"question": "x"}], TAB0)
# a multi-select answer: Esc, then every answer as one line
with mock.patch.object(dash, "waiting_term", return_value=({}, {"stateStartedAt": 4}, "t1", {"draft": "", "tail": TAB0})), \
        mock.patch.object(dash.time, "sleep"), mock.patch.object(dash, "_tail", return_value=TAB0), \
        mock.patch.object(dash, "answer", return_value={"ok": True, "since": 4}) as an, mock.patch.object(dash.greenlight, "orca"):
    assert dash.answer_batch("ws", B)["via"] == "text" and "Tests: Unit, Integration." in an.call_args.args[1]
with mock.patch.object(dash, "waiting_term", return_value=({}, {}, "t1", {"draft": "half", "tail": TAB0})):
    assert "unsent" in dash.answer_batch("ws", two)["error"]
assert dash.answer_batch("ws", [{"keys": ["1"]}]) == {"error": "no answers to send"}
# console run: never a second agent on a busy tree, never over an unanswered question
from unittest import mock
for st, word in (("working", "working"), ("waiting", "waiting")):
    with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws", "worktreeId": "w1"}, {"state": st})}), \
            mock.patch.object(dash.greenlight, "orca") as o:
        assert word in dash.run("ws", "do it")["error"] and not o.called
# The Answer button must target the waiting pane, even when a finished review has the newest output.
_waiting = {"state": "waiting", "paneKey": "parent:leaf", "lastAssistantMessage": "Which branch?"}
_term = lambda tab, leaf, when: {"worktreeId": "w1", "agentIdentity": "claude", "tabId": tab, "leafId": leaf,
                                "handle": tab, "lastOutputAt": when}
_terminals = {"terminals": [_term("parent", "leaf", 10), _term("review", "leaf", 20)]}
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws", "worktreeId": "w1"}, _waiting)}), \
        mock.patch.object(dash.greenlight, "orca", side_effect=[_terminals, {"terminal": {"tail": ["❯"]}}]) as o:
    assert dash.waiting_term("ws")[2] == "parent"
    assert o.call_args.args == ("terminal", "read", "--terminal", "parent", "--limit", "60")
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws", "worktreeId": "w1"}, _waiting)}), \
        mock.patch.object(dash.greenlight, "orca", return_value=_terminals) as o:
    _waiting["paneKey"] = "missing:leaf"
    assert "no terminal" in dash.answer("ws", "yes")["error"] and o.call_count == 1
    _waiting["paneKey"] = "parent:leaf"
with mock.patch.object(dash, "live_agents", return_value={}):
    assert "no workspace" in dash.run("ws", "do it")["error"]
_row = {"project": "octo/widgets", "name": "ws", "next": {"step": "ci_green"}}
dash.settings("prompt-agent-set", "widgets/ci", json.dumps({"model": "codex:gpt-5.5", "effort": "low"}))
_live = {"w1": ({"displayName": "ws", "worktreeId": "w1"}, {"state": "done"})}
_signed_in = mock.patch.object(dash.harness, "unavailable", return_value=None)
_signed_in.start()  # simulated launches, independent of local logins
_launches = []
def _fake_launch(*a):
    _launches.append(a)
    if a[a.index("--agent") + 1] == "codex":
        raise RuntimeError("usage limit reached")
with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value=_row), \
        mock.patch.object(dash.greenlight, "orca", side_effect=_fake_launch), mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex"]}):
    assert dash.run("ws", "fix it", kind="ci")["agent"] == "claude"
    assert _launches[0][3] == "codex" and _launches[0][-4:] == ("--model", "gpt-5.5", "--effort", "low"), _launches[0]
    assert "--model" not in _launches[1] and _launches[1][3] == "claude"  # never codex's model id on claude
    _launches.clear()
    dash.run("ws", "do it", kind="suggest")  # not a prompt kind: the default agent, no flags
    assert _launches[0][3] == "claude" and "--model" not in _launches[0]
dash.harness.clear_limit("codex")
dash.settings("prompt-agent-set", "widgets/ci", "{}")
assert dash.prompt_agent("widgets", "ci") is None and not dash._agents_file("widgets").exists()
import io  # noqa: E402
# #446: a chat/skill review dispatch (`run --kind review --saved`) carries your saved review prompt, filled, on its agent pick,
# even when the card has no Review move, with the chat's extra text appended as typed (its {mr} not filled)
_rrow = {"project": "octo/widgets", "name": "ws", "next": {"step": "approved", "owner": "reviewers"},
         "mr": {"state": "opened", "role": "reviewer", "iid": 7, "ref": "#7", "web_url": "https://x/pull/7", "title": "Add index"}}
assert not [m for m in dash.moves(_rrow) if m["kind"] == "review"]
dash.settings("prompt-set", "widgets/review", "My review of {mr} ({url}): {title}. Rules: {rules}")
dash.settings("prompt-agent-set", "widgets/review", json.dumps({"model": "codex:gpt-5.5"}))
_launches.clear()
with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value=_rrow), \
        mock.patch.object(dash.greenlight, "orca", side_effect=lambda *a: _launches.append(a)), mock.patch.object(dash.sys, "argv", ["dash.py", "run", "ws", "--kind", "review", "--saved"]), \
        mock.patch.object(dash.sys, "stdin", io.StringIO("Look hard at {mr}'s migration.")), mock.patch.object(dash.ws_state, "record_attempt"):
    dash.main()
_p = _launches[0][_launches[0].index("--prompt") + 1]
assert _launches[0][3] == "codex" and _launches[0][-2:] == ("--model", "gpt-5.5"), _launches[0]
assert _p.startswith("My review of #7 (https://x/pull/7): Add index. Rules: none\n\nLook hard at {mr}'s migration."), _p
for _mr in (None, {**_rrow["mr"], "state": "merged"}):  # nothing to review: no MR, or one no longer open
    with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value={**_rrow, "mr": _mr}):
        assert "no open MR" in dash.run("ws", "", kind="review", saved=True)["error"]
assert "--saved needs" in dash._saved_prompt(_rrow, "ws", "suggest", "x")[1]
dash.settings("prompt-set", "widgets/review", "")
dash.settings("prompt-agent-set", "widgets/review", "{}")
# verify: never a second verifier over unfixed defects; with no pick, a fresh verifier on another agent than the builder's
_vrow = {**_rrow, "next": {"step": "verified", "owner": "agent"}, "mr": {**_rrow["mr"], "role": "author", "verify": {"phase": "fix"}}}
assert "back to the builder" in dash._saved_prompt(_vrow, "ws", "verify", "")[1]
_vrow["mr"]["verify"] = {}
_launches.clear()
with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value=_vrow), \
        mock.patch.object(dash.greenlight, "orca", side_effect=lambda *a: _launches.append(a)), mock.patch.object(dash.ws_state, "record_attempt"), \
        mock.patch.object(dash.ws_state, "load", return_value={"dispatches": [{"agent": "claude", "step": "ci_green"}]}), \
        mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex"]}):
    assert dash.run("ws", "", kind="verify", saved=True)["agent"] == "codex"
    with mock.patch.object(dash, "_scanned_row_for", return_value={**_vrow, "next": {"step": "threads", "owner": "agent"}}), \
            mock.patch.object(dash.ws_state, "record_attempt") as _ra, mock.patch.object(dash.ws_state, "retry_context", return_value="Prior attempt failed X") as _rc:
        assert dash.run("ws", "", kind="verify", saved=True)["agent"] == "codex"  # asked for before the verified step: still not the builder's
        assert not _ra.called and not _rc.called  # no failed `threads` attempt on the card, and no threads failure note for the verifier
_launches.clear()  # the verifier's pick out of tokens: another agent than the builder's (claude), ahead of it in config
def _codex_tired(*a):
    _launches.append(a)
    if "codex" in a:
        raise RuntimeError("You've hit your usage limit")
with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value=_vrow), \
        mock.patch.object(dash.greenlight, "orca", side_effect=_codex_tired), mock.patch.object(dash.ws_state, "record_attempt"), \
        mock.patch.object(dash.ws_state, "load", return_value={"dispatches": [{"agent": "claude", "step": "ci_green"}]}), \
        mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex", "agy"]}):
    _res = dash.run("ws", "", kind="verify", saved=True)
    assert _res.get("agent") == "agy", (_res, [a[3] for a in _launches])
    dash.harness.clear_limit("codex")
    _launches.clear()  # asked for during threads, where the scan handed claude (the builder) the threads work: not a verifier pick
    with mock.patch.object(dash, "_scanned_row_for", return_value={**_vrow, "next": {"step": "threads", "agent": "claude"}}):
        assert dash.run("ws", "", kind="verify", saved=True).get("agent") == "agy", [a[3] for a in _launches]
    dash.harness.clear_limit("codex")
# the dashboard's Verify button runs it unsaved, and over a failed verdict (the builder's fix turn) too: never the builder's
# agent, nor the scan's pick for the builder's turn; recorded as a fresh verifier's try (verified@…), never a verified-fix@…
_fx = {**_vrow, "next": {"step": "verified", "owner": "agent", "agent": "claude"}, "mr": {**_vrow["mr"], "sha": "abc", "verify": {"phase": "fix"}}}
for _r in (_vrow, _fx):
    _launches.clear()
    with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value=_r), \
            mock.patch.object(dash.greenlight, "orca", side_effect=lambda *a: _launches.append(a)), mock.patch.object(dash.ws_state, "record_attempt") as _ra, \
            mock.patch.object(dash.ws_state, "load", return_value={"dispatches": [{"agent": "claude", "step": "ci_green"}]}), \
            mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex"]}):
        assert dash.run("ws", "Verify it", kind="verify")["agent"] == "codex", _r
        assert (_ra.call_args.kwargs["step"], _ra.call_args.kwargs["sig"][:9]) == ("verified", "verified@"), _ra.call_args
# a saved fix beside Verify (the Basement's or an automation's threads): no attempt at the verified step, but a build
with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value=_vrow), \
        mock.patch.object(dash.greenlight, "orca", side_effect=lambda *a: None), mock.patch.object(dash, "_saved_prompt", return_value=("Fix threads", None)), \
        mock.patch.object(dash.ws_state, "record_attempt") as _ra, mock.patch.object(dash.ws_state, "record_activity") as _act:
    dash.run("ws", "", kind="threads", saved=True)
    assert not _ra.called and (_act.call_args.kwargs["role"], _act.call_args.kwargs["step"]) == ("build", "verified"), _act.call_args
    dash.run("ws", "", kind="review", saved=True)
    assert _act.call_count == 1  # a review changes no code: no build
# the Basement's Verify move with no prompt pick starts an agent that didn't build it
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex"]}):
    _vm = next(m for m in dash.moves(_vrow, card={"dispatches": [{"agent": "claude", "step": "ci_green"}]}) if m["kind"] == "verify")
    assert _vm["agent"] == "codex", _vm["agent"]
    _vm = next(m for m in dash.moves(_vrow, card={"dispatches": [{"agent": "codex", "step": "ci_green"}]}) if m["kind"] == "verify")
    assert _vm["agent"] == "claude", _vm["agent"]
# A picked verifier whose model is capped uses an explicit dispatch fallback before the builder, even when that
# fallback is outside the default agents list. The dashboard and Basement share this ordering.
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex"], "model_fallbacks": {"dispatch": ["agy:gemini-3-pro"]}}), \
        mock.patch.object(dash.harness, "is_capped", side_effect=lambda agent, model, now=None: "cooldown" if agent == "codex" else None):
    _pick = ("codex", None, None)
    assert dash.move_launch(_vrow, _pick, "codex", ["codex", "claude"], "claude")[0] == "agy"
    _tried = []
    assert dash._launch_available(lambda engine, model, effort, *, retry: _tried.append(engine), "codex", _pick,
                                  fallback_order=["codex", "claude"], defer_agent="claude")[0] == "agy"
    assert _tried == ["agy"]
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex"], "model_fallbacks": {"dispatch": ["agy:gemini-3-pro"]}}), \
        mock.patch.object(dash.harness, "is_capped", side_effect=lambda agent, model, now=None: "cooldown" if agent == "claude" else None):
    assert dash.move_launch(_vrow, None, "claude", ["claude", "codex"], "agy")[0] == "codex"
    _vm = next(m for m in dash.moves(_vrow, card={"dispatches": [{"agent": "agy", "step": "ci_green"}]}) if m["kind"] == "verify")
    assert _vm["agent"] == "codex", _vm
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["claude", "codex"], "model_fallbacks": {"dispatch": ["agy:gemini-3-pro"]}}):
    assert dash.move_launch(_vrow, ("claude", None, None), "codex", ["codex", "claude"], "claude")[0] == "claude"
# a scan frozen while a newer build lands (#505's verify): codex out of tokens, claude built it, so the scan picked agy; then agy
# fixes threads from the Basement (a real card, a real tree_attempt). Saved Verify and the Verify move both read the card now: claude
_frow = {**_vrow, "card": "ws-frozen", "path": "/w1", "next": {"step": "verified", "owner": "agent", "agent": "agy",
         "action": "Verify changes end to end [codex out of tokens: dispatch with agy]"}}
dash.ws_state.record_attempt("ws-frozen", step="ci_green", agent="claude", kind="ci")
_verify_agent = lambda: next(m["agent"] for m in dash.moves(_frow, card=dash.ws_state.load("ws-frozen")) if m["kind"] == "verify")
with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value=_frow), \
        mock.patch.object(dash.greenlight, "orca", side_effect=lambda *a: _launches.append(a)), \
        mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["codex", "claude", "agy"]}):
    assert _verify_agent() == "agy"  # the scan's fallback: not the builder's (claude), nor codex, out of tokens
    assert dash.tree_attempt("/w1", json.dumps({"agent": "agy", "kind": "threads"}))["ok"]
    assert sys.modules["orchestrate"].last_builder(_frow, dash.ws_state.load("ws-frozen"), ["codex", "claude", "agy"]) == "agy"  # a threads fix builds
    assert _verify_agent() == "claude"
    _launches.clear()
    assert dash.run("ws", "", kind="verify", saved=True)["agent"] == "claude", [a[3] for a in _launches]
# the agent out of tokens built last itself: claude, an older builder, isn't pushed back behind agy for it
dash.ws_state.record_attempt("ws-tired", step="ci_green", agent="claude", kind="ci")
dash.ws_state.record_attempt("ws-tired", step="threads", agent="codex", kind="threads")
assert sys.modules["orchestrate"].verifier_order(_frow, dash.ws_state.load("ws-tired"), ["codex", "claude", "agy"]) == ["claude", "agy", "codex"]
dash.ws_state.record_attempt("ws-alias", step="ci_green", agent="claude", kind="ci")  # config aliases: the card's names still match
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["codex", "Claude", "antigravity"]}):
    assert next(m["agent"] for m in dash.moves(_frow, card=dash.ws_state.load("ws-alias")) if m["kind"] == "verify") == "agy"
_launches.clear()  # a full-send member's saved fix runs on the full-send model, ahead of the prompt's pick
with mock.patch.object(dash, "live_agents", return_value=_live), mock.patch.object(dash, "_scanned_row_for", return_value={**_vrow, "mr": {**_vrow["mr"], "todo_threads": ["Fix the index"]}, "next": {"step": "threads"}}), \
        mock.patch.object(dash.greenlight, "orca", side_effect=lambda *a: _launches.append(a)), mock.patch.object(dash.ws_state, "record_attempt"), \
        mock.patch.object(dash.fullsend, "is_member", return_value=True), mock.patch.object(dash.fullsend, "route", return_value=("claude", "claude-opus-5-5", "high")):
    assert dash.run("ws", "", kind="threads", saved=True)["agent"] == "claude" and _launches[0][-4:] == ("--model", "claude-opus-5-5", "--effort", "high"), _launches
    assert dash.AUTO_HEAD in _launches[0][_launches[0].index("--prompt") + 1]
    assert "Don't push, post, resolve or retry" not in _launches[0][_launches[0].index("--prompt") + 1]
_signed_in.stop()
assert dash._attempt_step({"next": {"step": "review"}}, "review", True) == "review" and dash._attempt_step({"next": {"step": "threads"}}, "verify", True) is None
assert "stack cascade" in dash._saved_prompt({**_vrow, "next": {"step": "no_conflicts", "cascade": "rebase"}}, "ws", "conflicts", "")[1]
# --unattended: an automation's CI fix goes out under your Auto-run gate (orchestrate._fix_prompt), not "until I say so"
_crow = {**_vrow, "next": {"step": "ci_green"}, "mr": {**_rrow["mr"], "role": "author", "pipeline": "failed"}}
assert "until I say so" in dash._saved_prompt(_crow, "ws", "ci", "")[0]
_up = dash._saved_prompt(_crow, "ws", "ci", "Job 3 is the one.", unattended=True)[0]
assert _up.startswith(dash.AUTO_HEAD) and "Don't push, post, resolve or retry anything until I say so." not in _up and _up.endswith("\n\nJob 3 is the one."), _up
assert "no review move" in dash._saved_prompt(_rrow, "ws", "review", "", unattended=True)[1]  # only the card's own move, as orchestrate
dash.settings("autorun-set", "widgets", json.dumps({"verify": 0}))  # an Auto-run gate on the move is kept, never the bare prompt
_vrun = dash._saved_prompt({**_vrow, "next": {"step": "verified", "owner": "agent"}}, "ws", "verify", "", unattended=True)
assert _vrun[0].startswith(dash.AUTO_HEAD + dash.AUTO["verify"][1][0][1]), _vrun
dash.settings("autorun-set", "widgets", "{}")
import peers  # noqa: E402 - a workspace on another host gets the saved prompt too
assert peers.allowed("dash.py", ["run", "ws", "--kind", "ci", "--saved"]) is None
import chat  # noqa: E402 - the chat's and the skill's dispatch instructions name the command
assert "--saved" in chat.PROMPT and "--kind <review|threads|ci|conflicts|verify> --saved" in (Path(dash.greenlight.ROOT) / "SKILL.md").read_text()
# console transcript: prompts, replies, tool calls; drops reminders, meta and subagent lines
import json
import tempfile
from pathlib import Path
with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as t:
    for d in ({"type": "user", "message": {"content": "<command-name>/some-skill</command-name><command-args></command-args>"}},
              {"type": "user", "message": {"content": "<system-reminder>x</system-reminder>"}},
              {"type": "user", "isMeta": True, "message": {"content": "meta"}},
              {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "sub"}]}},
              {"type": "assistant", "message": {"content": [{"type": "thinking"}, {"type": "text", "text": "hi"},
                                                            {"type": "tool_use", "name": "Bash", "input": {"command": "ls\n -la"}}]}}):
        t.write(json.dumps(d) + "\n")
assert dash._claude_entries(Path(t.name)) == [("user", "/some-skill"), ("assistant", "hi"), ("tool", "Bash ls -la")]
import os, time
# All output's refresh: an entry keeps its id as the session grows (the page appends only unseen ids), and Load earlier pages back
d = Path(tempfile.mkdtemp())
say = lambda n: json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"m{n}"}]}}) + "\n"
(d / "s1.jsonl").write_text("".join(say(n) for n in range(70)))
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws", "path": "/w"}, {})}), \
        mock.patch.object(dash, "transcript_files", side_effect=lambda _: [(d / "s1.jsonl", "claude")]):
    a = dash.transcript("ws")
    assert [e["text"] for e in a["entries"]] == [f"m{n}" for n in range(10, 70)] and a["more"] == "s1:10"
    with (d / "s1.jsonl").open("a") as f:
        f.write(say(70))
    b = dash.transcript("ws")
    old = {e["id"]: e["text"] for e in a["entries"]}
    assert all(old.get(e["id"], e["text"]) == e["text"] for e in b["entries"]), "an entry's id changed meaning as the session grew"
    assert [e["text"] for e in b["entries"] if e["id"] not in old] == ["m70"]
    c = dash.transcript("ws", a["more"])
    assert c["before"] == "s1:10" and [e["text"] for e in c["entries"]][-1] == "m9" and c["entries"][0]["role"] == "sep" and c["more"] is None
    assert all(e["kind"] == "claude" for e in a["entries"]) and a["recent"] == []  # whose words each is; one session: nothing else recent
    # a second session written to just now (a review the agent started) rides along with the newest page, never starved out
    (d / "s0.jsonl").write_text("".join(say(100 + n) for n in range(25)))
    os.utime(d / "s0.jsonl", (time.time() - 5, time.time() - 5))
    with mock.patch.object(dash, "transcript_files", side_effect=lambda _: [(d / "s1.jsonl", "claude"), (d / "s0.jsonl", "codex")]), \
            mock.patch.object(dash, "_codex_entries", dash._claude_entries):
        r = dash.transcript("ws")
        assert [e["text"] for e in r["recent"]] == [f"m{100 + n}" for n in range(5, 25)] and r["recent"][0]["id"] == "s0:5" and r["recent"][0]["kind"] == "codex"
        os.utime(d / "s0.jsonl", (time.time() - 3600, time.time() - 3600))
        assert dash.transcript("ws")["recent"] == [] and dash.transcript("ws", "s1:10")["recent"] == []  # quiet for a while, or Load earlier: none
with mock.patch.object(dash, "live_agents", return_value={}):
    assert dash.transcript("gone", "s1:10") == {"error": "no workspace gone", "before": "s1:10"}  # a failed Load earlier is told from a failed refresh
# park adds or drops "(parked)" on the live goal, and only once
import tempfile
dash.greenlight.STATE = Path(tempfile.mkdtemp())
dash.DASH = dash.greenlight.STATE / "dash"  # cached pages and suggestions too, never the real ~/.greenlight
def parked(comment, on):
    with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws", "worktreeId": "w1", "comment": comment}, {})}), \
            mock.patch.object(dash.greenlight, "orca") as o:
        dash.park("ws", on)
        return o.call_args.args[-1]
assert parked("Merge !5131", True) == "Merge !5131 (parked)"
assert parked("Merge !5131 (parked)", True) == "Merge !5131 (parked)"
assert parked("Merge !5131 (Parked) for now", False) == "Merge !5131 for now"
assert parked("", True) == "(parked)"
# unpark on a workspace greenlight parked by itself (no "(parked)" in its goal) is refused, and writes nothing
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws", "worktreeId": "w1", "comment": "Merge !5131"}, {})}), \
        mock.patch.object(dash.greenlight, "orca") as o:
    assert "nothing to unpark" in dash.park("ws", False)["error"] and not o.called
# auto-park: waiting on another MR or a pause in the goal parks it; never one that needs you
assert dash.auto_parked(row(owner="dependency", step="merge"), {})
assert dash.auto_parked({"next": {"owner": "parked", "step": "parked", "auto": True}, "agent": {}}, {})
assert not dash.auto_parked(row(owner="dependency", step="merge", agent="waiting"), {})  # an agent waits at a prompt
assert not dash.auto_parked(row(owner="dependency", step="merge"), {"steward_drift": {"kind": "head_changed"}})
assert not dash.auto_parked(row(owner="parked", step="parked"), {})  # a park by hand is parked_by_hand's
assert not dash.auto_parked(row(), {})
assert dash.parked_by_hand({"comment": "x (parked)"}, {"mr": {"state": "opened"}})
assert not dash.parked_by_hand({"comment": "x (parked)"}, {"mr": {"state": "merged"}})
# leftover planner workspaces from the old Plan view: greenlight still never drives one, cleanup still keeps it
assert dash.greenlight.evaluate({"goal": "Plan: Retry", "branch": "plan-x"}, None, None)["hidden"]
import cleanup  # a planner has no MR and nothing of its own on its branch: cleanup must not take it for done work
assert cleanup.evaluate({"path": "/x", "branch": "refs/heads/plan-x", "comment": "Plan: Retry"}, None, set())[0] == "keep"
# GitHub PRs: live facts come from gh (checks become jobs), and the puck carries the "#N" ref and forge
GH_MR = {"iid": 23, "state": "opened", "head_pipeline": {"status": "failed", "web_url": "https://github.com/o/r/pull/23/checks"},
         "_checks": [{"name": "unit", "stage": "test", "status": "failed"}], "_discussions": [], "_approved_by": ["alice"],
         "has_conflicts": False, "milestone": None, "labels": ["ui"], "updated_at": "t", "_forge": "github"}
with mock.patch.object(dash.greenlight, "mr_details", return_value=GH_MR) as md, \
        mock.patch.object(dash.greenlight, "gl_all", side_effect=AssertionError("no GitLab call for a GitHub PR")):
    f = dash.mr_facts("o/r", 23, "github")
    assert md.call_args.args == ("o/r", 23, "github")
    assert f["jobs"] == [{"name": "unit", "stage": "test", "status": "failed"}] and f["pipeline"] == "failed" and f["approved_by"] == ["alice"]
(dash.greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [
    {"id": "w1", "name": "ws-gh", "path": "/nonexistent", "project": "octo/greenlight", "forge": "github", "goal": "Merge MR for #20",
     "mr": {"iid": 23, "ref": "#23", "forge": "github", "web_url": "u", "state": "opened", "role": "author"},
     "next": {"step": "ready", "owner": "greenlight", "action": "mark ready for review"}, "agent": {"state": "none", "type": None, "last": "", "said": "x" * 30_000}}]}))
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws-gh", "worktreeId": "w1", "path": "/nonexistent", "comment": "Merge MR for #20",
                                                                  "branch": "refs/heads/b"}, {})}):
    _sn = dash.snapshot()
    pk = _sn["pucks"][0]
assert "said" not in pk["agent"]  # the page reads `last`: a long message goes out once, not twice
assert _sn["scan_started"] is None, "a last.json from before scans kept their start: the page falls back to scanned"
assert (pk["forge"], pk["mr"]["ref"], pk["mr"]["forge"], pk["state"], pk["steps"][0]) == ("github", "#23", "github", "queued", "mr_open")
# pre-PR GitHub workspace: puck still carries top-level forge before any PR exists
_gh_last = (dash.greenlight.STATE / "last.json").read_text()
(dash.greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [
    {"id": "w1", "name": "ws-gh-pre", "path": "/nonexistent", "project": "octo/greenlight", "forge": "github", "goal": "Open PR",
     "mr": None, "next": {"step": "mr_open", "owner": "agent", "action": "open PR"}, "agent": {"state": "none", "type": None, "last": ""}}]}))
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws-gh-pre", "worktreeId": "w1", "path": "/nonexistent", "comment": "Open PR",
                                                                  "branch": "refs/heads/b"}, {})}):
    _sn_pre = dash.snapshot()
assert _sn_pre["pucks"][0]["forge"] == "github" and not _sn_pre["pucks"][0]["mr"], "pre-PR puck carries forge"
(dash.greenlight.STATE / "last.json").write_text(_gh_last)
# a workspace the scan hasn't seen yet (just created) is a puck at once, with its working agent; every puck carries the ADE's repo name,
# which the dashboard matches against the picked projects (a window's paths are older than the workspace)
with mock.patch.object(dash, "live_agents", return_value={
        "w1": ({"displayName": "ws-gh", "worktreeId": "w1", "path": "/nonexistent", "comment": "Merge MR for #20", "branch": "refs/heads/b", "repo": "greenlight"}, {}),
        "w2": ({"displayName": "openai-live-voice", "worktreeId": "w2", "path": "/w/olv", "comment": "Switch voice", "branch": "refs/heads/olv", "repo": "greenlight",
                "agents": [{"state": "working"}]}, {"state": "working", "agentType": "claude"})}):
    _last = json.loads((dash.greenlight.STATE / "last.json").read_text())
    (dash.greenlight.STATE / "last.json").write_text(json.dumps(_last | {"started": 1700000000}))
    _sn = dash.snapshot()
    _pk = {p["name"]: p for p in _sn["pucks"]}
assert _sn["scan_started"] == 1700000000, "the scan's wall-clock start reaches the page (a card action settles on a scan begun after it)"
# greenlight.py's note on a scan that died reaches the footer, until a scan newer than it lands
assert "scan_error" not in _sn
(dash.greenlight.STATE / "scan_error.json").write_text(json.dumps({"ts": 5, "msg": "GitLab login expired", "fix": "run glab auth login, then ↻", "class": "auth", "tool": "glab"}))
assert dash.scan_error(1) == {"msg": "GitLab login expired", "fix": "run glab auth login, then ↻", "ts": 5}
assert dash.scan_error(5) is None and dash.scan_error(9) is None, "a scan that finished after the failure: the footer stops saying it"
# overlapping & same-second scan ordering via started (and legacy fallback when scan_started is absent)
(dash.greenlight.STATE / "scan_error.json").write_text(json.dumps({"ts": 100, "started": 95, "msg": "GitHub rate limited", "fix": "wait a few minutes, then ↻"}))
assert dash.scan_error(100, 90) == {"msg": "GitHub rate limited", "fix": "wait a few minutes, then ↻", "ts": 100}, "same-second failure started after last good scan shows"
assert dash.scan_error(130, 90) == {"msg": "GitHub rate limited", "fix": "wait a few minutes, then ↻", "ts": 100}, "newer fast failure stays visible even when older slow scan finishes later"
assert dash.scan_error(100, 96) is None, "older scan failing late after a newer scan succeeded is suppressed"
assert dash.scan_error(100, None) is None, "legacy last.json without scan_started falls back to ts <= scanned"
# the Basement footer's scan facts (dash.py trees): the last scan's time, and the newer failure riding with it
_lastj = json.loads((dash.greenlight.STATE / "last.json").read_text())
_sf = dash.scan_facts()
assert _sf["scanned"] == _lastj["ts"] and abs(_sf["ts"] - time.time()) < 5 and ("scan_error" in _sf) == bool(dash.scan_error(_lastj["ts"], _lastj.get("started"))), _sf
(dash.greenlight.STATE / "scan_error.json").write_text(json.dumps({"ts": 2000000000, "msg": "GitHub rate limited", "fix": "wait a few minutes, then ↻"}))
assert dash.scan_facts()["scan_error"] == {"msg": "GitHub rate limited", "fix": "wait a few minutes, then ↻", "ts": 2000000000}
_lj_keep = (dash.greenlight.STATE / "last.json").read_text()
(dash.greenlight.STATE / "last.json").write_text("{torn")
assert dash.scan_facts()["scanned"] == 0 and dash.scan_facts()["scan_error"]["ts"] == 2000000000  # no scan on record: the failure still shows
(dash.greenlight.STATE / "last.json").write_text(_lj_keep)
(dash.greenlight.STATE / "scan_error.json").write_text(json.dumps({"ts": 100, "started": 95, "msg": "GitHub rate limited", "fix": "wait a few minutes, then ↻"}))
# snapshot() carries scan_error when newer than last.json, and even when last.json is absent (first-scan failure)
(dash.greenlight.STATE / "scan_error.json").write_text(json.dumps({"ts": 2000000000, "started": 1999999990, "msg": "GitLab login expired", "fix": "run glab auth login --hostname gitlab.com, then ↻"}))
with mock.patch.object(dash, "live_agents", return_value={}):
    _sn_err = dash.snapshot()
    assert _sn_err["scan_error"]["msg"] == "GitLab login expired"
    _last_bak = (dash.greenlight.STATE / "last.json").read_text()
    (dash.greenlight.STATE / "last.json").unlink()
    _sn_first = dash.snapshot()
assert _sn_first["scanned"] == 0 and _sn_first["pucks"] == [] and _sn_first["scan_error"]["msg"] == "GitLab login expired"
(dash.greenlight.STATE / "last.json").write_text(_last_bak)
(dash.greenlight.STATE / "scan_error.json").write_text("{not json")
assert dash.scan_error(1) is None
(dash.greenlight.STATE / "scan_error.json").unlink()
assert (_pk["ws-gh"]["repo"], _pk["openai-live-voice"]["repo"]) == ("greenlight", "greenlight")
assert (_pk["openai-live-voice"]["state"], _pk["openai-live-voice"]["agent"]["state"], _pk["openai-live-voice"]["agent"]["type"]) == ("working", "working", "claude")
# A finished review session may update after the parent session. Both PR workspaces must still reach the Agent view.
_active = {"state": "working", "agentType": "codex", "updatedAt": 10}
_finished = {"state": "done", "agentType": "claude", "updatedAt": 20}
_worktrees = [{"worktreeId": n, "displayName": n, "path": "/w/" + n, "branch": "refs/heads/" + n,
               "repo": "greenlight", "comment": "Merge PR #" + number, "agents": [_active, _finished]}
              for n, number in (("egress-guard", "65"), ("smart-orchestrator", "66"))]
with mock.patch.object(dash.greenlight, "orca", return_value={"worktrees": _worktrees}):
    _selected = dash.live_agents()
assert {n: a["state"] for n, (_, a) in _selected.items()} == {"egress-guard": "working", "smart-orchestrator": "working"}
with mock.patch.object(dash, "live_agents", return_value=_selected):
    _visible = {p["name"]: p for p in dash.snapshot()["pucks"]}
assert {n: _visible[n]["agent"]["state"] for n in _selected} == {"egress-guard": "working", "smart-orchestrator": "working"}
# lifestage.py's place for it rides on the puck (this row predates `life`, so it's worked out here), with the live agent's state on top
assert (pk["life"]["at"], pk["life"]["pile"], pk["life"]["holder"], pk["life"]["suggestion"]["label"]) == ("4.1", "working", "Greenlight", "Mark it ready")
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "ws-gh", "worktreeId": "w1", "path": "/nonexistent", "comment": "Merge MR for #20",
                                                                  "branch": "refs/heads/b"}, {"state": "waiting", "lastAssistantMessage": "Which one?"})}):
    asked = dash.snapshot()["pucks"][0]["life"]
assert (asked["at"], asked["pile"], asked["holder"], asked["suggestion"]["label"]) == ("4.1", "yours", "you", "Answer your agent")
# the hover card's button is written ahead: a snapshot carries the cached step only while it's for the puck's current state
assert pk["suggestion"] is None  # nothing written yet: the app queues `suggest`, the card says "Please wait…"
LIVE = {"w1": ({"displayName": "ws-gh", "worktreeId": "w1", "path": "/nonexistent", "comment": "Merge MR for #20", "branch": "refs/heads/b"}, {})}
def suggestion(cached):
    (dash.DASH / "suggest").mkdir(parents=True, exist_ok=True)
    (dash.DASH / "suggest" / "ws-gh.json").write_text(json.dumps(cached))
    with mock.patch.object(dash, "live_agents", return_value=LIVE):
        return dash.snapshot()["pucks"][0]["suggestion"]
assert suggestion({"sig": pk["sig"], "label": "Mark ready", "prompt": "Mark #23 ready."}) == {"label": "Mark ready", "prompt": "Mark #23 ready.", "advice": ""}
assert suggestion({"sig": "stale", "label": "Mark ready", "prompt": "Mark #23 ready."}) is None  # the state moved on since
assert suggestion({"sig": pk["sig"], "prompt": "Mark #23 ready."}) is None  # an old entry without a label gets rewritten
assert suggestion({"sig": pk["sig"], "label": "", "prompt": "There's an issue with the selected model (gemini-4-hydrogen-medium).", "advice": ""}) is None  # old model errors must be regenerated
assert suggestion({"sig": pk["sig"], "label": "", "prompt": "Mark #23 ready.", "advice": "", "ok": True}) == {"label": "", "prompt": "Mark #23 ready.", "advice": ""}  # a real one-line reply stays cached
with mock.patch.object(dash, "snapshot", return_value={"pucks": [pk]}), mock.patch.object(dash, "ask", side_effect=AssertionError("asked the model for a cached step")):
    (dash.DASH / "suggest" / "ws-gh.json").write_text(json.dumps({"sig": pk["sig"], "label": "Mark ready", "prompt": "Mark #23 ready."}))
    assert dash.suggest("ws-gh")["label"] == "Mark ready"
# a failed model run answers "": `claude -p` prints its error on stdout and exits 1, and that text became the console's
# suggestion, which was then launched into an agent as its task ("There's an issue with the selected model (gemini-...)")
_err = "There's an issue with the selected model (claude-gone-1). It may not exist or you may not have access to it. Run --model to pick a different model.\n"
_run = lambda rc, out: mock.patch.object(dash.subprocess, "run", return_value=_sp_run.CompletedProcess([], rc, stdout=out, stderr=""))
import subprocess as _sp_run
with _run(1, _err):
    assert dash.ask("p", "claude-gone-1", "low") == ""
with _run(0, "Mark ready\nMark #23 ready.\n"):
    assert dash.ask("p", "claude-haiku-5-5", "low") == "Mark ready\nMark #23 ready.\n"
(dash.DASH / "suggest" / "ws-gh.json").unlink()
with mock.patch.object(dash, "snapshot", return_value={"pucks": [pk]}), mock.patch.object(dash, "suggest_facts", return_value={}), _run(1, _err):
    _s = dash.suggest("ws-gh", model="claude-gone-1")
assert "prompt" not in _s and "no answer" in _s["error"] and "issue" not in json.dumps(_s) and not (dash.DASH / "suggest" / "ws-gh.json").exists(), _s  # nothing cached: asked again next time
# a one-line reply (no label line) is cached and answers the next call without asking again
with mock.patch.object(dash, "snapshot", return_value={"pucks": [pk]}), mock.patch.object(dash, "suggest_facts", return_value={}), _run(0, "Mark #23 ready.\n"):
    assert dash.suggest("ws-gh")["prompt"] == "Mark #23 ready."
with mock.patch.object(dash, "snapshot", return_value={"pucks": [pk]}), mock.patch.object(dash, "ask", side_effect=AssertionError("asked again for a cached one-line reply")):
    assert dash.suggest("ws-gh")["prompt"] == "Mark #23 ready."
(dash.DASH / "suggest" / "ws-gh.json").unlink()
# A failed Insights refresh must leave its last good layout in the cache and show an error.
_page_file = dash.DASH / "pages" / "ws-gh.json"
_page_file.parent.mkdir(parents=True, exist_ok=True)
_layout = {"puck": None, "tiles": [{"widget": "note", "title": "Last good", "props": {"text": "ok"}}], "wide": None}
_page_file.write_text(json.dumps({"v": dash.PAGE_V, "sig": dash.sig(pk), "layout": _layout}))
with mock.patch.object(dash, "facts", return_value={"puck": pk}), _run(1, _err):
    _page = dash.page("ws-gh", fresh=True, model="claude-gone-1")
assert _page["layout"] == _layout and "designer returned no layout" in _page["error"]
assert json.loads(_page_file.read_text())["layout"] == _layout
print("ok")
# advice: a rule when you're the blocker or an agent step has no agent; None -> suggest writes it; "" -> no advice at all
_r = lambda step, owner, action="", cmd=None, ag="none", mr=None: {"next": {"step": step, "owner": owner, "action": action, "cmd": cmd},
                                                                 "agent": {"state": ag}, "mr": mr}
assert dash.advice(_r("review", "me", "review it", mr={"pipeline": "failed"})).startswith("CI failed, so read the diff")
assert dash.advice(_r("review", "me", "review it", mr={"pipeline": "success"})).startswith("Read the diff")
assert "replies" in dash.advice(_r("review", "me", "author replied on your threads: re-review"))
assert "approv" not in dash.advice(_r("merge", "me", "mergeable, nothing blocks it: merge it?")).lower()  # no-approval repo
assert dash.advice(_r("merge", "me", "mergeable, nothing blocks it: merge it?")).startswith("Nothing blocks it")
assert dash.advice(_r("merge", "me", "approved and mergeable: merge it?")).startswith("It's approved: merge from here")
assert "sign off deploy" in dash.advice(_r("deploy", "me", "deploy: x Sign it off?", ["python3", "g.py", "signoff", "p", "1", "deploy"]))
assert "rebase" in dash.advice(_r("merge", "me", "GitLab needs a rebase to merge (no conflict): rebase it?"))
assert dash.advice(_r("ci_green", "agent")) == "No agent is on it: run Fix CI."
assert dash.advice(_r("ci_green", "agent", ag="working")) == ""
assert dash.advice(_r("qa", "agent", "qa: x (add the label `qa-ok` when it's met)")) is None  # your own step: the model writes it
assert dash.advice(_r("approved", "reviewers")) == "" and dash.advice(_r("x", "greenlight", ag="waiting")).startswith("Answer")
# a needed advice line makes an old cached suggestion stale; a rule-covered puck doesn't ask for one
assert not dash.fresh_suggest({"sig": "s", "label": "L"}, {"sig": "s", "advice": None})
assert dash.fresh_suggest({"sig": "s", "label": "L", "advice": "Do x."}, {"sig": "s", "advice": None})
assert dash.fresh_suggest({"sig": "s", "label": "L", "advice": ""}, {"sig": "s", "advice": None})  # the model had none: final for this sig
assert dash.fresh_suggest({"sig": "s", "label": "L"}, {"sig": "s", "advice": "rule"})
assert dash.split_advice("Advice: Ask QA to sign it off.\nCheck the QA board for !5.") == ("Ask QA to sign it off.", "Check the QA board for !5.")
assert dash.split_advice("**Advice:** Do x.\nPrompt.") == ("Do x.", "Prompt.") and dash.split_advice("Just a prompt.") == ("", "Just a prompt.")
# progress: no MR is step 0 (mr_open is the implement step); a review checkout is one step; a goal-only tree has none
_p = lambda **k: dash.progress({"project": "o/r", "forge": "gitlab", "mr": None, "next": {"step": "freeform", "owner": "agent"}, **k})
assert _p()[2] == 0 and _p()[1][0] == "mr_open"
assert _p(mr={"role": "review"}, next={"step": "review", "owner": "me"})[1:] == (["review"], 0)
assert _p(forge=None)[1:] == ([], None)
# a merged MR with a step after merge: still your move, on that step, not done
_m = {"project": "o/r", "forge": "gitlab", "mr": {"state": "merged"}, "agent": {"state": "none"}, "next": {"step": "deploy", "owner": "me", "action": "deploy: x Sign it off?"}}
with mock.patch.object(dash.greenlight, "lifecycle", return_value=("o.md", ["mr_open", "merge", "deploy"])):
    assert dash.state_of(_m)[0] == "raised" and dash.progress(_m)[1:] == (["mr_open", "merge", "deploy"], 2)
print("advice ok")
# suggest: the button's short label, then the prompt
assert dash.split_label("Fix failing lint job\nFix the gofmt error in x.go and push.") == ("Fix failing lint job", "Fix the gofmt error in x.go and push.")
assert dash.split_label("Summarize the open review threads now please\nDo it.") == ("Summarize the open review", "Do it.")
assert dash.split_label("Just one line of prompt.") == ("", "Just one line of prompt.")

# the terminal's sidebar: native worktrees with scan overlay
_wt = {"worktrees": [{"path": "/r/a", "displayName": "a", "repo": "r", "branch": "refs/heads/x", "agents": [{"state": "working", "updatedAt": 2}, {"state": "done", "updatedAt": 1}]},
                     {"path": "/r/b", "displayName": "b", "repo": "r", "isArchived": True},
                     {"path": "/native", "repo": "", "isMainWorktree": True}]}
_last = (dash.greenlight.STATE / "last.json").read_text()
(dash.greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [{"path": "/r/a", "name": "r-a", "project": "r",
    "agent": {"state": "waiting"}, "next": {"step": "ci_green", "owner": "agent", "action": ""}, "life": {"stage_name": "Review", "sub_name": "Respond"},
    "mr": {"ref": "!7", "state": "opened", "pipeline": "failed", "pipeline_url": "https://ci/7", "threads": 2, "rebase": True, "author": "x", "by": {"name": "x", "avatar": "u"}}}]}))
with mock.patch.object(dash.ade.get("native"), "call", return_value=_wt):
    _t = dash.trees()
(dash.greenlight.STATE / "last.json").write_text(_last)
assert [(t["ade"], t["path"]) for t in _t] == [("native", "/native"), ("native", "/r/a")], _t
assert all(t["flags"] == dash.harness.interactive("claude", None, cwd=t["path"])[1:] for t in _t), _t  # the Basement's own agent buttons launch with these
for _x in _t:
    _x.pop("flags")
_mr = _t[-1].pop("mr")
assert _mr["pipeline_url"] == "https://ci/7"
assert [m["kind"] for m in _t[-1].pop("moves")] == ["ci"]  # its pipeline failed: Fix CI, though the MR isn't yours
assert _mr["ref"] == "!7" and _mr["threads"] == 2 and _mr["rebase"] and "author" not in _mr and _mr["by"] == {"name": "x", "avatar": "u"}, _mr  # the card byline
# the card's next step is cached under Center's key (dash.suggest_key, the same inputs as the puck's)
assert len(_t[-1].pop("suggest_key")) == 12 and "suggestion_stale" not in _t[-1]
# the live agent (working) wins over the scan's (waiting): not "needs you"
assert _t[-1] == {"ade": "native", "project": "r", "name": "a", "path": "/r/a", "branch": "x", "main": False, "agent": "working",
                  "goal": "", "pinned": False, "active": None, "since": None, "created": None,
                  "puck": "r-a", "state": "working", "why": "agent working",
                  "steps": [], "step_index": None, "step": "ci_green", "owner": "agent", "advice": "", "life": {"stage_name": "Review", "sub_name": "Respond"}}, _t[-1]
# pre-PR GitHub tree item carries forge from scan row before any PR exists
(dash.greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [{"path": "/r/a", "name": "r-a", "project": "octo/r", "forge": "github",
    "agent": {"state": "idle"}, "next": {"step": "mr_open", "owner": "agent", "action": ""}}]}))
with mock.patch.object(dash.ade.get("native"), "call", return_value=_wt):
    _t_gh = dash.trees()
(dash.greenlight.STATE / "last.json").write_text(_last)
assert _t_gh[-1]["forge"] == "github" and "mr" not in _t_gh[-1], _t_gh[-1]

# the workspace menu's Delete: by path, the worktree only; a dirty or unpushed tree (or a pinned one) needs --force, main never goes
import subprocess as _sp
_repo = Path(tempfile.mkdtemp()) / "repo"
_g = lambda *a, cwd=_repo: _sp.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)
_sp.run(["git", "init", "-q", str(_repo)], check=True); _g("commit", "-q", "--allow-empty", "-m", "init")
_wt_path = _repo.parent / "wt"; _g("worktree", "add", "-q", "-b", "feat", str(_wt_path))
(_wt_path / "new.txt").write_text("x")
_calls = []
def _ade(*a):
    _calls.append(a)
    return {"worktrees": [{"path": str(_repo), "worktreeId": "m", "isMainWorktree": True}, {"path": str(_wt_path), "worktreeId": "w1", "isPinned": _pin[0]}]}
_pin = [False]
with mock.patch.object(dash.ade.get("native"), "call", side_effect=_ade):
    _i = dash.tree_info(str(_wt_path))
    assert _i["dirty"] == 1 and _i["unpushed"] == 1 and _i["untracked"] == 1 and _i["files"] == [["??", "new.txt"]] and _i["commits"][0].endswith(" init"), _i  # the init commit: no remote
    assert isinstance(dash.created(str(_wt_path)), int) and dash.created("/nope") is None
    _r = dash.tree_rm(str(_wt_path))
    assert _r["risks"] == ["1 uncommitted file", "1 commit no remote has (the local branch keeps them)"], _r
    assert not [c for c in _calls if c[1] == "rm"]
    assert dash.tree_rm(str(_repo), force=True) == {"error": "the repo's main checkout is never removed"}
    assert dash.tree_rm(str(_wt_path), force=True) == {"ok": True}
    assert _calls[-1] == ("worktree", "rm", "--worktree", "id:w1", "--force", "--hooks", "off"), _calls[-1]
    _pin[0] = True; (_wt_path / "new.txt").unlink(); _g("update-ref", "refs/remotes/origin/feat", "HEAD")
    assert dash.tree_rm(str(_wt_path))["risks"] == ["it's pinned"]
    assert dash.tree_goal(str(_wt_path), "  ship   it \n") == {"ok": True} and _calls[-1][-2:] == ("--comment", "ship it")
    # Save to repo: the main checkout's .greenlight.json, read back by trees(); a worktree or a non-object is refused
    assert dash.tree_cfg(str(_repo), '{"name": "Greenlight", "look": {"strip": "#222"}}') == {"ok": True, "cfg": {"name": "Greenlight", "look": {"strip": "#222"}}, "file": ".greenlight.json"}
    assert dash.repo_cfg(str(_repo)) == {"name": "Greenlight", "look": {"strip": "#222"}} and dash.repo_cfg(str(_wt_path)) is None
    assert "error" in dash.tree_cfg(str(_wt_path), "{}") and "error" in dash.tree_cfg(str(_repo), "[1]")
    # the card's Diff counts (staged and unstaged, no origin/HEAD here: against HEAD), and Delete's teardown: a failure or a changed file warns
    (_wt_path / "a.txt").write_text("1\n2\n"); _g("add", "a.txt", cwd=_wt_path)
    assert (lambda i: (i["added"], i["removed"]))(dash.tree_info(str(_wt_path))) == (2, 0)
    dash.tree_cfg(str(_repo), '{"teardown": "exit 3"}')
    assert dash.tree_rm(str(_wt_path), True, "exit 3")["warn"].startswith("Teardown failed (exit 3")
    assert dash.tree_rm(str(_wt_path), True, "true")["warn"] == "Teardown skipped: the repo's .greenlight.json changed"
print("ok")

# --- Settings: a repo's lifecycle (bundled → yours → reset), instructions, memory notes kept in the MEMORY.md index
import json
from pathlib import Path
dash.MEMORY = Path(tempfile.mkdtemp())
g = dash.settings("lifecycle-get", "web", "")
assert g["source"] == "bundled" and g["rules"] and g["checklist"], g
assert "verified" in g["builtins"] and "verify" not in g["builtins"]  # `verify` stays a name for your own step (deploy, verify)
dash.settings("lifecycle-set", "web", json.dumps({**g, "rules": "Always add a test.", "checklist": "- `x.py`: check x"}))
g2 = dash.settings("lifecycle-get", "web", "")
assert (g2["source"], g2["rules"], g2["checklist"], g2["intro"]) == ("yours", "Always add a test.", "- `x.py`: check x", g["intro"])
assert [s["key"] for s in g2["stages"]] == [s["key"] for s in g["stages"]]
assert "<!-- greenlight-base: " in (dash.greenlight.STATE / "lifecycles/web.md").read_text()  # saved over a base it can follow
# an older app that doesn't send "checklist" keeps it; an explicit "" clears it
dash.settings("lifecycle-set", "web", json.dumps({k: v for k, v in g2.items() if k != "checklist"} | {"rules": "Keep checklist."}))
assert dash.settings("lifecycle-get", "web", "")["checklist"] == "- `x.py`: check x"
dash.settings("lifecycle-set", "web", json.dumps({**g2, "checklist": ""}))
assert dash.settings("lifecycle-get", "web", "")["checklist"] == ""
# the app never sends local checks, and the host picker only options: a followed base's (a dev copy's is the PR's) never
# lands in your file, and they keep following it
_lb = Path(tempfile.mkdtemp()) / "lc-base.md"
_lcv = lambda c: f"# lc\n\nWhy.\n\n1. `ci_green` — CI.\n2. `merge` — Merge.\n\n## Local Checks\n\n- `lint`: {c}\n"
# these swap the base (or its id) for stand-ins, not files: the lifecycle's stat-keyed cache, keyed on the files, is off for them
def _nocache():
    return mock.patch.object(dash.greenlight, "_lifecycle_cache_key", lambda p: None)


with mock.patch.object(dash.greenlight, "_base_source", lambda p, repo=True: (_lb, _lb.read_text(), "bundled")), _nocache():
    _lb.write_text(_lcv("make lint"))
    _g = dash.settings("lifecycle-get", "lc", "")
    dash.settings("lifecycle-set", "lc", json.dumps({k: _g[k] for k in ("stages", "options", "checklist", "intro")} | {"rules": "Mine."}))
    _lb.write_text(_lcv("make lint2"))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert "lint2" in _g["local_checks"] and _g["follows_base"] == ["local_checks"], _g
    dash.settings("lifecycle-set", "lc", json.dumps({k: _g[k] for k in ("stages", "options", "checklist", "intro")} | {"rules": "Mine 2."}))
    dash.settings("host-set", "lc", "mac")
    _lf = (dash.greenlight.STATE / "lifecycles/lc.md").read_text()
    assert "make lint2" not in _lf and "make lint" in _lf and "Mine 2." in _lf, _lf
    _lb.write_text(_lcv("make lint3"))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert "lint3" in _g["local_checks"] and _g["options"].get("host") == "mac" and _g["rules"] == "Mine 2.", _g
# a Settings page loaded before its base changed, saved after: the app sends back the parts it loaded as the base's
# (tracks_base), so only the parts you changed on that page become yours; the rest keep following (and a part you did
# change is saved as you wrote it)
_app = lambda g: {"stages": [{k: s.get(k, "") for k in ("key", "req", "done", "run", "owner", "phase")} for s in g["stages"]],
                  "options": g["options"], "rules": g["rules"], "checklist": g["checklist"], "intro": g["intro"]}
_echo = lambda g: {k: v for k, v in _app(g).items() if k in g["tracks_base"]} | {"src": g["tracks_src"]}  # RulesStore.got()'s loadedDoc
_sv = lambda order, rules: "# lc\n\nWhy.\n\n" + "\n".join(f"{i}. `{k}` — {k}." for i, k in enumerate(order, 1)) + f"\n\n## Rules\n\n{rules}\n"
_keys = lambda g: [s["key"] for s in g["stages"]]
with mock.patch.object(dash.greenlight, "_base_source", lambda p, repo=True: (_lb, _lb.read_text(), "bundled")), _nocache():
    _lb.write_text(_sv(["ci_green", "verified", "reviewed", "merge"], "r1"))
    dash.settings("lifecycle-reset", "lc", "")
    _g = dash.settings("lifecycle-get", "lc", "")  # no copy yet: every part is the base's
    assert (_g["source"], _g["tracks_src"], _g["tracks_base"]) == ("bundled", "bundled", list(dash.greenlight.BASE_PARTS)), _g
    _page, _loaded = _app(_g), _echo(_g)
    _lb.write_text(_sv(["ci_green", "reviewed", "verified", "merge"], "r2"))  # the base moves before your first save
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"intro": "Mine.", "loaded": _loaded}))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_keys(_g), _g["rules"], _g["intro"]) == (["ci_green", "reviewed", "verified", "merge"], "r2", "Mine."), _g
    assert "intro" not in _g["tracks_base"] and "rules" in _g["tracks_base"], _g
    _page, _loaded = _app(_g), _echo(_g)  # the page opens on base r2...
    _lb.write_text(_sv(["ci_green", "verified", "reviewed", "merge"], "r3"))  # ...the base reorders and rewrites its rules...
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"options": {"solo": ""}, "loaded": _loaded}))  # ...you save one edit
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _keys(_g) == ["ci_green", "verified", "reviewed", "merge"] and _g["rules"] == "r3", _g
    assert (_g["options"], _g["intro"], sorted(_g["follows_base"])) == ({"solo": ""}, "Mine.", ["rules", "stages"]), _g
    _lb.write_text(_sv(["ci_green", "verified", "reviewed", "milestone", "merge"], "r4"))  # and they keep following
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _keys(_g)[-2:] == ["milestone", "merge"] and _g["rules"] == "r4", _g
    _page, _loaded = _app(_g), _echo(_g)
    _lb.write_text(_sv(["ci_green", "merge"], "r5"))
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"rules": "Mine.", "loaded": _loaded}))  # a part you changed is yours
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _g["rules"] == "Mine." and _keys(_g) == ["ci_green", "merge"] and _g["follows_base"] == ["stages"], _g
    # a save mirrored to a host whose copy drifted (an earlier mirror failed): a part the page showed as the base's but that
    # is yours here is written as the page sent it, as before; one that is the base's there too keeps following
    _lb.write_text(_sv(["ci_green", "merge"], "r6"))
    _g = dash.settings("lifecycle-get", "lc", "")
    _page, _loaded = _app(_g) | {"rules": "r6"}, _echo(_g) | {"rules": "r6"}  # the other host's page: its rules are the base's
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"intro": "Mine 2.", "loaded": _loaded}))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_g["rules"], _g["intro"]) == ("r6", "Mine 2.") and "rules" in _g["tracks_base"], _g
    _lb.write_text(_sv(["ci_green", "merge"], "r7"))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _g["rules"] == "r7"  # repaired: it follows the base again
    _page = _app(_g)
    _lb.write_text(_sv(["ci_green", "verified", "merge"], "r8"))
    dash.settings("lifecycle-set", "lc", json.dumps(_page))  # an older app sends nothing back: what it showed is yours, as before
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _keys(_g) == ["ci_green", "merge"] and _g["rules"] == "r7" and "follows_base" not in _g, _g
    for _junk in ("rules", ["rules"], None):  # a loaded that isn't an object is ignored ("rules": a substring test would pass it)
        dash.settings("lifecycle-set", "lc", json.dumps(_page | {"loaded": _junk}))
        _g = dash.settings("lifecycle-get", "lc", "")
        assert _g["rules"] == "r7" and "follows_base" not in _g, _g
    # a first save whose base's steps can't be saved by now (merge before a built-in step): the steps you saw, as sent; the
    # rest you left alone still follow
    dash.settings("lifecycle-reset", "lc", "")
    _g = dash.settings("lifecycle-get", "lc", "")
    _page, _loaded = _app(_g), _echo(_g)
    _lb.write_text(_sv(["merge", "ci_green"], "r9"))
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"intro": "Mine.", "loaded": _loaded}))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_g["source"], _keys(_g), _g["rules"], _g["intro"]) == ("yours", ["ci_green", "verified", "merge"], "r9", "Mine."), _g
    assert "rules" in _g["tracks_base"] and "stages" not in _g["tracks_base"], _g
    _lb.write_text(_sv(["ci_green", "merge"], "r10"))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_keys(_g), _g["rules"]) == (["ci_green", "verified", "merge"], "r10"), _g
# a copy whose bundled base is gone by the time you save (default.md stands in): what the page showed is written as sent
# (as on main), never your file's older text under a stamp over default.md
dash.settings("lifecycle-reset", "lc", "")
_gone = [False]
_dflt = dash.greenlight.ROOT / "lifecycles/default.md"
with mock.patch.object(dash.greenlight, "_base_source", lambda p, repo=True: (_dflt, _dflt.read_text(), "default") if _gone[0]
                       else (_lb, _lb.read_text(), "bundled")), _nocache():
    _lb.write_text(_sv(["ci_green", "merge"], "P0"))
    _g = dash.settings("lifecycle-get", "lc", "")
    dash.settings("lifecycle-set", "lc", json.dumps(_app(_g) | {"intro": "Mine.", "loaded": _echo(_g)}))
    _lb.write_text(_sv(["ci_green", "merge"], "P1"))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _g["rules"] == "P1" and _g["follows_base"] == ["rules"], _g  # the page shows the followed P1...
    _page, _loaded = _app(_g), _echo(_g)
    _gone[0] = True  # ...the bundled file is removed...
    assert dash.settings("lifecycle-get", "lc", "")["restamps"]  # (a save re-stamps the copy: none of it follows)
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"intro": "Mine 2.", "loaded": _loaded}))  # ...you save
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_g["rules"], _g["intro"]) == ("P1", "Mine 2."), _g
    # the reverse: the page opened while the bundled file was gone, and it's back by the save: what you left alone follows
    dash.settings("lifecycle-reset", "lc", "")
    _gone[0] = False
    _lb.write_text(_sv(["ci_green", "merge"], "P0"))
    _g = dash.settings("lifecycle-get", "lc", "")
    dash.settings("lifecycle-set", "lc", json.dumps(_app(_g) | {"intro": "Mine.", "loaded": _echo(_g)}))
    _gone[0] = True
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _g["restamps"] and "rules" in _g["tracks_base"], _g
    _page, _loaded = _app(_g), _echo(_g)
    _gone[0] = False
    _lb.write_text(_sv(["ci_green", "merge"], "P1"))
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"intro": "Mine 3.", "loaded": _loaded}))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_g["rules"], _g["intro"], _g["follows_base"]) == ("P1", "Mine 3.", ["rules"]), _g
# a first save while the repo playbook the page showed awaits your re-approval (default.md stands in): the playbook's text
# as the page showed it, never default.md's steps (stamped over default.md, as on main: what differs from it is yours)
dash.settings("lifecycle-reset", "lc", "")
_pb = Path(tempfile.mkdtemp()) / "lifecycle.md"
_pb.write_text(_sv(["ci_green", "deploy", "merge"], "Repo rule."))
_src = ["repo"]
with mock.patch.object(dash.greenlight, "_base_source", lambda p, repo=True: (_pb, _pb.read_text(), "repo") if _src[0] == "repo" and repo
                       else (dash.greenlight.ROOT / "lifecycles/default.md", (dash.greenlight.ROOT / "lifecycles/default.md").read_text(), "default")), \
        mock.patch.object(dash.greenlight, "_base_id", lambda p, kind, f=None: "rid" if kind == "repo" else Path(f).name), _nocache():
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_g["source"], _g["tracks_src"]) == ("repo", "repo"), _g
    _page, _loaded = _app(_g), _echo(_g)
    _src[0] = "default"  # the playbook changed on main: it awaits your approval
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"intro": "Mine.", "loaded": _loaded}))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_keys(_g), _g["rules"], _g["intro"]) == (["ci_green", "deploy", "merge"], "Repo rule.", "Mine."), _g
# a copy following its repo playbook, saved after the repo's id changed (another repo by that name, or a new remote): what
# the page showed is written, not your file's older text under the new repo's stamp
dash.settings("lifecycle-reset", "lc", "")
_rid = ["rid1"]
with mock.patch.object(dash.greenlight, "_base_source", lambda p, repo=True: (_pb, _pb.read_text(), "repo")), \
        mock.patch.object(dash.greenlight, "_base_id", lambda p, kind, f=None: _rid[0] if kind == "repo" else Path(f).name), _nocache():
    _pb.write_text(_sv(["ci_green", "merge"], "R1"))
    _g = dash.settings("lifecycle-get", "lc", "")
    dash.settings("lifecycle-set", "lc", json.dumps(_app(_g) | {"intro": "Mine.", "loaded": _echo(_g)}))
    _pb.write_text(_sv(["ci_green", "merge"], "R2"))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert _g["rules"] == "R2" and _g["follows_base"] == ["rules"], _g
    _page, _loaded = _app(_g), _echo(_g)
    _rid[0] = "rid2"
    assert dash.settings("lifecycle-get", "lc", "")["restamps"]
    dash.settings("lifecycle-set", "lc", json.dumps(_page | {"intro": "Mine 2.", "loaded": _loaded}))
    _g = dash.settings("lifecycle-get", "lc", "")
    assert (_g["rules"], _g["intro"]) == ("R2", "Mine 2.") and not _g.get("restamps"), _g  # stamped over this repo now
dash.settings("lifecycle-reset", "lc", "")
assert dash.settings("lifecycle-reset", "web", "")["source"] == "bundled"
assert dash.settings("lifecycle-get", "../x", "")["error"]
assert dash.settings("instructions-set", "-", "be terse")["text"] == "be terse\n"
dash.settings("memory-set", "a-note", "---\nname: a-note\ndescription: hi there\n---\nfact")
dash.settings("memory-set", "a-note", "---\ndescription: v2\n---\nfact")
assert (dash.MEMORY / "MEMORY.md").read_text() == "- [a-note](a-note.md) — v2\n"
assert dash.settings("memory-delete", "a-note", "")["notes"] == [] and "a-note" not in (dash.MEMORY / "MEMORY.md").read_text()
assert dash.settings("memory-set", "MEMORY", "x")["error"]
print("settings ok")

# the hover card's moves: most urgent first; vars filled once, missing → "none"; yours can pull in the default
(dash.greenlight.STATE / "lifecycles").mkdir(parents=True, exist_ok=True)
(dash.greenlight.STATE / "lifecycles" / "greenlight.md").write_text((dash.greenlight.ROOT / ".greenlight" / "lifecycle.md").read_text())
r = {"project": "octo/greenlight", "branch": "b", "path": "/w/b", "next": {"owner": "me", "step": "review", "action": ""},
     "mr": {"state": "opened", "role": "review", "ref": "!58", "title": "{sha} in a title", "target_branch": "main", "sha": "abc123", "reviewed_sha": None}}
mv = dash.moves(r)
assert [m["kind"] for m in mv] == ["review"] and mv[0]["repo"] == "greenlight" and not mv[0]["own"], mv
from orch.briefs import TEST_RIG_SAFETY_RULE as _TEST_RIG_SAFETY_RULE
assert _TEST_RIG_SAFETY_RULE in mv[0]["prompt"]
assert "abc123" in mv[0]["prompt"] and "none" in mv[0]["prompt"] and "{" not in mv[0]["prompt"].replace("{sha} in a title", "").replace(_TEST_RIG_SAFETY_RULE, "")
assert "stdlib-only Python" in mv[0]["prompt"] and "`app/dashboard.html`" in mv[0]["prompt"]  # the bundled lifecycle's rules and checklist, filled in
assert "scripts/checklist.py" in mv[0]["prompt"] and len(mv[0]["prompt"]) < 30_000  # the checklist is a pointer, not 90 KB of items
gv = dash.settings("prompt-get", "greenlight/verify", "")
assert not gv["own"] and "Drive (at the real user surface)" in gv["default"] and {"rules", "checklist", "goal", "project", "iid"} <= set(gv["vars"]), gv
rv = dash.moves({**r, "mr": {**r["mr"], "reviewed_sha": "def456", "reviewed_base": "0ba5e"}})[0]["prompt"]  # a re-review: the base guards the narrow diff
assert 'git merge-base --is-ancestor 0ba5e "$(git merge-base origin/main abc123)" && git diff "$(git merge-tree --write-tree def456 ' in rv, rv
assert dash.moves({**r, "next": {"owner": "them", "step": "review"}}) == []
assert dash.moves({**r, "mr": {**r["mr"], "state": "merged"}}) == []
dash.settings("prompt-set", "greenlight/review", "Mine for {mr} at {sha}, last {last_review_sha}, {threads}.\n{default}")
mv = dash.moves(r)[0]
assert mv["own"] and mv["prompt"].startswith("Mine for !58 at abc123, last none, {threads}.\n") and len(mv["prompt"]) > 500, mv["prompt"][:80]
g = dash.settings("prompt-get", "greenlight/review", "")
assert g["own"] and g["text"].startswith("Mine") and "{last_review_sha}" in g["default"] and "last_review_sha" in g["vars"], g
assert not dash.settings("prompt-set", "greenlight/review", "  ")["own"] and not dash.settings("prompt-get", "greenlight/review", "")["own"]
assert dash.settings("prompt-get", "../x/review", "")["error"] and dash.settings("prompt-get", "greenlight/nope", "")["error"]
# each prompt's own agent: harness + model + effort (Settings › Repositories › Prompts); unset: the default agent, as before
mv = dash.moves(r)[0]
assert g["model"] == "" and g["effort"] == "" and mv["agent"] == "claude", mv  # unset: the default agent
assert mv["flags"] == dash.harness.interactive("claude", None, cwd="/w/b")[1:] and mv["flags"][:2] == ["--permission-mode", "acceptEdits"], mv["flags"]
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["antigravity"], "harnesses": {"agy": {"bypass": True, "model": "gemini-4-neon-high"}}}):
    mv = dash.moves(r)[0]  # the default agent with bypass on: the same args as orchestrate's launch, never a bare `agy -i`
    assert mv["agent"] == "agy" and mv["flags"][0] == "--dangerously-skip-permissions", mv
    assert mv["flags"][1] == "--settings" and json.loads(mv["flags"][2]) == {"trustedWorkspaces": ["/w/b"]}, mv["flags"]
    assert mv["flags"][3:] == ["--model", "gemini-4-neon-high"], mv["flags"]
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["nope"]}):
    assert dash.moves(r)[0]["agent"] == "claude"  # an unknown default runs Claude, as the Basement does
assert dash.settings("prompt-agent-set", "greenlight/review", '{"model": "claude:--evil"}')["error"] == "bad model id"
assert dash.settings("prompt-agent-set", "greenlight/review", '{"model": "-x"}')["error"] and dash.settings("prompt-agent-set", "greenlight/review", "[1]")["error"]
ga = dash.settings("prompt-agent-set", "greenlight/review", json.dumps({"model": "claude-opus-5-5", "effort": "high"}))
assert (ga["model"], ga["effort"], ga["own"]) == ("claude-opus-5-5", "high", False), ga  # the default prompt text, on its own model
dash.settings("prompt-agent-set", "greenlight/ci", json.dumps({"model": "codex:gpt-5.5", "effort": "nope"}))
assert dash.prompt_agent("greenlight", "ci") == ("codex", "gpt-5.5", None) and dash.prompt_agent("greenlight", "threads") is None
with mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["codex"]}):  # an id naming no harness: claude, as the app's routeModel shows it
    assert dash.pick_of({"model": "claude-opus-5-5"})[0] == "claude" and dash.pick_of({"model": "my-model"})[0] == "claude"
assert dash.launch_flags(dash.prompt_agent("greenlight", "review")) == ["--model", "claude-opus-5-5", "--effort", "high"] and dash.launch_flags(None) == []
mv = dash.moves(r)[0]
assert mv["agent"] == "claude" and mv["flags"][-4:] == ["--model", "claude-opus-5-5", "--effort", "high"], mv  # the Basement's launch
assert dash.settings("prompt-set", "greenlight/review", "")["model"] == "claude-opus-5-5"  # back to the default prompt keeps the agent
# conflicts › ci › threads › review, on your MR or one you review; merge only when none of those apply
mine = {**r, "next": {"owner": "greenlight", "step": "merge", "action": "merge", "cmd": ["glab", "mr", "merge", "58", "-R", "octo/greenlight", "--yes", "--squash"]},
        "mr": {**r["mr"], "role": "author", "conflicts": True, "pipeline": "failed", "pipeline_url": "https://ci/1",
               "failed_jobs": [{"name": "unit", "stage": "test", "url": "https://ci/1/j"}], "todo_threads": ['sam, a.py:3: "why?"', "sam"]}}
mv = dash.moves(mine)
assert [m["kind"] for m in mv] == ["conflicts", "ci", "threads"] and mv[2]["n"] == 2, mv
assert "- unit (test): https://ci/1/j" in mv[1]["prompt"] and "https://ci/1" in mv[1]["prompt"] and '- sam, a.py:3: "why?"\n- sam' in mv[2]["prompt"]
# partial failed-job records (missing/None url, stage, or name): render cleanly without literal "None", KeyError, or null job names
_partial_jobs = [
    {"name": "lint", "stage": "test"},
    {"name": "e2e", "stage": None, "url": "https://ci/1/e2e"},
    {"stage": "build", "url": "https://ci/1/build"},
    {"name": None, "stage": "deploy", "url": None},
    {},
]
_pmv = dash.moves({**mine, "mr": {**mine["mr"], "failed_jobs": _partial_jobs}})
assert _pmv[1]["jobs"] == ["lint", "e2e"], _pmv[1]
assert dash.lifestage.failed_job_names({"failed_jobs": None}) == [] and dash.lifestage.failed_job_names({"failed_jobs": [{"name": ""}, {"name": "x"}]}) == ["x"]
assert "- lint (test)\n- e2e: https://ci/1/e2e\n- ? (build): https://ci/1/build\n- ? (deploy)" in _pmv[1]["prompt"] and "None" not in _pmv[1]["prompt"], _pmv[1]["prompt"]
assert dash.prompt_vals({**mine, "mr": {**mine["mr"], "failed_jobs": [{}]}})["failed_jobs"] is None
_plife = dash.lifestage.place({**mine, "next": {"owner": "agent", "step": "ci_green", "action": "fix CI"},
                               "mr": {**mine["mr"], "failed_jobs": [{"stage": "build"}, {"name": None}, {"name": "lint"}, {"name": "e2e"}]}})
assert "(lint, e2e)" in _plife["do"], _plife
_plife_empty = dash.lifestage.place({**mine, "next": {"owner": "agent", "step": "ci_green", "action": "fix CI"},
                                     "mr": {**mine["mr"], "failed_jobs": [{"stage": "build"}, {"name": None}]}})
assert "The pipeline failed on !58." in _plife_empty["do"], _plife_empty
_clean = {"conflicts": False, "pipeline": "success", "todo_threads": []}
assert [m["kind"] for m in dash.moves({**mine, "mr": {**mine["mr"], "role": "review"}})] == ["conflicts", "ci", "threads"]  # a review's fixes too
mv = dash.moves({**mine, "mr": {**mine["mr"], **_clean, "role": "review"}})
assert [m["kind"] for m in mv] == ["merge"] and mv[0]["how"] == "Squash", mv
assert dash.moves({**mine, "mr": {**mine["mr"], **_clean, "role": "review"}, "next": {**mine["next"], "cmd": None}}) == []  # no cmd: greenlight won't merge it now
_rv = {**mine, "next": {**mine["next"], "owner": "me", "action": "mergeable, and nobody else reviews this repo: review it, then merge?"},
       "mr": {**mine["mr"], "conflicts": False, "pipeline": "success", "todo_threads": []}}
assert [m["kind"] for m in dash.moves(_rv)] == ["review", "merge"]  # a review doesn't hide Merge (a fix does)
_dr = {**_rv, "next": {"owner": "me", "step": "ready", "action": "goal says keep draft…", "cmd": ["gh", "pr", "ready", "58", "-R", "o/g"]}}
assert [m["kind"] for m in dash.moves(_dr)] == ["ready"] and dash.moves({**_dr, "next": {**_dr["next"], "owner": "greenlight"}}) == []  # greenlight undrafts it itself
# auto-run: per repo, per kind, with a gate; never on a held/parked goal; merge gets True
assert dash.settings("autorun-set", "../x", "{}")["error"]
a = dash.settings("autorun-set", "greenlight", json.dumps({"ci": 1, "threads": 9, "nope": 0, "merge": 0, "verify": 1}))
assert a["on"] == {"ci": 1, "merge": 0, "verify": 1} and [k["kind"] for k in a["kinds"]] == ["ci", "conflicts", "threads", "verify", "review", "merge"], a
# the Verify move: when the verify step wants a fresh verifier on your MR; not while the builder fixes its defects, nor on a review
vrow = {**mine, "goal": "Ship feature", "next": {"owner": "agent", "step": "verified", "action": "Verify changes end to end (fresh verifier)"},
        "mr": {**mine["mr"], "iid": 58, "conflicts": False, "pipeline": "success", "todo_threads": [], "verify": None}}
vmv = dash.moves(vrow)
assert [m["kind"] for m in vmv] == ["verify"] and "greenlight.py verify octo/greenlight 58" in vmv[0]["prompt"] and "Ship feature" in vmv[0]["prompt"], vmv
assert _TEST_RIG_SAFETY_RULE in vmv[0]["prompt"]
assert "--sha abc123" in vmv[0]["prompt"] and "{" not in vmv[0]["prompt"].replace("{sha} in a title", "").replace(_TEST_RIG_SAFETY_RULE, ""), vmv[0]["prompt"]  # one pass: the title stays as is
assert vmv[0]["auto"].startswith(dash.AUTO_HEAD + "Run the verification, save its evidence") and "gate push" not in vmv[0]["auto"]
assert dash.moves({**vrow, "mr": {**vrow["mr"], "verify": {"verdict": "fail", "phase": "fix", "round": 1, "stale": False}}}) == []
assert dash.moves({**vrow, "mr": {**vrow["mr"], "role": "review"}}) == []
_busy = {**vrow, "next": {**vrow["next"], "owner": "working"}, "_base_next": vrow["next"]}  # an agent works in the workspace: the scan's overlay
assert [m["kind"] for m in dash.moves(_busy)] == ["verify"]  # still offered (the card greys it while the agent works)
assert [m["kind"] for m in dash.moves({**vrow, "mr": {**vrow["mr"], "pipeline": "failed"}})] == ["ci", "verify"]  # a fix first, Verify beside it
_sp = lambda v: {"state": "queued", "step": "verified", "owner": "agent", "agent": {"state": "idle"}, "mr": {"state": "opened", "verify": v}}
assert dash.sig(_sp({"verdict": "fail", "stale": False, "round": 1})) != dash.sig(_sp({"verdict": "pass", "stale": False, "round": 0}))  # a verdict redraws the page
assert dash.sig(_sp(None)) == dash.sig({**_sp(None), "mr": {"state": "opened"}})
mv = {m["kind"]: m for m in dash.moves(mine)}
assert mv["ci"]["auto"].startswith(dash.AUTO_HEAD + "You have my OK to push") and mv["ci"]["sha"] == "abc123"
assert "until I say so" in mv["ci"]["prompt"] and "until I say so" not in mv["ci"]["auto"] and "When I say so" not in mv["ci"]["auto"]  # the OK isn't undone below it
assert dash.HOLD_RE.sub("", mv["ci"]["prompt"]).replace("When I say so:", "Then:") in mv["ci"]["auto"]
assert "auto" not in mv["conflicts"] and "auto" not in mv["threads"]
assert not any("auto" in m for m in dash.moves({**mine, "goal": "fix it (hold)"}))
assert "audit.py gate push --execute`" in mv["ci"]["auto"] and "gate post" not in mv["ci"]["auto"]  # the contracts and exact push in one command
_cm = {**mine, "mr": {**mine["mr"], **_clean, "role": "review"}}
with mock.patch.object(dash.audit, "kick") as _k, mock.patch.object(dash.audit, "same_target", return_value=True):  # an unattended merge waits on the semantic audit of this head
    _m = dash.moves(_cm)[0]
    assert "auto" not in _m and _m["audit"] == "auditing" and _k.call_args.args == ("/w/b", "abc123"), (_m, _k.call_args)
    assert _k.call_args.kwargs["spec"]["target"] == _cm["mr"].get("target_branch") and _k.call_args.kwargs["spec"]["goal"] == dash.audit.goal_of(_cm, _cm["mr"])
    _tag = dash.audit.ident(_cm, _cm["mr"])
    dash.audit.save("/w/b", "abc123", {"ok": False, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep", "p_broken": 0.9}]}, _tag)
    _m = dash.moves(_cm)[0]
    assert "auto" not in _m and _m["audit"] == "NoScopeCreep (diff_matches_goal, p=0.90)", _m  # held, the failed contract named
    dash.audit.save("/w/b", "abc124", {"ok": True, "failed": []}, _tag)  # another head's pass doesn't count
    assert "auto" not in dash.moves(_cm)[0]
    dash.audit.save("/w/b", "abc123", {"ok": True, "failed": []})  # nor one for another target/goal
    assert "auto" not in dash.moves(_cm)[0]
    dash.audit.save("/w/b", "abc123", {"ok": True, "failed": []}, _tag)
    assert dash.moves(_cm)[0]["auto"] is True
assert not any("auto" in m for m in dash.moves({**mine, "mr": {**mine["mr"], "role": "review"}}))  # never pushes unattended to someone else's branch
assert not any("auto" in m for m in dash.moves(_rv))  # auto-merge never jumps a pending review
dash.settings("autorun-set", "greenlight", "{}")
assert not any("auto" in m for m in dash.moves(mine))
# full send: the orchestrator's dispatch runs every fix at its top gate with no autorun.json; the dashboard's moves stay as set
_fs = {m["kind"]: m for m in dash.moves(mine, full_send=True)}
assert _fs["conflicts"]["auto"].startswith(dash.AUTO_HEAD + "OK to git push --force-with-lease") and _fs["ci"]["auto"].startswith(dash.AUTO_HEAD + "You have my OK")
assert _fs["threads"]["auto"].startswith(dash.AUTO_HEAD + "Push, post your replies")
assert not any("until I say so" in m["auto"] or "When I say so" in m["auto"] for m in _fs.values() if m["kind"] in ("conflicts", "ci", "threads")), _fs
# a red job that isn't the diff's: full send may merge the target in or retry once, where the dashboard's own run may not retry at all
assert "retry only the failed jobs, once" in _fs["ci"]["auto"] and "--force-with-lease" in _fs["ci"]["auto"], _fs["ci"]["auto"]
assert ", merge origin/" in _fs["ci"]["auto"] and ", rebase onto" not in _fs["ci"]["auto"], _fs["ci"]["auto"]  # merging is the default; a rebase is for stacks
assert "don't retry jobs" not in _fs["ci"]["auto"] and "Retry a flaky job only when I say so" not in _fs["ci"]["auto"]
_ci = {m["kind"]: m for m in dash.moves(mine)}["ci"]
assert "retry only the failed jobs" not in str(_ci.get("auto") or "") + _ci["prompt"]
assert dash.moves(vrow, full_send=True)[0]["auto"].startswith(dash.AUTO_HEAD + "Run the verification, save its evidence, and record")
assert not any("auto" in m for m in dash.moves({**mine, "goal": "fix it (hold)"}, full_send=True))  # a held goal still never runs unattended
# Merge: greenlight's own cmd, pinned to the head it saw; then the snapshot says merged so the card stops offering it
_ran, _run = [], dash.greenlight.run
dash.greenlight.run = lambda cmd, **k: _ran.append(cmd) or ""
_lj = dash.greenlight.STATE / "last.json"; _old = _lj.read_text() if _lj.exists() else None
pending_row = {**mine, "next": {**mine["next"], "owner": "ci", "action": "automerge waits on the semantic audit of abc123"},
               "mr": {**mine["mr"], **_clean}}
_lj.write_text(json.dumps({"ts": 1, "rows": [pending_row]}))
assert [m["kind"] for m in dash.moves(pending_row)] == ["merge"]
assert dash.tree_merge("/w/b")["ok"] and _ran[-1] == mine["next"]["cmd"] + ["--sha", "abc123"]
_ran.clear()
_lj.write_text(json.dumps({"ts": 1, "rows": [mine]}))
assert dash.tree_merge("/w/b")["error"] and not _ran  # conflicts/CI/threads outrank merge, so it isn't offered
_lj.write_text(json.dumps({"ts": 1, "rows": [{**mine, "mr": {**mine["mr"], "conflicts": False, "pipeline": "success", "todo_threads": []}}]}))
assert dash.tree_merge("/w/b") == {"ok": True, "ref": "!58", "sha": "abc123", "target": "main", "how": "Squash"}  # the head it merged, for Chief
assert _ran == [mine["next"]["cmd"] + ["--sha", "abc123"]], _ran
assert dash.tree_merge("/w/b")["error"] and dash.tree_merge("/w/x")["error"] and len(_ran) == 1  # merged now; unknown path
# a `scan --workspace` row patch for the MR mustn't replay its open row over the merge when an older full scan lands
_ok = {**mine, "id": mine.get("id") or "id-b", "mr": {**mine["mr"], "conflicts": False, "pipeline": "success", "todo_threads": []}}
_clk, _t0 = dash.greenlight.scan_clock_id(), time.monotonic_ns()
_lj.write_text(json.dumps({"ts": 1, "scan_id": "s0", "scan_clock_id": _clk, "scan_started_ns": _t0, "rows": [_ok],
                           "row_patches": [{"id": _ok["id"], "path": _ok["path"], "started_ns": _t0 + 10, "clock": _clk, "row": _ok}]}))
assert dash.tree_merge("/w/b")["ok"]
assert dash.greenlight.keep({"scan_id": "F", "scan_clock_id": _clk, "scan_started_ns": _t0 + 5, "rows": [json.loads(json.dumps(_ok))]})
_after = json.loads(_lj.read_text())["rows"]
assert [x["mr"]["state"] for x in _after] == ["merged"], [(x["mr"]["state"], x["next"]["step"]) for x in _after]
_ran.pop()  # this check's merge: the counts below are about the ones before it
_auto_row = {**mine, "forge": "gitlab", "mr": {**mine["mr"], **_clean, "iid": 58},
             "next": {**mine["next"], "cmd": [sys.executable, "audit.py", "checked-merge", "gitlab", mine["project"], "58", "main", "abc123", "base1", *mine["next"]["cmd"]]}}
dash.audit.save("/w/b", "abc123", {"ok": True, "failed": [], "target_oid": "base1"}, dash.audit.ident(_auto_row, _auto_row["mr"]))
_pending_auto = {**_auto_row, "next": {**_auto_row["next"], "cmd": mine["next"]["cmd"]}}
_lj.write_text(json.dumps({"ts": 1, "rows": [_pending_auto]}))
with mock.patch.object(dash, "moves", return_value=[{"kind": "merge", "how": "Squash", "target": "main", "auto": True}]), \
     mock.patch.object(dash.audit, "same_target", return_value=True):
    assert dash.tree_merge("/w/b", automatic=True)["ok"]
assert _ran[-1][2:9] == ["checked-merge", "gitlab", mine["project"], "58", "main", "abc123", "base1"]
assert _ran[-1][9:] == mine["next"]["cmd"]  # pending snapshot cannot bypass auto guard
_lj.write_text(json.dumps({"ts": 1, "rows": [_auto_row]}))
with mock.patch.object(dash, "moves", return_value=[{"kind": "merge", "how": "Squash", "target": "main", "auto": True}]):
    assert dash.tree_merge("/w/b")["ok"]
assert _ran[-1] == mine["next"]["cmd"] + ["--sha", "abc123"], _ran[-1]  # a human click ignores the auto audit receipt
_lj.write_text(json.dumps({"ts": 1, "rows": [_dr]}))
_res = dash.tree_ready("/w/b")
assert _res["ok"] and _res["sha"] == "abc123"  # the head it marked ready, for Chief
assert _ran[-1] == _dr["next"]["cmd"] and dash.tree_ready("/w/x")["error"] and len(_ran) == 4
_same_pr = {**mine, "id": "peer-id", "path": "/w/peer", "name": "peer",
            "mr": {**mine["mr"], "sha": "stale-head", "conflicts": False, "pipeline": "success", "todo_threads": []}}
_lj.write_text(json.dumps({"scan_id": "before", "scan_started_ns": 1,
                           "rows": [{**mine, "mr": {**mine["mr"], "conflicts": False, "pipeline": "success", "todo_threads": []}}, _same_pr]}))
_stub_run = dash.greenlight.run
def concurrent_merge(_cmd, **_kw):
    snap = json.loads(_lj.read_text())
    snap["scan_id"] = "other-merge"
    _lj.write_text(json.dumps(snap))
    return ""
dash.greenlight.run = concurrent_merge
assert dash.tree_merge("/w/b")["ok"]
assert json.loads(_lj.read_text())["rows"][0]["mr"]["state"] == "merged"
assert json.loads(_lj.read_text())["rows"][1]["mr"]["state"] == "merged"
assert json.loads(_lj.read_text())["scan_id"] not in ("before", "other-merge")
dash.greenlight.run = _stub_run
# Expected merge identity drift guard (#1050): reject changed head/MR/project/forge/target/how before running merge
_exp_row = {**mine, "forge": "gitlab", "mr": {**mine["mr"], "iid": 58, "ref": "!58", "sha": "abc123", "target_branch": "main",
            "conflicts": False, "pipeline": "success", "todo_threads": []}}
_lj.write_text(json.dumps({"ts": 1, "rows": [_exp_row]}))
_good_exp = {"project": _exp_row["project"], "forge": "gitlab", "iid": 58, "ref": "!58", "sha": "abc123", "target": "main", "how": "Squash"}
_ran_before = len(_ran)
for _bad_exp in (
    {**_good_exp, "sha": "oldhead999"},
    {**_good_exp, "iid": 42, "ref": "!42"},
    {**_good_exp, "ref": "!99"},
    {**_good_exp, "project": "acme/other"},
    {**_good_exp, "forge": "github"},
    {**_good_exp, "target": "release"},
    {**_good_exp, "how": "Merge"},
    {**_good_exp, "iid": True},
    {k: v for k, v in _good_exp.items() if k != "sha"},  # a confirmation that can't name its head
    {"_invalid": "invalid merge target payload"},
    {},
):
    _drift = dash.tree_merge("/w/b", expected=_bad_exp)
    assert "error" in _drift and len(_ran) == _ran_before, (_bad_exp, _drift)
assert dash.tree_merge("/w/b", expected=_good_exp)["ok"] and len(_ran) == _ran_before + 1
_ran.pop()
# CLI `dash.py tree merge` reads expected JSON from stdin and rejects drift or malformed JSON
import io as _io
_lj.write_text(json.dumps({"ts": 1, "rows": [_exp_row]}))
with mock.patch.object(sys, "stdin", _io.StringIO(json.dumps({**_good_exp, "sha": "stalehead"}))), \
     mock.patch.object(sys, "stdout", _io.StringIO()) as _out:
    dash._cli_tree(["tree", "merge", "/w/b"])
    _cli_drift = json.loads(_out.getvalue())
assert "error" in _cli_drift and "head" in _cli_drift["error"] and len(_ran) == _ran_before
with mock.patch.object(sys, "stdin", _io.StringIO("{not-json")), \
     mock.patch.object(sys, "stdout", _io.StringIO()) as _out:
    dash._cli_tree(["tree", "merge", "/w/b"])
    _cli_bad = json.loads(_out.getvalue())
assert "error" in _cli_bad and len(_ran) == _ran_before
# Too long is refused, never read as "didn't say" (blank padding hid the rest)
with mock.patch.object(sys, "stdin", _io.StringIO(" " * 5000 + json.dumps({**_good_exp, "sha": "stalehead"}))), \
     mock.patch.object(sys, "stdout", _io.StringIO()) as _out:
    dash._cli_tree(["tree", "merge", "/w/b"])
assert "too large" in json.loads(_out.getvalue())["error"] and len(_ran) == _ran_before
with mock.patch.object(sys, "stdin", _io.StringIO(json.dumps(_good_exp))), \
     mock.patch.object(sys, "stdout", _io.StringIO()) as _out:
    dash._cli_tree(["tree", "merge", "/w/b"])
    _cli_ok = json.loads(_out.getvalue())
assert _cli_ok.get("ok") is True and len(_ran) == _ran_before + 1
_ran.pop()
# Deploy: a merged MR's step after the merge runs its lifecycle Run command in the worktree, then signs off; a failure signs nothing off
import tempfile
_wt = tempfile.mkdtemp()
(dash.greenlight.STATE / "lifecycles").mkdir(exist_ok=True)
(dash.greenlight.STATE / "lifecycles/dep.md").write_text(dash.greenlight.lifecycle_md("dep", {"stages": [{"key": "merge"}, {"key": "deploy", "req": "Out.", "done": "signoff", "run": "echo hi > ran.txt"}]}))
_dep = {"path": _wt, "project": "acme/dep", "mr": {"state": "merged", "ref": "!9"}, "next": {"step": "deploy", "owner": "me", "cmd": ["python3", "greenlight.py", "signoff", "acme/dep", "9", "deploy"]}}
assert dash.moves(_dep) == [{"kind": "signoff", "step": "deploy", "run": "echo hi > ran.txt"}]
_lj.write_text(json.dumps({"ts": 1, "rows": [_dep]}))
_res = dash.tree_signoff(_wt)
with open(_wt + "/ran.txt") as _fh:
    assert _res["ok"] and _res["sha"] is None and _fh.read() == "hi\n" and _ran[-1] == _dep["next"]["cmd"] and len(_ran) == 5
(dash.greenlight.STATE / "lifecycles/dep.md").write_text(dash.greenlight.lifecycle_md("dep", {"stages": [{"key": "merge"}, {"key": "deploy", "done": "signoff", "run": "echo nope >&2; exit 3"}]}))
assert "exited 3: nope" in dash.tree_signoff(_wt)["error"] and len(_ran) == 5 and dash.tree_signoff("/w/x")["error"]
# a row scanned before greenlight.md dropped deploy: no Deploy button, and a click signs nothing off
_stale = {**_dep, "project": "cbarraford/greenlight", "next": {**_dep["next"], "cmd": ["python3", "greenlight.py", "signoff", "cbarraford/greenlight", "9", "deploy"]}}
assert dash.moves(_stale) == []
_lj.write_text(json.dumps({"ts": 1, "rows": [_stale]}))
assert "doesn't say" in dash.tree_signoff(_wt)["error"] and len(_ran) == 5
(dash.greenlight.STATE / "lifecycles/dep.md").write_text(dash.greenlight.lifecycle_md("dep", {"stages": [{"key": "deploy", "done": "signoff"}, {"key": "merge"}]}))
assert dash.moves(_dep) == []  # a step moved before the merge isn't asked after it either
# the chat's board: unfinished workspaces, yours first, finished ones counted
_b = lambda n, o, st="freeform": {"id": n, "name": n, "project": "o/g", "path": "/w/" + n, "agent": {"state": "idle"}, "next": {"step": st, "owner": o, "action": n + " act"}}
_w = lambda n, repo="g", **k: {"worktreeId": n, "displayName": n, "path": "/w/" + n, "repo": repo, "branch": "refs/heads/" + n, **k}
_live = lambda *ns: {n: (_w(n), {}) for n in ns}
_lj.write_text(json.dumps({"ts": 1700000123, "rows": [_b("q", "agent"), _b("m", "me"), _b("d", "done", "done")]}))
with mock.patch.object(dash, "live_agents", return_value=_live("q", "m", "d")):
    assert dash.board().splitlines() == ["- m (no MR, o/g): freeform · on me · m act", "- q (no MR, o/g): freeform · on agent · q act · do: No agent is running: start one on the goal.",
                                         "(1 more finished)"], dash.board()
    _board_txt, _board_allow = dash.board(with_ids=True)
    assert {identity[0] for identity in _board_allow.members} == {"q", "m", "d"}  # finished worktree remains in the window
    assert _board_allow.scanned == 1700000123
    for _bad_ts in (None, 0, -5, True, "bad", float("inf"), float("nan")):
        _lj.write_text(json.dumps({"ts": _bad_ts, "rows": [_b("q", "agent")]}))
        assert dash.board(with_ids=True)[1].scanned is None
    _lj.write_text(json.dumps({"ts": 1, "rows": [_b("q", "agent"), _b("m", "me"), _b("d", "done", "done")]}))
    os.environ["GREENLIGHT_ONLY"] = '["/w/q"]'  # the focused window's workspaces only (an older app: a bare list of paths)
    assert dash.board().splitlines() == ["- q (no MR, o/g): freeform · on agent · q act · do: No agent is running: start one on the goal."], dash.board()
    assert dash.board(only=["/w/m", "/w/d"]).splitlines() == ["- m (no MR, o/g): freeform · on me · m act", "(1 more finished)"]
    assert len(dash.board(only=False).splitlines()) == 3  # `dash.py board --all`: past the window's scope
    os.environ["GREENLIGHT_ONLY"] = "false"  # malformed scalar must fail closed, never widen to all
    try:
        dash.board()
        raise AssertionError("expected ValueError for malformed GREENLIGHT_ONLY")
    except ValueError:
        pass
    del os.environ["GREENLIGHT_ONLY"]
# a second checkout of the repo's base branch (a Claude subagent's .claude/worktrees/x on main) has no lifecycle: a scan row
# from before that rule, or a stale goal on it, isn't on the board as a workspace to rebase or start an agent on
_main = {"worktreeId": "main", "displayName": "g", "path": "/w/main", "repo": "g", "repoId": "/w/main", "branch": "refs/heads/main", "isMainWorktree": True}
_copy = _w("voice-echo", comment="Rebase it - merge conflicts with base", repoId="/w/main") | {"branch": "refs/heads/main"}
_lj.write_text(json.dumps({"ts": 1, "rows": [_b("q", "agent"), _b("voice-echo", "agent")]}))
with mock.patch.object(dash, "live_agents", return_value=_live("q") | {"main": (_main, {}), "voice-echo": (_copy, {})}):
    assert [l.split(" ")[1] for l in dash.board().splitlines()] == ["q"], dash.board()
# trees() also omits stale scan metadata for on_base copies
with mock.patch.object(dash.ade.get("native"), "call", return_value={"worktrees": [_w("q", repoId="/w/main"), _main, _copy]}):
    by_name = {t["name"]: t for t in dash.trees()}
    assert "puck" in by_name["q"] and "puck" not in by_name["voice-echo"] and "puck" not in by_name["g"]
_lj.write_text(json.dumps({"ts": 1, "rows": [_b("q", "agent"), _b("m", "me"), _b("d", "done", "done")]}))
# `ade worktree create` started a workspace and its agent after the scan: it's on the board at once, as on the dashboard, with the live
# agent; one deleted since the scan is gone; and the scan's stale agent state gives way to the live one
_new = _w("openai-live-voice", comment="Switch voice", agents=[{"state": "working"}])
_now = _live("q") | {"openai-live-voice": (_new, {"state": "working"}), "x": (_w("x", "other", comment="Elsewhere"), {"state": "working"})}
_now["q"] = (_now["q"][0], {"state": "working"})
with mock.patch.object(dash, "live_agents", return_value=_now):
    b = dash.board().splitlines()
    assert b == ["- q (no MR, o/g): freeform · on agent · q act · agent working",  # live: an agent is on it now, so no "start one"
                 "- openai-live-voice (no MR, g): freeform · on parked · no lifecycle: goal only · agent working",
                 "- x (no MR, other): freeform · on parked · no lifecycle: goal only · agent working"], b  # m and d were deleted
    # the window's scope as the app sends it now: its worktrees' paths as listed before the create, and their repos
    os.environ["GREENLIGHT_ONLY"] = json.dumps({"paths": ["/w/q"], "repos": ["g"]})
    assert [l.split(" ")[1] for l in dash.board().splitlines()] == ["q", "openai-live-voice"], dash.board()  # x's repo is another window's
    os.environ["GREENLIGHT_ONLY"] = json.dumps({"paths": ["/w/q"], "repos": []})
    assert [l.split(" ")[1] for l in dash.board().splitlines()] == ["q"]
    del os.environ["GREENLIGHT_ONLY"]
with mock.patch.object(dash, "live_agents", side_effect=RuntimeError("orca: not running")):  # the ADE not answering: the scan alone, as before
    assert dash.board().splitlines()[0] == "- m (no MR, o/g): freeform · on me · m act"
dash.greenlight.run = _run
_lj.write_text(_old) if _old is not None else _lj.unlink()
print("moves ok")

# Basement: ports, diff, new-workspace input checks
assert dash.listeners("p10\ncnode\nf3\nn*:5173\nf4\nn127.0.0.1:8080\np11\nn[::1]:3000\n") == {10: ("node", {5173, 8080}), 11: ("", {3000})}
assert dash.under([(2, 1), (3, 2), (9, 8)], [1]) == {1, 2, 3}
assert dash.BRANCH_RE.fullmatch("feat/ports-1") and not dash.BRANCH_RE.fullmatch("-rf") and not dash.BRANCH_RE.fullmatch("a b")
assert dash.tree_new("/nowhere", {"name": "../x"})["error"] and dash.tree_new("/nowhere", {"name": "ok", "base": "--x"})["error"]
import subprocess as _sp
with tempfile.TemporaryDirectory() as _d:
    _g = lambda *a: _sp.run(["git", "-C", _d, *a], capture_output=True, check=True)
    _g("init", "-q"); _g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x")
    open(os.path.join(_d, "f.txt"), "w").write("hi\n"); _g("add", "f.txt")
    _df = dash.tree_diff(_d, "head")
    assert _df["files"] == [["f.txt", "1", "0"]] and "+hi" in _df["patch"] and not _df["cut"], _df
    open(os.path.join(_d, "new.py"), "w").write("a\nb\n"); open(os.path.join(_d, "empty"), "w").close()  # untracked: an agent's new files
    assert dash.tree_diff(_d, "head")["files"] == [["f.txt", "1", "0"], ["empty", "0", "0"], ["new.py", "2", "0"]], dash.tree_diff(_d, "head")
    assert dash.tree_diff(_d, "head")["status"] == ["A", "U", "U"]  # staged new file, then the untracked ones
    assert dash.tree_diff(_d, "branch")["error"]  # no origin to compare with
    assert dash.hook("exit 3", _d).startswith("exit 3") and dash.hook("true", _d) is None
print("basement ok")

# forge: Chief's list of open MRs/PRs and issues, one line each with its status, age and the workspace already on it
now = 1_800_000_000
mr = dash.gl_item({"iid": 7, "source_branch": "b", "draft": True, "has_conflicts": True, "detailed_merge_status": "draft_status",
                   "references": {"full": "acme/widgets!7"}, "title": "Fix it", "web_url": "u", "updated_at": "2027-01-15T08:00:00.000Z"}, "mine")
assert dash.forge_line(mr, {"acme/widgets!7": "fix-it"}, now) == "- [acme/widgets!7](u) Fix it · draft · conflicts · updated today · workspace: fix-it", dash.forge_line(mr, {"acme/widgets!7": "fix-it"}, now)
iss = dash.gh_item({"number": 3, "title": "Bug", "url": "v", "updatedAt": "2027-01-10T08:00:00Z", "repository": {"nameWithOwner": "octo/app"},
                    "labels": {"nodes": [{"name": "bug"}]}, "closedByPullRequestsReferences": {"totalCount": 0}}, "issue")
assert dash.forge_line(iss, {}, now) == "- [octo/app#3](v) Bug · bug · no PR · updated 5d ago", dash.forge_line(iss, {}, now)
pr = dash.gh_item({"number": 4, "title": "Feat", "url": "w", "isDraft": False, "updatedAt": "", "reviewDecision": "CHANGES_REQUESTED", "mergeable": "CONFLICTING",
                   "repository": {"nameWithOwner": "octo/app"}, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}, "review")
assert dash.forge_line(pr, {}, now) == "- [octo/app#4](w) Feat · conflicts · CI failure · changes requested", dash.forge_line(pr, {}, now)

# record / history / page / stream resilience: corrupt state.json or cache never breaks dashboard updates
dash.DASH.mkdir(parents=True, exist_ok=True)
_sf = dash.DASH / "state.json"
_sf.write_text('{"alpha": ["working", "ci", "agent"]}]}')  # trailing bytes from a concurrent non-atomic write
_p1 = {"name": "alpha", "state": "needs", "step": "review", "owner": "me", "action": "review it"}
dash.record([_p1])
assert json.loads(_sf.read_text()) == {"alpha": ["needs", "review", "me"]}
assert not list(dash.DASH.glob(".state.json.*.tmp"))
_sf.write_text("[]")  # valid JSON, wrong shape
dash.record([_p1])
assert json.loads(_sf.read_text()) == {"alpha": ["needs", "review", "me"]}
dash.record([{**_p1, "state": "done", "step": "done", "owner": "done", "action": "merged"}])
_hist_file = dash.DASH / "alpha.jsonl"
with open(_hist_file, "a") as _hf:
    _hf.write("{corrupt line\n")
_hist = dash.history("alpha")
assert len(_hist) == 1 and "needs → done" in _hist[0]["text"], _hist
_page_cache = dash.DASH / "pages" / "alpha.json"
_page_cache.parent.mkdir(parents=True, exist_ok=True)
_page_cache.write_text("{corrupt")
with mock.patch.object(dash, "facts", return_value={"puck": {**_p1, "agent": {"state": "idle"}, "mr": None}}), \
     mock.patch.object(dash, "design", return_value={"puck": None, "tiles": [], "wide": None}):
    _pg = dash.page("alpha")
assert _pg["name"] == "alpha" and _pg["layout"] == {"puck": None, "tiles": [], "wide": None} and json.loads(_page_cache.read_text())["v"] == dash.PAGE_V
import contextlib as _cl, io as _io
_out = _io.StringIO()
with mock.patch.object(dash, "snapshot", return_value={"pucks": [_p1]}), \
     mock.patch.object(dash, "record", side_effect=OSError("disk full")), \
     mock.patch.object(dash, "oops") as _oops, \
     mock.patch.object(dash, "_nap", side_effect=StopIteration), \
     mock.patch.object(sys, "stdout", _out), \
     _cl.suppress(StopIteration):
    dash._stream(1)
assert json.loads(_out.getvalue().strip()) == {"pucks": [_p1]} and _oops.call_count == 1
_out2 = _io.StringIO()
with mock.patch.object(dash, "snapshot", side_effect=RuntimeError("boom")), \
     mock.patch.object(dash, "oops") as _oops2, \
     mock.patch.object(dash, "_nap", side_effect=StopIteration), \
     mock.patch.object(sys, "stdout", _out2), \
     _cl.suppress(StopIteration):
    dash._stream(1)
assert json.loads(_out2.getvalue().strip()) == {"error": "boom"} and _oops2.call_count == 1
with mock.patch.object(dash, "snapshot", side_effect=BrokenPipeError), \
     mock.patch.object(dash, "oops") as _oops3:
    dash._stream(1)
assert _oops3.call_count == 0
with mock.patch.object(dash.os, "replace", side_effect=OSError("fail")), _cl.suppress(OSError):
    dash._write_json(dash.DASH / "fail.json", {"a": 1})
assert not list(dash.DASH.glob(".fail.json.*.tmp"))
print("resilience ok")
import signal as _sig
assert _sig.getsignal(_sig.SIGUSR1) is dash._poke  # _stream took it above
os.kill(os.getpid(), _sig.SIGUSR1)  # a poke: the next nap ends at once, and only that one
_t6 = time.monotonic()
dash._nap(30)
assert time.monotonic() - _t6 < 2 and not dash._poked
_t6 = time.monotonic()
dash._nap(0.3)
assert time.monotonic() - _t6 >= 0.3
print("stream poke ok")

# stream rev: bumped only when the board changes, and a restarted stream (the app re-runs `dash.py stream` without
# reloading the page) never repeats the last stream's rev, or a page whose signature is "rev:..." skips the new board


def _revs(frames):
    out, naps = _io.StringIO(), iter(range(len(frames) - 1))
    def nap(_every):
        if next(naps, None) is None:
            raise StopIteration
    with mock.patch.object(dash, "_frame", side_effect=[dict(f) for f in frames]), mock.patch.object(dash, "record"), \
         mock.patch.object(dash, "_nap", side_effect=nap), mock.patch.object(sys, "stdout", out), _cl.suppress(StopIteration):
        dash._stream(1)
    return [json.loads(line)["rev"] for line in out.getvalue().splitlines()]


_fa = {"ts": 1, "pucks": [{"name": "a", "state": "working"}]}
_fb = {"ts": 2, "pucks": [{"name": "a", "state": "done"}]}
_old = _revs([_fa, {**_fa, "ts": 9, "usage": {"x": 1}}])
assert len(_old) == 2 and _old[0] == _old[1] and isinstance(_old[0], str)  # ts/usage alone don't bump it
_new = _revs([_fb])
assert _new[0] != _old[-1]  # first frame of a new stream: a new signature even though both counters are at 1
_moved = _revs([_fa, _fb])
assert _moved[0] != _moved[1]
print("stream rev ok")
# the app's poke: a line on the stream's stdin (moved off fd 0) ends the nap at once; its EOF (every app before pokes closed
# stdin) ends the watch, never a spin, and the nap runs its full length
_pr, _pw = os.pipe()
dash._POKE_FD = _pr
try:
    os.write(_pw, b"\n")
    _t6 = time.monotonic()
    dash._nap(30)
    assert time.monotonic() - _t6 < 2 and _pr == dash._POKE_FD, "a line on stdin didn't end the nap"
    _t6 = time.monotonic()
    dash._nap(0.3)  # control: nothing written, the full nap
    assert time.monotonic() - _t6 >= 0.3 and _pr == dash._POKE_FD
    os.close(_pw)
    _t6 = time.monotonic()
    dash._nap(0.3)
    assert time.monotonic() - _t6 >= 0.3 and dash._POKE_FD is None, "stdin's EOF ended the nap early or kept being watched"
finally:
    dash._POKE_FD = None
    os.close(_pr)
# the stream takes its stdin off fd 0 (its children get /dev/null, never the app's pipe) and gives it back when it ends
_fd0 = os.fstat(0)
_null = os.stat(os.devnull)
_seen0 = []


def _frame_fd0(*_a):
    st = os.fstat(0)
    _seen0.append((st.st_dev, st.st_ino, st.st_rdev))
    return {"pucks": []}


with mock.patch.object(dash, "_frame", side_effect=_frame_fd0), mock.patch.object(dash, "record"), \
     mock.patch.object(dash, "_nap", side_effect=StopIteration), mock.patch.object(sys, "stdout", _io.StringIO()), \
     _cl.suppress(StopIteration):
    dash._stream(1)
assert _seen0 == [(_null.st_dev, _null.st_ino, _null.st_rdev)], (_seen0, _null)
assert (os.fstat(0).st_dev, os.fstat(0).st_ino) == (_fd0.st_dev, _fd0.st_ino) and dash._POKE_FD is None, "stdin not given back"
print("stream stdin poke ok")

# one feed: `dash.py stream 5 --trees`, through main() and the real snapshot/trees code, with only the ADE's `worktree ps` faked:
# one listing a frame, and Center's puck and the Basement's row agree about the agent
_wt = {"worktreeId": "w1", "path": "/w/one", "displayName": "one", "branch": "refs/heads/one", "repo": "r", "comment": "do it",
       "agents": [{"state": "working", "agent": "claude"}]}
_ps = []


def _fake_ade(*a):
    _ps.append(a)
    assert a[:2] == ("worktree", "ps"), a
    return {"worktrees": [_wt]}


class _OneFrame(Exception):
    pass


_last_keep = (dash.greenlight.STATE / "last.json").read_text()
(dash.greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": []}))
_out5, _t5 = _io.StringIO(), time.time()
with mock.patch.object(dash.ade.get("native"), "call", side_effect=_fake_ade), \
     mock.patch.object(sys, "argv", ["dash.py", "stream", "5", "--trees"]), mock.patch.object(dash, "_nap", side_effect=_OneFrame), \
     mock.patch.object(sys, "stdout", _out5), _cl.suppress(_OneFrame):
    dash.main()
_n_ps = len(_ps)
with mock.patch.object(dash.ade.get("native"), "call", side_effect=_fake_ade):
    _alone = dash.trees([])  # what `dash.py trees` lists from the same worktrees
(dash.greenlight.STATE / "last.json").write_text(_last_keep)
_f = json.loads(_out5.getvalue().splitlines()[0])
assert _n_ps == 1, _ps  # Center's snapshot and the Basement's payload: one `worktree ps`
_b = _f["basement"]
assert [{k: v for k, v in r.items() if k not in ("agentSessions", "resume")} for r in _b["trees"]] == _alone  # add_resume's
assert [r["path"] for r in _b["trees"]] == [p["path"] for p in _f["pucks"]] == ["/w/one"], _f
assert _b["trees"][0]["agent"] == _f["pucks"][0]["state"] == "working", _f
assert {"listOk", "panes", "repoHosts", "agents", "usage"} <= set(_b), sorted(_b)
# listedAt: when the frame's own listing ran (before Center's snapshot), on this host's clock: the app keeps the newest listing
assert _t5 <= _b["listedAt"] <= _f["ts"] + 1, (_t5, _b["listedAt"], _f["ts"])
with mock.patch.object(dash, "trees", return_value=[]), mock.patch.object(dash, "add_resume", return_value=True):
    assert dash.trees_payload(listed_at=12.5)["listedAt"] == 12.5 and time.time() - dash.trees_payload()["listedAt"] < 5
with mock.patch.object(dash, "snapshot", return_value={"pucks": []}) as _snap2:
    assert dash._frame(False) == {"pucks": []} and _snap2.call_args.kwargs == {}  # without --trees: the stream as before
with mock.patch.object(dash, "live_agents", return_value={}), mock.patch.object(dash, "snapshot", return_value={"pucks": []}), \
     mock.patch.object(dash, "trees_payload", side_effect=RuntimeError("tmux gone")), mock.patch.object(dash, "oops") as _oops4:
    assert dash._frame(True) == {"pucks": []} and _oops4.call_count == 1  # Center's frame still goes out
print("one feed ok")
with mock.patch.object(dash, "mark_external"):
    _rows = dash.trees([], {"native": [{**_wt, "branch": "refs/heads/one", "agents": [], "comment": "later (parked)"},
                                       {**_wt, "path": "/w/two", "displayName": "two", "branch": "refs/heads/two", "agents": [], "comment": "ship it"}]})
assert [r.get("parked") for r in _rows] == [True, None], _rows  # the sidebar's Parked: Center's `hidden`
print("trees parked ok")

# trees reads the saved steward card too: both the watching and drift badges, absent when switched off.
_steward_last = (dash.greenlight.STATE / "last.json").read_text()
try:
    (dash.greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{"path": "/w/one", "name": "one", "card": "trees-steward"}]}))
    for _steward, _drift in ((True, None), (True, {"kind": "head_changed"}), (False, None)):
        dash.ws_state.save({**dash.ws_state.blank("trees-steward"), "steward": _steward, "steward_drift": _drift})
        with mock.patch.object(dash, "mark_external"):
            _rows = dash.trees([], {"native": [{**_wt, "branch": "refs/heads/one", "agents": []}]})
        assert _rows[0].get("steward", False) is _steward, _rows
        assert _rows[0].get("steward_drift", False) is bool(_drift), _rows
    for _mr_state in ("opened", "merged", "closed"):
        (dash.greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{"path": "/w/one", "name": "one", "mr": {"state": _mr_state},
            "next": {"step": "done", "owner": "done", "action": ""}}]}))
        with mock.patch.object(dash, "mark_external"):
            _rows = dash.trees([], {"native": [{**_wt, "branch": "refs/heads/one", "agents": [], "comment": "later (parked)"}]})
        assert _rows[0].get("parked", False) is (_mr_state == "opened"), _rows
        assert _rows[0]["state"] == "done", _rows
finally:
    (dash.greenlight.STATE / "last.json").write_text(_steward_last)
print("trees steward ok")

# per-repo qualified lifecycles (org/repo) and pre-merge / pre-MR custom signoff moves
_org = dash.settings("lifecycle-set", "team-a/shared", json.dumps({
    "stages": [{"key": "rfc", "req": "RFC ready.", "done": "signoff"}, {"key": "mr_open", "req": ""},
               {"key": "legal", "req": "Legal ok.", "done": "signoff", "run": "echo ok > legal.txt"}, {"key": "merge", "req": ""}],
    "options": {"merge_method": "squash"}, "rules": "", "intro": ""}))
assert _org["source"] == "yours" and _org["options"]["merge_method"] == "squash"
assert (dash.greenlight.STATE / "lifecycles" / "team-a__shared.md").exists()
assert dash.settings("lifecycle-get", "team-a/../x", "")["error"]
assert dash.settings("lifecycle-reset", "team-a/shared", "")["source"] == "default"
(dash.greenlight.STATE / "lifecycles/pre.md").write_text(dash.greenlight.lifecycle_md("pre", {
    "stages": [{"key": "rfc", "req": "RFC.", "done": "signoff"}, {"key": "mr_open", "req": ""},
               {"key": "legal", "req": "Legal.", "done": "signoff", "run": "echo yes > pre.txt"}, {"key": "merge", "req": ""}]}))
_open_so = {"path": "/w/pre", "project": "acme/pre", "mr": {"state": "opened", "role": "author", "ref": "!3", "conflicts": False, "pipeline": "success", "todo_threads": []},
            "next": {"step": "legal", "owner": "me", "cmd": ["python3", "greenlight.py", "signoff", "acme/pre", "3", "legal"]}}
assert dash.moves(_open_so) == [{"kind": "signoff", "step": "legal", "run": "echo yes > pre.txt"}]
# urgent fix suppresses pre-merge signoff without misrouting to review
assert [m["kind"] for m in dash.moves({**_open_so, "mr": {**_open_so["mr"], "pipeline": "failed"}})] == ["ci"]
_pre_mr_so = {"name": "pre-ws", "path": "/w/pre", "project": "acme/pre", "forge": "github", "mr": None,
              "next": {"step": "rfc", "owner": "me", "cmd": ["python3", "greenlight.py", "signoff", "acme/pre", "@b", "rfc"]}}
assert dash.moves(_pre_mr_so) == [{"kind": "signoff", "step": "rfc", "run": ""}]
# after pre-MR stage passes, progress sits at mr_open (index 1), not back at index 0
assert dash.progress({**_pre_mr_so, "next": {"step": "freeform", "owner": "agent"}}) == (0.25, ["rfc", "mr_open", "legal", "merge"], 1)
# tree_signoff for pre-MR row returns workspace name as ref (never None)
_lj2 = dash.greenlight.STATE / "last.json"
_prev_lj2 = _lj2.read_text() if _lj2.exists() else None
_lj2.write_text(json.dumps({"ts": 1, "rows": [_pre_mr_so]}))
with mock.patch.object(dash.greenlight, "run", return_value=""):
    assert dash.tree_signoff("/w/pre") == {"op": "signoff", "path": "/w/pre", "ref": "pre-ws", "sha": None, "step": "rfc", "ok": True, "ran": ""}
_lj2.write_text(_prev_lj2) if _prev_lj2 is not None else _lj2.unlink()
print("per-repo lifecycle ok")

# snapshot() tolerates corrupt rows with None lastAssistantMessage/last or missing agent/next dicts
_lj3 = dash.greenlight.STATE / "last.json"
_prev_lj3 = _lj3.read_text() if _lj3.exists() else None
_lj3.write_text(json.dumps({
    "ts": 1,
    "rows": [
        {"id": "wt-null", "name": "null-msg", "path": "/w/null", "project": "acme/w", "goal": None,
         "agent": {"state": "waiting", "type": "claude", "last": None}, "mr": None,
         "next": {"step": "unknown", "owner": None, "action": None}},
        {"id": "wt-bare", "name": "bare-row", "path": "/w/bare", "project": "", "goal": "broken"},
        # wrong types: a number where the agent's last message and the next action's text go
        {"id": "wt-num", "name": "num-row", "path": "/w/num", "project": "acme/w", "goal": "g",
         "agent": {"state": "waiting", "last": 5}, "next": {"step": "ci_green", "owner": "agent", "action": 1}},
        {"id": "wt-list", "name": "list-path", "path": ["/w/list"], "project": "acme/w", "goal": "g"},  # takes the live path
    ],
}))
_live_corrupt = {
    "wt-null": ({"worktreeId": "wt-null", "displayName": "null-msg", "path": "/w/null", "repo": "w", "branch": "b"},
                {"state": "waiting", "agentType": "claude", "lastAssistantMessage": None}),
    "wt-bare": ({"worktreeId": "wt-bare", "displayName": "bare-row", "path": "/w/bare", "repo": "w", "branch": ""}, {}),
    "wt-num": ({"worktreeId": "wt-num", "displayName": "num-row", "path": "/w/num", "repo": "w", "branch": "n"},
               {"state": "waiting", "agentType": "codex"}),
    "wt-list": ({"worktreeId": "wt-list", "displayName": "list-path", "path": "/w/list", "repo": "w", "branch": "l"}, {}),
}
with mock.patch.object(dash, "live_agents", return_value=_live_corrupt), \
     mock.patch.object(dash.blocking, "cached", return_value={}):
    _corrupt_snap = dash.snapshot()
    assert len(_corrupt_snap["pucks"]) == 4
    assert {p["name"] for p in _corrupt_snap["pucks"]} == {"null-msg", "bare-row", "num-row", "list-path"}
    assert next(p for p in _corrupt_snap["pucks"] if p["name"] == "list-path")["path"] == "/w/list"
# trees() also tolerates corrupt/partial last.json rows missing agent/next/name or non-dict entries
_lj3.write_text(json.dumps({
    "ts": 1,
    "rows": [
        "not-a-dict",
        {"id": "wt-list", "name": "list-path", "path": ["/w/list"]},  # a path that can't be a dict key is skipped
        {"id": "wt-num", "name": "num-row", "path": "/w/num", "project": "acme/w", "next": {"step": "ci_green", "owner": "agent", "action": 1}},
        {"id": "wt-bare", "path": "/w/bare", "project": "", "goal": "broken"},
        {"id": "wt-null", "name": "null-msg", "path": "/w/null", "project": "acme/w", "agent": None, "next": None},
        # a forge and an open MR but no project: progress() and moves() read r["project"]
        {"id": "wt-noproj", "name": "no-project", "path": "/w/noproj", "forge": "gitlab", "mr": {"state": "opened", "ref": "!7"}},
    ],
}))
_corrupt_ws = {
    "worktrees": [
        {"worktreeId": "wt-bare", "displayName": "bare-row", "path": "/w/bare", "repo": "w", "branch": "main", "agents": []},
        {"worktreeId": "wt-null", "displayName": "null-msg", "path": "/w/null", "repo": "w", "branch": "feat", "agents": [{"state": "waiting"}]},
        {"worktreeId": "wt-noproj", "displayName": "no-project", "path": "/w/noproj", "repo": "w", "branch": "fix", "agents": []},
        {"worktreeId": "wt-num", "displayName": "num-row", "path": "/w/num", "repo": "w", "branch": "n", "agents": []},
    ]
}
with mock.patch.object(dash.ade.get("native"), "call", return_value=_corrupt_ws), \
     mock.patch.object(dash.blocking, "cached", return_value={}):
    _corrupt_trees = {t["name"]: t for t in dash.trees()}
    assert set(_corrupt_trees) == {"bare-row", "null-msg", "no-project", "num-row"}
    assert _corrupt_trees["no-project"]["puck"] == "no-project" and _corrupt_trees["no-project"]["steps"], _corrupt_trees["no-project"]
    assert _corrupt_trees["bare-row"]["puck"] == "bare-row" and _corrupt_trees["bare-row"]["step"] == "freeform"
    assert _corrupt_trees["null-msg"]["state"] == "needs" and _corrupt_trees["null-msg"]["owner"] == "parked"
_lj3.write_text(_prev_lj3) if _prev_lj3 is not None else _lj3.unlink()
print("corrupt snapshot & trees ok")

# CLI `dash.py page` catches backend failures via oops() and emits JSON error instead of crashing
_page_out = _io.StringIO()
with mock.patch.object(sys, "argv", ["dash.py", "page", "fix-auth"]), \
     mock.patch.object(dash, "page", side_effect=RuntimeError("orca down")), \
     mock.patch.object(dash, "oops") as _page_oops, \
     mock.patch.object(sys, "stdout", _page_out):
    dash.main()
assert json.loads(_page_out.getvalue().strip()) == {"name": "fix-auth", "error": "orca down"} and _page_oops.call_count == 1
print("page cli resilience ok")

# `dash.py turn <mc-session>`: a Basement pane's screen through greenlight's own agent_state (the page's "Finished" badge)
import ade_basement  # noqa: E402
_seen = []
_screens = {"=mc-ask:": "⏺ I can fix it two ways.\nShould I keep the old flag?\n\n❯ \n? for shortcuts\n",
            "=mc-done:": "⏺ Pushed and opened the MR.\n\n❯ \n? for shortcuts\n",
            "=mc-limit:": "⏺ Working on it\nYou've hit your usage limit · resets 5pm\n\n❯ \n"}
_cap = lambda *a: _seen.append(a) or _screens[a[-1]]
import decide  # noqa: E402
with mock.patch.object(ade_basement, "tmux", side_effect=_cap), \
     mock.patch.object(decide, "choice", return_value={"provider": "local", "confidence": 0, "choice": "", "probs": {}}):  # the patterns, not a model
    assert dash.turn("mc-ask")["state"] == "waiting_for_user", "a question asked in prose isn't finished"
    assert dash.turn("mc-done")["state"] == "finished"
    assert dash.turn("mc-limit")["state"] == "rate_limited"
assert _seen[0] == ("capture-pane", "-p", "-e", "-t", "=mc-ask:"), _seen[0]
for _argv, _want in ((["dash.py", "turn", "mc-done"], {"session": "mc-done", "state": "finished"}),
                     (["dash.py", "turn", "mc-x"], {"session": "mc-x", "error": "tmux down"})):
    _turn_out = _io.StringIO()
    with mock.patch.object(sys, "argv", _argv), mock.patch.object(sys, "stdout", _turn_out), mock.patch.object(dash, "oops"), \
         mock.patch.object(ade_basement, "tmux", side_effect=_cap if _argv[2] == "mc-done" else RuntimeError("tmux down")):
        dash.main()
    _got = json.loads(_turn_out.getvalue())
    assert {k: _got[k] for k in _want} == _want, _got
for _gone_err in ("tmux capture-pane: can't find session: mc-gone", "tmux capture-pane: can't find pane: %9"):
    _turn_out = _io.StringIO()
    with mock.patch.object(sys, "argv", ["dash.py", "turn", "mc-gone"]), mock.patch.object(sys, "stdout", _turn_out), \
         mock.patch.object(dash, "oops") as _gone_oops, \
         mock.patch.object(ade_basement, "tmux", side_effect=RuntimeError(_gone_err)):
        dash.main()
    assert json.loads(_turn_out.getvalue()) == {"session": "mc-gone", "state": "gone", "prob": 1.0}
    assert _gone_oops.call_count == 0
with mock.patch.object(sys, "argv", ["dash.py", "turn", "bad;session"]), mock.patch.object(sys, "stdout", _io.StringIO()):
    try:
        dash.main()
        raise AssertionError("a session that isn't mc-… must be refused")
    except SystemExit:
        pass
print("turn ok")

# `dash.py ask --suggest` / `answer --batch`: the flags reach ask_user and answer_batch; a bad batch is an error, never a crash
def _cli(argv, stdin=""):
    out = _io.StringIO()
    with mock.patch.object(sys, "argv", ["dash.py", *argv]), mock.patch.object(sys, "stdin", _io.StringIO(stdin)), mock.patch.object(sys, "stdout", out):
        dash.main()
    return json.loads(out.getvalue())
with mock.patch.object(dash, "ask_user", return_value={"name": "ws", "kind": "prompt", "options": []}) as _au:
    assert _cli(["ask", "ws", "--suggest"])["kind"] == "prompt" and _au.call_args.kwargs["suggest"] is True
    _cli(["ask", "ws"]); assert _au.call_args.kwargs["suggest"] is False
with mock.patch.object(dash, "answer_batch", return_value={"ok": True, "via": "keys"}) as _ab:
    assert _cli(["answer", "ws", "--batch"], json.dumps({"answers": [{"keys": ["1"], "labels": ["A"]}]})) == {"name": "ws", "ok": True, "via": "keys"}
    assert _ab.call_args.args == ("ws", [{"keys": ["1"], "labels": ["A"]}])
    assert _cli(["answer", "ws", "--batch"], "not json") == {"name": "ws", "error": "no answers to send"}
    assert _cli(["answer", "ws", "--batch"], "[1]") == {"name": "ws", "error": "no answers to send"}
    assert _cli(["answer", "ws", "--batch"], "") == {"name": "ws", "error": "empty answer"}
    for how in (["--batch"], ["--chat"], []):  # too long is an error, never half an answer
        assert "too long" in _cli(["answer", "ws", *how], "x" * 200_001)["error"]
with mock.patch.object(dash, "answer", return_value={"ok": True}) as _an:
    assert _cli(["answer", "ws", "--chat"], "why?") == {"name": "ws", "ok": True} and _an.call_args.kwargs["chat"] is True
    assert _cli(["answer", "ws"], "y" * 9000)["ok"] and _an.call_args.args[1] == "y" * 9000
print("ask/answer cli ok")

# `dash.py trees` includes live Basement tmux agent pane states (`panes`) and configured agents, tolerating tmux failures
with mock.patch.object(ade_basement, "pane_states", return_value={"mc-a": {"state": "done", "title": "✳ Done"}}):
    assert dash.basement_panes() == {"mc-a": {"state": "done", "title": "✳ Done"}}
    _trees_out = _io.StringIO()
    with mock.patch.object(sys, "argv", ["dash.py", "trees"]), mock.patch.object(sys, "stdout", _trees_out), \
         mock.patch.object(dash, "trees", return_value=[]), \
         mock.patch.dict(dash.greenlight.CONFIG, {"agents": ["agy", "codex", "claude"]}):
        dash.main()
    _trees_payload = json.loads(_trees_out.getvalue())
    assert _trees_payload["trees"] == []
    assert _trees_payload["panes"] == {"mc-a": {"state": "done", "title": "✳ Done"}}
    assert isinstance(_trees_payload["repoHosts"], dict)
    assert _trees_payload["agents"] == ["agy", "codex", "claude"]
with mock.patch.object(ade_basement, "pane_states", side_effect=OSError("no tmux")):
    assert dash.basement_panes() == {}
print("basement panes ok")

# agy transcripts, pending ask_question (list and JSON-encoded string + GENERIC clear + %20 URI), multi-agent menu pickers, and <harness>:<model> opts
import sqlite3  # noqa: E402
_agy_home = Path(tempfile.mkdtemp())
_ws_dir = "/w/agy demo"
_cid1, _cid2 = "conv-aaa-111", "conv-bbb-222"
_db = sqlite3.connect(_agy_home / "conversation_summaries.db")
_db.execute("create table conversation_summaries (conversation_id text, workspace_uris text)")
_db.execute("insert into conversation_summaries values (?, ?)", (_cid1, json.dumps(["file:///w/agy%20demo"])))
_db.execute("insert into conversation_summaries values (?, ?)", (_cid2, json.dumps(["file:///w/agy%20demo"])))
_db.execute("insert into conversation_summaries values (?, ?)", ("conv-other", json.dumps(["file:///w/agy%20demo-other"])))
_db.commit()
_db.close()
_t1 = _agy_home / "brain" / _cid1 / ".system_generated" / "logs" / "transcript.jsonl"
_t2 = _agy_home / "brain" / _cid2 / ".system_generated" / "logs" / "transcript.jsonl"
_t1.parent.mkdir(parents=True)
_t2.parent.mkdir(parents=True)
_t1.write_text("\n".join([
    json.dumps({"type": "USER_INPUT", "content": "Fix the tests"}),
    json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]}),
    json.dumps({"type": "PLANNER_RESPONSE", "content": "All tests pass."}),
]) + "\n")
_t2.write_text("\n".join([
    json.dumps({"type": "USER_INPUT", "content": "Should I merge?"}),
    json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps([{"question": "Merge now?", "options": ["Yes", "No"]}])}}]}),
]) + "\n")
os.utime(_t1, (time.time() - 10, time.time() - 10))
os.utime(_t2, (time.time() - 1, time.time() - 1))
assert dash._agy_entries(_t1) == [("user", "Fix the tests"), ("tool", "run_command pytest -q"), ("assistant", "All tests pass.")]
with mock.patch.dict(os.environ, {"AGY_HOME": str(_agy_home), "CODEX_HOME": str(_agy_home / "no-codex")}), \
     mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "agy-ws", "path": _ws_dir}, {})}):
    _found = dash.transcript_files(_ws_dir)
    assert [k for _, k in _found] == ["agy", "agy"] and len(_found) == 2
    assert dash.pending_questions(_ws_dir) == [{"question": "Merge now?", "options": ["Yes", "No"]}]
    _tr = dash.transcript("agy-ws")
    assert any(e["id"].startswith(f"{_cid2}:") and e.get("kind") == "agy" for e in _tr["entries"])
    assert any(e["id"].startswith(f"{_cid1}:") and e["text"] == "All tests pass." for e in _tr["entries"])
    # GENERIC tool result clears a previously answered ask_question
    _t2.write_text(_t2.read_text() + json.dumps({"type": "GENERIC", "content": "answered"}) + "\n")
    assert dash.pending_questions(_ws_dir) is None
# Codex (›), agy (▸), and unboxed > prompts: menus recognized; empty prompts are not menus
assert dash.menu(["Pick:", "› 1. Approve", "  2. Skip"]) == [("1", "Approve"), ("2", "Skip")]
assert dash.menu(["Pick:", "▸ 1. Yes", "  2. No"]) == [("1", "Yes"), ("2", "No")]
assert dash.menu(["1. Foo", "2. Bar", "›"]) == []
assert dash.menu(["1. Foo", "2. Bar", ">"]) == []
# --model accepts <harness>:<model> ids
assert dash._model_opts(["page", "ws", "--model", "agy:claude-opus-5-5-high", "--effort", "low"]) == {"model": "agy:claude-opus-5-5-high", "effort": "low"}
print("agy transcripts, menus & trees agents ok")

# `dash.transcript` prefers recorded tmux pane logs when present, and extracts ISO timestamps on JSONL fallback
import pane_log  # noqa: E402
_pl_dir = Path(tempfile.mkdtemp())
_pl_home = _pl_dir / "pane-logs"
_pl_home.mkdir(mode=0o700)
(_pl_home / "mc-log1.jsonl").write_text(
    json.dumps({"ts": 1_700_000_000_000, "meta": {"session": "mc-log1", "cwd": "/w/plog", "gen": 0}}) + "\n"
    + json.dumps({"ts": 1_700_000_010_000, "d": "● Bash(pytest -q)\r\n2 passed\r\n"}) + "\n"
    + json.dumps({"ts": 1_700_000_070_000, "d": "done\r\n"}) + "\n"
)
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "plog", "path": "/w/plog"}, {})}), \
     mock.patch.object(pane_log, "default_log_dir", return_value=_pl_home), \
     mock.patch.object(ade_basement, "panes", return_value=[]):
    _pr = dash.transcript("plog")
    assert _pr["source"] == "pane" and _pr["session"] == "mc-log1"
    assert _pr["tool"] == "Bash" and _pr["tool_input"] == "pytest -q"
    assert _pr["last_output_ts"] == 1_700_000_070_000
    assert [(e["role"], e["text"], e["ts"]) for e in _pr["entries"]] == [
        ("line", "● Bash(pytest -q)", 1_700_000_010_000),
        ("line", "2 passed", 1_700_000_010_000),
        ("line", "done", 1_700_000_070_000),
    ]

# JSONL fallback parses ISO-8601 timestamps onto entries
_ts_dir = Path(tempfile.mkdtemp())
(_ts_dir / "t1.jsonl").write_text(
    json.dumps({"type": "assistant", "timestamp": "2026-11-24T12:00:00Z", "message": {"content": [{"type": "text", "text": "hello"}]}}) + "\n"
)
with mock.patch.object(dash, "live_agents", return_value={"w1": ({"displayName": "tsws", "path": "/w/tsws"}, {})}), \
     mock.patch.object(pane_log, "default_log_dir", return_value=_pl_home), \
     mock.patch.object(ade_basement, "panes", return_value=[]), \
     mock.patch.object(dash, "transcript_files", return_value=[(_ts_dir / "t1.jsonl", "claude")]):
    _tr = dash.transcript("tsws")
    assert _tr["source"] == "transcript"
    _msg = next(e for e in _tr["entries"] if e["role"] == "assistant")
    assert isinstance(_msg["ts"], int) and _msg["ts"] > 1_700_000_000_000 and _tr["last_output_ts"] == _msg["ts"]

# Empty pane log and plain shell pane log do NOT hijack Claude/Codex JSONL transcripts; agent pane chains `more` to JSONL history
(_pl_home / "mc-shell1.jsonl").write_text(
    json.dumps({"ts": 1_700_000_000_000, "meta": {"session": "mc-shell1", "cwd": "/w/tsws", "gen": 0}}) + "\n"
    + json.dumps({"ts": 1_700_000_010_000, "d": "$ ls\r\nREADME.md\r\n"}) + "\n"
)
(_pl_home / "mc-empty1.jsonl").write_text(
    json.dumps({"ts": 1_700_000_000_000, "meta": {"session": "mc-empty1", "cwd": "/w/emptyws", "gen": 0, "agent": "claude"}}) + "\n"
)
with mock.patch.object(dash, "live_agents", return_value={
        "w1": ({"displayName": "tsws", "path": "/w/tsws"}, {}),
        "w2": ({"displayName": "emptyws", "path": "/w/emptyws"}, {}),
        "w3": ({"displayName": "plog", "path": "/w/plog"}, {}),
     }), \
     mock.patch.object(pane_log, "default_log_dir", return_value=_pl_home), \
     mock.patch.object(ade_basement, "panes", return_value=[]), \
     mock.patch.object(dash, "transcript_files", return_value=[(_ts_dir / "t1.jsonl", "claude")]):
    assert dash.transcript("tsws")["source"] == "transcript", "plain shell must not hijack JSONL transcript"
    assert dash.transcript("emptyws")["source"] == "transcript", "empty pane log must fall back to JSONL transcript"
    _chained = dash.transcript("plog")
    assert _chained["source"] == "pane" and _chained["more"] == "t1:999999999"
    _older = dash.transcript("plog", before=_chained["more"])
    assert _older["source"] == "transcript" and any(e["text"] == "hello" for e in _older["entries"])
print("pane log transcript ok")

# dash.snapshot carries usage even on the first-run scan_error path (no last.json yet)
with mock.patch.object(dash, "usage_now", return_value=[{"id": "claude", "name": "Claude", "state": "ok", "windows": []}]):
    _last_bak = (dash.greenlight.STATE / "last.json").read_text()
    (dash.greenlight.STATE / "last.json").unlink()
    (dash.greenlight.STATE / "scan_error.json").write_text(json.dumps({"ts": 100, "msg": "token expired", "fix": "glab auth login"}))
    try:
        _first_err = dash.snapshot()
        assert _first_err["scan_error"]["msg"] == "token expired" and _first_err["usage"][0]["id"] == "claude"
    finally:
        (dash.greenlight.STATE / "scan_error.json").unlink(missing_ok=True)
        (dash.greenlight.STATE / "last.json").write_text(_last_bak)
# dash.snapshot passes mr.updated_at and merged_at from last.json through for the idle board's ages (#208 phase 6)
_ua_snap = {"ts": 200, "rows": [{"id": "w-ua", "name": "o/ua", "path": "/w/ua", "project": "o/p", "repo": "p", "forge": "gitlab",
                                  "goal": "Fix", "next": {"owner": "me", "step": "review", "action": "Review it"},
                                  "agent": {"state": "idle"}, "mr": {"iid": 5, "ref": "!5", "title": "Fix", "state": "opened",
                                                                     "updated_at": "2026-11-04T21:09:04Z", "merged_at": "2026-11-04T20:00:00Z"}}]}
with mock.patch.object(dash, "live_agents", return_value={"w-ua": ({"displayName": "ua", "path": "/w/ua", "repo": "p"}, {})}), \
     mock.patch.object(dash, "usage_now", return_value=[]):
    _ua_bak = (dash.greenlight.STATE / "last.json").read_text()
    (dash.greenlight.STATE / "last.json").write_text(json.dumps(_ua_snap))
    try:
        assert dash.snapshot()["pucks"][0]["mr"]["updated_at"] == "2026-11-04T21:09:04Z"
        assert dash.snapshot()["pucks"][0]["mr"]["merged_at"] == "2026-11-04T20:00:00Z"  # Runway's merged list
    finally:
        (dash.greenlight.STATE / "last.json").write_text(_ua_bak)
print("dash usage integration ok")

# dash.add_sessions discovers Claude, Codex, agy, opencode, and explicit ADE session IDs safely
with tempfile.TemporaryDirectory() as _sd:
    _sroot = Path(_sd)
    _fake_home = _sroot / "home"
    _w_claude = str(_sroot / "ws-claude")
    _w_codex = str(_sroot / "ws-codex")
    _w_agy = str(_sroot / "ws-agy")
    _w_oc = str(_sroot / "ws-oc")
    _w_explicit = str(_sroot / "ws-explicit")
    _w_multi = str(_sroot / "ws-multi")
    for _p in (_w_claude, _w_codex, _w_agy, _w_oc, _w_explicit, _w_multi):
        Path(_p).mkdir(parents=True, exist_ok=True)

    # Claude transcripts: older + newer + invalid name
    _cproj = _fake_home / ".claude/projects" / dash.re.sub(r"[^A-Za-z0-9]", "-", _w_claude)
    _cproj.mkdir(parents=True)
    _c_old = _cproj / "11111111-1111-1111-1111-111111111111.jsonl"
    _c_new = _cproj / "22222222-2222-2222-2222-222222222222.jsonl"
    _c_bad = _cproj / "-bad-flag.jsonl"
    _c_old.write_text("{}\n")
    _c_new.write_text("{}\n")
    _c_bad.write_text("{}\n")
    _now = time.time()
    os.utime(_c_old, (_now - 100, _now - 100))
    os.utime(_c_new, (_now - 10, _now - 10))
    os.utime(_c_bad, (_now, _now))

    # Multi workspace: both claude (older) and codex (newer); active agent is claude so claude wins
    _mproj = _fake_home / ".claude/projects" / dash.re.sub(r"[^A-Za-z0-9]", "-", _w_multi)
    _mproj.mkdir(parents=True)
    _m_cl = _mproj / "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.jsonl"
    _m_cl.write_text("{}\n")
    os.utime(_m_cl, (_now - 50, _now - 50))

    # Codex rollouts
    _cx_day = _sroot / "codex/sessions/2026/11/27"
    _cx_day.mkdir(parents=True)
    _cx1 = _cx_day / "rollout-2026-11-27T10-00-00-33333333-3333-3333-3333-333333333333.jsonl"
    _cx1.write_text(json.dumps({"type": "session_meta", "payload": {"id": "33333333-3333-3333-3333-333333333333", "cwd": _w_codex}}) + "\n")
    _cx2 = _cx_day / "rollout-2026-11-27T11-00-00-44444444-4444-4444-4444-444444444444.jsonl"
    _cx2.write_text(json.dumps({"type": "session_meta", "payload": {"id": "44444444-4444-4444-4444-444444444444", "cwd": _w_multi}}) + "\n")
    os.utime(_cx2, (_now - 5, _now - 5))

    # agy conversation_summaries.db: top-level + newer subagent (subagent must be skipped)
    _agy_home = _sroot / "agy"
    _agy_home.mkdir()
    _adb = sqlite3.connect(_agy_home / "conversation_summaries.db")
    _adb.execute("create table conversation_summaries (conversation_id TEXT, workspace_uris TEXT, last_modified_time TEXT, parent_conversation_id TEXT)")
    def _agy_ts(dt):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_now - dt))
    _adb.execute("insert into conversation_summaries values (?, ?, ?, ?)",
                 ("55555555-5555-5555-5555-555555555555", json.dumps([Path(_w_agy).as_uri()]), _agy_ts(3600), ""))
    _adb.execute("insert into conversation_summaries values (?, ?, ?, ?)",
                 ("66666666-6666-6666-6666-666666666666", json.dumps([Path(_w_agy).as_uri()]), _agy_ts(1800), "55555555-5555-5555-5555-555555555555"))
    _adb.commit()
    _adb.close()

    # opencode opencode.db: active session + archived session (archived skipped)
    _oc_home = _sroot / "opencode"
    _oc_home.mkdir()
    _odb = sqlite3.connect(_oc_home / "opencode.db")
    _odb.execute("create table session (id TEXT, parent_id TEXT, directory TEXT, time_updated INTEGER, time_archived INTEGER)")
    _odb.execute("insert into session values (?, ?, ?, ?, ?)", ("ses_live_1", None, _w_oc, int(_now * 1000) - 5000, None))
    _odb.execute("insert into session values (?, ?, ?, ?, ?)", ("ses_arch_2", None, _w_oc, int(_now * 1000), int(_now * 1000)))
    _odb.commit()
    _odb.close()

    _spucks = [
        {"name": "p-cl", "path": _w_claude, "agent": {"state": "working", "type": "claude"}},
        {"name": "p-cx", "path": _w_codex, "agent": {"state": "working", "type": "codex"}},
        {"name": "p-ag", "path": _w_agy, "agent": {"state": "working", "type": "agy"}},
        {"name": "p-oc", "path": _w_oc, "agent": {"state": "working", "type": "opencode"}},
        {"name": "p-ex", "path": _w_explicit, "agent": {"state": "working", "type": "claude"}},
        {"name": "p-mu", "path": _w_multi, "agent": {"state": "working", "type": "claude"}},
    ]
    _sagents = [
        (_w_claude, {"agentType": "claude"}),
        (_w_codex, {"agentType": "codex"}),
        (_w_agy, {"agentType": "antigravity"}),
        (_w_oc, {"agentType": "opencode"}),
        (_w_explicit, {"agentType": "claude", "sessionId": "77777777-7777-7777-7777-777777777777"}),
        (_w_multi, {"agentType": "claude"}),
    ]
    dash._CODEX_HEAD_CACHE.clear()
    with mock.patch.object(Path, "home", return_value=_fake_home), \
         mock.patch.dict(os.environ, {"CODEX_HOME": str(_sroot / "codex"), "AGY_HOME": str(_agy_home), "OPENCODE_DATA_HOME": str(_oc_home)}), \
         mock.patch.dict(dash.greenlight.CONFIG, {"harnesses": {"claude": {"bin": "/opt/local/claude"}}}):
        dash.add_sessions(_spucks, _sagents)
    _by = {p["name"]: p["agent"] for p in _spucks}
    assert _by["p-cl"]["session_id"] == "22222222-2222-2222-2222-222222222222" and _by["p-cl"]["session_harness"] == "claude"
    assert _by["p-cl"]["session_bin"] == "/opt/local/claude"
    assert _by["p-cx"]["session_id"] == "33333333-3333-3333-3333-333333333333" and _by["p-cx"]["session_harness"] == "codex"
    assert _by["p-ag"]["session_id"] == "55555555-5555-5555-5555-555555555555" and _by["p-ag"]["session_harness"] == "agy"
    assert _by["p-oc"]["session_id"] == "ses_live_1" and _by["p-oc"]["session_harness"] == "opencode"
    assert _by["p-ex"]["session_id"] == "77777777-7777-7777-7777-777777777777" and _by["p-ex"]["session_harness"] == "claude"
    assert _by["p-mu"]["session_id"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" and _by["p-mu"]["session_harness"] == "claude"

    # Regression 1: brand-new 0-byte Codex rollout WITH a UUID filename must not raise KeyError('') or get negative-cached
    _w_race = str(_sroot / "ws-race")
    Path(_w_race).mkdir()
    _cx_race = _cx_day / "rollout-2026-11-27T12-00-00-88888888-8888-8888-8888-888888888888.jsonl"
    _cx_race.write_text("")
    # Also add a newer Codex subagent rollout for _w_race — parent session must win over subagent
    _cx_sub = _cx_day / "rollout-2026-11-27T12-05-00-99999999-9999-9999-9999-999999999999.jsonl"
    _cx_sub.write_text(json.dumps({"type": "session_meta", "payload": {"id": "99999999-9999-9999-9999-999999999999", "cwd": _w_race, "source": {"subagent": {"thread_spawn": {"depth": 1}}}}}) + "\n")
    _rp = [{"name": "p-race", "path": _w_race, "agent": {"state": "working", "type": "codex"}}]
    with mock.patch.object(Path, "home", return_value=_fake_home), \
         mock.patch.dict(os.environ, {"CODEX_HOME": str(_sroot / "codex"), "AGY_HOME": str(_agy_home), "OPENCODE_DATA_HOME": str(_oc_home)}):
        dash.add_sessions(_rp, [(_w_race, {"agentType": "codex"})])
        assert "session_id" not in _rp[0]["agent"], "0-byte rollout and subagent rollout must both be skipped"
        _cx_race.write_text(json.dumps({"type": "session_meta", "payload": {"id": "88888888-8888-8888-8888-888888888888", "cwd": _w_race}}) + "\n")
        os.utime(_cx_race, (_now - 20, _now - 20))
        os.utime(_cx_sub, (_now - 5, _now - 5))
        dash.add_sessions(_rp, [(_w_race, {"agentType": "codex"})])
    assert _rp[0]["agent"]["session_id"] == "88888888-8888-8888-8888-888888888888"

    # Regression 2: symlinked workspace paths resolve to realpath transcripts
    _w_real = _sroot / "real-ws"
    _w_real.mkdir()
    _w_link = _sroot / "link-ws"
    _w_link.symlink_to(_w_real)
    _lproj = _fake_home / ".claude/projects" / dash.re.sub(r"[^A-Za-z0-9]", "-", str(_w_real.resolve()))
    _lproj.mkdir(parents=True)
    (_lproj / "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.jsonl").write_text("{}\n")
    _lp = [{"name": "p-link", "path": str(_w_link), "agent": {"state": "working", "type": "claude"}}]
    with mock.patch.object(Path, "home", return_value=_fake_home), \
         mock.patch.dict(os.environ, {"CODEX_HOME": str(_sroot / "codex"), "AGY_HOME": str(_agy_home), "OPENCODE_DATA_HOME": str(_oc_home)}):
        dash.add_sessions(_lp, [(str(_w_link), {"agentType": "claude"})])
    assert _lp[0]["agent"]["session_id"] == "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

    # Regression 3: recreated linked worktree (.git file mtime newer than old transcript) ignores stale transcript,
    # whereas a standalone repo (.git directory) does NOT invalidate transcripts on git commands
    _w_reused = _sroot / "ws-reused"
    _w_reused.mkdir()
    _git_marker = _w_reused / ".git"
    _git_marker.write_text("gitdir: /tmp/x\n")
    _rproj = _fake_home / ".claude/projects" / dash.re.sub(r"[^A-Za-z0-9]", "-", str(_w_reused.resolve()))
    _rproj.mkdir(parents=True)
    _stale_tr = _rproj / "cccccccc-cccc-cccc-cccc-cccccccccccc.jsonl"
    _stale_tr.write_text("{}\n")
    os.utime(_stale_tr, (_now - 500, _now - 500))
    os.utime(_git_marker, (_now - 10, _now - 10))
    _w_main = _sroot / "ws-main"
    (_w_main / ".git").mkdir(parents=True)
    _m_tr_dir = _fake_home / ".claude/projects" / dash.re.sub(r"[^A-Za-z0-9]", "-", str(_w_main.resolve()))
    _m_tr_dir.mkdir(parents=True)
    _m_tr = _m_tr_dir / "dddddddd-dddd-dddd-dddd-dddddddddddd.jsonl"
    _m_tr.write_text("{}\n")
    os.utime(_m_tr, (_now - 500, _now - 500))
    os.utime(_w_main / ".git", (_now - 10, _now - 10))
    # Regression 4: active gemini/codex agent must never cross-match a stale Claude session; remote nativeHost=False skips local disk/bin;
    # non-array JSON in agy workspace_uris must not crash
    _adb2 = sqlite3.connect(_agy_home / "conversation_summaries.db")
    _adb2.execute("insert into conversation_summaries values (?, ?, ?, ?)", ("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee", "null", _agy_ts(900), ""))
    _adb2.commit()
    _adb2.close()
    _up = [
        {"name": "p-reused", "path": str(_w_reused), "agent": {"state": "working", "type": "claude"}},
        {"name": "p-main", "path": str(_w_main), "agent": {"state": "working", "type": "claude"}},
        {"name": "p-cross", "path": _w_claude, "agent": {"state": "working", "type": "gemini"}},
        {"name": "p-remote", "path": _w_claude, "nativeHost": False, "agent": {"state": "working", "type": "claude"}},
    ]
    with mock.patch.object(Path, "home", return_value=_fake_home), \
         mock.patch.dict(os.environ, {"CODEX_HOME": str(_sroot / "codex"), "AGY_HOME": str(_agy_home), "OPENCODE_DATA_HOME": str(_oc_home)}), \
         mock.patch.dict(dash.greenlight.CONFIG, {"harnesses": {"claude": {"bin": "/opt/local/claude"}}}):
        dash.add_sessions(_up, [
            (str(_w_reused), {"agentType": "claude"}),
            (str(_w_main), {"agentType": "claude"}),
            (_w_claude, {"agentType": "gemini"}),
            (_w_claude, {"agentType": "claude"}),
        ])
    _uby = {p["name"]: p["agent"] for p in _up}
    assert "session_id" not in _uby["p-reused"]
    assert _uby["p-main"]["session_id"] == "dddddddd-dddd-dddd-dddd-dddddddddddd"
    assert "session_id" not in _uby["p-cross"], "active gemini must not cross-match a Claude transcript"
    assert "session_id" not in _uby["p-remote"] and "session_bin" not in _uby["p-remote"], "remote workspace must not get local disk session/bin"
print("dash add_sessions ok")

# dash.tree_session (the Basement card's Connect): the harness the Basement last ran there wins over a newer reviewer's
# session of another harness; with no record, the newest of any; none found, no key (the card shows no Connect)
with tempfile.TemporaryDirectory() as _td:
    _tr = Path(_td)
    _tw = str(_tr / "ws")
    Path(_tw).mkdir()
    _tproj = _tr / "home/.claude/projects" / dash.re.sub(r"[^A-Za-z0-9]", "-", _tw)
    _tproj.mkdir(parents=True)
    _tcl = _tproj / "abababab-abab-abab-abab-abababababab.jsonl"
    _tcl.write_text("{}\n")
    os.utime(_tcl, (time.time() - 100, time.time() - 100))
    _tday = _tr / "codex/sessions/2026/12/02"
    _tday.mkdir(parents=True)
    (_tday / "rollout-2026-12-02T10-00-00-cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd", "cwd": _tw}}) + "\n")
    _tla = _tr / "last_agent.json"
    dash._CODEX_HEAD_CACHE.clear()
    with mock.patch.object(Path, "home", return_value=_tr / "home"), mock.patch.object(dash.last_agent, "FILE", _tla), \
         mock.patch.dict(os.environ, {"CODEX_HOME": str(_tr / "codex"), "AGY_HOME": str(_tr / "agy"), "OPENCODE_DATA_HOME": str(_tr / "oc")}), \
         mock.patch.dict(dash.greenlight.CONFIG, {"harnesses": {"claude": {"bin": "/opt/local/claude"}}}):
        assert dash.tree_session(_tw)["session"] == {"id": "cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd", "harness": "codex", "bin": ""}, "no record: newest"
        _tla.write_text(json.dumps({_tw: {"harness": "claude", "session": "mc-ws", "used": 1}}))
        assert dash.tree_session(_tw)["session"] == {"id": "abababab-abab-abab-abab-abababababab", "harness": "claude", "bin": "/opt/local/claude"}, "recorded harness wins"
        (Path(_tw) / ".git").write_text("gitdir: x\n")  # the worktree born after the record: a deleted workspace's, ignored
        os.utime(Path(_tw) / ".git", (time.time() - 50, time.time() - 50))  # and before the codex session
        assert dash.tree_session(_tw)["session"]["harness"] == "codex", "a stale record falls back to the newest"
        assert dash.tree_session(str(_tr / "nothing")) == {}
        with mock.patch.object(dash, "add_sessions", side_effect=RuntimeError("boom")):
            assert dash.tree_session(_tw) == {}, "a failing lookup hides Connect, never the card's facts"
    with mock.patch.object(dash, "tree_session", return_value={"session": {"id": "s1", "harness": "claude", "bin": ""}}):
        assert "session" not in dash.tree_info(_tw), "tree_info itself (rm's check) doesn't look"
    # the CLI's `tree info` (what the card asks) carries it
    _ti = _io.StringIO()
    with mock.patch.object(sys, "argv", ["dash.py", "tree", "info", "/w/x"]), mock.patch.object(sys, "stdout", _ti), \
         mock.patch.object(dash, "tree_info", return_value={"dirty": 0}), \
         mock.patch.object(dash, "tree_session", return_value={"session": {"id": "s1", "harness": "claude", "bin": ""}}):
        dash.main()
    assert json.loads(_ti.getvalue()) == {"op": "info", "path": "/w/x", "dirty": 0, "session": {"id": "s1", "harness": "claude", "bin": ""}}
print("dash tree_session ok")

# --- SEC-9, BUG-CORE-4, BUG-CORE-10, settings edge cases, TEST-ADD-7 (forge, facts, git_facts, ask_user) ---
import contextlib
import io
import subprocess

# SEC-9: _agy_transcript_files skips invalid/path-traversal conversation_ids
with tempfile.TemporaryDirectory() as _sec9_tmp:
    _sec9_root = Path(_sec9_tmp)
    _db = sqlite3.connect(_sec9_root / "conversation_summaries.db")
    _db.execute("create table conversation_summaries (conversation_id text, workspace_uris text, updated_at text, summary text)")
    _escape_dir = _sec9_root / "outside" / ".system_generated" / "logs"
    _escape_dir.mkdir(parents=True)
    (_escape_dir / "transcript.jsonl").write_text("{}\n")
    _good_dir = _sec9_root / "brain" / "valid-cid-1" / ".system_generated" / "logs"
    _good_dir.mkdir(parents=True)
    (_good_dir / "transcript.jsonl").write_text("{}\n")
    _db.execute("insert into conversation_summaries values (?, ?, ?, ?)", ("../outside", json.dumps(["/w/sec9"]), "2026-11-27T14:00:00Z", ""))
    _db.execute("insert into conversation_summaries values (?, ?, ?, ?)", ("valid-cid-1", json.dumps(["/w/sec9"]), "2026-11-27T14:00:00Z", ""))
    _db.commit()
    _db.close()
    with mock.patch.dict(os.environ, {"AGY_HOME": str(_sec9_root)}):
        _found = dash._agy_transcript_files("/w/sec9", 0)
    assert len(_found) == 1 and _found[0][1].parts[-4] == "valid-cid-1", _found

# BUG-CORE-4: moves() disables on_auto on _intents is_held/is_parked, owner=="parked", "goal says hold"; tree_merge re-reads live goal
dash.settings("autorun-set", "greenlight", json.dumps({"ci": 1, "merge": 0}))
assert not any("auto" in m for m in dash.moves({**mine, "_intents": {"is_held": True}}))
assert not any("auto" in m for m in dash.moves({**mine, "_intents": {"is_parked": True}}))
assert not any("auto" in m for m in dash.moves({**mine, "next": {**mine["next"], "owner": "parked"}}))
assert not any("auto" in m for m in dash.moves({**mine, "next": {**mine["next"], "action": "goal says hold; not merging"}}))
with tempfile.TemporaryDirectory() as _gm_tmp:
    _old_goals = dash.ade_common.GOALS
    dash.ade_common.GOALS = Path(_gm_tmp) / "goals.json"
    try:
        _lj.write_text(json.dumps({"ts": 1, "rows": [_pending_auto]}))
        dash.ade_common.set_goal("/w/b", "Merge !58 (hold)")
        with mock.patch.object(dash, "moves", return_value=[{"kind": "merge", "how": "Squash", "target": "main", "auto": True}]), \
             mock.patch.object(dash.audit, "same_target", return_value=True):
            _res_hold = dash.tree_merge("/w/b", automatic=True)
        assert "held or parked" in _res_hold.get("error", ""), _res_hold
        dash.ade_common.set_goal("/w/b", "Completely new goal")
        with mock.patch.object(dash, "moves", return_value=[{"kind": "merge", "how": "Squash", "target": "main", "auto": True}]), \
             mock.patch.object(dash.audit, "same_target", return_value=True):
            _res_chg = dash.tree_merge("/w/b", automatic=True)
        assert "changed since scan" in _res_chg.get("error", ""), _res_chg
    finally:
        dash.ade_common.GOALS = _old_goals
dash.settings("autorun-set", "greenlight", "{}")

# BUG-CORE-10 + folded dash_settings unique assertions: missing STATE/MEMORY dirs, invalid ops, autorun bool rejection, run/transcript CLI error JSON
with tempfile.TemporaryDirectory() as _s10_tmp:
    _s10_state = Path(_s10_tmp) / "fresh-state"
    _s10_mem = Path(_s10_tmp) / "missing-mem"
    with mock.patch.object(dash.greenlight, "STATE", _s10_state), mock.patch.object(dash, "MEMORY", _s10_mem):
        assert dash.settings("instructions-set", "-", "Run tests")["text"].strip() == "Run tests"
        assert dash.settings("instructions-get", "-", "")["text"].strip() == "Run tests"
        assert dash.settings("instructions-set", "-", "")["text"] == ""
        import chief_perms as _cp
        _cp.add_always(["Bash(gh pr view:*)", "Bash(orca host list:*)"])  # Chief's Always allow rules: listed and removed from Settings
        assert dash.settings("chat-allow-list", "-", "") == {"rules": ["Bash(gh pr view:*)", "Bash(orca host list:*)"]}
        assert dash.settings("chat-allow-rm", "Bash(gh pr view:*)", "") == {"rules": ["Bash(orca host list:*)"]}
        assert dash.settings("memory-delete", "nonexistent", "") == {"notes": []}
        assert dash.settings("memory-list", "-", "") == {"notes": []}
        assert "error" in dash.settings("memory-set", "../bad", "nope")
        assert "error" in dash.settings("prompt-bogus", "widgets/ci", "")
        assert "error" in dash.settings("lifecycle-bogus", "acme/widgets", "")
        assert "error" in dash.settings("memory-bogus", "note1", "")
        assert "error" in dash.settings("unknown-op", "-", "")
        assert "error" in dash.settings("autorun-get", ".hidden", "")
        _ar = dash.settings("autorun-set", "widgets", json.dumps({"ci": 0, "merge": True, "unknown": 0}))
        assert _ar["on"] == {"ci": 0}
        assert dash.settings("autorun-get", "widgets", "")["on"] == {"ci": 0}

for _cli_op, _fn_name, _stdin in (("run", "run", "do work"), ("transcript", "transcript", "")):
    _buf = io.StringIO()
    with mock.patch.object(dash, _fn_name, side_effect=RuntimeError("cli boom")), \
         mock.patch.object(sys, "argv", ["dash.py", _cli_op, "ws1"]), \
         mock.patch.object(sys, "stdin", io.StringIO(_stdin)), \
         contextlib.redirect_stdout(_buf):
        dash.main()
    _err_json = json.loads(_buf.getvalue())
    assert _err_json["name"] == "ws1" and "cli boom" in _err_json["error"], _err_json

# TEST-ADD-7: forge(), git_facts(), facts(), ask_user()
_lj.write_text(json.dumps({"ts": 1, "rows": [{"name": "ws-gh", "project": "octo/app", "forge": "github", "mr": {"iid": 7, "forge": "github"}}]}))
_gh_node = {"number": 7, "title": "Fix login", "url": "https://github.com/octo/app/pull/7", "updatedAt": "2026-11-27T00:00:00Z",
            "isDraft": False, "author": {"login": "octo"}, "repository": {"nameWithOwner": "octo/app"}}
_gh_issue = {"number": 8, "title": "Fix issue", "url": "https://github.com/octo/app/issues/8", "updatedAt": "2026-11-27T00:00:00Z",
             "repository": {"nameWithOwner": "octo/app"}, "labels": {"nodes": []}, "closedByPullRequestsReferences": {"totalCount": 0}}
with mock.patch.object(dash.greenlight, "gh", side_effect=[{"data": {"q0": {"nodes": [_gh_node]}, "q1": {"nodes": [_gh_issue]}}},
                                                          {"data": {"q0": {"nodes": []}, "q1": {"nodes": [_gh_node]},
                                                                    "q2": {"nodes": [_gh_issue]}}}]) as _gh_reads, \
     mock.patch.object(dash.greenlight, "gl", side_effect=RuntimeError("no glab")):
    _f_repo = dash.forge("octo/app")
    assert "Open in octo/app (2)" in _f_repo and "workspace: ws-gh" in _f_repo and "Fix issue" in _f_repo, _f_repo
    assert _gh_reads.call_count == 1 and "q1=repo:octo/app is:issue is:open archived:false" in _gh_reads.call_args.args
    _f_all = dash.forge()
    assert "Your MRs/PRs" in _f_all and "Issues assigned to you" in _f_all and "(couldn't ask gitlab:" in _f_all, _f_all
    assert _gh_reads.call_count == 2 and "q2=is:issue assignee:@me is:open archived:false" in _gh_reads.call_args.args

with tempfile.TemporaryDirectory() as _gf_tmp:
    subprocess.run(["git", "-C", _gf_tmp, "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", _gf_tmp, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", _gf_tmp, "config", "user.name", "t"], check=True)
    (Path(_gf_tmp) / "hello.py").write_text("x = 1\ny = 2\n")
    subprocess.run(["git", "-C", _gf_tmp, "add", "."], check=True)
    subprocess.run(["git", "-C", _gf_tmp, "commit", "-qm", "init hello"], check=True)
    _gf = dash.git_facts(_gf_tmp)
    assert len(_gf["commits"]) == 1 and _gf["commits"][0]["subject"] == "init hello"
    assert _gf["files"][0]["path"] == "hello.py" and _gf["files"][0]["add"] == 2
with mock.patch.object(dash.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 10)):
    assert dash.git_facts("/tmp") == {}

with mock.patch.object(dash, "snapshot", return_value={"pucks": [{"name": "ws1", "path": "/tmp", "project": "o/r", "mr": {"iid": 3, "state": "opened", "forge": "github", "sha": "s1"}}]}), \
     mock.patch.object(dash, "history", return_value=[]), \
     mock.patch.object(dash, "git_facts", return_value={"commits": [], "files": []}), \
     mock.patch.object(dash, "mr_facts", return_value={"pipeline": "success"}), \
     mock.patch.object(dash.greenlight, "verify_status", return_value=None), \
     mock.patch.object(dash.ws_state, "current_key", return_value="ws1"), \
     mock.patch.object(dash.ws_state, "load", return_value={"failed_approaches": ["tried x"]}):
    _fc = dash.facts("ws1")
    assert _fc["mr_live"] == {"pipeline": "success"} and _fc["failed_approaches"] == ["tried x"]

with mock.patch.object(dash, "waiting_term", return_value="no waiting agent"):
    assert dash.ask_user("ws1") == {"name": "ws1", "error": "no waiting agent"}
with mock.patch.object(dash, "waiting_term", return_value=({"path": "/tmp"}, {"state": "done", "lastAssistantMessage": "All set!"}, None, {})):
    assert dash.ask_user("ws1") == {"name": "ws1", "question": "All set!", "kind": "prompt", "options": []}
with mock.patch.object(dash, "waiting_term", return_value=({"path": "/tmp"}, {"state": "waiting", "lastAssistantMessage": "Deploy now?"}, None, {"tail": []})), \
     mock.patch.object(dash, "ask", return_value='["Yes, deploy", "Hold off"]') as _m:
    assert dash.ask_user("ws1") == {"name": "ws1", "question": "Deploy now?", "kind": "prompt", "options": [], "suggest": True} and not _m.called  # never waits on the model
    _au = dash.ask_user("ws1", suggest=True)
    assert _au["kind"] == "prompt" and [o["label"] for o in _au["options"]] == ["Yes, deploy", "Hold off"]
# a permission prompt names the command it asks to run, never the narration before it: Codex's (a menu) and Claude's boxed one
# (no menu() match), first ask, suggest=True and a reply cache keyed on that narration; a stale cached asking never names it
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("ade_fixtures", Path(__file__).with_name("test_ade_common.py"))
_fx = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_fx)
_say = "I will run the checks now."
dash._write_json(dash.DASH / "ask" / f"{dash.safe('ws1')}.json",
                 {"key": dash.hashlib.sha1(_say.encode()).hexdigest()[:12], "out": {"name": "ws1", "question": _say, "kind": "prompt", "options": []}})
for _agent, _tail, _cmd in (("codex", _fx.CODEX_RUN, "make lint"), ("claude", _fx.CLAUDE_BASH, "make test-py")):
    for _cached in (dash.ade_common.prompt_ask(_tail), {"agent": _agent, "kind": "command", "text": "Run it?", "cmd": "rm -rf old"}):
        _ag = {"state": "waiting", "agentType": _agent, "lastAssistantMessage": _say, "asking": _cached}
        with mock.patch.object(dash, "waiting_term", return_value=({"path": "/tmp"}, _ag, "%1", {"tail": _tail, "draft": ""})), \
             mock.patch.object(dash, "pending_questions", return_value=[]), mock.patch.object(dash, "ask", return_value='["Go ahead"]') as _m:
            for _sg in (False, True):
                _au = dash.ask_user("ws1", suggest=_sg)
                assert _cmd in _au["question"] and _say not in _au["question"] and "rm -rf" not in _au["question"], (_agent, _sg, _au)
                assert not _m.called and "Go ahead" not in json.dumps(_au), _au  # no replies made up from the narration

# Folded from #258: task repos + repo-remove in settings
with tempfile.TemporaryDirectory() as _rr_tmp:
    import ade_basement as _ab
    import diag as _dg
    _rr = Path(_rr_tmp)
    _r1 = _rr / "code" / "widgets"
    _r1.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=_r1, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/widgets.git"], cwd=_r1, check=True)
    _r2 = _rr / "code" / "local-only"
    _r2.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=_r2, check=True)
    with mock.patch.object(dash.greenlight, "STATE", _rr), \
         mock.patch.object(_ab, "HOME", _rr), \
         mock.patch.object(_ab, "REPOS", _rr / "repos.json"), \
         mock.patch.dict(os.environ, {"GREENLIGHT_ADE": "native"}), \
         mock.patch.object(dash.greenlight, "orca", return_value={"repos": []}):
        _ab.register(str(_r1))
        _ab.register(str(_r2))
        with mock.patch.object(dash, "repos", return_value=[{"id": str(_r1.resolve()), "name": "widgets", "host": "github", "path": "acme/widgets"}]):
            _listed = dash.task("repos", "-", "")
        assert _listed["ade"] == "native"
        assert _listed["repos"] == [{"name": "widgets", "host": "github", "path": "acme/widgets", "checkout": str(_r1.resolve())}]
        assert set(_listed["registered"]) == {str(_r1.resolve()), str(_r2.resolve())}

        for _bad in (
            ("../evil", ""), (".hidden", ""), ("widgets", "{bad"), ("widgets", "[]"),
            ("widgets", json.dumps({"path": "../bad"})),
            ("widgets", json.dumps({"checkout": "relative/path"})),
            ("widgets", json.dumps({"checkout": "/a/../b"})),
        ):
            assert "error" in dash.settings("repo-remove", *_bad)

        _stages = [{"key": "ci_green", "req": "CI passes", "done": ""}]
        dash.settings("lifecycle-set", "widgets", json.dumps({"stages": _stages}))
        dash.settings("lifecycle-set", "acme/widgets", json.dumps({"stages": _stages}))
        dash.settings("lifecycle-set", "keep", json.dumps({"stages": _stages}))
        dash.settings("prompt-set", "widgets/ci", "Custom CI")
        dash.settings("prompt-set", "keep/ci", "Keep CI")
        dash.settings("prompt-agent-set", "widgets/review", json.dumps({"model": "claude-opus-5-5"}))
        dash.settings("autorun-set", "widgets", json.dumps({"ci": 0}))
        dash.settings("autorun-set", "keep", json.dumps({"ci": 0}))

        _events = []
        with mock.patch.object(_dg, "event", side_effect=lambda kind, **f: _events.append((kind, _dg.clean(f)))):
            _res = dash.settings("repo-remove", "widgets", "")
        assert _res["ok"] is True and _res["repo"] == "widgets"
        assert _res["unregistered"] == [str(_r1.resolve())]
        assert _res["removed_config"] == ["autorun", "lifecycle", "prompts"]
        assert _res["still_in_ade"] is False and "note" not in _res
        assert _ab.saved() == [str(_r2.resolve())] and _r1.is_dir()
        assert not (_rr / "lifecycles" / "widgets.md").exists()
        assert not (_rr / "prompts" / "widgets" / "agents.json").exists()  # its prompts' agent picks go with it
        assert not (_rr / "lifecycles" / "acme__widgets.md").exists()
        assert not (_rr / "prompts" / "widgets").exists()
        assert "widgets" not in dash.autorun()
        assert (_rr / "lifecycles" / "keep.md").exists() and (_rr / "prompts" / "keep" / "ci.md").exists() and "keep" in dash.autorun()
        assert _events and _events[-1][0] == "repo" and "dropped" not in _events[-1][1]

        _dup = _rr / "more" / "local-only"
        _dup.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=_dup, check=True)
        _ab.register(str(_dup))
        _amb = dash.settings("repo-remove", "local-only", "")
        assert "error" in _amb and len(_ab.saved()) == 2
        _ok_dup = dash.settings("repo-remove", "local-only", json.dumps({"checkout": str(_dup.resolve())}))
        assert _ok_dup["ok"] is True and _ok_dup["unregistered"] == [str(_dup.resolve())] and _ab.saved() == [str(_r2.resolve())]

        with mock.patch.object(dash.greenlight, "orca", return_value={
            "repos": [{"id": str(_r2.resolve()), "path": str(_r2.resolve()), "displayName": "local-only"}]
        }):
            _still_nat = dash.settings("repo-remove", "local-only", "")
        assert _still_nat["ok"] is True and _still_nat["still_in_ade"] is True and "Basement terminal" in _still_nat["note"]

        with mock.patch.dict(os.environ, {"GREENLIGHT_ADE": "orca"}), \
             mock.patch.object(dash.greenlight, "orca", return_value={
                 "repos": [{"id": "o1", "path": "/orca/keep", "displayName": "keep",
                            "gitRemoteIdentity": {"canonicalKey": "github.com/acme/keep"}}]
             }):
            _still_orca = dash.settings("repo-remove", "keep", json.dumps({"path": "acme/keep"}))
        assert _still_orca["ok"] is True and _still_orca["ade"] == "orca" and _still_orca["still_in_ade"] is True
        assert _still_orca["removed_config"] == ["autorun", "lifecycle", "prompts"] and "Orca" in _still_orca["note"]

# _live_goal_guard handles null "comment" in last.json rows without AttributeError
with mock.patch.object(dash.ade_common, "goals", return_value={}):
    assert dash._live_goal_guard("/w/null-comment", {"comment": None}) is None

# snapshot() exposes run_since alongside since; trees() prefers runStartedAt over stateStartedAt
_rs_wt = {"id": "rs-1", "worktreeId": "rs-1", "displayName": "rs-ws", "path": "/w/rs-ws", "repo": "acme/w",
          "branch": "refs/heads/feat-rs", "isMainWorktree": False, "comment": "Fix clock",
          "agents": [{"state": "waiting", "agentType": "agy", "stateStartedAt": 1_700_000_090_000, "runStartedAt": 1_700_000_000_000}]}
_lj.write_text(json.dumps({"ts": 1, "rows": [{"id": "rs-1", "name": "rs-ws", "path": "/w/rs-ws", "project": "acme/w",
                                              "goal": "Fix clock", "mr": None, "next": {"step": "freeform", "owner": "agent", "action": ""},
                                              "agent": {"state": "working", "type": "agy", "last": ""}}]}))
with mock.patch.object(dash, "live_agents", return_value={"rs-1": (_rs_wt, _rs_wt["agents"][0])}), \
     mock.patch.object(dash.blocking, "cached", return_value={}), \
     mock.patch.object(dash.placement, "machines", return_value={}):
    _rs_snap = dash.snapshot()
_rs_ag = _rs_snap["pucks"][0]["agent"]
assert _rs_ag["since"] == 1_700_000_090_000 and _rs_ag["run_since"] == 1_700_000_000_000, _rs_ag
with mock.patch.object(dash.ade.get("native"), "call", return_value={"worktrees": [_rs_wt]}), \
     mock.patch.object(dash.blocking, "cached", return_value={}):
    _rs_trees = dash.trees()
assert _rs_trees[0]["since"] == 1_700_000_000_000, _rs_trees[0]
# exited agent (agents: []) clears stale since and run_since alongside state="none"
_lj.write_text(json.dumps({"ts": 1, "rows": [{"id": "rs-1", "name": "rs-ws", "path": "/w/rs-ws", "project": "acme/w",
                                              "goal": "Fix clock", "mr": None, "next": {"step": "freeform", "owner": "agent", "action": ""},
                                              "agent": {"state": "working", "type": "agy", "last": "",
                                                        "since": 1_700_000_090_000, "run_since": 1_700_000_000_000}}]}))
with mock.patch.object(dash, "live_agents", return_value={"rs-1": ({**_rs_wt, "agents": []}, {})}), \
     mock.patch.object(dash.blocking, "cached", return_value={}), \
     mock.patch.object(dash.placement, "machines", return_value={}):
    _exited_ag = dash.snapshot()["pucks"][0]["agent"]
assert _exited_ag["state"] == "none" and _exited_ag["since"] is None and _exited_ag["run_since"] is None, _exited_ag

# max_concurrent_agents in snapshot & delta stream, plus activity history past 100 moves (issue 616)
import dashboard_stream as _ds
_cfg_path = dash.greenlight.STATE / "config.json"
_prev_cfg = _cfg_path.read_text() if _cfg_path.exists() else None
try:
    _cfg_path.write_text(json.dumps({"orchestrator": {"max_concurrent_agents": 4}}))
    with mock.patch.object(dash, "live_agents", return_value={"rs-1": ({**_rs_wt, "agents": []}, {})}), \
         mock.patch.object(dash.blocking, "cached", return_value={}), \
         mock.patch.object(dash.placement, "machines", return_value={}):
        _cap_snap = dash.snapshot()
    assert _cap_snap.get("max_concurrent_agents") == 4, _cap_snap
    assert "merged" not in _cap_snap
    (dash.greenlight.STATE / "merged.json").write_text(json.dumps({"rows": [{"name": "gone", "mr": {"iid": 1, "state": "merged"}}]}))
    with mock.patch.object(dash, "live_agents", return_value={"rs-1": ({**_rs_wt, "agents": []}, {})}), \
         mock.patch.object(dash.blocking, "cached", return_value={}), \
         mock.patch.object(dash.placement, "machines", return_value={}):
        assert [r["name"] for r in dash.snapshot()["merged"]] == ["gone"]  # a cleaned-up workspace's change, for Runway
    (dash.greenlight.STATE / "merged.json").unlink()
    _st = _ds.stream_state()
    _f1 = _ds.encode_delta_frame(_cap_snap, _st)
    assert _f1["kind"] == "full" and _f1.get("max_concurrent_agents") == 4
    _cfg_path.write_text(json.dumps({"orchestrator": {"max_concurrent_agents": 0}}))
    assert dash._max_concurrent_agents() == 0
    _cfg_path.write_text(json.dumps({"orchestrator": {"max_concurrent_agents": True}}))
    assert dash._max_concurrent_agents() is None
    _cfg_path.write_text(json.dumps({"orchestrator": {"max_concurrent_agents": -1}}))
    assert dash._max_concurrent_agents() is None
    _cfg_path.write_text(json.dumps({}))
    with mock.patch.object(dash, "live_agents", return_value={"rs-1": ({**_rs_wt, "agents": []}, {})}), \
         mock.patch.object(dash.blocking, "cached", return_value={}), \
         mock.patch.object(dash.placement, "machines", return_value={}):
        _nocap_snap = dash.snapshot()
    assert "max_concurrent_agents" not in _nocap_snap
    _f2 = _ds.encode_delta_frame(_nocap_snap, _st)
    assert _f2["kind"] == "delta" and "max_concurrent_agents" in _f2 and _f2["max_concurrent_agents"] is None, _f2
finally:
    if _prev_cfg is None:
        _cfg_path.unlink(missing_ok=True)
    else:
        _cfg_path.write_text(_prev_cfg)

_big_card = dash.ws_state.blank("fleet-hist")
for _i in range(150):
    dash.ws_state.append_activity(_big_card, f"Move {_i}", kind="decided")
assert len(_big_card["activity"]) == 150, len(_big_card["activity"])
dash.ws_state.save(_big_card)
_reloaded = dash.ws_state.load("fleet-hist")
assert len(dash.ws_state.activity_of(_reloaded, limit=dash.ws_state.CAPS["activity"])) == 150
print("dash hardening & backfill ok")

# End-to-end snapshot() reconciliation: scan screen.state="working" on unchanged pane keeps p.agent.state and p.state aligned
_rec_wt = {"id": "rec-1", "displayName": "rec-1", "path": "/w/rec-1", "repo": "acme/widgets",
           "branch": "refs/heads/rec-1", "comment": "Keep working visible", "lastOutputAt": 9000,
           "agents": [{"state": "done", "agentType": "agy", "paneKey": "basement:%42"}]}
_rec_row = {"id": "rec-1", "name": "rec-1", "path": "/w/rec-1", "project": "acme/widgets", "goal": "Keep working visible",
            "mr": None, "next": {"step": "mr_open", "owner": "working", "action": "working"},
            "agent": {"state": "working", "type": "agy", "last": "", "pane_key": "basement:%42", "read_at": 9000,
                      "screen": {"state": "working", "prob": 0.9, "provider": "anthropic"}}}
(dash.greenlight.STATE / "last.json").write_text(json.dumps({"ts": 100, "rows": [_rec_row]}))
dash.clear_caches()
with mock.patch.object(dash, "live_agents", return_value={"rec-1": (_rec_wt, _rec_wt["agents"][0])}), \
     mock.patch.object(dash.blocking, "cached", return_value={}), \
     mock.patch.object(dash.placement, "machines", return_value={}):
    _rec_snap = dash.snapshot()
_rec_p = _rec_snap["pucks"][0]
assert (_rec_p["state"], _rec_p["agent"]["state"]) == ("working", "working"), _rec_p
with mock.patch.object(dash, "live_agents", return_value={"rec-1": ({**_rec_wt, "lastOutputAt": 9500}, _rec_wt["agents"][0])}), \
     mock.patch.object(dash.blocking, "cached", return_value={}), \
     mock.patch.object(dash.placement, "machines", return_value={}):
    _rec_snap2 = dash.snapshot()
_rec_p2 = _rec_snap2["pucks"][0]
assert (_rec_p2["state"], _rec_p2["agent"]["state"]) == ("queued", "done"), _rec_p2

# The app tells an out-of-date host by this (Config.swift ssh → noAnswer): a command dash.py doesn't know exits 1 with its
# usage, whose last 4 KB of stderr (all the app keeps) lists commands as "\n    dash.py ". Reword the docstring, fix both.
import subprocess as _sp
_us = _sp.run([sys.executable, dash.__file__, "no-such-command"], capture_output=True, text=True, env=os.environ, timeout=60)
assert _us.returncode == 1 and not _us.stdout and "\n    dash.py " in _us.stderr.encode()[-4096:].decode(errors="ignore"), _us
print("dash usage exit ok")

# NAME_RE and SESSION_RE use \Z (not $) so trailing newlines are rejected (matching TASK_ID_RE and InputValidation.swift)
assert dash.NAME_RE.match("fix-auth") and not dash.NAME_RE.match("fix-auth\n")
assert dash.SESSION_RE.match("mc-1234abcd") and not dash.SESSION_RE.match("mc-1234abcd\n")
assert dash.TASK_ID_RE.match("t-1234abcd") and not dash.TASK_ID_RE.match("t-1234abcd\n")
print("dash regex newline rejection ok")

# _remember_board_agents preserves long asking text (never cut at 200 chars)
from dash_rpc import snapshot as _snap_mod
_long_board_ask = "BOARD_OPENING: " + "Detailed audit findings before the question. " * 16 + "Should we ship?"
assert len(_long_board_ask) > 700
_now_obs = time.time()
_snap_mod._remember_board_agents(
    {"w-long": ({"displayName": "ws-long", "path": "/w/ws-long", "agents": [{}]},
                {"state": "waiting", "asking": {"kind": "reply", "text": _long_board_ask}})},
    _now_obs,
)
_live_back, _ = _snap_mod._recent_board_agents(_now_obs - 1)
assert _live_back and _live_back["w-long"][1]["asking"]["text"] == _long_board_ask
print("dash board-agents full prompt ok")
