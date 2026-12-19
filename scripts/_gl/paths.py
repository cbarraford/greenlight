"""Dynamic path resolution for Greenlight state directories.

Stdlib-only leaf module (Tier 0): must not import any top-level `scripts/*.py` module.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path


def home() -> Path:
    """Return the active Greenlight state directory (`$GREENLIGHT_HOME` or `~/.greenlight`)."""
    raw = os.environ.get("GREENLIGHT_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".greenlight"


def state_path(*parts: str | os.PathLike[str]) -> Path:
    """Return a path inside the active Greenlight state directory.

    Honors explicit monkeypatches to `greenlight.STATE` (when it diverges from the
    initial import-time value) while still tracking dynamic `$GREENLIGHT_HOME` changes.
    """
    import sys  # noqa: PLC0415

    gl = sys.modules.get("greenlight")
    base = home()
    if gl is not None:
        gl_state = getattr(gl, "STATE", None)
        gl_init = getattr(gl, "_STATE_INIT", None)
        if isinstance(gl_state, Path) and gl_state != gl_init:
            base = gl_state
    return base.joinpath(*parts) if parts else base


def ensure_home(mode: int = 0o700) -> Path:
    """Create the active Greenlight state directory (0700 by default) and return it."""
    d = home()
    d.mkdir(parents=True, exist_ok=True, mode=mode)
    with contextlib.suppress(OSError):
        os.chmod(d, mode)
    return d
