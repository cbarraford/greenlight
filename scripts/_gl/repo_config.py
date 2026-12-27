"""A repo's checked-in Greenlight defaults (`.greenlight/config.json`), and your own settings over them.

A repo may commit `.greenlight/config.json` (next to `.greenlight/lifecycle.md`): defaults every developer of the repo
starts from. The legacy `.greenlight.json` still counts, beneath it, key by key. Nothing in either file is more than a
default: what you set wins. Precedence, lowest to highest:

  built-in  <  repo `.greenlight.json`  <  repo `.greenlight/config.json`  <  your `~/.greenlight/config.json` (only the
  keys you set)  <  your per-repo override `$GREENLIGHT_HOME/repos/<org>__<repo>.json` (and `by-host/<host>__<org>__<repo>.json`
  for hooks/host-specific overrides)  <  env (GREENLIGHT_IOS_HOST, …)

Files are read from the repo's main checkout (web/ios/macos also from the worktree, above the main checkout's), never
through a symlink, never past CAP. The sections in GATED steer or run agents (prompts, the lifecycle's automerge and
approval knobs, Auto-run), so trust.py hashes them with the playbook and callers use them only once you approved it;
this module only reads, validates and layers. Stdlib-only leaf module (Tier 0): must not import any top-level
`scripts/*.py` module.
"""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any

from . import paths, state_io

FILE = ".greenlight/config.json"
LEGACY = ".greenlight.json"
CAP = 16 * 1024  # bytes, each file
MAX_DEPTH = 16  # max JSON nesting depth (guards against RecursionError DoS in small files)
OVERRIDES = "repos"  # $GREENLIGHT_HOME/repos/<stem>.json
HOST_DIR = "by-host"  # $GREENLIGHT_HOME/repos/by-host/<host>__<org>__<repo>.json (disjoint namespace from flat stems)
CASELESS_HOSTS = ("github.com", "gitlab.com", "ssh.github.com", "altssh.gitlab.com")  # org/repo is the same project in any case there
DEFAULT_DOC = ".greenlight/lifecycle.md"

THEMES: tuple[str, ...] = ("forest", "night", "phosphor")
MODES: tuple[str, ...] = ("light", "dark")
COLOR_KEYS: tuple[str, ...] = (
    "canvas", "chrome", "chrome_fg", "surface", "fg", "muted", "accent", "needs", "your_move", "working", "crashed",
)
HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}")
MERGE_METHODS: tuple[str, ...] = ("merge", "squash", "rebase")
HOST_MODES: tuple[str, ...] = ("server", "mac", "auto")
KIND_RE = re.compile(r"[\w-]{1,64}")
DOC_RE = re.compile(r"\.greenlight/[\w.-][\w./-]{0,199}\.md")
STEM_RE = re.compile(r"[\w.-]{1,200}")
GATED: tuple[str, ...] = ("lifecycle", "prompts", "automation")
HOOKS: tuple[str, ...] = ("setup", "teardown")
TRUST_GATED: tuple[str, ...] = (*GATED, *HOOKS)
PROMPT_CAP = 8192  # characters, one prompt
# Matches prompt_store.AUTO: kind -> max(1, len(gates)) (pinned by test_repo_config.py).
_AUTORUN_MAX_GATE: dict[str, int] = {"ci": 2, "conflicts": 2, "threads": 3, "verify": 2, "review": 2, "merge": 1}
_MANAGED_PROMPTS: tuple[str, ...] = ("review", "verify", "threads", "ci", "conflicts")

_NONE = type(None)
# Top-level keys and the types each accepts. web/ios/macos/look keep their own inner keys (their readers own them).
SCHEMA: dict[str, tuple[type[Any], ...]] = {
    "name": (str,),
    "look": (dict,),
    "host": (str,),
    "hosts": (list, dict),
    "setup": (str,),
    "teardown": (str,),
    "commands": (list,),
    "web": (dict,),
    "ios": (dict,),
    "macos": (dict,),
    "appearance": (dict,),
    "lifecycle": (dict,),
    "prompts": (dict,),
    "automation": (dict,),
}
LIFECYCLE_SCHEMA: dict[str, tuple[type[Any], ...]] = {
    "doc": (str,),
    "merge_method": (str,),
    "review_bot": (str, _NONE),
    "auto_ready": (bool,),
    "auto_merge": (bool,),
    "auto_stack": (bool,),
    "human_approval": (bool,),
    "host": (str,),
}
AUTOMATION_SCHEMA: dict[str, tuple[type[Any], ...]] = {"autorun": (dict,)}
APPEARANCE_SCHEMA: dict[str, tuple[type[Any], ...]] = {"theme": (str,), "colors": (dict,)}
ENUMS: dict[str, tuple[str, ...]] = {
    "lifecycle.merge_method": MERGE_METHODS,
    "lifecycle.host": HOST_MODES,
    "appearance.theme": THEMES,
}
# Built-in values (what applies when no layer sets one): greenlight's own defaults.
BUILTIN: dict[str, Any] = {
    "lifecycle.doc": DEFAULT_DOC,
    "lifecycle.merge_method": "merge",
    "lifecycle.review_bot": None,
    "lifecycle.auto_ready": False,
    "lifecycle.auto_merge": False,
    "lifecycle.auto_stack": False,
    "lifecycle.human_approval": True,
    "lifecycle.host": "server",
    "appearance.theme": "forest",
}
# A lifecycle knob → the global config.json key that is the same setting for every repo.
GLOBAL_KEYS: dict[str, str] = {
    "lifecycle.merge_method": "merge_method",
    "lifecycle.review_bot": "review_bot",
    "lifecycle.auto_ready": "auto_ready",
    "lifecycle.auto_merge": "auto_merge",
    "lifecycle.auto_stack": "auto_stack",
    "lifecycle.human_approval": "require_human_approval",
    "web": "web",
    "ios": "ios",
    "macos": "macos",
}
# Keys you change elsewhere in Settings: the override file doesn't take them.
MANAGED: dict[str, str] = {
    "lifecycle.doc": "the Lifecycle tab",
    "lifecycle.host": "Run agents on",
    "automation.autorun": "the Auto-run tab",
    **{f"prompts.{k}": "the Prompts tab" for k in _MANAGED_PROMPTS},
}

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, Any], tuple[str, ...]]] = {}
_CACHE_MAX = 512


def _type_ok(val: Any, expected: tuple[type[Any], ...]) -> bool:
    if isinstance(val, bool):
        return bool in expected
    return isinstance(val, expected)


def _type_name(expected: tuple[type[Any], ...]) -> str:
    return " | ".join("null" if t is _NONE else {"str": "string", "dict": "object", "list": "array"}.get(t.__name__, t.__name__)
                      for t in expected)


