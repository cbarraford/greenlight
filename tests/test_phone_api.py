"""The phone server (phone_api.py) and what it lets a phone answer (phone_answers.py): a real server on 127.0.0.1, a throwaway home."""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import decisions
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
    monkeypatch.setattr(microtick, "queue", lambda *a, **k: None, raising=False)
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
    assert r.code == 200
    return r.doc["token"]


def listed(srv, token):
    return call(srv, "GET", "/v1/questions", token=token).doc["questions"]


def send(srv, token, q, text):
    return call(srv, "POST", f"/v1/questions/{q['id']}/answer", {"seen": q["seen"], "answer": text}, token)


def rec_of(rid):
    return next(r for r in decisions.load() if r["id"] == rid)


# ---- pairing

def test_a_code_pairs_one_phone_once(srv, home):
    code = phone_api.new_code()
    first = call(srv, "POST", "/v1/pair", {"code": f"{code[:5]}-{code[5:]}".lower(), "name": "A"})
    assert first.code == 200 and first.doc["api"] == phone_api.API
    assert call(srv, "POST", "/v1/pair", {"code": code, "name": "B"}).code == 403
    saved = (home / "phone.json").read_text()
    assert first.doc["token"] not in saved and code not in saved
    assert (home / "phone.json").stat().st_mode & 0o777 == 0o600
    assert call(srv, "GET", "/v1/host", token=first.doc["token"]).code == 200


def test_an_old_or_replaced_code_is_refused(srv):
    old = phone_api.new_code(now=time.time() - phone_api.CODE_SECS - 1)
    assert call(srv, "POST", "/v1/pair", {"code": old}).code == 403
    replaced = phone_api.new_code()
    phone_api.new_code()
    assert call(srv, "POST", "/v1/pair", {"code": replaced}).code == 403


def test_guessing_codes_is_cut_off(srv):
    code = phone_api.new_code()
    codes = [call(srv, "POST", "/v1/pair", {"code": f"wrong{i}"}).code for i in range(11)]
    assert codes[:10] == [403] * 10 and codes[10] == 429
    assert call(srv, "POST", "/v1/pair", {"code": code}).code == 429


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


# ---- what gets in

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


def test_a_failure_says_nothing_about_the_host(srv, monkeypatch):
    token = paired(srv)
    monkeypatch.setattr(phone_answers, "questions", lambda: 1 / 0)
    r = call(srv, "GET", "/v1/questions", token=token)
    assert r.code == 500 and "division" not in json.dumps(r.doc)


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


def test_a_retry_gets_the_first_result_and_runs_once(srv):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    first = send(srv, token, shown, "Retry it")
    at = rec_of(q["id"])["answered_ns"]
    again = send(srv, token, shown, "Retry it")
    assert (first.code, first.doc) == (again.code, again.doc) and rec_of(q["id"])["answered_ns"] == at
    assert send(srv, token, shown, "Leave it").code == 409


def test_a_changed_question_is_refused(srv):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    with decisions.book() as recs:
        recs[-1]["sha"] = "f" * 40  # same words, another commit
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


def test_an_answer_chief_must_act_on_is_held_for_now(srv, monkeypatch):
    q, token = ask(), paired(srv)
    shown = listed(srv, token)[0]
    assert shown["typed_held"] == phone_answers.NEEDS_CHIEF
    assert send(srv, token, shown, "Do something else").code == 403
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)
    assert send(srv, token, shown, "Retry it").doc["why"] == phone_answers.NEEDS_CHIEF
    assert rec_of(q["id"])["answer"] is None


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
    assert phone_api.check()["next"].startswith("Give it an address")
    served["doc"] = web | {"AllowFunnel": {"box.tail1.ts.net:8443": True}}
    assert "Funnel" in phone_api.check()["next"] and phone_api.main(["pair"]) == 2
    served["doc"] = web
    assert phone_api.check()["url"] == "https://box.tail1.ts.net:8443" and phone_api.check()["next"].startswith("Pair")
    capsys.readouterr()
    assert phone_api.main(["pair", "--url", "http://x"]) == 2 and phone_api.main(["pair"]) == 0
    link = next(line.strip() for line in capsys.readouterr().out.splitlines() if "greenlight://pair?" in line)
    code = link.split("code=")[1]
    assert call(srv, "POST", "/v1/pair", {"code": code, "name": "A"}).code == 200
    assert phone_api.main(["check"]) == 0 and phone_api.main(["check", "--json"]) == 0 and phone_api.main(["devices"]) == 0
    with phone_api._devices() as doc:
        device = doc["devices"][0]["id"]
    assert phone_api.main(["revoke", device]) == 0 and phone_api.main(["revoke", device]) == 1 and phone_api.main(["devices"]) == 0


@pytest.mark.parametrize("change,code", [("off", 0), ("update", phone_api.UPDATED)])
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
        else:
            stamp["v"] = ("a", 2)
        assert out.result(timeout=5) == code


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
