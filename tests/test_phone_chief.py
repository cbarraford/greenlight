"""The phone's conversation with Chief (phone_chief.py), through the real server and the real chat.py, with a stand-in for claude."""
from __future__ import annotations

import json
import os
import socket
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
from test_phone_api import ask, call, device, home, listed, paired, rec_of, send, srv  # noqa: F401 - fixtures

@pytest.fixture
def chief(home, tmp_path_factory, monkeypatch):  # noqa: F811
    """`home` with the stand-in claude first in PATH; the folder it writes `heard` to."""
    here = tmp_path_factory.mktemp("claude")
    monkeypatch.setenv("PATH", chief_standin.install(here))
    monkeypatch.setenv("GREENLIGHT_WARM_CHIEF", "0")
    monkeypatch.setenv("GREENLIGHT_TMUX_SOCKET", f"gl-test-phone-chief-{os.getpid()}")
    now = int(time.time())
    (home / "last.json").write_text(json.dumps({"ts": now, "rows": []}))  # a board to check its questions against
    (home / "repos.json").write_text("[]")
    (home / "imported.json").write_text(json.dumps({"ts": now, "pending": []}))
    yield here
    (here / "go").touch()
    phone_chief.stop()


def heard(here):
    return [json.loads(x) for x in (here / "heard").read_text().splitlines()] if (here / "heard").exists() else []


def say(srv, token, text, mid):  # noqa: F811
    return call(srv, "POST", "/v1/chief/send", {"id": mid, "text": text}, token)


def said(mid, *, stopped: object = False, **reply):
    """An answer in thread.json whose turn failed before any model took it, but for what `reply` says."""
    return {"id": mid, "kind": "answer", "text": "Hi", "about": "It?", "at": 1, "turn": "c" * 32, **({"stopped": stopped} if stopped else {}),
            "reply": {"turn": "c" * 32, "rev": 1, "state": "failed", "text": "", "status": "", "steps": [], "options": [], "approvals": [], "model": "",
                      "accepted": False, "took": False} | reply}


def device_of(token: str) -> str:
    dev = phone_api._holder(token)
    assert dev is not None and not dev.get("pending")
    return str(dev["id"])


def messages(srv, token):  # noqa: F811
    return call(srv, "GET", "/v1/chief", token=token).doc["messages"]


def settled(srv, token, state="done", secs=60):  # noqa: F811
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
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "CHAT", chief / "missing.py")
        r = say(srv, token, "Hi", "message-1")
    assert (r.code, r.doc["did"], messages(srv, token)) == (503, "failed", [])
    assert say(srv, token, "Hi", "message-1").doc["did"] == "sent"  # the phone never heard it failed, and sends the same again
    assert settled(srv, token)["text"] == "Hi" and len(heard(chief)) == 1


def test_a_start_that_never_answers_is_unsure_and_not_sent_twice(srv, chief, monkeypatch):  # noqa: F811
    token, slow = paired(srv), chief / "slow.py"
    slow.write_text("import time; time.sleep(30)")
    monkeypatch.setattr(phone_chief, "CHAT", slow)
    monkeypatch.setattr(phone_chief, "START_SECS", 0.5)
    for _ in range(2):
        assert say(srv, token, "Hi", "message-1").code == 200
    assert [m["lost"] for m in messages(srv, token)] == ["unsure"]


@pytest.mark.parametrize("raw", ["", '{"messages": [', "[]", '{"messages": 3}', '{"messages": null}', '{"messages": [{"id": "x"}]}', '{"messages": [{"id": "x", "kind": "you", "text": "Hi", "at": "1"}]}',
                                 '{"messages": [{"id": "x", "kind": "you", "text": "Hi", "at": 1, "reply": "broken"}]}', '{"denied": [1]}',
                                 '{"messages": [{"id": "x", "kind": "you", "text": "Hi", "at": true}]}',
                                 '{"messages": [{"id": "x", "kind": "you", "text": "Hi", "at": 1, "reply": {"turn": "t", "state": "done", "text": "", "approvals": []}}]}',
                                 '{"messages": [{"id": "x", "kind": "you", "text": "Hi", "at": 1, "reply": {"turn": "t", "state": "done", "text": "", "took": true, "approvals": [{}]}}]}',
                                 '{"messages": [{"id": "x", "kind": "allowed", "text": "Hi", "at": 1, "reply": {"turn": "t", "state": "done"}}]}',
                                 '{"ids": {}}'])
def test_a_broken_conversation_file_starts_over(srv, chief, raw):  # noqa: F811
    token = paired(srv)
    phone_chief.folder().mkdir(parents=True, exist_ok=True)
    (phone_chief.folder() / "thread.json").write_text(raw)
    assert messages(srv, token) == messages(srv, token) == []
    assert len(list(phone_chief.folder().glob("thread.json.unreadable-*"))) == (raw not in ("", "[]"))  # what was there is kept, once
    assert say(srv, token, "Hi", "message-1").code == 200 and settled(srv, token)["text"] == "Hi"


@pytest.mark.parametrize("path", [("turn",), ("at",), ("denied",), *(("reply", k) for k in said("m")["reply"]), *(("reply", "approvals", 0, k) for k in ("id", "tool", "what", "held")),
                                  ("reply", "steps", 0, "title")], ids=str)
def test_a_conversation_the_app_could_not_read_is_not_whole(path):
    doc = {"messages": [said("m", approvals=[{"id": "a", "tool": "Bash", "what": "ls", "held": False}], steps=[{"title": "ls", "ok": None}]) | {"denied": ["x"]}]}
    assert phone_chief._whole(json.loads(json.dumps(doc)))
    d = doc["messages"][0]
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = None
    assert not phone_chief._whole(doc)


def test_a_start_whose_id_got_lost_is_unsure(srv, chief, monkeypatch):  # noqa: F811
    """Its runner is going by the time chat.py fails to say so."""
    token, odd = paired(srv), chief / "odd.py"
    odd.write_text("import os, pathlib; d = pathlib.Path(os.environ['CHAT_DIR'], 'turns'); d.mkdir(exist_ok=True); (d / ('a' * 32 + '.jsonl')).touch()")
    monkeypatch.setattr(phone_chief, "CHAT", odd)
    assert say(srv, token, "Hi", "message-1").code == 200 and messages(srv, token)[0]["lost"] == "unsure"


def test_a_turn_nobody_read_yet_is_still_running(srv, chief):  # noqa: F811
    """A runner can end between _thread's look and the next: what its reply asks for isn't known, so nothing starts on top of it."""
    token = paired(srv)
    say(srv, token, "Hi", "message-1")
    settled(srv, token)
    with phone_chief._thread() as doc:
        assert not phone_chief._running(doc)
        kept = doc["messages"][-1].pop("reply")
        assert phone_chief._running(doc)
        doc["messages"][-1]["reply"] = kept


