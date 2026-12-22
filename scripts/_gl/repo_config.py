"""A repo's checked-in Greenlight defaults (`.greenlight/config.json`), and your own settings over them.

A repo may commit `.greenlight/config.json` (next to `.greenlight/lifecycle.md`): defaults every developer of the repo
starts from. The legacy `.greenlight.json` still counts, beneath it, key by key. Nothing in either file is more than a
default: what you set wins. Precedence, lowest to highest:

  built-in  <  repo `.greenlight.json`  <  repo `.greenlight/config.json`  <  your `~/.greenlight/config.json` (only the
  keys you set)  <  your per-repo override `$GREENLIGHT_HOME/repos/<org>__<repo>.json`  <  env (GREENLIGHT_IOS_HOST, …)

Files are read from the repo's main checkout (web/ios/macos also from the worktree, above the main checkout's), never
through a symlink, never past CAP. The sections in GATED steer or run agents (prompts, the lifecycle's automerge and
approval knobs, Auto-run), so trust.py hashes them with the playbook and callers use them only once you approved it;
this module only reads, validates and layers. Stdlib-only leaf module (Tier 0): must not import any top-level
`scripts/*.py` module.
"""
from __future__ import annotations

import copy
import json
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any

from . import paths, state_io

FILE = ".greenlight/config.json"
LEGACY = ".greenlight.json"
CAP = 16 * 1024  # bytes, each file
OVERRIDES = "repos"  # $GREENLIGHT_HOME/repos/<stem>.json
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
PROMPT_CAP = 8192  # characters, one prompt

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
MANAGED: dict[str, str] = {"lifecycle.host": "Run agents on", "automation.autorun": "the Auto-run tab"}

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


def _prompts(raw: dict[str, Any], warn: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not (isinstance(k, str) and KIND_RE.fullmatch(k)):
            warn.append(f"prompts.{k}: a prompt's name is letters, digits, _ and - only")
        elif not isinstance(v, str):
            warn.append(f"prompts.{k}: expected string, got {type(v).__name__}")
        elif len(v) > PROMPT_CAP:
            warn.append(f"prompts.{k}: over {PROMPT_CAP} characters")
        elif v.strip():
            out[k] = v
    return out


def _automation(raw: dict[str, Any], warn: list[str]) -> dict[str, Any]:
    sec = _keys(raw, AUTOMATION_SCHEMA, "automation.", warn)
    if "autorun" in sec:
        gates = {k: g for k, g in sec["autorun"].items()
                 if isinstance(k, str) and KIND_RE.fullmatch(k) and isinstance(g, int) and not isinstance(g, bool) and 0 <= g < 16}
        if len(gates) != len(sec["autorun"]):
            warn.append("automation.autorun: expected {kind: gate number}")
        sec["autorun"] = gates
    return sec


def _commands(raw: list[Any], warn: list[str]) -> list[dict[str, Any]]:
    ok = [c for c in raw if isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("run"), str)]
    if len(ok) != len(raw):
        warn.append("commands: each entry is {\"name\": string, \"run\": string, \"agent\"?: bool}")
    return ok


_SECTIONS = {"appearance": _appearance, "lifecycle": _lifecycle, "prompts": _prompts, "automation": _automation}


def validate_repo_config(cfg: Any) -> tuple[dict[str, Any], list[str]]:
    """(the valid part of cfg, warnings): unknown keys, wrong types and bad values are dropped and named."""
    if not isinstance(cfg, dict):
        return {}, [f"expected a JSON object, got {type(cfg).__name__}"]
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


# ---- reading files

