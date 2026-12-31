#!/usr/bin/env python3
"""Incremental dependency graph and affected-test selector for Greenlight (Python + JS).

    affected_tests.py [--base REF] [--files F ...] [--kind all|py|js] [--direct] [--include-ui] [--explain] [--json]

Single source of truth used by `scripts/run_py_tests.py --affected`, `scripts/run_js_tests.py --affected`,
`scripts/mypy_ratchet.py --changed`, and `scripts/fast_check.py`:
  - Detects changed files (commits ahead of `--base` / `origin/main` / `main` plus staged, unstaged,
    untracked, and renamed paths) or accepts explicit `--files`.
  - Python: builds a cached AST reverse-import graph across `scripts/`, `app/*.py`, and `tests/`
    (following top-level script-to-script imports by default so cycle-breaking lazy imports don't
    explode leaf edits to the whole suite, while honoring all imports inside `tests/`), conservative
    CLI subprocess script references in `tests/` (excluding docstrings), named counterparts (`TESTED_BY`),
    and non-script file rules (`PY_FILE_RULES`). Falls back cleanly on shared runner/config edits,
    unparseable unchanged files, or git uncertainty, and exposes `direct_importers()` for incremental mypy.
  - JavaScript: maps changed `tests/test_*.cjs`, local `require("./...")` helpers (including deleted or
    renamed helpers and helpers loading HTML pages), `app/*.html` pages, `app/vendor/*`, `brand/DESIGN.md`,
    `brand/icons/*`, and `web_build.BLOCKS` shared modules (`app/web/shared/*`, `app/diff.js`) to the `.cjs`
    page suites that cover them.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import diag  # noqa: E402
import web_build  # noqa: E402

ROOT = HERE.parent
CACHE_VERSION = 3

# Shared runner / pytest / Python config files that invalidate selective Python test runs.
TEST_FALLBACK_FILES: frozenset[str] = frozenset({
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "conftest.py",
    ".python-version",
    "scripts/run_py_tests.py",
    "scripts/affected_tests.py",
    "tests/conftest.py",
})

# Shared JS runner files that invalidate selective JS page test runs.
JS_FALLBACK_FILES: frozenset[str] = frozenset({
    "scripts/run_js_tests.py",
    "scripts/affected_tests.py",
})

# Shared mypy config / runner files that invalidate selective typechecks.
MYPY_FALLBACK_FILES: frozenset[str] = frozenset({
    "pyproject.toml",
    ".python-version",
    "scripts/mypy_ratchet.py",
    "scripts/check_diff_quality.py",
    "scripts/affected_tests.py",
})

# Scripts and packages whose direct tests go by another name.
TESTED_BY: dict[str, tuple[str, ...]] = {
    "local_gates": ("test_local_verify_gates.py",),
    "run_py_tests": ("test_coverage_harnesses.py", "test_local_verify_gates.py"),
    "run_js_tests": ("test_coverage_harnesses.py",),
    "orch": ("test_orch_core.py", "test_check_safety.py"),
    "_gl": ("test_gl_foundation.py", "test_gl_primitives.py", "test_gl_layering.py", "test_check_safety.py"),
    "gl_core": ("test_gl_core.py", "test_check_safety.py"),
    "harnesses": ("test_harnesses_contract.py",),
    "uitest": ("test_uitest_unit.py",),
    "capture_job": ("test_preview_runs.py",),
    "harnesses_gen": ("test_harnesses_contract.py",),
    "telemetry_gen": ("test_contracts_gen.py",),
}

# Non-script files (glob -> Python test suites that directly validate them).
PY_FILE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("app/kokoro.py", ("test_kokoro.py",)),
    ("app/update.sh", ("test_app_update.py",)),
    ("app/build.sh", ("test_shell_scripts.py",)),
    ("app/sdk.sh", ("test_shell_scripts.py", "test_make_typecheck.py")),
    ("app/release.sh", ("test_shell_scripts.py", "test_release_tool.py")),
    ("app/bundle.sh", ("test_release_tool.py",)),
    ("scripts/*.sh", ("test_shell_scripts.py",)),
    (".githooks/pre-commit", ("test_shell_scripts.py",)),
    (".githooks/pre-push", ("test_local_verify_gates.py",)),
    (".greenlight/lifecycle.md", ("test_local_verify_gates.py",)),
    ("Makefile", ("test_make_typecheck.py", "test_fast_check.py")),
    (".github/workflows/runner-health.yml", ("test_runner_health.py", "test_workflows.py")),
    (".github/workflows/*.yml", ("test_workflows.py", "test_native_ci.py")),
    ("contracts/harnesses.json", ("test_contracts.py", "test_contracts_gen.py", "test_harnesses_contract.py")),
    ("contracts/telemetry.json", ("test_contracts.py", "test_contracts_gen.py", "test_diag.py")),
    ("brand/DESIGN.md", ("test_tokens.py", "test_check_safety.py")),
    ("brand/icons/*", ("test_icons.py",)),
    (
        "app/dashboard.html",
        (
            "test_asks.py",
            "test_check_safety.py",
            "test_contracts.py",
            "test_js_lint.py",
            "test_phone_loft.py",
            "test_phone_runway.py",
            "test_security.py",
            "test_tryout.py",
            "test_usage.py",
            "test_waiting_on_contract.py",
        ),
    ),
    (
        "app/terminal.html",
        (
            "test_check_safety.py",
            "test_contracts.py",
            "test_js_lint.py",
            "test_revive.py",
            "test_security.py",
            "test_tmux_scroll.py",
            "test_usage.py",
        ),
    ),
    ("app/stage.html", ("test_check_safety.py", "test_contracts.py", "test_js_lint.py", "test_security.py")),
    ("app/*.html", ("test_check_safety.py", "test_js_lint.py")),
    ("app/Sources/*.swift", ("test_check_safety.py",)),
    ("ios/*/*.swift", ("test_check_safety.py",)),
    ("app/web/shared/*", ("test_web_build.py", "test_js_lint.py")),
    ("app/diff.js", ("test_web_build.py", "test_js_lint.py")),
    ("ruff.toml", ("test_check_safety.py",)),
)

_CLEAN_PY_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py$")
_CMD_REL_PY_RE = re.compile(r"""(?:^|[\s/"'\\])((?:scripts|app|tests)/[A-Za-z0-9_./-]+\.py)(?=$|[\s"'\\])""")
_CMD_PYTHON_PY_RE = re.compile(r"""\bpython3?\s+(?:-[A-Za-z]+\s+)*([A-Za-z0-9_./-]+\.py)(?=$|[\s"'\\])""")
_HTML_REF_RE = re.compile(r"\b(dashboard|terminal|stage)\.html\b")
_REQUIRE_RE = re.compile(
    r"""\brequire(?:\s*\.\s*resolve)?\s*\(\s*(?:"([^"\r\n]+)"|'([^'\r\n]+)'|`([^`$\r\n]+)`)\s*(?:,|\))"""
)
_CJS_IMPLICIT_EXTS: tuple[str, ...] = (".js", ".json")
_APP_REF_RE = re.compile(r"app/[\w/.-]+\.(?:html|js|css|cjs|mjs)\b")


@dataclass(frozen=True)
class AffectedSelection:
    tests: dict[str, str]
    fallback: bool
    fallback_reason: str
    base_ref: str | None
    changed: tuple[str, ...]

    @property
    def base_label(self) -> str:
        return self.base_ref or ("files" if self.changed else "none")

    def as_dict(self) -> dict[str, Any]:
        return {
            "tests": self.tests,
            "fallback": self.fallback,
            "fallback_reason": self.fallback_reason,
        }


def is_ui_suite(name: str) -> bool:
    """True for app-launching macOS UI test suites (`test_uitest*.py` except unit tests)."""
    return name.startswith("test_uitest") and name != "test_uitest_unit.py"


def _git(root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "-c", "log.showSignature=false", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def resolve_base_ref(root: Path, base: str | None = None) -> tuple[str | None, str]:
    """Resolve `base` (or default `GREENLIGHT_GATE_TARGET` / `origin/main` / `main`) to a valid commit ref."""
    if base:
        if (_git(root, "rev-parse", "--verify", "-q", f"{base}^{{commit}}") or "").strip():
            return base, ""
        return None, f"base git ref not found: {base}"
    candidates: list[str] = []
    env_target = os.environ.get("GREENLIGHT_GATE_TARGET", "").strip()
    if env_target:
        candidates.extend([f"origin/{env_target}", env_target])
    candidates.extend(["origin/main", "main"])
    for candidate in dict.fromkeys(candidates):
        if (_git(root, "rev-parse", "--verify", "-q", f"{candidate}^{{commit}}") or "").strip():
            return candidate, ""
    return None, "no origin/main or main git ref found"


def _parse_porcelain_z(raw: str) -> list[str]:
    files: list[str] = []
    parts = raw.split("\0")
    i = 0
    while i < len(parts) and parts[i]:
        entry = parts[i]
        if len(entry) > 3:
            files.append(entry[3:])
        if "R" in entry[:2] and i + 1 < len(parts) and parts[i + 1]:
            files.append(parts[i + 1])
        i += 2 if any(ch in entry[:2] for ch in "RC") else 1
    return files


def normalize_paths(files: Iterable[str], root: Path = ROOT) -> list[str]:
    """Normalize explicit or git-reported paths to deduplicated repo-relative POSIX strings."""
    root_resolved = Path(root).resolve()
    out: list[str] = []
    seen: set[str] = set()
    for raw in files:
        s = raw.strip().replace("\\", "/")
        if not s:
            continue
        if s.startswith("//") and not s.startswith("///"):
            # POSIX preserves a leading `//` as implementation-defined; collapse it to `/`.
            s = "/" + s.lstrip("/")
        p = Path(s)
        if p.is_absolute():
            try:
                norm = p.resolve().relative_to(root_resolved).as_posix()
            except (OSError, RuntimeError, ValueError):
                norm = posixpath.normpath(p.as_posix())
        elif ".." in p.parts:
            try:
                parts = p.parts
                last_up = max(i for i, part in enumerate(parts) if part == "..")
                base_res = root_resolved.joinpath(*parts[: last_up + 1]).resolve()
                resolved = base_res.joinpath(*parts[last_up + 1 :])
                norm = posixpath.normpath(resolved.relative_to(root_resolved).as_posix())
            except (OSError, RuntimeError, ValueError):
                norm = posixpath.normpath(s)
        else:
            norm = posixpath.normpath(s)
        if norm in ("", "."):
            continue
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def changed_files(root: Path = ROOT, base: str | None = None) -> tuple[list[str] | None, str | None, str]:
    """Return `(files, resolved_base, err)` for commits ahead of `base` + staged + unstaged + untracked."""
    root_path = Path(root)
    resolved, err = resolve_base_ref(root_path, base)
    if resolved is None:
        return None, None, err
    committed = _git(root_path, "diff", "--name-only", "--no-renames", "-z", f"{resolved}...HEAD")
    status = _git(root_path, "status", "--porcelain", "-z", "--untracked-files=all")
    if committed is None or status is None:
        return None, resolved, f"git diff/status failed against {resolved}"
    raw = [x for x in committed.split("\0") if x] + _parse_porcelain_z(status)
    return normalize_paths(raw, root_path), resolved, ""


def _resolve_selection_inputs(
    root: Path,
    *,
    base: str | None,
    tests_dir: Path | None,
    changed: list[str] | None,
    fallback_files: frozenset[str],
    fallback_label: str,
) -> tuple[Path, Path, list[str], str | None, AffectedSelection | None]:
    """Shared input validation, changed-file resolution, and trigger-based fallback check."""
    r_res = Path(root).resolve()
    tdir = (tests_dir or (r_res / "tests")).resolve()
    if not tdir.is_relative_to(r_res):
        early = AffectedSelection({}, True, f"tests directory {tdir} is outside repo root", None, ())
        return r_res, tdir, [], None, early

    if changed is None:
        files, resolved_base, err = changed_files(r_res, base=base)
        if files is None:
            early = AffectedSelection({}, True, f"cannot determine git diff ({err})", resolved_base, ())
            return r_res, tdir, [], resolved_base, early
    else:
        files = normalize_paths(changed, r_res)
        resolved_base = base

    triggers = [f for f in files if f in fallback_files]
    if triggers:
        early = AffectedSelection({}, True, f"{fallback_label}: {', '.join(triggers)}", resolved_base, tuple(files))
        return r_res, tdir, files, resolved_base, early
    if not files:
        return r_res, tdir, [], resolved_base, AffectedSelection({}, False, "", resolved_base, ())
    return r_res, tdir, files, resolved_base, None


def _discover_py_files(root: Path, tests_dir: Path | None = None, include_tests: bool = True) -> list[str]:
    found: list[str] = []
    scripts_dir = root / "scripts"
    if scripts_dir.is_dir():
        found.extend(p.relative_to(root).as_posix() for p in sorted(scripts_dir.rglob("*.py")) if "__pycache__" not in p.parts)
    app_dir = root / "app"
    if app_dir.is_dir():
        found.extend(p.relative_to(root).as_posix() for p in sorted(app_dir.glob("*.py")))
    if include_tests:
        tdir = (tests_dir or (root / "tests")).resolve()
        r_res = root.resolve()
        if tdir.is_dir() and tdir.is_relative_to(r_res):
            found.extend(p.relative_to(r_res).as_posix() for p in sorted(tdir.rglob("*.py")) if "__pycache__" not in p.parts)
    return list(dict.fromkeys(found))


def _module_names_for(rel: str) -> list[str]:
    parts = Path(rel).parts
    if len(parts) < 2:
        return []
    sub = parts[1:]
    mod = ".".join(sub[:-1]) if sub[-1] == "__init__.py" else ".".join((*sub[:-1], Path(sub[-1]).stem))
    if not mod:
        return []
    return [mod, f"{parts[0]}.{mod}"]


def _package_parts(rel: str) -> tuple[str, ...]:
    parts = Path(rel).parts
    return parts[1:-1] if len(parts) >= 2 else ()


def _maybe_mark_docstring(node: ast.AST, docs: set[int]) -> None:
    if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
        first = node.body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            docs.add(id(first.value))


def _add_dotted_prefixes(out: set[str], mod: str) -> None:
    parts = mod.split(".")
    for i in range(1, len(parts) + 1):
        out.add(".".join(parts[:i]))


def _extract_cli_tokens(text: str, out: set[str]) -> None:
    s = text.strip()
    if not s or ".py" not in s:
        return
    if _CLEAN_PY_PATH_RE.match(s):
        norm = s.lstrip("./")
        if norm and not norm.endswith("__init__.py"):
            out.add(norm)
            out.add(norm.rsplit("/", 1)[-1])
        return
    for pattern in (_CMD_REL_PY_RE, _CMD_PYTHON_PY_RE):
        for match in pattern.finditer(s):
            tok = match.group(1).lstrip("./")
            if tok and not tok.endswith("__init__.py"):
                out.add(tok)
                out.add(tok.rsplit("/", 1)[-1])


def _extract_import_from(node: ast.ImportFrom, pkg: tuple[str, ...], imports: set[str]) -> None:
    if node.level > 0:
        up = node.level - 1
        if up > len(pkg):
            return
        base_parts = pkg[:-up] if up else pkg
        base_mod = ".".join((*base_parts, node.module)) if node.module else ".".join(base_parts)
    else:
        base_mod = node.module or ""
    if base_mod:
        _add_dotted_prefixes(imports, base_mod)
    for alias in node.names:
        if alias.name != "*":
            cand = f"{base_mod}.{alias.name}" if base_mod else alias.name
            _add_dotted_prefixes(imports, cand)


def _extract_dynamic_import(node: ast.Call, imports: set[str]) -> None:
    func = node.func
    name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
    if name not in ("import_module", "__import__") or not node.args:
        return
    arg0 = node.args[0]
    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str) and arg0.value.strip():
        _add_dotted_prefixes(imports, arg0.value.strip())


def _collect_top_level_imports(nodes: Iterable[ast.stmt], pkg: tuple[str, ...], out: set[str]) -> None:
    """Collect module-level imports (including `if`/`try`/`with` blocks, excluding `def`/`class` bodies)."""
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_dotted_prefixes(out, alias.name)
        elif isinstance(node, ast.ImportFrom):
            _extract_import_from(node, pkg, out)
        elif isinstance(node, ast.If | ast.Try | ast.With):
            for attr in ("body", "orelse", "finalbody"):
                _collect_top_level_imports(getattr(node, attr, ()), pkg, out)
            for handler in getattr(node, "handlers", ()):
                _collect_top_level_imports(handler.body, pkg, out)
        elif not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    _extract_dynamic_import(sub, out)


def _scan_cli_node(node: ast.AST, docs: set[int], cli_refs: set[str]) -> None:
    if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        _maybe_mark_docstring(node, docs)
    elif isinstance(node, ast.JoinedStr):
        joined = "".join(
            part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "X"
            for part in node.values
        )
        if ".py" in joined:
            _extract_cli_tokens(joined, cli_refs)
    elif isinstance(node, ast.Constant) and isinstance(node.value, str) and ".py" in node.value and id(node) not in docs:
        _extract_cli_tokens(node.value, cli_refs)


def extract_file_refs(
    path: Path,
    rel: str,
    *,
    src: str | None = None,
) -> tuple[list[str], list[str], list[str]] | None:
    """Return `(top_imports, all_imports, cli_py_candidates)` parsed from `path`'s AST, or None on parse/read failure."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace") if src is None else src
        tree = ast.parse(text, filename=rel)
    except (OSError, SyntaxError, ValueError):
        return None
    pkg = _package_parts(rel)
    top_imports: set[str] = set()
    _collect_top_level_imports(tree.body, pkg, top_imports)
    all_imports: set[str] = set(top_imports)
    cli_refs: set[str] = set()
    scan_cli = ".py" in text
    docs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_dotted_prefixes(all_imports, alias.name)
        elif isinstance(node, ast.ImportFrom):
            _extract_import_from(node, pkg, all_imports)
        elif isinstance(node, ast.Call):
            _extract_dynamic_import(node, all_imports)
        elif scan_cli:
            _scan_cli_node(node, docs, cli_refs)
    return sorted(top_imports), sorted(all_imports), sorted(cli_refs)


def _cache_path(root: Path) -> Path:
    digest = hashlib.sha256(os.path.realpath(root).encode("utf-8")).hexdigest()[:16]
    pyver = f"py{sys.version_info[0]}{sys.version_info[1]}"
    return Path(tempfile.gettempdir()) / f"gl-py-graph-{os.getuid()}-{pyver}-{digest}.json"


def _load_cache(path: Path) -> dict[str, list[object]]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return {}
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("v") != CACHE_VERSION:
        return {}
    files = data.get("files")
    return files if isinstance(files, dict) else {}


def _save_cache(path: Path, entries: dict[str, list[object]]) -> None:
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".gl-py-graph-", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"v": CACHE_VERSION, "files": entries}, fh, separators=(",", ":"))
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def _is_str_list(obj: object) -> TypeGuard[list[str]]:
    return isinstance(obj, list) and all(isinstance(x, str) for x in obj)


def _index_symbols(
    all_paths: Iterable[str],
    tests_prefix: str,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    mod_to_paths: dict[str, set[str]] = defaultdict(set)
    cli_to_paths: dict[str, set[str]] = defaultdict(set)
    for rel in all_paths:
        for mod in _module_names_for(rel):
            mod_to_paths[mod].add(rel)
        p = Path(rel)
        is_test_suite = rel.startswith(tests_prefix) and p.name.startswith("test_")
        if p.name != "__init__.py" and not is_test_suite:
            cli_to_paths[rel].add(rel)
            cli_to_paths[p.name].add(rel)
            if len(p.parts) > 2:
                cli_to_paths["/".join(p.parts[1:])].add(rel)
    return mod_to_paths, cli_to_paths


def _parse_files_cached(
    root: Path,
    files: list[str],
    *,
    use_cache: bool,
) -> tuple[dict[str, tuple[list[str], list[str], list[str]]], list[str]]:
    cpath: Path | None = None
    if use_cache:
        with contextlib.suppress(OSError):
            cpath = _cache_path(root)
    cached = _load_cache(cpath) if cpath is not None else {}
    parsed: dict[str, tuple[list[str], list[str], list[str]]] = {}
    unparsed: list[str] = []
    new_cache: dict[str, list[object]] = dict(cached)
    dirty = False
    for rel in files:
        fpath = root / rel
        try:
            raw = fpath.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            unparsed.append(rel)
            continue
        digest: str | None = None
        if cpath is not None:
            digest = hashlib.blake2b(raw, digest_size=16).hexdigest()
            entry = cached.get(rel)
            if (
                isinstance(entry, list)
                and len(entry) == 4
                and entry[0] == digest
                and _is_str_list(entry[1])
                and _is_str_list(entry[2])
                and _is_str_list(entry[3])
            ):
                parsed[rel] = (entry[1], entry[2], entry[3])
                continue
        refs = extract_file_refs(fpath, rel, src=raw.decode("utf-8", errors="replace"))
        if refs is None:
            unparsed.append(rel)
            continue
        top_imps, all_imps, clis = refs
        parsed[rel] = (top_imps, all_imps, clis)
        if digest is not None:
            new_cache[rel] = [digest, top_imps, all_imps, clis]
            dirty = True
    if cpath is not None and dirty:
        _save_cache(cpath, new_cache)
    return parsed, unparsed


def build_reverse_graph(
    root: Path,
    *,
    tests_dir: Path | None = None,
    include_tests: bool = True,
    extra_paths: Iterable[str] = (),
    use_cache: bool = True,
    include_lazy_scripts: bool = False,
) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str], list[str]]:
    """Return `(rev_imports, rev_cli, discovered_files, unparsed_files)` across scripts/, app/*.py, and tests/.

    Tests always use all imports (top-level + inside test functions). Scripts use top-level imports
    by default (`include_lazy_scripts=False`) so cycle-breaking lazy imports don't collapse leaf
    scripts into the entire test suite.
    """
    r_res = root.resolve()
    tdir = (tests_dir or (r_res / "tests")).resolve()
    tests_prefix = (tdir.relative_to(r_res).as_posix() + "/") if tdir.is_relative_to(r_res) else "tests/"
    files = _discover_py_files(r_res, tests_dir=tdir, include_tests=include_tests)
    symbol_paths = list(dict.fromkeys([*files, *(p for p in extra_paths if p.endswith(".py"))]))
    mod_to_paths, cli_to_paths = _index_symbols(symbol_paths, tests_prefix)
    parsed, unparsed = _parse_files_cached(r_res, files, use_cache=use_cache)

    rev_imports: dict[str, set[str]] = defaultdict(set)
    rev_cli: dict[str, set[str]] = defaultdict(set)
    for rel, (top_imps, all_imps, clis) in parsed.items():
        is_test_file = rel.startswith(tests_prefix)
        imps = all_imps if (is_test_file or include_lazy_scripts) else top_imps
        for mod in imps:
            for target in mod_to_paths.get(mod, ()):
                if target != rel:
                    rev_imports[target].add(rel)
        if is_test_file:
            for cand in clis:
                for target in cli_to_paths.get(cand, ()):
                    if target != rel:
                        rev_cli[target].add(rel)
    return rev_imports, rev_cli, files, unparsed


def direct_importers(root: Path, changed_py: Iterable[str], *, use_cache: bool = True) -> set[str]:
    """Return direct importers inside `scripts/` and `app/*.py` for `changed_py` (including lazy imports)."""
    changed_list = [p for p in normalize_paths(changed_py, root) if p.endswith(".py")]
    if not changed_list:
        return set()
    rev_imports, _, _, _ = build_reverse_graph(
        root,
        include_tests=False,
        extra_paths=changed_list,
        use_cache=use_cache,
        include_lazy_scripts=True,
    )
    out: set[str] = set()
    for rel in changed_list:
        out.update(rev_imports.get(rel, ()))
    return out


def _format_chain(edge: str, cur: str, prev_chain: str, hops: int) -> str:
    if not prev_chain:
        return f"{edge} {cur}"
    if hops <= 3:
        return f"{edge} {cur} <- {prev_chain}"
    root_origin = prev_chain.rsplit(" <- ", 1)[-1]
    return f"{edge} {cur} <- ... <- {root_origin} ({hops} hops)"


def _named_counterparts(
    changed_files_list: list[str],
    existing_tests: dict[str, str],
    tested_by: dict[str, tuple[str, ...]],
) -> dict[str, str]:
    hits: dict[str, str] = {}
    for rel in changed_files_list:
        path = Path(rel)
        if path.suffix != ".py" or "scripts" not in path.parts:
            continue
        parts = path.with_suffix("").parts
        tail = parts[parts.index("scripts") + 1 :]
        for part in tail:
            for suite_name in tested_by.get(part, (f"test_{part}.py",)):
                if suite_name in existing_tests:
                    hits.setdefault(existing_tests[suite_name], f"named counterpart for {rel}")
    return hits


def _non_script_rule_hits(changed_files_list: list[str], existing_tests: dict[str, str]) -> dict[str, str]:
    hits: dict[str, str] = {}
    for rel in changed_files_list:
        for pat, suites in PY_FILE_RULES:
            if fnmatch.fnmatchcase(rel, pat):
                for suite_name in suites:
                    if suite_name in existing_tests:
                        hits.setdefault(existing_tests[suite_name], f"file rule for {rel}")
    return hits


def _walk_affected(
    seeds: list[str],
    existing_rel_set: set[str],
    rev_imports: dict[str, set[str]],
    rev_cli: dict[str, set[str]],
    *,
    direct: bool = False,
) -> dict[str, str]:
    selected: dict[str, str] = {}
    visited: set[str] = set()
    queue: deque[tuple[str, str, int]] = deque()
    for rel in seeds:
        if rel in existing_rel_set:
            selected[rel] = "changed directly"
        if rel not in visited:
            visited.add(rel)
            queue.append((rel, "", 0))
    while queue:
        cur, chain, hops = queue.popleft()
        neighbors: list[tuple[str, str]] = [
            *((dep, "imports") for dep in sorted(rev_imports.get(cur, ()))),
            *((dep, "cli-ref") for dep in sorted(rev_cli.get(cur, ()))),
        ]
        for dep, edge in neighbors:
            reason = _format_chain(edge, cur, chain, hops + 1)
            if dep in existing_rel_set and dep not in selected:
                selected[dep] = reason
            if not direct and dep not in visited:
                visited.add(dep)
                queue.append((dep, reason, hops + 1))
    return selected


def select_affected_tests(
    root: Path,
    *,
    base: str | None = None,
    tests_dir: Path | None = None,
    include_ui: bool = False,
    tested_by: dict[str, tuple[str, ...]] | None = None,
    changed: list[str] | None = None,
    use_cache: bool = True,
    direct: bool = False,
) -> AffectedSelection:
    """Select Python test suites affected by git changes (or explicit `changed` paths), or signal fallback."""
    r_res, tdir, files, resolved_base, early = _resolve_selection_inputs(
        root,
        base=base,
        tests_dir=tests_dir,
        changed=changed,
        fallback_files=TEST_FALLBACK_FILES,
        fallback_label="shared runner/config file changed",
    )
    if early is not None:
        return early

    existing_tests = {
        p.name: p.relative_to(r_res).as_posix()
        for p in sorted(tdir.glob("test_*.py"))
        if include_ui or not is_ui_suite(p.name)
    }
    selected: dict[str, str] = {}
    py_changed = [f for f in files if f.endswith(".py")]
    if py_changed:
        rev_imports, rev_cli, _, unparsed = build_reverse_graph(
            r_res,
            tests_dir=tdir,
            include_tests=True,
            extra_paths=py_changed,
            use_cache=use_cache,
        )
        changed_set = set(py_changed)
        unchanged_unparsed = [f for f in unparsed if f not in changed_set]
        if unchanged_unparsed:
            preview = ", ".join(unchanged_unparsed[:3])
            return AffectedSelection(
                {},
                True,
                f"unparseable unchanged file(s): {preview}",
                resolved_base,
                tuple(files),
            )
        selected = _walk_affected(py_changed, set(existing_tests.values()), rev_imports, rev_cli, direct=direct)
        tb = TESTED_BY if tested_by is None else tested_by
        for rel, why in _named_counterparts(py_changed, existing_tests, tb).items():
            selected.setdefault(rel, why)

    for rel, why in _non_script_rule_hits(files, existing_tests).items():
        selected.setdefault(rel, why)
    return AffectedSelection(dict(sorted(selected.items())), False, "", resolved_base, tuple(files))


def _web_shared_to_pages() -> dict[str, tuple[str, ...]]:
    """Map shared web sources (`app/web/shared/*`, `app/diff.js`) to the HTML pages they inline into."""
    out: dict[str, list[str]] = {}
    for spec in web_build.BLOCKS:
        bucket = out.setdefault(spec.source, [])
        for page in spec.pages:
            if page not in bucket:
                bucket.append(page)
    return {k: tuple(v) for k, v in out.items()}


def _rel_if_inside(path: Path, root_res: Path) -> str:
    return path.relative_to(root_res).as_posix() if path.is_relative_to(root_res) else path.as_posix()


def _is_dir_specifier(spec: str) -> bool:
    return spec in (".", "..") or spec.endswith(("/", "/.", "/.."))


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _is_file_safe(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _extract_js_requires(text: str) -> list[str]:
    """Return local relative specifier strings from static `require(...)` / `require.resolve(...)` calls."""
    out: list[str] = []
    for match in _REQUIRE_RE.finditer(text):
        req = match.group(1) or match.group(2) or match.group(3)
        if req and (req in (".", "..") or req.startswith(("./", "../"))):
            out.append(req)
    return out


def _js_file_candidates(base_path: Path) -> list[Path]:
    """Return Node CommonJS file candidates for `base_path` (exact path, then implicit `.js`/`.json`)."""
    return [base_path, *(Path(f"{base_path}{ext}") for ext in _CJS_IMPLICIT_EXTS)]


def _first_existing_file(candidates: Iterable[Path], tracked: list[Path], root_res: Path) -> Path | None:
    for cand in candidates:
        tracked.append(cand)
        if _is_file_safe(cand):
            real = _safe_resolve(cand)
            return real if (real is not None and real.is_relative_to(root_res) and _is_file_safe(real)) else None
    return None


def _js_package_main(pkg_json: Path) -> str | None:
    try:
        data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError):
        return None
    main = data.get("main") if isinstance(data, dict) else None
    return main if isinstance(main, str) and main else None


def _js_resolve_one(path: Path, req: str, root_res: Path) -> tuple[Path | None, list[Path]]:
    """Resolve a single relative CommonJS specifier within `root_res` to `(matched_file, extra_tracked_paths)`."""
    dir_only = _is_dir_specifier(req)
    base_path = Path(os.path.normpath(path.parent / req))
    if not base_path.is_relative_to(root_res):
        return None, []
    tracked: list[Path] = []
    if not dir_only:
        hit = _first_existing_file(_js_file_candidates(base_path), tracked, root_res)
        if hit is not None:
            return hit, tracked
    pkg_json = base_path / "package.json"
    tracked.append(pkg_json)
    pkg_real = _safe_resolve(pkg_json)
    if pkg_real is not None and pkg_real.is_relative_to(root_res) and _is_file_safe(pkg_real):
        tracked.append(pkg_real)
        main = _js_package_main(pkg_real)
        if main:
            main_base = Path(os.path.normpath(base_path / main))
            if main_base.is_relative_to(root_res):
                hit = _first_existing_file(_js_file_candidates(main_base), tracked, root_res)
                if hit is None:
                    hit = _first_existing_file((main_base / f"index{ext}" for ext in _CJS_IMPLICIT_EXTS), tracked, root_res)
                if hit is not None:
                    return hit, tracked
    return _first_existing_file((base_path / f"index{ext}" for ext in _CJS_IMPLICIT_EXTS), tracked, root_res), tracked


def _resolve_js_requires(path: Path, root: Path, seen: set[Path] | None = None) -> tuple[set[str], list[Path]]:
    """Recursively collect repo-relative paths of local `require("./...")` JS helpers (including missing/deleted ones)
    and existing helper paths so page/asset references inside helpers are scanned too.
    """
    visited = set() if seen is None else seen
    if path in visited or not path.is_file():
        return set(), []
    visited.add(path)
    out: set[str] = set()
    existing_helpers: list[Path] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    root_res = root.resolve()
    for req in _extract_js_requires(text):
        matched, tracked = _js_resolve_one(path, req, root_res)
        for cand in tracked:
            out.add(_rel_if_inside(cand, root_res))
        if matched is not None and matched.is_relative_to(root_res):
            out.add(_rel_if_inside(matched, root_res))
            existing_helpers.append(matched)
            if matched.suffix != ".json":
                sub_rels, sub_paths = _resolve_js_requires(matched, root_res, visited)
                out.update(sub_rels)
                existing_helpers.extend(sub_paths)
    return out, existing_helpers


def _add_web_asset_pages(
    rel: str,
    p: Path,
    shared_map: dict[str, tuple[str, ...]],
    changed_pages: dict[str, str],
    changed_assets: dict[str, str],
) -> None:
    changed_assets[rel] = f"changed {rel}"
    if rel in shared_map:
        for page_rel in shared_map[rel]:
            changed_pages.setdefault(Path(page_rel).name, f"inlines {rel}")
    elif rel.startswith("app/web/"):
        for page_name in ("dashboard.html", "terminal.html"):
            changed_pages.setdefault(page_name, f"web asset {rel}")
    elif "ghostty" in p.name:
        changed_pages.setdefault("terminal.html", f"vendor {rel}")


def _classify_js_inputs(
    files: list[str],
    available_by_rel: dict[str, str],
    shared_map: dict[str, tuple[str, ...]],
) -> tuple[dict[str, str], dict[str, str], dict[str, str], set[str]]:
    selected: dict[str, str] = {}
    changed_pages: dict[str, str] = {}
    changed_assets: dict[str, str] = {}
    changed_helpers: set[str] = set()
    layout_rel = next((r for r, name in available_by_rel.items() if name == "test_layout.cjs"), None)
    for rel in files:
        p = Path(rel)
        if rel in available_by_rel:
            selected[rel] = "changed directly"
        elif p.parent == Path("app") and p.suffix == ".html":
            changed_pages[p.name] = f"changed {rel}"
        elif rel in shared_map or rel.startswith(("app/web/", "app/vendor/")):
            _add_web_asset_pages(rel, p, shared_map, changed_pages, changed_assets)
        elif layout_rel and (rel == "brand/DESIGN.md" or rel.startswith("brand/icons/")):
            selected.setdefault(layout_rel, f"changed {rel}")
        else:
            changed_helpers.add(rel)
    return selected, changed_pages, changed_assets, changed_helpers


def _match_js_suites(
    all_tests: list[Path],
    r_res: Path,
    selected: dict[str, str],
    changed_pages: dict[str, str],
    changed_assets: dict[str, str],
    changed_helpers: set[str],
) -> None:
    asset_set = set(changed_assets)
    for tf in all_tests:
        rel = tf.relative_to(r_res).as_posix()
        req_rels, helper_paths = _resolve_js_requires(tf, r_res)
        texts = [tf.read_text(encoding="utf-8", errors="replace")]
        texts.extend(hp.read_text(encoding="utf-8", errors="replace") for hp in helper_paths)
        combined = "\n".join(texts)
        for html_stem in sorted(set(_HTML_REF_RE.findall(combined))):
            page_name = f"{html_stem}.html"
            if page_name in changed_pages:
                selected.setdefault(rel, f"loads app/{page_name} ({changed_pages[page_name]})")
        for app_ref in sorted(set(_APP_REF_RE.findall(combined)) & asset_set):
            selected.setdefault(rel, f"references {app_ref}")
        if changed_helpers:
            for req_rel in sorted(req_rels & changed_helpers):
                selected.setdefault(rel, f"requires {req_rel}")


def select_affected_js_tests(
    root: Path,
    *,
    base: str | None = None,
    tests_dir: Path | None = None,
    changed: list[str] | None = None,
) -> AffectedSelection:
    """Select JavaScript page test suites (`tests/test_*.cjs`) affected by changes."""
    r_res, tdir, files, resolved_base, early = _resolve_selection_inputs(
        root,
        base=base,
        tests_dir=tests_dir,
        changed=changed,
        fallback_files=JS_FALLBACK_FILES,
        fallback_label="shared JS runner changed",
    )
    if early is not None:
        return early

    all_tests = sorted(tdir.glob("test_*.cjs")) if tdir.is_dir() else []
    available_by_rel = {p.relative_to(r_res).as_posix(): p.name for p in all_tests}
    selected, changed_pages, changed_assets, changed_helpers = _classify_js_inputs(
        files, available_by_rel, _web_shared_to_pages()
    )
    if changed_pages or changed_assets or changed_helpers:
        _match_js_suites(all_tests, r_res, selected, changed_pages, changed_assets, changed_helpers)
    return AffectedSelection(dict(sorted(selected.items())), False, "", resolved_base, tuple(files))


def format_selection_lines(
    sel: AffectedSelection,
    all_suites: list[str],
    *,
    unit: str = "suite(s)",
    suite_label: str = "full suite",
) -> list[str]:
    """Shared dry-run formatter for `run_py_tests.py --list` and `run_js_tests.py --list`."""
    if sel.fallback:
        lines = [f"affected: fallback to {suite_label} ({sel.fallback_reason})"]
        lines.extend(f"{rel}  <- fallback ({suite_label})" for rel in all_suites)
        lines.append(f"total: {len(all_suites)} {unit} ({suite_label})")
        return lines
    lines = [f"affected: {len(sel.tests)} {unit} selected (base: {sel.base_label}, changed: {len(sel.changed)} file(s))"]
    lines.extend(f"{rel}  <- {why}" for rel, why in sel.tests.items())
    return lines


def plan(
    root: Path = ROOT,
    *,
    base: str | None = None,
    files: list[str] | None = None,
    direct: bool = False,
    include_ui: bool = False,
    kind: str = "all",
) -> dict[str, Any]:
    """Compute unified affected Python and JS test selections for CLI/tooling consumers."""
    py_sel = select_affected_tests(root, base=base, include_ui=include_ui, changed=files, direct=direct) if kind in ("all", "py") else None
    js_sel = select_affected_js_tests(root, base=base, changed=files) if kind in ("all", "js") else None
    first = py_sel or js_sel
    out: dict[str, Any] = {
        "base_ref": first.base_ref if first else None,
        "changed": list(first.changed) if first else [],
    }
    if py_sel is not None:
        out["py"] = py_sel.as_dict()
    if js_sel is not None:
        out["js"] = js_sel.as_dict()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="List Python and JS test suites affected by current changes.")
    ap.add_argument("--base", default=None, help="Git base ref to diff against (default: origin/main or main)")
    ap.add_argument("--files", nargs="+", default=None, help="Explicit changed paths (skips git diff)")
    ap.add_argument("--kind", choices=("all", "py", "js"), default="all", help="Which test suites to list")
    ap.add_argument("--direct", action="store_true", help="Only direct importers and named counterparts (no transitive script hops)")
    ap.add_argument("--include-ui", action="store_true", help="Include app-launching macOS test_uitest*.py suites")
    ap.add_argument("--explain", action="store_true", help="Show why each test suite was selected")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON plan")
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    with diag.span("affected_tests", op=args.kind) as sp:
        res = plan(Path(args.root), base=args.base, files=args.files, direct=args.direct, include_ui=args.include_ui, kind=args.kind)
        sp["changed_n"] = len(res["changed"])
        sp["py_n"] = len(res.get("py", {}).get("tests", ()))
        sp["js_n"] = len(res.get("js", {}).get("tests", ()))

    if args.as_json:
        print(json.dumps(res, indent=2))
        return 0
    for key in (("py", "js") if args.kind == "all" else (args.kind,)):
        sec = res[key]
        if sec["fallback"]:
            print(f"{key}: fallback to full suite ({sec['fallback_reason']})")
            continue
        for rel, why in sec["tests"].items():
            print(f"{rel}  <- {why}" if args.explain else rel)
    return 0


if __name__ == "__main__":
    diag.install("affected_tests")
    sys.exit(main())
