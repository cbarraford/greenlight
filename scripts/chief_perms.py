"""What Chief (the menubar chat's `claude -p`) may do without asking, and what a denied call becomes (#292).

In safe mode (`--permission-mode default`, no `harnesses.claude.bypass`) claude auto-allows read-only commands only in
its working dirs and checks every part of a compound command on its own. A rule for a whole `cd x && y | z` never
matches. So:
  profile()       the `--settings` Chief's turns run with: its read dirs (`additionalDirectories`), edits denied there,
                  read-only forge/git/Greenlight commands, and the user's Always-allow rules.
  denial_item()   a `permission_denials` entry → the approval card's item: `exec` (Greenlight runs the exact command once
                  the user approves), `rule` (a scoped --allowedTools rule for the next turn) or `blocked` (no way to allow it).
  always_rules()  the prefix rules "Always allow" adds for a command, or None when it can't be scoped safely.
  load_always() / add_always() / remove_always()   the Always-allow store, shared by every window.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import time
import urllib.parse
import uuid
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import diag
import phone_origin
import subscriptions
from _gl import paths as _gl_paths
from _gl import state_io
from window_scope import in_window, shared_tabs_scope_error, window_only

SCRIPTS = os.path.dirname(os.path.realpath(__file__))
SKILL = os.path.dirname(SCRIPTS)
EXEC_MAX = 4000  # a longer command can't be shown whole on a card: it's blocked, never run unseen
CTRL_BIDI_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u0085‎‏  ‪-‮⁦-⁩]")
# Inside Bash(...) claude splits on parens, globs `*` and fails on a trailing `\`; a `:*` suffix is its prefix form
RULE_BODY_UNSAFE = re.compile(r"[()*]|\\\Z|" + CTRL_BIDI_RE.pattern)
PATH_UNSAFE = re.compile(r"[()*,\\\s]|" + CTRL_BIDI_RE.pattern)
HOST_RE = re.compile(r"(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\Z", re.ASCII)
MCP_TOOL_RE = re.compile(r"mcp__[A-Za-z0-9_-]{1,64}__[A-Za-z0-9_.-]{1,64}\Z", re.ASCII)

FORGE_READS = (("gh", "pr", ("view", "list", "diff", "checks", "status")), ("gh", "issue", ("view", "list", "status")),
               ("gh", "run", ("view", "list")), ("gh", "repo", ("view",)),
               ("glab", "mr", ("view", "list", "diff")), ("glab", "issue", ("view", "list")), ("glab", "ci", ("view", "list", "status")))
GIT_READS = ("log", "status", "diff", "show", "branch", "rev-parse")
SCRIPT_READS = ("dash.py board", "dash.py forge", "ws_state.py show", "ws_state.py brief", "ws_state.py top",
                "diag.py summary", "diag.py errors", "diag.py tail", "diag.py doctor", "diag.py bench", "diag.py version",
                "placement.py list", "greenlight.py scan", "greenlight.py ade --help", "peers.py boards", "peers.py locate",
                "tasks.py list", "tasks.py show", "brief.py show")
SCRIPT_TAB_OPS = ("chat_tabs.py list", "chat_tabs.py add", "chat_tabs.py close", "chat_tabs.py rename", "chat_tabs.py select")
# These read every workspace on the host, panes included: a window scoped to some of them has to ask
HOST_READS = ("greenlight.py ade repo list", "greenlight.py ade worktree list", "greenlight.py ade worktree ps",
              "greenlight.py ade terminal list", "greenlight.py ade terminal read")
FILTERS = frozenset({"head", "tail", "grep", "egrep", "fgrep", "rg", "wc", "sort", "uniq", "jq", "cut", "tr", "column", "cat"})
READ_ONLY_ONE = frozenset({"ls", "pwd", "date", "whoami", "uname", "df", "du", "stat", "file", "which", "realpath", "basename", "dirname"})
WRAPPERS = frozenset({"bash", "sh", "zsh", "fish", "dash", "env", "xargs", "sudo", "doas", "eval", "exec", "time", "nohup", "nice",
                      "timeout", "command", "builtin", "source", ".", "ssh", "watch", "parallel", "find", "awk", "sed", "perl", "ruby"})
INTERPRETERS = frozenset({"python", "python3", "node", "uv", "deno", "bun"})
SPLIT_OPS = frozenset({"&&", "||", ";", "|"})
SECRET_DIRS = ("secrets", "webhooks")
SECRET_NAMES = ("salt",)
SECRET_EXTS = (".token", ".key", ".p8")
AGY_WRITE_TOOLS = ("write_file", "edit_file", "write_to_file", "replace_file_content",
                   "multi_replace_file_content", "sed_file", "notebook_edit")
AGY_READ_TOOLS = ("read_file", "view_file", "grep_search", "list_dir", "find_by_name")
_AGY_SETTINGS_INLINE_MAX = 65_536  # stay well under Linux's 131,072-byte MAX_ARG_STRLEN per argv entry
_AGY_SETTINGS_KEEP = 16  # bounded per-scope policy cache; only stale files past _AGY_SETTINGS_MIN_AGE are evicted
_AGY_SETTINGS_MIN_AGE = 60.0  # seconds; protects active/concurrent launches before agy opens --settings


def home():
    return str(_gl_paths.state_path())


def _safe_dir(p):
    return isinstance(p, str) and os.path.isabs(p) and not PATH_UNSAFE.search(p)


def _workspace_dirs():
    """Partition a single scan into allowed and excluded worktrees."""
    try:
        with open(os.path.join(home(), "last.json")) as fh:
            rows = json.load(fh).get("rows") or []
    except (OSError, ValueError, AttributeError):
        return [], []
    scope = window_only()
    allowed: list[str] = []
    excluded: list[str] = []
    for row in rows:
        if isinstance(row, dict) and _safe_dir(row.get("path")) and os.path.isdir(row["path"]):
            dest = allowed if scope is None or in_window(row, scope) else excluded
            dest.append(row["path"])
    return allowed, excluded


def worktrees():
    return _workspace_dirs()[0]


def valid_rule(rule):
    """A rule greenlight may hand claude: Bash with a plain or `:*` prefix body, a WebFetch domain, a Read path, WebSearch, an MCP tool."""
    if not isinstance(rule, str) or not rule:
        return False
    if rule.startswith("Bash(") and rule.endswith(")"):
        body = rule[5:-1]
        body = body[:-2] if body.endswith(":*") else body
        return bool(body.strip()) and not RULE_BODY_UNSAFE.search(body)
    if rule.startswith("WebFetch(domain:") and rule.endswith(")"):
        return bool(HOST_RE.fullmatch(rule[16:-1]))
    if rule.startswith("Read(/") and rule.endswith(")"):
        p = rule[5:-1]
        p = p[:-3] if p.endswith("/**") else p
        return p.startswith("//") and _safe_dir(p[1:])
    return rule == "WebSearch" or bool(MCP_TOOL_RE.fullmatch(rule))


def _read_rules(wts):
    # a prefix rule lets through every flag: --jq prints the environment, --output writes a file and branch -D deletes. So from a phone
    # the forge's reads go through hook(), and git's are asked about
    allow = [] if phone_origin.here() else [f"Bash({cli} {grp} {verb}:*)" for cli, grp, verbs in FORGE_READS for verb in verbs]
    git = ("status", "rev-parse") if phone_origin.here() else GIT_READS
    allow += [f"Bash(git -C {wt} {verb}:*)" for wt in wts for verb in git]
    # claude matches a rule on the command as typed: SKILL.md writes these paths with ~, and SCRIPTS is what they resolve to
    dirs = []
    if _safe_dir(SCRIPTS):
        dirs = [SCRIPTS]
        skill_tilde = "~/.claude/skills/greenlight/scripts"
        skill_exp = os.path.expanduser(skill_tilde)
        if os.path.realpath(skill_exp) == SCRIPTS:
            dirs += [d for d in (skill_tilde, skill_exp) if not PATH_UNSAFE.search(d)]
    tab_ops = SCRIPT_TAB_OPS if shared_tabs_scope_error(home()) is None and window_only() is None else ()
    allow += [f"Bash(python3 {d}/{s}:*)" for d in dict.fromkeys(dirs)
              for s in (*SCRIPT_READS, *tab_ops, *(HOST_READS if window_only() is None else ()))]
    return allow


def _secret_rules():
    """What's in the state folder that Chief never reads: tokens, keys and what the diagnostics' hashes are made with."""
    if not _safe_dir(home()):
        return []
    pats = [*(f"*{ext}" for ext in SECRET_EXTS), *(f"**/*{ext}" for ext in SECRET_EXTS),
            *(f"{d}/**" for d in SECRET_DIRS), *(f"**/{n}" for n in SECRET_NAMES), *SECRET_NAMES, "diag/salt"]
    return [f"Read(/{home()}/{p})" for p in dict.fromkeys(pats)]


def _deny_rules(wts, extra):
    """Edits stay with agents and scripts: acceptEdits would otherwise accept them anywhere Chief may read."""
    globs = [f"{d}/**" for d in (*wts, *extra)]
    if _safe_dir(SKILL):  # its memory/ notes stay Chief's to write (SKILL.md)
        globs += [f"{SKILL}/*"] + [f"{SKILL}/{d}/**" for d in ("scripts", "app", "lifecycles", "brand", "tests", "prompts")]
    if _safe_dir(home()):  # goals.json and the other state files change only through greenlight.py
        globs += [f"{home()}/**", f"{home()}/*", f"{home()}/auto/**", f"{home()}/diag/**", f"{home()}/history/**"]
    return [f"{tool}(/{g})" for g in globs for tool in ("Edit", "Write", "NotebookEdit")]


def profile(wts=None):
    """claude's `--settings` for a Chief turn in safe mode (see the module docstring)."""
    wts, excluded = _workspace_dirs() if wts is None else (wts, [])
    wts = [w for w in wts if _safe_dir(w)]
    logs = [os.path.expanduser("~/.claude/projects"), *(str(d) for name in subscriptions.DIRECTORY for d in subscriptions.transcripts(name))]
    # Pin the configured transcript destinations at launch. The reader refuses links below a root.
    logs = [os.path.realpath(d) for d in logs if _safe_dir(d) and os.path.isdir(d) and _safe_dir(os.path.realpath(d))]
    dirs = list(dict.fromkeys(d for d in (SKILL, home(), *wts, *logs) if _safe_dir(d) and os.path.isdir(d)))
    always = () if phone_origin.here() else load_always()  # "Always" was said on the Mac, about the Mac
    allow = [r for r in (*_read_rules(wts), *always) if valid_rule(r)]
    deny = _deny_rules(wts, logs) + [f"Read(/{wt}/**)" for wt in excluded] + _secret_rules()
    out: dict[str, Any] = {"permissions": {"allow": list(dict.fromkeys(allow)), "deny": deny, "additionalDirectories": dirs}}
    if phone_origin.here():
        cmd = shlex.join([sys.executable, os.path.join(SCRIPTS, "chief_perms.py"), "hook"])
        out["hooks"] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": cmd, "timeout": 10}]}]}
    return out


