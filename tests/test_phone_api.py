"""The phone server (phone_api.py) and what it lets a phone answer (phone_answers.py): a real server on 127.0.0.1, a throwaway home."""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

import dash
import decisions
import diag
import greenlight
import microtick
import phone_answers
import phone_api

ACTS = [{"id": "tell", "label": "Retry it", "say": "Run the job again.", "does": "Tells the agent to run it again"},
        {"id": "leave", "label": "Leave it", "say": "", "does": "Nothing happens"}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(microtick, "enqueue", lambda *a, **k: None)
    (tmp_path / "config.json").write_text(json.dumps({"phone": {"enabled": True}}))
    return tmp_path


@pytest.fixture
def srv(home):
    s = phone_api.Server(0)
    threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True).start()
    yield s
    s.stopped.set()
    s.shutdown()
    s.server_close()


def ask(kind="agent-stuck", question="The job failed. Run it again?", acts=ACTS, key="@t:1"):
    """One open question, as greenlight.ping records it."""
    with decisions.book() as recs:
        rec = decisions.record(f"{question}\nOptions: {' | '.join(a['label'] for a in acts)}", "ping", key, [], kind)
        rec |= {"id": f"{len(recs) + 0xabc:x}-1", "shown": [a["label"] for a in acts], "acts": acts}
        recs.append(rec)
    return rec


def call(srv, method, path, body=None, token=None, headers=None, raw=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    try:
        c.request(method, path, raw if raw is not None else json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read()
        return SimpleNamespace(code=r.status, doc=json.loads(data) if data else {}, etag=r.headers.get("ETag"))
    finally:
        c.close()


def paired(srv, name="Test phone"):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": name})
    assert r.code == 200
    assert phone_api.allow(r.doc["device"])
    return r.doc["token"]


def listed(srv, token):
    return call(srv, "GET", "/v1/questions", token=token).doc["questions"]


def send(srv, token, q, text):
    return call(srv, "POST", f"/v1/questions/{q['id']}/answer", {"seen": q["seen"], "answer": text}, token)


def rec_of(rid):
    return next(r for r in decisions.load() if r["id"] == rid)


# ---- pairing

def test_pair_draws_a_qr_code_when_qrencode_is_there(monkeypatch, home, tmp_path, capfd):
    monkeypatch.setattr(phone_api, "check", lambda: {"enabled": True, "listening": True, "funnel": False, "url": "https://h.ts.net:8443", "next": ""})
    monkeypatch.setattr(phone_api, "owner", lambda: "me@example.com")
    tool = tmp_path / "bin" / "qrencode"
    tool.parent.mkdir()
    tool.write_text('#!/bin/sh\necho "args: $*"; echo "qr of: $(cat)"\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:/usr/bin:/bin")
    monkeypatch.setattr(phone_api.sys.stdout, "isatty", lambda: True, raising=False)
    assert phone_api.pair(None) == 0
    out = capfd.readouterr().out
    link = next(x.strip() for x in out.splitlines() if x.startswith("  greenlight://"))
    assert f"qr of: {link}\n" in out and "args: -t ANSIUTF8\n" in out


def test_a_code_pairs_one_phone_once(srv, home):
    code = phone_api.new_code()
    first = call(srv, "POST", "/v1/pair", {"code": f"{code[:5]}-{code[5:]}".lower(), "name": "A"})
    assert first.code == 200 and first.doc["api"] == phone_api.API
    assert call(srv, "POST", "/v1/pair", {"code": code, "name": "B"}).code == 403
    saved = (home / "phone.json").read_text()
    assert first.doc["token"] not in saved and code not in saved
    assert (home / "phone.json").stat().st_mode & 0o777 == 0o600
    waiting = call(srv, "GET", "/v1/host", token=first.doc["token"])
    assert (waiting.code, waiting.doc["error"]) == (403, "unconfirmed")
    assert phone_api.allow(first.doc["device"])
    assert call(srv, "GET", "/v1/host", token=first.doc["token"]).code == 200


def test_an_old_or_replaced_code_is_refused(srv):
    old = phone_api.new_code(now=time.time() - phone_api.CODE_SECS - 1)
    assert call(srv, "POST", "/v1/pair", {"code": old}).code == 403
    replaced = phone_api.new_code()
    phone_api.new_code()
    assert call(srv, "POST", "/v1/pair", {"code": replaced}).code == 403


def test_guessing_codes_is_cut_off(srv):
    code = phone_api.new_code()
    with ThreadPoolExecutor(16) as pool:
        codes = list(pool.map(lambda i: call(srv, "POST", "/v1/pair", {"code": f"wrong{i}"}).code, range(16)))
    assert codes.count(403) == 10 and codes.count(429) == 6
    assert call(srv, "POST", "/v1/pair", {"code": code}).code == 429


def test_corrupt_phone_store_and_nan_expiry(home):
    code = phone_api.new_code()
    doc = json.loads((home / "phone.json").read_text())
    doc["code"]["until"] = "NaN"
    (home / "phone.json").write_text(json.dumps(doc))
    assert phone_api.redeem(code, "A") is None
    (home / "phone.json").write_text(json.dumps({"devices": None}))
    assert phone_api.main(["devices"]) == 2


def test_a_revoked_phone_is_refused_at_once(srv):
    q = ask()
    a, b = paired(srv, "A"), paired(srv, "B")
    shown = listed(srv, a)[0]
    with phone_api._devices() as doc:
        first = next(d["id"] for d in doc["devices"] if d["name"] == "A")
    assert phone_api.revoke(first) and not phone_api.revoke(first)
    r = send(srv, a, shown, "Retry it")
    assert (r.code, r.doc["error"]) == (401, "unpaired")
    assert rec_of(q["id"])["answer"] is None
    assert call(srv, "GET", "/v1/host", token=b).code == 200
    assert call(srv, "DELETE", "/v1/device", token=b).code == 200  # a phone can unpair itself
    assert call(srv, "GET", "/v1/host", token=b).code == 401


def device(name="Test phone"):
    with phone_api._devices() as doc:
        return next((d for d in doc["devices"] if d["name"] == name), None)


def aged(**secs):
    """Every phone's times moved back."""
    f = Path(os.environ["GREENLIGHT_HOME"]) / "phone.json"
    doc = json.loads(f.read_text())
    for d in doc["devices"]:
        for k, s in secs.items():
            d[k] = int(time.time()) - s
    f.write_text(json.dumps(doc))


def test_a_phone_nobody_allowed_can_do_nothing_and_goes(srv, monkeypatch):
    q = ask()
    asked = []
    srv.confirm = lambda *a: asked.append(a)
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "Evil\n\u202ephone"})
    assert sorted(r.doc) == ["api", "device", "name", "token"]
    end = time.monotonic() + 5
    while not asked and time.monotonic() < end:
        time.sleep(0.01)
    assert asked == [(r.doc["device"], "Evil phone")]
    for method, path, body in (("GET", "/v1/questions", None), ("GET", "/v1/loft", None), ("GET", "/v1/runway", None),
                               ("GET", "/v1/host", None), ("DELETE", "/v1/host", None),
                               ("GET", "/v1/away", None), ("POST", "/v1/away", {"enabled": False}),
                               ("POST", "/v1/device/push", {"token": "ab" * 32, "topic": "com.example.app", "sandbox": True}),
                               ("POST", f"/v1/questions/{q['id']}/answer", {"seen": "x", "answer": "Retry it"})):
        got = call(srv, method, path, body, r.doc["token"])
        assert (got.code, got.doc["error"]) == (403, "unconfirmed"), path
    aged(paired=phone_api.CODE_SECS + 5)
    assert not phone_api.allow(r.doc["device"]) and call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 401


@pytest.mark.parametrize("says,rc,code", [("Allow", 0, 200), ("Allow", 1, 403), ("Don\u2019t Allow", 0, 401), ("late", 0, 403), ("", 1, 403)])
def test_the_dialog_on_the_mac_decides(srv, monkeypatch, says, rc, code):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})
    seen = []
    with monkeypatch.context() as m:
        m.setattr(phone_api.subprocess, "run", lambda argv, **k: seen.append(argv) or SimpleNamespace(stdout=says + "\n", returncode=rc))
        phone_api._ask_here(r.doc["device"], '" & (do shell script "id") & "')
    assert '(do shell script "id")' in seen[0][-1] and not any("do shell" in a for a in seen[0][:-1])  # its name is an argument, never script
    assert call(srv, "GET", "/v1/host", token=r.doc["token"]).code == code


@pytest.mark.parametrize("err", [subprocess.TimeoutExpired("osascript", 560), OSError()])
def test_a_dialog_that_fails_leaves_the_phone_waiting(srv, monkeypatch, err):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})

    def fail(*a, **k):
        raise err
    with monkeypatch.context() as m:
        m.setattr(phone_api.subprocess, "run", fail)
        phone_api._ask_here(r.doc["device"], "A")
    assert call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 403 and phone_api.allow(r.doc["device"])


def test_a_waiting_phone_can_take_itself_off(srv):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})
    assert call(srv, "DELETE", "/v1/device", token=r.doc["token"]).code == 200 and device("A") is None
    assert not phone_api.allow(r.doc["device"]) and call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 401


def test_a_late_no_leaves_a_phone_allowed_meanwhile(srv, monkeypatch):
    token = paired(srv)
    with monkeypatch.context() as m:
        m.setattr(phone_api.subprocess, "run", lambda argv, **k: SimpleNamespace(stdout="Don\u2019t Allow\n", returncode=0))
        phone_api._ask_here(device()["id"], "A")
    assert call(srv, "GET", "/v1/host", token=token).code == 200


