"""Tests for shared Chief chat tabs (scripts/chat_tabs.py, phone_chief.py, phone_api.py)."""
from __future__ import annotations

import json
import time

import pytest

import chat_tabs
import phone_chief
from test_phone_api import call, home, paired, srv  # noqa: F401 - fixtures
from test_phone_chief import chief, heard  # noqa: F401 - fixtures


def _chief_get(srv, token, tab=None):  # noqa: F811
    path = f"/v1/chief?tab={tab}" if tab else "/v1/chief"
    return call(srv, "GET", path, token=token)


def _settled(srv, token, tab="main", state="done", secs=60):  # noqa: F811
    end = time.monotonic() + secs
    last = None
    while time.monotonic() < end:
        msgs = _chief_get(srv, token, tab=tab).doc["messages"]
        last = msgs[-1] if msgs else {}
        if (last.get("reply") or {}).get("state") == state and (
            state == "running" or not phone_chief._alive(last["reply"]["turn"], tab)
        ):
            return last
        time.sleep(0.05)
    raise AssertionError(f"never {state} in {tab}: {last}")


def test_chat_tabs_cli_and_registry_lifecycle(home, capfd):  # noqa: F811
    assert chat_tabs.load()[0]["id"] == "main"
    assert chat_tabs.main(["list"]) == 0
    listed = json.loads(capfd.readouterr().out)
    assert [t["id"] for t in listed["tabs"]] == ["main"]

    assert chat_tabs.main(["add", "--title", "Deploy check"]) == 0
    added = json.loads(capfd.readouterr().out)
    assert added["ok"] is True and added["tab"]["id"] == "tab-1" and added["tab"]["title"] == "Deploy check"

    # Outbox notified open Mac clients
    outbox = (home / "outbox.jsonl").read_text(encoding="utf-8").splitlines()
    assert any("chat_tabs" in line and "Deploy check" in line for line in outbox)

    # Corrupt file is set aside and recovers to main
    (home / "chat-tabs.json").write_text("{broken", encoding="utf-8")
    assert [t["id"] for t in chat_tabs.load()] == ["main"]

    # Add a tab without explicit title -> auto-title fills it once, manual rename overrides and isn't clobbered
    r2 = chat_tabs.add()
    tid = r2["tab"]["id"]
    assert r2["tab"]["title"] == "Tab 2"
    chat_tabs.rename(tid, "Check CI on PR #42 please", auto=True)
    assert next(t for t in chat_tabs.load() if t["id"] == tid)["title"].startswith("Check CI on PR")
    chat_tabs.reset_auto_title(tid)
    assert next(t for t in chat_tabs.load() if t["id"] == tid)["title"] == "Tab 2"
    chat_tabs.rename(tid, "Custom Name")
    chat_tabs.rename(tid, "Should not overwrite", auto=True)
    assert next(t for t in chat_tabs.load() if t["id"] == tid)["title"] == "Custom Name"

    # Cannot close the last remaining tab
    assert chat_tabs.close(tid)["ok"] is True
    last_close = chat_tabs.close("main")
    assert last_close["ok"] is False and "last tab" in last_close["error"]

    # Invalid IDs rejected
    assert not chat_tabs.valid_id("../etc")
    assert not chat_tabs.valid_id("chat-1")
    with pytest.raises(ValueError):
        chat_tabs.mac_dir("../etc")
    with pytest.raises(ValueError):
        chat_tabs.phone_dir("TAB-1")


def test_max_tabs_limit(home):  # noqa: F811
    for _ in range(chat_tabs.MAX_TABS - 1):
        assert chat_tabs.add()["ok"] is True
    over = chat_tabs.add()
    assert over["ok"] is False and str(chat_tabs.MAX_TABS) in over["error"]


def test_phone_api_tabs_isolated_concurrent_turns_and_badges(srv, chief, home):  # noqa: F811
    token = paired(srv)
    # Initial GET returns main tab
    r0 = _chief_get(srv, token)
    assert r0.code == 200 and r0.doc["tab"] == "main"
    assert [t["id"] for t in r0.doc["tabs"]] == ["main"]

    # Add second tab via HTTP
    created = call(srv, "POST", "/v1/chief/tabs", {}, token)
    assert created.code == 200 and created.doc["did"] == "created"
    tab2 = created.doc["tab"]["id"]
    assert tab2 == "tab-1"

    # Start a long-running question in main ("please wait")
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-main-1", "text": "Is it green? please wait", "tab": "main"}, token).code == 200
    _settled(srv, token, tab="main", state="running")

    # While main is running, send and complete a message in tab-1 independently!
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-tab2-1", "text": "Hello from tab two", "tab": tab2}, token).code == 200
    m2 = _settled(srv, token, tab=tab2, state="done")
    assert m2["text"] == "Hello from tab two" and m2["reply"]["text"]

    # Inspect GET /v1/chief?tab=tab-1 while main is still running: main shows running=True, tab2 is auto-titled
    snap_tab2 = _chief_get(srv, token, tab=tab2).doc
    assert snap_tab2["tab"] == tab2 and len(snap_tab2["messages"]) == 1
    by_id = {t["id"]: t for t in snap_tab2["tabs"]}
    assert by_id["main"]["running"] is True
    assert by_id[tab2]["running"] is False and by_id[tab2]["title"] == "Hello from tab two"
    assert by_id[tab2]["reply_at"] > 0

    # Release main's reply while still looking at tab2: main's answer stays in main and marks asking=True (Options: Yes | No)
    (chief / "go").touch()
    m1 = _settled(srv, token, tab="main", state="done")
    assert m1["reply"]["options"] == ["Yes", "No"]

    snap_after = _chief_get(srv, token, tab=tab2).doc
    assert len(snap_after["messages"]) == 1  # main's reply did NOT bleed into tab2
    by_id_after = {t["id"]: t for t in snap_after["tabs"]}
    assert by_id_after["main"]["running"] is False
    assert by_id_after["main"]["asking"] is True
    assert by_id_after["main"]["reply_at"] > 0

    # Close tab2: removes both Mac and phone folders and refuses subsequent sends to tab2 with 409 gone
    (home / f"chat-{tab2}").mkdir(exist_ok=True)
    closed = call(srv, "DELETE", f"/v1/chief/tabs/{tab2}", token=token)
    assert closed.code == 200 and closed.doc["did"] == "closed"
    assert not (home / f"chat-{tab2}").exists()
    assert not (home / f"chat-phone-{tab2}").exists()

    gone_send = call(srv, "POST", "/v1/chief/send", {"id": "msg-tab2-late", "text": "Late", "tab": tab2}, token)
    assert gone_send.code == 409 and gone_send.doc["did"] == "gone"

    # GET for a closed tab falls back cleanly to main
    fallback = _chief_get(srv, token, tab=tab2)
    assert fallback.code == 200 and fallback.doc["tab"] == "main" and len(fallback.doc["messages"]) == 1

    # Cannot close the last remaining tab
    last = call(srv, "DELETE", "/v1/chief/tabs/main", token=token)
    assert last.code == 409 and last.doc["did"] == "failed"

    # Invalid tab IDs refused with 400
    assert _chief_get(srv, token, tab="../bad").code == 400
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-bad-1", "text": "Hi", "tab": "../bad"}, token).code == 400
    assert call(srv, "DELETE", "/v1/chief/tabs/not-valid", token=token).code == 400


