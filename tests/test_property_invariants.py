"""Fast deterministic shrinking property & finite-state invariant verification tests.

Exercises:
  1. `scripts/_gl/propcheck.py` (seeded generation, replay tokens, value & FSM sequence shrinking).
  2. `scripts/gl_core/evaluator.py` lifecycle, hold/park/draft/CI/thread/merge safety invariants.
  3. Orchestrator / Full-Send / Parking / `ws_state` finite-state machine invariants (isolated tempdir).
  4. `scripts/diag.py` & `scripts/_gl/redaction.py` privacy & fail-closed redaction invariants.
  5. Integration with `scripts/prop_suites.py` CLI and `scripts/fuzz_backend.py` (`invariants` suite).
"""
from __future__ import annotations

import base64
import contextlib
import json
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import diag
import fuzz_backend
import orchestrate
import parking
import prop_suites
import ws_state
from _gl import propcheck as pc
from gl_core import evaluator


# ---------------------------------------------------------------------------
# 1. Propcheck engine: determinism, replay tokens, value & FSM shrinking
# ---------------------------------------------------------------------------

def test_propcheck_determinism_and_replay_tokens() -> None:
    gen = pc.fixed_dict({
        "n": pc.integers(-50, 50),
        "flag": pc.booleans(),
        "tag": pc.optional(pc.sampled_from(("a", "b", "c"))),
        "s": pc.text("abcxyz", min_size=0, max_size=12),
    })

    r1 = pc.check_property("det_ok", gen, lambda d: isinstance(d["n"], int), seed=123, examples=30)
    r2 = pc.check_property("det_ok", gen, lambda d: isinstance(d["n"], int), seed=123, examples=30)
    assert r1 == r2 and r1.passed and r1.examples_run == 30

    tok = pc.encode_replay("det_ok", 123, {"n": 7, "step": pc.Step("go", 1)})
    decoded = pc.decode_replay(tok)
    assert decoded["n"] == "det_ok" and decoded["s"] == 123 and decoded["v"]["n"] == 7

    with pytest.raises(ValueError):
        pc.decode_replay(base64.urlsafe_b64encode(b'{"bad":1}').decode("ascii"))

    with pytest.raises(ValueError):
        pc.integers(5, 1)
    with pytest.raises(ValueError):
        pc.sampled_from(())
    with pytest.raises(ValueError):
        pc.one_of()
    with pytest.raises(ValueError):
        pc.text("", min_size=0, max_size=5)
    with pytest.raises(ValueError):
        pc.lists(pc.booleans(), min_size=3, max_size=1)


