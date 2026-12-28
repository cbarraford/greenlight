"""Which chat messages close an open chat question: a clear pick, or Chief's own mark. Nothing else, and never a button's prompt."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import chat
import dash
import decisions
import greenlight

BUTTON = "(Greenlight's button, not typed by the user: they clicked it on the dashboard, and it asks you this.)\n"
VOICE = "(Voice mode: the user is talking to you out loud. Keep it short.)\n"
FOCUS = '(Greenlight, not typed by the user: they were last in lamp. "This", "here" or "it" likely means that.)\n'
DRAGGED = decisions.DRAGGED_HEAD + "- lamp\n\n"
PAINT = "Paint the shed?\nOptions: Blue, two coats | Leave it"
FENCE = "Mend the fence?\nOptions: Today | Next week"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(decisions, "STATE", tmp_path, raising=False)
    monkeypatch.setattr(greenlight, "STATE", tmp_path, raising=False)
    monkeypatch.setattr(chat, "DIR", str(tmp_path / "chat"))
    monkeypatch.setattr(chat, "PIDFILE", str(tmp_path / "chat" / "pid"))
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow()))
    monkeypatch.setattr(chat.harness, "binary", lambda n: n)
    monkeypatch.setenv("GREENLIGHT_REQUEST", "")
    monkeypatch.delenv("GREENLIGHT_ONLY", raising=False)
    (tmp_path / "chat").mkdir()
    return tmp_path


@pytest.fixture()
def chief(home, monkeypatch):
    """Chief with scripted replies: say(message, reply) runs one turn and returns (what Chief was sent, the done event)."""
    sent, events, script = [], [], []

    def run(cmd, engine, text, norm, **kw):
        sent.append(text)
        reply = script.pop()
        norm.reply = reply(text) if callable(reply) else reply
        norm.pending_done = dict(e="done", ok=True, text=norm.reply, context=100)
        return "private", None

    monkeypatch.setattr(chat, "run", run)
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    def say(message, reply="All quiet."):
        script.append(reply)
        chat.turn(message, "codex", None)
        return sent[-1], events[-1]
    return say


def ask(text):
    return decisions.asked(text, via="chat", chat=chat.chat_identity(), infer_ws=False)


def still_open():
    return [r["question"].split("?")[0] for r in decisions.open_chat(chat.chat_identity())]


def record(start):
    return next(r for r in decisions.load() if r["question"].startswith(start))


@pytest.mark.parametrize("said", ["blue, two coats", "  Blue,  two coats. ", VOICE + "Blue, two coats!", FOCUS + VOICE + "blue, two coats",
                                  DRAGGED + "Blue, two coats", "Blue, two coats\n\nAPPROVED RUN: output"])
def test_an_option_typed_or_spoken_closes_with_that_option(home, said):
    ask(PAINT)
    got = decisions.heard(said, chat=chat.chat_identity())
    assert (got["answer"], got["choice"]) == ("Blue, two coats", 0) and still_open() == []


@pytest.mark.parametrize("said", ["Draw me a map of the garden", "What would two coats cost?", "blue", "ok go ahead", "Today", ".", "Leave it?", BUTTON + "Blue, two coats",
                                  VOICE + BUTTON + "Why is lamp stuck?", FOCUS + BUTTON + "Leave it"])
def test_anything_else_leaves_it_open(home, said):
    ask(FENCE), ask(PAINT)  # "Today" picks for the older question: not clear enough
    assert decisions.heard(said, chat=chat.chat_identity()) is None
    assert still_open() == ["Mend the fence", "Paint the shed"]


def test_a_ping_reply_under_the_voice_note_is_read_as_one(home):
    ask(PAINT)
    decisions.asked("lamp: retry it?\nOptions: Retry | Skip", via="ping", key="lamp", kind="agent-stuck")
    prefix = next(iter(decisions.REPLY.values()))
    assert decisions.reply_of(VOICE + prefix + "x") == prefix + "x"
    assert still_open() == ["Paint the shed"]


def test_chief_marks_an_answer_in_the_users_own_words(chief):
    chief("hello", PAINT)
    rid = record("Paint")["id"]
    sent, _ = chief("yeah, the blue one is nice", lambda text: f"On it.\n[question: answered {rid}]")
    assert f"- {rid}: Paint the shed?" in sent and "[question: answered ID]" in sent
    assert still_open() == [] and record("Paint")["answer"] == "yeah, the blue one is nice"


def test_unmarked_message_leaves_it_open_and_is_listed_again(chief):
    chief("hello", PAINT)
    rid = record("Paint")["id"]
    chief("Draw me a map of the garden", "Here it is.")
    assert still_open() == ["Paint the shed"]
    assert rid in chief("thanks")[0]
    sent, _ = chief("Leave it")  # a clear pick: nothing left to mark
    assert "OPEN QUESTIONS" not in sent and record("Paint")["answer"] == "Leave it"


def test_a_button_prompt_never_answers_even_when_chief_marks_it(chief):
    chief("hello", PAINT)
    rid = record("Paint")["id"]
    sent, _ = chief(BUTTON + "How much is left?", f"Lots.\n[question: answered {rid}]")
    assert "[question: answered ID]" not in sent and still_open() == ["Paint the shed"]
    assert greenlight.read_only(os.environ["GREENLIGHT_REQUEST"])  # its header is no request for a change


def test_a_mark_only_counts_for_this_chat_and_on_its_own_line(home):
    ask(PAINT)
    decisions.asked(FENCE, via="chat", chat="another", infer_ws=False)
    here, there = record("Paint")["id"], record("Mend")["id"]
    me = chat.chat_identity()
    assert decisions.chat_marked(f"[question: answered {there}]", "sure", me) is None
    assert decisions.chat_marked(f"I'd write [question: answered {here}] here.", "sure", me) is None
    assert decisions.chat_marked(f"```text\n[question: answered {here}]\n```", "show me an example", me) is None
    assert decisions.is_open(record("Paint")) and decisions.is_open(record("Mend"))


@pytest.mark.parametrize("mark", ["[question: answered {a}, {b}]", "[question: answered #{a} and {b}]", "[question: answered {a}]\n[question: answered {b}]"])
def test_one_message_can_answer_two_questions_and_the_next_card_still_works(chief, mark):
    chief("hello", PAINT)
    chief("what else?", FENCE)
    a, b = record("Paint")["id"], record("Mend")["id"]
    chief("blue, and mend it whenever", mark.format(a=a, b=b) + "\nSweep the path?\nOptions: Yes | No")
    assert still_open() == ["Sweep the path"] and record("Mend")["answer"] == "blue, and mend it whenever"
    chief(card("Sweep", "Yes"))
    assert record("Sweep")["answer"] == "Yes"


def test_a_mark_names_only_the_ids_after_its_own_word():
    both = "[question: answered 1a-1, replaced 2b-2]"
    assert (decisions._marked(both, "answered"), decisions._marked(both, "replaced")) == ({"1a-1"}, {"2b-2"})
    for loose in ("not answered 1a-1", "answered 2b-2, still open 1a-1", "2b-2 answered, 1a-1 still open", "not replaced 1a-1", "answered",
                  "answered 1a-1 and replaced", "answered and replaced 1a-1"):
        assert decisions._marked(f"Sure.\n[question: {loose}]", "answered") == decisions._marked(f"[question: {loose}]", "replaced") == set()
    slow = "[question: " + "answered 1a-1, " * 2000 + "!]"  # a line that goes on and on is read once, not over and over
    t0 = time.process_time()
    assert decisions._marked(slow, "answered") == set() and time.process_time() - t0 < 2
    assert decisions._marked("Sure.\n[question: answered 1a-1", "answered") == set()  # cut off: hidden, but no mark
    assert chat.asked_question("Mend it?\nOptions: Yes | No\n[question: answ") == "Mend it?\nOptions: Yes | No"


@pytest.mark.parametrize(("before", "after", "counts"), [
    ('```stage {"title": "Shed"}```\n', "", True), ("```echo hi``` ran.\n", "", True), ("```\nls\n```\n", "", True), ("~~~\n```\n~~~\n", "", True),
    ("```\n```text\n", "\n```\n```", False), ("````\n```\n", "\n````", False), ("```\n", "", False),
    ('```stage\n{"title": "Shed"}```\n', "", True), ('```stage\n{"title": "a ```b"}\n```\n', "", True), ("Use a ```stage block.\n", "", True),
    ('```python\ns = "```stage"\n```\n', "", True), ("A ```stage block draws.\n```text\n", "\n```", False), ("````stage\n{}\n```\n", "\n````", False),
    ("Here it is: ```stage\n{}\n```\n", "", True), ("```stage\n{}\n``` Done.\n", "", True), ("```stage\n{}``` [hexes: lamp]\n", "", True),
    ("```stage {\"title\": \"Use `foo`\"}\n```\n", "", True), ("Here is the note: ```stage\n", "\n```", False),
    ("~~~stage\nexample ~~~\n", "\n~~~", False)])
def test_a_mark_counts_after_code_but_not_inside_it(before, after, counts):
    assert decisions._marked(f"{before}[question: answered 1a-1]{after}", "answered") == ({"1a-1"} if counts else set())


@pytest.mark.parametrize("what", ["answered", "replaced"])
def test_a_mark_counts_after_a_stage_block_that_closes_on_its_last_line(chief, what):
    chief("hello", PAINT)
    rid = record("Paint")["id"]
    chief("the blue one is nice", f'Done.\n```stage\n{{"title": "Shed"}}```\n[question: {what} {rid}]\n{FENCE}')
    assert len(still_open()) == 1 and record("Paint")["answer"] == ("the blue one is nice" if what == "answered" else None)


def card(start, answer):
    """What the app sends for a reply on a question's card."""
    r = record(start)
    return f'(Replying to your chat question #1@{r["id"]}: "{r["question"]}")\n{answer}'


