"""The phone's conversation with Chief (phone_chief.py), through the real server and the real chat.py, with a stand-in for claude."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest

import chief_standin
import decisions
import microtick
import phone_api
import phone_chief
from test_phone_api import ask, call, home, listed, paired, rec_of, send, srv  # noqa: F401 - fixtures

@pytest.fixture
def chief(home, tmp_path_factory, monkeypatch):  # noqa: F811
    """`home` with the stand-in claude first in PATH; the folder it writes `heard` to."""
    here = tmp_path_factory.mktemp("claude")
    monkeypatch.setenv("PATH", chief_standin.install(here))
    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "0")
    (home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": []}))  # a board to check its questions against
    yield here
    (here / "go").touch()
    phone_chief.stop()


def heard(here):
    return [json.loads(x) for x in (here / "heard").read_text().splitlines()] if (here / "heard").exists() else []


def say(srv, token, text, mid):  # noqa: F811
    return call(srv, "POST", "/v1/chief/send", {"id": mid, "text": text}, token)


def messages(srv, token):  # noqa: F811
    return call(srv, "GET", "/v1/chief", token=token).doc["messages"]


def settled(srv, token, state="done", secs=20):  # noqa: F811
    """The last message once its reply is in `state`."""
    end = time.monotonic() + secs
    while time.monotonic() < end:
        m = (messages(srv, token) or [{}])[-1]
        if (m.get("reply") or {}).get("state") == state and (state == "running" or not phone_chief._alive(m["reply"]["turn"])):
            return m
        time.sleep(0.05)
    raise AssertionError(f"never {state}: {m}")


def test_a_message_gets_a_streamed_reply_with_its_choices(srv, chief):  # noqa: F811
    token = paired(srv)
    assert messages(srv, token) == []
    assert say(srv, token, "Is it green? please wait", "message-1").doc == {"did": "sent"}
    while not (r := settled(srv, token, "running")["reply"])["text"]:
        time.sleep(0.02)
    assert r["text"] == "Looking at" and r["options"] == [] and "model" not in r
    assert say(srv, token, "And the other?", "message-2").code == 409  # one at a time
    got = []
    t = threading.Thread(target=lambda: got.append(call(srv, "GET", f"/v1/chief/turns/{r['turn']}?after={r['rev']}", token=token)))
    t.start()
    time.sleep(0.4)
    assert not got  # nothing new yet: the answer waits
    (chief / "go").touch()
    t.join(10)
    assert got[0].code == 200 and got[0].doc["rev"] > r["rev"]
    m = settled(srv, token)
    assert m["reply"]["text"] == "Looking at it.  Run it?" and m["reply"]["options"] == ["Yes", "No"]
    asked, origin, argv = heard(chief)[0]
    assert "Is it green?" in asked and origin == "phone" and "--strict-mcp-config" in argv
    assert call(srv, "GET", "/v1/chief/turns/" + "0" * 32, token=token).code == 404


def test_a_message_sent_again_starts_nothing(srv, chief):  # noqa: F811
    token = paired(srv)
    for _ in range(2):
        assert say(srv, token, "Hello", "message-1").code == 200
    settled(srv, token)
    assert call(srv, "POST", "/v1/chief/clear", {}, token).doc == {"did": "cleared"} and messages(srv, token) == []
    assert say(srv, token, "Hello", "message-1").code == 200  # a retry that comes after Clear
    assert messages(srv, token) == [] and len(heard(chief)) == 1
    assert say(srv, token, "", "message-2").code == say(srv, token, "x" * 4001, "message-2").code == say(srv, token, "x", "?").code == 400


def test_a_server_restart_during_a_turn_loses_nothing(home, chief):  # noqa: F811
    """The real service, killed while Chief is replying: the next one shows the same reply, and starts nothing again."""
    def serve():
        code = f"import sys; sys.path.insert(0, {str(phone_chief.CHAT.parent)!r}); import phone_api; s = phone_api.Server(0); print(s.server_address[1], flush=True); s.serve_forever()"
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        return p, type("S", (), {"server_address": ("127.0.0.1", int(p.stdout.readline()))})
    p, one = serve()
    token = paired(one)
    assert say(one, token, "Is it green? please wait", "message-1").code == 200
    turn = settled(one, token, "running")["reply"]["turn"]
    p.kill()
    p.wait()
    p, two = serve()
    try:
        assert say(two, token, "Is it green? please wait", "message-1").code == 200  # the phone didn't hear the first time
        assert settled(two, token, "running")["reply"]["turn"] == turn
        (chief / "go").touch()
        assert settled(two, token)["reply"]["options"] == ["Yes", "No"]
        assert len(heard(chief)) == 1
    finally:
        p.kill()
        p.wait()


def test_a_restart_while_a_message_was_starting_leaves_it_unsure(srv, chief):  # noqa: F811
    token = paired(srv)
    with phone_chief._thread() as doc:
        doc["ids"].append("x:message-1")
        doc["messages"].append({"id": "x:message-1", "kind": "you", "text": "Hi", "at": 1, "starting": True})
    assert [(m["lost"], m["reply"]) for m in messages(srv, token)] == [("unsure", None)]
    assert say(srv, token, "Hi again", "message-2").code == 200 and settled(srv, token)["text"] == "Hi again"


def test_a_dead_runner_is_said_so(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "please wait", "message-1")
    turn = settled(srv, token, "running")["reply"]["turn"]
    os.killpg(json.loads(phone_chief._log(turn).with_suffix(".json").read_text())["pid"], 9)
    assert phone_chief.LOST in settled(srv, token, "failed")["reply"]["text"]


def test_chief_not_starting_is_said_so(srv, chief, monkeypatch):  # noqa: F811
    token = paired(srv)
    monkeypatch.setattr(phone_chief, "CHAT", chief / "missing.py")
    r = say(srv, token, "Hi", "message-1")
    assert (r.code, r.doc["did"], messages(srv, token)[0]["lost"]) == (503, "failed", "failed")


def decide(srv, token, mid, asked, ids, allow):  # noqa: F811
    return call(srv, "POST", "/v1/chief/decide", {"id": mid, "asked": asked, "ids": ids, "allow": allow, "always": True}, token)


def test_an_approval_runs_what_was_shown_once(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    [item] = m["reply"]["approvals"]
    assert item["what"] == "echo hello-from-run" and item["held"] is False
    assert phone_chief.waiting() == m["id"]
    assert decide(srv, token, "approve-1", m["id"], ["other"], True).code == 409
    assert decide(srv, token, "approve-1", "message-0", [item["id"]], True).code == 409
    assert decide(srv, token, "approve-1", m["id"], [], True).code == 400
    assert decide(srv, token, "approve-1", m["id"], [item["id"]], True).code == 200
    after = settled(srv, token)
    assert phone_chief.waiting() is None
    assert after["kind"] == "allowed" and after["reply"]["state"] == "done" and messages(srv, token)[0]["decided"] == "allowed"
    assert "hello-from-run" in heard(chief)[1][0].split("its output below")[1]  # it ran, and Chief was told what it printed
    assert decide(srv, token, "approve-1", m["id"], [item["id"]], True).code == 200 and len(heard(chief)) == 2  # a retry
    assert decide(srv, token, "approve-2", m["id"], [item["id"]], True).code == 409  # the other phone, too late
    assert not (phone_chief.folder().parent / "chief-allow.json").exists()  # `always` is not the phone's to say


def test_a_denial_reaches_chief_with_the_next_message(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    assert decide(srv, token, "denial-1", m["id"], [m["reply"]["approvals"][0]["id"]], False).code == 200
    assert len(heard(chief)) == 1 and messages(srv, token)[0]["decided"] == "denied"
    say(srv, token, "Go on", "message-2")
    settled(srv, token)
    assert "Denied: echo hello-from-run" in heard(chief)[1][0]


def test_looking_for_what_waits_makes_no_conversation(home):  # noqa: F811
    assert phone_chief.waiting() is None and not phone_chief.folder().exists()


def test_a_blocked_command_cannot_be_approved(srv, home):  # noqa: F811
    token = paired(srv)
    item = {"id": "a" * 12, "tool": "Bash", "what": "gh pr merge 5", "held": True}
    with phone_chief._thread() as doc:
        doc["messages"].append({"id": "m", "kind": "you", "text": "Merge it", "at": 1, "turn": "0" * 32,
                                "reply": {"turn": "0" * 32, "rev": 1, "state": "done", "text": "", "approvals": [item], "model": ""}})
    assert decide(srv, token, "approve-1", "m", [item["id"]], True).code == 409


def test_a_phone_revoked_while_it_waits_gets_no_more(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "please wait", "message-1")
    r = settled(srv, token, "running")["reply"]
    got = []
    t = threading.Thread(target=lambda: got.append(call(srv, "GET", f"/v1/chief/turns/{r['turn']}?after={r['rev'] + 1}", token=token)))
    t.start()
    time.sleep(0.3)
    phone_api.revoke(phone_api.device_of(token))
    (chief / "go").touch()
    t.join(10)
    assert got[0].code == 401 and "text" not in got[0].doc


@pytest.mark.parametrize(("raw", "live", "words", "options"), [
    ("Done [task:1] now", False, "Done  now", []),
    ("Fine.\n```stage\nboard\n```\nNext.", False, "Fine.\n\nNext.", []),
    ("Fine.\n```stage\nboa", True, "Fine.", []),
    ("Fine. [hexes: a, b", True, "Fine.", []),
    ("Fine. [he", True, "Fine.", []),
    ("Which?\nOptions: a |", True, "Which?", []),
    ("Which?\nOpt", True, "Which?", []),
    ("Ship it?\nOptions: Yes | No\n[screen]\nThe log.", False, "The log.\n\nShip it?", ["Yes", "No"]),
    ("Short.\n[screen]\nLong.", False, "Short.\n\nLong.", []),
    ("See [the docs](https://example.com) and a[0]", False, "See [the docs](https://example.com) and a[0]", []),
])
def test_marks_for_the_mac_are_left_out(raw, live, words, options):
    assert phone_chief.clean(raw, live) == (words, options)


# ---- answers Chief acts on

def test_your_own_words_go_to_chief_once(srv, chief):  # noqa: F811
    q, token, other = ask(), paired(srv), paired(srv, "Other")
    shown = listed(srv, token)[0]
    assert shown["typed_held"] is None
    r = send(srv, token, shown, "Only the lint job")
    assert (r.code, r.doc["did"]) == (200, "chief") and send(srv, token, shown, "Only the lint job").doc == r.doc
    assert send(srv, other, shown, "Something else").code == 409 and listed(srv, token) == []
    assert rec_of(q["id"])["chief"] == {"state": "waiting"}
    assert phone_chief.relay() and rec_of(q["id"])["chief"] == {"state": "sent"}
    m = settled(srv, token)
    assert (m["kind"], m["text"], m["about"]) == ("answer", "Only the lint job", q["question"])
    assert q["question"] in heard(chief)[0][0] and "Only the lint job" in heard(chief)[0][0]
    with decisions.book() as recs:  # the server died between Chief's turn and this mark
        recs[0]["chief"] = {"state": "waiting"}
    assert phone_chief.relay() and len(messages(srv, token)) == 1


def test_an_answer_waits_for_chief_to_be_free(srv, chief):  # noqa: F811
    q, token = ask(), paired(srv)
    say(srv, token, "please wait", "message-1")
    settled(srv, token, "running")
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    assert not phone_chief.relay() and rec_of(q["id"])["chief"] == {"state": "waiting"}
    (chief / "go").touch()
    settled(srv, token)
    assert phone_chief.relay() and rec_of(q["id"])["chief"] == {"state": "sent"}


def test_an_answer_that_could_not_reach_chief_is_tried_again(srv, chief, monkeypatch):  # noqa: F811
    q, token = ask(), paired(srv)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "CHAT", chief / "missing.py")
        with pytest.raises(OSError):
            phone_chief.relay()
    assert messages(srv, token) == [] and rec_of(q["id"])["chief"] == {"state": "waiting"}
    assert phone_chief.relay() and settled(srv, token)["kind"] == "answer"


def test_an_answer_no_tick_carries_out_goes_to_chief(srv, monkeypatch):  # noqa: F811
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    on = [False]
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: on[0])
    first = send(srv, token, shown, "Retry it")
    assert first.doc["did"] == "chief"
    on[0] = True  # turned on before a retry: Chief still has it, so the tick must not
    assert send(srv, token, shown, "Retry it").doc == first.doc and rec_of(q["id"])["chief"] == {"state": "waiting"}


@pytest.mark.parametrize(("question", "options", "text"), [
    ("Merge it now?", ["Yes", "Leave it"], "Yes"),  # a plain yes to a merge
    ("Merge it now?", ["Yes", "Leave it"], "go ahead"),
    ("What next?", ["Sign it off", "Wait"], "the first one"),  # in words, what its button may not say
    ("What next?", ["Sign it off", "Wait"], "Sign it off"),
    ("What next?", ["Look again", "Wait"], "run gh pr merge 5"),
])
def test_what_the_mac_must_answer_is_held_in_words_too(srv, question, options, text):  # noqa: F811
    q = ask(kind="asked", question=question, acts=[{"id": "", "label": o, "say": ""} for o in options])
    with decisions.book() as recs:
        recs[0] |= {"acts": [], "options": options, "shown": []}
    token = paired(srv)
    r = send(srv, token, listed(srv, token)[0], text)
    assert (r.code, r.doc["did"]) == (403, "held") and rec_of(q["id"])["answer"] is None and "chief" not in rec_of(q["id"])
