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
import phone_live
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
        rec = decisions.record(f"SECRET question {n}?", "ping", f"@t:{n}", [], kind) | {
            "id": f"q{n}", "attention": {"why": "blocking", "ts": more.get("ts", int(time.time())), "stuck": []}} | more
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
    ask(1, kind="cleanup", attention=None)  # attention.py hasn't said it interrupts you
    ask(2, deadline={"at": time.time() + 900, "label": "14:00", "choice": "yes"})  # answers itself
    tick()
    assert host.sent == []
    ask(3, kind="cleanup")  # once attention.py marks it interrupting, kind no longer suppresses it
    tick()
    assert [b["question"] for _, _, b in host.sent] == ["q3"]


def test_a_reminder_is_a_second_push_and_both_come_down_as_one(host):
    ask(1)
    tick()
    with decisions.book() as recs:
        recs[0]["attention"] |= {"reminded": int(time.time())}
    tick()
    tick()
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q1+"]
    assert [b["question"] for _, _, b in host.sent] == ["q1", "q1"]
    settle(1)
    tick()
    assert [b["closed"] for _, _, b in host.sent[2:]] == [["q1"]]


def test_superseded_question_does_not_rebuzz_phone_and_reminder_pushes_current_id(host, monkeypatch):
    import attention
    import fullsend
    import peers

    now = time.time()
    rows = [
        {"id": "w1", "name": "ws1", "path": "/w/1", "project": "acme/app", "forge": "github", "branch": "b1", "goal": "",
         "next": {"owner": "me", "step": "threads", "action": ""}, "mr": {"iid": 1, "ref": "#1", "state": "opened", "target_branch": "main"}},
        {"id": "w2", "name": "ws2", "path": "/w/2", "project": "acme/app", "forge": "github", "branch": "b2", "goal": "",
         "next": {"owner": "me", "step": "threads", "action": ""}, "mr": {"iid": 2, "ref": "#2", "state": "opened", "target_branch": "b1"}},
    ]
    (host.home / "last.json").write_text(json.dumps({"rows": rows}))
    monkeypatch.setattr(fullsend, "members", dict)
    monkeypatch.setattr(peers, "read_cache", lambda: {"peers": {}})
    with decisions.book() as recs:
        recs.append(decisions.record("SECRET q1?", "ping", "w1", ["ws1"], "agent-stalled") | {"id": "q1", "worktree_id": "w1"})
    assert attention.check(now) == ["blocking"]
    tick(now)
    assert [b["question"] for _, _, b in host.sent] == ["q1"]

    # Supersede q1 with q2 (same question re-asked): even if phone_push ticks BEFORE attention.check()
    # (normal 5s race or during away hours), the phone gets the live id q2 quietly (no second buzz) and dead q1 is retracted.
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q1 reworded?", "ping", "w1", ["ws1"], "agent-stalled") | {"id": "q2", "worktree_id": "w1"})
    tick(now + 30)  # before attention.check() runs
    assert len(host.sent) == 3
    _, q_headers, q_body = host.sent[1]
    assert q_body["question"] == "q2" and "sound" not in q_body["aps"] and q_body["aps"]["interruption-level"] == "passive"
    assert (q_headers["apns-push-type"], q_headers["apns-priority"], q_headers["apns-collapse-id"]) == ("alert", "5", "q1")
    assert host.sent[2][2]["closed"] == ["q1"]
    assert attention.check(now + 60) == []
    tick(now + 60)
    assert len(host.sent) == 3  # idempotent: no duplicate quiet push or closure

    # Another workspace gets stuck: one reminder buzzes with the live question id (q2) and replaces q1 in told
    rows.append({"id": "w3", "name": "ws3", "path": "/w/3", "project": "acme/app", "forge": "github", "branch": "b3", "goal": "",
                 "next": {"owner": "me", "step": "threads", "action": ""}, "mr": {"iid": 3, "ref": "#3", "state": "opened", "target_branch": "b1"}})
    (host.home / "last.json").write_text(json.dumps({"rows": rows}))
    assert attention.check(now + 120) == ["reminder"]
    tick(now + 120)
    assert len(host.sent) == 4
    _, r_headers, r_body = host.sent[3]
    assert r_body["question"] == "q2" and r_body["aps"]["sound"] == "default"
    assert (r_headers["apns-push-type"], r_headers["apns-priority"], r_headers["apns-collapse-id"]) == ("alert", "10", "q1+")
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q1+"]
        assert doc["devices"][0]["push"]["ids"] == {"q1": ["q2"]}

    # Closing q2 takes down q2 cleanly (q1 was already retracted when q2 replaced it)
    settle(2)
    tick(now + 180)
    assert [b["closed"] for _, _, b in host.sent[4:]] == [["q2"]]
    with phone_api._devices() as doc:
        assert "ids" not in doc["devices"][0]["push"]