@pytest.mark.parametrize("does", ["send", "approve", "clear"])
def test_what_comes_right_after_a_reply_waits_for_its_runner(srv, chief, monkeypatch, does):  # noqa: F811
    """The phone shows a reply as done while its runner still tidies up. What you do then isn't refused, unless the runner stays."""
    token = paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    ids = [i["id"] for i in m["reply"]["approvals"]]

    def act():
        if does == "send":
            return say(srv, token, "Hello", "message-2")
        return decide(srv, token, "approve-1", m["id"], ids, True) if does == "approve" else call(srv, "POST", "/v1/chief/clear", {}, token)
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as runner:  # leaving this closes its input, which ends it
        on_file = phone_chief._log(m["reply"]["turn"]).with_suffix(".json")
        on_file.write_text(json.dumps({"pid": runner.pid, "birth": phone_chief.auto.process_start(runner.pid)}))
        with monkeypatch.context() as c:
            c.setattr(phone_chief, "TIDY_SECS", 0.2)
            r = act()
            assert r.code == 409 and r.doc["did"] == "busy" and len(messages(srv, token)) == 1
        monkeypatch.setattr(phone_chief, "TIDY_SECS", 30)
        alive, looked, got = phone_chief._alive, threading.Event(), []
        monkeypatch.setattr(phone_chief, "_alive", lambda tid, *a: (alive(tid, *a), looked.set())[0])
        t = threading.Thread(target=lambda: got.append(act()), daemon=True)
        t.start()
        assert looked.wait(5)  # it has seen the runner there
        assert len(messages(srv, token)) == 1 and not got  # reading the conversation isn't held up meanwhile
        runner.communicate(b"\n")
        t.join(10)
    assert got[0].code == 200 and got[0].doc["did"] == ("cleared" if does == "clear" else "sent")
    assert len(messages(srv, token)) == {"send": 2, "approve": 2, "clear": 0}[does]


START, FAILED = {"e": "start", "engine": "claude"}, {"e": "done", "ok": False, "text": "It failed"}


@pytest.mark.parametrize(("events", "took"), [
    ([FAILED], False), ([START, FAILED], False), ([START, {"e": "fallback"}, START, FAILED], False), ([START, {"e": "text_reset"}, FAILED], False),
    ([START, {"e": "text", "delta": "I"}, {"e": "text_reset"}, FAILED], True), ([START, {"e": "step", "id": "1"}, FAILED], True),
    ([START, {"e": "done", "ok": True, "text": "Done"}], True), ([{"e": "done", "ok": True, "text": "Queued"}], True),
    ([START], True), ([], False),  # its runner died: once launched, a model may go on without it
])
def test_whether_a_model_took_a_message(home, events, took):  # noqa: F811
    log = phone_chief._log("b" * 32)
    log.parent.mkdir(parents=True)
    log.write_text("".join(json.dumps(e) + "\n" for e in events))
    os.utime(log, (1, 1))
    assert phone_chief.read_turn("b" * 32)["took"] is took


def test_stop_ends_the_reply(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "please wait", "message-1")
    while not settled(srv, token, "running")["reply"]["text"]:
        time.sleep(0.02)
    assert call(srv, "POST", "/v1/chief/stop", {}, token).doc == {"did": "stopped"}
    assert settled(srv, token, "failed")["reply"]["text"] == "Stopped"


def test_a_stop_for_one_message_leaves_the_next_alone(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "Hi", "message-1")
    first = settled(srv, token)["id"]
    say(srv, token, "please wait", "message-2")
    settled(srv, token, "running")
    stop = lambda of: call(srv, "POST", "/v1/chief/stop", {"of": of}, token)
    for of in ("message-1", first, "never-arrived"):
        assert stop(of).doc == {"did": "stopped"}
        assert "stopped" not in phone_chief._load(phone_chief.folder() / "thread.json")["messages"][-1]
        assert settled(srv, token, "running")["reply"]
    assert [stop(of).code for of in ("", 1, ["message-2"])] == [400] * 3
    assert stop("message-2").doc == {"did": "stopped"}  # by the id it was sent with
    assert settled(srv, token, "failed")["reply"]["text"] == "Stopped"
    say(srv, token, "please wait", "message-3")
    assert stop(settled(srv, token, "running")["id"]).doc == {"did": "stopped"}  # or as the phone lists it
    assert settled(srv, token, "failed")["reply"]["text"] == "Stopped"


def test_stop_and_clear_say_when_they_failed(srv, chief, monkeypatch):  # noqa: F811
    token = paired(srv)
    say(srv, token, "Hi", "message-1")
    settled(srv, token)
    monkeypatch.setattr(phone_chief, "CHAT", chief / "missing.py")
    for op in ("stop", "clear"):
        r = call(srv, "POST", f"/v1/chief/{op}", {}, token)
        assert (r.code, r.doc["did"]) == (503, "failed")
    assert len(messages(srv, token)) == 1  # Chief still remembers it, so the phone shows it
    with phone_chief._thread() as doc:
        assert "stopped" not in doc["messages"][-1]


def test_a_wait_ends_with_its_turn(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "Hi", "message-1")
    r, t0 = settled(srv, token)["reply"], time.monotonic()
    assert call(srv, "GET", f"/v1/chief/turns/{r['turn']}?after={r['rev']}", token=token).doc["state"] == "done"
    assert time.monotonic() - t0 < 10  # not the whole 20 seconds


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
    assert not (phone_chief.folder().parent / "chat-allow.json").exists()  # `always` is not the phone's to say


def test_an_approval_that_could_not_start_can_be_given_again(srv, chief, monkeypatch):  # noqa: F811
    token = paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    ids = [m["reply"]["approvals"][0]["id"]]
    with monkeypatch.context() as c:
        c.setattr(phone_chief, "CHAT", chief / "missing.py")
        assert decide(srv, token, "approve-1", m["id"], ids, True).doc["did"] == "failed"
    assert [x["decided"] for x in messages(srv, token)] == [None]
    with monkeypatch.context() as c:
        c.setattr(phone_chief, "_running", lambda doc, *_a: True)
        assert decide(srv, token, "approve-1", m["id"], ids, True).doc["did"] == "busy"
    assert decide(srv, token, "approve-1", m["id"], ids, True).code == 200
    assert settled(srv, token)["kind"] == "allowed" and len(heard(chief)) == 2


