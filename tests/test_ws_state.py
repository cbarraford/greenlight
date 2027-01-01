"""Tests for scripts/ws_state.py: local_work, resolve_card_key, observe edge transitions, reset_attempts, current_key, and CLI."""
import json
import subprocess
import sys
from unittest import mock

import pytest

import ws_state


def test_local_work_strips_git_outputs_and_handles_errors(tmp_path):
    # Empty path -> {}
    assert ws_state.local_work("") == {}

    # BUG-CORE-1: outputs with trailing newlines/whitespace must still parse cleanly
    # (one `git status --porcelain=v2 --branch` gives HEAD, the upstream's ahead count and the dirty entries)
    st = "status", "--porcelain=v2", "--branch", "--untracked-files=normal"

    def fake_git(_path, *args):
        if args == st:
            return "# branch.oid sha-head\n# branch.head main\n1 .M N... 100644 100644 100644 h1 h2 a.py\n? b.py\n"
        if args == ("rev-list", "--count", "sha-mr..HEAD"):
            return "  3 \n"
        return ""

    with mock.patch.object(ws_state, "git", side_effect=fake_git):
        assert ws_state.local_work(str(tmp_path), mr_sha="sha-mr") == {"dirty": 2, "ahead": 3}

    # Same HEAD as mr_sha (with trailing newline) -> clean, not ahead
    def fake_git_clean(_path, *args):
        return "# branch.oid sha-mr\n# branch.head main\n" if args == st else ""

    with mock.patch.object(ws_state, "git", side_effect=fake_git_clean):
        assert ws_state.local_work(str(tmp_path), mr_sha="sha-mr") == {}

    # mr_sha missing locally -> falls back to the upstream's ahead count (and defaults to 1 if no upstream)
    def fake_git_fallback(_path, *args):
        if args == st:
            return "# branch.oid sha-local\n# branch.head main\n# branch.upstream origin/main\n# branch.ab +2 -0\n"
        if args == ("rev-list", "--count", "sha-mr..HEAD"):
            return None
        return ""

    with mock.patch.object(ws_state, "git", side_effect=fake_git_fallback):
        assert ws_state.local_work(str(tmp_path), mr_sha="sha-mr") == {"dirty": 0, "ahead": 2}

    def fake_git_no_upstream(_path, *args):
        return "# branch.oid sha-local\n# branch.head main\n" if args == st else None

    with mock.patch.object(ws_state, "git", side_effect=fake_git_no_upstream):
        assert ws_state.local_work(str(tmp_path), mr_sha="sha-mr") == {"dirty": 0, "ahead": 1}

    # No mr_sha -> the upstream's ahead count; timeout/None returns {}
    with mock.patch.object(ws_state, "git", side_effect=lambda _p, *a: "# branch.oid x\n# branch.ab +4 -0 \n" if a == st else ""):
        assert ws_state.local_work(str(tmp_path)) == {"dirty": 0, "ahead": 4}
    with mock.patch.object(ws_state, "git", return_value=None):
        assert ws_state.local_work(str(tmp_path)) == {}

def test_resolve_card_key_by_worktree_path(gl_home, tmp_path, monkeypatch):
    """`fullsend.py on <worktree path>` takes the path as given: absolute, through a link, with a trailing slash, or `.`."""
    wt = tmp_path / "spaces" / "feat-a"
    wt.mkdir(parents=True)
    (tmp_path / "link").symlink_to(wt)
    rows = [{"id": str(wt), "path": str(wt), "name": "feat-a"}, {"id": "id-2", "name": "no-path"},
            {"id": "id-3", "path": str(tmp_path / "spaces" / "other"), "name": "feat-a"}]
    (gl_home / "last.json").write_text(json.dumps({"rows": rows}))
    monkeypatch.chdir(wt)
    monkeypatch.setenv("HOME", str(tmp_path))
    for arg in (str(wt), f"{wt}/", str(tmp_path / "link"), ".", "~/spaces/feat-a"):
        assert ws_state.resolve_card_key(arg)[1]["id"] == str(wt), arg
    for arg in ("", str(tmp_path / "spaces"), str(wt / "src")):
        with pytest.raises(LookupError, match="no scanned workspace"):
            ws_state.resolve_card_key(arg)


