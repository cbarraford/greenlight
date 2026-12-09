"""Internal stdlib-only leaf primitives for Greenlight scripts.

Layering invariant: modules in `scripts/_gl/` must NEVER import from top-level
`scripts/*.py` modules. This keeps the dependency graph acyclic.
"""
