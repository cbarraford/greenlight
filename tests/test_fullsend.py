"""Full send: membership, the model setting, the dashboard op, routing, Chief's calls, the merge and the per-workspace log."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import autonomy  # noqa: E402
import dash  # noqa: E402
import decide  # noqa: E402
import fullsend  # noqa: E402
import greenlight  # noqa: E402
import orchestrate  # noqa: E402
import ws_state  # noqa: E402


def _row(path: str, name: str = "ws-7", step: str = "ci_green") -> dict[str, Any]:
    return {"id": "wt-7", "name": name, "card": name, "path": path, "forge": "github", "project": "octo/greenlight",
            "repo": "greenlight", "branch": "b7", "goal": "Merge #7", "comment": "Merge #7",
            "agent": {"state": "none", "type": None, "last": ""},
            "mr": {"iid": 7, "ref": "#7", "forge": "github", "state": "opened", "sha": "abc1234567", "target_branch": "main",
                   "source_branch": "b7", "detailed_merge_status": "mergeable"},
            "next": {"step": step, "owner": "agent", "action": "Fix CI", "cmd": None}}


def test_config_defaults_set_and_label(gl_home: Path) -> None:
    assert fullsend.conf() == {"model": "claude-opus-5-5", "effort": "high"}
    assert fullsend.route() == ("claude", "claude-opus-5-5", "high")
    assert fullsend.label() == "Opus 5.5 · high"
    (gl_home / "config.json").write_text(json.dumps({"agents": ["claude"], "full_send": {"effort": "bogus"}}))
    assert fullsend.conf()["effort"] == "high"  # a bad saved effort falls back
    c = fullsend.set_conf(model="gemini-4-neon-medium", effort="max")
    assert c == {"model": "gemini-4-neon-medium", "effort": "max"}
    assert fullsend.route()[0] == "agy" and fullsend.route()[2] == "max"
    saved = json.loads((gl_home / "config.json").read_text())
    assert saved["agents"] == ["claude"]  # the rest of config.json is kept
    with pytest.raises(ValueError):
        fullsend.set_conf(model="not a model!")
    with pytest.raises(ValueError):
        fullsend.set_conf(effort="huge")


def test_membership_and_prune(gl_home: Path, tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    entry, changed = fullsend.set_member(str(wt), "ws-7", "ws-7", True, prev_steward=True)
    assert changed and entry["prev_steward"] is True
    assert fullsend.set_member(str(wt), "ws-7", "ws-7", True)[1] is False  # already in
    assert fullsend.is_member({"path": str(wt) + "/"}) and fullsend.member(name="ws-7") and fullsend.member(name="nope") is None
    # a same-named workspace elsewhere (another repo) never inherits it: its path decides, then its own card key
    assert not fullsend.is_member({"path": str(tmp_path / "other" / "ws-7"), "name": "ws-7", "card": "ws-7@id-abc"})
    assert not fullsend.is_member({"name": "ws-7", "card": "ws-7@id-abc"}) and fullsend.is_member({"name": "x", "card": "ws-7"})
    with pytest.raises(ValueError):
        fullsend.set_member("", "ghost", "ghost", True)  # never a name alone: a workspace made later under it would inherit it
    assert fullsend.prune([]) == []  # still on disk: kept, even when a scan misses it
    wt.rmdir()
    assert fullsend.prune([]) == [str(wt)]
    assert fullsend.members() == {}


def test_dash_op_on_off_restores_steward_and_logs(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt = tmp_path / "wt-7"
    wt.mkdir()
    row = _row(str(wt))
    (gl_home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": [row]}))
    ws_state.observe(row)
    monkeypatch.setattr(greenlight, "pinged", dict)
    monkeypatch.setattr(greenlight, "resolve", lambda *a: None)

    on = dash.fullsend_op("on", "ws-7")
    assert on["ok"] and on["full_send"] and on["steward"] and on["full_send_since"]
    assert on["activity"][0]["kind"] == "full_send" and on["activity"][0]["model"] == "claude-opus-5-5"
    assert dash._full_send_fields(row)["full_send"] is True
    off = dash.fullsend_op("off", "ws-7")
    assert off["full_send"] is False and off["steward"] is False  # Steward was off before: off again
    assert off["activity"][0]["summary"] == "Returned to the board"

    ws_state.set_steward("ws-7", True, row=row)  # Steward on before: it stays on after leaving
    dash.fullsend_op("on", "ws-7")
    assert dash.fullsend_op("off", "ws-7")["steward"] is True
    assert dash.fullsend_op("bogus", "ws-7").get("error")


def test_dash_op_refuses_a_workspace_not_in_the_scan(gl_home: Path, tmp_path: Path) -> None:
    (gl_home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": [_row(str(tmp_path))]}))
    with pytest.raises(LookupError):
        dash.fullsend_op("on", "typo-ws")
    (gl_home / "state").mkdir(exist_ok=True)
    (gl_home / "state" / "orphan.json").write_text("{}")  # a card left behind, its worktree gone
    out = dash.fullsend_op("on", "orphan")
    assert out["ok"] is False and "no such workspace" in out["error"] and fullsend.members() == {}


def test_activity_extras_are_typed_and_optional(gl_home: Path) -> None:
    c = ws_state.blank("x")
    ws_state.append_activity(c, "did it", kind="agent_done", secs=125.7, agent="claude", model="claude-opus-5-5", prob="0.91234", effort="")
    e = c["activity"][0]
    assert e["secs"] == 125 and e["agent"] == "claude" and e["prob"] == 0.912 and "effort" not in e
    ws_state.append_activity(c, "plain")
    assert not {"secs", "agent", "model", "prob"} & set(c["activity"][0])


def test_route_order_puts_the_full_send_model_first(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row(str(tmp_path))
    monkeypatch.setattr(orchestrate, "prompt_pick", lambda r: None)
    before = orchestrate.route_order(row, ws_state.blank("ws-7"))
    assert before[0] != ("claude", "claude-opus-5-5")
    fullsend.set_member(str(tmp_path), "ws-7", "ws-7", True)
    assert orchestrate.route_order(row, ws_state.blank("ws-7"))[0] == ("claude", "claude-opus-5-5")
    assert orchestrate.route_order(row, ws_state.blank("ws-7"), first="codex")[0][0] == "codex"  # a handoff still leads


def test_dispatch_launches_with_full_send_effort(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row(str(tmp_path))
    fullsend.set_member(str(tmp_path), "ws-7", "ws-7", True)
    launched: list[dict[str, Any]] = []
    monkeypatch.setattr(orchestrate, "prompt_pick", lambda r: None)
    monkeypatch.setattr(orchestrate, "brief", lambda *a, **kw: "brief")
    monkeypatch.setattr(orchestrate, "launch", lambda a, wid, p, **kw: launched.append({"agent": a, **kw}))
    agent, err = orchestrate.dispatch(row, ws_state.blank("ws-7"))
    assert (agent, err) == ("claude", "")
    assert launched[0] == {"agent": "claude", "model": "claude-opus-5-5", "effort": "high"}
    assert orchestrate.LAST_LAUNCH == {"model": "claude-opus-5-5", "effort": "high"}
    (gl_home / "last.json").write_text(json.dumps({"ts": int(time.time()), "rows": [row]}))
    ws_state.observe(row)
    assignment = orchestrate.record_dispatch(row, "sig1")
    assert orchestrate.record_dispatch(row, "sig1", "claude", expected=assignment) is not False
    d = ws_state.load("ws-7")["dispatches"][0]
    assert (d["agent"], d["model"], d["effort"], d["pending"]) == ("claude", "claude-opus-5-5", "high", False)
    c = ws_state.load("ws-7")
    c["steward_last_agent_state"] = "working"
    ws_state._note_agent_done(c, row, "abc1234567", "main")
    done = c["activity"][0]
    assert done["kind"] == "agent_done" and done["model"] == "claude-opus-5-5" and done["effort"] == "high" and done["secs"] >= 0


def test_decide_model_override_uses_haiku_provider(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake(state, qs, c):
        seen.append(c["haiku_model"])
        return {n: {"choice": q["options"][0], "index": 0, "probs": {}, "confidence": 0.97, "provider": "haiku"} for n, q in qs.items()}
    monkeypatch.setitem(decide.BACKENDS, "haiku", fake)
    out = decide.choice({"s": 1}, "Retry?", ["retry", "ask"], model="claude-opus-5-5")
    assert out["choice"] == "retry" and seen == ["claude-opus-5-5"]


def test_full_send_answers_sure_medium_risk_but_never_gates(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models: list[str | None] = []
    monkeypatch.setattr(autonomy, "model_choice", lambda q, o, ctx, model=None: models.append(model) or {"index": 0, "prob": 1.0, "provider": "haiku"})
    text = "The agent is stuck on CI.\nOptions: Retry the agent | Stop it"
    plain = autonomy.propose("agent-stuck", text, recs=[])
    assert plain["tier"] != 1  # medium risk, not opted in: asked
    full = autonomy.propose("agent-stuck", text, recs=[], full_send="claude-opus-5-5")
    assert full["tier"] == 1 and "full send" in full["why"] and models[-1] == "claude-opus-5-5"
    gate = autonomy.propose("signoff", "Sign off docs?\nOptions: Sign off | Wait", recs=[], full_send="claude-opus-5-5")
    assert gate["tier"] == 3
    high = autonomy.propose("agent-stuck", "Stuck.\nOptions: Force push it | Wait", recs=[], full_send="claude-opus-5-5")
    assert high["tier"] == 3  # a high-risk answer is always yours
    gone = autonomy.propose("agent-stuck", "Stuck.\nOptions: Stop the agent | Wait", recs=[], full_send="claude-opus-5-5")
    assert gone["tier"] == 2  # one undo can't take back: suggested, still asked
    assert autonomy.propose("delete-workspace", "Merged.\nOptions: Delete it | Keep workspace", recs=[], full_send="claude-opus-5-5")["tier"] != 1
    monkeypatch.setattr(autonomy, "model_choice", lambda q, o, ctx, model=None: None)  # the strong model timed out
    recs = [{"id": f"r{n}", "kind": "agent-stuck", "question": "The agent is stuck on CI.", "options": ["Retry the agent", "Stop it"],
             "answer": "Retry the agent", "choice": 0, "ts": time.time()} for n in range(30)]
    blind = autonomy.propose("agent-stuck", text, recs=recs, full_send="claude-opus-5-5")
    assert blind["tier"] != 1 and "full send" not in blind["why"]  # history alone never answers a medium-risk one for you


def test_full_send_model_beats_thin_history_but_band_caps_hold(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import decisions
    monkeypatch.setattr(autonomy, "model_choice", lambda q, o, ctx, model=None: {"index": 1, "prob": 0.97, "provider": "haiku"})
    text = "The agent is stuck on CI.\nOptions: Retry the agent | Wait for CI"
    recs = [{"kind": "agent-stuck", "question": "The agent is stuck on CI.", "options": ["Retry the agent", "Wait for CI"],
             "answer": "Retry the agent", "ts": time.time()}] * 2
    monkeypatch.setattr(decisions, "calibrate", lambda recs=None: {})
    monkeypatch.setattr(autonomy, "calibrate", lambda recs=None: {})
    p = autonomy.propose("agent-stuck", text, recs=recs, full_send="claude-opus-5-5")
    assert p["choice"] == "Wait for CI" and p["tier"] == 1  # the strong model's sure pick over two past answers
    monkeypatch.setattr(autonomy, "calibrate", lambda recs=None: {"agent-stuck": {"bands": {decisions.band(0.97): {"n": 9, "right": 5, "acc": 0.56}}}})
    capped = autonomy.propose("agent-stuck", text, recs=recs, full_send="claude-opus-5-5")
    assert capped["tier"] != 1 and "capped" in capped["why"]  # a band that measured wrong still caps it


def test_merge_step_merges_your_merge_in_full_send(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import audit
    row = _row(str(tmp_path), step="merge")
    mr = {**row["mr"], "_approved_by": [], "_default_branch": "main"}
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda p: [])
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda p: {"stages": [{"key": "ci_green"}, {"key": "merge"}]})
    monkeypatch.setattr(greenlight, "approvals_needed", lambda mr: 0)
    monkeypatch.setattr(greenlight, "intents", lambda ws, mr: {"is_held": False})
    monkeypatch.setattr(audit, "merge_verdict", lambda ws, mr: {"ok": True, "target_oid": "t1"})
    ask = greenlight.check("merge", mr, row, None)
    assert ask[0] == "me" and "merge it?" in ask[1]
    fullsend.set_member(str(tmp_path), "ws-7", "ws-7", True)
    owner, action, cmd = greenlight.check("merge", mr, row, None)
    assert owner == "greenlight" and "semantic audit passed" in action and "checked-merge" in " ".join(cmd)
    monkeypatch.setattr(greenlight, "intents", lambda ws, mr: {"is_held": True})
    assert greenlight.check("merge", mr, row, None)[0] == "me"  # a merge you held stays yours
    monkeypatch.setattr(greenlight, "intents", lambda ws, mr: {"is_held": False})
    monkeypatch.setattr(greenlight, "approvals_needed", lambda mr: 1)
    assert greenlight.check("merge", mr, row, None)[0] == "reviewers"  # a required human approval still waits


def test_cli_config_and_list(gl_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert fullsend.main(["config", "--model", "codex:gpt-6", "--effort", "medium"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["model"] == "codex:gpt-6" and out["label"] == "GPT 6 · medium"
    assert fullsend.main(["config", "--model", "bad model"]) == 1
    assert fullsend.main(["list"]) == 0 and "(none)" in capsys.readouterr().out
