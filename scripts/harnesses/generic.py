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

# The menu's first and last words, without spaces: a narrow pane wraps them anywhere.
_SETUP_HEAD = "?GetstartedHowwouldyouliketoauthenticateforthisproject?"
_SETUP_END = "(UseEntertoselect)TermsofServicesandPrivacyNoticeforGeminiCLI"
GEMINI_CMD_RE = re.compile(r"Allow execution of:?\s*(.+?)\??$", re.I)


def gemini_setup(lines: Sequence[object]) -> bool:
    """Whether the screen ends in Gemini's sign-in box: a session that quotes its words has an input box under them, and an
    approval that quotes them has its own first and last lines. A short pane cuts the box: its end with Gemini's alternate
    screen, else its top.
    ponytail: a pane too short for "? Get started" or for "for Gemini CLI" (about 6 rows, more when a warning sits above
    the box) isn't recognised."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    closed = bool(rows) and rows[-1].lstrip().startswith("╰")
    top = end = len(rows) - closed
    while top and rows[top - 1].lstrip().startswith("│"):
        top -= 1
    text = "".join("".join(BOX_UNI_RE.sub("", x.strip()) for x in rows[top:end]).split())
    above = rows[top - 1] if top else ""
    if not closed:  # a quoted box is indented
        return above.startswith("╭") and text.startswith("?Getstarted") and _SETUP_HEAD.startswith(text[:len(_SETUP_HEAD)])
    words, _, url = text.rpartition("https://")
    cut = not above.lstrip().startswith("╭") and words.endswith("forGeminiCLI") and _SETUP_END.endswith(words)
    return bool(re.fullmatch(r"[\w./-]+", url)) and (cut or words.endswith(_SETUP_END))


_GEMINI_STATIC_PREFIX = "Gemini CLI ("
_GEMINI_STATUS_PREFIXES: dict[str, tuple[str, ...]] = {
    "◇": ("Ready",),
    "✋": ("Action Required",),
    "✦": ("Working…", "Working...", "Working"),
    "⏲": ("Working…", "Working...", "Working"),
}


class GeminiAdapter(BaseAdapter):
    """Behavioral adapter for Gemini CLI."""

    name: str = "gemini"
    # Gemini CLI sets dynamic status titles (`◇  Ready (<dir>)`, `✦  Working… (<dir>)` /
    # `✦  <thought> (<dir>)`, `✋  Action Required (<dir>)`, `⏲  Working… (<dir>)`)
    # or static `Gemini CLI (<dir>)` while running under `node` on macOS/npm installs.
    command_names: tuple[str, ...] = ("gemini",)
    command_prefixes: tuple[str, ...] = ("gemini-",)
    prompts: tuple[tuple[str, str, str], ...] = GEMINI_PROMPTS

    def match_title(self, title: str) -> bool:
        t = (title or "").rstrip()
        if not t:
            return False
        if t.startswith(_GEMINI_STATIC_PREFIX):
            return len(t) > len(_GEMINI_STATIC_PREFIX) and t[len(_GEMINI_STATIC_PREFIX)] not in (")", " ")
        g = t[:1]
        statuses = _GEMINI_STATUS_PREFIXES.get(g)
        if not statuses or len(t) < 3 or t[1] != " ":
            return False
        body = t[1:].lstrip(" ")
        for status in statuses:
            if body == status:
                return True
            prefix = f"{status} ("
            if body.startswith(prefix) and len(body) > len(prefix) and body[len(prefix)] not in (")", " "):
                return True
        # Dynamic thought summaries use two spaces after ✦/⏲ and a trailing ` (<folder>)`.
        if g in ("✦", "⏲") and t.startswith(f"{g}  ") and t.endswith(")"):
            head, sep, folder = body[:-1].rpartition(" (")
            return bool(sep and head.strip() and folder.strip() and ")" not in folder)
        return False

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
