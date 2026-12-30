#!/usr/bin/env python3
"""Desktop Projects on this host: synced from the Mac app's Settings › Projects (`projects.json`) so the phone API can
group repositories by their desktop Project without leaking host paths.

  projects.py show                  this host's saved desktop projects as JSON
  projects.py set [--at TS] [JSON]  save [{id, name, repos, dirs, dir?}] from stdin (or argv) to $GREENLIGHT_HOME/projects.json
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag
from _gl import paths, repo_config, state_io

MAX_PROJECTS = 100
MAX_NAME = 80
MAX_NAME_CODEPOINTS = MAX_NAME * 12
MAX_REPOS = 500
MAX_REPO_LEN = 200
MAX_DIRS = 100
ID_RE = re.compile(r"^p\w{1,40}$")
POSIX_PATH_CHAR_RE = re.compile(r"[\w ./@+~(),#=%-]")
SLUG_RE = re.compile(r"[^a-z0-9_]+")
NML = "No Man's Land"

_CACHE_LOCK = threading.Lock()
_CACHE: tuple[tuple[str, int, int, int, int] | None, list[dict[str, Any]]] = (None, [])


def is_valid_posix_path(val: Any) -> bool:
    """Matches App.swift / InputValidation.swift isValidPosixPath (including macOS NFD combining marks)."""
    if not isinstance(val, str) or not val.startswith("/") or ".." in val:
        return False
    rest = val[1:]
    if not 1 <= len(rest) <= 300:
        return False
    return all(POSIX_PATH_CHAR_RE.fullmatch(ch) or unicodedata.category(ch) in ("Mn", "Mc") for ch in rest)


def _grapheme_len(s: str) -> int:
    """Approximate extended grapheme cluster count (matching Swift String.count for emoji/combining marks)."""
    count = 0
    after_zwj = False
    in_ri = False
    for ch in s:
        if ch == "\u200d":
            after_zwj = True
            in_ri = False
            continue
        code = ord(ch)
        if unicodedata.category(ch) in ("Mn", "Mc", "Me") or ch in ("\ufe0e", "\ufe0f") or 0x1F3FB <= code <= 0x1F3FF:
            continue
        if after_zwj:
            after_zwj = False
            in_ri = False
            continue
        if 0x1F1E6 <= code <= 0x1F1FF:
            if in_ri:
                in_ri = False
                continue
            in_ri = True
            count += 1
            continue
        in_ri = False
        count += 1
    return count


def _truncate_graphemes(s: str, limit: int = MAX_NAME) -> str:
    """Truncate `s` to at most `limit` grapheme clusters (and MAX_NAME_CODEPOINTS) without splitting clusters."""
    if len(s) <= limit:
        return s
    out: list[str] = []
    count = 0
    after_zwj = False
    in_ri = False
    for ch in s:
        if len(out) >= MAX_NAME_CODEPOINTS:
            break
        if ch == "\u200d":
            after_zwj = True
            in_ri = False
            out.append(ch)
            continue
        code = ord(ch)
        if unicodedata.category(ch) in ("Mn", "Mc", "Me") or ch in ("\ufe0e", "\ufe0f") or 0x1F3FB <= code <= 0x1F3FF:
            out.append(ch)
            continue
        if after_zwj:
            after_zwj = False
            in_ri = False
            out.append(ch)
            continue
        if 0x1F1E6 <= code <= 0x1F1FF and in_ri:
            in_ri = False
            out.append(ch)
            continue
        if count >= limit:
            break
        in_ri = 0x1F1E6 <= code <= 0x1F1FF
        count += 1
        out.append(ch)
    return "".join(out)


def _clean_entry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("each project must be a JSON object")
    pid = raw.get("id")
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid):
        raise ValueError("project id must match ^p\\w{1,40}$")
    name = raw.get("name")
    if name is None:
        name = ""
    if not isinstance(name, str) or len(name) > MAX_NAME_CODEPOINTS or _grapheme_len(name) > MAX_NAME:
        raise ValueError(f"project name must be a string up to {MAX_NAME} chars")
    repos = raw.get("repos")
    if not isinstance(repos, list) or len(repos) > MAX_REPOS or not all(isinstance(r, str) and len(r) <= MAX_REPO_LEN for r in repos):
        raise ValueError(f"project repos must be a list of up to {MAX_REPOS} strings")
    dirs = raw.get("dirs")
    if not isinstance(dirs, list) or len(dirs) > MAX_DIRS or not all(is_valid_posix_path(d) for d in dirs):
        raise ValueError(f"project dirs must be a list of up to {MAX_DIRS} POSIX paths")
    default_dir = raw.get("dir")
    if default_dir is not None and not is_valid_posix_path(default_dir):
        raise ValueError("project dir must be a valid POSIX path")
    out: dict[str, Any] = {"id": pid, "name": name, "repos": list(repos), "dirs": list(dirs)}
    if default_dir is not None:
        out["dir"] = default_dir
    return out


def clean(raw: Any) -> list[dict[str, Any]]:
    """Validate and normalize a desktop projects.json list."""
    if not isinstance(raw, list) or len(raw) > MAX_PROJECTS:
        raise ValueError(f"projects must be a JSON list of at most {MAX_PROJECTS} items")
    return [_clean_entry(p) for p in raw]


def _clean_at(val: Any, now: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, int | float) or not 0 <= val < 1e11:
        raise ValueError("at must be the time of the edit, in seconds")
    return min(float(val), time.time() if now is None else now)


def projects_file() -> Path:
    return paths.state_path("projects.json")


def _mac_support_file() -> Path | None:
    """Fallback to the Mac app's local projects.json only on macOS with default GREENLIGHT_HOME (never in tests)."""
    if sys.platform != "darwin" or os.environ.get("GREENLIGHT_HOME"):
        return None
    if paths.state_path() != Path.home() / ".greenlight":
        return None
    candidate = Path.home() / "Library" / "Application Support" / "Greenlight" / "projects.json"
    return candidate if candidate.is_file() else None