def test_pairing_again_asks_nobody_only_for_a_phone_already_in(srv):
    old = paired(srv)
    was = device()["id"]
    asked = []
    srv.confirm = lambda *a: asked.append(a)
    again = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"}, old)
    assert call(srv, "GET", "/v1/host", token=again.doc["token"]).code == 200 and call(srv, "GET", "/v1/host", token=old).code == 200
    assert call(srv, "POST", "/v1/pair", {"code": "wrong"}, old).code == 403  # the code is still needed
    assert call(srv, "DELETE", "/v1/device", token=old).code == 200
    third = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"}, again.doc["token"])
    assert call(srv, "GET", "/v1/host", token=third.doc["token"]).code == 200 and not asked
    assert {was, again.doc["device"], third.doc["device"]} <= phone_api._paired()  # an answer given before still counts
    old = third.doc["token"]
    waiting = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "B"}).doc["token"]
    for held in (waiting, "made-up", ""):
        got = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "C"}, held)
        assert call(srv, "GET", "/v1/host", token=got.doc["token"]).code == 403, held
    aged(paired=phone_api.PAIRED_SECS + 60)
    got = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "D"}, old)
    assert call(srv, "GET", "/v1/host", token=got.doc["token"]).code == 403


def test_the_allow_command_lets_a_phone_in(srv, home, capsys):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})
    assert phone_api.main(["devices"]) == 0 and "not allowed yet" in capsys.readouterr().out
    assert phone_api.main(["allow", "nope"]) == 1 and phone_api.main(["allow", r.doc["device"]]) == 0
    assert call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 200


def test_a_turn_from_the_phone_lets_no_phone_in(srv, home, monkeypatch):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})
    monkeypatch.setenv(phone_api.phone_origin.ENV, "phone")
    for argv in (["allow", r.doc["device"]], ["pair"]):
        with pytest.raises(SystemExit, match="your Mac"):
            phone_api.main(argv)
    assert call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 403


def test_a_pairing_runs_out(srv):
    token = paired(srv)
    aged(paired=phone_api.PAIRED_SECS - 60, seen=phone_api.UNUSED_SECS - 60)
    assert call(srv, "GET", "/v1/host", token=token).code == 200
    assert time.time() - device()["seen"] < 60  # being used keeps it
    aged(paired=phone_api.PAIRED_SECS + 60)
    assert call(srv, "GET", "/v1/host", token=token).code == 401  # but not for ever
    token = paired(srv)
    aged(seen=phone_api.UNUSED_SECS + 60)
    assert call(srv, "GET", "/v1/host", token=token).code == 401 and device() is None


def test_a_phone_revoked_while_its_answer_is_on_the_way_is_refused(srv):
    q, token = ask(), paired(srv)
    body = json.dumps({"seen": listed(srv, token)[0]["seen"], "answer": "Retry it"}).encode()
    with socket.create_connection(srv.server_address, 10) as s:
        s.sendall(f"POST /v1/questions/{q['id']}/answer HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n".encode() + body[:5])
        time.sleep(0.3)  # it is past the first check, waiting for the rest
        assert phone_api.revoke(device()["id"])
        s.sendall(body[5:])
        assert s.recv(128).startswith(b"HTTP/1.1 401 ")
    assert rec_of(q["id"])["answer"] is None


def test_a_phone_revoked_while_its_message_is_on_the_way_is_refused(srv, monkeypatch):
    typed, token = [], paired(srv)
    monkeypatch.setattr(phone_api.phone_center, "tell", lambda *a: typed.append(a) or {"did": "sent"})
    body = json.dumps({"id": "message-1", "seen": None, "text": "Add a test"}).encode()
    with socket.create_connection(srv.server_address, 10) as s:
        s.sendall(f"POST /v1/center/0123456789abcdef/tell HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n".encode() + body[:5])
        time.sleep(0.3)  # it is past the first check, waiting for the rest
        assert phone_api.revoke(device()["id"])
        s.sendall(body[5:])
        assert s.recv(128).startswith(b"HTTP/1.1 401 ")
    assert not typed


# ---- what gets in

@pytest.fixture
def tailnet(monkeypatch):
    """This node's `tailscale status`, to change; whose it is isn't remembered between tests."""
    doc = {"Self": {"UserID": 7}, "User": {"7": {"LoginName": "Me@Example.com"}, "8": {"LoginName": "other@example.com"}}}
    monkeypatch.setattr(phone_api, "_tailscale_doc", lambda *a: doc)
    monkeypatch.setattr(phone_api, "_owner", (0.0, None))
    return doc


def test_only_the_owners_devices_get_in(srv, home, tailnet, monkeypatch):
    token = paired(srv)

    def code(login=None, **more):
        sent = {"X-Forwarded-For": "100.64.0.2"} | ({"Tailscale-User-Login": login} if login is not None else {}) | more
        got = call(srv, "GET", "/v1/host", token=token, headers=sent).code
        pair = call(srv, "POST", "/v1/pair", {"code": "wrong"}, headers=sent)
        assert (pair.code, pair.doc["error"]) == (403, "bad_code" if got == 200 else "refused")
        srv.tries = type(srv.tries)()
        return got
    assert code("me@example.com") == 200 and code("other@example.com") == code("") == code() == 403
    assert call(srv, "GET", "/v1/host", token=token, headers={"X-Forwarded-Proto": "https"}).code == 403  # forwarded, and nobody named
    assert call(srv, "GET", "/v1/host", token=token).code == 200  # made on this host
    monkeypatch.setattr(phone_api, "_owner", (0.0, None))
    tailnet["Self"]["Tags"] = ["tag:box"]
    assert phone_api.owner() is None and code("me@example.com") == code() == 403
    for said, me, other in (("ME@example.com", 200, 403), ("  ME@example.com  ", 200, 403), ("*", 200, 200), (" * ", 200, 200),
                            ("", 403, 403), ("   ", 403, 403), (["me@example.com"], 403, 403)):
        (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "owner": said}}))
        assert (code("me@example.com"), code("other@example.com")) == (me, other), said


@pytest.mark.parametrize("headers", [{"Tailscale-Funnel-Request": "?1"}, {"Origin": "https://example.com"}, {"Sec-Fetch-Site": "none"},
                                     {"Host": "example.com"}])
def test_the_internet_and_web_pages_are_refused(srv, headers):
    token = paired(srv)
    assert call(srv, "GET", "/v1/questions", token=token, headers=headers).code == 403
    assert call(srv, "POST", "/v1/pair", {"code": phone_api.new_code()}, headers=headers).code == 403


def test_a_tailnet_name_gets_in(srv):
    assert call(srv, "GET", "/v1/host", token=paired(srv), headers={"Host": "box.tail1234.ts.net:8443"}).code == 200


def test_bad_requests(srv):
    token, path = paired(srv), "/v1/questions/abc-1/answer"
    assert call(srv, "GET", "/v1/questions").code == 401
    assert call(srv, "GET", "/v1/questions", headers={"Authorization": "Basic x"}).code == 401
    assert call(srv, "GET", "/v1/nope", token=token).code == 404
    assert call(srv, "POST", "/v1/questions/../x/answer", {}, token).code == 404
    assert call(srv, "DELETE", "/v1/nope", token=token).code == 404
    assert call(srv, "POST", path, raw="x" * (phone_api.MAX_BODY + 1), token=token).code == 413
    assert call(srv, "POST", path, raw="[1]", token=token).code == 400
    assert call(srv, "POST", path, raw="{", token=token).code == 400
    assert call(srv, "POST", path, {"seen": "x", "answer": "  "}, token).code == 400
    assert call(srv, "POST", path, {"seen": "x", "answer": "y" * (phone_answers.MAX_TEXT + 1)}, token).code == 400
    assert call(srv, "POST", path, {"answer": "y"}, token).code == 400
    assert call(srv, "POST", path, {"seen": "x", "answer": "y"}, token).doc["did"] == "gone"


def test_ambiguous_http_framing_is_refused(srv):
    token = paired(srv)
    for raw in (
        f"POST /v1/questions/abc-1/answer HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        f"POST /v1/questions/abc-1/answer HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{{}}",
        f"GET /v1/host HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\nContent-Length: 2\r\n\r\n{{}}",
    ):
        with socket.create_connection(srv.server_address) as s:
            s.sendall(raw.encode())
            assert s.recv(128).startswith(b"HTTP/1.1 400 ")


def test_a_failure_says_nothing_about_the_host(srv, monkeypatch):
    token = paired(srv)
    monkeypatch.setattr(phone_answers, "questions", lambda: 1 / 0)
    r = call(srv, "GET", "/v1/questions", token=token)
    assert r.code == 500 and "division" not in json.dumps(r.doc)
    events = [e for e in diag.read(kinds=("phone",)) if e.get("op") == "request" and e.get("ok") is False]
    assert events and events[-1].get("err") == "ZeroDivisionError"
    assert "division" not in json.dumps(events[-1])


# ---- answering

def test_an_answer_is_recorded_and_clears_the_question_everywhere(srv, home):
    q, token, other = ask(), paired(srv), paired(srv)
    shown = listed(srv, token)[0]
    assert shown["question"] == q["question"] and [o["held"] for o in shown["options"]] == [None, None]
    r = send(srv, token, shown, "Retry it")
    assert (r.code, r.doc["did"]) == (200, "tick")
    rec = rec_of(q["id"])
    assert (rec["answer"], rec["answer_via"], rec["picked"]) == ("Retry it", "inbox", 0)
    assert listed(srv, other) == []
    assert any(json.loads(line).get("resolve_record") == q["id"] for line in (home / "outbox.jsonl").read_text().splitlines())


def test_two_phones_answer_at_once_and_one_wins(srv):
    q = ask()
    tokens = [paired(srv, str(i)) for i in range(6)]
    shown = listed(srv, tokens[0])[0]
    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda t: send(srv, t, shown, "Retry it").code, tokens))
    assert sorted(codes) == [200] + [409] * 5
    assert rec_of(q["id"])["answer"] == "Retry it"


