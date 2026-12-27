"""Tests for steward mode on workspace cards, diff re-review, merge drift guard, and per-MR activity log."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import asks  # noqa: E402
import audit  # noqa: E402
import autonomy  # noqa: E402
import dash  # noqa: E402
import decisions  # noqa: E402
import greenlight  # noqa: E402
import orchestrate  # noqa: E402
import ws_state  # noqa: E402

# Steward's repair tests simulate launches, so this machine's agent installs and logins must not decide them.
pytestmark = pytest.mark.usefixtures("signed_in_agents")


def _make_row(
    iid: int,
    *,
    forge: str = "github",
    project: str = "octo/greenlight",
    name: str | None = None,
    sha: str = "aaaa1111bbbb2222",
    target: str = "main",
    state: str = "opened",
    step: str = "ci_green",
    owner: str = "ci",
    action: str = "pipeline running",
    cmd: list[str] | None = None,
    agent_state: str = "none",
    mergeable: bool = False,
    goal: str | None = None,
    path: str = "/tmp/wt",
) -> dict[str, Any]:
    ref = f"#{iid}" if forge == "github" else f"!{iid}"
    ws_name = name or f"ws-{iid}"
    return {
        "id": f"wt-{iid}",
        "name": ws_name,
        "card": ws_name,
        "path": path,
        "forge": forge,
        "project": project,
        "repo": project.rsplit("/", 1)[-1],
        "branch": f"branch-{iid}",
        "goal": goal if goal is not None else f"Merge {ref}: Feature {iid}",
        "comment": goal if goal is not None else f"Merge {ref}: Feature {iid}",
        "agent": {"state": agent_state, "type": "claude" if agent_state != "none" else None, "last": ""},
        "mr": {
            "iid": iid, "ref": ref, "forge": forge, "state": state, "draft": False,
            "title": f"Feature {iid}", "web_url": f"https://example.test/{project}/pull/{iid}",
            "role": "author", "author": "me", "sha": sha, "source_branch": f"branch-{iid}",
            "target_branch": target, "pipeline": "running" if owner == "ci" else "success",
            "conflicts": False, "threads": 0, "approvals": 1, "approvals_required": 1,
            "mergeable": mergeable, "rebase": False, "labels": [],
        },
        "next": {"step": step, "owner": owner, "action": action, "cmd": cmd, "lifecycle": "greenlight.md"},
    }


def _write_last(home: Path, rows: list[dict[str, Any]]) -> None:
    (home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": rows}))


def test_steward_card_flag_lifecycle_and_cli(
    gl_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    row = _make_row(10, sha="1111aaaa", target="main")
    _write_last(gl_home, [row])

    # Enable via MR ref CLI
    monkeypatch.setattr(sys, "argv", ["ws_state.py", "steward", "#10", "on", "--json"])
    ws_state.main()
    out = json.loads(capsys.readouterr().out)
    assert out["steward"] is True
    assert out["head"] == "1111aaaa"
    assert out["target"] == "main"
    assert out["activity"][0]["summary"] == "Steward mode enabled"

    # Status & log CLI (plain text)
    monkeypatch.setattr(sys, "argv", ["ws_state.py", "steward", "#10", "status"])
    ws_state.main()
    assert "steward=on" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["ws_state.py", "steward", "#10", "log"])
    ws_state.main()
    assert "Steward mode enabled" in capsys.readouterr().out

    # Switching to a merged MR automatically finishes steward mode
    merged_row = _make_row(10, sha="1111aaaa", target="main", state="merged", step="done", owner="done")
    card, _ = ws_state.observe(merged_row)
    assert card["steward"] is False
    assert any("merged" in e["summary"] for e in ws_state.activity_of(card))

    # Re-enable, then switch workspace to a different MR -> resets steward mode and clears old MR activity
    ws_state.set_steward("ws-10", True, row=row)
    other_mr = _make_row(99, name="ws-10", sha="9999bbbb", target="main")
    other_mr["id"] = row["id"]
    card2, _ = ws_state.observe(other_mr)
    assert card2["steward"] is False
    assert not any("Steward mode enabled" in e["summary"] for e in ws_state.activity_of(card2))

    # Unknown workspace typo raises LookupError instead of creating an orphan card file
    with pytest.raises(LookupError):
        ws_state.resolve_card_key("nonexistent-typo")
    assert not ws_state.path("nonexistent-typo").exists()

    # read_only recognizes steward mutations
    assert greenlight.read_only("steward #10") is False
    assert greenlight.read_only("what is the status of #10?") is True


def test_rereview_guard_fail_closed_contract_fix_and_pass(
    gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = tmp_path / "wt-20"
    wt.mkdir()
    pings: list[tuple[str, str]] = []
    launched: list[tuple[str, str, str]] = []

    monkeypatch.setattr(greenlight, "ping", lambda text, key=None, ws=(), kind=None, **kw: pings.append((key or "", kind or "")) or {"asked": "1"})
    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(greenlight, "resolve", lambda *a: None)
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": [
        {"worktreeId": "wt-20", "branch": "branch-20", "comment": "Merge #20: Feature 20", "agents": []}
    ]})
    monkeypatch.setattr(orchestrate, "live_worktree", lambda r, snap=None: {
        "worktreeId": r["id"], "branch": r["branch"], "comment": r["comment"], "agents": []
    })
    monkeypatch.setattr(orchestrate, "current_mr_state", orchestrate.scanned_mr_state)
    monkeypatch.setattr(orchestrate, "launch", lambda agent, wid, prompt: launched.append((agent, wid, prompt)))

    # 1. Start steward while agent is working -> working->waiting keeps expecting_from_sha -> done sets pending_rereview_sha
    r_work = _make_row(20, sha="sha0001", agent_state="working", step="ci_green", owner="working", path=str(wt))
    _write_last(gl_home, [r_work])
    ws_state.observe(r_work)
    ws_state.set_steward("ws-20", True, row=r_work)

    r_wait = _make_row(20, sha="sha0001", agent_state="waiting", step="ci_green", owner="me", path=str(wt))
    c_wait, _ = ws_state.observe(r_wait)
    assert c_wait["steward_expecting_from_sha"] == "sha0001"
    assert c_wait["steward_pending_rereview_sha"] == ""

    r_done = _make_row(20, sha="sha0002", agent_state="done", step="merge", owner="greenlight", mergeable=True, path=str(wt))
    card, _ = ws_state.observe(r_done)
    assert card["steward_pending_rereview_sha"] == "sha0002"

    # orchestrate.plan schedules rereview (orchestrate is the sole actor)
    acts = orchestrate.plan([r_done], {"ws-20": card}, judge=False)
    assert acts[0]["do"] == "rereview"
    assert acts[0]["sha"] == "sha0002"

    # 2. Audit error (ok=False, failed=[]) -> FAIL CLOSED: never advances reviewed_sha, keeps pending_rereview_sha, pings @rereview
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": False, "failed": [], "error": "git fetch failed"})
    res_err = orchestrate.act([r_done], {"ws-20": card}, acts)
    assert any("fail-closed" in x for x in res_err)
    c_err = ws_state.load("ws-20")
    assert c_err["steward_reviewed_sha"] != "sha0002"
    assert c_err["steward_pending_rereview_sha"] == "sha0002"
    assert pings[-1][1] == "agent-stuck"
    assert pings[-1][0].startswith("@rereview:")

    # Unverified local fallback also fails closed
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": True, "unverified": True, "failed": []})
    res_unv = orchestrate.act([r_done], {"ws-20": c_err}, acts)
    assert any("fail-closed" in x for x in res_unv)
    assert ws_state.load("ws-20")["steward_reviewed_sha"] != "sha0002"

    # Next tick still schedules rereview (never skips silently to merge)
    acts2 = orchestrate.plan([r_done], {"ws-20": c_err}, judge=False)
    assert acts2[0]["do"] == "rereview"

    # 3. Contract failure -> dispatches fix WITHOUT advancing reviewed_sha; if agent finishes with same sha, escalates fail-closed
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {
        "ok": False, "failed": [{"contract": "NoScopeCreep", "check": "diff_matches_goal", "p_broken": 0.92}],
    })
    res_fix = orchestrate.act([r_done], {"ws-20": c_err}, acts2)
    assert any("dispatched" in x for x in res_fix)
    assert len(launched) == 1
    assert "NoScopeCreep" in launched[0][2]
    c_fix = ws_state.load("ws-20")
    assert c_fix["steward_expecting_from_sha"] == "sha0002"
    assert c_fix["steward_reviewed_sha"] != "sha0002"  # never marks contract-failed SHA as reviewed

    # Agent exits without pushing -> still fails closed (no second dispatch loop, no silent merge)
    c_nopush, _ = ws_state.observe(r_done)
    acts_np = orchestrate.plan([r_done], {"ws-20": c_nopush}, judge=False)
    assert acts_np[0]["do"] == "rereview"
    res_np = orchestrate.act([r_done], {"ws-20": c_nopush}, acts_np)
    assert any("fail-closed" in x for x in res_np)
    assert len(launched) == 1  # did not double-dispatch

    # 4. New agent works, pushes sha0003, and finishes -> merge_audit passes -> reviewed_sha advances and merge proceeds
    r_work2 = _make_row(20, sha="sha0002", agent_state="working", step="merge", owner="working", path=str(wt))
    ws_state.observe(r_work2)
    r_fixed = _make_row(20, sha="sha0003", agent_state="done", step="merge", owner="greenlight", mergeable=True,
                        cmd=["gh", "pr", "merge", "20", "-R", "octo/greenlight", "--merge"], path=str(wt))
    card3, _ = ws_state.observe(r_fixed)
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": True, "failed": []})
    acts3 = orchestrate.plan([r_fixed], {"ws-20": card3}, judge=False)
    assert acts3[0]["do"] == "rereview"
    res_ok = orchestrate.act([r_fixed], {"ws-20": card3}, acts3)
    assert any("re-reviewed" in x for x in res_ok)
    c_ok = ws_state.load("ws-20")
    assert c_ok["steward_reviewed_sha"] == "sha0003"
    assert c_ok["steward_pending_rereview_sha"] == ""

    # Now normal orchestrate plan proceeds to the merge command
    acts4 = orchestrate.plan([r_fixed], {"ws-20": c_ok}, judge=False)
    assert acts4[0]["do"] == "cmd"


@pytest.fixture()
def pending_repair(gl_home, tmp_path, monkeypatch):
    row = _make_row(22, step="verified", owner="agent", path=str(tmp_path), action="Verify independently")
    _write_last(gl_home, [row])
    ws_state.observe(row)
    dash.fullsend_op("on", row["card"])
    card = ws_state.load(row["card"])
    card.update(steward_pending_rereview_sha=row["mr"]["sha"], steward_reviewed_sha="previous")
    ws_state.save(card)
    prompts, audits = [], []
    verdict = {"ok": False, "failed": [{"contract": "Tests", "check": "tests", "p_broken": .93}]}
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: audits.append(kw["sha"]) or verdict)
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: {"worktrees": []})
    monkeypatch.setattr(orchestrate, "current_mr_state", orchestrate.scanned_mr_state)
    monkeypatch.setattr(orchestrate, "live_worktree", lambda r, *a: {"comment": row["comment"], "agents": []})
    monkeypatch.setattr(orchestrate, "launch", lambda agent, wid, prompt, **kw: prompts.append(prompt))
    monkeypatch.setattr(orchestrate, "local_gate_failure", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrate, "local_ahead", lambda r: None)

    def tick():
        cards, _ = orchestrate.phase_cards([row])
        return orchestrate.act([row], cards, orchestrate.plan_tick([row], cards))

    return row, prompts, audits, tick


def _quiet_retry(row, tick, monkeypatch):
    """The first audit that couldn't run: no question, and a retry of its own, which is now due."""
    asked = len(decisions.load())
    assert "before asking" in tick()[0] and len(decisions.load()) == asked
    hold = ws_state.load(row["card"])["rereview_hold"]
    assert hold["quiet"] and "awaits a fresh audit" in tick()[0] and len(decisions.load()) == asked
    monkeypatch.setattr(time, "time", lambda: hold["retry_at"] + 1)


