"""Tests for Full send confidence dial persistence, live orchestrator gating, and YOLO safety boundaries (#743)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import asks
import autonomy
import dash
import decisions
import fullsend
import greenlight
import orchestrate
import ws_state
from conftest import SCRIPTS


@pytest.fixture
def fs_env(gl_home: Path):
    assert not fullsend.members()
    return gl_home, fullsend, dash, orchestrate, asks, autonomy, decisions, ws_state, greenlight


def test_gl_home_isolates_stale_fullsend_state_override(tmp_path: Path):
    """gl_home rebinds fullsend.STATE/FILE without leaking via __getattr__ on teardown."""
    import conftest

    stale = tmp_path / "stale"
    stale.mkdir()
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (stale / "fullsend.json").write_text(json.dumps({"members": {"stale": {"id": "w-stale"}}}))
    with pytest.MonkeyPatch.context() as outer:
        outer.setitem(fullsend.__dict__, "STATE", stale)
        outer.setitem(fullsend.__dict__, "FILE", stale / "fullsend.json")
        assert fullsend.members()
        with pytest.MonkeyPatch.context() as inner:
            conftest._patch_loaded_modules(inner, fresh)
            assert fresh == fullsend.STATE
            assert fresh / "fullsend.json" == fullsend.FILE
            assert not fullsend.members()
        assert stale == fullsend.STATE
    with pytest.MonkeyPatch.context() as clean:
        clean.delitem(fullsend.__dict__, "STATE", raising=False)
        clean.delitem(fullsend.__dict__, "FILE", raising=False)
        with pytest.MonkeyPatch.context() as inner:
            conftest._patch_loaded_modules(inner, fresh)
            assert fresh == fullsend.STATE
        assert "STATE" not in fullsend.__dict__
        assert "FILE" not in fullsend.__dict__


def _make_row(tmp_path: Path, name: str = "ws-conf", *, step: str = "ci_green", owner: str = "agent",
              sha: str = "abc1234", full_send_mod=None) -> dict:
    wt = tmp_path / name
    wt.mkdir(exist_ok=True)
    row = {
        "id": f"wt-{name}",
        "name": name,
        "card": name,
        "path": str(wt),
        "project": "acme/repo",
        "forge": "github",
        "branch": "feat/conf",
        "goal": "Ship confidence dial",
        "agent": {"type": "claude", "state": "idle"},
        "mr": {
            "iid": 42,
            "ref": "#42",
            "title": "Confidence dial",
            "state": "opened",
            "role": "author",
            "source_branch": "feat/conf",
            "target_branch": "main",
            "sha": sha,
            "pipeline": "failed",
            "web_url": "https://github.com/acme/repo/pull/42",
        },
        "next": {"step": step, "owner": owner, "action": "fix CI failure"},
    }
    if full_send_mod is not None:
        full_send_mod.set_member(str(wt), name, name, True, wid=row["id"], branch="feat/conf")
    return row


def test_confidence_defaults_zones_and_persistence(fs_env):
    home, fullsend, dash, *_ = fs_env

    # Default when config.json is missing
    assert fullsend.min_confidence() == 0.75
    assert fullsend.confidence_zone() == "balanced"
    assert fullsend.is_yolo() is False
    assert fullsend.confidence_info() == {"min_confidence": 0.75, "zone": "balanced", "yolo": False}
    assert fullsend.conf() == {"model": "claude-opus-5-5", "effort": "high"}

    # Seed existing config keys and ensure set_min_confidence preserves them all
    cfg_path = home / "config.json"
    cfg_path.write_text(json.dumps({
        "agents": ["claude", "codex"],
        "full_send": {"model": "gpt-6", "effort": "xhigh"},
        "orchestrator": {"max_dispatch": 3, "min_confidence": 0.75},
    }))

    for raw, expected_val, expected_zone, expected_yolo in (
        ("cautious", 0.9, "cautious", False),
        ("BALANCED", 0.75, "balanced", False),
        ("bold", 0.5, "bold", False),
        ("yolo", 0.0, "yolo", True),
        (0.62, 0.62, "balanced", False),
        (0.55, 0.55, "bold", False),
        (0.95, 0.95, "cautious", False),
        (0, 0.0, "yolo", True),
    ):
        info = fullsend.set_min_confidence(raw)
        assert info == {"min_confidence": expected_val, "zone": expected_zone, "yolo": expected_yolo}
        assert fullsend.min_confidence() == expected_val
        assert fullsend.confidence_zone() == expected_zone
        assert fullsend.is_yolo() is expected_yolo
        saved = json.loads(cfg_path.read_text())
        assert saved["orchestrator"]["min_confidence"] == expected_val
        assert saved["orchestrator"]["max_dispatch"] == 3
        assert saved["agents"] == ["claude", "codex"]
        assert saved["full_send"] == {"model": "gpt-6", "effort": "xhigh"}

    # dash._full_send_conf reflects live config edits
    fullsend.set_min_confidence("yolo")
    dc = dash._full_send_conf()
    assert dc["min_confidence"] == 0.0
    assert dc["zone"] == "yolo"
    assert dc["yolo"] is True
    assert dc["model"] == "gpt-6"
    assert dc["effort"] == "xhigh"

    # Changing model/effort leaves orchestrator.min_confidence untouched
    fullsend.set_conf(model="claude-opus-5-5", effort="high")
    assert fullsend.min_confidence() == 0.0
    assert fullsend.is_yolo() is True


def test_confidence_validation_and_corrupt_config_fallback(fs_env):
    home, fullsend, *_ = fs_env
    cfg_path = home / "config.json"

    for bad in (-0.01, 1.01, float("nan"), float("inf"), True, False, "turbo", "", None):
        with pytest.raises(ValueError):
            fullsend.set_min_confidence(bad)

    # Non-object config.json refuses write rather than wiping it
    cfg_path.write_text("[1, 2, 3]")
    with pytest.raises(ValueError):
        fullsend.set_min_confidence(0.5)
    assert cfg_path.read_text() == "[1, 2, 3]"

    # Invalid stored values fall back cleanly to 0.75
    for bad_stored in (True, -1, 1.5, "not-a-number", None):
        cfg_path.write_text(json.dumps({"orchestrator": {"min_confidence": bad_stored}}))
        assert fullsend.min_confidence() == 0.75
        assert fullsend.confidence_zone() == "balanced"
        assert fullsend.is_yolo() is False

    cfg_path.write_text("{broken json")
    assert fullsend.min_confidence() == 0.75


def test_fullsend_cli_config_min_confidence(fs_env, capsys):
    _, fullsend, *_ = fs_env

    assert fullsend.main(["config", "--min-confidence", "yolo"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["min_confidence"] == 0.0
    assert out["zone"] == "yolo"
    assert out["yolo"] is True

    assert fullsend.main(["config", "--min-confidence", "0.5"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["min_confidence"] == 0.5
    assert out["zone"] == "bold"
    assert out["yolo"] is False

    assert fullsend.main(["config", "--min-confidence", "2.5"]) == 1
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False
    assert "confidence" in err["error"]
    assert fullsend.min_confidence() == 0.5  # unchanged after error

    # Combined flags with invalid confidence must not partially write model/effort
    assert fullsend.main(["config", "--model", "gpt-6", "--min-confidence", "9.9"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert fullsend.conf()["model"] == "claude-opus-5-5"

    # Negative zero normalizes to positive 0.0 (never "-0.0" in JSON)
    assert fullsend.main(["config", "--min-confidence", "-0.0"]) == 0
    assert json.loads(capsys.readouterr().out)["min_confidence"] == 0.0
    assert "-0.0" not in (fullsend.STATE / "config.json").read_text()


def test_dash_cli_fullsend_config_roundtrip(tmp_path):
    import os
    import subprocess

    home = tmp_path / "gl-cli-home"
    home.mkdir()
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    dash_py = str(SCRIPTS / "dash.py")

    p1 = subprocess.run([sys.executable, dash_py, "fullsend", "config", "--min-confidence", "0.0"],
                        env=env, capture_output=True, text=True, check=False)
    assert p1.returncode == 0
    d1 = json.loads(p1.stdout)
    assert d1["ok"] is True and d1["min_confidence"] == 0.0 and d1["zone"] == "yolo" and d1["yolo"] is True

    p2 = subprocess.run([sys.executable, dash_py, "fullsend", "config"],
                        env=env, capture_output=True, text=True, check=False)
    assert p2.returncode == 0
    d2 = json.loads(p2.stdout)
    assert d2["ok"] is True and d2["min_confidence"] == 0.0 and d2["zone"] == "yolo" and d2["yolo"] is True

    saved = json.loads((home / "config.json").read_text())
    assert saved["orchestrator"]["min_confidence"] == 0.0


def test_orchestrate_live_fork_threshold_and_yolo_boundaries(fs_env, tmp_path, monkeypatch):
    _, fullsend, _, orchestrate, _, _, _, ws_state, _ = fs_env
    row = _make_row(tmp_path, "ws-fork", full_send_mod=fullsend)
    gen = fullsend.generation(row)

    def run_fork(ans: dict, sig: str) -> dict:
        card = ws_state.load(row["card"])
        monkeypatch.setattr(orchestrate, "decide_choice", lambda *a, **kw: ans)
        verdict, skip = orchestrate._judge_new_fork(row, card, row["next"], sig, "same commit", None, gen)
        assert skip is None
        return verdict

    # Model picks "dispatch again" with 0.60 confidence
    pick_60 = {"choice": orchestrate.FORK[0], "confidence": 0.60, "provider": "claude"}

    # Balanced (0.75): 0.60 < 0.75 -> escalates to ask the user
    fullsend.set_min_confidence("balanced")
    v_bal = run_fork(pick_60, "ci_green@abc1234:1")
    assert v_bal["choice"] == orchestrate.FORK[-1]
    assert v_bal["picked"] == orchestrate.FORK[0]

    # Cautious (0.90): 0.85 < 0.90 -> escalates
    fullsend.set_min_confidence("cautious")
    v_cau = run_fork({"choice": orchestrate.FORK[0], "confidence": 0.85, "provider": "claude"}, "ci_green@abc1234:2")
    assert v_cau["choice"] == orchestrate.FORK[-1]

    # Bold (0.50): live config update picked up immediately -> 0.60 >= 0.50 proceeds
    fullsend.set_min_confidence("bold")
    v_bold = run_fork(pick_60, "ci_green@abc1234:3")
    assert v_bold["choice"] == orchestrate.FORK[0]

    # YOLO (0.00): even 0.15 confidence proceeds on a real model pick
    fullsend.set_min_confidence("yolo")
    v_yolo = run_fork({"choice": orchestrate.FORK[1], "confidence": 0.15, "provider": "claude"}, "ci_green@abc1234:4")
    assert v_yolo["choice"] == orchestrate.FORK[1]

    # YOLO safety boundary 1: model explicitly picking "ask the user" stays "ask the user"
    v_ask = run_fork({"choice": orchestrate.FORK[-1], "confidence": 0.9, "provider": "claude"}, "ci_green@abc1234:5")
    assert v_ask["choice"] == orchestrate.FORK[-1]

    # YOLO safety boundary 2: local fallback or decide error NEVER proceeds even at 0.0 threshold
    for bad_provider in ("local", "decide error: timeout"):
        card = ws_state.load(row["card"])
        monkeypatch.setattr(
            orchestrate,
            "decide_choice",
            lambda *a, p=bad_provider, **kw: {"choice": orchestrate.FORK[0], "confidence": 0.333, "provider": p},
        )
        verdict, skip = orchestrate._judge_new_fork(row, card, row["next"], f"ci_green@abc:{bad_provider}", "same commit", None, gen)
        assert verdict is None and skip is not None and skip["do"] == "skip"

    # YOLO safety boundary 3: None or NaN confidence from a model stays safe and never crashes
    for bad_conf in (None, float("nan")):
        v_bad = run_fork({"choice": orchestrate.FORK[0], "confidence": bad_conf, "provider": "claude"}, f"ci_green@abc:{bad_conf}")
        assert v_bad["choice"] == orchestrate.FORK[-1]


def test_lowering_dial_releases_confidence_hold_but_never_human_only(fs_env, tmp_path, monkeypatch):
    _, fullsend, _, orchestrate, _, _, _, ws_state, greenlight = fs_env
    row = _make_row(tmp_path, "ws-rel", full_send_mod=fullsend)
    gen = fullsend.generation(row)
    sig = "ci_green@abc1234"
    since = fullsend.entry(row)["since"]

    # Cached confidence-only hold made AFTER joining Full send, at Balanced (0.75)
    fullsend.set_min_confidence("balanced")
    held = {"choice": orchestrate.FORK[-1], "picked": orchestrate.FORK[0], "confidence": 0.62, "provider": "claude",
            "done": True, "ts": since + 10, "ping_key": "@stuck:ws-rel:ci"}
    assert orchestrate._released_by_dial(row, held, None, gen) is False

    # Lower dial to Bold (0.50): confidence-only hold is released in memory only, parked() agrees
    fullsend.set_min_confidence("bold")
    assert orchestrate._released_by_dial(row, held, None, gen) is True

    card = ws_state.load(row["card"])
    card["forks"][sig] = dict(held)
    ws_state.save(card)
    assert orchestrate.parked(row, {row["card"]: card}, []) is False

    act, consumed, _ = orchestrate._plan_agent_fork(row, card, row["next"], sig, "same commit", True, [], 0, gen)
    assert act["verdict"]["choice"] == orchestrate.FORK[0]
    assert act["verdict"]["done"] is False
    assert act["verdict"]["dial_released"] is True
    assert consumed is True

    # Disk must NOT be mutated during plan(); raising the dial back up before launch stays paused!
    assert ws_state.load(row["card"])["forks"][sig]["choice"] == orchestrate.FORK[-1]
    fullsend.set_min_confidence("cautious")
    assert orchestrate.parked(row, {}, []) is True
    act2, consumed2, _ = orchestrate._plan_agent_fork(row, ws_state.load(row["card"]), row["next"], sig, "same commit", True, [], 0, gen)
    assert act2["verdict"]["choice"] == orchestrate.FORK[-1] and consumed2 is False

    # Pre-handoff verdict (ts < member.since) must go to stale_for_full_send, NOT _released_by_dial
    fullsend.set_min_confidence("yolo")
    pre_handoff = dict(held, ts=since - 100)
    assert orchestrate.stale_for_full_send(row, pre_handoff, None) is True
    assert orchestrate._released_by_dial(row, pre_handoff, None, gen) is False

    # Launching a dial-released fork that aborts before launch must NOT mutate disk or record a phantom decision
    fullsend.set_min_confidence("bold")
    card_before = ws_state.load(row["card"])
    decisions_before = list(card_before.get("decisions_made", []))
    assert card_before["forks"][sig]["choice"] == orchestrate.FORK[-1]
    monkeypatch.setattr(orchestrate, "_preflight_dispatch", lambda *a, **kw: (row, {}, None))
    monkeypatch.setattr(orchestrate, "_check_dispatch_mr_and_peers", lambda *a, **kw: ([], ["deferred: mr check"]))
    out_abort = orchestrate._act_dispatch_or_fork(
        row, row["name"], {"do": "fork", "sig": sig, "why": "same commit", "verdict": act["verdict"]},
        row["card"], "#42", {row["card"]: card_before}, {}, [],
    )
    assert out_abort == ["deferred: mr check"]
    card_after_abort = ws_state.load(row["card"])
    assert card_after_abort["forks"][sig]["choice"] == orchestrate.FORK[-1]
    assert card_after_abort["forks"][sig]["done"] is True
    assert "dial_released" not in card_after_abort["forks"][sig]
    assert card_after_abort.get("decisions_made", []) == decisions_before

    # Launching a dial-released fork resolves its open ping_key
    greenlight.pinged({held["ping_key"]: since + 10})
    resolved: list[tuple[str, str]] = []
    monkeypatch.setattr(greenlight, "resolve", lambda k, why: resolved.append((k, why)))
    monkeypatch.setattr(orchestrate, "record_dispatch", lambda *a, **kw: "a1")
    monkeypatch.setattr(orchestrate, "launched_model", lambda *a: "claude-opus-5-5")
    monkeypatch.setattr(orchestrate, "log", lambda *a, **kw: None)
    orchestrate._record_dispatch_success(
        row, row["name"], {"sig": sig, "action": "fix CI"}, row["card"], "#42", "claude",
        act["verdict"], "a1", None, None, [],
    )
    assert resolved and resolved[0][0] == held["ping_key"]

    # Safety boundaries: YOLO must NEVER release human_only, rule, local, user-answered, or model-chose-ask holds
    fullsend.set_min_confidence("yolo")
    for blocked in (
        held | {"human_only": True},
        held | {"provider": "rule"},
        held | {"provider": "local"},
        held | {"provider": "decide error: 500"},
        held | {"picked": orchestrate.FORK[-1]},
        held | {"awaiting_nonagent": True},
    ):
        assert orchestrate._released_by_dial(row, blocked, None, gen) is False
    assert orchestrate._released_by_dial(row, held, {"choice": 1, "answer": "leave it"}, gen) is False


def test_fullsend_triage_respects_confidence_dial_and_keeps_person_gate(fs_env, tmp_path, monkeypatch):
    _, fullsend, _, orchestrate, _, _, _, _, greenlight = fs_env
    import decide

    def make_tri_row():
        r = _make_row(tmp_path, "ws-tri", step="verified", owner="me", full_send_mod=fullsend)
        r["mr"]["verify"] = {
            "phase": "escalated",
            "verdict": "uncertain",
            "sha": "abc1234",
            "stale": False,
            "unproven": ["Needs physical microphone hardware"],
        }
        return r

    calls: list[dict] = []

    def fake_verify_triage(project, iid, sha, provable, rig_only=None):
        calls.append({"provable": list(provable), "rig_only": list(rig_only or [])})
        return {"verdict": "pass" if rig_only else "uncertain"}

    monkeypatch.setattr(greenlight, "verify_triage", fake_verify_triage)
    monkeypatch.setattr(greenlight, "verify_status", lambda *a: {"phase": "escalated", "verdict": "uncertain"})

    # At Balanced (0.75): rig confidence 0.40 < 0.50 is NOT accepted
    fullsend.set_min_confidence("balanced")
    monkeypatch.setattr(decide, "batch", lambda *a, **kw: {"0": {"choice": "rig", "confidence": 0.40, "provider": "claude"}})
    orchestrate.fullsend_triage([make_tri_row()])
    assert calls[-1]["rig_only"] == []

    # At Cautious (0.90): rig confidence 0.70 < 0.90 is NOT accepted
    fullsend.set_min_confidence("cautious")
    monkeypatch.setattr(decide, "batch", lambda *a, **kw: {"0": {"choice": "rig", "confidence": 0.70, "provider": "claude"}})
    orchestrate.fullsend_triage([make_tri_row()])
    assert calls[-1]["rig_only"] == []

    # At YOLO (0.00): rig confidence 0.40 IS accepted, but "person" is NEVER accepted
    fullsend.set_min_confidence("yolo")
    monkeypatch.setattr(decide, "batch", lambda *a, **kw: {"0": {"choice": "rig", "confidence": 0.40, "provider": "claude"}})
    orchestrate.fullsend_triage([make_tri_row()])
    assert calls[-1]["rig_only"] == ["Needs physical microphone hardware"]

    monkeypatch.setattr(decide, "batch", lambda *a, **kw: {"0": {"choice": "person", "confidence": 0.95, "provider": "claude"}})
    orchestrate.fullsend_triage([make_tri_row()])
    assert calls[-1]["rig_only"] == []

    # None or NaN rig confidence never crashes or passes triage even in YOLO
    for bad_conf in (None, float("nan")):
        monkeypatch.setattr(decide, "batch", lambda *a, c=bad_conf, **kw: {"0": {"choice": "rig", "confidence": c, "provider": "claude"}})
        orchestrate.fullsend_triage([make_tri_row()])
        assert calls[-1]["rig_only"] == []


def test_asks_bar_and_yolo_safety_boundaries(fs_env, tmp_path, monkeypatch):
    _, fullsend, _, _, asks, autonomy, _, _, _ = fs_env
    row = _make_row(tmp_path, "ws-asks", full_send_mod=fullsend)

    # Dial affects asks.bar when no explicit written_bar matches
    fullsend.set_min_confidence("balanced")
    assert asks.bar(row, "agent-stuck", "tell") == asks.SURE
    fullsend.set_min_confidence("cautious")
    assert asks.bar(row, "agent-stuck", "tell") == 0.9
    fullsend.set_min_confidence(0.95)
    assert asks.bar(row, "agent-stuck", "tell") == 0.95
    fullsend.set_min_confidence(1.0)
    assert asks.bar(row, "agent-stuck", "tell") == float("inf")
    fullsend.set_min_confidence("bold")
    assert asks.bar(row, "agent-stuck", "tell") == 0.5
    fullsend.set_min_confidence("yolo")
    assert asks.bar(row, "agent-stuck", "tell") == 0.0
    # Non-acting options (o0) always stay at SURE even in YOLO
    assert asks.bar(row, "agent-stuck", "o0") == asks.SURE
    # keep-draft remains eligible for opt-in deadline defaults while blocked from YOLO written auto-answers
    assert autonomy.deadline_eligible("keep-draft") is True

    # Explicit autonomy.json written_bar rule still wins over YOLO
    autonomy.set_written_bar(1.0, repo="acme/repo")
    assert asks.bar(row, "agent-stuck", "tell") == float("inf")
    autonomy.set_written_bar("off", repo="acme/repo")
    assert asks.bar(row, "agent-stuck", "tell") == 0.0

    # End-to-end asks.compose in YOLO mode
    monkeypatch.setattr(autonomy, "resolve_row", lambda *a, **kw: row)
    monkeypatch.setattr(asks, "facts", lambda *a, **kw: {"goal": "Ship", "stage": "ci_green"})

    safe_reply = {
        "question": "Re-run the flaky test suite?",
        "answers": [
            {"id": "tell", "label": "Re-run tests", "does": "Runs pytest cleanly.", "say": "Run pytest and push if green."},
            dict(asks.LEAVE),
        ],
        "first_kept": True,
        "confidence": 0.35,
    }
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: safe_reply)

    # Safe tell auto-answers in YOLO mode even at 0.35 confidence
    q_ok = asks.compose("CI failed.\nOptions: retry | leave it", "@stuck:ws-asks", [row["id"]], "agent-stuck", False)
    assert q_ok["auto"] == 0
    assert q_ok["asked_why"]["reason"] == ""

    # Hard safety boundary 1: merge-held, signoff, and keep-draft NEVER auto-answer even in YOLO
    for gate_kind in ("merge-held", "signoff", "keep-draft"):
        q_gate = asks.compose("Held gate.\nOptions: proceed | keep waiting", f"@{gate_kind}:ws-asks", [row["id"]], gate_kind, False)
        assert q_gate["auto"] is None
        assert q_gate["asked_why"]["reason"] == "kind"

    # Hard safety boundary 1b: diverged keeps >= SURE (0.9) floor and honors stricter bars (1.0 -> inf);
    # dirty, rebase, and merging NEVER auto-answer in YOLO even at 0.99 confidence
    monkeypatch.setattr(fullsend, "relation", lambda *a: "diverged")
    assert asks.bar(row, "agent-stuck", "tell") == asks.SURE
    q_div_low = asks.compose("Local branch hold.\nOptions: Push it | Leave it", fullsend.hold_key(row, "deadbeef", "diverged"),
                             [row["id"]], "agent-stuck", True, auto_ok=True)
    assert q_div_low["auto"] is None  # 0.35 < 0.90 floor even in YOLO
    assert q_div_low["asked_why"] == {"reason": "below_bar", "bar": asks.SURE, "tree": "diverged"}
    # Stricter written_bar (1.0) and min_confidence (1.0) on diverged are NEVER lowered to 0.9
    autonomy.set_written_bar(1.0, repo="acme/repo")
    assert asks.bar(row, "agent-stuck", "tell") == float("inf")
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: {**safe_reply, "confidence": 0.95})
    q_div_strict = asks.compose("Local branch hold.\nOptions: Push it | Leave it", fullsend.hold_key(row, "deadbeef", "diverged"),
                                [row["id"]], "agent-stuck", True, auto_ok=True)
    assert q_div_strict["auto"] is None
    assert q_div_strict["asked_why"]["bar"] is None  # never: not a number JSON can hold
    autonomy.set_written_bar("off", repo="acme/repo")
    fullsend.set_min_confidence(1.0)
    assert asks.bar(row, "agent-stuck", "tell") == float("inf")
    assert asks.bar(row, "agent-stuck", "o0") == float("inf")
    fullsend.set_min_confidence("yolo")

    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: {**safe_reply, "confidence": 0.99})
    for rel_state in ("dirty", "rebase", "merging"):
        monkeypatch.setattr(fullsend, "relation", lambda *a, s=rel_state: s)
        q_loc = asks.compose("Local worktree hold.\nOptions: I'll finish it | Leave it", "@stuck:ws-asks",
                             [row["id"]], "agent-stuck", True, auto_ok=True)
        assert q_loc["auto"] is None, f"YOLO auto-answered on {rel_state} at 0.99"
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: safe_reply)
    monkeypatch.setattr(fullsend, "relation", lambda *a: "synchronized")

    # Hard safety boundary 2: risky_say (git reset --hard / --no-verify) NEVER auto-answers in YOLO
    risky_reply = {
        **safe_reply,
        "answers": [
            {"id": "tell", "label": "Force clean", "does": "Resets branch.", "say": "Run git reset --hard origin/main and push."},
            dict(asks.LEAVE),
        ],
    }
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: risky_reply)
    q_risky = asks.compose("CI failed.\nOptions: retry | leave it", "@stuck:ws-asks", [row["id"]], "agent-stuck", False)
    assert q_risky["auto"] is None

    # Hard safety boundary 3: override / loses_work NEVER auto-answers in YOLO
    override_reply = {
        **safe_reply,
        "answers": [
            {"id": "tell", "label": "Skip failing tests", "does": "Skips check.", "say": "Disable test.", "loses_work": True},
            dict(asks.LEAVE),
        ],
    }
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: override_reply)
    q_ov = asks.compose("CI failed.\nOptions: retry | leave it", "@stuck:ws-asks", [row["id"]], "agent-stuck", False)
    assert q_ov["auto"] is None

    # Hard safety boundary 4: model failure (_plain fallback, confidence 0.0) NEVER auto-answers in YOLO
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: None)
    q_plain = asks.compose("CI failed.\nOptions: retry | leave it", "@stuck:ws-asks", [row["id"]], "agent-stuck", False)
    assert q_plain["auto"] is None
    assert q_plain["asked_why"]["reason"] == "unwritten"


def test_asked_why_persisted_through_ping_and_send_composed(gl_home, tmp_path, monkeypatch):
    """Real-path persistence of asked_why through greenlight.ping, _send_composed, reuse, loop, never_auto and late holds."""
    wt = tmp_path / "wt-why"
    wt.mkdir()
    row = {
        "id": "ws-why", "name": "ws-why", "card": "ws-why", "path": str(wt),
        "project": "acme/repo", "branch": "feat", "next": {"step": "ci_green", "owner": "me"},
    }
    fullsend.set_member(str(wt), "ws-why", "ws-why", True, wid="ws-why", branch="feat")
    fullsend.set_min_confidence("bold")  # YOLO never asks, so it has no reason to record (test_yolo.py)
    monkeypatch.setattr(autonomy, "resolve_row", lambda *a, **kw: row)
    monkeypatch.setattr(asks, "facts", lambda *a, **kw: {"goal": "Ship", "stage": "ci_green"})
    monkeypatch.setattr(fullsend, "relation", lambda *a: "synchronized")
    monkeypatch.setattr(greenlight, "outbox", lambda *a, **kw: None)

    safe_reply = {
        "question": "Re-run the flaky test suite?",
        "answers": [
            {"id": "tell", "label": "Re-run tests", "does": "Runs pytest.", "say": "Run pytest."},
            dict(asks.LEAVE),
        ],
        "first_kept": True,
        "confidence": 0.95,
    }
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: safe_reply)

    # 1. never_auto=True persists reason="never_auto" on an otherwise auto-answerable question
    res_na = greenlight.ping("CI failed.\nOptions: retry | leave it", "@stuck:ws-why:na", ["ws-why"],
                             kind="agent-stuck", ask=True, never_auto=True, dedupe=False)
    rec_na = next(r for r in decisions.load() if r["id"] == res_na["asked"])
    assert rec_na["asked_why"]["reason"] == "never_auto"

    # 2. never_auto=True does NOT clobber a more specific reason (e.g. below_bar)
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: {**safe_reply, "confidence": 0.1})
    fullsend.set_min_confidence(0.9)
    res_bar = greenlight.ping("CI failed.\nOptions: retry | leave it", "@stuck:ws-why:bar", ["ws-why"],
                              kind="agent-stuck", ask=True, never_auto=True, dedupe=False)
    rec_bar = next(r for r in decisions.load() if r["id"] == res_bar["asked"])
    assert rec_bar["asked_why"]["reason"] == "below_bar"

    # 3. Reused question persists reason="reuse"
    res_reuse = greenlight.ping("CI failed again.", "@stuck:ws-why:reuse", ["ws-why"],
                                kind="agent-stuck", ask=True, reuse=rec_bar, dedupe=False)
    rec_reuse = next(r for r in decisions.load() if r["id"] == res_reuse["asked"])
    assert rec_reuse["asked_why"]["reason"] == "reuse"

    # 4. _drop_looped_auto sets reason="loop" when dropping auto
    monkeypatch.setattr(autonomy, "loop_state", lambda *a, **kw: {"step": "ci_green", "tries": 3})
    dropped = greenlight._drop_looped_auto({"auto": 0, "asked_why": {"reason": "", "bar": 0.9, "tree": ""}},
                                           "agent-stuck", ["ws-why"], "CI failed", autonomy)
    assert dropped["auto"] is None and dropped["asked_why"]["reason"] == "loop"

    # 5. Late scan_moved and outcome_held in _send_composed update the persisted record's asked_why.reason
    q_auto = {
        "text": "Re-run?\nOptions: Re-run tests | Leave it", "raw": "CI failed",
        "options": ["retry", "leave it"], "shown": ["Re-run tests", "Leave it"],
        "acts": safe_reply["answers"], "auto": 0, "confidence": 0.95, "sure": 0.95,
        "kind": "agent-stuck", "repo": "other/repo", "workspace": "ws-why", "worktree_id": "ws-why",
        "asked_why": {"reason": "", "bar": 0.9, "tree": "synchronized"},
    }
    res_moved = greenlight._send_composed(q_auto, "@stuck:ws-why:moved", ["ws-why"], ["ws-why"], "agent-stuck", {})
    rec_moved = next(r for r in decisions.load() if r["id"] == res_moved["asked"])
    assert rec_moved["asked_why"]["reason"] == "scan_moved"

    q_held = {**q_auto, "repo": "acme/repo"}
    monkeypatch.setattr(greenlight, "_composed_matches", lambda *a, **kw: True)
    monkeypatch.setattr(greenlight, "_outcome_held", lambda *a, **kw: True)
    res_held = greenlight._send_composed(q_held, "@stuck:ws-why:held", ["ws-why"], ["ws-why"], "agent-stuck", {})
    rec_held = next(r for r in decisions.load() if r["id"] == res_held["asked"])
    assert rec_held["asked_why"]["reason"] == "outcome_held"

    # 6. compose exception falls back to caller's question and records compose_error
    def boom(*a, **kw):
        raise RuntimeError("compose boom")
    monkeypatch.setattr(asks, "compose", boom)
    res_err = greenlight.ping("CI failed.\nOptions: retry | leave it", "@stuck:ws-why:err", ["ws-why"],
                              kind="agent-stuck", ask=True, dedupe=False)
    rec_err = next(r for r in decisions.load() if r["id"] == res_err["asked"])
    assert rec_err["asked_why"]["reason"] == "compose_error"

    # 7. NaN confidence cannot pass _not_auto threshold
    assert asks._not_auto(
        row, safe_reply["answers"][0], "CI failed",
        written=True, led=True, looped=False, local="synchronized",
        kind="agent-stuck", sure=float("nan"), need=0.5, mine=True,
    ) == "below_bar"