def test_the_mac_and_a_phone_dont_both_win(srv):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    prefix = decisions.REPLY["inbox"]
    assert decisions.deliver(f'{prefix}{q["question"]}")\nRetry it')["did"] == "tick"
    r = send(srv, token, shown, "Retry it")
    assert (r.code, r.doc["did"]) == (409, "stale")
    # and in reverse: phone answers first, then Mac cannot win too; settle() clears device on reopen
    q2 = ask(question="Run the second job?", key="@t:2")
    shown2 = listed(srv, token)[0]
    assert send(srv, token, shown2, "Retry it").code == 200
    assert decisions.deliver(f'{prefix}{q2["question"]}")\nRetry it')["did"] == "stale"
    with decisions.book() as recs:
        rec = next(r for r in recs if r["id"] == q2["id"])
        decisions.settle(rec, "Leave it", "inbox", now=False)
        assert "device" not in rec


def test_phone_reply_tracks_the_open_occurrence(srv):
    q, token = ask(), paired(srv)
    original = shown = listed(srv, token)[0]
    text = q["question"] + "\nOptions: Retry it | Leave it"
    assert decisions.match_ping(text, q["key"], kind=q["kind"])["open"]
    assert decisions.asked(text, key=q["key"], kind=q["kind"], extra={"deadline": {"at": 123}}) == q["id"]
    assert listed(srv, token)[0]["seen"] == shown["seen"]
    assert send(srv, token, shown, "Retry it").code == 200
    with decisions.book() as recs:
        decisions.undo_answer(recs[0])
    for action in ("undo", "situation", "manual", "manual"):
        if action != "undo":
            decisions.resolve(q["key"], "done")
            if action == "situation":
                assert decisions.match_ping(text, q["key"], kind=q["kind"])["reopened"]
            else:
                assert decisions.reopen_record(q["id"])["ok"]
        stale = send(srv, token, shown, "Retry it")
        assert (stale.code, stale.doc["did"]) == (409, "changed")
        shown = listed(srv, token)[0]
        assert shown["id"] == q["id"]
    first = send(srv, token, shown, "Retry it")
    assert first.code == 200
    stale = send(srv, token, original, "Retry it")
    assert (stale.code, stale.doc["did"]) == (409, "stale")
    with decisions.book() as recs:
        recs[0]["goal"] = "backfilled after settlement"
    assert send(srv, token, shown, "Retry it").doc == first.doc


def test_phone_reply_upgrade_compatibility(srv):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    rec = rec_of(q["id"])
    assert "answer_gen" not in rec
    pre_upgrade_fields = tuple(f for f in phone_answers.SEEN_FIELDS if f != "answer_gen")
    pre_upgrade_raw = json.dumps({f: rec.get(f) for f in pre_upgrade_fields}, sort_keys=True, separators=(",", ":"))
    pre_upgrade_seen = hashlib.sha256(pre_upgrade_raw.encode()).hexdigest()[:32]
    assert pre_upgrade_seen != shown["seen"]
    rejected = send(srv, token, {**shown, "seen": pre_upgrade_seen}, "Retry it")
    assert (rejected.code, rejected.doc["did"]) == (409, "changed")
    assert decisions.is_open(rec_of(q["id"]))
    first = send(srv, token, shown, "Retry it")
    assert first.code == 200
    with decisions.book() as recs:
        assert recs[0].pop("answer_seen", None) == shown["seen"]
    retried = send(srv, token, shown, "Retry it")
    assert (retried.code, retried.doc) == (200, first.doc)
    assert send(srv, token, shown, "Leave it").code == 409


def test_a_retry_gets_the_first_result_and_runs_once(srv):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    first = send(srv, token, shown, "Retry it")
    at = rec_of(q["id"])["answered_ns"]
    again = send(srv, token, shown, "Retry it")
    assert (first.code, first.doc) == (again.code, again.doc) and rec_of(q["id"])["answered_ns"] == at
    assert send(srv, token, shown, "Leave it").code == 409


@pytest.mark.parametrize("field,val", [
    ("sha", "f" * 40),
    ("workspaces", [{"step": "ci_green"}]),
    ("loop_snapshot", {"attempt": 2}),
    ("user_reopened", True),
])
def test_a_changed_question_is_refused(srv, field, val):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    with decisions.book() as recs:
        recs[-1][field] = val
    r = send(srv, token, shown, "Retry it")
    assert (r.code, r.doc["did"]) == (409, "changed")
    assert rec_of(q["id"])["answer"] is None


def test_a_connection_lost_mid_answer_records_nothing_and_one_lost_after_it_is_safe_to_retry(srv):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    body = json.dumps({"seen": shown["seen"], "answer": "Retry it"}).encode()
    head = (f"POST /v1/questions/{q['id']}/answer HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n").encode()
    with socket.create_connection(srv.server_address) as s:
        s.sendall(head + body[:-5])
    time.sleep(0.2)
    assert rec_of(q["id"])["answer"] is None
    with socket.create_connection(srv.server_address) as s:
        s.sendall(head + body)  # gone before the reply
    deadline = time.time() + 5
    while rec_of(q["id"])["answer"] is None and time.time() < deadline:
        time.sleep(0.02)
    assert rec_of(q["id"])["answer"] == "Retry it"
    assert send(srv, token, shown, "Retry it").code == 200


def test_a_restarted_server_knows_the_phone_and_the_answer(srv):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    assert send(srv, token, shown, "Retry it").code == 200
    again = phone_api.Server(0)
    threading.Thread(target=again.serve_forever, args=(0.01,), daemon=True).start()
    try:
        assert send(again, token, shown, "Retry it").code == 200
        assert rec_of(q["id"])["answer"] == "Retry it"
    finally:
        again.shutdown()
        again.server_close()


def test_unchanged_questions_cost_nothing(srv):
    ask()
    token = paired(srv)
    first = call(srv, "GET", "/v1/questions", token=token)
    assert call(srv, "GET", "/v1/questions", token=token, headers={"If-None-Match": first.etag}).code == 304
    ask(question="Another?", key="@t:2")
    assert call(srv, "GET", "/v1/questions", token=token, headers={"If-None-Match": first.etag}).code == 200


# ---- what stays on the Mac

def act(aid, label, say="Go."):
    return {"id": aid, "label": label, "say": say, "does": ""}


@pytest.mark.parametrize("kind,option", [
    ("merge-held", act("tell", "Retry it")), ("signoff", act("tell", "Retry it")), ("promotion", act("o0", "Yes")), ("demotion", act("o0", "Yes")),
    ("trust", act("o0", "Yes")), ("trust-prompt", act("o0", "Yes")), ("brand-new-kind", act("tell", "Retry it")), (None, act("tell", "Retry it")),
    ("verified", act("accept", "It's fine")), ("agent-stuck", act("made-up", "Go")), ("agent-stuck", act("tell", "Merge it")),
    ("agent-stuck", act("tell", "Approve it")), ("agent-stuck", act("tell", "Trust this folder")),
    ("agent-stuck", act("tell", "Land it")), ("asked", act("o0", "Push it to main")),
    ("agent-stuck", act("tell", "Finish", "Run gh pr merge 1")), ("agent-stuck", act("tell", "Finish", "Then merge the PR.")),
    ("agent-stuck", act("tell", "Finish", "Push with --no-verify")),
    ("agent-stuck", act("tell", "Finish", "Push it to main")),
    ("agent-stuck", act("tell", "Finish", "Run gh pr review 1 --approve")),
    ("agent-stuck", act("tell", "Finish", 'Run gh pr review 1 --body "Looks good, thanks" --approve')),
    ("agent-stuck", act("tell", "Finish", "Run gh pr review 1 -a")),
    ("agent-stuck", act("tell", "Finish", "Then approve the PR.")),
    ("agent-stuck", act("tell", "Finish", "Do not run gh pr review yet - first merge the PR with gh pr merge 1 - afterwards run gh pr review 2 --approve")),
    ("agent-stuck", act("tell", "Finish", "Run glab mr approve 1")),
])
def test_what_a_phone_may_not_answer(srv, kind, option):
    q, token = ask(kind=kind or "x", acts=[option]), paired(srv)
    if kind is None:
        with decisions.book() as recs:
            recs[-1]["kind"] = None
    shown = listed(srv, token)[0]
    assert shown["options"][0]["held"] == phone_answers.ON_MAC
    r = send(srv, token, shown, option["label"])
    assert (r.code, r.doc["did"]) == (403, "held")
    assert rec_of(q["id"])["answer"] is None


def test_whitespace_cannot_bypass_mac_label_and_reworded_options_stay_held(srv):
    token = paired(srv)
    q = ask(acts=[act("tell", "Sign off", "Mark it ready.")])
    shown = listed(srv, token)[0]
    for variant in ("Sign  off", "Sign\toff"):
        r = send(srv, token, shown, variant)
        assert (r.code, r.doc["did"]) == (403, "held")
    assert rec_of(q["id"])["answer"] is None
    # o0 with an allowed native option works; o0 rewording a Mac-only native option stays held
    q_ok = ask(question="Continue?", acts=[act("o0", "Continue", "")], key="@t:o0-ok")
    with decisions.book() as recs:
        recs[-1]["options"] = ["Continue"]
    shown_ok = next(x for x in listed(srv, token) if x["id"] == q_ok["id"])
    assert send(srv, token, shown_ok, "Continue").code == 200
    q_reword = ask(question="Ship?", acts=[act("o0", "Ship it", "")], key="@t:o0-hold")
    with decisions.book() as recs:
        recs[-1]["options"] = ["Merge it"]
    shown_reword = next(x for x in listed(srv, token) if x["id"] == q_reword["id"])
    assert shown_reword["options"][0]["held"] == phone_answers.ON_MAC
    assert send(srv, token, shown_reword, "Ship it").code == 403


def test_merge_step_stays_on_mac(srv):
    token = paired(srv)
    q_merge = ask(kind="agent-stuck", question="Continue merge?", acts=[act("o0", "Continue", "")], key="@t:merge")
    q_multi = ask(kind="asked", question="Multi?", acts=[act("tell", "Go", "Proceed.")], key="@t:multi")
    with decisions.book() as recs:
        next(r for r in recs if r["id"] == q_merge["id"])["step"] = "merge"
        next(r for r in recs if r["id"] == q_multi["id"])["workspaces"] = [{"step": "merge"}]
    for q in (q_merge, q_multi):
        shown = next(x for x in listed(srv, token) if x["id"] == q["id"])
        assert shown["options"][0]["held"] == phone_answers.ON_MAC
        assert send(srv, token, shown, shown["options"][0]["label"]).code == 403
        assert rec_of(q["id"])["answer"] is None