def test_a_question_that_expires_as_it_is_asked_leaves_the_others_to_answer(chief, monkeypatch):
    chief("hello", PAINT)
    with monkeypatch.context() as mp:
        mp.setattr(chat, "_check_live_merge", lambda targets: False)
        chief("what about the fence?", FENCE)
    assert record("Mend")["closed"] == "resolved: stale" and still_open() == ["Paint the shed"]
    sent, _ = chief("Today")  # for the expired one: it must not land on the shed
    assert "STALE QUESTION (" in sent and record("Paint")["id"] in sent and still_open() == ["Paint the shed"]


def test_a_card_reply_or_a_mark_right_after_another_question_expired_still_counts(chief, monkeypatch):
    for reply, message in (("On it.", None), ("On it.\n[question: answered {}]", "the blue one is nice")):
        chief("hello", PAINT)
        old = [r for r in decisions.load() if decisions.is_open(r)][-1]
        with monkeypatch.context() as mp:
            mp.setattr(chat, "_check_live_merge", lambda targets: False)
            chief("what about the fence?", FENCE)
        pinned = f'(Replying to your chat question #1@{old["id"]}: "{old["question"]}")\nLeave it'
        sent, _ = chief(message or pinned, reply.format(old["id"]))
        assert ("STALE QUESTION (" in sent) is bool(message)
        assert next(r for r in decisions.load() if r["id"] == old["id"])["answer"] == (message or "Leave it") and still_open() == []