def excluded_dirs(permissions):
    """The folders this profile keeps Chief out of: other windows' workspaces, and those that hold secrets."""
    return [r[6:-4] for r in permissions.get("deny", ()) if r.startswith("Read(/") and r.endswith("/**)")]


def excluded_reads(permissions):
    """Every path or glob this profile forbids Chief from reading: excluded workspaces plus secret dirs, files and globs."""
    out = []
    for r in permissions.get("deny", ()):
        if r.startswith("Read(/") and r.endswith(")"):
            p = r[6:-1]
            out.append(p[:-3] if p.endswith("/**") else p)
    return list(dict.fromkeys(out))


def hook(event):
    """Claude's PreToolUse answer for a Bash call from the phone: ask about what could print a secret (with nobody there to
    ask, that's a no), allow a plain forge read, and leave every other call to the rules."""
    if not phone_origin.here() or not isinstance(event, dict) or event.get("tool_name") != "Bash":
        return None
    tool_input = event.get("tool_input")
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
    cwd = str(event.get("cwd") or home())
    limits = phone_origin.walk_limits()
    says = "ask" if phone_origin.may_tell(cmd, cwd, limits=limits) else "allow" if phone_origin.free(cmd, cwd, limits=limits) else None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": says}} if says else None


def _segments_with_ops(cmd):
    """The command's simple commands (each with whether a pipe feeds it) and the joining operators between them,
    or None on a redirect, subshell, substitution, background job, or anything else shlex can't read plainly."""
    if "$(" in cmd or "`" in cmd or "\n" in cmd or "<<" in cmd:
        return None
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""  # `echo PR#12 && …`: to a shell that # is a letter, so what follows it runs
    try:
        toks = list(lex)
    except ValueError:
        return None
    segs: list[tuple[list[str], bool]] = []
    ops: list[str] = []
    cur: list[str] = []
    piped = False
    for t in toks:
        if t in SPLIT_OPS:
            if not cur:
                return None
            segs.append((cur, piped))
            ops.append(t)
            cur, piped = [], t == "|"
        elif t and set(t) <= set("();<>&|"):
            return None
        else:
            cur.append(t)
    if not cur:
        return None
    return segs + [(cur, piped)], ops