def test_phone_chief_waiting_checks_non_main_tabs(srv, chief):  # noqa: F811
    token = paired(srv)
    tab2 = call(srv, "POST", "/v1/chief/tabs", {}, token).doc["tab"]["id"]
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-appr-1", "text": "Please add a task", "tab": tab2}, token).code == 200
    m = _settled(srv, token, tab=tab2, state="done")
    assert m["reply"]["approvals"]
    w = phone_chief.waiting()
    assert w is not None and w.startswith(f"{tab2}:")
    by_id = {t["id"]: t for t in _chief_get(srv, token, tab="main").doc["tabs"]}
    assert by_id[tab2]["asking"] is True and by_id["main"]["asking"] is False


def test_host_tabs_cli_select_rename_and_self_close(srv, home, monkeypatch, capfd):  # noqa: F811
    token = paired(srv)
    # CLI can create with --select, rename, select, and close tabs
    assert chat_tabs.main(["add", "--title", "Release", "--select"]) == 0
    added = json.loads(capfd.readouterr().out)
    assert added["ok"] is True and added["selected"] == "tab-1" and added["select_seq"] == 1

    # /v1/chief exposes selected + select_seq so iPhone follows host tab switches
    snap = _chief_get(srv, token, tab="main").doc
    assert snap["selected"] == "tab-1" and snap["select_seq"] == 1

    assert chat_tabs.main(["rename", "tab-1", "v2.0 Release"]) == 0
    assert json.loads(capfd.readouterr().out)["ok"] is True
    assert next(t for t in chat_tabs.load() if t["id"] == "tab-1")["title"] == "v2.0 Release"

    assert chat_tabs.main(["select", "main"]) == 0
    sel = json.loads(capfd.readouterr().out)
    assert sel["ok"] is True and sel["selected"] == "main" and sel["select_seq"] == 2
    outbox_lines = (home / "outbox.jsonl").read_text(encoding="utf-8").splitlines()
    assert any('"chat_tab_select": {"id": "main", "seq": 2}' in ln for ln in outbox_lines)

    # Self-closing safety: closing the tab a runner is inside does not fail or kill self
    self_dir = chat_tabs.mac_dir("tab-1")
    self_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GREENLIGHT_CHAT_DIR", str(self_dir))
    res = chat_tabs.close("tab-1")
    assert res["ok"] is True and res["selected"] == "main" and [t["id"] for t in res["tabs"]] == ["main"]


def test_host_tabs_validation_races_revocation_and_relay(srv, chief, home, monkeypatch, capfd):  # noqa: F811
    """Host tab edge cases: CLI validation, auto-title/reset, orphan recovery, send-vs-close race,
    revoked-phone stop across tabs, self-close sweep, relay pinning, approval expiry, and wait wake."""
    import decisions  # noqa: PLC0415
    import os  # noqa: PLC0415
    import phone_api  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import sys  # noqa: PLC0415
    import threading  # noqa: PLC0415

    # 1. Strict add arg validation + auto_title space boundary parity + reset-auto-title preserving manual renames
    assert chat_tabs.main(["add", "--bogus"]) == 2
    assert chat_tabs.main(["add", "positional-title"]) == 2
    assert chat_tabs.main(["add", "--title"]) == 2
    capfd.readouterr()
    assert chat_tabs.auto_title("A reallyveryverylongwordhere") == "A reallyveryverylongwor…"
    t1 = chat_tabs.add()["tab"]["id"]
    rev1 = chat_tabs.rev()
    assert rev1 >= 1
    assert chat_tabs.rename(t1, "Auto title here", auto=True)["ok"] is True
    assert chat_tabs.rename(t1, "Chief Custom")["ok"] is True
    assert chat_tabs.reset_auto_title(t1)["ok"] is True
    assert next(t for t in chat_tabs.load() if t["id"] == t1)["title"] == "Chief Custom"

    # 2. Corrupt-registry recovery must NOT reuse tab-1 when chat-tab-1 exists on disk
    orphan_dir = chat_tabs.mac_dir(t1)
    orphan_dir.mkdir(parents=True, exist_ok=True)
    (orphan_dir / "sentinel.txt").write_text("keep", encoding="utf-8")
    chat_tabs.registry_path().write_text("{corrupt", encoding="utf-8")
    t_after = chat_tabs.add()["tab"]["id"]
    assert t_after != t1, f"corrupt recovery reused orphaned tab id {t1}"
    assert chat_tabs.close(t_after)["ok"] is True

    # 3. send vs close TOCTOU race: closing tab during _tidied causes send to return gone without recreating folder
    t_race = chat_tabs.add(title="Race")["tab"]["id"]
    orig_tidied = phone_chief._tidied

    def close_during_tidied(tab_id=chat_tabs.MAIN_ID):
        orig_tidied(tab_id)
        if tab_id == t_race:
            assert chat_tabs.close(t_race)["ok"] is True

    with monkeypatch.context() as mc:
        mc.setattr(phone_chief, "_tidied", close_during_tidied)
        res = phone_chief.send("dev1:race-1", "hi", tab_id=t_race)
    assert res["did"] == "gone"
    assert not chat_tabs.phone_dir(t_race).exists()

    # 4. Self-closing a tab leaves its folder alive while its runner is alive, keeps it visible to workers(), and sweeps after exit
    t_self = chat_tabs.add(title="Self")["tab"]["id"]
    pdir = chat_tabs.phone_dir(t_self)
    (pdir / "turns").mkdir(parents=True, exist_ok=True)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        tid_hex = "a" * 32
        (pdir / "turns" / f"{tid_hex}.jsonl").write_text('{"e":"start"}\n', encoding="utf-8")
        (pdir / "turns" / f"{tid_hex}.json").write_text(json.dumps({"pid": sleeper.pid}), encoding="utf-8")
        (pdir / "thread.json").write_text(json.dumps({
            "messages": [{"id": "dev-self:m1", "kind": "you", "text": "close me", "at": 1.0, "by": "dev-self", "turn": tid_hex}],
            "ids": ["dev-self:m1"], "denied": [], "stopped_untaken": [],
        }), encoding="utf-8")
        with monkeypatch.context() as mc:
            mc.setenv("GREENLIGHT_CHAT_DIR", str(pdir))
            closed = chat_tabs.close(t_self)
        assert closed["ok"] is True
        assert pdir.exists(), "self-close must not rmtree while runner is alive"
        assert any(tid == t_self and dev == "dev-self" for tid, dev in phone_chief.workers()), phone_chief.workers()
        chat_tabs.sweep_orphans()
        assert pdir.exists(), "sweep_orphans must not delete folder while runner is still alive"
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)
    chat_tabs.sweep_orphans()
    assert not pdir.exists(), "sweep_orphans should remove orphan folder once runner has exited"

    # 5. Revoked-phone _let_go stops turns running in non-main tabs (including two phones in two tabs)
    tok_a = paired(srv, name="PhoneA")
    tok_b = paired(srv, name="PhoneB")
    tab_a = call(srv, "POST", "/v1/chief/tabs", {"title": "Tab A"}, tok_a).doc["tab"]["id"]
    tab_b = call(srv, "POST", "/v1/chief/tabs", {"title": "Tab B"}, tok_b).doc["tab"]["id"]
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-rev-a", "text": "please wait A", "tab": tab_a}, tok_a).code == 200
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-rev-b", "text": "please wait B", "tab": tab_b}, tok_b).code == 200
    # Wait until both workers are registered
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(phone_chief.workers()) < 2:
        time.sleep(0.05)
    wmap = dict(phone_chief.workers())
    assert tab_a in wmap and tab_b in wmap and wmap[tab_a] != wmap[tab_b]
    dev_a, dev_b = wmap[tab_a], wmap[tab_b]
    assert phone_api.revoke(dev_a) is True
    assert phone_api._let_go() is True
    assert dict(phone_chief.workers()).get(tab_a) is None
    assert dict(phone_chief.workers()).get(tab_b) == dev_b
    assert phone_api.revoke(dev_b) is True
    assert phone_api._let_go() is True
    assert phone_chief.workers() == []

    # 6. wait(..., tabs_rev=...) wakes immediately when Chief selects another tab mid-turn
    tok_c = paired(srv, name="PhoneC")
    _settled(srv, tok_c, tab=tab_a, state="failed")
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-wait-1", "text": "please wait wake", "tab": tab_a}, tok_c).code == 200
    deadline = time.monotonic() + 10
    turn_id = ""
    while time.monotonic() < deadline:
        msgs = _chief_get(srv, tok_c, tab=tab_a).doc["messages"]
        if msgs and msgs[-1].get("reply"):
            turn_id = msgs[-1]["reply"]["turn"]
            break
        time.sleep(0.05)
    assert turn_id
    cur_rev = chat_tabs.rev()
    got_box: list[dict[str, object] | None] = []
    ev = threading.Event()
    t = threading.Thread(target=lambda: got_box.append(phone_chief.wait(turn_id, 999, ev, secs=10, tab_id=tab_a, tabs_rev=cur_rev)))
    t.start()
    time.sleep(0.2)
    t0 = time.monotonic()
    assert chat_tabs.select(tab_b)["ok"] is True
    t.join(timeout=5)
    assert not t.is_alive() and (time.monotonic() - t0) < 3.0
    assert got_box and got_box[0] is not None and got_box[0].get("selected") == tab_b
    assert call(srv, "POST", "/v1/chief/stop", {"tab": tab_a}, tok_c).code == 200

    # 7. waiting_all skips expired approvals and surfaces newer approvals in other tabs
    with phone_chief._thread("main") as doc:
        turn_old = "b" * 32
        old_log = phone_chief._log(turn_old, "main")
        old_log.parent.mkdir(parents=True, exist_ok=True)
        old_log.write_text('{"e":"done","ok":true}\n', encoding="utf-8")
        old_ts = time.time() - (phone_chief.APPROVAL_TTL + 600)
        os.utime(old_log, (old_ts, old_ts))
        doc["messages"] = [{
            "id": "old-appr", "kind": "you", "text": "old", "at": old_ts, "turn": turn_old, "denied": [],
            "reply": {"turn": turn_old, "rev": 2, "state": "done", "text": "blocked", "status": "", "steps": [], "options": [],
                      "approvals": [{"id": "1" * 12, "tool": "Bash", "what": "echo old", "held": False}], "model": "claude", "accepted": False, "took": True},
        }]
    with phone_chief._thread(tab_b) as doc:
        turn_new = "c" * 32
        new_log = phone_chief._log(turn_new, tab_b)
        new_log.parent.mkdir(parents=True, exist_ok=True)
        new_log.write_text('{"e":"done","ok":true}\n', encoding="utf-8")
        doc["messages"] = [{
            "id": "new-appr", "kind": "you", "text": "new", "at": time.time(), "turn": turn_new, "denied": [],
            "reply": {"turn": turn_new, "rev": 2, "state": "done", "text": "blocked", "status": "", "steps": [], "options": [],
                      "approvals": [{"id": "2" * 12, "tool": "Bash", "what": "echo new", "held": False}], "model": "claude", "accepted": False, "took": True},
        }]
    assert phone_chief.waiting_all() == [f"{tab_b}:new-appr"]

    # 8. Relayed answer is never double-delivered when main is closed mid-relay
    with decisions.book() as recs:
        recs.append({
            "id": "rel-1", "via": "ping", "question": "Deploy?", "options": ["Yes"], "answer": "Yes",
            "answered_ns": 123456, "device": "dev-rel", "chief": {"state": "waiting"},
        })
    sent_tabs: list[str] = []

    def fake_send(mid, text, *, kind="you", about="", body=None, by="", paired=None, tab_id=None):
        sent_tabs.append(str(tab_id))
        return {"did": "sent"}

    with monkeypatch.context() as mc:
        mc.setattr(phone_chief, "send", fake_send)
        phone_chief.relay(phone_api._paired_lock)
        assert sent_tabs == ["main"]
        assert chat_tabs.close("main")["ok"] is True
        phone_chief.relay(phone_api._paired_lock)
    assert sent_tabs == ["main"], f"relayed answer was sent twice: {sent_tabs}"
    rec_after = next(r for r in decisions.load() if r["id"] == "rel-1")
    assert rec_after["chief"]["state"] == "sent"