def _source_file() -> Path | None:
    primary = projects_file()
    if primary.is_file():
        return primary
    return _mac_support_file()


def _unwrap_doc(raw: Any) -> tuple[float, Any]:
    if isinstance(raw, dict) and "projects" in raw:
        raw_at = raw.get("at")
        ts = float(raw_at) if not isinstance(raw_at, bool) and isinstance(raw_at, int | float) and 0 <= raw_at < 1e11 else 0.0
        return ts, raw["projects"]
    return 0.0, raw


def _parse_lenient(raw: Any) -> list[dict[str, Any]]:
    _, items = _unwrap_doc(raw)
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items[:MAX_PROJECTS]:
        with contextlib.suppress(ValueError):
            out.append(_clean_entry(item))
    return out


def _copy_projects(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(p, repos=list(p["repos"]), dirs=list(p["dirs"])) for p in items]


def load() -> list[dict[str, Any]]:
    """Return this host's saved desktop projects, mtime-cached. Never raises on missing or malformed files."""
    global _CACHE  # noqa: PLW0603
    f = _source_file()
    if f is None:
        with _CACHE_LOCK:
            _CACHE = (None, [])
        return []
    try:
        st = f.stat()
    except OSError:
        with _CACHE_LOCK:
            _CACHE = (None, [])
        return []
    key = (str(f), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        if _CACHE[0] == key:
            return _copy_projects(_CACHE[1])
    try:
        text = f.read_text(encoding="utf-8")
    except OSError:
        with _CACHE_LOCK:
            if _CACHE[0] is not None and _CACHE[0][0] == str(f):
                return _copy_projects(_CACHE[1])
        return []
    except UnicodeDecodeError:
        parsed = []
    else:
        try:
            parsed = _parse_lenient(json.loads(text))
        except (ValueError, RecursionError):
            parsed = []
    with _CACHE_LOCK:
        _CACHE = (key, parsed)
    return _copy_projects(parsed)


def _read_existing_locked(f: Path) -> tuple[float, list[dict[str, Any]]]:
    try:
        text = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0.0, []
    except UnicodeDecodeError:
        return 0.0, []
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        return 0.0, []
    ts, _ = _unwrap_doc(raw)
    return ts, _parse_lenient(raw)


def save(raw: Any, *, at: float | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """Validate and atomically write desktop projects to $GREENLIGHT_HOME/projects.json.
    When `at` is given (either as a kwarg or in a `{"at": ts, "projects": [...]}` envelope),
    an edit older than or equal to what's already stored is ignored and the kept list is returned."""
    global _CACHE  # noqa: PLW0603
    if isinstance(raw, dict) and "projects" in raw:
        items = raw["projects"]
        if at is None and raw.get("at") is not None:
            at = raw["at"]
    else:
        items = raw
    stamp = _clean_at(at, now=now) if at is not None else None
    cleaned = clean(items)
    paths.ensure_home()
    f = projects_file()
    with state_io.file_lock(paths.state_path("projects.lock"), mode=0o600):
        if stamp is not None:
            old_at, old_items = _read_existing_locked(f)
            if old_at > 0 and stamp <= old_at:
                return old_items
            payload: Any = {"at": stamp, "projects": cleaned}
        else:
            payload = cleaned
        state_io.write_private_atomic(f, json.dumps(payload, separators=(",", ":")))
    with _CACHE_LOCK:
        _CACHE = (None, [])
    return cleaned


def _norm_dir(d: str) -> str:
    s = d.strip()
    return s.rstrip("/") if len(s) > 1 else s


def _under(path: str, directory: str) -> bool:
    p = _norm_dir(path)
    d = _norm_dir(directory)
    return bool(p and d) and (p == d or p.startswith(d + "/"))


def _repo_matches(candidate: str, repos: set[str]) -> bool:
    """Case-insensitive exact match, or bare-name tail match (matching window_scope.project_in)."""
    low = candidate.strip().lower()
    if not low:
        return False
    if low in repos:
        return True
    if "/" in low:
        tail = low.rsplit("/", 1)[-1]
        return any("/" not in r and r == tail for r in repos)
    return False


def _repo_cfg_name(path: str) -> str:
    """Read checked-in .greenlight/config.json or .greenlight.json project name for a main checkout, or ''."""
    if not path:
        return ""
    try:
        cfg = repo_config.resolved(path)
    except (OSError, ValueError):
        return ""
    raw = cfg.get("name") if isinstance(cfg, dict) else None
    return raw.strip()[:MAX_NAME] if isinstance(raw, str) else ""


def _main_trees(snap: dict[str, Any]) -> list[dict[str, Any]]:
    rows = snap.get("trees")
    if not isinstance(rows, list):
        return []
    return [w for w in rows if isinstance(w, dict) and w.get("main") is True]


def _seed_groups(saved: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for p in saved:
        name = _truncate_graphemes(str(p.get("name") or "").strip()) or "Project"
        repos = [r.strip() for r in (p.get("repos") or []) if isinstance(r, str) and r.strip()]
        dirs = [_norm_dir(d) for d in (p.get("dirs") or []) if isinstance(d, str) and d.strip()]
        groups.append({"id": str(p["id"]), "name": name, "repos": list(dict.fromkeys(repos)), "dirs": dirs})
    return groups


def _merge_repo_configs(groups: list[dict[str, Any]], mains: list[dict[str, Any]]) -> None:
    """Add checked-in .greenlight.json project names for repos not explicitly placed in projects.json."""
    saved_repos = {r.lower() for g in groups for r in g["repos"]}
    for w in mains:
        repo = str(w.get("project") or w.get("repo") or "").strip()
        if not repo or _repo_matches(repo, saved_repos):
            continue
        name = _repo_cfg_name(str(w.get("path") or ""))
        if not name or name.lower() == NML.lower():
            continue
        existing = next((g for g in groups if g["name"].lower() == name.lower()), None)
        if existing is not None:
            if repo not in existing["repos"]:
                existing["repos"].append(repo)
        else:
            slug = SLUG_RE.sub("_", name.lower()).strip("_") or "project"
            groups.append({"id": "p" + slug[:40], "name": name, "repos": [repo], "dirs": []})


def _attach_dir_repos(groups: list[dict[str, Any]], mains: list[dict[str, Any]]) -> None:
    """Claim main checkouts under a project's dirs when not explicitly assigned to another project."""
    claimed = {r.lower() for g in groups for r in g["repos"]}
    for g in groups:
        if not g["dirs"]:
            continue
        for w in mains:
            repo = str(w.get("project") or w.get("repo") or "").strip()
            path = str(w.get("path") or "").strip()
            if not repo or not path or _repo_matches(repo, claimed):
                continue
            if any(_under(path, d) for d in g["dirs"]):
                g["repos"].append(repo)
                claimed.add(repo.lower())


def _build_indexes(groups: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    exact: dict[str, dict[str, Any]] = {}
    bare: dict[str, dict[str, Any]] = {}
    for g in groups:
        for r in g["repos"]:
            low = r.lower()
            exact.setdefault(low, g)
            if "/" not in low:
                bare.setdefault(low, g)
    return exact, bare


def _owner_group(
    exact: dict[str, dict[str, Any]],
    bare: dict[str, dict[str, Any]],
    forge_proj: str,
    ade_repo: str,
) -> tuple[dict[str, Any] | None, bool]:
    """Find the desktop Project owning a board/merged row.
    Precedence: exact qualified forge_proj > exact ade_repo > bare tail match on forge_proj.
    Returns (owner_group, matched_via_qualified_org_repo)."""
    forge_low = forge_proj.lower()
    ade_low = ade_repo.lower()
    if forge_low and forge_low in exact:
        return exact[forge_low], "/" in forge_low
    if ade_low and ade_low in exact:
        return exact[ade_low], False
    if "/" in forge_low:
        tail = forge_low.rsplit("/", 1)[-1]
        if tail in bare:
            return bare[tail], False
    return None, False


def _enrich_from_snap(groups: list[dict[str, Any]], snap: dict[str, Any]) -> None:
    """Add resolved forge project paths and ADE repo names from pucks/merged rows to each owning Project."""
    exact, bare = _build_indexes(groups)
    for key in ("pucks", "merged"):
        rows = snap.get(key)
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            forge_proj = str(r.get("project") or "").strip()
            ade_repo = str(r.get("repo") or "").strip()
            owner, via_qualified = _owner_group(exact, bare, forge_proj, ade_repo)
            if owner is None or via_qualified:
                continue
            if forge_proj and forge_proj.lower() not in exact:
                owner["repos"].append(forge_proj)
                exact[forge_proj.lower()] = owner
            if ade_repo and ade_repo.lower() not in exact:
                owner["repos"].append(ade_repo)
                exact[ade_repo.lower()] = owner
                if "/" not in ade_repo:
                    bare.setdefault(ade_repo.lower(), owner)


def phone_groups(snap: dict[str, Any] | None = None, saved: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Phone-safe desktop Project groups [{id, name, repos}]. Host filesystem paths (`dirs`) never leave the host."""
    groups = _seed_groups(load() if saved is None else saved)
    if snap is not None:
        mains = _main_trees(snap)
        _merge_repo_configs(groups, mains)
        _attach_dir_repos(groups, mains)
        _enrich_from_snap(groups, snap)
    merged: list[dict[str, Any]] = []
    by_name: dict[str, tuple[dict[str, Any], set[str]]] = {}
    for g in groups:
        key = g["name"].lower()
        if key not in by_name:
            entry: dict[str, Any] = {"id": g["id"], "name": g["name"], "repos": []}
            by_name[key] = (entry, set())
            merged.append(entry)
        entry, seen = by_name[key]
        for r in g["repos"]:
            rl = r.lower()
            if rl not in seen:
                entry["repos"].append(r)
                seen.add(rl)
    for entry in merged:
        entry["repos"].sort(key=str.lower)
    return merged


def project_for_path(path: Any, saved: list[dict[str, Any]] | None = None) -> str:
    """Fallback desktop Project name for a workspace with no project/repo whose path sits under a Project's dirs."""
    if not isinstance(path, str) or not path.strip():
        return ""
    for g in _seed_groups(load() if saved is None else saved):
        if any(_under(path, d) for d in g["dirs"]):
            return str(g["name"])
    return ""


def _parse_set_args(argv: list[str]) -> tuple[float | None, str | None]:
    at_val: float | None = None
    rest = list(argv[1:])
    if len(rest) >= 2 and rest[0] == "--at":
        at_val = float(rest[1])
        rest = rest[2:]
    if len(rest) > 1:
        raise ValueError("usage: projects.py set [--at TS] [JSON]")
    return at_val, rest[0] if rest else None


def main(argv: list[str]) -> int:
    if argv == ["show"]:
        print(json.dumps(load()))
        return 0
    if argv and argv[0] == "set":
        try:
            at_val, inline = _parse_set_args(argv)
            raw_text = inline if inline is not None else sys.stdin.read()
            print(json.dumps(save(json.loads(raw_text), at=at_val)))
        except (ValueError, OSError, RecursionError, UnicodeDecodeError) as e:
            print(f"projects: {e}", file=sys.stderr)
            return 2
        return 0
    print(__doc__, file=sys.stderr)
    return 0 if argv in (["-h"], ["--help"]) else 2


if __name__ == "__main__":
    diag.install("projects")
    sys.exit(main(sys.argv[1:]))