def test_propcheck_shrinks_integers_strings_lists_and_dicts() -> None:
    # Integer shrinks to exact boundary (10)
    rep_int = pc.check_property("lt10", pc.integers(0, 200), lambda x: x < 10, seed=7, examples=50)
    assert not rep_int.passed and rep_int.failure is not None
    assert rep_int.failure.minimal == 10
    assert rep_int.failure.shrink_steps > 0
    assert pc.decode_replay(rep_int.failure.replay_token)["v"] == 10

    # Explicit inputs run before the random ones, on every seed, and shrink like them
    rep_explicit = pc.check_property("lt10", pc.integers(0, 200), lambda x: x < 10, examples=0, explicit=[3, 150])
    assert rep_explicit.failure is not None and rep_explicit.failure.example_index == 1
    assert rep_explicit.failure.minimal == 10
    assert pc.check_property("ok", pc.booleans(), lambda _: True, examples=4, explicit=[True]).examples_run == 5
    assert not pc.check_property("lt5", pc.integers(0, 9), lambda x: x < 5, examples=-1, explicit=[1, 6]).passed

    # String shrinks to minimal failing substring containing two 'z's
    rep_str = pc.check_property(
        "no_two_z",
        pc.text("abcz", min_size=0, max_size=24),
        lambda s: s.count("z") < 2,
        seed=3,
        examples=80,
    )
    assert not rep_str.passed and rep_str.failure is not None
    assert rep_str.failure.minimal == "zz"

    # List shrinks to minimal single failing element
    rep_list = pc.check_property(
        "sum_cap",
        pc.lists(pc.integers(0, 30), min_size=0, max_size=10),
        lambda xs: sum(xs) < 15,
        seed=11,
        examples=50,
    )
    assert not rep_list.passed and rep_list.failure is not None
    assert sum(rep_list.failure.minimal) == 15
    assert len(rep_list.failure.minimal) <= len(rep_list.failure.original)

    # Dict + one_of + exception-raising property shrinks cleanly
    gen_dict = pc.fixed_dict({
        "k": pc.one_of(pc.just(0), pc.integers(1, 100)),
        "noise": pc.booleans(),
        "opt": pc.optional(pc.integers(0, 20)),
    })

    def _boom_over_20(d: dict[str, Any]) -> None:
        if d["k"] >= 20:
            raise RuntimeError("boom")

    rep_dict = pc.check_property("dict_boom", gen_dict, _boom_over_20, seed=5, examples=80)
    assert not rep_dict.passed and rep_dict.failure is not None
    assert rep_dict.failure.minimal == {"k": 20, "noise": False, "opt": None}
    assert "RuntimeError: boom" in rep_dict.failure.error

    # one_of shrinking must never cross into another branch's domain
    gen_mixed = pc.one_of(pc.just("ABCD"), pc.text("x", min_size=1, max_size=1))
    assert list(gen_mixed.shrink("ABCD")) == []
    assert list(gen_mixed.shrink("x")) == []

    # Mutable generated inputs mutated by callbacks must not corrupt original/minimal counterexamples
    def _mutating_prop(xs: list[int]) -> bool:
        had = len(xs) >= 2
        xs.clear()
        return not had

    rep_mut = pc.check_property("mut_list", pc.lists(pc.integers(1, 5), min_size=0, max_size=6), _mutating_prop, seed=2, examples=50)
    assert not rep_mut.passed and rep_mut.failure is not None
    assert len(rep_mut.failure.original) >= 2
    assert rep_mut.failure.minimal == [1, 1]
    assert _mutating_prop(list(rep_mut.failure.minimal)) is False

    # Identity-sensitive and non-copyable inputs stay intact instead of failing in deepcopy
    sentinel = object()
    assert pc.check_property("identity", pc.just(sentinel), lambda x: x is sentinel, seed=0, examples=5).passed
    lock = contextlib.nullcontext()
    assert pc.check_property("ctx_obj", pc.just(lock), lambda x: x is lock, seed=0, examples=5).passed


def test_propcheck_state_machine_shrinks_failing_action_sequence() -> None:
    class _ToyMachine:
        def __init__(self) -> None:
            self.armed = False
            self.counter = 0
            self.tripped = False

        def check_invariants(self) -> None:
            assert not self.tripped, "machine tripped"

    rules = [
        pc.Rule("noop", pc.integers(0, 10), lambda m, x: setattr(m, "counter", m.counter + x)),
        pc.Rule("arm", pc.just(None), lambda m, _: setattr(m, "armed", True), guard=lambda m: not m.armed),
        pc.Rule("disarm", pc.just(None), lambda m, _: setattr(m, "armed", False), guard=lambda m: m.armed),
        pc.Rule("trigger", pc.integers(0, 20), lambda m, x: setattr(m, "tripped", m.armed and x >= 5)),
    ]

    rep = pc.check_state_machine("toy_fsm", _ToyMachine, rules, seed=4, trials=40, max_steps=16)
    assert not rep.passed and rep.failure is not None
    assert rep.failure.minimal_steps == (pc.Step("arm", None), pc.Step("trigger", 5))
    assert len(rep.failure.minimal_steps) <= len(rep.failure.original_steps)

    # Replaying the minimal trace reproduces the failure; violating a guard reports invalid trace
    err = pc.replay_state_machine(_ToyMachine, rules, rep.failure.minimal_steps)
    assert err is not None and "machine tripped" in err
    bad_guard = pc.replay_state_machine(_ToyMachine, rules, [pc.Step("disarm", None)])
    assert bad_guard is not None and "invalid trace" in bad_guard

    # Explicit traces run before random ones on every seed, shrink on failure, and reject invalid guards
    explicit_ok = pc.check_state_machine(
        "toy_fsm_ok", _ToyMachine, rules, seed=0, trials=0, explicit=[(pc.Step("arm", None), pc.Step("disarm", None))],
    )
    assert explicit_ok.passed and explicit_ok.trials_run == 1
    explicit_fail = pc.check_state_machine(
        "toy_fsm_fail",
        _ToyMachine,
        rules,
        seed=0,
        trials=0,
        explicit=[(pc.Step("noop", 3), pc.Step("arm", None), pc.Step("trigger", 12))],
    )
    assert not explicit_fail.passed and explicit_fail.failure is not None
    assert explicit_fail.failure.minimal_steps == (pc.Step("arm", None), pc.Step("trigger", 5))
    with pytest.raises(ValueError, match="invalid"):
        pc.check_state_machine("toy_fsm_bad", _ToyMachine, rules, seed=0, trials=0, explicit=[(pc.Step("disarm", None),)])