def test_an_audit_that_could_not_run_asks_only_after_its_own_retry_fails(pending_repair, monkeypatch):
    row, _, _, tick = pending_repair
    with monkeypatch.context() as mp:
        mp.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": False, "failed": [], "error": "temporary"})
        _quiet_retry(row, tick, monkeypatch)
        out = tick()[0]
    assert "fail-closed" in out and "before asking" not in out
    question, = decisions.load()
    assert decisions.is_open(question) and "quiet" not in ws_state.load(row["card"])["rereview_hold"]


def test_an_audit_retry_that_passes_never_asks(pending_repair, monkeypatch):
    row, _, _, tick = pending_repair
    with monkeypatch.context() as mp:
        mp.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": False, "failed": [], "error": "temporary"})
        _quiet_retry(row, tick, monkeypatch)
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": True, "failed": []})
    assert "re-reviewed" in tick()[0] and not decisions.load()


def test_repair_recovers_after_quota_before_and_after_launch(pending_repair, monkeypatch):
    row, prompts, _, tick = pending_repair
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    with monkeypatch.context() as mp:
        mp.setattr(orchestrate.harness, "split_capped", lambda order: ([], [("claude", None, time.time() + 60)]))
        assert "out of quota" in tick()[0]
    assert not prompts and not decisions.load()
    assert "dispatched" in tick()[0]
    first = ws_state.load(row["card"])["dispatches"][0]["agent"]
    row["agent"] = {"state": "done", "type": first}
    row["next"].update(action="out of tokens: dispatch with codex", agent="codex")
    assert "dispatched" in tick()[0]
    assert ws_state.load(row["card"])["dispatches"][0]["agent"] != first
    row["next"].update(action="Verify independently")
    assert "fail-closed" in tick()[0]
    assert len(prompts) == 2


def test_verifier_quota_does_not_block_an_available_repair_builder(pending_repair, gl_home, monkeypatch):
    row, prompts, audits, tick = pending_repair
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["codex"])
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = time.time()
    usage = {"codex": {"at": now, "windows": [{"label": "Week", "pct": 100, "resets": now + 86400}]}}
    (gl_home / "usage.json").write_text(json.dumps({"p": usage}))

    # The independent verifier has no capacity. Full send's builder can still fix the failed audit.
    assert "out of quota" in orchestrate.launch_hold(row, ws_state.load(row["card"]))
    assert "dispatched" in tick()[0]
    assert len(audits) == len(prompts) == 1 and not decisions.load()
    card = ws_state.load(row["card"])
    assert card["dispatches"][0]["agent"] == "claude" and card["dispatches"][0]["role"] == "build"
    assert "out of quota" in orchestrate.launch_hold(row, card)
    assert row["next"]["step"] == "verified" and card["steward_reviewed_sha"] == "previous"


def test_passing_audit_needs_no_builder_quota(pending_repair, gl_home, monkeypatch):
    row, prompts, _, tick = pending_repair
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["codex"])
    monkeypatch.setitem(greenlight.CONFIG, "routing", {"steps": {"review": ["claude"], "verified": ["codex"]}})
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = time.time()
    usage = {"claude": {"at": now, "windows": [{"label": "Week", "pct": 100, "resets": now + 86400}]}}
    (gl_home / "usage.json").write_text(json.dumps({"p": usage}))
    card = ws_state.load(row["card"])
    assert "out of quota" in orchestrate.launch_hold(orchestrate._repair_row(row), card)
    assert not orchestrate.launch_hold(row, card)
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": True, "failed": []})
    assert "re-reviewed" in tick()[0]
    assert ws_state.load(row["card"])["steward_reviewed_sha"] == row["mr"]["sha"]
    assert not prompts and row["next"]["step"] == "verified"


@pytest.mark.parametrize("lookup", ["live_worktree", "current_mr_state"])
def test_repair_rechecks_after_transient_read_failure(pending_repair, monkeypatch, tmp_path, lookup):
    import microtick

    row, prompts, _, tick = pending_repair
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    marker = str(tmp_path / "repair")

    def unavailable(*args, **kwargs):
        raise subprocess.TimeoutExpired(["gh", marker], timeout=30)

    with monkeypatch.context() as outage:
        outage.setattr(orchestrate, lookup, unavailable)
        result = tick()
    card = ws_state.load(row["card"])
    assert not card["dispatches"] and not prompts and not decisions.load()
    assert marker not in json.dumps([result, card])
    assert card["steward_pending_rereview_sha"] == row["mr"]["sha"]
    assert microtick.next_due() == now + 60
    now += 60
    assert "dispatched" in tick()[0] and len(prompts) == 1
    assert ws_state.load(row["card"])["steward_reviewed_sha"] == "previous"


def test_repair_retries_a_confirmed_refusal(pending_repair, monkeypatch):
    row, prompts, _, tick = pending_repair
    with monkeypatch.context() as mp:
        mp.setattr(orchestrate, "launch", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("rejected")))
        assert "fail-closed" in tick()[0]
    retry = ws_state.load(row["card"])["rereview_hold"]["retry_at"]
    assert "awaits" in tick()[0]
    monkeypatch.setattr(time, "time", lambda: retry + 1)
    assert "dispatched" in tick()[0]
    assert len(prompts) == 1


@pytest.mark.parametrize("delivered", [False, True])
def test_interrupted_repair_question_respects_leave_it(pending_repair, monkeypatch, delivered):
    _, prompts, audits, tick = pending_repair
    assert "dispatched" in tick()[0]
    ping = greenlight.ping

    def crash(*args, **kwargs):
        if delivered:
            ping(*args, **kwargs)
        raise SystemExit

    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "ping", crash)
        with pytest.raises(SystemExit):
            tick()
    if not delivered:
        assert "fail-closed" in tick()[0]
    with decisions.book() as recs:
        assert len(recs) == 1
        decisions.settle(recs[-1], "leave it", "inbox")
    count = len(audits)
    assert "paused" in tick()[0]
    assert len(audits) == count and len(prompts) == 1