def test_resolve_card_key_path_skips_damaged_rows_and_refuses_two_matches(gl_home, tmp_path):
    wt = tmp_path / "feat-a"
    wt.mkdir()
    (tmp_path / "link").symlink_to(wt)
    row = {"id": "id-1", "name": "feat-a", "path": str(wt)}
    damaged = [{"id": "id-2", "name": "number", "path": 42}, {"id": "id-3", "name": "nul", "path": "/a\0b"}]
    assert ws_state.resolve_card_key(str(wt), rows=[*damaged, row])[1]["id"] == "id-1"
    with pytest.raises(LookupError, match="no scanned workspace"):
        ws_state.resolve_card_key("typo", rows=damaged)
    linked = {"id": "id-4", "name": "linked", "path": str(tmp_path / "link")}
    with pytest.raises(ValueError, match="ambiguous workspace"):
        ws_state.resolve_card_key(str(wt), rows=[linked, row])


def test_resolve_card_key_reads_a_path_ending_in_a_number_as_a_path_first(gl_home, tmp_path, monkeypatch):
    for name in ("fix#12", "fix!12"):
        (tmp_path / "spaces" / "octo" / name).mkdir(parents=True)
    rows = [{"id": "hash", "name": "hash", "path": str(tmp_path / "spaces/octo/fix#12")},
            {"id": "bang", "name": "bang", "path": str(tmp_path / "spaces/octo/fix!12")},
            {"id": "mr", "name": "mr", "path": str(tmp_path / "mr"), "forge": "github", "project": "octo/fix", "mr": {"iid": 12}}]
    monkeypatch.chdir(tmp_path / "spaces")
    assert ws_state.resolve_card_key("octo/fix#12", rows=rows)[1]["id"] == "hash"
    assert ws_state.resolve_card_key("octo/fix!12", rows=rows)[1]["id"] == "bang"
    assert ws_state.resolve_card_key("octo/fix#12", project="octo/fix", rows=rows)[1]["id"] == "mr"  # --project says it's an MR
    monkeypatch.chdir(tmp_path)  # no such folder here: the MR
    assert ws_state.resolve_card_key("octo/fix#12", rows=rows)[1]["id"] == "mr"


def test_resolve_card_key_and_current_key(gl_home):
    rows = [
        {"id": "id-1", "name": "feat-a", "forge": "github", "project": "octo/app", "mr": {"iid": 11}},
        {"id": "id-2", "name": "feat-b", "forge": "gitlab", "project": "acme/widgets", "mr": {"iid": 42}},
        {"id": "id-3", "name": "dup", "forge": "github", "project": "octo/app", "mr": {"iid": 42}},
        {"id": "id-4", "name": "dup", "forge": "github", "project": "octo/other", "mr": {"iid": 42}},
    ]
    (gl_home / "last.json").write_text(json.dumps({"rows": rows}))

    # Resolve by name, #N, !N, proj#N, exact card key
    k1, r1 = ws_state.resolve_card_key("feat-a")
    assert k1 == "feat-a" and r1["id"] == "id-1"
    k2, r2 = ws_state.resolve_card_key("!42")
    assert k2 == "feat-b" and r2["id"] == "id-2"
    k3, r3 = ws_state.resolve_card_key("#11")
    assert k3 == "feat-a" and r3["id"] == "id-1"
    k4, r4 = ws_state.resolve_card_key("octo/other#42")
    assert r4["id"] == "id-4" and k4.startswith("dup")

    # Ambiguous MR ref and ambiguous workspace name (when bare card belongs to a different id) raise ValueError
    with pytest.raises(ValueError, match="ambiguous MR"):
        ws_state.resolve_card_key("#42")
    ws_state.save(ws_state.blank("dup") | {"id": "id-old"})
    with pytest.raises(ValueError, match="ambiguous workspace"):
        ws_state.resolve_card_key("dup")
    with pytest.raises(LookupError, match="no scanned workspace"):
        ws_state.resolve_card_key("missing-ws")

    # BUG-CORE-11: current_key resolves via full rows with migrate=False (no .owner-* files or migration marker written)
    assert ws_state.current_key("feat-a") == "feat-a"
    assert not ws_state.owner_file("id-1").exists() and not (ws_state.DIR / ".owners-migrated").exists()
    with pytest.raises(SystemExit, match="ambiguous"):
        ws_state.current_key("dup")
    assert ws_state.current_key("nonexistent") == "nonexistent"


