"""Tests for Chief's task ledger surfaces (#646): chat.context_note TASKS block, snapshot items, nudge, and dash.py actions."""
import json
import os
import subprocess
import sys
from pathlib import Path

import chat
import dash
import dashboard_stream
import greenlight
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


def test_future_time_reminder_not_stalled_and_nudge_preserves_schedule(gl_home, monkeypatch):
    import ws_state

    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    now = 1_800_000_000
    # Created 48h ago, due 72h in the future -> must NOT be stalled.
    future_iso = "2027-01-20T09:00:00Z"
    t_rem = tasks.add("Send Friday release notes", done_when=f"time:{future_iso}", now=now - 48 * 3600)
    expected_nc = tasks.parse_iso(future_iso)[1]
    assert not tasks.is_stalled(t_rem, now=now)
    snap = tasks.snapshot_items(now=now)
    assert snap[0]["id"] == t_rem["id"] and snap[0]["stalled"] is False

    seen = {"key": "claude:rem", "board": None, "lines": {}, "context": {}}
    note = chat.context_note("hi", seen=seen, now=now)
    assert t_rem["id"] in note and "[STALLED]" not in note

    # Nudging a future reminder preserves its scheduled reminder timestamp instead of clobbering to ts + 3600.
    nudged, _ = tasks.nudge(t_rem["id"], [], now=now)
    assert nudged["next_check"] == expected_nc

    # Nudging a future reminder linked to a workspace that moved persists BOTH watch state and movement note.
    t_rem_ws = tasks.add("Check deploy on Friday", done_when=f"time:{future_iso}", workspaces=["ws-rem"], now=now - 3600)
    r1 = [{"id": "r1", "name": "ws-rem", "path": "/w/ws-rem", "project": "acme/repo", "forge": "github",
           "next": {"step": "ci_green", "owner": "agent"}, "mr": {"ref": "#8", "state": "opened", "pipeline": "running"}}]
    r2 = [{"id": "r1", "name": "ws-rem", "path": "/w/ws-rem", "project": "acme/repo", "forge": "github",
           "next": {"step": "merge", "owner": "greenlight"}, "mr": {"ref": "#8", "state": "opened", "pipeline": "success"}}]
    first_nudge, _ = tasks.nudge(t_rem_ws["id"], r1, now=now)
    assert (first_nudge.get("watch") or {}).get("sig"), "initial watch signature persisted on time: nudge"
    moved_nudge, moved_line = tasks.nudge(t_rem_ws["id"], r2, now=now + 60)
    assert "moved:" in moved_line
    assert any("moved: ws-rem at merge" in h.get("note", "") for h in moved_nudge["history"])
    assert (moved_nudge.get("watch") or {}).get("sig") != (first_nudge.get("watch") or {}).get("sig")

    # Once past the reminder time, it IS stalled.
    assert tasks.is_stalled(nudged, now=expected_nc + 60)

    # Non-finite stall_after falls back to STALL_AFTER (24h) without crashing.
    assert tasks.is_stalled({**t_rem, "done_when": "manual", "due": None, "stall_after": float("inf")}, now=now) is True


def test_nudge_manual_young_task_missing_scan_and_concurrent_close(gl_home, monkeypatch):
    now = 1_800_000_000
    rows = [
        {"id": "1", "name": "ws-m", "path": "/w/ws-m", "project": "acme/repo", "forge": "github",
         "next": {"step": "done", "owner": "me"}, "mr": {"ref": "#5", "state": "merged"}},
    ]
    # 1. Manual task younger than 24h still invokes judge on nudge.
    t_man = tasks.add("Verify deploy logs", done_when="manual", workspaces=["ws-m"], now=now - 120)
    judged = []

    def fake_judge(state, question):
        judged.append((state, question))
        return {"value": True, "prob": 0.95}

    closed_man, _ = tasks.nudge(t_man["id"], rows, judge=fake_judge, now=now)
    assert len(judged) == 1 and closed_man["status"] == "done"

    # 2. Nudging via dash.chief_task_op when last.json is absent never falsely closes a workspace_removed task.
    t_rm = tasks.add("Wait for worktree removal", done_when="workspace_removed", workspaces=["remote-ws"], now=now - 36 * 3600)
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    res_no_scan = dash.chief_task_op("nudge", t_rm["id"])
    assert res_no_scan["ok"] is True and res_no_scan["task"]["status"] == "open"

    # 3. Concurrent close during a slow forge check is never overwritten with 'checked now' / next_check.
    t_race = tasks.add("Watch MR merge", done_when="mr_merged", mr="acme/repo#88", now=now - 600)

    def racing_forge(kind, project, number, forge_name):
        tasks.close(t_race["id"], evidence="closed concurrently", now=now)
        return "opened"

    after_race, race_summary = tasks.nudge(t_race["id"], [], forge=racing_forge, now=now)
    assert after_race["status"] == "done" and after_race["next_check"] is None
    assert "already done" in race_summary
    assert not any(h.get("note") == "checked now" for h in after_race["history"])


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


