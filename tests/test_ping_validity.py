"""Tests for self-clearing notification predicates, leak fixes, fast invalidation, reopen, and LLM re-verification."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import decisions  # noqa: E402
import greenlight  # noqa: E402
import microtick  # noqa: E402
import orchestrate  # noqa: E402
import ping_reverify  # noqa: E402
import ping_validity  # noqa: E402
import trust  # noqa: E402


@pytest.fixture()
def isolated_home(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(greenlight, "_OUTBOX_CACHE", None, raising=False)
    decisions.clear_cache()
    return gl_home


@pytest.fixture()
def make_home(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Return a factory creating fresh isolated GREENLIGHT_HOME directories within one test."""
    counter = {"n": 0}

    def _new() -> Path:
        counter["n"] += 1
        d = tmp_path / f"sub-home-{counter['n']}"
        d.mkdir()
        monkeypatch.setenv("GREENLIGHT_HOME", str(d))
        monkeypatch.setattr(greenlight, "STATE", d)
        monkeypatch.setattr(greenlight, "_OUTBOX_CACHE", None, raising=False)
        decisions.clear_cache()
        return d

    return _new


def _diag_events(d: Path) -> list[dict]:
    p = d / "diag" / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
    return ping_validity.local_head_sha(str(repo))


def test_build_and_evaluate_row_predicates(isolated_home: Path) -> None:
    d = isolated_home
    ws_dir = d / "ws-a"
    ws_dir.mkdir()
    row = {
        "id": f"repo::{ws_dir}",
        "name": "ws-a",
        "path": str(ws_dir),
        "next": {"owner": "me", "step": "threads", "action": "reply to threads"},
        "mr": {
            "iid": 42,
            "state": "opened",
            "sha": "aaaa111122223333",
            "threads": 2,
            "threads_fingerprint": "fp-old",
            "todo_threads": ["t1"],
        },
        "agent": {"asking": {"kind": "trust"}},
    }
    # Kind scoping: threads kind gets threads_fingerprint (not asking_kind); trust-prompt gets asking_kind; merge-held gets neither
    pred_threads = ping_validity.build_for_row(row, kind="threads")
    assert pred_threads["ws_id"] == row["id"]
    assert pred_threads["head_sha"] == "aaaa111122223333"
    assert pred_threads["threads_fingerprint"] == "fp-old"
    assert "asking_kind" not in pred_threads

    pred_ask = ping_validity.build_for_row(row, kind="trust-prompt")
    assert pred_ask["asking_kind"] == "trust"
    assert "threads_fingerprint" not in pred_ask

    pred_merge = ping_validity.build_for_row(row, kind="merge-held")
    assert "threads_fingerprint" not in pred_merge
    assert "asking_kind" not in pred_merge

    rec = {"ts": 1000}
    # Fail open when scan_started <= ping ts (or last_ts after reopen)
    assert ping_validity.evaluate(pred_threads, rec, by_key={row["id"]: row}, scan_started=999) == ("", "")
    merged_row = dict(row, mr={**row["mr"], "state": "merged"})
    assert ping_validity.evaluate(pred_threads, {"ts": 900, "last_ts": 1050}, by_key={row["id"]: merged_row}, scan_started=1020) == ("", "")

    # Fail open when user explicitly reopened
    assert ping_validity.evaluate(pred_threads, {"ts": 900, "user_reopened": True}, by_key={row["id"]: merged_row}, scan_started=1020) == ("", "")

    # Fail open on partial scan when workspace not in scanned_ids
    assert ping_validity.evaluate(pred_threads, rec, by_key={row["id"]: merged_row}, scan_started=1001, scanned_ids={"repo::/other"}) == ("", "")
    assert ping_validity.evaluate(pred_threads, rec, by_key={row["id"]: merged_row}, scan_started=1001, scanned_ids={row["id"]}) == ("MR/PR merged", "merged")

    # Fail open on _stale_forge
    stale_row = dict(row, _stale_forge=True, mr={**row["mr"], "state": "merged"})
    assert ping_validity.evaluate(pred_threads, rec, by_key={row["id"]: stale_row}, scan_started=1001) == ("", "")

    # Clears on head moved
    moved_row = dict(row, mr={**row["mr"], "sha": "bbbb444455556666"})
    why, token = ping_validity.evaluate(pred_threads, rec, by_key={row["id"]: moved_row}, scan_started=1001)
    assert "head moved" in why and token == "head_moved"

    # Clears on threads resolved (only for thread-scoped pred, NOT for merge-held pred)
    resolved_row = dict(row, mr={**row["mr"], "threads": 0, "threads_fingerprint": "fp-new", "todo_threads": []})
    assert ping_validity.evaluate(pred_threads, rec, by_key={row["id"]: resolved_row}, scan_started=1001) == ("review threads resolved", "threads_resolved")
    assert ping_validity.evaluate(pred_merge, rec, by_key={row["id"]: resolved_row}, scan_started=1001) == ("", "")

    # Clears when asking_kind disappears (only for asking-scoped pred, NOT merge-held)
    no_ask_row = dict(row, agent={"asking": {}})
    assert ping_validity.evaluate(pred_ask, rec, by_key={row["id"]: no_ask_row}, scan_started=1001) == ("trust prompt cleared", "trust_gone")
    assert ping_validity.evaluate(pred_merge, rec, by_key={row["id"]: no_ask_row}, scan_started=1001) == ("", "")

    # Clears when workspace finishes (owner == "done")
    done_row = dict(row, next={"owner": "done", "step": "done", "action": "done"})
    assert ping_validity.evaluate(pred_merge, rec, by_key={row["id"]: done_row}, scan_started=1001) == ("workspace finished", "done")

    # Clears when local workspace directory is removed (and does not fall back to another workspace by name when ws_id is set)
    ws_dir.rmdir()
    other_same_name = {"id": "other-repo::/elsewhere", "name": "ws-a", "next": {"owner": "me"}, "mr": {"state": "opened", "sha": "aaaa111122223333"}}
    assert ping_validity.evaluate(pred_merge, rec, by_key={"ws-a": other_same_name}, scan_started=1001) == ("workspace removed", "done")

    # Empty/invalid predicate fails open
    assert ping_validity.evaluate({}, rec, by_key={}) == ("", "")
    assert ping_validity.build_for_row(None) == {}


def test_evaluate_prefix_row_and_playbook_and_partial_scan(isolated_home: Path) -> None:
    d = isolated_home
    repo = d / "pb-repo"
    repo.mkdir()
    (repo / ".greenlight.json").write_text(json.dumps({"setup": "echo 1"}), encoding="utf-8")
    snap1 = trust.snapshot(str(repo))
    assert ping_validity.evaluate({"playbook_repo": snap1["repo"], "playbook_sha": snap1["sha"]}, {"ts": 100}, by_key={}) == ("", "")
    (repo / ".greenlight.json").write_text(json.dumps({"setup": "echo 2"}), encoding="utf-8")
    assert ping_validity.evaluate({"playbook_repo": snap1["repo"], "playbook_sha": snap1["sha"]}, {"ts": 100}, by_key={}) == ("playbook changed", "trust_gone")
    snap2 = trust.snapshot(str(repo))
    trust.allow(str(repo))
    assert ping_validity.evaluate({"playbook_repo": snap2["repo"], "playbook_sha": snap2["sha"]}, {"ts": 100}, by_key={}) == ("playbook approved", "trust_gone")

    # evaluate_prefix_row respects scan_started, scanned_ids, user_reopened, and uncertain rows
    row_done = {"id": "r::1", "name": "w1", "next": {"owner": "done"}, "mr": {"state": "opened", "sha": "bbb"}}
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {"ts": 500}, row_done, scan_started=400) == ("", "")
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {"ts": 500}, row_done, scan_started=600, scanned_ids={"r::2"}) == ("", "")
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {"ts": 500, "user_reopened": True}, row_done, scan_started=600) == ("", "")
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {"ts": 500}, row_done, scan_started=600, scanned_ids={"r::1"}) == ("workspace finished", "done")
    row_moved = {"id": "r::1", "name": "w1", "next": {"owner": "me"}, "mr": {"state": "opened", "sha": "bbbb22223333"}}
    why, token = ping_validity.evaluate_prefix_row("@rereview:r::1", {"ts": 500, "sha": "aaaa11112222"}, row_moved, scan_started=600)
    assert "head moved" in why and token == "head_moved"
    assert ping_validity.evaluate_prefix_row("@drift:r::1", {}, dict(row_done, _stale_forge=True)) == ("", "")


def test_automation_skipped_vs_ok_and_corrupt_jsonl_and_trust_allow(isolated_home: Path) -> None:
    d = isolated_home
    auto_dir = d / "auto"
    auto_dir.mkdir()
    # Corrupt JSON, non-dict JSON, and skipped precheck runs do NOT clear or crash
    (auto_dir / "runs.jsonl").write_text(
        json.dumps({"name": "nightly", "ts": 1000, "status": "failed"}) + "\n"
        + "not-json\n"
        + "null\n"
        + "[]\n"
        + json.dumps({"name": "nightly", "ts": 1050, "status": "skipped"}) + "\n",
        encoding="utf-8",
    )
    assert ping_validity.evaluate({"automation": "nightly", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200) == ("", "")

    # Subsequent ok run clears, even if followed by another skipped run
    with open(auto_dir / "runs.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"name": "nightly", "ts": 1100, "status": "ok"}) + "\n")
        fh.write(json.dumps({"name": "nightly", "ts": 1150, "status": "skipped"}) + "\n")
    why, token = ping_validity.evaluate({"automation": "nightly", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200)
    assert "succeeded" in why and token == "auto_ok"

    # Trust allow resolves open @untrusted-playbook ping
    repo = d / "demo-repo"
    repo.mkdir(parents=True)
    (repo / ".greenlight.json").write_text(json.dumps({"setup": "echo hi"}), encoding="utf-8")
    snap = trust.snapshot(str(repo))
    key = f"@untrusted-playbook:{trust.diag.h(snap['repo'])}:{snap['sha'][:12]}"
    greenlight.pinged({key: 1000})
    decisions.asked("approve playbook", "ping", key, [], "trust")
    trust.allow(str(repo))
    assert key not in greenlight.pinged()
    ev = [json.loads(line) for line in (d / "outbox.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("resolve") == key for e in ev)


def test_close_stale_clears_drift_rereview_keyless_and_respects_scanned_ids_and_privacy(isolated_home: Path) -> None:
    d = isolated_home
    ws1, ws2 = d / "ws-drift", d / "ws-other"
    ws1.mkdir()
    ws2.mkdir()
    wid1, wid2 = f"repo::{ws1}", f"repo::{ws2}"
    row1_merged = {"id": wid1, "name": "ws-drift", "path": str(ws1), "next": {"owner": "me", "step": "review"}, "mr": {"iid": 7, "state": "merged", "sha": "cccc1111"}}
    row2_stale = {"id": wid2, "name": "ws-other", "path": str(ws2), "next": {"owner": "me", "step": "review"}, "mr": {"iid": 8, "state": "merged", "sha": "dddd2222"}}

    drift_key = f"@drift:{wid1}"
    other_key = f"@drift:{wid2}"
    greenlight.pinged({drift_key: 1000, other_key: 1000})
    # Custom private step name must be clamped to "custom" in diag events
    decisions.asked("drift detected", "ping", drift_key, [wid1], "deploy-secret-corp", extra={"worktree_id": wid1})
    decisions.asked("other drift", "ping", other_key, [wid2], "drift", extra={"worktree_id": wid2})
    keyless_id = decisions.asked(
        "keyless question", "ping", None, [], "deploy-secret-corp",
        extra={"valid_while": {"ws_id": wid1, "mr_state": "opened", "head_sha": "aaaa0000"}},
    )
    # Open chat question with valid_while must NEVER be touched by reconcile_keyless
    chat_id = decisions.asked(
        "chat question", "chat", None, [], "other",
        extra={"valid_while": {"ws_id": wid1, "mr_state": "opened", "head_sha": "aaaa0000"}},
    )

    # Partial scan covering only wid1 clears wid1 (keyed + keyless) but leaves wid2 and chat question open
    greenlight.close_stale([row1_merged, row2_stale], scan_started=time.time() + 10, scanned_ids={wid1})
    assert drift_key not in greenlight.pinged()
    assert other_key in greenlight.pinged()
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[keyless_id]["closed"] and recs[keyless_id]["closed"].startswith("resolved:")
    assert decisions.is_open(recs[chat_id])

    # Privacy check: custom kind clamped to "custom" in diag events
    clear_evs = [e for e in _diag_events(d) if e.get("kind") == "ping_clear"]
    assert len(clear_evs) >= 2
    assert all(e.get("ping_kind") == "custom" for e in clear_evs)
    assert all("secret" not in json.dumps(e) for e in clear_evs)


def test_decisions_reopen_record_and_answer_flow(isolated_home: Path) -> None:
    d = isolated_home
    ws_dir = d / "ws-reopen"
    ws_dir.mkdir()
    wid = f"repo::{ws_dir}"
    # Plain workspace-keyed ping cleared by close_stale when owner moves off "me"
    greenlight.pinged({wid: 1000})
    rid = decisions.asked(
        "Ship it now?\nOptions: Ship | Wait", "ping", wid, [wid], "goal",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "mr_state": "opened"}},
    )
    done_row = {"id": wid, "name": "ws-reopen", "path": str(ws_dir), "next": {"owner": "done", "step": "done", "action": "merged"}, "mr": {"state": "merged", "sha": "abc"}}
    greenlight.close_stale([done_row], scan_started=time.time() + 10)
    assert wid not in greenlight.pinged()

    # Answering while resolved fails as stale
    reply = '(Replying to your question: "Ship it now?")\nShip'
    assert decisions.deliver(reply)["did"] == "stale"

    # Reopen restores record, clears valid_while, sets user_reopened, restores pinged
    res = decisions.reopen_record(rid)
    assert res["ok"] is True and res["id"] == rid and res["key"] == wid
    assert wid in greenlight.pinged()
    rec = next(r for r in decisions.load() if r["id"] == rid)
    assert decisions.is_open(rec) and "valid_while" not in rec and rec.get("user_reopened") is True

    # Subsequent scans (owner != "me" OR workspace removed) must NOT immediately re-clear user-reopened ping
    greenlight.close_stale([done_row], scan_started=time.time() + 20)
    assert wid in greenlight.pinged()
    greenlight.close_stale([], scan_started=time.time() + 30)
    assert wid in greenlight.pinged()

    # Idempotent reopen when already open
    assert decisions.reopen_record(rid).get("already_open") is True

    # Answering now succeeds (no longer stale)
    out = decisions.deliver(reply)
    assert out["did"] in ("chief", "tick") and out["did"] != "stale"
    # Already-answered record cannot be reopened
    assert decisions.reopen_record(rid)["ok"] is False


def test_greenlight_ping_valid_while_and_match_ping_reopen_no_flap(isolated_home: Path) -> None:
    d = isolated_home
    repo = d / "ws-flap"
    local_sha = _init_git_repo(repo)
    wid = f"repo::{repo}"
    row_v1 = {
        "id": wid, "name": "ws-flap", "path": str(repo),
        "next": {"owner": "me", "step": "merge", "action": "merge"},
        "mr": {"iid": 9, "state": "opened", "sha": "remote_sha_1", "threads": 1, "threads_fingerprint": "fp1"},
        "agent": {"asking": {"kind": "trust"}},
    }
    (d / "last.json").write_text(json.dumps({"rows": [row_v1]}), encoding="utf-8")

    # Initial ping auto-attaches kind-scoped valid_while with both head_sha and local_head_sha
    res1 = greenlight.ping("Merge PR #9?\nOptions: Merge | Hold", key=wid, ws=[wid], kind="merge-held")
    assert res1 and res1.get("asked")
    rec = next(r for r in decisions.load() if r["id"] == res1["asked"])
    pred = rec.get("valid_while") or {}
    assert pred.get("head_sha") == "remote_sha_1"
    assert pred.get("local_head_sha") == local_sha
    assert "threads_fingerprint" not in pred and "asking_kind" not in pred

    # Remote head moves -> scan resolves it
    row_v2 = dict(row_v1, mr={**row_v1["mr"], "sha": "remote_sha_2"})
    (d / "last.json").write_text(json.dumps({"rows": [row_v2]}), encoding="utf-8")
    greenlight.close_stale([row_v2], scan_started=time.time() + 10)
    assert wid not in greenlight.pinged()

    # Same situation recurs at remote_sha_2 -> dedupe reopens AND refreshes valid_while["head_sha"] to remote_sha_2
    res2 = greenlight.ping("Merge PR #9?\nOptions: Merge | Hold", key=wid, ws=[wid], kind="merge-held")
    assert res2 and res2.get("deduped") == res1["asked"]
    rec2 = next(r for r in decisions.load() if r["id"] == res1["asked"])
    assert decisions.is_open(rec2)
    assert rec2["valid_while"]["head_sha"] == "remote_sha_2"

    # Next scan at remote_sha_2 must NOT flap/re-clear the reopened ping!
    greenlight.close_stale([row_v2], scan_started=time.time() + 20)
    assert wid in greenlight.pinged()


def test_reconcile_workspace_fast_safety_and_microtick_integration(isolated_home: Path) -> None:
    d = isolated_home
    repo = d / "ws-fast"
    old_local = _init_git_repo(repo)
    wid = f"repo::{repo}"
    # 1. Remote mr.sha != local HEAD does NOT false-clear pings without local_head_sha
    # 2. :publish@ and @stuck: and via=="chat" are NOT cleared by fast local head or working
    # 3. @watchdog: clears on working=True; normal ping with local_head_sha clears when local HEAD actually moves
    pub_key = f"@stuck:{wid}:publish@abc"
    stuck_key = f"@stuck:{wid}"
    wd_key = f"@watchdog:{wid}"
    norm_key = wid
    greenlight.pinged({pub_key: 1000, stuck_key: 1000, wd_key: 1000, norm_key: 1000})
    decisions.asked("publish?", "ping", pub_key, [wid], "agent-stuck", extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": "remote_other", "local_head_sha": old_local}})
    decisions.asked("stuck?", "ping", stuck_key, [wid], "agent-stuck", extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": "remote_other"}})
    decisions.asked("stalled?", "ping", wd_key, [wid], "agent-stalled", extra={"worktree_id": wid})
    decisions.asked("review?", "ping", norm_key, [wid], "review", extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": "remote_other", "local_head_sha": old_local}})
    chat_id = decisions.asked("chat q?", "chat", None, [wid], "other", extra={"worktree_id": wid})
    keyless_id = decisions.asked("keyless local?", "ping", None, [wid], "deploy-custom-step", extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "local_head_sha": old_local}})

    # Unpushed local HEAD != remote_other, not working -> NOTHING clears!
    assert ping_validity.reconcile_workspace_fast(str(repo), working=False) == 0
    assert norm_key in greenlight.pinged() and pub_key in greenlight.pinged() and stuck_key in greenlight.pinged()

    # microtick._reconcile_active_pings: already-busy workspace does NOT pass working=True
    rows_map = {str(repo): {"id": wid, "path": str(repo), "next": {"owner": "me"}}}
    microtick._reconcile_active_pings(rows_map, busy=[str(repo)], prev_busy=[str(repo)])
    assert wd_key in greenlight.pinged()

    # Idle -> busy transition clears ONLY @watchdog: (not @stuck:, not plain key, not chat)
    microtick._reconcile_active_pings(rows_map, busy=[str(repo)], prev_busy=[])
    assert wd_key not in greenlight.pinged()
    assert stuck_key in greenlight.pinged() and norm_key in greenlight.pinged() and pub_key in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == chat_id))

    # New local commit clears norm_key and keyless_id (which tracked local_head_sha), leaves pub_key & stuck_key & chat_id intact
    (repo / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "c2"], check=True)
    cleared = ping_validity.reconcile_workspace_fast(str(repo), working=False)
    assert cleared == 2
    assert norm_key not in greenlight.pinged()
    assert pub_key in greenlight.pinged() and stuck_key in greenlight.pinged()
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[keyless_id]["closed"] and recs[keyless_id]["closed"].startswith("resolved:")
    assert decisions.is_open(recs[chat_id])
    # Keyless fast clear logs via="fast" and privacy-clamped ping_kind="custom"
    fast_evs = [e for e in _diag_events(d) if e.get("kind") == "ping_clear" and e.get("via") == "fast"]
    assert any(e.get("ping_kind") == "custom" and e.get("reason") == "head_moved" for e in fast_evs)

    # Duplicate open records sharing the same key are resolved at most once without mutating caller's open_pings
    dup_key = f"@watchdog:{wid}"
    greenlight.pinged({dup_key: 1000})
    open_pings = greenlight.pinged()
    dup_recs = [
        {"id": "dup1", "via": "ping", "key": dup_key, "kind": "agent-stalled", "worktree_id": wid, "answer": None, "closed": None},
        {"id": "dup2", "via": "ping", "key": dup_key, "kind": "agent-stalled", "worktree_id": wid, "answer": None, "closed": None},
    ]
    with decisions.book() as book_recs:
        book_recs.extend(dup_recs)
    dup_recs = [r for r in decisions.load() if r["id"] in ("dup1", "dup2")]
    assert ping_validity.reconcile_workspace_fast(str(repo), working=True, open_recs=dup_recs, open_pings=open_pings) == 1
    assert dup_key in open_pings

    # Stale open_recs snapshot in reconcile_workspace_fast must NOT close a replacement record on the same key
    greenlight.pinged({dup_key: 1001})
    new_wd_id = decisions.asked("new question?", "ping", dup_key, [wid], "merge-held", extra={"worktree_id": wid})
    assert ping_validity.reconcile_workspace_fast(str(repo), working=True, open_recs=dup_recs, open_pings={dup_key: 1001}) == 0
    assert dup_key in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == new_wd_id))

    # Closing one of two open records sharing a key via only= preserves the shared key in pinged() for the remaining open record
    shared_key = f"shared::{wid}"
    greenlight.pinged({shared_key: 1002})
    rid_s1 = decisions.asked("q1?", "ping", shared_key, [wid], "agent-waiting", extra={"worktree_id": wid})
    rid_s2 = decisions.asked("q2?", "ping", shared_key, [wid], "merge-held", extra={"worktree_id": wid})
    rec_s1 = next(r for r in decisions.load() if r["id"] == rid_s1)
    assert greenlight.resolve(shared_key, "q1 stale", only=rec_s1) is False
    assert shared_key in greenlight.pinged()
    recs_after = {r["id"]: r for r in decisions.load()}
    assert not decisions.is_open(recs_after[rid_s1]) and decisions.is_open(recs_after[rid_s2])
    greenlight.resolve(shared_key, "cleanup")

    # OSError during Path.resolve() skips the record rather than falling through to clear an unrelated workspace
    other_ws = d / "ws-unrelated"
    other_ws.mkdir()
    other_wid = f"repo::{other_ws}"
    other_key = f"@watchdog:{other_wid}"
    greenlight.pinged({other_key: 1000})
    decisions.asked("other stalled", "ping", other_key, [other_wid], "agent-stalled", extra={"worktree_id": other_wid})
    orig_resolve = Path.resolve
    def flaky_resolve(self: Path, strict: bool = False) -> Path:
        if "ws-unrelated" in str(self):
            raise OSError("stale mount")
        return orig_resolve(self, strict=strict)
    with mock.patch.object(Path, "resolve", flaky_resolve):
        assert ping_validity.reconcile_workspace_fast(str(repo), working=True) == 0
    assert other_key in greenlight.pinged()
    assert ping_validity.local_head_sha(str(d / "does-not-exist")) == ""


