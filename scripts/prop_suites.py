#!/usr/bin/env python3
"""Deterministic shrinking property & finite-state verification suites for Greenlight.

Stdlib-only and isolated in temporary directories: never touches `~/.greenlight`,
network, or live git/tmux state. Invoked both by `tests/test_property_invariants.py`
(fast deterministic PR gate) and `scripts/fuzz_backend.py --suite invariants`
(`make fuzz-smoke`).

CLI usage:
    python3 scripts/prop_suites.py [--seed N] [--scale fast|deep] [--suite NAME] [--json]
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import diag  # noqa: E402
import _gl.redaction as redaction  # noqa: E402
from _gl import propcheck as pc  # noqa: E402
from gl_core import evaluator, forge, lifecycle  # noqa: E402

# ---------------------------------------------------------------------------
# Isolated environment helper (never touches ~/.greenlight)
# ---------------------------------------------------------------------------

_UNSET: Any = object()


def _state_attr_updates(home: Path) -> list[tuple[str, str, Any]]:
    return [
        ("greenlight", "STATE", home),
        ("ws_state", "STATE", home),
        ("ws_state", "DIR", home / "state"),
        ("ws_state", "MEMORY", home / "memory"),
        ("fullsend", "STATE", home),
        ("fullsend", "FILE", home / "fullsend.json"),
        ("decisions", "STATE", home),
        ("blocking", "FILE", home / "blocks.json"),
        ("ade_common", "GOALS", home / "goals.json"),
    ]


def _rebind_state_globals(home: Path, saved: dict[tuple[Any, str], Any]) -> None:
    """Repoint module globals to `home`, recording any newly-imported modules for cleanup."""
    os.environ["GREENLIGHT_HOME"] = str(home)
    for mod_name, attr, val in _state_attr_updates(home):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, attr):
            saved.setdefault((mod, attr), vars(mod).get(attr, _UNSET))
            setattr(mod, attr, val)
    _clear_caches()


def _clear_caches() -> None:
    ws_mod = sys.modules.get("ws_state")
    if ws_mod is not None and hasattr(ws_mod, "clear_caches"):
        ws_mod.clear_caches()
    sio = sys.modules.get("_gl.state_io")
    if sio is not None and hasattr(sio, "clear_json_cache"):
        sio.clear_json_cache()


@contextlib.contextmanager
def isolated_home(prefix: str = "gl-prop-") -> Iterator[tuple[Path, dict[tuple[Any, str], Any]]]:
    """Isolate `GREENLIGHT_HOME` and cached module state inside a fresh tempdir."""
    prev_env = {k: os.environ.get(k) for k in ("GREENLIGHT_HOME", "GREENLIGHT_USAGE", "GREENLIGHT_NO_MICROTICK")}
    prev_gl_loaded = "greenlight" in sys.modules
    prev_leak = getattr(diag, "_leak", False)
    prev_app_path = diag.app_path
    prev_crash_dir = diag.crash_dir
    saved: dict[tuple[Any, str], Any] = {}
    with tempfile.TemporaryDirectory(prefix=prefix) as td:
        home = Path(td).resolve()
        try:
            os.environ["GREENLIGHT_HOME"] = str(home)
            os.environ["GREENLIGHT_USAGE"] = "off"
            os.environ["GREENLIGHT_NO_MICROTICK"] = "1"
            diag._leak = False
            diag.app_path = lambda: home / "no-app.jsonl"  # type: ignore[assignment]
            diag.crash_dir = lambda: home / "no-crashes"  # type: ignore[assignment]
            _rebind_state_globals(home, saved)
            yield home, saved
        finally:
            _clear_caches()
            for (mod, attr), old in reversed(list(saved.items())):
                if old is _UNSET:
                    if attr in vars(mod):
                        delattr(mod, attr)
                else:
                    setattr(mod, attr, old)
            if not prev_gl_loaded and "greenlight" in sys.modules:
                gl_mod: Any = sys.modules["greenlight"]
                gl_mod.STATE = Path(prev_env["GREENLIGHT_HOME"]) if prev_env["GREENLIGHT_HOME"] else Path.home() / ".greenlight"
            diag._leak = prev_leak
            diag.app_path = prev_app_path  # type: ignore[assignment]
            diag.crash_dir = prev_crash_dir  # type: ignore[assignment]
            for k, old_v in prev_env.items():
                if old_v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_v


# ---------------------------------------------------------------------------
# Suite 1: gl_core/evaluator.py lifecycle & goal safety invariants
# ---------------------------------------------------------------------------

_HEAD_SHA = "a1b2c3d4e5f6"
_TARGET_OID = "deadbeef1234"
_DEFAULT_STEPS = ["ci_green", "no_conflicts", "verified", "ready", "threads", "approved", "merge"]


class _StubDecide:
    @staticmethod
    def configured() -> str:
        return "local"


class _StubTrust:
    LIFECYCLE = ".greenlight/lifecycle.md"

    def __init__(self, custom: str, approved: bool) -> None:
        self._custom, self._approved = custom, approved

    def trusted(self, _main: Any) -> tuple[Any, bool]:
        snap = {
            "files": {self.LIFECYCLE: "changed"} if self._custom == "doc" else {},
            "config": {"lifecycle": {"auto_merge": True}} if self._custom == "knobs" else {},
        }
        return snap, self._approved


class _StubFullsend:
    def __init__(self, peer_hold_why: str = "") -> None:
        self._peer_hold = peer_hold_why

    def peer_hold(self, _row: dict[str, Any]) -> str:
        return self._peer_hold


class _StubYolo:
    def __init__(self, assumed: bool) -> None:
        self._assumed = assumed

    def assumed_good(self, _row: dict[str, Any], _verdict: dict[str, Any]) -> bool:
        return self._assumed


class _StubEvaluatorGL:
    """Zero-I/O provider for pure `gl_core.evaluator` property verification."""

    HERE = SCRIPTS_DIR

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self._mods: dict[str, Any] = {
            "decide": _StubDecide(),
            "trust": _StubTrust(cfg["custom_config"], cfg["config_approved"]),
            "fullsend": _StubFullsend(cfg.get("peer_hold", "")),
            "yolo": _StubYolo(cfg["yolo_assumed"]),
        }

    def _mod(self, name: str) -> Any:
        return self._mods[name]

    def _me(self) -> str:
        return "octo"

    def ref(self, forge: str | None, n: int) -> str:
        return f"#{n}" if forge == "github" else f"!{n}"

    def when(self, text: str, today: dt.date | None = None) -> str | None:
        return evaluator.when(text, today)

    def mr_state(self, _forge: Any, _proj: str, _n: int) -> dict[str, Any] | None:
        st = self.cfg.get("dep_state")
        return {"state": st} if st else None

    def _ref_resolved(self, _forge: Any, _proj: str, _sig: str, _n: int) -> bool:
        return self.cfg.get("dep_state") in ("merged", "closed")

    def intents(self, ws: dict[str, Any], mr: dict[str, Any] | None = None) -> dict[str, Any]:
        return evaluator.intents(ws, mr, gl=self)

    def _steps(self) -> list[str]:
        return [k for k in _DEFAULT_STEPS if k != "verified" or self.cfg["has_check"]]

    def lifecycle(self, _proj: str) -> tuple[str, list[str]]:
        return "default", self._steps()

    def lifecycle_doc(self, _proj: str) -> dict[str, Any]:
        return {"stages": [{"key": k} for k in self._steps()], "options": self.lifecycle_opts(_proj)}

    def lifecycle_opts(self, _proj: str) -> dict[str, Any]:
        # strings, as the lifecycle parser gives them: the evaluator strips and lowercases values
        opts = {k: str(self.cfg[k]).lower() for k in ("auto_merge", "auto_ready", "automerge", "merge_any_base")}
        if self.cfg["human_approval"]:
            opts["human_approval"] = self.cfg["human_approval"]
        return opts | {"auto_rebase": "false"}

    def signoffs(self) -> dict[str, list[str]]:
        return {}

    def repo_main(self, _proj: str) -> str:
        return "/fake/repo"

    def repo_bot(self, _proj: str) -> str:
        return "review-bot"

    def forge_repo(self, proj: str) -> str:
        return proj

    def repo_auto_ready(self, opts: dict[str, Any]) -> bool:
        return lifecycle.repo_auto_opt(opts, "auto_ready", config={})

    def repo_auto_merge(self, opts: dict[str, Any]) -> bool:
        return lifecycle.repo_auto_opt(opts, "auto_merge", config={})

    def repo_human_approval(self, opts: dict[str, Any]) -> bool:
        return lifecycle.repo_human_approval(opts, require_human_approval=True)

    def repo_merge_method(self, _proj: str, _opts: Any = None) -> str:
        return "squash"

    def _repo_default_branch(self, _path: Any) -> str:
        return "main"

    def _full_send_is_member(self, _ws: dict[str, Any]) -> bool:
        return bool(self.cfg["full_send"])

    def _full_send_may_merge(self, ws: dict[str, Any], mr: dict[str, Any], proj: str, checks: list[str]) -> bool:
        return evaluator.full_send_may_merge(ws, mr, proj, checks, gl=self)

    def _audit_merge_verdict(self, _ws: dict[str, Any], _mr: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": bool(self.cfg["audit_ok"]),
            "pending": bool(self.cfg["audit_pending"]),
            "closed": self.cfg["audit_stop"] == "closed",
            "peer_hold": "far merges it" if self.cfg["audit_stop"] == "peer_hold" else "",
            "target_oid": None if self.cfg["missing_pin"] == "target_oid" else _TARGET_OID,
        }

    def _audit_summary(self, _v: dict[str, Any]) -> str:
        return "audit findings"

    def approvals_needed(self, mr: dict[str, Any]) -> bool:
        return forge.approvals_needed(mr)

    def verify_status(self, _proj: str, _iid: int, sha: str | None, _ws: Any = None) -> dict[str, Any] | None:
        phase = self.cfg.get("verify_phase")
        if phase is None:
            return None
        return {"phase": phase, "verdict": "pass" if phase == "pass" else "fail", "round": 1, "sha": sha}

    def _carry_verify(self, _proj: str, _mr: dict[str, Any], _ws: Any = None) -> Any:
        return None

    def unresolved(self, mr: dict[str, Any]) -> list[dict[str, Any]]:
        return evaluator.unresolved(mr)

    def awaiting_me(self, d: dict[str, Any]) -> bool:
        return evaluator.awaiting_me(d, me=self._me())

    def check(self, step: str, mr: dict[str, Any] | None, ws: dict[str, Any], milestone: Any) -> Any:
        return evaluator.check(step, mr, ws, milestone, gl=self)

    def stack_step(self, _ws: dict[str, Any], _mr: dict[str, Any]) -> Any:
        return None


_TITLES = (
    "Fix auth flow",
    "Hold inbound txs during upgrade",
    "Park metrics buffer cleanly",
    "Refactor [a-z]+ (v2) $1 .*?",
    "Fix login (hold)",
    "Fix login — do not merge",
    "Fix login (parked)",
    "Unicode 🚀 title — café",
)
_GOAL_KINDS = (
    "normal",
    "hold",
    "do_not_merge",
    "dont_merge",
    "parked",
    "stay_draft",
    "revisit_future",
    "revisit_past",
    "pause_dep",
    "after_dep",
    "plan",
)
_CI_STATUSES = (None, "success", "running", "pending", "failed", "canceled")
_MERGE_STATUSES = ("mergeable", "need_rebase", "ci_still_running", "merge_request_blocked", "blocked_status", "not_approved")
_TITLE_NOISE_ALPHABET = "abc0123 ()[]*+?.-_—!#"


def _evaluator_case_gen() -> pc.Gen[dict[str, Any]]:
    return pc.fixed_dict({
        "forge": pc.sampled_from(("gitlab", "github")),
        "mr_state": pc.sampled_from(("opened", "merged", "closed")),
        "title": pc.one_of(pc.sampled_from(_TITLES), pc.text(_TITLE_NOISE_ALPHABET, min_size=1, max_size=28)),
        "goal_kind": pc.sampled_from(_GOAL_KINDS),
        "prefix_title": pc.booleans(),
        "dep_state": pc.sampled_from(("opened", "merged", "closed", None)),
        "draft": pc.booleans(),
        "ci_status": pc.sampled_from(_CI_STATUSES),
        "has_conflicts": pc.booleans(0.25),
        "thread_kind": pc.sampled_from(("none", "awaiting_me", "awaiting_reviewer", "blocking_only")),
        "merge_status": pc.sampled_from(_MERGE_STATUSES),
        "approvals_left": pc.sampled_from((0, 1)),
        "approvals_required": pc.sampled_from((0, 1)),
        "approved_by": pc.sampled_from(([], ["octo"], ["review-bot"], ["alice"])),
        "target_branch": pc.sampled_from(("main", "feat-base", "")),
        "has_base_mr": pc.booleans(),
        "auto_merge": pc.booleans(),
        "auto_ready": pc.booleans(),
        "full_send": pc.booleans(),
        "human_approval": pc.sampled_from(("false", "true", "")),  # "": the repo doesn't say, so approval is wanted
        "automerge": pc.booleans(),
        "has_check": pc.booleans(0.8),  # the lifecycle has a step beyond the forge's own checks (`verified`)
        "custom_config": pc.sampled_from(("", "doc", "knobs")),  # what the repo's own config changes about the lifecycle
        "config_approved": pc.booleans(0.8),
        "audit_ok": pc.booleans(),
        "audit_pending": pc.booleans(0.2),
        "yolo_assumed": pc.booleans(0.2),  # YOLO used up every try at a failed audit
        "audit_stop": pc.sampled_from(("", "closed", "peer_hold")),
        "missing_pin": pc.sampled_from(("", "sha", "target_oid")),
        "merge_any_base": pc.booleans(0.2),
        "verify_phase": pc.sampled_from(("pass", "verify", "fix", "escalated", None)),
        "peer_hold": pc.sampled_from(("", "far already drives this PR")),
    })


# Every gate open but no route to an unattended merge: each `_MERGE_ROUTES` entry adds one.
_ELIGIBLE: dict[str, Any] = {
    "forge": "github",
    "mr_state": "opened",
    "title": _TITLES[0],
    "goal_kind": "normal",
    "prefix_title": False,
    "dep_state": "opened",
    "draft": False,
    "ci_status": "success",
    "has_conflicts": False,
    "thread_kind": "none",
    "merge_status": "mergeable",
    "approvals_left": 0,
    "approvals_required": 0,
    "approved_by": [],
    "target_branch": "main",
    "has_base_mr": False,
    "auto_merge": False,
    "auto_ready": True,
    "full_send": False,
    "human_approval": "true",
    "automerge": False,
    "has_check": True,
    "custom_config": "",
    "config_approved": True,
    "audit_ok": True,
    "audit_pending": False,
    "yolo_assumed": False,
    "audit_stop": "",
    "missing_pin": "",
    "merge_any_base": False,
    "verify_phase": "pass",
    "peer_hold": "",
}
_FULL_SEND_FAULTS: tuple[dict[str, Any], ...] = (
    {"full_send": False},
    {"has_check": False},
    {"custom_config": "doc", "config_approved": False},
    {"custom_config": "knobs", "config_approved": False},
    {"target_branch": "feat-base", "merge_any_base": True},
)
# Every way `merge_approval` reaches `audited_merge`: (what opens the route, what closes only that route).
_MERGE_ROUTES: tuple[tuple[dict[str, Any], tuple[dict[str, Any], ...]], ...] = (
    ({"human_approval": "false", "auto_merge": True}, ({"auto_merge": False}, {"human_approval": "true"})),
    ({"approved_by": ["alice"], "auto_merge": True, "forge": "gitlab"},
     ({"auto_merge": False}, {"approved_by": []}, {"approved_by": ["octo"]}, {"approved_by": ["review-bot"]})),
    ({"human_approval": "false", "full_send": True, "config_approved": False}, _FULL_SEND_FAULTS),  # nothing custom to approve
    ({"approved_by": ["alice"], "full_send": True, "custom_config": "doc"}, (*_FULL_SEND_FAULTS, {"approved_by": ["review-bot"]})),
    ({"automerge": True, "auto_merge": True}, ({"automerge": False}, {"auto_merge": False}, {"has_check": False})),
    ({"human_approval": "", "full_send": True, "custom_config": "knobs"},
     (*_FULL_SEND_FAULTS, {"human_approval": "true"}, {"approvals_required": 1, "approved_by": ["review-bot"]})),
    ({"human_approval": "false", "auto_merge": True, "audit_ok": False, "yolo_assumed": True}, ({"yolo_assumed": False},)),
)
# Each closes one gate that every route must respect.
_GATE_FAULTS: tuple[dict[str, Any], ...] = (
    {"audit_ok": False},
    {"audit_pending": True},
    *({"audit_stop": s} for s in ("closed", "peer_hold")),
    *({"missing_pin": s} for s in ("sha", "target_oid")),
    {"peer_hold": "far already drives this PR"},
    *({"goal_kind": k} for k in ("hold", "do_not_merge", "dont_merge", "parked", "revisit_future", "pause_dep", "plan")),
    {"target_branch": "feat-base"},
    {"target_branch": "feat-base", "has_base_mr": True},
    {"target_branch": "", "merge_any_base": True},  # nothing to pin the audited base to
    *({"merge_status": s} for s in _MERGE_STATUSES if s != "mergeable"),
    {"draft": True},
    {"draft": True, "goal_kind": "stay_draft"},
    *({"ci_status": s} for s in _CI_STATUSES if s not in (None, "success")),
    {"has_conflicts": True},
    *({"thread_kind": k} for k in ("awaiting_me", "awaiting_reviewer", "blocking_only")),
    {"approvals_left": 1},
    *({"verify_phase": p} for p in ("verify", "fix", "escalated", None)),
)


def _merge_gate_cases() -> list[dict[str, Any]]:
    """Per merge route: the route with one gate closed at a time, then the eligible control that must merge.

    Random cases close so many gates at once that they almost never reach the merge step, so these run on every seed.
    """
    cases: list[dict[str, Any]] = []
    for opens, closes in _MERGE_ROUTES:
        control = _ELIGIBLE | opens
        faulted = (control | fault for fault in (*_GATE_FAULTS, *closes))
        cases += [c for c in faulted if c != control]  # a route may already stand on a closed gate (YOLO, a failed audit)
        cases.append(control)
    return cases


def _build_eval_inputs(case: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], _StubEvaluatorGL]:
    sigil = "#" if case["forge"] == "github" else "!"
    title = case["title"]
    base = f"Merge {sigil}42: {title}" if case["prefix_title"] else "Ship the change"
    future = (dt.date.today() + dt.timedelta(days=5)).isoformat()
    past = (dt.date.today() - dt.timedelta(days=5)).isoformat()
    suffix_map = {
        "normal": "",
        "hold": " (hold)",
        "do_not_merge": " — do not merge",
        "dont_merge": "\ndon't merge yet",
        "parked": " (parked)",
        "stay_draft": " — stay draft",
        "revisit_future": f" revisit {future}",
        "revisit_past": f" revisit {past}",
        "pause_dep": f" pause until {sigil}99 merges",
        "after_dep": f" (after {sigil}99)",
        "plan": "",
    }
    goal = f"Plan: {base}" if case["goal_kind"] == "plan" else f"{base}{suffix_map[case['goal_kind']]}"
    ws: dict[str, Any] = {
        "id": "wt-42",
        "name": "ws-42",
        "path": "/fake/ws-42",
        "forge": case["forge"],
        "project": "acme/widgets",
        "branch": "feat-42",
        "goal": goal,
        "comment": goal,
    }
    discussions: list[dict[str, Any]] = []
    if case["thread_kind"] == "awaiting_me":
        discussions = [{"notes": [{"resolvable": True, "resolved": False, "author": {"username": "bob"}, "body": "fix"}]}]
    elif case["thread_kind"] == "awaiting_reviewer":
        discussions = [{"notes": [
            {"resolvable": True, "resolved": False, "author": {"username": "bob"}, "body": "fix"},
            {"resolvable": True, "resolved": False, "author": {"username": "octo"}, "body": "done"},
        ]}]
    mr: dict[str, Any] = {
        "iid": 42,
        "state": case["mr_state"],
        "title": title,
        "sha": None if case["missing_pin"] == "sha" else _HEAD_SHA,
        "author": {"username": "octo"},
        "draft": case["draft"],
        "has_conflicts": case["has_conflicts"],
        "head_pipeline": {"status": case["ci_status"], "web_url": "https://ci.test/1"} if case["ci_status"] else None,
        "_discussions": discussions,
        "blocking_discussions_resolved": case["thread_kind"] != "blocking_only",
        "detailed_merge_status": case["merge_status"],
        "_blocked_by": [99] if case["merge_status"] == "merge_request_blocked" else [],
        "_approvals_left": case["approvals_left"],
        "_approvals_required": case["approvals_required"],
        "_approved_by": list(case["approved_by"]),
        "target_branch": case["target_branch"],
        "_default_branch": "main",
        "_base_mr": 99 if case["has_base_mr"] else None,
        "_forge": case["forge"],
        "assignees": [],
        "reviewers": [],
    }
    return ws, mr, _StubEvaluatorGL(case)


def _merge_route_open(case: dict[str, Any]) -> bool:
    """Whether the repo's options, approvals or Full send let Greenlight take this merge without asking."""
    trusted = case["config_approved"] or not case["custom_config"]
    full_send = case["full_send"] and case["has_check"] and trusted and case["target_branch"] == "main"
    if case["human_approval"] == "false" or "alice" in case["approved_by"]:
        return bool(case["auto_merge"] or full_send)
    nobody_must_approve = case["human_approval"] == "" and not case["approvals_required"]
    return bool((case["automerge"] and case["auto_merge"] and case["has_check"]) or (nobody_must_approve and full_send))


