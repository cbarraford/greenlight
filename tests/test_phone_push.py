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
    monkeypatch.setattr(phone_push, "_quiet_until", 0.0)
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
    ask(1, attention=None)  # attention.py hasn't said it interrupts you
    tick()
    assert host.sent == []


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
    # (normal 5s race or during away hours), neither a spurious close nor a duplicate buzz is sent.
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q1 reworded?", "ping", "w1", ["ws1"], "agent-stalled") | {"id": "q2", "worktree_id": "w1"})
    tick(now + 30)  # before attention.check() runs
    assert len(host.sent) == 1
    assert attention.check(now + 60) == []
    tick(now + 60)
    assert len(host.sent) == 1  # no closure and no duplicate buzz

    # Another workspace gets stuck: one reminder pushes the live question id (q2) and replaces q1 in told
    rows.append({"id": "w3", "name": "ws3", "path": "/w/3", "project": "acme/app", "forge": "github", "branch": "b3", "goal": "",
                 "next": {"owner": "me", "step": "threads", "action": ""}, "mr": {"iid": 3, "ref": "#3", "state": "opened", "target_branch": "b1"}})
    (host.home / "last.json").write_text(json.dumps({"rows": rows}))
    assert attention.check(now + 120) == ["reminder"]
    tick(now + 120)
    assert [b["question"] for _, _, b in host.sent] == ["q1", "q2"]
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q1+"]

    # Closing q2 takes down BOTH q1 (initial push) and q2 (reminder push)
    settle(2)
    tick(now + 180)
    assert [b["closed"] for _, _, b in host.sent[2:]] == [["q1", "q2"]]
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


def test_registering_preserves_and_seeds_superseded_ids(host):
    now = time.time()
    reg = lambda **d: phone_push.register(phone_api._devices, "phone1", {"token": TOKEN, "topic": "a.b", "sandbox": False} | d)  # noqa: E731

    # Same-token re-registration preserves pushed ids from a superseded reminder so close clears both notifications.
    ask(1, key="w1", attention={"why": "blocking", "ts": int(now), "stuck": ["w2"], "origin": "q1"})
    tick(now)
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q1?", "ping", "w1", [], "agent-stuck") | {
            "id": "q2", "attention": {"why": "blocking", "ts": int(now), "stuck": ["w2", "w3"], "origin": "q1", "reminded": int(now) + 10}})
    tick(now + 10)
    assert [b["question"] for _, _, b in host.sent] == ["q1", "q2"]
    assert reg()  # same token keeps pushed ids
    settle(2)
    tick(now + 20)
    assert [b["closed"] for _, _, b in host.sent[2:]] == [["q1", "q2"]]

    # New-token registration seeds told + ids for an older superseded open question (via attention.sent) without rebuzzing.
    old = int(now) - 60
    ask(3, key="w3", attention={"why": "blocking", "ts": old, "stuck": ["w4"], "origin": "q3"})
    with decisions.book() as recs:
        recs[-1]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q3?", "ping", "w3", [], "agent-stuck") | {"id": "q4"})
    assert reg(token="cd" * 32)
    tick(now + 30)
    assert len(host.sent) == 3  # no duplicate buzz for q4
    settle(4)
    tick(now + 40)
    assert [b["closed"] for _, _, b in host.sent[3:]] == [["q4"]]


def test_away_hours_hold_it_until_they_end_and_only_if_it_is_still_open(host):
    noon = time.time() // 86400 * 86400 + 12 * 3600
    away.save(NOON | {"start": 660, "end": 780, "interrupt": ["automation-failed"], "at": 2})
    ask(1)
    ask(2)
    ask(3, kind="automation-failed")
    tick(noon)
    assert host.sent == []  # no kind is exempt
    settle(2)
    tick(noon + 2 * 3600)
    assert [b["questions"] for _, _, b in host.sent] == [["q1", "q3"]]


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

    # Superseding a fast-reopened question must NOT emit a spurious close for the earlier bare generation
    q_sup = decisions.asked("Build failed reworded?\nOptions: Retry | Park", "ping", key="@t:reopen", ws=["ws1"], kind="agent-stalled")
    assert q_sup != qid
    tick(now + 80)
    assert len(host.sent) == 3  # no spurious close and no duplicate buzz

    # Resolving after reopen + supersede retracts once, cleanly
    decisions.resolve("@t:reopen", "fixed for good")
    tick(now + 90)
    assert host.sent[-1][2]["closed"] == [qid]

    # ios_fixture.Control.ask() seeds attention so iOS push UI tests receive notifications
    spec = importlib.util.spec_from_file_location("ios_fixture_push_test", Path(__file__).resolve().parent / "ios_fixture.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (host.home / mod.OWNED_MARKER).write_text("1")
    ctl = mod.Control(host.home, decisions, phone_api)
    try:
        ctl.stop()  # stop background HTTP + _push threads before testing ask() synchronously
        asked = ctl.ask("job")
    finally:
        ctl.stop()
    before = len(host.sent)
    tick(now + 120)
    assert len(host.sent) == before + 1 and host.sent[-1][2]["question"] == asked["id"]


def test_partial_closure_retry_and_mixed_mapping_batch_boundary(host, monkeypatch):
    # 1. Partial closure + failed replacement: a+ owns [qa, qb]; qb reopens as qb#1; qa closes, qb alert fails, then retry succeeds
    now = time.time()
    ask(1, key="w1", attention={"why": "blocking", "ts": int(now), "stuck": ["w2"], "origin": "q1"})
    tick(now)
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
        recs.append(decisions.record("SECRET q2?", "ping", "w1", [], "agent-stuck") | {
            "id": "q2", "attention": {"why": "blocking", "ts": int(now), "stuck": ["w2", "w3"], "origin": "q1", "reminded": int(now) + 10}})
    tick(now + 10)  # told=["q1+"], ids={"q1": ["q1", "q2"]}
    with decisions.book() as recs:
        recs[1]["attention"] = {"why": "blocking", "ts": int(now + 20), "stuck": ["w2"], "origin": "q2#1"}
    calls = 0

    def fail_second(url, headers, body):
        nonlocal calls
        calls += 1
        host.sent.append((url, headers, json.loads(body)))
        return (500, "{}") if calls == 2 else (200, "")

    monkeypatch.setattr(phone_push, "_curl", fail_second)
    tick(now + 20)
    assert host.sent[-2][2]["closed"] == ["q1"]  # only dead q1 closed; q2 kept under q1+ after alert failed
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q1+"]
        assert doc["devices"][0]["push"]["ids"] == {"q1": ["q2"]}
    monkeypatch.setattr(phone_push, "_curl", lambda u, h, b: (host.sent.append((u, h, json.loads(b))) or (200, "")))
    tick(now + 20 + phone_push.RETRY_SECS)
    assert host.sent[-1][2]["question"] == "q2"
    with phone_api._devices() as doc:
        assert doc["devices"][0]["push"]["told"] == ["q2#1"]
        assert doc["devices"][0]["push"]["ids"] == {"q2#1": ["q2"]}
    settle(2)
    tick(now + 100)
    assert host.sent[-1][2]["closed"] == ["q2"]

    # 2. MAX_IDS closure batch fills before mixed mapping qa+ -> [qa, qb]; qb reopens as qb#1 then is superseded by qc:
    # next tick closes ONLY dead qa and never retracts still-active qb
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
    assert host.sent[-1][2]["closed"] == ["qa"]  # never retracts qb while qc inherits qb#1