def test_observe_transitions_and_reset_attempts(gl_home):
    r = {
        "id": "w-obs", "name": "obs-ws", "path": "/nonexistent", "branch": "obs-ws",
        "project": "octo/app", "forge": "github", "goal": "Merge #5: ship",
        "agent": {"state": "done", "type": "claude", "last": "Fixed unit tests"},
        "next": {"step": "ci_green", "owner": "agent", "action": "Fix CI"},
        "life": {"at": "2.1"},
        "mr": {"iid": 5, "ref": "#5", "title": "ship", "state": "opened", "role": "author",
               "sha": "sha1", "target_branch": "main", "pipeline": "failed",
               "failed_jobs": [{"name": "lint", "stage": "test"}]},
    }
    c, moved = ws_state.observe(r, "Merge #5 — done when #5 merges", recs=[])
    assert moved == ("", "2.1 ci_green/agent")
    assert c["open_risks"] == ["CI failed: lint"]

    # Record stage attempts, check stage_attempts(), then reset_attempts() for one step and globally
    ws_state.record_attempt("obs-ws", step="ci_green", sig="ci_green@sha1", agent="claude", sha="sha1", mr_iid=5)
    c = ws_state.load("obs-ws")
    att = ws_state.stage_attempts(c, r)
    assert att and att["count"] == 1 and att["stuck"] is True
    c["dispatches"].append({"ts": 1, "agent": "codex", "step": "threads", "sig": "threads@sha1", "pending": False})
    ws_state.save(c)
    c = ws_state.reset_attempts("obs-ws", step="ci_green")
    assert all(d["step"] != "ci_green" for d in c["dispatches"])
    assert any(d["step"] == "threads" for d in c["dispatches"])
    c = ws_state.reset_attempts("obs-ws")
    assert c["dispatches"] == [] and c["forks"] == {}

    # Stage transition records transition history
    r2 = {**r, "next": {"step": "merge", "owner": "greenlight", "action": "merge"}, "life": {"at": "5.1"}}
    c2, moved2 = ws_state.observe(r2, recs=[])
    assert moved2 == ("2.1 ci_green/agent", "5.1 merge/greenlight")
    assert len(c2["transitions"]) == 2


@pytest.mark.parametrize("step", ["verified", "no_conflicts"])
def test_stage_records_new_head_before_pending_check(gl_home, step):
    row = {"id": "w", "name": "pr", "path": "/nonexistent", "branch": "feat", "project": "octo/app", "forge": "github",
           "mr": {"iid": 5, "ref": "#5", "target_branch": "main"}, "next": {"step": step, "owner": "agent"}}
    for sha in ("a", "b", "b"):
        row["mr"]["sha"] = sha
        ws_state.observe(row, recs=[])
    card, moved = ws_state.observe(row | {"next": {"step": "no_conflicts", "owner": "ci"}}, recs=[])
    assert not moved
    assert [e["sha"] for e in card["activity"] if e["kind"] == "stage"] == ["b", "b", "a"]


def test_github_recheck_preserves_attempts_until_conflict_confirmed(gl_home):
    row = {"id": "w", "name": "pr", "path": "/nonexistent", "branch": "feat", "project": "octo/app", "forge": "github",
           "mr": {"iid": 5, "ref": "#5", "sha": "same", "target_branch": "main"},
           "next": {"step": "verified", "owner": "agent"}}
    ws_state.observe(row, recs=[])
    ws_state.record_attempt("pr", step="verified", sig="verified@same", agent="codex", sha="same", mr_iid=5)
    pending = row | {"next": {"step": "no_conflicts", "owner": "ci"}, "mr": row["mr"] | {"conflicts": None}}
    _, moved = ws_state.observe(pending, recs=[])
    assert not moved and pending["_mr_inconclusive"] and not pending["_state_reset"]
    card, moved = ws_state.observe(row, recs=[])
    assert not moved and len(card["dispatches"]) == 1
    dirty = row | {"next": {"step": "no_conflicts", "owner": "agent"}, "mr": row["mr"] | {"conflicts": True}}
    card, moved = ws_state.observe(dirty, recs=[])
    assert moved and dirty["_state_reset"] and not card["dispatches"]
    ws_state.record_attempt("pr", step="no_conflicts", sig="no_conflicts@same", agent="codex", sha="same", mr_iid=5)
    for check in (pending, pending, dirty):
        card, moved = ws_state.observe(check, recs=[])
        assert not moved and not check["_state_reset"] and len(card["dispatches"]) == 1
    assert [e["summary"] for e in reversed(card["activity"]) if e["kind"] == "stage"] == [
        "(new) → verified/agent", "verified/agent → no_conflicts/ci", "no_conflicts/ci → verified/agent",
        "verified/agent → no_conflicts/agent", "no_conflicts/agent → no_conflicts/ci", "no_conflicts/ci → no_conflicts/agent",
    ]

    ws_state.observe(pending | {"mr": pending["mr"] | {"sha": ""}}, recs=[])
    ws_state.observe(pending, recs=[])
    updated = pending | {"mr": pending["mr"] | {"sha": "123456789abcdef"}}
    for _ in range(2):
        card, _ = ws_state.observe(updated, recs=[])
    stages = [e for e in card["activity"] if e["kind"] == "stage"]
    assert [e["sha"] for e in stages[:2]] == ["123456789abc", "same"]
    assert stages[0]["summary"] == "no_conflicts/ci → no_conflicts/ci"
    assert stages[2]["sha"] == ""
    retargeted = updated | {"mr": updated["mr"] | {"target_branch": "stable"}}
    for _ in range(2):
        card, _ = ws_state.observe(retargeted, recs=[])
    checks = [e for e in card["activity"] if e["kind"] == "stage"]
    assert [e["target"] for e in checks[:2]] == ["stable", "main"]
    assert checks[0]["sha"] == checks[1]["sha"] == "123456789abc"