@pytest.mark.parametrize("delivered", [False, True])
def test_repair_retry_interrupted_on_second_question(pending_repair, monkeypatch, delivered):
    row, prompts, audits, tick = pending_repair
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    with decisions.book() as recs:
        decisions.settle(recs[-1], "retry on next tick", "inbox")
    ping = greenlight.ping

    def crash(*args, **kwargs):
        if delivered:
            ping(*args, **kwargs)
        raise SystemExit

    with monkeypatch.context() as mp:
        mp.setattr(orchestrate, "launch", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("rejected")))
        mp.setattr(greenlight, "ping", crash)
        with pytest.raises(SystemExit):
            tick()
    retry = ws_state.load(row["card"])["rereview_hold"]["retry_at"]
    if not delivered:
        assert "fail-closed" in tick()[0]
    assert "awaits" in tick()[0]
    with decisions.book() as recs:
        assert len(recs) == 2 and decisions.is_open(recs[-1])
        decisions.settle(recs[-1], "leave it", "inbox")
    monkeypatch.setattr(time, "time", lambda: retry + 1)
    count = len(audits)
    assert "paused" in tick()[0]
    assert len(audits) == count and len(prompts) == 1


def test_repair_uses_builder_only_and_honors_both_answers(pending_repair):
    row, prompts, audits, tick = pending_repair
    assert "dispatched" in tick()[0]
    assert "Tests" in prompts[0] and "as the builder" in prompts[0] and "gate push --execute" in prompts[0]
    assert "Don't push" not in prompts[0] and "Fix these and push" not in prompts[0]
    assert "fail-closed" in tick()[0]
    assert "awaits" in tick()[0]
    assert len(prompts) == 1 and len(audits) == 2 and len(decisions.load()) == 1
    with decisions.book() as recs:
        decisions.settle(recs[-1], "retry on next tick", "inbox")
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    assert "awaits" in tick()[0]
    assert len(prompts) == 2 and len(decisions.load()) == 2
    with decisions.book() as recs:
        decisions.settle(recs[-1], "leave it", "inbox")
    for _ in range(3):
        assert "paused" in tick()[0]
    assert len(audits) == 4 and len(decisions.load()) == 2
    assert ws_state.load(row["card"])["steward_reviewed_sha"] == "previous"


REWORDED = [{"id": "tell", "label": "Document every change's reason", "does": "An agent explains each change.", "say": "Add a Scope section."},
            {"id": "leave", "label": "Leave it", "does": "Nothing happens."}]


def _settle_reworded(row, tick, answer, *, picked, **extra):
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    assert "awaits" in tick()[0]
    with decisions.book() as recs:
        recs[-1].update(acts=REWORDED, shown=[a["label"] for a in REWORDED],
                        worktree_id=row["id"], sha=row["mr"]["sha"], goal=row["goal"], step=row["next"]["step"])
        decisions.settle(recs[-1], answer, "inbox")
        recs[-1].update(extra)
        assert recs[-1]["choice"] is None and recs[-1]["picked"] == picked


def test_pending_check_keeps_live_review_question(pending_repair):
    row, prompts, audits, tick = pending_repair
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    original = row.copy()
    question = decisions.load()[-1]
    row["next"] = {"step": "no_conflicts", "owner": "ci", "action": "Checking conflicts"}
    assert "preserving" in tick()[0]
    row.clear()
    row.update(original)  # the next scan supplies a fresh row
    assert "awaits" in tick()[0]
    with decisions.book() as recs:
        assert len(recs) == 1 and recs[0]["id"] == question["id"] and decisions.is_open(recs[0])
        decisions.settle(recs[0], "leave it", "inbox")
    assert "paused" in tick()[0]
    assert len(prompts) == 1


def test_new_hold_reasks_after_same_second_answer(pending_repair, monkeypatch):
    row, _, _, tick = pending_repair
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    _settle_reworded(row, tick, REWORDED[0]["label"], picked=0, did="done")
    old = decisions.load()[-1]
    card = ws_state.load(row["card"])
    card.pop("rereview_hold")
    ws_state.save(card)
    assert "fail-closed" in tick()[0]
    hold = ws_state.load(row["card"])["rereview_hold"]
    assert hold["ts"] == old["answered"] and hold["consumed"] == old["id"]
    assert len(decisions.load()) == 2 and decisions.is_open(decisions.load()[-1])
    assert "awaits" in tick()[0]


def test_new_hold_does_not_wait_forever_on_an_older_answer(pending_repair, monkeypatch):
    row, prompts, audits, tick = pending_repair
    _settle_reworded(row, tick, REWORDED[0]["label"], picked=0, did="done")
    # An earlier version saved a second hold on the same head with only the first question in the inbox.
    card = ws_state.load(row["card"])
    hold = card["rereview_hold"]
    now = decisions.load()[-1]["answered"] + 60
    monkeypatch.setattr(time, "time", lambda: now)
    hold["ts"] = now
    hold.pop("summary", None)  # Older cards may have only the hold and question key.
    ws_state.save(card)
    assert not orchestrate._review_question_delivered(hold)
    count = len(audits)
    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "ping", lambda *a, **kw: None)
        assert "could not be delivered" in tick()[0]
    cards, _ = orchestrate.phase_cards([row])
    plan = orchestrate.plan_tick([row], cards)
    assert "asked" in tick()[0]
    assert orchestrate._review_question_delivered(hold)
    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "ping", lambda *a, **kw: pytest.fail("stale plan re-asked"))
        orchestrate.act([row], cards, plan)
    assert "awaits" in tick()[0]
    with decisions.book() as recs:
        assert len(recs) == 2 and decisions.is_open(recs[-1])
        decisions.settle(recs[-1], "leave it", "inbox")
    assert "paused" in tick()[0]
    assert len(audits) == count and len(prompts) == 1
    assert ws_state.load(row["card"])["steward_reviewed_sha"] == "previous"


@pytest.mark.parametrize("after_again", [False, True])
def test_reworded_hold_acting_pick_waits_for_run_then_releases(pending_repair, monkeypatch, after_again):
    """Issue 629: picking a reworded agent action (choice None) waits until asks.run_answers runs it, waits while that
    agent works, then re-audits fresh (both at did='done' and after _ask_again marks did='over')."""
    row, prompts, audits, tick = pending_repair
    _settle_reworded(row, tick, REWORDED[0]["label"], picked=0)
    seen = len(audits)
    assert "chosen action" in tick()[0] and len(audits) == seen
    assert orchestrate.parked(row, ws_state.load(row["card"]), decisions.load()) is True

    told = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: told.append((name, prompt, kw)) or {"ok": True})
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    assert asks.run_answers([row]) == [f"{row['name']}: {REWORDED[0]['label']}"]
    assert len(told) == 1 and row["next"]["owner"] == "working"
    assert "resume" in tick()[0] and len(audits) == seen  # same tick waits while the chosen agent works

    row["next"]["owner"] = "agent"
    if after_again:
        with decisions.book() as recs:
            recs[-1]["did_at"] -= asks.AGAIN_SECS + 1
        asks.run_answers([row])
        assert decisions.load()[-1]["did"] == "over"
    assert "dispatched" in tick()[0] and len(audits) == seen + 1
    assert len(prompts) == 2 and "rereview_hold" not in ws_state.load(row["card"])


@pytest.mark.parametrize(("answer", "picked"), [(REWORDED[1]["label"], 1), ("hold off for now", None)])
def test_reworded_hold_leave_and_typed_answers_still_pause(pending_repair, answer, picked):
    """Leave it and typed answers on a reworded hold question still pause diff re-review."""
    row, _, audits, tick = pending_repair
    _settle_reworded(row, tick, answer, picked=picked)
    seen = len(audits)
    assert "paused" in tick()[0] and len(audits) == seen


@pytest.mark.parametrize("did", ["stale", "late", "failed", "undone"])
def test_reworded_hold_unexecuted_pick_stays_held(pending_repair, did):
    """An acting pick that wasn't carried out (stale/late/failed/undone) neither releases nor claims a user pause."""
    row, _, audits, tick = pending_repair
    _settle_reworded(row, tick, REWORDED[0]["label"], picked=0, did=did)
    seen = len(audits)
    assert "awaits" in tick()[0] and len(audits) == seen


@pytest.mark.parametrize("passed", [False, True])
def test_reworded_hold_acting_pick_releases_if_workspace_leaves_fullsend_with_steward(pending_repair, monkeypatch, passed):
    """If steward was on before Full send (prev_steward=True) and Full send is turned off before asks.run_answers runs,
    the pending acting pick cannot wait forever for asks.run_answers — it releases so re-review runs fresh. The re-review
    claims that answer, so turning Full send back on never runs it a second time (whether the re-review passed or failed)."""
    row, prompts, audits, tick = pending_repair
    dash.fullsend_op("off", row["card"])
    ws_state.set_steward(row["card"], True)
    dash.fullsend_op("on", row["card"])
    card = ws_state.load(row["card"])
    card.update(steward_pending_rereview_sha=row["mr"]["sha"], steward_reviewed_sha="previous")
    ws_state.save(card)
    _settle_reworded(row, tick, REWORDED[0]["label"], picked=0)
    dash.fullsend_op("off", row["card"])
    assert ws_state.load(row["card"])["steward"] is True
    if passed:
        monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: audits.append(kw["sha"]) or {"ok": True, "failed": []})
    seen, picked = len(audits), decisions.load()[-1]
    assert ("ok" if passed else "dispatched") in tick()[0] and len(audits) == seen + 1
    assert len(prompts) == (1 if passed else 2) and "rereview_hold" not in ws_state.load(row["card"])
    assert next(d for d in decisions.load() if d["id"] == picked["id"])["did"] == "over"
    dash.fullsend_op("on", row["card"])
    told = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: told.append(prompt) or {"ok": True})
    asks.run_answers([row])
    assert not told


