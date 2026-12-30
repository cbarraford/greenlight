"""Antigravity (`agy`) behavioral adapter: prompts, ask_question picker, background task tray, transcript scanner."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

from harnesses.protocol import BaseAdapter
from harnesses.screen_parse import (
    OPTION_RE,
    OUTPUT_RE,
    PROMPT_TAIL,
    RULE_RE,
    STATUS_BAR_RE,
    TIP_RE,
    plain,
)

AGY_PROMPTS: tuple[tuple[str, str, str], ...] = (
    ("agy", "trust", r"Do you trust the contents of this (?:project|folder|workspace|directory)\?"),
    ("agy", "command", r"Requesting permission for:?"),
    ("agy", "command", r"Run this command\?"),
)

# Antigravity's own sign-in menu (1.6.5/1.6.6). Enter picks "Continue with Google", which opens a browser.
AGY_SETUP_TEXT = "Antigravity isn't signed in: choose how to sign in in the terminal, then the agent starts on its task"
_AGY_SETUP_BANNER_RE = re.compile(r"^ ?Welcome to the\b")
_AGY_SETUP_BODY_RE = re.compile(
    r"Welcome to the Antigravity CLI\.\s+You are currently not signed in\."
    r".*(?:Select login method:|Continue with Google|Use enterprise SSO)",
    re.I,
)
_AGY_SETUP_OPTION_RE = re.compile(
    r"^\s*>\s*[12]\.\s+(?:Continue(?:\s+with(?:\s+Google)?)?|Use(?:\s+enterprise(?:\s+SSO)?)?)\s*$", re.I,
)
_AGY_PROMPT_RES = tuple(re.compile(pat, re.I) for _, _, pat in AGY_PROMPTS)

AGY_HEAD_RE = re.compile(r"Question (\d+)/(\d+):(?: (\S.*))?")
AGY_OPTION_RE = re.compile(r"([> ]) (\d+)\.(?: \[([ x])\])?(?: (.*))?")
AGY_FOOT_RE = re.compile(r"\s+(?:↑/↓ Nav|enter Submit)")
TRAY_RE = re.compile(
    r"^[●◯]\s+(?:\[\d{2}:\d{2}:\d{2}\]|Agent\s*\(|\d+\s+(?:background\s+)?(?:tasks?|subagents?|agents?)\b)"
)
_AGY_CMD_HEAD_RE = re.compile(r"\s*(?:Command|Requesting permission for:?)\s*", re.I)


def agy_setup(lines: Sequence[object]) -> bool:
    """Whether the screen is Antigravity's sign-in menu: its welcome banner at the left edge (0–1 space, so indented
    quotes in replies or tool output don't match), the signed-out + login-method text (allowing narrow-pane wraps),
    and no composer prompt, horizontal rule, box border, status bar, later agy prompt, or agent output beneath it."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    top = max((i for i, x in enumerate(rows) if _AGY_SETUP_BANNER_RE.match(x)), default=-1)
    if top < 0:
        return False
    under = rows[top + 1 :]
    if any(
        STATUS_BAR_RE.match(x)
        or RULE_RE.fullmatch(x)
        or x[0] in "⏺●•└⎿"
        or x.lstrip()[:1] in "❯›─╭│┃▄▀"
        or (x.lstrip().startswith(">") and not _AGY_SETUP_OPTION_RE.match(x))
        or any(rx.search(x) for rx in _AGY_PROMPT_RES)
        for x in under
    ):
        return False
    joined = " ".join(x.strip() for x in rows[top:])
    return bool(_AGY_SETUP_BODY_RE.search(joined))


