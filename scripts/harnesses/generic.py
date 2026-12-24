"""Generic and lightweight per-harness behavioral adapters (Gemini CLI, OpenCode, Pi, fallback)."""
from __future__ import annotations

import re
from collections.abc import Sequence

from harnesses.protocol import BaseAdapter
from harnesses.screen_parse import BOX_UNI_RE, plain

GEMINI_PROMPTS: tuple[tuple[str, str, str], ...] = (
    ("gemini", "trust", r"Do you trust this folder\?"),
    ("gemini", "command", r"Allow execution of\b.*\?"),
    ("gemini", "edit", r"Apply this change\?"),
)

# Gemini's own sign-in menu (0.74.1). Enter picks "Sign in with Google", which opens a browser.
GEMINI_SETUP_TEXT = "Gemini isn't signed in: choose how to sign in in the terminal, then the agent starts on its task"

_GEMINI_SETUP_END_RE = re.compile(
    r"\(Use Enter to select\) Terms of Services and Privacy Notice for Gemini CLI https://[\w./ -]+[╰─╯ ]*$")
GEMINI_CMD_RE = re.compile(r"Allow execution of:?\s*(.+?)\??$", re.I)


def gemini_setup(lines: Sequence[object]) -> bool:
    """Whether the screen ends in Gemini's sign-in box: a session that quotes its words has an input box under them, and an
    approval that quotes its question lacks the box's last lines. Those are matched because a short pane cuts the box's top.
    ponytail: a pane too short for "(Use Enter to select)" (under about 8 rows) isn't recognised."""
    rows = [t for x in lines if (t := plain(str(x)).strip())]
    top = max((i for i, x in enumerate(rows) if x.startswith("╭")), default=0)
    box = " ".join(" ".join(BOX_UNI_RE.sub("", x) for x in rows[top:]).split())  # joined: a narrow pane wraps them
    return bool(rows) and rows[-1].startswith("╰") and bool(_GEMINI_SETUP_END_RE.search(box))


class GeminiAdapter(BaseAdapter):
    """Behavioral adapter for Gemini CLI."""

    name = "gemini"
    command_names = ("gemini",)
    command_prefixes = ("gemini-",)
    prompts = GEMINI_PROMPTS

    def extract_prompt_cmd(
        self, rows: Sequence[str], top: int, idx: int, last: int, kind: str, text: str
    ) -> str:
        del rows, top, idx, last, kind
        m = GEMINI_CMD_RE.search(text)
        return m[1].strip() if m else ""


class OpencodeAdapter(BaseAdapter):
    """Behavioral adapter for OpenCode."""

    name = "opencode"
    command_names = ("opencode",)
    command_prefixes = ("opencode-",)


class PiAdapter(BaseAdapter):
    """Behavioral adapter for Pi."""

    name = "pi"
    command_names = ("pi",)


class GenericAdapter(BaseAdapter):
    """Fallback adapter for unknown or custom harnesses."""

    name = "generic"