# ---------------------------------------------------------------------------
# 2. Greenlight evaluator, orchestrator FSM, and diag privacy invariant suites
# ---------------------------------------------------------------------------

def test_evaluator_lifecycle_and_goal_safety_invariants() -> None:
    reports = prop_suites.check_evaluator_invariants(seed=0, scale="fast")
    for rep in reports:
        assert rep.passed, f"{rep.name} failed: {rep.failure}"


def test_every_merge_gate_closes_every_unattended_route_alone() -> None:
    gen = prop_suites._evaluator_case_gen()
    assert gen.contains is not None and all(gen.contains(c) for c in prop_suites._merge_gate_cases())  # else no shrinking
    controls = [prop_suites._ELIGIBLE | opens for opens, _closes in prop_suites._MERGE_ROUTES]
    merged = []
    for case in prop_suites._merge_gate_cases():
        ws, mr, gl = prop_suites._build_eval_inputs(case)
        res = evaluator.evaluate(ws, mr, None, gl=gl)
        if (res["step"], res["owner"]) == ("merge", "greenlight"):
            merged.append(case)
    assert merged == controls  # each route merges, and nothing with a gate closed does


@pytest.mark.parametrize("scale", ["fast", "deep"])
@pytest.mark.parametrize("seed", range(fuzz_backend.SMOKE_SEEDS))
def test_merge_audit_bypass_is_caught_on_every_smoke_seed(monkeypatch: pytest.MonkeyPatch, seed: int, scale: str) -> None:
    orig = evaluator.audited_merge

    def _failure(fault: Any) -> pc.PropertyFailure:
        monkeypatch.setattr(evaluator, "audited_merge", fault)
        rep = prop_suites.check_evaluator_invariants(seed=seed, scale=scale)[0]
        assert rep.failure is not None, "a merge without its audit passed"
        return rep.failure

    # Every merge goes ahead, whatever the audit said
    failure = _failure(lambda _ws, _mr, merge, **_kw: ("greenlight", "merge without audit", merge))
    assert failure.minimal["audit_ok"] is False and "unsafe merge bypassed gate" in failure.error

    # The audit is asked and passes, but the command isn't pinned to what it read
    def _unpinned(ws: Any, mr: Any, merge: Any, **kw: Any) -> Any:
        owner, action, cmd = orig(ws, mr, merge, **kw)
        return owner, action, merge if owner == "greenlight" else cmd

    assert "not pinned to its audit" in _failure(_unpinned).error


@pytest.mark.parametrize("route", range(len(prop_suites._MERGE_ROUTES)))
def test_a_single_route_skipping_the_audit_is_caught(monkeypatch: pytest.MonkeyPatch, route: int) -> None:
    control = prop_suites._ELIGIBLE | prop_suites._MERGE_ROUTES[route][0]
    orig = evaluator.merge_approval

    def _buggy(ws: Any, mr: Any, opts: Any, merge: Any, *, gl: Any) -> Any:
        if all(gl.cfg[k] == control[k] for k in ("human_approval", "auto_merge", "automerge", "full_send", "approved_by", "yolo_assumed")):
            pin = [sys.executable, str(prop_suites.SCRIPTS_DIR / "audit.py"), "checked-merge", ws["forge"], ws["project"], "42",
                   mr["target_branch"], prop_suites._HEAD_SHA, prop_suites._TARGET_OID, *merge]
            return "greenlight", "merge without audit", pin  # looks right, so only the skipped audit can give it away
        return orig(ws, mr, opts, merge, gl=gl)

    monkeypatch.setattr(evaluator, "merge_approval", _buggy)
    rep = prop_suites.check_evaluator_invariants(seed=0, scale="fast")[0]
    assert rep.failure is not None and "unsafe merge bypassed gate" in rep.failure.error