def test_ws_state_cli_show_and_steward(gl_home, monkeypatch, capsys):
    rows = [{
        "id": "w-cli", "name": "cli-ws", "path": "/nonexistent", "branch": "cli-ws",
        "project": "octo/app", "forge": "github", "goal": "Merge #8: demo",
        "agent": {"state": "none", "type": None, "last": ""},
        "next": {"step": "ci_green", "owner": "agent", "action": "Fix CI"},
        "life": {"at": "2.1"},
        "mr": {"iid": 8, "ref": "#8", "title": "demo", "state": "opened", "role": "author", "sha": "sha8", "target_branch": "main"},
    }]
    (gl_home / "last.json").write_text(json.dumps({"rows": rows}))
    ws_state.observe(rows[0], "Merge #8", recs=[])

    def run_cli(*args):
        monkeypatch.setattr(sys, "argv", ["ws_state.py", *args])
        ws_state.main()
        return capsys.readouterr().out

    shown = json.loads(run_cli("show", "cli-ws", "--json"))
    assert shown["ws"] == "cli-ws" and shown["goal_contract"] == "Merge #8"

    st_on = json.loads(run_cli("steward", "#8", "on", "--json"))
    assert st_on["steward"] is True and st_on["head"] == "sha8" and st_on["target"] == "main"

    st_log = json.loads(run_cli("steward", "cli-ws", "log", "--json"))
    assert st_log["steward"] is True and st_log["activity"]

    st_off = json.loads(run_cli("steward", "cli-ws", "off", "--json"))
    assert st_off["steward"] is False

    # Git helper timeout returns None cleanly
    with mock.patch.object(ws_state.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 5)):
        assert ws_state.git("/tmp", "status") is None


def test_preview_shares_immutable_card_bytes_and_keeps_identity_per_view(gl_home):
    ws_state.DIR.mkdir()
    card = ws_state.path("reuse")
    card.write_text(json.dumps({"id": "a", "ws": "reuse", "activity": [{"kind": "test"}]}))
    row = {"name": "reuse", "id": "a"}
    before = ws_state.CardSnapshot()
    assert before.keyed([dict(row)])[0]["card"] == "reuse"
    read = before.load("reuse")
    read["activity"][0]["kind"] = "changed"
    card.write_text(json.dumps({"id": "b", "ws": "reuse", "activity": []}))
    assert before.load("reuse")["activity"] == [{"kind": "test"}]
    other = {"name": "reuse", "id": "b"}
    assert before.keyed([dict(other)])[0]["card"] != "reuse"
    after = ws_state.CardSnapshot()
    assert after.keyed([dict(row)])[0]["card"] != "reuse"
    assert after.keyed([dict(other)])[0]["card"] == "reuse"
    assert after.load("reuse")["activity"] == []
    assert not list(ws_state.DIR.glob(".owner*"))


def test_preview_observes_pointer_replacement_between_frames(gl_home):
    ws_state.DIR.mkdir()
    row = {"name": "new", "id": "same"}
    pointer = ws_state.owner_file("same")
    pointer.write_text(json.dumps({"id": "same", "card": "original"}))
    frame = ws_state.CardSnapshot()
    assert frame.keyed([dict(row)])[0]["card"] == "original"
    pointer.write_text(json.dumps({"id": "same", "card": "changed"}))
    assert frame.keyed([dict(row)])[0]["card"] == "original"
    assert ws_state.CardSnapshot().keyed([dict(row)])[0]["card"] == "changed"