def test_superseded_before_first_push_closes_pushed_id(host):
    now = time.time()
    ask(1, key="w1", attention={"why": "blocking", "ts": int(now), "stuck": ["w2"], "origin": "q1"})
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q1 reworded?", "ping", "w1", [], "agent-stuck") | {"id": "q2"})
    # q1 was never pushed before being superseded; phone receives q2 and closes q2
    tick(now + 10)
    assert [b["question"] for _, _, b in host.sent] == ["q2"]
    settle(2)
    tick(now + 20)
    assert [b["closed"] for _, _, b in host.sent[1:]] == [["q2"]]


def test_superseded_by_deadline_question_does_not_push_and_closes_old(host):
    now = time.time()
    # Unpushed q1 superseded by a deadline question q2: q2 answers itself, so the phone must not buzz.
    ask(1, key="w1", attention={"why": "blocking", "ts": int(now), "stuck": ["w2"], "origin": "q1"})
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q1?", "ping", "w1", [], "agent-stuck") | {"id": "q2", "deadline": {"at": int(now) + 900}})
    tick(now + 10)
    assert host.sent == []

    # Already-pushed q3 superseded by a deadline question q4: q3's notification comes down and q4 does not push.
    ask(3, key="w3", attention={"why": "blocking", "ts": int(now), "stuck": ["w4"], "origin": "q3"})
    tick(now + 20)
    assert [b["question"] for _, _, b in host.sent] == ["q3"]
    with decisions.book() as recs:
        recs[2]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q3?", "ping", "w3", [], "agent-stuck") | {"id": "q4", "deadline": {"at": int(now) + 900}})
    tick(now + 30)
    assert [b["closed"] for _, _, b in host.sent[1:]] == [["q3"]]

    # An open ping that retains its stored attention dict but gains a deadline in-place must not push either.
    ask(5, key="w5", attention={"why": "blocking", "ts": int(now), "stuck": ["w6"], "origin": "q5"}, deadline={"at": int(now) + 900})
    tick(now + 40)
    assert len(host.sent) == 2

    # A pushed superseded replacement (q6 -> q7) that later gains a deadline in-place stays open without
    # active attention under closed origin q6: it must NOT be retracted until q7 actually closes.
    ask(6, key="w6", attention={"why": "blocking", "ts": int(now), "stuck": ["w7"], "origin": "q6"})
    tick(now + 50)
    with decisions.book() as recs:
        next(r for r in recs if r["id"] == "q6")["closed"] = "superseded"
        recs.append(decisions.record("SECRET q6 again?", "ping", "w6", [], "agent-stuck") | {"id": "q7"})
    tick(now + 60)  # quiet update q7 + close q6 -> told=["q6"], ids={"q6": ["q7"]}
    with decisions.book() as recs:
        next(r for r in recs if r["id"] == "q7")["deadline"] = {"at": int(now) + 900}
    before = len(host.sent)
    tick(now + 70)
    assert len(host.sent) == before  # q7 is still open: no premature closed push
    settle(7)
    tick(now + 80)
    assert len(host.sent) == before + 1 and host.sent[before][2]["closed"] == ["q7"]
    with phone_api._devices() as doc:
        assert "q6" not in doc["devices"][0]["push"]["told"]