def test_auto_answer_left_unrun_when_workspace_leaves_fullsend_releases_and_never_runs(pending_repair, monkeypatch):
    """Full send gave the fail-closed question's acting answer, then the workspace left Full send (steward still on) before
    asks.run_answers ran it: the hold releases (it would never run) and the re-review runs again and claims it, so Full send
    coming back on never runs it."""
    row, _, audits, tick = pending_repair
    dash.fullsend_op("off", row["card"])
    ws_state.set_steward(row["card"], True)
    dash.fullsend_op("on", row["card"])
    card = ws_state.load(row["card"])
    card.update(steward_pending_rereview_sha=row["mr"]["sha"], steward_reviewed_sha="previous")
    ws_state.save(card)
    _writes(monkeypatch, FIX, {"id": "o0"}, {"id": "o1"})
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    rec = decisions.load()[-1]
    assert rec["answer_via"] == "auto" and not rec.get("did")
    dash.fullsend_op("off", row["card"])
    assert ws_state.load(row["card"])["steward"] is True
    seen = len(audits)
    later = time.time() + 120
    monkeypatch.setattr(time, "time", lambda: later)
    assert "dispatched" in tick()[0] and len(audits) == seen + 1 and "rereview_hold" not in ws_state.load(row["card"])
    assert next(d for d in decisions.load() if d["id"] == rec["id"])["did"] == "over"
    dash.fullsend_op("on", row["card"])
    done, told = _run_answer(monkeypatch, row)
    assert not done and not told


@pytest.mark.parametrize(("pick", "did", "member", "verdict"), [
    ("tell", None, True, "wait"), ("tell", None, False, "release"), ("fix", "done", True, "release"),
    ("verify", "over", False, "release"), ("tell", "stale", True, None), ("tell", "undone", True, None),
    ("leave", None, True, None), ("leave", "done", False, None), ("accept", "done", True, None)])
def test_hold_reads_an_auto_answer_only_as_an_acting_one(monkeypatch, pick, did, member, verdict):
    """An answer Full send gave itself: an acting one (asks.ACTING) waits for run_answers, releases once it ran or once it never
    will (the workspace left Full send); anything else, or one that went stale or was undone, is never a release or a pause."""
    import fullsend
    monkeypatch.setattr(fullsend, "is_member", lambda r: member)
    ans = {"id": "a1", "answered": 5, "answer_via": "auto", "picked": 0, "acts": [{"id": pick, "label": pick}]} | ({"did": did} if did else {})
    assert orchestrate._hold_answer(ans, {"ts": 1}, {}) == verdict
    assert orchestrate._hold_answer(ans, {"ts": 1, "consumed": "a1"}, {}) is None


FIX = {"id": "tell", "label": "Fix what the review flags", "say": "Fix the Tests contract the re-review flagged, then push."}


def _writes(monkeypatch, *answers, conf=0.95):
    """asks.compose's model writes the fail-closed question with these answers, sure enough to give the first itself."""
    import fullsend
    import harness
    out = json.dumps({"question": "The diff re-review still fails: fix it?", "confidence": conf, "answers": list(answers)})
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: out)
    monkeypatch.setattr(fullsend, "relation", lambda row: "synchronized")
    monkeypatch.setattr(asks, "_spent", [0.0])


def _run_answer(monkeypatch, row):
    told = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: told.append(prompt) or {"ok": True})
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    done = asks.run_answers([row])
    row["next"]["owner"] = "agent"  # its agent finished without a commit: the head is where it was
    return done, told


def test_auto_answered_fix_on_fail_closed_hold_runs_and_releases_once(pending_repair, monkeypatch):
    """Issue 670 (inverts #630's never_auto test): Full send gives the fail-closed question's acting answer itself. It runs, the
    hold waits for it, then releases once and the re-review runs again on the unchanged commit; the next question is the user's."""
    row, prompts, audits, tick = pending_repair
    _writes(monkeypatch, FIX, {"id": "o0"}, {"id": "o1"})
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    rec, hold = decisions.load()[-1], ws_state.load(row["card"])["rereview_hold"]
    assert rec["answer_via"] == "auto" and asks.chosen(rec)["id"] == "tell" and rec["key"] == hold["ping_key"]
    assert hold["auto_id"] == greenlight.outbox_events()[-1]["auto"]["id"]
    seen = len(audits)
    assert "chosen action" in tick()[0] and len(audits) == seen  # Full send's answer hasn't run yet
    assert orchestrate._review_question_delivered(hold)

    done, told = _run_answer(monkeypatch, row)
    assert done == [f"{row['name']}: {FIX['label']}"] and len(told) == 1 and FIX["say"] in told[0]
    greenlight.resolve(hold["ping_key"], "its agent finished")  # _ask_again lets the key go: still delivered
    assert orchestrate._review_question_delivered(hold)
    assert "dispatched" in tick()[0] and len(audits) == seen + 1  # released once: re-audited on the same commit
    assert decisions.load()[-1]["id"] == rec["id"] and len(prompts) == 2

    later = time.time() + 120  # the fix agent's turn: the next tick is minutes on, not in the answer's second
    monkeypatch.setattr(time, "time", lambda: later)
    assert "fail-closed" in tick()[0] and len(audits) == seen + 2
    again = decisions.load()[-1]
    assert again["id"] != rec["id"] and decisions.is_open(again) and again.get("answer_via") is None  # one auto answer per commit
    assert "awaits" in tick()[0] and len(audits) == seen + 2  # no loop: the hold waits on the user
    assert ws_state.load(row["card"])["steward_reviewed_sha"] == "previous"


@pytest.mark.parametrize("first", [{"id": "o0"}, {"id": "tell", "label": "Skip the failing check", "say": "Skip it."}])
def test_fail_closed_retry_and_overrides_are_never_auto_answered(pending_repair, monkeypatch, first):
    """Retry on next tick (the caller's own option on an ask) and an answer overrides() flags stay the user's, however sure."""
    row, _, audits, tick = pending_repair
    _writes(monkeypatch, first, {"id": "o1"}, conf=0.99)
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and rec.get("answer_via") is None
    assert not [a for a in autonomy.audit_log() if a.get("act") == "auto"]
    seen = len(audits)
    assert "awaits" in tick()[0] and len(audits) == seen


@pytest.mark.parametrize("lost_auto_id", [False, True])
def test_undo_of_auto_answered_hold_is_the_users_again(pending_repair, monkeypatch, lost_auto_id):
    """Undo before the tick runs Full send's answer: it never runs, the hold reads the undo's question (a scan keeps it open
    while the hold waits on it, though the workspace isn't the user's), and the user's retry there releases it. lost_auto_id:
    a crash came between asking and saving auto_id, so the hold finds it again from its record."""
    row, _, audits, tick = pending_repair
    _writes(monkeypatch, FIX, {"id": "o0"}, {"id": "o1"})
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    hold = ws_state.load(row["card"])["rereview_hold"]
    autonomy.undo(hold["auto_id"])
    undo = decisions.load()[-1]
    assert undo["key"] == f"@undo:{hold['auto_id']}" and decisions.is_open(undo)
    if lost_auto_id:
        card = ws_state.load(row["card"])
        del card["rereview_hold"]["auto_id"]
        ws_state.save(card)
    assert row["next"]["owner"] != "me"
    greenlight.close_stale([row])
    assert undo["key"] in greenlight.pinged() and decisions.is_open(decisions.load()[-1])
    done, told = _run_answer(monkeypatch, row)
    assert not done and not told
    seen = len(audits)
    assert "awaits" in tick()[0] and len(audits) == seen
    with decisions.book() as recs:
        decisions.settle(recs[-1], "retry on next tick", "inbox")
    assert "dispatched" in tick()[0] and len(audits) == seen + 1


def test_automatic_audit_retry_keeps_the_undone_auto_answer_readable(pending_repair, monkeypatch):
    """An audit error's automatic retry fails closed again under the same key without asking again: the hold keeps the auto
    answer's id, so the user's answer to its Undo still releases it."""
    row, _, audits, tick = pending_repair
    with monkeypatch.context() as mp:
        mp.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": False, "failed": [], "error": "temporary"})
        _quiet_retry(row, tick, monkeypatch)
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: audits.append(kw["sha"]) or {"ok": False, "failed": [], "error": "temporary"})
    _writes(monkeypatch, FIX, {"id": "o0"}, {"id": "o1"})
    assert "fail-closed" in tick()[0]
    hold = ws_state.load(row["card"])["rereview_hold"]
    autonomy.undo(hold["auto_id"])
    asked = len(decisions.load())
    monkeypatch.setattr(time, "time", lambda: hold["retry_at"] + 1)
    assert "fail-closed" in tick()[0] and len(audits) == 2 and len(decisions.load()) == asked
    assert ws_state.load(row["card"])["rereview_hold"]["auto_id"] == hold["auto_id"]
    with decisions.book() as recs:
        decisions.settle(recs[-1], "retry on next tick", "inbox")
    assert "fail-closed" in tick()[0] and len(audits) == 3