def test_an_option_typed_as_another_question_expires_is_left_for_chief_to_mark(chief, monkeypatch):
    chief("hello", PAINT)
    with monkeypatch.context() as mp:
        mp.setattr(chat, "_check_live_merge", lambda targets: False)
        chief("what about the fence?", "Mend the fence?\nOptions: Today | Leave it")
    rid = record("Paint")["id"]
    sent, _ = chief(VOICE + "Leave it", lambda text: f"On it.\n[question: answered {rid}]")  # which one? Chief hears of both
    assert "STALE QUESTION (" in sent and f"- {rid}: Paint the shed?" in sent
    assert record("Paint")["answer"] == "Leave it" and still_open() == []


@pytest.mark.parametrize("between", [BUTTON + "Why is lamp stuck?", "(Greenlight's watch, not typed by the user: anything to ask?)"])
def test_a_turn_not_yours_after_a_question_expired_does_not_use_up_its_notice(chief, monkeypatch, between):
    chief("hello", PAINT)
    with monkeypatch.context() as mp:
        mp.setattr(chat, "_check_live_merge", lambda targets: False)
        chief("what about the fence?", "Mend the fence?\nOptions: Today | Leave it")
    chief(between, "(nothing)")
    sent, _ = chief("Leave it")  # still the expired one's, as far as anyone knows
    assert "STALE QUESTION (" in sent and still_open() == ["Paint the shed"]
    chief("Leave it")  # said again, there is only one it can be for
    assert record("Paint")["answer"] == "Leave it"


