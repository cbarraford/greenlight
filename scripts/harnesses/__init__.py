"""Behavioral harness adapters (`HarnessAdapter` protocol, registry, and shared screen-parsing primitives)."""
from __future__ import annotations

from harnesses import screen_parse
from harnesses.agy import AgyAdapter
from harnesses.claude import ClaudeAdapter
from harnesses.codex import CodexAdapter
from harnesses.generic import GeminiAdapter, GenericAdapter, OpencodeAdapter, PiAdapter
from harnesses.protocol import (
    BaseAdapter,
    HarnessAdapter,
    all_adapters,
    all_prompts,
    get_adapter,
    identify_agent,
    register,
)

# Register in canonical prompt-matching order (codex, agy, claude, gemini, opencode, pi).
register(CodexAdapter())
register(AgyAdapter())
register(ClaudeAdapter())
register(GeminiAdapter())
register(OpencodeAdapter())
register(PiAdapter())

__all__ = [
    "AgyAdapter",
    "BaseAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "GeminiAdapter",
    "GenericAdapter",
    "HarnessAdapter",
    "OpencodeAdapter",
    "PiAdapter",
    "all_adapters",
    "all_prompts",
    "get_adapter",
    "identify_agent",
    "register",
    "screen_parse",
]