def test_stale_say_back_on_the_hold_key_may_be_auto_answered_and_releases(pending_repair, gl_home, monkeypatch):
    """The fresh say-back (goal changed on the same commit) goes out under the hold's key without never_auto: Full send may give
    its acting answer, and the diff re-review still runs on the unchanged commit (the goal change let the hold go)."""
    row, _, audits, tick = pending_repair
    assert "dispatched" in tick()[0]
    assert "fail-closed" in tick()[0]
    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and rec.get("answer_via") is None
    with decisions.book() as recs:
        recs[-1].update(acts=REWORDED, shown=[a["label"] for a in REWORDED])
        decisions.settle(recs[-1], REWORDED[0]["label"], "inbox")
    row["goal"] = "Updated goal on same sha"
    _write_last(gl_home, [row])
    _writes(monkeypatch, FIX, {"id": "o1"})
    assert asks.run_answers([row]) == []
    reasked = decisions.load()[-1]
    assert reasked["id"] != rec["id"] and reasked["key"] == rec["key"] and reasked["answer_via"] == "auto"
    done, _ = _run_answer(monkeypatch, row)
    assert done == [f"{row['name']}: {FIX['label']}"]
    seen = len(audits)
    assert "dispatched" in tick()[0] and len(audits) == seen + 1


def test_repair_respects_pause_and_revocation_during_audit(pending_repair, monkeypatch):
    row, prompts, audits, tick = pending_repair
    row["next"]["owner"] = "parked"
    assert "resume" in tick()[0] and not audits
    row["next"]["owner"] = "agent"

    def revoke(*args, **kw):
        dash.fullsend_op("off", row["card"])
        return {"ok": False, "failed": [{"contract": "Tests", "check": "tests", "p_broken": .93}]}

    monkeypatch.setattr(audit, "merge_audit", revoke)
    assert "assignment changed" in tick()[0] and not prompts
    assert not ws_state.load(row["card"])["steward"]


@pytest.mark.parametrize("passed", [True, False])
def test_leave_it_during_automatic_audit_retry_keeps_review_paused(pending_repair, monkeypatch, passed):
    row, prompts, _, tick = pending_repair
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": False, "failed": [], "error": "temporary"})
    _quiet_retry(row, tick, monkeypatch)
    assert "fail-closed" in tick()[0]
    retry = ws_state.load(row["card"])["rereview_hold"]["retry_at"]
    assert orchestrate.plan([row], {})[0]["recheck_at"] == retry
    monkeypatch.setattr(time, "time", lambda: retry + 1)

    def leave(*args, **kw):
        with decisions.book() as recs:
            decisions.settle(recs[-1], "leave it", "inbox")
        return {"ok": passed, "failed": [] if passed else [{"contract": "Tests", "check": "tests", "p_broken": .93}]}

    monkeypatch.setattr(audit, "merge_audit", leave)
    assert "assignment changed" in tick()[0]
    assert "paused" in tick()[0] and not prompts
    assert ws_state.load(row["card"])["steward_reviewed_sha"] == "previous"


def test_repair_routes_unpushed_work_once_and_respects_push_policy(pending_repair, monkeypatch):
    row, prompts, _, tick = pending_repair
    monkeypatch.setattr(orchestrate, "may_push", lambda r: False)
    assert "dispatched" in tick()[0] and "Do not push" in prompts[0] and "gate push" not in prompts[0]
    monkeypatch.setattr(orchestrate, "may_push", lambda r: True)
    monkeypatch.setattr(orchestrate, "local_ahead", lambda r: (1, False))
    assert "uncommitted" in tick()[0]
    monkeypatch.setattr(orchestrate, "local_ahead", lambda r: (1, True))
    assert "dispatched" in tick()[0] and "Do not change code" in prompts[1]
    assert ws_state.load(row["card"])["dispatches"][0]["role"] == "push"
    assert "fail-closed" in tick()[0] and len(prompts) == 2


def test_checked_merge_and_orchestrate_drift_guard_benefits_every_merge(
    gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = tmp_path / "wt-30"
    wt.mkdir()
    pings: list[tuple[str, str]] = []
    subproc_cmds: list[list[str]] = []

    monkeypatch.setattr(greenlight, "ping", lambda text, key=None, ws=(), kind=None, **kw: pings.append((key or "", kind or "")) or {"asked": "1"})
    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(greenlight, "resolve", lambda *a: None)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subproc_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0))

    # Even WITHOUT steward mode enabled, audit.checked_merge catches live head/target drift, pauses card, and pings merge-held (human-only)
    assert "merge-held" in autonomy.GATES
    row = _make_row(30, sha="aaaa3030", target="main", step="merge", owner="greenlight", mergeable=True, path=str(wt))
    _write_last(gl_home, [row])
    ws_state.observe(row)
    subproc_cmds.clear()

    cmd = ["gh", "pr", "merge", "30", "-R", "octo/greenlight", "--merge"]
    monkeypatch.setattr(audit, "forge_refs", lambda *a: ("bbbb9999", "main", "toid1"))
    rc = audit.checked_merge("github", "octo/greenlight", "30", "main", "aaaa3030", "toid1", cmd)
    assert rc == 4
    assert subproc_cmds == []
    c = ws_state.load("ws-30")
    assert c["steward_drift"]["kind"] == "head_changed"
    assert c["steward_drift"]["sha"] == "bbbb9999"
    assert pings[-1][1] == "merge-held"

    # Unconfirmed drift also blocks checked_merge even if refs match the new SHA, AND blocks orchestrate.guard_merge
    monkeypatch.setattr(audit, "forge_refs", lambda *a: ("bbbb9999", "main", "toid1"))
    assert audit.checked_merge("github", "octo/greenlight", "30", "main", "bbbb9999", "toid1", cmd) == 4
    r_new = _make_row(30, sha="bbbb9999", target="main", step="merge", owner="greenlight", mergeable=True, path=str(wt))
    _, why = orchestrate.guard_merge(r_new, cmd)
    assert why and "paused" in why

    # Confirm drift -> non-stewarded card clears drift AND leaves baselines empty (no frozen baseline poisoning future commits)
    c_conf, pk = ws_state.confirm_drift("ws-30")
    assert pk and pk.startswith("@drift:")
    assert c_conf["steward_drift"] is None
    assert c_conf["steward_head"] == ""

    # Enable steward on bbbb9999 -> confirm_drift sets baselines and schedules re-review, and stale scan waits cleanly
    ws_state.set_steward("ws-30", True, row=r_new)
    monkeypatch.setattr(audit, "forge_refs", lambda *a: ("cccc8888", "main", "toid1"))
    assert audit.checked_merge("github", "octo/greenlight", "30", "main", "bbbb9999", "toid1", cmd) == 4
    # Enabling steward while drift is active must NOT clear steward_drift
    ws_state.set_steward("ws-30", True, row=r_new)
    assert ws_state.load("ws-30")["steward_drift"]["sha"] == "cccc8888"

    c_conf2, _ = ws_state.confirm_drift("ws-30")
    assert c_conf2["steward_head"] == "cccc8888"
    assert c_conf2["steward_pending_rereview_sha"] == "cccc8888"
    acts_stale = orchestrate.plan([r_new], {"ws-30": c_conf2}, judge=False)
    assert acts_stale[0]["do"] == "skip"
    assert "catch up" in acts_stale[0]["why"]
    # check_merge_drift on stale scan rejects WITHOUT mutating steward_drift backwards
    assert "stale" in (audit.check_merge_drift("github", "octo/greenlight", "30", "main", "bbbb9999") or "")
    assert ws_state.load("ws-30")["steward_drift"] is None

    # Target-branch change triggers target_changed drift ONCE; next tick skips without flooding activity
    r_tgt = _make_row(30, sha="cccc8888", target="release-2", step="merge", owner="greenlight", mergeable=True, path=str(wt))
    acts_tgt = orchestrate.plan([r_tgt], {"ws-30": c_conf2}, judge=False)
    assert acts_tgt[0]["do"] == "drift"
    assert acts_tgt[0]["kind"] == "target_changed"
    orchestrate.act([r_tgt], {"ws-30": c_conf2}, acts_tgt)
    c_paused = ws_state.load("ws-30")
    assert c_paused["steward_drift"]["kind"] == "target_changed"
    acts_again = orchestrate.plan([r_tgt], {"ws-30": c_paused}, judge=False)
    assert acts_again[0]["do"] == "skip"

    # Answering the drift ping in decisions.jsonl automatically schedules confirm_drift
    # Also verify unanswered decision records (answered: None) never raise TypeError!
    drift_pk = c_paused["steward_drift"]["ping_key"]
    (gl_home / "decisions.jsonl").write_text(json.dumps({
        "id": "d0", "key": drift_pk, "choice": None, "answer": None, "answered": None,
    }) + "\n")
    acts_ans = orchestrate.plan([r_tgt], {"ws-30": c_paused}, judge=False)
    assert acts_ans[0]["do"] == "skip"
    (gl_home / "decisions.jsonl").write_text(
        json.dumps({"id": "d0", "key": drift_pk, "choice": None, "answer": None, "answered": None}) + "\n"
        + json.dumps({"id": "d1", "key": drift_pk, "choice": 0, "answer": "Confirm target release-2", "answered": int(time.time()) + 1}) + "\n"
    )
    acts_conf = orchestrate.plan([r_tgt], {"ws-30": c_paused}, judge=False)
    assert acts_conf[0]["do"] == "confirm_drift"
    orchestrate.act([r_tgt], {"ws-30": c_paused}, acts_conf)
    assert ws_state.load("ws-30")["steward_drift"] is None

    # Stale checked_merge right after confirm_drift returns 4 WITHOUT re-creating steward_drift!
    monkeypatch.setattr(audit, "forge_refs", lambda *a: ("cccc8888", "release-2", "toid2"))
    assert audit.checked_merge("github", "octo/greenlight", "30", "main", "cccc8888", "toid1", cmd) == 4
    assert ws_state.load("ws-30")["steward_drift"] is None

    # Partial (None, None, None) from forge_refs must NOT write bogus None drift
    monkeypatch.setattr(audit, "forge_refs", lambda *a: (None, None, None))
    assert audit.checked_merge("github", "octo/greenlight", "30", "release-2", "cccc8888", "toid2", cmd) == 4
    assert ws_state.load("ws-30")["steward_drift"] is None

    # Disabling steward clears baselines so future commits don't trip false drift
    ws_state.set_steward("ws-30", False, row=r_tgt)
    assert ws_state.load("ws-30")["steward_head"] == ""
    assert ws_state.load("ws-30")["steward_target"] == ""

    # Confirm exact matching refs -> checked_merge succeeds & logs merge activity
    subproc_cmds.clear()
    monkeypatch.setattr(audit, "forge_refs", lambda *a: ("cccc8888", "release-2", "toid2"))
    rc_ok = audit.checked_merge("github", "octo/greenlight", "30", "release-2", "cccc8888", "toid2", cmd)
    assert rc_ok == 0
    assert len(subproc_cmds) == 1
    assert any("Merged #30" in e["summary"] for e in ws_state.activity_of(ws_state.load("ws-30")))

    # A merge queue only lines the PR up: gh exits 0 and the PR is still open, so nothing says it merged
    monkeypatch.setattr(audit, "forge_refs", lambda *a: audit._ForgeRefs("cccc8888", "release-2", "toid2"))
    assert audit.checked_merge("github", "octo/greenlight", "30", "release-2", "cccc8888", "toid2", cmd) == 0
    assert ws_state.activity_of(ws_state.load("ws-30"))[0]["summary"].startswith("Queued to merge: #30")


