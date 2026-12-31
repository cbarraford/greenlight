"""Which workspace backend greenlight drives, and the one contract every backend implements.

    name()          the backend in use: GREENLIGHT_ADE, else config.json's "ade", else DEFAULT
    get(name=None)  that backend's module (ade_<module>.py)
    dispatch(b, *args)  an `orca …`-shaped call (greenlight.py ade, and every core caller today) answered by b's contract

`native` is Greenlight's engine: Worktrunk worktrees, the app's tmux server (`tmux -L greenlight`), repos.json and
goals.json (ade_basement.py; `basement` is its old name). Orca, cmux, herdr and T3 adapters remain only as read-only
sources for importers.py. external.py sees agents another app runs, so Greenlight avoids their active worktrees.

The contract (what core code may ask of a backend; rows are in Orca's worktree/terminal shape, the one the scan reads):

    worktrees()                         [worktree row]: path, branch, repoId, comment (the goal), agents, …
    terminals()                         [{handle, worktreeId, agentIdentity, lastOutputAt, …}]
    read(handle, limit, join=False)     {"terminal": {handle, tail, draft}}
    send(handle, text, enter)           type text into a terminal; enter submits it as one message
    launch(worktree_id, agent, prompt)  {"terminal": {handle, …}}: a new agent session in that worktree
    set_goal(worktree_id, goal)         the workspace's goal ("" clears it)
    remove(worktree_id, force=False[, hooks=True])    delete the workspace's worktree (never its branch)
    create(repo, name, base=None, comment="", agent=None, prompt=""[, hooks=True])  {"worktree": {id, path}}
                                        hooks: the repo's trusted .greenlight.json setup/teardown (trust.py); `--hooks off` skips
    repos()                             {"repos": [repo row]}

Stdlib only; no greenlight import at module level (greenlight imports this; ade_orca imports greenlight lazily).
"""
import importlib
import json
import os
from pathlib import Path

import ade_common
from _gl import state_io

DEFAULT = "native"
ALIASES = {"basement": "native"}
MODULES = {"native": "ade_basement", "orca": "ade_orca", "cmux": "ade_cmux", "herdr": "ade_herdr", "t3": "ade_t3"}
NAMES = tuple(MODULES)
LEGACY = ("orca", "cmux", "herdr", "t3")  # import sources, never live workspace backends


def _home():
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def _config_raw_ade():
    try:
        cfg = json.loads((_home() / "config.json").read_text())
    except (OSError, ValueError):
        return None
    return cfg.get("ade") if isinstance(cfg, dict) else None


def canonical(n):
    """A backend name as written (any case, an alias) → its name in NAMES, else None."""
    n = (n or "").strip().lower() if isinstance(n, str) else ""
    n = ALIASES.get(n, n)
    return n if n in MODULES else None


def name(migrate=True):
    """The native backend. Older ADE selections are migrated; importers still read those sources."""
    env = os.environ.get("GREENLIGHT_ADE")
    if env:
        if not (n := canonical(env)):
            raise RuntimeError(f"GREENLIGHT_ADE={env!r}: use native")
        if n != DEFAULT:
            raise RuntimeError(f"GREENLIGHT_ADE={env!r}: live ADE backends are retired; use greenlight.py import")
        return DEFAULT
    if migrate:
        raw = _config_raw_ade()
        if canonical(raw if isinstance(raw, str) else None) in LEGACY:
            _migrate_config()
        elif raw in (None, ""):
            settle()
    return DEFAULT


def _migrate_config():
    """Persist the native selection without changing any other user settings."""
    f = _home() / "config.json"
    try:
        with state_io.file_lock(f.with_suffix(".lock")):
            cfg = json.loads(f.read_text())
            if isinstance(cfg, dict) and canonical(cfg.get("ade")) in LEGACY:
                cfg["ade"] = DEFAULT
                cfg["ade_set_because"] = "live ADE backends retired; import remains available"
                state_io.write_json_atomic(f, cfg, indent=1)
    except (OSError, ValueError):
        pass


def config_ok():
    """False when config.json sets an "ade" that names no backend (doctor says so)."""
    raw = _config_raw_ade()
    return raw in (None, "") or bool(canonical(raw if isinstance(raw, str) else None))


def settle():
    """Record the native backend for an install that never chose one."""
    home = _home()
    n = DEFAULT
    f = home / "config.json"
    why = "Worktrunk workspaces with Greenlight agent sessions"
    try:
        with state_io.file_lock(f.with_suffix(".lock")):  # decide.set_conf's lock: one writer at a time
            cfg = json.loads(f.read_text()) if f.exists() else {}
            if isinstance(cfg, dict) and not cfg.get("ade"):  # absent only: a typo stays the user's to fix
                state_io.write_json_atomic(f, {**cfg, "ade": n, "ade_set_because": why}, indent=1)
    except (OSError, ValueError):
        pass  # can't write it (or not settings we can add to): the same answer next time, from the same facts
    return n


