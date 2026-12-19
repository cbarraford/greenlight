"""Fast-path ``dash.py turn <mc-session>`` domain module."""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

from dash_rpc.source import DashDataSource, resolve

_TURN_SESSION_RE = re.compile(r"mc-[\w-]{1,64}")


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
    lines = raw.splitlines()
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
    if len(argv) != 2 or argv[0] != "turn" or not _TURN_SESSION_RE.fullmatch(argv[1]):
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