def test_an_approval_chief_turned_down_is_asked_again_with_why(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    ids = [m["reply"]["approvals"][0]["id"]]
    store = next(phone_chief.folder().glob("approvals*.json"))
    kept = store.read_text()
    store.write_text("{}")  # chat.py knows no such approval: it runs nothing
    assert decide(srv, token, "approve-1", m["id"], ids, True).code == 200
    end = time.monotonic() + 20
    while time.monotonic() < end and not (last := messages(srv, token)[-1])["why"]:
        time.sleep(0.05)
    assert last["id"] == m["id"] and last["decided"] is None and "expired" in last["why"] and len(heard(chief)) == 1
    store.write_text(kept)
    while phone_chief._running(phone_chief._load(phone_chief.folder() / "thread.json")):
        time.sleep(0.05)
    assert decide(srv, token, "approve-1", m["id"], ids, True).code == 200
    assert settled(srv, token)["kind"] == "allowed" and messages(srv, token)[0]["why"] is None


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
        doc["messages"].append(said("m", state="done", approvals=[item]))
    assert decide(srv, token, "approve-1", "m", [item["id"]], True).code == 409
    assert messages(srv, token)[0]["reply"]["approvals"] == [item]


@pytest.mark.parametrize("op,doc", [("send", {"id": "message-1", "text": "Run it"}), ("decide", {"id": "message-1", "asked": "m", "ids": ["t1"], "allow": True}),
                                    ("stop", {}), ("clear", {})])
def test_a_phone_revoked_while_its_words_to_chief_are_on_the_way_is_refused(srv, monkeypatch, op, doc):  # noqa: F811
    done, token = [], paired(srv)
    monkeypatch.setattr(phone_api.phone_chief, op, lambda *a: done.append(a) or {"did": "sent"})
    body = json.dumps(doc | {"pad": "x" * 9}).encode()
    with socket.create_connection(srv.server_address, 10) as s:
        s.sendall(f"POST /v1/chief/{op} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n".encode() + body[:5])
        time.sleep(0.3)  # it is past the first check, waiting for the rest
        assert phone_api.revoke(device()["id"])
        s.sendall(body[5:])
        assert s.recv(128).startswith(b"HTTP/1.1 401 ")
    assert not done


def test_a_phone_revoked_while_it_waits_gets_no_more(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "please wait", "message-1")
    r = settled(srv, token, "running")["reply"]
    got = []
    t = threading.Thread(target=lambda: got.append(call(srv, "GET", f"/v1/chief/turns/{r['turn']}?after={r['rev'] + 1}", token=token)))
    t.start()
    time.sleep(0.3)
    phone_api.revoke(device()["id"])
    (chief / "go").touch()
    t.join(10)
    assert got[0].code == 401 and "text" not in got[0].doc


def working(srv, token, mid="message-1"):  # noqa: F811
    say(srv, token, "please wait", mid)
    return settled(srv, token, "running")["reply"]["turn"]


@pytest.mark.parametrize("how", ["unpaired", "revoked", "expired"])
def test_removing_a_phone_stops_its_work(srv, chief, how, monkeypatch):  # noqa: F811
    monkeypatch.setattr(phone_api, "RELAY_SECS", 0.05)
    lost, kept = paired(srv, "Lost"), paired(srv, "Kept")
    dev = device_of(lost)
    turn = working(srv, lost)
    assert phone_api._let_go() and phone_chief._alive(turn)  # still paired: left alone
    if how == "revoked":  # by itself: the server may be off
        assert phone_api.main(["revoke", dev]) == 0
    else:
        threading.Thread(target=phone_api._watch_work, args=(srv,), daemon=True).start()
        if how == "unpaired":
            assert call(srv, "DELETE", "/v1/device", token=lost).code == 200
        else:
            with phone_api._devices(write=True) as doc:
                next(d for d in doc["devices"] if d["id"] == dev)["paired"] = 1
    assert settled(srv, kept, "failed", 20)["reply"]["text"] == "Stopped"
    assert say(srv, kept, "Hello", "message-2").code == 200 and settled(srv, kept)  # and Chief is free for the others


@pytest.fixture
def slow_start(chief, monkeypatch):
    """Call it, and each runner from then on is held before it writes its first line."""
    monkeypatch.setenv("PYTHONPATH", str(chief))
    return lambda first="": (chief / "sitecustomize.py").write_text(f"import sys, time\nif '_run' in sys.orig_argv: {first}time.sleep(60)\n")


def followed(srv, token, turn):  # noqa: F811
    """A phone following the turn from now on: a function that gives what it was told in the end."""
    got: list = []
    t = threading.Thread(target=lambda: got.append(call(srv, "GET", f"/v1/chief/turns/{turn}?after=0", token=token)))
    t.start()
    time.sleep(0.3)
    return lambda: t.join(10) or (got[0].doc["state"], got[0].doc["text"])


@pytest.mark.parametrize("how", ["revoked", "stopped"])
def test_a_turn_ended_while_its_runner_starts_says_stopped(srv, chief, slow_start, how):  # noqa: F811
    slow_start()
    lost, kept = paired(srv, "Lost"), paired(srv, "Kept")
    turn = working(srv, lost)
    told = followed(srv, kept, turn)
    if how == "revoked":
        assert phone_api.main(["revoke", device_of(lost)]) == 0
    else:
        assert call(srv, "POST", "/v1/chief/stop", {}, kept).doc == {"did": "stopped"}
    assert settled(srv, kept, "failed", 20)["reply"]["text"] == "Stopped" and told() == ("failed", "Stopped")
    assert phone_chief._events(turn) == [] and heard(chief) == []  # it never got to say so itself
    assert call(srv, "POST", "/v1/chief/clear", {}, kept).code == 200
    assert list((phone_chief.folder() / "turns").glob(f"{turn}*")) == []


def test_an_approval_stopped_while_its_runner_starts_says_stopped(srv, chief, slow_start):  # noqa: F811
    """It is forgotten and asked again at once, so only its turn is left to say how it ended."""
    token = paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    slow_start()
    assert decide(srv, token, "approve-1", m["id"], [m["reply"]["approvals"][0]["id"]], True).code == 200
    told = followed(srv, token, settled(srv, token, "running")["reply"]["turn"])
    assert call(srv, "POST", "/v1/chief/stop", {}, token).doc == {"did": "stopped"}
    assert told() == ("failed", "Stopped")
    [m] = messages(srv, token)
    assert (m["decided"], m["why"]) == (None, "Stopped") and len(heard(chief)) == 1


def test_a_second_stop_that_fails_leaves_the_first_ones_word(srv, chief, slow_start, monkeypatch):  # noqa: F811
    ready = chief / "ready"
    slow_start(f"import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); open({str(ready)!r}, 'w').close(); ")  # still there when the second one comes
    token = paired(srv)
    turn = working(srv, token)
    end = time.monotonic() + 30
    while not ready.exists():
        assert time.monotonic() < end, "its runner never came up"
        time.sleep(0.02)
    assert phone_chief.stop() == {"did": "stopped"} and phone_chief._alive(turn)
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "CHAT", chief / "missing.py")
        assert phone_chief.stop()["did"] == "failed"
    os.killpg(json.loads(phone_chief._log(turn).with_suffix(".json").read_text())["pid"], 9)
    assert settled(srv, token, "failed")["reply"]["text"] == "Stopped"


def test_a_stop_that_cannot_even_start_leaves_no_mark(srv, chief, monkeypatch):  # noqa: F811
    token = paired(srv)
    turn = working(srv, token)
    with monkeypatch.context() as m:
        m.setattr(phone_chief.sys, "executable", str(chief / "missing"))
        with pytest.raises(OSError):
            phone_chief.stop()
    assert phone_chief._alive(turn) and not phone_chief._stop_mark(turn).exists()


def test_a_stopped_reply_keeps_no_choices(home):  # noqa: F811
    log = phone_chief._log("b" * 32)
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"e": "text", "delta": "Run it?\nOptions: Yes | No"}) + "\n")
    os.utime(log, (1, 1))
    assert phone_chief.LOST in phone_chief.read_turn("b" * 32)["text"]
    phone_chief._stop_mark("b" * 32).touch()
    r = phone_chief.read_turn("b" * 32)
    assert (r["text"], r["options"]) == ("Stopped", [])