def _segments(cmd):
    """The command's simple commands, split on && || ; | (each with whether a pipe feeds it), or None: a redirect,
    subshell, substitution, background job or anything else shlex can't read plainly."""
    res = _segments_with_ops(cmd)
    return None if res is None else res[0]


def _prefix(argv):
    """`gh pr view 288 --json x` → `gh pr view`; `git -C <wt> log` → `git -C <wt> log`; `python3 s.py sub` → `python3 s.py sub`."""
    head = argv[0]
    if "=" in head or head in WRAPPERS:
        return None
    if head == "git" and len(argv) >= 4 and argv[1] == "-C" and _safe_dir(argv[2]):
        return f"git -C {argv[2]} {argv[3]}" if not argv[3].startswith("-") else None
    if head in INTERPRETERS:
        if len(argv) < 2 or argv[1].startswith("-") or not _safe_dir(argv[1]):
            return None
        sub = len(argv) > 2 and re.fullmatch(r"[a-z][\w-]*", argv[2])
        return " ".join(argv[:3]) if sub else f"{head} {argv[1]}"
    words = [head]
    for a in argv[1:3]:
        if a.startswith("-") or "/" in a or not re.fullmatch(r"[A-Za-z][\w.:-]*", a):
            break
        words.append(a)
    return " ".join(words) if len(words) > 1 or head in READ_ONLY_ONE else None