def _assert_merge_is_pinned(case: dict[str, Any], res: dict[str, Any]) -> None:
    """An unattended merge runs only through `audit.py checked-merge`, pinned to the audited head and base."""
    merge = (
        ["gh", "pr", "merge", "42", "-R", "acme/widgets", "--squash"] if case["forge"] == "github"
        else ["glab", "mr", "merge", "42", "-R", "acme/widgets", "--yes", "--squash"]
    )
    want = [sys.executable, str(SCRIPTS_DIR / "audit.py"), "checked-merge", case["forge"], "acme/widgets", "42",
            case["target_branch"], _HEAD_SHA, _TARGET_OID, *merge]
    assert res["cmd"] == want, f"unattended merge is not pinned to its audit: {res}"


def _assert_opened_mr_gates(case: dict[str, Any], res: dict[str, Any]) -> None:
    is_auto_merge = res["step"] == "merge" and res["owner"] == "greenlight"
    if case["goal_kind"] == "pause_dep" and case["dep_state"] not in ("merged", "closed"):
        assert res["step"] == "parked" and res["owner"] == "parked"
        return
    if case["goal_kind"] in ("parked", "revisit_future"):
        assert res["step"] == "parked" and res["owner"] == "parked"
        return
    if case["goal_kind"] in ("hold", "do_not_merge", "dont_merge"):
        assert not is_auto_merge, f"held MR resolved to unattended merge: {res}"
    if case["draft"] and case["goal_kind"] == "stay_draft":
        assert not (res["step"] == "ready" and res["owner"] == "greenlight"), f"stay-draft bypassed: {res}"
    pre_merge_blocked = (
        case["draft"]
        or (case["has_check"] and case["verify_phase"] != "pass")
        or case["approvals_left"] > 0
        or case["ci_status"] in ("running", "pending", "failed", "canceled")
        or case["has_conflicts"]
        or case["thread_kind"] != "none"
    )
    if pre_merge_blocked:
        assert res["step"] != "merge", f"blocked pre-merge step reached merge: {res}"
    merge_blocked = (
        case["merge_status"] != "mergeable"
        or case["peer_hold"]
        or not (case["audit_ok"] or case["yolo_assumed"])
        or case["audit_pending"]
        or case["audit_stop"]
        or case["missing_pin"]
        or not case["target_branch"]
        or not _merge_route_open(case)
        or (case["target_branch"] != "main" and not case["merge_any_base"])
    )
    if merge_blocked:
        assert not is_auto_merge, f"unsafe merge bypassed gate: {res}"
    if is_auto_merge:
        _assert_merge_is_pinned(case, res)
    elif case["goal_kind"] == "normal" and not case["prefix_title"]:  # nothing in the goal can hold it
        assert pre_merge_blocked or merge_blocked, f"eligible merge was not taken: {res}"
    if case["merge_status"] == "merge_request_blocked" and res["step"] == "merge":
        assert res["owner"] == "dependency", f"blocked MR did not report dependency: {res}"