def test_concurrent_tab_reads_closes_and_no_resurrect(srv, chief, home, monkeypatch):  # noqa: F811
    """Shared tab concurrency: no AB-BA deadlock across tabs, serialized concurrent close of last two tabs,
    and closed tab dirs never resurrected."""
    import decisions  # noqa: PLC0415
    import phone_api  # noqa: PLC0415
    import threading  # noqa: PLC0415

    # 1. Concurrent thread("main") and thread("tab-1") must never deadlock
    t1 = chat_tabs.add(title="Concurrent")["tab"]["id"]
    with phone_chief._thread("main") as doc:
        doc["messages"] = []
    with phone_chief._thread(t1) as doc:
        doc["messages"] = []
    errors: list[Exception] = []

    def hammer(tid: str) -> None:
        try:
            for _ in range(25):
                res = phone_chief.thread(tid)
                assert res["tab"] == tid
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    th1 = threading.Thread(target=hammer, args=("main",))
    th2 = threading.Thread(target=hammer, args=(t1,))
    th1.start()
    th2.start()
    th1.join(timeout=10)
    th2.join(timeout=10)
    assert not th1.is_alive() and not th2.is_alive(), "concurrent phone_chief.thread() deadlocked"
    assert errors == []

    # 2. Concurrent close of last 2 tabs serializes: surviving tab's turn is NOT stopped
    stop_calls: list[str] = []
    orig_stop = chat_tabs._stop_phone_tab
    gate = threading.Barrier(2)

    def gated_stop(tid: str) -> bool:
        stop_calls.append(tid)
        return orig_stop(tid)

    results: list[dict[str, object]] = []

    def try_close(tid: str) -> None:
        gate.wait(timeout=5)
        results.append(chat_tabs.close(tid))

    with monkeypatch.context() as mc:
        mc.setattr(chat_tabs, "_stop_phone_tab", gated_stop)
        c1 = threading.Thread(target=try_close, args=("main",))
        c2 = threading.Thread(target=try_close, args=(t1,))
        c1.start()
        c2.start()
        c1.join(timeout=10)
        c2.join(timeout=10)
    assert sum(1 for r in results if r.get("ok")) == 1
    assert sum(1 for r in results if not r.get("ok")) == 1
    assert len(stop_calls) == 1, f"surviving tab was stopped during concurrent close: {stop_calls}"

    # 3. Reading / stop(only=...) / pinned relay on a closed & deleted tab never resurrects its directory
    gone_id = chat_tabs.add(title="Temp")["tab"]["id"]
    with phone_chief._thread(gone_id) as doc:
        doc["messages"] = []
    assert chat_tabs.close(gone_id)["ok"] is True
    assert not phone_chief.folder(gone_id).exists()
    assert phone_chief.stop(only="dev-x", tab_id=gone_id)["did"] == "stopped"
    assert phone_chief._tab_state({"id": gone_id, "title": "Temp"})["running"] is False
    assert phone_chief.worker(gone_id) is None
    assert not phone_chief.folder(gone_id).exists(), "closed tab directory was resurrected"
    with decisions.book() as recs:
        recs.append({
            "id": "rel-gone", "via": "ping", "question": "Gone?", "options": ["Yes"], "answer": "Yes",
            "answered_ns": 999999, "device": "dev-rel", "chief": {"state": "waiting"}, "chief_tab": gone_id,
        })
    phone_chief.relay(phone_api._paired_lock)
    assert not phone_chief.folder(gone_id).exists(), "pinned relay resurrected closed tab directory"
    rec_gone = next(r for r in decisions.load() if r["id"] == "rel-gone")
    assert rec_gone["chief"]["state"] == "sent" and "chief_tab" not in rec_gone


