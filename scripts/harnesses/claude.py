"""Claude Code behavioral adapter: prompts, AskUserQuestion screen match, and transcript scanner."""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

from harnesses.protocol import BaseAdapter
from harnesses.screen_parse import OPTION_RE, OUTPUT_RE, RULE_RE, plain

CLAUDE_PROMPTS: tuple[tuple[str, str, str], ...] = (
    ("claude", "trust", r"Do you trust the files in this folder\?"),
    ("claude", "trust", r"(?:Quick safety check:\s*)?Is this a project you created or one you trust\?"),
    ("claude", "trust", r"Trust this repository\?"),  # 2.1.357, in a git checkout
    # the one-time bypass-mode warning (Enter picks "No, exit"): answered in the terminal like a trust prompt
    ("claude", "trust", r"WARNING:\s*Claude Code running in Bypass Permissions mode"),
    ("claude", "permission", r"Do you want to (?:proceed|make this edit|create|allow|run)\b.*\?"),
    ("claude", "plan", r"(?:Claude has written up a plan\b.*)?Would you like to proceed\?"),
)

# Claude Code's own first-run screens (2.1.358): text style, sign-in, security notes. Its first message waits behind them.
SETUP_TEXT = "Claude Code's first-time setup isn't finished: answer its questions in the terminal, then the agent starts on its task"
_SETUP_BANNER_RE = re.compile(r"Welcome to Claude Code v\d")
_SETUP_RE = re.compile(r"\s*(?:Choose the text style that looks best|Select login method:|Paste code here if prompted|Security notes:"
                       r"|Use Claude Code's terminal setup\?|\W*(?:Login successful\.\s*)?Press Enter to continue)", re.I)
# In 30-37 row panes Claude draws its tall mascot and scrolls the banner off the top of the theme picker; short/narrow panes do too.
_THEME_HEAD_RE = re.compile(r" {0,2}(?:Choose the text style that looks best\b|To change this later, run /theme$)", re.I)
_THEME_OPT_RE = re.compile(r" {1,2}❯\s+\S")
_THEME_FOOT_RE = re.compile(
    r" {0,2}(?:↑/↓ to navigate · )?enter to continue · ctrl\+t to (?:disable|enable) highlighting$",
    re.I,
)
_THEME_RULE_RE = re.compile(r" {1,2}╌{6,}$")
_THEME_CLOSE_RE = re.compile(r" {1,2}3\s+\}$")
_THEME_DIFF_RE = re.compile(r"(?: {1,2}2\s+| {3,4})([+-])(.*)$")
_INDENT_0_2_RE = re.compile(r" {0,2}\S")
_SESSION_EDGE = "❯›>⏺●•✦─╭"


def project_folder(path: str) -> str:
    """The folder under ~/.claude/projects where Claude Code (2.1.358) keeps a directory's transcripts. It counts as
    JavaScript does, so an emoji is two characters, and a name over 200 is cut there and given a hash of the path."""
    if sys.platform == "darwin":
        path = unicodedata.normalize("NFC", path)  # as Claude does there, not on Linux: a decomposed é is one character
    name = re.sub(r"[^A-Za-z0-9]", lambda m: "--" if m[0] > "\uffff" else "-", path)
    if len(name) <= 200:
        return name
    raw, h, tail = path.encode("utf-16-le", "surrogatepass"), 0, ""
    for i in range(0, len(raw), 2):
        h = (h * 31 + raw[i] + (raw[i + 1] << 8)) & 0xFFFFFFFF
    h = min(h, (1 << 32) - h)  # abs() of it as a signed 32-bit number
    while h:
        h, digit = divmod(h, 36)
        tail = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + tail
    return f"{name[:200]}-{tail or '0'}"


TABS_RE = re.compile(r"^\s*←.*(?:☐|☒)")  # Claude Code's picker for several questions
CLAUDE_SPIN_RE = re.compile(r"^[·✢✳✶✻✽*]\s\S.*…\s*\(\d+[hms]\b")
CLAUDE_NO_CMD_RE = re.compile(r"Do you want to (?:make this edit|create)\b", re.I)
_BASH_HEAD_RE = re.compile(r"\s*Bash command\s*", re.I)


