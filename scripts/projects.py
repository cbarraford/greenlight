#!/usr/bin/env python3
"""Desktop Projects on this host: synced from the Mac app's Settings › Projects (`projects.json`) so the phone API can
group repositories by their desktop Project without leaking host paths.

  projects.py show                  this host's saved desktop projects as JSON
  projects.py set [--at TS] [JSON]  save [{id, name, repos, dirs, dir?}] from stdin (or argv) to $GREENLIGHT_HOME/projects.json
"""
from __future__ import annotations

import bisect
import contextlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from collections.abc import Iterator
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
_POSIX_PATH_EXTRA = frozenset(" ./@+~(),#=%'&[]-\u200c\u200d")
SLUG_RE = re.compile(r"[^a-z0-9_]+")
NML = "No Man's Land"

_CACHE_LOCK = threading.Lock()
_CACHE: tuple[tuple[str, int, int, int, int] | None, list[dict[str, Any]]] = (None, [])


def is_valid_posix_path(val: Any) -> bool:
    """Matches App.swift / InputValidation.swift isValidPosixPath (including macOS NFD marks and POSIX path chars)."""
    if not isinstance(val, str) or not val.startswith("/") or ".." in val.split("/"):
        return False
    rest = val[1:]
    if not 1 <= len(rest) <= 300:
        return False
    for ch in rest:
        if ch in _POSIX_PATH_EXTRA:
            continue
        cat = unicodedata.category(ch)
        if cat[0] not in ("L", "M", "N") and cat != "Pc":
            return False
    return True


