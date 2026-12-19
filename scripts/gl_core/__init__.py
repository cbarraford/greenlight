"""Stdlib-only domain modules decomposed out of `scripts/greenlight.py`.

Layering invariant: modules in `scripts/gl_core/` are stdlib-only, never mutate
`sys.path`, and never import top-level `scripts/*.py` modules directly. Runtime
dependencies and monkeypatchable hooks are injected by callers (e.g., the
`scripts/greenlight.py` compatibility facade).
"""
