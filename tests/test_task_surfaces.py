"""Tests for Chief's internal TODO chat context (TASKS block), project scoping, stall/malformed resilience, and absence of UI task plumbing (#754)."""
import json
import os
import subprocess
import sys
from pathlib import Path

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
    assert "tasks" not in snap and snap["scanned"] == now and snap["pucks"] == []

    # Missing last.json with scan_error also omits removed tasks payload.
    (gl_home / "last.json").unlink()
    monkeypatch.setattr(dash, "scan_error", lambda _scanned, _started=None: {"msg": "scan failed", "ts": now})
    err_snap = dash.snapshot()
    assert "tasks" not in err_snap and err_snap["scan_error"]["msg"] == "scan failed"

    # A new install, its first scan still running: a board that says so, not "[Errno 2] No such file or directory: ...".
    monkeypatch.setattr(dash, "scan_error", lambda _scanned, _started=None: None)
    first = dash.snapshot()
    assert first["scanned"] == 0 and first["pucks"] == [] and "scan_error" not in first
    live = {str(gl_home): ({"worktreeId": str(gl_home), "displayName": "ws-new", "path": str(gl_home), "branch": "refs/heads/b", "comment": "Fix it"}, None)}
    assert [p["name"] for p in dash.snapshot(live=live)["pucks"]] == ["ws-new"]

    # Removed UI-only helpers and CLI subcommand are gone.
    assert not hasattr(dash, "tasks_now") and not hasattr(dash, "chief_task_op")
    assert not hasattr(tasks, "snapshot_items") and not hasattr(tasks, "nudge")
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent.parent / "scripts" / "dash.py"), "chief-task", "close", "t-deadbeef"],
        capture_output=True, text=True, check=False,
        env={**os.environ, "GREENLIGHT_HOME": str(gl_home)},
    )
    assert proc.returncode != 0 and not proc.stdout and "dash.py snapshot" in proc.stderr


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


