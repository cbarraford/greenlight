"""TickContext state container, orchestrator constants, and pure path/logging helpers.

Stdlib-only: never imports top-level `scripts/*.py` modules directly.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import time
from pathlib import Path
from typing import Any

DEFAULT_OPTS: dict[str, Any] = {
    "max_dispatch": 5,
    "max_forge_actions": 5,
    "min_confidence": 0.75,
    "max_concurrent_agents": None,
    "quota_throttle_pct": None,
    "watchdog_minutes": 90,
    "watchdog_action": "escalate",
}

FIX_KIND: dict[str, str] = {
    "ci_green": "ci",
    "no_conflicts": "conflicts",
    "threads": "threads",
    "verified": "verify",
}

LOCK_BUSY = 75
GATE_BUDGET = 360
TICK_GATE_BUDGET = 600
MAX_SAME_STEP = 3
MAX_AUTO_ATTEMPTS = 2
REJUDGE_TRIES = 6
REJUDGE_EVERY = 600
FORK: list[str] = ["dispatch again", "hand it to the next agent", "ask the user"]
AGENT_TOKENS: frozenset[str] = frozenset({"claude", "codex", "opencode", "pi", "gemini", "agy"})

MERGE: tuple[list[str], list[str]] = (["pr", "merge"], ["mr", "merge"])
STEP_WENT: tuple[str, ...] = ("ran ", "re-reviewed ", "confirmed drift ")
STALE_RE = re.compile(r"(changed|opened) (since (the )?scan|during final check)")
STARTED_RE = re.compile(r"Started .+ \((\S+) via \S+\)(?: · \S+)?$")
STARTED_KIND_RE = re.compile(r"Started (\S+) \(")
BUSY_LAUNCH_RE = re.compile(r"already working|no second agent beside it", re.I)

TRAILER_VENDORS: dict[str, tuple[str, ...]] = {
    "openai": ("codex",),
    "chatgpt": ("codex",),
    "gpt": ("codex",),
    "gemini": ("gemini", "agy"),
    "anthropic": ("claude",),
    "claude": ("claude",),
}

AUTH_FIX: dict[str, str] = {
    "jev": "check the TypeSafe key (`decide.py key`)",
    "haiku": "log Claude in again there (run `claude`, then `/login`) or set ANTHROPIC_API_KEY",
}

LOCAL_HOLDS: dict[str, str] = {
    "diverged": "Push the local branch? It and the PR have diverged",
    "ahead": "Push the commits made here? The PR doesn't have them yet",
    "dirty": "Commit or undo the uncommitted changes in its worktree",
    "rebase": "Finish or abort the rebase left halfway",
    "merging": "Inspect and finish the merge in progress",
}

MERGE_VAL_FLAGS: frozenset[str] = frozenset({
    "-R", "--repo", "--match-head-commit", "--sha", "-t", "--subject", "-b", "--body",
    "-F", "--body-file", "--author-email", "-m", "--message", "--squash-message",
})


@dataclasses.dataclass
class TickContext:
    """Mutable per-tick orchestrator state, replacing module-level globals."""

    opts: dict[str, Any] = dataclasses.field(default_factory=lambda: dict(DEFAULT_OPTS))
    log_path: Path | None = None
    tick_lock_fd: int | None = None
    gate_deadline: float | None = None
    tick_gate_budget: int = TICK_GATE_BUDGET
    rejudge_every: int = REJUDGE_EVERY
    started_as: str = ""
    last_launch: dict[str, str] = dataclasses.field(default_factory=dict)
    tick_records: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    replan_cap: list[tuple[int, str]] = dataclasses.field(default_factory=list)
    commit_trailers: dict[tuple[str, str], tuple[int, list[str]]] = dataclasses.field(default_factory=dict)

    @classmethod
    def from_opts(cls, overrides: dict[str, Any] | None = None, **kwargs: Any) -> TickContext:
        merged = dict(DEFAULT_OPTS)
        if overrides:
            merged.update(overrides)
        return cls(opts=merged, **kwargs)

    def reset_tick(self) -> None:
        """Clear transient per-tick accumulators at the start of a tick."""
        self.gate_deadline = None
        self.tick_records.clear()
        self.replan_cap.clear()

    def ensure_gate_deadline(self, now: float | None = None) -> float:
        """Initialize and return the per-tick local gate deadline."""
        if self.gate_deadline is None:
            ts = time.monotonic() if now is None else now
            self.gate_deadline = ts + self.tick_gate_budget
        return self.gate_deadline


def merge_ref_from_cmd(ref: str, cmd: Any, *, format_ref: Any = None) -> str:
    """Ensure a logged merge command carries an MR/PR ref even when the scan row omitted mr.ref."""
    if ref:
        return ref
    args = [str(x) for x in (cmd or ())]
    if len(args) >= 6 and args[2] == "checked-merge" and args[3] in ("github", "gitlab"):
        num = args[5].lstrip("#!")
        if num.isdigit():
            return format_ref(args[3], num) if format_ref else (("#" if args[3] == "github" else "!") + num)
    if len(args) >= 4 and args[:3] in (["gh", "pr", "merge"], ["glab", "mr", "merge"]):
        sigil = "#" if args[0] == "gh" else "!"
        i = 3
        while i < len(args):
            tok = args[i]
            if tok in MERGE_VAL_FLAGS:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            num = tok.lstrip("#!")
            return (sigil + num) if num.isdigit() else ref
    return ref


def same_path(a: Any, b: Any) -> bool:
    """Two workspace paths name the same directory (symlinks, trailing slashes and `~` folded)."""
    if not a or not b:
        return False
    na = os.path.realpath(os.path.expanduser(str(a)))
    nb = os.path.realpath(os.path.expanduser(str(b)))
    return na == nb


def scan_args(workspace: Any = None, *, scan_workspace_supported: bool = False) -> tuple[str, ...]:
    """greenlight.py's report argv; a micro-tick passes --workspace only when supported."""
    if workspace and scan_workspace_supported:
        return ("report", "--workspace", str(workspace))
    return ("report",)


def target_rows(rows: list[dict[str, Any]], workspace: Any) -> list[dict[str, Any]]:
    """The scanned rows a micro-tick acts on: only `workspace`'s (every row for a full tick)."""
    return rows if not workspace else [r for r in rows if same_path(r.get("path"), workspace)]


def flag_value(argv: list[str], name: str) -> str | None:
    """Extract `--name value` or `--name=value` from an argv list."""
    for i, arg in enumerate(argv):
        if arg == name:
            return argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else ""
        if arg.startswith(f"{name}="):
            return arg.split("=", 1)[1]
    return None


def append_log_jsonl(log_f: Path, entry: dict[str, Any], *, now: int | None = None) -> None:
    """Append one JSONL entry to the orchestrator log with private permissions."""
    log_f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(log_f.parent, 0o700)
    ts = int(time.time()) if now is None else now
    fd = os.open(log_f, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": ts} | entry) + "\n")