def test_registering_preserves_and_seeds_superseded_ids(host):
    now = time.time()
    reg = lambda **d: phone_push.register(phone_api._devices, "phone1", {"token": TOKEN, "topic": "a.b", "sandbox": False} | d)  # noqa: E731

    # Same-token re-registration preserves pushed ids from a superseded reminder so close clears the live notification.
    ask(1, key="w1", attention={"why": "blocking", "ts": int(now), "stuck": ["w2"], "origin": "q1"})
    tick(now)
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q1?", "ping", "w1", [], "agent-stuck") | {
            "id": "q2", "attention": {"why": "blocking", "ts": int(now), "stuck": ["w2", "w3"], "origin": "q1", "reminded": int(now) + 10}})
    tick(now + 10)
    assert [b["question"] for _, _, b in host.sent if "question" in b] == ["q1", "q2"]
    assert host.sent[2][2]["closed"] == ["q1"]
    assert reg()  # same token keeps pushed ids ({"q1": ["q2"]})
    settle(2)
    tick(now + 20)
    assert [b["closed"] for _, _, b in host.sent[3:]] == [["q2"]]

    # New-token registration seeds told + ids for an older superseded open question (via attention.sent) without rebuzzing.
    old = int(now) - 60
    ask(3, key="w3", attention={"why": "blocking", "ts": old, "stuck": ["w4"], "origin": "q3"})
    with decisions.book() as recs:
        recs[-1]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q3?", "ping", "w3", [], "agent-stuck") | {"id": "q4"})
    assert reg(token="cd" * 32)
    tick(now + 30)
    assert len(host.sent) == 4  # no duplicate buzz or quiet push for already-seeded q4
    settle(4)
    tick(now + 40)
    assert [b["closed"] for _, _, b in host.sent[4:]] == [["q4"]]


def test_away_hours_hold_it_until_they_end_and_only_if_it_is_still_open(host):
    noon = time.time() // 86400 * 86400 + 12 * 3600
    away.save(NOON | {"start": 660, "end": 780, "interrupt": ["automation-failed"], "at": 2})
    ask(1)
    ask(2)
    ask(3, kind="automation-failed")
    tick(noon)
    # Per the unified attention rule, away hours hold all interrupting alerts regardless of legacy away.interrupt kinds.
    assert host.sent == []
    settle(2)
    tick(noon + 2 * 3600)
    # After away hours end, still-open q1 and q3 are pushed together as an alert; settled q2 is not pushed.
    [(_, headers, body)] = host.sent
    assert (headers["apns-push-type"], headers["apns-priority"]) == ("alert", "10")
    assert body["questions"] == ["q1", "q3"] and body["aps"]["sound"] == "default"
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q1", "q3"]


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
    monkeypatch.setattr(phone_push.phone_chief, "waiting_all", lambda: [waits["on"]] if waits["on"] else [])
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
    monkeypatch.setattr(phone_push.phone_chief, "waiting_all", lambda: ["m1"])
    ask(1)
    ask(2)
    tick()
    tick()
    both, chief = (b for _, _, b in host.sent)
    assert both["aps"]["alert"]["body"] == "2 things need your answer." and "chief" not in both
    assert chief["chief"] == "chief:m1" and "Chief" in chief["aps"]["alert"]["body"]


