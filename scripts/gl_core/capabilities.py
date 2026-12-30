"""Explicit `typing.Protocol` capability interfaces for pure-core modules.

Stdlib-only and zero I/O: pure domain logic in `scripts/gl_core/` declares the
exact read/policy capabilities it needs via these structural Protocols so callers
can pass either the live `greenlight` compatibility facade (`_SELF`) or minimal
pure test doubles without sacrificing static type safety.
"""
from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

DigestFn = Callable[[str], str]


@runtime_checkable
class Clock(Protocol):
    """Injectable wall-clock / calendar capability for deterministic pure logic."""

    def now(self) -> float: ...
    def today(self) -> dt.date: ...


def current_time(clock: Clock | None = None) -> float:
    """Return epoch seconds from `clock` or the system clock."""
    return time.time() if clock is None else clock.now()


def today_iso(clock: Clock | None = None) -> str:
    """Return YYYY-MM-DD from `clock` or the system local date."""
    return time.strftime("%Y-%m-%d") if clock is None else clock.today().isoformat()


@runtime_checkable
class ForgeRead(Protocol):
    """Read-only forge lookups and reference formatting."""

    def mr_state(self, forge: Any, project: str, iid: int) -> dict[str, Any] | None: ...
    def _ref_resolved(self, forge: Any, project: str, sigil: str, iid: int) -> bool: ...
    def forge_repo(self, project: str) -> str: ...
    def ref(self, forge: Any, n: Any) -> str: ...


@runtime_checkable
class ThreadReader(Protocol):
    """Read-only discussion thread inspection."""

    def unresolved(self, mr: dict[str, Any]) -> list[dict[str, Any]]: ...
    def awaiting_me(self, d: dict[str, Any]) -> bool: ...


@runtime_checkable
class StateReader(Protocol):
    """Read-only lifecycle, signoff, and repository metadata state."""

    def lifecycle(self, project: str) -> tuple[str, list[str]]: ...
    def lifecycle_doc(self, project: str) -> dict[str, Any]: ...
    def lifecycle_opts(self, project: str) -> Any: ...
    def signoffs(self) -> dict[str, list[str]]: ...
    def repo_main(self, project: str) -> str | None: ...
    def _repo_default_branch(self, path: Any) -> str | None: ...


@runtime_checkable
class VerifyReader(Protocol):
    """Verification receipt lookup, and the rebase carry-over, which writes the carried receipt to `verify.json`."""

    def verify_status(self, project: str, iid: Any, head_sha: Any, workspace: Any = None) -> dict[str, Any] | None: ...
    def _carry_verify(self, proj: str, mr: dict[str, Any], workspace: Any) -> Any: ...


@runtime_checkable
class RepoPolicyReader(Protocol):
    """Read-only per-repo policy resolution."""

    def repo_bot(self, project: str) -> str | None: ...
    def repo_auto_ready(self, opts: Any) -> bool: ...
    def repo_auto_merge(self, opts: Any) -> bool: ...
    def repo_merge_method(self, project: str, opts: Any = None) -> str: ...
    def repo_human_approval(self, opts: Any) -> bool: ...
    def approvals_needed(self, mr: dict[str, Any]) -> bool: ...


@runtime_checkable
class IntentContext(Protocol):
    """Narrow capability surface required by `evaluator.intents()`."""

    def mr_state(self, forge: Any, project: str, iid: int) -> dict[str, Any] | None: ...
    def _ref_resolved(self, forge: Any, project: str, sigil: str, iid: int) -> bool: ...
    def _mod(self, name: str) -> Any: ...
    def when(self, text: str, today: dt.date | None = None) -> str | None: ...


@runtime_checkable
class FullSendMergeContext(Protocol):
    """Narrow capability surface required by `evaluator.full_send_may_merge()`."""

    def _full_send_is_member(self, ws: dict[str, Any]) -> bool: ...
    def _repo_default_branch(self, path: Any) -> str | None: ...
    def repo_main(self, project: str) -> str | None: ...
    def _mod(self, name: str) -> Any: ...


