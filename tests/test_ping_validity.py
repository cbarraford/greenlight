"""Tests for self-clearing notification predicates, leak fixes, fast invalidation, and LLM re-verification."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import decisions  # noqa: E402
import greenlight  # noqa: E402
import microtick  # noqa: E402
import ping_reverify  # noqa: E402
import ping_validity  # noqa: E402
import trust  # noqa: E402


@pytest.fixture()
def isolated_home(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    decisions.clear_cache()
    monkeypatch.setattr(greenlight, "_OUTBOX_CACHE", None, raising=False)
    return gl_home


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


def test_evaluate_prefix_row_and_playbook_and_fast_paths(isolated_home: Path) -> None:
    d = isolated_home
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

    # evaluate_prefix_row: done, head moved, uncertain, scan_started guard
    row_done = {"id": "r::1", "name": "w1", "next": {"owner": "done"}, "mr": {"state": "opened", "sha": "bbb"}}
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {}, row_done) == ("workspace finished", "done")
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {"ts": 900}, row_done, scan_started=1000) == ("workspace finished", "done")
    assert ping_validity.evaluate_prefix_row("@watchdog:r::1", {"ts": 1005}, row_done, scan_started=1000) == ("", "")
    row_moved = {"id": "r::1", "name": "w1", "next": {"owner": "me"}, "mr": {"state": "opened", "sha": "bbbb22223333"}}
    why, token = ping_validity.evaluate_prefix_row("@rereview:r::1", {"sha": "aaaa11112222", "ts": 900}, row_moved, scan_started=1000)
    assert "head moved" in why and token == "head_moved"
    assert ping_validity.evaluate_prefix_row("@drift:r::1", {}, dict(row_done, _stale_forge=True)) == ("", "")

    # reconcile_workspace_fast: working=True clears @watchdog, @trust (with asking_kind), and asking_kind keyless pings,
    # NOT normal decision pings or arbitrary keyless pings
    ws = d / "ws-work"
    ws.mkdir()
    wid = f"repo::{ws}"
    greenlight.pinged({f"@watchdog:{wid}": 100, f"@trust:{wid}": 100, wid: 100})
    decisions.asked("stalled", "ping", f"@watchdog:{wid}", [wid], "agent-stalled", extra={"worktree_id": wid})
    decisions.asked("trust?", "ping", f"@trust:{wid}", [wid], "trust-prompt",
                    extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "asking_kind": "trust"}})
    decisions.asked("merge it?", "ping", wid, [wid], "merge", extra={"worktree_id": wid})
    keyless_id = decisions.asked("freeform", "ping", None, [wid], "other", extra={"worktree_id": wid})
    asking_id = decisions.asked("allow?", "ping", None, [wid], "agent-asking",
                                extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "asking_kind": "permission"}})
    assert keyless_id
    assert asking_id
    cleared = ping_validity.reconcile_workspace_fast(str(ws), working=True)
    assert cleared == 3
    assert f"@watchdog:{wid}" not in greenlight.pinged()
    assert f"@trust:{wid}" not in greenlight.pinged()
    assert wid in greenlight.pinged()  # normal decision ping must NOT be cleared by working=True
    open_ids = {r["id"] for r in decisions.load() if decisions.is_open(r)}
    assert keyless_id in open_ids  # arbitrary keyless ping must NOT be cleared by working=True
    assert asking_id not in open_ids  # asking_kind keyless ping IS cleared
    assert ping_validity.local_head_sha(str(d / "does-not-exist")) == ""


def test_evaluate_automation_and_trust_allow_resolves(isolated_home: Path) -> None:
    d = isolated_home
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


def test_close_stale_clears_drift_rereview_and_keyless(isolated_home: Path) -> None:
    d = isolated_home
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


def test_reconcile_workspace_fast_on_local_head_and_working(isolated_home: Path) -> None:
    d = isolated_home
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
    pub_key = f"{wid}:publish@1"
    greenlight.pinged({key: 1000, pub_key: 1000})
    decisions.asked(
        "agent stuck",
        "ping",
        key,
        [wid],
        "agent-stuck",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": "remote0000", "local_head_sha": old_sha}},
    )
    decisions.asked(
        "push branch?",
        "ping",
        pub_key,
        [wid],
        "publish",
        extra={"worktree_id": wid, "valid_while": {"ws_id": wid, "head_sha": "remote0000", "local_head_sha": old_sha}},
    )

    # Unpushed commit (local HEAD != remote head_sha, but == local_head_sha) must NOT clear
    assert ping_validity.reconcile_workspace_fast(str(repo), working=False) == 0
    assert key in greenlight.pinged() and pub_key in greenlight.pinged()

    # New local commit clears @stuck (local_head_sha moved), but NEVER clears :publish@
    (repo / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "c2"], check=True)
    cleared = ping_validity.reconcile_workspace_fast(str(repo), working=False)
    assert cleared == 1
    assert key not in greenlight.pinged()
    assert pub_key in greenlight.pinged()


def test_ping_reverify_confidence_gating_and_cooldown(isolated_home: Path) -> None:
    d = isolated_home
    key = "@bughunt"
    greenlight.pinged({key: 1000})
    decisions.asked("Check ws-alpha draft PR", "ping", key, [], "bughunt-summary")
    # Pre-existing unchanged row must NOT trigger LLM call
    unchanged_rows = [{"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "next": {"owner": "done", "step": "done", "action": "merged"}, "mr": {"state": "merged", "sha": "1234abcd"}}]
    calls = []
    def low_conf(state, question):
        calls.append(state)
        return {"value": True, "prob": 0.65, "reason": "maybe done"}

    assert ping_reverify.reverify_open(unchanged_rows, judge_fn=low_conf, now=2000) == 0
    assert len(calls) == 0

    # Word-boundary check: workspace named "main" must not match "maintain"
    decisions.asked("Please maintain the docs", "ping", "@task:1", [], "task-due")
    greenlight.pinged({key: 1000, "@task:1": 1000})
    main_row = [{"id": "repo::/tmp/main", "name": "main", "changed": ["owner"], "next": {"owner": "done"}, "mr": {"state": "merged"}}]
    assert ping_reverify.reverify_open(main_row, judge_fn=low_conf, now=2000) == 0
    assert len(calls) == 0

    # Post-ping changed row triggers check; low confidence fails open
    rows = [{"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "changed": ["owner"], "next": {"owner": "done", "step": "done", "action": "merged"}, "mr": {"state": "merged", "sha": "1234abcd"}}]
    assert ping_reverify.reverify_open(rows, judge_fn=low_conf, now=2000) == 0
    assert len(calls) == 1
    assert key in greenlight.pinged()

    # Cooldown prevents immediate re-call on same evidence
    assert ping_reverify.reverify_open(rows, judge_fn=low_conf, now=2100) == 0
    assert len(calls) == 1

    # After cooldown + changed evidence + high confidence -> clears and prunes cache!
    rows_v2 = [{"id": "repo::/tmp/ws-alpha", "name": "ws-alpha", "changed": ["action"], "next": {"owner": "done", "step": "done", "action": "cleaned"}, "mr": {"state": "merged", "sha": "5678efgh"}}]
    def high_conf(state, question):
        return {"value": True, "prob": 0.95, "reason": "PR already merged"}

    assert ping_reverify.reverify_open(rows_v2, judge_fn=high_conf, now=3500) == 1
    assert key not in greenlight.pinged()
    outbox = [json.loads(line) for line in (d / "outbox.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("resolve") == key and "PR already merged" in str(e.get("why")) for e in outbox)
    assert not ping_reverify._load_cache()


def test_scoped_predicates_skipped_auto_partial_scan_and_reopen(isolated_home: Path) -> None:
    d = isolated_home
    ws_a = d / "ws-a"
    ws_b = d / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    row_a = {
        "id": f"repo::{ws_a}",
        "name": "ws-a",
        "path": str(ws_a),
        "next": {"owner": "me", "step": "signoff", "action": "sign off"},
        "mr": {"iid": 1, "state": "opened", "sha": "1111", "threads": 2, "threads_fingerprint": "fp1"},
        "agent": {"asking": {"kind": "trust"}},
    }
    # Scoped build_for_row: unrelated keep-draft ping must NOT capture threads, asking_kind, or head_sha
    pred_draft = ping_validity.build_for_row(row_a, kind="keep-draft", key=row_a["id"])
    assert "head_sha" not in pred_draft
    assert "threads_fingerprint" not in pred_draft
    assert "asking_kind" not in pred_draft
    # Scoped build_for_row: threads ping captures threads; agent-asking captures asking_kind
    pred_threads = ping_validity.build_for_row(row_a, kind="threads", key=row_a["id"])
    assert pred_threads.get("threads_fingerprint") == "fp1" and "asking_kind" not in pred_threads
    pred_ask = ping_validity.build_for_row(row_a, kind="agent-asking", key=row_a["id"])
    assert pred_ask.get("asking_kind") == "trust" and "threads_fingerprint" not in pred_ask

    # Skipped automation run must NOT clear @auto-fail
    auto_dir = d / "auto"
    auto_dir.mkdir()
    (auto_dir / "runs.jsonl").write_text(
        json.dumps({"name": "job1", "ts": 1000, "status": "failed"}) + "\n"
        + json.dumps({"name": "job1", "ts": 1100, "status": "skipped"}) + "\n",
        encoding="utf-8",
    )
    assert ping_validity.evaluate({"automation": "job1", "failed_ts": 1000}, {"ts": 1000}, by_key={}, scan_started=1200) == ("", "")

    # Partial scan (scanned_ids={ws_a}) must NOT clear ws_b's ping even if ws_b's cached row looks merged
    wid_b = f"repo::{ws_b}"
    row_b_stale = {"id": wid_b, "name": "ws-b", "path": str(ws_b), "next": {"owner": "done"}, "mr": {"state": "merged", "sha": "2222"}}
    drift_b = f"@drift:{wid_b}"
    greenlight.pinged({drift_b: 900})
    decisions.asked("drift b", "ping", drift_b, [wid_b], "drift", extra={"worktree_id": wid_b})
    keyless_b = decisions.asked("keyless b", "ping", None, [], "other", extra={"valid_while": {"ws_id": wid_b, "mr_state": "opened"}})
    greenlight.close_stale([row_a, row_b_stale], scan_started=time.time() + 10, scanned_ids={row_a["id"]})
    assert drift_b in greenlight.pinged()
    assert any(r["id"] == keyless_b and decisions.is_open(r) for r in decisions.load())

    # decisions.reopen() reopens an auto-cleared record so deliver() accepts the answer
    rid = decisions.asked("Keep draft?\nOptions: yes | no", "ping", f"repo::{ws_a}", [row_a["id"]], "keep-draft",
                          extra={"valid_while": {"ws_id": row_a["id"], "mr_state": "opened"}})
    assert rid
    assert ping_validity.resolve_keyless_record(rid, "MR/PR merged", "merged", "keep-draft", row_a["id"], via="predicate")
    msg = '(Replying to your question: "Keep draft?")\nyes'
    assert decisions.deliver(msg)["did"] == "stale"
    reopened = decisions.reopen("Keep draft?\nOptions: yes | no", key=f"repo::{ws_a}", ping=True, decision_id=rid)
    assert reopened is not None and reopened["closed"] is None and "valid_while" not in reopened
    # Reopened record is not immediately re-cleared by predicates or microtick
    assert ping_validity.evaluate({"ws_id": row_a["id"], "mr_state": "opened"}, reopened, by_key={row_a["id"]: row_b_stale}) == ("", "")
    microtick._reconcile_active_pings({str(ws_a): row_a}, [str(ws_a)], [])
    assert decisions.deliver(msg)["did"] != "stale"

    # decisions.reopen() never wildcard-matches when decision_id is None and text is empty
    rid_chat = decisions.asked("Unrelated chat?\nOptions: a | b", "chat", None, [], "other")
    assert rid_chat
    assert ping_validity.resolve_keyless_record(rid_chat, "stale", "stale", "other", None, via="predicate")
    assert decisions.reopen("", key=None, ping=True, decision_id=None) is None
    assert decisions.reopen("   ", key=None, ping=False, decision_id=None) is None
    assert any(r["id"] == rid_chat and r.get("closed") == "resolved: stale" for r in decisions.load())

    # _automation_succeeded_after skips trailing 'skipped' runs to see an earlier 'ok'
    runs_path = d / "auto" / "runs.jsonl"
    runs_path.parent.mkdir(parents=True, exist_ok=True)
    runs_path.write_text(
        "\n".join([
            json.dumps({"name": "nightly", "ts": 1000, "status": "failed"}),
            json.dumps({"name": "nightly", "ts": 1100, "status": "ok"}),
            json.dumps({"name": "nightly", "ts": 1200, "status": "skipped"}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert ping_validity._automation_succeeded_after("nightly", 1000) is True

    # ws_name-only predicate respects scanned_ids during partial scans
    why_partial, _ = ping_validity.evaluate(
        {"ws_name": "ws-b", "mr_state": "opened"},
        {"id": "rec-ws-name", "ts": 900},
        by_key={"ws-b": row_b_stale, wid_b: row_b_stale},
        scan_started=time.time() + 10,
        scanned_ids={row_a["id"]},
    )
    assert why_partial == ""

    # reconcile_workspace_fast does not double-resolve duplicate records sharing the same key
    dup_key = f"repo::{ws_a}"
    greenlight.pinged({dup_key: 900})
    open_pings = greenlight.pinged()
    dup_recs = [
        {"id": "dup1", "key": dup_key, "kind": "agent-stuck", "worktree_id": row_a["id"], "valid_while": {"ws_id": row_a["id"], "asking_kind": "permission"}},
        {"id": "dup2", "key": dup_key, "kind": "agent-stuck", "worktree_id": row_a["id"], "valid_while": {"ws_id": row_a["id"], "asking_kind": "permission"}},
    ]
    assert ping_validity.reconcile_workspace_fast(str(ws_a), working=True, open_recs=dup_recs, open_pings=open_pings) == 1

    # ping_reverify hyphenated workspace boundary does not false-match sibling prefixes/suffixes
    ev_hyphen = ping_reverify._gather_evidence(
        {"id": "r-h", "ts": 1000, "question": "Check ws-a-2 and fix-ws-a status"},
        [{"name": "ws-a", "changed": True, "next": {"owner": "done"}, "mr": {}}],
        [],
    )
    assert ev_hyphen == {}
