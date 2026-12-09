"""Shared tmux pane-listing and cwd-state helpers for Basement & session reaper.

Pure leaf utilities under scripts/_gl/ (zero upward imports into scripts/*.py).
"""
import os

SEP = "\t"


def to_int(s: str) -> int:
    """Parse a non-negative decimal integer string, defaulting to 0."""
    return int(s) if s.isdigit() else 0


def is_trashed_cwd(cwd: str) -> bool:
    """True when a pane's working directory was moved into Worktrunk's trash."""
    return bool(cwd) and "/.git/wt/trash/" in (cwd.rstrip("/") + "/")


def deleted_cwd(cwd: str) -> bool:
    """True when a pane's working directory was unlinked or moved into Worktrunk's trash."""
    return bool(cwd) and (cwd.endswith(" (deleted)") or is_trashed_cwd(cwd))


def clean_cwd_for_owner(cwd: str) -> str:
    """Strip a trailing ' (deleted)' suffix so a deleted subdir inside a live worktree still resolves its owner."""
    return cwd[: -len(" (deleted)")] if cwd.endswith(" (deleted)") else cwd


def is_orphan_cwd(cwd: str, owner: str | None = None) -> bool:
    """True when a pane's cwd is trashed or missing on disk outside any live worktree."""
    if is_trashed_cwd(cwd):
        return True
    if owner and os.path.isdir(owner):
        return False
    return deleted_cwd(cwd) or (bool(cwd) and not os.path.isdir(cwd))
