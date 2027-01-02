"""End-to-end coverage for issue #693: automatic Codex handoff when Claude hits a usage limit."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

_BOOT_HOME = tempfile.mkdtemp(prefix="gl-693-boot-")
os.environ.setdefault("GREENLIGHT_HOME", _BOOT_HOME)
os.environ.setdefault("GREENLIGHT_ME", "octo")
os.environ.setdefault("GREENLIGHT_MEMORY", tempfile.mkdtemp(prefix="gl-693-mem-"))

import ade_basement
import ade_common
import dash
import dashboard_rows
import greenlight
import harness
import harness_limits
import orchestrate
import ws_state

CLAUDE_WEEKLY_MENU = [
    "⏺ Should I migrate the old table or keep both?",
    "❯ Keep both and add a regression test",
    "You've hit your weekly limit · resets Dec 20, 2pm (America/New_York)",
    "What do you want to do?",
    "❯ 1. Stop and wait for limit to reset",
    "  2. Switch to extra usage",
    "Enter to confirm · Esc to cancel",
]

CLAUDE_5H_MENU = [
    "❯ Finish fixing the CI failures",
    "You've hit your 5-hour limit · resets 5pm (America/New_York)",
    "❯ 1. Stop and wait for limit to reset",
    "  2. Switch to extra usage",
]

CLAUDE_BARE_LIMIT_MENU = [
    "❯ Ship the patch",
    "You've hit your limit · resets 5pm (America/New_York)",
    "What do you want to do?",
    "❯ 1. Stop and wait for limit to reset",
    "     Pause until your quota resets",
    "  2. Switch to extra usage",
    "     Continue on pay-as-you-go billing",
    "Press enter to confirm or esc to cancel",
]

GENUINE_APPROVAL = [
    "You've hit your weekly limit · resets 5pm",
    "Switched to extra usage",
    "⏺ Bash(pytest)",
    "Do you want to run the following command?",
    "❯ 1. Yes",
    "  2. No",
]

GENUINE_QUESTION = [
    "You've hit your weekly limit · resets 5pm",
    "Which database migration should we keep?",
    "❯ 1. Migration A",
    "  2. Migration B",
]


@pytest.fixture
def env_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "gl"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setenv("GREENLIGHT_ME", "octo")
    monkeypatch.setenv("GREENLIGHT_MEMORY", str(tmp_path / "mem"))
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "ws")
    monkeypatch.setattr(orchestrate, "LOG", home / "log.jsonl")
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(orchestrate.harness, "unavailable", lambda _name: None)
    monkeypatch.setattr(orchestrate, "current_mr_state", orchestrate.scanned_mr_state)
    monkeypatch.setattr(orchestrate, "branch_has_open_mr", lambda _r: False)
    harness_limits.clear_caches()
    return home


def _row(
    name: str,
    *,
    step: str = "ci_green",
    action: str = "Fix CI (pipeline failed)",
    owner: str = "agent",
    agent: dict | None = None,
    nxt: dict | None = None,
    mr: dict | None = None,
    goal: str | None = None,
    comment: str = "",
) -> dict:
    r = {
        "id": f"id-{name}",
        "name": name,
        "path": "/nonexistent",
        "branch": name,
        "project": "octo/app",
        "forge": "github",
        "goal": goal or f"Merge #1: {name}",
        "comment": comment,
        "linked_mr": 1,
        "agent": agent or {"state": "done", "type": "claude", "pane_key": f"t:{name}", "last": ""},
        "next": {"step": step, "owner": owner, "action": action, **(nxt or {})},
        "life": {"at": "2.1"},
        "mr": {
            "iid": 1,
            "ref": "#1",
            "web_url": "https://example.test/pr/1",
            "title": name,
            "state": "opened",
            "role": "author",
            "sha": "abc123",
            "approved": False,
            "pipeline": "failed",
            "failed_jobs": [],
            "conflicts": False,
            "threads": 0,
            "todo_threads": [],
            "source_branch": name,
            "target_branch": "main",
            **(mr or {}),
        },
    }
    return orchestrate.keyed([r])[0]


def _diag_events(home: Path) -> list[dict]:
    p = home / "diag" / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def _usage(home: Path, **caps: float) -> None:
    now = time.time()
    data = {"p": {n: {"at": now, "windows": [{"label": "Week", "pct": 100.0, "resets": until}]}
                  for n, until in caps.items()}}
    (home / "usage.json").write_text(json.dumps(data))
    harness_limits.clear_caches()


def test_detects_claude_usage_limit_menu_and_distinguishes_genuine_prompts() -> None:
    for screen_lines in (CLAUDE_WEEKLY_MENU, CLAUDE_5H_MENU, CLAUDE_BARE_LIMIT_MENU):
        assert ade_common.prompt_ask(screen_lines) is None
        seen = ade_common.screen_state(screen_lines)
        assert seen["state"] == "rate_limited" and seen["prob"] >= greenlight.SURE, seen
        assert ade_basement._state("✳ Claude Code", screen_lines, "claude") == ("done", False)

    assert ade_common.extract_last_user_reply(CLAUDE_WEEKLY_MENU) == "Keep both and add a regression test"
    assert ade_common.extract_last_user_reply(CLAUDE_5H_MENU) == "Finish fixing the CI failures"

    # Genuine approval and genuine question after an older limit stay waiting_for_user
    assert ade_common.prompt_ask(GENUINE_APPROVAL) is not None
    assert ade_common.screen_state(GENUINE_APPROVAL)["state"] == "waiting_for_user"
    assert ade_basement._state("✳ Claude Code", GENUINE_APPROVAL, "claude") == ("waiting", False)

    assert ade_common.screen_state(GENUINE_QUESTION)["state"] == "waiting_for_user"
    assert ade_basement._state("✳ Claude Code", GENUINE_QUESTION, "claude") == ("waiting", False)


def test_post_reply_menu_recovers_multiple_active_workspaces_with_reply_and_board(
    env_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ms = int(time.time() * 1000)
    ws_a = _row(
        "ws-alpha",
        agent={
            "state": "waiting", "type": "claude", "pane_key": "t:alpha", "read_at": now_ms,
            "last": "Should I migrate the old table or keep both?",
            "said": "Should I migrate the old table or keep both?",
            "asking": {"kind": "question", "text": "Should I migrate the old table or keep both?"},
        },
    )
    ws_b = _row(
        "ws-beta",
        mr={"iid": 2, "ref": "#2", "web_url": "https://example.test/pr/2"},
        agent={
            "state": "done", "type": "claude", "pane_key": "t:beta", "read_at": now_ms,
            "last": "Should I finish fixing CI?",
            "said": "Should I finish fixing CI?",
        },
    )
    ws_b["linked_mr"] = 2
    # Stale unanswered ask recorded before the user replied
    greenlight.remember_ask(ws_a["id"], "Should I migrate the old table or keep both?")
    greenlight.remember_ask(ws_b["id"], "Should I finish fixing CI?")

    terms = {
        ws_a["id"]: [{"handle": "term-a", "agentIdentity": "claude", "tabId": "t", "leafId": "alpha", "lastOutputAt": now_ms}],
        ws_b["id"]: [{"handle": "term-b", "agentIdentity": "claude", "tabId": "t", "leafId": "beta", "lastOutputAt": now_ms}],
    }
    tails = {"term-a": CLAUDE_WEEKLY_MENU, "term-b": CLAUDE_5H_MENU}

    def fake_orca(*args):
        if args[:2] == ("terminal", "read"):
            h = args[args.index("--terminal") + 1]
            return {"terminal": {"tail": tails[h]}}
        if args[:2] == ("terminal", "list"):
            return {"terminals": [t for ts in terms.values() for t in ts]}
        return {"worktrees": []}

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    greenlight.agent_overlay(ws_a, terms)
    greenlight.agent_overlay(ws_b, terms)

    # Both workspaces cleared waiting/asking, recorded Claude's limit, extracted user reply, and queued Codex
    for ws, expected_reply in ((ws_a, "Keep both and add a regression test"), (ws_b, "Finish fixing the CI failures")):
        assert ws["agent"]["state"] == "done"
        assert "asking" not in ws["agent"]
        assert ws["agent"]["user_reply"] == expected_reply
        assert ws["next"]["owner"] == "agent"
        assert ws["next"]["agent"] == "codex"
        assert ws["next"]["quota_agent"] == "claude"
        assert "[claude out of tokens: dispatch with codex]" in ws["next"]["action"]
        assert not orchestrate.open_question(ws)

    assert harness.is_capped("claude") == "cooldown"

    # Board shows the handoff accurately even if native live inventory still calls the exhausted pane "waiting"
    board_row = dict(ws_a, agent=dict(ws_a["agent"]), next=dict(ws_a["next"]))
    dashboard_rows.update_agent(
        board_row,
        {"lastOutputAt": now_ms, "agents": [{"state": "waiting", "agentType": "claude", "paneKey": "t:alpha"}]},
        {"state": "waiting", "agentType": "claude", "paneKey": "t:alpha"},
        now_ms,
        False,
    )
    st, why = dashboard_rows.state_of(board_row)
    assert st == "queued" and "claude out of quota; handing off to codex" in why, (st, why)

    # Once lastOutputAt advances on that pane (e.g., user resumed in-pane and hit a new genuine prompt), don't suppress it
    resumed_row = dict(ws_a, agent=dict(ws_a["agent"]), next=dict(ws_a["next"]))
    dashboard_rows.update_agent(
        resumed_row,
        {"lastOutputAt": now_ms + 5000, "agents": [{"state": "waiting", "agentType": "claude", "paneKey": "t:alpha"}]},
        {"state": "waiting", "agentType": "claude", "paneKey": "t:alpha",
         "asking": {"kind": "command", "text": "Allow command?", "cmd": "pytest"}},
        now_ms + 5000,
        False,
    )
    assert dashboard_rows.state_of(resumed_row)[0] == "needs"

    # Orchestrator dispatches Codex once for each workspace, preserving the user reply and progress
    cards = {w["card"]: ws_state.observe(w)[0] for w in (ws_a, ws_b)}
    launched: list[tuple[str, str, str]] = []
    live_map = {
        ws_a["id"]: {"worktreeId": ws_a["id"], "branch": ws_a["branch"], "linkedPR": 1, "comment": "",
                     "agents": [{"state": "waiting", "agentType": "claude", "paneKey": "t:alpha"}]},
        ws_b["id"]: {"worktreeId": ws_b["id"], "branch": ws_b["branch"], "linkedPR": 2, "comment": "",
                     "agents": [{"state": "done", "agentType": "claude", "paneKey": "t:beta"}]},
    }
    monkeypatch.setattr(orchestrate, "_terminals_for", lambda r: terms.get(r["id"], []))
    monkeypatch.setattr(orchestrate, "live_worktree", lambda r, _snap=None: live_map[r["id"]])
    monkeypatch.setattr(orchestrate, "launch", lambda ag, wid, prompt, **_k: launched.append((ag, wid, prompt)))

    acts = orchestrate.plan([ws_a, ws_b], cards, judge=False)
    assert [a["do"] for a in acts] == ["dispatch", "dispatch"], acts
    done = orchestrate.act([ws_a, ws_b], cards, acts)
    assert len(launched) == 2
    assert all(ag == "codex" for ag, _, _ in launched)
    assert "Keep both and add a regression test" in launched[0][2]
    assert "role: build, step: ci_green" in launched[0][2]
    assert "Finish fixing the CI failures" in launched[1][2]
    assert all("dispatched codex" in line for line in done), done

    # Privacy-safe diag logs record reason, provider change, role, and outcome with no free text
    events = [e for e in _diag_events(env_home) if e.get("kind") == "guard" and e.get("did") == "handoff"]
    assert len(events) == 2
    for ev in events:
        assert ev["guard"] == "quota"
        assert ev["reason"] == "rate_limit"
        assert ev["harness"] == "claude"
        assert ev["to"] == "codex"
        assert ev["outcome"] == "dispatched"
        assert ev["role"] == "build"
        assert ev["step"] == "ci_green"
        assert "ws_h" in ev and not ev.get("dropped")
    raw_diag = (env_home / "diag" / "events.jsonl").read_text()
    assert "Keep both and add a regression test" not in raw_diag
    assert "ws-alpha" not in raw_diag


def test_duplicate_prevention_across_repeated_scans_concurrent_ticks_and_restart(
    env_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _row(
        "ws-dedupe",
        action="Fix CI [claude out of tokens: dispatch with codex]",
        nxt={"agent": "codex", "quota_agent": "claude"},
        agent={"state": "done", "type": "claude", "pane_key": "t:exhausted", "last": ""},
    )
    card = ws_state.observe(ws)[0]
    launched: list[str] = []
    monkeypatch.setattr(
        orchestrate, "live_worktree",
        lambda _r, _snap=None: {"worktreeId": ws["id"], "branch": ws["branch"], "linkedPR": 1, "comment": "", "agents": []},
    )
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"terminals": []} if a[:2] == ("terminal", "list") else {"worktrees": []})
    monkeypatch.setattr(orchestrate, "launch", lambda ag, *_a, **_k: launched.append(ag))

    # First tick dispatches Codex once
    acts = orchestrate.plan([ws], {ws["card"]: card}, judge=False)
    assert acts[0]["do"] == "dispatch"
    orchestrate.act([ws], {ws["card"]: card}, acts)
    assert launched == ["codex"]

    # Repeated scan / restart with the same exhausted pane: plan skips without dispatching again
    reloaded = ws_state.load(ws["card"])
    acts2 = orchestrate.plan([ws], {ws["card"]: reloaded}, judge=False)
    assert acts2[0]["do"] == "skip" and "already dispatched" in acts2[0]["why"], acts2

    # Concurrent tick trying to act on an already-planned dispatch is rejected by record_dispatch
    out = orchestrate.act_one(ws, ws["name"], acts[0], {ws["card"]: reloaded}, peers=[ws])
    assert "card assignment changed before launch" in out[0]
    assert launched == ["codex"]

    # Concurrent pending lock on a fresh card also rejects the second tick
    ws2 = _row("ws-concurrent")
    c2 = ws_state.observe(ws2)[0]
    sig2 = orchestrate.sig(ws2)
    tok = orchestrate.record_dispatch(ws2, sig2, expected=ws_state.situation_token(c2))
    assert tok is not False
    assert orchestrate.record_dispatch(ws2, sig2, expected=ws_state.situation_token(c2)) is False

    events = [e for e in _diag_events(env_home) if e.get("did") == "handoff" and e.get("outcome") == "duplicate_skipped"]
    assert events and events[-1]["harness"] == "claude" and events[-1]["to"] == "codex"


def test_rechecks_head_approvals_holds_and_completed_actions_before_dispatch(
    env_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _row(
        "ws-recheck",
        action="Fix CI [claude out of tokens: dispatch with codex]",
        nxt={"agent": "codex", "quota_agent": "claude"},
        agent={"state": "done", "type": "claude", "pane_key": "t:recheck", "last": ""},
    )
    card = ws_state.observe(ws)[0]
    launched: list[str] = []
    monkeypatch.setattr(orchestrate, "launch", lambda ag, *_a, **_k: launched.append(ag))
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"terminals": []} if a[:2] == ("terminal", "list") else {"worktrees": []})
    live_wt = {"worktreeId": ws["id"], "branch": ws["branch"], "linkedPR": 1, "comment": "", "agents": []}
    monkeypatch.setattr(orchestrate, "live_worktree", lambda _r, _snap=None: dict(live_wt))

    # 1. Head changed (completed action pushed a new commit)
    base_state = orchestrate.scanned_mr_state(ws)
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda _r: {**base_state, "sha": "newhead999"})
    out = orchestrate.act_one(ws, ws["name"], {"do": "dispatch", "sig": orchestrate.sig(ws)}, {ws["card"]: card}, peers=[ws])
    assert "changed since scan" in out[0] and not launched

    # 2. Approval changed
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda _r: {**base_state, "approved": True})
    out = orchestrate.act_one(ws, ws["name"], {"do": "dispatch", "sig": orchestrate.sig(ws)}, {ws["card"]: card}, peers=[ws])
    assert "changed since scan" in out[0] and not launched

    # 3. Hold / goal comment changed
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda _r: dict(base_state))
    live_wt["comment"] = "Hold until #700 merges (parked)"
    out = orchestrate.act_one(ws, ws["name"], {"do": "dispatch", "sig": orchestrate.sig(ws)}, {ws["card"]: card}, peers=[ws])
    assert "goal changed since scan" in out[0] and not launched

    stale_events = [e for e in _diag_events(env_home) if e.get("did") == "handoff" and e.get("outcome") == "stale_skipped"]
    assert len(stale_events) == 3


def test_role_preservation_for_verifier_handoff(env_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex", "agy"])
    ws = _row(
        "ws-verify",
        step="verified",
        action="Verify changes end to end [claude out of tokens: dispatch with codex]",
        nxt={"agent": "codex", "quota_agent": "claude"},
        agent={"state": "done", "type": "claude", "pane_key": "t:ver", "last": ""},
        mr={"verify": {"phase": "verify"}},
    )
    card = ws_state.observe(ws)[0]
    card["dispatches"] = [{"ts": 1, "agent": "agy", "step": "mr_open", "sig": "mr_open@abc123", "role": "build"}]
    ws_state.save(card)

    launched: list[tuple[str, str]] = []
    monkeypatch.setattr(
        orchestrate, "live_worktree",
        lambda _r, _snap=None: {"worktreeId": ws["id"], "branch": ws["branch"], "linkedPR": 1, "comment": "", "agents": []},
    )
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"terminals": []} if a[:2] == ("terminal", "list") else {"worktrees": []})
    monkeypatch.setattr(orchestrate, "launch", lambda ag, _wid, prompt, **_k: launched.append((ag, prompt)))
    monkeypatch.setattr(dash, "moves", lambda *_a, **_k: [{"kind": "verify", "prompt": "VERIFY PROMPT"}])

    acts = orchestrate.plan([ws], {ws["card"]: card}, judge=False)
    assert acts[0]["do"] == "dispatch"
    orchestrate.act([ws], {ws["card"]: card}, acts)
    assert len(launched) == 1
    assert launched[0][0] == "codex"
    assert launched[0][1].startswith("VERIFY PROMPT")
    assert "role: verify, step: verified" in launched[0][1]

    saved = ws_state.load(ws["card"])
    assert saved["dispatches"][0]["role"] == "verify"
    events = [e for e in _diag_events(env_home) if e.get("did") == "handoff" and e.get("outcome") == "dispatched"]
    assert events and events[-1]["role"] == "verify"


def test_codex_unavailable_shows_quota_block_retries_when_available_and_claude_resets(
    env_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    future = time.time() + 3600
    _usage(env_home, claude=future, codex=future + 600)
    now_ms = int(time.time() * 1000)
    terms = {"id-ws-block": [{"handle": "term-1", "agentIdentity": "claude", "tabId": "t", "leafId": "blk", "lastOutputAt": now_ms}]}
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"terminal": {"tail": CLAUDE_WEEKLY_MENU}} if a[:2] == ("terminal", "read") else {"worktrees": []})

    ws = _row("ws-block", agent={"state": "waiting", "type": "claude", "pane_key": "t:blk", "last": ""})
    greenlight.agent_overlay(ws, terms)
    assert ws["next"]["owner"] == "agent"
    assert ws["next"]["quota_blocked"] is True
    assert dashboard_rows.state_of(ws) == ("queued", "claude out of quota; waiting for reset")

    card = ws_state.observe(ws)[0]
    launched: list[str] = []
    pinged: list[tuple] = []
    monkeypatch.setattr(
        orchestrate, "live_worktree",
        lambda _r, _snap=None: {"worktreeId": ws["id"], "branch": ws["branch"], "linkedPR": 1, "comment": "", "agents": []},
    )
    monkeypatch.setattr(orchestrate, "launch", lambda ag, *_a, **_k: launched.append(ag))
    monkeypatch.setattr(greenlight, "ping", lambda *a, **k: pinged.append((a, k)))

    acts = orchestrate.plan([ws], {ws["card"]: card}, judge=False)
    done = orchestrate.act([ws], {ws["card"]: card}, acts)
    assert not launched and not pinged and any("out of quota" in d for d in done), (done, pinged)

    blocked_ev = [e for e in _diag_events(env_home) if e.get("did") == "handoff" and e.get("outcome") == "quota_blocked"]
    assert blocked_ev and blocked_ev[-1]["reason"] == "all_capped" and blocked_ev[-1]["to"] == "none"

    # Codex becomes available while Claude is still capped: next scan + tick dispatches Codex, skipping Claude
    _usage(env_home, claude=future)
    ws_retry = _row("ws-block", agent={"state": "waiting", "type": "claude", "pane_key": "t:blk", "last": ""})
    greenlight.agent_overlay(ws_retry, terms)
    assert not ws_retry["next"].get("quota_blocked")
    assert dashboard_rows.state_of(ws_retry) == ("queued", "claude out of quota; handing off to codex")

    card = ws_state.load(ws["card"])
    acts = orchestrate.plan([ws_retry], {ws_retry["card"]: card}, judge=False)
    orchestrate.act([ws_retry], {ws_retry["card"]: card}, acts)
    assert launched == ["codex"]

    # After Claude resets (usage cleared + cooldown cleared), Claude is eligible again
    (env_home / "usage.json").unlink(missing_ok=True)
    harness_limits.clear_limit("claude")
    assert harness.is_capped("claude") is None
    fresh = _row("ws-after-reset")
    launched.clear()
    agent, err = orchestrate.dispatch(fresh, ws_state.observe(fresh)[0])
    assert (agent, err, launched) == ("claude", "", ["claude"])


def test_backward_compat_with_legacy_last_json_row() -> None:
    legacy = {
        "id": "w-legacy",
        "name": "legacy",
        "project": "octo/app",
        "agent": {"state": "done", "type": "claude", "last": ""},
        "next": {"step": "ci_green", "owner": "agent", "action": "Fix CI [claude out of tokens: dispatch with codex]", "agent": "codex"},
        "mr": {"iid": 1, "sha": "abc", "target_branch": "main"},
    }
    assert dashboard_rows.state_of(legacy) == ("queued", "claude out of quota; handing off to codex")
    assert orchestrate.scanned_mr_state(legacy)["approved"] is None


def test_dash_answer_clears_asked_and_basement_fresh_rec_respects_rate_limit(
    env_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # dash.answer clears the answered question from asked.json
    greenlight.remember_ask("wt-ans", "Should I keep both tables?", created=1_700_000_000_000)
    assert "wt-ans" in greenlight.asked()
    fake_w = {"worktreeId": "wt-ans", "displayName": "ws-ans", "path": str(env_home)}
    fake_ag = {"state": "waiting", "agentType": "claude", "createdAt": 1_700_000_000_000, "stateStartedAt": 1_700_000_001_000}
    monkeypatch.setattr(dash, "waiting_term", lambda _n, done_ok=True: (fake_w, fake_ag, "%1", {"tail": [], "draft": ""}))
    monkeypatch.setattr(greenlight, "orca", lambda *_a, **_k: {"ok": True})
    res = dash.answer("ws-ans", "Keep both")
    assert res.get("ok") is True and "wt-ans" not in greenlight.asked()

    # ade_basement._pane_agent_status does not promote a freshly-recorded rate-limited Claude pane to "working"
    now_ms = int(time.time() * 1000)
    pane = {"handle": "%9", "title": "✳ Claude Code", "cmd": "claude", "pid": 0, "session": "s1"}
    recs = {"%9": {"harness": "claude", "ts": now_ms / 1000}}
    monkeypatch.setattr(ade_basement, "screen", lambda _h: CLAUDE_BARE_LIMIT_MENU)
    monkeypatch.setattr(ade_basement, "_pane_rec", lambda _p, _o, _r: recs["%9"])
    monkeypatch.setattr(ade_basement, "_live_shells", lambda _h, _pid=None: False)
    kind, state, prompt, shells, gone = ade_basement._pane_agent_status(pane, owner=str(env_home), recs=recs, now_ms=now_ms)
    assert (kind, state, prompt, shells, gone) == ("claude", "done", None, False, False)


def test_handoff_pane_preserved_when_verified_turn_rewrites_next(
    env_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _row(
        "ws-ver-fix",
        step="verified",
        action="Verify changes end to end [claude out of tokens: dispatch with codex]",
        nxt={"agent": "codex", "quota_agent": "claude"},
        agent={"state": "done", "type": "claude", "pane_key": "t:verfix", "last": ""},
        mr={"verify": {"phase": "verify"}},
    )
    card = ws_state.observe(ws)[0]
    launched: list[str] = []
    monkeypatch.setattr(
        orchestrate, "live_worktree",
        lambda _r, _snap=None: {"worktreeId": ws["id"], "branch": ws["branch"], "linkedPR": 1, "comment": "", "agents": []},
    )
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"terminals": []} if a[:2] == ("terminal", "list") else {"worktrees": []})
    monkeypatch.setattr(orchestrate, "launch", lambda ag, *_a, **_k: launched.append(ag))
    # Simulate _prepare_verified_turn rewriting r["next"] via as_builder_fix (stripping "out of tokens")
    gate = {"failed": {"name": "lint", "result": "fail", "rc": 1, "tail": "err"}}
    rewritten = orchestrate.as_builder_fix(ws, gate)
    monkeypatch.setattr(
        orchestrate, "_prepare_verified_turn",
        lambda _r, *_a, **_k: (rewritten, gate, [], None),
    )

    acts = orchestrate.plan([ws], {ws["card"]: card}, judge=False)
    orchestrate.act([ws], {ws["card"]: card}, acts)
    assert launched == ["codex"]
    saved = ws_state.load(ws["card"])
    assert saved["dispatches"][0].get("handoff_pane") == "t:verfix"
    # Second scan with same exhausted pane is skipped
    acts2 = orchestrate.plan([ws], {ws["card"]: saved}, judge=False)
    assert acts2[0]["do"] == "skip" and "already dispatched" in acts2[0]["why"]


def test_finished_handoff_allows_normal_path_on_newer_ci_and_respects_attempt_limit(
    env_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _row(
        "ws-handoff-retry",
        action="Fix CI [claude out of tokens: dispatch with codex]",
        nxt={"agent": "codex", "quota_agent": "claude"},
        agent={"state": "done", "type": "claude", "pane_key": "t:exhausted", "last": ""},
        mr={"failed_jobs": [{"name": "unit", "stage": "test", "url": "https://example.test/runs/1/job/101"}]},
    )
    card = ws_state.observe(ws)[0]
    s = orchestrate.sig(ws)
    old_ci = orchestrate.ci_jobs(ws)
    # Finished handoff dispatch on the same commit with an older CI run
    card["dispatches"] = [{
        "ts": int(time.time()) - 600,
        "agent": "codex",
        "step": "ci_green",
        "sig": s,
        "source": "orchestrate",
        "sha": ws["mr"]["sha"],
        "mr_iid": ws["mr"]["iid"],
        "assignment": ws_state.situation_token(card),
        "pending": False,
        "judged": True,
        "handoff_pane": "t:exhausted",
        "ci": old_ci,
    }]
    ws_state.save(card)

    # Newer red CI run on the same commit -> must NOT skip with "already dispatched"
    ws_newer = _row(
        "ws-handoff-retry",
        action="Fix CI [claude out of tokens: dispatch with codex]",
        nxt={"agent": "codex", "quota_agent": "claude"},
        agent={"state": "done", "type": "claude", "pane_key": "t:exhausted", "last": ""},
        mr={"failed_jobs": [{"name": "unit", "stage": "test", "url": "https://example.test/runs/2/job/202"}]},
    )
    acts = orchestrate.plan([ws_newer], {ws_newer["card"]: ws_state.load(ws_newer["card"])}, judge=False)
    assert acts[0]["do"] != "skip" or "already dispatched" not in acts[0].get("why", ""), acts
    # record_dispatch is not blocked either
    assert orchestrate.record_dispatch(ws_newer, s, expected=ws_state.situation_token(card)) is not False

    # While a handoff launch is pending or its agent is live, it still skips
    live_card = ws_state.load(ws_newer["card"])
    live_card["dispatches"] = [{
        **card["dispatches"][0],
        "ts": int(time.time()) - 600,
        "judged": False,
        "ci": orchestrate.ci_jobs(ws_newer),
    }]
    ws_state.save(live_card)
    ws_working = {**ws_newer, "agent": {"state": "working", "type": "codex", "pane_key": "t:exhausted", "last": ""}}
    acts_live = orchestrate.plan([ws_working], {ws_working["card"]: live_card}, judge=False)
    assert acts_live[0]["do"] == "skip" and "already dispatched" in acts_live[0]["why"], acts_live
    # Even if CI updates mid-run while the handoff agent is still working, it still skips
    ws_working_new_ci = {
        **ws_working,
        "mr": {**ws_working["mr"], "failed_jobs": [{"name": "unit", "stage": "test", "url": "https://example.test/runs/3/job/303"}]},
    }
    acts_live_new_ci = orchestrate.plan([ws_working_new_ci], {ws_working_new_ci["card"]: live_card}, judge=False)
    assert acts_live_new_ci[0]["do"] == "skip" and "already dispatched" in acts_live_new_ci[0]["why"], acts_live_new_ci

    # Attempt limit still applies once MAX_SAME_STEP - 1 dispatches (including the handoff agent) have failed
    ws_limit = _row(
        "ws-handoff-limit",
        action="Fix CI [claude out of tokens: dispatch with codex]",
        nxt={"agent": "codex", "quota_agent": "claude"},
        agent={"state": "done", "type": "claude", "pane_key": "t:exhausted", "last": ""},
        mr={"failed_jobs": [{"name": "unit", "stage": "test", "url": "https://example.test/runs/2/job/202"}]},
    )
    card_limit = ws_state.observe(ws_limit)[0]
    s_lim = orchestrate.sig(ws_limit)
    card_limit["dispatches"] = [
        {**card["dispatches"][0], "sig": s_lim, "assignment": ws_state.situation_token(card_limit), "agent": "codex"}
        for _ in range(orchestrate.MAX_SAME_STEP - 1)
    ]
    ws_state.save(card_limit)
    acts_lim = orchestrate.plan([ws_limit], {ws_limit["card"]: card_limit}, judge=False)
    assert acts_lim[0]["do"] == "fork", acts_lim