def test_removing_a_phone_leaves_another_phones_work(srv, chief):  # noqa: F811
    lost, kept = paired(srv, "Lost"), paired(srv, "Kept")
    say(srv, lost, "Hi", "message-1")
    settled(srv, lost)
    turn = working(srv, kept, "message-2")
    dev = device_of(lost)
    assert phone_api.main(["revoke", dev]) == 0 and phone_chief.stop(only=dev) == {"did": "stopped"}
    assert phone_chief._alive(turn)
    (chief / "go").touch()
    assert settled(srv, kept)["reply"]["text"].startswith("Looking at it.")


def test_removing_a_phone_stops_the_answer_chief_acts_on(srv, chief):  # noqa: F811
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    assert phone_chief.worker() == rec_of(q["id"])["device"] == device_of(lost)
    phone_api.revoke(device_of(lost))
    assert phone_api._let_go()
    settled(srv, kept, "failed")
    assert phone_chief.worker() is None


def test_a_removed_phones_work_that_cannot_be_stopped_is_said_and_tried_again(srv, chief, monkeypatch, capsys):  # noqa: F811
    token = paired(srv)
    dev, turn = device_of(token), working(srv, token)
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "CHAT", chief / "missing.py")
        assert phone_api.main(["revoke", dev]) == 2 and "Revoked, but what Chief is doing" in capsys.readouterr().err
        assert phone_api.main(["revoke", dev]) == 2 and "No paired phone has that id, and what Chief is doing" in capsys.readouterr().err
        assert phone_chief._alive(turn) and not phone_chief._stop_mark(turn).exists()
    assert phone_api.main(["revoke", dev]) == 1  # gone already, and this time its work goes too
    assert phone_chief.worker() is None


def test_a_removed_phones_message_that_may_have_started_is_stopped_once(srv, chief, monkeypatch):  # noqa: F811
    with phone_chief._thread() as doc:
        doc["messages"] = [{"id": "gone:message-1", "kind": "you", "text": "Hi", "at": 1, "lost": "unsure"}]
    ran = []
    monkeypatch.setattr(phone_chief, "_quick", lambda cmd, **_kw: ran.append(cmd) or True)
    assert phone_api._let_go() and phone_api._let_go() and ran == ["stop"]


def test_re_pairing_keeps_the_work_going(srv, chief):  # noqa: F811
    token = paired(srv)
    dev, turn = device_of(token), working(srv, token)
    with phone_api._devices(write=True) as doc:
        doc["devices"][0].update(id="new-id", was=[dev])
    assert phone_api._let_go() and phone_chief._alive(turn)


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

def relayed(q, secs=20):
    """Run the relay, as the server does, until a model has the answer."""
    end = time.monotonic() + secs
    while rec_of(q["id"])["chief"] != {"state": "sent"}:
        assert time.monotonic() < end, "never handed over"
        phone_chief.relay(phone_api._paired_lock)
        time.sleep(0.05)


def test_your_own_words_go_to_chief_once(srv, chief):  # noqa: F811
    q, token, other = ask(), paired(srv), paired(srv, "Other")
    shown = listed(srv, token)[0]
    assert shown["typed_held"] is None
    r = send(srv, token, shown, "Only the lint job")
    assert (r.code, r.doc["did"]) == (200, "chief") and send(srv, token, shown, "Only the lint job").doc == r.doc
    assert send(srv, other, shown, "Something else").code == 409 and listed(srv, token) == []
    assert rec_of(q["id"])["chief"] == {"state": "waiting"}
    relayed(q)
    m = settled(srv, token)
    assert (m["kind"], m["text"], m["about"]) == ("answer", "Only the lint job", q["question"])
    assert q["question"] in heard(chief)[0][0] and "Only the lint job" in heard(chief)[0][0]
    with decisions.book() as recs:  # the server died between Chief's turn and this mark
        recs[0]["chief"] = {"state": "waiting"}
    relayed(q)
    assert len(messages(srv, token)) == 1 and len(heard(chief)) == 1


def test_an_answer_from_a_phone_since_taken_off_goes_nowhere(srv, chief):  # noqa: F811
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "Only the lint job")
    assert rec_of(q["id"])["chief"] == {"state": "waiting"} and listed(srv, kept) == []
    phone_api.revoke(rec_of(q["id"])["device"])
    phone_chief.relay(phone_api._paired_lock)
    assert messages(srv, kept) == [] and heard(chief) == []
    assert rec_of(q["id"])["answer"] is None and "chief" not in rec_of(q["id"])
    [shown] = listed(srv, kept)  # and the question is open again
    assert send(srv, kept, shown, "Retry it").code == 200


def test_an_answer_waits_for_chief_to_be_free(srv, chief):  # noqa: F811
    q, token = ask(), paired(srv)
    say(srv, token, "please wait", "message-1")
    settled(srv, token, "running")
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    phone_chief.relay(phone_api._paired_lock)
    assert rec_of(q["id"])["chief"] == {"state": "waiting"} and len(messages(srv, token)) == 1
    (chief / "go").touch()
    settled(srv, token)
    relayed(q)


def test_an_answer_waits_for_an_open_approval(srv, chief, monkeypatch):  # noqa: F811
    """Starting on the answer would take away the OK Chief waits for."""
    q, token = ask(), paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    phone_chief.relay(phone_api._paired_lock)
    assert len(messages(srv, token)) == 1 and rec_of(q["id"])["chief"] == {"state": "waiting"}
    with monkeypatch.context() as c:  # one nobody gave for an hour can't be given any more
        c.setattr(phone_chief, "APPROVAL_TTL", 0)
        with phone_chief._thread() as doc:
            assert not phone_chief._asking(doc)
    assert decide(srv, token, "denial-1", m["id"], [m["reply"]["approvals"][0]["id"]], False).code == 200
    relayed(q)
    assert settled(srv, token)["kind"] == "answer"


def test_an_answer_no_model_could_take_is_tried_again(srv, chief, monkeypatch):  # noqa: F811
    q, token = ask(), paired(srv)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    limits = phone_chief.folder().parent / "provider-limits.json"
    until = time.time() + 3600
    limits.write_text(json.dumps({h: {"until": until, "at": time.time()} for h in ("claude", "codex", "agy", "opencode", "pi", "gemini")}))
    phone_chief.relay(phone_api._paired_lock)
    assert "usage limits" in settled(srv, token, "failed")["reply"]["text"]
    phone_chief.relay(phone_api._paired_lock)  # not at once
    assert rec_of(q["id"])["chief"] == {"state": "waiting"} and len(messages(srv, token)) == 1 and heard(chief) == []
    limits.unlink()
    monkeypatch.setattr(phone_chief, "ANSWER_RETRY", 0)
    relayed(q)
    assert settled(srv, token)["kind"] == "answer" and len(messages(srv, token)) == len(heard(chief)) == 1