# Unicode Extended_Pictographic ranges (UAX #29 GB11) for exact ZWJ emoji parity with Swift String.count.
_EXT_PICT_STARTS: tuple[int, ...] = (
    0xA9, 0xAE, 0x203C, 0x2049, 0x2122, 0x2139, 0x2194, 0x21A9, 0x231A, 0x2328, 0x23CF, 0x23E9, 0x23F8, 0x24C2,
    0x25AA, 0x25B6, 0x25C0, 0x25FB, 0x2600, 0x260E, 0x2611, 0x2614, 0x2618, 0x261D, 0x2620, 0x2622, 0x2626, 0x262A,
    0x262E, 0x2638, 0x2640, 0x2642, 0x2648, 0x265F, 0x2663, 0x2665, 0x2668, 0x267B, 0x267E, 0x2692, 0x2699, 0x269B,
    0x26A0, 0x26A7, 0x26AA, 0x26B0, 0x26BD, 0x26C4, 0x26C8, 0x26CE, 0x26D1, 0x26D3, 0x26E9, 0x26F0, 0x26F7, 0x26FD,
    0x2702, 0x2705, 0x2708, 0x270F, 0x2712, 0x2714, 0x2716, 0x271D, 0x2721, 0x2728, 0x2733, 0x2744, 0x2747, 0x274C,
    0x274E, 0x2753, 0x2757, 0x2763, 0x2795, 0x27A1, 0x27B0, 0x27BF, 0x2934, 0x2B05, 0x2B1B, 0x2B50, 0x2B55, 0x3030,
    0x303D, 0x3297, 0x3299, 0x1F004, 0x1F02C, 0x1F094, 0x1F0AF, 0x1F0C0, 0x1F0CF, 0x1F0F6, 0x1F170, 0x1F17E, 0x1F18E,
    0x1F191, 0x1F1AE, 0x1F201, 0x1F21A, 0x1F22F, 0x1F232, 0x1F23C, 0x1F249, 0x1F266, 0x1F324, 0x1F396, 0x1F399,
    0x1F39E, 0x1F3F3, 0x1F3F7, 0x1F400, 0x1F4FF, 0x1F549, 0x1F550, 0x1F56F, 0x1F573, 0x1F587, 0x1F58A, 0x1F590,
    0x1F595, 0x1F5A4, 0x1F5A8, 0x1F5B1, 0x1F5BC, 0x1F5C2, 0x1F5D1, 0x1F5DC, 0x1F5E1, 0x1F5E3, 0x1F5E8, 0x1F5EF,
    0x1F5F3, 0x1F5FA, 0x1F680, 0x1F6CB, 0x1F6D5, 0x1F6E9, 0x1F6EB, 0x1F6F3, 0x1F7DA, 0x1F80C, 0x1F848, 0x1F85A,
    0x1F888, 0x1F8AE, 0x1F8BC, 0x1F8C2, 0x1F8D9, 0x1F90C, 0x1F93C, 0x1F947, 0x1FA58, 0x1FA6E, 0x1FC00,
)
_EXT_PICT_ENDS: tuple[int, ...] = (
    0xA9, 0xAE, 0x203C, 0x2049, 0x2122, 0x2139, 0x2199, 0x21AA, 0x231B, 0x2328, 0x23CF, 0x23F3, 0x23FA, 0x24C2,
    0x25AB, 0x25B6, 0x25C0, 0x25FE, 0x2604, 0x260E, 0x2611, 0x2615, 0x2618, 0x261D, 0x2620, 0x2623, 0x2626, 0x262A,
    0x262F, 0x263A, 0x2640, 0x2642, 0x2653, 0x2660, 0x2663, 0x2666, 0x2668, 0x267B, 0x267F, 0x2697, 0x2699, 0x269C,
    0x26A1, 0x26A7, 0x26AB, 0x26B1, 0x26BE, 0x26C5, 0x26C8, 0x26CF, 0x26D1, 0x26D4, 0x26EA, 0x26F5, 0x26FA, 0x26FD,
    0x2702, 0x2705, 0x270D, 0x270F, 0x2712, 0x2714, 0x2716, 0x271D, 0x2721, 0x2728, 0x2734, 0x2744, 0x2747, 0x274C,
    0x274E, 0x2755, 0x2757, 0x2764, 0x2797, 0x27A1, 0x27B0, 0x27BF, 0x2935, 0x2B07, 0x2B1C, 0x2B50, 0x2B55, 0x3030,
    0x303D, 0x3297, 0x3299, 0x1F004, 0x1F02F, 0x1F09F, 0x1F0B0, 0x1F0C0, 0x1F0D0, 0x1F0FF, 0x1F171, 0x1F17F, 0x1F18E,
    0x1F19A, 0x1F1E5, 0x1F20F, 0x1F21A, 0x1F22F, 0x1F23A, 0x1F23F, 0x1F25F, 0x1F321, 0x1F393, 0x1F397, 0x1F39B,
    0x1F3F0, 0x1F3F5, 0x1F3FA, 0x1F4FD, 0x1F53D, 0x1F54E, 0x1F567, 0x1F570, 0x1F57A, 0x1F587, 0x1F58D, 0x1F590,
    0x1F596, 0x1F5A5, 0x1F5A8, 0x1F5B2, 0x1F5BC, 0x1F5C4, 0x1F5D3, 0x1F5DE, 0x1F5E1, 0x1F5E3, 0x1F5E8, 0x1F5EF,
    0x1F5F3, 0x1F64F, 0x1F6C5, 0x1F6D2, 0x1F6E5, 0x1F6E9, 0x1F6F0, 0x1F6FF, 0x1F7FF, 0x1F80F, 0x1F84F, 0x1F85F,
    0x1F88F, 0x1F8AF, 0x1F8BF, 0x1F8CF, 0x1F8FF, 0x1F93A, 0x1F945, 0x1F9FF, 0x1FA5F, 0x1FAFF, 0x1FFFD,
)