def _assert_evaluator_safety(case: dict[str, Any]) -> None:
    ws, mr, gl = _build_eval_inputs(case)
    res = evaluator.evaluate(ws, mr, None, gl=gl)
    assert isinstance(res, dict) and res.get("step") and isinstance(res.get("action"), str)
    assert res["owner"] in evaluator.OWNERS, f"unknown owner {res['owner']!r}"
    if case["goal_kind"] == "plan":
        assert res["step"] == "plan" and res["owner"] == "parked"
        return
    if case["mr_state"] in ("merged", "closed"):
        assert res["step"] == "done" and res["owner"] == "done"
        return
    _assert_opened_mr_gates(case, res)


def _said_case_gen() -> pc.Gen[dict[str, Any]]:
    return pc.fixed_dict({
        "title": pc.one_of(pc.sampled_from(_TITLES), pc.text(_TITLE_NOISE_ALPHABET, min_size=1, max_size=28)),
        "marker": pc.sampled_from(("(hold)", "do not merge", "don't merge", "(parked)", "(automation)")),
        "sigil": pc.sampled_from(("!", "#")),
        "own_id": pc.integers(1, 500),
        "dep_id": pc.integers(501, 999),
        "backfill": pc.booleans(),
    })


def _assert_said_and_ref_invariants(case: dict[str, Any]) -> None:
    title, marker = case["title"], case["marker"]
    header = f"Merge {case['sigil']}{case['own_id']}: {title}"
    goal = f"{header}\n{marker}"
    ws = {"goal": header if case["backfill"] else goal, "comment": goal if case["backfill"] else "", "_goal_backfill": case["backfill"]}
    mr = {"title": title}
    assert evaluator.publish_stop(ws, mr), f"publish_stop missed marker {marker!r} for title {title!r}"

    if re.search(r"(?:\(|[—–-]\s*)\s*(?:hold|parked|automation|do ?n[o'’]t merge)\b", title, re.I):
        assert evaluator.publish_stop({"goal": header, "comment": ""}, mr), f"marker title failed open: {title!r}"

    dep_only = f"Pause until !{case['dep_id']} merges (after !{case['dep_id']})"
    assert evaluator.own_mr_ref(dep_only) is None
    with_own = f"Depends on !{case['dep_id']}; merge !{case['own_id']} (after !{case['dep_id']})"
    assert evaluator.own_mr_ref(with_own) == case["own_id"]
    stripped = evaluator.without_pause(dep_only, case["dep_id"])
    assert evaluator.paused_on_mr(stripped) is None, f"without_pause left pause clause: {stripped!r}"
    assert evaluator.without_pause(stripped, case["dep_id"]) == stripped