def test_ping_reverify_post_ping_evidence_boundaries_and_orchestrate(isolated_home: Path, make_home) -> None:
    d = isolated_home
    key = "@bughunt"
    undo_key = "@undo:a1"
    greenlight.pinged({key: 1000, undo_key: 1000})
    decisions.asked("Check ws-alpha draft PR", "ping", key, [], "bughunt-summary")
    # Structured @undo:, chat question, and substring-only workspace name must NOT trigger reverify
    decisions.asked("Undo something", "ping", undo_key, [], "other")
    chat_id = decisions.asked("Check ws-alpha in chat", "chat", None, [], "other")
    sub_id = decisions.asked("Running testing suite soon", "ping", None, [], "other")
    keyless_id = decisions.asked("Check ws-alpha follow up", "ping", None, [], "deploy-private-step")

    rows_v1 = [
        {"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "next": {"owner": "done", "step": "done", "action": "merged"}, "mr": {"state": "merged", "sha": "1234abcd"}, "changed": ["merged"]},
        {"id": "repo::/tmp/test", "name": "test", "next": {"owner": "done", "step": "done", "action": "merged"}, "mr": {"state": "merged", "sha": "9999"}, "changed": ["merged"]},
        {"id": "repo::/tmp/stale", "name": "ws-alpha", "_stale_forge": True, "next": {"owner": "done"}, "mr": {"state": "merged"}, "changed": ["merged"]},
    ]
    calls: list[dict] = []
    def judge_ok(state, question):
        calls.append(state)
        return {"value": True, "prob": 0.95, "provider": "claude"}

    # Tick 1: scan_started <= ping ts means row["changed"] is pre-ping -> baselines without calling judge;
    # "test" does not substring-match "testing"; chat & @undo: skipped
    assert ping_reverify.reverify_open(rows_v1, judge_fn=judge_ok, now=2000, scan_started=1000) == 0
    assert calls == []
    assert key in greenlight.pinged() and undo_key in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == sub_id))
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == chat_id))

    # Hyphenated workspace boundary does not false-match sibling prefixes/suffixes
    ev_hyphen, _ = ping_reverify._gather_evidence(
        {"id": "r-h", "ts": 1000, "question": "Check ws-a-2 and fix-ws-a status"},
        [{"name": "ws-a", "changed": True, "next": {"owner": "done"}, "mr": {}}],
        [],
    )
    assert ev_hyphen == {}

    # Dropping ephemeral row["changed"] on a later tick with identical state does NOT alter digest or call judge
    rows_v1_quiet = [dict(r, changed=None) for r in rows_v1]
    assert ping_reverify.reverify_open(rows_v1_quiet, judge_fn=judge_ok, now=3500, scan_started=3400) == 0
    assert calls == []

    # Tick 2: workspace actually changes -> transient error or "local" fallback does NOT poison cache
    rows_v2 = [{"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "next": {"owner": "done", "step": "done", "action": "cleaned"}, "mr": {"state": "merged", "sha": "5678efgh"}}]
    assert ping_reverify.reverify_open(rows_v2, judge_fn=lambda s, q: {"value": False, "prob": 0.5, "provider": "local"}, now=2100) == 0

    # Immediate retry with low confidence succeeds as evaluated (caches digest & enforces cooldown)
    low_calls: list[dict] = []
    def low_conf(state, question):
        low_calls.append(state)
        return {"value": True, "prob": 0.65, "provider": "claude"}
    assert ping_reverify.reverify_open(rows_v2, judge_fn=low_conf, now=2105) == 0
    assert len(low_calls) == 2  # @bughunt + keyless_id
    assert ping_reverify.reverify_open(rows_v2, judge_fn=low_conf, now=2200) == 0
    assert len(low_calls) == 2  # cooldown holds

    # After cooldown + newer evidence + high confidence -> clears both @bughunt and keyless_id, logs via="llm" & clamped kind, prunes cache
    rows_v3 = [{"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "next": {"owner": "done", "step": "done", "action": "deleted"}, "mr": {"state": "merged", "sha": "9999ffff"}}]
    assert ping_reverify.reverify_open(rows_v3, judge_fn=judge_ok, now=3500) == 2
    assert key not in greenlight.pinged()
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[keyless_id]["closed"] and recs[keyless_id]["closed"].startswith("resolved:")
    assert decisions.is_open(recs[chat_id])
    llm_evs = [e for e in _diag_events(d) if e.get("kind") == "ping_clear" and e.get("via") == "llm"]
    assert len(llm_evs) == 2
    assert any(e.get("ping_kind") == "custom" for e in llm_evs)
    cache_after = json.loads((d / "ping_reverify.json").read_text(encoding="utf-8"))
    assert keyless_id not in cache_after

    # orchestrate.phase_tasks invokes ping_reverify.reverify_open on full ticks (forwarding scan_started), skips on micro-ticks
    seen_reverify: list[tuple[list, float | None]] = []
    with (
        mock.patch.object(ping_reverify, "reverify_open", side_effect=lambda rs, **kw: seen_reverify.append((rs, kw.get("scan_started"))) or 0),
        mock.patch("tasks.check", return_value=[]),
    ):
        assert orchestrate.phase_tasks([], rows_v3, workspace=None, scan_started=4000)["ok"] is True
        assert len(seen_reverify) == 1 and seen_reverify[0][1] == 4000
        assert orchestrate.phase_tasks([], rows_v3, workspace="ws-alpha", scan_started=4001)["ok"] is True
        assert len(seen_reverify) == 1

    # Positive first-sight branch + same-second fractional guard + cached-prev re-baseline guard
    d2 = make_home()
    old_id = decisions.asked("Check ws-beta status", "ping", None, [], "task-due")
    same_sec_id = decisions.asked("Check ws-gamma status", "ping", None, [], "task-due")
    no_scan_id = decisions.asked("Check ws-delta status", "ping", None, [], "task-due")
    reasked_id = decisions.asked("Check ws-eps status", "ping", None, [], "task-due")
    with decisions.book() as recs_list:
        for r in recs_list:
            if r["id"] in (old_id, same_sec_id, no_scan_id):
                r["ts"] = 1000
                r["last_ts"] = 1000
            elif r["id"] == reasked_id:
                r["ts"] = 1000
                r["last_ts"] = 2005  # updated/re-asked during current tick after scan_started=2000
    # Pre-seed baseline for reasked_id so prev is already a dict
    (d2 / "ping_reverify.json").write_text(json.dumps({reasked_id: {"baseline": "stale0000000", "ts": 0}}), encoding="utf-8")

    # 1. Same-second fractional scan_started (1000.9 -> int 1000 == ping_ts) fails open (baselines without judge)
    row_gamma = [{"id": "repo::/tmp/ws-gamma", "name": "ws-gamma", "next": {"owner": "done"}, "mr": {"state": "merged", "sha": "g1"}, "changed": ["merged"]}]
    seen_calls: list[dict] = []
    assert ping_reverify.reverify_open(row_gamma, judge_fn=lambda s, q: seen_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=1001, scan_started=1000.9) == 0
    assert seen_calls == []

    # 2. scan_started=None with has_changed=True fails open (baselines without judge)
    row_delta = [{"id": "repo::/tmp/ws-delta", "name": "ws-delta", "next": {"owner": "done"}, "mr": {"state": "merged", "sha": "d1"}, "changed": ["merged"]}]
    assert ping_reverify.reverify_open(row_delta, judge_fn=lambda s, q: seen_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=2000, scan_started=None) == 0
    assert seen_calls == []

    # 3. Cached prev with last_ts >= int(scan_started) re-baselines without firing on pre-ask scan row
    row_eps = [{"id": "repo::/tmp/ws-eps", "name": "ws-eps", "next": {"owner": "done"}, "mr": {"state": "merged", "sha": "e1"}, "changed": ["merged"]}]
    assert ping_reverify.reverify_open(row_eps, judge_fn=lambda s, q: seen_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=2010, scan_started=2000) == 0
    assert seen_calls == []

    # 4. First-sight has_changed=True with scan_started > ping_ts triggers judge immediately and clears
    row_beta = [{"id": "repo::/tmp/ws-beta", "name": "ws-beta", "next": {"owner": "done"}, "mr": {"state": "merged", "sha": "b1"}, "changed": ["merged"]}]
    assert ping_reverify.reverify_open(row_beta, judge_fn=lambda s, q: seen_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=2010, scan_started=2000) == 1
    assert len(seen_calls) == 1
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == old_id))

    # 5. Re-asked ping during active cooldown (prev["ts"] > 0) still re-baselines so post-cooldown unchanged state skips judge
    d3 = make_home()
    cool_id = decisions.asked("Check ws-cool status", "ping", None, [], "task-due")
    with decisions.book() as recs_list:
        for r in recs_list:
            if r["id"] == cool_id:
                r["ts"] = 1000
                r["last_ts"] = 1505  # re-asked mid-tick (scan_started=1500) while previous eval at t=1000 is in cooldown
    (d3 / "ping_reverify.json").write_text(
        json.dumps({cool_id: {"ts": 1000, "digest": "olddigest123", "baseline": "base00000000"}}),
        encoding="utf-8",
    )
    row_cool = [{"id": "repo::/tmp/ws-cool", "name": "ws-cool", "next": {"owner": "me"}, "mr": {"state": "open", "sha": "c2"}}]
    cool_calls: list[dict] = []
    # Tick during cooldown re-baselines to current digest instead of short-circuiting on old cooldown
    assert ping_reverify.reverify_open(row_cool, judge_fn=lambda s, q: cool_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=1505, scan_started=1500) == 0
    assert cool_calls == []
    # Tick after cooldown expires with unchanged state still skips judge
    assert ping_reverify.reverify_open(row_cool, judge_fn=lambda s, q: cool_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=2600, scan_started=2590) == 0
    assert cool_calls == []

    # 6. Non-reasked record under active cooldown + stale scan (predates_scan=True) preserves cooldown & cache
    d4 = make_home()
    stale_id = decisions.asked("Check ws-stale status", "ping", None, [], "task-due")
    with decisions.book() as recs_list:
        for r in recs_list:
            if r["id"] == stale_id:
                r["ts"] = 1000
                r["last_ts"] = 1000
                r["asked"] = 1
    orig_cache = {stale_id: {"ts": 1100.0, "digest": "d_eval", "baseline": "d_base", "ping_ts": 1000, "asked": 1}}
    (d4 / "ping_reverify.json").write_text(json.dumps(orig_cache), encoding="utf-8")
    row_stale = [{"id": "repo::/tmp/ws-stale", "name": "ws-stale", "next": {"owner": "done"}, "mr": {"state": "merged", "sha": "s1"}}]
    stale_calls: list[dict] = []
    assert ping_reverify.reverify_open(row_stale, judge_fn=lambda s, q: stale_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=1200, scan_started=995) == 0
    assert stale_calls == []
    assert json.loads((d4 / "ping_reverify.json").read_text(encoding="utf-8"))[stale_id] == orig_cache[stale_id]
    # Post-cooldown stale scan also preserves the evaluated cache entry (does not overwrite with ts=0)
    assert ping_reverify.reverify_open(row_stale, judge_fn=lambda s, q: stale_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=2500, scan_started=995) == 0
    assert stale_calls == []
    assert json.loads((d4 / "ping_reverify.json").read_text(encoding="utf-8"))[stale_id] == orig_cache[stale_id]
    # Modern post-ping baseline (ts=0 with ping_ts/asked set) is also preserved on a stale scan
    modern_base = {stale_id: {"ts": 0, "baseline": "d_modern", "ping_ts": 1000, "asked": 1}}
    (d4 / "ping_reverify.json").write_text(json.dumps(modern_base), encoding="utf-8")
    assert ping_reverify.reverify_open(row_stale, judge_fn=lambda s, q: stale_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=2505, scan_started=995) == 0
    assert stale_calls == []
    assert json.loads((d4 / "ping_reverify.json").read_text(encoding="utf-8"))[stale_id] == modern_base[stale_id]

    # 7. Baseline-only entry (ts=0) + re-ask re-baselines without judge; post-reask has_changed=True drops stale baseline
    base_id = decisions.asked("Check ws-reask status", "ping", None, [], "task-due")
    with decisions.book() as recs_list:
        for r in recs_list:
            if r["id"] == base_id:
                r["ts"] = 1000
                r["last_ts"] = 1300
                r["asked"] = 2
    (d4 / "ping_reverify.json").write_text(
        json.dumps({base_id: {"ts": 0, "baseline": "old_base", "ping_ts": 1000, "asked": 1}}),
        encoding="utf-8",
    )
    row_reask_quiet = [{"id": "repo::/tmp/ws-reask", "name": "ws-reask", "next": {"owner": "me"}, "mr": {"state": "open", "sha": "r2"}}]
    reask_calls: list[dict] = []
    # predates_scan=False, has_changed=False -> re-baselines without calling judge
    assert ping_reverify.reverify_open(row_reask_quiet, judge_fn=lambda s, q: reask_calls.append(s) or {"value": True, "prob": 0.95, "provider": "claude"}, now=1320, scan_started=1310) == 0
    assert reask_calls == []
    saved_reask = json.loads((d4 / "ping_reverify.json").read_text(encoding="utf-8"))[base_id]
    assert saved_reask["ping_ts"] == 1300 and saved_reask["asked"] == 2 and saved_reask["ts"] == 0

    # Same-second re-ask (asked incremented while last_ts == int(prev_ts)) + post-reask change runs judge & drops stale baseline
    (d4 / "ping_reverify.json").write_text(
        json.dumps({base_id: {"ts": 1300.4, "digest": "prev_eval", "baseline": "stale_base", "ping_ts": 1300, "asked": 2}}),
        encoding="utf-8",
    )
    with decisions.book() as recs_list:
        for r in recs_list:
            if r["id"] == base_id:
                r["asked"] = 3
    row_reask_changed = [{"id": "repo::/tmp/ws-reask", "name": "ws-reask", "next": {"owner": "me"}, "mr": {"state": "open", "sha": "r3"}, "changed": ["sha"]}]
    assert ping_reverify.reverify_open(
        row_reask_changed,
        judge_fn=lambda s, q: reask_calls.append(s) or {"value": False, "prob": 0.4, "provider": "claude"},
        now=1325,
        scan_started=1315,
    ) == 0
    assert len(reask_calls) == 1
    after_eval = json.loads((d4 / "ping_reverify.json").read_text(encoding="utf-8"))[base_id]
    assert "baseline" not in after_eval and after_eval["asked"] == 3

    # 8. _save_cache cleans up orphaned .tmp file when os.replace fails
    before_tmps = list(d4.glob("ping_reverify.*.tmp"))
    with mock.patch("os.replace", side_effect=OSError("disk full")):
        try:
            ping_reverify._save_cache({"k": {"ts": 1}})
            raise AssertionError("expected OSError")
        except OSError:
            pass
    assert list(d4.glob("ping_reverify.*.tmp")) == before_tmps


def test_reopen_invariants_and_cli(isolated_home: Path, make_home) -> None:
    _ = isolated_home
    key = "repo::/tmp/ws-collide"
    # 1. Reopen rejected when a newer open ping already owns the same key (by id AND by key+text fallback)
    r1 = decisions.asked("First ping?", "ping", key, [], "goal")
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == r1:
                r["closed"] = "resolved: head moved"
                r["closed_ts"] = 1000
    r2 = decisions.asked("Second ping?", "ping", key, [], "goal")
    decisions._restore_pinged_key(key, 1001)
    res_by_id = decisions.reopen_record(r1)
    assert res_by_id["ok"] is False and "already open" in res_by_id["why"]
    # Without record id, key + text of closed r1 must NOT falsely match open r2 as already_open
    res_by_key_text = decisions.reopen_record(None, key=key, text="First ping?")
    assert res_by_key_text["ok"] is False and "already open" in res_by_key_text["why"]
    recs_by_id = {r["id"]: r for r in decisions.load()}
    assert not decisions.is_open(recs_by_id[r1])
    assert decisions.is_open(recs_by_id[r2])

    # Defense-in-depth: _close_stale_with_predicates skips keys with any open user_reopened record
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == r1:
                r["closed"] = None
                r["user_reopened"] = True
            elif r["id"] == r2:
                r["valid_while"] = {"ws_id": key, "head_sha": "oldsha"}
                r["ts"] = 900
                r["last_ts"] = 900
    row_moved = [{"id": key, "name": "ws-collide", "next": {"owner": "me"}, "mr": {"state": "open", "sha": "newsha"}}]
    greenlight._close_stale_with_predicates(row_moved, {key: 1001}, {key: row_moved[0], "ws-collide": row_moved[0]}, scan_started=1050)
    assert key in greenlight.pinged()

    # 2. _restore_pinged_key failure inside reopen_record leaves decisions.jsonl closed (no split-brain) & cleans up .tmp
    d2 = make_home()
    key2 = "repo::/tmp/ws-split"
    rid2 = decisions.asked("Split brain check?", "ping", key2, [], "goal")
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == rid2:
                r["closed"] = "resolved: stale"
                r["closed_ts"] = 1000
    with mock.patch("os.replace", side_effect=OSError("enospc")):
        try:
            decisions.reopen_record(rid2)
            raise AssertionError("expected OSError")
        except OSError:
            pass
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == rid2))
    assert not list(d2.glob("pinged.*.tmp"))

    # Non-FileNotFoundError read OSError propagates instead of wiping other open keys in pinged.json
    (d2 / "pinged.json").write_text(json.dumps({"other::/ws": 999}), encoding="utf-8")
    with mock.patch("pathlib.Path.read_text", side_effect=PermissionError("denied")):
        try:
            decisions._restore_pinged_key(key2, 1002)
            raise AssertionError("expected PermissionError")
        except PermissionError:
            pass
    assert json.loads((d2 / "pinged.json").read_text(encoding="utf-8")) == {"other::/ws": 999}

    # If pinged.json commit succeeds but book() fails committing decisions.jsonl, pinged.json is rolled back
    real_replace = os.replace
    replace_calls = {"n": 0}

    def fail_on_decisions_replace(src, dst):
        replace_calls["n"] += 1
        if str(dst).endswith("decisions.jsonl"):
            raise OSError("enospc on decisions.jsonl")
        return real_replace(src, dst)

    (d2 / "pinged.json").write_text(json.dumps({"other::/ws": 999}), encoding="utf-8")
    with mock.patch("os.replace", side_effect=fail_on_decisions_replace):
        try:
            decisions.reopen_record(rid2)
            raise AssertionError("expected OSError")
        except OSError:
            pass
    assert replace_calls["n"] == 3
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == rid2))
    assert json.loads((d2 / "pinged.json").read_text(encoding="utf-8")) == {"other::/ws": 999}
    # Rollback also restores an existing timestamp if key2 was already present in pinged.json
    (d2 / "pinged.json").write_text(json.dumps({"other::/ws": 999, key2: 777}), encoding="utf-8")
    with mock.patch("os.replace", side_effect=fail_on_decisions_replace):
        try:
            decisions.reopen_record(rid2)
            raise AssertionError("expected OSError")
        except OSError:
            pass
    assert replace_calls["n"] == 6
    assert json.loads((d2 / "pinged.json").read_text(encoding="utf-8")) == {"other::/ws": 999, key2: 777}
    (d2 / "pinged.json").write_text(json.dumps({"other::/ws": 999}), encoding="utf-8")

    # Retry on already-open keyed record repairs missing pinged.json entry
    assert decisions.reopen_record(rid2)["ok"] is True
    (d2 / "pinged.json").write_text(json.dumps({"other::/ws": 999}), encoding="utf-8")
    retry_res = decisions.reopen_record(rid2)
    assert retry_res["ok"] is True and retry_res.get("already_open") is True
    assert key2 in json.loads((d2 / "pinged.json").read_text(encoding="utf-8"))

    # 3. Real CLI entrypoint: `decisions.py reopen` (record, decision_id, key fallback, text fallback, missing id, non-dict, bad JSON)
    d3 = make_home()
    r_rec = decisions.asked("CLI by record?", "ping", "k::rec", [], "goal")
    r_dec = decisions.asked("CLI by decision_id?", "ping", "k::dec", [], "goal")
    r_key = decisions.asked("CLI by key?", "ping", "k::key", [], "goal")
    r_txt = decisions.asked("CLI by text?", "ping", None, [], "goal")
    with decisions.book() as recs:
        for r in recs:
            r["closed"] = "resolved: merged"
            r["closed_ts"] = 1000
    env = os.environ | {"GREENLIGHT_HOME": str(d3)}
    script = str(ROOT / "scripts" / "decisions.py")

    def run_cli(payload: str) -> dict:
        proc = subprocess.run([sys.executable, script, "reopen"], input=payload, capture_output=True, text=True, env=env, check=True)
        return json.loads(proc.stdout)

    assert run_cli(json.dumps({"record": r_rec}))["ok"] is True
    assert run_cli(json.dumps({"decision_id": r_dec}))["id"] == r_dec
    assert run_cli(json.dumps({"key": "k::key"}))["id"] == r_key
    assert run_cli(json.dumps({"text": "CLI by text?\nOptions: yes | no"}))["id"] == r_txt
    assert run_cli(json.dumps({}))["ok"] is False
    assert run_cli(json.dumps(["not", "a", "dict"]))["ok"] is False
    bad = run_cli("{not-json")
    assert bad["ok"] is False and "JSONDecodeError" in bad["why"]

    # reopen_record() never wildcard-matches empty/whitespace inputs
    assert decisions.reopen_record(None, key="", text="")["ok"] is False
    assert decisions.reopen_record(None, key="   ", text="   ")["ok"] is False


