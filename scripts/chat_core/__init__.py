"""Stdlib-only domain modules decomposed out of `scripts/chat.py`.

Layering invariant: modules in `scripts/chat_core/` are stdlib-only (plus Tier-0
`_gl.state_io` and `_gl.harnesses_gen`), never mutate `sys.path`, and never import
top-level `scripts/*.py` modules directly. Runtime dependencies and monkeypatchable
hooks are injected via `ChatScope` / `ChatRuntime` or explicit callables so both
`scripts/chat.py` compatibility tests and pure unit tests work cleanly.
"""
from __future__ import annotations

from .scope import ChatRuntime, ChatScope

__all__ = ["ChatRuntime", "ChatScope"]
