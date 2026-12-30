"""The coding-agent CLIs greenlight runs headless: automations, the menubar chat, the dashboard's LLM calls.

  argv(name, text, model=, effort=, sid=, system=, stream=, images=) -> (cmd, stdin text)
  images: Chief sends Claude content blocks, Codex --image flags and Antigravity verified file reads
  allow: permission rules the user approved for this one turn (claude's --allowedTools, e.g. "Bash(orca host list)")
  settings: Chief read profile, translated per harness for chat only (chief_perms.profile)
  route(model, default) -> (harness, model or None): which harness runs a model id

Safe by default: claude only accepts edits, codex runs in its workspace-write sandbox, opencode
auto-rejects whatever asks permission, gemini auto-approves edits only (`--approval-mode auto_edit`).
config.json `harnesses.<name>.bypass: true` gives that one full access (unattended greenlight work
needs it: the chat and automations run shell commands).
pi has no permission gate at all, so it runs only once you set its bypass.
`harnesses.<name>.bin` overrides where the binary is, `harnesses.<name>.model` the model it runs when none is asked for
(workspace agents through Orca too: greenlight.orca_agent).

A model id picks its harness everywhere greenlight takes one (chat, automations, dashboard pages, suggestions, System One):
  claude-*                      Claude Code
  gpt-*, codex-*, o<N>          Codex (gpt-oss-* excepted)
  gemini-*, gpt-oss-*           agy (Antigravity)
  <harness>:<model>             that harness, that model: agy:claude-opus-5-5-high, codex:gpt-6-luna, opencode:p/m
  <harness>                     that harness's own default model
`harness.py models` lists what each installed harness offers, as JSON.
`harness.py limits` shows each harness's known usage limit; `harness.py limits --clear <harness>` lifts a recorded one
(say, agy's Claude-model quota out for days while its Gemini one is free), as a successful call would. A full window in
usage.json isn't recorded, so it stays until its reset (the output says so); a model it doesn't cover still routes.
"""
import contextlib
import functools
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import attach
import bins
import diag
import harness_limits
import harness_models
import phone_origin
import subscriptions
import update
import worktree_trust
from _gl import config_store as _gl_config_store, harnesses_gen, paths as _gl_paths
from _gl.state_io import write_private_atomic as _write_private_atomic
CONFIG = _gl_config_store.shared_config()
DEFAULT_AGENTS = _gl_config_store.DEFAULT_AGENTS
from harness_limits import (
    AGY_OAUTH_WAIT_RE as AGY_OAUTH_WAIT_RE,
    LIMIT_COOLDOWN as LIMIT_COOLDOWN,
    REASON_RES as REASON_RES,
    USAGE_STALE as USAGE_STALE,
    _window_applies as _window_applies,
    clear_limit as clear_limit,
    cli_never_ran as cli_never_ran,
    emit_fallback as emit_fallback,
    effective_model as effective_model,
    fallback_reason as fallback_reason,
    is_capped as is_capped,
    is_limit_error as is_limit_error,
    is_unavailable_error as is_unavailable_error,
    limit_lapsed as limit_lapsed,
    limits_status as limits_status,
    note_screen_limit as note_screen_limit,
    parse_fallback_flags as parse_fallback_flags,
    parse_fallback_spec as parse_fallback_spec,
    record_limit as record_limit,
    until_text as until_text,
)
from worktree_trust import (
    _REVIEW_BRANCH_RE as _REVIEW_BRANCH_RE,
    _canonical_path as _canonical_path,
    _is_foreign_base as _is_foreign_base,
    _save_worktree_ledger as _save_worktree_ledger,
    _worktree_identity as _worktree_identity,
    flag_untrusted_branch as flag_untrusted_branch,
    is_own_worktree as is_own_worktree,
    is_untrusted_checkout as is_untrusted_checkout,
    is_untrusted_create as is_untrusted_create,
    keep_untrusted_verdict as keep_untrusted_verdict,
    mark_own_worktree as mark_own_worktree,
    unflag_missing_branch as unflag_missing_branch,
    unmark_own_worktree as unmark_own_worktree,
    worktree_snapshot as worktree_snapshot,
)

_emit_fallback = emit_fallback
# safe/bypass: permission args. system: has a system-prompt flag (else it rides in the first message).
H: dict[str, dict[str, Any]] = {
    k: {"safe": list(v["safe"]) if v["safe"] is not None else None, "bypass": list(v["bypass"]), "system": v["system"]}
    for k, v in harnesses_gen.HARNESS_SPECS.items()
}
HAIKU = harnesses_gen.DEFAULT_FAST_MODEL  # the cheap default for background calls when Claude runs them
DEFAULT_AGY_MODEL = "gemini-4-neon-medium"
EFFORT_SUFFIX = re.compile(r"-(" + "|".join(s.lstrip("-") for s in harnesses_gen.EFFORT_SUFFIXES) + r")$")  # agy bakes effort into its model ids
ALIASES = dict(harnesses_gen.ALIASES)  # ADE-specific agent identifiers -> greenlight's harness name
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")  # fullmatch: ASCII-only safe session/conversation ID token (matches Swift & JS)
MODEL_RE = re.compile(r"[A-Za-z0-9][\w.:/-]{0,79}")  # fullmatch: a model id passed as --model/-m's value (never a flag)


def canonical(name):
    """Map ADE-specific agent names (e.g. Orca's 'antigravity') to greenlight's harness name."""
    if not isinstance(name, str):
        return name
    low = name.strip().lower()
    return ALIASES.get(low, low) if low in ALIASES or low in H else name


def split_capped(order, now=None):
    """harness_limits.split_capped with Orca's agent names mapped to harness names (antigravity → agy)."""
    return harness_limits.split_capped(order, now, canonical)


def uncapped_first(agents, now=None):
    """harness_limits.uncapped_first with Orca's agent names mapped to harness names (antigravity → agy)."""
    return harness_limits.uncapped_first(agents, now, canonical)


def harness_of(model):
    """The harness a model id runs on, or None when the id doesn't say (see the module docstring)."""
    if not model:
        return None
    if model in H:
        return model
    head, sep, _ = model.partition(":")
    if sep and head in H:
        return head
    if model.startswith(harnesses_gen.ROUTING_PREFIXES["agy"]):
        return "agy"
    if model.startswith(harnesses_gen.ROUTING_PREFIXES["claude"]):
        return "claude"
    if model.startswith(harnesses_gen.ROUTING_PREFIXES["codex"]) or re.fullmatch(r"o\d[\w.-]*", model):
        return "codex"
    return None


def route(model, default="claude"):
    """(harness, model id it gets or None for its default). The id picks the harness; an id that doesn't name one
    goes to `default` (config llm_harness for the dashboard's calls)."""
    h = harness_of(model)
    if h is None:
        return default, model or None
    if model == h:
        return h, None
    if model.startswith(h + ":"):
        return h, model[len(h) + 1:] or None
    return h, "gemini-4-neon-medium" if model == "gemini-4-neon" else model  # gemini-4-neon: an old saved choice


def conf(name):
    c = (CONFIG.get("harnesses") or {}).get(name)
    return c if isinstance(c, dict) else {}  # a hand-edited "codex": true mustn't take the board down


def binary(name):
    # harnesses.<name>.bin wins over bins.<name>; systemd/launchd/ssh PATHs miss the per-user install dirs, so bins also
    # looks in ~/.local/bin and the like, then ~/.<name>/bin (codex's, opencode's own installers)
    alt = os.path.expanduser(f"~/.{name}/bin/{name}")
    return bins.find(name, override=conf(name).get("bin")) or (alt if bins.is_executable(alt) else name)


def _cli_cap_key(b: str, flag: str) -> str | None:
    resolved = b if os.path.isabs(b) else shutil.which(b)
    if not resolved:
        return None
    try:
        st = os.stat(resolved)
    except OSError:
        return None
    return f"{os.path.realpath(resolved)}:{st.st_mtime_ns}:{st.st_size}:{flag}"


