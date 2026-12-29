"""Tests for #647: Defaults with a deadline ('I'll do X at 16:00 unless you say otherwise')."""
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import asks
import autonomy
import dash
import decisions
import greenlight
import orchestrate
import ws_state
from conftest import SCRIPTS

AUTONOMY_SCRIPT = SCRIPTS / "autonomy.py"


@pytest.fixture()
def dl_env(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    monkeypatch.setattr(autonomy, "MEMORY", gl_home / "MEMORY.md")
    monkeypatch.setattr(greenlight, "CONFIG", {})
    return gl_home


def _cli(*args):
    return subprocess.run([sys.executable, str(AUTONOMY_SCRIPT), *args], capture_output=True, text=True, env=dict(os.environ))


def _outbox(home: Path):
    f = home / "outbox.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()] if f.exists() else []


def _write_scan(home: Path, rows: list[dict], ts: int | None = None):
    (home / "last.json").write_text(json.dumps({"ts": int(time.time()) if ts is None else ts, "rows": rows}))


def _row(wid=None, name="ws-1", path="/tmp/ws-1", project="acme/web", step="ready", owner="me",
         sha="abc1234", goal="Ship feature", draft=True, cmd=None, card=None):
    return {
        "id": wid or path, "name": name, "path": path, "project": project, "forge": "github", "branch": "feat-1",
        "goal": goal, "card": card or name,
        "mr": {"iid": 7, "ref": "#7", "state": "open", "draft": draft, "sha": sha, "role": "author",
               "web_url": f"https://github.com/{project}/pull/7"},
        "next": {"step": step, "owner": owner, "action": "mark ready", "cmd": cmd},
        "agent": {"type": "claude", "state": "done"},
    }


def test_excluded_kinds_can_never_be_opted_in(dl_env):
    # Every gate, delete, stop, reset, merge, trust, or NEVER_AUTO kind is rejected by CLI and settings()
    excluded = [
        "signoff", "merge-held", "goal", "asked", "delete-workspace",
        "cleanup", "merge", "trust", "trust-prompt", "stop-agent", "reset-branch",
    ]
    for kind in excluded:
        assert not autonomy.deadline_eligible(kind), f"{kind} must not be eligible"
        res = _cli("set", "--deadline", kind, "on")
        assert res.returncode != 0, f"CLI must reject --deadline {kind} on (stdout={res.stdout!r})"
        assert "cannot be opted in" in res.stderr

    # Even if hand-edited into autonomy.json, settings() strips excluded kinds and ping() never attaches a deadline
    autonomy.save_settings({"deadline": [*excluded, "keep-draft"], "round_times": ["16:00"], "round_tz": "UTC"})
    s = autonomy.settings()
    assert s["deadline"] == ["keep-draft"], s

    for kind, opts in [
        ("signoff", "approve | leave it"),
        ("merge-held", "merge now | keep waiting"),
        ("delete-workspace", "delete | keep"),
        ("goal", "set a goal | leave it"),
        ("asked", "proceed | leave it"),
    ]:
        greenlight.ping(f"ws-1: {kind} check?\nOptions: {opts}", key=f"k-{kind}", ws=[], kind=kind, dedupe=False)
        rec = decisions.load()[-1]
        assert "deadline" not in rec, f"{kind} must never get a deadline: {rec}"


def test_destructive_or_gate_first_options_never_get_deadline(dl_env):
    # Opt in reversible kinds, then verify dangerous first options never become deadline defaults
    assert _cli("set", "--deadline", "keep-draft", "on", "--deadline", "agent-stuck", "on",
                "--round-times", "16:00", "--tz", "UTC").returncode == 0
    bad_cases = [
        ("keep-draft", "Merge PR #7?\nOptions: merge now | keep waiting"),
        ("keep-draft", "Delete workspace?\nOptions: delete workspace | keep"),
        ("agent-stuck", "Stop the agent?\nOptions: stop agent | leave it"),
        ("agent-stuck", "Reset the branch?\nOptions: reset --hard | leave it"),
        ("agent-stuck", "Reset the branch onto main?\nOptions: yes | no"),
        ("agent-stuck", "Approve deploy to prod?\nOptions: approve | hold"),
    ]
    for i, (kind, text) in enumerate(bad_cases):
        greenlight.ping(text, key=f"bad-{i}", ws=[], kind=kind, dedupe=False)
        rec = decisions.load()[-1]
        assert "deadline" not in rec, f"unsafe option got deadline: {text!r} -> {rec}"

    # Composed acts: pushes, overrides, accept, park, and risky_say are all rejected
    assert not autonomy.deadline_option_allowed("Run tests", "Stuck", first_act={"id": "tell", "label": "Run tests", "pushes": True})
    assert not autonomy.deadline_option_allowed("Accept it as is", "Verify failed", first_act={"id": "accept", "label": "Accept it as is"})
    assert not autonomy.deadline_option_allowed("Park it", "Stuck", first_act={"id": "park", "label": "Park it"})
    assert not autonomy.deadline_option_allowed("Fix branch", "Stuck", first_act={"id": "tell", "label": "Fix branch", "say": "run git reset --hard HEAD~1"})
    assert autonomy.deadline_option_allowed("Run tests", "Stuck", first_act={"id": "tell", "label": "Run tests", "say": "run pytest and report"})


def test_next_round_at_and_round_times_cli(dl_env):
    # Round times CLI validation and timezone handling
    bad = _cli("set", "--round-times", "25:00")
    assert bad.returncode != 0
    bad_tz = _cli("set", "--tz", "Mars/Olympus")
    assert bad_tz.returncode != 0

    ok = _cli("set", "--round-times", "16:00, 08:30", "--tz", "UTC")
    assert ok.returncode == 0
    data = json.loads(ok.stdout)
    assert data["round_times"] == ["08:30", "16:00"]
    assert data["round_tz"] == "UTC"

    t_morning = datetime.datetime(2026, 12, 16, 10, 0, tzinfo=datetime.UTC).timestamp()
    at, label = autonomy.next_round_at(now=t_morning)
    assert label == "16:00"
    assert at == int(datetime.datetime(2026, 12, 16, 16, 0, tzinfo=datetime.UTC).timestamp())

    # At exact round time 16:00, next round is tomorrow 08:30
    t_exact = datetime.datetime(2026, 12, 16, 16, 0, tzinfo=datetime.UTC).timestamp()
    at2, label2 = autonomy.next_round_at(now=t_exact)
    assert label2 == "08:30"
    assert at2 == int(datetime.datetime(2026, 12, 17, 8, 30, tzinfo=datetime.UTC).timestamp())

    # Turning rounds off disables deadlines
    off = _cli("set", "--round-times", "off")
    assert off.returncode == 0
    assert json.loads(off.stdout)["round_times"] == []
    assert autonomy.next_round_at(now=t_morning) is None


def test_deadline_notice_becomes_desk_item_and_runs_at_round(dl_env, monkeypatch):
    # Opt in keep-draft; set a single round time at 16:00 UTC
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(cmd=["gh", "pr", "ready", "7"])
    _write_scan(dl_env, [r])

    called: list[str] = []
    monkeypatch.setattr(dash, "tree_ready", lambda path: (called.append(path), {"op": "ready", "path": path, "ok": True})[1])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    sent = greenlight.ping("ws-1: PR #7 is ready.\nOptions: mark ready | keep draft", key="ws-1", ws=["ws-1"], kind="keep-draft")
    assert sent and sent.get("asked")

    rec = decisions.load()[-1]
    ev = _outbox(dl_env)[-1]
    assert ev["delivery"] == "desk", "deadline notice must be delivered as a desk item"
    assert rec["deadline"]["label"] == "16:00"
    assert rec["deadline"]["choice"] == "mark ready"
    assert ev["deadline"] == rec["deadline"]
    assert decisions.is_open(rec), "notice must remain open before the deadline"

    dl_at = rec["deadline"]["at"]

    # Before the deadline: run_answers does NOT fire it
    assert asks.run_answers([r], now=dl_at - 30) == []
    assert called == []
    assert decisions.is_open(decisions.load()[-1])

    # At the deadline: carried out through asks.run_answers, recorded with answer_via='deadline'
    done = asks.run_answers([r], now=dl_at)
    assert done == ["ws-1: mark ready (deadline)"], done
    assert called == ["/tmp/ws-1"]

    after = decisions.load()[-1]
    assert after["answer"] == "mark ready"
    assert after["answer_via"] == "deadline"
    assert after["choice"] == 0
    assert after["did"] == "done"

    # Audit log and outbox reflect the deadline act
    aud = [e for e in autonomy.audit_log() if e.get("act") == "deadline"]
    assert len(aud) == 1 and aud[0]["record"] == after["id"] and aud[0]["choice"] == "mark ready"
    last_ev = _outbox(dl_env)[-1]
    assert last_ev["auto"]["via"] == "deadline" and last_ev["auto"]["id"] == aud[0]["id"] and last_ev["delivery"] == "desk"

    # Re-running run_answers does not execute it a second time
    assert asks.run_answers([r], now=dl_at + 60) == []
    assert called == ["/tmp/ws-1"]


def test_user_answer_before_deadline_wins(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(cmd=["gh", "pr", "ready", "7"])
    _write_scan(dl_env, [r])

    called: list[str] = []
    monkeypatch.setattr(dash, "tree_ready", lambda path: (called.append(path), {"op": "ready", "path": path, "ok": True})[1])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    greenlight.ping("ws-1: PR #7 is ready.\nOptions: mark ready | keep draft", key="ws-1", ws=["ws-1"], kind="keep-draft")
    rec = decisions.load()[-1]
    dl_at = rec["deadline"]["at"]

    # User picks the second option before the deadline
    reply = f'(Replying to your question: "{rec["question"]}")\nkeep draft'
    res = decisions.deliver(reply)
    assert res["did"] == "chief"

    answered = decisions.load()[-1]
    assert answered["answer"] == "keep draft"
    assert answered["answer_via"] == "inbox"
    assert answered["choice"] == 1

    # Round time arrives: user's answer wins; deadline does NOT fire
    assert asks.run_answers([r], now=dl_at + 10) == []
    assert called == []
    final = decisions.load()[-1]
    assert final["answer"] == "keep draft" and final["answer_via"] == "inbox"
    assert not [e for e in autonomy.audit_log() if e.get("act") == "deadline"]


def test_composed_fullsend_deadline_runs_through_asks_run_answers(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "agent-stuck", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(step="ci_green", owner="me", draft=False)
    _write_scan(dl_env, [r])

    ran: list[tuple] = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: (ran.append((name, prompt, kw)), {"ok": True})[1])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    # Record a composed question with a deadline whose first act is 'tell'
    dl_at = int(time.time()) + 600
    acts = [
        {"id": "tell", "label": "Fix flaky import", "does": "Runs pytest after fixing the import.", "say": "Fix the import error and run pytest."},
        {"id": "leave", "label": "Leave it", "does": "Nothing happens."},
    ]
    rid = decisions.asked(
        "ws-1: CI failed on import error. Fix it?\nOptions: Fix flaky import | Leave it",
        "ping", "ws-1", ["ws-1"], "agent-stuck",
        extra={"options": ["dispatch again", "leave it"], "shown": ["Fix flaky import", "Leave it"], "acts": acts,
               "raw": "ws-1: CI failed", "deadline": {"at": dl_at, "label": "16:00", "choice": "Fix flaky import"}},
    )

    done = asks.run_answers([r], now=dl_at)
    assert done == ["ws-1: Fix flaky import (deadline)"], done
    assert len(ran) == 1 and ran[0][0] == "ws-1" and "Fix the import error" in ran[0][1]

    rec = next(x for x in decisions.load() if x["id"] == rid)
    assert rec["answer_via"] == "deadline" and rec["picked"] == 0 and rec["did"] == "done"


def test_agent_stuck_deadline_feeds_orchestrate_fork(dl_env):
    assert _cli("set", "--deadline", "agent-stuck", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(step="ci_green", owner="agent", draft=False)
    _write_scan(dl_env, [r])

    ping_key = "@stuck:ws-1:ci_green@abc1234"
    greenlight.ping("ws-1: stalled on ci_green.\nOptions: dispatch again | leave it", key=ping_key, ws=["ws-1"], kind="agent-stuck")
    rec = decisions.load()[-1]
    dl_at = rec["deadline"]["at"]

    done = asks.run_answers([r], now=dl_at)
    assert done == ["ws-1: dispatch again (deadline)"], done

    card = {"dispatches": [], "forks": {"ci_green@abc1234": {"choice": orchestrate.FORK[-1], "done": True, "ping_key": ping_key, "ts": rec["ts"] - 1}}}
    plan, consumed, _ = orchestrate._plan_agent_fork(r, card, r["next"], "ci_green@abc1234", "stalled", True, decisions.load(), 0, None)
    assert consumed and plan["verdict"]["provider"] == "deadline" and plan["verdict"]["choice"] == orchestrate.FORK[0]


def test_deadline_undo_within_24h_reopens_and_expires_after_24h(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(cmd=["gh", "pr", "ready", "7"])
    _write_scan(dl_env, [r])
    monkeypatch.setattr(dash, "tree_ready", lambda path: {"op": "ready", "path": path, "ok": True})
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    greenlight.ping("ws-1: PR #7 is ready.\nOptions: mark ready | keep draft", key="ws-1", ws=["ws-1"], kind="keep-draft")
    dl_at = decisions.load()[-1]["deadline"]["at"]
    asks.run_answers([r], now=dl_at)

    aud = [e for e in autonomy.audit_log() if e.get("act") == "deadline"][0]
    aid = aud["id"]

    # Past 24 h: undo is refused
    with pytest.raises(SystemExit) as exc:
        autonomy.undo(aid, now=aud["ts"] + 24 * 3600 + 1)
    assert "24h" in str(exc.value)

    # Within 24 h: undo re-opens the question with no new deadline
    res = autonomy.undo(aid, now=aud["ts"] + 3600)
    assert res.get("undone") and res.get("reasked_record")

    recs = decisions.load()
    reasked = next(x for x in recs if x["id"] == res["reasked_record"])
    assert decisions.is_open(reasked)
    assert reasked["key"] == f"@undo:{aid}"
    assert "deadline" not in reasked, "re-opened undo question must not carry a deadline"
    orig = next(x for x in recs if x["id"] == aud["record"])
    assert orig.get("undone") is True


def test_deadline_gets_24h_outcome_and_undone_gets_none(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r1 = _row(name="ws-1", path="/tmp/ws-1", step="ready", owner="me", cmd=["gh", "pr", "ready", "7"])
    r2 = _row(name="ws-2", path="/tmp/ws-2", step="ready", owner="me", cmd=["gh", "pr", "ready", "8"])
    _write_scan(dl_env, [r1, r2])
    monkeypatch.setattr(dash, "tree_ready", lambda path: {"op": "ready", "path": path, "ok": True})
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    greenlight.ping("ws-1: PR #7 is ready.\nOptions: mark ready | keep draft", key="ws-1", ws=["ws-1"], kind="keep-draft")
    greenlight.ping("ws-2: PR #8 is ready.\nOptions: mark ready | keep draft", key="ws-2", ws=["ws-2"], kind="keep-draft")
    dl_at = decisions.load()[-1]["deadline"]["at"]
    asks.run_answers([r1, r2], now=dl_at)

    # Undo ws-2 within 24 h: undone deadline must get NO outcome
    aud_by_ws = {e["ws"][0]: e for e in autonomy.audit_log() if e.get("act") == "deadline"}
    autonomy.undo(aud_by_ws["ws-2"]["id"], now=aud_by_ws["ws-2"]["ts"] + 60)

    settled1 = next(x for x in decisions.load() if x["id"] == aud_by_ws["ws-1"]["record"])
    t0 = max(settled1["answered"], settled1.get("did_at") or 0)
    # Simulate 24 h later: ws-1 moved on to merge step
    moved_rows = [_row(name="ws-1", path="/tmp/ws-1", step="merge", owner="greenlight", draft=False),
                  _row(name="ws-2", path="/tmp/ws-2", step="merge", owner="greenlight", draft=False)]
    _write_scan(dl_env, moved_rows, ts=t0 + 24 * 3600 + 10)

    recorded = decisions.record_outcomes(now=t0 + 24 * 3600 + 10)
    assert len(recorded) == 1 and recorded[0]["id"] == settled1["id"] and recorded[0]["outcome"] == "advanced"

    # Copied onto autonomy.jsonl for ws-1; ws-2 (undone) has no outcome
    aud_after = {e["id"]: e for e in autonomy.audit_log() if e.get("act") == "deadline"}
    assert aud_after[aud_by_ws["ws-1"]["id"]]["outcome"] == "advanced"
    assert aud_after[aud_by_ws["ws-1"]["id"]]["outcome_at"] is not None
    assert "outcome" not in aud_after[aud_by_ws["ws-2"]["id"]]


def test_revoked_consent_or_stale_head_does_not_fire_deadline(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r1 = _row(name="ws-1", path="/tmp/ws-1", sha="sha1", cmd=["gh", "pr", "ready", "7"])
    r2 = _row(name="ws-2", path="/tmp/ws-2", sha="sha2", cmd=["gh", "pr", "ready", "8"])
    _write_scan(dl_env, [r1, r2])

    called: list[str] = []
    monkeypatch.setattr(dash, "tree_ready", lambda path: (called.append(path), {"op": "ready", "path": path, "ok": True})[1])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    greenlight.ping("ws-1: ready?\nOptions: mark ready | keep draft", key="ws-1", ws=["ws-1"], kind="keep-draft")
    greenlight.ping("ws-2: ready?\nOptions: mark ready | keep draft", key="ws-2", ws=["ws-2"], kind="keep-draft")
    dl_at = decisions.load()[-1]["deadline"]["at"]

    # ws-2's PR head moved before deadline -> stale, closed without executing
    r2_moved = _row(name="ws-2", path="/tmp/ws-2", sha="sha2-new", cmd=["gh", "pr", "ready", "8"])
    # User also revokes consent for keep-draft before deadline
    assert _cli("set", "--deadline", "keep-draft", "off").returncode == 0
    assert asks.run_answers([r1, r2_moved], now=dl_at) == []
    assert called == []

    # Re-enable consent: ws-2 is stale (head moved) so it closes as stale, while ws-1 fires
    assert _cli("set", "--deadline", "keep-draft", "on").returncode == 0
    done = asks.run_answers([r1, r2_moved], now=dl_at)
    assert done == ["ws-1: mark ready (deadline)"]
    assert called == ["/tmp/ws-1"]
    rec2 = next(x for x in decisions.load() if x.get("worktree_id") == "/tmp/ws-2")
    assert rec2["answer"] is None and "stale" in (rec2["closed"] or "")


def test_settings_report_includes_deadline_fields(dl_env):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "08:30,16:00", "--tz", "UTC").returncode == 0
    res = _cli("settings", "--json")
    assert res.returncode == 0
    rep = json.loads(res.stdout)
    assert rep["deadline"] == ["keep-draft"]
    assert rep["round_times"] == ["08:30", "16:00"]
    assert rep["round_tz"] == "UTC"
    by_kind = {k["kind"]: k for k in rep["deadline_kinds"]}
    assert by_kind["keep-draft"] == {"kind": "keep-draft", "eligible": True, "opted": True}
    assert by_kind["milestone"] == {"kind": "milestone", "eligible": True, "opted": False}
    assert by_kind["signoff"] == {"kind": "signoff", "eligible": False, "opted": False}
    assert by_kind["merge-held"] == {"kind": "merge-held", "eligible": False, "opted": False}
    assert by_kind["delete-workspace"] == {"kind": "delete-workspace", "eligible": False, "opted": False}


def test_milestone_noop_and_error_deadline_paths_and_log(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "milestone", "on", "--deadline", "keep-draft", "on",
                "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r_ms = _row(name="ws-ms", path="/tmp/ws-ms", step="milestone", owner="me", cmd=["gh", "pr", "edit", "7", "--milestone", "Release-1"])
    r_noop = _row(name="ws-noop", path="/tmp/ws-noop", step="ready", owner="me", cmd=["gh", "pr", "ready", "8"])
    r_err = _row(name="ws-err", path="/tmp/ws-err", step="ready", owner="me", cmd=["gh", "pr", "ready", "9"])
    _write_scan(dl_env, [r_ms, r_noop, r_err])

    ran_cmds: list = []
    monkeypatch.setattr(greenlight, "run", lambda cmd, **kw: ran_cmds.append(cmd))
    monkeypatch.setattr(dash, "tree_ready", lambda path: {"op": "ready", "path": path, "error": "forge 500"})
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    greenlight.ping("ws-ms: milestone?\nOptions: use latest release | choose another", key="ws-ms", ws=["ws-ms"], kind="milestone")
    greenlight.ping("ws-noop: keep draft?\nOptions: keep draft | mark ready", key="ws-noop", ws=["ws-noop"], kind="keep-draft")
    greenlight.ping("ws-err: ready?\nOptions: mark ready | keep draft", key="ws-err", ws=["ws-err"], kind="keep-draft")
    dl_at = decisions.load()[-1]["deadline"]["at"]

    done = asks.run_answers([r_ms, r_noop, r_err], now=dl_at)
    assert "ws-ms: use latest release (deadline)" in done
    assert "ws-noop: keep draft (deadline)" in done
    assert any("deadline failed on ws-err" in d for d in done), done
    assert ran_cmds == [["gh", "pr", "edit", "7", "--milestone", "Release-1"]]

    recs = {r["workspace"]: r for r in decisions.load() if r.get("answer_via") == "deadline"}
    assert recs["ws-ms"]["did"] == "done" and recs["ws-noop"]["did"] == "done" and recs["ws-err"]["did"] == "failed"
    assert any(r.get("workspace") == "ws-err" and decisions.is_open(r) and "couldn't do" in r["question"] for r in decisions.load())

    # CLI log prints deadline entries cleanly
    log_out = _cli("log")
    assert log_out.returncode == 0 and "deadline milestone: use latest release" in log_out.stdout


def test_tree_ready_exception_marks_failed_says_back_and_continues(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r1 = _row(name="ws-boom", path="/tmp/ws-boom", step="ready", owner="me", cmd=["gh", "pr", "ready", "1"])
    r2 = _row(name="ws-ok", path="/tmp/ws-ok", step="ready", owner="me", cmd=["gh", "pr", "ready", "2"])
    _write_scan(dl_env, [r1, r2])

    def _boom_then_ok(path):
        if path == "/tmp/ws-boom":
            raise RuntimeError("gh timeout")
        return {"op": "ready", "path": path, "ok": True}

    monkeypatch.setattr(dash, "tree_ready", _boom_then_ok)
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    greenlight.ping("ws-boom: ready?\nOptions: mark ready | keep draft", key="ws-boom", ws=["ws-boom"], kind="keep-draft")
    greenlight.ping("ws-ok: ready?\nOptions: mark ready | keep draft", key="ws-ok", ws=["ws-ok"], kind="keep-draft")
    dl_at = decisions.load()[-1]["deadline"]["at"]

    done = asks.run_answers([r1, r2], now=dl_at)
    assert any("deadline failed on ws-boom: gh timeout" in d for d in done), done
    assert "ws-ok: mark ready (deadline)" in done, done

    recs = decisions.load()
    failed = next(r for r in recs if r.get("workspace") == "ws-boom" and r.get("answer_via") == "deadline")
    assert failed["did"] == "failed"
    # _say_back re-asked the failed workspace and preserved its options for plain records
    reasked = [r for r in recs if r.get("workspace") == "ws-boom" and decisions.is_open(r)]
    assert len(reasked) == 1 and "couldn't do" in reasked[0]["question"]
    assert reasked[0]["options"] == ["mark ready", "keep draft"]


def test_crash_recovery_runs_settled_plain_deadline_and_recovers_outbox(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(name="ws-crash", path="/tmp/ws-crash", step="ready", owner="me", cmd=["gh", "pr", "ready", "7"])
    _write_scan(dl_env, [r])

    called: list[str] = []
    monkeypatch.setattr(dash, "tree_ready", lambda path: (called.append(path), {"op": "ready", "path": path, "ok": True})[1])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    greenlight.ping("ws-crash: ready?\nOptions: mark ready | keep draft", key="ws-crash", ws=["ws-crash"], kind="keep-draft")
    rec = decisions.load()[-1]
    dl_at = rec["deadline"]["at"]

    # Simulate crash right after fire_deadlines settled record & audit, before outbox and plain execution ran
    with decisions.book() as book:
        mine = next(x for x in book if x["id"] == rec["id"])
        decisions.settle(mine, "mark ready", "deadline", at=dl_at, enqueue=False)
    aud = autonomy.audit({
        "ts": int(dl_at), "act": "deadline", "record": rec["id"], "kind": "keep-draft", "choice": "mark ready",
        "prob": 1.0, "provider": "deadline", "text": "ws-crash: ready?\nOptions: mark ready | keep draft",
        "key": "ws-crash", "ws": ["ws-crash"],
    })

    # Next tick's run_answers recovers missing outbox settlement AND executes the unclaimed plain deadline!
    done = asks.run_answers([r], now=dl_at + 5)
    assert done == ["ws-crash: mark ready (deadline)"], done
    assert called == ["/tmp/ws-crash"]
    assert any(isinstance(e.get("auto"), dict) and e["auto"].get("id") == aud["id"] and e["auto"].get("via") == "deadline"
               for e in _outbox(dl_env))


def test_unexecutable_milestone_and_unmapped_plain_pings_never_get_deadline(dl_env):
    assert _cli("set", "--deadline", "milestone", "on", "--deadline", "review-verdict", "on",
                "--round-times", "16:00", "--tz", "UTC").returncode == 0
    # Real ambiguous milestone ping has cmd=None -> never silently claims execution
    r_ambig = _row(name="ws-ambig", path="/tmp/ws-ambig", step="milestone", owner="me", cmd=None)
    _write_scan(dl_env, [r_ambig])
    greenlight.ping("ws-ambig: milestone?\nOptions: use latest release | choose another", key="ws-ambig", ws=["ws-ambig"], kind="milestone")
    assert "deadline" not in decisions.load()[-1]

    # Unmapped plain option on review-verdict -> no deadline
    greenlight.ping("ws-ambig: custom review?\nOptions: escalate to tech lead | wait", key="ws-rv", ws=["ws-ambig"], kind="review-verdict")
    assert "deadline" not in decisions.load()[-1]


def test_deadline_wake_enqueues_microtick_and_reopen_syncs_deadline(dl_env, monkeypatch):
    import microtick
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(name="ws-wake", path="/tmp/ws-wake", step="ready", owner="me", cmd=["gh", "pr", "ready", "7"])
    _write_scan(dl_env, [r])

    enqueued: list[tuple] = []
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(microtick, "enqueue", lambda path, reason="manual", **kw: enqueued.append((path, reason, kw)))

    greenlight.ping("ws-wake: ready?\nOptions: mark ready | keep draft", key="ws-wake", ws=["ws-wake"], kind="keep-draft")
    rec = decisions.load()[-1]
    assert enqueued == [("/tmp/ws-wake", "deadline", {"due_at": rec["deadline"]["at"]})]

    # Auto-resolve and reopen while consent is still ON -> refreshes deadline and re-enqueues wake
    greenlight.resolve("ws-wake", "temporary")
    enqueued.clear()
    res = greenlight.ping("ws-wake: ready?\nOptions: mark ready | keep draft", key="ws-wake", ws=["ws-wake"], kind="keep-draft")
    assert res and res.get("deduped") and res.get("open")
    assert decisions.load()[-1].get("deadline") is not None
    assert len(enqueued) == 1 and enqueued[0][1] == "deadline"

    # Revoke consent, resolve, reopen -> strips deadline and keeps normal delivery (not desk)
    assert _cli("set", "--deadline", "keep-draft", "off").returncode == 0
    greenlight.resolve("ws-wake", "temporary 2")
    greenlight.ping("ws-wake: ready?\nOptions: mark ready | keep draft", key="ws-wake", ws=["ws-wake"], kind="keep-draft")
    assert "deadline" not in decisions.load()[-1]
    assert _outbox(dl_env)[-1].get("deadline") is None


def test_undo_agent_stuck_deadline_stops_fork_and_survives_close_stale(dl_env):
    assert _cli("set", "--deadline", "agent-stuck", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(name="ws-fork", path="/tmp/ws-fork", step="ci_green", owner="agent", draft=False)
    _write_scan(dl_env, [r])

    ping_key = "@stuck:ws-fork:ci_green@abc1234"
    greenlight.ping("ws-fork: stalled.\nOptions: dispatch again | leave it", key=ping_key, ws=["ws-fork"], kind="agent-stuck")
    rec = decisions.load()[-1]
    dl_at = rec["deadline"]["at"]
    asks.run_answers([r], now=dl_at)

    # Undo within 24h: must prevent _plan_agent_fork from dispatching on the undone deadline
    aid = [e for e in autonomy.audit_log() if e.get("act") == "deadline"][0]["id"]
    autonomy.undo(aid, now=dl_at + 60)

    card = {"dispatches": [], "forks": {"ci_green@abc1234": {"choice": orchestrate.FORK[-1], "done": True, "ping_key": ping_key, "ts": rec["ts"] - 1}}}
    plan, consumed, _ = orchestrate._plan_agent_fork(r, card, r["next"], "ci_green@abc1234", "stalled", True, decisions.load(), 0, None)
    assert not consumed and plan["verdict"]["choice"] == orchestrate.FORK[-1], f"undone deadline must not dispatch: {plan}"

    # close_stale must NOT immediately auto-resolve the @undo:<aid> ping even though owner != 'me'
    greenlight.close_stale([r])
    reasked = next(x for x in decisions.load() if x.get("key") == f"@undo:{aid}")
    assert decisions.is_open(reasked), f"deadline undo ping must stay open across scan: {reasked}"


@pytest.mark.parametrize(("reply", "owner", "said"), [(None, "me", "waiting on your answer"), ("leave it", "me", "you left it"),
                                                      ("dispatch again", "agent", "")])
def test_an_undone_dispatch_again_whose_launch_was_held_back_waits_on_you(dl_env, reply, owner, said):
    """The launch never reached the card, so its verdict doesn't name the automatic answer that was undone."""
    assert _cli("set", "--deadline", "agent-stuck", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(name="ws-fork", path="/tmp/ws-fork", step="ci_green", owner="agent", draft=False)
    _write_scan(dl_env, [r])
    sig = orchestrate.sig(r)
    ping_key = f"@stuck:ws-fork:{sig}"
    greenlight.ping("ws-fork: stalled.\nOptions: dispatch again | leave it", key=ping_key, ws=["ws-fork"], kind="agent-stuck")
    rec = decisions.load()[-1]
    r["mr"]["failed_jobs"] = [{"name": "test", "id": 101}]
    card = ws_state.load("ws-fork")
    card["forks"] = {sig: {"choice": orchestrate.FORK[-1], "done": True, "ping_key": ping_key, "why": "it stalled", "ts": rec["ts"] - 1,
                           **orchestrate.ci_mark(r)}}
    ws_state.save(card)
    dl_at = rec["deadline"]["at"]
    asks.run_answers([r], now=dl_at)
    aid = next(e for e in autonomy.audit_log() if e.get("act") == "deadline")["id"]
    autonomy.undo(aid, now=dl_at + 60)
    if reply:
        with decisions.book() as recs:
            decisions.settle(next(x for x in recs if x["key"] == f"@undo:{aid}"), reply, "inbox", at=dl_at + 90)
    r["mr"]["failed_jobs"][0]["id"] = 202  # CI ran again: the question is still yours, for the planner too
    assert not orchestrate.fork_superseded(r, card["forks"][sig], decisions.load(), card=card, s=sig)
    greenlight.asking_holds([r])
    assert r["next"]["owner"] == owner, r["next"]
    if said:
        assert r["next"]["action"] == f"{said}: it stalled" and r["next"]["asked"] == f"@undo:{aid}", r["next"]


def test_deliver_rejects_same_option_after_deadline_fired_and_safety_hardening(dl_env):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(name="ws-race", path="/tmp/ws-race", step="ready", owner="me", cmd=["gh", "pr", "ready", "7"])
    _write_scan(dl_env, [r])

    greenlight.ping("ws-race: ready?\nOptions: keep draft | mark ready", key="ws-race", ws=["ws-race"], kind="keep-draft")
    rec = decisions.load()[-1]
    asks.run_answers([r], now=rec["deadline"]["at"])

    # User clicks the exact same option right after deadline fired -> must return stale, never double-execute via Chief
    reply = f'(Replying to your question: "{rec["question"]}")\nkeep draft'
    assert decisions.deliver(reply)["did"] == "stale"

    # Proactive kinds, inflected stop/reset, risky composed say/does, and long native o0 options are all rejected
    assert not autonomy.deadline_eligible("watch") and not autonomy.deadline_eligible("check-in")
    assert _cli("set", "--deadline", "watch", "on").returncode != 0
    assert not autonomy.deadline_option_allowed("Stops the worker", "Stuck")
    assert not autonomy.deadline_option_allowed("Resets state", "Stuck")
    assert not autonomy.deadline_option_allowed("Clean up", "Stuck", first_act={"id": "tell", "label": "Clean up", "does": "Pushes a force update", "say": "run tests"})
    assert not autonomy.deadline_option_allowed("Clean up", "Stuck", first_act={"id": "tell", "label": "Clean up", "does": "Fixes code", "say": "run git push --force origin feat"})
    assert not autonomy.deadline_option_allowed("Keep the branch", "Stuck", native_option="Keep the branch and then delete everything else")

    # Multi-workspace deadline ping respects per-workspace staleness and doesn't fire on unrelated single-workspace micro-ticks
    r_a = _row(name="ws-a", path="/tmp/ws-a", step="ready", owner="me", sha="sha-a")
    r_b = _row(name="ws-b", path="/tmp/ws-b", step="ready", owner="me", sha="sha-b")
    _write_scan(dl_env, [r_a, r_b])
    dl_at = int(time.time()) + 60
    rid = decisions.asked("Both drafts?\nOptions: keep draft | mark ready", "ping", "@both", ["/tmp/ws-a", "/tmp/ws-b"], "keep-draft",
                          extra={"deadline": {"at": dl_at, "label": "16:00", "choice": "keep draft"}})
    assert asks.run_answers([r_a], now=dl_at, full=False) == []  # ws-b missing -> wait
    assert decisions.is_open(next(x for x in decisions.load() if x["id"] == rid))
    r_b_stale = _row(name="ws-b", path="/tmp/ws-b", step="ready", owner="me", sha="sha-b-new")
    assert asks.run_answers([r_a, r_b_stale], now=dl_at, full=True) == []  # ws-b moved -> stale closed
    assert not decisions.is_open(next(x for x in decisions.load() if x["id"] == rid))

    # DST spring-forward check in America/New_York (2026-03-08 02:00 -> 03:00)
    s_dst = {"round_times": ["08:30"], "round_tz": "America/New_York"}
    before_dst = datetime.datetime(2026, 3, 7, 22, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5))).timestamp()
    at_dst, lbl_dst = autonomy.next_round_at(now=before_dst, s=s_dst)
    assert lbl_dst == "08:30"
    expected_edt = datetime.datetime(2026, 3, 8, 8, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=-4))).timestamp()
    assert at_dst == int(expected_edt)


def test_deadline_risky_patterns_and_dst_gap_handling(dl_env):
    # Standalone --force / --force-with-lease must be rejected even without "git push"
    assert not autonomy.deadline_option_allowed("Apply patch", "Stuck", first_act={"id": "tell", "label": "Apply", "say": "run --force on branch"})
    assert not autonomy.deadline_option_allowed("Apply patch", "Stuck", first_act={"id": "tell", "label": "Apply", "say": "use --force-with-lease"})
    assert not autonomy.deadline_option_allowed("Apply patch", "Stuck", first_act={"id": "tell", "label": "Apply", "does": "runs --force update", "say": "check"})
    # Negated phrasing in composed say is allowed by asks.risky_say(..., pattern=_DEADLINE_RISKY_ACT_RE)
    assert autonomy.deadline_option_allowed("Run tests", "Stuck", first_act={"id": "tell", "label": "Run tests", "say": "Run pytest. Do not delete or merge anything."})

    # DST spring-forward gap: 2026-03-08 02:30 does not exist in America/New_York (clocks jump 02:00 -> 03:00).
    # From 01:00 EST, next_round_at must NOT jump backward to 01:30 EST; it must land on 03:30 EDT (07:30 UTC).
    est = datetime.timezone(datetime.timedelta(hours=-5))
    edt = datetime.timezone(datetime.timedelta(hours=-4))
    s_gap = {"round_times": ["02:30"], "round_tz": "America/New_York"}
    t_0100_est = datetime.datetime(2026, 3, 8, 1, 0, tzinfo=est).timestamp()
    at_gap, lbl_gap = autonomy.next_round_at(now=t_0100_est, s=s_gap)
    assert lbl_gap == "02:30"
    assert at_gap == int(datetime.datetime(2026, 3, 8, 3, 30, tzinfo=edt).timestamp())

    # DST fall-back ambiguous time: 2026-11-01 01:30 occurs twice (EDT then EST).
    s_fall = {"round_times": ["01:30"], "round_tz": "America/New_York"}
    t_before_fall = datetime.datetime(2026, 11, 1, 0, 30, tzinfo=edt).timestamp()
    at_fall1, _ = autonomy.next_round_at(now=t_before_fall, s=s_fall)
    assert at_fall1 == int(datetime.datetime(2026, 11, 1, 1, 30, tzinfo=edt).timestamp())
    t_between_fall = datetime.datetime(2026, 11, 1, 1, 45, tzinfo=edt).timestamp()
    at_fall2, _ = autonomy.next_round_at(now=t_between_fall, s=s_fall)
    assert at_fall2 == int(datetime.datetime(2026, 11, 1, 1, 30, tzinfo=est).timestamp())


def test_plain_deadline_recovery_staleness_scope_and_outbox_bounds(dl_env, monkeypatch):
    assert _cli("set", "--deadline", "keep-draft", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r_a = _row(name="ws-a", path="/tmp/ws-a", step="ready", owner="me", sha="sha-a", cmd=["gh", "pr", "ready", "1"])
    r_b = _row(name="ws-b", path="/tmp/ws-b", step="ready", owner="me", sha="sha-b", cmd=["gh", "pr", "ready", "2"])
    r_late = _row(name="ws-late", path="/tmp/ws-late", step="ready", owner="me", sha="sha-l", cmd=["gh", "pr", "ready", "3"])
    _write_scan(dl_env, [r_a, r_b, r_late])

    called: list[str] = []
    monkeypatch.setattr(dash, "tree_ready", lambda path: (called.append(path), {"op": "ready", "path": path, "ok": True})[1])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)

    for row in (r_a, r_b, r_late):
        greenlight.ping(f"{row['name']}: ready?\nOptions: mark ready | keep draft", key=row["name"], ws=[row["name"]], kind="keep-draft")
    recs = {r["workspace"]: r for r in decisions.load()}
    dl_at = recs["ws-a"]["deadline"]["at"]

    # Simulate crash after settle (before execution) for ws-a, ws-b, ws-late
    with decisions.book() as book:
        for r in book:
            at = dl_at - asks.LATE_SECS - 10 if r["workspace"] == "ws-late" else dl_at
            decisions.settle(r, "mark ready", "deadline", at=at, enqueue=False)

    # Micro-tick (full=False) for only ws-a must NOT touch ws-b or ws-late; ws-a moved sha -> marked did='stale'
    r_a_moved = _row(name="ws-a", path="/tmp/ws-a", step="ready", owner="me", sha="sha-a-new", cmd=["gh", "pr", "ready", "1"])
    assert asks.run_answers([r_a_moved], now=dl_at + 5, full=False) == []
    assert called == []
    after_micro = {r["workspace"]: r for r in decisions.load()}
    assert after_micro["ws-a"]["did"] == "stale"
    assert "did" not in after_micro["ws-b"] and "did" not in after_micro["ws-late"]

    # Full tick: ws-late is older than LATE_SECS -> did='stale'; ws-b is fresh -> executes once
    done = asks.run_answers([r_a_moved, r_b, r_late], now=dl_at + 5, full=True)
    assert done == ["ws-b: mark ready (deadline)"]
    assert called == ["/tmp/ws-b"]
    after_full = {r["workspace"]: r for r in decisions.load()}
    assert after_full["ws-late"]["did"] == "stale" and after_full["ws-b"]["did"] == "done"

    # recover_deadline_outbox: skips >24h old entries, skips undone/unsettled records, preserves a["ts"]
    now_ts = int(dl_at) + 100
    old_aud = autonomy.audit({"ts": now_ts - autonomy.DEADLINE_UNDO_SECS - 5, "act": "deadline", "record": recs["ws-b"]["id"],
                              "kind": "keep-draft", "choice": "mark ready", "text": "old", "key": "ws-b", "ws": ["ws-b"]})
    good_ts = int(dl_at) + 7
    good_aud = autonomy.audit({"ts": good_ts, "act": "deadline", "record": recs["ws-b"]["id"],
                               "kind": "keep-draft", "choice": "mark ready", "text": "good", "key": "ws-b", "ws": ["ws-b"]})
    asks.recover_deadline_outbox(now_ts=now_ts)
    evs = [e for e in _outbox(dl_env) if isinstance(e.get("auto"), dict)]
    by_id = {e["auto"]["id"]: e for e in evs}
    assert old_aud["id"] not in by_id
    assert good_aud["id"] in by_id and by_id[good_aud["id"]]["ts"] == good_ts


def test_orchestrate_left_it_and_holds_undo_lifecycle(dl_env):
    assert _cli("set", "--deadline", "agent-stuck", "on", "--round-times", "16:00", "--tz", "UTC").returncode == 0
    r = _row(name="ws-life", path="/tmp/ws-life", step="ci_green", owner="agent", draft=False)
    _write_scan(dl_env, [r])

    ping_key = "@stuck:ws-life:ci_green@abc1234"
    greenlight.ping("ws-life: stalled.\nOptions: dispatch again | leave it", key=ping_key, ws=["ws-life"], kind="agent-stuck")
    rec = decisions.load()[-1]
    dl_at = rec["deadline"]["at"]
    asks.run_answers([r], now=dl_at)

    verdict = {"choice": orchestrate.FORK[0], "provider": "deadline", "ping_key": ping_key, "ts": rec["ts"] - 1}
    assert not orchestrate.left_it(verdict), "active deadline retry must be allowed to launch"

    # Undoing the deadline retry before launch must cause left_it() to abort the launch
    aid = [e for e in autonomy.audit_log() if e.get("act") == "deadline"][0]["id"]
    autonomy.undo(aid, now=dl_at + 30)
    assert orchestrate.left_it(verdict), "undone deadline retry must abort launch in left_it()"

    # _holds_undo holds while workspace is alive, but releases once workspace reaches owner == 'done'
    undo_key = f"@undo:{aid}"
    assert greenlight._holds_undo(r, undo_key)
    r_done = _row(name="ws-life", path="/tmp/ws-life", step="merged", owner="done", draft=False)
    assert not greenlight._holds_undo(r_done, undo_key)
    greenlight.close_stale([r_done])
    reasked = next(x for x in decisions.load() if x.get("key") == undo_key)
    assert not decisions.is_open(reasked)

    # Crash-recovered stale or unclaimed agent-stuck deadline must NOT be planned or launched by orchestrate
    r_stale = _row(name="ws-stale-fork", path="/tmp/ws-stale-fork", step="ci_green", owner="agent", draft=False, goal="Old goal")
    _write_scan(dl_env, [r_stale])
    stale_key = "@stuck:ws-stale-fork:ci_green@abc1234"
    greenlight.ping("ws-stale-fork: stalled.\nOptions: dispatch again | leave it", key=stale_key, ws=["ws-stale-fork"], kind="agent-stuck")
    srec = decisions.load()[-1]
    sdl_at = srec["deadline"]["at"]
    with decisions.book() as book:
        mine = next(x for x in book if x["id"] == srec["id"])
        decisions.settle(mine, "dispatch again", "deadline", at=sdl_at, enqueue=False)
    card = {"dispatches": [], "forks": {"ci_green@abc1234": {"choice": orchestrate.FORK[-1], "done": True, "ping_key": stale_key, "ts": srec["ts"] - 1}}}
    # Before run_answers claims it (did=None): fork_answer ignores unclaimed deadline
    plan_unclaimed, consumed_unclaimed, _ = orchestrate._plan_agent_fork(r_stale, card, r_stale["next"], "ci_green@abc1234", "stalled", True, decisions.load(), 0, None)
    assert not consumed_unclaimed and plan_unclaimed["verdict"]["choice"] == orchestrate.FORK[-1]
    # After goal changes and _do_plain_deadline marks it did='stale': _plan_agent_fork & left_it reject it
    r_stale_changed = _row(name="ws-stale-fork", path="/tmp/ws-stale-fork", step="ci_green", owner="agent", draft=False, goal="New goal")
    assert asks.run_answers([r_stale_changed], now=sdl_at + 5) == []
    assert next(x for x in decisions.load() if x["id"] == srec["id"])["did"] == "stale"
    plan_stale, consumed_stale, _ = orchestrate._plan_agent_fork(r_stale_changed, card, r_stale_changed["next"], "ci_green@abc1234", "stalled", True, decisions.load(), 0, None)
    assert not consumed_stale and plan_stale["verdict"]["choice"] == orchestrate.FORK[-1]
    assert orchestrate.left_it({"choice": orchestrate.FORK[0], "provider": "deadline", "ping_key": stale_key, "ts": srec["ts"] - 1})



