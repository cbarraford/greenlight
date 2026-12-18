"""Tests for self-clearing notification predicates, leak fixes, fast invalidation, and LLM re-verification."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_TMP = tempfile.TemporaryDirectory(prefix="gl-test-ping-validity-")
os.environ["GREENLIGHT_HOME"] = _TMP.name

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import decisions  # noqa: E402
import greenlight  # noqa: E402
import ping_reverify  # noqa: E402
import ping_validity  # noqa: E402
import trust  # noqa: E402


def _reset_state() -> Path:
    d = Path(tempfile.mkdtemp(dir=_TMP.name))
    os.environ["GREENLIGHT_HOME"] = str(d)
    greenlight.STATE = d
    greenlight.CONFIG = d / "config.json"
    decisions.FILE = d / "decisions.jsonl"
    trust.STORE = d / "trusted.json"
    greenlight._OUTBOX_CACHE = None
    return d


def test_build_and_evaluate_row_predicates() -> None:
    d = _reset_state()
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
    pred = ping_validity.build_for_row(row)
    assert pred["ws_id"] == row["id"]
    assert pred["head_sha"] == "aaaa111122223333"
    assert pred["mr_state"] == "opened"
    assert pred["asking_kind"] == "trust"

    rec = {"ts": 1000}
    # Fail open when scan_started <= ping ts
    why, _ = ping_validity.evaluate(pred, rec, by_key={row["id"]: row}, scan_started=999)
    assert why == ""

    # Fail open on _stale_forge
    stale_row = dict(row, _stale_forge=True, mr={**row["mr"], "state": "merged"})
    why, _ = ping_validity.evaluate(pred, rec, by_key={row["id"]: stale_row}, scan_started=1001)
    assert why == ""

    # Clears on MR merged
    merged_row = dict(row, mr={**row["mr"], "state": "merged"})
    why, token = ping_validity.evaluate(pred, rec, by_key={row["id"]: merged_row}, scan_started=1001)
    assert "merged" in why and token == "merged"

    # Clears on head moved
    moved_row = dict(row, mr={**row["mr"], "sha": "bbbb444455556666"})
    why, token = ping_validity.evaluate(pred, rec, by_key={row["id"]: moved_row}, scan_started=1001)
    assert "head moved" in why and token == "head_moved"

    # Clears on threads resolved
    resolved_row = dict(row, mr={**row["mr"], "threads": 0, "threads_fingerprint": "fp-new", "todo_threads": []})
    why, _ = ping_validity.evaluate(pred, rec, by_key={row["id"]: resolved_row}, scan_started=1001)
    assert "threads resolved" in why

    # Clears when asking_kind disappears
    no_ask_row = dict(row, agent={"asking": {}})
    why, _ = ping_validity.evaluate(pred, rec, by_key={row["id"]: no_ask_row}, scan_started=1001)
    assert "trust prompt cleared" in why

    # Clears when workspace finishes (owner == "done")
    done_row = dict(row, next={"owner": "done", "step": "done", "action": "done"})
    why, token = ping_validity.evaluate(pred, rec, by_key={row["id"]: done_row}, scan_started=1001)
    assert why == "workspace finished" and token == "done"

    # Clears when local workspace directory is removed
    ws_dir.rmdir()
    why, _ = ping_validity.evaluate(pred, rec, by_key={}, scan_started=1001)
    assert why == "workspace removed"

    # Empty/invalid predicate fails open
    assert ping_validity.evaluate({}, rec, by_key={}) == ("", "")
    assert ping_validity.build_for_row(None) == {}


def test_evaluate_prefix_row_and_playbook_and_fast_paths() -> None:
    d = _reset_state()
    repo = d / "pb-repo"
    repo.mkdir()
    (repo / ".greenlight.json").write_text(json.dumps({"setup": "echo 1"}), encoding="utf-8")
    snap1 = trust.snapshot(str(repo))
    # Untrusted and unchanged -> still valid
    assert ping_validity.evaluate({"playbook_repo": snap1["repo"], "playbook_sha": snap1["sha"]}, {"ts": 100}, by_key={}) == ("", "")
    # Playbook changed -> resolves
    (repo / ".greenlight.json").write_text(json.dumps({"setup": "echo 2"}), encoding="utf-8")
    why, token = ping_validity.evaluate({"playbook_repo": snap1["repo"], "playbook_sha": snap1["sha"]}, {"ts": 100}, by_key={})
    assert why == "playbook changed" and token == "trust_gone"
    # Playbook approved -> resolves
    snap2 = trust.snapshot(str(repo))
    trust.allow(str(repo))
    why, token = ping_validity.evaluate({"playbook_repo": snap2["repo"], "playbook_sha": snap2["sha"]}, {"ts": 100}, by_key={})
    assert why == "playbook approved" and token == "trust_gone"

    # evaluate_prefix_row: done, head moved, uncertain
    row_done = {"id": "r::1", "name": "w1", "next": {"owner": "done"}, "mr": {"state": "opened", "sha": "bbb"}}
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {}, row_done) == ("workspace finished", "done")
    row_moved = {"id": "r::1", "name": "w1", "next": {"owner": "me"}, "mr": {"state": "opened", "sha": "bbbb22223333"}}
    why, token = ping_validity.evaluate_prefix_row("@rereview:r::1", {"sha": "aaaa11112222"}, row_moved)
    assert "head moved" in why and token == "head_moved"
    assert ping_validity.evaluate_prefix_row("@drift:r::1", {}, dict(row_done, _stale_forge=True)) == ("", "")

    # reconcile_workspace_fast: working=True, trust_cleared, keyless
    ws = d / "ws-work"
    ws.mkdir()
    wid = f"repo::{ws}"
    greenlight.pinged({f"@watchdog:{wid}": 100, f"@trust:{wid}": 100})
    decisions.asked("stalled", "ping", f"@watchdog:{wid}", [wid], "agent-stalled", extra={"worktree_id": wid})
    decisions.asked("trust?", "ping", f"@trust:{wid}", [wid], "trust-prompt", extra={"worktree_id": wid})
    keyless_id = decisions.asked("freeform", "ping", None, [wid], "other", extra={"worktree_id": wid})
    assert keyless_id
    cleared = ping_validity.reconcile_workspace_fast(str(ws), working=True, reason="trust_cleared")
    assert cleared >= 2
    assert f"@watchdog:{wid}" not in greenlight.pinged()
    assert f"@trust:{wid}" not in greenlight.pinged()
    assert ping_validity.local_head_sha(str(d / "does-not-exist")) == ""


def test_evaluate_automation_and_trust_allow_resolves() -> None:
    d = _reset_state()
    auto_dir = d / "auto"
    auto_dir.mkdir()
    (auto_dir / "runs.jsonl").write_text(
        json.dumps({"name": "nightly", "ts": 1000, "status": "failed"}) + "\n"
        + json.dumps({"name": "nightly", "ts": 1100, "status": "ok"}) + "\n",
        encoding="utf-8",
    )
    why, token = ping_validity.evaluate(
        {"automation": "nightly", "failed_ts": 1000},
        {"ts": 1000},
        by_key={},
        scan_started=1200,
    )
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


def test_close_stale_clears_drift_rereview_and_keyless() -> None:
    d = _reset_state()
    ws_dir = d / "ws-drift"
    ws_dir.mkdir()
    wid = f"repo::{ws_dir}"
    row_merged = {
        "id": wid,
        "name": "ws-drift",
        "path": str(ws_dir),
        "next": {"owner": "me", "step": "review", "action": "check"},
        "mr": {"iid": 7, "state": "merged", "sha": "cccc11112222"},
    }
    drift_key = f"@drift:{wid}"
    greenlight.pinged({drift_key: 1000})
    decisions.asked("drift detected", "ping", drift_key, [wid], "drift", extra={"worktree_id": wid})

    # Keyless ping with valid_while
    keyless_id = decisions.asked(
        "keyless question",
        "ping",
        None,
        [],
        "other",
        extra={"valid_while": {"ws_id": wid, "mr_state": "opened", "head_sha": "aaaa00001111"}},
    )
    assert keyless_id

    greenlight.close_stale([row_merged], scan_started=time.time() + 10)
    assert drift_key not in greenlight.pinged()
    outbox = [json.loads(line) for line in (d / "outbox.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("resolve") == drift_key for e in outbox)
    assert any(e.get("resolve_record") == keyless_id for e in outbox)


def test_reconcile_workspace_fast_on_local_head_and_working() -> None:
    d = _reset_state()
    repo = d / "ws-fast"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
    old_sha = ping_validity.local_head_sha(str(repo))
    assert old_sha

    wid = f"repo::{repo}"
    key = f"@stuck:{wid}"
    greenlight.pinged({key: 1000})
    decisions.asked(
        "agent stuck",
        "ping",
        key,
        [wid],
        "agent-stuck",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": old_sha}},
    )

    # New local commit clears immediately via reconcile_workspace_fast
    (repo / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "c2"], check=True)
    cleared = ping_validity.reconcile_workspace_fast(str(repo), working=False)
    assert cleared == 1
    assert key not in greenlight.pinged()


def test_ping_reverify_confidence_gating_and_cooldown() -> None:
    d = _reset_state()
    key = "@bughunt"
    greenlight.pinged({key: 1000})
    decisions.asked("Check ws-alpha draft PR", "ping", key, [], "bughunt-summary")
    rows = [{"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "next": {"owner": "done", "step": "done", "action": "merged"}, "mr": {"state": "merged", "sha": "1234abcd"}}]

    # Low confidence fails open (does not clear)
    calls = []
    def low_conf(state, question):
        calls.append(state)
        return {"value": True, "prob": 0.65, "reason": "maybe done"}

    assert ping_reverify.reverify_open(rows, judge_fn=low_conf, now=2000) == 0
    assert len(calls) == 1
    assert key in greenlight.pinged()

    # Cooldown prevents immediate re-call on same evidence
    assert ping_reverify.reverify_open(rows, judge_fn=low_conf, now=2100) == 0
    assert len(calls) == 1

    # After cooldown + changed evidence + high confidence -> clears!
    rows_v2 = [{"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "next": {"owner": "done", "step": "done", "action": "cleaned"}, "mr": {"state": "merged", "sha": "5678efgh"}}]
    def high_conf(state, question):
        return {"value": True, "prob": 0.95, "reason": "PR already merged"}

    assert ping_reverify.reverify_open(rows_v2, judge_fn=high_conf, now=3500) == 1
    assert key not in greenlight.pinged()
    outbox = [json.loads(line) for line in (d / "outbox.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("resolve") == key and "PR already merged" in str(e.get("why")) for e in outbox)