def test_resolve_keyless_and_match_ping_guards(isolated_home: Path) -> None:
    _ = isolated_home
    # 1. resolve_keyless_record respects user_reopened, rejects keyed records, and rolls back on outbox error
    k_reopen = decisions.asked("Reopened keyless?", "ping", None, [], "other")
    k_keyed = decisions.asked("Now keyed?", "ping", "repo::/tmp/ws-k", [], "other")
    k_fail = decisions.asked("Outbox fail?", "ping", None, [], "other")
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == k_reopen:
                r["user_reopened"] = True
    assert ping_validity.resolve_keyless_record(k_reopen, "moot", "stale", "other", None) is False
    assert ping_validity.resolve_keyless_record(k_keyed, "moot", "stale", "other", None) is False
    with mock.patch.object(greenlight, "outbox", side_effect=OSError("outbox failed")):
        try:
            ping_validity.resolve_keyless_record(k_fail, "moot", "stale", "other", None)
            raise AssertionError("expected OSError")
        except OSError:
            pass
    recs_by_id = {r["id"]: r for r in decisions.load()}
    assert decisions.is_open(recs_by_id[k_reopen])
    assert decisions.is_open(recs_by_id[k_keyed])
    assert decisions.is_open(recs_by_id[k_fail])

    # 2. match_ping refreshes valid_while on still_open ordinary pings, while protecting acts & user_reopened
    plain_id = decisions.asked("Ship plain?", "ping", "repo::/tmp/ws-plain", [], "goal")
    acts_id = decisions.asked("Ship composed?", "ping", "repo::/tmp/ws-acts", [], "goal")
    reopen_id = decisions.asked("User reopened ping?", "ping", "repo::/tmp/ws-reopen", [], "goal")
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == plain_id:
                r["sha"] = "sha1111111"
                r["valid_while"] = {"ws_id": "repo::/tmp/ws-plain", "head_sha": "sha1111111", "local_head_sha": "sha1111111"}
            elif r["id"] == acts_id:
                r["acts"] = [{"label": "Ship", "cmd": "ship"}]
                r["sha"] = "sha1111111"
                r["valid_while"] = {"ws_id": "repo::/tmp/ws-acts", "head_sha": "sha1111111", "local_head_sha": "sha1111111"}
            elif r["id"] == reopen_id:
                r["user_reopened"] = True
                r.pop("valid_while", None)
    decisions.match_ping(
        "Ship plain?", "repo::/tmp/ws-plain", [], "goal",
        valid_while={"ws_id": "repo::/tmp/ws-plain", "head_sha": "sha2222222", "local_head_sha": "sha2222222"},
    )
    decisions.match_ping(
        "Ship composed?", "repo::/tmp/ws-acts", [], "goal",
        valid_while={"ws_id": "repo::/tmp/ws-acts", "head_sha": "sha2222222", "local_head_sha": "sha2222222"},
    )
    decisions.match_ping(
        "User reopened ping?", "repo::/tmp/ws-reopen", [], "goal",
        valid_while={"ws_id": "repo::/tmp/ws-reopen", "head_sha": "sha2222222"},
    )
    recs_by_id = {r["id"]: r for r in decisions.load()}
    assert recs_by_id[plain_id]["valid_while"]["head_sha"] == "sha2222222"
    assert recs_by_id[plain_id]["valid_while"]["local_head_sha"] == "sha2222222"
    assert recs_by_id[acts_id]["valid_while"]["head_sha"] == "sha1111111"
    assert recs_by_id[acts_id]["valid_while"]["local_head_sha"] == "sha1111111"
    assert "valid_while" not in recs_by_id[reopen_id]

    # Reopened composed (`acts`) record keeps head_sha bound to frozen sha and drops newer local_head_sha
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == acts_id:
                r["closed"] = "resolved: stale"
                r["closed_ts"] = int(time.time())
    m_reopen = decisions.match_ping(
        "Ship composed?", "repo::/tmp/ws-acts", [], "goal",
        valid_while={"ws_id": "repo::/tmp/ws-acts", "head_sha": "sha2222222", "local_head_sha": "sha2222222"},
    )
    assert m_reopen["reopened"] is True
    reopened_acts = next(r for r in decisions.load() if r["id"] == acts_id)
    assert reopened_acts["valid_while"]["head_sha"] == "sha1111111"
    assert "local_head_sha" not in reopened_acts["valid_while"]

    # 3. Same-second fractional scan_started, ws_name partial scan, and non-absolute ws_id fail open
    row_done = {"id": "repo::/tmp/ws-frac", "name": "ws-frac", "next": {"owner": "done"}, "mr": {"state": "merged", "sha": "abc"}}
    frac_rec = {"id": "r-frac", "ts": 1000, "last_ts": 1000, "sha": "old"}
    pred_frac = {"ws_id": "repo::/tmp/ws-frac", "owner": "me", "mr_state": "open"}
    assert ping_validity.evaluate(pred_frac, frac_rec, by_key={"repo::/tmp/ws-frac": row_done}, scan_started=1000.9) == ("", "")
    assert ping_validity.evaluate_prefix_row("@drift:1", frac_rec, row_done, scan_started=1000.9) == ("", "")
    assert ping_validity.evaluate(
        {"ws_name": "ws-frac", "mr_state": "open"},
        {"id": "rec-ws-name", "ts": 900},
        by_key={"ws-frac": row_done, "repo::/tmp/ws-frac": row_done},
        scan_started=1100,
        scanned_ids={"repo::/tmp/other"},
    ) == ("", "")
    assert ping_validity.evaluate({"ws_id": "repo::relative-not-abs", "mr_state": "open"}, {"ts": 900}, by_key={}, scan_started=1100) == ("", "")


def test_reopen_refusals_match_the_apps_wording(isolated_home: Path) -> None:
    """ReopenFailure (InboxViews.swift) matches these reasons exactly: reworded here only, a refusal would offer "Try again"."""
    base = {"via": "ping", "key": "ws-why", "options": [], "answer": None, "ts": 1000, "last_ts": 1000}
    with decisions.book() as recs:
        recs.append({**base, "id": "r-old", "question": "Old?", "closed": "resolved: merged"})
        recs.append({**base, "id": "r-new", "question": "New?", "closed": None})
    newer = decisions.reopen_record("r-old")
    gone = decisions.reopen_record("r-missing")
    with decisions.book() as recs:
        next(r for r in recs if r["id"] == "r-old")["closed"] = "dismissed"
    dismissed = decisions.reopen_record("r-old")
    assert [r["ok"] for r in (newer, gone, dismissed)] == [False, False, False]
    assert newer["why"] != gone["why"] == dismissed["why"]
    swift = (ROOT / "app/Sources/InboxViews.swift").read_text(encoding="utf-8")
    for why in (newer["why"], gone["why"]):
        assert f'case "{why}":' in swift, why