def always_rules(cmd, dirs=()):
    """The `Bash(<prefix>:*)` rules that let this command through from now on, [] when it needs none, None when one
    part can't be scoped (Run once still works)."""
    segs = _segments(cmd) if isinstance(cmd, str) and len(cmd) <= EXEC_MAX else None
    if segs is None:
        return None
    if any(a[0] == "cd" for a, _ in segs) and any(a[0] == "git" for a, _ in segs):  # claude refuses cd-then-git whatever the rules
        return None
    rules = []
    for argv, piped in segs:
        if argv[0] == "cd" and len(argv) == 2 and any(os.path.normpath(argv[1]).startswith(d.rstrip("/") + "/") or argv[1] == d for d in dirs):
            continue
        if piped and argv[0] in FILTERS:
            continue
        p = _prefix(argv)
        if p is None or RULE_BODY_UNSAFE.search(p):
            return None
        rules.append(f"Bash({p}:*)")
    return list(dict.fromkeys(rules))


def _webfetch_item(inp):
    url = inp.get("url")
    if not isinstance(url, str) or "\\" in url or CTRL_BIDI_RE.search(url):
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname if parsed.scheme in ("http", "https") else None
        clean = parsed.username is None and parsed.password is None and "@" not in parsed.netloc
    except ValueError:
        return None
    if host and clean and HOST_RE.fullmatch(host):
        return {"kind": "rule", "rule": f"WebFetch(domain:{host})", "prefix": f"Any WebFetch to {host}", "what": url[:240]}
    return None