def _keys(obj: dict[str, Any], schema: dict[str, tuple[type[Any], ...]], where: str, warn: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in obj.items():
        exp = schema.get(k) if isinstance(k, str) else None
        if exp is None:
            warn.append(f"{where}{k}: unknown key")
        elif not _type_ok(v, exp):
            warn.append(f"{where}{k}: expected {_type_name(exp)}, got {type(v).__name__}")
        else:
            out[k] = v
    return out


def _enum(sec: dict[str, Any], key: str, choices: tuple[str, ...], where: str, warn: list[str]) -> None:
    if key in sec and sec[key] not in choices:
        warn.append(f"{where}{key}: expected one of {', '.join(choices)}, got {sec[key]!r}")
        del sec[key]


def _colors(raw: dict[str, Any], warn: list[str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for mode, cols in raw.items():
        if mode not in MODES:
            warn.append(f"appearance.colors.{mode}: unknown key (light or dark)")
            continue
        if not isinstance(cols, dict):
            warn.append(f"appearance.colors.{mode}: expected object, got {type(cols).__name__}")
            continue
        for k, v in cols.items():
            if k not in COLOR_KEYS:
                warn.append(f"appearance.colors.{mode}.{k}: unknown key")
            elif not (isinstance(v, str) and HEX_RE.fullmatch(v)):
                warn.append(f"appearance.colors.{mode}.{k}: expected #RRGGBB")
            else:
                out.setdefault(mode, {})[k] = v.upper()
    return out


def _appearance(raw: dict[str, Any], warn: list[str]) -> dict[str, Any]:
    sec = _keys(raw, APPEARANCE_SCHEMA, "appearance.", warn)
    _enum(sec, "theme", THEMES, "appearance.", warn)
    if "colors" in sec:
        sec["colors"] = _colors(sec["colors"], warn)
    return sec


def _lifecycle(raw: dict[str, Any], warn: list[str]) -> dict[str, Any]:
    sec = _keys(raw, LIFECYCLE_SCHEMA, "lifecycle.", warn)
    _enum(sec, "merge_method", MERGE_METHODS, "lifecycle.", warn)
    _enum(sec, "host", HOST_MODES, "lifecycle.", warn)
    if "doc" in sec and (not DOC_RE.fullmatch(sec["doc"]) or ".." in sec["doc"].split("/")):
        warn.append("lifecycle.doc: expected a .md path under .greenlight/")
        del sec["doc"]
    if isinstance(sec.get("review_bot"), str) and not re.fullmatch(r"[\w.@-]{0,100}", sec["review_bot"]):
        warn.append("lifecycle.review_bot: expected a username")
        del sec["review_bot"]
    return sec


def too_deep(obj: Any, limit: int = MAX_DEPTH) -> bool:
    """Iterative nesting-depth check so tiny deeply-nested JSON can never trigger RecursionError."""
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        cur, depth = stack.pop()
        if isinstance(cur, dict):
            if depth >= limit:
                return True
            stack.extend((v, depth + 1) for v in cur.values() if isinstance(v, dict | list))
        elif isinstance(cur, list):
            if depth >= limit:
                return True
            stack.extend((v, depth + 1) for v in cur if isinstance(v, dict | list))
    return False


def _prompts(raw: dict[str, Any], warn: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not (isinstance(k, str) and KIND_RE.fullmatch(k)):
            warn.append(f"prompts.{k}: a prompt's name is letters, digits, _ and - only")
        elif not isinstance(v, str):
            warn.append(f"prompts.{k}: expected string, got {type(v).__name__}")
        elif len(v) > PROMPT_CAP:
            warn.append(f"prompts.{k}: over {PROMPT_CAP} characters")
        elif not v.strip():
            warn.append(f"prompts.{k}: cannot be blank")
        else:
            out[k] = v
    return out


def _automation(raw: dict[str, Any], warn: list[str]) -> dict[str, Any]:
    sec = _keys(raw, AUTOMATION_SCHEMA, "automation.", warn)
    if "autorun" in sec:
        gates = {k: g for k, g in sec["autorun"].items()
                 if isinstance(k, str) and k in _AUTORUN_MAX_GATE
                 and isinstance(g, int) and not isinstance(g, bool) and 0 <= g < _AUTORUN_MAX_GATE[k]}
        if len(gates) != len(sec["autorun"]):
            warn.append("automation.autorun: expected {kind: gate number}")
        sec["autorun"] = gates
    return sec


def _commands(raw: list[Any], warn: list[str]) -> list[dict[str, Any]]:
    ok = [c for c in raw if isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("run"), str)
          and ("agent" not in c or isinstance(c["agent"], bool))]
    if len(ok) != len(raw):
        warn.append("commands: each entry is {\"name\": string, \"run\": string, \"agent\"?: bool}")
    return ok


_SECTIONS = {"appearance": _appearance, "lifecycle": _lifecycle, "prompts": _prompts, "automation": _automation}


def validate_repo_config(cfg: Any) -> tuple[dict[str, Any], list[str]]:
    """(the valid part of cfg, warnings): unknown keys, wrong types and bad values are dropped and named."""
    if not isinstance(cfg, dict):
        return {}, [f"expected a JSON object, got {type(cfg).__name__}"]
    if too_deep(cfg):
        return {}, [f"nested more than {MAX_DEPTH} levels deep"]
    warn: list[str] = []
    out = _keys(cfg, SCHEMA, "", warn)
    for k, fn in _SECTIONS.items():
        if k in out:
            out[k] = fn(out[k], warn)
    if "commands" in out:
        out["commands"] = _commands(out["commands"], warn)
    return out, warn


def merge(base: Any, over: Any) -> Any:
    """over on top of base, key by key for objects (recursively); anything else is replaced."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = merge(base[k], v) if k in base else copy.deepcopy(v)
        return out
    return copy.deepcopy(over)


def look_pair(look: Any) -> dict[str, Any]:
    """A look as its pair of halves, {dark, light}: a flat one (older files) is the dark half, as terminal.html reads it."""
    if not isinstance(look, dict) or not look:
        return {}
    return dict(look) if any(isinstance(look.get(m), dict) for m in MODES) else {"dark": dict(look)}


def _layer(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """merge() for whole config files: a flat look and a paired one meet as pairs, or the flat one's colors would be lost."""
    a, b = base.get("look"), over.get("look")
    if a and b:
        base, over = {**base, "look": look_pair(a)}, {**over, "look": look_pair(b)}
    out: dict[str, Any] = merge(base, over)
    return out


# ---- reading files

def _sig(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def check_root_path(p: Path, root: str | Path) -> str | None:
    """Return an error reason if p (or a parent dir under root) is a symlink or escapes root."""
    root_p = Path(root)
    if os.path.islink(p):
        return f"{p.name}: a symlink, not read"
    if not os.path.realpath(p).startswith(os.path.realpath(root_p).rstrip("/") + "/"):
        return f"{p.name}: outside the checkout, not read"
    try:
        rel_parts = p.relative_to(root_p).parts
    except ValueError:
        return None
    cur = root_p
    for part in rel_parts[:-1]:
        cur = cur / part
        if os.path.islink(cur):
            return f"{p.name}: a symlink, not read"
    return None


def open_regular_bytes(p: Path, cap: int) -> tuple[os.stat_result | None, bytes | None, str | None]:
    """Open p without following a final symlink or blocking on a FIFO, verify regular file and cap via fstat."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(p, flags)
    except OSError as e:
        if e.errno == errno.ENOENT:
            return None, None, None
        if e.errno == errno.ELOOP:
            return None, None, f"{p.name}: a symlink, not read"
        if e.errno in (errno.EISDIR, errno.ENXIO):
            return None, None, f"{p.name}: not a file"
        return None, None, f"{p.name}: could not read"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, None, f"{p.name}: not a file"
        if st.st_size > cap:
            return None, None, f"{p.name}: over {cap // 1024} KB, not read"
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(cap + 1)
    except OSError:
        return None, None, f"{p.name}: could not read"
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > cap:
        return None, None, f"{p.name}: over {cap // 1024} KB, not read"
    return st, data, None


def read_file(f: str | Path, root: str | Path | None = None) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """(valid object or None when missing/refused, warnings). Refuses a symlink, one under root reached through a
    symlinked folder, a non-file, one over CAP, bad JSON, or overly deep nesting."""
    p = Path(f)
    if not os.path.lexists(p):
        return None, ()
    if root is not None and (err := check_root_path(p, root)):
        return None, (err,)
    try:
        lst = os.lstat(p)
    except OSError:
        return None, ()
    if stat.S_ISLNK(lst.st_mode):
        return None, (f"{p.name}: a symlink, not read",)
    key = str(p)
    with _LOCK:
        hit = _CACHE.get(key)
    if hit and hit[0] == _sig(lst):
        return copy.deepcopy(hit[1]), hit[2]
    st, data, err = open_regular_bytes(p, CAP)
    if err:
        return None, (err,)
    if st is None or data is None:
        return None, ()
    try:
        raw = json.loads(data)
    except RecursionError:
        return None, (f"{p.name}: too deeply nested",)
    except ValueError:
        return None, (f"{p.name}: not valid JSON",)
    clean, warn = validate_repo_config(raw)
    res = (clean, tuple(warn))
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = (_sig(st), clean, res[1])
    return copy.deepcopy(clean), res[1]


def repo_layers(root: str | Path | None) -> list[tuple[str, dict[str, Any] | None, tuple[str, ...]]]:
    """[(file, its valid object or None when refused, its warnings)] for the files root has, lowest first: the legacy
    .greenlight.json, then .greenlight/config.json."""
    if not root:
        return []
    out: list[tuple[str, dict[str, Any] | None, tuple[str, ...]]] = []
    for rel in (LEGACY, FILE):
        obj, warn = read_file(Path(root) / rel, root)
        if obj is not None or warn:
            out.append((rel, obj, warn))
    return out


def read_repo(root: str | Path | None) -> dict[str, Any] | None:
    """The repo's own defaults in root (legacy beneath .greenlight/config.json, key by key), None when it has neither."""
    objs = [obj for _, obj, _ in repo_layers(root) if obj is not None]
    if not objs:
        return None
    out: dict[str, Any] = {}
    for obj in objs:
        out = _layer(out, obj)
    return out


def save_file(root: str | Path) -> str:
    """The repo file Save to repo writes: .greenlight/config.json when the checkout has one, else the legacy file."""
    return FILE if os.path.lexists(Path(root) / FILE) else LEGACY


def global_config() -> dict[str, Any]:
    """Your raw ~/.greenlight/config.json: only the keys you set (no defaults merged in)."""
    raw = state_io.stat_cached_json(paths.state_path("config.json"), default=None)
    return raw if isinstance(raw, dict) else {}


# ---- your per-repo overrides

def _remote_host_path(url: str) -> tuple[str, str]:
    u = url.strip()
    host = ""
    if "://" in u:
        rest = u.split("://", 1)[1]
        if "/" in rest:
            authority, u = rest.split("/", 1)
            # any port it names stays, :22 too: another one may be another forge, and ~/.ssh/config can move the default
            host = authority.rsplit("@", 1)[-1].lower().removesuffix(":")
            host = "" if host.startswith(":") else host
        else:
            u = ""
    elif re.fullmatch(r"(?:[\w.-]+@)?[^:/]+:.+", u):
        left, u = u.split(":", 1)
        host = left.rsplit("@", 1)[-1].lower()
    return host, re.sub(r"\.git/?$", "", u).strip("/")


def repo_name(main: str | Path) -> str:
    """What a repository is called: its folder, or the folder around a `.bare` clone (its worktrees sit beside it)."""
    p = Path(main)
    return p.parent.name if p.name == ".bare" else p.name


_GH_RESOLVED_RE = re.compile(r"^[ \t]*gh-resolved[ \t]*=[ \t]*(.*?)[ \t]*$", re.M | re.I)
_EXT_SECTION_RE = re.compile(r'^[ \t]*\[extensions\]([^\n]*(?:\n(?![ \t]*\[).*)*)', re.M | re.I)
_WT_CFG_LINE_RE = re.compile(r"^[ \t]*worktreeConfig(?:[ \t]*=[ \t]*(.*?))?[ \t]*$", re.M | re.I)
_GIT_INT_RE = re.compile(r"^[+-]?(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)[kmg]?$")
_HOST_NORM: dict[str, str] = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com"}


def _strip_git_val(raw: str) -> str:
    s = raw.strip()
    if s.startswith('"') and len(s) >= 2:
        end = s.find('"', 1)
        return s[1:end].strip() if end != -1 else s.strip('"').strip()
    return re.split(r"[#;]", s, maxsplit=1)[0].strip()


def _parse_git_bool(raw: str | None) -> bool | None:
    """Parse a Git config boolean value (bare key, true/yes/on, false/no/off/'', or decimal/octal/hex int)."""
    if raw is None:
        return True
    tok = _strip_git_val(raw).lower()
    if tok in ("true", "yes", "on"):
        return True
    if tok in ("false", "no", "off", ""):
        return False
    if not _GIT_INT_RE.fullmatch(tok):
        return None
    digits = tok.rstrip("kmg").lstrip("+-")
    base = 16 if digits.startswith("0x") else 8 if digits.startswith("0") and len(digits) > 1 else 10
    return int(digits, base) != 0


def _worktree_config_enabled(text: str) -> bool:
    """Git boolean evaluation of extensions.worktreeConfig (last value wins; supports single-line sections and ints)."""
    val = False
    for sec in _EXT_SECTION_RE.finditer(text):
        for m in _WT_CFG_LINE_RE.finditer(sec[1]):
            parsed = _parse_git_bool(m[1])
            if parsed is not None:
                val = parsed
    return val


_CFG_READ_CAP = 1 << 20  # 1 MiB safety cap on reading a git config file; over-cap fails closed to git


def _read_cfg_text(cfg: Path) -> tuple[str, bool]:
    """Read a git config file without stat(), normalizing newlines and stripping any UTF-8 BOM."""
    try:
        with cfg.open("rb") as fh:
            raw = fh.read(_CFG_READ_CAP + 1)
    except OSError:
        return "", False
    trunc = len(raw) > _CFG_READ_CAP
    if trunc:
        raw = raw[:_CFG_READ_CAP]
    text = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return text, trunc


def _with_worktree_config(common_cfg: Path, wt_dir: Path) -> list[Path]:
    files = [common_cfg] if common_cfg.is_file() else []
    wt_cfg = wt_dir / "config.worktree"
    if files and wt_cfg.is_file():
        text, trunc = _read_cfg_text(common_cfg)
        if trunc or _worktree_config_enabled(text):
            files.append(wt_cfg)
    return files


def _git_config_files(path: str | Path | None, *, allow_linked: bool = True) -> list[Path]:
    """Shared .git/config (plus config.worktree when extensions.worktreeConfig is enabled), without running git."""
    if not path:
        return []
    p = Path(path)
    dotgit = p / ".git"
    if dotgit.is_dir():
        return _with_worktree_config(dotgit / "config", dotgit)
    if dotgit.is_file():
        if not allow_linked:
            return []
        try:
            lines = dotgit.read_text(errors="replace")[:4096].splitlines()
        except OSError:
            return []
        first = lines[0].strip() if lines else ""
        if not first.startswith("gitdir:"):
            return []
        gd = Path(first[7:].strip())
        if not gd.is_absolute():
            gd = p / gd
        cm = gd / "commondir"
        common = gd
        if cm.is_file():
            try:
                rel = cm.read_text(errors="replace")[:4096].strip()
            except OSError:
                rel = ""
            if rel:
                common = Path(rel) if Path(rel).is_absolute() else gd / rel
        return _with_worktree_config(common / "config", gd)
    if (p / "HEAD").is_file() and (p / "config").is_file():
        return _with_worktree_config(p / "config", p)  # a bare clone
    return []


_INCLUDE_RE = re.compile(r"\[\s*include(?:if)?\b", re.I)
_GLOBAL_REMOTE_RE = re.compile(r"\[\s*remote\b", re.I)
_CFG_ENV_OVERRIDES: tuple[str, ...] = ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")


def _has_inline_section(text: str) -> bool:
    """Linear O(N) check for multi-section lines (`[a] [b]`) or inline `[remote ...]` entries."""
    for line in text.splitlines():
        s = line.lstrip(" \t")
        if not s.startswith("["):
            continue
        in_q, esc, end = False, False, -1
        for i, ch in enumerate(s):
            if esc:
                esc = False
            elif ch == "\\" and in_q:
                esc = True
            elif ch == '"':
                in_q = not in_q
            elif ch == "]" and not in_q:
                end = i
                break
        if end == -1:
            return True
        rest = s[end + 1:].lstrip(" \t")
        if rest and rest[0] not in ("#", ";"):
            if rest[0] == "[" or s[1:end].lstrip(" \t").lower().startswith("remote"):
                return True
    return False
_DEFAULT_SYSTEM_GITCONFIG = Path("/etc/gitconfig")


def _global_git_config_files() -> list[Path]:
    if "GIT_CONFIG_GLOBAL" in os.environ:
        raw = os.environ["GIT_CONFIG_GLOBAL"]
        return [] if not raw or raw == os.devnull else [Path(raw)]
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "git" / "config"
    return [Path.home() / ".gitconfig", xdg]


def _system_git_config_files() -> list[Path]:
    if os.environ.get("GIT_CONFIG_NOSYSTEM", "").lower() in ("1", "true", "yes", "on"):
        return []
    if "GIT_CONFIG_SYSTEM" in os.environ:
        sys_cfg = os.environ["GIT_CONFIG_SYSTEM"]
        return [] if not sys_cfg or sys_cfg == os.devnull else [Path(sys_cfg)]
    return [_DEFAULT_SYSTEM_GITCONFIG]


def _global_has_includes() -> bool:
    if any(os.environ.get(k) for k in _CFG_ENV_OVERRIDES):
        return True
    for cfg in (*_global_git_config_files(), *_system_git_config_files()):
        text, trunc = _read_cfg_text(cfg)
        if trunc or (text and (_INCLUDE_RE.search(text) or _GLOBAL_REMOTE_RE.search(text))):
            return True
    return False


def _is_git_repo_dir(path: str | Path) -> bool:
    p = Path(path)
    return (p / ".git" / "HEAD").is_file() or (p / ".git").is_file() or (p / "HEAD").is_file()


def _read_git_remotes_effective(path: str | Path) -> tuple[dict[str, str], list[str]] | None:
    """Read effective remote URLs and `gh-resolved = base` via `git config --includes`.
    Returns None only for synthetic non-repo fixtures (no HEAD); real Git errors fail closed with ({}, [])."""
    if not _is_git_repo_dir(path):
        return None
    env = {k: v for k, v in os.environ.items() if k != "GIT_CONFIG"} if "GIT_CONFIG" in os.environ else None
    try:
        p = subprocess.run(
            ["git", "-C", str(path), "config", "--includes", "--null", "--get-regexp", r"^remote\..+\.(url|gh-resolved)$"],
            capture_output=True, text=True, errors="replace", timeout=5, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, []
    if p.returncode not in (0, 1):
        return {}, []
    urls: dict[str, str] = {}
    resolved: dict[str, str] = {}
    for entry in p.stdout.split("\0"):
        if not entry:
            continue
        key, _, val = entry.partition("\n")
        if not key.startswith("remote."):
            continue
        val = val.strip()
        if key.endswith(".url"):
            name = key[len("remote."):-len(".url")]
            if name and val and name not in urls:
                urls[name] = val
        elif key.endswith(".gh-resolved"):
            name = key[len("remote."):-len(".gh-resolved")]
            if name:
                resolved[name] = val
    bases = [name for name, val in resolved.items() if val == "base"]
    bases.sort(key=lambda n: (n != "upstream", n != "origin"))
    return urls, bases


def has_worktree_config(path: str | Path | None) -> bool:
    """True when `path` has an active per-worktree config file (extensions.worktreeConfig enabled)."""
    return len(_git_config_files(path)) > 1


def has_per_worktree_config(path: str | Path | None) -> bool:
    """True when `path` may have per-worktree Git config (config.worktree, [include]/[includeIf], or GIT_CONFIG* env)."""
    files = _git_config_files(path, allow_linked=True)
    if len(files) > 1 or any(os.environ.get(k) for k in _CFG_ENV_OVERRIDES):
        return True
    for cfg in files:
        text, trunc = _read_cfg_text(cfg)
        if trunc or (text and _INCLUDE_RE.search(text)):
            return True
    return _global_has_includes()


def _parse_git_remotes_files(files: list[Path]) -> tuple[dict[str, str], list[str]]:
    urls: dict[str, str] = {}
    resolved: dict[str, str] = {}
    for cfg in files:
        text, _ = _read_cfg_text(cfg)
        if not text:
            continue
        for m in _REMOTE_RE.finditer(text):
            name, body = m[1], m[2]
            if name not in urls and (u := re.search(r"^\s*url\s*=\s*(.+?)\s*$", body, re.M | re.I)):
                if val := _strip_git_val(u[1]):
                    urls[name] = val
            for r in _GH_RESOLVED_RE.finditer(body):
                resolved[name] = _strip_git_val(r[1])
    bases = [name for name, val in resolved.items() if val == "base"]
    bases.sort(key=lambda n: (n != "upstream", n != "origin"))
    return urls, bases


def _read_git_remotes(files: list[Path], *, path: str | Path | None = None) -> tuple[dict[str, str], list[str]]:
    """Return (remote -> first url, remote names whose final gh-resolved == 'base' in priority order)."""
    urls: dict[str, str] = {}
    resolved: dict[str, str] = {}
    use_git = path is not None and _global_has_includes()
    if not use_git:
        for cfg in files:
            text, trunc = _read_cfg_text(cfg)
            if path is not None and (trunc or (text and (_INCLUDE_RE.search(text) or _has_inline_section(text)))):
                use_git = True
                break
            if not text:
                continue
            for m in _REMOTE_RE.finditer(text):
                name, body = m[1], m[2]
                if name not in urls and (u := re.search(r"^\s*url\s*=\s*(.+?)\s*$", body, re.M | re.I)):
                    if val := _strip_git_val(u[1]):
                        urls[name] = val
                for r in _GH_RESOLVED_RE.finditer(body):
                    resolved[name] = _strip_git_val(r[1])
    if use_git and path is not None:
        eff = _read_git_remotes_effective(path)
        if eff is not None:
            return eff
        return _parse_git_remotes_files(files)
    bases = [name for name, val in resolved.items() if val == "base"]
    bases.sort(key=lambda n: (n != "upstream", n != "origin"))
    return urls, bases


def gh_resolved_bases(path: str | Path | None) -> list[str]:
    """Remote names with `gh-resolved = base` in effective Git config (upstream first, then origin, then config order)."""
    return _read_git_remotes(_git_config_files(path), path=path)[1]


def _bare_host(url: str) -> tuple[str, bool]:
    """(host preserving case for SSH aliases, without port; is_ssh) for same-host remote comparison."""
    u = url.strip()
    if "://" in u:
        scheme, rest = u.split("://", 1)
        if "/" not in rest:
            return "", False
        auth = rest.split("/", 1)[0].rsplit("@", 1)[-1]
        host = auth[1:].split("]", 1)[0] if auth.startswith("[") else auth.split(":", 1)[0]
        return host, scheme.lower() in ("ssh", "git+ssh")
    if re.fullmatch(r"(?:[\w.-]+@)?[^:/]+:.+", u):
        left = u.split(":", 1)[0]
        return left.rsplit("@", 1)[-1], True
    return "", False


def _norm_host(host: str, *, resolve_ssh: bool = False) -> str:
    h = host.strip()
    low = _HOST_NORM.get(h.lower(), h.lower())
    if resolve_ssh and low not in ("github.com", "gitlab.com"):
        from _gl.ssh_util import ssh_hostname  # noqa: PLC0415
        if resolved := ssh_hostname(h):
            low = _HOST_NORM.get(resolved.lower(), resolved.lower())
    return low


def _same_remote_host(url_a: str, url_b: str) -> bool:
    ha, ssh_a = _bare_host(url_a)
    hb, ssh_b = _bare_host(url_b)
    if not (ha and hb):
        return False
    if _norm_host(ha) == _norm_host(hb):
        return True
    if ssh_a or ssh_b:
        return _norm_host(ha, resolve_ssh=ssh_a) == _norm_host(hb, resolve_ssh=ssh_b)
    return False


def _expand_remote_url(path: str | Path, name: str) -> str:
    try:
        p = subprocess.run(["git", "-C", str(path), "remote", "get-url", name],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def _resolved_base(urls: dict[str, str], bases: list[str], path: str | Path | None = None) -> tuple[str, str, str]:
    """(remote_name, base_url, eff_origin_url) for the highest-priority same-host gh-resolved=base remote."""
    origin_url = urls.get("origin") or ""
    if not bases:
        return "", "", origin_url
    eff_origin = (_expand_remote_url(path, "origin") or origin_url) if (path is not None and origin_url) else origin_url
    ohost = _bare_host(eff_origin)[0] if eff_origin else ""
    for name in bases:
        if raw_url := urls.get(name):
            url = eff_origin if name == "origin" else ((_expand_remote_url(path, name) or raw_url) if path is not None else raw_url)
            if name == "origin" or not ohost or _same_remote_host(url, eff_origin):
                return name, url, eff_origin
    return "", "", eff_origin


def base_remote_name(path: str | Path | None) -> str:
    """Remote name that holds the base/target repo: same-host gh-resolved=base remote, else 'origin'."""
    files = _git_config_files(path, allow_linked=True)
    if not files:
        return "origin"
    urls, bases = _read_git_remotes(files, path=path)
    return _resolved_base(urls, bases, path=path)[0] or "origin"


def default_base_refs(path: str | Path, git_fn: Any) -> list[str]:
    """Fully-qualified candidate default-branch refs, base remote first: `refs/remotes/<rem>/HEAD`, then
    (on a fork) `refs/remotes/<rem>/<origin/HEAD branch>`, `main`, `master`, `develop`, then `origin` fallbacks."""
    remote = base_remote_name(path)
    remotes = (remote, "origin") if remote != "origin" else ("origin",)
    ohead_branch = ""
    if remote != "origin":
        raw = (git_fn(path, "symbolic-ref", "-q", "refs/remotes/origin/HEAD") or "").strip()
        if raw.startswith("refs/remotes/origin/"):
            ohead_branch = raw.removeprefix("refs/remotes/origin/")
    refs: list[str] = []
    for rem in remotes:
        refs.append(f"refs/remotes/{rem}/HEAD")
        if rem != "origin" and ohead_branch:
            refs.append(f"refs/remotes/{rem}/{ohead_branch}")
        refs.extend((f"refs/remotes/{rem}/main", f"refs/remotes/{rem}/master"))
        if rem != "origin":
            refs.append(f"refs/remotes/{rem}/develop")
    return list(dict.fromkeys(refs))


def _remote_url(main: str | Path | None) -> str:
    """URL from main's same-host gh-resolved=base remote (else origin, else upstream, else its only remote), without git."""
    files = _git_config_files(main, allow_linked=False)
    if not files:
        return ""
    urls, bases = _read_git_remotes(files, path=main)
    _, base_url, origin_url = _resolved_base(urls, bases, path=main)
    return base_url or origin_url or urls.get("upstream") or (next(iter(urls.values())) if len(urls) == 1 else "")


def _remotes_of(main: str | Path | None) -> tuple[tuple[str, str], tuple[str, str]]:
    """((base_host, base_path), (origin_host, origin_path)) from main's .git/config in one read.
    The second tuple is ('', '') unless base resolved to a different remote than origin."""
    files = _git_config_files(main, allow_linked=False)
    if not files:
        return ("", ""), ("", "")
    urls, bases = _read_git_remotes(files, path=main)
    _, base_url, origin_url = _resolved_base(urls, bases, path=main)
    resolved = base_url or origin_url or urls.get("upstream") or (next(iter(urls.values())) if len(urls) == 1 else "")
    base_hp = _remote_host_path(resolved) if resolved else ("", "")
    if not origin_url or not base_url or base_url == origin_url:
        return base_hp, ("", "")
    orig_hp = _remote_host_path(origin_url)
    if not orig_hp[1]:
        return base_hp, ("", origin_url)
    if orig_hp[0].lower() == base_hp[0].lower() and orig_hp[1].lower() == base_hp[1].lower():
        return base_hp, ("", "")
    return base_hp, orig_hp


def origin_project_of(main: str | Path | None) -> str:
    """`org/repo` of main's `origin` remote when remote_of(main) resolved to another remote, else ''."""
    if not main:
        return ""
    _, (ohost, opath) = _remotes_of(main)
    return opath if (ohost and opath) else ""


def fallback_repo_names(main: str | Path | None, project: str | None = None) -> list[str]:
    """Short repo names for a checkout (autorun.json / prompts/<repo>/), priority first: on a fork clone,
    the checkout's Settings folder name and origin repo basename precede the upstream project basename."""
    out: list[str] = []
    if main and (orig := origin_project_of(main)):
        if folder := repo_name(main):
            out.append(folder)
        if oshort := orig.strip("/").rsplit("/", 1)[-1]:
            out.append(oshort)
    if project and (short := str(project).strip("/").rsplit("/", 1)[-1]):
        out.append(short)
    return list(dict.fromkeys(out))


def remote_of(main: str | Path | None) -> tuple[str, str]:
    """(host[:port], org/repo) from main's remote (_remote_url), or ("", ""). The port is there when the URL names one."""
    url = _remote_url(main)
    return _remote_host_path(url) if url else ("", "")


def checkout_identity(main: str | Path) -> str:
    """host[:port]/org/repo from main's remote (origin when forked, else base), else main's own path:
    two checkouts with different ones may be two repos."""
    (host, project), (ohost, oproj) = _remotes_of(main)
    if oproj:
        host, project = ohost, oproj
    if not host or not project:
        return os.path.realpath(main)
    return f"{host}/{project}"


def mirror_identity(main: str | Path | None) -> str:
    """host/full/project from main's remote (origin on a fork so explicit ports/different forks never mirror),
    or "" when it can't be told for sure. Never falls back to a folder name."""
    files = _git_config_files(main, allow_linked=False)
    if not files:
        return ""
    urls, bases = _read_git_remotes(files, path=main)
    _, base_url, origin_url = _resolved_base(urls, bases, path=main)
    url = origin_url or base_url or urls.get("upstream") or (next(iter(urls.values())) if len(urls) == 1 else "")
    if "://" in url:
        scheme, rest = url.split("://", 1)
        if scheme not in ("https", "http", "ssh", "git") or ":" in rest.partition("/")[0].rsplit("@", 1)[-1]:
            return ""  # an explicit port could be another forge on the other machine
    host, project = _remote_host_path(url)
    if not re.fullmatch(r"[\w.-]+", host) or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", project):
        return ""
    return f"{host}/{project}"


def project_of(main: str | Path | None) -> str:
    """org/repo from the main checkout's origin (else upstream, else its only remote) in .git/config, read without git;
    else the folder's name. "" for no path."""
    if not main:
        return ""
    _, rpath = remote_of(main)
    return rpath or Path(main).name


def canonical_project(main: str | Path | None, project: str | None = None) -> str:
    """Prefer an org/repo slug over a bare repo name or filesystem path whenever main's remote supplies one."""
    s = str(project or "").strip()
    if s and "/" in s and not s.startswith(("/", "~")):
        return s.strip("/")
    if main:
        mp = project_of(main)
        if "/" in mp:
            return mp
    return s or (project_of(main) if main else "")


def _parts_of(project: str | None) -> list[str]:
    s = str(project or "").strip()
    parts = [p for p in s.strip("/").split("/") if p and not p.startswith(".")]
    if s.startswith(("/", "~")):
        parts = parts[-1:]
    return parts


def _is_ambiguous_stem(host: str, rpath: str, parts: list[str]) -> bool:
    """True when joining host/parts with '__' could collide with another project (e.g. a_/b vs a/_b, a/b__c vs a__b/c,
    dot-prefixed segments dropped by _parts_of, or '__'/trailing '_' in host), or host has a port or anything else a
    file name can't spell."""
    if host and ("__" in host or host.endswith("_") or not re.fullmatch(r"[A-Za-z0-9_.-]+", host)):
        return True
    if not parts or "/".join(parts) != rpath.strip("/"):
        return True
    return any("__" in p or p.startswith("_") or p.endswith("_") for p in parts)


def _valid_stem(stem: str) -> bool:
    """True for a safe flat stem (<STEM_RE>) or host-scoped stem (by-host/<STEM_RE>)."""
    inner = stem.removeprefix(f"{HOST_DIR}/")
    return bool(STEM_RE.fullmatch(inner)) and not inner.startswith(".")


def override_path(stem: str) -> Path:
    """Path for a validated override stem (flat `<stem>.json` or `by-host/<host_stem>.json`)."""
    if not _valid_stem(stem):
        raise ValueError("bad repo")
    inner = stem.removeprefix(f"{HOST_DIR}/")
    if inner != stem:
        return override_dir() / HOST_DIR / f"{inner}.json"
    return override_dir() / f"{inner}.json"


def unambiguous_qualified_stem(project: str | None) -> str:
    """Unambiguous flat `<org>__<repo>` stem for multi-segment project, or '' when ambiguous/single-segment."""
    raw = str(project or "").strip()
    parts = _parts_of(raw)
    if len(parts) <= 1 or _is_ambiguous_stem("", raw, parts):
        return ""
    cand = "__".join(parts)
    return cand if _valid_stem(cand) else ""


def host_stem(host: str, rpath: str) -> str:
    """Unambiguous forge+path stem in the disjoint `by-host/` namespace (cannot collide with flat subgroup/basename stems).
    host is remote_of's, port included; one that can't be spelled in a file name is told apart by a digest."""
    rpath_clean = str(rpath or "").strip("/")
    if not host or not rpath_clean:
        return ""
    parts = _parts_of(rpath_clean)
    if _is_ambiguous_stem(host, rpath_clean, parts):
        safe_host = re.sub(r"[^A-Za-z0-9.-]", "_", host)[:100]  # to read; the digest tells hosts apart
        digest = hashlib.sha256(f"{host}\0{rpath_clean}".encode()).hexdigest()[:16]
        inner = f"{safe_host}___h_{digest}"
    else:
        inner = f"{host}__{'__'.join(parts)}"
    cand = f"{HOST_DIR}/{inner}"
    return cand if _valid_stem(cand) else ""


def stems(project: str | None, main: str | Path | None = None) -> list[str]:
    """Override stems for a repo, most specific first:
    [by-host/host__org__repo?, org__repo?, by-host/ohost__fork__repo?, fork__repo?, repo]."""
    raw = str(project or "").strip()
    parts = _parts_of(raw)
    names: list[str] = []
    ohost, opath = "", ""
    if main:
        (host, rpath), (ohost, opath) = _remotes_of(main)
        if hs := host_stem(host, rpath):
            names.append(hs)
    if q := unambiguous_qualified_stem(raw):
        names.append(q)
    if ohost and opath:
        if ohs := host_stem(ohost, opath):
            names.append(ohs)
        if oq := unambiguous_qualified_stem(opath):
            names.append(oq)
    if parts and (len(parts) == 1 or "__" not in parts[-1]):
        names.append(parts[-1])
    if ohost and opath:
        oparts = _parts_of(opath)
        if oparts and (len(oparts) == 1 or "__" not in oparts[-1]):
            names.append(oparts[-1])
    return list(dict.fromkeys(n for n in names if _valid_stem(n)))


def override_dir() -> Path:
    return paths.state_path(OVERRIDES)


def override_files(project: str | None, main: str | Path | None = None) -> list[Path]:
    """Existing override files for project, ordered least-specific first (basename beneath org__repo beneath by-host/)."""
    d = override_dir()
    if not d.is_dir():
        return []
    found = [f for n in stems(project, main=main) if (f := override_path(n)).is_file()]
    return list(reversed(found))


def read_override(project: str | None, main: str | Path | None = None) -> dict[str, Any]:
    """Your override for the repo, {} when you have none. Merges fallback beneath specific so creating org__repo.json
    never hides unrelated keys in a legacy repo.json."""
    files = override_files(project, main=main)
    if not files:
        return {}
    out: dict[str, Any] = {}
    for f in files:
        obj, _ = read_file(f)
        if obj:
            out = _layer(out, obj)
    return out


_REMOTE_RE = re.compile(r'^[ \t]*\[remote[ \t]+"([^"]+)"\]([^\n]*(?:\n(?![ \t]*\[).*)*)', re.M | re.I)


def override_for(main: str | Path | None, project: str | None = None) -> dict[str, Any]:
    """Your override for the repo whose main checkout is main (canonicalizes short names/paths using main's remote)."""
    if not override_dir().is_dir():
        return {}
    return read_override(canonical_project(main, project), main=main)


def _other_host_registered(host: str, rpath: str) -> bool:
    """True when another registered checkout in repos.json shares rpath (case-insensitively) on a different forge host/port."""
    raw = state_io.stat_cached_json(paths.state_path("repos.json"), default=None)
    items = raw if isinstance(raw, list) else (raw.get("repos") if isinstance(raw, dict) else None)
    if not isinstance(items, list):
        return False
    low = rpath.lower()
    for entry in items:
        p = entry if isinstance(entry, str) else (entry.get("path") if isinstance(entry, dict) else None)
        if not isinstance(p, str) or not p:
            continue
        base_hp, orig_hp = _remotes_of(p)
        for eh, ep in (base_hp, orig_hp):
            if ep.lower() == low and eh and eh != host:
                return True
    return False


def hook_stems(main: str | Path | None) -> list[str]:
    """The override files a setup/teardown for main is read from, and reset in, most specific first. Leaves out
    bare-basename fallbacks, remote-less checkouts, ambiguous underscore/dot stems and an org__repo file that a checkout
    of the same path on another forge (host or port) could mean too, so a hook saved for one repo never runs in another.
    On a fork clone, scopes executable hooks to origin (including port), never sharing them via the upstream stem."""
    (host, rpath), (ohost, opath) = _remotes_of(main)
    if opath:
        host, rpath = ohost, opath
    if not host or not rpath:
        return []
    out = [host_stem(host, rpath)]
    if (flat := unambiguous_qualified_stem(rpath)) and not _other_host_registered(host, rpath):
        out.append(flat)
    return list(dict.fromkeys(s for s in out if s))


def hook_override(main: str | Path | None, kind: str) -> tuple[bool, str | None]:
    """Safe lookup for executable setup/teardown overrides: (present, value), from hook_stems' files only. An explicit
    empty string '' returns (True, '') to disable the repo's hook."""
    if not main or kind not in HOOKS or not override_dir().is_dir():
        return False, None
    for f in map(override_path, hook_stems(main)):
        if not f.is_file():
            continue
        obj, _ = read_file(f)
        if isinstance(obj, dict) and kind in obj and isinstance(obj[kind], str):
            return True, obj[kind]
    return False, None


def _path_get(obj: Any, key: str) -> tuple[bool, Any]:
    for part in key.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return False, None
        obj = obj[part]
    return True, obj


def has_key(obj: Any, key: str) -> bool:
    """True when dotted key is present in obj."""
    return _path_get(obj, key)[0]


def _path_set(obj: dict[str, Any], key: str, val: Any) -> None:
    *head, last = key.split(".")
    for part in head:
        nxt = obj.setdefault(part, {})
        if not isinstance(nxt, dict):
            raise ValueError(f"{key}: {part} isn't an object")
        obj = nxt
    obj[last] = val


def _path_del(obj: dict[str, Any], key: str) -> None:
    *head, last = key.split(".")
    chain = [obj]
    for part in head:
        nxt = chain[-1].get(part)
        if not isinstance(nxt, dict):
            return
        chain.append(nxt)
    chain[-1].pop(last, None)
    for parent, part in zip(reversed(chain[:-1]), reversed(head), strict=True):
        if not parent[part]:
            del parent[part]


def _managed_error(key: str, value: Any) -> str | None:
    if key in MANAGED:
        return f"{key}: set it in {MANAGED[key]}"
    if isinstance(value, dict):
        for sub in value:
            full = f"{key}.{sub}"
            if full in MANAGED:
                return f"{full}: set it in {MANAGED[full]}"
    return None


def _read_raw_override(f: Path) -> dict[str, Any]:
    """Read an existing override file strictly: missing -> {}, invalid/symlink/oversized -> ValueError."""
    if not os.path.lexists(f):
        return {}
    st, data, err = open_regular_bytes(f, CAP)
    if err:
        raise ValueError(f"cannot edit override: {err}")
    if st is None or data is None:
        return {}
    try:
        raw = json.loads(data)
    except RecursionError as e:
        raise ValueError(f"cannot edit override: {f.name}: too deeply nested") from e
    except ValueError as e:
        raise ValueError(f"cannot edit override: {f.name}: not valid JSON") from e
    if not isinstance(raw, dict):
        raise ValueError(f"cannot edit override: {f.name}: expected a JSON object")
    if too_deep(raw):
        raise ValueError(f"cannot edit override: {f.name}: nested more than {MAX_DEPTH} levels deep")
    return raw


def _prune_empty_sections(obj: dict[str, Any]) -> None:
    for sec in ("appearance", "lifecycle", "prompts", "automation"):
        if isinstance(obj.get(sec), dict) and not obj[sec]:
            del obj[sec]


def _write_override_file(f: Path, cur: dict[str, Any]) -> None:
    if not cur:
        f.unlink(missing_ok=True)
        return
    text = json.dumps(cur, indent=2, sort_keys=True) + "\n"
    if len(text.encode()) > CAP:
        raise ValueError(f"your override for this repo would be over {CAP // 1024} KB")
    state_io.write_private_atomic(f, text)


def set_override(stem: str, key: str, value: Any = None, *, reset: bool = False,
                 fallback_stems: tuple[str, ...] = ()) -> tuple[dict[str, Any], list[str]]:
    """Set (or with reset, remove) one dotted key in your override $GREENLIGHT_HOME/repos/<stem>.json, 0600, atomically.
    Preserves unrelated raw keys (including unknown sibling keys in the same section) and refuses to overwrite an
    unreadable/malformed file. With reset, removes the key only from its owning layer (the first of stem and
    fallback_stems that defines it), never disturbing a shared fallback when a more specific file owned the key."""
    f = override_path(stem)
    if not reset and (merr := _managed_error(key, value)):
        raise ValueError(merr)
    with state_io.file_lock(override_dir() / ".lock", mode=0o600):
        cur = _read_raw_override(f)
        if reset:
            for s in dict.fromkeys((stem, *fallback_stems)):
                if not _valid_stem(s):
                    continue
                sf = override_path(s)
                raw = cur if s == stem else _read_raw_override(sf)
                if _path_get(raw, key)[0]:
                    _path_del(raw, key)
                    _prune_empty_sections(raw)
                    _write_override_file(sf, raw)
                    break
            return validate_repo_config(cur)
        # Validate only the edited key so an unknown/typo sibling in the same section never wedges edits.
        probe: dict[str, Any] = {}
        _path_set(probe, key, value)
        clean_probe, warn = validate_repo_config(probe)
        if warn:
            raise ValueError("; ".join(warn))
        has_clean, clean_val = _path_get(clean_probe, key)
        if not has_clean:
            raise ValueError(f"{key}: invalid value")
        _path_set(cur, key, clean_val)
        _prune_empty_sections(cur)
        _write_override_file(f, cur)
        clean, all_warn = validate_repo_config(cur)
    return clean, all_warn


# ---- layering: what applies

def section(name: str, root: str | Path, main: str | Path | None = None, project: str | None = None,
            *, also: tuple[str, ...] = ()) -> dict[str, Any]:
    """One object section (web, ios, macos) as it applies to the checkout at root, lowest first: the main checkout's
    files, root's own (a worktree's branch), your config.json's section (only what you set), your override's. Each
    layer's section updates the one below key by key; all layers of each `also` section apply beneath all layers of
    `name` (so a user's `ios` override never clobbers a repo's `macos` keys). Env comes last, in callers."""
    names = (*also, name)
    layers: list[dict[str, Any]] = []
    if main and os.path.realpath(main) != os.path.realpath(root):
        layers.append(read_repo(main) or {})
    layers += [read_repo(root) or {}, global_config(), override_for(main or root, project)]
    out: dict[str, Any] = {}
    for n in names:
        for layer in layers:
            if isinstance(layer.get(n), dict):
                out.update(copy.deepcopy(layer[n]))
    return out


def appearance(repo_sec: dict[str, Any] | None, own_sec: dict[str, Any] | None) -> dict[str, Any]:
    """The trees payload's cfg.appearance: {theme?, colors: {light: {key: #RRGGBB}, dark: {…}}, yours: [dotted keys
    your override set]}. theme is left out when no layer sets one (the app's own pick applies)."""
    rs, os_ = repo_sec or {}, own_sec or {}
    out: dict[str, Any] = {"colors": {m: {} for m in MODES}, "yours": []}
    for src, sec in (("repo", rs), ("you", os_)):
        if "theme" in sec:
            out["theme"] = sec["theme"]
            if src == "you":
                out["yours"].append("theme")
        for mode, cols in (sec.get("colors") or {}).items():
            for k, v in cols.items():
                out["colors"][mode][k] = v
                if src == "you":
                    out["yours"].append(f"colors.{mode}.{k}")
    return out


def resolved(main: str | Path | None, project: str | None = None) -> dict[str, Any] | None:
    """The repo's defaults with your override on top, as the sidebar gets them (dash.py's repo_cfg, the trees payload's
    cfg): appearance resolved, GATED sections left out (they reach agents only through trust.py). None for neither."""
    repo = read_repo(main)
    own = override_for(main, project) if (main or project) else {}
    if repo is None and not own:
        return None
    out = _layer(repo or {}, own)
    for k in GATED:
        out.pop(k, None)
    if "appearance" in out:
        out["appearance"] = appearance((repo or {}).get("appearance"), own.get("appearance"))
    return out


_OPT: dict[str, str] = {  # lifecycle knob → its lifecycle.md Options name
    "merge_method": "merge_method", "review_bot": "review_bot", "auto_ready": "auto_ready", "auto_merge": "auto_merge",
    "auto_stack": "auto_stack", "human_approval": "human_approval", "host": "host",
}
_FLAGS: dict[str, tuple[str, ...]] = {"auto_ready": ("automerge",), "auto_merge": ("automerge",), "human_approval": ("no_human_approval",)}


def _opt_text(v: Any) -> str:
    return ("true" if v else "false") if isinstance(v, bool) else "none" if v is None else str(v)


def global_set(cfg: dict[str, Any], defaults: dict[str, Any], raw: dict[str, Any] | None = None) -> set[str]:
    """The global config keys you set: in your config.json, or changed from the default at runtime."""
    raw = global_config() if raw is None else raw
    return {k for k in GLOBAL_KEYS.values() if k in raw or (k in cfg and k in defaults and cfg[k] != defaults[k])}


def lifecycle_options(opts: dict[str, str], repo_lc: dict[str, Any] | None, own_lc: dict[str, Any] | None,
                      you_set: set[str]) -> dict[str, str]:
    """The lifecycle's Options with the config files' knobs slotted in, as lifecycle.md option strings. Per knob, highest
    first: your override's lifecycle section, the lifecycle document's own Options (yours or the repo's, as today), your
    global config.json key (left to the caller's fallback), the repo's (trusted) lifecycle section, built-in."""
    out = dict(opts)
    for k, opt in _OPT.items():
        if own_lc and k in own_lc and f"lifecycle.{k}" not in MANAGED:
            out[opt] = _opt_text(own_lc[k])
        elif opt in opts or any(f in opts for f in _FLAGS.get(k, ())) or GLOBAL_KEYS.get(f"lifecycle.{k}") in you_set:
            continue  # the lifecycle document says, or your config.json key does (the caller's fallback reads it)
        elif repo_lc and k in repo_lc:
            out[opt] = _opt_text(repo_lc[k])
    return out


# ---- explain: each key's value and where it came from (Settings › Repositories › Config)

_LC_KEYS = tuple(f"lifecycle.{k}" for k in LIFECYCLE_SCHEMA)
_FIXED_ROWS: tuple[str, ...] = ("name", "host", "setup", "teardown", "appearance.theme", *_LC_KEYS, "automation.autorun",
                                "prompts.dispatch", "commands", "hosts", "web", "ios", "macos")


def _kind_of(key: str) -> str:
    if key in ENUMS:
        return "enum"
    if key.split(".", 1)[-1] in ("auto_ready", "auto_merge", "auto_stack", "human_approval"):
        return "bool"
    if key in ("automation.autorun", "commands", "hosts", "web", "ios", "macos", "look"):
        return "json"
    return "text"


def _flag_on(opts: dict[str, str], k: str) -> bool:
    """gl_core.lifecycle.flag_on's rule, kept here because neither package may import the other."""
    return k in opts and (opts[k] or "").strip().lower() not in ("false", "no", "off", "0")


def _playbook_value(k: str, opts: dict[str, str]) -> tuple[bool, Any]:
    """A lifecycle knob as the lifecycle document's Options set it: (present, typed value)."""
    v = opts.get(_OPT[k])
    if k in ("auto_ready", "auto_merge", "auto_stack"):
        if v is not None:
            return True, _flag_on(opts, k)
        return ("automerge" in opts, _flag_on(opts, "automerge")) if k != "auto_stack" else (False, None)
    if k == "human_approval":
        hv = (v or "").strip().lower()
        if hv in ("true", "false"):
            return True, hv == "true"
        return (_flag_on(opts, "no_human_approval"), False)
    if k == "review_bot" and v is not None:
        return True, None if v.strip().lower() in ("", "none") else v.strip()
    return (v is not None, v)


def _own_value_for(key: str, ctx: dict[str, Any]) -> tuple[bool, Any]:
    """(present, value) from the user's effective override layer for key."""
    if key in HOOKS:
        return ctx["own_hooks"].get(key, (False, None))
    if key == "automation.autorun":
        return ctx["autorun"] is not None, ctx["autorun"]
    if key in MANAGED and not key.startswith("prompts."):
        return False, None
    return _path_get(ctx["own"], key)


def _layers_for(key: str, ctx: dict[str, Any]) -> list[tuple[str, bool, Any]]:
    """[(source, present, value)] lowest first for one key."""
    out: list[tuple[str, bool, Any]] = _layers_for("ios", ctx) if key == "macos" else []  # beneath it, as in macos_app.py
    out.append(("built-in", key in BUILTIN, BUILTIN.get(key)))
    held = key.split(".", 1)[0] in TRUST_GATED and not ctx["trusted"]
    has, val = _path_get(ctx["repo"], key)
    replaced = ctx["opts_whole"] and key in _LC_KEYS and key.split(".", 1)[1] in _OPT  # your own Options are yours whole
    out.append(("repo", has and not held and not replaced, val))
    if gk := GLOBAL_KEYS.get(key):
        out.append(("global", gk in ctx["global"], ctx["global"].get(gk)))
    if key in _LC_KEYS and key.split(".", 1)[1] in _OPT:
        has, val = _playbook_value(key.split(".", 1)[1], ctx["opts"])
        out.append((ctx["opts_src"], has, val))
    has_own, own_val = _own_value_for(key, ctx)
    out.append(("you", has_own, own_val))
    return out


def _row(key: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    layers = _layers_for(key, ctx)
    on = [(src, v) for src, has, v in layers if has]
    has_repo, repo_val = _path_get(ctx["repo"], key)
    has_own, own_val = _own_value_for(key, ctx)
    if key == "automation.autorun":
        has_own, own_val = False, None
    if not on and not has_repo and key not in _FIXED_ROWS and key not in ctx["always_keys"]:
        return None
    value: Any = None
    if _kind_of(key) == "json" and key in ("web", "ios", "macos"):
        for _, v in on:
            value = {**(value or {}), **(v if isinstance(v, dict) else {})}
    elif on and key in ("look", "hosts"):  # layered as resolved() does, so the row shows what the sidebar gets
        eff: dict[str, Any] = {}
        for _, v in on:
            eff = _layer(eff, {key: v})
        value = eff[key]
    elif on:
        value = on[-1][1]
    gated = key.split(".", 1)[0] in TRUST_GATED
    row: dict[str, Any] = {"key": key, "value": value, "source": on[-1][0] if on else "unset", "kind": _kind_of(key), "gated": gated}
    if has_repo:
        row["repo"] = repo_val
    if has_own:
        row["yours"] = own_val
    if key in ENUMS:
        row["choices"] = list(ENUMS[key])
    if key in MANAGED:
        row["managed"] = MANAGED[key]
    if gated and has_repo and not ctx["trusted"]:
        row["held"] = True
    return row


def explain(main: str | Path | None, project: str | None = None, *, trusted: bool = False, opts: dict[str, str] | None = None,
            opts_yours: bool = False, opts_whole: bool = False, prompt_kinds: tuple[str, ...] = (), autorun: dict[str, Any] | None = None,
            own_prompts: dict[str, str] | None = None, repo_prompt_files: dict[str, str] | None = None) -> dict[str, Any]:
    """Every key's effective value for the repo, where it came from (built-in, repo, global, lifecycle, you), the repo's
    value and yours. trusted: trust.py approved the repo's gated sections/hooks (else they show as held, and don't apply).
    opts: the lifecycle document's Options (opts_whole: yours whole, the repo's knobs are off); autorun: your Auto-run entry for the repo (None: none)."""
    repo = read_repo(main) or {}
    if repo_prompt_files:
        repo = {**repo, "prompts": {**(repo.get("prompts") or {}), **repo_prompt_files}}
    proj = canonical_project(main, project)
    own = override_for(main, proj) if (main or proj) else {}
    if own_prompts:
        own = {**own, "prompts": {**(own.get("prompts") or {}), **own_prompts}}
    own_hooks = {k: hook_override(main, k) for k in HOOKS}
    always = {f"prompts.{k}" for k in prompt_kinds}
    ctx = {"repo": repo, "own": own, "global": global_config(), "trusted": trusted, "opts": opts or {},
           "opts_src": "you (lifecycle)" if opts_yours else "lifecycle", "opts_whole": opts_whole, "autorun": autorun,
           "own_hooks": own_hooks, "always_keys": always}
    kinds = list(dict.fromkeys([*prompt_kinds, *(repo.get("prompts") or {}), *(own.get("prompts") or {})]))
    colors = [f"appearance.colors.{m}.{k}" for m in MODES for k in COLOR_KEYS]
    keys = list(dict.fromkeys([*_FIXED_ROWS[:5], *colors, "look", *_FIXED_ROWS[5:], *(f"prompts.{k}" for k in kinds)]))
    rows = [r for k in keys if (r := _row(k, ctx))]
    warnings = [w for _, _, ws in repo_layers(main) for w in ws]
    ov_files = override_files(proj, main=main) if (main or proj) else []
    for ovf in ov_files:
        warnings += [f"your override: {w}" for w in read_file(ovf)[1]]
    return {"keys": rows, "warnings": warnings, "files": [rel for rel, _, _ in repo_layers(main)],
            "override": str(ov_files[-1]) if ov_files else ""}