def test_a_question_that_went_out_is_not_sent_again_when_chiefs_push_fails(host, monkeypatch):
    monkeypatch.setattr(phone_push.phone_chief, "waiting_all", lambda: ["m1"])
    ask(1)
    real, now = phone_push._curl, time.time()
    monkeypatch.setattr(phone_push, "_curl", lambda url, headers, body: (real(url, headers, body), (500, "{}") if "chief" in json.loads(body) else (200, ""))[1])
    tick(now)
    monkeypatch.setattr(phone_push, "_curl", real)
    tick(now + phone_push.RETRY_SECS + 1)
    assert [b.get("question") or b.get("chief") for _, _, b in host.sent] == ["q1", "chief:m1", "chief:m1"]


def test_what_chief_waits_for_when_a_phone_registers_is_on_its_screen_already(host, monkeypatch):
    monkeypatch.setattr(phone_push.phone_chief, "waiting_all", lambda: ["m1"])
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


def test_in_place_reopen_pushes_again_without_intervening_poll_and_ios_fixture_ask_pushes(host, monkeypatch):
    import importlib.util
    from pathlib import Path
    import attention
    import fullsend
    import peers

    now = time.time()
    row = lambda n, on=None: {  # noqa: E731
        "id": f"w{n}", "name": f"ws{n}", "path": f"/w/{n}", "project": "acme/app", "forge": "github", "branch": f"b{n}", "goal": "",
        "next": {"owner": "me", "step": "threads", "action": ""},
        "mr": {"iid": n, "ref": f"#{n}", "state": "opened", "target_branch": f"b{on}" if on else "main"}}
    (host.home / "last.json").write_text(json.dumps({"rows": [row(1), row(2, on=1)]}))
    monkeypatch.setattr(fullsend, "members", dict)
    monkeypatch.setattr(peers, "read_cache", lambda: {"peers": {}})

    qid = decisions.asked("Build failed?\nOptions: Retry | Park", "ping", key="@t:reopen", ws=["ws1"], kind="agent-stalled")
    assert attention.check(now) == ["blocking"]
    tick(now)
    assert [b["question"] for _, _, b in host.sent] == [qid]

    # Fast resolve -> in-place reopen #1 -> re-interrupt WITHOUT an intervening phone_push.tick()
    decisions.resolve("@t:reopen", "fixed")
    got = decisions.match_ping("Build failed?\nOptions: Retry | Park", key="@t:reopen", ws=["ws1"], kind="agent-stalled", now=now + 30)
    assert got["reopened"] and got["id"] == qid
    assert attention.check(now + 60) == ["blocking"]
    tick(now + 60)
    assert [b["question"] for _, _, b in host.sent] == [qid, qid]
    assert all("closed" not in b for _, _, b in host.sent)

    # Consecutive fast reopen #2 (q1#1 -> q1#2 without intervening poll) must NOT emit a racing closed push
    decisions.resolve("@t:reopen", "fixed2")
    got2 = decisions.match_ping("Build failed?\nOptions: Retry | Park", key="@t:reopen", ws=["ws1"], kind="agent-stalled", now=now + 70)
    assert got2["reopened"] and got2["id"] == qid
    assert attention.check(now + 75) == ["blocking"]
    tick(now + 75)
    assert [b["question"] for _, _, b in host.sent] == [qid, qid, qid]
    assert all("closed" not in b for _, _, b in host.sent)

    # Superseding a fast-reopened question quietly replaces qid with live q_sup (no buzz) and retracts dead qid
    q_sup = decisions.asked("Build failed reworded?\nOptions: Retry | Park", "ping", key="@t:reopen", ws=["ws1"], kind="agent-stalled")
    assert q_sup != qid
    tick(now + 80)
    assert len(host.sent) == 5
    _, sup_h, sup_b = host.sent[3]
    assert sup_b["question"] == q_sup and "sound" not in sup_b["aps"] and sup_b["aps"]["interruption-level"] == "passive"
    assert sup_h["apns-collapse-id"] == f"{qid}#2" and host.sent[4][2]["closed"] == [qid]

    # Resolving after reopen + supersede retracts the live q_sup cleanly
    decisions.resolve("@t:reopen", "fixed for good")
    tick(now + 90)
    assert host.sent[-1][2]["closed"] == [q_sup]

    # ios_fixture.Control.ask() seeds attention so iOS push UI tests receive notifications
    spec = importlib.util.spec_from_file_location("ios_fixture_push_test", Path(__file__).resolve().parent / "ios_fixture.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (host.home / mod.OWNED_MARKER).write_text("1")
    real_connect = phone_live.connect
    monkeypatch.setattr(phone_live, "connect", real_connect)  # Control must leave it alone; if it ever doesn't, put it back for the next test in this process
    ctl = mod.Control(host.home, decisions, phone_api)
    try:
        assert phone_live.connect is real_connect
        ctl.stop()  # stop background HTTP + _push threads before testing ask() synchronously
        asked = ctl.ask("job")
    finally:
        ctl.stop()
    before = len(host.sent)
    tick(now + 120)
    assert len(host.sent) == before + 1 and host.sent[-1][2]["question"] == asked["id"]


def test_partial_closure_retry_and_mixed_mapping_batch_boundary(host, monkeypatch):
    # 1. Partial closure + failed replacement: post-push close of q1 fails leaving q1+ -> [q1, q2];
    # then q2 reopens as q2#1; q1 closes, q2 alert fails, then retry succeeds
    now = time.time()
    ask(1, key="w1", attention={"why": "blocking", "ts": int(now), "stuck": ["w2"], "origin": "q1"})
    tick(now)
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q2?", "ping", "w1", [], "agent-stuck") | {
            "id": "q2", "attention": {"why": "blocking", "ts": int(now), "stuck": ["w2", "w3"], "origin": "q1", "reminded": int(now) + 10}})
    calls = 0

    def fail_second(url, headers, body):
        nonlocal calls
        calls += 1
        host.sent.append((url, headers, json.loads(body)))
        return (500, "{}") if calls == 2 else (200, "")

    monkeypatch.setattr(phone_push, "_curl", fail_second)
    tick(now + 10)  # reminder q2 succeeds, post-push close of q1 fails -> told=["q1+"], ids={"q1": ["q1", "q2"]}
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q1+"]
        assert doc["devices"][0]["push"]["ids"] == {"q1": ["q1", "q2"]}
    t_reopen = now + 10 + phone_push.RETRY_SECS
    with decisions.book() as recs:
        recs[1]["attention"] = {"why": "blocking", "ts": int(t_reopen), "stuck": ["w2"], "origin": "q2#1"}
    calls = 0
    tick(t_reopen)
    assert host.sent[-2][2]["closed"] == ["q1"]  # only dead q1 closed; q2 kept under q1+ after alert failed
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q1+"]
        assert doc["devices"][0]["push"]["ids"] == {"q1": ["q2"]}
    monkeypatch.setattr(phone_push, "_curl", lambda u, h, b: (host.sent.append((u, h, json.loads(b))) or (200, "")))
    tick(t_reopen + phone_push.RETRY_SECS)
    assert host.sent[-1][2]["question"] == "q2"
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q2#1"]
        assert doc["devices"][0]["push"]["ids"] == {"q2#1": ["q2"]}
    settle(2)
    tick(t_reopen + 2 * phone_push.RETRY_SECS)
    assert host.sent[-1][2]["closed"] == ["q2"]

    # 2. MAX_IDS closure batch fills before mixed mapping qa+ -> [qa, qb]; qb reopens as qb#1 then is superseded by qc:
    # next tick closes dead qa first, quietly updates qb#1 to live qc, then retracts dead qb
    host.sent.clear()
    with phone_api._devices(write=True) as doc:
        doc["devices"][0]["push"]["told"] = [f"old{i}" for i in range(phone_push.MAX_IDS)] + ["qa+"]
        doc["devices"][0]["push"]["ids"] = {"qa": ["qa", "qb"]}
    ask(10, key="wb", attention={"why": "blocking", "ts": int(now + 200), "stuck": ["w2"], "origin": "qb#1"})
    with decisions.book() as recs:
        recs[-1]["id"] = "qb"
    tick(now + 200)
    assert len(host.sent[0][2]["closed"]) == phone_push.MAX_IDS and host.sent[1][2]["question"] == "qb"
    with phone_api._devices() as doc:
        assert "qa" not in doc["devices"][0]["push"].get("ids", {})  # qb stripped, leaving default qa -> [qa]
    with decisions.book() as recs:
        recs[-1]["closed"] = "superseded"
        recs.append(decisions.record("SECRET qc?", "ping", "wb", [], "agent-stuck") | {"id": "qc"})
    tick(now + 210)
    assert host.sent[2][2]["closed"] == ["qa"]
    assert host.sent[3][2]["question"] == "qc" and "sound" not in host.sent[3][2]["aps"]
    assert host.sent[4][2]["closed"] == ["qb"]
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["ids"] == {"qb#1": ["qc"]}


