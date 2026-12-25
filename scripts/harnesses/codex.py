"""Codex behavioral adapter: prompts, footer/question-menu parsing, hook menu, timer join, transcript scanner."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Sequence

from harnesses.protocol import BaseAdapter
from harnesses.screen_parse import MENU_ITEM_RE, OPTION_RE, WRAPPED_MAX, plain

CODEX_PROMPTS: tuple[tuple[str, str, str], ...] = (
    ("codex", "command", r"Would you like to run the following command\?"),
    ("codex", "edit", r"Would you like to (?:make|apply) the following edits\?"),
    ("codex", "trust", r"Trust this folder\?"),
    ("codex", "approval", r"Press enter to confirm or esc to cancel"),
    ("codex", "update", r"Update available(?:!|\s+·)(?:\s+\S+\s*(?:->|→)\s*\S+|\s*$)"),
    ("codex", "hooks", r"Hooks need review"),
    ("codex", "model_switch", r"Switch to [a-z0-9._-]+ for lower credit usage[?]"),
)

# Codex's own sign-in menu (0.180.0). Enter picks "Sign in with ChatGPT", which opens a browser.
CODEX_SETUP_TEXT = "Codex isn't signed in: choose how to sign in in the terminal, then the agent starts on its task"
_SETUP_ROW_RE = re.compile(r"(?:(?:> )?1\. )?Sign in with ChatGPT$")
_SETUP_PICKED_RE = re.compile(r"(?:> \d\. )?Sign in (?:with|another)\b")

CODEX_HINT_RE = re.compile(r"^\s*(?:[^\w\s] for agents|\? for shortcuts|esc again to edit previous message)(?:\s|$)")
CODEX_STATUS_RE = re.compile(r"\bcontext\s+\d+%\s+(?:left|used)\b|\b\d+%\s+context\s+(?:left|used)\b", re.I)
CODEX_QUESTION_RE = re.compile(r"Question ([0-9]+)/([0-9]+) \([0-9]+ unanswered\)")
CODEX_TIMER_RE = re.compile(
    r"[◦•][^()]{1,80}\((?:\d+[hms])+•esctointerrupt\)(?:·\d+backgroundterminals?running(?:·/pstoview)?(?:·/stoptoclose)?)?"
)
CODEX_WAIT_RE = re.compile(r"^[◦•] Waiting for background terminal \(\d+[hms]\b.*esc to interrupt\)")
HOOK_COUNT_RE = re.compile(r"^(\d+) hooks?\b", re.I)
HOOK_OPTIONS = ("Review hooks", "Trust all and continue", "Continue without trusting (hooks won't run)")


def codex_setup(lines: Sequence[object]) -> bool:
    """Whether the screen is Codex's sign-in menu: its welcome line first (it has the whole screen), the ChatGPT row, its
    picked row at the left edge (a session indents what it quotes, and a tall quote can fill a short pane), and no input box,
    reply or tool output below them (a session that quotes these words has one). A failed sign-in's error sits under the menu, and a
    short pane cuts its end.
    `screen_line` drops the picked row's dim "> 1. ".
    ponytail: under 25 columns the ChatGPT row wraps and isn't recognised."""
    text = [t for x in lines if (t := plain(str(x)).rstrip())]
    rows = [x.strip() for x in text]
    return bool(rows) and rows[0].startswith("Welcome to Codex,") and any(_SETUP_ROW_RE.match(x) for x in rows) and any(
        _SETUP_PICKED_RE.match(x) for x in text) and not any(x[0] in "›❯•⏺●└⎿╭│┃─▄▀" for x in rows)


def codex_footer(rows: Sequence[str], typed: bool) -> int:
    """Where Codex's footer starts in rows under its › row, or `len(rows)` when none."""
    end = max((i for i, x in enumerate(rows) if x.strip()), default=-1)
    gap = max((i for i in range(end) if not rows[i].strip()), default=-1)
    block = rows[gap + 1 : end + 1]
    status = CODEX_STATUS_RE.search(" ".join(x.strip() for x in block))
    if gap < 0 or (len(block) > 3 and not status):
        return len(rows)
    if any(CODEX_HINT_RE.search(x) for x in block):
        return gap
    if (typed or any(x.strip() for x in rows[:gap])) and (status or all(" · " in x for x in block)):
        return gap
    return len(rows)


