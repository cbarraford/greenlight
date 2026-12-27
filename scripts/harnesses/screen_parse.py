"""Shared terminal screen-parsing primitives used by harness behavioral adapters."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

MENU_ITEM_RE = re.compile(r"[❯›●▸]\s*\d\.")  # a picker's highlighted row: Claude ❯, Codex ›, Gemini ●, agy ▸
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\r")
DIM_RE = re.compile(r"\x1b\[2m.*?(?=\x1b\[(?:0|22)?m|$)")  # dim text: Claude's prompt suggestion, not a draft

BOX_RE = re.compile(r"^[│┃|]\s?|\s?[│┃|]$")  # an input box's side borders (Gemini, opencode)
CLOSE_RE = re.compile(r"[─━═╰╯]{3,}")  # an input box's bottom rule
PLACEHOLDER_RE = re.compile(
    r'^(?:Type your message(?: or @path/to/file)?|Ask Codex to do anything|Ask anything|Send a message|Try "[^"]+"'
    r'|[\w-]+ mode: [^()\n]+ \(shift\+tab to cycle\))$',
    re.I,
)  # exact known placeholders only; agy's mode hint is grey, not dim

BUSY_RE = re.compile(
    r"esc to interrupt|esc interrupt|\(esc to cancel\b|ctrl\+c to (?:interrupt|stop|cancel)|"
    r"^\W{0,3}\S[^(]{0,40}…\s*\(\d+[smh]\b|^\s*[⠀-⣿]\s|\bWorking\s*\((?:\d+[hm] )*\d+[hms]",
    re.I | re.M,
)
STATUS_BAR_RE = re.compile(
    r"^\s*\[[^\]\n]{2,60}\]\s*(?:[█▓▒░]{2,}(?:\s*\d+%)?|\d+%\s*\||\S.*\s\|\s*(?:[🖥📁✏️🚀]|\+\d+\s+-\d+|\d+(?:\.\d+)?\s*tok/s))"
)
TIP_RE = re.compile(r"^\s*[└╰]\s*Tip:", re.I)
BUSY_TAIL_RE = re.compile(r"^\s{2,}(?:⎿\s+)?[●○✓✔✗×⊘]\s+\S|^\s*●\s+(?:\[\d{2}:\d{2}:\d{2}\]\s+\S|Agent\s*\()")
ASK_RE = re.compile(
    r"^\s*(?:[❯›●▸]\s*\d\.\s+\S|Do you want to|Allow (?:execution|command|this)|"
    r"Waiting for (?:your )?(?:approval|confirmation|input))|(?:\(y/n\)|\[Y/n\]|\[y/N\])\s*$",
    re.I | re.M,
)

PROMPT_SPAN = 21
PROMPT_TAIL = 5
FOOTER_MAX = 6
WRAPPED_MAX = 6

OPTION_RE = re.compile(r"^\s*(?:[❯›●▸>]\s*)?(\d+)\.\s+(\S.*)")
OUTPUT_RE = re.compile(r"^\s*(?:[•●⏺]\s+(?:Ran|Running|Read|Explored|Called)\b|⏺\s+\w+\(|✔\s+You approved)")
ANSWERED_RE = re.compile(r"User selected|Command allowed|Approval granted|\bDone\.|Task completed", re.I)
CMD_RE = re.compile(r"^\s*\$\s+(\S.*)$|^\s*(?:Bash|Shell|Run)\((.+)\)\s*$")
RULE_RE = re.compile(r"[\s╌┄┈─━═\-]+")
CMD_HEAD_RE = re.compile(r"^\s*(?:Requesting permission for:?|Bash command|Command)\s*$", re.I)
BOX_UNI_RE = re.compile(r"^[│┃]\s*|\s*[│┃]$")
CTRL_RE = re.compile(r"\x1b(?:P.*?\x1b\\|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)|[\x00-\x1f\x7f-\x9f]")
NO_CMD_KINDS = frozenset({"edit", "trust", "update", "plan", "hooks"})


def plain(line: str, ghost: bool = True) -> str:
    """Strip ANSI escape sequences (and optionally dim ghost text) from a terminal line."""
    return ANSI_RE.sub("", line if ghost else DIM_RE.sub("", line))


def screen_line(line: str) -> str:
    """Plain text of a screen line, dropping dim ghost text on input lines (❯ › >)."""
    t = plain(line)
    lead = t.lstrip()[:1]
    return plain(line, ghost=False) if lead and lead in "❯›>" else t


def cells(text: str) -> int:
    """Approximate terminal display width in cells (east-asian wide chars count as 2)."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pane_width(rows: Sequence[str]) -> int:
    """Return the widest row cell width in `rows` (0 when empty)."""
    return max((cells(x) for x in rows), default=0)


def wrapped_rest(prev: str, row: str, width: int) -> str:
    """What `row` adds when the pane wrapped `prev` into it, else empty string."""
    if not row.strip() or re.match(r"^\s*[•◦›❯└─]", row) or cells(prev) < width - 1:
        return ""
    return row if cells(prev) >= width else " " + row


def is_empty_prompt(x: str) -> bool:
    """True when `x` is an empty composer prompt row (or holds only a known placeholder)."""
    t = x.strip()
    if t in ("┃", "│", "|"):
        return True
    if t and t[0] in "❯›>" and (not t[1:].strip() or PLACEHOLDER_RE.match(t[1:].strip())):
        return True
    inner = BOX_RE.sub("", t).strip() if BOX_RE.search(t) else ""
    return bool(inner.startswith(">") and (not inner[1:].strip() or PLACEHOLDER_RE.match(inner[1:].strip())))


def prompt_rows(lines: Sequence[object]) -> list[str]:
    """Normalize terminal lines for prompt scanning: plain text, box sides stripped, blank/rule rows dropped."""
    out: list[str] = []
    for x in lines:
        t = " ".join(CTRL_RE.sub(" ", plain(str(x))).split())
        if not t:
            continue
        if t == "┃" or (t.startswith("┃") and not t.endswith("┃")):
            out.append("›")
            continue
        if t.startswith("|") and t.endswith("|") and len(t) >= 2:
            t = t[1:-1].strip()
        else:
            t = BOX_UNI_RE.sub("", t).strip()
        if t and not re.fullmatch(r"[\s─━═\-–—╭╮╰╯]+", t):
            out.append(t)
    return out[-60:]


def menu_restarts(rows: Sequence[str], start: int, end: int) -> bool:
    """True when `rows[start:end + 1]` starts a second numbered list (option number repeats or drops)."""
    prev = 0
    for x in rows[start : end + 1]:
        if m := OPTION_RE.match(x):
            n = int(m[1])
            if n <= prev:
                return True
            prev = n
    return False


def code_span(s: str) -> str:
    """Wrap `s` in a CommonMark code span that backticks inside `s` cannot break out of."""
    ticks = "`" * (max((len(m[0]) for m in re.finditer(r"`+", s)), default=0) + 1)
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{ticks}{pad}{s}{pad}{ticks}"


def clean_prompt_str(s: object) -> str:
    """Sanitize untrusted terminal prompt text/cmd: strip ANSI/control chars, collapse whitespace, redact secrets."""
    if s is None or isinstance(s, bool):
        return ""
    t = " ".join(CTRL_RE.sub(" ", str(s)).split())
    if not t:
        return ""
    import audit  # noqa: PLC0415 - stdlib-only secret scrubber; keeps screen_parse lightweight at import time

    return audit.redact_secrets(t)