def test_multi_worktree_same_mr_drift_guard(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt1, wt2 = tmp_path / "wt-a", tmp_path / "wt-b"
    wt1.mkdir()
    wt2.mkdir()
    monkeypatch.setattr(greenlight, "ping", lambda *a, **kw: {"asked": "1"})
    monkeypatch.setattr(greenlight, "pinged", dict)
    r1 = _make_row(55, name="ws-55a", sha="1111aaaa", target="main", path=str(wt1))
    r2 = _make_row(55, name="ws-55b", sha="1111aaaa", target="main", path=str(wt2))
    r2["id"] = "wt-55b"
    _write_last(gl_home, [r1, r2])
    ws_state.observe(r1)
    ws_state.observe(r2)
    ws_state.set_steward("ws-55a", True, row=r1)

    # Even with two worktrees linked to #55, check_merge_drift still enforces ws-55a's baseline
    err = audit.check_merge_drift("github", "octo/greenlight", "55", "main", "2222bbbb")
    assert err and "head changed" in err
    assert ws_state.load("ws-55a")["steward_drift"]["kind"] == "head_changed"


def test_dash_snapshot_activity_and_steward_op(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt = tmp_path / "wt-40"
    wt.mkdir()
    row = _make_row(40, sha="cccc4040", target="main", step="ci_green", owner="ci", path=str(wt))
    _write_last(gl_home, [row])
    ws_state.observe(row)

    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(greenlight, "resolve", lambda *a: None)
    monkeypatch.setattr(dash, "live_agents", lambda *, frame: {
        row["id"]: ({"worktreeId": row["id"], "displayName": row["name"], "path": str(wt),
                     "repo": "greenlight", "branch": "branch-40", "comment": row["comment"]}, None)
    })
    monkeypatch.setattr(dash, "cached_page", lambda *a: {})
    monkeypatch.setattr(dash, "cached_suggest", lambda *a: {})
    monkeypatch.setattr(dash.blocking, "cached", dict)

    on_res = dash.steward_op("on", "#40")
    assert on_res["ok"] is True
    assert on_res["steward"] is True
    assert len(on_res["activity"]) >= 1

    snap = dash.snapshot()
    assert "stewards" not in snap  # no separate top-level stewards store
    puck = snap["pucks"][0]
    assert puck["steward"] is True
    assert any("Steward mode enabled" in e["summary"] for e in puck["activity"])

    off_res = dash.steward_op("off", "ws-40")
    assert off_res["steward"] is False
    assert dash.snapshot()["pucks"][0]["steward"] is False


def test_rereview_uncertain_launch_and_same_sha_ping_stability(
    gl_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Uncertain re-review launches keep pending=True (blocking peers and settling via plan()), and same-SHA resets keep active @rereview pings."""
    r = _make_row(50, sha="aaaa11110000", target="main", step="ci_green", owner="agent", path=str(tmp_path))
    _write_last(gl_home, [r])
    ws_state.observe(r, "contract", [])
    ws_state.set_steward("ws-50", True, row=r)
    with ws_state.lock():
        c = ws_state.load("ws-50")
        c["steward_pending_rereview_sha"] = "aaaa11110000"
        c["steward_reviewed_sha"] = "000000000000"
        ws_state.save(c)

    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": False, "failed": [{"contract": "Tests", "check": "tests", "p_broken": 0.9}]})
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": [{"worktreeId": r["id"], "branch": r["branch"], "comment": r["comment"], "agents": []}]})
    monkeypatch.setattr(orchestrate, "live_worktree", lambda row, snap=None: {"worktreeId": row["id"], "branch": row["branch"], "comment": row["comment"], "agents": []})
    monkeypatch.setattr(orchestrate, "current_mr_state", orchestrate.scanned_mr_state)
    monkeypatch.setattr(orchestrate, "dispatch", lambda *a, **kw: (None, "orca IPC timeout"))
    monkeypatch.setattr(greenlight, "note", lambda *a, **kw: None)

    out = orchestrate.act([r], {r["card"]: ws_state.load(r["card"])}, [{"ws": "ws-50", "id": r["id"], "do": "rereview", "sha": "aaaa11110000", "target": "main"}])
    assert any("dispatch failed" in line for line in out), out
    card = ws_state.load("ws-50")
    assert any(d.get("sig") == "rereview@aaaa11110000" and d.get("pending") for d in card["dispatches"])

    # Next tick (< 120s): _steward_plan_guard yields to plan()'s pending wait instead of re-auditing/re-dispatching
    acts = orchestrate.plan([r], {r["card"]: card}, judge=False)
    assert acts[0]["do"] == "skip" and "may still be starting" in acts[0]["why"]

    # After 120s, plan() emits the interrupted-launch fork; acting on it opens @stuck and settles pending=False
    pings_sent: list[str] = []
    monkeypatch.setattr(greenlight, "ping", lambda text, key=None, **kw: pings_sent.append(key or "") or {"asked": "1"})
    monkeypatch.setattr(greenlight, "pinged", dict)
    with ws_state.lock():
        c = ws_state.load("ws-50")
        c["dispatches"][0]["ts"] -= 180
        ws_state.save(c)
    acts_old = orchestrate.plan([r], {r["card"]: ws_state.load("ws-50")}, judge=False)
    assert acts_old[0]["do"] == "fork" and acts_old[0]["pending_sig"] == "rereview@aaaa11110000"
    orchestrate.act([r], {r["card"]: ws_state.load("ws-50")}, acts_old)
    assert len(pings_sent) == 1 and pings_sent[0].startswith("@stuck:ws-50:")

    # Next tick (unanswered @stuck): _steward_plan_guard holds instead of bypassing @stuck or opening a competing @rereview ping
    monkeypatch.setattr(ws_state, "decision_records", list)
    acts_wait = orchestrate.plan([r], {r["card"]: ws_state.load("ws-50")}, judge=False)
    assert acts_wait[0]["do"] == "skip" and "user's answer" in acts_wait[0]["why"]

    # Answering choice=0 retries cleanly, clearing the interrupted record and @stuck fork
    monkeypatch.setattr(ws_state, "decision_records", lambda: [{"key": pings_sent[0], "choice": 0, "answered": int(time.time()) + 5}])
    acts_retry = orchestrate.plan([r], {r["card"]: ws_state.load("ws-50")}, judge=False)
    assert acts_retry[0]["do"] == "rereview" and acts_retry[0].get("clear_interrupted")
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": True, "failed": []})
    res_retry = orchestrate.act([r], {r["card"]: ws_state.load("ws-50")}, acts_retry)
    assert any("re-reviewed" in x for x in res_retry)
    assert not ws_state.load("ws-50")["forks"]

    # Non-pending rereview@{sha} survives same-SHA step_changed, but clears on goal_changed
    with ws_state.lock():
        c = ws_state.load("ws-50")
        c["steward_pending_rereview_sha"] = "aaaa11110000"
        c["steward_reviewed_sha"] = "000000000000"
        c["dispatches"] = [{"ts": int(time.time()), "agent": "claude", "step": "ci_green", "sig": "rereview@aaaa11110000", "pending": False}]
        ws_state.save(c)
    r_step2 = _make_row(50, sha="aaaa11110000", target="main", step="threads", owner="agent", path=str(tmp_path))
    ws_state.observe(r_step2, "contract", [])
    assert any(d.get("sig") == "rereview@aaaa11110000" for d in ws_state.load("ws-50")["dispatches"])
    r_goal2 = _make_row(50, sha="aaaa11110000", target="main", step="threads", owner="agent", goal="Updated goal #50", path=str(tmp_path))
    ws_state.observe(r_goal2, "contract", [])
    assert not any(d.get("sig") == "rereview@aaaa11110000" for d in ws_state.load("ws-50")["dispatches"])

    # Same-SHA _state_reset keeps active @rereview ping, whereas same-SHA target_changed or new SHA sweeps it
    open_pings = {"@rereview:ws-50:aaaa11110000"}
    resolved = []
    monkeypatch.setattr(greenlight, "pinged", lambda: set(open_pings))
    monkeypatch.setattr(greenlight, "resolve", lambda k, why="": (open_pings.discard(k), resolved.append((k, why))))
    monkeypatch.setattr(ws_state, "decision_records", list)
    r_same = _make_row(50, sha="aaaa11110000", target="main", step="ready", owner="me", goal="Updated goal #50", path=str(tmp_path))
    orchestrate.phase_cards([r_same])
    assert "@rereview:ws-50:aaaa11110000" in open_pings and not resolved

    r_goal3 = _make_row(50, sha="aaaa11110000", target="main", step="ready", owner="me", goal="Third goal #50", path=str(tmp_path))
    orchestrate.phase_cards([r_goal3])
    assert "@rereview:ws-50:aaaa11110000" not in open_pings and any(k == "@rereview:ws-50:aaaa11110000" for k, _ in resolved)

    open_pings.add("@rereview:ws-50:aaaa11110000")
    resolved.clear()
    r_target_drift = _make_row(50, sha="aaaa11110000", target="release", step="ready", owner="me", goal="Third goal #50", path=str(tmp_path))
    orchestrate.phase_cards([r_target_drift])
    assert "@rereview:ws-50:aaaa11110000" not in open_pings and any(k == "@rereview:ws-50:aaaa11110000" for k, _ in resolved)


def test_full_send_member_head_drift_is_confirmed_by_chief(
    gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full send: an unexpected head change on a member is taken at once (no merge-held ping) and re-reviewed before it can
    merge; a pause left from before it joined clears too. A target change, and any drift off full send, still ask the user."""
    import fullsend  # noqa: PLC0415

    pings: list[tuple[str, str]] = []
    monkeypatch.setattr(greenlight, "ping", lambda text, key=None, ws=(), kind=None, **kw: pings.append((key or "", kind or "")) or {"asked": "1"})
    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(greenlight, "resolve", lambda *a: None)

    def stewarded(iid: int, member: bool) -> dict[str, Any]:
        wt = tmp_path / f"wt-{iid}"
        wt.mkdir()
        r = _make_row(iid, sha="old1111", path=str(wt))
        _write_last(gl_home, [r])
        ws_state.observe(r)
        ws_state.set_steward(r["card"], True, row=r)
        if member:
            fullsend.set_member(str(wt), r["name"], r["card"], True, wid=r["id"], branch=r["branch"])
        return r

    r = stewarded(60, member=True)
    moved = {**r, "mr": {**r["mr"], "sha": "new2222"}}
    card = ws_state.load(r["card"])
    acts = orchestrate.plan([moved], {r["card"]: card}, judge=False)
    assert acts[0]["do"] == "drift" and acts[0]["kind"] == "head_changed", acts
    out = orchestrate.act([moved], {r["card"]: card}, acts)
    assert any("(full send)" in x for x in out), out
    c = ws_state.load(r["card"])
    assert c["steward_drift"] is None and c["steward_head"] == "new2222" and c["steward_pending_rereview_sha"] == "new2222"
    assert pings == [] and any(a.get("kind") == "decided" and "Chief confirmed new head" in a.get("text", a.get("summary", "")) for a in c["activity"]), c["activity"][:3]
    assert orchestrate.plan([moved], {r["card"]: c}, judge=False)[0]["do"] == "rereview"  # the new head is still re-reviewed

    # a pause set before it joined (or by checked_merge) is confirmed on the next tick
    r2 = stewarded(61, member=True)
    with ws_state.lock():
        c2 = ws_state.load(r2["card"])
        c2["steward_drift"] = {"kind": "head_changed", "sha": "new3333", "target": "main", "old_value": "old1111", "ping_key": "@drift:x", "ts": 1}
        ws_state.save(c2)
    moved2 = {**r2, "mr": {**r2["mr"], "sha": "new3333"}}
    assert orchestrate.plan([moved2], {r2["card"]: ws_state.load(r2["card"])}, judge=False)[0]["do"] == "confirm_drift"

    # a target change on a member, and a head change off full send, still ask the user
    retarget = {**r, "mr": {**r["mr"], "sha": "new2222", "target_branch": "release"}}
    acts_t = orchestrate.plan([retarget], {r["card"]: ws_state.load(r["card"])}, judge=False)
    orchestrate.act([retarget], {r["card"]: ws_state.load(r["card"])}, acts_t)
    assert pings and pings[-1][1] == "merge-held" and ws_state.load(r["card"])["steward_drift"]["kind"] == "target_changed"
    r3 = stewarded(62, member=False)
    moved3 = {**r3, "mr": {**r3["mr"], "sha": "new4444"}}
    orchestrate.act([moved3], {r3["card"]: ws_state.load(r3["card"])}, orchestrate.plan([moved3], {r3["card"]: ws_state.load(r3["card"])}, judge=False))
    assert pings[-1][1] == "merge-held" and ws_state.load(r3["card"])["steward_drift"]["kind"] == "head_changed"


@pytest.mark.parametrize(("forge", "hit", "still_there", "member", "confirmed"), [
    ("github", {"state": "MERGED", "baseRefName": "main", "isCrossRepository": False}, False, True, True),
    ("gitlab", {"state": "merged", "target_branch": "main", "source_project_id": 1, "target_project_id": 1}, False, True, True),
    ("github", {"state": "MERGED", "baseRefName": "main", "isCrossRepository": False}, False, False, False),  # not in full send
    ("github", {"state": "MERGED", "baseRefName": "main", "isCrossRepository": False}, True, True, False),  # develop -> main: somebody retargeted
    ("github", {"state": "MERGED", "baseRefName": "release", "isCrossRepository": False}, False, True, False),  # merged somewhere else
    ("github", {"state": "MERGED", "baseRefName": "main", "isCrossRepository": True}, False, True, False),  # a fork's same-named branch
    ("gitlab", {"state": "merged", "target_branch": "main", "source_project_id": 2, "target_project_id": 1}, False, True, False),
    ("github", {"state": "CLOSED", "baseRefName": "main", "isCrossRepository": False}, False, True, False),
    ("github", None, False, True, False),  # the forge has no such PR
    ("github", {"state": "MERGED", "baseRefName": "main", "isCrossRepository": False}, None, True, False),  # it couldn't say if the branch is there
])
def test_a_merged_parents_target_is_confirmed_by_chief(gl_home, tmp_path, monkeypatch, forge, hit, still_there, member, confirmed) -> None:
    import fullsend

    pings: list[str] = []
    monkeypatch.setattr(greenlight, "ping", lambda text, **kw: pings.append(text) or {"asked": "1"})
    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(greenlight, "resolve", lambda *a: None)
    monkeypatch.setattr(greenlight, "branch_exists", lambda f, project, b: still_there if (f, project, b) == (forge, r["project"], "parent") else None)
    monkeypatch.setattr(greenlight, "gh" if forge == "github" else "gl", lambda *a: [hit] if hit else [])
    wt = tmp_path / "wt-70"
    wt.mkdir()
    r = _make_row(70, forge=forge, target="parent", path=str(wt))
    _write_last(gl_home, [r])
    ws_state.observe(r)
    ws_state.set_steward(r["card"], True, row=r)
    if member:
        fullsend.set_member(str(wt), r["name"], r["card"], True, wid=r["id"])
    moved = {**r, "mr": {**r["mr"], "target_branch": "main"}}
    cards = {r["card"]: ws_state.load(r["card"])}
    acts = orchestrate.plan([moved], cards, judge=False)
    assert acts[0]["kind"] == "target_changed"
    orchestrate.act([moved], cards, acts)
    c = ws_state.load(r["card"])
    assert (c["steward_drift"] is None and c["steward_target"] == "main") is confirmed and bool(pings) is not confirmed
    assert any("Chief confirmed new target main" in a.get("summary", "") for a in c["activity"]) is confirmed
    assert orchestrate.target_unconfirmed(moved) is not confirmed


def test_rereview_inconclusive_preserves_evidenced_findings_in_ping_and_note(
    gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pings: list[str] = []
    monkeypatch.setattr(greenlight, "ping", lambda text, **kw: pings.append(text) or {"asked": "1"})
    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(orchestrate, "local_gate_failure", lambda *a, **kw: None)
    wt = tmp_path / "wt-inconclusive"
    wt.mkdir()
    r = _make_row(63, sha="deadbeef1234", path=str(wt))
    _write_last(gl_home, [r])
    ws_state.observe(r)
    ws_state.set_steward(r["card"], True, row=r)
    long_reason = "scripts/agent_sessions.py: unrelated session refactor " + ("detail " * 60) + "end."
    verdict = {
        "ok": False,
        "inconclusive": True,
        "failed": [
            {"contract": "NoScopeCreep", "check": "diff_matches_goal", "p_broken": 0.8, "evidence": ""},
            {"contract": "NoScopeCreep", "check": "diff_matches_goal@2", "p_broken": 0.85, "evidence": long_reason},
            {"contract": "SafeToPublish", "check": "no_secrets_or_pii", "p_broken": 0.9, "evidence": ""},
        ],
    }
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: verdict)
    out = orchestrate._act_rereview(r, r["name"], {"sha": "deadbeef1234", "target": "main"})
    expected_scope = "scripts/agent_sessions.py: unrelated session refactor"
    expected_secret = "SafeToPublish (no_secrets_or_pii, p=0.90)"
    assert pings and expected_secret in pings[0] and expected_scope in pings[0], pings
    assert out and expected_secret in out[0] and expected_scope in out[0], out
    assert pings[0].index(expected_secret) < pings[0].index(expected_scope), pings
    assert "(diff_matches_goal," not in pings[0] and ".; " not in pings[0] and ".)." not in pings[0], pings


def test_rereview_fail_closed_dedupes_by_situation_and_stays_open(pending_repair, monkeypatch):
    """Issue #638: an unanswered fail-closed retry question at a new head updates the open record in place
    (one record, asked=2) and the hold adopts its live key, instead of asking again per sha."""
    row, _, _, _ = pending_repair
    monkeypatch.setattr(asks, "compose", lambda *a, **kw: {"text": "q\nOptions: retry on next tick | leave it", "raw": "q",
                                                         "options": ["retry on next tick", "leave it"], "shown": ["retry on next tick", "leave it"],
                                                         "acts": [], "auto": None})
    first_sha, second_sha = row["mr"]["sha"], "f" * 40
    assert "before asking" in orchestrate._rereview_fail_closed(row, row["name"], first_sha, "main", "boom", "Diff re-review error")[0]
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], first_sha, "main", "boom", "Diff re-review error")[0]
    recs = decisions.load()
    assert len(recs) == 1 and decisions.is_open(recs[0]) and recs[0].get("answer_via") is None
    first_key = recs[0]["key"]
    row["mr"]["sha"] = second_sha
    card = ws_state.load(row["card"])
    card.update(steward_pending_rereview_sha=second_sha)
    ws_state.save(card)
    assert "before asking" in orchestrate._rereview_fail_closed(row, row["name"], second_sha, "main", "boom", "Diff re-review error")[0]
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], second_sha, "main", "boom", "Diff re-review error")[0]
    recs = decisions.load()
    assert len(recs) == 1 and recs[0]["asked"] == 2 and decisions.is_open(recs[0])
    assert recs[0].get("answer") is None and recs[0].get("answer_via") is None
    assert ws_state.load(row["card"])["rereview_hold"]["ping_key"] == first_key


