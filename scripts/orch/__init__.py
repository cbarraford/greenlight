"""Stdlib-only orchestrator domain modules decomposed out of `scripts/orchestrate.py`.

Layering invariant: modules in `scripts/orch/` are stdlib-only, never mutate
`sys.path`, and never import top-level `scripts/*.py` modules directly. Runtime
dependencies and monkeypatchable hooks are injected via `TickContext` or a
caller-supplied facade so both `scripts/orchestrate.py` compatibility tests and
pure unit tests work cleanly.
"""
from __future__ import annotations

from .context import TickContext

__all__ = ["TickContext"]