def codex_question_menu(rows: Sequence[str], capture: Sequence[str] | None) -> bool:
    """True when `rows` hold Codex's indented `request_user_input` picker with its final controls."""
    cursor = max((i for i, x in enumerate(rows) if x.strip().startswith("›")), default=-1)
    if cursor < 0 or not MENU_ITEM_RE.match(rows[cursor].strip()):
        return False
    if capture is not None:
        if not re.search(r"\x1b\[(?:1;)?7m›", capture[cursor - len(rows)]):
            return False
    elif not any(CODEX_QUESTION_RE.fullmatch(x.strip()) for x in rows[:cursor]):
        return False
    footer = " ".join(" ".join(rows[cursor + 1 :]).split())
    return bool(
        re.search(
            r"\btab to add notes (?:\| enter )?to submit (?:answer|all) "
            r"(?:(?:\| ←/→ )?to navigate questions )?(?:\| )?(?:esc )?to interrupt$",
            footer,
        )
    )


def hook_menu(rows: Sequence[str], start: int) -> list[tuple[int, str]]:
    """Numbered hook choices, joining only continuation rows that complete a known choice."""
    numbered: list[tuple[int, str]] = []
    for i in range(start, len(rows)):
        if not (m := OPTION_RE.match(rows[i])):
            continue
        number, label = int(m[1]), m[2].strip()
        expected = HOOK_OPTIONS[number - 1] if 1 <= number <= len(HOOK_OPTIONS) else ""
        j = i + 1
        while expected.startswith(label) and label != expected and j < len(rows) and not OPTION_RE.match(rows[j]):
            joined = next(
                (candidate for candidate in (f"{label} {rows[j]}", f"{label}{rows[j]}") if expected.startswith(candidate)),
                "",
            )
            if not joined:
                break
            label, j = joined, j + 1
        numbered.append((number, label))
    return numbered


def join_codex_timer(rows: list[str]) -> list[str]:
    """Rejoin a wrapped Codex timer onto a single row when the pane split it."""
    i = next((i for i in range(len(rows) - 1, -1, -1) if re.match(r"^[◦•] [^()]{1,80}\(\d", rows[i])), -1)
    if i < 0:
        return rows
    for n in range(min(WRAPPED_MAX, len(rows) - i), 1, -1):
        if CODEX_TIMER_RE.fullmatch("".join("".join(rows[i : i + n]).split())):
            label, _, rest = "".join(rows[i : i + n]).partition("(")
            clock = " ".join(re.findall(r"\d+[hms]", rest.partition("•")[0]))
            return [*rows[:i], f"{label.rstrip()} ({clock} • esc to interrupt)", *rows[i + n :]]
    return rows


def codex_turns(lines: Iterable[str]) -> Iterator[str | None]:
    """Each reply's text in Codex rollout JSONL lines, and None for each user turn."""
    for line in lines:
        try:
            d = json.loads(line)
            p = (d.get("payload") or {}) if isinstance(d, dict) else {}
        except (ValueError, AttributeError):
            continue
        if not isinstance(p, dict):
            continue
        ptype = p.get("type")
        if ptype == "user_message":
            yield None
        elif ptype == "agent_message" and (msg := str(p.get("message") or "").strip()):
            yield msg
        elif ptype == "message" and p.get("role") in ("user", "assistant"):
            parts = [
                t
                for b in (p.get("content") or [])
                if isinstance(b, dict) and (t := str(b.get("text") or "").strip()) and not t.startswith("<")
            ]
            if parts:
                yield None if p["role"] == "user" else "\n\n".join(parts)


def codex_scan(lines: Iterable[str]) -> str:
    """Return the last assistant reply in Codex rollout JSONL lines (user turns reset it)."""
    said = ""
    for turn in codex_turns(lines):
        said = turn or ""
    return said


class CodexAdapter(BaseAdapter):
    """Behavioral adapter for Codex."""

    name: str = "codex"
    title_glyphs: tuple[str, ...] = ("⌬",)
    command_names: tuple[str, ...] = ("codex",)
    command_prefixes: tuple[str, ...] = ("codex-",)
    prompts: tuple[tuple[str, str, str], ...] = CODEX_PROMPTS

    def has_question_menu(self, rows: Sequence[str], capture: Sequence[str] | None = None) -> bool:
        return codex_question_menu(rows, capture)

    def scan_transcript(self, lines: Iterable[str]) -> str:
        return codex_scan(lines)
