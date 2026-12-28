"""Push to the iPhone (phone_push.py): who is told what, once, and what Apple is sent. Apple is a function here; openssl is real."""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

import away
import decisions
import greenlight
import phone_api
import phone_push

TOKEN = "ab" * 32
NOON = {"enabled": True, "start": 0, "end": 0, "tz": "UTC", "interrupt": [], "at": 1}  # holds nothing


@pytest.fixture
def key(tmp_path):
    p = tmp_path / "push.p8"
    subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(p)], check=True, capture_output=True)
    p.chmod(0o600)
    return p


@pytest.fixture
def host(tmp_path, monkeypatch, key):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    monkeypatch.setattr(phone_push, "_quiet", {})
    monkeypatch.setattr(phone_push, "_jwt", ("", 0.0, ""))
    (tmp_path / "config.json").write_text(json.dumps({"away": NOON, "phone": {"enabled": True, "push": {
        "key": str(key), "key_id": "KEY1234567", "team_id": "TEAM123456"}}}))
    h = SimpleNamespace(home=tmp_path, sent=[], says=(200, ""))

    def curl(url, headers, body):
        h.sent.append((url, headers, json.loads(body)))
        return h.says
    monkeypatch.setattr(phone_push, "_curl", curl)
    with phone_api._devices(write=True) as doc:
        doc["devices"] = [{"id": "phone1", "name": "iPhone", "hash": "x", "paired": time.time(), "seen": time.time()}]
    assert phone_push.register(phone_api._devices, "phone1", {"token": TOKEN, "topic": "com.example.app", "sandbox": True})
    return h


def ask(n, kind="agent-stuck", **more):
    with decisions.book() as recs:
        rec = decisions.record(f"SECRET question {n}?", "ping", f"@t:{n}", [], kind) | {"id": f"q{n}"} | more
        recs.append(rec)


def settle(n):
    with decisions.book() as recs:
        next(r for r in recs if r["id"] == f"q{n}")["answer"] = "yes"


def tick(now=None):
    phone_push.tick(phone_api._devices, now)


def test_a_question_is_pushed_once_without_its_words_and_taken_down_when_it_closes(host):
    ask(1)
    tick()
    tick()
    [(url, headers, body)] = host.sent
    assert url == f"https://api.sandbox.push.apple.com/3/device/{TOKEN}"
    assert (headers["apns-topic"], headers["apns-push-type"], headers["apns-priority"]) == ("com.example.app", "alert", "10")
    assert body["question"] == "q1" and body["host"] == "phone1" and body["aps"]["mutable-content"] == 1
    assert "SECRET" not in json.dumps(host.sent)
    settle(1)
    tick()
    tick()
    [_, (_, headers, body)] = host.sent
    assert (headers["apns-push-type"], headers["apns-priority"]) == ("background", "5")
    assert body == {"aps": {"content-available": 1}, "host": "phone1", "closed": ["q1"]}


def test_several_at_once_are_one_push(host):
    ask(1)
    ask(2)
    tick()
    [(_, _, body)] = host.sent
    assert body["aps"]["alert"]["body"] == "2 things need your answer." and "question" not in body
    assert body["questions"] == ["q1", "q2"]  # so the phone can take it down once these are settled


def test_every_question_is_in_a_push_and_no_push_takes_anothers_place(host):
    for n in range(phone_push.MAX_IDS + 5):
        ask(n)
    for _ in range(3):
        tick()
    batches = [b["questions"] for _, _, b in host.sent]
    assert [len(b) for b in batches] == [phone_push.MAX_IDS, 5] and len({i for b in batches for i in b}) == phone_push.MAX_IDS + 5
    assert len({h["apns-collapse-id"] for _, h, _ in host.sent}) == 2


def test_closures_past_what_one_push_holds_go_in_the_next(host):
    ids = [f"q{n}" for n in range(phone_push.MAX_IDS + 10)]
    with phone_api._devices(write=True) as doc:
        doc["devices"][0]["push"]["told"] = ids
    for _ in range(3):
        tick()
    assert [b["closed"] for _, _, b in host.sent] == [ids[:phone_push.MAX_IDS], ids[phone_push.MAX_IDS:]]
    assert len({h["apns-collapse-id"] for _, h, _ in host.sent}) == 2  # or Apple drops the first for a phone that's off


def test_only_what_blocks_you(host):
    ask(1, kind="cleanup")  # waits in the Decision Queue
    ask(2, deadline={"at": time.time() + 900, "label": "14:00", "choice": "yes"})  # answers itself
    tick()
    assert host.sent == []


