#!/usr/bin/env python3
"""transcript_search: fast incremental full-text search over coding-agent transcripts.

    transcript_search.py search [--stdin] [--limit N] [--days D] [--harness H] [--budget S] [QUERY]
    transcript_search.py recent [--limit N] [--days D] [--harness H] [--budget S]
    transcript_search.py index  [--days D] [--budget S]
    transcript_search.py status

Thin CLI entrypoint so Python loads the bytecode-cached `transcript_search_core` module instead of
re-parsing and compiling ~1,600 lines on every Command Palette (`⌘K`) invocation.
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

if __name__ == "__main__":
    import diag
    import transcript_search_core

    diag.install("transcript_search")
    transcript_search_core.main()
else:
    import transcript_search_core as _impl

    if __name__ in sys.modules:
        sys.modules[__name__] = _impl
