"""Lazy-dispatched RPC domain modules for Greenlight's dashboard (`scripts/dash.py`).

Every submodule here is stdlib-only (plus sibling Greenlight script imports),
never mutates ``sys.path``, and resolves external/cross-domain dependencies
through :class:`DashDataSource` so callers and tests can inject fakes cleanly
without monkeypatching globals.
"""

from dash_rpc.source import DashDataSource, current_source, default_source, resolve, use_source

__all__ = [
    "DashDataSource",
    "current_source",
    "default_source",
    "resolve",
    "use_source",
]
