"""Generic and lightweight per-harness behavioral adapters (Gemini CLI, OpenCode, Pi, fallback)."""
from __future__ import annotations

import re
from collections.abc import Sequence

from harnesses.protocol import BaseAdapter
from harnesses.screen_parse import BOX_UNI_RE, plain

# Gemini's own sign-in and trust menus (0.74.1). Enter picks the default choice in the terminal.
GEMINI_SETUP_TEXT = "Gemini isn't signed in: choose how to sign in in the terminal, then the agent starts on its task"
GEMINI_TRUST_TEXT = "Do you trust the files in this folder?"

GEMINI_PROMPTS: tuple[tuple[str, str, str], ...] = (
    ("gemini", "trust", r"Do you trust this folder\?"),
    ("gemini", "command", r"Allow execution of\b.*\?"),
    ("gemini", "edit", r"Apply this change\?"),
)

# The menus' first and last words, without spaces: a narrow pane wraps them anywhere.
_SETUP_HEAD = "?GetstartedHowwouldyouliketoauthenticateforthisproject?"
_SETUP_END = "(UseEntertoselect)TermsofServicesandPrivacyNoticeforGeminiCLI"
_TRUST_HEAD = "".join(GEMINI_TRUST_TEXT.split())
_CTRL_O_HINT = "Press Ctrl+O to show more lines"
_BOX_TOP_RE = re.compile(r"^ ?╭─+╮$")
_BOX_BOT_RE = re.compile(r"^ ?╰─+╯$")
_TRUST_OPT_1_RE = re.compile(r"^(?:●\s*)?1\.\s+Trust folder(?:\s*\(.*|\s*…)?$")
_TRUST_OPT_PARENT_RE = re.compile(r"^(?:●\s*)?2\.\s+Trust parent(?:\s+folder(?:\s*\(.*|\s*…)?|\s*(?:f(?:o(?:l(?:d(?:er?)?)?)?)?)?…)?$")
_TRUST_OPT_2_NO_RE = re.compile(r"^(?:●\s*)?2\.\s+Don['’]t trust$")
_TRUST_OPT_3_NO_RE = re.compile(r"^(?:●\s*)?3\.\s+Don['’]t trust$")
_STARTUP_WARN_RE = re.compile(
    r"^⚠Warning:(?:"
    r"Truecolor\(24-bit\)supportnotdetected\."
    r"|256-colorsupportnotdetected\."
    r"|Limitedcolorsupportdetected\("
    r")"
)
GEMINI_CMD_RE = re.compile(r"Allow execution of:?\s*(.+?)\??$", re.I)


def _is_box_row(row: str) -> bool:
    indent = len(row) - len(row.lstrip(" "))
    s = row.lstrip(" ")
    return indent <= 1 and s.startswith("│") and s.endswith("│") and len(s) >= 2


def _is_ctrl_o_hint(row: str) -> bool:
    s = row.strip()
    if s == _CTRL_O_HINT:
        return True
    if s.endswith("…"):
        stem = s[:-1]
        return len(stem) >= len("Press Ctrl+O") and _CTRL_O_HINT.startswith(stem)
    return False


def _gemini_startup_warning(prefix: Sequence[str]) -> bool:
    """True when `prefix` ends with Gemini CLI's top-of-screen startup warning block (dismissed on first keypress),
    tolerating prior scrollback rows above the warning when `terminal read --limit 60` captures history."""
    if not prefix:
        return False
    i = len(prefix) - 1
    while i >= 0 and prefix[i].startswith(" "):
        i -= 1
    if i < 0 or not prefix[i].startswith("⚠"):
        return False
    return bool(_STARTUP_WARN_RE.match("".join("".join(prefix[i:]).split())))


def _is_gemini_trust_menu(inner: Sequence[str]) -> bool:
    for tail, patterns in (
        (inner[-3:], (_TRUST_OPT_1_RE, _TRUST_OPT_PARENT_RE, _TRUST_OPT_3_NO_RE)),
        (inner[-2:], (_TRUST_OPT_1_RE, _TRUST_OPT_2_NO_RE)),
    ):
        if (
            len(tail) == len(patterns)
            and all(rx.fullmatch(row) for rx, row in zip(patterns, tail, strict=True))
            and sum(1 for row in tail if row.startswith("●")) == 1
        ):
            return True
    return False