def test_an_answer_chief_must_act_on_is_held_for_now(srv, monkeypatch):
    """What Chief may act on goes to Chief (below). A question about money never does, however the answer would be carried out."""
    q, token = ask(question="Pay $10 for more runs, or try the job again?"), paired(srv)
    shown = listed(srv, token)[0]
    assert shown["typed_held"] == phone_answers.NEEDS_CHIEF
    assert phone_answers.NEEDS_CHIEF != phone_answers.ON_MAC
    assert send(srv, token, shown, "Do something else").code == 403
    assert send(srv, token, shown, "Do something else").doc["why"] == phone_answers.NEEDS_CHIEF
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)
    assert send(srv, token, shown, "Retry it").doc["why"] == phone_answers.NEEDS_CHIEF
    assert rec_of(q["id"])["answer"] is None
    # If orchestrator flips off between held() and land(), refuse without settling
    flips = iter([True, False])
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: next(flips, False))
    r_race = send(srv, token, shown, "Retry it")
    assert (r_race.code, r_race.doc["did"]) == (403, "held") and rec_of(q["id"])["answer"] is None
    assert "chief" not in rec_of(q["id"])
    assert r_race.doc["why"] == phone_answers.NEEDS_CHIEF
    # Nor when it's back on by the time land() asks again: no tick was promised this answer
    flips = iter([True, False])
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: next(flips, True))
    again = send(srv, token, shown, "Retry it")
    assert (again.code, again.doc["did"]) == (403, "held") and rec_of(q["id"])["answer"] is None
    assert again.doc["why"] == phone_answers.NEEDS_CHIEF


def test_an_answer_chief_must_act_on_is_recorded_for_chief(srv, monkeypatch):
    token = paired(srv)

    def asked(n):
        q = ask(key=f"@t:{n}", question=f"The nightly job {n} failed three times. Run it again?")
        return q, next(s for s in listed(srv, token) if s["id"] == q["id"])

    def for_chief(q, r, answer):
        assert (r.code, r.doc["did"]) == (200, "chief")
        assert rec_of(q["id"])["chief"] == {"state": "waiting"} and rec_of(q["id"])["answer"] == answer
    q, shown = asked(1)
    assert shown["typed_held"] is None
    for_chief(q, send(srv, token, shown, "Do something else"), "Do something else")
    q, shown = asked(2)
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)
    for_chief(q, send(srv, token, shown, "Retry it"), "Retry it")
    # If orchestrator flips off between held() and land(), no tick would carry it out, so Chief does
    q, shown = asked(3)
    flips = iter([True, False])
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: next(flips, False))
    for_chief(q, send(srv, token, shown, "Retry it"), "Retry it")
    # Answering while enabled, then retrying after orchestrator is disabled, still returns the 200 tick result
    q, shown = asked(4)
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    first = send(srv, token, shown, "Retry it")
    assert (first.code, first.doc["did"]) == (200, "tick")
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)
    retry = send(srv, token, shown, "Retry it")
    assert (retry.code, retry.doc) == (first.code, first.doc)
    assert "chief" not in rec_of(q["id"])


# ---- off by default, and setup

def test_it_is_off_until_config_says_so(home, capsys):
    (home / "config.json").write_text("{}")
    assert phone_api.main(["serve"]) == 2 and phone_api.main(["serve", "--service"]) == 0
    assert phone_api.main(["install"]) == 2 and phone_api.main(["pair"]) == 2 and phone_api.main(["check"]) == 1
    (home / "config.json").write_text('{"phone": {"enabled": "yes", "port": 0}}')
    assert phone_api.main(["check"]) == 2
    assert "Turn it on" in capsys.readouterr().out


def test_check_names_the_next_step(home, srv, monkeypatch, capsys):
    port = srv.server_address[1]
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "port": port}}))
    web = {"Web": {"box.tail1.ts.net:8443": {"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}"}}},
                   "box.tail1.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:1"}}}}}
    served = {"doc": {}}
    monkeypatch.setattr(phone_api, "_tailscale_doc", lambda *a: served["doc"])
    monkeypatch.setattr(phone_api, "_owner", (0.0, None))
    assert phone_api.check()["next"].startswith("Give it an address")
    served["doc"] = {
        "Web": {
            "a.tail1.ts.net:8443": {"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}"}}},
            "b.tail1.ts.net:443": {"Handlers": {"/": {"Proxy": f"http://localhost:{port}"}}},
        },
        "AllowFunnel": {"b.tail1.ts.net:443": True},
    }
    assert "Funnel" in phone_api.check()["next"] and phone_api.main(["pair"]) == 2
    served["doc"] = web
    assert "owner" in phone_api.check()["next"] and phone_api.main(["check"]) != 0
    capsys.readouterr()
    tagged = {"Self": {"UserID": 7, "Tags": ["tag:box"]}, "User": {"7": {"LoginName": "me@example.com"}}}
    for doc, args in ((web, []), (web, ["--url", "https://box.tail1.ts.net:8443"]), ({}, ["--url", "https://other.example.com"])):
        served["doc"] = doc | tagged  # no code for a phone the server would refuse
        monkeypatch.setattr(phone_api, "_owner", (0.0, None))
        assert phone_api.main(["pair", *args]) == 2
        got = capsys.readouterr()
        assert "greenlight://" not in got.out and '"owner"' in got.err
    with phone_api._devices() as doc:
        assert not doc.get("code")
    served["doc"] = web
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "port": port, "owner": "   "}}))
    assert "owner" in phone_api.check()["next"] and phone_api.main(["check"]) != 0
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "port": port, "owner": "me@example.com"}}))
    assert phone_api.check()["url"] == "https://box.tail1.ts.net:8443" and phone_api.check()["next"].startswith("Pair")
    capsys.readouterr()
    assert phone_api.main(["pair", "--url", "http://x"]) == 2 and phone_api.main(["pair", "--url", "https://"]) == 2 and phone_api.main(["pair"]) == 0
    link = next(line.strip() for line in capsys.readouterr().out.splitlines() if "greenlight://pair?" in line)
    code = link.split("code=")[1]
    assert call(srv, "POST", "/v1/pair", {"code": code, "name": "A"}).code == 200
    with phone_api._devices() as doc:
        new = doc["devices"][0]["id"]
    assert phone_api.check()["next"].endswith(f"allow {new}") and phone_api.main(["check"]) != 0
    assert phone_api.allow(new)
    assert phone_api.main(["check"]) == 0 and phone_api.main(["check", "--json"]) == 0 and phone_api.main(["devices"]) == 0
    with phone_api._devices() as doc:
        device = doc["devices"][0]["id"]
    assert phone_api.main(["revoke", device]) == 0 and phone_api.main(["revoke", device]) == 1 and phone_api.main(["devices"]) == 0


@pytest.mark.parametrize("change,code", [("off", 0), ("off_bad_port", 0), ("update", phone_api.UPDATED)])
def test_the_service_stops_when_turned_off_and_restarts_on_new_code(home, monkeypatch, change, code):
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "port": free_port()}}))
    monkeypatch.setattr(phone_api, "WATCH_SECS", 0.05)
    stamp = {"v": ("a", 1)}
    monkeypatch.setattr(phone_api, "_code_stamp", lambda: stamp["v"])
    with ThreadPoolExecutor(1) as pool:
        out = pool.submit(phone_api.serve, True)
        time.sleep(0.2)
        assert not out.done()
        if change == "off":
            (home / "config.json").write_text('{"phone": {"enabled": false}}')
        elif change == "off_bad_port":
            (home / "config.json").write_text('{"phone": {"enabled": false, "port": 0}}')
        else:
            stamp["v"] = ("a", 2)
        assert out.result(timeout=5) == code


def test_the_service_reads_whether_it_is_on_once(home, monkeypatch):
    """A second read could meet a file half written since the first."""
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "port": free_port()}}))
    monkeypatch.setattr(phone_api, "get_section", lambda _: {})  # what a broken file reads as
    monkeypatch.setattr(phone_api, "Server", lambda port: (_ for _ in ()).throw(InterruptedError(port)))
    with pytest.raises(InterruptedError):
        phone_api.serve(True)


@pytest.mark.parametrize("broken", ["", "[]", '{"phone": {"ena', None])
def test_a_config_caught_half_written_is_not_turning_it_off(home, monkeypatch, broken):
    f = home / "config.json"
    on = json.dumps({"phone": {"enabled": True, "port": free_port()}})

    def damage():
        f.unlink(missing_ok=True) if broken is None else f.write_text(broken)
    monkeypatch.setattr(phone_api, "WATCH_SECS", 0.05)
    monkeypatch.setattr(phone_api, "_code_stamp", lambda: ("a", 1))
    damage()
    with ThreadPoolExecutor(1) as pool:
        out = pool.submit(phone_api.serve, True)  # it starts while the file is broken, and waits
        time.sleep(0.2)
        assert not out.done()
        f.write_text(on)
        time.sleep(0.3)
        damage()
        time.sleep(0.3)
        assert not out.done()
        f.write_text('{"phone": {"enabled": false}}')
        assert out.result(timeout=5) == 0


def test_installing_warns_about_what_would_break_later(tmp_path, monkeypatch):
    script = tmp_path / "scripts" / "phone_api.py"
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(phone_api.shutil, "which", lambda name: "/bin/claude" if name == "claude" else None)
    assert phone_api._install_warnings(script) == []
    (tmp_path / ".git").rmdir()
    (tmp_path / ".git").write_text("gitdir: x")
    monkeypatch.setattr(phone_api.shutil, "which", lambda name: None)
    assert len(phone_api._install_warnings(script)) == 2


