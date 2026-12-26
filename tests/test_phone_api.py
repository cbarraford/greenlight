"""The phone server (phone_api.py) and what it lets a phone answer (phone_answers.py): a real server on 127.0.0.1, a throwaway home."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    assert r.code == 200 and phone_api.allow(r.doc["device"])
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
    for method, path, body in (("GET", "/v1/questions", None), ("GET", "/v1/host", None), ("GET", "/v1/live", None), ("DELETE", "/v1/host", None),
                               ("POST", f"/v1/questions/{q['id']}/answer", {"seen": "x", "answer": "Retry it"}),
                               ("POST", "/v1/chief/send", {"id": "message-1", "text": "hi"})):
        got = call(srv, method, path, body, r.doc["token"])
        assert (got.code, got.doc["error"]) == (403, "unconfirmed"), path
    assert r.doc["device"] not in phone_api._paired()
    aged(paired=phone_api.CODE_SECS + 5)
    assert not phone_api.allow(r.doc["device"]) and call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 401


@pytest.mark.parametrize("says,rc,code", [("Allow", 0, 200), ("Don\u2019t Allow", 0, 401), ("late", 0, 403), ("", 1, 403)])
def test_the_dialog_on_the_mac_decides(srv, monkeypatch, says, rc, code):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})
    seen = []
    with monkeypatch.context() as m:
        m.setattr(phone_api.subprocess, "run", lambda argv, **k: seen.append(argv) or SimpleNamespace(stdout=says + "\n", returncode=rc))
        phone_api._ask_here(r.doc["device"], '" & (do shell script "id") & "')
    assert '(do shell script "id")' in seen[0][-1] and not any("do shell" in a for a in seen[0][:-1])  # its name is an argument, never script
    assert call(srv, "GET", "/v1/host", token=r.doc["token"]).code == code


@pytest.mark.parametrize("exc", [phone_api.subprocess.TimeoutExpired(["osascript"], 560), OSError("missing osascript")])
def test_the_dialog_on_the_mac_handles_timeout_and_launch_error(srv, monkeypatch, exc):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})
    events = []
    with monkeypatch.context() as m:
        def boom(*_a, **_k):
            raise exc
        m.setattr(phone_api.subprocess, "run", boom)
        m.setattr(phone_api.diag, "event", lambda kind, **kw: events.append((kind, kw)))
        phone_api._ask_here(r.doc["device"], "A")
    assert call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 403
    assert ("phone", {"op": "allow", "outcome": "failed"}) in events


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
    asked = []
    srv.confirm = lambda *a: asked.append(a)
    old = paired(srv)
    again = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"}, old)
    assert call(srv, "GET", "/v1/host", token=again.doc["token"]).code == 200 and call(srv, "GET", "/v1/host", token=old).code == 200
    assert call(srv, "POST", "/v1/pair", {"code": "wrong"}, old).code == 403  # the code is still needed
    was = phone_api.device_of(old)
    assert call(srv, "DELETE", "/v1/device", token=old).code == 200
    third = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"}, again.doc["token"])
    assert {was, again.doc["device"], third.doc["device"]} <= phone_api._paired()  # an answer given before still counts
    old = third.doc["token"]
    waiting = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "B"}).doc["token"]
    for held in (waiting, "made-up", ""):
        got = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "C"}, held)
        assert call(srv, "GET", "/v1/host", token=got.doc["token"]).code == 403, held
    aged(paired=phone_api.PAIRED_SECS + 60)
    got = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "D"}, old)
    assert call(srv, "GET", "/v1/host", token=got.doc["token"]).code == 403


def test_only_somebody_at_the_host_lets_a_phone_in(srv, home, monkeypatch, capsys):
    r = call(srv, "POST", "/v1/pair", {"code": phone_api.new_code(), "name": "A"})
    assert phone_api.main(["devices"]) == 0 and "not allowed yet" in capsys.readouterr().out
    monkeypatch.setenv(phone_api.phone_origin.ENV, "phone")
    for argv in (["allow", r.doc["device"]], ["pair"]):
        with pytest.raises(SystemExit, match="your Mac"):
            phone_api.main(argv)
    monkeypatch.delenv(phone_api.phone_origin.ENV)
    assert phone_api.main(["allow", "nope"]) == 1 and phone_api.main(["allow", r.doc["device"]]) == 0
    assert call(srv, "GET", "/v1/host", token=r.doc["token"]).code == 200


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
        assert call(srv, "POST", "/v1/pair", {"code": "wrong"}, headers=sent).code == 403
        srv.tries = type(srv.tries)()
        return got
    assert code("me@example.com") == 200 and code("other@example.com") == code("") == code() == 403
    assert call(srv, "GET", "/v1/host", token=token, headers={"X-Forwarded-Proto": "https"}).code == 403  # forwarded, and nobody named
    assert call(srv, "GET", "/v1/host", token=token).code == 200  # made on this host
    monkeypatch.setattr(phone_api, "_owner", (0.0, None))
    tailnet["Self"]["Tags"] = ["tag:box"]
    assert phone_api.owner() is None and code("me@example.com") == code() == 403
    for said, me, other in (("ME@example.com", 200, 403), ("*", 200, 200), ("", 403, 403), (["me@example.com"], 403, 403)):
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
    ("merge-held", act("tell", "Retry it")), ("signoff", act("tell", "Retry it")), ("promotion", act("o0", "Yes")), ("fleet-review", act("o0", "Yes")),
    ("trust", act("o0", "Yes")), ("trust-prompt", act("o0", "Yes")), ("brand-new-kind", act("tell", "Retry it")), (None, act("tell", "Retry it")),
    ("verified", act("accept", "It's fine")), ("agent-stuck", act("made-up", "Go")), ("agent-stuck", act("tell", "Merge it")),
    ("agent-stuck", act("tell", "Approve it")), ("agent-stuck", act("tell", "Trust this folder")),
    ("agent-stuck", act("tell", "Finish", "Run gh pr merge 1")), ("agent-stuck", act("tell", "Finish", "Then merge the PR.")),
    ("agent-stuck", act("tell", "Finish", "Push with --no-verify")),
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


def test_merge_step_and_expired_fleet_review_stay_on_mac(srv, monkeypatch):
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
    # An expired fleet-review running claim must never be reclaimed or executed by a phone
    ran = []
    monkeypatch.setattr(decisions, "_deliver_fleet_review", lambda *a: ran.append(a) or {"did": "tick"})
    q_fr = ask(kind="fleet-review", question="Apply proposal?", acts=[act("o0", "Apply it", "")], key="@t:fr")
    with decisions.book() as recs:
        rec = next(r for r in recs if r["id"] == q_fr["id"])
        rec |= {"review_proposals": [{"label": "Apply it", "proposal_id": "p1"}],
                "answer": "Apply it", "did": "running", "did_at": time.time() - 120}
    r = call(srv, "POST", f"/v1/questions/{q_fr['id']}/answer", {"seen": phone_answers.seen(rec_of(q_fr["id"])), "answer": "Apply it"}, token)
    assert (r.code, r.doc["did"]) == (403, "held") and not ran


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
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "port": port, "owner": "me@example.com"}}))
    web = {"Web": {"box.tail1.ts.net:8443": {"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}"}}},
                   "box.tail1.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:1"}}}}}
    served = {"doc": {}}
    monkeypatch.setattr(phone_api, "_tailscale_doc", lambda *a: served["doc"])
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
    assert phone_api.check()["url"] == "https://box.tail1.ts.net:8443" and phone_api.check()["next"].startswith("Pair")
    capsys.readouterr()
    assert phone_api.main(["pair", "--url", "http://x"]) == 2 and phone_api.main(["pair", "--url", "https://"]) == 2 and phone_api.main(["pair"]) == 0
    link = next(line.strip() for line in capsys.readouterr().out.splitlines() if "greenlight://pair?" in line)
    code = link.split("code=")[1]
    new = call(srv, "POST", "/v1/pair", {"code": code, "name": "A"}).doc["device"]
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


@pytest.mark.parametrize("broken", ["", '{"phone": {"ena', None])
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
    assert phone_api.main(["install"]) == 0
    f = phone_api._service_file()
    assert f.name == name and "--service" in f.read_text() and str(home) in f.read_text()
    assert phone_api.main(["uninstall"]) == 0 and not f.exists() and ran
    with pytest.raises(ValueError):
        phone_api._unit_text(["a\nb"], {})
    assert 'ExecStart="a b" "100%%" "$$x"' in phone_api._unit_text(["a b", "100%", "$x"], {})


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


def test_ios_fixture_kills_workers_that_ignore_eof():
    mod = _load_ios_fixture("ios_fixture_stop_test")
    stubborn = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    mod._stop_workers([stubborn], timeout=0.1)
    assert stubborn.poll() is not None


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


def test_the_loft_needs_a_paired_phone_and_answers_unchanged(srv, monkeypatch, tmp_path):
    (tmp_path / "last.json").write_text("{}")
    monkeypatch.setattr(phone_api.phone_loft.greenlight, "STATE", tmp_path)
    monkeypatch.setattr(phone_api.phone_loft, "_last", (0, {}))
    monkeypatch.setattr(phone_api.phone_loft, "snapshot", lambda: {"pucks": [], "scanned": 5})
    assert call(srv, "GET", "/v1/loft").code == 401
    token = paired(srv)
    r = call(srv, "GET", "/v1/loft", token=token)
    assert r.code == 200 and r.doc["goals"] == [] and r.doc["scanned"] == 5
    assert call(srv, "GET", "/v1/loft", token=token, headers={"If-None-Match": r.etag}).code == 304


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


def test_check_and_push_say_what_the_key_needs(home, tmp_path_factory, capsys):
    def key(push):
        (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "push": push}}))
    assert phone_api.check()["push"].startswith("off: no push key") and phone_api.main(["push"]) == 2
    key({"key": "/nowhere", "key_id": "KEY1234567", "team_id": "TEAM123456"})
    assert "no file at /nowhere" in phone_api.check()["push"]
    capsys.readouterr()
    assert phone_api.main(["push"]) == 2 and "no file at /nowhere" in capsys.readouterr().err
    kept = tmp_path_factory.mktemp("keys") / "k.p8"
    for f in (home / "k.p8", kept):
        f.touch(0o600)
        key({"key": str(f), "key_id": "KEY1234567", "team_id": "TEAM123456"})
        assert phone_api.check()["push"] == "on" if f == kept else "a folder Chief can read" in phone_api.check()["push"]
    assert phone_api.main(["push"]) == 1 and "No phones are paired" in capsys.readouterr().out


# ---- "what's this workspace for?"

def goal_ask(name="merge-queue"):
    q = ask(kind="goal", question=f"{name}: no MR and no goal: what's this workspace for?", acts=[], key=f"/work/{name}")
    with decisions.book() as recs:
        recs[-1].pop("acts")
        recs[-1].pop("shown")
        recs[-1].update(options=["set a goal", "leave it"], step="goal", workspace=name, worktree_id=f"/work/{name}", repo="shop")
    return q


@pytest.fixture
def trees_(monkeypatch):
    from dash_rpc import trees
    ws = SimpleNamespace(comment="", sets=[], fail=None)

    def set_goal(path, goal, **_):
        if ws.fail:
            raise ws.fail
        ws.sets.append((path, goal))
        ws.comment = goal
    monkeypatch.setattr(trees, "tree", lambda path, every=False: (None, {"comment": ws.comment}))
    monkeypatch.setattr(trees, "tree_goal", set_goal)
    return ws


def test_a_goal_typed_on_the_phone_is_set_once(srv, trees_):
    q, token = goal_ask(), paired(srv)
    shown = listed(srv, token)[0]
    assert (shown["kind"], shown["project"], shown["typed_held"]) == ("goal", "shop", None)
    assert [(o["label"], o.get("held")) for o in shown["options"]] == [("leave it", None)]
    assert send(srv, token, shown, "Set a goal").code == 403
    assert send(srv, token, shown, "Merge the PR").code == 403
    assert send(srv, token, shown, "x" * 501).code == 403
    assert not trees_.sets
    r = send(srv, token, shown, "Print receipts on the new paper")
    assert (r.code, r.doc["did"]) == (200, "tick")
    assert trees_.sets == [("/work/merge-queue", "Print receipts on the new paper")]
    rec = rec_of(q["id"])
    assert rec["answer"] == "Print receipts on the new paper"
    assert not rec.get("chief")
    assert send(srv, token, shown, "Another goal").code == 409
    assert len(trees_.sets) == 1


def test_leaving_a_workspace_without_a_goal_sets_nothing(srv, trees_):
    q, token = goal_ask(), paired(srv)
    r = send(srv, token, listed(srv, token)[0], "leave it")
    assert (r.code, r.doc["did"]) == (200, "tick")
    assert not trees_.sets
    assert rec_of(q["id"])["answer"] == "leave it"
    assert not rec_of(q["id"]).get("chief")


def test_a_goal_that_cannot_be_set_leaves_its_question_open(srv, trees_):
    q, token = goal_ask(), paired(srv)
    shown = listed(srv, token)[0]
    trees_.fail = OSError("disk")
    assert send(srv, token, shown, "Print receipts").code == 503
    assert rec_of(q["id"])["answer"] is None
    trees_.fail, trees_.comment = None, "Set on the Mac"
    r = send(srv, token, shown, "Print receipts")
    assert (r.code, r.doc["did"]) == (409, "changed")
    assert trees_.comment == "Set on the Mac"
    trees_.comment = "Print receipts"  # the first try set it and died before it was recorded
    assert send(srv, token, shown, "Print receipts").code == 200
    assert rec_of(q["id"])["answer"] == "Print receipts"


def test_a_parked_goal_is_set_through_the_real_path(srv, monkeypatch):
    """Parking looks at the open questions while this one is being settled: it must not wait for itself."""
    from dash_rpc import trees

    import parking
    sets = []
    monkeypatch.setattr(trees, "tree", lambda path, every=False, **_: (lambda *a: sets.append(a[-1]), {"id": path, "comment": ""}))
    monkeypatch.setattr(parking, "_live", list)
    goal_ask()
    token = paired(srv)
    assert send(srv, token, listed(srv, token)[0], "Print receipts (parked)").code == 200
    assert sets == ["Print receipts (parked)"]


def test_merge_conflicts_are_not_a_merge(srv):
    token = paired(srv)
    ask(question="search: Rebase Branch (merge conflicts), and its agent isn't getting on with it", acts=ACTS, key="@t:conflicts")
    shown = listed(srv, token)[0]
    assert shown["typed_held"] is None
    assert send(srv, token, shown, "Retry it").code == 200
    ask(question="Fix the merge conflicts, then merge it?", acts=ACTS, key="@t:both")
    assert listed(srv, token)[0]["typed_held"] == phone_answers.ON_MAC