def gemini_trust(lines: Sequence[object]) -> str:
    """Return the trust question when the screen ends in Gemini's live folder-trust box (full, top-clipped in
    non-alternate buffer with `Press Ctrl+O…`, or bottom-clipped in alternate buffer / under a startup warning)."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    if not rows:
        return ""
    end = len(rows) - 1 if _is_ctrl_o_hint(rows[-1]) else len(rows)
    if end <= 0:
        return ""
    if _BOX_BOT_RE.fullmatch(rows[end - 1]):
        top = end - 1
        while top and _is_box_row(rows[top - 1]):
            top -= 1
        inner = [s for r in rows[top : end - 1] if (s := r.strip()[1:-1].strip())]
        above = rows[top - 1] if top else ""
        if _BOX_TOP_RE.fullmatch(above) and not "".join("".join(inner).split()).startswith(_TRUST_HEAD):
            return ""
        return GEMINI_TRUST_TEXT if _is_gemini_trust_menu(inner) else ""
    if end != len(rows):
        return ""
    top = end
    while top and _is_box_row(rows[top - 1]):
        top -= 1
    above = rows[top - 1] if top else ""
    if not _BOX_TOP_RE.fullmatch(above):
        return ""
    text = "".join("".join(r.strip()[1:-1] for r in rows[top:end]).split())
    if text.startswith(_TRUST_HEAD):
        return GEMINI_TRUST_TEXT
    if above.startswith(" ╭") and _gemini_startup_warning(rows[: top - 1]) and (not text or _TRUST_HEAD.startswith(text)):
        return GEMINI_TRUST_TEXT
    return ""


def gemini_setup(lines: Sequence[object]) -> bool:
    """Whether the screen ends in Gemini's sign-in box: a session that quotes its words has an input box under them, and an
    approval that quotes them has its own first and last lines. A short pane cuts the box: its end with Gemini's alternate
    screen (including when a startup color warning pushes `? Get started` offscreen below `╭───╮`), else its top."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    closed = bool(rows) and rows[-1].lstrip().startswith("╰")
    top = end = len(rows) - closed
    while top and rows[top - 1].lstrip().startswith("│"):
        top -= 1
    text = "".join("".join(BOX_UNI_RE.sub("", x.strip()) for x in rows[top:end]).split())
    above = rows[top - 1] if top else ""
    if not closed:  # a quoted box is indented
        if not above.startswith("╭"):
            return False
        if text.startswith("?Getstarted") and _SETUP_HEAD.startswith(text[:len(_SETUP_HEAD)]):
            return True
        return (
            bool(_BOX_TOP_RE.fullmatch(above))
            and _gemini_startup_warning(rows[: top - 1])
            and (not text or _SETUP_HEAD.startswith(text))
        )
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


def _has_folder_prefix(text: str, prefix: str) -> bool:
    return text.startswith(prefix) and len(text) > len(prefix) and text[len(prefix)] not in (")", " ")


def _has_trailing_folder(body: str) -> bool:
    if not body.endswith(")"):
        return False
    depth = 0
    for i in range(len(body) - 1, -1, -1):
        ch = body[i]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                return (
                    i > 0
                    and body[i - 1] == " "
                    and bool(body[:i].strip())
                    and bool(body[i + 1 : -1].strip())
                )
    return False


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
        if _has_folder_prefix(t, _GEMINI_STATIC_PREFIX):
            return True
        g = t[:1]
        statuses = _GEMINI_STATUS_PREFIXES.get(g)
        if not statuses or len(t) < 3 or t[1] != " ":
            return False
        body = t[1:].lstrip(" ")
        for status in statuses:
            if body == status or _has_folder_prefix(body, f"{status} ("):
                return True
        # Dynamic thought summaries use two spaces after ✦/⏲ and a trailing ` (<folder>)`.
        return g in ("✦", "⏲") and t.startswith(f"{g}  ") and _has_trailing_folder(body)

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