def test_questions_about_two_repos_workspaces_of_one_name_name_the_repo(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asks
    import autonomy

    def row(repo: str, name: str = "dark-mode") -> dict:
        return {"id": f"{repo}-id", "name": name, "path": f"/w/{repo}", "project": f"acme/{repo}", "goal": "",
                "next": {"owner": "me", "step": "goal", "action": "what's this workspace for?"}}

    rows = [row("widgets"), row("gadgets"), row("widgets2", "alone")]
    (isolated_home / "last.json").write_text(json.dumps({"rows": rows}))
    for r in rows:
        greenlight.ping(f"{r['name']}: what's it for?\nOptions: a | b", r["id"], [r["id"]], "goal")
    widgets, gadgets, alone = decisions.load()
    assert [r["question"].split(":")[0] for r in (widgets, gadgets, alone)] == ["dark-mode (widgets)", "dark-mode (gadgets)", "alone"]
    assert [e["text"].split(":")[0] for e in greenlight.outbox_events() if e.get("text")] == ["dark-mode (widgets)", "dark-mode (gadgets)", "alone"]
    # the older one's answer is its own, and the next tick still knows its question is asked
    decisions.deliver(f'(Replying to your question: "{widgets["question"]}")\na')
    assert [r["answer"] for r in decisions.load()] == ["a", None, None]
    gen_file = isolated_home / "generated.txt"
    gen_file.write_text("dark-mode: what's it for?")
    assert orchestrate._open_question_matches(rows[1], "dark-mode: what's it for?", gen_file, decisions.load())
    # changing the generated wording must supersede the old question (proves `(gadgets)` was stripped)
    assert not orchestrate._open_question_matches(rows[1], "dark-mode: different question?", gen_file, decisions.load())

    # unanchored body mention of `name (repo)` or word-char tail must not be stripped by without_repo
    assert greenlight.without_repo("dark-mode: inspect dark-mode (gadgets)", "dark-mode", "acme/gadgets") == "dark-mode: inspect dark-mode (gadgets)"
    assert greenlight.without_repo("dark-mode (acme/gadgets): inspect dark-mode (gadgets)", "dark-mode", "acme/gadgets") == "dark-mode: inspect dark-mode (gadgets)"
    assert greenlight.without_repo("dark-mode (gadgets)-2: x", "dark-mode", "acme/gadgets") == "dark-mode (gadgets)-2: x"
    assert greenlight.without_repo("dark-mode (): x", "dark-mode", "") == "dark-mode (): x"

    named = greenlight.with_repo
    assert named("dark-mode (widgets): x", "dark-mode", "acme/widgets", ["acme/gadgets"]) == "dark-mode (widgets): x"  # asked again
    assert named("dark-mode-2: x", "dark-mode", "acme/widgets", ["acme/gadgets"]) == "dark-mode-2: x"
    assert named("dark-mode: x", "dark-mode", "acme/app", ["other/app"]) == "dark-mode (acme/app): x"
    assert named("dark-mode: x", "dark-mode", "", ["acme/gadgets"]) == "dark-mode: x"
    assert named("dark-mode: x", "dark-mode", "acme/widgets", [123]) == "dark-mode (widgets): x"

    # a corrupted sibling project in last.json must not crash ping()
    bad_rows = [row("widgets"), {**row("gadgets"), "project": 123}]
    (isolated_home / "last.json").write_text(json.dumps({"rows": bad_rows}))
    res = greenlight.ping("dark-mode: another check?\nOptions: y | n", "widgets-id", ["widgets-id"], "threads", dedupe=False)
    assert res and res.get("asked")
    assert decisions.load()[-1]["question"].startswith("dark-mode (widgets):")

    # Full send composed ping: model writes a question without the name, asks._text prepends bare `dark-mode: `,
    # so only `if q: q["text"] = named(q["text"])` adds `(widgets)`
    import dash
    (isolated_home / "last.json").write_text(json.dumps({"rows": rows}))
    (isolated_home / "fullsend.json").write_text(json.dumps({"members": {"widgets-id": {"name": "dark-mode", "card": "widgets-id", "since": 1}}}))
    monkeypatch.setattr(asks, "_ask_model", lambda *_a, **_kw: {
        "question": "Which way should this go?", "now": "", "why_you": "Needs a call.", "tried": [],
        "answers": [{"id": "o0", "label": "Dispatch again", "does": "Retry."}, {"id": "o1", "label": "Leave it", "does": "Wait."}],
        "confidence": 0.5, "first_kept": True,
    })
    composed = greenlight.ping("dark-mode: stuck on review?\nOptions: Dispatch again | Leave it", "widgets-id", ["widgets-id"], "agent-stuck", dedupe=False)
    assert composed and composed.get("asked")
    composed_rec = decisions.load()[-1]
    assert composed_rec.get("acts") and composed_rec["question"].startswith("dark-mode (widgets): Which way should this go?")

    # Loop-breaker diagnostic ask runs the real asks.diagnostic_ask builder and keeps the repo qualifier
    loop_info = {"step": "ci_green", "count": 3, "limit": 2, "window_h": 24, "signature": "ci_green@deadbeef"}
    monkeypatch.setattr(autonomy, "loop_state", lambda *_a, **_kw: loop_info)
    monkeypatch.setattr(dash, "fresh_candidate", lambda *_a, **_kw: "codex")
    looped = greenlight.ping("dark-mode: agent stuck\nOptions: Dispatch again | Leave it", "@stuck:widgets:1", ["widgets-id"], "agent-stuck", dedupe=False)
    assert looped and looped.get("asked")
    looped_rec = decisions.load()[-1]
    assert not any(e.get("op") == "compose" and e.get("err") for e in _diag_events(isolated_home))
    assert looped_rec.get("loop_breaker") and looped_rec.get("loop_snapshot")
    assert looped_rec["question"].startswith("dark-mode (widgets): Stuck in a loop")


def test_auto_recovery_and_asked_lately_survive_repo_qualifier_flip(isolated_home: Path) -> None:
    import autonomy

    def row(repo: str, name: str = "dark-mode") -> dict:
        return {"id": f"{repo}-id", "name": name, "path": f"/w/{repo}", "project": f"acme/{repo}", "goal": "",
                "next": {"owner": "me", "step": "goal", "action": "what's this workspace for?"}}

    widgets_row, gadgets_row = row("widgets"), row("gadgets")
    q_text = "dark-mode: merge it?\nOptions: Yes | No"
    # Auto-answered while widgets was alone (no repo qualifier in decisions/audit; outbox append missed)
    (isolated_home / "last.json").write_text(json.dumps({"rows": [widgets_row]}))
    rid = decisions.asked(q_text, "ping", "widgets-id", ["widgets-id"], "merge")
    a = autonomy.act(rid, {"choice": "Yes", "kind": "merge", "prob": 0.99, "provider": "haiku", "count": 10, "agree": 10}, q_text, "widgets-id", ["dark-mode"])

    # Before retry, a second repo adds a workspace of the same name -> named(q_text) adds `(widgets)`
    (isolated_home / "last.json").write_text(json.dumps({"rows": [widgets_row, gadgets_row]}))
    recovered = greenlight.ping(q_text, "widgets-id", ["widgets-id"], "merge")
    assert recovered == {"auto": "Yes", "id": a["id"]}, recovered

    # Now outbox holds the auto-answer: repeating both while qualified AND after sibling disappears is skipped by _asked_lately
    assert greenlight.ping(q_text, "widgets-id", ["widgets-id"], "merge") is None
    (isolated_home / "last.json").write_text(json.dumps({"rows": [widgets_row]}))
    assert greenlight.ping(q_text, "widgets-id", ["widgets-id"], "merge") is None


def _damaged_row_fixture(repo: str, name: str = "dark-mode") -> dict:
    return {
        "id": f"{repo}-id", "name": name, "path": f"/w/{repo}",
        "project": f"acme/{repo}", "forge": "github", "branch": "feat/x",
        "goal": "ship it", "card": f"{name}-{repo}",
        "mr": {"iid": 1, "ref": "#1", "state": "open", "sha": "abc123", "title": "t", "role": "author",
               "source_branch": "feat/x", "target_branch": "main",
               "web_url": f"https://github.com/acme/{repo}/pull/1",
               "threads": 1, "threads_fingerprint": "fp1",
               "verify": {"phase": "review", "verdict": "fail", "sha": "abc123", "ts": 1700000000,
                          "checked": [["abc123", 1700000000]]}},
        "next": {"owner": "me", "step": "threads", "action": "reply"},
        "agent": {"state": "idle", "type": "claude", "asking": {"kind": "question"}},
    }


def _reset_ping_state(home: Path) -> None:
    for fname in ("outbox.jsonl", "decisions.jsonl", "pinged.json"):
        (home / fname).unlink(missing_ok=True)
    (home / "diag" / "events.jsonl").unlink(missing_ok=True)
    decisions.clear_cache()


def test_ping_survives_damaged_last_json_field_by_type_sweep(isolated_home: Path) -> None:
    import copy

    base = {"ts": 1700000000, "scan_id": "s1", "rows": [_damaged_row_fixture("widgets"), _damaged_row_fixture("gadgets")]}
    mutations = [
        ("del", None), ("null", None), ("num", 123), ("big_int", 10**400), ("str", "bad"),
        ("list", ["x"]), ("nlist", [["x"]]), ("obj", {"x": 1}),
        ("elist", []), ("eobj", {}), ("bool", True),
    ]

    def iter_paths(obj: object, prefix: tuple = ()):
        yield prefix
        if isinstance(obj, dict):
            for k, v in obj.items():
                yield from iter_paths(v, (*prefix, k))
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                yield from iter_paths(v, (*prefix, i))

    def mutate(doc: dict, path: tuple, kind: str, val: object) -> object:
        if not path:
            return val
        out = copy.deepcopy(doc)
        cur: object = out
        for step in path[:-1]:
            cur = cur[step]  # type: ignore[index]
        if kind == "del":
            del cur[path[-1]]  # type: ignore[index]
        else:
            cur[path[-1]] = val  # type: ignore[index]
        return out

    last_file = isolated_home / "last.json"
    for path in iter_paths(base):
        for mname, mval in mutations:
            _reset_ping_state(isolated_home)
            payload = "{not json" if (path == () and mname == "del") else json.dumps(mutate(base, path, mname, mval))
            last_file.write_text(payload)
            res = greenlight.ping("dark-mode: reply?\nOptions: Reply | Skip", "widgets-id", (), "threads", dedupe=False)
            assert res and res.get("asked"), f"ping failed on {path} -> {mname}: {res}"
            assert greenlight.outbox_events(), f"empty outbox on {path} -> {mname}"
            build_errs = [e for e in _diag_events(isolated_home) if e.get("kind") == "ping_validity" and e.get("op") == "build" and e.get("err")]
            assert not build_errs, f"ping_validity build error on {path} -> {mname}: {build_errs}"


def test_damaged_last_json_ignores_non_text_project_and_keeps_healthy_twins(isolated_home: Path) -> None:
    last_file = isolated_home / "last.json"
    for bad_project in (["acme/widgets"], {"repo": "widgets"}, 123):
        _reset_ping_state(isolated_home)
        last_file.write_text(json.dumps({"rows": [{**_damaged_row_fixture("widgets"), "project": bad_project}, _damaged_row_fixture("gadgets")]}))
        res = greenlight.ping("dark-mode: reply?\nOptions: Reply | Skip", "widgets-id", ["widgets-id"], "threads", dedupe=False)
        assert res and res.get("asked")
        rec = decisions.load()[-1]
        assert rec["question"] == "dark-mode: reply?"
        assert rec["repo"] is None

    _reset_ping_state(isolated_home)
    last_file.write_text(json.dumps({"rows": [_damaged_row_fixture("widgets"), _damaged_row_fixture("gadgets"), None, {"id": ["bad"], "name": 99}]}))
    res = greenlight.ping("dark-mode: reply?\nOptions: Reply | Skip", "widgets-id", ["widgets-id"], "threads", dedupe=False)
    assert res and res.get("asked")
    assert decisions.load()[-1]["question"] == "dark-mode (widgets): reply?"


@pytest.mark.usefixtures("signed_in_agents")
def test_damaged_rows_real_loop_state_diagnostic_ask_and_deadline(isolated_home: Path) -> None:
    import asks
    import autonomy
    import ws_state

    # Real loop_state + real _restucks/eligible_dispatch/died_on_quota/moved_on + real diagnostic_ask/fresh_candidate
    now = int(time.time())
    card = ws_state.load("dark-mode-widgets")
    card["id"] = "widgets-id"
    card["dispatches"] = [
        {"ts": now - 240, "step": "ci_green", "sig": "ci_green@abc123", "agent": "claude"},
        {"ts": now - 180, "step": "ci_green", "sig": "ci_green@abc123", "agent": "claude"},
        {"ts": now - 120, "step": "ci_green", "sig": "ci_green@abc123", "agent": "claude"},
        {"ts": now - 60, "step": "ci_green", "sig": "ci_green@abc123", "agent": "claude"},
    ]
    ws_state.save(card)

    # Damaged next.action (int), mr (list), agent (list): real ping() triggers loop_state() + diagnostic_ask()
    damaged_step_row = {**_damaged_row_fixture("widgets"), "next": {"owner": "me", "step": "ci_green", "action": 123},
                        "mr": ["bad"], "agent": ["bad"]}
    _reset_ping_state(isolated_home)
    (isolated_home / "last.json").write_text(json.dumps({"rows": [damaged_step_row, _damaged_row_fixture("gadgets")]}))
    info = autonomy.loop_state("agent-stuck", ws=["widgets-id"])
    assert info and info["count"] >= 3
    res = greenlight.ping("dark-mode: agent stuck\nOptions: Dispatch again | Leave it", "@stuck:widgets:1", ["widgets-id"], "agent-stuck", dedupe=False)
    assert res and res.get("asked")
    rec = decisions.load()[-1]
    assert rec.get("loop_breaker") and rec["question"].startswith("dark-mode (widgets): Stuck in a loop")

    # Non-dict next (123) and mr.verify (123): real loop_state() and real diagnostic_ask() -> dash.fresh_candidate() survive
    damaged_next_row = {**_damaged_row_fixture("widgets"), "next": 123, "mr": {"verify": 123}, "card": "dark-mode-widgets"}
    _reset_ping_state(isolated_home)
    (isolated_home / "last.json").write_text(json.dumps({"rows": [damaged_next_row, _damaged_row_fixture("gadgets")]}))
    info2 = autonomy.loop_state("agent-stuck", ws=["widgets-id"], step="ci_green")
    assert info2 and info2["count"] >= 3
    diag_q = asks.diagnostic_ask(raw="dark-mode: agent stuck", loop=info2, ws=["widgets-id"])
    assert diag_q and not diag_q["defer"] and diag_q["text"].startswith("dark-mode: Stuck in a loop")

    # _stages() with valid string project and damaged non-str next.step, and _plain_deadline_mode() with ready + non-str path
    assert asks._stages({**_damaged_row_fixture("widgets"), "next": {"step": 123}})[0] == ""
    assert asks.deadline_executable("Mark ready", "ready", row={**_damaged_row_fixture("widgets"), "next": {"step": "ready"}, "path": ["bad"]}) is False
    assert asks.deadline_executable("Mark ready", "ready", row={**_damaged_row_fixture("widgets"), "next": {"step": "ready"}, "path": "/w/widgets"}) is True


@pytest.mark.usefixtures("signed_in_agents")
def test_agent_stuck_verified_loop_survives_damaged_verify_and_source_branch(isolated_home: Path) -> None:
    import copy
    import ws_state

    now = int(time.time())
    card = ws_state.load("dark-mode-widgets")
    card["id"] = "widgets-id"
    card["dispatches"] = [
        {"ts": now - 240, "step": "verified", "sig": "verified@abc123", "agent": "claude"},
        {"ts": now - 180, "step": "verified", "sig": "verified@abc123", "agent": "claude"},
        {"ts": now - 120, "step": "verified", "sig": "verified@abc123", "agent": "claude"},
        {"ts": now - 60, "step": "verified", "sig": "verified@abc123", "agent": "claude"},
    ]
    ws_state.save(card)

    base_row = {**_damaged_row_fixture("widgets"), "next": {"owner": "me", "step": "verified", "action": "verify"}}
    base_row["mr"] = {**base_row["mr"], "verify": {"phase": "review", "verdict": "fail", "sha": "abc123",
                                                   "ts": now - 300, "checked": [["abc123", now - 300]]}}
    target_paths = [
        ("mr", "source_branch"), ("mr", "threads"), ("mr", "sha"), ("mr", "verify"),
        ("mr", "verify", "phase"), ("mr", "verify", "sha"), ("mr", "verify", "ts"),
        ("mr", "verify", "checked"), ("mr", "verify", "checked", 0),
        ("mr", "verify", "checked", 0, 0), ("mr", "verify", "checked", 0, 1), ("next", "action"),
    ]
    mutations = [
        ("del", None), ("null", None), ("num", 123), ("big_int", 10**400),
        ("str", "bad"), ("list", ["x"]), ("obj", {"x": 1}), ("bool", True),
    ]
    last_file = isolated_home / "last.json"
    for path in target_paths:
        for mname, mval in mutations:
            _reset_ping_state(isolated_home)
            row_mut = copy.deepcopy(base_row)
            cur: object = row_mut
            for step in path[:-1]:
                cur = cur[step]  # type: ignore[index]
            if mname == "del":
                del cur[path[-1]]  # type: ignore[index]
            else:
                cur[path[-1]] = mval  # type: ignore[index]
            last_file.write_text(json.dumps({"rows": [row_mut, _damaged_row_fixture("gadgets")]}))
            res = greenlight.ping("dark-mode: agent stuck\nOptions: Dispatch again | Leave it",
                                  "@stuck:widgets:1", ["widgets-id"], "agent-stuck", dedupe=False)
            assert res and res.get("asked"), f"verified loop ping failed on {path} -> {mname}: {res}"
            assert greenlight.outbox_events(), f"empty outbox on {path} -> {mname}"

    # Non-finite timestamps and malformed checked pairs are filtered while valid entries survive
    cleaned = decisions.clean_row({
        **base_row,
        "mr": {**base_row["mr"], "verify": {
            "sha": "abc123", "ts": float("nan"),
            "checked": [
                ["abc123", now - 300],
                ["def456", None],
                [123, now - 200],
                ["abc123", "bad"],
                ["abc123", float("nan")],
                ["abc123", float("inf")],
                ["abc123", True],
                ["only-one"],
                123,
            ],
        }},
    })
    assert cleaned["mr"]["verify"]["ts"] is None
    assert cleaned["mr"]["verify"]["checked"] == [["abc123", now - 300], ["def456", None]]


def test_damaged_rows_direct_readers_and_cli_ws(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import autonomy
    import microtick

    last_file = isolated_home / "last.json"

    # resolve_row: two same-named rows with damaged IDs stay ambiguous (None); bare "" never matches an empty id
    last_file.write_text(json.dumps({"rows": [
        {**_damaged_row_fixture("widgets"), "id": ["bad-1"]},
        {**_damaged_row_fixture("gadgets"), "id": ["bad-2"]},
        {"id": "", "name": ""},
    ]}))
    assert autonomy.resolve_row(["dark-mode"]) is None
    last_file.write_text(json.dumps({"rows": [{"id": "", "name": ""}, _damaged_row_fixture("widgets")]}))
    assert autonomy.resolve_row("") is None and autonomy.resolve_row([""], "dark-mode: check?") is None
    resolved = autonomy.resolve_row(["", "widgets-id"])
    assert resolved and resolved["id"] == "widgets-id"

    # build_for_row: non-dict sections, non-finite threads, and non-text sha / asking.kind
    pred = ping_validity.build_for_row(
        {"id": "widgets-id", "name": "dark-mode", "path": ["bad"], "next": 123,
         "mr": {"sha": 123, "threads_fingerprint": "fp", "threads": float("nan")},
         "agent": {"asking": {"kind": 456}}},
        kind="threads", include_asking=True,
    )
    assert pred["threads_count"] == 0
    assert "head_sha" not in pred and "asking_kind" not in pred and "local_head_sha" not in pred
    pred_inf = ping_validity.build_for_row(
        {"id": "widgets-id", "mr": {"threads_fingerprint": "fp", "threads": float("inf")}},
        kind="threads",
    )
    assert pred_inf["threads_count"] == 0
    pred_big = ping_validity.build_for_row(
        {"id": "widgets-id", "mr": {"threads_fingerprint": "fp", "threads": 10**400}},
        kind="threads",
    )
    assert pred_big["threads_count"] == 10**400

    # decisions.asked() must not read `held` from an unrelated id-less row when worktree_id is None
    _reset_ping_state(isolated_home)
    last_file.write_text(json.dumps({"rows": [{"id": None, "name": "ghost", "next": {"asked": "@stuck:ghost"}}]}))
    rid_no_wid = decisions.asked("orphan: stuck?\nOptions: a | b", "ping", "@stuck:orphan", (), "agent-stuck",
                                 extra={"loop_snapshot": {"step": "ci_green", "count": 2, "limit": 2}})
    assert any(r["id"] == rid_no_wid for r in decisions.load())

    # decisions.settle() skips a damaged earlier row (unhashable id / non-str path) and still enqueues the target row
    enqueued: list[str] = []
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(microtick, "enqueue", lambda path, *_a, **_kw: enqueued.append(path))
    last_file.write_text(json.dumps({"rows": [{"id": ["bad"], "path": 123}, _damaged_row_fixture("widgets")]}))
    decisions.settle({"worktree_id": "widgets-id", "options": ["Reply", "Skip"]}, "Reply", "inbox", enqueue=True)
    assert enqueued == ["/w/widgets"]

    # scanned_names() keeps valid id with damaged name (falsy display value so ade_basement falls back to Path.name)
    last_file.write_text(json.dumps({"rows": [{"id": "widgets-id", "name": None}]}))
    names = greenlight.scanned_names()
    assert "widgets-id" in names and not names["widgets-id"]

    # Real CLI: both `--key` and `--ws` succeed when another row or the asked row's name/project is damaged
    cli_script = str(Path(__file__).resolve().parent.parent / "scripts" / "greenlight.py")
    env = os.environ | {"GREENLIGHT_HOME": str(isolated_home)}
    cli_cases = [
        (["--key", "widgets-id", "--kind", "threads"], json.dumps({"rows": None})),
        (["--key", "widgets-id", "--kind", "threads"], json.dumps({"rows": [_damaged_row_fixture("widgets"), None]})),
        (["--key", "widgets-id", "--kind", "threads"], json.dumps({"rows": [_damaged_row_fixture("widgets"), {k: v for k, v in _damaged_row_fixture("gadgets").items() if k != "name"}]})),
        (["--key", "widgets-id", "--kind", "threads"], json.dumps({"rows": [{**_damaged_row_fixture("widgets"), "project": ["acme/widgets"]}, _damaged_row_fixture("gadgets")]})),
        (["--ws", "widgets-id", "--kind", "threads"], json.dumps({"rows": [{"id": "widgets-id", "name": None}]})),
        (["--ws", "widgets-id", "--kind", "threads"], json.dumps({"rows": [{"id": "widgets-id", "name": 123}]})),
        (["--ws", "widgets-id", "--kind", "threads"], json.dumps({"rows": [{"id": "widgets-id"}]})),
    ]
    for flags, payload in cli_cases:
        _reset_ping_state(isolated_home)
        last_file.write_text(payload)
        proc = subprocess.run(
            [sys.executable, cli_script, "ping", *flags, "dark-mode: reply?\nOptions: Reply | Skip"],
            capture_output=True, text=True, env=env, check=False,
        )
        assert proc.returncode == 0, f"CLI {flags} failed ({proc.returncode}): {proc.stderr}"
        ev = json.loads((isolated_home / "outbox.jsonl").read_text().splitlines()[-1])
        assert ev["text"].startswith("dark-mode: reply?")
        if "--ws" in flags:
            assert ev["ws"] == ["widgets-id"]


@pytest.mark.parametrize("damage", ["row", "id", "name", "repeated id"])
@pytest.mark.parametrize("ws", [[], ["widgets-id"]])
def test_question_about_a_damaged_row_never_lands_on_the_other_repos_twin(isolated_home: Path, damage: str, ws: list[str]) -> None:
    import autonomy

    widgets = None if damage == "row" else {**_damaged_row_fixture("widgets"), "id": None, damage: None}
    if damage == "repeated id":
        widgets = {**_damaged_row_fixture("widgets"), "id": "gadgets-id"}
    (isolated_home / "last.json").write_text(json.dumps({"rows": [widgets, _damaged_row_fixture("gadgets")]}))
    res = greenlight.ping("dark-mode: merge it?\nOptions: Merge | Leave it", "widgets-id", ws, "merge-held", dedupe=False)
    assert res and res.get("asked")
    rec = decisions.load()[-1]
    assert (rec["worktree_id"], rec["repo"], rec["mr"]) == (None, None, None), "an answer would act on the other repo's workspace"
    assert autonomy.resolve_row(["widgets-id"], "dark-mode: merge it?") is None

    # A readable scan still finds the workspace its text names, by the same call
    (isolated_home / "last.json").write_text(json.dumps({"rows": [_damaged_row_fixture("widgets")]}))
    greenlight.ping("dark-mode: merge it now?\nOptions: Merge | Leave it", "@held", [], "merge-held", dedupe=False)
    assert decisions.load()[-1]["worktree_id"] == "widgets-id"
    found = autonomy.resolve_row([], "dark-mode: merge it?")
    assert found and found["id"] == "widgets-id"


def test_ping_ws_is_refused_as_unknown_only_when_the_scan_is_readable(isolated_home: Path) -> None:
    last_file, args = isolated_home / "last.json", ["--ws", "widgets-id", "--kind", "threads", "dark-mode: reply?\nOptions: Reply | Skip"]
    gadgets = _damaged_row_fixture("gadgets")
    for payload in ("{not json", "[" * 200_000, "null", "{}", '{"rows": null}', '{"rows": {}}',
                    json.dumps({"rows": [None, gadgets]}), json.dumps({"rows": [{**gadgets, "id": ["x"]}]}),
                    json.dumps({"rows": [gadgets, gadgets]})):
        _reset_ping_state(isolated_home)
        last_file.write_text(payload)
        greenlight.ping_cli(args)
        assert [e["ws"] for e in greenlight.outbox_events()] == [["widgets-id"]], payload[:40]
    for readable in ({"rows": []}, {"rows": [gadgets]}, None):  # None: never scanned
        _reset_ping_state(isolated_home)
        last_file.unlink()
        if readable:
            last_file.write_text(json.dumps(readable))
        with pytest.raises(SystemExit, match="unknown workspace widgets-id"):
            greenlight.ping_cli(args)
        assert not greenlight.outbox_events()
        last_file.touch()


def test_ping_ws_judges_the_scan_it_read_not_one_saved_right_after(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    last_file, real = isolated_home / "last.json", decisions.scan
    last_file.write_text("{not json")

    def scan():
        got = real()  # the damaged one; a real scan replaces it before anything reads again
        last_file.write_text(json.dumps({"rows": [_damaged_row_fixture("widgets")]}))
        return got

    monkeypatch.setattr(decisions, "scan", scan)
    greenlight.ping_cli(["--ws", "widgets-id", "--kind", "threads", "dark-mode: reply?\nOptions: Reply | Skip"])
    assert decisions.load()[-1]["worktree_id"] == "widgets-id"


def _commit_file(repo: Path, filename: str, text: str, msg: str) -> str:
    (repo / filename).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", filename], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg], check=True)
    return ping_validity.local_head_sha(str(repo))


def test_agent_waiting_local_head_lags_remote_expires_and_no_mismatched_stamp(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = isolated_home
    repo = d / "coming-back"
    sha_old = _init_git_repo(repo)
    sha_new = _commit_file(repo, "f.txt", "v2\n", "remote advance")
    # Put local checkout strictly behind remote (local at sha_old, PR head at sha_new)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", sha_old], check=True)
    wid = f"repo::{repo}"
    row_behind = {
        "id": wid, "name": "coming-back", "path": str(repo),
        "project": "cbarraford/greenlight", "forge": "github", "branch": "coming-back",
        "next": {"owner": "me", "step": "ci_green", "action": "agent is waiting on you: approve?"},
        "mr": {"iid": 1441, "ref": "#1441", "state": "opened", "sha": sha_new, "web_url": "https://github.com/cbarraford/greenlight/pull/1441"},
        "agent": {"state": "waiting", "type": "claude", "asking": {"kind": "permission", "text": "Approve?"}},
    }
    (d / "last.json").write_text(json.dumps({"rows": [row_behind]}), encoding="utf-8")

    # 1. Pre-existing open record with mismatched (head_sha=sha_new, local_head_sha=sha_old) expires via evaluate & close_stale
    greenlight.pinged({wid: 1000})
    rid = decisions.asked(
        "coming-back: approve?\nOptions: Yes | No", "ping", wid, [wid], "agent-waiting",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "mr_state": "opened", "head_sha": sha_new, "local_head_sha": sha_old}},
    )
    with decisions.book() as recs:
        next(r for r in recs if r["id"] == rid).update(ts=1000, last_ts=1000)
    why, token = ping_validity.evaluate(
        {"ws_id": wid, "mr_state": "opened", "head_sha": sha_new, "local_head_sha": sha_old},
        {"id": rid, "ts": 1000, "kind": "agent-waiting"},
        by_key={wid: row_behind},
        scan_started=1050,
    )
    assert "lags PR head" in why and token == "head_moved"

    # Unfetched remote SHA (not in local git repo), missing path, or git error fail open (never close valid unpushed work)
    row_unfetched = {**row_behind, "mr": {**row_behind["mr"], "sha": "2b1bfb3ff5000000000000000000000000000000"}}
    assert ping_validity.evaluate(
        {"ws_id": wid, "mr_state": "opened", "head_sha": row_unfetched["mr"]["sha"], "local_head_sha": sha_old},
        {"id": rid, "ts": 1000, "kind": "agent-waiting"},
        by_key={wid: row_unfetched},
        scan_started=1050,
    ) == ("", "")
    assert ping_validity.local_lags_remote(str(d / "nonexistent-ws"), sha_old, sha_new) is False
    with monkeypatch.context() as mp:
        mp.setattr(ping_validity, "_local_ahead_count", lambda *a, **kw: None)
        assert ping_validity.local_lags_remote(str(repo), sha_old, sha_new) is False

    # Without local_head_sha in predicate, falls back to live local_head_sha(row["path"])
    why_live, tok_live = ping_validity.evaluate(
        {"ws_id": wid, "mr_state": "opened", "head_sha": sha_new},
        {"id": rid, "ts": 1000, "kind": "agent-waiting"},
        by_key={wid: row_behind},
        scan_started=1050,
    )
    assert "lags PR head" in why_live and tok_live == "head_moved"

    # Non-agent-waiting ping (merge-held) with same mismatched SHAs is NOT expired by local lag
    assert ping_validity.evaluate(
        {"ws_id": wid, "mr_state": "opened", "head_sha": sha_new, "local_head_sha": sha_old},
        {"id": rid, "ts": 1000, "kind": "merge-held"},
        by_key={wid: row_behind},
        scan_started=1050,
    ) == ("", "")

    # close_stale resolves the pre-existing mismatched agent-waiting ping
    greenlight.close_stale([row_behind], scan_started=1050)
    assert wid not in greenlight.pinged()
    closed_rec = next(r for r in decisions.load() if r["id"] == rid)
    assert not decisions.is_open(closed_rec) and "lags PR head" in str(closed_rec.get("closed"))

    # 2. reconcile_workspace_fast also clears lagging agent-waiting records
    greenlight.pinged({wid: 1000})
    rid_fast = decisions.asked(
        "coming-back: fast lag?\nOptions: Yes | No", "ping", wid, [wid], "agent-waiting",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": sha_new, "local_head_sha": sha_old}},
    )
    assert ping_validity.reconcile_workspace_fast(str(repo), working=False) == 1
    assert wid not in greenlight.pinged()
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_fast))

    # 3. Newly created agent-waiting predicates never stamp a mismatched lagging pair
    pred_new = ping_validity.build_for_row(row_behind, kind="agent-waiting")
    assert pred_new["kind"] == "agent-waiting"
    assert pred_new["local_head_sha"] == sha_old
    assert pred_new["head_sha"] == sha_old  # bound to local commit, NOT newer remote sha_new
    why_new, tok_new = ping_validity.evaluate(pred_new, {"ts": 1000}, by_key={wid: row_behind}, scan_started=1050)
    assert "head moved" in why_new and tok_new == "head_moved"

    # match_ping reopening a resolved agent-waiting ping normalizes mismatched lagging valid_while & keeps local sha
    m = decisions.match_ping(
        "coming-back: approve?\nOptions: Yes | No", key=wid, ws=[wid], kind="agent-waiting",
        valid_while={"ws_id": wid, "head_sha": sha_new, "local_head_sha": sha_old},
    )
    assert m["deduped"] and m["reopened"]
    reopened = next(r for r in decisions.load() if r["id"] == m["id"])
    assert reopened["valid_while"]["head_sha"] == sha_old
    assert reopened["sha"] == sha_old
    greenlight.pinged({wid: int(time.time())})
    greenlight.close_stale([row_behind], scan_started=time.time() + 10)
    assert wid not in greenlight.pinged()

    # 4. phase_me skips pinging a lagging agent-waiting row (and resolves an existing open ping, unless user_reopened)
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: {"worktrees": [{"worktreeId": wid, "branch": "coming-back", "comment": ""}]})
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: orchestrate.scanned_mr_state(r))
    greenlight.pinged({wid: int(time.time())})
    open_lag = decisions.asked("coming-back: old prompt?", "ping", wid, [wid], "agent-waiting", extra={"worktree_id": wid})
    assert orchestrate.phase_me([row_behind], {}) == []
    assert wid not in greenlight.pinged()
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == open_lag))

    # phase_me must NOT close an unrelated non-agent-waiting open decision (e.g. merge-held) under r["id"]
    greenlight.pinged({wid: int(time.time())})
    open_merge = decisions.asked("coming-back: ready to merge?", "ping", wid, [wid], "merge-held", extra={"worktree_id": wid})
    assert orchestrate.phase_me([row_behind], {}) == []
    assert wid in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == open_merge))
    greenlight.resolve(wid, "test cleanup")

    # phase_me uses only=cur so a concurrently replaced decision under r["id"] is NOT closed
    greenlight.pinged({wid: int(time.time())})
    stale_rec = decisions.asked("coming-back: stale question?", "ping", wid, [wid], "agent-waiting", extra={"worktree_id": wid})
    orig_stale = ping_validity.stale_agent_waiting_reason
    replaced_id: list[str] = []
    def _stale_with_concurrent_replace(row, text="", *, rec=None):
        res = orig_stale(row, text, rec=rec)
        if not replaced_id and rec is not None:
            greenlight.resolve(wid, "superseded concurrently")
            greenlight.pinged({wid: int(time.time())})
            replaced_id.append(decisions.asked("coming-back: brand new question?", "ping", wid, [wid], "agent-waiting", extra={"worktree_id": wid}))
        return res
    monkeypatch.setattr(ping_validity, "stale_agent_waiting_reason", _stale_with_concurrent_replace)
    assert orchestrate.phase_me([row_behind], {}) == []
    monkeypatch.setattr(ping_validity, "stale_agent_waiting_reason", orig_stale)
    assert replaced_id and wid in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == replaced_id[0]))
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == stale_rec))
    greenlight.resolve(wid, "test cleanup")

    # user_reopened open ping is preserved by phase_me
    greenlight.pinged({wid: int(time.time())})
    reopen_lag = decisions.asked("coming-back: reopened?", "ping", wid, [wid], "agent-waiting", extra={"worktree_id": wid, "user_reopened": True})
    assert orchestrate.phase_me([row_behind], {}) == []
    assert wid in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == reopen_lag))

    # 5. Local strictly AHEAD of remote (unpushed commits) or DIVERGED (local rebase) stays valid!
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "ahead-branch", sha_new], check=True)
    sha_ahead = _commit_file(repo, "local.txt", "unpushed\n", "local commit ahead")
    row_ahead = {**row_behind, "branch": "ahead-branch", "mr": {**row_behind["mr"], "sha": sha_new}}
    assert ping_validity.local_lags_remote(str(repo), sha_ahead, sha_new) is False
    pred_ahead = ping_validity.build_for_row(row_ahead, kind="agent-waiting")
    assert pred_ahead["head_sha"] == sha_new and pred_ahead["local_head_sha"] == sha_ahead
    assert ping_validity.evaluate(pred_ahead, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: row_ahead}, scan_started=1050) == ("", "")

    # Diverged (local rebased/committed off sha_old while remote is sha_new -> ahead=1, behind=1) stays valid
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "rebased-branch", sha_old], check=True)
    sha_div = _commit_file(repo, "rebased.txt", "rewritten\n", "local rebase commit")
    assert ping_validity.local_lags_remote(str(repo), sha_div, sha_new) is False