# Each guard in front of an unattended merge: (its code, the code without it)
_MERGE_GUARDS = {
    "peer hold": ('if why := gl._mod("fullsend").peer_hold({**ws, "mr": mr}):', "if False:"),
    "verdict peer hold": ('if why := v.get("peer_hold"):', "if False:"),
    "closed": ('if v.get("closed"):', "if False:"),
    "audit pending": ('if v.get("pending"):', "if False:"),
    "audit failed": ('if not v.get("ok") or not pin:', "if not pin:"),
    "no pin": ('if not v.get("ok") or not pin:', 'if not v.get("ok"):'),
    "pin head": ('if mr.get("sha") and base and v.get("target_oid") else None', 'if base and v.get("target_oid") else None'),
    "pin base": ('if mr.get("sha") and base and v.get("target_oid") else None', 'if mr.get("sha") and v.get("target_oid") else None'),
    "pin target": ('if mr.get("sha") and base and v.get("target_oid") else None', 'if mr.get("sha") and base else None'),
    "goal hold": ('if gl.intents(ws, mr)["is_held"]:', "if False:"),
    "stay draft": ('if gl.intents(ws, mr)["stay_draft"]:', "if False:"),
    "merge status": ('if mr.get("detailed_merge_status") != "mergeable":', "if False:"),
    "base branch": ('if default and base != default and not flag_on(opts, "merge_any_base"):', "if False:"),
    "full send member": ("if not checks or not gl._full_send_is_member(ws):", "if not checks:"),
    "full send checks": ("if not checks or not gl._full_send_is_member(ws):", "if not gl._full_send_is_member(ws):"),
    "full send base": ('if not default or mr.get("target_branch") != default:', "if False:"),
    "full send trust": ("    return not held\n", "    return True\n"),
    "full send approved config": ("held = snap and not ok and (", "held = snap and ("),
    "full send trust, doc": ('(snap.get("lifecycle") or trust_mod.LIFECYCLE) in (snap.get("files") or {})', "False"),
    "full send trust, knobs": ('(snap.get("config") or {}).get("lifecycle")', "False"),
    "human approval": ("if not gl.repo_human_approval(opts) or set(", "if True or set("),
    "own approval": ("- {gl._me(), gl.repo_bot(proj)}", "- {gl.repo_bot(proj)}"),
    "bot approval": ("- {gl._me(), gl.repo_bot(proj)}", "- {gl._me()}"),
    "automerge flag": ('if flag_on(opts, "automerge") and gl.repo_auto_merge(opts) and checks:', "if gl.repo_auto_merge(opts) and checks:"),
    "automerge checks": ('if flag_on(opts, "automerge") and gl.repo_auto_merge(opts) and checks:', 'if flag_on(opts, "automerge") and gl.repo_auto_merge(opts):'),
    "approvals needed": ("not gl.approvals_needed(mr) and not explicit", "not explicit"),
    "explicit approval": ("not gl.approvals_needed(mr) and not explicit", "not gl.approvals_needed(mr)"),
    "yolo pin": ("if pin and not v.get(\"ok\") and gl._mod", "if not v.get(\"ok\") and gl._mod"),
    "yolo assumed": ('.assumed_good({**ws, "mr": mr, "next": {"step": "merge"}}, v)', ""),
    "never merges": ('return "greenlight", f"merge (semantic audit passed){via}", pin', 'return "me", f"merge?{via}", pin'),
}


def _module_without_guard(mod: types.ModuleType, guard: str, code: str, without: str) -> types.ModuleType:
    assert mod.__file__ is not None
    path = Path(mod.__file__)
    src = path.read_text(encoding="utf-8")
    assert src.count(code) == 1, f"the guard moved: point {guard!r} at its new code"
    broken = types.ModuleType(f"{mod.__package__ or 'broken'}.broken_{path.stem}")
    broken.__package__ = mod.__package__
    exec(compile(src.replace(code, without), str(path), "exec"), broken.__dict__)  # noqa: S102 - our own source, one guard out
    return broken


@pytest.mark.parametrize("guard", _MERGE_GUARDS)
def test_removing_any_one_merge_guard_is_caught(monkeypatch: pytest.MonkeyPatch, guard: str) -> None:
    code, without = _MERGE_GUARDS[guard]
    monkeypatch.setattr(prop_suites, "evaluator", _module_without_guard(evaluator, guard, code, without))
    for seed in range(fuzz_backend.SMOKE_SEEDS):
        rep = prop_suites.check_evaluator_invariants(seed=seed, scale="fast")[0]
        assert rep.failure is not None and rep.failure.error.startswith("AssertionError"), (seed, rep.failure)