def test_bulk_preview_preserves_escaped_names_owners_and_qualified_twins(gl_home):
    ws_state.DIR.mkdir()
    rows = [{"name": f"feature/{i}", "id": str(i)} for i in range(80)]
    rows.extend([{"name": "feature/0", "id": "twin"}, {"name": "café/@01", "id": "accent"}])
    qualified = "feature/0@id-" + ws_state.digest("twin")
    for name, wid in [("feature/0", "0"), (qualified, "twin"), ("other", "1"), ("café/@01", "accent")]:
        ws_state.path(name).write_text(json.dumps({"id": wid, "ws": name, "goal_contract": wid}))
    ws_state.owner_file("1").write_text(json.dumps({"id": "1", "card": "other"}))
    ws_state.path("feature/2").write_text("{")
    expected = ws_state.keyed([dict(r) for r in rows], migrate=False)
    with mock.patch.object(ws_state, "_owner", wraps=ws_state._owner) as owners:
        frame = ws_state.CardSnapshot()
        assert frame.keyed([dict(r) for r in rows]) == expected
        assert frame.keyed([dict(r) for r in rows]) == expected
        assert frame.load("café/@01")["goal_contract"] == "accent"
        assert frame.load(qualified)["goal_contract"] == "twin"
        owners.assert_called_once_with("1")
    assert not (ws_state.DIR / ".owners-migrated").exists()


def test_missing_bulk_cards_are_checked_again_next_frame(gl_home):
    rows = [{"name": f"feature-{i}", "id": str(i)} for i in range(50)]
    first = ws_state.CardSnapshot()
    with mock.patch.object(ws_state, "_stat_key", side_effect=AssertionError("missing directory")):
        first.keyed([dict(r) for r in rows])
    ws_state.DIR.mkdir()
    (ws_state.DIR / ".owners-migrated").touch()
    ws_state.path("feature-0").write_text(json.dumps({"id": "reused"}))
    assert first.keyed([dict(r) for r in rows])[0]["card"] == "feature-0"
    expected = ws_state.keyed([dict(r) for r in rows], migrate=False)
    assert expected[0]["card"] != "feature-0"
    assert ws_state.CardSnapshot().keyed([dict(r) for r in rows]) == expected
    with mock.patch.object(ws_state.os, "scandir", side_effect=PermissionError):
        assert ws_state.CardSnapshot().keyed([dict(r) for r in rows]) == expected
    for i in range(len(rows) * 4):
        (ws_state.DIR / f"older-{i}").touch()
    assert ws_state._state_filenames(len(rows)) is None
    assert ws_state.CardSnapshot().keyed([dict(r) for r in rows]) == expected


def test_step_move_carries_the_branch_hashed(gl_home, monkeypatch):
    """The outcome ledger (decisions.py) tells a switched checkout's moves apart by the step_move's branch_h."""
    import diag
    monkeypatch.setattr(diag, "_leak", False)
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")
    ws_state.emit_step_move({"name": "ws-a", "project": "acme/widgets", "branch": "beta"}, [], "4.3 threads/agent", "5.3 done/done", 1_800_000_000)
    ev = [json.loads(x) for x in diag.path().read_text().splitlines() if '"step_move"' in x][-1]
    assert ev["branch_h"] == diag.h("beta") and "beta" not in json.dumps(ev)


def test_a_folder_name_too_long_for_a_file_name_keeps_its_card(gl_home):
    one, two = "漢" * 40, "漢" * 39 + "字"
    for n in (one, two):
        ws_state.observe({"id": f"w-{n}", "name": n, "goal": f"Goal of {n}", "branch": "b", "next": {"step": "ci_green"}, "mr": None})
        assert len(ws_state.path(n).name) <= 241
    assert [ws_state.load(n)["goal_contract"] for n in (one, two)] == [f"Goal of {n}" for n in (one, two)]
    assert ws_state.safe("dark mode/é") == "dark%20mode%2F%C3%A9" and ws_state.safe("a" * 236) == "a" * 236  # no other card moves


