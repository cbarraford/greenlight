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

    # Chat prompt tells Chief about tab management and its current tab
    monkeypatch.setattr(chat, "DIR", str(home / "chat-tab-3"))
    prompt = chat._turn_prompt("Chief")
    assert "chat_tabs.py" in prompt and "`tab-3`" in prompt