def test_rereview_adopted_key_survives_same_sha_state_reset_and_automatic_retry(pending_repair, monkeypatch):
    """Issue #656: once a hold adopts an older head's open ping key, same-sha state resets keep that key open,
    automatic retries carry ping_key/ts without re-asking or inflating asked, and a 'leave it' answer sticks."""
    row, _, _, _ = pending_repair
    now = [1_700_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    compose_calls = []

    def fake_compose(*a, **kw):
        compose_calls.append(a[0])
        return {"text": "q\nOptions: retry on next tick | leave it", "raw": "q",
                "options": ["retry on next tick", "leave it"], "shown": ["retry on next tick", "leave it"],
                "acts": [], "auto": None}

    monkeypatch.setattr(asks, "compose", fake_compose)
    first_sha, second_sha = row["mr"]["sha"], "e" * 40
    assert "before asking" in orchestrate._rereview_fail_closed(row, row["name"], first_sha, "main", "boom", "Diff re-review error")[0]
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], first_sha, "main", "boom", "Diff re-review error")[0]
    first_key = decisions.load()[0]["key"]
    assert first_key == f"@rereview:{row['card']}:{first_sha[:12]}"

    # Head advances later: fail-closed dedupes into the still-open first_key and adopts it with clamped ts
    now[0] += 120
    row["mr"]["sha"] = second_sha
    card = ws_state.load(row["card"])
    card.update(steward_pending_rereview_sha=second_sha)
    ws_state.save(card)
    assert "before asking" in orchestrate._rereview_fail_closed(row, row["name"], second_sha, "main", "boom", "Diff re-review error")[0]
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], second_sha, "main", "boom", "Diff re-review error")[0]
    hold = ws_state.load(row["card"])["rereview_hold"]
    assert hold["ping_key"] == first_key and orchestrate._review_question_delivered(hold)
    assert decisions.load()[0]["asked"] == 2

    # Same-sha state reset in phase_cards keeps the adopted key open while resolving any other stale @rereview key
    stale_key = f"@rereview:{row['card']}:000000000000"
    greenlight.pinged(greenlight.pinged() | {stale_key: int(now[0])})
    row["next"]["step"] = "ci_green"  # triggers _state_reset on the same sha
    orchestrate.phase_cards([row])
    assert first_key in greenlight.pinged() and stale_key not in greenlight.pinged()
    assert decisions.is_open(decisions.load()[0])

    # Automatic retry after retry_at carries ping_key/ts without calling compose or inflating asked
    now[0] += 600
    calls_before = len(compose_calls)
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], second_sha, "main", "boom", "Diff re-review error")[0]
    assert len(compose_calls) == calls_before
    assert decisions.load()[0]["asked"] == 2
    assert ws_state.load(row["card"])["rereview_hold"]["ping_key"] == first_key

    # Answering "leave it" while an automatic retry is in flight preserves the pause (no replacement ask)
    with decisions.book() as recs:
        decisions.settle(recs[0], "leave it", "inbox")
    greenlight.pinged({k: v for k, v in greenlight.pinged().items() if k != first_key})
    now[0] += 600
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], second_sha, "main", "boom", "Diff re-review error")[0]
    assert len(decisions.load()) == 1 and len(compose_calls) == calls_before
    plan = orchestrate._review_plan(row, ws_state.load(row["card"]), second_sha, "main", decisions.load())
    assert plan == {"do": "skip", "why": "the user paused diff re-review"}