def _sig(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def read_file(f: str | Path, root: str | Path | None = None) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """(valid object or None when missing/refused, warnings). Refuses a symlink, one under root reached through a
    symlinked folder out of root, a non-file, one over CAP, bad JSON."""
    p = Path(f)
    try:
        lst = os.lstat(p)
    except OSError:
        return None, ()
    if stat.S_ISLNK(lst.st_mode):
        return None, (f"{p.name}: a symlink, not read",)
    if root is not None and not os.path.realpath(p).startswith(os.path.realpath(root).rstrip("/") + "/"):
        return None, (f"{p.name}: outside the checkout, not read",)
    if not stat.S_ISREG(lst.st_mode):
        return None, (f"{p.name}: not a file",)
    if lst.st_size > CAP:
        return None, (f"{p.name}: over {CAP // 1024} KB, not read",)
    key = str(p)
    with _LOCK:
        hit = _CACHE.get(key)
    if hit and hit[0] == _sig(lst):
        return copy.deepcopy(hit[1]), hit[2]
    try:
        with open(p, "rb") as fh:
            data = fh.read(CAP + 1)
        raw = json.loads(data) if len(data) <= CAP else None
    except (OSError, ValueError):
        return None, (f"{p.name}: not valid JSON",)
    if raw is None:
        return None, (f"{p.name}: over {CAP // 1024} KB, not read",)
    clean, warn = validate_repo_config(raw)
    res = (clean, tuple(warn))
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = (_sig(lst), clean, res[1])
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
        out = merge(out, obj)
    return out


def global_config() -> dict[str, Any]:
    """Your raw ~/.greenlight/config.json: only the keys you set (no defaults merged in)."""
    raw = state_io.stat_cached_json(paths.state_path("config.json"), default=None)
    return raw if isinstance(raw, dict) else {}


# ---- your per-repo overrides

def stems(project: str | None) -> list[str]:
    """Override file names for a repo, most specific first: org/repo → [org__repo, repo]; a path → its last part."""
    s = str(project or "").strip()
    parts = [p for p in s.strip("/").split("/") if p and not p.startswith(".")]
    if s.startswith(("/", "~")):
        parts = parts[-1:]
    names = (["__".join(parts)] if len(parts) > 1 else []) + (parts[-1:] if parts else [])
    return [n for n in names if STEM_RE.fullmatch(n)]


def override_dir() -> Path:
    return paths.state_path(OVERRIDES)


def override_file(project: str | None) -> Path | None:
    """The first of stems(project) that exists in override_dir(), else None."""
    d = override_dir()
    if not d.is_dir():
        return None
    return next((f for f in (d / f"{n}.json" for n in stems(project)) if f.is_file()), None)


def read_override(project: str | None) -> dict[str, Any]:
    """Your override for the repo, {} when you have none. Validated like the repo's file."""
    f = override_file(project)
    if f is None:
        return {}
    obj, _ = read_file(f)
    return obj or {}


_REMOTE_RE = re.compile(r'^\[remote "([^"]+)"\]\s*$((?:\n(?!\[).*)*)', re.M)


def _remote_path(url: str) -> str:
    u = url.strip()
    if "://" in u:
        u = u.split("://", 1)[1].split("/", 1)[1] if "/" in u.split("://", 1)[1] else ""
    elif re.fullmatch(r"(?:[\w.-]+@)?[^:/]+:.+", u):
        u = u.split(":", 1)[1]
    return re.sub(r"\.git/?$", "", u).strip("/")


def project_of(main: str | Path | None) -> str:
    """org/repo from the main checkout's origin (else upstream, else its only remote) in .git/config, read without git;
    else the folder's name. "" for no path."""
    if not main:
        return ""
    cfg = Path(main) / ".git" / "config"
    try:
        text = cfg.read_text(errors="replace")[:65536] if cfg.is_file() else ""
    except OSError:
        text = ""
    urls = {m[1]: u[1] for m in _REMOTE_RE.finditer(text) if (u := re.search(r"^\s*url\s*=\s*(\S+)", m[2], re.M))}
    url = urls.get("origin") or urls.get("upstream") or (next(iter(urls.values())) if len(urls) == 1 else "")
    return _remote_path(url) or Path(main).name


def override_for(main: str | Path | None, project: str | None = None) -> dict[str, Any]:
    """Your override for the repo whose main checkout is main (project, when the caller knows it, saves a read)."""
    if not override_dir().is_dir():
        return {}
    return read_override(project or project_of(main))


def _path_get(obj: Any, key: str) -> tuple[bool, Any]:
    for part in key.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return False, None
        obj = obj[part]
    return True, obj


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


def set_override(stem: str, key: str, value: Any = None, *, reset: bool = False) -> tuple[dict[str, Any], list[str]]:
    """Set (or with reset, remove) one dotted key in your override $GREENLIGHT_HOME/repos/<stem>.json, 0600, atomically.
    Returns (the override now, warnings). ValueError when the result doesn't validate or the key is managed elsewhere."""
    if not STEM_RE.fullmatch(stem) or stem.startswith("."):
        raise ValueError("bad repo")
    if key in MANAGED and not reset:
        raise ValueError(f"{key}: set it in {MANAGED[key]}")
    f = override_dir() / f"{stem}.json"
    with state_io.file_lock(override_dir() / ".lock", mode=0o600):
        cur, _ = read_file(f) if f.exists() else ({}, ())
        cur = cur or {}
        if reset:
            _path_del(cur, key)
        else:
            _path_set(cur, key, value)
        clean, warn = validate_repo_config(cur)
        if warn and not reset:
            raise ValueError("; ".join(warn))
        if not clean:
            f.unlink(missing_ok=True)
        else:
            text = json.dumps(clean, indent=2, sort_keys=True) + "\n"
            if len(text.encode()) > CAP:
                raise ValueError(f"your override for this repo would be over {CAP // 1024} KB")
            state_io.write_private_atomic(f, text)
    return clean, warn


# ---- layering: what applies

def section(name: str, root: str | Path, main: str | Path | None = None, project: str | None = None,
            *, also: tuple[str, ...] = ()) -> dict[str, Any]:
    """One object section (web, ios, macos) as it applies to the checkout at root, lowest first: the main checkout's
    files, root's own (a worktree's branch), your config.json's section (only what you set), your override's. Each
    layer's section updates the one below key by key; also: sections read before it at each layer (macos: ios first).
    Env comes last, in the callers that read it."""
    names = (*also, name)
    layers: list[dict[str, Any]] = []
    if main and os.path.realpath(main) != os.path.realpath(root):
        layers.append(read_repo(main) or {})
    layers += [read_repo(root) or {}, global_config(), override_for(main or root, project)]
    out: dict[str, Any] = {}
    for layer in layers:
        for n in names:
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
    own = override_for(main, project) if main else {}
    if repo is None and not own:
        return None
    out = merge(repo or {}, own)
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
_FIXED_ROWS: tuple[str, ...] = ("name", "setup", "teardown", "appearance.theme", *_LC_KEYS, "automation.autorun", "commands", "hosts",
                                "web", "ios", "macos")


def _kind_of(key: str) -> str:
    if key in ENUMS:
        return "enum"
    if key.split(".", 1)[-1] in ("auto_ready", "auto_merge", "auto_stack", "human_approval"):
        return "bool"
    if key in ("automation.autorun", "commands", "hosts", "web", "ios", "macos", "look"):
        return "json"
    return "text"


def _playbook_value(k: str, opts: dict[str, str]) -> tuple[bool, Any]:
    """A lifecycle knob as the lifecycle document's Options set it: (present, typed value)."""
    v = opts.get(_OPT[k])
    if k in ("auto_ready", "auto_merge", "auto_stack"):
        if v is not None:
            return True, v.strip().lower() not in ("false", "no", "off", "0")
        return ("automerge" in opts, True) if k != "auto_stack" else (False, None)
    if k == "human_approval":
        hv = (v or "").strip().lower()
        if hv in ("true", "false"):
            return True, hv == "true"
        return ("no_human_approval" in opts, False)
    if k == "review_bot" and v is not None:
        return True, None if v.strip().lower() in ("", "none") else v.strip()
    return (v is not None, v)


def _layers_for(key: str, ctx: dict[str, Any]) -> list[tuple[str, bool, Any]]:
    """[(source, present, value)] lowest first for one key."""
    out: list[tuple[str, bool, Any]] = [("built-in", key in BUILTIN, BUILTIN.get(key))]
    held = key.split(".", 1)[0] in GATED and not ctx["trusted"]
    has, val = _path_get(ctx["repo"], key)
    out.append(("repo (not approved)" if held else "repo", has and not held, val))
    if gk := GLOBAL_KEYS.get(key):
        out.append(("global", gk in ctx["global"], ctx["global"].get(gk)))
    if key in _LC_KEYS and key.split(".", 1)[1] in _OPT:
        has, val = _playbook_value(key.split(".", 1)[1], ctx["opts"])
        out.append((ctx["opts_src"], has, val))
    if key == "automation.autorun":
        out.append(("you", ctx["autorun"] is not None, ctx["autorun"]))
    else:
        has, val = _path_get(ctx["own"], key)
        out.append(("you", has, val))
    return out


def _row(key: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    layers = _layers_for(key, ctx)
    on = [(src, v) for src, has, v in layers if has]
    has_repo, repo_val = _path_get(ctx["repo"], key)
    has_own, own_val = _path_get(ctx["own"], key)
    if not on and not has_repo and key not in _FIXED_ROWS:
        return None
    value: Any = None
    if _kind_of(key) == "json" and key in ("web", "ios", "macos"):
        for _, v in on:
            value = {**(value or {}), **(v if isinstance(v, dict) else {})}
    elif on:
        value = on[-1][1]
    row: dict[str, Any] = {"key": key, "value": value, "source": on[-1][0] if on else "unset", "kind": _kind_of(key),
                           "gated": key.split(".", 1)[0] in GATED}
    if has_repo:
        row["repo"] = repo_val
    if has_own:
        row["yours"] = own_val
    if key in ENUMS:
        row["choices"] = list(ENUMS[key])
    if key in MANAGED:
        row["managed"] = MANAGED[key]
    if row["gated"] and has_repo and not ctx["trusted"]:
        row["held"] = True
    return row


def explain(main: str | Path | None, project: str | None = None, *, trusted: bool = False, opts: dict[str, str] | None = None,
            opts_yours: bool = False, prompt_kinds: tuple[str, ...] = (), autorun: dict[str, Any] | None = None) -> dict[str, Any]:
    """Every key's effective value for the repo, where it came from (built-in, repo, global, lifecycle, you), the repo's
    value and yours. trusted: trust.py approved the repo's GATED sections (else they show as held, and don't apply).
    opts: the lifecycle document's Options; autorun: your Auto-run entry for the repo (None: none)."""
    repo = read_repo(main) or {}
    own = override_for(main, project) if main else {}
    ctx = {"repo": repo, "own": own, "global": global_config(), "trusted": trusted, "opts": opts or {},
           "opts_src": "you (lifecycle)" if opts_yours else "lifecycle", "autorun": autorun}
    kinds = list(dict.fromkeys([*prompt_kinds, *(repo.get("prompts") or {}), *(own.get("prompts") or {})]))
    colors = [f"appearance.colors.{m}.{k}" for m in MODES for k in COLOR_KEYS]
    keys = [*_FIXED_ROWS[:4], *colors, *_FIXED_ROWS[4:], *(f"prompts.{k}" for k in kinds)]
    rows = [r for k in keys if (r := _row(k, ctx))]
    warnings = [w for _, _, ws in repo_layers(main) for w in ws]
    if (f := override_file(project or project_of(main))) is not None:
        warnings += [f"your override: {w}" for w in read_file(f)[1]]
    return {"keys": rows, "warnings": warnings, "files": [rel for rel, _, _ in repo_layers(main)],
            "override": str(f) if f is not None else ""}