def test_recovery_preserves_live_tabs_and_epoch_rev(srv, chief, home):  # noqa: F811
    """Corrupt tab-registry recovery preserves live tabs, skips .closed dirs, supports epoch-ms tabs_rev,
    and avoids resurrecting closed tabs in _heard."""
    import threading  # noqa: PLC0415

    # 1. Corrupt recovery recovers live non-.closed tab dirs and skips .closed dirs
    live_id = chat_tabs.add(title="Live Work")["tab"]["id"]
    closed_id = chat_tabs.add(title="Closed Work")["tab"]["id"]
    chat_tabs.mac_dir(live_id).mkdir(parents=True, exist_ok=True)
    (chat_tabs.mac_dir(live_id) / "sentinel.txt").write_text("keep", encoding="utf-8")
    chat_tabs.mac_dir(closed_id).mkdir(parents=True, exist_ok=True)
    (chat_tabs.mac_dir(closed_id) / ".closed").touch()
    # Put non-dict JSON in closed_id's turn.active to test _runner_alive_in resilience
    (chat_tabs.mac_dir(closed_id) / "turn.active").write_text("[]", encoding="utf-8")
    chat_tabs.registry_path().write_text("{corrupt", encoding="utf-8")
    tabs_after, _, rec_seq, rec_rev = chat_tabs.state()
    ids_after = [t["id"] for t in tabs_after]
    assert "main" in ids_after and live_id in ids_after and closed_id not in ids_after
    assert rec_rev > 1_000_000_000 and rec_seq > 1_000_000_000
    assert chat_tabs._runner_alive_in(chat_tabs.mac_dir(closed_id)) is False
    chat_tabs.sweep_orphans()
    assert not chat_tabs.mac_dir(closed_id).exists()

    # 2. HTTP /v1/chief/turns/<id>?tabs_rev=<13-digit> accepts epoch-ms tabs_rev and wakes on change
    tok = paired(srv, name="PhoneRev13")
    assert call(srv, "POST", "/v1/chief/send", {"id": "msg-rev13", "text": "please wait rev13", "tab": live_id}, tok).code == 200
    deadline = time.monotonic() + 10
    turn_id = ""
    while time.monotonic() < deadline:
        msgs = _chief_get(srv, tok, tab=live_id).doc["messages"]
        if msgs and msgs[-1].get("reply"):
            turn_id = msgs[-1]["reply"]["turn"]
            break
        time.sleep(0.05)
    assert turn_id
    big_rev = chat_tabs.rev()
    assert len(str(big_rev)) >= 10
    box: list[object] = []
    t = threading.Thread(target=lambda: box.append(call(srv, "GET", f"/v1/chief/turns/{turn_id}?after=999&tab={live_id}&tabs_rev={big_rev}", token=tok)))
    t.start()
    time.sleep(0.2)
    assert chat_tabs.select("main")["ok"] is True
    t.join(timeout=5)
    assert not t.is_alive() and box and box[0].code == 200 and box[0].doc["tabs_rev"] > big_rev
    assert call(srv, "POST", "/v1/chief/stop", {"tab": live_id}, tok).code == 200

    # 3. Unpinned _heard() on a closed tab returns None and never recreates its directory
    assert chat_tabs.close(live_id)["ok"] is True
    assert not phone_chief.folder(live_id).exists()
    assert phone_chief._heard("answer-x-1", tab_id=live_id, pinned=False) is None
    assert not phone_chief.folder(live_id).exists()


def test_twelve_non_main_tab_recovery(home):  # noqa: F811
    """Corrupt recovery with closed main and 12 live non-main tabs preserves all 12 without resurrecting main."""
    created: list[str] = []
    for i in range(1, chat_tabs.MAX_TABS + 1):
        if i == 2:
            assert chat_tabs.close("main")["ok"] is True
        res = chat_tabs.add(title=f"Live {i}")
        assert res["ok"] is True
        tid = res["tab"]["id"]
        created.append(tid)
        chat_tabs.mac_dir(tid).mkdir(parents=True, exist_ok=True)
        (chat_tabs.mac_dir(tid) / "sentinel.txt").write_text(tid, encoding="utf-8")
    assert len(created) == chat_tabs.MAX_TABS
    chat_tabs.registry_path().write_text("{corrupt", encoding="utf-8")
    recovered_tabs, sel, _, _ = chat_tabs.state()
    recovered_ids = [t["id"] for t in recovered_tabs]
    assert recovered_ids == created, f"expected all 12 live non-Main tabs, got {recovered_ids}"
    assert "main" not in recovered_ids and sel == created[0]


def test_tab_recovery_markers_scan_faults_and_sweep_dedup(srv, home, monkeypatch):  # noqa: F811
    """Tab-registry recovery keeps live main over unmarked orphan dirs, writes .closed before rmtree,
    tolerates per-entry OSError during disk scan, and deduplicates repeated orphan-sweep error events."""
    import diag  # noqa: PLC0415
    import phone_api  # noqa: PLC0415

    # 1. Live Main + 11 numbered tabs + 1 leftover unmarked dir + corrupt registry -> Main stays alive!
    for i in range(1, chat_tabs.MAX_TABS):
        res = chat_tabs.add(title=f"T{i}")
        assert res["ok"] is True
        chat_tabs.mac_dir(res["tab"]["id"]).mkdir(parents=True, exist_ok=True)
    # Simulate a leftover unmarked directory (e.g. raced Mac send) as a 12th numbered dir while Main is STILL live
    chat_tabs.mac_dir("tab-99").mkdir(parents=True, exist_ok=True)
    # Stray regular file reserves its ID without being recovered as a directory tab
    (home / "chat-tab-120").write_text("file", encoding="utf-8")
    chat_tabs.registry_path().write_text("{corrupt", encoding="utf-8")
    rec_tabs, sel, _, _ = chat_tabs.state()
    rec_ids = [t["id"] for t in rec_tabs]
    assert rec_ids[0] == "main" and sel == "main" and len(rec_ids) == chat_tabs.MAX_TABS
    assert "tab-120" not in rec_ids and 120 in chat_tabs._disk_tab_numbers()

    # 2. Interrupted non-self close writes .closed before rmtree so closed tab never resurrects
    victim = rec_ids[-1]
    with monkeypatch.context() as mc:
        mc.setattr(chat_tabs.shutil, "rmtree", lambda *_a, **_kw: None)
        assert chat_tabs.close(victim)["ok"] is True
    assert (chat_tabs.mac_dir(victim) / ".closed").exists()
    chat_tabs.registry_path().write_text("{corrupt", encoding="utf-8")
    assert victim not in [t["id"] for t in chat_tabs.load()]

    # 3. Per-entry PermissionError during .closed check never truncates scan of higher-numbered dirs
    bad_dir = chat_tabs.mac_dir("tab-200")
    high_dir = chat_tabs.mac_dir("tab-205")
    bad_dir.mkdir(parents=True, exist_ok=True)
    high_dir.mkdir(parents=True, exist_ok=True)
    orig_exists = chat_tabs.Path.exists

    def flaky_exists(p):
        if p.parent == bad_dir and p.name == ".closed":
            raise PermissionError("unreadable")
        return orig_exists(p)

    with monkeypatch.context() as mc:
        mc.setattr(chat_tabs.Path, "exists", flaky_exists)
        all_nums, live_nums = chat_tabs._scan_disk_tabs()
    assert 200 in all_nums and 205 in all_nums and 205 in live_nums

    # 4. phone_api._relay deduplicates repeated sweep_orphans errors and re-arms after success
    seq = iter([RuntimeError("e1"), RuntimeError("e1"), None, RuntimeError("e2")])
    events: list[str] = []

    def step_sweep() -> None:
        nxt = next(seq)
        if nxt is not None:
            raise nxt

    calls = 0

    def step_relay(_pl) -> None:
        nonlocal calls
        calls += 1
        if calls >= 4:
            srv.stopped.set()

    orig_event = diag.event

    def cap_event(kind: str, **kw: object) -> None:
        if kind == "phone" and kw.get("op") == "sweep_orphans":
            events.append(str(kw.get("err") or ""))
        orig_event(kind, **kw)

    with monkeypatch.context() as mc:
        mc.setattr(phone_api, "RELAY_SECS", 0.005)
        mc.setattr(chat_tabs, "sweep_orphans", step_sweep)
        mc.setattr(phone_chief, "relay", step_relay)
        mc.setattr(diag, "event", cap_event)
        srv.stopped.clear()
        phone_api._relay(srv)
        srv.stopped.clear()
    assert calls == 4 and len(events) == 2, f"expected 2 deduped sweep events across 4 iterations, got {events}"