def test_foreground_serve_ignores_code_updates_and_code_stamp_tracks_nested_scripts(home, tmp_path, monkeypatch):
    # real _code_stamp tracks nested scripts/_gl/*.py and ignores __pycache__
    scripts_dir = tmp_path / "scripts"
    (scripts_dir / "_gl").mkdir(parents=True)
    (scripts_dir / "__pycache__").mkdir()
    entry = scripts_dir / "phone_api.py"
    entry.write_text("# v1\n")
    monkeypatch.setattr(phone_api.update, "stable_script", lambda *_a: entry)
    base = phone_api._code_stamp()
    (scripts_dir / "__pycache__" / "x.py").write_text("# ignored\n")
    assert phone_api._code_stamp() == base
    nested = scripts_dir / "_gl" / "x.py"
    nested.write_text("# changed\n")
    os.utime(nested, (time.time() + 10, time.time() + 10))
    assert phone_api._code_stamp() != base
    # foreground serve(False) ignores stamp changes and only stops when disabled
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "port": free_port()}}))
    monkeypatch.setattr(phone_api, "WATCH_SECS", 0.05)
    stamp = {"v": ("a", 1)}
    monkeypatch.setattr(phone_api, "_code_stamp", lambda: stamp["v"])
    with ThreadPoolExecutor(1) as pool:
        out = pool.submit(phone_api.serve, False)
        time.sleep(0.15)
        stamp["v"] = ("a", 2)
        time.sleep(0.2)
        assert not out.done()
        (home / "config.json").write_text('{"phone": {"enabled": false}}')
        assert out.result(timeout=5) == 0


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("platform,name", [("darwin", "greenlight-phone.plist"), ("linux", "greenlight-phone.service")])
def test_the_background_service(home, monkeypatch, platform, name):
    ran = []
    monkeypatch.setattr(phone_api.sys, "platform", platform)
    monkeypatch.setattr(phone_api.Path, "home", lambda: home)
    monkeypatch.setattr(phone_api.subprocess, "run", lambda argv, **k: ran.append(argv))
    monkeypatch.setattr(phone_api.paths, "own_home", lambda: True)  # this temporary home plays the account's own
    assert phone_api.main(["install"]) == 0
    f = phone_api._service_file()
    assert f.name == name and "--service" in f.read_text() and str(home) in f.read_text()
    assert phone_api.main(["uninstall"]) == 0 and not f.exists() and ran
    with pytest.raises(ValueError):
        phone_api._unit_text(["a\nb"], {})
    assert 'ExecStart="a b" "100%%" "$$x"' in phone_api._unit_text(["a b", "100%", "$x"], {})


@pytest.mark.parametrize("platform,name", [("linux", "greenlight-phone.service"), ("darwin", "greenlight-phone.plist")])
def test_uninstall_tolerates_missing_service_manager(home, monkeypatch, platform, name):
    calls: list[list[str]] = []

    def fail_missing(argv, **_kw):
        calls.append(list(argv))
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(phone_api.sys, "platform", platform)
    monkeypatch.setattr(phone_api.Path, "home", lambda: home)
    monkeypatch.setattr(phone_api.paths, "own_home", lambda: True)
    monkeypatch.setattr(phone_api.subprocess, "run", fail_missing)
    f = phone_api._service_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("service\n")
    assert f.name == name
    assert phone_api.uninstall() == 0
    assert not f.exists()
    if platform == "linux":
        assert calls == [
            ["systemctl", "--user", "disable", "--now", phone_api.UNIT],
            ["systemctl", "--user", "daemon-reload"],
        ]
    else:
        assert calls == [["launchctl", "unload", str(f)]]


def test_uninstall_tolerates_daemon_reload_oserror(home, monkeypatch):
    calls: list[list[str]] = []

    def fail_reload(argv, **_kw):
        calls.append(list(argv))
        if "daemon-reload" in argv:
            raise FileNotFoundError(argv[0])

    monkeypatch.setattr(phone_api.sys, "platform", "linux")
    monkeypatch.setattr(phone_api.Path, "home", lambda: home)
    monkeypatch.setattr(phone_api.paths, "own_home", lambda: True)
    monkeypatch.setattr(phone_api.subprocess, "run", fail_reload)
    f = phone_api._service_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("service\n")
    assert phone_api.uninstall() == 0
    assert not f.exists()
    assert calls == [
        ["systemctl", "--user", "disable", "--now", phone_api.UNIT],
        ["systemctl", "--user", "daemon-reload"],
    ]


def _load_ios_fixture(name: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / "ios_fixture.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ios_fixture_is_safe_to_import_and_never_wipes_unowned_home(tmp_path):
    """Importing ios_fixture or running --help never touches an existing GREENLIGHT_HOME or leaks temp dirs."""
    repo_root = Path(__file__).resolve().parent.parent
    sentinel_home = tmp_path / "real-home"
    sentinel_home.mkdir()
    sentinel = sentinel_home / "phone.json"
    sentinel.write_text('{"devices": [{"id": "keep"}]}', encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "GREENLIGHT_HOME"} | {"TMPDIR": str(tmp_path)}
    # importing without GREENLIGHT_HOME succeeds and creates no temp dir
    p = subprocess.run([sys.executable, "-c", "import importlib.util; "
                        "s = importlib.util.spec_from_file_location('ios_fixture', 'tests/ios_fixture.py'); "
                        "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                        "assert m.OWNED_MARKER"], cwd=repo_root, env=env, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stderr
    assert not list(tmp_path.glob("gl-phone-*"))
    # --help exits 0 and leaves an existing GREENLIGHT_HOME completely untouched
    env_with_home = env | {"GREENLIGHT_HOME": str(sentinel_home)}
    p_help = subprocess.run([sys.executable, "tests/ios_fixture.py", "--help"], cwd=repo_root, env=env_with_home, capture_output=True, text=True, check=False)
    assert p_help.returncode == 0
    assert sentinel.read_text(encoding="utf-8") == '{"devices": [{"id": "keep"}]}'
    assert not list(tmp_path.glob("gl-phone-*"))
    # _assert_owned refuses any directory missing the fixture ownership marker
    mod = _load_ios_fixture("ios_fixture_test")
    with pytest.raises(RuntimeError, match="unowned"):
        mod._assert_owned(sentinel_home)


def test_away_hours_and_push_tokens_through_the_server(srv, home):
    assert call(srv, "GET", "/v1/away").code == 401
    token = paired(srv)
    assert call(srv, "GET", "/v1/away", token=token).doc["at"] == 0
    hours = {"enabled": True, "start": 1320, "end": 420, "tz": "Europe/Berlin", "interrupt": [], "at": 5}
    assert call(srv, "POST", "/v1/away", hours, token).doc == hours == call(srv, "GET", "/v1/away", token=token).doc
    r = call(srv, "POST", "/v1/away", hours | {"start": 9999}, token)
    assert (r.code, r.doc["error"]) == (400, "bad_request")
    push = {"token": "ab" * 32, "topic": "com.example.app", "sandbox": True}
    assert call(srv, "POST", "/v1/device/push", push, token).code == 200
    assert call(srv, "POST", "/v1/device/push", push | {"token": "no"}, token).code == 400
    assert json.loads((home / "phone.json").read_text())["devices"][0]["push"] == push | {"told": []}


def test_the_loft_needs_a_paired_phone_and_answers_unchanged(srv, monkeypatch):
    monkeypatch.setattr(phone_api.phone_loft, "_last", (0, {}))
    monkeypatch.setattr(phone_api.phone_loft, "FRESH_SECS", -1)
    monkeypatch.setattr(phone_api.phone_loft, "snapshot", lambda: {"pucks": [], "scanned": time.time()})
    assert call(srv, "GET", "/v1/loft").code == 401
    token = paired(srv)
    r = call(srv, "GET", "/v1/loft", token=token)
    assert r.code == 200 and r.doc["goals"] == []
    assert call(srv, "GET", "/v1/loft", token=token, headers={"If-None-Match": r.etag}).code == 304  # scanned again since, and the same


def test_the_loft_of_a_host_never_scanned_is_empty_not_an_error(srv, home, monkeypatch):
    monkeypatch.setattr(dash, "live_agents", lambda **_: {})
    monkeypatch.setattr(phone_api.phone_loft, "_last", (0, {}))
    assert not (home / "last.json").exists()
    token = paired(srv)
    r = call(srv, "GET", "/v1/loft", token=token)
    assert r.code == 200 and r.doc["goals"] == []
    r2 = call(srv, "GET", "/v1/runway", token=token)
    assert r2.code == 200 and r2.doc["tracks"] == [] and r2.doc["merged"] == []


def test_runway_needs_a_paired_phone_and_answers_unchanged(srv, monkeypatch):
    monkeypatch.setattr(phone_api.phone_loft, "_last", (0, {}))
    monkeypatch.setattr(phone_api.phone_loft, "FRESH_SECS", -1)
    monkeypatch.setattr(phone_api.phone_loft, "snapshot", lambda: {"pucks": [], "merged": [], "scanned": time.time()})
    assert call(srv, "GET", "/v1/runway").code == 401
    token = paired(srv)
    r = call(srv, "GET", "/v1/runway", token=token)
    assert r.code == 200 and r.doc == {"stages": list(phone_api.phone_runway.STAGES), "tracks": [], "merged": [], "projects": []}
    assert call(srv, "GET", "/v1/runway", token=token, headers={"If-None-Match": r.etag}).code == 304


def test_only_a_fairly_sure_guess_of_chiefs_is_a_suggestion(home):
    rec = ask()
    for proposal, shown in (({"choice": "Retry it", "tier": 2, "agree": 8, "count": 9}, {"choice": "Retry it", "agree": 8, "count": 9}),
                            ({"choice": "Retry it", "tier": 3}, None), ({"choice": "Not an option", "tier": 2}, None), (None, None)):
        assert phone_answers.view(rec | {"proposal": proposal})["suggest"] == shown


def test_the_push_loop_outlives_a_failure_and_notes_each_kind_once(home, monkeypatch):
    fails, noted = [ValueError("a"), ValueError("b"), OSError(), None, OSError()], []
    s = phone_api.Server(0)

    def tick(_devices):
        if not fails:
            s.stopped.set()
        elif e := fails.pop(0):
            raise e
    monkeypatch.setattr(phone_api, "PUSH_SECS", 0.001)
    monkeypatch.setattr(phone_api.phone_push, "tick", tick)
    monkeypatch.setattr(phone_api.diag, "event", lambda kind, **f: noted.append((kind, f["op"], f["err"])))
    phone_api._push(s)
    s.server_close()
    assert noted == [("phone", "push", "ValueError"), ("phone", "push", "OSError"), ("phone", "push", "OSError")]


def test_check_and_push_say_what_the_key_needs(home, capsys):
    def key(push):
        (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "push": push}}))
    assert phone_api.check()["push"].startswith("off: no push key") and phone_api.main(["push"]) == 2
    key({"key": "/nowhere", "key_id": "KEY1234567", "team_id": "TEAM123456"})
    assert "no file at /nowhere" in phone_api.check()["push"]
    capsys.readouterr()
    assert phone_api.main(["push"]) == 2 and "no file at /nowhere" in capsys.readouterr().err
    (home / "k.p8").touch(0o600)
    key({"key": str(home / "k.p8"), "key_id": "KEY1234567", "team_id": "TEAM123456"})
    assert phone_api.check()["push"] == "on"
    assert phone_api.main(["push"]) == 1 and "No phones are paired" in capsys.readouterr().out


