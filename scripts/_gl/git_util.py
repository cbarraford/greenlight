"""Standardized stdlib git helpers shared across Greenlight scripts.

Stdlib-only leaf module (Tier 0): must not import any sibling `scripts/*.py` module.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def git_run(cwd: str | Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    """Run `git -C <cwd> <args>` returning CompletedProcess (rc=124 on timeout, 127 on missing git)."""
    argv = ["git", "-C", str(cwd), *args]
    try:
        return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", "git: command not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"git timed out after {timeout}s")


def git_stdout(cwd: str | Path, *args: str, timeout: float = 30) -> str | None:
    """Return stripped stdout on rc == 0, else None."""
    p = git_run(cwd, *args, timeout=timeout)
    return p.stdout.strip() if p.returncode == 0 else None


def git_toplevel(path: str | Path = ".", *, timeout: float = 5) -> str | None:
    """Resolved realpath of the checkout root, or None."""
    out = git_stdout(path, "rev-parse", "--show-toplevel", timeout=timeout)
    return os.path.realpath(out) if out else None


def git_main_checkout(path: str | Path, *, timeout: float = 10) -> Path | None:
    """Return the main checkout root for a worktree (or repo root), or None."""
    out = git_stdout(path, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=timeout)
    if not out:
        return None
    common = Path(out)
    return common.parent if common.name == ".git" else None
