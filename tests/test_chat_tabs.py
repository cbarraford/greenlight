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


def test_chief_manages_tabs_select_rename_close_and_permissions(srv, home, monkeypatch, capfd):  # noqa: F811
    import chat  # noqa: PLC0415
    import chief_perms  # noqa: PLC0415
    import phone_origin  # noqa: PLC0415

    token = paired(srv)
    # Chief can create with --select, rename, select, and close tabs via CLI
    assert chat_tabs.main(["add", "--title", "Release", "--select"]) == 0
    added = json.loads(capfd.readouterr().out)
    assert added["ok"] is True and added["selected"] == "tab-1" and added["select_seq"] == 1

    # /v1/chief exposes selected + select_seq so iPhone follows Chief's tab switch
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

    # Self-closing safety: closing the tab Chief itself is running inside does not fail or kill self
    self_dir = chat_tabs.mac_dir("tab-1")
    self_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GREENLIGHT_CHAT_DIR", str(self_dir))
    res = chat_tabs.close("tab-1")
    assert res["ok"] is True and res["selected"] == "main" and [t["id"] for t in res["tabs"]] == ["main"]

    # Permissions: both Mac safe mode (chief_perms) and phone origin allow Chief to run chat_tabs.py
    rules = chief_perms.profile(wts=[])["permissions"]["allow"]
    scripts_dir = chief_perms.SCRIPTS
    for verb in ("list", "add", "close", "rename", "select"):
        assert any(f"chat_tabs.py {verb}:*" in r for r in rules), verb
        cmd = f"python3 {scripts_dir}/chat_tabs.py {verb}"
        assert phone_origin.held_command(cmd) is None, cmd

    # Chat prompt tells Chief about tab management and its current tab (primary/phone only, NEVER secondary Center windows)
    monkeypatch.setattr(chat, "DIR", str(home / "chat-tab-3"))
    prompt = chat._turn_prompt("Chief")
    assert "chat_tabs.py" in prompt and "`tab-3`" in prompt

    monkeypatch.setattr(chat, "DIR", str(home / "chat-2"))
    sec_prompt = chat._turn_prompt("Chief")
    assert "chat_tabs.py" not in sec_prompt
    monkeypatch.setattr(chat, "DIR", str(home / "chat-2-tab-1"))
    assert "chat_tabs.py" not in chat._turn_prompt("Chief")


def test_review_round1_regressions_host_tabs(srv, chief, home, monkeypatch, capfd):  # noqa: F811
    """Regression suite for all Round 1 confirmed host findings:
    - monotonic rev & strict CLI validation
    - auto_title space boundary & reset-auto-title never clobbering manual Chief renames
    - corrupt-registry recovery never reusing IDs of existing on-disk orphan dirs
    - send vs close TOCTOU race during _tidied (no zombie folder/turn)
    - revoked-phone _let_go across multiple non-main tabs and self-closing tabs
    - self-closing tab outlives its active runner and sweeps cleanly after exit
    - relayed answer never double-delivered when main tab closes mid-relay
    - waiting_all skips expired approvals and surfaces newer approvals in other tabs
    - wait(..., tabs_rev=...) wakes immediately on mid-turn Chief tab switch
    """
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


def test_re_review_1_deadlock_recovery_concurrent_close_and_no_resurrect(srv, chief, home, monkeypatch):  # noqa: F811
    """Regression suite for Re-review Round 1 host findings:
    - Concurrent phone_chief.thread("main") and thread("tab-1") never AB-BA deadlock
    - Corrupt registry recovery advances rev & select_seq past earlier high rev
    - Concurrent chat_tabs.close() on 2 tabs serializes before stopping surviving tab's turn
    - _locked_thread(existing_only=True) / stop(only=...) / _tab_state / waiting_all never recreate deleted tab dirs
    """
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

    # 2. Corrupt registry recovery seeds rev & select_seq past prior high rev (e.g. 50)
    chat_tabs.registry_path().write_text(json.dumps({
        "next": 2, "rev": 50, "selected": "main", "select_seq": 50,
        "tabs": [{"id": "main", "title": "Main", "created": 1, "updated": 1}],
    }), encoding="utf-8")
    assert chat_tabs.rev() == 50
    chat_tabs.registry_path().write_text("{corrupt", encoding="utf-8")
    _, _, rec_seq, rec_rev = chat_tabs.state()
    assert rec_rev > 50 and rec_seq > 50
    added = chat_tabs.add(title="After Corrupt")
    assert added["ok"] is True and added["rev"] > rec_rev
    surv_id = added["tab"]["id"]
    # Step 2 recovered live tab t1 from disk; close t1 first so exactly 2 tabs remain for the concurrent-close check
    assert chat_tabs.close(t1)["ok"] is True

    # 3. Concurrent close of last 2 tabs serializes: surviving tab's turn is NOT stopped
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
        c2 = threading.Thread(target=try_close, args=(surv_id,))
        c1.start()
        c2.start()
        c1.join(timeout=10)
        c2.join(timeout=10)
    assert sum(1 for r in results if r.get("ok")) == 1
    assert sum(1 for r in results if not r.get("ok")) == 1
    assert len(stop_calls) == 1, f"surviving tab was stopped during concurrent close: {stop_calls}"

    # 4. Reading / stop(only=...) / pinned relay on a closed & deleted tab never resurrects its directory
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