def test_superseded_chain_quiet_updates_away_hours_and_retry_recovery(host, monkeypatch):
    import phone_answers

    noon = time.time() // 86400 * 86400 + 12 * 3600
    ask(1, key="@auto-fail:orch", kind="automation-failed", attention={"why": "stopped", "ts": int(noon - 600), "stuck": [], "origin": "q1"})
    tick(noon - 600)
    assert len(host.sent) == 1 and host.sent[0][2]["question"] == "q1" and host.sent[0][2]["aps"]["sound"] == "default"

    # Supersede q1 -> q2 -> q3: each replacement updates the phone quietly with the live id, retracts the dead id,
    # never buzzes again, and keeps phone_push ids bounded to the live id (matching GET /v1/questions).
    for prev_i, nxt_i, offset in ((0, 2, -300), (1, 3, -120)):
        with decisions.book() as recs:
            recs[prev_i]["closed"] = "superseded"
            recs.append(decisions.record(f"SECRET fail {nxt_i}?", "ping", "@auto-fail:orch", [], "automation-failed") | {"id": f"q{nxt_i}"})
        before = len(host.sent)
        tick(noon + offset)
        _, hdrs, body = host.sent[before]
        assert body["question"] == f"q{nxt_i}" and "sound" not in body["aps"] and body["aps"]["interruption-level"] == "passive"
        assert (hdrs["apns-push-type"], hdrs["apns-priority"], hdrs["apns-collapse-id"]) == ("alert", "5", "q1")
        assert host.sent[before + 1][2]["closed"] == [f"q{nxt_i - 1}"]
        assert [q["id"] for q in phone_answers.questions()] == [f"q{nxt_i}"]
        with phone_api._devices() as doc:
            assert doc["devices"][0]["push"]["ids"] == {"q1": [f"q{nxt_i}"]}

    # During away hours: an already-told superseded question still gets its quiet id update (no buzz),
    # while an untold new interrupting question stays held until away hours end.
    away.save(NOON | {"start": 660, "end": 780, "at": 2})  # 11:00–13:00 UTC
    with decisions.book() as recs:
        recs[2]["closed"] = "superseded"
        recs.append(decisions.record("SECRET fail 4?", "ping", "@auto-fail:orch", [], "automation-failed") | {"id": "q4"})
    ask(5, key="w5", attention={"why": "blocking", "ts": int(noon), "stuck": ["w6"], "origin": "q5"})
    before = len(host.sent)
    tick(noon)
    assert len(host.sent) == before + 2
    assert host.sent[before][2]["question"] == "q4" and host.sent[before][2]["aps"]["interruption-level"] == "passive"
    assert host.sent[before + 1][2]["closed"] == ["q3"]

    # After a reminder (tag "q1+"), a quiet replacement collapses on "q1+", and transient APNs failures retry cleanly:
    # first fail the quiet update (dead id must NOT be closed), then succeed quiet update + fail post-push close, then retry close only.
    away.save(NOON | {"at": 3})
    with decisions.book() as recs:
        recs[3]["attention"] = {"why": "stopped", "ts": int(noon - 600), "stuck": ["w2"], "origin": "q1", "reminded": int(noon + 10)}
    tick(noon + 10)  # sends q1+ reminder + q5 alert
    with decisions.book() as recs:
        recs[3]["closed"] = "superseded"
        recs.append(decisions.record("SECRET fail 6?", "ping", "@auto-fail:orch", [], "automation-failed") | {"id": "q6"})
    host.says = (500, "{}")
    before = len(host.sent)
    tick(noon + 20)
    assert len(host.sent) == before + 1 and host.sent[before][2]["question"] == "q6"
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["ids"]["q1"] == ["q4"]  # dead q4 not retracted while q6 failed

    attempt = 0

    def fail_post_close(url, headers, body):
        nonlocal attempt
        attempt += 1
        host.sent.append((url, headers, json.loads(body)))
        return (500, "{}") if attempt == 2 else (200, "")

    monkeypatch.setattr(phone_push, "_curl", fail_post_close)
    before = len(host.sent)
    tick(noon + 20 + phone_push.RETRY_SECS)
    assert host.sent[before][1]["apns-collapse-id"] == "q1+" and host.sent[before][2]["question"] == "q6"
    assert host.sent[before + 1][2]["closed"] == ["q4"]
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["ids"]["q1"] == ["q4", "q6"]

    monkeypatch.setattr(phone_push, "_curl", lambda u, h, b: (host.sent.append((u, h, json.loads(b))) or (200, "")))
    before = len(host.sent)
    tick(noon + 20 + 2 * phone_push.RETRY_SECS)
    assert len(host.sent) == before + 1 and host.sent[before][2]["closed"] == ["q4"]  # only close retried; no duplicate quiet push
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["ids"]["q1"] == ["q6"]


