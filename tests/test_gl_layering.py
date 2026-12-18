"""AST import-layering invariants for Tier-0 `scripts/_gl/` modules.

Every module under `scripts/_gl/` must be stdlib-only and must NEVER import upward
into any top-level `scripts/*.py` module (keeping the dependency graph strictly acyclic).
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
GL_DIR = SCRIPTS / "_gl"


def _top_level_script_modules() -> set[str]:
    return {p.stem for p in SCRIPTS.glob("*.py") if p.stem != "__init__"}


def _gl_modules() -> list[Path]:
    return sorted(p for p in GL_DIR.glob("*.py"))


def test_gl_directory_has_expected_foundation_modules() -> None:
    names = {p.name for p in _gl_modules()}
    for required in ("__init__.py", "paths.py", "state_io.py", "config_store.py", "proc.py"):
        assert required in names, f"missing Tier-0 foundation module scripts/_gl/{required}"


def test_gl_modules_never_import_upward_into_scripts() -> None:
    top_scripts = _top_level_script_modules()
    violations: list[str] = []

    for path in _gl_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root in top_scripts:
                        violations.append(f"{path.name}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    # Relative imports within `_gl` (level == 1) are allowed; level > 1 escapes `_gl`.
                    if node.level > 1:
                        violations.append(f"{path.name}:{node.lineno}: relative import escapes _gl (level={node.level})")
                    continue
                if node.module:
                    root = node.module.split(".", 1)[0]
                    if root in top_scripts:
                        violations.append(f"{path.name}:{node.lineno}: from {node.module} import ...")

    assert not violations, "Tier-0 layering violation(s) in scripts/_gl/:\n" + "\n".join(violations)


def test_gl_modules_are_stdlib_only() -> None:
    stdlib = sys.stdlib_module_names
    violations: list[str] = []

    for path in _gl_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root not in stdlib and root != "_gl":
                        violations.append(f"{path.name}:{node.lineno}: non-stdlib import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    continue
                if node.module:
                    root = node.module.split(".", 1)[0]
                    if root not in stdlib and root != "_gl":
                        violations.append(f"{path.name}:{node.lineno}: non-stdlib import from {node.module}")

    assert not violations, "Non-stdlib import(s) in scripts/_gl/:\n" + "\n".join(violations)
