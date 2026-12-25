"""GitHub's hourly GraphQL allowance, remembered across processes: once it's used up, nothing here asks again until it resets.

`gh pr`, `gh issue` and `gh api graphql` spend it; REST (`gh api repos/…`) has its own and is never held.

GitHub keeps more than one GraphQL counter for an account, each with its own reset, and a request lands on any of them.
`gh api rate_limit` always shows the same one, so it can report points left while most calls are refused (seen
2026-12-24: 103 left there, 22 of 24 identical queries refused). Only a refused reply's own headers say when the counter
that refused it resets, so that's what `note` reads. A refused reply is HTTP 200 with an error in its body.

Stdlib-only leaf module (Tier 0): must not import any top-level `scripts/*.py` module.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .paths import state_path
from .state_io import file_lock, write_private_atomic

FILE = "forge_limits.json"
HOST = "github.com"
GRAPHQL_SUBS = frozenset({"pr", "issue"})
# One real call goes out this often during a hold: it ends early after an account switch, or if GitHub resets sooner
RECHECK = 600.0
MAX_WAIT = 3600.0  # the allowance is hourly: a reset further off than this is a clock that's wrong
PROBES = 3  # a probe can land on a counter that still has points; its reset isn't the one that refused us
RESET_RE = re.compile(r"^x-ratelimit-reset:\s*(\d+)", re.I | re.M)
REMAINING_RE = re.compile(r"^x-ratelimit-remaining:\s*(\d+)", re.I | re.M)


def graphql_host(cmd: Sequence[str]) -> str | None:
    """The GitHub server whose GraphQL allowance `cmd` spends, or None when it spends none (REST, git, glab)."""
    if not cmd or Path(cmd[0]).name != "gh":
        return None
    if cmd[1:2] == ["api"]:
        if "graphql" not in cmd[2:]:
            return None
        host = _value(cmd, "--hostname")
    elif len(cmd) > 1 and cmd[1] in GRAPHQL_SUBS:
        repo = _value(cmd, "-R", "--repo")
        host = repo.split("/", 1)[0] if repo.count("/") == 2 else ""
    else:
        return None
    return (host or os.environ.get("GH_HOST") or HOST).lower()


def _value(cmd: Sequence[str], *names: str) -> str:
    return next((str(cmd[i + 1]) for i, a in enumerate(cmd[:-1]) if a in names), "")


def _load() -> dict[str, Any]:
    try:
        data = json.loads(state_path(FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def held(host: str | None = HOST, now: float | None = None) -> dict[str, float] | None:
    """{"until", "reset"} while `host`'s allowance is known to be used up: `until` is when to ask again, `reset` when
    GitHub said it resets. None when calls may go out."""
    rec = _load().get(host) if host else None
    now = time.time() if now is None else now
    try:
        until, reset = float(rec["until"]), float(rec["reset"])  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return None
    return {"until": until, "reset": reset} if now < until <= reset <= now + MAX_WAIT else None


def clock(ts: float) -> str:
    """5:01 PM, this machine's time."""
    return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")


def _refused_reset(host: str, resolve_argv: Callable[[Sequence[str]], Sequence[str]] | None) -> float | None:
    """When the counter that refuses us resets, from a refused reply's headers. A refused query costs nothing."""
    cmd = ["gh", "api", *(["--hostname", host] if host != HOST or os.environ.get("GH_HOST") else []), "graphql", "-i", "-f", "query={viewer{login}}"]
    argv = list(resolve_argv(cmd)) if resolve_argv is not None else cmd
    for _ in range(PROBES):
        try:
            out = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15).stdout or ""
        except (OSError, subprocess.SubprocessError):
            return None
        left, reset = REMAINING_RE.search(out), RESET_RE.search(out)
        if left and reset and int(left[1]) == 0:
            return float(reset[1])
    return None


def note(cmd: Sequence[str], resolve_argv: Callable[[Sequence[str]], Sequence[str]] | None = None) -> None:
    """Record that GitHub just refused `cmd` because the hourly allowance is used up. With no reset to be had, nothing is
    held: the next call asks GitHub again."""
    host = graphql_host(cmd)
    if not host or held(host) or (reset := _refused_reset(host, resolve_argv)) is None:
        return
    now = time.time()
    if not now < reset <= now + MAX_WAIT:
        return
    try:
        path = state_path(FILE)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with file_lock(path.with_suffix(".lock")):
            write_private_atomic(path, json.dumps({**_load(), host: {"until": min(reset, now + RECHECK), "reset": reset}}))
    except OSError:
        pass  # not remembered: the next process asks GitHub itself, as before
