"""Pure unit tests for `scripts/gl_core/capabilities.py` and `scripts/orch/policy.py`.

Zero disk I/O, zero subprocesses, and never touches `~/.greenlight`.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from gl_core import capabilities, evaluator  # noqa: E402
from orch import policy as orch_policy  # noqa: E402


def digest(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:12]


class FixedClock:
    """Deterministic `Clock` test double."""

    def __init__(self, epoch: float, day: dt.date) -> None:
        self._epoch = epoch
        self._day = day

    def now(self) -> float:
        return self._epoch

    def today(self) -> dt.date:
        return self._day


def test_clock_protocol_and_helpers() -> None:
    clock = FixedClock(1_700_000_000.0, dt.date(2026, 6, 15))
    assert isinstance(clock, capabilities.Clock)
    assert capabilities.current_time(clock) == 1_700_000_000.0
    assert capabilities.today_iso(clock) == "2026-06-15"
    assert isinstance(capabilities.current_time(), float)
    assert len(capabilities.today_iso()) == 10


def test_evaluator_parked_step_uses_injected_clock() -> None:
    class StubParkedCtx:
        def intents(self, ws: dict[str, Any], mr: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"is_held": False, "stay_draft": False, "is_parked": False, "revisit_date": "2026-06-20"}

        def ref(self, forge: Any, n: Any) -> str:
            return f"#{n}"

    ctx = StubParkedCtx()
    assert isinstance(ctx, capabilities.ParkedStepContext)
    ws = {"goal": "revisit 2026-06-20", "forge": "github"}

    before = FixedClock(1_700_000_000.0, dt.date(2026, 6, 19))
    on_day = FixedClock(1_700_086_400.0, dt.date(2026, 6, 20))
    parked = evaluator.parked_step(ws, None, gl=ctx, clock=before)
    assert parked is not None and parked["waiting_on"] == {"kind": "date", "until": "2026-06-20"}
    assert evaluator.parked_step(ws, None, gl=ctx, clock=on_day) is None


def test_greenlight_module_satisfies_runtime_capability_protocols(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl-home"))
    import greenlight  # noqa: PLC0415

    for proto in (
        capabilities.ForgeRead,
        capabilities.ThreadReader,
        capabilities.StateReader,
        capabilities.VerifyReader,
        capabilities.RepoPolicyReader,
        capabilities.IntentContext,
        capabilities.FullSendMergeContext,
        capabilities.CustomStepContext,
        capabilities.MetadataContext,
        capabilities.AuditMergeContext,
        capabilities.MergeApprovalContext,
        capabilities.CheckMergeContext,
        capabilities.StepResultContext,
        capabilities.ParkedStepContext,
        capabilities.GoalStepContext,
        capabilities.EvaluatorContext,
    ):
        assert isinstance(greenlight._SELF, proto), f"greenlight._SELF missing {proto.__name__}"
    assert os.environ["GREENLIGHT_HOME"] == str(tmp_path / "gl-home")


def test_triage_rig_min_and_released_by_dial() -> None:
    assert orch_policy.triage_rig_min(0.75, default_min=0.75, rig_min=0.5) == 0.5
    assert orch_policy.triage_rig_min(0.9, default_min=0.75, rig_min=0.5) == 0.9
    assert orch_policy.triage_rig_min(0.3, default_min=0.75, rig_min=0.5) == 0.3
    assert orch_policy.triage_rig_min(0.0, default_min=0.75, rig_min=0.5) == 0.0

    valid_conf = lambda v: float(v) if orch_policy.is_num(v) and 0.0 <= float(v) <= 1.0 else None
    held = {"choice": orch_policy.FORK[-1], "picked": orch_policy.FORK[0], "confidence": 0.65, "provider": "jev"}

    assert orch_policy.released_by_dial(held, None, "gen1", stale=False, min_confidence=0.6, valid_confidence_fn=valid_conf) is True
    assert orch_policy.released_by_dial(held, None, "gen1", stale=False, min_confidence=0.75, valid_confidence_fn=valid_conf) is False
    assert orch_policy.released_by_dial(held, None, "", stale=False, min_confidence=0.5, valid_confidence_fn=valid_conf) is False
    assert orch_policy.released_by_dial(held, {"choice": 0}, "gen1", stale=False, min_confidence=0.5, valid_confidence_fn=valid_conf) is False
    assert orch_policy.released_by_dial(held, None, "gen1", stale=True, min_confidence=0.5, valid_confidence_fn=valid_conf) is False
    assert orch_policy.released_by_dial({**held, "human_only": True}, None, "gen1", stale=False, min_confidence=0.5, valid_confidence_fn=valid_conf) is False
    assert orch_policy.released_by_dial({**held, "provider": "local"}, None, "gen1", stale=False, min_confidence=0.5, valid_confidence_fn=valid_conf) is False
    assert orch_policy.released_by_dial({**held, "provider": "rule"}, None, "gen1", stale=False, min_confidence=0.5, valid_confidence_fn=valid_conf) is False
    assert orch_policy.released_by_dial({**held, "picked": orch_policy.FORK[-1]}, None, "gen1", stale=False, min_confidence=0.5, valid_confidence_fn=valid_conf) is False


def test_push_fork_and_situation_matching() -> None:
    assert orch_policy.push_pr_sha({"sig": "verified-push@aaa111:bbb222"}) == "bbb222"
    assert orch_policy.push_pr_sha({"sig": "verified@bbb222"}) == "bbb222"
    assert orch_policy.same_sha("abcdef123", "abcdef") is True
    assert orch_policy.same_sha("abcdef", "123456") is False
    assert orch_policy.same_sha(None, "abc") is False

    card = {
        "dispatches": [{"sig": "verified@sha1", "role": "push"}],
        "forks": {
            "verified@sha1": {"choice": orch_policy.FORK[-1]},
            "verified@sha2": {"choice": orch_policy.FORK[-1], "push_fork": True},
            "verified@sha3": {"choice": orch_policy.FORK[-1], "for_verify": True},
        },
    }
    assert orch_policy.legacy_push_only_dispatches(card, "verified@sha1") is True
    assert orch_policy.legacy_push_only_dispatches(card, "ci_green@sha1") is False
    assert orch_policy.is_push_only_fork(card, "verified@sha1") is True
    assert orch_policy.is_push_only_fork(card, "verified@sha2") is True
    assert orch_policy.is_push_only_fork(card, "verified@sha3") is False
    assert orch_policy.is_push_only_fork(card, "ci_green@sha1") is False
    assert orch_policy.legacy_push_fork_key(card, "verified-push@loc:sha1", "sha1") == "verified@sha1"
    assert orch_policy.legacy_push_fork_key(card, "verified@sha1", "sha1") is None

    assert orch_policy.carries_over({"choice": orch_policy.FORK[-1]}) is True
    assert orch_policy.carries_over({"choice": orch_policy.FORK[0], "rejudged": True, "done": False}) is True
    assert orch_policy.carries_over({"choice": orch_policy.FORK[0], "rejudged": True, "done": True}) is False
    assert orch_policy.carries_over("not-a-dict") is False

    assert orch_policy.same_situation({"sig": "verified-push@loc:pr"}, "verified-push@loc:pr", "pr") is True
    assert orch_policy.same_situation({"sig": "verified@pr", "role": "push"}, "verified-push@loc:pr", "pr") is True
    assert orch_policy.same_situation({"sig": "verified@pr", "role": "push"}, "verified@pr", "pr") is False
    assert orch_policy.same_situation({"sig": "verified@pr", "role": "verify"}, "verified@pr", "pr") is True
    assert orch_policy.same_situation({"sig": "ci_green@pr"}, "verified@pr", "pr") is False


def test_ci_fingerprinting_conflict_turn_and_handoff_pane() -> None:
    row = {"next": {"step": "ci_green"}, "mr": {"failed_jobs": [{"id": 2}, {"url": "https://ci/1"}]}}
    dig = orch_policy.ci_jobs_digest(row, digest_fn=digest)
    assert len(dig) == 12
    assert orch_policy.ci_mark(row, digest_fn=digest) == {"ci": dig}
    assert orch_policy.ci_mark({"next": {"step": "merge"}, "mr": row["mr"]}, digest_fn=digest) == {}
    assert orch_policy.ci_superseded(row, {"ci": "different000"}, is_human=False, digest_fn=digest) is True
    assert orch_policy.ci_superseded(row, {"ci": "different000"}, is_human=True, digest_fn=digest) is False
    assert orch_policy.ci_superseded(row, {"ci": dig}, is_human=False, digest_fn=digest) is False
    assert orch_policy.ci_superseded(row, {}, is_human=False, digest_fn=digest) is False

    conflict_row = {
        "next": {"step": "no_conflicts"},
        "mr": {"role": "author", "conflicts": True, "sha": "abc", "target_branch": "main"},
    }
    assert orch_policy.conflict_turn(conflict_row) is True
    assert orch_policy.conflict_turn({**conflict_row, "next": {"step": "no_conflicts", "cascade": "rebase"}}) is False

    assert orch_policy.is_dirty_hold({"local_hold": True, "hold": {"status": "dirty"}}) is True
    assert orch_policy.is_dirty_hold({"local_hold": True, "hold": {"status": "dirty", "undo_of": "u1"}}) is False
    assert orch_policy.is_dirty_hold({"local_hold": True, "hold": {"status": "ahead"}}) is False

    assert orch_policy.handoff_pane_key({"_handoff_pane": "%9"}) == "%9"
    assert orch_policy.handoff_pane_key({
        "next": {"agent": "codex", "action": "claude out of tokens"},
        "agent": {"pane_key": "basement:%3"},
    }) == "basement:%3"
    assert orch_policy.handoff_pane_key({"next": {"agent": "codex", "action": "Fix CI"}}) == ""


def test_fork_record_answer_attempts_and_retry_limit() -> None:
    v = {"ping_key": "@stuck:c1:s1", "auto_id": "a1", "ts": 100}
    records = [
        {"id": "d1", "key": "@stuck:c1:s1", "answered": 90, "choice": 0},
        {"id": "d2", "key": "@stuck:c1:s1", "answered": 110, "choice": 0, "answer_via": "deadline", "did": None},
    ]
    assert orch_policy.fork_record(v, records) == records[1]
    assert orch_policy.fork_answer(v, records) is None  # unclaimed deadline ignored

    records.append({"id": "d3", "key": "@undo:a1", "answered": 120, "choice": 1})
    assert orch_policy.fork_record(v, records) == records[2]
    assert orch_policy.fork_answer(v, records) == records[2]

    records.append({"id": "d4", "key": "@other", "loop_keys": ["@stuck:c1:s1"], "answered": 130, "undone": True})
    assert orch_policy.fork_answer(v, records) is None

    row = {"next": {"step": "ci_green"}, "mr": {"failed_jobs": [{"id": 1}], "threads_fingerprint": "tf", "threads": 2, "verify": {"ts": 55}}}
    k_ci = orch_policy.attempt_key(row, "ci_green@abc", "tok", "g1", digest_fn=digest)
    k_th = orch_policy.attempt_key(row, "threads@abc", "tok", "g1", digest_fn=digest)
    k_vf = orch_policy.attempt_key(row, "verified-fix@abc", "tok", "g1", digest_fn=digest)
    assert len({k_ci, k_th, k_vf}) == 3

    card = {"fs_recovery": {"key": k_ci, "attempts": 2, "ci": orch_policy.ci_jobs_digest(row, digest_fn=digest)}}
    assert orch_policy.count_attempts(row, card, "ci_green@abc", "tok", "g1", digest_fn=digest) == 2
    assert orch_policy.count_attempts(row, card, "ci_green@abc", "tok", "", digest_fn=digest) == 0
    assert orch_policy.count_attempts(row, {"fs_recovery": {"key": "mismatch", "attempts": 2}}, "ci_green@abc", "tok", "g1", digest_fn=digest) == 0
    assert orch_policy.count_attempts(row, {"fs_recovery": {"key": k_ci, "attempts": 2, "ci": "other"}}, "ci_green@abc", "tok", "g1", digest_fn=digest) == 0

    clock = FixedClock(1_700_000_500.0, dt.date(2026, 6, 15))
    assert orch_policy.retry_limit(row, "ci_green@abc", None, None, 1, clock=clock, digest_fn=digest) is None
    lim = orch_policy.retry_limit(row, "ci_green@abc", None, None, 2, clock=clock, digest_fn=digest)
    assert lim is not None and lim["human_only"] is True and lim["ts"] == 1_700_000_500 and "ci" in lim
    # Human answer releases the pause once
    cached_ask = {"choice": orch_policy.FORK[-1], "human_only": True, "done": True}
    assert orch_policy.retry_limit(row, "ci_green@abc", cached_ask, {"answer_via": "user", "choice": 0}, 2, clock=clock, digest_fn=digest) is None
    assert orch_policy.retry_limit(row, "ci_green@abc", cached_ask, None, 2, clock=clock, digest_fn=digest) is None
    rep = orch_policy.retry_limit(row, "no_conflicts@abc", None, None, 1, repeated={"onto": "main"}, clock=clock, digest_fn=digest)
    assert rep is not None and rep["conflict_target"] == "main" and "Conflict recovery" in rep["why"]


def test_fullsend_rejudge_given_back_and_cooldown() -> None:
    clock = FixedClock(2_000.0, dt.date(2026, 6, 15))
    cached = {"choice": orch_policy.FORK[-1], "provider": "jev", "ts": 100, "ping_key": "@stuck:c:s"}
    member = {"since": 200}
    assert orch_policy.stale_for_full_send(cached, None, member) is True
    assert orch_policy.stale_for_full_send(cached, None, None) is False
    assert orch_policy.stale_for_full_send({**cached, "ts": 300}, None, member) is False
    assert orch_policy.stale_for_full_send({**cached, "ts": 300, "retry_model": True}, None, member) is True
    assert orch_policy.stale_for_full_send({**cached, "provider": "rule"}, None, member) is False
    assert orch_policy.stale_for_full_send({**cached, "rejudged": True}, None, member) is False

    verdict = {"choice": orch_policy.FORK[0], "ts": 500}
    assert orch_policy.rejudged(cached, verdict, {"provider": "local"}, ping_open=True) is None
    rj_act = orch_policy.rejudged(cached, verdict, {"provider": "claude"}, ping_open=False)
    assert rj_act is not None and rj_act["rejudged"] is True and rj_act["ts"] == 100 and rj_act["ping_key"] == "@stuck:c:s" and rj_act["done"] is False
    rj_ask = orch_policy.rejudged(cached, {"choice": orch_policy.FORK[-1], "ts": 500}, {"provider": "claude"}, ping_open=False)
    assert rj_ask is not None and "ping_key" not in rj_ask

    gb1 = orch_policy.given_back(cached, 1, ping_open=False, rejudge_tries=3, clock=clock)
    assert gb1["rejudge_at"] == 2000 and gb1["rejudged"] is False and gb1["ping_key"] == "@stuck:c:s"
    gb3 = orch_policy.given_back(cached, 3, ping_open=False, rejudge_tries=3, clock=clock)
    assert gb3["rejudged"] is True and "ping_key" not in gb3 and gb3["done"] is False

    cd = orch_policy.rejudge_cooldown({"rejudge_at": 1_800}, rejudge_every=600, clock=clock)
    assert cd is not None and cd["do"] == "skip" and cd["recheck_at"] == 2_400
    assert orch_policy.rejudge_cooldown({"rejudge_at": 1_000}, rejudge_every=600, clock=clock) is None


def test_backfill_hold_answer_stall_retry_and_priority_blocked() -> None:
    row = {"mr": {"iid": 9, "state": "opened", "role": "author", "title": "Fix race"}, "comment": "keep tests"}
    assert orch_policy.backfill_goal(row, ref_str="#9") == "Merge #9: Fix race\n\nPrevious workspace note: keep tests"
    assert orch_policy.backfill_goal({**row, "mr": {**row["mr"], "role": "reviewer"}, "comment": ""}, ref_str="!9") == "Review !9: Fix race"
    assert orch_policy.backfill_goal({**row, "goal": "already set"}, ref_str="#9") is None

    hold = {"consumed": "d0"}
    assert orch_policy.classify_hold_answer(None, hold, chosen_id=None, is_acting=False, is_own=False, is_member=True, yolo_on=False) is None
    assert orch_policy.classify_hold_answer({"id": "d0", "answered": 1}, hold, chosen_id=None, is_acting=False, is_own=False, is_member=True, yolo_on=False) is None
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1, "did": "failed"}, hold, chosen_id=None, is_acting=False, is_own=False, is_member=True, yolo_on=False) is None
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1, "answer_via": "auto"}, hold, chosen_id="o0", is_acting=False, is_own=False, is_member=True, yolo_on=True) == "release"
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1, "answer_via": "auto"}, hold, chosen_id="fresh", is_acting=False, is_own=False, is_member=True, yolo_on=True) == "wait"
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1, "answer_via": "auto"}, hold, chosen_id="other", is_acting=False, is_own=False, is_member=True, yolo_on=False) is None
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1, "choice": 0}, hold, chosen_id=None, is_acting=False, is_own=False, is_member=True, yolo_on=False) == "release"
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1, "choice": 1}, hold, chosen_id=None, is_acting=False, is_own=False, is_member=True, yolo_on=False) == "paused"
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1}, hold, chosen_id="own", is_acting=False, is_own=True, is_member=True, yolo_on=False) == "wait"
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1, "did": "done"}, hold, chosen_id="own", is_acting=False, is_own=True, is_member=True, yolo_on=False) == "release"
    assert orch_policy.classify_hold_answer({"id": "d1", "answered": 1}, hold, chosen_id="x", is_acting=False, is_own=False, is_member=True, yolo_on=False) == "paused"

    stall_row = {"card": "c1", "next": {"step": "ci_green"}, "mr": {"sha": "abc"}}
    stall_card = {"dispatches": [{"sig": "ci_green@abc", "generation": "g1", "assignment": "a1"}]}
    want: dict[str, Any] = {"sig_val": "ci_green@abc", "assignment": "a1", "attempts": 1}
    assert orch_policy.stall_dispatch_matches(stall_row, stall_card, "g1", **want) is True
    assert orch_policy.stall_dispatch_matches(stall_row, stall_card, "", **want) is False
    assert orch_policy.stall_dispatch_matches(stall_row, stall_card, "g2", **want) is False
    assert orch_policy.stall_dispatch_matches(stall_row, {}, "g1", **want) is False
    assert orch_policy.stall_dispatch_matches({**stall_row, "card": None}, stall_card, "g1", **want) is False
    for off in ({"sig_val": "other@abc"}, {"assignment": "a2"}, {"attempts": 2}):
        assert orch_policy.stall_dispatch_matches(stall_row, stall_card, "g1", **{**want, **off}) is False
    conflict = {**stall_row, "next": {"step": "no_conflicts"},
                "mr": {"role": "author", "conflicts": True, "sha": "abc", "target_branch": "main"}}
    assert orch_policy.stall_dispatch_matches(conflict, stall_card, "g1", **want) is False

    base_row = {"next": {"owner": "agent", "step": "ci_green"}, "mr": {"sha": "s1", "state": "opened"}}
    base_card = {"full_send_wait": {"generation": "g1", "state": "human", "sha": "s1", "step": "ci_green", "why": "Decision required"}}
    assert orch_policy.priority_blocked_base(base_row, base_card, "g1") is True
    assert orch_policy.priority_blocked_base(base_row, base_card, "g2") is False
    assert orch_policy.priority_blocked_base({**base_row, "_stale_forge": True}, {}, "g1") is True
    assert orch_policy.priority_blocked_base(base_row, {"steward_drift": {"kind": "head_changed"}}, "g1") is True
    assert orch_policy.priority_blocked_base(base_row, {}, "g1") is False