def agy_question(lines: Sequence[object]) -> dict[str, Any] | None:
    """Parse Antigravity's `ask_question` picker when it is the last thing on screen, else None."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    feet = [i for i, x in enumerate(rows) if AGY_FOOT_RE.match(x)]
    foot = feet[-1] if feet else -1
    if foot < 0 or len(rows) - 1 - foot > PROMPT_TAIL or any(x.lstrip()[0] in "❯›>─●" for x in rows[foot + 1 :]):
        return None
    old = feet[-2] if len(feet) > 1 else -1
    head = max((i for i in range(old + 1, foot) if AGY_HEAD_RE.fullmatch(rows[i])), default=-1)
    start = max(old, head) + 1
    box = next((i for i in range(start, foot) if rows[i].strip() == "Your answer:"), None)
    m = AGY_HEAD_RE.fullmatch(rows[head]) if head >= 0 else None
    body = rows[start : foot if box is None else box]
    first = max((i for i, x in enumerate(body) if (o := AGY_OPTION_RE.fullmatch(x)) and o[2] == "1"), default=0)
    question = " ".join([m[3] or "", *map(str.strip, body[:first])]).strip() if m else ""
    opts: list[tuple[str, str]] = []
    marks: list[str | None] = []
    cursor: list[str] = []
    for x in body[first:]:
        o = AGY_OPTION_RE.fullmatch(x)
        if o and opts and int(o[2]) != int(opts[-1][0]) + 1:
            opts, marks, cursor = [], [], []
        if o:
            opts.append((o[2], o[4] or ""))
            marks.append(o[3])
            cursor += [o[2]] if o[1] == ">" else []
        elif opts:
            opts[-1] = (opts[-1][0], f"{opts[-1][1]} {x.strip()}".strip())
    if len(cursor) != 1 or not re.fullmatch(r"Write-in(?:\.{3}|…)", opts[-1][1]):
        return None
    write = opts.pop()[0]
    return {
        "index": int(m[1]) if m else 0,
        "total": int(m[2]) if m else 0,
        "question": question,
        "options": opts,
        "write": write,
        "checked": {k for (k, _), c in zip(opts, marks, strict=False) if c == "x"} if opts and all(marks[:-1]) else None,
        "cursor": cursor[0],
        "writing": box is not None,
        "typed": "" if box is None else " ".join(x.strip() for x in rows[box + 1 : foot]),
    }


def agy_task_entries(foot: Sequence[str]) -> list[str]:
    """Join each `● [HH:MM:SS] ...` row in an agy footer with any wrapped continuation rows beneath it."""
    entries: list[str] = []
    active = False
    for t in foot:
        if TRAY_RE.match(t):
            entries.append(t)
            active = True
        elif active and not (
            STATUS_BAR_RE.match(t)
            or TIP_RE.match(t)
            or t.lower() == "? for shortcuts"
            or re.fullmatch(r"[─━═╭╮╰╯]{3,}", re.sub(r"\s", "", t))
        ):
            entries[-1] = f"{entries[-1]} {t}"
        else:
            active = False
    return entries


def agy_turns(lines: Iterable[str]) -> Iterator[str | None]:
    """Each reply's text in Antigravity transcript.jsonl lines, and None for each USER_INPUT."""
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        kind = d.get("type")
        if kind == "USER_INPUT":
            yield None
        elif kind == "PLANNER_RESPONSE" and (text := str(d.get("content") or "").strip()):
            yield text


def agy_scan(lines: Iterable[str]) -> str:
    """Return the last assistant reply in Antigravity transcript.jsonl lines (USER_INPUT resets it)."""
    said = ""
    for turn in agy_turns(lines):
        said = turn or ""
    return said


class AgyAdapter(BaseAdapter):
    """Behavioral adapter for Antigravity (`agy`)."""

    name: str = "agy"
    title_glyphs: tuple[str, ...] = ("◈",)
    command_names: tuple[str, ...] = ("agy", "antigravity")
    command_prefixes: tuple[str, ...] = ("agy-",)
    prompts: tuple[tuple[str, str, str], ...] = AGY_PROMPTS

    def extract_prompt_cmd(
        self, rows: Sequence[str], top: int, idx: int, last: int, kind: str, text: str
    ) -> str:
        del top, last, kind, text
        for j in range(idx - 1, max(-1, idx - 35), -1):
            if OPTION_RE.match(rows[j]) or OUTPUT_RE.match(rows[j]):
                return ""
            if _AGY_CMD_HEAD_RE.fullmatch(rows[j]):
                k = next((k + 1 for k in range(j + 1, min(j + 4, idx)) if RULE_RE.fullmatch(rows[k])), j + 1)
                return rows[k].strip() if k < idx else ""
        return ""
