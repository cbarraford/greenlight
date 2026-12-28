"""Internal stdlib-only leaf primitives for Greenlight scripts.

Layering invariant: modules in `scripts/_gl/` must NEVER import from top-level
`scripts/*.py` modules. This keeps the dependency graph acyclic.

Nearly every script imports this package before anything a Python older than 3.12 can't load, so the version check is here.
"""
from __future__ import annotations

import json
import os
import sys


def too_old(version: tuple[int, ...], script: str) -> str | None:
    """What to tell someone whose python3 is too old, or None. `diag.py` still runs there: its doctor reports the version."""
    if version >= (3, 12) or script == "diag.py":
        return None
    return (f"Greenlight needs Python 3.12 or later, and this python3 is {'.'.join(map(str, version[:3]))} ({sys.executable}). "
            "On a Mac: brew install python. On Linux: your package manager, or uv python install --default.")


_script = os.path.basename(sys.argv[0]) if sys.argv else ""
if _why := too_old(tuple(sys.version_info[:3]), _script):
    if _script == "dash.py":  # its reader is the app, which shows a JSON line's error
        print(json.dumps({"error": _why}), flush=True)
    sys.exit(_why)