def test_task_project_metadata_capture_and_chat_context(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    now = 1_800_000_000
    (gl_home / "last.json").write_text(json.dumps({"ts": now, "rows": [
        {"id": "/wt/alpha/ws-a", "name": "ws-a", "path": "/wt/alpha/ws-a", "repo": "alpha", "project": "acme/alpha", "forge": "github"},
        {"id": "/wt/beta/ws-b", "name": "ws-b", "path": "/wt/beta/ws-b", "repo": "beta", "project": "acme/beta", "forge": "github"},
    ]}))

    # 1. Explicit projects on add() and task_projects()/task_paths() derivation from watch/links/projects.
    t_scoped_a = tasks.add("Cut release notes", projects=["acme/alpha"], now=now - 100)
    t_scoped_b = tasks.add("Cut release notes", projects=["acme/beta"], now=now - 90)
    assert t_scoped_a["projects"] == ["acme/alpha"]
    assert t_scoped_b["projects"] == ["acme/beta"]
    assert t_scoped_a["id"] != t_scoped_b["id"]

    t_mr = tasks.add("Watch MR", done_when="mr_merged", mr="acme/alpha#42", now=now - 80)
    t_url_issue = tasks.add(
        "Track self-hosted issue", done_when="issue_closed",
        issue="https://git.corp.example/team/svc/-/issues/17", now=now - 70,
    )
    t_cleaned = tasks.add("Cleaned up ws", workspaces=["gone-a"], now=now - 60)
    raw = json.loads(tasks.file().read_text())
    for r in raw["tasks"]:
        if r["id"] == t_cleaned["id"]:
            r["watch"] = {"project": "acme/alpha", "paths": {"gone-a": "/wt/alpha/gone-a"}}
    tasks.file().write_text(json.dumps(raw))
    t_global = tasks.add("General global reminder", now=now - 50)

    by_id = {it["id"]: it for it in tasks.load()}
    assert tasks.task_projects(by_id[t_scoped_a["id"]]) == ["acme/alpha"]
    assert tasks.task_paths(by_id[t_scoped_a["id"]]) == []
    assert tasks.task_projects(by_id[t_mr["id"]]) == ["acme/alpha"]
    assert tasks.task_projects(by_id[t_url_issue["id"]]) == ["team/svc"]
    assert tasks.task_projects(by_id[t_cleaned["id"]]) == ["acme/alpha"]
    assert tasks.task_paths(by_id[t_cleaned["id"]]) == ["/wt/alpha/gone-a"]
    assert tasks.task_projects(by_id[t_global["id"]]) == []

    # 2. capture_reply attaches creation scope to unlinked/in-project tasks, but not to explicit MR/issue or outside links.
    # Also verify multi-project window does NOT stamp sibling projects onto a single-project workspace/MR task,
    # and a forge-less local row (repo only, no project) outside scope is not stamped.
    (gl_home / "last.json").write_text(json.dumps({"ts": now, "rows": [
        {"id": "/wt/alpha/ws-a", "name": "ws-a", "path": "/wt/alpha/ws-a", "repo": "alpha", "project": "acme/alpha", "forge": "github"},
        {"id": "/wt/beta/ws-b", "name": "ws-b", "path": "/wt/beta/ws-b", "repo": "beta", "project": "acme/beta", "forge": "github"},
        {"id": "/wt/gamma/ws-g", "name": "ws-g", "path": "/wt/gamma/ws-g", "repo": "gamma", "project": "", "forge": None},
    ]}))
    reply = "\n".join([
        "[task: Remind me to tag v2 | done when: manual]",
        "[task: Watch beta PR explicitly | done when: mr_merged | links: acme/beta#99]",
        "[task: Watch beta ws explicitly | done when: ci_green | links: ws-b]",
        "[task: Watch local gamma ws | done when: manual | links: ws-g]",
    ])
    captured = tasks.capture_reply(reply, chat="main_window", projects=["acme/alpha"], now=now - 40)
    assert len(captured) == 4
    cap_by_text = {c["text"]: c for c in captured}
    assert cap_by_text["Remind me to tag v2"]["projects"] == ["acme/alpha"]
    assert "projects" not in cap_by_text["Watch beta PR explicitly"]
    assert "projects" not in cap_by_text["Watch beta ws explicitly"]
    assert "projects" not in cap_by_text["Watch local gamma ws"]

    # Multi-project window (alpha + beta): single-project ws-a task keeps ONLY acme/alpha, and explicit MR keeps None.
    multi = tasks.capture_reply(
        "[task: Alpha ws in multi window | done when: ci_green | links: ws-a]\n"
        "[task: Alpha MR in multi window | done when: mr_merged | links: acme/alpha#77]",
        chat="main_window", projects=["acme/alpha", "acme/beta"], now=now - 35,
    )
    multi_by_text = {c["text"]: c for c in multi}
    assert multi_by_text["Alpha ws in multi window"]["projects"] == ["acme/alpha"]
    assert "projects" not in multi_by_text["Alpha MR in multi window"]
    assert not tasks.task_in_scope(multi_by_text["Alpha ws in multi window"], {"paths": ["/wt/beta/ws-b"], "repos": ["beta"]})
    assert not tasks.task_in_scope(multi_by_text["Alpha MR in multi window"], {"paths": ["/wt/beta/ws-b"], "repos": ["beta"]})

    # Re-capturing an active legacy/unscoped linked task inside a scoped window dedupes instead of duplicating.
    tasks.add("Legacy linked watch", done_when="ci_green", workspaces=["ws-a"], now=now - 34)
    dup = tasks.capture_reply(
        "[task: Legacy linked watch | done when: ci_green | links: ws-a]",
        chat="main_window", projects=["acme/alpha"], now=now - 33,
    )
    assert dup == []

    # Bare #N ref captured across distinct projects must NOT collide and silently drop the second project's task.
    bare_a = tasks.capture_reply(
        "[task: Merge PR | done when: mr_merged | links: #42]",
        chat="main_window", projects=["acme/alpha"], now=now - 32,
    )
    bare_b = tasks.capture_reply(
        "[task: Merge PR | done when: mr_merged | links: #42]",
        chat="main_window", projects=["acme/beta"], now=now - 31,
    )
    assert len(bare_a) == 1 and bare_a[0]["projects"] == ["acme/alpha"]
    assert len(bare_b) == 1 and bare_b[0]["projects"] == ["acme/beta"]

    # Forge-less row (repo: "alpha", project: "") inside ["acme/alpha"] window preserves qualified "acme/alpha" and degenerate URL returns None.
    assert tasks._ref_project("https://example.com/-/issues/1") is None
    assert tasks._scope_projects_for_links(
        {"workspaces": ["ws-bare-a"], "mr": None, "issue": None, "chat": None},
        ["acme/alpha"],
        [{"name": "ws-bare-a", "path": "/wt/alpha/ws-bare-a", "repo": "alpha", "project": ""}],
    ) == ["acme/alpha"]

    # Duplicate unlinked marker in another project window is NOT deduped against alpha's.
    captured_beta = tasks.capture_reply(
        "[task: Remind me to tag v2 | done when: manual]",
        chat="main_window", projects=["acme/beta"], now=now - 30,
    )
    assert len(captured_beta) == 1 and captured_beta[0]["projects"] == ["acme/beta"]

    # 3. chat.context_note keeps alpha's unlinked task in alpha's window and hides it in beta's window
    # even when outside is empty (no other scanned rows), while global tasks show in both.
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps({"paths": ["/wt/beta/ws-b"], "repos": ["beta"]}))
    allow_beta = dash.BoardAllow({"ws-b": ("github", "acme/beta", "#2", "sha2")})
    allow_beta.projects = ["acme/beta"]
    allow_beta.outside = []
    note_beta = chat.context_note("status", seen={"key": "c:b", "board": None, "lines": {}, "context": {}}, allow=allow_beta, now=now)
    assert t_scoped_b["id"] in note_beta
    assert captured_beta[0]["id"] in note_beta
    assert t_global["id"] in note_beta
    assert t_scoped_a["id"] not in note_beta
    assert cap_by_text["Remind me to tag v2"]["id"] not in note_beta
    assert t_mr["id"] not in note_beta

    # Explicit user mention of alpha in beta's window surfaces alpha's task.
    note_beta_ask = chat.context_note("how is alpha looking?", seen={"key": "c:b2", "board": None, "lines": {}, "context": {}}, allow=allow_beta, now=now)
    assert t_scoped_a["id"] in note_beta_ask


