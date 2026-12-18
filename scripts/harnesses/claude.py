"""Claude Code behavioral adapter: prompts, AskUserQuestion screen match, and transcript scanner."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from typing import Any

from harnesses.protocol import BaseAdapter
from harnesses.screen_parse import OPTION_RE, OUTPUT_RE, RULE_RE

CLAUDE_PROMPTS: tuple[tuple[str, str, str], ...] = (
    ("claude", "trust", r"Do you trust the files in this folder\?"),
    ("claude", "trust", r"(?:Quick safety check:\s*)?Is this a project you created or one you trust\?"),
    # the one-time bypass-mode warning (Enter picks "No, exit"): answered in the terminal like a trust prompt
    ("claude", "trust", r"WARNING:\s*Claude Code running in Bypass Permissions mode"),
    ("claude", "permission", r"Do you want to (?:proceed|make this edit|create|allow|run)\b.*\?"),
    ("claude", "plan", r"(?:Claude has written up a plan\b.*)?Would you like to proceed\?"),
)

TABS_RE = re.compile(r"^\s*←.*(?:☐|☒)")  # Claude Code's picker for several questions
CLAUDE_SPIN_RE = re.compile(r"^[·✢✳✶✻✽*]\s\S.*…\s*\(\d+[hms]\b")
CLAUDE_NO_CMD_RE = re.compile(r"Do you want to (?:make this edit|create)\b", re.I)
_BASH_HEAD_RE = re.compile(r"\s*Bash command\s*", re.I)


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
        if (
            d.get("type") == "user"
            and not d.get("isMeta")
            and (
                isinstance(content, str)
                or any(isinstance(b, dict) and b.get("type") == "text" for b in content or [])
            )
        ):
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

    def scan_transcript(self, lines: Iterable[str]) -> tuple[dict[str, Any] | None, str]:
        return claude_scan(lines)
