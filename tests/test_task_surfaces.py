"""Tests for Chief's internal TODO chat context (TASKS block), stall/malformed resilience, and absence of UI task plumbing (#754)."""
import json

import chat
import dash
import tasks


def test_context_note_orders_stalled_then_due_soon_then_open_and_closed_with_evidence(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    now = 1_800_000_000

    # Add tasks in reverse priority order to prove explicit ordering.
    t_wait = tasks.add("Wait for upstream release", status="waiting", now=now - 600)
    t_open = tasks.add("Tidy build script", status="open", now=now - 500)
    t_due_later = tasks.add("Cut v2 notes", due="2027-01-17T18:00:00Z", now=now - 400)
    t_due_soon = tasks.add("Review hotfix PR", due="2027-01-15T12:00:00Z", workspaces=["hotfix-ws"], mr="#42", now=now - 300)
    t_stalled = tasks.add("Unstick flaky e2e", workspaces=["flaky-ws"], now=now - (30 * 3600))
    t_blocked = tasks.add("Await infra ticket", status="blocked", now=now - 200)
    t_done = tasks.add("Fix test fixture", workspaces=["fix-ws"], now=now - 3600)
    tasks.close(t_done["id"], evidence="PR #99 merged at 14:02", now=now - 120)
    t_old_done = tasks.add("Ancient task", now=now - 100_000)
    tasks.close(t_old_done["id"], evidence="merged last week", now=now - 90_000)
    t_dropped = tasks.add("Never mind", now=now - 100)
    tasks.drop(t_dropped["id"], reason="not needed", now=now - 50)

    seen = {"key": "claude:s1", "board": None, "lines": {}, "context": {}}
    note = chat.context_note("how are things looking?", seen=seen, now=now)

    assert note.startswith("TASKS (")
    assert "Closed since last turn:" in note
    assert "PR #99 merged at 14:02" in note
    assert t_old_done["id"] not in note
    assert t_dropped["id"] not in note

    # Verify ordering: stalled & blocked first, then due soon (earliest first), then open, then waiting, then closed.
    idx_stalled = note.index(t_stalled["id"])
    idx_blocked = note.index(t_blocked["id"])
    idx_due_soon = note.index(t_due_soon["id"])
    idx_due_later = note.index(t_due_later["id"])
    idx_open = note.index(t_open["id"])
    idx_wait = note.index(t_wait["id"])
    idx_closed = note.index("Closed since last turn:")
    idx_done = note.index(t_done["id"])

    assert max(idx_stalled, idx_blocked) < idx_due_soon < idx_due_later < idx_open < idx_wait < idx_closed < idx_done
    assert "[STALLED]" in note

    # Next turn: the already-reported closure is not repeated, while open tasks remain.
    note2 = chat.context_note("anything else?", seen=seen, now=now + 60)
    assert t_stalled["id"] in note2
    assert t_done["id"] not in note2
    assert "Closed since last turn:" not in note2

    # Closing another task after turn 2 surfaces ONLY that new closure on turn 3.
    tasks.close(t_open["id"], evidence="script merged", now=now + 90)
    note3 = chat.context_note("status?", seen=seen, now=now + 120)
    assert "Closed since last turn:" in note3
    assert t_open["id"] in note3 and "script merged" in note3
    assert t_done["id"] not in note3


def test_context_note_stays_under_cap_and_keeps_stalled_first(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    now = 1_800_000_000

    # Create 30 normal open tasks first, then 2 stalled tasks with long notes.
    for i in range(30):
        tasks.add(f"Routine follow-up item number {i:02d} with extra descriptive context", now=now - 100 - i)
    stalled_a = tasks.add("Critical stalled migration task alpha", workspaces=["mig-a"], now=now - 48 * 3600)
    stalled_b = tasks.add("Critical stalled migration task beta", status="blocked", workspaces=["mig-b"], now=now - 100)
    closed_c = tasks.add("Just landed fixture fix", now=now - 1000)
    tasks.close(closed_c["id"], evidence="fixture PR #77 merged cleanly", now=now - 30)

    cap = 650
    seen = {"key": "claude:s2", "board": None, "lines": {}, "context": {}}
    note = chat.context_note("update", seen=seen, task_cap=cap, now=now)

    assert len(note) <= cap, f"TASKS block exceeded cap: {len(note)} > {cap}"
    assert stalled_a["id"] in note and stalled_b["id"] in note
    assert note.index(stalled_a["id"]) < note.index("Closed since last turn:")
    assert closed_c["id"] in note
    assert "more open)" in note

    # Default cap also strictly holds with huge inputs.
    seen2 = {"key": "claude:s3", "board": None, "lines": {}, "context": {}}
    default_note = chat.context_note("update", seen=seen2, now=now)
    assert len(default_note) <= tasks.TASKS_CONTEXT_CHARS
    assert stalled_a["id"] in default_note and stalled_b["id"] in default_note


def test_context_note_includes_tasks_even_when_chat_context_is_board_or_ws_state_fails(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(chat, "chat_config", lambda: {"chat_context": "board"})
    now = 1_800_000_000
    t = tasks.add("Follow up on deploy", now=now - 10)
    seen = {"key": "claude:s4", "board": None, "lines": {}, "context": {}}
    note = chat.context_note("hi", seen=seen, now=now)
    assert t["id"] in note and "Follow up on deploy" in note

    # Also survives ws_state.top raising.
    monkeypatch.setattr(chat, "chat_config", dict)
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("locked")))
    note2 = chat.context_note("hi", seen=seen, now=now + 5)
    assert t["id"] in note2


def test_context_note_respects_scoped_window_and_prompt_mentions_closures(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    monkeypatch.setenv("GREENLIGHT_ONLY", "proj-a")
    now = 1_800_000_000
    t_in = tasks.add("In-window task", workspaces=["ws-in"], now=now - 10)
    t_out = tasks.add("Out-of-window task", workspaces=["ws-out"], now=now - 10)
    t_gen = tasks.add("General reminder", now=now - 10)
    seen = {"key": "claude:s5", "board": None, "lines": {}, "context": {}}
    allow = {"ws-in": ("github", "acme/alpha", "#1", "sha1")}
    note = chat.context_note("status", seen=seen, allow=allow, now=now)
    assert t_in["id"] in note
    assert t_gen["id"] in note
    assert t_out["id"] not in note
    assert "mention those closures unprompted" in chat.PROMPT

    # Empty scoped window must NOT leak workspace-linked tasks from other projects, and disambiguated card keys match.
    empty_seen = {"key": "claude:s5b", "board": None, "lines": {}, "context": {}}
    note_empty = chat.context_note("status", seen=empty_seen, allow={}, now=now)
    assert t_in["id"] not in note_empty and t_out["id"] not in note_empty and t_gen["id"] in note_empty
    disambig_seen = {"key": "claude:s5c", "board": None, "lines": {}, "context": {}}
    note_disambig = chat.context_note("status", seen=disambig_seen, allow={"ws-in@id-deadbeef": ("github", "acme/alpha", "#1", "sha1")}, now=now)
    assert t_in["id"] in note_disambig and t_out["id"] not in note_disambig

    # Cleaned-up workspace closure whose watch.project matches the scoped window is still announced unprompted.
    t_cleaned = tasks.add("Clean up fixture branch", done_when="workspace_removed", workspaces=["gone-fix"], now=now - 1000)
    raw = json.loads(tasks.file().read_text())
    for r in raw["tasks"]:
        if r["id"] == t_cleaned["id"]:
            r["watch"] = {"project": "acme/alpha"}
    tasks.file().write_text(json.dumps(raw))
    tasks.close(t_cleaned["id"], evidence="workspace removed: gone-fix", now=now - 30)
    allow_with_proj = dash.BoardAllow({})
    allow_with_proj.projects = ["acme/alpha"]
    allow_with_proj.outside = ["other/repo"]
    clean_seen = {"key": "claude:s5d", "board": None, "lines": {}, "context": {}}
    note_cleaned = chat.context_note("status", seen=clean_seen, allow=allow_with_proj, now=now)
    assert t_cleaned["id"] in note_cleaned and "workspace removed: gone-fix" in note_cleaned

    # Word-boundary matching in query: partial substring ('ws-out-2') stays filtered, exact mention ('ws-out') passes.
    wb_seen = {"key": "claude:s5e", "board": None, "lines": {}, "context": {}}
    assert t_out["id"] not in chat.context_note("check ws-out-2 please", seen=wb_seen, allow=allow, now=now)
    assert t_out["id"] in chat.context_note("check ws-out please", seen=wb_seen, allow=allow, now=now)

    # Scoped window with missing board (allow=None, board="") suppresses tasks without advancing tasks_at.
    miss_seen = {"key": "claude:s5f", "board": None, "lines": {}, "context": {}, "tasks_at": now - 500}
    assert chat.context_note("status", board="", seen=miss_seen, allow=None, now=now) == ""
    assert miss_seen["tasks_at"] == now - 500

    # Corrupt tasks.json leaves tasks_at untouched so closures aren't dropped on recovery.
    monkeypatch.delenv("GREENLIGHT_ONLY", raising=False)
    saved_raw = tasks.file().read_text()
    tasks.file().write_text("{corrupt")
    corrupt_seen = {"key": "claude:s5g", "board": None, "lines": {}, "context": {}, "tasks_at": now - 500}
    assert chat.context_note("status", seen=corrupt_seen, now=now) == ""
    assert corrupt_seen["tasks_at"] == now - 500
    tasks.file().write_text(saved_raw)


def test_future_time_reminder_not_stalled_until_due(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    now = 1_800_000_000
    # Created 48h ago, due 72h in the future -> must NOT be stalled.
    future_iso = "2027-01-20T09:00:00Z"
    t_rem = tasks.add("Send Friday release notes", done_when=f"time:{future_iso}", now=now - 48 * 3600)
    expected_nc = tasks.parse_iso(future_iso)[1]
    assert not tasks.is_stalled(t_rem, now=now)

    seen = {"key": "claude:rem", "board": None, "lines": {}, "context": {}}
    note = chat.context_note("hi", seen=seen, now=now)
    assert t_rem["id"] in note and "[STALLED]" not in note

    # Once past the reminder time, it IS stalled.
    assert tasks.is_stalled(t_rem, now=expected_nc + 60)

    # Non-finite stall_after falls back to STALL_AFTER (24h) without crashing.
    assert tasks.is_stalled({**t_rem, "done_when": "manual", "due": None, "stall_after": float("inf")}, now=now) is True


def test_context_note_carries_over_closures_truncated_by_cap(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    now = 1_800_000_000
    closed_ids = []
    for i in range(5):
        t = tasks.add(f"Closed item {i} with detailed description", now=now - 500)
        tasks.close(t["id"], evidence=f"PR #{100 + i} merged cleanly", now=now - 50 + i)
        closed_ids.append(t["id"])

    seen = {"key": "claude:s-carry", "board": None, "lines": {}, "context": {}}
    note1 = chat.context_note("status", seen=seen, task_cap=280, now=now)
    assert len(note1) <= 280
    first_emitted = [tid for tid in closed_ids if tid in note1]
    assert 1 <= len(first_emitted) < len(closed_ids)

    note2 = chat.context_note("more", seen=seen, task_cap=1600, now=now + 10)
    remaining = [tid for tid in closed_ids if tid not in first_emitted]
    for tid in remaining:
        assert tid in note2
    for tid in first_emitted:
        assert tid not in note2

    note3 = chat.context_note("done", seen=seen, task_cap=1600, now=now + 20)
    assert note3 == ""

    # Tight cap never wedges with an empty "Closed since last turn:\n(+N more closed)" header, and huge timestamps don't crash.
    t_huge = tasks.add("Huge ts task", now=now - 500)
    tasks.close(t_huge["id"], evidence="done with odd ts", now=10**18)
    block_huge, emitted_huge = tasks.format_context(tasks.load(), since=now - 100, cap=190, now=now)
    assert len(block_huge) <= 190
    assert "(+1 more closed)" not in block_huge
    assert t_huge["id"] in emitted_huge


def test_format_context_malformed_records_and_internal_todo_wording(gl_home):
    now = 1_800_000_000
    t_open = tasks.add("Open item", workspaces=["ws-a"], now=now - 100)
    t_stalled = tasks.add("Stalled item", workspaces=["ws-b"], now=now - 36 * 3600)
    t_done_recent = tasks.add("Recent done", now=now - 3600)
    tasks.close(t_done_recent["id"], evidence="merged", now=now - 60)
    t_done_old = tasks.add("Old done", now=now - 10 * 86400)
    tasks.close(t_done_old["id"], evidence="merged long ago", now=now - 9 * 86400)
    t_drop = tasks.add("Dropped", now=now - 100)
    tasks.drop(t_drop["id"], reason="nope", now=now - 50)

    # Hand-edited malformed task in tasks.json must never crash format_context.
    raw = json.loads(tasks.file().read_text())
    raw["tasks"].append({
        "id": "t-bad00001", "ts": "not-an-int", "status": "open", "text": "Malformed due",
        "due": "not-a-date", "next_check": True, "history": ["bad", {"ts": "nope", "note": "kept"}],
        "links": "broken", "watch": "broken",
    })
    tasks.file().write_text(json.dumps(raw))

    block, _ = tasks.format_context(tasks.load(), now=now)
    assert t_stalled["id"] in block and t_open["id"] in block
    assert t_done_recent["id"] in block
    assert t_done_old["id"] not in block and t_drop["id"] not in block
    assert "t-bad00001" in block
    assert "internal TODO" in block
    assert "Your internal TODO:" in chat.PROMPT


def test_dash_snapshot_omits_tasks_payload(gl_home, monkeypatch):
    now = 1_800_000_000
    tasks.add("Active internal item", workspaces=["ws-a"], now=now - 100)
    (gl_home / "last.json").write_text(json.dumps({"ts": now, "rows": []}))
    monkeypatch.setattr(dash, "live_agents", lambda frame=None: {})
    monkeypatch.setattr(dash, "usage_now", lambda since=0: [])
    monkeypatch.setattr(dash, "host_metrics_now", lambda: None)
    snap = dash.snapshot()
    assert "tasks" not in snap


def test_manual_close_and_drop_settle_open_watch_asks_on_check(gl_home, tmp_path):
    now = 1_800_000_000
    ws_d_dir = tmp_path / "ws-d"
    ws_d_dir.mkdir()
    t_close = tasks.add("Stalled item to close", done_when="ci_green", workspaces=["ws-c"], now=now)
    t_drop = tasks.add("Gone item to drop", done_when="ci_green", workspaces=["ws-d"], now=now)
    row_c = {"id": "1", "name": "ws-c", "path": str(tmp_path / "ws-c"), "project": "acme/repo", "forge": "github",
             "next": {"step": "ci_green", "owner": "agent"}, "mr": {"ref": "#1", "state": "opened", "pipeline": "running"}}
    row_d = {"id": "2", "name": "ws-d", "path": str(ws_d_dir), "project": "acme/repo", "forge": "github",
             "next": {"step": "ci_green", "owner": "agent"}, "mr": {"ref": "#2", "state": "opened", "pipeline": "running"}}
    asked_keys: list[str] = []

    def fake_ping(text, key="", ws=None, kind=""):
        asked_keys.append(key)
        return {"asked": key}

    # First tick sees ws-d alive so watch.paths records it; then ws-d is removed before the stalled check.
    tasks.check([row_c, row_d], ping=fake_ping, forge=lambda *a: None, judge=lambda *a: None, now=now + 60)
    ws_d_dir.rmdir()
    tasks.check([row_c], ping=fake_ping, forge=lambda *a: None, judge=lambda *a: None, now=now + 25 * 3600)
    assert set(asked_keys) == {f"@task:{t_close['id']}", f"@task:{t_drop['id']}:gone"}

    # Manually close and drop via tasks.py (no active tasks left).
    tasks.close(t_close["id"], evidence="closed by Chief", now=now + 26 * 3600)
    tasks.drop(t_drop["id"], reason="no longer needed", now=now + 26 * 3600)

    # First check fails transiently on t_drop's key -> t_close settles & clears, t_drop stays for retry.
    resolved: list[tuple[str, str]] = []
    fail_once = {f"@task:{t_drop['id']}:gone"}

    def flaky_resolve(key, why=""):
        if key in fail_once:
            fail_once.remove(key)
            raise RuntimeError("transient lock")
        resolved.append((key, why))

    assert tasks.check([], resolve=flaky_resolve, now=now + 27 * 3600) == []
    assert resolved == [(f"@task:{t_close['id']}", "task done: closed by Chief")]
    assert "asked" not in (tasks.show(t_close["id"]).get("watch") or {})
    assert (tasks.show(t_drop["id"]).get("watch") or {}).get("asked") == [f"@task:{t_drop['id']}:gone"]

    # Second check settles t_drop's ask and clears it; third check is a no-op.
    assert tasks.check([], resolve=flaky_resolve, now=now + 28 * 3600) == []
    assert resolved == [
        (f"@task:{t_close['id']}", "task done: closed by Chief"),
        (f"@task:{t_drop['id']}:gone", "task dropped"),
    ]
    assert "asked" not in (tasks.show(t_drop["id"]).get("watch") or {})
    assert tasks.check([], resolve=flaky_resolve, now=now + 29 * 3600) == []
    assert len(resolved) == 2


def test_closed_ask_settlement_handles_malformed_asked_unknown_status_and_concurrent_reopen(gl_home):
    now = 1_800_000_000
    t_no_ev = tasks.add("Closed without evidence", done_when="manual", now=now)
    tasks.close(t_no_ev["id"], now=now + 60)
    t_reopened = tasks.add("Reopened mid-sweep", done_when="manual", now=now)
    tasks.close(t_reopened["id"], evidence="premature", now=now + 60)
    t_active = tasks.add("Active task that must still run", done_when="ci_green", workspaces=["ws-live"], now=now)

    # Hand-edit tasks.json: unhashable/duplicate/invalid watch.asked on t_no_ev, valid ask on t_reopened,
    # and a malformed status record whose ask must NOT be treated as dropped.
    raw = json.loads(tasks.file().read_text())
    for r in raw["tasks"]:
        if r["id"] == t_no_ev["id"]:
            r["watch"] = {"asked": [f"@task:{t_no_ev['id']}", {"bad": 1}, ["bad"], "", None, 123, f"@task:{t_no_ev['id']}"]}
        elif r["id"] == t_reopened["id"]:
            r["watch"] = {"asked": [f"@task:{t_reopened['id']}"]}
    raw["tasks"].append({
        "id": "t-badstat1", "ts": now, "status": "Open", "text": "Malformed status",
        "watch": {"asked": ["@task:t-badstat1"]},
    })
    tasks.file().write_text(json.dumps(raw))

    resolved: list[tuple[str, str]] = []

    def racing_resolve(key, why=""):
        resolved.append((key, why))
        # Simulate concurrent reopen of t_reopened while t_no_ev is being resolved.
        if key == f"@task:{t_no_ev['id']}":
            tasks.reopen(t_reopened["id"], now=now + 120)

    live_rows = [
        {"id": "9", "name": "ws-live", "path": "/w/ws-live", "project": "acme/repo", "forge": "github",
         "next": {"step": "merge", "owner": "greenlight"}, "mr": {"ref": "#9", "state": "opened", "pipeline": "success"}},
    ]
    lines = tasks.check(live_rows, resolve=racing_resolve, now=now + 180)

    # 1. t_no_ev settled exactly once with "task closed" (deduped) and all malformed/unhashable entries pruned.
    assert resolved == [(f"@task:{t_no_ev['id']}", "task closed")]
    assert "asked" not in (tasks.show(t_no_ev["id"]).get("watch") or {})
    # 2. t_reopened was NOT resolved after concurrent reopen, and its open ask stayed intact.
    assert tasks.show(t_reopened["id"])["status"] == "open"
    assert (tasks.show(t_reopened["id"]).get("watch") or {}).get("asked") == [f"@task:{t_reopened['id']}"]
    # 3. Malformed status ("Open") was never treated as dropped or wiped.
    bad_rec = next(t for t in tasks.load() if t["id"] == "t-badstat1")
    assert bad_rec["watch"]["asked"] == ["@task:t-badstat1"]
    # 4. Active task still closed normally on the same tick.
    assert tasks.show(t_active["id"])["status"] == "done" and any(t_active["id"] in ln for ln in lines)