def test_an_answer_its_model_refused_is_tried_again_with_what_you_denied(srv, chief, monkeypatch):  # noqa: F811
    """The usage limit nobody knew about: the CLI starts, and says so."""
    q, token = ask(), paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    decide(srv, token, "denial-1", m["id"], [m["reply"]["approvals"][0]["id"]], False)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    (chief / "limit").touch()
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, token, "failed")
    phone_chief.relay(phone_api._paired_lock)
    assert rec_of(q["id"])["chief"] == {"state": "waiting"} and len(messages(srv, token)) == 2
    unlimited(chief)
    monkeypatch.setattr(phone_chief, "ANSWER_RETRY", 0)
    relayed(q)
    assert settled(srv, token)["kind"] == "answer" and "Denied: echo hello-from-run" in heard(chief)[-1][0]


def unlimited(chief):  # noqa: F811
    (chief / "limit").unlink()
    (phone_chief.folder().parent / "provider-limits.json").unlink(missing_ok=True)


def test_starting_over_keeps_an_answer_no_model_took_but_not_what_you_denied(srv, chief, monkeypatch):  # noqa: F811
    q, token = ask(), paired(srv)
    say(srv, token, "add a task", "message-1")
    m = settled(srv, token)
    decide(srv, token, "denial-1", m["id"], [m["reply"]["approvals"][0]["id"]], False)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    (chief / "limit").touch()
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, token, "failed")
    assert phone_chief.clear() == {"did": "cleared"} and messages(srv, token) == []
    phone_chief.relay(phone_api._paired_lock)
    assert rec_of(q["id"])["chief"] == {"state": "waiting"}
    settled(srv, token, "failed")
    unlimited(chief)
    monkeypatch.setattr(phone_chief, "ANSWER_RETRY", 0)
    relayed(q)
    settled(srv, token)
    assert "Only the lint job" in heard(chief)[-1][0] and "Denied:" not in heard(chief)[-1][0]


def test_starting_over_forgets_no_answer_you_stopped_or_a_model_took(srv, chief):  # noqa: F811
    with phone_chief._thread() as doc:
        doc["ids"] = ["stopped", "took", "neither", "revoked"]
        doc["messages"] = [said("stopped", stopped=True), said("took", took=True), said("neither"), said("revoked", stopped="revoked")]
    assert phone_chief.clear() == {"did": "cleared"}
    assert phone_chief._load(phone_chief.folder() / "thread.json")["ids"] == ["stopped", "took"]


def test_starting_over_waits_for_a_reply(srv, chief):  # noqa: F811
    token = paired(srv)
    say(srv, token, "please wait", "message-1")
    settled(srv, token, "running")
    assert call(srv, "POST", "/v1/chief/clear", {}, token=token).code == 409 and len(messages(srv, token)) == 1
    (chief / "go").touch()


def test_a_stop_that_comes_too_late_leaves_the_next_answer_alone(srv, chief):  # noqa: F811
    """The reply it was for is over, and an answer that no model took is the last message by now."""
    q, token = ask(), paired(srv)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    (chief / "limit").touch()
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, token, "failed")
    assert phone_chief.stop() == {"did": "stopped"}
    phone_chief.relay(phone_api._paired_lock)
    assert rec_of(q["id"])["chief"] == {"state": "waiting"}


def test_an_answer_a_model_began_on_is_not_said_twice(srv, chief, monkeypatch):  # noqa: F811
    q, token = ask(), paired(srv)
    monkeypatch.setattr(phone_chief, "ANSWER_RETRY", 0)
    (chief / "break").touch()
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    relayed(q)
    settled(srv, token, "failed")
    assert len(messages(srv, token)) == 1


def test_each_try_waits_longer(srv, chief, monkeypatch):  # noqa: F811
    monkeypatch.setattr(phone_chief, "_tries", {})

    def tried(wait):
        for secs, now in ((wait - 5, None), (wait + 5, False)):
            with phone_chief._thread() as doc:
                doc["messages"], doc["ids"] = [said("answer-x") | {"at": time.time() - secs}], ["answer-x"]
            assert phone_chief._heard("answer-x") is now, (wait, secs)
    for wait in (30, 60, 120):
        tried(wait)
    phone_chief._tries["answer-x"] = 10
    tried(1800)


def test_an_answer_you_stopped_is_not_tried_again(srv, chief):  # noqa: F811
    q, token = ask(), paired(srv)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    phone_chief.relay(phone_api._paired_lock)
    phone_chief.stop()
    relayed(q)
    assert len(messages(srv, token)) == 1


def test_an_answer_cut_off_as_it_started_is_not_said_twice(srv, chief):  # noqa: F811
    q, token = ask(), paired(srv)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    mid = f"answer-{q['id']}-{rec_of(q['id'])['answered_ns']}"
    with phone_chief._thread() as doc:
        doc["ids"].append(mid)
        doc["messages"].append({"id": mid, "kind": "answer", "text": "Only the lint job", "about": "It?", "at": 1, "starting": True})
    relayed(q)
    assert [m["lost"] for m in messages(srv, token)] == ["unsure"] and heard(chief) == []


def test_an_answer_that_could_not_reach_chief_is_tried_again(srv, chief, monkeypatch):  # noqa: F811
    q, token = ask(), paired(srv)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "CHAT", chief / "missing.py")
        with pytest.raises(OSError):
            phone_chief.relay(phone_api._paired_lock)
    assert messages(srv, token) == [] and rec_of(q["id"])["chief"] == {"state": "waiting"}
    relayed(q)
    assert settled(srv, token)["kind"] == "answer"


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
    ("Confirm merge of PR 42.", ["Yes", "Leave it"], "Yes"),  # it asks without a question mark
    ("Sign off deploy to prod", ["Yes", "Leave it"], "Yes"),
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


def test_an_answer_for_chief_leaves_every_screen_once(srv, chief, home, monkeypatch):  # noqa: F811
    """At once, before Chief is free. A write that fails is made up for by the retry, and Chief's turn doesn't say it again."""
    box = home / "outbox.jsonl"
    def told():
        return [e for x in (box.read_text().splitlines() if box.exists() else []) if (e := json.loads(x)).get("resolve_record") == q["id"]]
    (chief / "go").touch()
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    real = decisions._emit_outbox
    monkeypatch.setattr(decisions, "_emit_outbox", lambda _ev: False)
    monkeypatch.setattr(phone_chief, "relay", lambda *_a, **_k: None)  # the first try dies there
    assert send(srv, token, shown, "Use the smaller fix").doc["did"] == "chief"
    assert told() == []
    monkeypatch.setattr(decisions, "_emit_outbox", real)
    assert [send(srv, token, shown, "Use the smaller fix").doc["did"] for _ in range(2)] == ["chief", "chief"]
    assert decisions.retire_delivered_ping(f'{decisions.REPLY["inbox"]}{q["question"]}")\nUse the smaller fix') is None
    assert [(e["answered"], e["reason"]) for e in told()] == [("Use the smaller fix", "answered on your phone")]


def test_relay_reads_pairing_after_loading_decisions(srv, chief):  # noqa: F811
    import contextlib
    q, token = ask(), paired(srv)
    send(srv, token, listed(srv, token)[0], "Only the lint job")
    order: list[str] = []
    real_load = decisions.load

    def tracked_load():
        order.append("decisions")
        return real_load()

    @contextlib.contextmanager
    def tracked_paired():
        order.append("paired")
        with phone_api._paired_lock() as ids:
            yield ids

    decisions.load = tracked_load
    try:
        phone_chief.relay(tracked_paired)
    finally:
        decisions.load = real_load
    assert order[0] == "decisions" and order[1:] == ["paired", "paired"]
    assert rec_of(q["id"])["answer"] == "Only the lint job"