# user lines Claude Code writes itself: a background task that finished, a local command (/usage; /goal starts a turn) and
# what it printed. A skill you ran starts with <command-message> instead.
_NOT_YOU_RE = re.compile(r"\s*(?:<task-notification|<command-name>(?!/goal\b)|<local-command-|\Z)")


def _joined(rows: Sequence[str], start: int, count: int) -> str:
    return " ".join(r if i == 0 else r.lstrip() for i, r in enumerate(rows[start : start + count]))


def _banner_end(rows: Sequence[str]) -> int:
    """Last end-row index of Claude's 'Welcome to Claude Code v...' banner (allowing narrow wraps), or -1."""
    end = -1
    for i in range(len(rows)):
        if rows[i][:1].isspace():
            continue
        for k in range(1, min(3, len(rows) - i) + 1):
            if rows[i + k - 1][:1].isspace():
                break
            if _SETUP_BANNER_RE.match(_joined(rows, i, k)):
                end = max(end, i + k - 1)
                break
    return end


def _theme_foot_start(rows: Sequence[str]) -> int:
    """Index where Claude's theme-picker footer begins at the bottom of `rows`, or -1."""
    for k in range(1, min(5, len(rows)) + 1):
        tail = rows[-k:]
        if all(_INDENT_0_2_RE.match(r) for r in tail) and _THEME_FOOT_RE.match(_joined(tail, 0, k)):
            return len(rows) - k
    return -1


def claude_theme_footer(lines: Sequence[object]) -> bool:
    """Whether `lines` end with Claude Code's theme-picker footer (single source of truth for alt-screen checks)."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    return _theme_foot_start(rows) >= 0


def _theme_head_end(rows: Sequence[str]) -> int:
    """Last end-row index of a theme-picker heading in `rows` (allowing narrow-pane wraps), or -1."""
    end = -1
    for i in range(len(rows)):
        if not _INDENT_0_2_RE.match(rows[i]):
            continue
        for k in range(1, min(4, len(rows) - i) + 1):
            if not _INDENT_0_2_RE.match(rows[i + k - 1]):
                break
            if _THEME_HEAD_RE.match(_joined(rows, i, k)):
                end = max(end, i + k - 1)
                break
    return end


def _theme_preview(body: Sequence[str]) -> bool:
    """True when `body` ends in Claude's theme preview diff (`Hello, World!` -> `Hello, Claude!`, `3  }`, `╌╌╌`)."""
    if len(body) < 3 or not _THEME_RULE_RE.match(body[-1]) or not _THEME_CLOSE_RE.match(body[-2]):
        return False
    i = len(body) - 3
    plus: list[str] = []
    while i >= 0 and (m := _THEME_DIFF_RE.match(body[i])) and m[1] == "+":
        plus.append(m[2])
        i -= 1
    if "".join("".join(reversed(plus)).split()) != 'console.log("Hello,Claude!");':
        return False
    minus: list[str] = []
    while i >= 0 and (m := _THEME_DIFF_RE.match(body[i])) and m[1] == "-":
        minus.append(m[2])
        i -= 1
    removed = "".join("".join(reversed(minus)).split())
    return bool(removed) and removed.endswith('World!");') and 'console.log("Hello,World!");'.endswith(removed)


def _theme_setup(rows: Sequence[str]) -> bool:
    """Claude Code's first-run theme picker when the tall mascot (30–37 rows) or a short/narrow pane scrolls the banner off."""
    if not rows or any(x[0] in _SESSION_EDGE for x in rows):
        return False
    foot = _theme_foot_start(rows)
    if foot <= 0:
        return False
    body = rows[:foot]
    head = _theme_head_end(body)
    if head >= 0:
        return any(_THEME_OPT_RE.match(x) for x in body[head + 1 :])
    return _theme_preview(body)


