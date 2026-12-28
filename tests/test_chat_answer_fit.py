"""Which chat messages close an open chat question: a clear pick, or Chief's own mark. Nothing else, and never a button's prompt."""
from __future__ import annotations

import json
import os
import sys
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


@pytest.mark.parametrize("said", ["Draw me a map of the garden", "What would two coats cost?", "blue", "ok go ahead", "Today", ".", BUTTON + "Blue, two coats",
                                  VOICE + BUTTON + "Why is lamp stuck?", FOCUS + BUTTON + "Leave it"])
def test_anything_else_leaves_it_open(home, said):
    ask(FENCE), ask(PAINT)  # "Today" picks for the older question: not clear enough
    assert decisions.heard(said, chat=chat.chat_identity()) is None
    assert still_open() == ["Mend the fence", "Paint the shed"]


def test_a_ping_reply_under_the_voice_note_answers_the_ping(home):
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
    assert decisions.is_open(record("Paint")) and decisions.is_open(record("Mend"))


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


def test_a_question_without_options_goes_with_the_next_reply(chief):
    chief("hello", "Which colour do you like?")
    assert len(still_open()) == 1
    chief("Draw me a map of the garden")
    assert still_open() == []  # it has no card to answer on later


def test_the_permission_check_never_took_an_answer_for_approval():
    bare = "okay, go ahead"
    asked = "How much is left?" + greenlight.ASKED + "Paint the shed?" + greenlight.ANSWER + bare
    assert greenlight.read_only(bare) is greenlight.read_only(asked) is False