def _read_cli_caps() -> dict[str, bool]:
    try:
        raw = json.loads(_gl_paths.state_path("cli-caps.json").read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


@functools.lru_cache(maxsize=8)
def _takes_flag(b, flag, sub=""):
    """Whether the CLI at `b` (or its subcommand `sub`) lists `flag` in its --help (cached on disk by binary mtime+size)."""
    key = _cli_cap_key(b, f"{sub} {flag}" if sub else flag)
    if not key:
        return False
    caps = _read_cli_caps()
    if isinstance(caps.get(key), bool):
        return caps[key]
    try:
        res = subprocess.run([b, *([sub] if sub else []), "--help"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    supported = flag in (res.stdout or "")
    if res.returncode == 0 or supported:
        caps[key] = supported
        if len(caps) > 64:
            caps = dict(list(caps.items())[-32:])
        with contextlib.suppress(OSError):
            _write_private_atomic(_gl_paths.state_path("cli-caps.json"), json.dumps(caps) + "\n")
    return supported


def system_follows_resume(name):
    """Whether a resumed session reads the system flag again on every turn. Claude Code records the first turn's
    system prompt and replays it on --resume unless --system-prompt-snapshot is off; builds without that flag
    can't refresh it, so Chief resends changed instructions in the message instead."""
    if not H[name]["system"]:
        return False
    return name != "claude" or _takes_flag(binary(name), "--system-prompt-snapshot")


def permissions(name):
    """The permission args for a tool-using run of `name`, headless or interactive: its bypass ones when config.json sets
    harnesses.<name>.bypass to exactly true, else its safe ones (None: it has no sandbox)."""
    h = H[name]
    return h["bypass"] if conf(name).get("bypass") is True else h["safe"]


# Codex keeps declaring an exec function with every tool feature off. With code mode off and no filesystem it fails
# closed, and answer() drops a run whose event stream shows any tool item. --ignore-user-config drops user MCP servers.
_CODEX_TOOL_FEATURES = harnesses_gen.CODEX_TOOL_FEATURES
# Antigravity has no deny-everything rule ("*" and "*(*)" deny nothing): every tool it declares, by name. Its temp-dir
# reads pass allowNonWorkspaceAccess, so read_file is denied too. answer() drops a run that took any tool step.
_AGY_TOOLS = harnesses_gen.AGY_TOOLS

# Text generation permits no tools. Review permits only the supplied prompt (including the diff),
# so use the same stronger restriction in a fresh directory. A read-only shell can still read
# unrelated files, and approval defaults or an empty cwd alone enforce neither contract.
TEXT_CONTROLS: dict[str, list[str] | None] = {
    # Claude expands @file references before the model turn even with an empty tool list.
    "claude": ["--safe-mode", "--strict-mcp-config", "--disable-slash-commands", "--tools", "", "--no-session-persistence",
               "--settings", json.dumps({"permissions": {"deny": list(harnesses_gen.CLAUDE_DENY_TOOLS)}})],
    "codex": ["--ephemeral", "--ignore-user-config", "--ignore-rules", "--json", "-s", "read-only",
              "-c", 'approval_policy="never"', "-c", 'web_search="disabled"', "-c", 'default_permissions="none"',
              "-c", 'permissions.none.filesystem={":minimal"="none"}', *[a for f in _CODEX_TOOL_FEATURES for a in ("--disable", f)]],
    "agy": ["--disable-slash-commands", "--settings", json.dumps({
        "toolPermission": "request-review", "allowNonWorkspaceAccess": False,
        "permissions": {"allow": [], "deny": [f"{t}(*)" for t in _AGY_TOOLS]}})],
    "gemini": None,
    "opencode": None,
    "pi": None,
}
REVIEW_CONTROLS = {"claude": TEXT_CONTROLS["claude"]}


def _restricted_controls(name, review, sid, images, model, effort):
    perms = (REVIEW_CONTROLS if review else TEXT_CONTROLS).get(name)
    if perms is None:
        raise ValueError(f"{name} cannot enforce {'prompt-only review' if review else 'tool-free generation'}")
    if sid or images or any(v and not MODEL_RE.fullmatch(v) for v in (model, effort)):
        raise ValueError("restricted calls require fresh text input and valid model and effort names")
    return perms


def with_fork_session(cmd):
    """Insert `--fork-session` after `--resume <sid>` for a one-shot Claude session fork when supported."""
    if "--resume" in cmd and "--fork-session" not in cmd and _takes_flag(binary("claude"), "--fork-session"):
        idx = cmd.index("--resume") + 2
        return [*cmd[:idx], "--fork-session", *cmd[idx:]]
    return cmd


def argv(name, text, model=None, effort=None, sid=None, system=None, stream=False, images=(), tools=True, allow=(), settings=None, review=False):
    if name not in H:
        raise ValueError(f"unknown harness {name!r}: one of {', '.join(H)}")
    if images and name not in ("claude", "codex", "agy"):
        raise attach.Rejected(attach.IMAGE_ERROR)
    h = H[name]
    model = model or conf(name).get("model")
    if review or not tools:
        tools = False
        perms = _restricted_controls(name, review, sid, images, model, effort)
    else:
        perms = h["safe"] if settings else permissions(name)  # settings: a profile to run under, whatever harnesses.<name>.bypass says
        if perms is None:
            raise ValueError(f"{name} has no permission sandbox: set harnesses.{name}.bypass true in config.json to use it")
    if tools and settings and name == "claude" and perms == h["safe"]:
        perms = ["--permission-mode", "default"]
        if phone_origin.here():  # the user's own allow rules and MCP servers would let through what the phone may not do
            perms += ["--setting-sources", "", "--strict-mcp-config"]
    if tools and settings and name in ("codex", "agy") and perms == h["safe"]:
        import chief_perms  # noqa: PLC0415
        perms = chief_perms.chief_args(name, settings)
    if system and not h["system"] and not sid:
        text = system + "\n\n" + text
    opt = lambda flag, v: [flag, v] if v else []
    b = binary(name)
    if name == "claude":
        if images:
            content = [{"type": "text", "text": text}, *(attach.image_block(path) for path in images)]
            text = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
        cmd = [b, "-p", *perms, *(["--input-format", "stream-json"] if images else []),
               *(["--output-format", "stream-json", "--verbose", "--include-partial-messages"] if stream or images else []),
               *opt("--append-system-prompt", system),
               *(["--system-prompt-snapshot", "off"] if system and sid and system_follows_resume(name) else []),  # resumes only: no probe for a fresh call
               *opt("--model", model), *opt("--effort", effort), *opt("--resume", sid),
               *(["--settings", json.dumps(_with_claude_rm_guard(settings))] if tools else []),
               *(["--allowedTools", *allow] if allow and tools else [])]  # last: it takes every argument after it
    elif name == "codex":
        eff = codex_effort(model, effort)
        # Codex 0.180 warns on every run that the -c form is deprecated; older ones have no --effort
        effort_args = [] if not eff else ["--effort", eff] if _takes_flag(b, "--effort <", "exec") else ["-c", f"model_reasoning_effort={eff}"]
        cmd = [b, "exec", *(["resume", sid] if sid else []), "--skip-git-repo-check", *perms, *(["--json"] if stream else []),
               *opt("-m", model), *effort_args,
               *[f"--image={p}" for p in images or ()], "-"]  # --image=: its bare form takes every argument after it
    elif name == "opencode":
        cmd = [b, "run", *perms, *(["--format", "json"] if stream else []), *opt("-m", model), *opt("--variant", effort), *opt("-s", sid)]
    elif name == "gemini":
        cmd = [b, *perms, *(["--output-format", "stream-json"] if stream else []), *opt("-m", model), *opt("--resume", sid)]
    elif name == "agy":
        cmd = [b, *perms, "--input-format", "stream-json", "--output-format", "stream-json",
               *opt("--model", model), *opt("--effort", not EFFORT_SUFFIX.search(model or "") and effort), *opt("--conversation", sid)]
        if images:
            # agy stream-json accepts text blocks only. Chief checks the completed tool events.
            text += ("\nBefore answering, open each attached image with read_file or view_file using its absolute path. "
                     "If you cannot see the pixels, return the unreadable marker from the attachment instructions.")
        text = json.dumps({"event": "user", "message": {"role": "user", "content": text}}) + "\n"
    else:
        cmd = [b, "-p", *perms, *(["--mode", "json"] if stream else []), *opt("--model", model),
               *opt("--thinking", {"max": "xhigh"}.get(effort, effort)), *opt("--session", sid), *opt("--append-system-prompt", system)]
    return cmd, text




def mark_untrusted_worktree(path: str | None) -> None:
    worktree_trust.mark_untrusted_worktree(path, save_fn=_save_worktree_ledger)


def trust(name, cwd, *, trusted=None):
    canon = canonical(name)
    return worktree_trust.trust_args(canon, cwd, bypass=conf(canon).get("bypass") is True, trusted=trusted)

def ask_hook(name):
    """claude's one --settings for an interactive launch (none for other agents): a Stop hook that sends a plain-text
    question back to AskUserQuestion (agent_hook.py --claude-stop-ask), lifecycle relay hooks, and with
    harnesses.claude.bypass on, skipDangerousModePermissionPrompt, so bypass mode's one-time warning can't stall a launch.
    Both hold for this session only (never written to settings.json). One --settings, not two, so neither can replace the
    other. Interactive launches only: headless runs (chat.py) have no such tool, and -p shows no warning."""
    if name != "claude":
        return []
    return ["--settings", _hook_settings(conf(name).get("bypass") is True)]


def _claude_rm_guard_hook(hook: str | None = None) -> dict[str, Any]:
    """PreToolUse Bash hook blocking recursive rm on ~/.greenlight, unguarded variable paths, and root paths.

    Fails open only if the script file was removed (a missing checkout must not wedge every Bash call with exit 2);
    a live script's exit 2 denial is preserved via `exec`. Prefers Greenlight's resolved Python (3.12+) when present
    and falls back to `python3` on PATH.
    """
    path = hook or str(update.stable_script("agent_hook.py", __file__))
    return {"type": "command", "command": bins.python_script_cmd(path, "--claude-guard-rm")}


def _with_claude_rm_guard(settings: Mapping[str, Any] | None, *, hook: str | None = None) -> dict[str, Any]:
    """Merge the PreToolUse Bash rm-guard hook into Claude's `--settings` without mutating caller state."""
    merged: dict[str, Any] = dict(settings) if settings else {}
    hooks = dict(merged.get("hooks") or {})
    pre = list(hooks.get("PreToolUse") or [])
    if not any(
        isinstance(g, dict) and g.get("matcher") == "^Bash$"
        and any("--claude-guard-rm" in str(h.get("command") or "") for h in (g.get("hooks") or ()) if isinstance(h, dict))
        for g in pre
    ):
        pre.append({"matcher": "^Bash$", "hooks": [_claude_rm_guard_hook(hook)]})
    hooks["PreToolUse"] = pre
    merged["hooks"] = hooks
    return merged


@functools.lru_cache(maxsize=2)
def _hook_settings(bypass: bool) -> str:
    # Only the bypass preference varies. Keep the cached string immutable and each argv fresh.
    hook = str(update.stable_script("agent_hook.py", __file__))  # through `current`: this version's folder goes a day after a swap
    # fail open: a stale agent_hook.py without the flag exits 2, which a Stop hook reads as "keep going"
    cmd = bins.python_script_cmd(hook, "--claude-stop-ask") + " || true"
    def relay(event: str) -> dict[str, Any]:
        return {"type": "command", "command": bins.python_script_cmd(hook, "--relay", event) + " || true", "timeout": 2}

    settings: dict[str, Any] = _with_claude_rm_guard({"hooks": {
        "SessionStart": [{"hooks": [relay("start")]}],
        "UserPromptSubmit": [{"hooks": [relay("submit")]}],
        "PermissionRequest": [{"hooks": [relay("permission")]}],
        "PreToolUse": [{"matcher": "^AskUserQuestion$", "hooks": [relay("question")]}],
        "PostToolUse": [{"matcher": "^(Edit|Write|MultiEdit|NotebookEdit)$", "hooks": [relay("edit"), relay("artifact")]}],
        "Stop": [{"hooks": [{"type": "command", "command": cmd}, relay("stop")]}],
    }}, hook=hook)
    if bypass:
        settings["skipDangerousModePermissionPrompt"] = True
    return json.dumps(settings)


def model_args(name, model=None, effort=None):
    """The model and effort args an interactive `name` takes (model: config's harnesses.<name>.model when none is asked for)."""
    model = model or conf(name).get("model")
    out = [{"codex": "-m", "opencode": "-m", "gemini": "-m"}.get(name, "--model"), model] if model else []
    if effort in EFFORTS:  # ponytail: claude, codex, agy only (their --help checked); opencode, gemini, pi keep their own effort
        if name == "codex":
            out += ["-c", f"model_reasoning_effort={codex_effort(model, effort)}"]
        elif name == "claude" or name == "agy" and not EFFORT_SUFFIX.search(model or ""):
            out += ["--effort", effort]
    return out


def interactive_flags(name, cwd=None, model=None, effort=None, trust_cwd=None):
    """A fresh list for one worktree. A display needs the flags without a binary lookup or a prompt."""
    name = canonical(name)
    if name not in H:
        raise ValueError(f"unknown harness {name!r}: one of {', '.join(H)}")
    if model is not None and (not isinstance(model, str) or not MODEL_RE.fullmatch(model)):
        raise ValueError(f"invalid model {model!r}")
    perms = list(permissions(name) or [])  # pi has no gate: it runs as it always has, with you watching its terminal
    if name == "gemini" and (trust_cwd is False or cwd or conf(name).get("bypass") is not True):
        perms = [a for a in perms if a != "--skip-trust"]  # trust() adds it back for a folder it trusts; no folder: bypass only
    return [*perms, *trust(name, cwd, trusted=trust_cwd), *ask_hook(name), *model_args(name, model, effort)]


def interactive(name, prompt, cwd=None, model=None, effort=None, trust_cwd=None):
    """The command line that starts `name` in a terminal (in cwd) with a first prompt (opencode's positional is a project dir;
    gemini's positional runs headless when stdin isn't a TTY, and agy takes -i/--prompt-interactive for an initial prompt;
    dash-prefixed prompts attach with =form to avoid option parsing while other prompts stay separate so yargs preserves outer quotes,
    and agy gets a leading space because its post-parse guard rejects any dash-prefixed value matching a flag name even with =).
    It carries the same permission args as a headless run, and trust(name, cwd, trusted=trust_cwd). model (a routed one,
    e.g. config `routing`) wins over harnesses.<name>.model; it must look like a model id, never a flag."""
    name = canonical(name)
    flags = interactive_flags(name, cwd, model, effort, trust_cwd)
    base = [binary(name), *flags]
    if not prompt:
        return base
    flag = {"opencode": ("--prompt", "--prompt"), "gemini": ("-i", "--prompt-interactive"), "agy": ("-i", "--prompt-interactive")}.get(name)
    if flag:
        plain_flag, eq_flag = flag
        if prompt.startswith("-"):
            return [*base, f"{eq_flag}={' ' if name == 'agy' else ''}{prompt}"]
        return [*base, plain_flag, prompt]
    return [*base, "--", prompt]


def resume_cmd(name, sid, binary_override=None):
    """The interactive command line that connects a terminal to a specific session ID for `name`."""
    name = canonical(name)
    if name not in H:
        raise ValueError(f"unknown harness {name!r}: one of {', '.join(H)}")
    if not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(sid):
        raise ValueError(f"invalid session id {sid!r}")
    b = binary_override or binary(name)
    return [b, *(sid if arg == "{id}" else arg for arg in harnesses_gen.RESUME_ARGS[name])]


CONTINUE = {k: list(v) for k, v in harnesses_gen.CONTINUE_ARGS.items()}  # its last session in the folder it starts in: terminal.html's RESUME


def revive(name, cwd, sid=None, launched=True):
    """The command line that brings `name` back in cwd after its terminal died (a tmux server gone with a reboot): the
    permission, trust and model args launch gave it (interactive; launched=False, one you started in a tab: none), then its
    session by id when known, else its own "continue the last one here". Codex's is a subcommand, so it goes before the flags."""
    base = interactive(name, None, cwd=cwd) if launched else [binary(canonical(name))]
    tail = resume_cmd(name, sid)[1:] if sid else CONTINUE[canonical(name)]
    return [base[0], *tail, *base[1:]] if tail[0] == "resume" else [*base, *tail]


EFFORTS = harnesses_gen.EFFORTS


_CODEX_CACHE_LOCK = threading.Lock()
_CODEX_CACHE_STATE: tuple[tuple[str, int, int, int, int] | None, list[dict[str, Any]]] = (None, [])


def clear_caches() -> None:
    """Reset stat-keyed model/limit caches (for tests)."""
    global _CODEX_CACHE_STATE
    with _CODEX_CACHE_LOCK:
        _CODEX_CACHE_STATE = (None, [])
    import harness_limits  # noqa: PLC0415
    harness_limits.clear_caches()
    harness_models.clear_caches()


def _codex_path():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"


def _codex_cache():
    global _CODEX_CACHE_STATE
    path = _codex_path()
    try:
        st = path.stat()
        key = (str(path), *diag.stat_key(path, st))
    except OSError:
        return []
    with _CODEX_CACHE_LOCK:
        if _CODEX_CACHE_STATE[0] == key:
            return [dict(m) for m in _CODEX_CACHE_STATE[1]]
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    ms = d.get("models") if isinstance(d, dict) else d
    if not isinstance(ms, list):
        return []
    parsed = [m for m in ms if isinstance(m, dict) and isinstance(m.get("slug"), str)]
    with _CODEX_CACHE_LOCK:
        _CODEX_CACHE_STATE = (key, [dict(m) for m in parsed])
    return parsed


def codex_effort(model, effort):
    """`effort` as `model` takes it: the nearest level at or below it among the levels Codex's model cache lists for
    that model (an unknown model, or no cache, takes it as asked)."""
    if effort not in EFFORTS:
        return effort
    levels = next(([lv.get("effort") for lv in m.get("supported_reasoning_levels") or [] if isinstance(lv, dict)]
                   for m in _codex_cache() if m["slug"] == model), [])
    known = [lv for lv in EFFORTS if lv in levels]
    if not known or effort in known:
        return effort
    below = [lv for lv in known if EFFORTS.index(lv) <= EFFORTS.index(effort)]
    return below[-1] if below else known[0]


CLAUDE_MODELS = list(harnesses_gen.CLAUDE_MODELS)


def installed(name):
    b = binary(name)
    return bins.is_executable(b) if os.sep in b else bool(shutil.which(b))


def _usable_agents(agents: Any) -> list[str]:
    if not isinstance(agents, list):
        return []
    return [a.strip() for a in agents if isinstance(a, str) and a.strip()]


def _installed_first_defaults() -> list[str]:
    agents = list(DEFAULT_AGENTS)
    if installed(agents[0]):
        return agents
    found = (
        [a for a in agents[1:] if installed(a)]
        or [a for a in harnesses_gen.FALLBACK_ORDER if a not in agents and installed(a)]
    )
    return found + [a for a in agents if a not in found] if found else agents


def _lead_with_installed() -> None:
    """When `agents` is unset (or has no usable entries) in config.json, put an installed agent first."""
    agents = CONFIG.get("agents")
    if not _usable_agents(agents):
        CONFIG["agents"] = _installed_first_defaults()
        return
    if _gl_config_store.has_explicit("agents") or agents != list(DEFAULT_AGENTS):
        return
    CONFIG["agents"] = _installed_first_defaults()


_lead_with_installed()  # once per process: the lists the pages and dispatch read need no lookup of their own


def _probe_login(name: str, env: Mapping[str, str] | None = None) -> bool:
    # A fallback probe also runs before the primary starts. Bound its cost, and
    # keep all output private (login status can print part of an API key).
    # `env`: the whole environment of a subscription's run (subscriptions.child_env), so its own login answers.
    command = "login" if name == "codex" else "auth"
    try:
        p = subprocess.run([binary(name), command, "status"], capture_output=True, text=True, timeout=10 if name == "claude" else 2,
                           env=dict(env) if env is not None else None)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False
    stdout = (p.stdout or "").strip()
    combined = f"{stdout}\n{p.stderr or ''}"
    if name == "codex":
        return p.returncode == 0 and any(line.strip().lower().startswith("logged in") for line in combined.splitlines())
    if stdout:
        with contextlib.suppress(ValueError):
            data = json.loads(stdout)
            if isinstance(data, dict) and "loggedIn" in data:
                return data["loggedIn"] is True
    return p.returncode == 0 and not is_unavailable_error(combined)


def _credentials(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _has_token(data: Any, *keys: str) -> bool:
    return isinstance(data, dict) and any(isinstance(data.get(k), str) and data[k].strip() for k in keys)


_CLAUDE_AUTH_TOKEN_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
_CLAUDE_ENTERPRISE_BOOL_VARS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_FALSY_ENV = frozenset({"", "0", "false", "no", "off"})


def claude_enterprise_auth(env=None, *, include_oauth_token: bool = True) -> bool:
    """Whether env selects API-key, auth-token, or cloud-provider auth instead of consumer OAuth."""
    src = os.environ if env is None else env
    tokens = _CLAUDE_AUTH_TOKEN_VARS if include_oauth_token else _CLAUDE_AUTH_TOKEN_VARS[:2]
    if any(src.get(v, "").strip() for v in tokens):
        return True
    return any(src.get(v, "").strip().lower() not in _FALSY_ENV for v in _CLAUDE_ENTERPRISE_BOOL_VARS)


def agy_home(env=None) -> Path:
    """Directory holding Antigravity CLI state and OAuth credentials."""
    src = os.environ if env is None else env
    if explicit := src.get("AGY_HOME"):
        return Path(explicit)
    home = Path(src["HOME"]) if src.get("HOME") else Path.home()
    return home / ".gemini" / "antigravity-cli"


def _agy_token_sig(env: Mapping[str, str] | None = None) -> tuple[int, ...] | None:
    """Age-independent fingerprint of Antigravity's OAuth token file (None when absent or unreadable)."""
    path = agy_home(env) / "antigravity-oauth-token"
    try:
        st = path.stat()
        with open(path, "rb") as fh:
            crc = zlib.crc32(fh.read(65536))
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size, crc)


def _agy_auth_unavailable(env: Mapping[str, str] | None = None) -> str | None:
    """Fast local check for Antigravity OAuth credentials and any active runtime auth outage."""
    token = _credentials(agy_home(env) / "antigravity-oauth-token").get("token")
    if not _has_token(token, "access_token", "refresh_token"):
        return "auth"
    return "auth" if harness_limits.has_auth_outage("agy", token_sig=_agy_token_sig(env)) else None


def note_auth_failure(
    keyed: str, env: Mapping[str, str] | None = None, *, token_sig: Sequence[int] | None = None,
) -> None:
    """Record a runtime auth outage for a headless provider whose credential file cannot detect expiry offline."""
    name, _ = subscriptions.split(keyed)
    if canonical(name) != "agy":
        return
    current = _agy_token_sig(env)
    if token_sig is not None and current != tuple(token_sig):
        return  # credentials already rotated while this attempt was in flight: never poison the refreshed token
    harness_limits.record_auth_outage("agy", token_sig=current)


def clear_auth_failure(keyed: str, *, started: float | None = None) -> None:
    """Clear a recorded runtime auth outage after a provider answers."""
    name, _ = subscriptions.split(keyed)
    if canonical(name) == "agy":
        harness_limits.clear_auth_outage("agy", started=started)


LOGIN_CHECKED = ("claude", "codex", "agy")  # the agents whose sign-in unavailable() looks at; any other passes once installed


def unavailable(name: str, sub: str = "default", *, headless: bool = False) -> str | None:
    """Local preflight, independent of model quota. Never start a paid turn to probe login.
    `sub`: a configured subscription, checked in its own credential directory.
    `headless`: True for `codex exec`, which accepts `CODEX_API_KEY` (interactive Codex TUI ignores it)."""
    name = canonical(name)
    if name not in H or not installed(name):
        return "missing"
    try:
        env = subscriptions.child_env(os.environ, name, sub) if sub != "default" else None
    except ValueError:
        return "missing"
    if name == "claude":
        if not (claude_enterprise_auth() or _probe_login(name, env)):
            return "auth"
    elif name == "codex" and not (headless and os.environ.get("CODEX_API_KEY", "").strip()):
        # A subscription at the CLI's own default directory runs with CODEX_HOME unset (subscriptions.child_env): ~/.codex.
        home = (os.environ if env is None else env).get("CODEX_HOME")
        auth = _credentials(Path(home or Path.home() / ".codex") / "auth.json")
        if not (_has_token(auth, "OPENAI_API_KEY", "token") or _has_token(auth.get("tokens"), "access_token", "refresh_token")):
            return None if _probe_login(name, env) else "auth"  # Codex can keep credentials in the OS keyring
    elif name == "agy":
        return _agy_auth_unavailable()
    return None


def _id(h, slug):
    return slug if route(slug) == (h, slug) else f"{h}:{slug}"


def _valid_rows(rows):
    return harness_models.valid_rows(rows, MODEL_RE)


def _catalog(h, *, refresh: bool = False):
    from greenlight import STATE
    if h == "claude":
        return harness_models.discover_claude(STATE, MODEL_RE, CLAUDE_MODELS, refresh=refresh)
    if h == "gemini":
        return harness_models.discover_gemini(STATE, MODEL_RE, binary, refresh=refresh, run_fn=subprocess.run)
    if h == "codex":
        return harness_models.discover_codex(STATE, MODEL_RE, _codex_cache, _codex_path, refresh=refresh)
    return harness_models.discover_cli(h, STATE, MODEL_RE, binary, refresh=refresh, run_fn=subprocess.run)


def _safe_catalog(h, *, refresh: bool = False):
    with diag.span("models", harness=h, refresh=refresh) as sp:
        try:
            rows, source = _catalog(h, refresh=refresh)
        except Exception as exc:
            sp.update(**diag.failure(exc), source="unavailable")
            return [], "unavailable"
        sp["source"] = source.replace(" ", "_")
        sp["rows"] = len(rows)
        return rows, source


_MODEL_HARNESSES = (
    ("claude", "Claude"),
    ("codex", "Codex"),
    ("agy", "Antigravity"),
    ("opencode", "OpenCode"),
    ("pi", "Pi"),
    ("gemini", "Gemini CLI"),
)


def models(*, refresh: bool = False):
    """Routable choices and a default per installed harness. Source describes the catalog on the default row."""
    active = [(h, n) for h, n in _MODEL_HARNESSES if installed(h)]
    if len(active) > 1:
        with ThreadPoolExecutor(max_workers=len(active)) as pool:
            catalogs = dict(zip([h for h, _ in active], pool.map(lambda item: _safe_catalog(item[0], refresh=refresh), active), strict=True))
    else:
        catalogs = {h: _safe_catalog(h, refresh=refresh) for h, _ in active}
    out = []
    for h, n in active:
        rows, source = catalogs[h]
        choices = dict(rows)
        pinned = conf(h).get("model")
        if isinstance(pinned, str) and MODEL_RE.fullmatch(pinned) and pinned not in choices:
            if h != "codex" or not any(m["slug"] == pinned for m in _codex_cache()):
                out.append({"id": _id(h, pinned), "name": pinned, "harness": h, "source": "configured"})
        for slug, label in choices.items():
            if h == "agy" and not slug.startswith("gemini-"):
                label += " · agy"
            elif h == "gemini" and slug.startswith("gemini-"):
                label += " · gemini"
            out.append({"id": _id(h, slug), "name": label, "harness": h, "source": source})
        out.append({"id": h, "name": f"{n} default", "harness": h, "source": source})
    return out


def answer(h, out, timed=False):
    """A toolless run's stdout → its reply text ("" when it failed). agy prints stream-json; the others the reply,
    except a timed claude run (timed_argv): its one JSON result, and a timed codex run (TEXT_CONTROLS' --json): events.
    A timed (toolless) codex or agy run that took any tool step is no answer."""
    if h == "claude" and timed:
        d = _claude_result(out)
        if d is None:  # JSON that isn't a usable result is no answer: never a blob sent to an agent as its task
            return "" if out.lstrip().startswith(("{", "[")) or '"type":' in out else out
        return "" if d.get("is_error") or not isinstance(d.get("result"), str) else d["result"]
    if h == "codex" and timed:
        return "" if took_tool_step(h, out) else _codex_toolless_answer(out)
    if h != "agy":
        return out
    if timed and took_tool_step(h, out):
        return ""
    result = _agy_result(out) or {}
    return result.get("response", "") if result.get("status") == "SUCCESS" else ""


_MALFORMED = object()  # an event line that isn't a JSON object


def _events(out):
    """JSONL events, split on newlines only: splitlines() also breaks at U+2028 inside a JSON string."""
    for line in out.split("\n"):
        if line.strip():
            try:
                e = json.loads(line)
            except ValueError:
                e = None
            yield e if isinstance(e, dict) else _MALFORMED


_CODEX_TEXT_ITEMS = ("agent_message", "reasoning", "error")  # error: a startup notice (code mode off); a failed turn is turn.failed


def took_tool_step(h, out):
    """Whether a tool-free codex or agy run's events show a tool step. A codex line that isn't an event counts as one:
    `--json` prints events only, so it can't be read. agy may print plain lines around its stream."""
    for e in _events(out or ""):
        if e is _MALFORMED:
            if h == "codex":
                return True
            continue
        item, step = e.get("item"), e.get("step_update")
        kind = e.get("type")
        if h == "codex" and (not isinstance(kind, str) or (  # an event without a type can't be read; any item must be text
                (kind.startswith("item.") or "item" in e) and (not isinstance(item, dict) or item.get("type") not in _CODEX_TEXT_ITEMS))):
            return True
        if h == "agy" and isinstance(step, dict) and step.get("step_type") == "tool":
            return True
    return False


def _codex_toolless_answer(out):
    """`codex exec --json` events → the final message of a completed turn, else "" (took_tool_step checks the items)."""
    text, completed = "", False
    for e in _events(out):
        kind, item = (e.get("type"), e.get("item")) if e is not _MALFORMED else (None, None)
        if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            text = item["text"]
        elif kind == "turn.completed":
            completed = True
        elif kind == "turn.failed":  # a top-level "error" can be a retry notice before a completed turn
            return ""
    return text if completed else ""


def _agy_result(out):
    for line in reversed(out.split("\n")):  # newlines only, as _events: a U+2028 or U+0085 in the reply is no line break
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result" and isinstance(result := event.get("result"), dict):
            return result
    return None

def _parse_config_group(raw: Any) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    if isinstance(raw, list):
        out.extend(parsed for item in raw if (parsed := parse_fallback_spec(item)))
    elif isinstance(raw, dict):
        order = list(dict.fromkeys([*(CONFIG.get("agents") or ()), *raw.keys()]))
        for key in order:
            if key not in raw:
                continue
            canon = canonical(key)
            if canon not in H:
                continue
            if parsed := parse_fallback_spec(raw[key]):
                m, e = parsed
                out.append((m if harness_of(m) == canon else f"{canon}:{m}", e))
    return out


def _config_fallbacks(slot: str | None = None) -> list[tuple[str, str | None]]:
    cfg = CONFIG.get("model_fallbacks")
    if not cfg:
        return []
    if isinstance(cfg, list):
        return _parse_config_group(cfg)
    if isinstance(cfg, dict):
        if slot and slot in cfg:
            return _parse_config_group(cfg[slot])
        if "default" in cfg:
            return _parse_config_group(cfg["default"])
        if any(canonical(k) in H for k in cfg):
            return _parse_config_group(cfg)
    return []


def _cached_agy_models() -> list[str]:
    """Read-only lookup of cached agy model slugs from STATE/models-agy.json (never spawns a subprocess)."""
    from greenlight import STATE  # noqa: PLC0415

    try:
        with (STATE / "models-agy.json").open() as f:
            d = json.load(f)
        rows = _valid_rows(d.get("models") if isinstance(d, dict) else None)
    except (OSError, ValueError, TypeError):
        return []
    return [slug for slug, _ in rows]


def default_agy_model() -> str:
    """Return a valid agy model slug when no model is explicitly configured.
    Prefers harnesses.agy.model, else the bundled default if the cached catalog is absent/empty or contains it,
    else the first gemini-* (or any) model in the cached catalog."""
    configured = conf("agy").get("model")
    if isinstance(configured, str) and MODEL_RE.fullmatch(configured):
        return configured
    cached = _cached_agy_models()
    if cached:
        if DEFAULT_AGY_MODEL in cached:
            return DEFAULT_AGY_MODEL
        gemini = next((m for m in cached if m.startswith("gemini-")), None)
        return gemini or cached[0]
    return DEFAULT_AGY_MODEL


def default_model_for(name: str, slot: str | None = None) -> tuple[str | None, str | None]:
    """Default (model, effort) for harness `name` when falling back automatically."""
    c = conf(name)
    m = c.get("model")
    e = c.get("effort")
    if not m and name == "claude" and slot in ("page", "suggest", "naming", "decide", "brief"):
        m = HAIKU
    elif not m and name == "agy" and slot == "bughunt":
        m = default_agy_model()
    return (m if isinstance(m, str) and m else None), (e if isinstance(e, str) and e else None)


def _route_compat(model: str | None, default: str) -> tuple[str, str | None]:
    return route(model) if default == "claude" else route(model, default)


Candidate = tuple[str, str | None, str | None]


def fallback_chain(
    model: str | None,
    effort: str | None = None,
    fallbacks: Sequence[Any] | None = None,
    default: str = "claude",
    slot: str | None = None,
    allowed: Collection[str] | None = None,
    exclude: Collection[str] = (),
    agents: Sequence[str] | None = None,
) -> list[Candidate]:
    """Primary, explicitly configured models, then a default per remaining provider.
    When `fallbacks` is explicitly supplied (including `[]`), only those models are used after primary;
    when `fallbacks` is None, config `model_fallbacks` and remaining installed `agents`/`harnesses` auto-fill."""
    h0, m0 = _route_compat(model or (HAIKU if default == "claude" else default), default)
    chain: list[Candidate] = [] if h0 in exclude else [(h0, m0, effort)]
    seen = {(h0, effective_model(h0, m0))}
    explicit = [p for item in fallbacks if (p := parse_fallback_spec(item))] if fallbacks is not None else _config_fallbacks(slot)
    for fb_m, fb_e in explicit:
        fh, fm = _route_compat(fb_m, default)
        key = fh, effective_model(fh, fm)
        if key in seen or fh in exclude or (allowed is not None and fh not in allowed) or (agents is None and not installed(fh)):
            continue
        if fh == "pi" and conf("pi").get("bypass") is not True:
            continue
        seen.add(key)
        chain.append((fh, fm, fb_e if fb_e is not None else effort))
    if fallbacks is not None:
        return chain
    configured = agents if agents is not None else [*(CONFIG.get("agents") or DEFAULT_AGENTS), *(CONFIG.get("harnesses") or {}), default]
    used = {h for h, _ in seen} | set(exclude)
    for raw_h in configured:
        fh = canonical(raw_h)
        if fh not in H or fh in used or (allowed is not None and fh not in allowed) or (agents is None and not installed(fh)):
            continue
        if fh == "pi" and conf("pi").get("bypass") is not True:
            continue
        dm, de = default_model_for(fh, slot)
        used.add(fh)
        chain.append((fh, dm, de if de is not None else effort))
    return chain


def order_by_availability(
    chain: Sequence[Candidate],
    now: float | None = None,
) -> tuple[list[Candidate], dict[Candidate, str]]:
    """Keep available candidates in order, reporting skipped models and accounts."""
    ready: list[Candidate] = []
    reasons: dict[Candidate, str] = {}
    for entry in chain:
        why = is_capped(canonical(entry[0]), entry[1], now=now)
        if why:
            reasons[entry] = why
        else:
            ready.append(entry)
    return ready, reasons


def eligible(
    chain: Sequence[Candidate], *, quota_checked: bool = False, record: bool = False, local: bool = True,
    headless: bool = False, check: Callable[[str], str | None] | None = None,
) -> tuple[list[Candidate], list[str]]:
    """Filter a launch plan without losing model pins or probing a harness twice.
    `record`: the caller launches the result, so a skipped first choice is a `model_fallback`.
    `local=False`: the agent runs on another host, so this machine's binaries and logins say nothing about it (quota still does)."""
    ready, skipped = (list(chain), {}) if quota_checked else order_by_availability(chain)
    probe: Callable[[str], str | None] | None = (
        check if check is not None else ((lambda h: _local_check(h, headless=headless)) if local else None)
    )
    checks = {h: probe(h) if probe is not None else None for h in dict.fromkeys(entry[0] for entry in ready)}
    reasons = []
    for entry in chain:
        h, model, _ = entry
        if why := skipped.get(entry) or checks.get(h):
            base = canonical(subscriptions.split(h)[0])
            diag.event("candidate_skip", harness=base if base in H else "unknown", reason=why)
            reasons.append(f"{h}:{model} ({why})" if model else f"{h} ({why})")
    launch = [entry for entry in ready if not checks[entry[0]]]
    if record and launch and chain and launch[0] != chain[0] and (why := skipped.get(chain[0]) or checks.get(chain[0][0])):
        _emit_fallback(subscriptions.split(chain[0][0])[0], subscriptions.split(launch[0][0])[0], launch[0][1], why)
    return launch, reasons


def _local_check(keyed: str, *, headless: bool = False) -> str | None:
    """unavailable() for a plain harness name or a `harness#subscription` key."""
    name, sub = subscriptions.split(keyed)
    if headless:
        return unavailable(name, headless=True) if sub == "default" else unavailable(name, sub, headless=True)
    return unavailable(name) if sub == "default" else unavailable(name, sub)


def subscription_eligible(
    chain: Sequence[Candidate], *, record: bool = False, local: bool = True, headless: bool = False,
    check: Callable[[str], str | None] | None = None,
) -> tuple[list[Candidate], list[str]]:
    """eligible() over each provider's subscriptions, in order, before the next routed provider."""
    expanded = [(subscriptions.key(h, sub["id"]), model, effort)
                for h, model, effort in chain for sub in subscriptions.for_harness(h)]
    return eligible(expanded, record=record, local=local, headless=headless, check=check)


def skip_reason(skips: Sequence[str], keyed: str, model: str | None = None) -> str | None:
    """Return the skip reason recorded for `(keyed, model)` in `eligible()`'s skip list, or None."""
    target = f"{keyed}:{model}" if model else keyed
    for skip in skips:
        who, sep, reason = skip.rstrip(")").rpartition(" (")
        if sep and who == target:
            return reason
    return None


def all_quota_skips(skips: Sequence[str]) -> bool:
    """True when every skip reason in `skips` is a quota cap or cooldown (not auth or missing)."""
    return bool(skips) and all(s.endswith(("(cooldown)", "(usage_cap)")) for s in skips)


def none_ready(skips: Sequence[str]) -> str:
    """eligible()'s reasons, when nothing is left to launch, as a sentence for a person: who to sign in, on this machine."""
    why: dict[str, list[str]] = {}
    for skip in skips:
        who, _, reason = skip.rstrip(")").rpartition(" (")
        name = subscriptions.label(who.partition(":")[0])
        if name not in why.setdefault(reason, []):
            why[reason].append(name)
    missing = why.pop("missing", [])  # left out while another agent is a sign-in or a reset away
    words = {"auth": "not signed in (run it once in a terminal on that machine)", "cooldown": "out of quota", "usage_cap": "out of quota"}
    said = [f"{', '.join(names)}: {words.get(reason, reason)}" for reason, names in why.items()]
    return "No agent can start. " + "; ".join(said or [f"{', '.join(missing) or 'none'}: not installed"])


def available_fallbacks(chain: Sequence[Candidate]) -> list[Candidate]:
    ready, skipped = order_by_availability(chain)
    if ready and chain[0] in skipped:
        _emit_fallback(chain[0][0], ready[0][0], ready[0][1], skipped[chain[0]])
    return ready


_HEADLESS_PREFLIGHT = frozenset({"agy"})  # local credential-file check only; avoids spawning slow CLI login probes


def _headless_check(keyed: str, env: Mapping[str, str] | None = None) -> str | None:
    """Fast local availability check for headless callers without spawning CLI login-probe subprocesses."""
    name, _ = subscriptions.split(keyed)
    if canonical(name) not in _HEADLESS_PREFLIGHT:
        return None
    if _agy_auth_unavailable(env) is None:
        return None
    if env is not None and (env.get("AGY_HOME") != os.environ.get("AGY_HOME") or env.get("HOME") != os.environ.get("HOME")):
        return "auth" if installed("agy") else "missing"
    return _local_check(keyed)


def headless_eligible(
    chain: Sequence[Candidate], *, record: bool = False, env: Mapping[str, str] | None = None,
) -> tuple[list[Candidate], list[str]]:
    """Expand subscriptions, skip known caps, and preflight fast-checked providers (e.g. signed-out agy)."""
    return subscription_eligible(chain, record=record, check=lambda h: _headless_check(h, env=env))


def subscription_fallbacks(chain):
    """Expand each provider's credentials before the next routed provider, skipping known caps."""
    expanded = [(subscriptions.key(h, sub["id"]), model, effort)
                for h, model, effort in chain for sub in subscriptions.for_harness(h)]
    ready, skipped = order_by_availability(expanded)
    if ready and expanded and expanded[0] in skipped:
        source, target = subscriptions.split(expanded[0][0])[0], subscriptions.split(ready[0][0])[0]
        _emit_fallback(source, target, ready[0][1], skipped[expanded[0]])
    return ready


def has_json_event(out):
    """Whether stdout holds any JSON event line (model output of some kind, not a bare CLI error line)."""
    return any(e is not _MALFORMED for e in _events(out or ""))


def diagnostic_lines(out):
    """stdout's lines that aren't JSON (an event, or one cut short): a CLI's own error lines, never the model's text."""
    return [line for line in (out or "").split("\n") if line.strip() and not line.lstrip().startswith(("{", "["))]


def claude_result(out):
    return _claude_result(out)


def _claude_result(out):
    """`claude -p --output-format json`'s result object (the whole stdout, else its last line that is one), or None. An
    object with a `result` and no `type` counts too: decide reads claude -p first and asks it as a fallback alike."""
    for chunk in (out or "", *reversed((out or "").split("\n"))):  # newlines only, as _events
        try:
            d = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(d, dict) and (d.get("type") == "result" or ("type" not in d and "result" in d)):
            return d
    return None


def failure_text(h, p, timed=False):
    """A failed run's text for fallback_reason and record_limit. A timed claude run prints one JSON line: its `result`
    stands on its own line there (the limit patterns are anchored to a line's start), and the JSON itself is left out
    (its usage keys are no limit)."""
    d = _claude_result(p.stdout) if h == "claude" and timed else None
    if d is not None and isinstance(d.get("result"), str):
        return f"{p.stderr}\n{d['result']}"
    if h == "claude" and timed:  # no result: its own lines, not progress events (model text)
        return "\n".join([p.stderr or "", *diagnostic_lines(p.stdout)])
    if h == "codex" and timed:  # --json events: their error messages, each on its own line; the model's prose is no error
        notes = diagnostic_lines(p.stdout)
        for e in _events(p.stdout or ""):
            err = e.get("error") if e is not _MALFORMED else None
            msg = e.get("message") if e is not _MALFORMED and e.get("type") == "error" else err.get("message") if isinstance(err, dict) else None
            if isinstance(msg, str):
                notes.append(msg)
        return "\n".join([p.stderr or "", *notes])
    if h == "agy" and (result := _agy_result(p.stdout or "")) is not None:
        details = "\n".join(str(result[k]) for k in ("response", "error", "message", "status") if result.get(k))
        return f"{p.stderr or ''}\n{details}"
    if h == "agy" and timed:  # no result event: non-JSON CLI lines only, never partial JSON model prose
        return "\n".join([p.stderr or "", *diagnostic_lines(p.stdout)])
    return f"{p.stderr or ''}\n{p.stdout or ''}"


def timed_argv(h, cmd):
    """A toolless run's argv that reports its own stages: claude's JSON result carries the CLI's turn time and the
    model API's within it (its text output prints nothing before the end, so a first byte would time nothing)."""
    return [cmd[0], "-p", "--output-format", "json", *cmd[2:]] if h == "claude" and cmd[1:2] == ["-p"] else cmd


def record_timing(timing, h, out, wall):
    """Fill `timing` (numbers, plus the harness's name) for the run that just ended: tries so far, its wall time and,
    for claude, process start and exit (startup_secs: wall minus the CLI's own turn), the model API's time and tokens."""
    timing.update(tries=timing.get("tries", 0) + 1, harness=h, wall_secs=round(wall, 3))
    d = _claude_result(out) if h == "claude" else None
    turn, api = (d or {}).get("duration_ms"), (d or {}).get("duration_api_ms")
    if isinstance(turn, int | float) and isinstance(api, int | float):
        timing.update(startup_secs=round(max(0.0, wall - turn / 1000), 3), model_secs=round(api / 1000, 3),
                      turn_secs=round(turn / 1000, 3))
    u = (d or {}).get("usage")
    if isinstance(u, dict):
        timing["in_tokens"] = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                                  if isinstance(u.get(k) or 0, int))
        if isinstance(u.get("output_tokens"), int):
            timing["out_tokens"] = u["output_tokens"]


@contextlib.contextmanager
def restricted_workspace(prefix, env=None):
    """Keep Claude's automatic Git status and scratch files out of the caller's checkout.
    tempfile's default (even its cached value) may point inside that checkout."""
    root = Path("/tmp").resolve()  # noqa: S108 - mkdtemp creates a private directory atomically
    if any((parent / ".git").exists() for parent in (root, *root.parents)):
        raise OSError("restricted scratch root is inside a Git checkout")
    with tempfile.TemporaryDirectory(prefix=prefix, dir=root) as empty:
        source = os.environ if env is None else env
        child = {k: v for k, v in source.items() if not k.startswith("GIT_")}
        child.update(PWD=empty, TMPDIR=empty, TMP=empty, TEMP=empty)
        yield empty, child


def _close_fds(sel: selectors.BaseSelector, *fds: int) -> None:
    for fd in fds:
        if fd >= 0:
            with contextlib.suppress(KeyError, ValueError):
                sel.unregister(fd)
            with contextlib.suppress(OSError):
                os.close(fd)


def _kill_pgrp(p: subprocess.Popen[Any]) -> None:
    if p.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(p.pid, signal.SIGKILL)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            p.wait(timeout=1.0)


def _step_agy_pipes(
    sel: selectors.BaseSelector, p: subprocess.Popen[bytes], fds: list[int], in_data: memoryview,
    in_pos: list[int], out_chunks: list[bytes], err_chunks: list[bytes], state: list[Any], wait: float,
) -> bool:
    """Process one non-blocking selector step for `_run_agy_toolless`; returns True if any fd was ready."""
    ready = sel.select(timeout=wait)
    for key, _ in ready:
        if key.data == "in":
            try:
                in_pos[0] += os.write(fds[0], in_data[in_pos[0]:])
                if in_pos[0] >= len(in_data):
                    _close_fds(sel, fds[0])
                    fds[0] = -1
            except BlockingIOError:
                pass
            except OSError:
                _close_fds(sel, fds[0])
                fds[0] = -1
            continue
        try:
            chunk = os.read(key.fd, 65536)
        except BlockingIOError:
            continue
        except OSError:
            chunk = b""
        idx = 1 if key.data == "out" else 2
        if not chunk:
            _close_fds(sel, key.fd)
            fds[idx] = -1
            continue
        if idx == 1:
            out_chunks.append(chunk)
        else:
            err_chunks.append(chunk)
            if not state[1]:
                window = state[0] + chunk.decode("utf-8", "replace")
                if AGY_OAUTH_WAIT_RE.search(window):
                    state[1] = True
                    _kill_pgrp(p)
                state[0] = window[-256:]
    return bool(ready)


def _agy_timeout_err(
    cmd: list[str], timeout: float | None, out_chunks: list[bytes], err_chunks: list[bytes],
) -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(
        cmd, timeout or 0,
        output=b"".join(out_chunks).decode("utf-8", "replace"),
        stderr=b"".join(err_chunks).decode("utf-8", "replace"),
    )


def _open_agy_pipes(
    p: subprocess.Popen[bytes], fds: list[int], sel: selectors.BaseSelector, in_data: memoryview,
) -> None:
    """Transfer pipe ownership from `p` to non-blocking raw fds tracked in `fds` for safe cleanup on failure."""
    streams = (p.stdin, p.stdout, p.stderr)
    for i, s in enumerate(streams):
        assert s is not None
        fds[i] = os.dup(s.fileno())
        os.set_blocking(fds[i], False)
    for s in streams:
        assert s is not None
        s.close()
    if in_data:
        sel.register(fds[0], selectors.EVENT_WRITE, "in")
    else:
        _close_fds(sel, fds[0])
        fds[0] = -1
    sel.register(fds[1], selectors.EVENT_READ, "out")
    sel.register(fds[2], selectors.EVENT_READ, "err")


def _cleanup_agy_pipes(
    p: subprocess.Popen[bytes], fds: list[int], sel: selectors.BaseSelector | None,
) -> None:
    _kill_pgrp(p)
    if sel is not None:
        _close_fds(sel, *fds)
        sel.close()
    else:
        for fd in fds:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
    for s in (p.stdin, p.stdout, p.stderr):
        if s is not None and not s.closed:
            with contextlib.suppress(OSError, ValueError):
                s.close()


def _run_agy_toolless(
    cmd: list[str], *, input: str = "", timeout: float | None = None, cwd: str | None = None,  # noqa: A002
    env: Mapping[str, str] | None = None, **_kw: Any,
) -> subprocess.CompletedProcess[str]:
    """Run toolless `agy` with non-blocking stderr OAuth-stall detection so expired tokens fail over before `deadline`."""
    in_data = memoryview((input or "").encode("utf-8", "replace"))
    p = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=cwd, env=env, start_new_session=True,
    )
    fds = [-1, -1, -1]
    sel: selectors.BaseSelector | None = None
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    state: list[Any] = ["", False]  # [rolling_tail, aborted]
    in_pos = [0]
    end = None if timeout is None else time.monotonic() + timeout
    exited_at: float | None = None
    try:
        sel = selectors.DefaultSelector()
        _open_agy_pipes(p, fds, sel, in_data)
        while sel.get_map():
            now = time.monotonic()
            if end is not None and now >= end:
                _kill_pgrp(p)
                raise _agy_timeout_err(cmd, timeout, out_chunks, err_chunks)
            wait = 0.05 if exited_at is not None else 0.1
            wait = wait if end is None else min(wait, max(0.0, end - now))
            had_io = _step_agy_pipes(sel, p, fds, in_data, in_pos, out_chunks, err_chunks, state, wait)
            if exited_at is None and p.poll() is not None:
                exited_at = time.monotonic()
            elif exited_at is not None:
                drained = time.monotonic() - exited_at
                if (not had_io and drained >= 0.15) or drained >= 0.5:
                    break  # parent exited; bound post-exit drain even if a detached descendant keeps writing
        if p.poll() is None:
            wait_left = None if end is None else max(0.0, end - time.monotonic())
            try:
                p.wait(timeout=wait_left)
            except subprocess.TimeoutExpired:
                _kill_pgrp(p)
                raise _agy_timeout_err(cmd, timeout, out_chunks, err_chunks) from None
        return subprocess.CompletedProcess(
            cmd, p.returncode,
            stdout=b"".join(out_chunks).decode("utf-8", "replace"),
            stderr=b"".join(err_chunks).decode("utf-8", "replace"),
        )
    finally:
        _cleanup_agy_pipes(p, fds, sel)


def _run_toolless(h, cmd, text, timeout, cwd, timing, env=None):
    """One toolless run. Claude's JSON result distinguishes its reply from a provider error."""
    t0 = time.monotonic()
    argv_cmd = timed_argv(h, cmd)
    if h == "agy":
        p = _run_agy_toolless(argv_cmd, input=text, timeout=timeout, cwd=cwd, env=env)
    else:
        p = subprocess.run(argv_cmd, input=text, capture_output=True, text=True,
                           timeout=timeout, cwd=cwd, **({"env": env} if env is not None else {}))
    if timing is not None:
        record_timing(timing, h, p.stdout, time.monotonic() - t0)
    return p


def complete_text_result(reply):
    """A tool-free Claude decision must be a completed text turn."""
    return (isinstance(reply, dict) and reply.get("type", "result") == "result"
            and not reply.get("is_error") and "structured_output" not in reply
            and reply.get("subtype", "success") == "success" and reply.get("stop_reason") in (None, "end_turn")
            and isinstance(reply.get("result"), str))


def _timeout_text(h: str, exc: subprocess.TimeoutExpired) -> str:
    """Extract trusted CLI diagnostics from TimeoutExpired without reading model prose as provider errors."""
    def _decode(raw: Any) -> str:
        return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw if isinstance(raw, str) else ""

    err_str, out_str = _decode(exc.stderr), _decode(exc.stdout)
    if h == "claude":
        d = _claude_result(out_str)
        if d is not None and d.get("is_error") and isinstance(d.get("result"), str):
            return f"{err_str}\n{d['result']}"
        return "\n".join([err_str, *diagnostic_lines(out_str)])
    if h == "agy":
        res = _agy_result(out_str)
        if res is not None and str(res.get("status") or "").upper() == "ERROR":
            details = "\n".join(str(res[k]) for k in ("response", "error", "message", "status") if res.get(k))
            return f"{err_str}\n{details}"
        return "\n".join([err_str, *diagnostic_lines(out_str)])
    if h == "codex":
        return failure_text(h, subprocess.CompletedProcess(exc.cmd, -1, stdout=out_str, stderr=err_str), timed=True)
    return err_str


def _apply_ask_failure(
    why: str | None, keyed: str, h: str, model: str | None, text: str,
    ordered: list[Candidate], idx: int, timing: dict[str, Any] | None, run_env: Mapping[str, str],
    *, token_sig: Sequence[int] | None = None, deadline: float | None = None,
) -> bool:
    """Record rate-limit/auth failure state and return True when ask() should continue to the next candidate."""
    if why == "rate_limit":
        record_limit(keyed, text, model=model)
        ordered[idx + 1:], _ = order_by_availability(ordered[idx + 1:])
        if idx + 1 == len(ordered) and timing is not None:
            timing["quota_wait"] = True
    elif why == "auth":
        note_auth_failure(keyed, env=run_env, token_sig=token_sig)
        if h == "agy":
            ordered[idx + 1:] = [c for c in ordered[idx + 1:] if canonical(subscriptions.split(c[0])[0]) != "agy"]
    if why and idx + 1 < len(ordered) and (deadline is None or deadline > time.monotonic()):
        _emit_fallback(h, subscriptions.split(ordered[idx + 1][0])[0], ordered[idx + 1][1], why)
        return True
    return False


def _ask_order(
    candidates: Sequence[Candidate],
    exclude: Collection[str],
    timing: dict[str, Any] | None,
    env: Mapping[str, str] | None = None,
) -> list[Candidate]:
    """Expand candidates across subscriptions, filtering excluded login keys before cap/auth/fallback checks."""
    if not exclude:
        ordered, skips = headless_eligible(candidates, record=True, env=env)
    else:
        excluded = set(exclude)
        expanded = [
            (keyed, model, effort)
            for h, model, effort in candidates
            if h not in excluded
            for sub in subscriptions.for_harness(h)
            if (keyed := subscriptions.key(h, sub["id"])) not in excluded
        ]
        ordered, skips = eligible(expanded, record=True, check=lambda h: _headless_check(h, env=env))
    if not ordered and timing is not None and all_quota_skips(skips):
        timing["quota_wait"] = True
    return ordered


def ask(prompt, model=None, effort=None, default="claude", timeout=180, cwd=None, fallbacks=None, slot=None, exclude=(),
        timing=None, deadline=None, env=None):
    """One toolless headless answer from whichever harness runs `model` (no model: `default` with its cheap default).
    Proactively skips providers known to be at their 5h/weekly cap or in cooldown (and signed-out agy), and falls back across configured
    providers on usage/rate limits, auth errors, or a CLI that's missing or fails before it reaches a model. "" when it fails.
    exclude: bare harness names (e.g. 'claude') or keyed subscription IDs (e.g. 'claude#home') to skip.
    timing: a dict to fill with the run's stages (record_timing), for the caller's diag span."""
    chain = fallback_chain(model, effort, fallbacks=fallbacks, default=default, slot=slot, exclude=exclude)
    # cwd is retained for caller compatibility. Never load the caller's project.
    candidates = [entry for entry in chain if TEXT_CONTROLS.get(entry[0]) is not None]
    ordered = _ask_order(candidates, exclude, timing, env=env)
    for idx, (keyed, m, eff) in enumerate(ordered):
        h, sub = subscriptions.split(keyed)
        started = time.time()
        has_next = idx + 1 < len(ordered)
        try:
            cmd, text = argv(h, prompt, model=m, effort=eff, tools=False)
        except ValueError:
            if has_next:
                _emit_fallback(h, subscriptions.split(ordered[idx + 1][0])[0], ordered[idx + 1][1], "unavailable")
            continue
        remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        if remaining <= 0:
            return ""
        run_env = subscriptions.child_env(os.environ if env is None else env, h, sub)
        agy_sig = _agy_token_sig(run_env) if h == "agy" else None
        try:
            if timing is not None:
                timing["sub_h"] = diag.h(sub)
            with restricted_workspace("greenlight-llm-", run_env) as (empty, child):
                p = _run_toolless(h, cmd, text, remaining, empty, timing, child)
        except subprocess.TimeoutExpired as exc:
            if timing is not None:
                timing.pop("harness", None)
            timeout_out = _timeout_text(h, exc)
            if _apply_ask_failure(fallback_reason(timeout_out), keyed, h, m, timeout_out, ordered, idx, timing, run_env,
                                  token_sig=agy_sig, deadline=deadline):
                continue
            return ""
        except OSError as exc:
            if has_next:
                reason = "missing" if isinstance(exc, FileNotFoundError) and exc.filename == cmd[0] else "unavailable"
                _emit_fallback(h, subscriptions.split(ordered[idx + 1][0])[0], ordered[idx + 1][1], reason)
                continue
            return ""
        # A tool-free run that took a tool step anyway is no answer, and its prose is the model's, never a provider error.
        # Output with no JSON event at all is the CLI's own (a plain "HTTP 429" at exit 0): the quota checks below read it.
        if p.returncode == 0 and h in ("codex", "agy") and has_json_event(p.stdout) and took_tool_step(h, p.stdout):
            return ""
        # Decisions and rewrite reviews need a complete Claude turn. An interrupted or structured one, or any other JSON event (progress),
        # is model text, never a provider error; output that is no JSON at all still gets the quota and login handling
        # below: a plain "HTTP 429" at exit 0 holds the provider in a fallback, as it does as the primary.
        require_result = slot in ("decide", "review") and h == "claude"
        reply = _claude_result(p.stdout) if require_result else None
        incomplete = require_result and not complete_text_result(reply)
        if p.returncode == 0 and incomplete and not (reply and reply.get("is_error")) and has_json_event(p.stdout):
            return ""
        if p.returncode == 0 and not incomplete and (ans := answer(h, p.stdout, timed=True)):
            clear_limit(keyed, m, started=started)
            clear_auth_failure(keyed, started=started)
            return ans
        combined = failure_text(h, p, timed=True)
        why = fallback_reason(combined, returncode=p.returncode, stdout=p.stdout)
        if _apply_ask_failure(why, keyed, h, m, combined, ordered, idx, timing, run_env,
                              token_sig=agy_sig, deadline=deadline):
            continue
        return ""
    return ""


if __name__ == "__main__":
    diag.install("harness")
    if sys.argv[1:] == ["models"]:
        print(json.dumps(models()))
    elif sys.argv[1:] == ["models", "--refresh"]:
        print(json.dumps(models(refresh=True)))
    elif sys.argv[1:2] == ["route"] and len(sys.argv) == 3:
        print(json.dumps(route(sys.argv[2])))
    elif sys.argv[1:] == ["limits"]:
        print(json.dumps(limits_status()))
    elif sys.argv[1:3] == ["limits", "--clear"] and len(sys.argv) == 4 and (h := canonical(sys.argv[3].partition(":")[0])) in harness_limits.KNOWN_HARNESSES:
        _, sep, sub = sys.argv[3].partition(":")
        if sep and sub not in {s["id"] for s in subscriptions.for_harness(h)}:
            sys.exit(f"unknown subscription {h}:{sub}")
        keyed = subscriptions.key(h, sub) if sep else h
        clear_limit(keyed)
        st = limits_status()[h]
        if keyed != h:
            st = st["subscriptions"][sub]
        cleared = all(harness_limits.recorded_until(k, all_models=True) is None for k in
                      ([keyed] if sep else [subscriptions.key(h, s["id"]) for s in subscriptions.for_harness(h)]))
        print(json.dumps({"harness": h, **({"subscription": sub} if sep else {}), "cleared": cleared, **st,
                          **({"note": "usage.json still shows a window full; it lifts at its reset"} if st["reason"] == "usage_cap" else {})}))
        sys.exit(0 if cleared else 1)
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
