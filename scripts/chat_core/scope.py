"""ChatScope state container, injectable ChatRuntime seam, and scope/lock/PID helpers.

Stdlib-only: never imports top-level `scripts/*.py` modules directly.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import re
import signal
from typing import Any

WINDOW_SCOPE = "_window"
LEGACY_SCOPE = re.compile(r"_scope-[0-9a-f]{12}")
CLAUDE_SESSION_RE = re.compile(r"^session(?:_claude\.[0-9a-f]+)?(?:\.[0-9a-f]+)?(?:_window)?$")
GENERATION = "conversation.gen"
ACTIVE_TURN = "turn.active"
RESETTING = "conversation.reset"
QUESTION_DELIVERY = "question.delivery"
QUESTION_STALE_REASON = "question.stale_reason"
APPROVALS = "approvals"
SEEN = "seen.json"
CONTINUATION = "continuation"


@dataclasses.dataclass
class ChatScope:
    """Explicit scope state for a chat window, replacing module globals."""

    chat_dir: str
    chat_name: str | None = None
    expected: tuple[str, Any] | None = None
    snapshot: Any = None
    scope_dir: str | None = None
    turn_token: str | None = None
    pidfile: str = ""
    bgfile: str = ""

    def __post_init__(self) -> None:
        if not self.pidfile:
            self.pidfile = os.path.join(self.chat_dir, "pid")
        if not self.bgfile:
            self.bgfile = os.path.join(self.chat_dir, "bg.json")

    def suffix(self, *, only_env: str | None = None) -> str:
        val = os.environ.get("GREENLIGHT_ONLY") if only_env is None else only_env
        return WINDOW_SCOPE if val else ""

    def asked_path(self, *, only_env: str | None = None) -> str:
        return os.path.join(self.chat_dir, "asked" + self.suffix(only_env=only_env))

    def approvals_path(self, *, only_env: str | None = None) -> str:
        return os.path.join(self.chat_dir, APPROVALS + self.suffix(only_env=only_env) + ".json")

    def continuation_path(self, *, only_env: str | None = None) -> str:
        return os.path.join(self.chat_dir, CONTINUATION + self.suffix(only_env=only_env) + ".json")

    def session_path(
        self,
        engine: str,
        subscription: str | None = None,
        *,
        active_sub: str | None = None,
        only_env: str | None = None,
    ) -> str:
        base = "session" if engine == "claude" else f"session_{engine}"
        sub = active_sub if subscription is None else ("" if subscription == "default" else subscription)
        if sub:
            base = f"session_{engine}.{sub.encode().hex()}"
        return os.path.join(self.chat_dir, base + self.suffix(only_env=only_env))


@dataclasses.dataclass
class ChatRuntime:
    """Injectable runtime seam for chat_core operations."""

    emit: Any = None
    write_private: Any = None
    process_start: Any = None
    diag_event: Any = None
    diag_hash: Any = None


def scope_suffix(*, only_env: str | None = None) -> str:
    """Return `'_window'` when `GREENLIGHT_ONLY` is set, else `''`."""
    val = os.environ.get("GREENLIGHT_ONLY") if only_env is None else only_env
    return WINDOW_SCOPE if val else ""


def ensure_chat_dir(chat_dir: str) -> None:
    """Create `chat_dir` with mode `0700`."""
    os.makedirs(chat_dir, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(chat_dir, 0o700)


@contextlib.contextmanager
def scope_lock(chat_dir: str):
    """Advisory exclusive lock on `conversation.lock` inside `chat_dir`."""
    ensure_chat_dir(chat_dir)
    with open(os.path.join(chat_dir, "conversation.lock"), "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def generation_unlocked(chat_dir: str, *, write_private_fn: Any) -> str:
    """Read or initialize `conversation.gen` under `scope_lock`."""
    path = os.path.join(chat_dir, GENERATION)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        value = hashlib.sha1(os.urandom(32)).hexdigest()
        write_private_fn(path, value)
        return value


def rotate_generation_unlocked(chat_dir: str, *, write_private_fn: Any) -> str:
    """Write a fresh `conversation.gen` token under `scope_lock`."""
    value = hashlib.sha1(os.urandom(32)).hexdigest()
    write_private_fn(os.path.join(chat_dir, GENERATION), value)
    return value


def pid_record(pidfile: str) -> dict[str, Any] | None:
    """Read `{pid, birth}` from `pidfile`, returning None on missing/corrupt."""
    try:
        with open(pidfile, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, int):
            return {"pid": raw, "birth": None}
        return {"pid": int(raw["pid"]), "birth": raw["birth"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def pid_matches(rec: dict[str, Any] | None, *, process_start_fn: Any, group: bool = False) -> bool:
    """True when `rec` still identifies the same live process (and process group if `group=True`)."""
    if not rec or not rec.get("birth") or process_start_fn(rec["pid"]) != rec["birth"]:
        return False
    try:
        return not group or os.getpgid(rec["pid"]) == rec["pid"]
    except ProcessLookupError:
        return False


def cancel_running_unlocked(pidfile: str, bgfile: str, *, process_start_fn: Any) -> None:
    """Terminate a live running turn's process group and remove PID/BG files."""
    rec = pid_record(pidfile)
    if pid_matches(rec, process_start_fn=process_start_fn, group=True) and rec is not None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(rec["pid"], signal.SIGTERM)
    with contextlib.suppress(OSError):
        os.remove(pidfile)
    with contextlib.suppress(OSError):
        os.remove(bgfile)


def scope_current_unlocked(
    chat_dir: str,
    *,
    scope_dir: str | None,
    scope_turn_token: str | None,
    scope_expected: tuple[str, Any] | None,
    generation_fn: Any,
) -> bool:
    """True when this process still owns the active conversation generation and turn token."""
    if os.path.exists(os.path.join(chat_dir, RESETTING)):
        return False
    if scope_turn_token and scope_dir == chat_dir:
        try:
            with open(os.path.join(chat_dir, ACTIVE_TURN), encoding="utf-8") as af:
                active = json.load(af)
            if active.get("id") != scope_turn_token or active.get("cancelled"):
                return False
        except (OSError, ValueError):
            return False
    if scope_expected is None or scope_dir != chat_dir:
        return True
    return bool(generation_fn() == scope_expected[0])


__all__ = [
    "ACTIVE_TURN",
    "APPROVALS",
    "CONTINUATION",
    "ChatRuntime",
    "ChatScope",
    "GENERATION",
    "LEGACY_SCOPE",
    "QUESTION_DELIVERY",
    "QUESTION_STALE_REASON",
    "RESETTING",
    "SEEN",
    "WINDOW_SCOPE",
    "cancel_running_unlocked",
    "ensure_chat_dir",
    "generation_unlocked",
    "pid_matches",
    "pid_record",
    "rotate_generation_unlocked",
    "scope_current_unlocked",
    "scope_lock",
    "scope_suffix",
]
