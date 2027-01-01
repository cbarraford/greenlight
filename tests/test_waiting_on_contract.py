"""End-to-end contract tests for structured `waiting_on` emission and Runway fallback parity (Issue #1190.1)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    import conflict_radar
    import fullsend
    import greenlight
    from dash_rpc import snapshot
    from gl_core import evaluator
    from orch import planner

    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(fullsend, "generation", lambda _r, **_kw: "g1")
    return home, greenlight, evaluator, conflict_radar, planner, snapshot


def _make_puck(
    snapshot: Any,
    row: dict[str, Any],
    *,
    card: dict[str, Any] | None = None,
    full_send: bool = True,
) -> dict[str, Any]:
    """Build a real dashboard puck via `dash_rpc.snapshot._dashboard_puck` without hitting disk or forge."""
    w = {
        "worktreeId": row["id"],
        "displayName": row["name"],
        "path": row["path"],
        "repo": row.get("repo") or row["project"],
        "branch": row.get("branch") or "feat-b",
        "comment": row.get("goal") or "",
        "agents": [],
    }
    frame = snapshot.DisplayFrame()
    frame.checklists = {row["project"]: {"stages": [], "options": {}}}
    hosts = mock.MagicMock()
    hosts.machines = {}
    hosts.misplaced.return_value = False
    members = {row["path"]: {"since": 1, "generation": "g1"}} if full_send else {}
    return snapshot._dashboard_puck(
        row, w, frame, hosts, members, card or {}, include_thumbs=False,
    )


def _run_dashboard_wait_say(pucks: list[dict[str, Any]]) -> list[str]:
    """Execute the actual `SIBLING` + `waitSay` logic from `app/dashboard.html` in Node."""
    html = (ROOT / "app" / "dashboard.html").read_text(encoding="utf-8")
    sib_m = re.search(r"^(const SIBLING = .+;)", html, re.MULTILINE)
    ws_m = re.search(r"^(function waitSay\(p\)\{[\s\S]*?^\})", html, re.MULTILINE) or re.search(
        r"^(const waitSay = .+;)", html, re.MULTILINE,
    )
    assert sib_m and ws_m, "could not locate SIBLING / waitSay in app/dashboard.html"
    js = "\n".join([
        "const short = (s, n) => s.length > n ? s.slice(0, n - 1) + '…' : s;",
        "const cap = s => s ? s[0].toUpperCase() + s.slice(1) : '';",
        sib_m.group(1),
        ws_m.group(1),
        f"const pucks = {json.dumps(pucks)};",
        "console.log(JSON.stringify(pucks.map(p => waitSay(p))));",
    ])
    proc = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_waiting_on_structured_contract_and_fallback_parity(env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every wait source emits structured `waiting_on` onto the puck AND preserves `waitSay` regex fallback parity."""
    _home, gl, evaluator, conflict_radar, planner, snapshot = env
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(gl, "lifecycle_opts", lambda _p: {})
    monkeypatch.setattr(gl, "lifecycle", lambda _p: ("default", ["mr_open", "ci_green", "merge"]))
    monkeypatch.setattr(gl, "repo_merge_method", lambda _p, _o=None: "merge")
    monkeypatch.setattr(gl, "forge_repo", lambda p: p)
    monkeypatch.setattr(gl, "_me", lambda: "alice")

    # 1. greenlight.after_holds (GitHub #42 and GitLab !17)
    base_gh = {"id": "w1", "name": "base-gh", "path": str(wt), "project": "org/repo", "repo": "org/repo",
               "forge": "github", "goal": "Base", "mr": {"iid": 42, "state": "opened", "ref": "#42"},
               "next": {"step": "ci_green", "owner": "ci", "action": "CI"}, "agent": {"state": "none", "type": None, "last": ""}}
    child_gh = {"id": "w2", "name": "child-gh", "path": str(wt), "project": "org/repo", "repo": "org/repo",
                "forge": "github", "goal": "Ship feature (after #42)", "mr": {"iid": 43, "state": "opened", "ref": "#43"},
                "next": {"step": "merge", "owner": "me", "action": "merge"}, "agent": {"state": "none", "type": None, "last": ""}}
    gl.after_holds([base_gh, child_gh])
    assert child_gh["next"]["waiting_on"] == {"kind": "merge", "ref": "#42"}
    puck_after_gh = _make_puck(snapshot, child_gh)
    assert puck_after_gh["waiting_on"] == {"kind": "merge", "ref": "#42"}
    assert puck_after_gh["owner"] == "dependency" and puck_after_gh["auto_parked"] is True

    base_gl = {**base_gh, "id": "w3", "forge": "gitlab", "mr": {"iid": 17, "state": "opened", "ref": "!17"}}
    child_gl = {**child_gh, "id": "w4", "forge": "gitlab", "goal": "Ship feature (after !17)",
                "next": {"step": "merge", "owner": "me", "action": "merge"}}
    gl.after_holds([base_gl, child_gl])
    assert child_gl["next"]["waiting_on"] == {"kind": "merge", "ref": "!17"}
    puck_after_gl = _make_puck(snapshot, child_gl)
    assert puck_after_gl["waiting_on"] == {"kind": "merge", "ref": "!17"}

    # 2. evaluator.check_merge + step_result + evaluate (stacked base MR)
    ws_stack = {"id": "w5", "name": "stacked-ws", "path": str(wt), "project": "org/repo", "repo": "org/repo",
                "forge": "github", "branch": "feat-top", "goal": "Stacked change"}
    mr_stack = {
        "iid": 20, "ref": "#20", "state": "opened", "author": {"username": "alice"},
        "detailed_merge_status": "mergeable", "target_branch": "feat-base", "_default_branch": "main",
        "_base_mr": 18, "has_conflicts": False, "pipeline": "success", "sha": "abc123",
    }
    hit = evaluator.check_merge(mr_stack, ws_stack, gl=gl)
    assert hit[0] == "dependency" and "waiting on #18 to merge first" in hit[1]
    nxt_stack = evaluator.step_result("org/repo", "merge", hit, "default", gl=gl, mr=mr_stack, ws=ws_stack)
    assert nxt_stack["waiting_on"] == {"kind": "merge", "ref": "#18"}
    with (
        mock.patch.object(gl, "intents", return_value={"is_held": False, "is_parked": False, "revisit_date": None, "paused_on": None}),
        mock.patch.object(gl, "stack_step", return_value=None),
        mock.patch.object(gl, "check", side_effect=lambda step, mr, ws, ms: hit if step == "merge" else None),
    ):
        eval_nxt = evaluator.evaluate(ws_stack, mr_stack, None, gl=gl)
    assert eval_nxt["waiting_on"] == {"kind": "merge", "ref": "#18"}
    row_stack = {**ws_stack, "mr": mr_stack, "next": eval_nxt, "agent": {"state": "none", "type": None, "last": ""}}
    puck_stack = _make_puck(snapshot, row_stack)
    assert puck_stack["waiting_on"] == {"kind": "merge", "ref": "#18"}

    # 3. evaluator.parked_step: paused_on (merge) and revisit_date (date)
    ws_pause = {**ws_stack, "id": "w6", "name": "paused-ws", "goal": "Wait for #99"}
    with mock.patch.object(gl, "intents", return_value={"is_held": False, "is_parked": False, "revisit_date": None, "paused_on": (99, "opened")}):
        nxt_pause = evaluator.parked_step(ws_pause, None, gl=gl)
    assert nxt_pause is not None and nxt_pause["waiting_on"] == {"kind": "merge", "ref": "#99"}
    row_pause = {**ws_pause, "mr": None, "next": nxt_pause, "agent": {"state": "none", "type": None, "last": ""}}
    puck_pause = _make_puck(snapshot, row_pause)
    assert puck_pause["waiting_on"] == {"kind": "merge", "ref": "#99"} and puck_pause["auto_parked"] is True

    ws_date = {**ws_stack, "id": "w7", "name": "snoozed-ws", "goal": "Revisit 2099-05-01"}
    with mock.patch.object(gl, "intents", return_value={"is_held": False, "is_parked": False, "revisit_date": "2099-05-01", "paused_on": None}):
        nxt_date = evaluator.parked_step(ws_date, None, gl=gl)
    assert nxt_date is not None and nxt_date["waiting_on"] == {"kind": "date", "until": "2099-05-01"}
    row_date = {**ws_date, "mr": None, "next": nxt_date, "agent": {"state": "none", "type": None, "last": ""}}
    puck_date = _make_puck(snapshot, row_date)
    assert puck_date["waiting_on"] == {"kind": "date", "until": "2099-05-01"} and puck_date["auto_parked"] is True

    # 4. Sibling deferral: conflict_radar.deferrals -> planner.wait_state -> card["full_send_wait"] -> _dashboard_puck
    base_sib = {
        "id": "b1", "name": "base-ws", "project": "org/repo", "forge": "github", "branch": "feat-base",
        "mr": {"iid": 12, "ref": "#12", "state": "opened", "target_branch": "main"},
        "next": {"step": "ci_green", "owner": "agent", "action": "fix ci"},
        "agent": {"state": "working", "type": "claude", "last": ""},
    }
    child_sib = {
        "id": "c1", "name": "child-ws", "path": str(wt), "project": "org/repo", "repo": "org/repo",
        "forge": "github", "branch": "feat-child", "goal": "Child",
        "mr": {"iid": 13, "ref": "#13", "state": "opened", "target_branch": "feat-base", "sha": "deadbeef"},
        "next": {"step": "no_conflicts", "owner": "agent", "action": "Rebase"},
        "agent": {"state": "none", "type": None, "last": ""},
    }
    def_map = conflict_radar.deferrals([base_sib, child_sib], {"conflict_radar": {"defer": True}})
    assert "c1" in def_map
    child_sib_deferred = {**child_sib, "_deferred": def_map["c1"]}
    st_sib, status_sib = planner.wait_state(child_sib_deferred, {"why": def_map["c1"]})
    assert st_sib == "sibling"
    assert planner.waiting_on_sibling(status_sib) == {"kind": "sibling", "name": "base-ws", "ref": "#12"}
    card_sib = {"full_send_wait": {"sha": "deadbeef", "step": "no_conflicts", "why": status_sib, "state": st_sib, "generation": "g1"}}
    puck_sib = _make_puck(snapshot, child_sib, card=card_sib, full_send=True)
    assert puck_sib["waiting_on"] == {"kind": "sibling", "name": "base-ws", "ref": "#12"}

    # Sibling deferral when base has no MR yet (no ref)
    base_noref = {**base_sib, "id": "b2", "name": "base-nomr", "mr": {"iid": 0, "state": "opened", "target_branch": "main"}}
    child_noref = {**child_sib, "id": "c2", "mr": {**child_sib["mr"], "target_branch": "feat-base"}}
    def_noref = conflict_radar.deferrals([base_noref, child_noref], {"conflict_radar": {"defer": True}})
    st_nr, status_nr = planner.wait_state({**child_noref, "_deferred": def_noref["c2"]}, {"why": def_noref["c2"]})
    assert st_nr == "sibling"
    card_nr = {"full_send_wait": {"sha": "deadbeef", "step": "no_conflicts", "why": status_nr, "state": st_nr, "generation": "g1"}}
    puck_sib_noref = _make_puck(snapshot, child_noref, card=card_nr, full_send=True)
    assert puck_sib_noref["waiting_on"] == {"kind": "sibling", "name": "base-nomr"}

    # 5. Verify `app/dashboard.html`'s `waitSay` on BOTH structured `waiting_on` AND stripped (older-host fallback) pucks.
    all_pucks = [puck_after_gh, puck_after_gl, puck_stack, puck_pause, puck_date, puck_sib, puck_sib_noref]
    expected_says = [
        "Waiting on #42 to merge",
        "Waiting on !17 to merge",
        "Waiting on #18 to merge",
        "Waiting on #99 to merge",
        "Parked until 2099-05-01",
        "Waiting on #12, which an agent is still changing",
        "Waiting on base-nomr, which an agent is still changing",
    ]
    assert _run_dashboard_wait_say(all_pucks) == expected_says
    # Structured `waiting_on` wins even when free-text `action`/`full_send_status` wording changes.
    reworded = [{**p, "action": "reworded prose", "full_send_status": "reworded status"} for p in all_pucks]
    assert _run_dashboard_wait_say(reworded) == expected_says
    # Older-host fallback: stripping `waiting_on` still matches every Python-generated `action`/`full_send_status`.
    stripped = [{k: v for k, v in p.items() if k != "waiting_on"} for p in all_pucks]
    assert _run_dashboard_wait_say(stripped) == expected_says

    # 6. Stale `next.waiting_on` carried over onto an active `owner == "working"` row must not leak onto the puck.
    working_row = {
        **child_gh,
        "id": "w8",
        "name": "working-now",
        "next": {**child_gh["next"], "owner": "working", "action": "agent running"},
        "agent": {"state": "working", "type": "claude", "last": ""},
    }
    puck_working = _make_puck(snapshot, working_row)
    assert "waiting_on" not in puck_working