def test_orchestrator_fullsend_parking_state_machine_invariants() -> None:
    for seed, scale in ((0, "fast"), (52, "deep")):  # seed=52/deep = fuzz_backend --seed 52 (pending 135s on held merge)
        rep = prop_suites.run_property_suites(seed=seed, scale=scale, suites=["orchestrator"])[0]
        assert rep.passed, f"{rep.name} (seed={seed}, scale={scale}) failed: {rep.failure}"


_PENDING_GUARDS = {
    "expired pending human_only false": ('"human_only": True,', '"human_only": False,', "old pending not human_only"),
    "expired pending human_only dropped": ('"human_only": True,', "", "old pending not human_only"),
    "fresh pending skip window": ('if ts - pending.get("ts", 0) < 120:', 'if ts - pending.get("ts", 0) < 100:', "fresh pending launch not skipped"),
}


@pytest.mark.parametrize("guard", _PENDING_GUARDS)
def test_removing_pending_launch_guard_is_caught_on_every_smoke_seed(
    monkeypatch: pytest.MonkeyPatch,
    guard: str,
) -> None:
    from orch import planner

    code, without, expected_err = _PENDING_GUARDS[guard]
    monkeypatch.setattr(orchestrate, "_orch_planner", _module_without_guard(planner, guard, code, without))
    for seed in range(fuzz_backend.SMOKE_SEEDS):
        rep = prop_suites.run_property_suites(seed=seed, scale="fast", suites=["orchestrator"])[0]
        assert rep.failure is not None and "AssertionError:" in rep.failure.error and expected_err in rep.failure.error, (
            seed,
            rep.failure,
        )


def test_removing_recent_dispatch_cooldown_is_caught_on_every_smoke_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_plan_agent = orchestrate._plan_agent

    def _no_cooldown(r: Any, card: Any, *args: Any, **kwargs: Any) -> Any:
        aged = {**card, "dispatches": [{**d, "ts": 0} if not d.get("pending") else d for d in card.get("dispatches") or []]}
        return orig_plan_agent(r, aged, *args, **kwargs)

    monkeypatch.setattr(orchestrate, "_plan_agent", _no_cooldown)
    for seed in range(fuzz_backend.SMOKE_SEEDS):
        rep = prop_suites.run_property_suites(seed=seed, scale="fast", suites=["orchestrator"])[0]
        assert rep.failure is not None and "AssertionError:" in rep.failure.error and "cooldown violated" in rep.failure.error, (
            seed,
            rep.failure,
        )