def test_tasks_list_and_cli_respect_greenlight_only(gl_home, monkeypatch):
    now = 1_800_000_000
    (gl_home / "last.json").write_text(json.dumps({"ts": now, "rows": [
        {"id": "/wt/alpha/ws-a", "name": "ws-a", "path": "/wt/alpha/ws-a", "repo": "alpha", "project": "acme/alpha", "forge": "github"},
        {"id": "/wt/beta/ws-b", "name": "ws-b", "path": "/wt/beta/ws-b", "repo": "beta", "project": "acme/beta", "forge": "github"},
    ]}))
    t_a_ws = tasks.add("Alpha ws task", workspaces=["ws-a"], now=now - 100)
    t_a_unlinked = tasks.add("Alpha unlinked", projects=["acme/alpha"], now=now - 90)
    t_a_done = tasks.add("Alpha done", projects=["acme/alpha"], now=now - 85)
    tasks.close(t_a_done["id"], evidence="shipped", now=now - 80)
    t_b_ws = tasks.add("Beta ws task", workspaces=["ws-b"], now=now - 70)
    t_b_mr = tasks.add("Beta MR task", mr="acme/beta#77", now=now - 60)
    t_namesake = tasks.add("Other org alpha", mr="otherorg/alpha#5", now=now - 55)
    t_global = tasks.add("Global task", now=now - 50)

    only_alpha = json.dumps({"paths": ["/wt/alpha/ws-a"], "repos": ["alpha"]})
    monkeypatch.setenv("GREENLIGHT_ONLY", only_alpha)

    # Python API list_tasks() respects GREENLIGHT_ONLY and excludes other projects + namesake orgs.
    scoped_ids = {r["id"] for r in tasks.list_tasks()}
    assert scoped_ids == {t_a_ws["id"], t_a_unlinked["id"], t_global["id"]}
    assert t_b_ws["id"] not in scoped_ids
    assert t_b_mr["id"] not in scoped_ids
    assert t_namesake["id"] not in scoped_ids

    # status="all" includes done/dropped tasks while keeping GREENLIGHT_ONLY scoping.
    scoped_all_status = {r["id"] for r in tasks.list_tasks(status="all")}
    assert scoped_all_status == {t_a_ws["id"], t_a_unlinked["id"], t_a_done["id"], t_global["id"]}

    # only=False or include_all=True opts out of GREENLIGHT_ONLY.
    all_active_ids = {r["id"] for r in tasks.list_tasks(only=False)}
    assert {t_a_ws["id"], t_b_ws["id"], t_b_mr["id"], t_namesake["id"], t_global["id"]} <= all_active_ids
    assert t_a_done["id"] not in all_active_ids
    assert t_a_done["id"] in {r["id"] for r in tasks.list_tasks(include_all=True)}

    # CLI `tasks.py list`, `--all`, `--all-projects`, and `tasks.py add` under GREENLIGHT_ONLY.
    script = str(Path(__file__).resolve().parent.parent / "scripts" / "tasks.py")
    env = {**os.environ, "GREENLIGHT_HOME": str(gl_home), "GREENLIGHT_ONLY": only_alpha}

    p_list = subprocess.run([sys.executable, script, "list", "--json"], capture_output=True, text=True, check=False, env=env)
    assert p_list.returncode == 0, p_list.stderr
    assert {r["id"] for r in json.loads(p_list.stdout)} == {t_a_ws["id"], t_a_unlinked["id"], t_global["id"]}

    p_all = subprocess.run([sys.executable, script, "list", "--all", "--json"], capture_output=True, text=True, check=False, env=env)
    assert p_all.returncode == 0, p_all.stderr
    assert {t_a_ws["id"], t_a_done["id"], t_b_ws["id"], t_b_mr["id"], t_namesake["id"], t_global["id"]} <= {
        r["id"] for r in json.loads(p_all.stdout)
    }

    p_all_proj = subprocess.run([sys.executable, script, "list", "--all-projects", "--json"], capture_output=True, text=True, check=False, env=env)
    assert p_all_proj.returncode == 0, p_all_proj.stderr
    all_proj_ids = {r["id"] for r in json.loads(p_all_proj.stdout)}
    assert t_b_ws["id"] in all_proj_ids and t_a_done["id"] not in all_proj_ids

    p_add_scoped = subprocess.run([sys.executable, script, "add", "CLI scoped task", "--json"], capture_output=True, text=True, check=False, env=env)
    assert p_add_scoped.returncode == 0, p_add_scoped.stderr
    assert json.loads(p_add_scoped.stdout)["projects"] == ["acme/alpha"]

    p_add_global = subprocess.run([sys.executable, script, "add", "CLI global task", "--global", "--json"], capture_output=True, text=True, check=False, env=env)
    assert p_add_global.returncode == 0, p_add_global.stderr
    assert "projects" not in json.loads(p_add_global.stdout)

    # CLI --project flag and `tasks.py show` formatting.
    p_add_proj = subprocess.run(
        [sys.executable, script, "add", "CLI explicit projects", "--project", "acme/alpha", "--project", "acme/beta", "--json"],
        capture_output=True, text=True, check=False, env=env,
    )
    assert p_add_proj.returncode == 0, p_add_proj.stderr
    added_proj = json.loads(p_add_proj.stdout)
    assert added_proj["projects"] == ["acme/alpha", "acme/beta"]
    p_show = subprocess.run([sys.executable, script, "show", added_proj["id"]], capture_output=True, text=True, check=False, env=env)
    assert p_show.returncode == 0 and "projects:   acme/alpha, acme/beta" in p_show.stdout

    # Peer cache (peers-cache.json) resolves peer workspaces in tasks.list_tasks() and tolerates malformed watch.paths.
    (gl_home / "peers-cache.json").write_text(json.dumps({"peers": {"mac": {"rows": [
        {"id": "/mac/peer-b", "name": "peer-beta-ws", "path": "/mac/peer-b", "repo": "beta", "project": "acme/beta", "forge": "github"},
    ]}}}))
    t_peer_b = tasks.add("Peer beta task", workspaces=["peer-beta-ws"], now=now - 45)
    assert t_peer_b["id"] not in {r["id"] for r in tasks.list_tasks()}
    assert t_peer_b["id"] in {r["id"] for r in tasks.list_tasks(only={"paths": ["/mac/peer-b"], "repos": ["beta"]})}
    assert tasks.task_in_scope({**t_a_ws, "watch": {"paths": {"ws-a": 12345}}}, {"paths": ["/wt/alpha/ws-a"], "repos": ["alpha"]}) is True

    # _record_reply_unlocked passes window scope projects into tasks.capture_reply.
    monkeypatch.setattr(chat, "DIR", str(gl_home / "chat"))
    (gl_home / "chat").mkdir(exist_ok=True)
    allow_a = dash.BoardAllow({"ws-a": ("github", "acme/alpha", "#1", "sha1")})
    allow_a.projects = ["acme/alpha"]
    allow_a.outside = ["acme/beta"]

    class _FakeNorm:
        reply = "Sure, I'll follow up.\n[task: Follow up from alpha chat | done when: manual]\n[hexes:]"
        pending_done = None
        denials: list = []

    class _FakeReq:
        kind = ""
        stale_note = ""
        text = "please follow up"
        prompt = "p"
        snapshot = ("board", allow_a)
        reservation = None

    class _FakeRes:
        engine = "claude"
        norm = _FakeNorm()

    monkeypatch.setattr(chat, "remember_exchange", lambda *a, **kw: None)
    chat._record_reply_unlocked(_FakeReq(), _FakeRes(), None, True, {})
    captured_rows = [r for r in tasks.load() if r["text"] == "Follow up from alpha chat"]
    assert len(captured_rows) == 1 and captured_rows[0]["projects"] == ["acme/alpha"]