def test_shared_tabs_scope_isolation_inactive_self_close_and_enospc(srv, home, monkeypatch, capfd):  # noqa: F811
    """Shared Chief tabs refuse project-scoped and secondary windows, preserve active tab selection when
    self-closing an inactive background tab, and report lock ENOSPC as structured JSON."""
    import errno  # noqa: PLC0415
    import os  # noqa: PLC0415
    import chat  # noqa: PLC0415
    import chief_perms  # noqa: PLC0415

    token = paired(srv)

    # 1. Project-scoped and secondary Chiefs blocked at both chief_perms and chat_tabs CLI
    with monkeypatch.context() as mc:
        mc.setenv("GREENLIGHT_ONLY", json.dumps({"repos": ["red"]}))
        assert chat_tabs.main(["add", "--title", "Red deploy"]) == 1
        err_add = json.loads(capfd.readouterr().out)
        assert err_add["ok"] is False and "project-scoped" in err_add["error"]
        assert not any("chat_tabs.py" in r for r in chief_perms.profile(wts=[])["permissions"]["allow"])
        mc.setattr(chat, "DIR", str(home / "chat-tab-1"))
        assert "chat_tabs.py" not in chat._turn_prompt("Chief")

    # Create primary tab-1 with a 50-message phone thread while unscoped
    assert chat_tabs.main(["add", "--title", "Red deploy"]) == 0
    assert json.loads(capfd.readouterr().out)["tab"]["id"] == "tab-1"
    pdir1 = chat_tabs.phone_dir("tab-1")
    pdir1.mkdir(parents=True, exist_ok=True)
    thread1 = pdir1 / "thread.json"
    thread1.write_text(json.dumps({"messages": [{"id": f"m{i}"} for i in range(50)]}), encoding="utf-8")

    # Secondary + project-scoped Chief (including symlinked chat-2 -> chat and symlink/.. traversal) must not list/mutate tab-1
    (home / "chat").mkdir(parents=True, exist_ok=True)
    sym_sec = home / "chat-2-link"
    sym_sec.symlink_to(home / "chat")
    outside_sub = home.parent / "outside-dir" / "sub"
    outside_sub.mkdir(parents=True, exist_ok=True)
    sym_out = home / "jump"
    sym_out.symlink_to(outside_sub)
    for env_patch in (
        {"GREENLIGHT_ONLY": json.dumps({"repos": ["blue"]}), "GREENLIGHT_CHAT_DIR": str(home / "chat-2")},
        {"GREENLIGHT_CHAT_DIR": str(home / "chat-2")},
        {"CHAT_DIR": str(home / "chat-2")},
        {"GREENLIGHT_CHAT_DIR": str(home / "chat-2-tab-1")},
        {"GREENLIGHT_CHAT_DIR": str(sym_sec)},
        {"GREENLIGHT_CHAT_DIR": f"{sym_out}/../chat"},
        {"GREENLIGHT_ONLY": json.dumps({"repos": ["blue"]}), "GREENLIGHT_CHAT_DIR": str(home / "chat")},
    ):
        with monkeypatch.context() as mc:
            for k in ("GREENLIGHT_ONLY", "GREENLIGHT_CHAT_DIR", "CHAT_DIR"):
                mc.delenv(k, raising=False)
            for k, v in env_patch.items():
                mc.setenv(k, v)
            assert not any("chat_tabs.py" in r for r in chief_perms.profile(wts=[])["permissions"]["allow"]), env_patch
            for argv in (["list"], ["close", "tab-1"], ["rename", "tab-1", "Hacked"], ["select", "tab-1"]):
                assert chat_tabs.main(argv) == 1, (env_patch, argv)
                out = capfd.readouterr().out
                assert "Red deploy" not in out
                assert json.loads(out)["ok"] is False
    assert thread1.exists() and len(json.loads(thread1.read_text(encoding="utf-8"))["messages"]) == 50
    assert any(t["id"] == "tab-1" and t["title"] == "Red deploy" for t in chat_tabs.load())

    # 2. Self-closing an inactive background tab (Mac & phone origins) preserves selected tab-2 & select_seq
    assert chat_tabs.main(["add", "--title", "Active work", "--select"]) == 0
    added2 = json.loads(capfd.readouterr().out)
    assert added2["tab"]["id"] == "tab-2" and added2["selected"] == "tab-2" and added2["select_seq"] == 1
    outbox_path = home / "outbox.jsonl"

    # Mac origin: GREENLIGHT_CHAT_DIR=chat-tab-1 closes inactive tab-1
    chat_tabs.mac_dir("tab-1").mkdir(parents=True, exist_ok=True)
    before_lines = len(outbox_path.read_text(encoding="utf-8").splitlines()) if outbox_path.exists() else 0
    with monkeypatch.context() as mc:
        mc.setenv("GREENLIGHT_CHAT_DIR", str(chat_tabs.mac_dir("tab-1")))
        assert chat_tabs.main(["close", "tab-1"]) == 0
        res_mac = json.loads(capfd.readouterr().out)
    assert res_mac["ok"] is True and res_mac["selected"] == "tab-2" and res_mac["select_seq"] == 1
    snap_mac = _chief_get(srv, token, tab="tab-2").doc
    assert snap_mac["selected"] == "tab-2" and snap_mac["select_seq"] == 1
    new_lines = outbox_path.read_text(encoding="utf-8").splitlines()[before_lines:]
    assert new_lines and all("chat_tab_select" not in ln for ln in new_lines)

    # Phone origin: GREENLIGHT_CHAT_DIR=chat-phone-tab-3 closes inactive tab-3 while tab-2 stays selected
    assert chat_tabs.main(["add", "--title", "Background phone"]) == 0
    tab3 = json.loads(capfd.readouterr().out)["tab"]["id"]
    chat_tabs.phone_dir(tab3).mkdir(parents=True, exist_ok=True)
    before_lines = len(outbox_path.read_text(encoding="utf-8").splitlines())
    with monkeypatch.context() as mc:
        mc.setenv("GREENLIGHT_CHAT_DIR", str(chat_tabs.phone_dir(tab3)))
        assert chat_tabs.main(["close", tab3]) == 0
        res_phone = json.loads(capfd.readouterr().out)
    assert res_phone["ok"] is True and res_phone["selected"] == "tab-2" and res_phone["select_seq"] == 1
    snap_phone = _chief_get(srv, token, tab="tab-2").doc
    assert snap_phone["selected"] == "tab-2" and snap_phone["select_seq"] == 1
    new_lines = outbox_path.read_text(encoding="utf-8").splitlines()[before_lines:]
    assert new_lines and all("chat_tab_select" not in ln for ln in new_lines)

    # Closing the SELECTED tab-2 itself still switches shared selection to main and bumps select_seq to 2
    chat_tabs.mac_dir("tab-2").mkdir(parents=True, exist_ok=True)
    with monkeypatch.context() as mc:
        mc.setenv("GREENLIGHT_CHAT_DIR", str(chat_tabs.mac_dir("tab-2")))
        assert chat_tabs.main(["close", "tab-2"]) == 0
        res_sel = json.loads(capfd.readouterr().out)
    assert res_sel["ok"] is True and res_sel["selected"] == "main" and res_sel["select_seq"] == 2

    # 3. ENOSPC on creating chat-tabs.lock returns structured JSON error (no traceback) and retries cleanly
    import builtins  # noqa: PLC0415

    lock = chat_tabs.lock_path()
    if lock.exists():
        lock.unlink()
    orig_open = builtins.open

    def fail_lock_enospc(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and os.fspath(file) == str(lock):
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_open(file, *args, **kwargs)

    with monkeypatch.context() as mc:
        mc.setattr(builtins, "open", fail_lock_enospc)
        rc = chat_tabs.main(["list"])
        captured = capfd.readouterr()
    assert rc == 1 and captured.err == ""
    err_doc = json.loads(captured.out)
    assert err_doc["ok"] is False and "No space left on device" in err_doc["error"]

    # Retry after restoring writes succeeds
    assert chat_tabs.main(["list"]) == 0
    recovered = json.loads(capfd.readouterr().out)
    assert [t["id"] for t in recovered["tabs"]] == ["main"]


def test_chat_tabs_reorder_cli_api_permissions_and_plain_asking(srv, home, capfd):  # noqa: F811
    """Shared tab reorder persists, bumps rev, preserves concurrent tabs, works over HTTP API, and plain questions set asking."""
    # 1. Registry & CLI reorder + outbox notification + concurrent-tab preservation + validation
    t1 = chat_tabs.add(title="Alpha")["tab"]["id"]
    t2 = chat_tabs.add(title="Beta")["tab"]["id"]
    before_rev = chat_tabs.rev()
    assert [t["id"] for t in chat_tabs.load()] == ["main", t1, t2]

    # Invalid inputs rejected without mutating rev
    assert chat_tabs.reorder([])["ok"] is False
    assert chat_tabs.reorder(["../evil"])["ok"] is False
    assert chat_tabs.reorder(["tab-999"])["ok"] is False
    assert chat_tabs.rev() == before_rev

    # Reorder via CLI with duplicate id and omitted concurrent tab (t1 appended after requested order)
    rc = chat_tabs.main(["reorder", t2, "main", t2])
    assert rc == 0
    cli_out = json.loads(capfd.readouterr().out)
    assert cli_out["ok"] is True
    assert [t["id"] for t in cli_out["tabs"]] == [t2, "main", t1]
    assert cli_out["rev"] == before_rev + 1
    assert [t["id"] for t in chat_tabs.load()] == [t2, "main", t1]

    # Outbox carries the reordered tab list
    outbox_lines = [json.loads(ln) for ln in (home / "outbox.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [t["id"] for t in outbox_lines[-1]["chat_tabs"]] == [t2, "main", t1]

    # No-op reorder succeeds without bumping rev
    noop = chat_tabs.reorder([t2, "main", t1])
    assert noop["ok"] is True and noop["rev"] == cli_out["rev"]

    # 3. Phone HTTP API POST /v1/chief/tabs/reorder + validation + /v1/chief reflects new order
    token = paired(srv)
    r = call(srv, "POST", "/v1/chief/tabs/reorder", token=token, body={"order": []})
    assert r.code == 400
    r = call(srv, "POST", "/v1/chief/tabs/reorder", token=token, body={"order": ["bad-id"]})
    assert r.code == 400
    r = call(srv, "POST", "/v1/chief/tabs/reorder", token=token, body={"order": [t1, t2, "main"]})
    assert r.code == 200 and r.doc["did"] == "reordered"
    assert [t["id"] for t in r.doc["tabs"]] == [t1, t2, "main"]
    assert r.doc["rev"] == cli_out["rev"] + 1
    chief_doc = _chief_get(srv, token, tab=t1).doc
    assert [t["id"] for t in chief_doc["tabs"]] == [t1, t2, "main"]

    # 4. Plain-text Chief question (question_status == "saved" without Options) lights up asking in _tab_summary
    plain_log = phone_chief._log("t-plain", t2)
    plain_log.parent.mkdir(parents=True, exist_ok=True)
    plain_log.write_text(
        json.dumps({"e": "done", "ok": True, "text": "Which branch should I target?", "question_status": "saved"}) + "\n",
        encoding="utf-8",
    )
    plain_reply = phone_chief.read_turn("t-plain", t2)
    assert plain_reply["asks"] is True
    assert "asks" not in phone_chief._public(plain_reply)
    doc = {"messages": [{"id": "m1", "kind": "you", "text": "status", "at": 100.0, "denied": [], "turn": "t-plain", "reply": plain_reply}],
           "ids": ["m1"], "denied": [], "stopped_untaken": []}
    assert phone_chief._whole(doc) is True
    assert phone_chief._tab_summary({"id": t2, "title": "Beta"}, doc)["asking"] is True
    # Stopped or expired question does not highlight
    doc["messages"][0]["stopped"] = True
    assert phone_chief._tab_summary({"id": t2, "title": "Beta"}, doc)["asking"] is False
    expired_log = phone_chief._log("t-exp", t2)
    expired_log.write_text(
        json.dumps({"e": "done", "ok": True, "text": "Old question?", "question_status": "expired"}) + "\n",
        encoding="utf-8",
    )
    exp_reply = phone_chief.read_turn("t-exp", t2)
    assert exp_reply["asks"] is False
    doc2 = {"messages": [{"id": "m2", "kind": "you", "text": "hi", "at": 101.0, "denied": [], "turn": "t-exp", "reply": exp_reply}],
            "ids": ["m2"], "denied": [], "stopped_untaken": []}
    assert phone_chief._tab_summary({"id": t2, "title": "Beta"}, doc2)["asking"] is False


def test_chat_tabs_fork_context_history_api_and_claude_fork_session(srv, home, monkeypatch, capfd):  # noqa: F811
    """Forking copies Claude session (marked for one-shot --fork-session), continuation, and sanitized phone thread beside source."""
    import os
    import chat
    import harness

    # 1. Seed source tab ("main") with Claude session, Codex session (must NOT be copied), continuation.json, and phone thread.json
    src_mac = chat_tabs.mac_dir("main")
    src_mac.mkdir(parents=True, exist_ok=True)
    src_sid = "11111111-2222-3333-4444-555555555555"
    (src_mac / "session").write_text(src_sid, encoding="utf-8")
    (src_mac / "session_window").write_text("win-sid-1", encoding="utf-8")
    (src_mac / "session_owner_claude_window").write_text("owner-win", encoding="utf-8")
    (src_mac / "session_codex").write_text("codex-sid-do-not-share", encoding="utf-8")
    claude_h = chat._session_digest(src_sid, "")
    win_h = chat._session_digest("win-sid-1", "")
    (src_mac / "continuation.json").write_text(
        json.dumps({
            "sessions": {"claude": {"instructions": "abc"}},
            "scope": [],
            "recent": [{"user": "Where are we?", "chief": "PR #1282 is open.", "scope": [], "seen": {"claude": claude_h, "codex": "deadbeef00000000"}}],
            "questions": [],
        }),
        encoding="utf-8",
    )
    (src_mac / "continuation_window.json").write_text(
        json.dumps({
            "sessions": {"claude": {"instructions": "win"}},
            "scope": ["ws-a"],
            "recent": [{"user": "Scoped Q?", "chief": "Scoped A.", "scope": ["ws-a"], "seen": {"claude": win_h, "codex": "other"}}],
            "questions": [],
        }),
        encoding="utf-8",
    )
    src_phone = chat_tabs.phone_dir("main")
    (src_phone / "turns").mkdir(parents=True, exist_ok=True)
    (src_phone / "turns" / "t2.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    (src_phone / "turns" / "t2.jsonl").write_text(json.dumps({"e": "start"}) + "\n", encoding="utf-8")
    (src_phone / "turns" / "t3.jsonl").write_text(
        json.dumps({"e": "text", "delta": "Materialized reply"}) + "\n" + json.dumps({"e": "done", "ok": True}) + "\n",
        encoding="utf-8",
    )
    (src_phone / "thread.json").write_text(
        json.dumps({
            "messages": [
                {
                    "id": "m1", "kind": "you", "text": "Status?", "at": 100.0, "denied": ["x"], "turn": "t1",
                    "reply": {"turn": "t1", "rev": 2, "state": "done", "text": "Pick one?", "status": "",
                              "steps": [], "options": ["A", "B"], "approvals": [{"id": "a1", "tool": "Bash", "what": "ls", "held": False}],
                              "model": "claude", "accepted": False, "took": True, "asks": True},
                },
                {"id": "m2", "kind": "you", "text": "In flight", "at": 101.0, "denied": [], "turn": "t2"},
                {"id": "m3", "kind": "you", "text": "Finished offline", "at": 102.0, "denied": [], "turn": "t3"},
            ],
            "ids": ["m1", "m2", "m3"], "denied": ["x"], "stopped_untaken": ["m2"],
        }),
        encoding="utf-8",
    )
    t_other = chat_tabs.add(title="Other")["tab"]["id"]

    # 3. CLI fork places the forked tab directly after source ("main"), before "Other"
    rc = chat_tabs.main(["fork", "main", "--select"])
    assert rc == 0
    forked = json.loads(capfd.readouterr().out)
    assert forked["ok"] is True
    fid = forked["tab"]["id"]
    assert forked["tab"]["title"] == "Main (fork)"
    assert forked["tab"]["forked_from"] == "main"
    assert [t["id"] for t in forked["tabs"]] == ["main", fid, t_other]
    assert forked["selected"] == fid

    # Forked Mac dir has Claude session + _window files + .fork-claude marker on BOTH dst and src, NO codex session, and sanitized continuation
    dst_mac = chat_tabs.mac_dir(fid)
    assert (dst_mac / "session").read_text(encoding="utf-8") == src_sid
    assert (dst_mac / "session_window").read_text(encoding="utf-8") == "win-sid-1"
    assert (dst_mac / "session_owner_claude_window").read_text(encoding="utf-8") == "owner-win"
    assert not (dst_mac / "session_codex").exists()
    assert json.loads((dst_mac / ".fork-claude").read_text(encoding="utf-8")) == {
        "sids": {"session": src_sid, "session_window": "win-sid-1"}, "role": "fork",
    }
    assert json.loads((src_mac / ".fork-claude").read_text(encoding="utf-8")) == {
        "sids": {"session": src_sid, "session_window": "win-sid-1"}, "role": "source",
    }
    cont = json.loads((dst_mac / "continuation.json").read_text(encoding="utf-8"))
    assert cont["sessions"] == {}
    assert cont["recent"][0]["seen"] == {"claude": claude_h}  # codex cleared, real claude digest preserved
    cont_win = json.loads((dst_mac / "continuation_window.json").read_text(encoding="utf-8"))
    assert cont_win["recent"][0]["seen"] == {"claude": win_h}

    # Forked phone thread keeps completed history (including materialized turn t3) without stale approvals/options/asking or in-flight turns
    dst_phone_thread = json.loads((chat_tabs.phone_dir(fid) / "thread.json").read_text(encoding="utf-8"))
    assert [m["text"] for m in dst_phone_thread["messages"]] == ["Status?", "Finished offline"]
    assert dst_phone_thread["messages"][0]["reply"]["options"] == []
    assert dst_phone_thread["messages"][0]["reply"]["approvals"] == []
    assert dst_phone_thread["messages"][0]["reply"]["asks"] is False
    assert dst_phone_thread["messages"][1]["reply"]["text"] == "Materialized reply"
    assert phone_chief._whole(dst_phone_thread) is True

    # 4. Real _run_chat_attempt execution path: fork-session flag, warm bypass, unsupported fallback rebuilds message, corrupt fails closed
    monkeypatch.setattr(chat, "DIR", str(dst_mac))
    assert chat._fork_claude_state(src_sid) == "fork"
    seen_cmds: list[list[str]] = []
    seen_msg_sids: list[str | None] = []
    warm_called: list[bool] = []

    class _FakeReq:
        compact = False
        verbose = False
        stored: list[dict[str, str]] = []
        prompt = "sys"
        guard = None

        def message(self, _engine, sid, _key, _seen, _handoff, _marker):
            seen_msg_sids.append(sid)
            return f"msg(sid={sid})"

    def _fake_spawn(cmd, env=None):
        seen_cmds.append(list(cmd))
        return None, None, "model failed"

    with monkeypatch.context() as mc:
        mc.setattr(chat, "emit", lambda **_: None)
        mc.setattr(chat, "_spawn_run_proc", _fake_spawn)
        mc.setattr(chat._cc_warm, "enabled", lambda: True)
        mc.setattr(chat, "_run_warm", lambda *a, **kw: warm_called.append(True) or None)
        mc.setattr(harness, "_takes_flag", lambda _b, flag, _sub=None: flag == "--fork-session")
        # Forked tab passes --fork-session and bypasses warm runner
        chat._run_chat_attempt("claude", None, None, src_sid, _FakeReq())
        assert "--fork-session" in seen_cmds[-1] and "--resume" in seen_cmds[-1]
        assert not warm_called
        assert seen_msg_sids[-1] == src_sid
        # Source tab ALSO passes --fork-session so post-fork turns never mutate the frozen snapshot
        mc.setattr(chat, "DIR", str(src_mac))
        assert chat._fork_claude_state(src_sid) == "source"
        chat._run_chat_attempt("claude", None, None, src_sid, _FakeReq())
        assert "--fork-session" in seen_cmds[-1] and "--resume" in seen_cmds[-1]
        # Unsupported --fork-session on both forked and source tabs drops sid BEFORE building message
        mc.setattr(chat, "DIR", str(dst_mac))
        mc.setattr(harness, "_takes_flag", lambda _b, _flag, _sub=None: False)
        chat._run_chat_attempt("claude", None, None, src_sid, _FakeReq())
        assert "--resume" not in seen_cmds[-1] and "--fork-session" not in seen_cmds[-1]
        assert seen_msg_sids[-1] is None
        mc.setattr(chat, "DIR", str(src_mac))
        chat._run_chat_attempt("claude", None, None, src_sid, _FakeReq())
        assert "--resume" not in seen_cmds[-1] and "--fork-session" not in seen_cmds[-1]
        assert seen_msg_sids[-1] is None
        # Failed image turn on a forked source tab after init (new_sid != src_sid) must NOT retry as lost session
        mc.setattr(harness, "_takes_flag", lambda _b, flag, _sub=None: flag == "--fork-session")
        img_attempt = chat._ChatAttempt("claude", chat.Norm(False), None, new_sid="forked-img-sid", err="exit 1", forked=True)
        img_attempt.norm.images = ["/tmp/fake.png"]
        assert chat._session_lost(img_attempt, src_sid) is False
        # In-flight plain-resume source turn saving the SAME src_sid must NOT erase the source fork marker
        chat.session("claude", src_sid)
        assert chat._fork_claude_state(src_sid) == "source"
        # Corrupt .fork-claude (invalid JSON and non-dict sids) fails closed and preserves sibling session_window protection on recovery
        mc.setattr(chat, "DIR", str(dst_mac))
        (dst_mac / ".fork-claude").write_text('{"sids": "bad"}', encoding="utf-8")
        assert chat._fork_claude_state(src_sid) == "corrupt"
        chat._run_chat_attempt("claude", None, None, src_sid, _FakeReq())
        assert "--resume" not in seen_cmds[-1] and seen_msg_sids[-1] is None
        chat.session("claude", "88888888-aaaa-bbbb-cccc-dddddddddddd")
        # Recovering unscoped session preserves fail-closed marker for sibling session_window
        rebuilt = json.loads((dst_mac / ".fork-claude").read_text(encoding="utf-8"))
        assert rebuilt == {"sids": {"session_window": "win-sid-1"}, "role": "fork"}
        assert chat._should_fork_claude("88888888-aaaa-bbbb-cccc-dddddddddddd") is False
        # Corrupt JSON marker preserves corrupt file untouched when sibling enumeration fails (listdir OSError or unreadable sibling)
        (dst_mac / ".fork-claude").write_text("{corrupt", encoding="utf-8")
        with monkeypatch.context() as io_mc:
            io_mc.setattr(chat.os, "listdir", lambda _d: (_ for _ in ()).throw(OSError("transient io")))
            chat.session("claude", "77777777-aaaa-bbbb-cccc-dddddddddddd")
            assert (dst_mac / ".fork-claude").read_text(encoding="utf-8") == "{corrupt"
        (dst_mac / "session_window").write_bytes(b"\xff\xfe\xfd")
        chat.session("claude", "77777777-aaaa-bbbb-cccc-dddddddddddd")
        assert (dst_mac / ".fork-claude").read_text(encoding="utf-8") == "{corrupt"
        (dst_mac / "session_window").write_text("win-sid-1", encoding="utf-8")
        # Corrupt JSON marker also preserves sibling session_window on recovery once readable
        (dst_mac / ".fork-claude").write_text("{corrupt", encoding="utf-8")
        assert chat._fork_claude_state("88888888-aaaa-bbbb-cccc-dddddddddddd") == "corrupt"
        chat.session("claude", "99999999-aaaa-bbbb-cccc-dddddddddddd")
        assert json.loads((dst_mac / ".fork-claude").read_text(encoding="utf-8")) == {"sids": {"session_window": "win-sid-1"}, "role": "fork"}
        # Now recovering session_window removes the marker completely
        mc.setenv("GREENLIGHT_ONLY", "ws-1")
        assert chat._fork_claude_state("win-sid-1") == "fork"
        chat.session("claude", "win-sid-2")
        assert not (dst_mac / ".fork-claude").exists()
        assert chat._should_fork_claude("win-sid-2") is False
    # Source tab's session and source fork marker were untouched
    assert (src_mac / "session").read_text(encoding="utf-8") == src_sid

    # 5. fork-dir for secondary Center windows validates dir names, rejects shared/existing/cross-window dirs, and copies context
    sec_src = home / "chat-5"
    sec_src.mkdir(parents=True, exist_ok=True)
    (sec_src / "session").write_text("sec-sid-1", encoding="utf-8")
    assert chat_tabs.fork_dir("../evil", "chat-5-tab-1")["ok"] is False
    assert chat_tabs.fork_dir("chat", "chat-tab-1")["ok"] is False  # rejects shared dirs
    assert chat_tabs.fork_dir("chat-5", "chat-6-tab-1")["ok"] is False  # rejects cross-window
    assert chat_tabs.fork_dir("chat-5", "chat-5-tab-1")["ok"] is True
    assert chat_tabs.fork_dir("chat-5", "chat-5-tab-1")["ok"] is False  # rejects existing dst
    assert (home / "chat-5-tab-1" / "session").read_text(encoding="utf-8") == "sec-sid-1"
    assert json.loads((home / "chat-5-tab-1" / ".fork-claude").read_text(encoding="utf-8")) == {"sids": {"session": "sec-sid-1"}, "role": "fork"}
    # Corrupt source .fork-claude (including JSON null) does not crash fork() or fork_dir() and fails closed as role=fork
    (sec_src / ".fork-claude").write_text("null", encoding="utf-8")
    assert chat_tabs.fork_dir("chat-5", "chat-5-tab-3")["ok"] is True
    assert json.loads((sec_src / ".fork-claude").read_text(encoding="utf-8")) == {"sids": {"session": "sec-sid-1"}, "role": "fork"}
    (src_mac / ".fork-claude").write_text("{broken json", encoding="utf-8")
    corrupt_fk = chat_tabs.fork("main")
    assert corrupt_fk["ok"] is True
    assert json.loads((src_mac / ".fork-claude").read_text(encoding="utf-8"))["role"] == "fork"
    assert chat_tabs.close(corrupt_fk["tab"]["id"])["ok"] is True
    # Copy failure (OSError or real UnicodeDecodeError/ValueError) in fork_dir or fork cleans up dst and does not commit a tab
    with monkeypatch.context() as mc:
        mc.setattr(chat_tabs, "_fork_chat_dir", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
        tabs_before = [t["id"] for t in chat_tabs.load()]
        assert chat_tabs.fork("main")["ok"] is False
        assert [t["id"] for t in chat_tabs.load()] == tabs_before
        assert chat_tabs.fork_dir("chat-5", "chat-5-tab-2")["ok"] is False
        assert not (home / "chat-5-tab-2").exists()
    bad_utf8_src = home / "chat-5"
    orig_sec_sid = (bad_utf8_src / "session").read_bytes()
    orig_main_sid = (src_mac / "session").read_bytes()
    try:
        (bad_utf8_src / "session").write_bytes(b"\xff\xfe\xfd")
        assert chat_tabs.fork_dir("chat-5", "chat-5-tab-4")["ok"] is False
        assert not (home / "chat-5-tab-4").exists()
        (src_mac / "session").write_bytes(b"\xff\xfe\xfd")
        tabs_before = [t["id"] for t in chat_tabs.load()]
        assert chat_tabs.fork("main")["ok"] is False
        assert [t["id"] for t in chat_tabs.load()] == tabs_before
    finally:
        (bad_utf8_src / "session").write_bytes(orig_sec_sid)
        (src_mac / "session").write_bytes(orig_main_sid)

    # 6. HTTP API POST /v1/chief/tabs/fork validates and forks beside source
    token = paired(srv)
    r_bad = call(srv, "POST", "/v1/chief/tabs/fork", token=token, body={"from": "../bad"})
    assert r_bad.code == 400
    r_ok = call(srv, "POST", "/v1/chief/tabs/fork", token=token, body={"from": fid})
    assert r_ok.code == 200 and r_ok.doc["did"] == "forked"
    assert r_ok.doc["tab"]["title"] == "Main (fork)"  # strips duplicate "(fork)" suffix
    fid2 = r_ok.doc["tab"]["id"]
    assert [t["id"] for t in r_ok.doc["tabs"]] == ["main", fid, fid2, t_other]
    chief_doc = _chief_get(srv, token, tab=fid2).doc
    assert len(chief_doc["messages"]) == 2 and chief_doc["messages"][0]["text"] == "Status?"