def test_away_hours_hold_it_until_they_end_and_only_if_it_is_still_open(host):
    noon = time.time() // 86400 * 86400 + 12 * 3600
    away.save(NOON | {"start": 660, "end": 780, "interrupt": ["automation-failed"], "at": 2})
    ask(1)
    ask(2)
    ask(3, kind="automation-failed")
    tick(noon)
    assert [b["question"] for _, _, b in host.sent] == ["q3"]
    settle(2)
    tick(noon + 2 * 3600)
    assert [b.get("question") for _, _, b in host.sent] == ["q3", "q1"]


def test_a_dead_token_is_dropped_and_a_blip_is_tried_again_later(host):
    ask(1)
    now = time.time()
    host.says = (500, "{}")
    tick(now)
    tick(now + 5)
    assert len(host.sent) == 1
    host.says = (200, "")
    tick(now + phone_push.RETRY_SECS)
    assert len(host.sent) == 2
    ask(2)
    host.says = (410, '{"reason": "Unregistered"}')
    tick(now + 120)
    tick(now + 125)
    assert len(host.sent) == 3
    with phone_api._devices() as doc:
        assert "push" not in doc["devices"][0]


def test_one_phone_apple_refuses_does_not_quiet_the_others(host):
    with phone_api._devices(write=True) as doc:
        doc["devices"].append({"id": "phone2", "name": "iPhone", "hash": "y", "paired": time.time(), "seen": time.time()})
    phone_push.register(phone_api._devices, "phone2", {"token": "cd" * 32, "topic": "com.example.app", "sandbox": True})
    ask(1)
    now = time.time()
    host.says = (500, "{}")
    tick(now)
    assert [u[-64:] for u, _, _ in host.sent] == [TOKEN, "cd" * 32]  # each was tried
    phone_push._quiet.pop("phone2")
    host.says = (200, "")
    tick(now + 5)
    assert [u[-64:] for u, _, _ in host.sent[2:]] == ["cd" * 32]


def test_chief_waiting_for_your_ok_is_pushed_once_and_taken_down(host, monkeypatch):
    waits = {"on": None}
    monkeypatch.setattr(phone_push.phone_chief, "waiting", lambda: waits["on"])
    tick()
    waits["on"] = "m1"
    noon = time.time() // 86400 * 86400 + 12 * 3600
    away.save(NOON | {"start": 660, "end": 780, "at": 2})
    tick(noon)
    assert host.sent == []
    tick(noon + 2 * 3600)
    tick(noon + 2 * 3600 + 5)
    waits["on"] = None
    tick(noon + 2 * 3600 + 10)
    first, last = (b for _, _, b in host.sent)
    assert first["chief"] == "chief:m1" and "question" not in first and "category" not in first["aps"]
    assert last["closed"] == ["chief:m1"]


def test_chief_waiting_and_a_question_due_together_are_two_pushes(host, monkeypatch):
    monkeypatch.setattr(phone_push.phone_chief, "waiting", lambda: "m1")
    ask(1)
    ask(2)
    tick()
    tick()
    both, chief = (b for _, _, b in host.sent)
    assert both["aps"]["alert"]["body"] == "2 things need your answer." and "chief" not in both
    assert chief["chief"] == "chief:m1" and "Chief" in chief["aps"]["alert"]["body"]


def test_what_chief_waits_for_when_a_phone_registers_is_on_its_screen_already(host, monkeypatch):
    monkeypatch.setattr(phone_push.phone_chief, "waiting", lambda: "m1")
    phone_push.register(phone_api._devices, "phone1", {"token": "ef" * 32, "topic": "a.b", "sandbox": False})
    tick()
    assert host.sent == []


def test_registering(host):
    ask(1)
    reg = lambda **d: phone_push.register(phone_api._devices, "phone1", {"token": TOKEN, "topic": "a.b", "sandbox": False} | d)  # noqa: E731
    assert reg()  # the same token: what it was told stays, so q1 is still news
    tick()
    assert len(host.sent) == 1 and host.sent[0][0].startswith("https://api.push.apple.com/")
    ask(2, ts=int(time.time()) - 60)
    ask(4)
    assert reg(token="cd" * 32)  # a new one: what's open now is on its screen, but what came a moment ago may not be
    tick()
    assert len(host.sent) == 2 and host.sent[1][2]["questions"] == ["q1", "q4"]
    assert not any([reg(token="../x"), reg(token=None), reg(topic='a"b'), reg(sandbox="no")])
    assert reg(token="")
    ask(3)
    tick()
    assert len(host.sent) == 2