def test_ios_fixture_kills_workers_that_ignore_eof():
    mod = _load_ios_fixture("ios_fixture_stop_test")
    stubborn = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    mod._stop_workers([stubborn], timeout=0.1)
    assert stubborn.poll() is not None


def test_ios_fixture_pairs_through_the_real_yes(tmp_path):
    """A new phone waits in the fixture as on any host: somebody there clicks Allow at once, or, after `ask_first`, nobody does."""
    mod = _load_ios_fixture("ios_fixture_yes_test")
    worker, url = mod._spawn_host_worker("studio", mod._make_owned_home(tmp_path, "studio"))

    def at(address):
        return SimpleNamespace(server_address=("127.0.0.1", int(address.rsplit(":", 1)[1])))

    def control(what):
        r = call(at(url), "POST", f"/{what}", {})
        assert r.code == 200, r.doc
        return r.doc

    def new_phone():
        c = control("code")
        r = call(at(c["url"]), "POST", "/v1/pair", {"code": c["code"], "name": "A"})
        assert r.code == 200
        return lambda: call(at(c["url"]), "GET", "/v1/host", token=r.doc["token"]).code
    try:
        control("reset")
        assert new_phone()() == 200
        control("ask_first")
        waits = new_phone()
        assert waits() == 403 and len(control("allow")["allowed"]) == 1 and waits() == 200
        control("stop")
        control("ask_first")  # still so once the host is back
        control("start")
        assert new_phone()() == 403
        control("reset")
        assert new_phone()() == 200
    finally:
        mod._stop_workers([worker])


def test_ios_fixture_hold_gate_and_ade_isolation(tmp_path):
    """Fixture reset isolates throwaway homes from ADE auto-import, and `hold` deterministically parks one or all matching requests."""
    mod = _load_ios_fixture("ios_fixture_hold_test")
    owned = mod._make_owned_home(tmp_path, "studio")
    worker, url = mod._spawn_host_worker("studio", owned)

    def at(address):
        return SimpleNamespace(server_address=("127.0.0.1", int(address.rsplit(":", 1)[1])))

    def control(what, args=None):
        r = call(at(url), "POST", f"/{what}", args or {})
        assert r.code == 200, r.doc
        return r.doc

    try:
        c = control("reset")
        assert json.loads((owned / "repos.json").read_text()) == []
        assert json.loads((owned / "imported.json").read_text())["pending"] == []
        paired_doc = call(at(c["url"]), "POST", "/v1/pair", {"code": c["code"], "name": "A"}).doc
        tok = paired_doc["token"]

        # One-shot hold parks only the first matching request; a second passes immediately.
        control("hold", {"path": "/v1/host", "once": "yes"})
        first_res = []
        t1 = threading.Thread(target=lambda: first_res.append(call(at(c["url"]), "GET", "/v1/host", token=tok).code))
        t1.start()
        end = time.monotonic() + 5
        while control("state")["holding"] < 1 and time.monotonic() < end:
            time.sleep(0.02)
        assert control("state")["holding"] == 1
        assert call(at(c["url"]), "GET", "/v1/host", token=tok).code == 200
        assert not first_res
        # Releasing and immediately re-arming a new hold must not re-trap t1 under the new generation.
        control("hold", {"on": "no"})
        control("hold", {"path": "/v1/questions", "once": "no"})
        t1.join(5)
        assert first_res == [200] and control("state")["holding"] == 0

        # Non-once hold parks multiple matching requests and releases them together.
        multi_res = []
        t2 = threading.Thread(target=lambda: multi_res.append(call(at(c["url"]), "GET", "/v1/questions", token=tok).code))
        t3 = threading.Thread(target=lambda: multi_res.append(call(at(c["url"]), "GET", "/v1/questions", token=tok).code))
        t2.start()
        t3.start()
        end = time.monotonic() + 5
        while control("state")["holding"] < 2 and time.monotonic() < end:
            time.sleep(0.02)
        assert control("state")["holding"] == 2
        assert not multi_res
        control("hold", {"on": "no"})
        t2.join(5)
        t3.join(5)
        assert multi_res == [200, 200] and control("state")["holding"] == 0

        # cut(times="fail_center") drops a POST /tell reply and arms fail_path for the next GET /v1/center/.
        control("cut", {"times": "fail_center"})
        with pytest.raises((OSError, http.client.HTTPException)):
            call(at(c["url"]), "POST", "/v1/center/demo/tell", {"id": "m1", "text": "hi"}, token=tok)
        assert call(at(c["url"]), "GET", "/v1/center/demo", token=tok).code == 503

        # Stopping the host aborts a parked request rather than executing it against a closed/resetting server.
        control("hold", {"path": "/v1/host", "once": "yes"})
        aborted = []

        def _aborted_call():
            try:
                aborted.append(("ok", call(at(c["url"]), "GET", "/v1/host", token=tok).code))
            except Exception as exc:  # noqa: BLE001 - connection reset/closed expected on stop()
                aborted.append(("err", type(exc).__name__))

        t4 = threading.Thread(target=_aborted_call)
        t4.start()
        end = time.monotonic() + 5
        while control("state")["holding"] < 1 and time.monotonic() < end:
            time.sleep(0.02)
        control("stop")
        t4.join(5)
        assert len(aborted) == 1 and aborted[0][0] == "err", aborted
    finally:
        mod._stop_workers([worker])


def test_voice_standin_disconnected_and_stalled_reader_reset():
    """Voice._send fails fast when disconnected, and reset()/hang_up() interrupts a blocked sendall without deadlocking."""
    import voice_standin  # noqa: PLC0415

    v = voice_standin.Voice()
    try:
        # Sending while disconnected raises instead of silently dropping frames.
        try:
            v.say("hello")
            raise AssertionError("expected RuntimeError when no voice connection is active")
        except RuntimeError:
            pass

        # Connect a client, complete the WebSocket upgrade, then stop reading so sendall fills the buffer and blocks.
        client = socket.create_connection(v.sock.getsockname(), 5)
        try:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            client.sendall(
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                b"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            # Read just the 101 response so the server enters frames() and leaves the client idle.
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = client.recv(1024)
                assert chunk
                buf += chunk
            assert b"101 Switching Protocols" in buf

            sender_err = []
            stop_flood = threading.Event()
            sends = [0]
            with v._conn_lock:
                if v.line is not None:
                    v.line.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)

            def _flood():
                big = "x" * 262144
                try:
                    while not stop_flood.is_set():
                        sends[0] += 1
                        v._send(type="test.pad", data=big)
                except (OSError, RuntimeError) as exc:
                    sender_err.append(exc)

            t = threading.Thread(target=_flood, daemon=True)
            t.start()
            # Wait until _flood is blocked inside a single sendall() call holding _write_lock (counter stops advancing).
            stalled = False
            end = time.monotonic() + 3
            while time.monotonic() < end:
                before = sends[0]
                if before > 0 and v._write_lock.locked():
                    time.sleep(0.05)
                    if v._write_lock.locked() and sends[0] == before:
                        stalled = True
                        break
                time.sleep(0.01)
            assert stalled, "expected _flood to block inside sendall() with _write_lock held"
            # Run reset() on a bounded thread so a deadlock regression fails cleanly instead of hanging pytest.
            t0 = time.monotonic()
            rt = threading.Thread(target=v.reset, daemon=True)
            rt.start()
            rt.join(2.0)
            elapsed = time.monotonic() - t0
            stop_flood.set()
            assert not rt.is_alive(), f"voice.reset() deadlocked for >{elapsed:.2f}s while _write_lock was held"
            t.join(3)
            assert not t.is_alive(), "blocked _send did not unblock after hang_up"
            assert sender_err, "expected _flood to observe socket error after hang_up"
            assert v.line is None and v._idle.is_set()
        finally:
            client.close()
    finally:
        v.sock.close()


FAKE_IOS = """
import json, os, subprocess, sys, time
from pathlib import Path
SIM = Path(os.environ["SIM"])
def cleanup_workspace(project):
    time.sleep(float(os.environ.get("CLEAN_SECS", "0")))
    SIM.with_name("cleaned").write_text(f"{os.getcwd()} {os.environ['GREENLIGHT_HOME']}")
    SIM.rename(SIM.with_name("deleted"))
if __name__ == "__main__":
    out = {"ok": bool(os.environ.get("PASSES")), "log": "the.log", "result_bundle": os.environ.get("BUNDLE", ""), **json.loads(os.environ.get("RESULT", "{}"))}
    if not os.environ.get("RUN_ENDS"):
        SIM.with_name("pids").write_text(f"{subprocess.Popen(['sleep', '120']).pid} {os.getpid()}")
    SIM.with_name("argv").write_text(" ".join(sys.argv[1:]))
    SIM.with_name("show_secs").write_text(os.environ["TEST_RUNNER_GL_SHOW_SECS"])
    if where := os.environ.get("GL_ENV"):
        Path(where).write_text(json.dumps([sys.argv, os.environ["TEST_RUNNER_GL_CONTROL"], os.environ["TEST_RUNNER_GL_CONTROL2"]]))
    SIM.write_text("booted")
    if not os.environ.get("RUN_ENDS"):
        time.sleep(120)
    print(json.dumps(out))
"""


