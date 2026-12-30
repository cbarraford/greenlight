"""Finding the CLIs greenlight runs (wt, tmux, gh, glab, agents) when its PATH is a bare one.

The app starts the backend over ssh or launchd, and the automations under systemd: none of those read the shell
profile that puts ~/.local/bin (pipx, uv tool, the Worktrunk installer), Homebrew, ~/.cargo/bin or a Node version
manager's folder (`npm i -g @openai/codex` under nvm) on PATH.
ensure_path() appends those folders to os.environ's PATH, so every subprocess finds them; find() resolves one tool to
an absolute path, config.json's "bins" ({"wt": "/path/to/wt"}) first.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from pathlib import Path


def _shutil():
    m = globals().get("shutil")
    if m is None:
        import shutil as mod

        globals()["shutil"] = mod
        return mod
    return m


def __getattr__(name):
    if name == "shutil":
        return _shutil()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Where `npm i -g` (or mise, asdf, `pnpm add -g`) puts an agent when Node isn't the system's own. A `*` is one folder per Node version. Setup.swift's nodeDirs
# is the same list.
NODE_DIRS = (
    "~/.npm-global/bin",
    "~/.volta/bin",
    "~/.bun/bin",
    "~/.local/share/fnm/aliases/default/bin",
    "~/.nvm/versions/node/*/bin",
    "~/.local/share/mise/shims",
    "~/.asdf/shims",
    "~/Library/pnpm/bin",  # pnpm 11 and later; before that, the folder itself
    "~/Library/pnpm",
    "~/.local/share/pnpm/bin",
    "~/.local/share/pnpm",
    "~/.claude/bin",  # harness.binary()'s own fallback: here too, or the older copy below, once on PATH, is found before it
    "~/.claude/local",  # Claude Code's older npm install, reached in a terminal only through an alias. Last: often a leftover
)

# Per-user and package-manager bin folders a login shell usually adds. Appended after the PATH's own entries.
DIRS = (
    "~/.local/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "~/.cargo/bin",
    "/opt/local/bin",
    "~/.nix-profile/bin",
    "/nix/var/nix/profiles/default/bin",
    "~/bin",
    *NODE_DIRS,
)


def _versions(pattern):
    """The folders a `*` pattern matches: nvm's default version first when its alias names one, then the newest first."""
    import glob

    try:
        default = Path("~/.nvm/alias/default").expanduser().read_text().strip().lstrip("v")
    except (OSError, ValueError, RuntimeError):
        default = ""

    def key(d):
        v = tuple(int(n) for n in re.findall(r"\d+", os.path.basename(os.path.dirname(d))))
        return [str(n) for n in v[: default.count(".") + 1]] == default.split("."), v

    return sorted(glob.glob(pattern), key=key, reverse=True)


def _dirs():
    return [d for p in map(os.path.expanduser, DIRS) for d in (_versions(p) if "*" in p else [p])]


def is_executable(p):
    return bool(p) and os.path.isfile(p) and os.access(p, os.X_OK)


def _clean_override(val):
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return None
    s = os.path.expanduser(s)
    if os.sep in s and not os.path.isabs(s):
        return None
    return s


_CONF_LOCK = threading.Lock()
_CONF_CACHE: dict[str, tuple[tuple[int, int, int, int, int], dict[str, object] | None]] = {}


def _bins_config() -> dict[str, object] | None:
    # diag.home()'s lookup, repeated: diag imports bins, so bins can't import diag; open+fstat avoids extra stat() calls
    cfg = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight") / "config.json"
    cfg_key = str(cfg)
    try:
        with cfg.open("rb") as fh:
            st = os.fstat(fh.fileno())
            sig = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
            with _CONF_LOCK:
                cached = _CONF_CACHE.get(cfg_key)
                if cached is not None and cached[0] == sig:
                    return cached[1]
            data = fh.read()
    except OSError:
        with _CONF_LOCK:
            _CONF_CACHE.pop(cfg_key, None)
        return None
    try:
        raw = json.loads(data).get("bins")
    except (ValueError, AttributeError):
        with _CONF_LOCK:
            _CONF_CACHE.pop(cfg_key, None)
        return None
    conf = raw if isinstance(raw, dict) else None
    with _CONF_LOCK:
        if len(_CONF_CACHE) >= 32:
            _CONF_CACHE.clear()
        _CONF_CACHE[cfg_key] = (sig, conf)
    return conf