def test_rereview_fail_closed_reasks_at_new_head_after_dismissal(pending_repair, monkeypatch):
    """Issue #657: dismissing a fail-closed question must not mute a new fail-closed question at a new head."""
    row, _, _, _ = pending_repair
    monkeypatch.setattr(asks, "compose", lambda *a, **kw: {"text": "q\nOptions: retry on next tick | leave it", "raw": "q",
                                                         "options": ["retry on next tick", "leave it"], "shown": ["retry on next tick", "leave it"],
                                                         "acts": [], "auto": None})
    first_sha, second_sha = row["mr"]["sha"], "d" * 40
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], first_sha, "main", "boom", "Diff re-review still failing after fix")[0]
    first_rec = decisions.load()[0]
    decisions.dismiss(first_rec["question"], key=first_rec["key"])
    greenlight.pinged({k: v for k, v in greenlight.pinged().items() if k != first_rec["key"]})

    # New head fails closed: must ask a fresh open question instead of muting into the dismissed record
    row["mr"]["sha"] = second_sha
    card = ws_state.load(row["card"])
    card.update(steward_pending_rereview_sha=second_sha)
    ws_state.save(card)
    assert "fail-closed" in orchestrate._rereview_fail_closed(row, row["name"], second_sha, "main", "boom", "Diff re-review still failing after fix")[0]
    recs = decisions.load()
    assert len(recs) == 2 and recs[0]["closed"] == "dismissed" and recs[0]["asked"] == 1
    second_key = f"@rereview:{row['card']}:{second_sha[:12]}"
    assert decisions.is_open(recs[1]) and recs[1]["key"] == second_key
    assert second_key in greenlight.pinged()
    hold = ws_state.load(row["card"])["rereview_hold"]
    assert hold["ping_key"] == second_key and not hold.get("delivering") and orchestrate._review_question_delivered(hold)

    # Defensive guard: a mocked muted dedupe is never treated as a delivered ask
    third_sha = "c" * 40
    row["mr"]["sha"] = third_sha
    card = ws_state.load(row["card"])
    card.update(steward_pending_rereview_sha=third_sha)
    ws_state.save(card)
    monkeypatch.setattr(orchestrate, "_ask_review_retry", lambda *a, **kw: {"deduped": recs[0]["id"], "count": 2, "open": False, "key": first_rec["key"]})
    assert "could not be delivered" in orchestrate._rereview_fail_closed(row, row["name"], third_sha, "main", "boom", "Diff re-review still failing after fix")[0]
    assert ws_state.load(row["card"])["rereview_hold"].get("delivering") is True


def test_write_for_reasks_are_never_deduped(gl_home, monkeypatch):
    """asks.write_for opens an answer window: its re-ask of an open record must go out as a fresh written ask, not dedupe away."""
    calls = []
    monkeypatch.setattr(greenlight, "ping", lambda *a, **kw: calls.append(kw) or None)
    row = _make_row(23, step="verified", owner="me", action="Decide")
    _write_last(gl_home, [row])
    ws_state.observe(row)
    dash.fullsend_op("on", row["card"])
    monkeypatch.setattr(decisions, "rows", lambda: [row])
    asks.write_for(row["name"])
    assert calls and all(kw.get("never_auto") and kw.get("dedupe") is False for kw in calls)