# Unicode Grapheme_Cluster_Break=Prepend (UAX #29 GB9b, Unicode 15.1/16.0) for parity with Swift String.count.
_PREPEND: frozenset[int] = frozenset((
    0x0600, 0x0601, 0x0602, 0x0603, 0x0604, 0x0605, 0x06DD, 0x070F, 0x0890, 0x0891, 0x08E2, 0x0D4E, 0x110BD, 0x110CD,
    0x111C2, 0x111C3, 0x113D1, 0x1193F, 0x11941, 0x11A3A, 0x11A84, 0x11A85, 0x11A86, 0x11A87, 0x11A88, 0x11A89, 0x11D46,
    0x11F02,
))
_INCB_LINKERS: frozenset[int] = frozenset((0x094D, 0x09CD, 0x0ACD, 0x0B4D, 0x0C4D, 0x0D4D))
_MC_EXTEND: frozenset[int] = frozenset((
    0x09BE, 0x09D7, 0x0B3E, 0x0B57, 0x0BBE, 0x0BD7, 0x0CC0, 0x0CC2, 0x0CC7, 0x0CC8, 0x0CCA, 0x0CCB, 0x0CD5, 0x0CD6,
    0x0D3E, 0x0D57, 0x0DCF, 0x0DDF, 0x1715, 0x1734, 0x1B35, 0x1B3B, 0x1B3D, 0x1B43, 0x1B44, 0x1BAA, 0x1BF2, 0x1BF3,
    0x302E, 0x302F, 0xA953, 0xA9C0, 0xFF9E, 0xFF9F,
))
_EXTRA_SPACING_MARKS: frozenset[int] = frozenset((0x0E33, 0x0EB3))
_INCB_CONS_STARTS: tuple[int, ...] = (
    0x0915, 0x0958, 0x0978, 0x0995, 0x09AA, 0x09B2, 0x09B6, 0x09DC, 0x09DF, 0x09F0, 0x0A95, 0x0AAA, 0x0AB2,
    0x0AB5, 0x0AF9, 0x0B15, 0x0B2A, 0x0B32, 0x0B35, 0x0B5C, 0x0B5F, 0x0B71, 0x0C15, 0x0C2A, 0x0C58, 0x0D15,
)
_INCB_CONS_ENDS: tuple[int, ...] = (
    0x0939, 0x095F, 0x097F, 0x09A8, 0x09B0, 0x09B2, 0x09B9, 0x09DD, 0x09DF, 0x09F1, 0x0AA8, 0x0AB0, 0x0AB3,
    0x0AB9, 0x0AF9, 0x0B28, 0x0B30, 0x0B33, 0x0B39, 0x0B5D, 0x0B5F, 0x0B71, 0x0C28, 0x0C39, 0x0C5A, 0x0D3A,
)


def _in_ranges(cp: int, starts: tuple[int, ...], ends: tuple[int, ...]) -> bool:
    idx = bisect.bisect_right(starts, cp) - 1
    return idx >= 0 and cp <= ends[idx]


def _hangul_class(cp: int) -> str | None:
    if 0xAC00 <= cp <= 0xD7A3:
        return "LV" if (cp - 0xAC00) % 28 == 0 else "LVT"
    if 0x1100 <= cp <= 0x115F or 0xA960 <= cp <= 0xA97C:
        return "L"
    if 0x1160 <= cp <= 0x11A7 or 0xD7B0 <= cp <= 0xD7C6:
        return "V"
    if 0x11A8 <= cp <= 0x11FF or 0xD7CB <= cp <= 0xD7FB:
        return "T"
    return None


def _is_extend(cp: int, cat: str) -> bool:
    return (
        cat in ("Mn", "Me")
        or cp in _MC_EXTEND
        or 0xFE00 <= cp <= 0xFE0F
        or 0xE0100 <= cp <= 0xE01EF
        or 0x1F3FB <= cp <= 0x1F3FF
        or 0xE0020 <= cp <= 0xE007F
    )