def test_ci_retry_extraction_and_auto_close_without_forge_churn(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from _gl import forge_limit

    d = isolated_home
    repo = d / "ci-ws"
    sha = _init_git_repo(repo)
    wid = f"repo::{repo}"
    base_row = {
        "id": wid, "name": "ci-ws", "path": str(repo),
        "project": "cbarraford/greenlight", "forge": "github", "branch": "feat/ci",
        "next": {"owner": "me", "step": "ci_green", "action": "agent is waiting on you: retry run 53164554373?"},
        "mr": {
            "iid": 1441, "ref": "#1441", "state": "opened", "sha": sha,
            "pipeline": "failed",
            "failed_jobs": [{"name": "test", "url": "https://github.com/cbarraford/greenlight/actions/runs/53164554373/job/987654321"}],
            "web_url": "https://github.com/cbarraford/greenlight/pull/1441",
        },
        "agent": {"state": "waiting", "type": "claude", "asking": {"kind": "permission", "cmd": "gh run rerun 53164554373 --failed", "text": "Allow?"}},
    }

    # 1. Extraction positive & negative cases
    assert ping_validity.extract_ci_retry("gh run rerun --failed -R cbarraford/greenlight 53164554373") == {
        "forge": "github", "repo": "cbarraford/greenlight", "run_id": "53164554373",
    }
    assert ping_validity.extract_ci_retry("gh run rerun --repo=cbarraford/greenlight --job=987654321") == {
        "forge": "github", "repo": "cbarraford/greenlight", "job_id": "987654321",
    }
    assert ping_validity.extract_ci_retry("gh run rerun --hostname ghe.local -j 987654321", row=base_row) == {
        "forge": "github", "host": "ghe.local", "repo": "cbarraford/greenlight", "job_id": "987654321",
    }
    assert ping_validity.extract_ci_retry("glab ci retry 123456 -R group/sub/proj") == {
        "forge": "gitlab", "repo": "group/sub/proj", "job_id": "123456",
    }
    assert ping_validity.extract_ci_retry("glab ci retry --repo=group/proj 654321") == {
        "forge": "gitlab", "repo": "group/proj", "job_id": "654321",
    }
    assert ping_validity.extract_ci_retry("Retry https://github.com/cbarraford/greenlight/actions/runs/53164554373/job/987654321?") == {
        "forge": "github", "host": "github.com", "repo": "cbarraford/greenlight", "run_id": "53164554373", "job_id": "987654321",
    }
    assert ping_validity.extract_ci_retry("Please rerun https://gitlab.com/group/proj/-/pipelines/777888") == {
        "forge": "gitlab", "host": "gitlab.com", "repo": "group/proj", "pipeline_id": "777888",
    }
    assert ping_validity.extract_ci_retry("Retry https://gitlab.com/group/proj/-/jobs/444555") == {
        "forge": "gitlab", "host": "gitlab.com", "repo": "group/proj", "job_id": "444555",
    }
    assert ping_validity.extract_ci_retry("Approve retrying GitHub Actions run 53164554373 (from commit 6be757efef)?", row=base_row) == {
        "forge": "github", "host": "github.com", "repo": "cbarraford/greenlight", "run_id": "53164554373",
    }
    assert ping_validity.extract_ci_retry("GitHub Actions run 53164554373 failed — retry it?", row=base_row) == {
        "forge": "github", "host": "github.com", "repo": "cbarraford/greenlight", "run_id": "53164554373",
    }
    assert ping_validity.extract_ci_retry("Retry GitLab job 9876543?", row={**base_row, "forge": "gitlab", "project": "g/p"}) == {
        "forge": "gitlab", "repo": "g/p", "job_id": "9876543",
    }
    assert ping_validity.extract_ci_retry("Rerun pipeline 1234567?", row={**base_row, "forge": "gitlab", "project": "g/p"}) == {
        "forge": "gitlab", "repo": "g/p", "pipeline_id": "1234567",
    }
    # Negative cases: must not false-match non-retry questions or non-run IDs
    for non_retry in (
        "CI run 53164554373 failed on test_auth. Should I fix test_auth or revert?",
        "Allow gh run view 53164554373?",
        "Allow gh run cancel 53164554373?",
        "Retry PR #1441 merge?",
        "Should I retry the local unit tests?",
        "CI failed at https://github.com/cbarraford/greenlight/actions/runs/53164554373. Should I retry a different approach?",
        "gh run rerun --failed",
        "I ran `gh run rerun 53164554373 -R cbarraford/greenlight` and it passed. Should I deploy?",
        "Should I deploy after `gh run rerun 53164554373`?",
        "Should I deploy after retrying https://github.com/cbarraford/greenlight/actions/runs/53164554373?",
        "Should I deploy to production or retry https://github.com/cbarraford/greenlight/actions/runs/53164554373?",
        "Should I deploy or retry https://github.com/cbarraford/greenlight/actions/runs/53164554373?",
        "Allow `gh run rerun 53164554373` and deploy to production?",
        "Retry run 53164554373 and deploy?",
        "Retry run 53164554373 or deploy?",
        "Retry run 53207018760? Also should I deploy?",
        "Retry run 53207018760 or 53164554373?",
        "gh run rerun 53164554373 && ./deploy.sh",
    ):
        assert ping_validity.extract_ci_retry(non_retry) is None, non_retry
    # Current retry question paired with historical command cites ONLY the current run, never the earlier command
    assert ping_validity.extract_ci_retry(
        "Retry GitHub Actions run 53207018760? The earlier command was `gh run rerun 53164554373`.",
        row=base_row,
    ) == {"forge": "github", "host": "github.com", "repo": "cbarraford/greenlight", "run_id": "53207018760"}
    assert ping_validity.extract_ci_retry("Allow `gh run rerun 53164554373 -R cbarraford/greenlight`?") == {
        "forge": "github", "repo": "cbarraford/greenlight", "run_id": "53164554373",
    }

    # build_for_row attaches ci_run only for CI-retry-eligible kinds (never for merge-held/threads)
    pred = ping_validity.build_for_row(base_row, kind="agent-waiting")
    assert pred["ci_run"] == {"forge": "github", "host": "github.com", "repo": "cbarraford/greenlight", "run_id": "53164554373"}
    assert "ci_run" not in ping_validity.build_for_row(base_row, kind="merge-held")

    # 2. Zero forge API churn when cited run is still in row["mr"]["failed_jobs"]
    calls: list[list[str]] = []
    monkeypatch.setattr(greenlight, "run", lambda cmd, **kw: calls.append(cmd) or "")
    assert ping_validity.evaluate(pred, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: base_row}, scan_started=1050) == ("", "")
    assert calls == []

    # 3. Aggregate green MR pipeline does NOT blindly prove a specific GitHub run_id succeeded (another workflow may still be failed)
    green_row = {**base_row, "mr": {**base_row["mr"], "pipeline": "success", "failed_jobs": []}}
    responses: list[str] = [json.dumps({"status": "completed", "conclusion": "failure"})]
    monkeypatch.setattr(greenlight, "run", lambda cmd, **kw: calls.append(cmd) or responses.pop(0))
    monkeypatch.setattr(forge_limit, "held", lambda *a, **kw: None)
    assert ping_validity.evaluate(pred, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: green_row}, scan_started=1050) == ("", "")
    assert calls == [["gh", "api", "repos/cbarraford/greenlight/actions/runs/53164554373"]]

    # 4. Targeted forge API check + TTL caching when not in failed_jobs and pipeline not "success"
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    calls.clear()
    other_fail_row = {
        **base_row,
        "mr": {
            **base_row["mr"],
            "pipeline": "failed",
            "failed_jobs": [{"name": "other", "url": "https://github.com/cbarraford/greenlight/actions/runs/99999999/job/111"}],
        },
    }
    responses.append(json.dumps({"status": "completed", "conclusion": "failure"}))

    # First check queries GitHub API once -> still failed -> stays open
    assert ping_validity.evaluate(pred, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: other_fail_row}, scan_started=1050) == ("", "")
    assert calls == [["gh", "api", "repos/cbarraford/greenlight/actions/runs/53164554373"]]
    # Second check within TTL hits cache -> 0 new forge API calls!
    assert ping_validity.evaluate(pred, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: other_fail_row}, scan_started=1060) == ("", "")
    assert len(calls) == 1

    # Clear cache -> run now completed with success -> auto-closes via close_stale (even for pre-existing record without pred["ci_run"]!)
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    responses.append(json.dumps({"status": "completed", "conclusion": "success"}))
    greenlight.pinged({wid: 1000})
    rid_legacy = decisions.asked(
        "ci-ws: Approve retrying GitHub Actions run 53164554373?\nOptions: Yes | No", "ping", wid, [wid], "agent-waiting",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": sha, "local_head_sha": sha}},
    )
    # An unrelated merge-held decision on the same workspace must NOT close when agent later asks about a green CI run
    rid_unrelated = decisions.asked(
        "ci-ws: approve merge?\nOptions: Merge | Hold", "ping", None, [wid], "merge-held",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": sha, "local_head_sha": sha}},
    )
    with decisions.book() as recs:
        for r in recs:
            if r["id"] in (rid_legacy, rid_unrelated):
                r.update(ts=1000, last_ts=1000)
    greenlight.close_stale([other_fail_row], scan_started=1100)
    assert wid not in greenlight.pinged()
    closed_legacy = next(r for r in decisions.load() if r["id"] == rid_legacy)
    assert not decisions.is_open(closed_legacy) and "completed (success)" in str(closed_legacy.get("closed"))
    # Unrelated merge-held decision stays open!
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_unrelated))
    assert ping_validity.reconcile_keyless([other_fail_row], scan_started=1100) == 0
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_unrelated))

    # Legacy agent-waiting record about run A (still failed) is NOT closed because live prompt cites green run 53164554373
    other_run_rec = {
        "ts": 1000, "kind": "agent-waiting",
        "question": "ci-ws: Approve retrying GitHub Actions run 88888888888?",
    }
    responses.append(json.dumps({"status": "completed", "conclusion": "failure"}))
    assert ping_validity.evaluate(
        {"ws_id": wid, "head_sha": sha, "local_head_sha": sha},
        other_run_rec,
        by_key={wid: other_fail_row},
        scan_started=1100,
    ) == ("", "")

    # Run now in_progress (already retried) -> auto-closes, but uses short CI_RUN_ACTIVE_TTL (not 1h), so a failure 60s later is NOT suppressed!
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    responses.extend([
        json.dumps({"status": "in_progress", "conclusion": None}),
        json.dumps({"status": "completed", "conclusion": "failure"}),
    ])
    why_ip, tok_ip = ping_validity._fetch_ci_run_state(pred["ci_run"], now=2000.0)
    assert "in_progress" in why_ip and tok_ip == "ci_ok"
    # 60s later (> CI_RUN_ACTIVE_TTL=30s, < CI_RUN_RESOLVED_TTL=3600s), active cache expired -> re-queries and sees failure!
    assert ping_validity._fetch_ci_run_state(pred["ci_run"], now=2060.0) == ("", "")

    # Rate-limited GitHub host fails open without calling greenlight.run
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    before_rl = len(calls)
    monkeypatch.setattr(forge_limit, "held", lambda *a, **kw: {"reset": int(time.time()) + 600})
    assert ping_validity.evaluate(pred, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: other_fail_row}, scan_started=1100) == ("", "")
    assert len(calls) == before_rl
    monkeypatch.setattr(forge_limit, "held", lambda *a, **kw: None)

    # Forge API exception fails open and caches negative result
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    def boom(cmd, **kw):
        calls.append(cmd)
        raise RuntimeError("network blip")
    monkeypatch.setattr(greenlight, "run", boom)
    before_err = len(calls)
    assert ping_validity.evaluate(pred, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: other_fail_row}, scan_started=1100) == ("", "")
    assert len(calls) == before_err + 1
    assert ping_validity.evaluate(pred, {"ts": 1000, "kind": "agent-waiting"}, by_key={wid: other_fail_row}, scan_started=1105) == ("", "")
    assert len(calls) == before_err + 1  # error cached for TTL

    # 5. GitLab job & pipeline checks (failed_jobs short-circuit, pipeline success short-circuit, and glab api)
    gl_calls: list[list[str]] = []
    gl_resps: list[str] = [json.dumps({"status": "running"}), json.dumps({"status": "success"})]
    monkeypatch.setattr(greenlight, "run", lambda cmd, **kw: gl_calls.append(cmd) or gl_resps.pop(0))
    gl_row = {
        "id": "gl::1", "name": "gl-ws", "path": str(repo), "project": "group/proj", "forge": "gitlab",
        "next": {"owner": "me", "step": "ci_green", "action": "agent is waiting"},
        "mr": {"iid": 10, "state": "opened", "sha": sha, "pipeline": "failed",
               "pipeline_url": "https://gitlab.com/group/proj/-/pipelines/777888",
               "failed_jobs": [{"id": 123456, "url": "https://gitlab.com/group/proj/-/jobs/123456"}]},
    }
    gl_job_pred = {"ws_id": "gl::1", "head_sha": sha, "local_head_sha": sha,
                   "ci_run": {"forge": "gitlab", "repo": "group/proj", "job_id": "123456"}}
    assert ping_validity.evaluate(gl_job_pred, {"ts": 1000}, by_key={"gl::1": gl_row}, scan_started=1100) == ("", "")
    assert gl_calls == []  # short-circuited by failed_jobs

    gl_pipe_pred = {"ws_id": "gl::1", "head_sha": sha, "local_head_sha": sha,
                    "ci_run": {"forge": "gitlab", "repo": "group/proj", "pipeline_id": "777888"}}
    assert ping_validity.evaluate(gl_pipe_pred, {"ts": 1000}, by_key={"gl::1": gl_row}, scan_started=1100) == ("", "")
    assert gl_calls == []  # short-circuited by pipeline_url + pipeline=failed

    gl_pipe_green = {**gl_row, "mr": {**gl_row["mr"], "pipeline": "success", "failed_jobs": []}}
    why_glp, tok_glp = ping_validity.evaluate(gl_pipe_pred, {"ts": 1000}, by_key={"gl::1": gl_pipe_green}, scan_started=1100)
    assert "777888" in why_glp and tok_glp == "ci_ok" and gl_calls == []

    # GitLab API fallback for job & keyless pipeline predicate
    gl_row_other = {**gl_row, "mr": {**gl_row["mr"], "failed_jobs": []}}
    why_glj, tok_glj = ping_validity.evaluate(gl_job_pred, {"ts": 1000}, by_key={"gl::1": gl_row_other}, scan_started=1100)
    assert "123456" in why_glj and "running" in why_glj and tok_glj == "ci_ok"
    assert gl_calls[-1] == ["glab", "api", "projects/group%2Fproj/jobs/123456"]

    why_kl, tok_kl = ping_validity.evaluate(
        {"ci_run": {"forge": "gitlab", "repo": "group/proj", "pipeline_id": "777888"}},
        {"ts": 1000},
        by_key={},
        scan_started=1100,
    )
    assert "777888" in why_kl and tok_kl == "ci_ok"
    assert gl_calls[-1] == ["glab", "api", "projects/group%2Fproj/pipelines/777888"]

    # 6. stuck_moot & close_moot_stuck close @stuck: question citing a CI run once it succeeds AND retire asked.json
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    monkeypatch.setattr(greenlight, "run", lambda cmd, **kw: json.dumps({"status": "completed", "conclusion": "success"}))
    stuck_rec = {"ts": 1000, "step": "ci_green", "sha": sha, "question": "Retry GitHub Actions run 53164554373?"}
    assert "completed (success)" in greenlight.stuck_moot("@stuck:ci-ws:1", stuck_rec, green_row, {})

    # close_moot_stuck on @stuck:<card>:asked@<ts> clears matching asked.json entry so open_question() unblocks planning
    greenlight.remember_ask(wid, "Retry GitHub Actions run 53164554373?")
    saved_ts = greenlight.asked()[wid]["ts"]
    asked_key = f"@stuck:ci-ws:asked@{saved_ts}"
    greenlight.pinged({asked_key: saved_ts})
    decisions.asked("ci-ws: Retry GitHub Actions run 53164554373?", "ping", asked_key, [wid], "agent-waiting", extra={"worktree_id": wid})
    asked_rec = next(r for r in decisions.load() if r.get("key") == asked_key)
    greenlight.close_moot_stuck(asked_key, asked_rec, {**green_row, "card": "ci-ws"})
    assert asked_key not in greenlight.pinged()
    assert not orchestrate.open_question(green_row)

    # _ask_unasked retires stale saved question even with trailing whitespace, ignores push-only asks, and skips missing ts
    greenlight.remember_ask(wid, "Retry GitHub Actions run 53164554373?\n")
    assert orchestrate.open_question(green_row)
    idle_row = {**green_row, "card": "ci-ws", "agent": {"state": "idle"}}
    orchestrate._ask_unasked(idle_row)
    assert not orchestrate.open_question(idle_row)
    assert not any(decisions.is_open(d) and str(d.get("key") or "").startswith("@stuck:ci-ws:asked@") for d in decisions.load())

    # _ask_unasked preserves open_question()'s push_only exclusion (never pings "Should I push?")
    greenlight.remember_ask(wid, "Should I push?")
    orchestrate._ask_unasked(idle_row)
    assert not any(decisions.is_open(d) and str(d.get("key") or "").startswith("@stuck:ci-ws:asked@") for d in decisions.load())

    # _ask_unasked skips malformed asked.json entries missing `ts` (never creates @stuck:...:asked@None)
    (greenlight.STATE / "asked.json").write_text(json.dumps({wid: {"q": "Unrelated question without ts?"}}), encoding="utf-8")
    orchestrate._ask_unasked(idle_row)
    assert not any(str(d.get("key") or "").endswith("@None") for d in decisions.load())

    # close_moot_stuck does NOT delete a different non-stale question saved in the same second (same ts)
    greenlight.remember_ask(wid, "Retry GitHub Actions run 53164554373?")
    same_sec_ts = greenlight.asked()[wid]["ts"]
    asked_key2 = f"@stuck:ci-ws:asked@{same_sec_ts}"
    greenlight.pinged({asked_key2: same_sec_ts})
    decisions.asked("ci-ws: Retry GitHub Actions run 53164554373?", "ping", asked_key2, [wid], "agent-waiting", extra={"worktree_id": wid})
    asked_rec2 = next(r for r in decisions.load() if r.get("key") == asked_key2)
    (greenlight.STATE / "asked.json").write_text(json.dumps({wid: {"q": "Different unanswered question?", "ts": same_sec_ts}}), encoding="utf-8")
    greenlight.close_moot_stuck(asked_key2, asked_rec2, {**green_row, "card": "ci-ws"})
    assert orchestrate.open_question(idle_row) == "Different unanswered question?"

    # forget_stale_ask never deletes a newer saved question with a different timestamp
    greenlight.remember_ask(wid, "Newer unrelated question?")
    newer_ts = greenlight.asked()[wid]["ts"]
    assert greenlight.forget_stale_ask(wid, expected_ts=newer_ts - 1) is False
    assert orchestrate.open_question(idle_row) == "Newer unrelated question?"

    # 7. phase_me skips pinging an agent-waiting prompt whose cited CI run already succeeded,
    #    and does NOT close an open agent-waiting ping for a DIFFERENT still-failed CI run with identical options!
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: {"worktrees": [{"worktreeId": wid, "branch": "feat/ci", "comment": ""}]})
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: orchestrate.scanned_mr_state(r))
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    monkeypatch.setattr(
        greenlight, "run",
        lambda cmd, **kw: json.dumps(
            {"status": "completed", "conclusion": "success"} if "53164554373" in cmd[-1] else {"status": "completed", "conclusion": "failure"}
        ),
    )
    greenlight.pinged({wid: int(time.time())})
    open_failed_run = decisions.asked(
        "ci-ws: Approve retrying GitHub Actions run 77777777777?", "ping", wid, [wid], "agent-waiting", extra={"worktree_id": wid},
    )
    assert orchestrate.phase_me([green_row], {}) == []
    assert wid in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == open_failed_run))
    greenlight.resolve(wid, "test cleanup")


