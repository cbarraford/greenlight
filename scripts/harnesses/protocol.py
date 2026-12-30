"""Harness behavioral adapter protocol and central registry."""
from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from _gl import harnesses_gen


@runtime_checkable
class HarnessAdapter(Protocol):
    """Per-harness behavioral adapter for matching commands and extracting prompts."""

    name: str
    title_glyphs: tuple[str, ...]
    prompts: tuple[tuple[str, str, str], ...]

    def match_command(self, cmd_base: str) -> bool:
        """Return True if a tmux command basename belongs to this harness."""
        ...

    def match_title(self, title: str) -> bool:
        """Return True if a tmux pane title belongs to this harness."""
        ...

    def extract_prompt_cmd(
        self, rows: Sequence[str], top: int, idx: int, last: int, kind: str, text: str
    ) -> str:
        """Extract the command text associated with a blocking prompt at `rows[idx]`, or ''."""
        ...


class BaseAdapter:
    """Default implementation of `HarnessAdapter` for harnesses without custom TUI logic."""

    name: str = "generic"
    title_glyphs: tuple[str, ...] = ()
    title_prefixes: tuple[str, ...] = ()
    command_names: tuple[str, ...] = ()
    command_prefixes: tuple[str, ...] = ()
    prompts: tuple[tuple[str, str, str], ...] = ()

    def match_command(self, cmd_base: str) -> bool:
        if cmd_base in self.command_names:
            return True
        return any(cmd_base.startswith(p) for p in self.command_prefixes)

    def match_title(self, title: str) -> bool:
        if not title:
            return False
        if title[:1] in self.title_glyphs:
            return True
        return any(title.startswith(p) for p in self.title_prefixes)

    def extract_prompt_cmd(
        self, rows: Sequence[str], top: int, idx: int, last: int, kind: str, text: str
    ) -> str:
        del rows, top, idx, last, kind, text
        return ""


_REGISTRY: dict[str, HarnessAdapter] = {}
_FALLBACK_ADAPTER: HarnessAdapter = BaseAdapter()


def register(adapter: HarnessAdapter) -> HarnessAdapter:
    """Register a harness adapter by its canonical `name`."""
    _REGISTRY[adapter.name] = adapter
    return adapter


def get_adapter(name: str) -> HarnessAdapter:
    """Look up the adapter for `name` (resolving aliases), falling back to a generic adapter."""
    low = (name or "").strip().lower()
    canon = harnesses_gen.ALIASES.get(low, low)
    return _REGISTRY.get(canon, _FALLBACK_ADAPTER)


def all_adapters() -> tuple[HarnessAdapter, ...]:
    """Return all registered harness adapters in registration order."""
    return tuple(_REGISTRY.values())


def all_prompts() -> tuple[tuple[str, str, str], ...]:
    """Collect `(harness, kind, regex)` prompt specs from all registered adapters."""
    out: list[tuple[str, str, str]] = []
    for adapter in _REGISTRY.values():
        out.extend(adapter.prompts)
    return tuple(out)


def identify_agent(title: str, cmd: str = "") -> str | None:
    """Identify a Basement pane's harness from its tmux command or title glyph/prefix, else None."""
    low = os.path.basename((cmd or "").strip()).lower()
    if low:
        for adapter in _REGISTRY.values():
            if adapter.match_command(low):
                return adapter.name
    if title:
        for adapter in _REGISTRY.values():
            if adapter.match_title(title):
                return adapter.name
    # Codex also spins a braille title. Only infer Claude when the command is inconclusive.
    glyph = (title or "")[:1]
    if glyph and "⠀" <= glyph <= "⣿":
        return "claude"
    return None