def test_confirm_drift_is_idempotent_when_already_cleared(gl_home):
    ws_state.set_steward("ws-idle", True)
    before = len(ws_state.load("ws-idle")["activity"])
    card, ping_key = ws_state.confirm_drift("ws-idle")
    assert card["steward"] is True
    assert card["steward_drift"] is None
    assert ping_key is None
    assert len(card["activity"]) == before

    # Confirming an active drift records its ping_key in steward_confirmed_prev for idempotent re-confirms
    with ws_state.lock():
        c = ws_state.load("ws-idle")
        c["steward_drift"] = {"kind": "head_changed", "sha": "abcd1234", "old_value": "00001111", "ping_key": "@drift:ws-idle:abc", "ts": 10}
        ws_state.save(c)
    card2, pk2 = ws_state.confirm_drift("ws-idle")
    assert pk2 == "@drift:ws-idle:abc"
    assert card2["steward_confirmed_prev"]["ping_key"] == "@drift:ws-idle:abc"
    card3, pk3 = ws_state.confirm_drift("ws-idle")
    assert pk3 is None and card3["steward_confirmed_prev"]["ping_key"] == "@drift:ws-idle:abc"

    # Expected drift guard refuses to confirm replacement drifts (newer ts, different old_value, or different kind)
    stale = {"kind": "head_changed", "sha": "old11111", "old_value": "00001111", "ping_key": "@drift:ws-idle:old", "ts": 10}
    recreated = {"kind": "head_changed", "sha": "old11111", "old_value": "00001111", "ping_key": "@drift:ws-idle:old", "ts": 25}
    with ws_state.lock():
        c = ws_state.load("ws-idle")
        c["steward_drift"] = recreated
        ws_state.save(c)
    assert ws_state.confirm_drift("ws-idle", expected=stale)[1] is None
    assert ws_state.confirm_drift("ws-idle", expected={**recreated, "old_value": "deadbeef"})[1] is None
    assert ws_state.confirm_drift("ws-idle", expected={**recreated, "kind": "target_changed", "target": "release"})[1] is None
    c_ok, pk_ok = ws_state.confirm_drift("ws-idle", expected=recreated)
    assert pk_ok == "@drift:ws-idle:old" and c_ok["steward_drift"] is None


def test_cli_steward_ping_cleanup_isolation(gl_home, monkeypatch, capsys):
    import decisions
    import greenlight

    now_f = 1_700_000_000.75
    now_int = 1_700_000_000
    monkeypatch.setattr(ws_state.time, "time", lambda: now_f)
    ws_state.set_steward("repo", True)
    with ws_state.lock():
        c = ws_state.load("repo")
        c["steward_drift"] = {"kind": "head_changed", "sha": "aaaa1111", "old_value": "00000000", "ping_key": "@drift:repo:p1", "ts": 10}
        ws_state.save(c)
    open_pings = {
        "@drift:repo:p1": 10,
        "@drift:repo:sub:other": 10,
        "@rereview:repo:rr1": 10,
        "@rereview:repo:sub:rr2": 10,
    }
    open_records: list[dict] = []
    resolved: list[tuple[str, object]] = []
    released: list[str] = []
    monkeypatch.setattr(greenlight, "pinged", lambda: dict(open_pings))
    monkeypatch.setattr(decisions, "load", lambda: list(open_records))
    monkeypatch.setattr(decisions, "is_open", lambda r: bool(r.get("open", True)))
    monkeypatch.setattr(greenlight, "resolve", lambda pk, _why, only=None: (resolved.append((pk, only)), open_pings.pop(pk, None)))
    monkeypatch.setattr(greenlight, "release_closed_key", lambda pk: (released.append(pk), open_pings.pop(pk, None), True)[2])

    ws_state._cli_steward(["steward", "repo", "confirm", "--json"], lambda _f: None)
    capsys.readouterr()
    assert resolved == [("@drift:repo:p1", None)]
    assert "@drift:repo:sub:other" in open_pings

    # Idempotent CLI re-confirm resolves older open record via conditional `only=rec`
    old_rec = {"id": "d1", "key": "@drift:repo:p1", "ts": 10, "last_ts": 10, "asked": 1, "open": True}
    open_pings["@drift:repo:p1"] = 10
    open_records[:] = [old_rec]
    resolved.clear()
    ws_state._cli_steward(["steward", "repo", "confirm", "--json"], lambda _f: None)
    capsys.readouterr()
    assert resolved == [("@drift:repo:p1", old_rec)]

    # Conflicting or malformed timestamps fail closed: refreshed pinged ts, malformed last_ts, or sentinel -1 stay open
    for bad_ping, bad_rec in (
        (now_int, {"id": "d2", "key": "@drift:repo:p1", "ts": 10, "last_ts": 10, "asked": 1, "open": True}),
        (10, {"id": "d3", "key": "@drift:repo:p1", "ts": 10, "last_ts": "bad", "asked": 1, "open": True}),
        (10, {"id": "d4", "key": "@drift:repo:p1", "ts": -1, "last_ts": None, "asked": 1, "open": True}),
    ):
        open_pings["@drift:repo:p1"] = bad_ping
        open_records[:] = [bad_rec]
        resolved.clear()
        released.clear()
        ws_state._cli_steward(["steward", "repo", "confirm", "--json"], lambda _f: None)
        capsys.readouterr()
        assert resolved == [] and released == [] and "@drift:repo:p1" in open_pings

    # Older orphan pinged entry with no open decision record uses atomic release_closed_key
    open_pings["@drift:repo:p1"] = 10
    open_records.clear()
    ws_state._cli_steward(["steward", "repo", "confirm", "--json"], lambda _f: None)
    capsys.readouterr()
    assert released == ["@drift:repo:p1"] and resolved == []

    # CLI off closes only exact card's @rereview ping, not repo:sub's
    resolved.clear()
    ws_state._cli_steward(["steward", "repo", "off", "--json"], lambda _f: None)
    capsys.readouterr()
    assert resolved == [("@rereview:repo:rr1", None)]
    assert "@rereview:repo:sub:rr2" in open_pings