def test_new_alerts_precede_failing_quiet_update_and_pending_reminder_refreshes_during_away(host, monkeypatch):
    noon = time.time() // 86400 * 86400 + 12 * 3600
    # 1. Failing quiet replacement must not starve an unrelated urgent new alert in the same tick.
    ask(1, key="w1", attention={"why": "blocking", "ts": int(noon - 600), "stuck": ["w2"], "origin": "q1"})
    tick(noon - 600)
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q1 again?", "ping", "w1", [], "agent-stuck") | {"id": "q2"})
    ask(3, key="w3", attention={"why": "blocking", "ts": int(noon - 300), "stuck": ["w4"], "origin": "q3"})
    calls = 0

    def fail_quiet_only(url, headers, body):
        nonlocal calls
        calls += 1
        doc = json.loads(body)
        host.sent.append((url, headers, doc))
        return (500, "{}") if doc["aps"].get("interruption-level") == "passive" else (200, "")

    monkeypatch.setattr(phone_push, "_curl", fail_quiet_only)
    before = len(host.sent)
    tick(noon - 300)
    assert host.sent[before][2]["question"] == "q3" and host.sent[before][2]["aps"]["sound"] == "default"
    assert host.sent[before + 1][2]["question"] == "q2" and host.sent[before + 1][2]["aps"]["interruption-level"] == "passive"
    with phone_api._devices() as doc:
        assert "q3" in doc["devices"][0]["push"]["told"]  # new alert persisted even though quiet update failed

    # Retry succeeds for the quiet update without re-buzzing q3.
    monkeypatch.setattr(phone_push, "_curl", lambda u, h, b: (host.sent.append((u, h, json.loads(b))) or (200, "")))
    before = len(host.sent)
    tick(noon - 300 + phone_push.RETRY_SECS)
    assert [b.get("question") or b.get("closed") for _, _, b in host.sent[before:]] == ["q2", ["q1"]]

    # 2. Reminder marked right before away hours start, then superseded during away hours:
    # quiet update refreshes live id on existing tag "q3" without buzzing, and loud reminder "q3+" still fires after away ends.
    away.save(NOON | {"start": 660, "end": 780, "at": 2})  # 11:00–13:00 UTC
    with decisions.book() as recs:
        q3 = next(r for r in recs if r["id"] == "q3")
        q3["attention"] |= {"reminded": int(noon - 10), "stuck": ["w4", "w5"]}
        q3["closed"] = "superseded"
        recs.append(decisions.record("SECRET q3 again?", "ping", "w3", [], "agent-stuck") | {"id": "q4"})
    before = len(host.sent)
    tick(noon)
    assert len(host.sent) == before + 2
    _, upd_h, upd_b = host.sent[before]
    assert upd_b["question"] == "q4" and "sound" not in upd_b["aps"] and upd_b["aps"]["interruption-level"] == "passive"
    assert upd_h["apns-collapse-id"] == "q3" and host.sent[before + 1][2]["closed"] == ["q3"]
    with phone_api._devices() as doc:
        assert "q3" in doc["devices"][0]["push"]["told"] and "q3+" not in doc["devices"][0]["push"]["told"]
        assert doc["devices"][0]["push"]["ids"]["q3"] == ["q4"]

    before = len(host.sent)
    tick(noon + 2 * 3600)  # away hours end -> loud reminder fires for live q4
    assert len(host.sent) == before + 1
    _, rem_h, rem_b = host.sent[before]
    assert rem_b["question"] == "q4" and rem_b["aps"]["sound"] == "default" and rem_h["apns-collapse-id"] == "q3+"
    with phone_api._devices() as doc:
        assert "q3+" in doc["devices"][0]["push"]["told"] and doc["devices"][0]["push"]["ids"]["q3"] == ["q4"]