def _read_item(tool, inp):
    p = inp.get("file_path") if tool == "Read" else inp.get("path")
    if not isinstance(p, str) or not _safe_dir(p):
        return None
    p = os.path.normpath(p)
    rule = f"Read(/{p})" if tool == "Read" else f"Read(/{p}/**)"
    return {"kind": "rule", "rule": rule, "prefix": "", "what": p if tool == "Read" else f"{p}/** ({tool} {short_json(inp, 120)})"}


def short_json(inp, n):
    return json.dumps(inp)[:n]


def denial_item(tool, inp, dirs=()):
    """One denied call → {"kind", "what", ...}: exec (command, always), rule (rule, prefix) or blocked. From a phone, what it may
    not approve is blocked too, so it's never stored to approve."""
    item = _denial_item(tool, inp, dirs)
    if not phone_origin.here() or item["kind"] == "blocked":
        return item
    if item["kind"] == "exec" and not phone_origin.held_command(item["command"]):
        return item | {"always": []}
    if item["kind"] == "rule" and not MCP_TOOL_RE.fullmatch(item["rule"]) and not item["rule"].startswith("Read("):  # it has its folders
        return item
    return {"kind": "blocked", "what": item["what"][:600]}


def _denial_item(tool, inp, dirs):
    inp = inp if isinstance(inp, dict) else {}
    item = None
    if tool == "Bash":
        cmd = inp.get("command")
        # approve-what-you-see: a BiDi override or control char could make the card show something other than what runs
        if isinstance(cmd, str) and cmd.strip() and len(cmd) <= EXEC_MAX and not CTRL_BIDI_RE.search(cmd.replace("\n", "").replace("\t", "")):
            return {"kind": "exec", "command": cmd, "what": cmd, "always": always_rules(cmd, dirs) or []}
    elif tool == "WebFetch":
        item = _webfetch_item(inp)
    elif tool in ("Read", "Grep", "Glob"):
        item = _read_item(tool, inp)
    elif tool == "WebSearch" or (isinstance(tool, str) and MCP_TOOL_RE.fullmatch(tool)):
        item = {"kind": "rule", "rule": tool, "prefix": f"Allow any {tool} call this turn", "what": short_json(inp, 300)}
    if item and valid_rule(item["rule"]):
        return item
    what = inp.get("command") if tool == "Bash" and isinstance(inp.get("command"), str) else short_json(inp, 300)
    return {"kind": "blocked", "what": str(what)[:600]}


def _store_path():
    return os.path.join(home(), "chat-allow.json")


@contextlib.contextmanager
def _store_lock():
    os.makedirs(home(), mode=0o700, exist_ok=True)
    with open(_store_path() + ".lock", "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _read_store():
    try:
        with open(_store_path()) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return []
    rules = raw.get("rules") if isinstance(raw, dict) else None
    return [r for r in rules if isinstance(r, dict) and valid_rule(r.get("rule")) and str(r["rule"]).startswith("Bash(")] if isinstance(rules, list) else []


def _write_store(rules):
    path = _store_path()
    state_io.set_aside(path, lambda d: isinstance(d, dict) and isinstance(d.get("rules"), list))
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(tmp, flags, 0o600), "w") as fh:
            json.dump({"rules": rules}, fh, indent=1)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def load_always():
    """The user's Always-allow rules, oldest first."""
    return [r["rule"] for r in _read_store()]


def add_always(rules):
    """Add Always-allow rules (only valid Bash prefix rules); returns the ones that were new."""
    new = [r for r in dict.fromkeys(rules or ()) if valid_rule(r) and r.startswith("Bash(")]
    with _store_lock():
        cur = _read_store()
        have = {r["rule"] for r in cur}
        added = [r for r in new if r not in have]
        if added:
            _write_store(cur + [{"rule": r, "at": int(time.time())} for r in added])
    return added


def remove_always(rule):
    with _store_lock():
        cur = _read_store()
        keep = [r for r in cur if r["rule"] != rule]
        if len(keep) != len(cur):
            _write_store(keep)
            return True
    return False