def test_resolve_steward_pings_real_storage_preserves_concurrent_replacement(gl_home, monkeypatch):
    import decisions
    import greenlight

    monkeypatch.setattr(greenlight, "STATE", gl_home)
    monkeypatch.setattr(decisions, "FILE", gl_home / "decisions.jsonl", raising=False)
    ws_state.set_steward("repo", True)
    card = ws_state.load("repo")

    # 1. Real on-disk older drift decision is resolved and removed from pinged.json
    pk_old = "@drift:repo:old1"
    old_rec = {"id": "dec-old", "key": pk_old, "ts": 100, "last_ts": 100, "asked": 1, "status": "open", "text": "old drift"}
    (gl_home / "decisions.jsonl").write_text(json.dumps(old_rec) + "\n")
    greenlight.pinged({pk_old: 100})
    ws_state.resolve_steward_pings("confirm", "repo", card, None, started=1_700_000_000)
    assert pk_old not in greenlight.pinged()
    assert not any(decisions.is_open(r) and r.get("key") == pk_old for r in decisions.load())

    # 2. Concurrent replacement re-asking pk_race between discovery and real greenlight.resolve(only=rec) stays open under ping.lock
    pk_race = "@drift:repo:race1"
    initial = {"id": "dec-1", "key": pk_race, "ts": 100, "last_ts": 100, "asked": 1, "status": "open", "text": "drift 1"}
    reopened = {"id": "dec-1", "key": pk_race, "ts": 100, "last_ts": 1_700_000_001, "asked": 2, "status": "open", "text": "drift 2"}
    (gl_home / "decisions.jsonl").write_text(json.dumps(initial) + "\n")
    greenlight.pinged({pk_race: 100})
    real_resolve = greenlight.resolve

    def racing_resolve(k, why, only=None, **kw):
        # Simulate concurrent _act_drift re-asking the same key before ping.lock is acquired
        (gl_home / "decisions.jsonl").write_text(json.dumps(reopened) + "\n")
        return real_resolve(k, why, only=only, **kw)

    monkeypatch.setattr(greenlight, "resolve", racing_resolve)
    ws_state.resolve_steward_pings("confirm", "repo", card, None, started=1_700_000_000)
    assert pk_race in greenlight.pinged()
    assert any(decisions.is_open(r) and r.get("key") == pk_race and r.get("asked") == 2 for r in decisions.load())

    # 3. Concurrent open decision created between orphan discovery and real release_closed_key stays open under ping.lock
    pk_orphan = "@drift:repo:orph1"
    (gl_home / "decisions.jsonl").write_text("")
    greenlight.pinged({pk_orphan: 100})
    real_release = greenlight.release_closed_key

    def racing_release(k):
        new_rec = {"id": "dec-new", "key": pk_orphan, "ts": 1_700_000_002, "last_ts": 1_700_000_002, "asked": 1, "status": "open", "text": "new"}
        (gl_home / "decisions.jsonl").write_text(json.dumps(new_rec) + "\n")
        return real_release(k)

    monkeypatch.setattr(greenlight, "release_closed_key", racing_release)
    ws_state.resolve_steward_pings("confirm", "repo", card, None, started=1_700_000_000)
    assert pk_orphan in greenlight.pinged()


