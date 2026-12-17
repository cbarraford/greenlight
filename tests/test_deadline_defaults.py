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

    recs = {r["workspace"]: r for r in decisions.load()}
    assert recs["ws-ms"]["did"] == "done" and recs["ws-noop"]["did"] == "done" and recs["ws-err"]["did"] == "failed"

    # CLI log prints deadline entries cleanly
    log_out = _cli("log")
    assert log_out.returncode == 0 and "deadline milestone: use latest release" in log_out.stdout