def test_a_button_whose_reply_asks_leaves_the_new_question_to_answer(chief, monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(chat, "_check_live_merge", lambda targets: False)
        chief("what about the fence?", FENCE)
    chief(BUTTON + "Why is lamp stuck?", PAINT)
    chief("Leave it")
    assert record("Paint")["answer"] == "Leave it"


def test_an_option_typed_once_a_plain_question_is_over_answers_the_older_card(chief):
    chief("hello", PAINT)
    chief("and the gate?", "Want me to look at the gate?")
    chief("Leave it")  # for the gate, so it closes that one only
    assert record("Paint")["answer"] is None and still_open() == ["Paint the shed"]
    chief("Leave it")
    assert record("Paint")["answer"] == "Leave it"


def bind(start, **target):
    with decisions.book() as recs:
        next(r for r in recs if r["question"].startswith(start)).update(target)


def live(monkeypatch, *worktrees):
    calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: calls.append(a) or {"worktrees": [
        {"worktreeId": w, "branch": "b", "comment": ""} for w in worktrees]})
    return calls


@pytest.mark.parametrize(("moved", "left"), [("Paint", "Mend the fence"), ("Mend", "Paint the shed")])
def test_a_live_check_closes_only_the_question_that_moved(chief, monkeypatch, moved, left):
    ask(PAINT), ask(FENCE)
    for start in ("Paint", "Mend"):
        bind(start, worktree_id=start, branch="b")
    monkeypatch.setattr(chat, "stale_pending_question", lambda snapshot: False)
    monkeypatch.setattr(chat, "_stale_pending_detail", lambda *a: None)
    calls = live(monkeypatch, "Mend" if moved == "Paint" else "Paint")
    sent, _ = chief("how is it going?")
    assert record(moved)["closed"] == "resolved: stale" and still_open() == [left]
    assert ("STALE QUESTION (" in sent) is (moved == "Mend") and record(left[:5])["id"] in sent
    assert len(calls) == 2  # once for all, once more to tell them apart, however many are open


def test_an_older_question_dismissed_during_the_live_check_does_not_close_the_current_one(home, monkeypatch):
    ask(PAINT), ask(FENCE)
    bind("Paint", worktree_id="gone", branch="b")
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: decisions.dismiss(PAINT, ping=False, chat=chat.chat_identity()) or {"worktrees": []})
    status, _, _ = chat._live_question_status(("", dash.BoardAllow()), "hi")
    assert status == "valid" and still_open() == ["Mend the fence"]


def identity(wid, branch):
    return ("", "", "", "", "", "", wid, branch, "")


@pytest.mark.parametrize(("moved", "left"), [("Paint", "Mend the fence"), ("Mend", "Paint the shed")])
def test_a_board_check_closes_only_the_question_that_moved(chief, monkeypatch, moved, left):
    ask(PAINT), ask(FENCE)
    for start in ("Paint", "Mend"):
        bind(start, worktree_id=start, branch="b")
    board = dash.BoardAllow({w: identity(w, "other" if w == moved else "b") for w in ("Paint", "Mend")})
    monkeypatch.setattr(dash, "board", lambda **kw: ("", board))
    live(monkeypatch, "Paint", "Mend")
    sent, _ = chief("how is it going?")
    assert record(moved)["closed"] == "resolved: stale" and still_open() == [left]
    assert ("STALE QUESTION (" in sent) is (moved == "Mend")