def test_oversized_single_origin_partial_retraction_open_and_closed(host):
    now = time.time()
    # 1. Open origin with MAX_IDS + 5 dead ids plus 1 live id: retracts all dead ids across two ticks, keeps live id.
    dead_open = [f"od{i}" for i in range(phone_push.MAX_IDS + 5)]
    ask(1, key="w1", attention={"why": "blocking", "ts": int(now), "stuck": ["w2"], "origin": "o1"})
    with decisions.book() as recs:
        recs[0]["id"] = "olive"
    with phone_api._devices(write=True) as doc:
        doc["devices"][0]["push"]["told"] = ["o1"]
        doc["devices"][0]["push"]["ids"] = {"o1": [*dead_open, "olive"]}
    tick(now)
    tick(now + 10)
    tick(now + 20)
    assert [b["closed"] for _, _, b in host.sent] == [dead_open[:phone_push.MAX_IDS], dead_open[phone_push.MAX_IDS:]]
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["o1"]
        assert doc["devices"][0]["push"]["ids"] == {"o1": ["olive"]}

    # 2. Closed origin with MAX_IDS + 10 dead ids: keeps told entry until final batch, retracts every dead id once.
    host.sent.clear()
    dead_closed = [f"cd{i}" for i in range(phone_push.MAX_IDS + 10)]
    with phone_api._devices(write=True) as doc:
        doc["devices"][0]["push"]["told"] = ["o1", "c1"]
        doc["devices"][0]["push"]["ids"] = {"o1": ["olive"], "c1": list(dead_closed)}
    tick(now + 30)
    with phone_api._devices() as doc:
        assert "c1" in doc["devices"][0]["push"]["told"]
        assert doc["devices"][0]["push"]["ids"]["c1"] == dead_closed[phone_push.MAX_IDS:]
    tick(now + 40)
    tick(now + 50)
    assert [b["closed"] for _, _, b in host.sent] == [dead_closed[:phone_push.MAX_IDS], dead_closed[phone_push.MAX_IDS:]]
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["o1"]
        assert "c1" not in doc["devices"][0]["push"].get("ids", {})