def test_resolve_card_key_by_ws_path_disambiguates_duplicate_names(gl_home, tmp_path):
    p_a = tmp_path / "repoA" / "fix-ci"
    p_b = tmp_path / "repoB" / "fix-ci"
    p_a.mkdir(parents=True)
    p_b.mkdir(parents=True)
    rows = [
        {"id": "wt-a", "name": "fix-ci", "card": "repoA:fix-ci", "path": str(p_a), "forge": "github", "project": "acme/repoA", "mr": {"iid": 11}},
        {"id": "wt-b", "name": "fix-ci", "card": "repoB:fix-ci", "path": str(p_b), "forge": "github", "project": "acme/repoB", "mr": {"iid": 22}},
    ]
    with pytest.raises(ValueError, match="ambiguous workspace"):
        ws_state.resolve_card_key("fix-ci", rows=rows)
    key, row = ws_state.resolve_card_key("fix-ci", rows=rows, ws_path=str(p_b))
    assert key == "repoB:fix-ci"
    assert row is not None and row["id"] == "wt-b"
    # Card key, MR ref, and path arg match the row at ws_path
    assert ws_state.resolve_card_key("repoB:fix-ci", rows=rows, ws_path=str(p_b))[0] == "repoB:fix-ci"
    assert ws_state.resolve_card_key("#22", rows=rows, ws_path=str(p_b))[0] == "repoB:fix-ci"
    assert ws_state.resolve_card_key(str(p_b), rows=rows, ws_path=str(p_b))[0] == "repoB:fix-ci"
    # Stale or mismatched arg at a reused path must fail closed rather than mutating the replacement
    with pytest.raises(LookupError, match="not found at"):
        ws_state.resolve_card_key("other-ws", rows=rows, ws_path=str(p_b))
    with pytest.raises(LookupError, match="not found at"):
        ws_state.resolve_card_key("repoA:fix-ci", rows=rows, ws_path=str(p_b))
    with pytest.raises(LookupError, match="not found at"):
        ws_state.resolve_card_key("#11", rows=rows, ws_path=str(p_b))



@pytest.mark.parametrize("field,value", [
    ("branch", "other"), ("target_branch", "other"), ("touched_files", ["new"]),
    ("touched_dirty", ["dirty"]), ("touched_committed", ["committed"]), ("noted_risks", ["risk"]),
])
def test_prefetch_compares_original_card_under_lock(gl_home, field, value):
    row = {"id": "w", "name": "pr", "branch": "feat", "next": {"step": "verified", "owner": "agent"}}
    with mock.patch.object(ws_state, "touched", return_value=None):
        card, _ = ws_state.observe(row, recs=[])
    with mock.patch.object(ws_state, "touched", return_value=(["computed"], [], [])) as touched:
        result = ws_state._prefetch_touch(row)
        card[field] = value
        ws_state.save(card)
        updated, _ = ws_state.observe(row, recs=[], _precomputed_touch=result)
        touched.assert_called_once()
    if field == "noted_risks":
        assert updated[field] == value and updated["touched_files"] == ["computed"]
    else:
        for key in ("touched_files", "touched_dirty", "touched_committed"):
            assert updated[key] == card[key]


def test_prefetch_retry_policy_and_order(gl_home):
    rows = [{"name": name, "id": name} for name in ("bad", "ok", "detached")]
    rows[-1]["rebase"] = True

    def compute(row, *args, **kwargs):
        if row["name"] == "bad":
            raise OSError("failed")
        assert row["name"] == "ok"

    with mock.patch.object(ws_state, "touched", side_effect=compute) as touched:
        assert ws_state.prefetch_touches(rows[:1]) == [ws_state._UNSET]
        touched.assert_not_called()
        with pytest.raises(OSError):
            ws_state.prefetch_touches(rows)
        bad, ok, detached = ws_state.prefetch_touches(rows, best_effort=True)
        assert bad is detached is ws_state._UNSET
        touched.reset_mock()
        ws_state.observe(rows[1], recs=[], _precomputed_touch=ok)
        ws_state.observe(rows[2], recs=[], _precomputed_touch=detached)
        touched.assert_not_called()
        with pytest.raises(OSError):
            ws_state.observe(rows[0], recs=[], _precomputed_touch=bad)
        touched.assert_called_once()


def test_prefetch_keeps_interleaved_assignment_during_goal_backfill(gl_home):
    row = {"id": "w", "name": "pr", "branch": "feat", "goal": "generated", "_goal_backfill": True}
    with mock.patch.object(ws_state, "touched", return_value=(["computed"], [], [])):
        ws_state.observe(row | {"goal": "", "_goal_backfill": False}, recs=[])
        result = ws_state._prefetch_touch(row)
        ws_state.observe(row | {"goal": "original", "_goal_backfill": False}, recs=[])
        card, _ = ws_state.observe(row, recs=[], _precomputed_touch=result)
    assert card["assignment_goal_source"] == "original" and card["touched_files"] == ["computed"]