def test_a_question_left_after_a_board_check_is_still_checked_live(chief, monkeypatch):
    ask(PAINT), ask(FENCE)
    for start in ("Paint", "Mend"):
        bind(start, worktree_id=start, branch="b")
    board = dash.BoardAllow({w: identity(w, "other" if w == "Mend" else "b") for w in ("Paint", "Mend")})
    monkeypatch.setattr(dash, "board", lambda **kw: ("", board))
    live(monkeypatch, "Mend")  # the shed's workspace is gone, and the board hasn't noticed
    rid = record("Paint")["id"]
    chief("the blue one is nice", f"On it.\n[question: answered {rid}]")
    assert record("Paint")["closed"] == "resolved: stale" and record("Paint")["answer"] is None and still_open() == []


def test_saving_a_new_question_drops_an_older_one_whose_workspace_moved(chief, monkeypatch):
    chief("hello", PAINT)

    def reply(text):  # it moves while Chief writes
        bind("Paint", worktree_id="Paint", branch="b")
        return FENCE
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({"Paint": identity("Paint", "other")})))
    chief("what about the fence?", reply)
    assert record("Paint")["closed"] == "resolved: stale" and still_open() == ["Mend the fence"]


def test_a_reworded_question_replaces_the_old_one(chief):
    chief("hello", PAINT)
    old = record("Paint")["id"]
    _, done = chief("what's new?", f"The shed still needs a colour.\n[question: replaced {old}]\n\nBlue for it?\nOptions: Blue | No")
    new = record("The shed")
    assert still_open() == ["The shed still needs a colour.\n\nBlue for it"]
    assert record("Paint")["closed"] == "superseded" and record("Paint")["superseded_by"] == new["id"] == done["question_id"]
    assert old in done["superseded_question_ids"]
    events = [json.loads(line) for line in (Path(os.environ["GREENLIGHT_HOME"]) / "outbox.jsonl").read_text().splitlines()]
    assert any(e.get("resolve_record") == old for e in events)  # the app closes its card


def test_a_mark_never_hides_or_joins_the_question():
    mark = "[question: answered 18f0-ab12]"
    for reply in (f"{mark}\nMend it?\nOptions: Yes | No", f"Mend it?\n{mark}\nOptions: Yes | No", f"Mend it?\nOptions: Yes | No\n{mark}\n[hexes: lamp]",
                  f"Mend it?\nOptions: Yes | No\n`{mark}`"):
        assert chat.asked_question(reply) == "Mend it?\nOptions: Yes | No", reply


def test_a_mark_between_blank_lines_leaves_one_gap_and_one_in_code_stays():
    mark = "[question: answered 18f0-ab12]"  # the replies and results of CoreOfflineTests.swift, for the app's half
    for reply, shown in ((f"Hi.\n\n{mark}\n\nMend it?", "Hi.\n\nMend it?"), (f"Hi.\n\n{mark}\n\n{mark}\n\nMend it?", "Hi.\n\nMend it?"),
                         (f"Hi.\n\n{mark}\nMend it?", "Hi.\n\nMend it?"), (f"So:\n```\n{mark}\n```\nMend it?",) * 2,
                         (f"```echo hi``` ran.\n{mark}\nMend it?", "```echo hi``` ran.\nMend it?"),
                         (f"Here: ```stage\n{{}}\n```\n{mark}\nMend it?", "Here: \nMend it?")):
        assert decisions.hide_marks(chat._STAGE_RE.sub("", reply)) == chat.asked_question(reply) == shown, reply
    for reply, shown in (("Hi.\n[question: answ\nMend it?",) * 2,
                         (f"So:\n~~~~\n```\n~~~\n{mark}\n~~~~\n{mark}\nMend it?", f"So:\n~~~~\n```\n~~~\n{mark}\n~~~~\nMend it?")):
        assert decisions.hide_marks(reply) == shown, reply


@pytest.mark.parametrize(("quoted", "question", "same"), [
    ("Done.\n\nShip?", "Ship?", True), ("Ship?", "Ship?", True), ("Now  ship\nit?", "Now ship it?", True), ("Do not ship?", "ship?", False),
    ("Do not\nship?", "ship?", False), ("Ship?", "Done.\n\nShip?", False), ("", "", True), ("Another?", "", False), ("", "Ship?", False),
    ("Ship?\n\nOr hold?", "Ship?", False), ("abc" + " and on" * 142, "c" + " and on" * 142, True),
    ("Go" + " and on" * 143, "and on" + " and on" * 142, True), ("Go.\n\nabc" + " and on" * 142, "c" + " and on" * 142, True),
    ("Do not deploy" + " and on" * 60, "deploy" + " and on" * 60, False),  # a record this short was never cut
    ("a b c", "c", False)])