def _grapheme_class(ch: str) -> str:
    if ch in ("\r", "\n", "\u200c", "\u200d"):
        return {"\r": "CR", "\n": "LF", "\u200c": "ZWNJ", "\u200d": "ZWJ"}[ch]
    cp = ord(ch)
    if 0x1F1E6 <= cp <= 0x1F1FF:
        return "RI"
    hangul = _hangul_class(cp)
    if hangul is not None:
        return hangul
    if cp in _PREPEND:
        return "Prepend"
    if cp in _INCB_LINKERS:
        return "InCB_Linker"
    cat = unicodedata.category(ch)
    if _is_extend(cp, cat):
        return "Extend"
    if cat == "Mc" or cp in _EXTRA_SPACING_MARKS:
        return "SpacingMark"
    if _in_ranges(cp, _INCB_CONS_STARTS, _INCB_CONS_ENDS):
        return "InCB_Consonant"
    if _in_ranges(cp, _EXT_PICT_STARTS, _EXT_PICT_ENDS):
        return "ExtPict"
    return "Control" if cat in ("Cc", "Cf", "Zl", "Zp") else "Other"


def _grapheme_breaks(prev: str, curr: str, ri_odd: bool, ep_zwj: bool, incb_ready: bool) -> bool:
    if prev == "CR" and curr == "LF":
        return False
    if prev in ("CR", "LF", "Control") or curr in ("CR", "LF", "Control"):
        return True
    if prev == "L" and curr in ("L", "V", "LV", "LVT"):
        return False
    if prev in ("LV", "V") and curr in ("V", "T"):
        return False
    if prev in ("LVT", "T") and curr == "T":
        return False
    if curr in ("Extend", "SpacingMark", "InCB_Linker", "ZWJ", "ZWNJ"):
        return False
    if prev == "Prepend":
        return False
    if incb_ready and curr == "InCB_Consonant":
        return False
    if ep_zwj and curr == "ExtPict":
        return False
    return not (curr == "RI" and ri_odd)


def _next_ep_state(ep_state: int, curr: str) -> int:
    if curr == "ExtPict":
        return 1
    if curr in ("Extend", "InCB_Linker", "ZWNJ") and ep_state == 1:
        return 1
    if curr == "ZWJ" and ep_state == 1:
        return 2
    return 0


def _next_incb_state(incb_state: int, curr: str) -> int:
    if curr == "InCB_Consonant":
        return 1
    if curr == "InCB_Linker" and incb_state in (1, 2):
        return 2
    if curr in ("Extend", "ZWJ") and incb_state in (1, 2):
        return incb_state
    return 0


def _iter_graphemes(s: str) -> Iterator[str]:
    """Yield approximate UAX #29 extended grapheme clusters (matching Swift String.count)."""
    if not s:
        return
    start = 0
    prev = _grapheme_class(s[0])
    ri_odd = prev == "RI"
    ep_state = _next_ep_state(0, prev)
    incb_state = _next_incb_state(0, prev)
    for i in range(1, len(s)):
        curr = _grapheme_class(s[i])
        if _grapheme_breaks(prev, curr, ri_odd, ep_state == 2, incb_state == 2):
            yield s[start:i]
            start = i
            ri_odd = curr == "RI"
            ep_state = _next_ep_state(0, curr)
            incb_state = _next_incb_state(0, curr)
        else:
            ri_odd = curr == "RI" and not ri_odd
            ep_state = _next_ep_state(ep_state, curr)
            incb_state = _next_incb_state(incb_state, curr)
        prev = curr
    yield s[start:]


def _grapheme_len(s: str) -> int:
    """Approximate extended grapheme cluster count (matching Swift String.count for Hangul Jamo/emoji/combining marks)."""
    return sum(1 for _ in _iter_graphemes(s))


def _truncate_graphemes(s: str, limit: int = MAX_NAME) -> str:
    """Truncate `s` to at most `limit` grapheme clusters (and MAX_NAME_CODEPOINTS) without splitting clusters."""
    if len(s) <= limit:
        return s
    out: list[str] = []
    total_cp = 0
    for cluster in _iter_graphemes(s):
        if len(out) >= limit or total_cp + len(cluster) > MAX_NAME_CODEPOINTS:
            break
        out.append(cluster)
        total_cp += len(cluster)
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
    return _truncate_graphemes(raw.strip()) if isinstance(raw, str) else ""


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