def get(n=None):
    """The backend module for n (default: the one in use); KeyError for a name that isn't one."""
    c = canonical(n) if n else name()
    if not c:
        raise KeyError(f"no ADE backend {n!r}")
    return importlib.import_module(MODULES[c])


class Usage(ValueError):
    """A call missing a flag its verb needs, or naming no verb at all: the caller's mistake, not a crash."""


HELP = """greenlight.py ade <noun> <verb> [--flag value ...]   (prints JSON; <id> is a workspace's path)

  repo list
  worktree list | ps
  worktree show   --worktree id:<id>
  worktree create --repo id:<repo path> --name <branch> [--comment "<goal>"] [--agent <agent>|auto] [--prompt "<brief>"]
                  [--base-branch <ref>] [--model <id>] [--effort <level>] [--change "<what the user asked to change>"]
  worktree set    --worktree id:<id> --comment "<goal>"
  worktree rm     --worktree id:<id> [--force]
  agent launch    --worktree id:<id> [--agent <agent>|auto] [--prompt "<brief>"] [--model <id>] [--effort <level>]
  terminal list
  terminal read   --terminal <handle> [--limit <lines>]
  terminal send   --terminal <handle> --text "<text>" [--enter]"""


NEEDS = {("terminal", "read"): ("terminal",), ("terminal", "send"): ("terminal",), ("worktree", "create"): ("repo", "name"),
         ("worktree", "set"): ("worktree",), ("worktree", "rm"): ("worktree",), ("worktree", "remove"): ("worktree",),
         ("agent", "launch"): ("worktree",)}
CALLS = "worktree ps|list|show|create|set|rm, terminal list|read|send, agent launch, repo list (`greenlight.py ade --help` has their flags)"


def dispatch(b, *args):
    """An `orca <noun> <verb> --flag v …` call answered through backend b's contract, in Orca's JSON shape."""
    if len(args) < 2:
        raise Usage(f"say what to do: {CALLS}")
    noun, verb, f = *args[:2], ade_common.flags(args[2:])
    if missing := [k for k in NEEDS.get((noun, verb), ()) if f.get(k) in (None, True, "")]:  # True: no value after it; "": --k= or --k ''
        raise Usage(f"{noun} {verb} needs " + " and ".join(f"--{k} <value>" for k in missing))
    wid = str(f.get("worktree", "")).removeprefix("id:")
    if noun == "worktree" and verb in ("ps", "list"):
        if f.get("display") and hasattr(b, "display_listing"):
            return b.display_listing()
        if f.get("with-terminals") and hasattr(b, "scan_listing"):
            return b.scan_listing()
        return {"worktrees": b.worktrees()}
    if noun == "worktree" and verb == "show" and hasattr(b, "show"):
        return {"worktree": b.show(wid)}
    if noun == "terminal" and verb == "list":
        return {"terminals": b.terminals()}
    if noun == "terminal" and verb == "read":
        if "join-wrapped" in f:
            return b.read(f["terminal"], f.get("limit", 200), join=True)
        return b.read(f["terminal"], f.get("limit", 200))
    if noun == "terminal" and verb == "send":
        b.send(f["terminal"], f.get("text", ""), "enter" in f)
        return {}
    if noun == "agent" and verb == "launch":
        # model: a routed one (config `routing`) or a prompt's own pick (dash.prompt_agent), as is effort
        return b.launch(wid, f.get("agent") or ade_common.default_agent(), f.get("prompt", ""),
                        **{k: f[k] for k in ("model", "effort", "subscription") if isinstance(f.get(k), str) and f[k]})
    if noun == "worktree" and verb == "set":  # board status and MR links are Orca-only
        if "comment" in f:
            b.set_goal(wid, f["comment"] if isinstance(f["comment"], str) else "")
        return {}
    off = {"hooks": False} if f.get("hooks") == "off" else {}  # --hooks off: the caller ran (or skipped) the repo's hook itself
    if noun == "worktree" and verb in ("rm", "remove"):
        b.remove(wid, force="force" in f, **off)
        return {"removed": wid}
    if noun == "worktree" and verb == "create":
        comment = f.get("comment")
        launch_kw = {k: f[k] for k in ("model", "effort", "subscription") if isinstance(f.get(k), str) and f[k]}
        return b.create(str(f["repo"]).removeprefix("id:"), f["name"], f.get("base-branch") or f.get("base"),
                        comment if isinstance(comment, str) else "", f.get("agent") or None, f.get("prompt") or "", **off, **launch_kw)
    if noun == "repo" and verb == "list":
        return b.repos()
    raise RuntimeError(f"{noun} {verb} has no {getattr(b, 'NAME', 'backend')} equivalent; there is: {CALLS}")


def call(*args, n=None):
    """Dispatch live workspace operations only through the native backend."""
    if n is not None:
        c = canonical(n)
        if not c:
            raise KeyError(f"no ADE backend {n!r}")
        if c != DEFAULT:
            raise RuntimeError(f"{n} is an import source, not a live workspace backend")
    return get(n).call(*args)