def configured(name):
    """config.json's bins.<name>, "~" expanded; None when unset, invalid, or relative."""
    conf = _bins_config()
    return _clean_override(conf.get(name)) if conf is not None else None


def find(name, env=None, override=None):
    """An absolute path to the CLI name, or None: override, $env (when named and set), config.json's bins.<name>,
    the PATH, then DIRS. An override that isn't executable is still returned, so the error names it instead of a PATH lookalike."""
    ov = _clean_override(override) or _clean_override(os.environ.get(env) if env else None) or configured(name)
    if ov:  # a bare name ("wt-nightly") is looked up; an absolute path is taken as is
        return ov if os.sep in ov else _lookup(ov) or ov
    return _lookup(name)


def _lookup(name):
    return _shutil().which(name) or next((p for d in _dirs() if is_executable(p := os.path.join(d, name))), None)


def _abs_executable(p):
    return bool(p) and os.path.isabs(p) and is_executable(p)


def python():
    """An absolute path to a stable Python matching this runtime, or None.

    Prefers config.json's bins.python3, then a `python3` on PATH or in DIRS resolving to sys.executable
    (e.g. /opt/homebrew/bin/python3 instead of a versioned Cellar path), then sys.executable itself.
    """
    ov = configured("python3")
    if ov:
        p = ov if os.sep in ov else _lookup(ov)
        if _abs_executable(p):
            return p
    exe = sys.executable or ""
    if not _abs_executable(exe):
        p = _lookup("python3")
        return p if _abs_executable(p) else None
    exe_real = os.path.realpath(exe)
    candidates = (_shutil().which("python3"), *(os.path.join(d, "python3") for d in _dirs()))
    for cand in candidates:
        if cand and _abs_executable(cand) and os.path.realpath(cand) == exe_real:
            return cand
    return exe


def python_script_cmd(script: str, *args: str) -> str:
    """Shell command running `script` with Greenlight's resolved Python, falling back to `python3` on PATH.

    Skips silently if `script` is gone; preserves the script's exit code via `exec`.
    """
    import shlex

    py = str(python() or "")
    return shlex.join([
        "/bin/sh", "-c",
        's=$1; p=$2; shift 2; if [ -f "$s" ]; then py=python3; if [ -f "$p" ] && [ -x "$p" ]; then py="$p"; fi; exec "$py" "$s" "$@"; fi',
        "_", script, py, *args,
    ])


def ensure_path(environ=None):
    """Append DIRS that exist and are missing to PATH (in os.environ, or the dict given); returns the new PATH.
    Also drops the variables that make `gh` colour the JSON we read."""
    environ = os.environ if environ is None else environ
    for name in ("CLICOLOR_FORCE", "GH_FORCE_TTY"):
        environ.pop(name, None)
    cur = [p for p in (environ.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin").split(os.pathsep) if p]
    seen = {p.rstrip(os.sep) or os.sep for p in cur}
    extra = [d for d in dict.fromkeys(_dirs()) if (d.rstrip(os.sep) or os.sep) not in seen and os.path.isdir(d)]
    environ["PATH"] = os.pathsep.join(cur + extra)
    return environ["PATH"]


def argv(cmd):
    """cmd with its program swapped for config.json's bins.<program>, when one is set; else unchanged (PATH finds it)."""
    if cmd and isinstance(cmd[0], str) and os.sep not in cmd[0] and (alt := configured(cmd[0])):
        return [alt if os.sep in alt else _lookup(alt) or alt, *cmd[1:]]
    return list(cmd)


def searched():
    """Where find() looks after the PATH, for an error message (no user paths: "~" stays unexpanded)."""
    return ", ".join(DIRS)