def test_diag_privacy_and_redaction_invariants(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reports = prop_suites.check_diag_privacy_invariants(seed=200, scale="fast")
    for rep in reports:
        assert rep.passed, f"{rep.name} failed: {rep.failure}"

    # Fail-closed check: malformed or empty-matching leak.re MUST cause diag.gate() to raise
    for bad_re in ("[unclosed\n", ".*\n"):
        (gl_home / "leak.re").write_text(bad_re, encoding="utf-8")
        monkeypatch.setattr(diag, "_leak", False)
        with pytest.raises(re.error):
            diag.gate()


# ---------------------------------------------------------------------------
# 3. Synthetic fault injection (proves suites catch bugs & shrink cleanly)
# ---------------------------------------------------------------------------

def test_synthetic_faults_are_caught_shrunk_and_formatted(monkeypatch: pytest.MonkeyPatch) -> None:
    # A. Evaluator hold-bypass fault -> caught & reported as security finding
    monkeypatch.setattr(evaluator, "HOLD_RE", re.compile(r"(?!x)x"))
    ev_reports = prop_suites.check_evaluator_invariants(seed=0, scale="fast")
    failed_ev = [r for r in ev_reports if not r.passed]
    assert failed_ev, "evaluator suite missed disabled HOLD_RE"
    finding_ev = prop_suites.report_to_finding(failed_ev[0], seed=0, make_finding_fn=fuzz_backend.make_finding)
    assert finding_ev["oracle"] == "security" and finding_ev["fixture"] == "invariants"
    assert "replay_token=" in finding_ev["details"]
    monkeypatch.undo()

    # B. Orchestrator stale-scan skip fault -> caught & shrunk to 1-step trace
    orig_plan = orchestrate.plan

    def _buggy_plan(rows: list[dict[str, Any]], cards: dict[str, Any], judge: bool = True) -> list[dict[str, Any]]:
        if any(r.get("_stale_forge") for r in rows):
            return [{"ws": rows[0]["name"], "id": rows[0]["id"], "do": "dispatch", "sig": "bug"}]
        return orig_plan(rows, cards, judge=judge)

    monkeypatch.setattr(orchestrate, "plan", _buggy_plan)
    fsm_rep = prop_suites.check_orchestrator_state_machine(seed=1, scale="fast")
    assert not fsm_rep.passed and fsm_rep.failure is not None
    assert fsm_rep.failure.minimal_steps == (pc.Step("plan_scan", "stale_forge"),)
    finding_fsm = prop_suites.report_to_finding(fsm_rep, seed=1, make_finding_fn=fuzz_backend.make_finding)
    assert finding_fsm["fixture"] == "invariants" and "minimal_len=1" in finding_fsm["details"]
    monkeypatch.undo()

    # C. Diag privacy leak.re fault -> BOTH diag reports fail & map to security oracle
    monkeypatch.setattr(diag, "leak", lambda strict=False: None)
    diag_reports = prop_suites.check_diag_privacy_invariants(seed=0, scale="fast")
    failed_diag = [r for r in diag_reports if not r.passed]
    assert {r.name for r in failed_diag} == {"diag_clean_event_privacy", "diag_bundle_and_redaction"}
    for rep in failed_diag:
        finding_diag = prop_suites.report_to_finding(rep, seed=0, make_finding_fn=fuzz_backend.make_finding)
        assert finding_diag["oracle"] == "security", finding_diag
    monkeypatch.undo()

    # D. Silent diag.event drop or missing trailing newline is caught by appended-line framing check
    monkeypatch.setattr(diag, "event", lambda *_a, **_kw: None)
    drop_reports = prop_suites.check_diag_privacy_invariants(seed=0, scale="fast")
    assert not drop_reports[0].passed and drop_reports[0].failure is not None
    monkeypatch.undo()

    def _no_newline_event(_kind: str, **_kw: Any) -> None:
        p = diag.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write('{"kind":"probe"}')

    monkeypatch.setattr(diag, "event", _no_newline_event)
    frame_reports = prop_suites.check_diag_privacy_invariants(seed=0, scale="fast")
    assert not frame_reports[0].passed and frame_reports[0].failure is not None
    monkeypatch.undo()

    # E. Cap-eviction + scoped reset stays consistent with ws_state.CAPS["dispatches"]
    with prop_suites.isolated_home("gl-cap-test-") as (home, saved):
        prop_suites._rebind_state_globals(home, saved)
        m = prop_suites._OrchestratorModel(home)
        prop_suites._rule_record_dispatch(m, {"pending": False, "same_sig": False})
        for _ in range(ws_state.CAPS["dispatches"]):
            prop_suites._rule_record_dispatch(m, {"pending": False, "same_sig": True})
        prop_suites._rule_reset_attempts(m, "current")
        m.check_invariants()

    # F. Scoped reset_attempts erroneously wiping all steps is caught by FSM
    orig_reset = ws_state.reset_attempts
    monkeypatch.setattr(ws_state, "reset_attempts", lambda key, *, step=None: orig_reset(key, step=None))
    reset_rep = prop_suites.check_orchestrator_state_machine(seed=3, scale="fast")
    assert not reset_rep.passed and reset_rep.failure is not None
    monkeypatch.undo()

    # F. parking.changing failing to persist parks.json record is caught without masking by _set
    monkeypatch.setattr(parking, "changing", lambda *_a, **_kw: contextlib.nullcontext())
    park_rep = prop_suites.check_orchestrator_state_machine(seed=2, scale="fast")
    assert not park_rep.passed and park_rep.failure is not None
    assert park_rep.failure.minimal_steps and park_rep.failure.minimal_steps[-1].rule == "park_ws"


# ---------------------------------------------------------------------------
# 4. CLI & fuzz_backend integration
# ---------------------------------------------------------------------------

def test_prop_suites_cli_and_fuzz_backend_invariants_suite(
    gl_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _ = gl_home
    rc_json = prop_suites.main(["--seed", "0", "--scale", "fast", "--suite", "evaluator", "--json"])
    assert rc_json == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 2 and all(r["passed"] for r in rows)

    rc_text = prop_suites.main(["--seed", "0", "--scale", "fast", "--suite", "evaluator"])
    out = capsys.readouterr().out
    assert rc_text == 0 and "PASS" in out

    # fuzz_backend exposes and runs the invariants suite cleanly
    assert "invariants" in fuzz_backend.SUITES
    assert "invariants" in fuzz_backend.SMOKE_SUITES
    assert fuzz_backend.fuzz_invariants(seed=0, scale="fast") == []
