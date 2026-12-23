"""Fast-path ``dash.py turn <mc-session>`` domain module."""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

from dash_rpc.source import SESSION_RE, DashDataSource, resolve

_ANSI_SPLIT_RE = re.compile(r"(\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?)")
_BRAILLE_RE = re.compile(r"[\u2800-\u28ff]")
_MULTI_DURATION_RE = re.compile(r"(?<!\w)(?:\d+h\s+)?\d+m\s+\d+s\b")
_FOR_DURATION_RE = re.compile(r"(?<=\bfor\s)\d+[hms](?:\s*\d+[ms])*\b")
_PAREN_DURATION_RE = re.compile(r"(?<=\()\d+(?:\.\d+)?[ms](?:\s+\d+s)?(?=\s*[)·•])")
_FRAC_SECS_RE = re.compile(r"(?<!\w)\d+\.\d+s\b")
_MS_RE = re.compile(r"(?<!\w)\d+ms\b")
_HMS_CLOCK_RE = re.compile(r"(?<!\w)\d{1,2}:\d{2}:\d{2}\b")
_DONE_CLOCK_RE = re.compile(r"(?<=\bdone\s)\d{1,2}:\d{2}(?:\s*[AP]M)?\b", re.I)
_TOK_RATE_RE = re.compile(r"(?<!\w)\d[\d,]*(?:\.\d+)?\s*[kKmM]?\s*tok/s\b", re.I)
_TOK_COUNT_RE = re.compile(r"(?<!\w)\d[\d,]*(?:\.\d+)?\s*[kKmM]?\s*tokens?\b", re.I)
_ARROW_COUNT_RE = re.compile(r"([↑↓])\s*\d[\d,]*(?:\.\d+)?[kKmM]?\b")
_FRAC_K_RE = re.compile(r"(?<!\w)\d[\d,]*(?:\.\d+)?[kKmM]\s*/\s*\d[\d,]*(?:\.\d+)?[kKmM]\b")
_COST_RE = re.compile(r"\$\d+(?:\.\d+)?\b")


def _normalize_segment(text: str) -> str:
    """Normalize volatile terminal counters/spinners/timers without altering semantic state tokens."""
    text = _BRAILLE_RE.sub("⠋", text)
    text = _MULTI_DURATION_RE.sub("0s", text)
    text = _FOR_DURATION_RE.sub("0s", text)
    text = _PAREN_DURATION_RE.sub("0s", text)
    text = _FRAC_SECS_RE.sub("0s", text)
    text = _MS_RE.sub("0ms", text)
    text = _HMS_CLOCK_RE.sub("00:00:00", text)
    text = _DONE_CLOCK_RE.sub("00:00 PM", text)
    text = _TOK_RATE_RE.sub("0 tok/s", text)
    text = _TOK_COUNT_RE.sub("0 tokens", text)
    text = _ARROW_COUNT_RE.sub(r"\1 0", text)
    text = _FRAC_K_RE.sub("0k/0k", text)
    return _COST_RE.sub("$0.00", text)


def normalize_turn_lines(lines: list[str]) -> list[str]:
    """Normalize volatile terminal noise (spinners, elapsed timers, token/cost counters) before
    state classification and decide-cache.json hashing while preserving ANSI dim codes and state markers."""
    out: list[str] = []
    for line in lines:
        if "\x1b" not in line:
            out.append(_normalize_segment(line))
            continue
        parts = _ANSI_SPLIT_RE.split(line)
        for i in range(0, len(parts), 2):
            if parts[i]:
                parts[i] = _normalize_segment(parts[i])
        out.append("".join(parts))
    return out


def turn(session: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """How a Basement pane's agent ended its turn, read off its screen via ``ade_common.agent_state``.

    Imports its own modules so ``dash.py turn`` runs without loading ``greenlight``
    or other heavy dashboard dependencies.
    """
    import ade_basement  # noqa: PLC0415 - its tmux socket is the app's (GREENLIGHT_TMUX_SOCKET)
    import ade_common  # noqa: PLC0415
    import diag  # noqa: PLC0415

    tmux_fn = resolve("tmux", ade_basement.tmux, source=source)
    agent_state_fn = resolve("agent_state", ade_common.agent_state, source=source)
    try:
        raw = tmux_fn("capture-pane", "-p", "-e", "-t", f"={session}:")  # -e: dim suggestion isn't a draft
    except RuntimeError as e:
        if not ade_basement.is_target_gone(e):
            raise
        raw = ""
    if not raw:  # pane/session closed mid-read or tmux server exited
        with diag.span("turn") as sp:
            sp["provider"], sp["state"] = "local", "gone"
        return {"state": "gone", "prob": 1.0}
    lines = normalize_turn_lines(raw.splitlines())
    agent_label = "Claude Code"
    with contextlib.suppress(Exception):
        meta = tmux_fn("display-message", "-p", "-t", f"={session}:", "#{pane_title}\t#{pane_current_command}").strip()
        title, _, cmd = meta.partition("\t")
        kind = ade_basement.agent_type(title, cmd)
        agent_label = {
            "claude": "Claude Code",
            "codex": "Codex",
            "agy": "Antigravity",
            "gemini": "Gemini CLI",
            "opencode": "opencode",
            "pi": "pi",
        }.get(kind or "", "Claude Code")
    with diag.span("turn") as sp:
        r = agent_state_fn(lines, agent_label)
        sp["provider"], sp["state"] = r["provider"], r["state"]
    return {"state": r["state"], "prob": r["prob"]}


def fast_cli_turn(argv: list[str], *, source: DashDataSource | None = None) -> bool:
    """Fast-path ``dash.py turn <mc-session>`` before importing heavy modules."""
    if len(argv) != 2 or argv[0] != "turn" or not SESSION_RE.fullmatch(argv[1]):
        return False
    import diag  # noqa: PLC0415

    diag.install("dash")
    session = argv[1]
    turn_fn = resolve("turn", turn, source=source)
    try:
        out = {"session": session, **turn_fn(session)}
    except Exception as e:  # noqa: BLE001
        diag.event("dash_error", op="turn", sub=None, **diag.failure(e))
        out = {"session": session, "error": str(e)[:200]}
    print(json.dumps(out, separators=(",", ":")))
    return True
