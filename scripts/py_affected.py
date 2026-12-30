#!/usr/bin/env python3
"""AST reverse-import graph and conservative CLI reference analyzer for incremental Python checks.

Used by `scripts/run_py_tests.py --affected` / `--list-affected` and `scripts/mypy_ratchet.py --changed`
to map git-changed files to affected test suites and direct importers in milliseconds.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

CACHE_VERSION = 1

# Shared runner / pytest / Python config files that invalidate selective test runs.
TEST_FALLBACK_FILES: frozenset[str] = frozenset({
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "conftest.py",
    ".python-version",
    "scripts/run_py_tests.py",
    "scripts/py_affected.py",
    "tests/conftest.py",
})

# Shared mypy config / runner files that invalidate selective typechecks.
MYPY_FALLBACK_FILES: frozenset[str] = frozenset({
    "pyproject.toml",
    ".python-version",
    "scripts/mypy_ratchet.py",
    "scripts/check_diff_quality.py",
    "scripts/py_affected.py",
})

_CLEAN_PY_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py$")
_CMD_REL_PY_RE = re.compile(r"""(?:^|[\s/"'\\])((?:scripts|app|tests)/[A-Za-z0-9_./-]+\.py)(?=$|[\s"'\\])""")
_CMD_PYTHON_PY_RE = re.compile(r"""\bpython3?\s+(?:-[A-Za-z]+\s+)*([A-Za-z0-9_./-]+\.py)(?=$|[\s"'\\])""")


@dataclass(frozen=True)
class AffectedSelection:
    tests: dict[str, str]
    fallback: bool
    fallback_reason: str
    base_ref: str | None
    changed: tuple[str, ...]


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
    """Resolve `base` (or default `origin/main` / `main`) to a valid commit ref."""
    if base:
        if (_git(root, "rev-parse", "--verify", "-q", f"{base}^{{commit}}") or "").strip():
            return base, ""
        return None, f"base git ref not found: {base}"
    for candidate in ("origin/main", "main"):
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


def _norm_rel(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def changed_files(root: Path, base: str | None = None) -> tuple[list[str] | None, str | None, str]:
    """Return `(files, resolved_base, err)` for commits ahead of `base` + staged + unstaged + untracked."""
    resolved, err = resolve_base_ref(root, base)
    if resolved is None:
        return None, None, err
    committed = _git(root, "diff", "--name-only", "--no-renames", "-z", f"{resolved}...HEAD")
    status = _git(root, "status", "--porcelain", "-z", "--untracked-files=all")
    if committed is None or status is None:
        return None, resolved, f"git diff/status failed against {resolved}"
    raw = [x for x in committed.split("\0") if x] + _parse_porcelain_z(status)
    deduped = list(dict.fromkeys(_norm_rel(x) for x in raw if x))
    return deduped, resolved, ""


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
    if len(parts) < 2:
        return ()
    return parts[1:-1]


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
            base = norm.rsplit("/", 1)[-1]
            if base != "__init__.py":
                out.add(base)
        return
    for pattern in (_CMD_REL_PY_RE, _CMD_PYTHON_PY_RE):
        for match in pattern.finditer(s):
            tok = match.group(1).lstrip("./")
            if tok and not tok.endswith("__init__.py"):
                out.add(tok)
                base = tok.rsplit("/", 1)[-1]
                if base != "__init__.py":
                    out.add(base)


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


def extract_file_refs(path: Path, rel: str) -> tuple[list[str], list[str]]:
    """Return `(imported_module_names, cli_py_candidates)` parsed from `path`'s AST."""
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=rel)
    except (OSError, SyntaxError, ValueError):
        return [], []
    pkg = _package_parts(rel)
    imports: set[str] = set()
    cli_refs: set[str] = set()
    scan_cli = ".py" in src
    docs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_dotted_prefixes(imports, alias.name)
        elif isinstance(node, ast.ImportFrom):
            _extract_import_from(node, pkg, imports)
        elif isinstance(node, ast.Call):
            _extract_dynamic_import(node, imports)
        elif scan_cli:
            _scan_cli_node(node, docs, cli_refs)
    return sorted(imports), sorted(cli_refs)


def _cache_path(root: Path) -> Path:
    digest = hashlib.sha256(os.path.realpath(root).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"gl-py-graph-{os.getuid()}-{digest}.json"


def _load_cache(path: Path) -> dict[str, list[object]]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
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
) -> dict[str, tuple[list[str], list[str]]]:
    cpath = _cache_path(root)
    cached = _load_cache(cpath) if use_cache else {}
    parsed: dict[str, tuple[list[str], list[str]]] = {}
    new_cache: dict[str, list[object]] = dict(cached)
    dirty = False
    for rel in files:
        fpath = root / rel
        try:
            st = fpath.stat()
        except OSError:
            continue
        entry = cached.get(rel)
        if (
            isinstance(entry, list)
            and len(entry) == 4
            and entry[0] == st.st_mtime_ns
            and entry[1] == st.st_size
            and isinstance(entry[2], list)
            and isinstance(entry[3], list)
        ):
            parsed[rel] = (entry[2], entry[3])
            continue
        imps, clis = extract_file_refs(fpath, rel)
        parsed[rel] = (imps, clis)
        new_cache[rel] = [st.st_mtime_ns, st.st_size, imps, clis]
        dirty = True
    if use_cache and dirty:
        _save_cache(cpath, new_cache)
    return parsed


def build_reverse_graph(
    root: Path,
    *,
    tests_dir: Path | None = None,
    include_tests: bool = True,
    extra_paths: Iterable[str] = (),
    use_cache: bool = True,
) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str]]:
    """Return `(rev_imports, rev_cli, discovered_files)` across scripts/, app/*.py, and tests/."""
    r_res = root.resolve()
    tdir = (tests_dir or (r_res / "tests")).resolve()
    tests_prefix = (tdir.relative_to(r_res).as_posix() + "/") if tdir.is_relative_to(r_res) else "tests/"
    files = _discover_py_files(r_res, tests_dir=tdir, include_tests=include_tests)
    symbol_paths = list(dict.fromkeys([*files, *(p for p in extra_paths if p.endswith(".py"))]))
    mod_to_paths, cli_to_paths = _index_symbols(symbol_paths, tests_prefix)
    parsed = _parse_files_cached(r_res, files, use_cache=use_cache)

    rev_imports: dict[str, set[str]] = defaultdict(set)
    rev_cli: dict[str, set[str]] = defaultdict(set)
    for rel, (imps, clis) in parsed.items():
        for mod in imps:
            for target in mod_to_paths.get(mod, ()):
                if target != rel:
                    rev_imports[target].add(rel)
        if rel.startswith(tests_prefix):
            for cand in clis:
                for target in cli_to_paths.get(cand, ()):
                    if target != rel:
                        rev_cli[target].add(rel)
    return rev_imports, rev_cli, files