def test_snapshot_items_and_malformed_records_are_resilient(gl_home):
    now = 1_800_000_000
    t_open = tasks.add("Open item", workspaces=["ws-a"], now=now - 100)
    t_stalled = tasks.add("Stalled item", workspaces=["ws-b"], now=now - 36 * 3600)
    t_done_recent = tasks.add("Recent done", now=now - 3600)
    tasks.close(t_done_recent["id"], evidence="merged", now=now - 60)
    t_done_old = tasks.add("Old done", now=now - 10 * 86400)
    tasks.close(t_done_old["id"], evidence="merged long ago", now=now - 9 * 86400)
    t_drop = tasks.add("Dropped", now=now - 100)
    tasks.drop(t_drop["id"], reason="nope", now=now - 50)

    # Hand-edited malformed task in tasks.json must never crash snapshot_items or format_context.
    raw = json.loads(tasks.file().read_text())
    raw["tasks"].append({
        "id": "t-bad00001", "ts": "not-an-int", "status": "open", "text": "Malformed due",
        "due": "not-a-date", "next_check": True, "history": ["bad", {"ts": "nope", "note": "kept"}],
        "links": "broken", "watch": "broken",
    })
    tasks.file().write_text(json.dumps(raw))

    items = tasks.snapshot_items(now=now)
    ids = [it["id"] for it in items]
    assert ids[0] == t_stalled["id"]
    assert items[0]["stalled"] is True
    assert t_open["id"] in ids
    assert t_done_recent["id"] in ids
    assert t_done_old["id"] not in ids
    assert t_drop["id"] not in ids
    assert "t-bad00001" in ids

    block, _ = tasks.format_context(tasks.load(), now=now)
    assert "t-bad00001" in block


def test_nudge_closes_satisfied_task_or_notes_checked_now(gl_home):
    now = 1_800_000_000
    t_ci = tasks.add("Watch CI", done_when="ci_green", workspaces=["ws-ci"], next_check=now + 3600, now=now - 600)
    t_open = tasks.add("Keep watching", done_when="mr_merged", workspaces=["ws-open"], next_check=now + 3600, now=now - 600)

    rows = [
        {"id": "1", "name": "ws-ci", "path": "/w/ws-ci", "project": "acme/repo", "forge": "github",
         "next": {"step": "merge", "owner": "greenlight"}, "mr": {"ref": "#10", "state": "opened", "pipeline": "success"}},
        {"id": "2", "name": "ws-open", "path": "/w/ws-open", "project": "acme/repo", "forge": "github",
         "next": {"step": "ci_green", "owner": "agent"}, "mr": {"ref": "#11", "state": "opened", "pipeline": "running"}},
    ]

    closed_rec, closed_line = tasks.nudge(t_ci["id"], rows, now=now)
    assert closed_rec["status"] == "done"
    assert "CI green" in (closed_rec.get("evidence") or "") or "passed" in (closed_rec.get("evidence") or "")
    assert "closed" in closed_line

    still_rec, still_line = tasks.nudge(t_open["id"], rows, now=now)
    assert still_rec["status"] == "open"
    assert still_rec["next_check"] == now + tasks.RECHECK
    assert any("checked now" in h.get("note", "") or "moved:" in h.get("note", "") for h in still_rec["history"])
    assert still_line


def test_dash_chief_task_op_and_cli_and_stream_delta(gl_home, monkeypatch):
    now = 1_800_000_000
    t1 = tasks.add("Close me from Center", workspaces=["ws-1"], now=now - 100)
    t2 = tasks.add("Drop me from Center", workspaces=["ws-2"], now=now - 100)
    t3 = tasks.add("Nudge me from Center", done_when="mr_merged", workspaces=["ws-3"], now=now - 36 * 3600)

    resolved: list[tuple[str, str]] = []
    poked = []
    monkeypatch.setattr(greenlight, "resolve", lambda key, why="": resolved.append((key, why)))
    monkeypatch.setattr(dash, "poke_streams", lambda: poked.append(True))

    # Attach an open ask key to t1 to verify close resolves it.
    raw = json.loads(tasks.file().read_text())
    for r in raw["tasks"]:
        if r["id"] == t1["id"]:
            r["watch"] = {"asked": [tasks.ping_key(r)]}
    tasks.file().write_text(json.dumps(raw))

    res_close = dash.chief_task_op("close", t1["id"])
    assert res_close["ok"] is True and res_close["task"]["status"] == "done"
    assert resolved == [(tasks.ping_key(t1), "task closed from Center")]

    res_drop = dash.chief_task_op("drop", t2["id"])
    assert res_drop["ok"] is True and res_drop["task"]["status"] == "dropped"
    assert len(poked) == 2

    # Nudge via CLI with a ping that prints to stdout must still produce valid JSON stdout.
    (gl_home / "last.json").write_text(json.dumps({"ts": now, "rows": [
        {"id": "3", "name": "ws-3", "path": "/w/ws-3", "project": "acme/repo", "forge": "github",
         "next": {"step": "review", "owner": "me"}, "mr": {"ref": "#33", "state": "opened"}},
    ]}))
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent.parent / "scripts" / "dash.py"), "chief-task", "nudge", t3["id"]],
        capture_output=True, text=True, check=False,
        env={**os.environ, "GREENLIGHT_HOME": str(gl_home)},
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["ok"] is True and parsed["id"] == t3["id"]

    # Missing task error is clean (not double-quoted KeyError repr).
    proc_missing = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent.parent / "scripts" / "dash.py"), "chief-task", "close", "t-deadbeef"],
        capture_output=True, text=True, check=False,
        env={**os.environ, "GREENLIGHT_HOME": str(gl_home)},
    )
    parsed_missing = json.loads(proc_missing.stdout)
    assert parsed_missing["ok"] is False
    assert parsed_missing["error"].startswith("task not found:")

    # Stream delta frame detects changes in `tasks` and bumps rev.
    st = dashboard_stream.stream_state()
    f1 = dashboard_stream.encode_delta_frame({"ts": 1, "pucks": [], "trees": [], "tasks": [], "usage": []}, st)
    assert f1["kind"] == "full"
    f2 = dashboard_stream.encode_delta_frame({"ts": 2, "pucks": [], "trees": [], "tasks": tasks.snapshot_items(), "usage": []}, st)
    assert f2["kind"] == "delta" and f2["rev"] != f1["rev"]
    assert len(f2["tasks"]) >= 1