def test_re_review_2_recovery_preserves_live_tabs_and_relay_isolation(srv, chief, home, monkeypatch):  # noqa: F811
    """Regression suite for Re-review Round 2 host findings:
    - Corrupt registry recovery recovers live non-.closed tab dirs instead of discarding them
    - Malformed non-dict JSON in .closed turn.active never breaks _runner_alive_in/sweep_orphans
    - sweep_orphans failure in phone_api._relay never prevents phone_chief.relay from running
    - 13-digit epoch-ms tabs_rev works over HTTP /v1/chief/turns/<id>
    - Unpinned _heard() on a closed tab returns None without recreating its deleted directory
    """
    import phone_api  # noqa: PLC0415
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

    # 3. _relay loop isolates sweep_orphans failure so phone_chief.relay still runs
    relayed: list[bool] = []

    def boom() -> None:
        raise RuntimeError("corrupt orphan")

    def fake_relay(_pl) -> None:
        relayed.append(True)
        srv.stopped.set()

    with monkeypatch.context() as mc:
        mc.setattr(phone_api, "RELAY_SECS", 0.01)
        mc.setattr(chat_tabs, "sweep_orphans", boom)
        mc.setattr(phone_chief, "relay", fake_relay)
        srv.stopped.clear()
        phone_api._relay(srv)
        srv.stopped.clear()
    assert relayed == [True]

    # 4. Unpinned _heard() on a closed tab returns None and never recreates its directory
    assert chat_tabs.close(live_id)["ok"] is True
    assert not phone_chief.folder(live_id).exists()
    assert phone_chief._heard("answer-x-1", tab_id=live_id, pinned=False) is None
    assert not phone_chief.folder(live_id).exists()


def test_re_review_3_twelve_non_main_recovery_and_thread_retry(home, monkeypatch):  # noqa: F811
    """Regression tests for Re-review Round 3 confirmed host findings:
    - F1: Corrupt registry recovery with closed Main and 12 live non-Main tabs preserves all 12 without resurrecting Main
    - F4: Exhausting retries in phone_chief.thread() raises instead of publishing fabricated empty messages
    """
    import contextlib  # noqa: PLC0415

    # 1. Close Main and create 12 live non-Main tabs on disk, then corrupt chat-tabs.json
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

    # 2. phone_chief.thread() raises RuntimeError rather than returning fabricated messages: [] when retries exhaust
    @contextlib.contextmanager
    def always_gone(_paired, _tid=chat_tabs.MAIN_ID, **_kw):
        yield None, None, None

    with monkeypatch.context() as mc:
        mc.setattr(phone_chief, "_locked_thread", always_gone)
        with pytest.raises(RuntimeError, match="Tab list changed concurrently"):
            phone_chief.thread(created[0])


def test_commit_775fbae84_recovery_markers_scan_faults_and_sweep_dedup(srv, home, monkeypatch):  # noqa: F811
    """Regression suite for findings on 775fbae84:
    - Live Main + 11 tabs + leftover unmarked dir + corrupt registry preserves live Main
    - Interrupted non-self close writes .closed before rmtree so closed tab does not resurrect
    - Per-entry OSError during marker inspection never truncates higher-numbered tab scan
    - Stray regular file chat-tab-<n> still reserves its number in _disk_tab_numbers
    - phone_api._relay deduplicates repeated sweep_orphans errors and re-arms after success
    """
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


def test_verify_round1_scope_isolation_inactive_self_close_and_enospc(srv, home, monkeypatch, capfd):  # noqa: F811
    """Regression suite for Verification Round 1 defects:
    - Blocker: scoped ($GREENLIGHT_ONLY) and secondary (chat-2) Chiefs cannot see or mutate shared tabs
      at either chief_perms._read_rules or chat_tabs.py CLI boundaries
    - Major: self-closing an inactive background tab (Mac or phone origin) preserves selected tab & select_seq
      and emits no unrelated chat_tab_select in outbox.jsonl
    - Minor: ENOSPC creating chat-tabs.lock returns structured JSON error (exit 1, no traceback) and recovers on retry
    """
    import errno  # noqa: PLC0415
    import os  # noqa: PLC0415
    import chat  # noqa: PLC0415
    import chief_perms  # noqa: PLC0415

    token = paired(srv)

    # 1. Blocker: project-scoped and secondary Chiefs blocked at both chief_perms and chat_tabs CLI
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

    # 2. Major: self-closing an inactive background tab (Mac & phone origins) preserves selected tab-2 & select_seq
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

    # 3. Minor: ENOSPC on creating chat-tabs.lock returns structured JSON error (no traceback) and retries cleanly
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