def _fixture_checkout(tmp_path, **env):
    """A checkout with the real fixture and scripts, but a stand-in for ios.py and Xcode's tools (this runs off a Mac too)."""
    repo, co = Path(__file__).resolve().parent.parent, tmp_path / "checkout"
    for d in ("tests", "scripts", "ios", "bin", "../temp"):
        (co / d).mkdir(parents=True)
    for f in ("ios_fixture.py", "chief_standin.py", "voice_standin.py"):
        shutil.copy(repo / "tests" / f, co / "tests")
    for f in (repo / "scripts").iterdir():
        if f.name not in ("ios.py", "__pycache__"):
            (co / "scripts" / f.name).symlink_to(f)
    (co / "scripts/ios.py").write_text(FAKE_IOS)
    for tool, rc in (("xcodegen", 0), ("xcrun", 64)):
        (co / "bin" / tool).write_text(f"#!/bin/sh\necho 'no manifest in the bundle' >&2\nexit {rc}\n")
        (co / "bin" / tool).chmod(0o755)
    return co, os.environ | {"PATH": f"{co / 'bin'}:{os.environ['PATH']}", "TMPDIR": str(tmp_path / "temp"), "GREENLIGHT_HOME": str(tmp_path / "home"), "SIM": str(tmp_path / "simulator")} | env


def _eventually(what, secs=30):
    end = time.monotonic() + secs
    while not what():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.05)


def _running(pid):
    p = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(p.stdout.strip()) and not p.stdout.strip().startswith("Z")


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL, "gate"])
def test_ios_fixture_cleans_up_when_it_is_killed(tmp_path, how):
    """A gate that ran out of time left its simulator booted. Its whole tree is killed 5 s after the SIGTERM, and here the cleanup takes longer."""
    co, env = _fixture_checkout(tmp_path, CLEAN_SECS="7" if how == "gate" else "0")
    sim, argv = tmp_path / "simulator", [sys.executable, "tests/ios_fixture.py"]
    if how == "gate":
        from run_py_tests import _stop_group
        p = subprocess.Popen(["sh", "-c", '"$0" "$@"; exit $?', *argv], cwd=co, env=env, start_new_session=True)
    else:
        p = subprocess.Popen(argv, cwd=co, env=env, start_new_session=True)
    try:
        _eventually(sim.exists)
        assert list((tmp_path / "temp").glob("gl-phone-*"))
        if how == "gate":
            _stop_group(p)
            assert sim.exists(), "the cleanup was meant to outlast the kill"
            shutil.rmtree(co)  # as tryout does next
        else:
            p.send_signal(how)
            p.wait(30)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
    _eventually((tmp_path / "deleted").exists)
    _eventually(lambda: not list((tmp_path / "temp").glob("gl-phone-*")))
    for pid in map(int, (tmp_path / "pids").read_text().split()):
        if how == signal.SIGKILL:  # nothing is left to stop them; on a Mac they end with their simulator
            os.kill(pid, signal.SIGKILL)
        _eventually(lambda pid=pid: not _running(pid))


def test_ios_fixture_keeps_its_folder_until_its_hosts_have_ended(tmp_path):
    """They outlive a run that is killed alone, and write in it as they stop: a file put there while it was being deleted left it behind."""
    co, env = _fixture_checkout(tmp_path)
    p = subprocess.Popen([sys.executable, "tests/ios_fixture.py"], cwd=co, env=env, start_new_session=True)
    try:
        _eventually((tmp_path / "simulator").exists)
        os.killpg(p.pid, signal.SIGSTOP)  # the hosts are slow to end
        p.kill()
        p.wait(30)
        _eventually((tmp_path / "deleted").exists)  # the simulator doesn't wait for them
        time.sleep(1)
        [folder] = (tmp_path / "temp").glob("gl-phone-*")
        assert {"studio", "mini"} <= {f.name for f in (folder / "0").iterdir()}
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        with contextlib.suppress(FileNotFoundError):
            for pid in map(int, (tmp_path / "pids").read_text().split()):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
    _eventually(lambda: not folder.exists(), 10)  # less than the cleanup waits for a host that hangs


@pytest.mark.parametrize("host", ["busy(60)", "atexit.register(busy, 60)"], ids=["starting", "stopping"])
def test_ios_fixture_ends_when_stopped_while_a_host_is_busy(tmp_path, host):
    """The run waits for the cleanup, which waits for the hosts: one the run forgot to stop would wait for the run."""
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1")
    with (co / "tests/voice_standin.py").open("a") as f:  # only a host loads it
        f.write(f"""
import atexit, os, sys, time
from pathlib import Path
def busy(secs):
    Path(os.environ["SIM"]).with_name("busy").touch()
    time.sleep(secs)
if "studio" in sys.argv:
    {host}
""")
    p = subprocess.Popen([sys.executable, "tests/ios_fixture.py"], cwd=co, env=env, start_new_session=True)
    try:
        _eventually((tmp_path / "busy").exists)
        time.sleep(0.2)
        p.terminate()
        assert p.wait(20) == 128 + signal.SIGTERM
        assert not list((tmp_path / "temp").glob("gl-phone-*"))
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)


def test_ios_fixture_ends_when_stopped_as_a_host_starts(tmp_path):
    """The SIGTERM comes before the run has the host in hand."""
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1")
    (co / "stopped.py").write_text("""
import os, runpy, signal, subprocess
class Popen(subprocess.Popen):
    def __init__(self, args, **kw):
        super().__init__(args, **kw)
        if "--host-worker" in args:
            os.kill(os.getpid(), signal.SIGTERM)
subprocess.Popen = Popen
runpy.run_path("tests/ios_fixture.py", run_name="__main__")
""")
    p = subprocess.run([sys.executable, "stopped.py"], cwd=co, env=env, capture_output=True, text=True, check=False, timeout=20)
    assert p.returncode == 128 + signal.SIGTERM, p.stderr
    assert (tmp_path / "cleaned").exists() and not list((tmp_path / "temp").glob("gl-phone-*"))


@pytest.mark.parametrize("passes", ["", "1"])
def test_ios_fixture_reports_a_run_whose_shots_cant_be_read(tmp_path, passes):
    bundle = tmp_path / "run.xcresult"
    bundle.mkdir()
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", PASSES=passes, BUNDLE=str(bundle))
    argv = [sys.executable, "tests/ios_fixture.py"]
    p = subprocess.run([*argv, "--shots", str(tmp_path / "shots")], cwd=co, env=env, capture_output=True, text=True, check=False)
    assert p.returncode == 1, p.stderr
    doc = json.loads(p.stdout[:p.stdout.rindex("}") + 1])
    assert doc["log"] == "the.log" and doc["shots_error"] == "no manifest in the bundle"
    assert "iPhone tests failed: no manifest in the bundle" in p.stderr
    assert bundle.exists() and doc["result_bundle"] == str(bundle), "the only copy of the screenshots"
    assert (tmp_path / "deleted").exists() and not list((tmp_path / "temp").glob("gl-phone-*"))  # before it returns
    p = subprocess.run(argv, cwd=co, env=env, capture_output=True, text=True, check=False)
    assert (p.returncode, bundle.exists()) == ((0, False) if passes else (1, True)), "a passing run's bundle is only disk"


@pytest.mark.parametrize("result,said", [({"build_errors": [{"message": "cannot find 'foo' in scope"}]}, "cannot find 'foo' in scope"),
                                         ({"tests": {"failures": [{"message": ""}, {"message": "the title is gone"}]}}, "the title is gone"), ({}, "see the.log")])
def test_ios_fixture_says_why_and_returns_once_it_has_cleaned_up(tmp_path, result, said):
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", CLEAN_SECS="1", RESULT=json.dumps(result), GREENLIGHT_HOME="own-home")
    err = tmp_path / "stderr"
    with err.open("w") as f:  # a file: a pipe would wait for the cleanup process, which shares it
        subprocess.run([sys.executable, str(co / "tests/ios_fixture.py")], cwd=tmp_path / "temp", env=env, stdout=subprocess.DEVNULL, stderr=f, check=False)
    assert (tmp_path / "cleaned").read_text() == f"/ {co.resolve() / 'own-home'}"  # the home ios.py used, from a folder that can't be deleted under it
    assert (tmp_path / "deleted").exists() and f"iPhone tests failed: {said}" in err.read_text()


@pytest.mark.parametrize("xcrun,said", [("exit 7", "CalledProcessError"), ("""echo '[{"attachments": [{"suggestedHumanReadableName": null}]}]' > "$7/manifest.json" """, "AttributeError")])
def test_ios_fixture_survives_any_trouble_with_the_shots(tmp_path, xcrun, said):
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", PASSES="1", BUNDLE="run.xcresult")
    (co / "bin/xcrun").write_text(f"#!/bin/sh\n{xcrun}\n")
    p = subprocess.run([sys.executable, "tests/ios_fixture.py", "--shots", str(tmp_path / "shots")], cwd=co, env=env, capture_output=True, text=True, check=False)
    assert p.returncode == 1 and '"log": "the.log"' in p.stdout and f"iPhone tests failed: {said}" in p.stderr


def test_ios_fixture_gives_one_stuck_test_its_own_limit(tmp_path):
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1")
    subprocess.run([sys.executable, "tests/ios_fixture.py"], cwd=co, env=env, capture_output=True, check=False)
    assert "--each-test-secs 1200 --suite-secs 12600" in (tmp_path / "argv").read_text()