def test_revoking_after_dispatch_does_not_reopen_already_delivered_answer(srv, chief):  # noqa: F811
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "Only the lint job")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept)  # Chief took and finished the answer
    phone_api.revoke(device_of(lost))
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] == "Only the lint job" and rec["chief"] == {"state": "sent"}


def test_worker_falls_back_to_decision_device_for_legacy_answer(srv, chief):  # noqa: F811
    _, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    with phone_chief._thread() as doc:
        doc["messages"][-1].pop("by", None)  # simulate turn started before `by` existed
    assert phone_chief.worker() == device_of(lost)
    phone_api.revoke(device_of(lost))
    assert phone_api._let_go()
    settled(srv, kept, "failed")
    assert phone_chief.worker() is None


def _stall_before_text(chief, *, ignore_sigterm: bool = False) -> None:
    """Replace the stand-in claude so it stays running before emitting any text/step (guarantees took=False until stopped)."""
    trap = "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_sigterm else ""
    script = (f"#!{sys.executable}\nimport json, pathlib, signal, sys, time\n"
              f"if '--help' in sys.argv: sys.exit()\n"
              f"{trap}"
              f"sys.stdin.read()\n"
              f"print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': 's-1'}}), flush=True)\n"
              f"while not (pathlib.Path({str(chief)!r}) / 'go').exists(): time.sleep(0.02)\n")
    (chief / "claude").write_text(script)
    (chief / "claude").chmod(0o755)


def test_revoking_in_flight_answer_waits_then_reopens_when_stopped_before_model_took_it(srv, chief):  # noqa: F811
    _stall_before_text(chief)
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    phone_api.revoke(device_of(lost))
    # While the turn is still running (heard is None), relay leaves the decision waiting
    phone_chief.relay(phone_api._paired_lock)
    assert rec_of(q["id"])["chief"] == {"state": "waiting"}
    # Stopping the revoked phone before the model took it lets relay reopen the question
    assert phone_api._let_go()
    settled(srv, kept, "failed")
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] is None and "chief" not in rec


def test_clear_after_revoked_untaken_answer_still_reopens_question(srv, chief):  # noqa: F811
    _stall_before_text(chief)
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    phone_api.revoke(device_of(lost))
    assert phone_api._let_go()
    settled(srv, kept, "failed")
    assert call(srv, "POST", "/v1/chief/clear", {}, token=kept).code == 200
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] is None and "chief" not in rec and heard(chief) == []


def test_relay_skips_dispatch_when_revoked_after_heard_check(srv, chief, monkeypatch):  # noqa: F811
    q, lost = ask(), paired(srv, "Lost")
    send(srv, lost, listed(srv, lost)[0], "Only the lint job")
    dev = device_of(lost)
    real_heard = phone_chief._heard

    def revoke_after_heard(mid, **kw):
        res = real_heard(mid, **kw)
        phone_api.revoke(dev)
        assert phone_api._let_go()
        return res

    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_heard", revoke_after_heard)
        phone_chief.relay(phone_api._paired_lock)
    assert heard(chief) == [] and rec_of(q["id"])["answer"] is None and "chief" not in rec_of(q["id"])


def test_first_relay_serializes_revocation_before_thread_json_exists(srv, chief, monkeypatch):  # noqa: F811
    _stall_before_text(chief)
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    dev = device_of(lost)
    assert not (phone_chief.folder() / "thread.json").exists()
    real_start = phone_chief._start
    revoked = threading.Event()
    let_go_done = threading.Event()
    let_go_ok: list[bool] = []
    racer_thread: threading.Thread | None = None

    def revoke_before_first_write(doc, m, body, args, **kw):
        nonlocal racer_thread
        assert not (phone_chief.folder() / "thread.json").exists()  # fresh install: thread.json does not exist yet

        def racer():
            phone_api.revoke(dev)
            revoked.set()
            let_go_ok.append(phone_api._let_go())
            let_go_done.set()

        racer_thread = threading.Thread(target=racer)
        racer_thread.start()
        assert revoked.wait(5)  # revoke succeeded while thread.lock is still held (phone.lock already released)
        assert not let_go_done.wait(0.05)  # worker() must wait on thread.lock even before thread.json exists
        return real_start(doc, m, body, args, **kw)

    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_start", revoke_before_first_write)
        phone_chief.relay(phone_api._paired_lock)
    assert let_go_done.wait(10) and let_go_ok == [True]
    assert racer_thread is not None
    racer_thread.join(timeout=5)
    settled(srv, kept, "failed")
    assert phone_chief.worker() is None
    phone_chief.relay(phone_api._paired_lock)
    assert rec_of(q["id"])["answer"] is None and "chief" not in rec_of(q["id"])


def test_manual_stop_after_revocation_preserves_revoked_state_and_reopens(srv, chief):  # noqa: F811
    _stall_before_text(chief, ignore_sigterm=True)
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    phone_api.revoke(device_of(lost))
    assert phone_api._let_go()
    # Deterministically verify the cancelled runner has NOT settled yet when another paired phone taps Stop
    m_before = phone_chief._load(phone_chief.folder() / "thread.json")["messages"][-1]
    assert m_before.get("stopped") == "revoked" and "reply" not in m_before
    assert phone_chief.stop() == {"did": "stopped"}
    m_after = phone_chief._load(phone_chief.folder() / "thread.json")["messages"][-1]
    assert m_after.get("stopped") == "revoked"
    (chief / "go").touch()
    settled(srv, kept, "failed")
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] is None and "chief" not in rec


def _seed_booting_turn(tid: str, meta: dict[str, object], log: str = "") -> None:
    turns = phone_chief.folder() / "turns"
    turns.mkdir(parents=True, exist_ok=True)
    (turns / f"{tid}.jsonl").write_text(log)
    (turns / f"{tid}.json").write_text(json.dumps(meta))
    with phone_chief._thread() as doc:
        doc["messages"] = [{"id": "dev1:m1", "kind": "you", "text": "hi", "at": 1, "turn": tid, "by": "dev1"}]
        doc["ids"] = ["dev1:m1"]


def _sleeper(*, leader: bool = True):
    import contextlib

    @contextlib.contextmanager
    def _run():
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=leader)
        try:
            yield p
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)
    return _run()