def test_a_quote_is_a_records_when_it_ends_with_all_of_it(quoted, question, same):
    assert decisions._quotes(quoted, {"question": question}) is same


def test_the_answer_starts_where_the_quote_ends(home):
    rec = ask("All set.\n\nReady?\nOptions: Yes | No")
    head = f'(Replying to your chat question #1@{rec}: "'
    said = lambda text: (decisions.chat_reply_target(head + text, chat=chat.chat_identity()) or (None, None))[1]
    assert said('The log says ("All set.\n\nReady?")\nand more.\n\nAll set.\n\nReady?")\nYes') == "Yes"
    assert said('Other?")\nMy log says ("All set.\n\nReady?")\nYes') is None
    assert said('All set.\n\nReady?")\nThe log says "ok")\nYes') == 'The log says "ok")\nYes'
    t0 = time.process_time()
    assert said("All " * 50000 + 'Ready!")\nYes') is None and said('x")\n' * 5000 + 'y")\nYes') is None
    empty = ask("Options: Yes | No")
    assert decisions.chat_reply_target(f'(Replying to your chat question #1@{empty}: "' + 'x")\n' * 20000 + "Yes", chat=chat.chat_identity()) is None
    assert time.process_time() - t0 < 2


def test_dismissing_a_card_closes_its_record_however_long_the_reply(home):
    rec = ask("The shed needs a colour.\n\nBlue for it?\nOptions: Blue | No")
    whole = "The fence is done.\n\nThe shed needs a colour.\n\nBlue for it?"
    where = {"ping": False, "chat": chat.chat_identity(), "decision_id": rec}
    assert decisions.dismiss("Blue for it?", **where) is None
    assert decisions.dismiss(whole, **where)["id"] == rec and still_open() == []


@pytest.mark.parametrize(("reply", "quoted"), [
    ("The shed needs a colour.\n\n{mark}\n\nBlue for it?", "The shed needs a colour.\n\nBlue for it?"),
    ("The shed needs a colour.\n\n{mark}\n\nBlue for it?", "The shed needs a colour.\n\n\nBlue for it?"),  # an app from before the gap closed
    ("The fence is done.\n\nThe shed needs a colour.\n\n{mark}\n\nBlue for it?", "The fence is done.\n\nThe shed needs a colour.\n\nBlue for it?"),
    ("{mark}\n" + "The shed is old. " * 80 + "Blue for it?", "The shed is old. " * 80 + "Blue for it?"),  # the record keeps the last 1000
    ("{mark}\n" + "x" * 1030 + "?\nOptions: " + "a" * 405 + " | " + "b" * 405, "x" * 1030 + "?"),  # its options count
])
def test_a_tapped_option_closes_the_card_however_long_the_reply_above_it(chief, reply, quoted):
    chief("hello", PAINT)
    old = record("Paint")["id"]
    asks = reply.format(mark=f"[question: replaced {old}]")
    chief("what's new?", asks if "Options:" in asks else asks + "\nOptions: Blue | No")
    new = decisions.open_chat(chat.chat_identity())[-1]
    assert decisions.chat_reply_target(f'(Replying to your chat question #1@{new["id"]}: "Another one?")\nBlue') is None
    chief(f'(Replying to your chat question #1@{new["id"]}: "{quoted}")\nBlue')
    assert still_open() == [] and next(r for r in decisions.load() if r["id"] == new["id"])["answer"] == "Blue"


def test_a_question_without_options_goes_with_the_next_reply(chief):
    chief("hello", "Which colour do you like?")
    assert len(still_open()) == 1
    chief("Draw me a map of the garden")
    assert still_open() == []  # it has no card to answer on later


def test_the_permission_check_never_took_an_answer_for_approval():
    bare = "okay, go ahead"
    asked = "How much is left?" + greenlight.ASKED + "Paint the shed?" + greenlight.ANSWER + bare
    assert greenlight.read_only(bare) is greenlight.read_only(asked) is False