@runtime_checkable
class CustomStepContext(Protocol):
    """Narrow capability surface required by `evaluator.check_custom()`."""

    HERE: Path

    def lifecycle_doc(self, project: str) -> dict[str, Any]: ...
    def signoffs(self) -> dict[str, list[str]]: ...


@runtime_checkable
class MetadataContext(Protocol):
    """Narrow capability surface required by `evaluator.check_metadata()`."""

    def forge_repo(self, project: str) -> str: ...
    def repo_bot(self, project: str) -> str | None: ...
    def intents(self, ws: dict[str, Any], mr: dict[str, Any] | None = None) -> dict[str, Any]: ...
    def lifecycle_opts(self, project: str) -> Any: ...
    def repo_auto_ready(self, opts: Any) -> bool: ...
    def _full_send_is_member(self, ws: dict[str, Any]) -> bool: ...


@runtime_checkable
class AuditMergeContext(Protocol):
    """Narrow capability surface required by `evaluator.audited_merge()`."""

    HERE: Path

    def _mod(self, name: str) -> Any: ...
    def _audit_merge_verdict(self, ws: dict[str, Any], mr: dict[str, Any]) -> dict[str, Any]: ...
    def _audit_summary(self, v: dict[str, Any]) -> str: ...


@runtime_checkable
class MergeApprovalContext(AuditMergeContext, Protocol):
    """Narrow capability surface required by `evaluator.merge_approval()`."""

    def lifecycle_doc(self, project: str) -> dict[str, Any]: ...
    def repo_human_approval(self, opts: Any) -> bool: ...
    def _me(self) -> str: ...
    def repo_bot(self, project: str) -> str | None: ...
    def repo_auto_merge(self, opts: Any) -> bool: ...
    def _full_send_may_merge(self, ws: dict[str, Any], mr: dict[str, Any], proj: str, checks: list[str]) -> bool: ...
    def approvals_needed(self, mr: dict[str, Any]) -> bool: ...


@runtime_checkable
class CheckMergeContext(MergeApprovalContext, Protocol):
    """Narrow capability surface required by `evaluator.check_merge()`."""

    def lifecycle_opts(self, project: str) -> Any: ...
    def repo_merge_method(self, project: str, opts: Any = None) -> str: ...
    def forge_repo(self, project: str) -> str: ...
    def intents(self, ws: dict[str, Any], mr: dict[str, Any] | None = None) -> dict[str, Any]: ...
    def _repo_default_branch(self, path: Any) -> str | None: ...
    def ref(self, forge: Any, n: Any) -> str: ...


@runtime_checkable
class StepResultContext(Protocol):
    """Narrow capability surface required by `evaluator.step_result()`."""

    def ref(self, forge: Any, n: Any) -> str: ...
    def lifecycle_doc(self, project: str) -> dict[str, Any]: ...


@runtime_checkable
class ParkedStepContext(Protocol):
    """Narrow capability surface required by `evaluator.parked_step()`."""

    def intents(self, ws: dict[str, Any], mr: dict[str, Any] | None = None) -> dict[str, Any]: ...
    def ref(self, forge: Any, n: Any) -> str: ...


@runtime_checkable
class GoalStepContext(StepResultContext, Protocol):
    """Narrow capability surface required by `evaluator.goal_step()`."""

    def check(self, step: str, mr: dict[str, Any] | None, ws: dict[str, Any], milestone: dict[str, Any] | None) -> tuple[str, str, Any] | None: ...


@runtime_checkable
class EvaluatorContext(
    ForgeRead,
    ThreadReader,
    StateReader,
    VerifyReader,
    RepoPolicyReader,
    IntentContext,
    FullSendMergeContext,
    CustomStepContext,
    MetadataContext,
    CheckMergeContext,
    ParkedStepContext,
    GoalStepContext,
    Protocol,
):
    """Composite capability surface passed to `evaluator.evaluate()` and `evaluator.check()`."""

    def stack_step(self, ws: dict[str, Any], mr: dict[str, Any]) -> tuple[str, str, Any] | None: ...