def test_ios_fixture_gives_each_simulator_its_own_hosts(tmp_path):
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", PASSES="1", GL_ENV=str(tmp_path / "env"))
    p = subprocess.run([sys.executable, "tests/ios_fixture.py"], cwd=co, env=env, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stderr
    argv, *hosts = json.loads((tmp_path / "env").read_text())
    assert argv[argv.index("--workers") + 1] == "1"
    assert [len(h.split(",")) for h in hosts] == [1, 1] and hosts[0] != hosts[1]
    p = subprocess.run([sys.executable, "tests/ios_fixture.py", "--workers", "2"], cwd=co, env=env, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stderr
    argv, *hosts = json.loads((tmp_path / "env").read_text())
    assert argv[argv.index("--workers") + 1] == "2"
    assert [len(h.split(",")) for h in hosts] == [2, 2] and len({u for h in hosts for u in h.split(",")}) == 4
    for n in ("0", "-1"):
        bad = subprocess.run([sys.executable, "tests/ios_fixture.py", "--workers", n], cwd=co, env=env, capture_output=True, text=True, check=False)
        assert bad.returncode == 2 and "--workers" in bad.stderr


def test_ios_fixture_keeps_the_simulator_when_asked(tmp_path):
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1")
    subprocess.run([sys.executable, "tests/ios_fixture.py", "--keep"], cwd=co, env=env, capture_output=True, check=False)
    assert (tmp_path / "simulator").exists() and not list((tmp_path / "temp").glob("gl-phone-*"))


def test_ios_fixture_xctestrun_skips_xcodegen_and_forwards_flag(tmp_path):
    co, env = _fixture_checkout(
        tmp_path, RUN_ENDS="1", PASSES="1", GL_ENV=str(tmp_path / "env"), RESULT=json.dumps({"tests": {"passed": 1}}),
    )
    (co / "bin/xcodegen").write_text("#!/bin/sh\necho 'xcodegen must not run with --xctestrun' >&2\nexit 99\n")
    (co / "bin/xcodegen").chmod(0o755)
    run_file = tmp_path / "Greenlight Tests.xctestrun"
    run_file.write_text("<plist/>")
    p = subprocess.run(
        [sys.executable, "tests/ios_fixture.py", "--xctestrun", str(run_file), "--only", "GreenlightTests"],
        cwd=co, env=env, capture_output=True, text=True, check=False,
    )
    assert p.returncode == 0, p.stderr
    argv, *_ = json.loads((tmp_path / "env").read_text())
    assert argv[1] == "test" and "--xctestrun" in argv and argv[argv.index("--xctestrun") + 1] == str(run_file)


@pytest.mark.parametrize("counts", [{"passed": 0}, {"passed": 1, "skipped": 1}])
def test_a_filtered_iphone_run_needs_evidence(tmp_path, counts):
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", PASSES="1", RESULT=json.dumps({"tests": counts}))
    p = subprocess.run([sys.executable, "tests/ios_fixture.py", "--only", "GreenlightUITests/Notifications"], cwd=co, env=env, capture_output=True, text=True)
    assert p.returncode == 1 and "Selected iPhone tests did not all run" in p.stderr


@pytest.mark.parametrize("ready", [True, False])
def test_iphone_preboot_must_succeed_before_launch(tmp_path, ready):
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", PASSES="1" if ready else "", RESULT=json.dumps({"tests": {"passed": 1}}))
    p = subprocess.run([sys.executable, "tests/ios_fixture.py", "--preboot", "--only", "GreenlightUITests/Notifications", "--device", "phone"],
                       cwd=co, env=env, capture_output=True, text=True)
    last = (tmp_path / "argv").read_text()
    assert (p.returncode == 0) is ready and "--device phone" in last
    assert "--cold" in last.split()
    assert last.startswith("test ") if ready else last.startswith("sim boot ")


@pytest.mark.parametrize("asked,given", [([], "15"), (["--show-secs", "30"], "30"), (["--show-secs", "14"], ""), (["--show-secs", "31"], "")])
def test_iphone_screens_get_fifteen_seconds_unless_the_run_asks_for_more(tmp_path, asked, given):
    """A slow hosted Mac once raised the limit for every run. Only a run that asks gets more, and never as much as a second ask for a reply takes."""
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", PASSES="1", RESULT=json.dumps({"tests": {"passed": 1}}))
    env |= {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "TEST_RUNNER_GL_SHOW_SECS": "99"}
    p = subprocess.run([sys.executable, "tests/ios_fixture.py", *asked], cwd=co, env=env, capture_output=True, text=True, check=False)
    assert (p.returncode == 0) is bool(given), p.stderr
    if given:
        assert (tmp_path / "show_secs").read_text() == given and "--cold" in (tmp_path / "argv").read_text().split()
    else:
        assert "--show-secs must be from 15 to 30" in p.stderr


def test_iphone_preboot_waits_for_the_push_service(tmp_path):
    """The first push test got no token when it restarted SpringBoard before the push service had connected."""
    co, env = _fixture_checkout(tmp_path, RUN_ENDS="1", PASSES="1", RESULT=json.dumps({"udid": "phone", "tests": {"passed": 1}}))
    looks = tmp_path / "looks"
    (co / "bin/xcrun").write_text(f"""#!/bin/sh
echo "$@" >> {looks}
echo 'Filtering the log data using "eventMessage CONTAINS "Token acknowledged by""'
[ "$(wc -l < {looks})" -lt 2 ] || echo 'apsd[1:2] <APSConnectionServer>: Token acknowledged by com.apple.aps.routined'
""")
    p = subprocess.run([sys.executable, "tests/ios_fixture.py", "--preboot", "--only", "GreenlightUITests/Notifications"],
                       cwd=co, env=env, capture_output=True, text=True)
    asked = looks.read_text().splitlines()
    assert p.returncode == 0 and len(asked) == 2 and asked[0].startswith("simctl spawn phone log show ")
    assert (tmp_path / "argv").read_text().startswith("test ")


def test_questions_carry_single_multi_and_absent_project_names():
    base = {"id": "1-1", "ts": 100, "via": "ping", "kind": "agent-stuck", "question": "Retry?", "options": ["Yes"], "shown": ["Yes"], "acts": []}
    one = phone_answers.view(base | {"repo": "acme/shop"})
    assert one["project"] == "acme/shop" and "projects" not in one

    same = phone_answers.view(base | {"repo": "acme/shop", "workspaces": [{"workspace": "a", "repo": "acme/shop"}, {"workspace": "b", "repo": "acme/shop"}]})
    assert same["project"] == "acme/shop" and "projects" not in same

    multi = phone_answers.view(base | {"repo": None, "workspaces": [{"workspace": "a", "repo": "acme/shop"}, {"workspace": "b", "repo": "acme/billing"}]})
    assert multi["project"] is None and multi["projects"] == ["acme/shop", "acme/billing"]

    host_wide = phone_answers.view(base | {"repo": None})
    assert host_wide["project"] is None and "projects" not in host_wide


def test_questions_fall_back_to_project_for_path(home):
    import projects  # noqa: PLC0415

    projects.save([{"id": "p1", "name": "Commerce", "repos": [], "dirs": ["/srv/commerce"]}])
    base = {"id": "1-2", "ts": 100, "via": "ping", "kind": "agent-stuck", "question": "Retry?", "options": ["Yes"], "shown": ["Yes"], "acts": []}
    by_rec_path = phone_answers.view(base | {"repo": None, "path": "/srv/commerce/scratch"})
    assert by_rec_path["project"] == "Commerce" and "projects" not in by_rec_path

    by_ws_path = phone_answers.view(base | {"repo": None, "workspaces": [{"workspace": "s1", "path": "/srv/commerce/sub"}]})
    assert by_ws_path["project"] == "Commerce" and "projects" not in by_ws_path


def test_phone_api_exposes_desktop_projects_without_paths_and_updates_etag(srv, home, monkeypatch):
    import projects  # noqa: PLC0415

    snap = {
        "pucks": [
            {"name": "shop-ws", "path": "/srv/secret/shop-ws", "project": "acme/shop", "repo": "shop-local",
             "goal": "Speed up checkout", "state": "working", "step": "ci_green", "steps": ["ci_green"], "step_index": 0,
             "full_send": True, "agent": {"state": "working"}, "mr": {"iid": 1, "ref": "#1", "state": "opened"}, "activity": []},
        ],
        "merged": [],
        "scanned": time.time(),
    }
    monkeypatch.setattr(phone_api.phone_loft, "_last", (0, {}))
    monkeypatch.setattr(phone_api.phone_loft, "FRESH_SECS", -1)
    monkeypatch.setattr(phone_api.phone_loft, "snapshot", lambda: snap)
    token = paired(srv)

    # Without desktop projects.json, endpoints emit empty `projects: []` so the phone clears deleted projects.
    q0 = call(srv, "GET", "/v1/questions", token=token)
    assert q0.code == 200 and q0.doc["projects"] == []
    assert call(srv, "GET", "/v1/projects", token=token).doc == {"projects": []}

    # Save a multi-repo desktop Project with a host dir.
    projects.save([{"id": "p1", "name": "Commerce", "repos": ["shop-local", "billing"], "dirs": ["/srv/secret"]}])

    # /v1/questions gets the saved projects quickly (and ETag changes).
    q1 = call(srv, "GET", "/v1/questions", token=token, headers={"If-None-Match": q0.etag})
    assert q1.code == 200 and q1.doc["projects"] == [{"id": "p1", "name": "Commerce", "repos": ["billing", "shop-local"]}]
    assert "/srv/secret" not in json.dumps(q1.doc)

    # Board endpoints (/v1/loft, /v1/runway, /v1/center, /v1/projects) enrich with resolved forge paths without leaking dirs.
    expected = [{"id": "p1", "name": "Commerce", "repos": ["acme/shop", "billing", "shop-local"]}]
    for ep in ("/v1/loft", "/v1/runway", "/v1/center", "/v1/projects"):
        res = call(srv, "GET", ep, token=token)
        assert res.code == 200 and res.doc["projects"] == expected
        assert "/srv/secret" not in json.dumps(res.doc)