def direct_importers(root: Path, changed_py: Iterable[str], *, use_cache: bool = True) -> set[str]:
    """Return direct importers inside `scripts/` and `app/*.py` for `changed_py`."""
    changed_list = [_norm_rel(p) for p in changed_py if p.endswith(".py")]
    if not changed_list:
        return set()
    rev_imports, _, _ = build_reverse_graph(
        root,
        include_tests=False,
        extra_paths=changed_list,
        use_cache=use_cache,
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


def _walk_affected(
    seeds: list[str],
    existing_rel_set: set[str],
    rev_imports: dict[str, set[str]],
    rev_cli: dict[str, set[str]],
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
            if dep not in visited:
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
) -> AffectedSelection:
    """Select Python test suites affected by git changes, or signal a clean fallback to full suite."""
    r_res = root.resolve()
    tdir = (tests_dir or (r_res / "tests")).resolve()
    if not tdir.is_relative_to(r_res):
        return AffectedSelection({}, True, f"tests directory {tdir} is outside repo root", None, ())

    if changed is None:
        files, resolved_base, err = changed_files(r_res, base=base)
        if files is None:
            return AffectedSelection({}, True, f"cannot determine git diff ({err})", resolved_base, ())
    else:
        files = list(dict.fromkeys(_norm_rel(f) for f in changed if f))
        resolved_base = base

    triggers = [f for f in files if f in TEST_FALLBACK_FILES]
    if triggers:
        return AffectedSelection(
            {},
            True,
            f"shared runner/config file changed: {', '.join(triggers)}",
            resolved_base,
            tuple(files),
        )
    if not files:
        return AffectedSelection({}, False, "", resolved_base, ())

    existing_tests = {
        p.name: p.relative_to(r_res).as_posix()
        for p in sorted(tdir.glob("test_*.py"))
        if include_ui or not is_ui_suite(p.name)
    }
    py_changed = [f for f in files if f.endswith(".py")]
    if not py_changed:
        return AffectedSelection({}, False, "", resolved_base, tuple(files))

    rev_imports, rev_cli, _ = build_reverse_graph(
        r_res,
        tests_dir=tdir,
        include_tests=True,
        extra_paths=py_changed,
        use_cache=use_cache,
    )
    selected = _walk_affected(py_changed, set(existing_tests.values()), rev_imports, rev_cli)
    for rel, why in _named_counterparts(py_changed, existing_tests, tested_by or {}).items():
        selected.setdefault(rel, why)
    return AffectedSelection(dict(sorted(selected.items())), False, "", resolved_base, tuple(files))