def test_the_signature_is_one_apple_can_check(host, key, tmp_path):
    cfg = phone_push.settings()
    jwt = phone_push.token(cfg, now=1000)
    assert phone_push.token(cfg, now=1000 + phone_push.JWT_SECS - 1) == jwt != phone_push.token(cfg, now=1000 + phone_push.JWT_SECS)
    head, claims, sig = (base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)) for p in jwt.split("."))
    assert json.loads(head) == {"alg": "ES256", "kid": "KEY1234567"} and json.loads(claims) == {"iss": "TEAM123456", "iat": 1000}
    assert len(sig) == 64

    def integer(raw):
        raw = raw.lstrip(b"\0") or b"\0"
        raw = b"\0" + raw if raw[0] & 0x80 else raw
        return bytes([2, len(raw)]) + raw
    der = integer(sig[:32]) + integer(sig[32:])
    (tmp_path / "sig").write_bytes(bytes([0x30, len(der)]) + der)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(tmp_path / "pub")], check=True, capture_output=True)
    r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(tmp_path / "pub"), "-signature", str(tmp_path / "sig")],
                       input=jwt.rpartition(".")[0].encode(), capture_output=True, check=False)
    assert r.returncode == 0, r.stdout


def test_short_integers_in_a_signature_are_padded():
    der = bytes([0x30, 2 + 31 + 2 + 33, 2, 31]) + b"\x01" * 31 + bytes([2, 33, 0]) + b"\xff" * 32
    assert phone_push._raw_signature(der) == b"\0" + b"\x01" * 31 + b"\xff" * 32


@pytest.mark.parametrize("der", [b"", b"\x30\x02", bytes([0x30, 0, 2, 255]) + b"\x01" * 252, b"\xff" * 256])
def test_another_kind_of_key_is_named_as_the_trouble(der):
    with pytest.raises(ValueError, match="P-256"):
        phone_push._raw_signature(der)


def test_settings_that_are_missing_or_wrong(host, key):
    def put(push):
        (host.home / "config.json").write_text(json.dumps({"phone": {"enabled": True} | ({"push": push} if push is not None else {})}))
    good = {"key": str(key), "key_id": "KEY1234567", "team_id": "TEAM123456"}
    put(None)
    assert phone_push.settings() is None and phone_push.test(phone_api._devices) == 2
    for bad in ({}, "x", good | {"key_id": "short"}, good | {"key": "/nowhere"}, {"key": str(key)}):
        put(bad)
        with pytest.raises(ValueError):
            phone_push.settings()
    put(good)
    key.chmod(0o644)
    with pytest.raises(ValueError, match="chmod 600"):
        phone_push.settings()


def test_the_test_push(host, capsys):
    assert phone_push.test(phone_api._devices) == 0
    assert "Apple took it" in capsys.readouterr().out
    host.says = (403, '{"reason": "InvalidProviderToken"}')
    assert phone_push.test(phone_api._devices) == 1
    assert "InvalidProviderToken" in capsys.readouterr().out


def test_a_phone_whose_pairing_ended_gets_no_push(host):
    ask(1)
    with phone_api._devices(write=True) as doc:
        doc["devices"][0]["paired"] -= phone_api.PAIRED_SECS + 1
    tick()
    assert host.sent == []


def test_a_phone_nobody_allowed_gets_no_push_and_is_named_as_such(host, capsys):
    got = phone_api.redeem(phone_api.new_code(), "New phone")
    assert got["pending"]
    assert phone_push.test(phone_api._devices) == 1
    assert f"New phone: not sent, it isn't allowed yet; run phone_api.py allow {got['device']}" in capsys.readouterr().out


def test_curl_gets_everything_on_stdin(tmp_path, monkeypatch):
    fake = tmp_path / "curl"
    fake.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/argv\ncat > {tmp_path}/stdin\nprintf \'{{"reason":"x"}}\\n410\'\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    assert shutil.which("curl") == str(fake)
    assert phone_push._curl("https://example.com", {"authorization": "bearer hidden"}, '{"a":"b\\"c"}') == (410, '{"reason":"x"}')
    assert "hidden" not in (tmp_path / "argv").read_text() and "bearer hidden" in (tmp_path / "stdin").read_text()