def test_kill_booting_real_process_identity_guards(srv, chief, monkeypatch):  # noqa: F811
    tid = "b" * 32
    # 1. Real session-leader process with matching birth is terminated by SIGTERM
    with _sleeper(leader=True) as p1:
        birth1 = phone_chief.auto.process_start(p1.pid)
        assert birth1
        _seed_booting_turn(tid, {"pid": p1.pid, "birth": birth1})
        with monkeypatch.context() as m:
            m.setattr(phone_chief, "_quick", lambda _cmd, **_kw: True)
            assert phone_chief.stop(only="dev1") == {"did": "stopped"}
        assert p1.wait(timeout=5) != 0 and phone_chief.worker() is None

    # 2. Wrong birth leaves a live process untouched and treats it as already exited (PID reuse)
    with _sleeper(leader=True) as p2:
        _seed_booting_turn(tid, {"pid": p2.pid, "birth": "wrong-birth"})
        assert phone_chief._kill_booting(tid) is True and p2.poll() is None

    # 3. Real process that is NOT a session/group leader returns False and stays alive
    with _sleeper(leader=False) as p3:
        birth3 = phone_chief.auto.process_start(p3.pid)
        assert birth3 and os.getpgid(p3.pid) != p3.pid
        _seed_booting_turn(tid, {"pid": p3.pid, "birth": birth3})
        with monkeypatch.context() as m:
            m.setattr(phone_chief, "_quick", lambda _cmd, **_kw: True)
            assert phone_chief.stop(only="dev1")["did"] == "failed" and p3.poll() is None and phone_chief.worker() == "dev1"

    # 4. Lookup returning None while process is still alive fails closed through stop(only="dev1"); dead pid succeeds
    with _sleeper(leader=True) as p4:
        birth4 = phone_chief.auto.process_start(p4.pid)
        _seed_booting_turn(tid, {"pid": p4.pid, "birth": birth4})
        with monkeypatch.context() as m:
            m.setattr(phone_chief, "_quick", lambda _cmd, **_kw: True)
            m.setattr(phone_chief.auto, "process_start", lambda _pid: None)
            assert phone_chief.stop(only="dev1")["did"] == "failed" and p4.poll() is None and phone_chief.worker() == "dev1"
    assert phone_chief._kill_booting(tid) is True  # now dead: pid_alive False -> True


def test_stop_turn_cancelled_and_failure_propagation(srv, chief, monkeypatch):  # noqa: F811
    tid = "a" * 32
    _seed_booting_turn(tid, {"pid": 424242})
    # Already cancelled in turn.active: no killpg, no second _quick("stop")
    (phone_chief.folder() / "turn.active").write_text(json.dumps({"turn": tid, "cancelled": True}))
    calls: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_alive", lambda _t, *_a: True)
        m.setattr(phone_chief, "_quick", lambda cmd, **_kw: calls.append(cmd) or True)
        assert phone_chief._stop_turn(tid) is True and calls == []
    (phone_chief.folder() / "turn.active").unlink()

    # Missing birth metadata: never calls killpg, stop() fails and keeps worker retryable
    killed: list[int] = []
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_alive", lambda _t, *_a: True)
        m.setattr(phone_chief, "_quick", lambda _cmd, **_kw: True)
        m.setattr(phone_chief.os, "killpg", lambda pid, _sig: killed.append(pid))
        assert phone_chief.stop(only="dev1")["did"] == "failed" and killed == [] and phone_chief.worker() == "dev1"

    # PermissionError on killpg: stop() fails and keeps worker retryable
    _seed_booting_turn(tid, {"pid": 424242, "birth": "b1"})
    with monkeypatch.context() as m:
        def deny(_pid, _sig):
            raise PermissionError("denied")

        m.setattr(phone_chief, "_alive", lambda _t, *_a: True)
        m.setattr(phone_chief, "_quick", lambda _cmd, **_kw: True)
        m.setattr(phone_chief.auto, "process_start", lambda _pid: "b1")
        m.setattr(phone_chief.os, "getpgid", lambda pid: pid)
        m.setattr(phone_chief.os, "killpg", deny)
        assert phone_chief.stop(only="dev1")["did"] == "failed" and phone_chief.worker() == "dev1"

    # Raced past boot (_events non-empty) and second _quick("stop") fails: stop() fails and keeps worker retryable
    _seed_booting_turn(tid, {"pid": 424242, "birth": "b1"}, json.dumps({"e": "start", "engine": "claude", "model": "x"}) + "\n")
    quick_results = iter([True, False])
    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_alive", lambda _t, *_a: True)
        m.setattr(phone_chief, "_quick", lambda _cmd, **_kw: next(quick_results))
        assert phone_chief.stop(only="dev1")["did"] == "failed" and phone_chief.worker() == "dev1"


def test_reopen_clears_retirement_attention_and_head_and_emits_outbox(srv, chief, home):  # noqa: F811
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    with decisions.book() as recs:
        recs[0]["attention"] = {"sent": 100}
        recs[0]["answered_head"] = "deadbeef"
    assert send(srv, lost, listed(srv, lost)[0], "Only the lint job").code == 200
    assert rec_of(q["id"]).get("retired") is True
    phone_api.revoke(device_of(lost))
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] is None and "retired" not in rec and "answered_head" not in rec and "chief" not in rec
    assert rec["attention"] is None and rec.get("attention_gen") == 1
    box = [json.loads(line) for line in (home / "outbox.jsonl").read_text().splitlines()]
    reopens = [e for e in box if e.get("record") == q["id"] and "reopen" in e]
    assert len(reopens) == 1 and reopens[0]["revoked"] is True and reopens[0]["question"] == q["question"]
    # Answering the reopened question again retires it anew on the outbox
    assert send(srv, kept, listed(srv, kept)[0], "Second answer").code == 200
    box2 = [json.loads(line) for line in (home / "outbox.jsonl").read_text().splitlines()]
    retires = [e for e in box2 if e.get("resolve_record") == q["id"]]
    assert [e["answered"] for e in retires] == ["Only the lint job", "Second answer"]


def test_manual_stop_racing_before_let_go_still_reopens_revoked_untaken_answer(srv, chief):  # noqa: F811
    _stall_before_text(chief)
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    phone_api.revoke(device_of(lost))
    # Another paired phone taps Stop before _let_go() runs
    assert call(srv, "POST", "/v1/chief/stop", {}, token=kept).code == 200
    settled(srv, kept, "failed")
    assert phone_api._let_go()
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] is None and "chief" not in rec


def test_manual_stop_just_before_revoke_still_reopens_untaken_answer(srv, chief):  # noqa: F811
    _stall_before_text(chief)
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    assert call(srv, "POST", "/v1/chief/stop", {}, token=kept).code == 200
    phone_api.revoke(device_of(lost))
    settled(srv, kept, "failed")
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] is None and "chief" not in rec