def _evict_agy_settings(settings_dir, keep_path):
    """Prune stale cached agy policies past `_AGY_SETTINGS_KEEP` and orphaned `.tmp` files, protecting fresh launches."""
    now = time.time()
    try:
        cached = []
        for entry in os.scandir(settings_dir):
            if entry.path == keep_path:
                continue
            try:
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if entry.name.startswith("agy-") and entry.name.endswith(".json"):
                cached.append((mtime, entry.path))
            elif entry.name.startswith(".agy-") and entry.name.endswith(".tmp") and now - mtime >= _AGY_SETTINGS_MIN_AGE:
                with contextlib.suppress(OSError):
                    os.remove(entry.path)
        for mtime, old in sorted(cached, reverse=True)[_AGY_SETTINGS_KEEP - 1:]:
            if now - mtime >= _AGY_SETTINGS_MIN_AGE:
                with contextlib.suppress(OSError):
                    os.remove(old)
    except OSError:
        pass


def _agy_settings_arg(policy):
    """Inline JSON when small; a private 0o600 file in `home()/chief-settings` when large, avoiding Linux E2BIG."""
    payload = json.dumps(policy)
    raw = payload.encode("utf-8")
    if len(raw) <= _AGY_SETTINGS_INLINE_MAX:
        return payload
    digest = hashlib.sha256(raw).hexdigest()[:16]
    settings_dir = os.path.join(home(), "chief-settings")
    os.makedirs(settings_dir, mode=0o700, exist_ok=True)
    path = os.path.join(settings_dir, f"agy-{digest}.json")
    with state_io.file_lock(os.path.join(settings_dir, ".lock"), mode=0o600):
        state_io.write_private_atomic(path, payload)
        _evict_agy_settings(settings_dir, path)
    return path


def chief_args(engine, settings):
    """Translate the read profile at each attempt, including resume and fallback. Only Claude understands stored Bash rules."""
    roots = settings["permissions"]["additionalDirectories"]
    excluded = excluded_dirs(settings["permissions"])
    denied_reads = excluded_reads(settings["permissions"])
    if engine == "agy":
        reads = [f"command({cli} {group} {verb})" for cli, group, verbs in FORGE_READS for verb in verbs]
        # The provider may auto-read temporary directories, even outside --add-dir.
        agy_read_pats = list(dict.fromkeys([*denied_reads, *(f"{d}/**" for d in excluded)]))
        denied = [*(f"{tool}(*)" for tool in AGY_WRITE_TOOLS),
                  *(f"{tool}({pat})" for pat in agy_read_pats for tool in AGY_READ_TOOLS)]
        policy = {"toolPermission": "request-review", "allowNonWorkspaceAccess": False,
                  "permissions": {"allow": reads, "deny": denied}}
        return ["--settings", _agy_settings_arg(policy), *[a for root in roots for a in ("--add-dir", root)]]
    # Scoped read-only filesystem, no general shell. The MCP child alone can contact the forge.
    fs = ", ".join(f'{json.dumps(root)}="read"' for root in [":minimal", *roots])
    nested_dirs = sorted({wt for wt in excluded if any(wt.startswith(root.rstrip("/") + "/") for root in roots)})
    nested_fs = sorted({p for p in denied_reads if any(p.startswith(root.rstrip("/") + "/") for root in roots)})
    fs += "".join(f', {json.dumps(p)}="none"' for p in nested_fs)
    args = [os.path.join(SCRIPTS, "chief_read.py"), json.dumps(roots), json.dumps(nested_dirs)]
    config = ['default_permissions="chief"', f"permissions.chief.filesystem={{{fs}}}",
              "features.shell_tool=false", "features.unified_exec=false", "features.apps=false",
              f"mcp_servers.chief.command={json.dumps(sys.executable)}", f"mcp_servers.chief.args={json.dumps(args)}",
              f"mcp_servers.chief.env.GREENLIGHT_HOME={json.dumps(home())}", "mcp_servers.chief.required=true"]
    return ["--ignore-user-config", *[a for setting in config for a in ("-c", setting)]]


if __name__ == "__main__" and sys.argv[1:] == ["hook"]:
    try:
        diag.install("chief_perms")
        answer = hook(json.load(sys.stdin))
    except Exception:  # noqa: BLE001 - fail closed so Claude asks instead of auto-allowing
        answer = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}
    if answer:
        print(json.dumps(answer))
