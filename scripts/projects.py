#!/usr/bin/env python3
"""Desktop Projects on this host: synced from the Mac app's Settings › Projects (`projects.json`) so the phone API can
group repositories by their desktop Project without leaking host paths.

  projects.py show          this host's saved desktop projects as JSON
  projects.py set [JSON]    save [{id, name, repos, dirs, dir?}] from stdin (or argv) to $GREENLIGHT_HOME/projects.json
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag
from _gl import paths, repo_config, state_io

MAX_PROJECTS = 100
MAX_NAME = 80
MAX_REPOS = 500
MAX_REPO_LEN = 200
MAX_DIRS = 100
ID_RE = re.compile(r"^p\w{1,40}$")
POSIX_PATH_RE = re.compile(r"^/[\w ./@+~(),#=%-]{1,300}$")
SLUG_RE = re.compile(r"[^a-z0-9_]+")
NML = "No Man's Land"

_CACHE: tuple[tuple[str, int, int, int] | None, list[dict[str, Any]]] = (None, [])


def is_valid_posix_path(val: Any) -> bool:
    """Matches App.swift / InputValidation.swift isValidPosixPath."""
    return isinstance(val, str) and bool(POSIX_PATH_RE.fullmatch(val)) and ".." not in val


def _clean_entry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("each project must be a JSON object")
    pid = raw.get("id")
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid):
        raise ValueError("project id must match ^p\\w{1,40}$")
    name = raw.get("name")
    if not isinstance(name, str) or len(name) > MAX_NAME:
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


def _parse_lenient(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:MAX_PROJECTS]:
        with contextlib.suppress(ValueError):
            out.append(_clean_entry(item))
    return out


def load() -> list[dict[str, Any]]:
    """Return this host's saved desktop projects, mtime-cached. Never raises on missing or malformed files."""
    global _CACHE  # noqa: PLW0603
    f = _source_file()
    if f is None:
        _CACHE = (None, [])
        return []
    try:
        st = f.stat()
    except OSError:
        _CACHE = (None, [])
        return []
    key = (str(f), st.st_ino, st.st_mtime_ns, st.st_size)
    if _CACHE[0] == key:
        return [dict(p, repos=list(p["repos"]), dirs=list(p["dirs"])) for p in _CACHE[1]]
    try:
        parsed = _parse_lenient(json.loads(f.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        parsed = []
    _CACHE = (key, parsed)
    return [dict(p, repos=list(p["repos"]), dirs=list(p["dirs"])) for p in parsed]


def save(raw: Any) -> list[dict[str, Any]]:
    """Validate and atomically write desktop projects to $GREENLIGHT_HOME/projects.json."""
    global _CACHE  # noqa: PLW0603
    cleaned = clean(raw)
    paths.ensure_home()
    f = projects_file()
    with open(paths.state_path("projects.lock"), "a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_io.write_private_atomic(f, json.dumps(cleaned, separators=(",", ":")))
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
    out: list[dict[str, Any]] = []
    for key in ("trees", "pucks"):
        rows = snap.get(key)
        if isinstance(rows, list):
            out.extend(w for w in rows if isinstance(w, dict) and w.get("main") is True)
    return out


def _seed_groups(saved: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for p in saved:
        name = str(p.get("name") or "").strip()[:MAX_NAME] or "Project"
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
        cfg = w.get("cfg")
        raw_name = cfg.get("name") if isinstance(cfg, dict) else None
        name = raw_name.strip()[:MAX_NAME] if isinstance(raw_name, str) else _repo_cfg_name(str(w.get("path") or ""))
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


def _owner_group(groups: list[dict[str, Any]], forge_proj: str, ade_repo: str, path: str) -> dict[str, Any] | None:
    """Find the desktop Project owning a board/merged row: exact repo match, then bare-name tail match, then dir match."""
    candidates = [c for c in (ade_repo, forge_proj) if c]
    for g in groups:
        low_repos = {r.lower() for r in g["repos"]}
        if any(c.lower() in low_repos for c in candidates):
            return g
    for g in groups:
        low_repos = {r.lower() for r in g["repos"]}
        if any(_repo_matches(c, low_repos) for c in candidates):
            return g
    if path:
        for g in groups:
            if any(_under(path, d) for d in g["dirs"]):
                return g
    return None


def _enrich_from_snap(groups: list[dict[str, Any]], snap: dict[str, Any]) -> None:
    """Add resolved forge project paths and ADE repo names from pucks/merged rows to each owning Project."""
    for key in ("pucks", "merged"):
        rows = snap.get(key)
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            forge_proj = str(r.get("project") or "").strip()
            ade_repo = str(r.get("repo") or "").strip()
            path = str(r.get("path") or "").strip()
            owner = _owner_group(groups, forge_proj, ade_repo, path)
            if owner is None:
                continue
            for val in (forge_proj, ade_repo):
                if val and val not in owner["repos"]:
                    owner["repos"].append(val)


def phone_groups(snap: dict[str, Any] | None = None, saved: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Phone-safe desktop Project groups [{id, name, repos}]. Host filesystem paths (`dirs`) never leave the host."""
    groups = _seed_groups(load() if saved is None else saved)
    if snap is not None:
        mains = _main_trees(snap)
        _merge_repo_configs(groups, mains)
        _attach_dir_repos(groups, mains)
        _enrich_from_snap(groups, snap)
    merged: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for g in groups:
        key = g["name"].lower()
        if key in by_name:
            seen = {r.lower() for r in by_name[key]["repos"]}
            for r in g["repos"]:
                if r.lower() not in seen:
                    by_name[key]["repos"].append(r)
                    seen.add(r.lower())
        else:
            entry = {"id": g["id"], "name": g["name"], "repos": sorted(dict.fromkeys(g["repos"]), key=str.lower)}
            by_name[key] = entry
            merged.append(entry)
    for entry in merged:
        entry["repos"] = sorted(dict.fromkeys(entry["repos"]), key=str.lower)
    return merged


def project_for_path(path: Any, saved: list[dict[str, Any]] | None = None) -> str:
    """Fallback desktop Project name for a workspace with no project/repo whose path sits under a Project's dirs."""
    if not isinstance(path, str) or not path.strip():
        return ""
    for g in _seed_groups(load() if saved is None else saved):
        if any(_under(path, d) for d in g["dirs"]):
            return str(g["name"])
    return ""


def main(argv: list[str]) -> int:
    if argv == ["show"]:
        print(json.dumps(load()))
        return 0
    if argv and argv[0] == "set" and len(argv) <= 2:
        raw_text = argv[1] if len(argv) == 2 else sys.stdin.read()
        try:
            print(json.dumps(save(json.loads(raw_text))))
        except (ValueError, OSError) as e:
            print(f"projects: {e}", file=sys.stderr)
            return 2
        return 0
    print(__doc__, file=sys.stderr)
    return 0 if argv in (["-h"], ["--help"]) else 2


if __name__ == "__main__":
    diag.install("projects")
    sys.exit(main(sys.argv[1:]))