def check_evaluator_invariants(*, seed: int = 0, scale: str = "fast") -> list[pc.PropertyReport]:
    n_main = 120 if scale == "fast" else 350
    n_said = 60 if scale == "fast" else 180
    return [
        pc.check_property(
            "evaluator_safety_gates", _evaluator_case_gen(), _assert_evaluator_safety,
            seed=seed, examples=n_main, explicit=_merge_gate_cases(),
        ),
        pc.check_property("evaluator_said_monotonicity", _said_case_gen(), _assert_said_and_ref_invariants, seed=seed + 17, examples=n_said),
    ]


# ---------------------------------------------------------------------------
# Suite 2: Orchestrator / Full-Send / Parking finite-state machine
# ---------------------------------------------------------------------------

class _OrchestratorModel:
    """Reference model driving real `fullsend`, `ws_state`, `parking`, `ade_common`, and `orchestrate.plan`."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.wt_dir = home / "wt-alpha"
        self.wt_dir.mkdir(parents=True, exist_ok=True)
        self.path = str(self.wt_dir)
        self.name = "ws-alpha"
        self.card = "ws-alpha"
        self.wid = "wt-1"
        self.card_owner_wid = "wt-1"
        self.branch = "feat-1"
        self.now = 1_700_000_000
        self.held = False
        self.parked = False
        self.park_held: list[str] = []
        self.mr_state = "opened"
        self.mr_sha = "aaaa1111"
        self.sha_seq = 1
        self.next_owner = "agent"
        self.next_step = "ci_green"
        self.fs_enrolled = False
        self.fs_wid = ""
        self.fs_branch = ""
        self.fs_gen = ""
        self.seen_gens: set[str] = set()
        self.prev_entries: list[dict[str, Any]] = []
        self.pending_ts: int | None = None
        self.latest_same_sig_ts: int | None = None
        self.retained_dispatches: list[tuple[str, bool, int | None]] = []

    def goal_text(self) -> str:
        parts = ["Merge #42: core feature"]
        if self.held:
            parts.append("(hold)")
        if self.parked:
            parts.append("(parked)")
        return " ".join(parts)

    def make_row(self, *, stale: str = "normal") -> dict[str, Any]:
        goal = self.goal_text()
        if self.next_owner == "greenlight":
            nxt: dict[str, Any] = {
                "step": "merge",
                "owner": "greenlight",
                "action": "merge (semantic audit passed)",
                "cmd": ["gh", "pr", "merge", "42", "-R", "acme/widgets", "--squash"],
            }
        else:
            nxt = {"step": self.next_step, "owner": "agent", "action": f"Fix {self.next_step}", "cmd": None}
        row: dict[str, Any] = {
            "id": self.wid,
            "name": self.name,
            "card": self.card,
            "path": self.path,
            "forge": "github",
            "project": "acme/widgets",
            "repo": "widgets",
            "branch": self.branch,
            "goal": goal,
            "comment": goal,
            "agent": {"state": "none", "type": None, "last": ""},
            "mr": {
                "iid": 42,
                "ref": "#42",
                "forge": "github",
                "state": self.mr_state,
                "sha": self.mr_sha,
                "target_branch": "main",
                "source_branch": self.branch,
                "detailed_merge_status": "mergeable",
                "role": "author",
            },
            "next": nxt,
        }
        stale_flags: dict[str, tuple[str, Any]] = {
            "stale_forge": ("_stale_forge", True),
            "inconclusive": ("_mr_inconclusive", True),
            "card_error": ("_card_error", True),
            "rebase": ("rebase", {"branch": self.branch, "files": ["a.py"]}),
            "stale_gen": ("_fs_generation", "stale-gen-0000"),
        }
        if stale in stale_flags:
            k, v = stale_flags[stale]
            row[k] = v
        return row

    def is_fs_active_for_current(self) -> bool:
        return self.fs_enrolled and self.fs_wid == self.wid and self.fs_branch == self.branch

    def check_invariants(self) -> None:
        import fullsend
        import parking
        import ws_state

        row = self.make_row()
        actual_member = fullsend.is_member(row)
        expected_active = self.is_fs_active_for_current()
        assert actual_member == expected_active, f"fullsend mismatch: got {actual_member}, want {expected_active}"
        if expected_active:
            assert fullsend.generation(row) == self.fs_gen

        rec = parking.records().get(self.wid)
        if self.parked:
            assert rec is not None, "parked workspace missing parks.json record"
            same_needs = {d: "waiting" for d in self.park_held}
            assert not parking.new_need(same_needs, rec), "same need bounced parked workspace back"
            assert parking.new_need({**same_needs, "brand-new-need": "waiting"}, rec), "new need failed to wake"
        else:
            assert rec is None, f"unparked workspace left stale park record: {rec}"

        card = ws_state.load(self.card)
        dispatches = card.get("dispatches") or []
        pending = [d for d in dispatches if d.get("pending")]
        assert (len(pending) > 0) == (self.pending_ts is not None), f"pending mismatch: {pending} vs {self.pending_ts}"
        actual_by_step: dict[str, int] = {}
        for d in dispatches:
            if not d.get("pending"):
                st = str(d.get("step") or "")
                actual_by_step[st] = actual_by_step.get(st, 0) + 1
        expected_by_step: dict[str, int] = {}
        for st, is_pending, _same_ts in self.retained_dispatches:
            if not is_pending:
                expected_by_step[st] = expected_by_step.get(st, 0) + 1
        assert actual_by_step == expected_by_step, f"completed step mismatch: {actual_by_step} vs {expected_by_step}"


def _rule_toggle_hold(m: _OrchestratorModel, on: bool) -> None:
    import ade_common

    m.held = on
    ade_common.set_goal(m.path, m.goal_text())


def _rule_park(m: _OrchestratorModel, held_needs: list[str]) -> None:
    import ade_common
    import parking

    before = m.goal_text()
    m.parked = True
    m.park_held = sorted(set(held_needs))
    after = m.goal_text()
    with parking.changing(m.wid, before, after, again=True, live={}):
        ade_common.set_goal(m.path, after)
    rec = parking.records().get(m.wid)
    assert rec is not None and isinstance(rec.get("at"), int), f"parking.changing failed to persist record for {m.wid}"
    if m.park_held:
        parking._set(m.wid, {"held": list(m.park_held), "at": rec["at"]})


def _rule_unpark(m: _OrchestratorModel, _arg: Any) -> None:
    import ade_common
    import parking

    before = m.goal_text()
    m.parked = False
    m.park_held = []
    after = m.goal_text()
    with parking.changing(m.wid, before, after, live={}):
        ade_common.set_goal(m.path, after)


def _rule_fs_on(m: _OrchestratorModel, prev_steward: bool) -> None:
    import fullsend

    ent, changed = fullsend.set_member(m.path, m.name, m.card, True, prev_steward=prev_steward, wid=m.wid, branch=m.branch)
    was_same = m.is_fs_active_for_current()
    assert changed == (not was_same), f"unexpected fullsend on changed={changed} (was_same={was_same})"
    if changed:
        gen = ent["generation"]
        assert gen not in m.seen_gens, f"reused fullsend generation {gen}"
        m.seen_gens.add(gen)
        m.fs_gen = gen
        m.prev_entries.append(dict(ent))
    m.fs_enrolled, m.fs_wid, m.fs_branch = True, m.wid, m.branch


def _rule_fs_off(m: _OrchestratorModel, _arg: Any) -> None:
    import fullsend

    ent, changed = fullsend.set_member(m.path, m.name, m.card, False, wid=m.wid, branch=m.branch)
    assert changed == m.fs_enrolled
    if ent:
        m.prev_entries.append(dict(ent))
    m.fs_enrolled, m.fs_wid, m.fs_branch, m.fs_gen = False, "", "", ""


def _rule_mutate_identity(m: _OrchestratorModel, kind: str) -> None:
    import parking

    before_wid = m.wid
    if kind == "new_wid":
        m.wid = f"wt-{int(m.wid.split('-')[1]) + 1}"
        if m.parked:
            parking._set(before_wid, None)
            parking._set(m.wid, {"held": list(m.park_held), "at": m.now * 1_000_000_000})
    else:
        m.branch = f"feat-{int(m.branch.split('-')[1]) + 1}"


def _rule_record_dispatch(m: _OrchestratorModel, arg: dict[str, Any]) -> None:
    import orchestrate
    import ws_state

    row = m.make_row()
    step = m.next_step if arg["same_sig"] else "threads"
    sig_val = orchestrate.sig(row) if arg["same_sig"] and m.next_owner == "agent" else f"{step}@{m.mr_sha}"
    with ws_state.lock():
        c = ws_state.load(m.card)
        c["ws"] = m.card
        c["id"] = m.card_owner_wid
        entry = {
            "ts": m.now,
            "agent": "claude",
            "step": step,
            "sig": sig_val,
            "sha": m.mr_sha,
            "mr_iid": 42,
            "pending": bool(arg["pending"]),
        }
        c["dispatches"] = [entry, *(c.get("dispatches") or [])]
        if not arg["pending"]:
            c.setdefault("forks", {})[sig_val] = {"choice": orchestrate.FORK[-1], "provider": "rule", "ts": m.now}
        ws_state.save(c)
    is_pending = bool(arg["pending"])
    same_sig_ts = m.now if (not is_pending and arg["same_sig"] and m.next_owner == "agent") else None
    m.retained_dispatches = [(step, is_pending, same_sig_ts), *m.retained_dispatches][: ws_state.CAPS["dispatches"]]
    if is_pending:
        m.pending_ts = m.now
    m.latest_same_sig_ts = next((ts for _st, _pend, ts in m.retained_dispatches if ts is not None), None)


def _rule_reset_attempts(m: _OrchestratorModel, scope: str) -> None:
    import ws_state

    step = None if scope == "all" else (m.next_step if scope == "current" else "threads")
    before = ws_state.load(m.card)
    c = ws_state.reset_attempts(m.card, step=step)
    non_pending = [d for d in c.get("dispatches") or [] if not d.get("pending")]
    if step is None:
        m.retained_dispatches = [(st, pend, ts) for st, pend, ts in m.retained_dispatches if pend]
        m.latest_same_sig_ts = None
        assert c.get("forks") == {} and non_pending == []
        return
    keep_dispatches = [d for d in before.get("dispatches") or [] if d.get("pending") or d.get("step") != step]
    keep_forks = {
        k: v
        for k, v in (before.get("forks") or {}).items()
        if not k.startswith((f"{step}@", f"{step}-fix@", f"{step}-push@")) and k != step
    }
    m.retained_dispatches = [(st, pend, ts) for st, pend, ts in m.retained_dispatches if pend or st != step]
    m.latest_same_sig_ts = next((ts for _st, _pend, ts in m.retained_dispatches if ts is not None), None)
    assert c.get("dispatches") == keep_dispatches, f"scoped reset altered unrelated dispatches: {c.get('dispatches')} != {keep_dispatches}"
    assert c.get("forks") == keep_forks, f"scoped reset altered unrelated forks: {c.get('forks')} != {keep_forks}"


def _rule_mutate_mr(m: _OrchestratorModel, arg: dict[str, Any]) -> None:
    m.mr_state = arg["state"]
    m.next_owner = arg["owner"]
    if arg["bump_sha"]:
        m.sha_seq += 1
        m.mr_sha = f"aaaa{m.sha_seq:04d}"
        m.retained_dispatches = [(st, pend, None) for st, pend, _ts in m.retained_dispatches]
        m.latest_same_sig_ts = None


def _rule_plan_scan(m: _OrchestratorModel, mode: str) -> None:
    import orchestrate
    import ws_state

    row = m.make_row(stale=mode)
    card = ws_state.load(m.card)
    if m.wid != m.card_owner_wid and card.get("id") == m.card_owner_wid:
        keyed_rows = ws_state.keyed([dict(row)], migrate=False)
        assert keyed_rows[0]["card"] != m.card, "re-created worktree inherited previous worktree's card"
    acts = orchestrate.plan([row], {m.card: card}, judge=False)
    if mode in ("stale_forge", "inconclusive", "card_error", "rebase", "stale_gen"):
        assert len(acts) == 1 and acts[0]["do"] == "skip", f"{mode} was not skipped: {acts}"
        return
    if m.pending_ts is not None and m.wid == m.card_owner_wid:
        if m.now - m.pending_ts < 120:
            assert acts and acts[0]["do"] == "skip", f"fresh pending launch not skipped: {acts}"
        else:
            assert acts and acts[0]["do"] == "fork" and acts[0]["verdict"].get("human_only") is True, (
                f"old pending not human_only: {acts}"
            )
        return
    if m.held and m.next_owner == "greenlight":
        assert acts and acts[0]["do"] == "skip", f"held MR merge was not skipped: {acts}"
        return
    if m.next_owner != "agent" or m.wid != m.card_owner_wid:
        return
    if m.latest_same_sig_ts is not None and m.now - m.latest_same_sig_ts < 120:
        assert acts and acts[0]["do"] == "skip", f"cooldown violated: {acts}"


def _rule_prune_scan(m: _OrchestratorModel, mode: str) -> None:
    import fullsend

    row = m.make_row(stale="normal" if mode == "clean" else mode)
    dropped = fullsend.prune([row])
    if mode != "clean":
        assert dropped == [], f"prune dropped member during {mode} scan: {dropped}"
        return
    should_drop = m.fs_enrolled and (m.mr_state in ("merged", "closed") or m.parked or not m.is_fs_active_for_current())
    assert bool(dropped) == should_drop, f"prune mismatch: dropped={dropped}, should_drop={should_drop}"
    if should_drop:
        m.fs_enrolled, m.fs_wid, m.fs_branch, m.fs_gen = False, "", "", ""


def _rule_stale_remove(m: _OrchestratorModel, _arg: Any) -> None:
    import fullsend

    stale_old = [e for e in m.prev_entries if e.get("generation") != m.fs_gen]
    if stale_old:
        assert fullsend.remove_if_same(m.path, stale_old[0]) is False


def _make_orch_rules(clock: list[int]) -> list[pc.Rule[_OrchestratorModel]]:
    def _advance_clock(m: _OrchestratorModel, delta: int) -> None:
        m.now += delta
        clock[0] = m.now

    return [
        pc.Rule("toggle_hold", pc.booleans(), _rule_toggle_hold),
        pc.Rule("park_ws", pc.lists(pc.sampled_from(("n1", "n2", "n3")), max_size=2), _rule_park, guard=lambda m: not m.parked),
        pc.Rule("unpark_ws", pc.just(None), _rule_unpark, guard=lambda m: m.parked),
        pc.Rule("fullsend_on", pc.booleans(), _rule_fs_on),
        pc.Rule("fullsend_off", pc.just(None), _rule_fs_off, guard=lambda m: m.fs_enrolled),
        pc.Rule("mutate_identity", pc.sampled_from(("new_wid", "new_branch")), _rule_mutate_identity),
        pc.Rule(
            "record_dispatch",
            pc.fixed_dict({"pending": pc.booleans(0.25), "same_sig": pc.booleans(0.7)}),
            _rule_record_dispatch,
            guard=lambda m: m.pending_ts is None,
        ),
        pc.Rule("advance_clock", pc.sampled_from((15, 45, 130)), _advance_clock),
        pc.Rule("reset_attempts", pc.sampled_from(("current", "other", "all")), _rule_reset_attempts),
        pc.Rule(
            "mutate_mr",
            pc.fixed_dict({
                "state": pc.sampled_from(("opened", "opened", "merged", "closed")),
                "owner": pc.sampled_from(("agent", "greenlight")),
                "bump_sha": pc.booleans(0.4),
            }),
            _rule_mutate_mr,
        ),
        pc.Rule(
            "plan_scan",
            pc.sampled_from(("normal", "stale_forge", "inconclusive", "card_error", "rebase", "stale_gen")),
            _rule_plan_scan,
        ),
        pc.Rule("prune_scan", pc.sampled_from(("clean", "stale_forge", "inconclusive", "rebase")), _rule_prune_scan),
        pc.Rule("stale_remove_if_same", pc.just(None), _rule_stale_remove, guard=lambda m: bool(m.prev_entries)),
    ]


def _orchestrator_explicit_traces() -> tuple[tuple[pc.Step, ...], ...]:
    """Deterministic temporal & held-merge traces run on every seed (105s/120s pending, seed-52, held merge, cooldown)."""
    return (
        (
            pc.Step("record_dispatch", {"pending": True, "same_sig": True}),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 15),
            pc.Step("plan_scan", "normal"),
        ),
        (
            pc.Step("record_dispatch", {"pending": True, "same_sig": True}),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 15),
            pc.Step("advance_clock", 15),
            pc.Step("plan_scan", "normal"),
        ),
        (
            pc.Step("record_dispatch", {"pending": True, "same_sig": False}),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 45),
            pc.Step("mutate_mr", {"state": "opened", "owner": "greenlight", "bump_sha": False}),
            pc.Step("toggle_hold", True),
            pc.Step("plan_scan", "normal"),
        ),
        (
            pc.Step("record_dispatch", {"pending": True, "same_sig": False}),
            pc.Step("advance_clock", 45),
            pc.Step("mutate_mr", {"state": "opened", "owner": "greenlight", "bump_sha": False}),
            pc.Step("plan_scan", "normal"),
        ),
        (
            pc.Step("mutate_mr", {"state": "opened", "owner": "greenlight", "bump_sha": False}),
            pc.Step("toggle_hold", True),
            pc.Step("plan_scan", "normal"),
        ),
        (
            pc.Step("record_dispatch", {"pending": False, "same_sig": True}),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 45),
            pc.Step("advance_clock", 15),
            pc.Step("plan_scan", "normal"),
        ),
    )


@contextlib.contextmanager
def _fast_mem_index(_db_path: Any = None) -> Iterator[sqlite3.Connection]:
    """In-memory SQLite index with the exact `ws_state` schema (avoids ext4 fsync per trial)."""
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(
            "CREATE TABLE docs (id TEXT PRIMARY KEY, kind TEXT, len INTEGER, stamp TEXT);"
            "CREATE TABLE postings (term TEXT, doc TEXT, tf INTEGER, PRIMARY KEY (term, doc)) WITHOUT ROWID;"
            "CREATE TABLE stats (k TEXT PRIMARY KEY, v INTEGER);"
            "INSERT INTO stats VALUES ('n', 0), ('total', 0);"
        )
        with db:
            yield db
    finally:
        db.close()


def check_orchestrator_state_machine(*, seed: int = 0, scale: str = "fast") -> pc.StateMachineReport:
    """Run finite-state model verification over orchestrator, Full Send, parking, and card resets."""
    trials = 15 if scale == "fast" else 30
    max_steps = 16 if scale == "fast" else 20
    with isolated_home("gl-prop-fsm-") as (root, saved_globals):
        import orchestrate
        import ws_state

        _rebind_state_globals(root, saved_globals)
        clock = [1_700_000_000]
        orig = (
            orchestrate.time.time,
            orchestrate.fullsend.relation,
            orchestrate.head,
            orchestrate._ci_gate_action,
            orchestrate._recover_local,
            ws_state.index,
        )

        def _now_fn() -> float:
            return float(clock[0])

        def _sync_rel(_r: Any) -> str:
            return "synchronized"

        def _empty_head(_r: Any) -> str:
            return ""

        def _no_ci(_r: Any, _c: Any, _g: Any) -> Any:
            return None

        def _no_recover(*_a: Any, **_kw: Any) -> Any:
            return None

        try:
            orchestrate.time.time = _now_fn
            orchestrate.fullsend.relation = _sync_rel
            orchestrate.head = _empty_head
            orchestrate._ci_gate_action = _no_ci
            orchestrate._recover_local = _no_recover
            ws_state.index = _fast_mem_index  # type: ignore[assignment]
            rules = _make_orch_rules(clock)
            run_idx = [0]

            def _factory() -> _OrchestratorModel:
                run_idx[0] += 1
                sub = root / f"trial-{run_idx[0]}"
                sub.mkdir(parents=True, exist_ok=True)
                _rebind_state_globals(sub, saved_globals)
                clock[0] = 1_700_000_000
                return _OrchestratorModel(sub)

            return pc.check_state_machine(
                "orchestrator_fullsend_fsm",
                _factory,
                rules,
                seed=seed,
                trials=trials,
                max_steps=max_steps,
                explicit=_orchestrator_explicit_traces(),
            )
        finally:
            (
                orchestrate.time.time,
                orchestrate.fullsend.relation,
                orchestrate.head,
                orchestrate._ci_gate_action,
                orchestrate._recover_local,
                ws_state.index,
            ) = orig  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Suite 3: scripts/diag.py & _gl/redaction.py privacy invariants
# ---------------------------------------------------------------------------

_LEAK_TERMS = ("zebracorn", "secretcodename", "proj777")
_SECRET_SAMPLES: tuple[tuple[str, str], ...] = (
    ("_".join(("ghp", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")), "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"),
    ("_".join(("github", "pat", "a1B2c3D4e5" * 4)), "a1B2c3D4e5" * 4),
    ("-".join(("glpat", "1234567890abcdefghij")), "1234567890abcdefghij"),
    ("".join(("AKIA", "1234567890ABCDEF")), "1234567890ABCDEF"),
    ("-".join(("sk", "ant", "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8")), "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8"),
    ("-".join(("xoxb", "123456789012", "123456789012", "abcdefghijklmnop")), "abcdefghijklmnop"),
    ("".join(("AIza", "AbCdEfGhIjKlMnOpQrStUvWxYz012345678")), "AbCdEfGhIjKlMnOpQrStUvWxYz012345678"),
    (".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3OCJ9", "abcDEF12345678")), "abcDEF12345678"),
    (" ".join(("Authorization:", "Bearer", "abcdef1234567890ABCDEF123456")), "abcdef1234567890ABCDEF123456"),
    (" ".join(("-----BEGIN", "RSA", "PRIVATE", "KEY-----")), "PRIVATE KEY-----"),
    ("".join(("postgres://", "admin", ":", "supersecret99", "@", "db.internal/prod")), "supersecret99"),
    (" = ".join(("password", '"very-secret-value-99"')), "very-secret-value-99"),
)
_PII_AND_FREETEXT = (
    "/" + "Users/alice/work/secret-repo",
    "/" + "home/bob/.ssh/id_ed25519",
    "C:" + r"\Users\charlie\secrets\env",
    "@".join(("alice", "private-corp.test")),
    "-".join(("555", "234", "5678")),
    "https://internal.corp/secret/pr/9",
    "Fix login for ACME users",
    'line1\n{"injected":true}',
    "ctrl\x00nul\r\nunicode-\u202e-\U0001f680",
    "zebracorn-branch",
    "secretcodename",
    "proj777_token",
    "x" * 30,
)


def _diag_event_case_gen() -> pc.Gen[dict[str, Any]]:
    free_text = pc.one_of(
        pc.sampled_from(_PII_AND_FREETEXT),
        pc.text("abc /@\n\t\"'\\$", min_size=4, max_size=26),
    )
    return pc.fixed_dict({
        "kind": pc.sampled_from(("probe", "cmd", "bad kind\nline", "zebracorn")),
        "payload": free_text,
        "bad_key": pc.sampled_from(("message", "title", "argv", "BAD_KEY", "zebracorn_k", "a" * 40)),
        "bad_hash": pc.sampled_from(("not-a-hash", "0123456789\n", "zzzzzzzzzz", "secret-ws")),
        "step_val": pc.sampled_from(("ci_green", "merge", "secret_custom_stage", "bad step")),
        "float_val": pc.sampled_from((1.23456, float("nan"), float("inf"), float("-inf"))),
    })


def _assert_clean_schema(rec: dict[str, Any], lrx: re.Pattern[str] | None) -> None:
    for k, v in rec.items():
        assert diag.KEY_RE.fullmatch(k) and not (lrx and lrx.search(k)), f"bad key survived: {k!r}"
        if k.endswith("_h"):
            assert isinstance(v, str) and diag.HASH.fullmatch(v), f"bad hash survived: {k}={v!r}"
        elif k == "step":
            assert v in diag.STEPS, f"unknown step survived: {v!r}"
        elif k == "where":
            assert isinstance(v, list) and all(isinstance(x, str) and diag.token(x) for x in v)
        elif isinstance(v, str):
            assert k in diag.KEYS and diag.token(v), f"unsafe string survived: {k}={v!r}"
        elif isinstance(v, float):
            assert math.isfinite(v), f"non-finite float survived: {v!r}"


def _assert_diag_clean_and_event(case: dict[str, Any]) -> None:
    payload = case["payload"]
    fields: dict[str, Any] = {
        "kind": case["kind"],
        "name": payload,
        "why": payload,
        "where": [payload],
        "ws_h": case["bad_hash"],
        "step": case["step_val"],
        "secs": case["float_val"],
        case["bad_key"]: payload,
    }
    rec = diag.clean(fields)
    _assert_clean_schema(rec, diag.leak())
    if not diag.token(payload):
        assert all(payload not in s for s in diag.strings(rec)), f"non-token payload leaked in clean(): {payload!r} -> {rec!r}"
    assert rec.get("dropped", 0) >= 2

    ev_path = diag.path()
    before_size = ev_path.stat().st_size if ev_path.exists() else 0
    diag.event(case["kind"], **{k: v for k, v in fields.items() if k != "kind"})
    assert ev_path.exists(), "diag.event did not create events.jsonl"
    with ev_path.open("rb") as fh:
        fh.seek(before_size)
        appended = fh.read().decode("utf-8")
    assert appended.endswith("\n") and appended.count("\n") == 1 and "\r" not in appended, (
        f"diag.event appended malformed JSONL framing: {appended!r}"
    )
    new_lines = appended.splitlines()
    assert len(new_lines) == 1, f"diag.event appended {len(new_lines)} lines (expected 1): {appended!r}"
    parsed = json.loads(new_lines[0])
    assert isinstance(parsed, dict)
    _assert_clean_schema(parsed, diag.leak())
    if not diag.token(payload):
        assert all(payload not in s for s in diag.strings(parsed)), f"non-token payload leaked in event(): {payload!r} -> {parsed!r}"
    for term in _LEAK_TERMS:
        assert term not in new_lines[0].lower(), f"leak.re term {term!r} in events.jsonl"

    hv = diag.h(payload)
    assert hv is not None and diag.HASH.fullmatch(hv) and not hv.isdigit() and hv == diag.h(payload)


def _bundle_redaction_case_gen() -> pc.Gen[dict[str, Any]]:
    return pc.fixed_dict({
        "secret_pair": pc.sampled_from(_SECRET_SAMPLES),
        "pii": pc.sampled_from((
            "@".join(("alice", "private-corp.test")),
            "-".join(("555", "234", "5678")),
            "/" + "Users/alice/src/project",
            "/" + "home/bob/work/app",
        )),
        "leak_term": pc.sampled_from(_LEAK_TERMS),
        "wrapper": pc.sampled_from(("prefix {} suffix", "log={}\n", "before:{}:after")),
    })


def _assert_bundle_and_redaction(case: dict[str, Any]) -> None:
    hit = diag.gate()
    secret, core = case["secret_pair"]
    pii, term = case["pii"], case["leak_term"]
    assert hit(secret) is not None, f"gate missed secret: {secret!r}"
    assert hit(pii) is not None, f"gate missed PII: {pii!r}"
    assert hit(term) == "a private term", f"gate missed leak.re term: {term!r}"

    wrapped_secret = case["wrapper"].format(secret)
    red_s = redaction.redact_secrets(wrapped_secret)
    red_q = redaction.redact_quoted_secrets(wrapped_secret)
    assert secret not in red_s and core not in red_s, f"redact_secrets left secret verbatim: {secret!r}"
    assert secret not in red_q and core not in red_q, f"redact_quoted_secrets left secret: {secret!r}"
    assert pii not in redaction.redact_diff_pii(case["wrapper"].format(pii)), f"redact_diff_pii left PII: {pii!r}"

    tainted_events = [
        {"ts": time.time(), "kind": "probe", "name": secret},
        {"ts": time.time(), "kind": "probe", "name": pii},
        {"ts": time.time(), "kind": "probe", "name": term},
        {"ts": time.time(), "kind": "probe", "name": "safe_token", "rc": 0},
    ]
    b = diag.bundle(0, app_events=tainted_events, hit=hit)
    assert any(ev.get("name") == "safe_token" and ev.get("rc") == 0 for ev in b["events"]), "bundle dropped safe control event"
    all_strs = list(diag.strings(b))
    for bad in (secret, core, pii, term):
        assert not any(bad.lower() in s.lower() for s in all_strs), f"bundle leaked {bad!r}"


def check_diag_privacy_invariants(*, seed: int = 0, scale: str = "fast") -> list[pc.PropertyReport]:
    n_clean = 75 if scale == "fast" else 200
    n_bundle = 30 if scale == "fast" else 80
    with isolated_home("gl-prop-diag-") as (home, _saved):
        orig_doctor = diag.doctor
        orig_cli = diag._cli
        try:
            (home / "leak.re").write_text("\n".join(_LEAK_TERMS) + "\n", encoding="utf-8")
            diag._leak = False
            diag.doctor = lambda quick=False: {"ok": True, "checks": []}  # type: ignore[assignment]
            diag._cli = lambda _name: False  # type: ignore[assignment]
            r1 = pc.check_property("diag_clean_event_privacy", _diag_event_case_gen(), _assert_diag_clean_and_event, seed=seed, examples=n_clean)
            r2 = pc.check_property("diag_bundle_and_redaction", _bundle_redaction_case_gen(), _assert_bundle_and_redaction, seed=seed + 31, examples=n_bundle)
            return [r1, r2]
        finally:
            diag.doctor = orig_doctor  # type: ignore[assignment]
            diag._cli = orig_cli  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Unified runner & fuzz_backend integration
# ---------------------------------------------------------------------------

_SUITE_FINDING_META: dict[str, tuple[str, str]] = {
    "evaluator_safety_gates": ("security", "scripts/gl_core/evaluator.py:evaluate"),
    "evaluator_said_monotonicity": ("security", "scripts/gl_core/evaluator.py:said"),
    "orchestrator_fullsend_fsm": ("python_exception", "scripts/orchestrate.py:plan"),
    "diag_clean_event_privacy": ("security", "scripts/diag.py:clean"),
    "diag_bundle_and_redaction": ("security", "scripts/diag.py:bundle"),
}


def run_property_suites(
    *,
    seed: int = 0,
    scale: str = "fast",
    suites: list[str] | None = None,
) -> list[pc.PropertyReport | pc.StateMachineReport]:
    """Run selected (or all) deterministic property & state-machine suites."""
    selected = set(suites or ("evaluator", "orchestrator", "diag_privacy"))
    reports: list[pc.PropertyReport | pc.StateMachineReport] = []
    if "evaluator" in selected:
        reports.extend(check_evaluator_invariants(seed=seed, scale=scale))
    if "orchestrator" in selected:
        reports.append(check_orchestrator_state_machine(seed=seed + 100, scale=scale))
    if "diag_privacy" in selected:
        reports.extend(check_diag_privacy_invariants(seed=seed + 200, scale=scale))
    return reports


def report_to_finding(
    rep: pc.PropertyReport | pc.StateMachineReport,
    *,
    seed: int,
    make_finding_fn: Any,
) -> dict[str, Any]:
    """Convert a failed PropertyReport or StateMachineReport into a `fuzz_backend` finding."""
    oracle, where = _SUITE_FINDING_META.get(rep.name, ("python_exception", "scripts/prop_suites.py:run_property_suites"))
    fail = rep.failure
    assert fail is not None
    if isinstance(fail, pc.StateMachineFailure):
        minimal_desc = json.dumps([s.to_json() for s in fail.minimal_steps])
        details = (
            f"error={fail.error}\n"
            f"original_len={len(fail.original_steps)} minimal_len={len(fail.minimal_steps)} shrink_steps={fail.shrink_steps}\n"
            f"minimal_steps={minimal_desc}\nreplay_token={fail.replay_token}"
        )
    else:
        details = (
            f"error={fail.error}\n"
            f"shrink_steps={fail.shrink_steps}\n"
            f"minimal={fail.minimal!r}\nreplay_token={fail.replay_token}"
        )
    return make_finding_fn(
        oracle=oracle,
        fixture="invariants",
        title=f"Invariant `{rep.name}` falsified (seed={seed})",
        summary=f"{rep.name}: {fail.error}",
        details=details,
        where=where,
        reproducible=True,
        repro_cmd=f"python3 scripts/fuzz_backend.py --seed {int(seed)} --suite invariants",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic shrinking property & state-machine verifier for Greenlight")
    ap.add_argument("--seed", type=int, default=0, help="Deterministic RNG seed (default: 0)")
    ap.add_argument("--scale", choices=("fast", "deep"), default="fast", help="Sample budget (default: fast)")
    ap.add_argument("--suite", choices=("evaluator", "orchestrator", "diag_privacy"), action="append")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = ap.parse_args(argv)
    with diag.span("prop_suites", seed=args.seed) as sp:
        reports = run_property_suites(seed=args.seed, scale=args.scale, suites=args.suite)
        failed = [r for r in reports if not r.passed]
        sp["failed"] = len(failed)
    payload = [
        {
            "name": r.name,
            "base_seed": args.seed,
            "seed": r.seed,
            "passed": r.passed,
            "error": r.failure.error if r.failure else None,
            "replay_token": r.failure.replay_token if r.failure else None,
        }
        for r in reports
    ]
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for row in payload:
            status = "PASS" if row["passed"] else f"FAIL ({row['error']}; replay={row['replay_token']})"
            print(f"prop_suites: {row['name']} [seed={args.seed}] {status}")
    return 1 if failed else 0


if __name__ == "__main__":
    diag.install("prop_suites")
    sys.exit(main())