def test_automation_removed_and_disabled_invalidate_auto_fail_ping(isolated_home: Path) -> None:
    d = isolated_home
    (d / "automations.json").write_text(
        json.dumps({
            "active_job": {"schedule": "*/30 * * * *", "prompt": "hi", "enabled": True},
            "off_job": {"schedule": "*/30 * * * *", "prompt": "hi", "enabled": False},
            "corrupt_job": ["not-a-dict"],
        }),
        encoding="utf-8",
    )
    # Active automation keeps @auto-fail open
    assert ping_validity.evaluate({"automation": "active_job", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200) == ("", "")
    # Removed automation invalidates @auto-fail
    assert ping_validity.evaluate({"automation": "gone_job", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200) == (
        "automation gone_job removed", "auto_removed",
    )
    # Disabled automation invalidates @auto-fail
    assert ping_validity.evaluate({"automation": "off_job", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200) == (
        "automation off_job disabled", "auto_disabled",
    )
    # Corrupt entry or user-reopened record fails open
    assert ping_validity.evaluate({"automation": "corrupt_job", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200) == ("", "")
    assert ping_validity.evaluate(
        {"automation": "gone_job", "failed_ts": 1000}, {"ts": 1000, "user_reopened": True}, by_key={}, scan_started=1200,
    ) == ("", "")

    # End-to-end self-heal through greenlight.close_stale() for pre-existing stale @auto-fail pings
    for name in ("active_job", "gone_job", "off_job"):
        key = f"@auto-fail:{name}"
        greenlight.pinged(greenlight.pinged() | {key: 1000})
        decisions.asked(
            f"Automation {name} failed", "ping", key, [], "automation-failed",
            extra={"valid_while": {"automation": name, "failed_ts": 1000}},
        )
    greenlight.close_stale([], scan_started=time.time() + 10)
    remaining = greenlight.pinged()
    assert "@auto-fail:active_job" in remaining
    assert "@auto-fail:gone_job" not in remaining
    assert "@auto-fail:off_job" not in remaining
    by_key = {r["key"]: r for r in decisions.load() if r.get("key")}
    assert decisions.is_open(by_key["@auto-fail:active_job"])
    assert by_key["@auto-fail:gone_job"]["closed"] == "resolved: automation gone_job removed"
    assert by_key["@auto-fail:off_job"]["closed"] == "resolved: automation off_job disabled"
    clear_reasons = {e.get("reason") for e in _diag_events(d) if e.get("kind") == "ping_clear"}
    assert {"auto_removed", "auto_disabled"} <= clear_reasons

    # Corrupt automations.json fails open
    (d / "automations.json").write_text("{not json", encoding="utf-8")
    assert ping_validity.evaluate({"automation": "gone_job", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200) == ("", "")


def test_ci_retry_verification_regressions_history_host_race_and_partial_scan(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover all four round-1 verification defects end to end:
    1. Historical `gh run rerun` commands never close deploy questions or override a current failing retry.
    2. Custom/enterprise hosts never alias public GitHub/GitLab in URL parsing, API lookup, MR shortcuts, or cache.
    3. Concurrent replacement during slow CI lookup in `_close_stale_with_predicates` or `close_moot_stuck` never
       closes the replacement record or emits a retraction for it.
    4. Partial scan `keep_rows([B])` and pre-ping `scan_started` never close unscanned workspace A's `@stuck:` ask.
    """
    from _gl import forge_limit

    d = isolated_home
    repo_a = d / "ws-a"
    sha_old = _init_git_repo(repo_a)
    subprocess.run(["git", "-C", str(repo_a), "checkout", "-q", "-b", "feat/a"], check=True)
    sha_new = _commit_file(repo_a, "remote.txt", "remote\n", "remote head")
    subprocess.run(["git", "-C", str(repo_a), "reset", "--hard", "-q", sha_old], check=True)
    repo_b = d / "ws-b"
    sha_b = _init_git_repo(repo_b)

    wid_a, wid_b = f"repo::{repo_a}", f"repo::{repo_b}"
    row_a_current = {
        "id": wid_a, "name": "trial", "card": "trial", "path": str(repo_a),
        "project": "cbarraford/greenlight", "forge": "github", "branch": "feat/a",
        "next": {"owner": "me", "step": "ci_green", "action": "agent waiting"},
        "mr": {"iid": 1448, "ref": "#1448", "state": "opened", "sha": sha_old, "pipeline": "failed",
               "web_url": "https://github.com/cbarraford/greenlight/pull/1448"},
        "agent": {"state": "idle", "type": "claude"},
    }
    row_a_lagging = {**row_a_current, "mr": {**row_a_current["mr"], "sha": sha_new}}
    row_b = {
        "id": wid_b, "name": "other", "card": "other", "path": str(repo_b),
        "project": "cbarraford/greenlight", "forge": "github", "branch": "main",
        "next": {"owner": "working", "step": "ci_green", "action": "working"},
        "mr": {"iid": 1449, "ref": "#1449", "state": "opened", "sha": sha_b, "pipeline": "running",
               "web_url": "https://github.com/cbarraford/greenlight/pull/1449"},
        "agent": {"state": "working", "type": "claude"},
    }
    monkeypatch.setattr(forge_limit, "held", lambda *a, **kw: None)

    # 1. Historical command in deploy question and earlier command beside failing retry
    api_calls: list[list[str]] = []
    def fake_gh(cmd: list[str], **kw: object) -> str:
        api_calls.append(list(cmd))
        if "53164554373" in cmd[-1]:
            return json.dumps({"status": "completed", "conclusion": "success"})
        return json.dumps({"status": "completed", "conclusion": "failure"})
    monkeypatch.setattr(greenlight, "run", fake_gh)

    q_deploy = "I ran `gh run rerun 53164554373 -R cbarraford/greenlight` and it passed. Should I deploy?"
    greenlight.remember_ask(wid_a, q_deploy)
    ts_deploy = greenlight.asked()[wid_a]["ts"]
    key_deploy = f"@stuck:trial:asked@{ts_deploy}"
    greenlight.pinged({key_deploy: ts_deploy})
    rid_deploy = decisions.asked(f"trial: {q_deploy}", "ping", key_deploy, [wid_a], "agent-waiting", extra={"worktree_id": wid_a})
    greenlight.close_stale([row_a_current], scan_started=ts_deploy + 10)
    assert key_deploy in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_deploy))
    assert greenlight.asked().get(wid_a, {}).get("q") == q_deploy
    greenlight.resolve(key_deploy, "test cleanup")

    q_mixed = "Retry GitHub Actions run 53207018760? The earlier command was `gh run rerun 53164554373`."
    greenlight.remember_ask(wid_a, q_mixed)
    ts_mixed = greenlight.asked()[wid_a]["ts"]
    key_mixed = f"@stuck:trial:asked@{ts_mixed}"
    greenlight.pinged({key_mixed: ts_mixed})
    rid_mixed = decisions.asked(f"trial: {q_mixed}", "ping", key_mixed, [wid_a], "agent-waiting", extra={"worktree_id": wid_a})
    greenlight.close_stale([row_a_current], scan_started=ts_mixed + 10)
    assert key_mixed in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_mixed))
    assert greenlight.asked().get(wid_a, {}).get("q") == q_mixed
    assert all("53164554373" not in c[-1] for c in api_calls)
    greenlight.resolve(key_mixed, "test cleanup")

    # 2. Enterprise / unsupported host never aliases public github.com or gitlab.com (empty cache AND primed cache)
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    api_calls.clear()
    # Unconfigured host github.example.org stays open with zero API calls
    q_ghe = "Retry https://github.example.org/cbarraford/greenlight/actions/runs/53164554373?"
    assert ping_validity.stale_ci_retry_reason(row_a_current, q_ghe) == ("", "")
    assert api_calls == []
    # Prime public github.com cache with success for 53164554373 -> enterprise URL STILL stays open
    why_pub, tok_pub = ping_validity.stale_ci_retry_reason(
        row_a_current, "Retry https://github.com/cbarraford/greenlight/actions/runs/53164554373?",
    )
    assert "completed (success)" in why_pub and tok_pub == "ci_ok"
    assert ping_validity.stale_ci_retry_reason(row_a_current, q_ghe) == ("", "")
    assert len(api_calls) == 1
    # Configured custom host passes --hostname and uses its own cache key
    monkeypatch.setitem(greenlight.CONFIG, "forges", {"github.example.org": "github"})
    why_ghe, tok_ghe = ping_validity.stale_ci_retry_reason(row_a_current, q_ghe)
    assert "completed (success)" in why_ghe and tok_ghe == "ci_ok"
    assert api_calls[-1] == ["gh", "api", "--hostname", "github.example.org", "repos/cbarraford/greenlight/actions/runs/53164554373"]
    # Self-hosted GitLab URL does NOT short-circuit on gitlab.com MR pipeline success
    gl_green_row = {
        "id": "gl::a", "name": "gl", "path": str(repo_a), "project": "group/proj", "forge": "gitlab",
        "next": {"owner": "me", "step": "ci_green", "action": "waiting"},
        "mr": {"iid": 1, "state": "opened", "sha": sha_old, "pipeline": "success", "failed_jobs": [],
               "web_url": "https://gitlab.com/group/proj/-/merge_requests/1",
               "pipeline_url": "https://gitlab.com/group/proj/-/pipelines/777888"},
    }
    assert ping_validity.stale_ci_retry_reason(
        gl_green_row, "Retry https://gitlab.example.org/group/proj/-/pipelines/777888?",
    ) == ("", "")
    # Even when row MR itself carries the unconfigured enterprise host's pipeline_url, stay open until configured
    gl_ent_row = {
        **gl_green_row,
        "mr": {**gl_green_row["mr"],
               "web_url": "https://gitlab.example.org/group/proj/-/merge_requests/1",
               "pipeline_url": "https://gitlab.example.org/group/proj/-/pipelines/777888"},
    }
    assert ping_validity.stale_ci_retry_reason(
        gl_ent_row, "Retry https://gitlab.example.org/group/proj/-/pipelines/777888?",
    ) == ("", "")

    # 3. Concurrent replacement during slow CI lookup in keep_rows/_close_stale_with_predicates AND close_moot_stuck
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    _reset_ping_state(d)
    last_file = d / "last.json"
    last_file.write_text(json.dumps({
        "scan_id": "s1", "scan_started_ns": 1, "scan_clock_id": "c", "rows": [row_a_current, row_b],
    }), encoding="utf-8")
    greenlight.pinged({wid_a: 1000})
    rid_ci = decisions.asked(
        "trial: Retry GitHub Actions run 53164554373?", "ping", wid_a, [wid_a], "agent-waiting",
        extra={"worktree_id": wid_a, "valid_while": {"ws_id": wid_a, "head_sha": sha_old, "local_head_sha": sha_old}},
    )
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == rid_ci:
                r.update(ts=1000, last_ts=1000)
    replaced_merge_id: list[str] = []

    def slow_replace_on_api(cmd: list[str], **kw: object) -> str:
        if not replaced_merge_id:
            greenlight.resolve(wid_a, "answered concurrently")
            greenlight.pinged({wid_a: 1050})
            replaced_merge_id.append(
                decisions.asked("trial: Merge now?\nOptions: Merge | Hold", "ping", wid_a, [wid_a], "merge-held", extra={"worktree_id": wid_a})
            )
        return json.dumps({"status": "completed", "conclusion": "success"})

    monkeypatch.setattr(greenlight, "run", slow_replace_on_api)
    assert greenlight.keep_rows([row_a_current], 2, "c", started=1100) is True
    assert replaced_merge_id and wid_a in greenlight.pinged()
    merge_rec = next(r for r in decisions.load() if r["id"] == replaced_merge_id[0])
    assert decisions.is_open(merge_rec)
    # Outbox must NOT have a resolve event for the new question with the old CI reason
    assert not any(e.get("resolve") == wid_a and "53164554373" in str(e.get("why") or "") for e in greenlight.outbox_events())

    # Same race guard on @stuck: path (close_moot_stuck)
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    _reset_ping_state(d)
    greenlight.remember_ask(wid_a, "Retry GitHub Actions run 53164554373?")
    ts_race = greenlight.asked()[wid_a]["ts"]
    stuck_key = f"@stuck:trial:asked@{ts_race}"
    greenlight.pinged({stuck_key: ts_race})
    rid_stuck = decisions.asked("trial: Retry GitHub Actions run 53164554373?", "ping", stuck_key, [wid_a], "agent-waiting", extra={"worktree_id": wid_a})
    replaced_stuck_id: list[str] = []

    def slow_replace_stuck(cmd: list[str], **kw: object) -> str:
        if not replaced_stuck_id:
            greenlight.resolve(stuck_key, "answered concurrently")
            greenlight.pinged({stuck_key: ts_race + 1})
            replaced_stuck_id.append(
                decisions.asked("trial: Merge now?", "ping", stuck_key, [wid_a], "merge-held", extra={"worktree_id": wid_a})
            )
        return json.dumps({"status": "completed", "conclusion": "success"})

    monkeypatch.setattr(greenlight, "run", slow_replace_stuck)
    stuck_rec = next(r for r in decisions.load() if r["id"] == rid_stuck)
    greenlight.close_moot_stuck(stuck_key, stuck_rec, row_a_current, scan_started=ts_race + 10)
    assert replaced_stuck_id and stuck_key in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == replaced_stuck_id[0]))
    assert greenlight.asked().get(wid_a, {}).get("ts") == ts_race  # asked.json untouched when resolve guarded out

    # 4. Partial scan keep_rows([B]) and pre-ping scan_started never close unscanned workspace A's @stuck: ask
    ping_validity._ci_cache_path().unlink(missing_ok=True)
    _reset_ping_state(d)
    monkeypatch.setattr(greenlight, "run", fake_gh)
    for label, row_a_saved, q_text in (
        ("lagging", row_a_lagging, "Should I keep going on this branch?"),
        ("ci", row_a_current, "Retry GitHub Actions run 53164554373?"),
    ):
        _reset_ping_state(d)
        last_file.write_text(json.dumps({
            "scan_id": "s1", "scan_started_ns": 1, "scan_clock_id": "c", "rows": [row_a_saved, row_b],
        }), encoding="utf-8")
        greenlight.remember_ask(wid_a, q_text)
        ts_a = greenlight.asked()[wid_a]["ts"]
        key_a = f"@stuck:trial:asked@{ts_a}"
        greenlight.pinged({key_a: ts_a})
        rid_a = decisions.asked(f"trial: {q_text}", "ping", key_a, [wid_a], "agent-waiting", extra={"worktree_id": wid_a})
        # Partial scan of B only -> A stays open and asked.json survives!
        assert greenlight.keep_rows([row_b], 2, "c", started=ts_a + 10) is True
        assert key_a in greenlight.pinged(), label
        assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_a)), label
        assert greenlight.asked().get(wid_a, {}).get("ts") == ts_a, label
        # Scan of A that started BEFORE the ping -> A still stays open!
        assert greenlight.keep_rows([row_a_saved], 3, "c", started=ts_a - 5) is True
        assert key_a in greenlight.pinged(), label
        assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_a)), label
        # Fresh scan of A started AFTER the ping -> A closes and asked.json retires!
        assert greenlight.keep_rows([row_a_saved], 4, "c", started=ts_a + 20) is True
        assert key_a not in greenlight.pinged(), label
        assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_a)), label
        assert wid_a not in greenlight.asked(), label


def test_close_stale_releases_already_closed_stuck_keys_without_closing_open_replacements(
    isolated_home: Path,
) -> None:
    """Answered/closed `@stuck:` records still in `pinged.json` must be released via `release_closed_key` when moot or removed."""
    d = isolated_home
    wid = "repo::/tmp/ws-closed-stuck"
    key = "@stuck:ws-closed:rebase@abc123"
    row = {"id": wid, "name": "ws-closed", "card": "ws-closed", "path": "/tmp/ws-closed-stuck", "next": {"owner": "me", "step": "ci_green"}}

    # 1. Answered/closed `@stuck:` record in pinged.json (even with stale user_reopened=True) is released when moot
    _reset_ping_state(d)
    greenlight.pinged({key: 1000})
    rid = decisions.asked("Rebase stuck?", "ping", key, [wid], "agent-stuck", extra={"worktree_id": wid})
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == rid:
                r.update(ts=1000, last_ts=1000, answer="Leave it", answered=1005, closed="answered", user_reopened=True)
    greenlight.close_stale([row], scan_started=1020, scanned_ids={wid})
    assert key not in greenlight.pinged()

    # 2. If a concurrent open record owns `key` (including via loop_keys), `release_closed_key` refuses to clear `pinged.json`
    _reset_ping_state(d)
    greenlight.pinged({key: 1000})
    rid_closed = decisions.asked("Old rebase?", "ping", key, [wid], "agent-stuck", extra={"worktree_id": wid})
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == rid_closed:
                r.update(ts=1000, last_ts=1000, answer="Leave it", answered=1005, closed="answered")
    rid_open = decisions.asked("New loop?", "ping", f"{key}:2", [wid], "agent-stuck", extra={"worktree_id": wid, "loop_keys": [key]})
    closed_rec = next(r for r in decisions.load() if r["id"] == rid_closed)
    greenlight.close_moot_stuck(key, closed_rec, row, scan_started=1020)
    assert key in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == rid_open))

    # 3. Removed workspace also releases an already-closed `@stuck:` key from `pinged.json`
    _reset_ping_state(d)
    greenlight.pinged({key: 1000})
    rid_rm = decisions.asked("Rebase stuck?", "ping", key, [wid], "agent-stuck", extra={"worktree_id": wid})
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == rid_rm:
                r.update(ts=1000, last_ts=1000, answer="Leave it", answered=1005, closed="answered")
    greenlight.close_stale([], scan_started=1020, scanned_ids={wid})
    assert key not in greenlight.pinged()


def test_ci_retry_multi_target_mixed_action_and_repeated_retry_dedupe(
    make_home,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover both round-2 verification defects:
    1. Multi-run and mixed-action prompts (with arbitrary other verbs) are never parsed as single-target retries.
    2. Repeated retries on the same workspace/head with identical options bind dedupe to the current CI target.
    """
    from _gl import forge_limit

    monkeypatch.setattr(forge_limit, "held", lambda *a, **kw: None)

    def fake_gh(cmd: list[str], **kw: object) -> str:
        if "53164554373" in cmd[-1]:
            return json.dumps({"status": "completed", "conclusion": "success"})
        return json.dumps({"status": "completed", "conclusion": "failure"})

    monkeypatch.setattr(greenlight, "run", fake_gh)

    # 1. Extraction rejects multi-run & mixed-action prompts and accepts unambiguous single-target prompts
    for ambiguous in (
        "Retry GitHub Actions run 53164554373 and GitHub Actions run 53239527741?",
        "Should I retry GitHub Actions run 53164554373 or rotate the credentials?",
        "Should I rotate the credentials or retry GitHub Actions run 53164554373?",
        "Retry https://github.com/cbarraford/greenlight/actions/runs/53164554373 and https://github.com/cbarraford/greenlight/actions/runs/53239527741?",
        "Retry https://github.com/cbarraford/greenlight/actions/runs/53164554373 or rotate the credentials?",
        "GitHub Actions run 53164554373 failed — retry it or rotate the credentials?",
        "GitHub Actions run 53164554373 failed — rotate the credentials or retry it?",
        "Retry GitHub Actions run 53164554373? Also rotate the credentials.",
        "Retry GitHub Actions run 53164554373 (and run 53239527741)?",
        "Retry GitHub Actions run 53164554373 (job failed; rotate credentials)?",
        "Retry GitHub Actions run 53164554373 or instead: retry GitHub Actions run 53239527741?",
        "Rotate credentials: retry GitHub Actions run 53164554373?",
        "Deploy: retry GitHub Actions run 53164554373?",
        "deploy-prod: retry GitHub Actions run 53164554373?",
        "Retry GitHub Actions run 53164554373? Retry the previous run 53239527741.",
        "Retry GitHub Actions run 53164554373? Then retry the previous run 53239527741.",
        "Retry GitHub Actions run 53164554373? The previous run was red, so retry run 53239527741 too.",
        "Retry GitHub Actions run 53164554373? The previous run was 53239527741 so retry it too.",
        "Retry GitHub Actions run 53164554373? Please deploy after running tests.",
        "gh run rerun 53164554373 and deploy",
        "Should I run gh run rerun 53164554373 or deploy?",
        "gh run rerun 53164554373 53239527741",
        "gh run rerun 53164554373 --job 987654321",
        "gh run rerun 53164554373 -R a/b -R c/d",
        "gh run rerun --job 11111 --job 22222",
    ):
        assert ping_validity.extract_ci_retry(ambiguous) is None, ambiguous

    for unambiguous, extra_row in (
        ("Should I retry GitHub Actions run 53164554373?", None),
        ("check: an agent here asked you this, and its session ended before you answered:\n\nRetry GitHub Actions run 53164554373?", None),
        ("ci-ws: agent is waiting on you: retry run 53164554373? https://github.com/cbarraford/greenlight/pull/1448", {"name": "ci-ws"}),
    ):
        got = ping_validity.extract_ci_retry(unambiguous, row=extra_row)
        assert got is not None and got.get("run_id") == "53164554373", unambiguous

    # 2. Separate fresh homes: multi-run and mixed-action @stuck:check:asked@<ts> pings survive scan
    for prompt in (
        "Retry GitHub Actions run 53164554373 and GitHub Actions run 53239527741?",
        "Should I retry GitHub Actions run 53164554373 or rotate the credentials?",
    ):
        home = make_home()
        repo = home / "check"
        sha = _init_git_repo(repo)
        wid = f"repo::{repo}"
        row = {
            "id": wid, "name": "check", "card": "check", "path": str(repo),
            "project": "cbarraford/greenlight", "forge": "github", "branch": "feat/check",
            "next": {"owner": "me", "step": "ci_green", "action": "agent waiting"},
            "mr": {"iid": 1448, "ref": "#1448", "state": "opened", "sha": sha, "pipeline": "failed",
                   "web_url": "https://github.com/cbarraford/greenlight/pull/1448"},
            "agent": {"state": "idle", "type": "claude", "asking": {"kind": "permission", "cmd": "gh run rerun 53164554373 --failed"}},
        }
        (home / "last.json").write_text(json.dumps({"rows": [row]}), encoding="utf-8")
        # Rejected prompt never falls back to stale row["agent"]["asking"]["cmd"]
        assert ping_validity.extract_ci_retry(prompt, row=row) is None
        greenlight.remember_ask(wid, prompt)
        saved_ts = greenlight.asked()[wid]["ts"]
        key = f"@stuck:check:asked@{saved_ts}"
        res = greenlight.ping(f"{prompt}\nOptions: Retry | Hold", key=key, ws=[wid], kind="agent-waiting")
        assert res and res.get("asked")
        greenlight.close_stale([row], scan_started=saved_ts + 10)
        assert key in greenlight.pinged(), prompt
        assert decisions.is_open(next(r for r in decisions.load() if r["id"] == res["asked"])), prompt
        assert greenlight.asked().get(wid, {}).get("q") == prompt, prompt
        assert not any(e.get("resolve") == key for e in greenlight.outbox_events()), prompt

    # 3. Same workspace & head: passed 53164554373 closes, then new @stuck:check:asked@<ts2> for failed 53239527741
    #    with identical Retry | Hold options creates a fresh decision bound to 53239527741 and stays open!
    home2 = make_home()
    repo2 = home2 / "check"
    sha2 = _init_git_repo(repo2)
    wid2 = f"repo::{repo2}"
    row2 = {
        "id": wid2, "name": "check", "card": "check", "path": str(repo2),
        "project": "cbarraford/greenlight", "forge": "github", "branch": "feat/check",
        "next": {"owner": "me", "step": "ci_green", "action": "agent waiting"},
        "mr": {"iid": 1448, "ref": "#1448", "state": "opened", "sha": sha2, "pipeline": "failed",
               "web_url": "https://github.com/cbarraford/greenlight/pull/1448"},
        "agent": {"state": "idle", "type": "claude"},
    }
    (home2 / "last.json").write_text(json.dumps({"rows": [row2]}), encoding="utf-8")

    q1 = "Retry GitHub Actions run 53164554373?"
    greenlight.remember_ask(wid2, q1)
    ts1 = greenlight.asked()[wid2]["ts"]
    key1 = f"@stuck:check:asked@{ts1}"
    res1 = greenlight.ping(f"{q1}\nOptions: Retry | Hold", key=key1, ws=[wid2], kind="agent-waiting")
    assert res1 and res1.get("asked")
    greenlight.close_stale([row2], scan_started=ts1 + 10)
    assert key1 not in greenlight.pinged()
    assert wid2 not in greenlight.asked()
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == res1["asked"]))

    q2 = "Retry GitHub Actions run 53239527741?"
    greenlight.remember_ask(wid2, q2)
    ts2 = ts1 + 5
    (home2 / "asked.json").write_text(json.dumps({wid2: {"q": q2, "ts": ts2}}), encoding="utf-8")
    key2 = f"@stuck:check:asked@{ts2}"
    res2 = greenlight.ping(f"{q2}\nOptions: Retry | Hold", key=key2, ws=[wid2], kind="agent-waiting")
    assert res2 and res2.get("asked") and res2["asked"] != res1["asked"]
    rec2 = next(r for r in decisions.load() if r["id"] == res2["asked"])
    assert rec2["key"] == key2 and "53239527741" in rec2["question"]

    greenlight.close_stale([row2], scan_started=ts2 + 10)
    assert key2 in greenlight.pinged()
    assert decisions.is_open(next(r for r in decisions.load() if r["id"] == res2["asked"]))
    assert greenlight.asked().get(wid2, {}).get("q") == q2
    assert not any(e.get("resolve") == key2 for e in greenlight.outbox_events())

    # Same failed run 53239527741 re-pinged with identical options still dedupes cleanly
    res2_dup = greenlight.ping(f"{q2}\nOptions: Retry | Hold", key=key2, ws=[wid2], kind="agent-waiting")
    assert res2_dup and res2_dup.get("deduped") == res2["asked"]

    # Legacy cached situation (without CI target) on a CI-retry record never collides with a non-CI Retry | Hold prompt
    q_non_ci = "Should I rotate the credentials?"
    with decisions.book() as recs:
        for r in recs:
            if r["id"] == res1["asked"]:
                r["situation"] = decisions.situation_fingerprint(
                    decisions.record(f"{q_non_ci}\nOptions: Retry | Hold", "ping", f"@stuck:check:asked@{ts2 + 10}", [wid2], "agent-waiting"),
                    ws=[wid2],
                )
    res3 = greenlight.ping(f"{q_non_ci}\nOptions: Retry | Hold", key=f"@stuck:check:asked@{ts2 + 10}", ws=[wid2], kind="agent-waiting")
    assert res3 and res3.get("asked") and res3["asked"] not in (res1["asked"], res2["asked"])

    # Prompts citing different CI runs with extra prose (declined by strict auto-close) still get distinct fingerprints
    for q_a, q_b in (
        ("Retry GitHub Actions run 12345 due to a timeout?", "Retry GitHub Actions run 67890 due to a timeout?"),
        ("Should I run gh run rerun 12345 after the timeout?", "Should I run gh run rerun 67890 after the timeout?"),
        ('Should I run gh run rerun "11111" after the timeout?', 'Should I run gh run rerun "22222" after the timeout?'),
    ):
        fp_a = decisions.situation_fingerprint(
            decisions.record(f"{q_a}\nOptions: Retry | Hold", "ping", f"@stuck:check:asked@{ts2 + 20}", [wid2], "agent-waiting"),
            ws=[wid2],
        )
        fp_b = decisions.situation_fingerprint(
            decisions.record(f"{q_b}\nOptions: Retry | Hold", "ping", f"@stuck:check:asked@{ts2 + 21}", [wid2], "agent-waiting"),
            ws=[wid2],
        )
        assert fp_a != fp_b, (q_a, q_b)