def test_direct_send_and_decide_paused_in_tidied_are_refused_after_revoke(srv, chief, monkeypatch):  # noqa: F811
    # 1. Direct send paused in _tidied() while revoke runs -> 401 and no turn starts
    token = paired(srv, "Lost")
    dev = device_of(token)
    real_tidied = phone_chief._tidied

    def revoke_during_tidied(*a, **kw):
        real_tidied(*a, **kw)
        assert phone_api.main(["revoke", dev]) == 0

    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_tidied", revoke_during_tidied)
        r = say(srv, token, "hello after revoke", "msg-paused-1")
    assert r.code == 401 and heard(chief) == [] and phone_chief.worker() is None

    # 2. Direct decide(allow=True) paused in _tidied() while revoke runs -> 401 and approval not executed
    token2, kept = paired(srv, "Lost2"), paired(srv, "Kept")
    dev2 = device_of(token2)
    say(srv, token2, "add a task", "msg-ask-1")
    m_asked = settled(srv, token2)
    aid = m_asked["reply"]["approvals"][0]["id"]
    before_heard = len(heard(chief))

    def revoke2_during_tidied(*a, **kw):
        real_tidied(*a, **kw)
        assert phone_api.main(["revoke", dev2]) == 0

    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_tidied", revoke2_during_tidied)
        r2 = decide(srv, token2, "approve-paused-1", m_asked["id"], [aid], True)
    assert r2.code == 401 and len(heard(chief)) == before_heard and messages(srv, kept)[-1].get("decided") is None

    # 3. Direct clear paused in _tidied() while revoke runs -> 401 and existing thread preserved
    token3 = paired(srv, "Lost3")
    dev3 = device_of(token3)
    before_msgs = messages(srv, kept)

    def revoke3_during_tidied(*a, **kw):
        real_tidied(*a, **kw)
        assert phone_api.main(["revoke", dev3]) == 0

    with monkeypatch.context() as m:
        m.setattr(phone_chief, "_tidied", revoke3_during_tidied)
        r3 = call(srv, "POST", "/v1/chief/clear", {}, token=token3)
    assert r3.code == 401 and messages(srv, kept) == before_msgs


def test_revoked_reopen_sanitizes_custom_kind_populates_ws_and_retries_outbox_failure(srv, chief, home, monkeypatch):  # noqa: F811
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    with decisions.book() as recs:
        recs[0]["workspaces"] = [{"workspace": "ws-alpha"}]
    assert send(srv, lost, listed(srv, lost)[0], "Only the lint job").code == 200
    # Simulate a custom lifecycle step kind on the waiting record to verify emit_revoked_reopen never leaks it
    with decisions.book() as recs:
        orig_kind = recs[0]["kind"]
        recs[0]["kind"] = "acme-canary-signoff"
    phone_api.revoke(device_of(lost))
    # 1. Outbox append failure keeps chief.state == "waiting" so relay retries cleanly
    with monkeypatch.context() as m:
        m.setattr(decisions, "_emit_outbox", lambda _ev: False)
        with pytest.raises(OSError, match="revoked reopen"):
            phone_chief.relay(phone_api._paired_lock)
    assert rec_of(q["id"])["chief"] == {"state": "waiting"} and rec_of(q["id"])["answer"] == "Only the lint job"
    # 2. Recovery emits reopen inside decisions.book() with sanitized ping_kind="custom", ws=["ws-alpha"], no delivery
    lock_held_at_emit: list[bool] = []
    real_emit = decisions._emit_outbox

    def checked_emit(ev):
        import fcntl
        with open(home / "decisions.lock", "a+") as lf:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lf, fcntl.LOCK_UN)
                lock_held_at_emit.append(False)
            except BlockingIOError:
                lock_held_at_emit.append(True)
        return real_emit(ev)

    with monkeypatch.context() as m:
        m.setattr(decisions, "_emit_outbox", checked_emit)
        phone_chief.relay(phone_api._paired_lock)
    assert lock_held_at_emit == [True]
    box = [json.loads(line) for line in (home / "outbox.jsonl").read_text().splitlines()]
    reopens = [e for e in box if e.get("record") == q["id"] and "reopen" in e]
    assert len(reopens) == 1
    assert reopens[0]["ping_kind"] == "custom" and reopens[0]["ws"] == ["ws-alpha"] and "delivery" not in reopens[0]
    # Restore original phone-allowed kind so the replacement phone answer lands after the reopen event in outbox.jsonl
    with decisions.book() as recs:
        recs[0]["kind"] = orig_kind
    assert send(srv, kept, listed(srv, kept)[0], "Retry cleanly").code == 200
    box_after = [json.loads(line) for line in (home / "outbox.jsonl").read_text().splitlines()]
    kinds = [("reopen" if "reopen" in e else "resolve", e.get("answered")) for e in box_after if q["id"] in (e.get("record"), e.get("resolve_record"))]
    assert kinds == [("resolve", "Only the lint job"), ("reopen", None), ("resolve", "Retry cleanly")]


@pytest.mark.parametrize("order", ["stop_revoke_clear", "stop_clear_revoke"])
def test_stop_revoke_and_clear_in_either_order_still_reopens_untaken_answer(srv, chief, order):  # noqa: F811
    _stall_before_text(chief)
    q, lost, kept = ask(), paired(srv, "Lost"), paired(srv, "Kept")
    send(srv, lost, listed(srv, lost)[0], "please wait")
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "running")
    assert call(srv, "POST", "/v1/chief/stop", {}, token=kept).code == 200
    settled(srv, kept, "failed")
    if order == "stop_revoke_clear":
        phone_api.revoke(device_of(lost))
        assert call(srv, "POST", "/v1/chief/clear", {}, token=kept).code == 200
    else:
        assert call(srv, "POST", "/v1/chief/clear", {}, token=kept).code == 200
        phone_api.revoke(device_of(lost))
    phone_chief.relay(phone_api._paired_lock)
    rec = rec_of(q["id"])
    assert rec["answer"] is None and "chief" not in rec


def test_revoking_untaken_failed_answer_reopens_immediately_and_unblocks_next(srv, chief):  # noqa: F811
    q1 = ask(question="First job failed. Run it again?", key="@t:1")
    q2 = ask(question="Second job failed. Run it again?", key="@t:2")
    lost, kept = paired(srv, "Lost"), paired(srv, "Kept")
    shown = {q["id"]: q for q in listed(srv, lost)}
    assert send(srv, lost, shown[q1["id"]], "Only the lint job").code == 200
    assert send(srv, kept, shown[q2["id"]], "Run unit tests").code == 200
    (chief / "limit").touch()
    phone_chief.relay(phone_api._paired_lock)
    settled(srv, kept, "failed")
    msg = phone_chief._load(phone_chief.folder() / "thread.json")["messages"][-1]
    assert msg["reply"]["state"] == "failed" and msg["reply"]["took"] is False and not msg.get("stopped")
    before_heard = len(heard(chief))
    unlimited(chief)
    # While the authoring phone is still paired, the untaken failure stays in retry backoff.
    phone_chief.relay(phone_api._paired_lock)
    assert not decisions.is_open(rec_of(q1["id"])) and rec_of(q1["id"])["chief"] == {"state": "waiting"}
    assert rec_of(q2["id"])["chief"] == {"state": "waiting"} and len(heard(chief)) == before_heard
    # Once revoked, relay reopens rec1 immediately instead of waiting out the backoff, unblocking rec2.
    phone_api.revoke(device_of(lost))
    phone_chief.relay(phone_api._paired_lock)
    rec1 = rec_of(q1["id"])
    assert decisions.is_open(rec1) and rec1["answer"] is None and "chief" not in rec1
    assert [q["id"] for q in listed(srv, kept)] == [q1["id"]]
    assert len(heard(chief)) == before_heard
    relayed(q2)
    assert settled(srv, kept)["text"] == "Run unit tests" and rec_of(q2["id"])["chief"] == {"state": "sent"}
    assert len(heard(chief)) == before_heard + 1 and "Run unit tests" in heard(chief)[-1][0]