def claude_setup(lines: Sequence[object]) -> bool:
    """Whether the screen is one of Claude Code's first-run setup screens: its banner and a known question with no input box,
    reply or rule at the left edge below them (a session that quotes these words has one), or the first-run theme picker
    when the tall mascot (30–37 rows) or a short/narrow pane pushes the banner (or heading/options) off the top."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    top = max((i for i, x in enumerate(rows) if _SETUP_BANNER_RE.match(x)), default=-1)
    if top >= 0:
        under = rows[top + 1 :]
        return not any(x[0] in _SESSION_EDGE for x in under) and (
            any(_SETUP_RE.match(x) for x in under) or _theme_setup(under)
        )
    wtop = _banner_end(rows)
    return _theme_setup(rows[wtop + 1 :] if wtop >= 0 else rows)


def claude_prompted(d: dict[str, Any]) -> bool:
    """Whether a transcript line is a prompt you (or whoever drives the session) sent, not a note from the harness."""
    content = (d.get("message") or {}).get("content")
    if d.get("type") != "user" or d.get("isMeta") or d.get("isCompactSummary"):
        return False
    texts = [content] if isinstance(content, str) else [
        str(b.get("text") or "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
    return any(not _NOT_YOU_RE.match(t) for t in texts)


def claude_turns(lines: Iterable[str]) -> Iterator[str | None]:
    """Each reply's text in Claude JSONL lines, and None for each prompt you sent (an interrupt answers nothing)."""
    for line in lines:
        try:
            d = json.loads(line)
            content = (d.get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if d.get("type") == "assistant":
            yield from (t for b in blocks if b.get("type") == "text" and (t := str(b.get("text") or "").strip()))
        elif claude_prompted(d):
            text = content if isinstance(content, str) else next((str(b.get("text")) for b in blocks if b.get("type") == "text"), "")
            if not text.lstrip().startswith("[Request interrupted"):
                yield None


def claude_scan(lines: Iterable[str]) -> tuple[dict[str, Any] | None, str]:
    """Return `(pending AskUserQuestion tool_use block or None, last reply text)` from Claude JSONL lines."""
    pend: dict[str, Any] | None = None
    said = ""
    for line in lines:
        try:
            d = json.loads(line)
            content = (d.get("message") or {}).get("content") if isinstance(d, dict) else None
        except (ValueError, AttributeError):
            continue
        if content is None:
            continue
        if claude_prompted(d):
            said = ""
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                pend = b
            elif b.get("type") == "tool_result" and pend and b.get("tool_use_id") == pend.get("id"):
                pend = None
            elif b.get("type") == "text" and d.get("type") == "assistant" and str(b.get("text") or "").strip():
                said = str(b["text"]).strip()
    return pend, said


def on_screen(questions: Sequence[object], tail: Sequence[object]) -> bool:
    """Whether transcript `questions` match the picker currently visible in `tail`."""
    if not questions:
        return False
    if any(TABS_RE.match(str(x)) for x in tail):
        return True
    screen = "".join("".join(str(x).lstrip("│ ") for x in tail).split())
    return any(
        (w := "".join(" ".join(str(q.get("question") or "").split())[:40].split())) and w in screen
        for q in questions
        if isinstance(q, dict)
    )


class ClaudeAdapter(BaseAdapter):
    """Behavioral adapter for Claude Code."""

    name: str = "claude"
    title_glyphs: tuple[str, ...] = ("✳",)
    command_names: tuple[str, ...] = ("claude",)
    command_prefixes: tuple[str, ...] = ("claude-",)
    prompts: tuple[tuple[str, str, str], ...] = CLAUDE_PROMPTS

    def extract_prompt_cmd(
        self, rows: Sequence[str], top: int, idx: int, last: int, kind: str, text: str
    ) -> str:
        del top, last, kind
        if CLAUDE_NO_CMD_RE.search(text):
            return ""
        for j in range(idx - 1, max(-1, idx - 35), -1):
            if OPTION_RE.match(rows[j]) or OUTPUT_RE.match(rows[j]):
                return ""
            if _BASH_HEAD_RE.fullmatch(rows[j]):
                k = next((k + 1 for k in range(j + 1, min(j + 4, idx)) if RULE_RE.fullmatch(rows[k])), j + 1)
                return rows[k].strip() if k < idx else ""
        return ""
