"""Helpers the non-Orca backends share: git facts Orca reports itself, orca flag parsing, what an agent's terminal shows
(agent_state: one System One choice over its last lines, for any harness; draft: text typed but not sent), and goal
storage for ADEs with no comment/description field."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

import bins
import harnesses
from _gl import paths as _paths
from _gl import repo_config, ssh_util, state_io
from harnesses.agy import (
    AGY_FOOT_RE as AGY_FOOT_RE,
    AGY_HEAD_RE as AGY_HEAD_RE,
    AGY_OPTION_RE as AGY_OPTION_RE,
    AGY_SETUP_TEXT as AGY_SETUP_TEXT,
    TRAY_RE as TRAY_RE,
    agy_question as agy_question,
    agy_scan as agy_scan,
    agy_setup as agy_setup,
    agy_turns as _agy_turns,
    agy_task_entries as _agy_task_entries,
)
from harnesses.claude import (
    CLAUDE_NO_CMD_RE as _CLAUDE_NO_CMD_RE,
    CLAUDE_SPIN_RE as CLAUDE_SPIN_RE,
    SETUP_TEXT as SETUP_TEXT,
    TABS_RE as TABS_RE,
    claude_scan as claude_scan,
    claude_setup as claude_setup,
    claude_turns as _claude_turns,
    on_screen as on_screen,
    project_folder as project_folder,
)
from harnesses.codex import (
    CODEX_HINT_RE as CODEX_HINT_RE,
    CODEX_QUESTION_RE as CODEX_QUESTION_RE,
    CODEX_SETUP_TEXT as CODEX_SETUP_TEXT,
    CODEX_STATUS_RE as CODEX_STATUS_RE,
    CODEX_TIMER_RE as CODEX_TIMER_RE,
    CODEX_WAIT_RE as CODEX_WAIT_RE,
    HOOK_COUNT_RE as HOOK_COUNT_RE,
    HOOK_OPTIONS as HOOK_OPTIONS,
    codex_footer as _codex_footer,
    codex_question_menu as _codex_question_menu,
    codex_scan as codex_scan,
    codex_setup as codex_setup,
    codex_turns as _codex_turns,
    hook_menu as _hook_menu,
    join_codex_timer as _join_codex_timer,
)
from harnesses.generic import (
    GEMINI_SETUP_TEXT as GEMINI_SETUP_TEXT,
    gemini_setup as gemini_setup,
    gemini_trust as gemini_trust,
)
from harnesses.screen_parse import (
    ANSI_RE as ANSI_RE,
    ANSWERED_RE as ANSWERED_RE,
    ASK_RE as ASK_RE,
    BOX_RE as BOX_RE,
    BOX_UNI_RE as _BOX_UNI_RE,  # noqa: F401 - re-exported for safety_prompts.py
    BUSY_RE as BUSY_RE,
    BUSY_TAIL_RE as BUSY_TAIL_RE,
    CLOSE_RE as CLOSE_RE,
    CMD_HEAD_RE as CMD_HEAD_RE,
    CMD_RE as CMD_RE,
    DIM_RE as DIM_RE,
    FOOTER_MAX as FOOTER_MAX,
    MENU_ITEM_RE as MENU_ITEM_RE,
    NO_CMD_KINDS as _NO_CMD_KINDS,
    OPTION_RE as OPTION_RE,
    OUTPUT_RE as OUTPUT_RE,
    PLACEHOLDER_RE as PLACEHOLDER_RE,
    PROMPT_SPAN as PROMPT_SPAN,
    PROMPT_TAIL as PROMPT_TAIL,
    RULE_RE as RULE_RE,
    STATUS_BAR_RE as STATUS_BAR_RE,
    TIP_RE as TIP_RE,
    WRAPPED_MAX as WRAPPED_MAX,
    clean_prompt_str as clean_prompt_str,
    code_span as code_span,
    empty_prompt_spans as empty_prompt_spans,
    is_empty_prompt as _empty_prompt,
    is_placeholder as is_placeholder,
    menu_restarts as _menu_restarts,
    pane_width as pane_width,
    plain as plain,
    prompt_rows as _prompt_rows,
    screen_line as screen_line,
    wrapped_rest as wrapped_rest,
)


def _goals() -> Path:
    return globals().get("GOALS") or _paths.state_path("goals.json")


def __getattr__(name: str):
    if name == "GOALS":
        return _paths.state_path("goals.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def default_agent():
    import greenlight  # here, not at the top: greenlight imports the adapters
    import harness
    agents = greenlight.CONFIG.get("agents")
    if isinstance(agents, list):
        for agent in agents:
            if isinstance(agent, str) and agent.strip():
                return agent.strip()
    return harness._installed_first_defaults()[0]


def git(path, *args):
    # log.showSignature prints a line about each commit's signature into the output read here
    p = subprocess.run(bins.argv(["git", "-C", path, "-c", "log.showSignature=false", *args]), capture_output=True, text=True, errors="replace", timeout=30)
    return p.stdout.strip() if p.returncode == 0 else ""


SSH_HOST_ALIASES = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com"}


def _ssh_server(name):
    """The forge an ssh remote's host reaches: `github-work` in ~/.ssh/config (HostName github.com) is github.com. A name
    ssh doesn't lead to a forge greenlight knows stays as written."""
    host = SSH_HOST_ALIASES.get(name.lower(), name.lower())
    forges = repo_config.global_config().get("forges")
    known = {*SSH_HOST_ALIASES.values(), *(str(k).strip().lower() for k in (forges if isinstance(forges, dict) else ()))}
    if host in known or name.startswith("-") or ":" in name:  # never an option for ssh, and an IPv6 address is no alias
        return host
    real = ssh_util.ssh_hostname(name).lower()
    real = SSH_HOST_ALIASES.get(real, real)
    return real if real in known else host


def _raw_url_host(netloc):
    """Host portion of a URL netloc preserving letter case (for case-sensitive OpenSSH Host aliases)."""
    hostport = netloc.rsplit("@", 1)[-1]
    if hostport.startswith("["):
        return hostport[1:].split("]", 1)[0]
    return hostport.split(":", 1)[0]


def parse_remote_url(remote):
    """Parse SSH/HTTPS/SCP git remote URL -> (host, path) or (None, None).
    Normalizes ssh.github.com / altssh.gitlab.com and ssh config aliases, strips userinfo, ports, and trailing .git/."""
    u = (remote or "").strip()
    if not u:
        return None, None
    if "://" in u:
        p = urllib.parse.urlparse(u)
        host = p.hostname or ""
        if host and p.scheme.lower() in ("ssh", "git+ssh"):
            host = _ssh_server(_raw_url_host(p.netloc))
        path = p.path.lstrip("/")
    else:
        m = re.fullmatch(r"(?:[A-Za-z0-9._-]+@)?([^:/]+):(.+)", u)
        if not m:
            return None, None
        host, path = _ssh_server(m[1]), m[2].lstrip("/")
    host = SSH_HOST_ALIASES.get(host.lower(), host.lower())
    path = re.sub(r"\.git/?$", "", path).rstrip("/")
    return (host, path) if host and path else (None, None)


def project_id(remote):
    # git@gitlab.com:acme/widgets.git | https://gitlab.com/acme/widgets -> git:gitlab.com/acme/widgets
    host, path = parse_remote_url(remote)
    return f"git:{host}/{path}" if host and path else None


def base_remote(path, *, git_fn=None, fallback_other=True):
    """(remote_name, url) for the repo's forge/base remote: a same-host remote with `gh-resolved = base`
    (as `gh repo fork --clone` / `gh repo set-default` set), else origin, else upstream, else the sole remote."""
    run_git = git_fn or git
    origin_url = run_git(path, "remote", "get-url", "origin")
    ohost = parse_remote_url(origin_url)[0] if origin_url else None
    for name in repo_config.gh_resolved_bases(path):
        url = origin_url if name == "origin" else run_git(path, "remote", "get-url", name)
        if not url:
            continue
        if name == "origin" or not ohost:
            return name, url
        bhost = parse_remote_url(url)[0]
        if bhost and bhost.lower() == ohost.lower():
            return name, url
    if origin_url:
        return "origin", origin_url
    if not fallback_other:
        return "", ""
    if url := run_git(path, "remote", "get-url", "upstream"):
        return "upstream", url
    remotes = [r for r in run_git(path, "remote").splitlines() if r.strip()]
    if len(remotes) == 1 and (url := run_git(path, "remote", "get-url", remotes[0])):
        return remotes[0], url
    return "", ""


def base_remote_name(path):
    """The remote whose branches a PR/MR merges into: a same-host `gh-resolved = base` one on a fork clone, else 'origin'
    (no git call then)."""
    if any(b != "origin" for b in repo_config.gh_resolved_bases(path)):
        return base_remote(path)[0] or "origin"
    return "origin"


def target_ref(path, branch):
    """The full remote-tracking ref of target branch `branch`: refs/remotes/<base remote>/<branch>."""
    return f"refs/remotes/{base_remote_name(path)}/{branch}"


def target_refs(path, branch):
    """Where to look for target branch `branch`, best first: the base remote's copy, then (on a fork clone) origin's."""
    return [f"{rem}/{branch}" for rem in dict.fromkeys((base_remote_name(path), "origin"))]


def default_branch_refs(path):
    """Where to look for the default branch, best first: origin's HEAD, main, master. On a fork clone the base remote's come
    before them: its HEAD, the branch origin's HEAD names (a fork keeps its parent's default), main, master, develop."""
    refs = ["origin/HEAD", "origin/main", "origin/master"]
    if (rem := base_remote_name(path)) != "origin":
        head = git(path, "symbolic-ref", "-q", "refs/remotes/origin/HEAD").removeprefix("refs/remotes/origin/")
        refs = [f"{rem}/{b}" for b in ("HEAD", head, "main", "master", "develop") if b] + refs
    return list(dict.fromkeys(refs))


def learn_base_head(path):
    """On a fork clone, ask the base remote which branch is its default now and fetch that branch when our copy isn't its
    tip: what was fetched last may be behind, or name the default it had before. Returns that branch, `<remote>/<branch>`,
    or "" when that didn't work (offline): default_branch_refs() then goes by what's here."""
    rem = base_remote_name(path)
    if rem == "origin":
        return ""

    def ask(*args, timeout=20):
        p = subprocess.run(bins.argv(["git", "-C", str(path), *args]), capture_output=True, stdin=subprocess.DEVNULL, text=True,
                           errors="replace", timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        return p.stdout if p.returncode == 0 else None

    with contextlib.suppress(OSError, subprocess.SubprocessError):
        said = ask("ls-remote", "--symref", rem, "HEAD") or ""
        head = re.search(r"^ref: refs/heads/(?!HEAD\t)([^\s:*]+)\tHEAD$", said, re.M)  # the remote's own words: never a refspec
        tip = re.search(r"^([0-9a-f]{40,64})\tHEAD$", said, re.M)
        if not head or not tip:
            return ""
        ref, cached = f"refs/remotes/{rem}/{head[1]}", f"refs/remotes/{rem}/HEAD"

        def ours():
            return git(path, "rev-parse", "--verify", "-q", ref)

        if (had := ours()) != tip[1]:
            # Only that ref: no tags, nothing the user's own refspecs map, and not the FETCH_HEAD an agent here may be about to use
            fetched = ask("fetch", "-q", "--no-tags", "--refmap=", "--no-write-fetch-head", "--no-recurse-submodules", rem,
                          f"+refs/heads/{head[1]}:{ref}", timeout=180) is not None
            # Not that tip now? Then the remote moved on before our fetch, or back to what we had. Or git refused a shallow
            # remote's tip, exiting 0: when nothing moved, ask again
            if (now := ours()) != tip[1] and not (fetched and now and (
                    now != had or (ask("ls-remote", rem, "HEAD") or "").startswith(f"{now}\t"))):
                return ""
        if git(path, "symbolic-ref", "-q", cached) != ref:
            git(path, "symbolic-ref", cached, ref)  # for the next reader; the answer doesn't depend on it
        return git(path, "rev-parse", "--abbrev-ref", ref)
    return ""


def _primary_remote_url(path):
    return base_remote(path)[1]


def fork_origin(path):
    """When `path`'s base remote is another repo than `origin` (a fork with `gh-resolved = base`),
    return `(host, origin_proj, base_remote_name, base_proj)`; else `None`."""
    if not any(b != "origin" for b in repo_config.gh_resolved_bases(path)):
        return None
    bname, burl = base_remote(path)
    if not bname or bname == "origin":
        return None
    ourl = git(path, "remote", "get-url", "origin")
    if not ourl:
        return None
    bhost, bproj = parse_remote_url(burl)
    ohost, oproj = parse_remote_url(ourl)
    if not (bhost and bproj and ohost and oproj):
        return None
    if ohost.lower() != bhost.lower() or oproj.lower() == bproj.lower():
        return None
    return ohost, oproj, bname, bproj


_HEX_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_GIT_DIR_ENV = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY")


def _first_line(p: Path) -> str:
    with p.open(encoding="utf-8", errors="replace") as fh:
        return fh.readline(4096).strip()


def _resolve_git_path(base: Path, raw: str) -> Path:
    return Path(os.path.realpath(raw if os.path.isabs(raw) else (base / raw)))


def _valid_git_head(p: Path) -> bool:
    if not p.is_file():
        return False
    line = _first_line(p)
    if line.startswith("ref:"):
        return bool(line[4:].strip())
    return bool(_HEX_OID_RE.fullmatch(line))


def _valid_git_common(common: Path) -> bool:
    return (
        common.is_dir()
        and (common / "objects").is_dir()
        and ((common / "refs").is_dir() or (common / "reftable").is_dir())
    )


def _resolve_git_file(root: Path, gp: Path) -> tuple[Path, Path] | None:
    first = _first_line(gp)
    raw_gd = first[7:].strip() if first.startswith("gitdir:") else ""
    if not raw_gd:
        return None
    gd = _resolve_git_path(root, raw_gd)
    if not _valid_git_head(gd / "HEAD"):
        return None
    cd_file = gd / "commondir"
    if cd_file.is_file():
        raw_cd = _first_line(cd_file)
        common = _resolve_git_path(gd, raw_cd) if raw_cd else None
    else:
        common = gd
    return (gd, common) if common and _valid_git_common(common) else None


def git_dirs(path: str) -> tuple[Path, Path] | None:
    """Resolve (git_dir, common_dir) directly from ``path/.git`` without spawning git, else None to fall back."""
    if not path or any(os.environ.get(v) for v in _GIT_DIR_ENV):
        return None
    try:
        root = Path(path)
        gp = root / ".git"
        if gp.is_dir():
            real = Path(os.path.realpath(gp))
            return (real, real) if _valid_git_head(real / "HEAD") and _valid_git_common(real) else None
        if gp.is_file():
            return _resolve_git_file(root, gp)
        return None
    except OSError:
        return None


def git_roots(path):
    """Return Git's common directory and main checkout, also for linked worktrees."""
    if not path:
        return "", ""
    dirs = git_dirs(path)
    common = str(dirs[1]) if dirs is not None else git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo = str(Path(common).parent) if common.endswith("/.git") else common
    return common, repo


def git_info(path):
    """The Orca worktree fields that come from git."""
    if not path:
        return {"path": path, "branch": "", "isMainWorktree": False, "repoId": "", "repo": "", "projectId": ""}
    raw = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir")
    lines = raw.splitlines()
    if len(lines) == 2:
        common, gdir = lines
        repo = str(Path(common).parent) if common.endswith("/.git") else common
    elif raw:
        common, repo = git_roots(path)
        gdir = git(path, "rev-parse", "--path-format=absolute", "--git-dir") if common else ""
    else:
        common = gdir = repo = ""
    return {"path": path, "branch": git(path, "symbolic-ref", "-q", "HEAD") if common else "",
            "isMainWorktree": bool(common) and gdir == common,
            "repoId": repo, "repo": repo_config.repo_name(repo) if repo else "",
            "projectId": common and project_id(_primary_remote_url(path))}


SCRATCH_ROOTS = None  # tests: a tuple in place of scratch_roots()'s


def _temp_root():
    """The folder tempfile.gettempdir() would pick, without calling it: it writes a test file, and raises on a full disk."""
    if tempfile.tempdir:
        return tempfile.tempdir
    for d in (os.environ.get(v) or "" for v in ("TMPDIR", "TEMP", "TMP")):
        if os.path.isdir(d) and os.access(d, os.W_OK | os.X_OK):
            with contextlib.suppress(OSError):  # a relative one, and the current folder was deleted
                return os.path.abspath(d)
    return ""


def scratch_roots():
    """Folders whose checkouts are an agent's or a tool's scratch, never the user's workspaces: the temp dirs (an agent's
    scratchpad under /tmp, macOS's /var/folders) and the caches (~/.cache, ~/Library/Caches)."""
    if SCRATCH_ROOTS is not None:
        return SCRATCH_ROOTS
    home = Path.home()  # S108: paths matched against, never written to
    roots = {_temp_root(), "/tmp", "/var/tmp", "/var/folders", os.environ.get("XDG_CACHE_HOME") or "",  # noqa: S108
             str(home / ".cache"), str(home / "Library" / "Caches")}
    # a root holding your home (HOME=/tmp/x, TMPDIR=$HOME) would hide them all: check both spellings of home, as roots carry
    # both (macOS: /var/folders/… resolves to /private/var/folders/…)
    mine = {os.path.realpath(home).rstrip("/") + "/", os.path.normpath(home).rstrip("/") + "/"}
    abs_roots = [r for r in roots if r and os.path.isabs(r)]
    return tuple(sorted(r for r in {os.path.realpath(r) for r in abs_roots} | {os.path.normpath(r) for r in abs_roots}
                        if not any(m.startswith(r.rstrip("/") + "/") for m in mine)))


def scratch_path(path):
    """A checkout under a temp or cache folder (scratch_roots()), the folder itself excluded."""
    if not isinstance(path, str) or not path:
        return False
    cands = {os.path.normpath(path), os.path.realpath(path)}
    return any(c.startswith(r.rstrip("/") + "/") for c in cands for r in scratch_roots())


def hidden_scratch(path, *, goal="", agents=None, mr=None, main=False):
    """A scratch checkout (scratch_path) with nothing the user would look for on the board: no goal, no agent in it and
    no MR. One with any of those stays (an MR worked from /tmp is still yours); this only hides, never removes."""
    has_goal = isinstance(goal, str) and goal.strip()
    return not (main or has_goal or agents or mr) and scratch_path(path)


VALUE_FLAGS = frozenset({
    "worktree", "repo", "name", "base-branch", "base", "comment", "terminal",
    "text", "agent", "model", "effort", "prompt", "limit", "pr", "gitlab-mr", "setup", "status", "display-name",
})


def flags(args):
    out, i = {}, 0
    while i < len(args):
        if args[i].startswith("--") and "=" in args[i]:  # --worktree=id:/x as well as --worktree id:/x
            k, _, v = args[i][2:].partition("=")
            out[k] = v
            i += 1
        elif args[i].startswith("--"):
            k = args[i][2:]
            val = i + 1 < len(args) and (k in VALUE_FLAGS or not args[i + 1].startswith("--"))
            out[k] = args[i + 1] if val else True
            i += 2 if val else 1
        else:
            i += 1
    return out


SETUP_TEXTS = (SETUP_TEXT, CODEX_SETUP_TEXT, GEMINI_SETUP_TEXT, AGY_SETUP_TEXT)


def first_run(lines):
    """(agent, what to tell you) while an agent sits on its own first-run screen, its first message waiting behind it, else None."""
    if claude_setup(lines):
        return "claude", SETUP_TEXT
    if codex_setup(lines):
        return "codex", CODEX_SETUP_TEXT
    if agy_setup(lines):
        return "agy", AGY_SETUP_TEXT
    return ("gemini", GEMINI_SETUP_TEXT) if gemini_setup(lines) else None


def draft(lines, *, capture=None):
    """Text in the agent's input box the user hasn't sent: Claude's ❯ box, Codex's ›, Gemini's │ > … │ (menu rows aren't).
    A plain-text read can't tell a dim placeholder from typed text: the known placeholders read as empty."""
    if q := agy_question(lines):
        return q["typed"]
    if first_run(capture if capture is not None else lines) or gemini_trust(lines):
        return ""  # its menu's highlighted row, not typed text
    box, open_ = [], False
    for i, x in enumerate(lines):
        t = x.strip()
        raw = BOX_RE.sub("", t) if BOX_RE.search(t) else None
        inner = raw.strip() if raw is not None else None
        if open_ and (raw or x)[:1].isspace():
            continue  # an indented row inside the open box ("  > ", "  ❯ "), until a rule or left-edge output closes it, is the draft's own line
        if t and t[:1] in "❯›>":
            box.append((i, t))
            open_ = True
        elif inner is not None and inner.startswith(">"):
            box.append((i, inner))
            open_ = True
        elif t and raw is None:
            open_ = False  # a rule or newer output at the left edge: the box is closed
    if not box or MENU_ITEM_RE.match(box[-1][1]) or re.match(r"^>\s*\d\.", box[-1][1]) or _trust_menu_row(box[-1][1], lines):
        return ""
    parts = [box[-1][1][1:].strip()]
    under = lines[box[-1][0] + 1:]
    if box[-1][1][:1] == "›" and not any(CLOSE_RE.fullmatch(x.strip().replace(" ", "")) for x in under):
        if _codex_question_menu(under, capture):
            return ""
        under = under[:_codex_footer(under, bool(parts[0]) and not PLACEHOLDER_RE.match(parts[0]))]  # Codex: no bottom rule
    width = pane_width(lines) if box[-1][1] == "›" and len(under) > 1 else 0
    return _draft_text(parts, under, width, wrapped_gemini=box[-1][1][:1] == ">")


def _draft_text(parts, under, width, *, wrapped_gemini=False):
    for i, x in enumerate(under):
        t = x.strip()
        if t.lower() == "? for shortcuts":
            continue  # Codex's passive footer is below its editor
        if CLOSE_RE.fullmatch(t.replace(" ", "")):
            break  # the box's bottom rule: Claude's footer (permission mode, status line) sits below it, not in the draft
        if not t or re.fullmatch(r"[│┃|\s─━═\-–—╭╮╰╯]+", t):
            continue
        inner = BOX_RE.sub("", t).strip() if BOX_RE.search(t) else ""
        if (x[:1].isspace() or t[:1] in "│┃|") and (inner or t):
            # Without box metadata this may be output or typed text; protect the possible draft.
            parts.append(inner or t)
        elif width and len(parts) > 1 and (rest := wrapped_rest(under[i - 1], x, width)):
            parts[-1] += rest  # a draft begun with Ctrl+J can wrap back to the left edge
        else:
            return ""  # newer agent output means the old input was sent
    text = "\n".join(p for p in parts if p)
    return "" if is_placeholder(text, wrapped_gemini=wrapped_gemini) else text


# ---- what an agent's terminal shows, for any harness ----

STATES = {  # the classifier's options: name → when it applies (System One reads these)
    "working": "The agent is busy right now: a spinner or timer, 'esc to interrupt'/'esc to cancel', a tool or command running.",
    "waiting_for_user": "The agent stopped to ask the user something: a permission or approval prompt, a numbered menu, a yes/no, "
                        "or a question at the end of its reply that it needs answered before it can go on.",
    "finished": "The agent finished its turn and sits at an empty prompt with nothing asked: done, or idle.",
    "stuck_looping": "The agent repeats itself: the same error, command or message over and over without progress.",
    "rate_limited": "The agent hit a usage, rate or quota limit and can't continue until it resets (5-hour/weekly limit, 429, quota).",
    "logged_out": "The coding agent itself can't authenticate: logged out, expired or revoked token or API key, its own 401, asked to /login or sign in. A command or test seeing HTTP 401 is not agent logout.",
    "unsent_draft": "Text is typed into the agent's input box but not sent: the turn is over and the draft waits on Enter.",
}
QUESTION = ("This is the bottom of a coding agent's terminal (Claude Code, Codex, Antigravity/agy, opencode, pi or Gemini CLI). "
            "What state is the agent in now? Judge by the bottom of the screen: older lines are history.")
DEAD_RE = re.compile(r"^\s*\W{0,3}\s*(?:(?:API Error:\s*401\s+)?OAuth access token has been revoked|Please run /login|"
                     r"(?:Not logged in\.\s*)?Run `?(?:codex|claude|agy|gemini|opencode|pi) login`?|login expired|"
                     r"API key (?:has expired|is invalid|not valid|expired)|Invalid API key|authentication_error)", re.I)
# Codex shortens the notice to fit: "⚠ 5h limit: 25% left · resets at …", then "⚠ weekly 25% left" in a narrow pane.
_LIMIT_LEFT = r"(?:weekly|5-?hour|5h|daily)(?:(?: usage)? limit:)?[ \t]*(?:only[ \t]+)?(?:[1-9]\d?|100)% left\b"
_HEADS_UP = re.compile(r"^\s*⚠\ufe0f?\s*Heads up, you have less than \d+% of your [\w-]+ limit left\.(?: Run /status for a breakdown\.)?\s*$", re.I)
_LIMIT_NOTICE = re.compile(rf"^\s*⚠\ufe0f?\s*{_LIMIT_LEFT}(?:\s*· resets at [^·]+(?:· /status)?)?\s*$", re.I)
LIMIT_RE = re.compile(r"^\s*\W{0,3}\s*(?:(?:API )?Error:?\s*)?"
                      rf"(?!{_LIMIT_LEFT})(?:You['’]ve hit your (?:(?:5-?hour|weekly|daily)(?: usage)? |usage )?limit"
                      r"|(?:(?:5-?hour|weekly|daily)(?: usage)?|usage) limit"
                      r"|limit reached|(?:You['’]re )?out of (?:extra )?usage"
                      r"|(?:weekly|5-?hour|5h|daily)(?:(?: usage)? limit:)?[ \t]*(?:only[ \t]+)?0% left\b"  # a cut notice at none left
                      r"|exceeded your current quota|insufficient_quota|(?:Individual |Team |Daily |Weekly )?quota reached"
                      r"|(?:You have )?exhausted your daily quota|(?:Your )?quota will reset after)", re.I | re.M)  # a bare RESOURCE_EXHAUSTED is any gRPC error
HEURISTIC_P = 0.75  # a pattern hit: above the 0.7 that greenlight acts on, as the regexes it replaces were acted on
PROMPT_P = 0.9  # a known harness prompt with its options on the bottom rows: the agent is stopped until the user answers

# Every harness's known blocking prompt, collected from registered harness adapters (scripts/harnesses/).
PROMPTS = harnesses.all_prompts()
PROMPT_RES = [(h, k, re.compile(r"^\s*(?:[^\w\s]{1,3}\s*)?" + rx, re.I)) for h, k, rx in PROMPTS]
_TRUST_OPT_BODY = (
    r"(?:Yes(?:,\s*(?:I\s+accept|I\s+trust(?:\s+this)?\s+(?:folder|project|workspace|directory|repository)(?:\s+and\s+its\s+repository)?"  # a linked worktree's
    r"|trust(?:\s+this)?\s+(?:folder|project|workspace|directory|repository)|proceed))?"
    r"|No(?:,\s*(?:exit|don't trust(?:\s+(?:this\s+)?(?:folder|project|workspace|directory|repository))?|do not trust|cancel|quit))?"
    r"|Trust(?:\s+(?:this|parent))?\s+(?:folder|project|workspace|directory|repository|and continue)"
    r"|(?:Don't|Do not)\s+trust(?:\s+(?:this\s+)?(?:folder|project|workspace|directory|repository))?"
    r"|Exit)"
)
_UNNUM_TRUST_OPT_RE = re.compile(r"^\s*(?:[❯›●▸>]\s*)?" + _TRUST_OPT_BODY + r"\s*$", re.I)
_CURSOR_TRUST_OPT_RE = re.compile(r"^\s*[❯›●▸>]\s*" + _TRUST_OPT_BODY + r"\s*$", re.I)
_LIMIT_MENU_HEAD_RE = re.compile(
    r"^\s*(?:What (?:do you want|would you like) to do\??|How would you like to proceed\??|"
    r"Choose an option:?|Select an option:?|(?:Press )?Enter to confirm.*|Esc to cancel|"
    r"Use (?:arrow|↑|↓).*(?:select|navigate).*|Resets?\b.*|Switch to\b.*)\s*$", re.I,
)
_LIMIT_MENU_OPT_RE = re.compile(
    r"\b(?:wait for (?:limit|reset)|stop and wait|extra usage|switch to (?:extra|api|pay)|"
    r"upgrade(?:\s+your)?\s+plan|add more (?:extra )?usage|billing|usage limit|limit to reset|"
    r"continue with extra|purchase more credits)\b", re.I,
)


def _is_limit_menu(nonblank, limited, passive, *, stripped=False, passive_at=None):
    """True when lines after `limited` are a harness usage-limit menu rather than a genuine question or approval."""
    if limited < 0 or limited < len(nonblank) - 18:
        return False
    is_passive = passive_at or (lambda j: passive(nonblank[j]))
    tail = [nonblank[j] for j in range(limited + 1, len(nonblank)) if not is_passive(j)]
    if not tail:
        return False
    if any(OUTPUT_RE.match(x) or ANSWERED_RE.search(x) or CMD_RE.match(x) or CMD_HEAD_RE.match(x) for x in tail):
        return False
    opts, seen_opt = [], False
    for x in tail:
        if m := OPTION_RE.match(x):
            opts.append(m[2])
            seen_opt = True
        elif (_LIMIT_MENU_HEAD_RE.match(x) or LIMIT_RE.search(x)
              or (seen_opt and (stripped or x[:1].isspace()) and len(x.strip()) < 100)):
            continue
        else:
            return False
    if not opts:
        return False
    return any(_LIMIT_MENU_OPT_RE.search(o) for o in opts) or not any(
        rx.search(x) for x in tail for _, _, rx in PROMPT_RES
    )


def extract_last_user_reply(lines):
    """Return the user's latest prompt line printed above a usage-limit notice, or ''."""
    ls = _trim_tail(lines)
    nonblank = [x.rstrip() for x in ls if x.strip()]
    limited = max((i for i, x in enumerate(nonblank) if LIMIT_RE.search(x)), default=-1)
    if limited <= 0:
        return ""
    for line in reversed(nonblank[:limited]):
        s = line.strip()
        if OPTION_RE.match(s) or _empty_prompt(s):
            continue
        inner = BOX_RE.sub("", s).strip() if BOX_RE.search(s) else s
        if inner[:1] in "❯›>":
            text = inner[1:].strip()
            if text and not PLACEHOLDER_RE.match(text):
                return clean_prompt_str(text)[:400]
    return ""


def format_prompt_text(asking):
    """Format a prompt_ask() dict into sanitized single-line text + safely fenced cmd; "" if absent or invalid."""
    if not isinstance(asking, dict):
        return ""
    text = clean_prompt_str(asking.get("text"))
    cmd = clean_prompt_str(asking.get("cmd"))
    if asking.get("agent") == "codex" and asking.get("kind") == "hooks":
        count = asking.get("count")
        n = f"{count} new or changed hooks" if isinstance(count, int) and count > 0 else "new or changed hooks"
        options = asking.get("options")
        choices = " | ".join(f"{i}. {label}" for i, label in enumerate(options, 1)) if options == list(HOOK_OPTIONS) else ""
        return f"Codex wants you to trust {n} before it starts" + (f". Options: {choices}" if choices else "")
    if not text and not cmd:
        return ""
    return f"{text} {code_span(cmd)}".strip() if cmd else text


def _prompt_match_text(agent, kind, rx, row):
    if kind == "trust" and (m := rx.search(row)):
        return re.sub(r"^\s*[^\w\s]{1,3}\s*", "", m.group(0)).strip()
    return row


def _prompt_hits(rows, lo, last):
    """(start_i, end_i, agent, kind, text) for non-approval prompts in rows[lo:last], else approval footers after last."""
    hits = []
    for idx in range(lo, last):
        row = rows[idx]
        matched = [(idx, idx, h, k, _prompt_match_text(h, k, rx, row)) for h, k, rx in PROMPT_RES if k != "approval" and rx.search(row)]
        if matched:
            hits.extend(matched)
            continue
        if (idx > 0 and not (hits and hits[-1][1] == idx - 1) and not rows[idx - 1].endswith(("?", ":", "."))
                and not OPTION_RE.match(rows[idx - 1]) and not OUTPUT_RE.match(rows[idx - 1])):
            joined = f"{rows[idx - 1]} {row}"
            hits.extend((idx - 1, idx, h, k, _prompt_match_text(h, k, rx, joined)) for h, k, rx in PROMPT_RES
                        if k != "approval" and rx.search(joined))
    if hits:
        return hits
    return [(idx, idx, h, k, rows[idx]) for idx in range(last + 1, len(rows))
            for h, k, rx in PROMPT_RES if k == "approval" and rx.search(rows[idx])]


def _trust_hit(rows, floor):
    """Latest end-row index of a trust prompt in rows[floor:], matching 2-line wraps too; else -1."""
    return max((e for _, e, _, k, _ in _prompt_hits(rows, floor, len(rows)) if k == "trust"), default=-1)


def _unnumbered_trust_last(rows):
    """Last option row index for an unnumbered trust menu (e.g. agy's `> Yes, I trust this folder` / `No, exit`), else -1."""
    hit = _trust_hit(rows, max(0, len(rows) - PROMPT_SPAN - PROMPT_TAIL - 1))
    if hit < 0 or any(OPTION_RE.match(x) for x in rows[hit + 1:]):
        return -1
    start = None
    for i in range(hit + 1, len(rows)):
        if _UNNUM_TRUST_OPT_RE.match(rows[i]):
            start = i
            break
        if rows[i][:1] in "❯›>" or OUTPUT_RE.match(rows[i]) or ANSWERED_RE.search(rows[i]) or BUSY_RE.search(rows[i]):
            return -1
    if start is None:
        return -1
    end = start
    while end + 1 < len(rows) and _UNNUM_TRUST_OPT_RE.match(rows[end + 1]):
        end += 1
    cluster = rows[start:end + 1]
    if not (2 <= len(cluster) <= 4) or sum(1 for x in cluster if _CURSOR_TRUST_OPT_RE.match(x)) != 1:
        return -1
    return end if end - hit <= PROMPT_SPAN else -1


def _trust_menu_row(row, lines):
    """True when `row` is an unnumbered trust-menu option (agy's `> Yes, I trust this folder`) under a live trust prompt:
    never a draft. Any other prompt's screen keeps its draft, so an answer can't be typed into unsent text."""
    return bool(_UNNUM_TRUST_OPT_RE.match(row) and (ask := prompt_ask(lines)) and ask.get("kind") == "trust")


def _prompt_cmd(rows, top, i, last, agent, kind="", text=""):
    """The command the prompt at rows[i] (its dialog from rows[top]) asks to run: in the dialog before its first option
    (codex `$ …`, the row after agy's header), else delegated to the harness adapter's header extractor."""
    if kind in _NO_CMD_KINDS or (agent == "claude" and _CLAUDE_NO_CMD_RE.search(text)):
        return ""
    if agent == "gemini":
        return harnesses.get_adapter(agent).extract_prompt_cmd(rows, top, i, last, kind, text)
    first_opt = next((j for j in range(top, last + 1) if OPTION_RE.match(rows[j])), last)
    for j in range(top, first_opt):
        if m := CMD_RE.match(rows[j]):
            return (m[1] or m[2]).strip()
    if agent != "codex":
        for j in range(top, first_opt):
            if CMD_HEAD_RE.match(rows[j]) and j + 1 < first_opt and not any(rx.search(rows[j + 1]) for _, _, rx in PROMPT_RES):
                return rows[j + 1].strip()
    return harnesses.get_adapter(agent).extract_prompt_cmd(rows, top, i, last, kind, text)


def prompt_ask(lines):
    """The known prompt (PROMPTS) the agent is stopped on at the bottom of its screen, else None:
    {agent, kind, text (its question), cmd (the command it asks to run, when it shows one)}."""
    if q := agy_question(lines):
        return {"agent": "agy", "kind": "question", "text": clean_prompt_str(q["question"])[:200], "cmd": ""}
    if setup := first_run(lines):  # answered in the terminal, like a trust prompt: nothing may be typed into it from here
        return {"agent": setup[0], "kind": "trust", "text": setup[1], "cmd": ""}
    if trust_text := gemini_trust(lines):
        return {"agent": "gemini", "kind": "trust", "text": trust_text, "cmd": ""}
    rows = _prompt_rows(lines)
    last = max((i for i, x in enumerate(rows) if OPTION_RE.match(x)), default=-1)
    last = max(last, _unnumbered_trust_last(rows))
    if last < 0 or len(rows) - 1 - last > PROMPT_TAIL:
        return None
    if any(BUSY_RE.search(x) or x[:1] in "❯›>" or OUTPUT_RE.match(x) or DEAD_RE.match(x)
           or LIMIT_RE.search(x) or ANSWERED_RE.search(x) for x in rows[last + 1:]):
        return None  # busy again, back at its composer, answered, or hit an auth/quota error
    lo = max(0, last - PROMPT_SPAN)
    hits = _prompt_hits(rows, lo, last)
    if not hits:
        return None
    start_i, end_i, agent, kind, raw_text = hits[-1]
    lim_i = max((j for j in range(lo, start_i + 1) if LIMIT_RE.search(rows[j])), default=-1)
    if lim_i >= 0 and _is_limit_menu(rows[:last + 1], lim_i, lambda _: False, stripped=True):
        return None  # a usage-limit menu is rate_limited, never a genuine approval/plan prompt
    if end_i < last and (any(OUTPUT_RE.match(x) for x in rows[end_i + 1:last]) or _menu_restarts(rows, end_i + 1, last)):
        return None  # output or a restarted numbered list after the question: it was answered
    prev_bound = max((j for j in range(lo, start_i) if OUTPUT_RE.match(rows[j]) or OPTION_RE.match(rows[j])), default=-1)
    top = min((x[0] for x in hits if x[0] > prev_bound), default=start_i)
    text = clean_prompt_str(raw_text)[:200]
    cmd = clean_prompt_str(_prompt_cmd(rows, top, start_i, last, agent, kind, raw_text))[:300]
    if kind == "model_switch":
        options = [m[2] for row in rows[end_i + 1:last + 1] if (m := OPTION_RE.match(row))]
        if len(options) < 2 or not options[0].startswith("Switch to ") or not options[1].startswith("Keep current model"):
            return None
        return {"agent": agent, "kind": kind, "cmd": "",
                "text": f"Codex is approaching its usage limit. {text} Choose in the terminal to switch or keep the current model."}
    if kind == "hooks":
        numbered = _hook_menu(rows, end_i + 1)
        if numbered != list(enumerate(HOOK_OPTIONS, 1)):
            return None  # require this exact trust menu; never infer a choice from nearby numbered output
        options = [label for _, label in numbered]
        count = next((int(m[1]) for row in rows[end_i + 1:last + 1] if (m := HOOK_COUNT_RE.match(row))), None)
        return {"agent": agent, "kind": kind, "text": text, "cmd": "", "count": count, "options": options}
    return {"agent": agent, "kind": kind, "text": text, "cmd": cmd}


TURN_TAIL = 256 << 10  # bytes of a Claude transcript read for its turn's end: a pending question and the last reply sit there
_TURNS: dict = {}  # (transcript, mtime, size) -> claude_scan's answer: one read per transcript change, however many panes ask


def claude_projects():
    """Where Claude keeps transcripts: one folder per login (subscriptions.py)."""
    import subscriptions  # noqa: PLC0415 - it imports greenlight, which imports this module

    return subscriptions.transcripts("claude")


def claude_transcripts(path, login=None):
    """The Claude transcripts of sessions in path: every login's, only one's (its directory), or none's ("")."""
    if login == "":
        return []
    folder = project_folder(path)
    return [f for root in ([Path(login) / "projects"] if login else claude_projects()) for f in (root / folder).glob("*.jsonl")]


def _scan_turn_file(f, st, kind, scanner, tail=TURN_TAIL):
    key = (kind, str(f), st.st_mtime, st.st_size)
    if key not in _TURNS:
        with f.open("rb") as fh:
            fh.seek(max(0, st.st_size - tail))
            lines = fh.read().split(b"\n")[1 if st.st_size > tail else 0:]  # a line cut by the seek is dropped
        if len(_TURNS) >= 128:
            _TURNS.clear()
        _TURNS[key] = scanner(x.decode("utf-8", "replace") for x in lines if x.strip())
    return _TURNS[key]


def _newest(files, since_ms):
    """(path, stat) of each of files written since since_ms, newest first; one that went away meanwhile is left out."""
    out = []
    for f in files:
        with contextlib.suppress(OSError):
            st = f.stat()
            if not (since_ms and st.st_mtime * 1000 < since_ms):
                out.append((f, st))
    return sorted(out, key=lambda x: x[1].st_mtime, reverse=True)


def _claude_files(path, since_ms=None, login=None, session_id=None):
    return _newest([f for f in claude_transcripts(path, login) if not session_id or f.stem == session_id], since_ms)


def claude_turn(path, since_ms=None, login=None, session_id=None):
    """claude_scan of the newest Claude transcript of a session in path: (pending AskUserQuestion block, last reply).
    since_ms: one written before then is another session's (the pane's own has said nothing yet). login: the directory of the
    login the pane runs under, where known: another login's agent in the same worktree never speaks for it. session_id: only
    that session's transcript."""
    try:
        f, st = _claude_files(path, since_ms, login, session_id)[0]
        return _scan_turn_file(f, st, "claude", claude_scan)
    except (OSError, IndexError):  # no transcript, or it went away
        return None, ""


def _agy_files(path, since_ms=None, session_id=None, exclude_sids=None):
    root = Path(os.environ.get("AGY_HOME") or Path.home() / ".gemini/antigravity-cli")
    sids = [str(session_id)] if session_id else []
    if not session_id:
        import agent_sessions  # noqa: PLC0415 - imports greenlight, which imports this module

        db_path = root / "conversation_summaries.db"
        try:
            if not path or not db_path.is_file():
                return []
        except OSError:
            return []
        uri_map = agent_sessions._agy_uri_map({path})
        excluded = set(exclude_sids) if exclude_sids else set()
        sids = [sid for sid, keys, _ in agent_sessions._load_agy_rows(db_path) if sid not in excluded and any(k in uri_map for k in keys)]
    files = [root / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl" for sid in sids]
    return [(f, st) for f, st in _newest(files, since_ms) if st.st_size]


def agy_turn(path, since_ms=None, *, session_id=None, exclude_sids=None):
    """The latest assistant reply from Antigravity's transcript.jsonl for `path`, scoped to `since_ms` and optional `session_id`."""
    try:
        f, st = _agy_files(path, since_ms, session_id, exclude_sids)[0]
        return _scan_turn_file(f, st, "agy", agy_scan)
    except (OSError, IndexError):
        return ""


def _iter_codex_rollouts(roots, cutoff):
    import agent_sessions  # noqa: PLC0415 - imports greenlight, which imports this module

    for root in roots:
        for day_dir in agent_sessions._codex_day_dirs(root, cutoff, prune=False):
            try:
                entries = list(os.scandir(day_dir))
            except OSError:
                continue
            for ent in entries:
                if ent.name.startswith("rollout-") and ent.name.endswith(".jsonl") and ent.is_file():
                    yield ent


def _codex_files(path, since_ms=None, login=None, session_id=None):
    """(rollout, stat) of each Codex session in path, or of session_id alone, newest first. Lazy: a rollout's head is read
    only when it's its turn."""
    if not path or login == "":
        return
    import agent_sessions  # noqa: PLC0415 - imports greenlight, which imports this module
    import subscriptions  # noqa: PLC0415 - imports greenlight, which imports this module

    roots = [Path(login) / "sessions"] if login else subscriptions.transcripts("codex")
    cutoff = max(0.0, since_ms / 1000.0 - 1.0) if since_ms else (time.time() - 30 * 86400)
    want = agent_sessions._path_alias_map({path})
    for f, st in _newest([Path(ent.path) for ent in _iter_codex_rollouts(roots, cutoff)], since_ms):
        cwd, real_cwd, sid = agent_sessions._codex_rollout_head(f, st.st_ino, st.st_size)
        if (sid == session_id) if session_id else (cwd in want or (real_cwd and real_cwd in want)):
            yield f, st


def codex_turn(path, since_ms=None, login=None, session_id=None):
    """The latest assistant reply from Codex's newest rollout for `path`, scoped to `since_ms`, `login` and `session_id`."""
    try:
        f, st = next(_codex_files(path, since_ms, login, session_id))
        return _scan_turn_file(f, st, "codex", codex_scan)
    except (OSError, StopIteration):
        return ""


def agent_said(kind, path, since_ms=None, login=None, *, session_id=None, exclude_sids=None):
    """Latest assistant reply from the transcript for Claude, Antigravity, or Codex, scoped to `since_ms`."""
    if kind == "claude":
        return claude_turn(path, since_ms=since_ms, login=login, session_id=session_id)[1]
    if kind == "agy":
        return agy_turn(path, since_ms=since_ms, session_id=session_id, exclude_sids=exclude_sids)
    if kind == "codex":
        return codex_turn(path, since_ms=since_ms, login=login, session_id=session_id)
    return ""


def own_session(ag, agents):
    """The id of ag's own session. None when nothing tells: the listing knows it per tmux session, so two agents of a kind in
    one tmux session (a split pane) carry the same id, which is only one of theirs."""
    twin = any(a is not ag and a.get("session") and all(a.get(k) == ag.get(k) for k in ("session", "agentType")) for a in agents)
    return None if twin else ag.get("sessionId")


SAID_H_TAIL = 2000  # chars of a reply its hash covers: under every copy's cut (the scan row keeps 3000, the live listing 4000)


def said_hash(said):
    """A reply's identity: the same text is the same turn, so a reply ask found by one scan holds until the agent says more.
    Only its last SAID_H_TAIL chars count, so the scan row's shorter copy and the live listing's longer one hash the same."""
    s = str(said or "").rstrip()[-SAID_H_TAIL:].strip()
    return hashlib.sha1(s.encode()).hexdigest()[:12] if s else ""


ANSWER_TAIL = 8 << 20  # agent_answered reads further back: the answered turn may have read a screenshot or a long log already


def agent_answered(kind, path, said_h, since_ms=None, login=None, *, session_id=None):
    """True only when the agent's transcript shows you prompted it after the reply said_h names: that reply is answered. The
    agent saying more by itself (a background task woke it), or a transcript that no longer holds the reply, proves nothing.
    session_id: the session that asked. Without it only a lone session here can be the one: two agents can ask the same thing."""
    reader = {"claude": _claude_turns, "codex": _codex_turns, "agy": _agy_turns}.get(kind)
    if not reader or not said_h:
        return False

    def answered(lines):
        asked = got = False
        for turn in reader(lines):
            if turn is None:
                got = asked
            elif said_hash(turn) == said_h:  # asked again, word for word: open again
                asked, got = True, False
        return got

    files = _agy_files(path, since_ms, session_id) if kind == "agy" else (
        _claude_files if kind == "claude" else _codex_files)(path, since_ms, login, session_id)
    try:
        (f, st), = itertools.islice(files, 2)
        return _scan_turn_file(f, st, f"{kind}:{said_h}", answered, ANSWER_TAIL)
    except (OSError, ValueError):  # it went away; none, or not the only one
        return False


def claude_ask(path, tail, login=None):
    """`asking` for the AskUserQuestion picker a Claude pane in path shows, from its transcript; None when the transcript's
    pending question isn't the one on screen. ponytail: per-worktree transcript, so two Claude panes in one worktree share
    it; on_screen keeps a stale or sibling question out. Map panes to sessions if that bites."""
    qs = ((claude_turn(path, login=login)[0] or {}).get("input") or {}).get("questions")
    if not isinstance(qs, list) or not on_screen(qs, [plain(str(x)) for x in tail]):
        return None
    first = clean_prompt_str(str((qs[0] if isinstance(qs[0], dict) else {}).get("question") or ""))[:200]
    more = f" (+{len(qs) - 1} more)" if len(qs) > 1 else ""
    return {"agent": "claude", "kind": "question", "text": first + more, "cmd": ""} if first else None


def footer_start(rows):
    """Where the footer under the agent's input box starts in a screen's non-blank plain rows; len(rows) when it has none.
    Claude draws a custom status line and its `-- INSERT -- ⏵⏵ auto mode on` line below the box's bottom rule, so the
    input box isn't the last row. A tail that could be anything else (a prompt row, a spinner, an auth or quota error,
    more rows than a footer) is no footer."""
    rule = max((i for i, t in enumerate(rows) if CLOSE_RE.fullmatch(t.strip().replace(" ", ""))), default=-1)
    # Codex's box has no bottom rule: its status line and hint row sit right under its › row, below any older rule
    box = max((i for i, t in enumerate(rows) if t.strip()[:1] == "›" and not MENU_ITEM_RE.match(t.strip())), default=-1)
    if box > rule and any(CODEX_HINT_RE.search(t) for t in rows[box + 1:]):  # (its update banner's, a boxed tool output)
        rule = box
    tail = rows[rule + 1:]
    if rule < 0 or len(tail) > FOOTER_MAX or any(t.strip()[:1] in "❯›>" or BUSY_RE.search(t) or LIMIT_RE.search(t) or DEAD_RE.match(t)
                                                 for t in tail):
        return len(rows)
    return rule + 1


def spinner_above(lines):
    """A running turn's spinner above the input box: scanning up to the agent's last output row (⏺ ● • ✦ at the left
    edge), a row BUSY_RE matches at the left edge (Claude's ✻ …, Codex's • Working …), or a braille spinner at any indent.
    Indented rows are a reply's prose, a task list, a tip or queued text: never the spinner, and never the stop."""
    for x in reversed(lines):
        if not x.strip() or (x[:1].isspace() and not re.match(r"\s*[⠀-⣿]\s", x)):
            continue
        if TRAY_RE.match(x):
            continue
        if x[:1] in "⏺●":  # Claude's and agy's output is never their spinner, whatever it quotes
            return False
        if BUSY_RE.search(x) or CLAUDE_SPIN_RE.match(x):
            return True
        if x[:1] in "•✦":  # Codex's and Gemini's output, which may also be how their spinner row starts
            return False
    return False


def _state_result(label, p, ask=None):
    rest = round((1 - p) / (len(STATES) - 1), 4)
    out = {"state": label, "prob": p, "probs": {k: (p if k == label else rest) for k in STATES}, "provider": "local"}
    if ask:
        out["ask"] = ask
    return out


def _join_terminal_wait(rows):
    """The timer above a command can be wrapped by the terminal, or cut with "…" by Codex, even before its clock starts."""
    for i in range(len(rows) - 1, 0, -1):
        if not re.match(r"^  └ \S", rows[i]):
            continue
        if re.match(r"^[◦•] Waiting for background termin[^)]*…$", rows[i - 1]):
            rows[i - 1] = f"{rows[i - 1][0]} Waiting for background terminal (0s • esc to interrupt)"
            return
        for j in range(i - 2, max(-1, i - 5), -1):
            if not rows[j].startswith(("◦ Waiting for background", "• Waiting for background")):
                continue
            timer = "".join("".join(rows[j:i]).split())
            if match := re.fullmatch(r"[◦•]Waitingforbackgroundterminal\(((?:\d+[hms])+)•esctointerrupt\)"
                                     r"(?:·\d+backgroundterminals?running(?:·/pstoview·/stoptoclose)?)?", timer):
                clock = " ".join(re.findall(r"\d+[hms]", match[1]))
                rows[j:i] = [f"{timer[0]} Waiting for background terminal ({clock} • esc to interrupt)"]
                return
            break


def _trim_tail(lines):
    ls = [screen_line(str(x)).rstrip() for x in lines]
    while ls and not ls[-1].strip():
        ls.pop()
    return [x for x in ls[-60:] if not _LIMIT_NOTICE.match(x) and not _HEADS_UP.match(x)]


TURN_TIME_RE = re.compile(r"(?:Worked|[·✢✳✶✻✽∗*]\w+)for\d+[hms](?:\d+[ms])*"
                          r"(?:[•·](?:done)?\d{1,2}:\d{2}(?:[AP]M)?(?:·\d+shells?stillrunning)?)?")
REPLY_QUESTION_RE = re.compile(r"(?:^|[.!?:]\s+)(?:Which|What|Who|When|Where|Why|How|Should|Shall|May|Would|Could|Can|"
                               r"Do|Does|Did|Is|Are|Have|Has|Want me to|(?:Please\s+)?(?:Choose|Select|Specify|Confirm|Provide))\b", re.I)
GLOB_DECLARATION_RE = re.compile(r"\b(?:glob|pattern)(?:\s*[:=]\s*| is (?!(?:ok(?:ay)?|right|correct|valid|safe|acceptable|supported|case-sensitive)\?$))\S+\?$", re.I)
REPLY_NOTICE_RE = re.compile(r"⚠\ufe0f?(?:Quotanotice|Youhave(?:[1-9]\d?|100)%ofyour(?:weekly|daily|5-?h(?:our)?)(?:limit|quota)left\.)", re.I)


def reply_end(rows, end):
    """Skip notices on either side of a wrapped turn time, only above the composer."""
    while end > 0:
        for i in range(end - 1, max(-1, end - 4), -1):
            trailer = "".join("".join(rows[i:end]).split())
            if not trailer or TURN_TIME_RE.fullmatch(trailer) or REPLY_NOTICE_RE.fullmatch(trailer):
                end = i
                break
        else:
            break
    return end


def _ends_in_question(rows, prompt, passive):
    end = max((i for i, row in enumerate(rows) if row == prompt), default=0)
    while end and (not rows[end - 1] or passive(rows[end - 1])):
        end -= 1
    end = reply_end(rows, end)
    while end and rows[end - 1].strip() in ("", "Next: none"):
        end -= 1
    if not end or not rows[end - 1].endswith("?"):
        return False
    # Trace indented examples back to their author before classifying the whole reply.
    native, width, rest, spaced = False, pane_width(rows[:end]), "", ""
    for i in range(end - 1, -1, -1):
        line = rows[i].strip()
        if not line:
            if prompt.lstrip().startswith(">"):  # agy separates the user's input from its reply
                break
            # Preserve the paragraph boundary while tracing back to the author.
            rest, spaced = "\n" + rest, "\n" + spaced
            continue
        if line.startswith(("└", "⎿", "›", "❯", ">", "$ ", "■")):
            return False
        bullet = rows[i].startswith(("• ", "⏺ ", "● "))
        indented = rows[i].startswith("  ")
        native = native or bullet or indented
        line = line[2:].lstrip() if bullet else line
        rest = line + rest
        spaced = f"{line} {spaced}".rstrip()
        if not i or bullet:
            break
        # The harness indents a continuation. The terminal may split a word or the '?' itself.
        wrap = wrapped_rest(rows[i - 1], rows[i], width)
        if not indented and not wrap:
            break
        if not wrap or wrap[:1].isspace():
            rest = " " + rest
    # tmux drops a space at the right edge, so either reading can be the original text.
    # A literal's label can sit above a blank line, while question words start a new paragraph.
    declarations = [" ".join(s.split()) for s in (rest, spaced)]
    forms = [s.rsplit("\n", 1)[-1].strip() for s in (rest, spaced)]
    # A report heading can introduce CLI usage, a filename pattern or an actual question.
    if any(re.search(r"(?:^|[.!]\s*)(?:What changed|How to [^:?]+):", s, re.I) for s in forms):
        native = True  # the heading itself can ask for a choice
        forms = [s.partition(":")[2].lstrip() for s in forms]
    if any(REPLY_QUESTION_RE.search(s) for s in forms):
        return True
    return native and bool(re.search(r"""[\w`'"’”)\]}]\?$""", rest)) and not any(GLOB_DECLARATION_RE.search(s) for s in declarations)


def _find_ask(nonblank, passive_at, ask):
    for i, line in enumerate(nonblank[:-2]):
        if (re.match(r"^\s*(?:Choose|Select|Pick)\b[^:]*:\s*$", line, re.I)
                and re.match(r"^\s*1\.\s+\S", nonblank[i + 1])
                and re.match(r"^\s*2\.\s+\S", nonblank[i + 2])
                and all(passive_at(j) for j in range(i + 3, len(nonblank)))):
            ask = max(ask, i)
    return ask


def _busy_tail_start(rows, busy, width):
    """Codex puts the active terminal's command directly below its interruptible wait timer. A row that fills the pane
    (width) goes on in the next one. Codex's own wrapping indents what follows instead."""
    start = busy + 1
    if not (busy >= 0 and start < len(rows) and CODEX_WAIT_RE.match(rows[busy]) and re.match(r"^  └ \S", rows[start])):
        return start
    end = start + 1
    while end < min(len(rows), start + WRAPPED_MAX) and (
            re.match(r"^    \s*[^\s•◦›❯└─]", rows[end]) or wrapped_rest(rows[end - 1], rows[end], width)):
        end += 1
    return end


def screen_state(lines, _ask_checked=False):
    """The deterministic reading, for when no System One model is set up: patterns every harness's TUI shares."""
    ls = _trim_tail(lines)
    if not _ask_checked and (ask := prompt_ask(ls)):  # a known harness prompt: stopped on the user, whatever else the screen shows
        return _state_result("waiting_for_user", PROMPT_P, ask=ask)
    nonblank = [x for x in ls if x.strip()]
    _join_terminal_wait(nonblank)  # preserve the physical pane rows for command wrapping
    nonblank = nonblank[:footer_start(nonblank)]  # what's under the input box (a status line) is neither output nor the box
    nonblank = _join_codex_timer(nonblank)
    at = lambda rx: max((i for i, x in enumerate(nonblank) if rx.search(x)), default=-1)
    busy = at(BUSY_RE)
    empty_spans = empty_prompt_spans(nonblank)
    empty_rows = {k for s, e in empty_spans for k in range(s, e + 1)}
    # A loop is current only if the repeated output is the latest substantive output.
    footer = lambda x: x.strip().lower() == "? for shortcuts" or bool(STATUS_BAR_RE.match(x)) or bool(TIP_RE.match(x))
    output = [x.strip() for i, x in enumerate(nonblank) if i not in empty_rows and not footer(x)
              and not re.search(r"\S+://\S+", x)
              and not re.fullmatch(r"[│┃|\s─━═\-–—╭╮╰╯]+", x.strip())]
    repeated = [width for width in range(1, min(4, len(output) // 5) + 1)
                if output[-width * 5:] == output[-width:] * 5 and len("".join(output[-width:])) >= 20]

    border = lambda x: bool(re.fullmatch(r"[│┃|\s─━═\-–—╭╮╰╯]+", x.strip()))
    passive = lambda x: _empty_prompt(x) or border(x) or footer(x)
    passive_at = lambda i: i in empty_rows or border(nonblank[i]) or footer(nonblank[i])
    busy_tail = lambda i: passive_at(i) or bool(BUSY_TAIL_RE.match(nonblank[i]))
    prompt, prompt_end = empty_spans[-1] if empty_spans else (-1, -1)
    idle = prompt >= 0 and prompt_end >= len(nonblank) - 3 and all(border(x) or footer(x) for x in nonblank[prompt_end + 1:])
    recovered = at(re.compile(r"login successful|successfully logged in|logged in as|authentication successful|"
                              r"successfully authenticated|retry succeeded|retried and completed|"
                              r"(?:task|request) (?:successfully )?(?:completed|succeeded)|tests pass(?:ed)?|"
                              r"token accepted|changes complete|finished (?:the )?task|tests are green|"
                              r"resumed after (?:reset|limit)", re.I))
    dead, limited = at(DEAD_RE), at(LIMIT_RE)
    retry = at(re.compile(r"retried with refreshed credentials", re.I))
    wrote = at(re.compile(r"\bwrote\s+\S", re.I))
    done = at(re.compile(r"^\s*Done\.?\s*$", re.I))
    if idle and dead >= 0 and dead < retry < wrote < done:
        recovered = max(recovered, done)  # a successful write and completion after the credential retry
    diagnostic = lambda x: bool(re.search(r"Traceback|Error|Exception|^\s*(?:File |at |Caused by|detail)|"
                                          r"\b(?:failed|denied|unauthorized|quota)\b", x, re.I))
    error_live = lambda i: i >= 0 and (i >= len(nonblank) - 8 or all(diagnostic(nonblank[j]) for j in range(i + 1, len(nonblank)) if not passive_at(j)))
    typed = draft(ls)
    ask = _find_ask(nonblank, passive_at, at(ASK_RE))
    if idle and not typed and _ends_in_question(ls, nonblank[prompt], passive):
        ask = prompt  # the final question follows even a "Done." on the same row
    answered = at(ANSWERED_RE)
    typed_at = max((i for i, x in enumerate(nonblank) if typed and
                    (x.strip()[:1] in "❯›>" or (BOX_RE.search(x.strip()) and BOX_RE.sub("", x.strip()).strip().startswith(">")))), default=-1)
    menu_tail = lambda i: bool(passive_at(i) or re.match(r"^\s*\d+\.\s+\S", nonblank[i]) or re.fullmatch(r"Esc to cancel", nonblank[i].strip(), re.I))
    ask_live = ask >= 0 and ask > answered and ask >= len(nonblank) - 15 and all(menu_tail(j) for j in range(ask + 1, len(nonblank)))
    limit_menu = _is_limit_menu(nonblank, limited, passive, passive_at=passive_at)
    if busy >= 0 and all(busy_tail(j) for j in range(_busy_tail_start(nonblank, busy, pane_width(ls)), len(nonblank))) and busy > max(dead, limited):
        label = "working"
    elif error_live(dead) and dead > max(recovered, ask, typed_at, limited):
        label = "logged_out"
    elif (error_live(limited) and limited > max(recovered, ask, typed_at, dead)) or (
            limit_menu and limited > max(recovered, typed_at, dead)):
        label = "rate_limited"
    elif typed_at > ask:
        label = "unsent_draft"
    elif ask_live:
        label = "waiting_for_user"
    elif any(not idle or any(re.search(r"\b(?:error|fail|retry|exception|traceback)\b|^\$ ", x, re.I)
                             for x in output[-width:]) for width in repeated):
        label = "stuck_looping"
    else:
        label = "finished"
    out = _state_result(label, HEURISTIC_P if label != "finished" else 0.5)
    if label == "finished" and idle and not spinner_above(ls) and not any(TRAY_RE.match(x) for x in nonblank[max(0, prompt - 4):prompt]):
        out["idle"] = True  # an empty input box at the bottom, no spinner or agy task tray over it: the turn is over (agent_state)
    return out


BG_SHELLS_MAX_H = 2  # ponytail: a server an agent left running reads as work this long after its shells were first seen,
# then done; the shells' own pids would tell a server from a slow test run if 2h proves wrong
_SHELLS_CHIP_RE = re.compile(r"(?:^|\s·)\s*\d+ shells?(?:\s+·|$)")  # Claude's mode line: "-- INSERT -- ⏵⏵ … · 2 shells · ← 1 agent"
_MODE_LINE_RE = re.compile(r"^(?:-- (?:INSERT|NORMAL|VISUAL(?:\s+(?:LINE|BLOCK))?|REPLACE) --|⏵⏵|⏸|\? for shor)")
_AGY_TASK_DONE_RE = re.compile(r"\b(?:done|completed|finished|failed|error|exited|cancelled|canceled|stopped)\b", re.I)
_AGY_TASK_ACTIVE_RE = re.compile(r"\b(?:running|working|generating|thinking|waiting|starting|pending|queued|active|spawning)\b", re.I)


def _shells_first_seen(turn, now_ms):
    """When this turn's shells were first seen running (ms), in bg-shells.json under a hash of the turn (the output rows
    above the input box): a new turn, or another agent, shows other rows and has its own clock, and an unchanged screen
    keeps its first sighting however long nobody looks. ponytail: an entry goes after 30 days, so a screen untouched that
    long reads as working for one more BG_SHELLS_MAX_H."""
    f, key = _goals().with_name("bg-shells.json"), hashlib.sha256(turn.encode()).hexdigest()[:16]
    try:
        with locked(f):
            try:
                raw = json.loads(f.read_text())
            except (OSError, ValueError):
                raw = {}
            seen = {k: v for k, v in (raw if isinstance(raw, dict) else {}).items()
                    if isinstance(v, int) and 0 <= now_ms - v < 30 * 86_400_000}  # a future one: a broken clock
            if key not in seen:
                seen[key] = now_ms
                tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(seen))
                os.replace(tmp, f)
    except OSError:  # no writable home: no clock, the chip alone counts
        return now_ms
    return seen[key]


def bg_shells(lines, now_ms=None, *, live_shells=None):
    """Claude ended its turn but its own background shells still run: where the pane's processes can be read
    (`live_shells` is True or False), they decide (no live background command means done, and the 2 h runs from the
    command's own start). Otherwise (`live_shells is None`) the screen is the fallback: the mode line under the input
    box shows "· 2 shells" only while they do, or the start of it ("· 1 shel") where a narrow pane cuts the line
    mid-chip. It can cut the chip whole, so when it's cut (an ellipsis, or within 12 columns of the rule's width) the
    turn's own "✻ … · 2 shells still running" row above the box decides, its wrapped rows joined: once they end, Claude
    posts the shell's notice and a new turn row without the suffix. A whole mode line with no chip is no shells.
    The fallback counts for BG_SHELLS_MAX_H from the first time this turn was seen with shells (_shells_first_seen), so
    a dev server left running doesn't read as work forever."""
    if live_shells is not None:
        return bool(live_shells)
    raw = [p.rstrip() for x in lines if (p := plain(str(x))).strip()]  # indented: a reply's prose, never its spinner
    rows = [t.strip() for t in raw]
    rules = [i for i, t in enumerate(rows) if re.fullmatch(r"[─━═╭╮╰╯]{3,}", re.sub(r"\s", "", t))]
    if not rules or len(rows) - rules[-1] > 10:
        return False
    top = rules[-2] if len(rules) > 1 else rules[-1]  # the box's top rule: a draft in the box isn't the turn
    foot, width = rows[rules[-1] + 1:], len(rows[rules[-1]])
    if spinner_above(raw[:top]):  # a reply saying "ctrl+c to stop" isn't one; full prefix catches spinners above tall task lists
        return False  # mid-turn (a spinner): plain working, and no clock keyed on its ticking seconds
    turn = max((i for i in range(top) if rows[i].startswith("✻")), default=top)
    # a chip the cut took mid-word ("· 1 shel") is still the chip: after /plan, Claude redraws the turn row without its
    # "still running" suffix and adds a ❯ row, so at 40 columns the cut chip is all that's left
    part = any(re.search(r"·\s*\d+ sh(?:e(?:l(?:ls?)?)?)?…?$", t) and (t.endswith("…") or len(t) > width - 12) for t in foot)
    if not part and not any(_SHELLS_CHIP_RE.search(t) for t in foot):
        mode = next((t for t in foot if _MODE_LINE_RE.search(t)), foot[-1] if foot else "")  # notices ("✔ Update installed…") can sit below it
        cut = bool(mode) and (mode.endswith("…") or len(mode) > width - 12)
        # the user spoke since that turn ended, or a shell's own notice came: its row is history. Not any ⏺ row: Claude's
        # own notices (plan mode's) print one under it while the shells run
        if any(rows[i][:1] in "❯>!" or rows[i].startswith("⏺ Background command") for i in range(turn + 1, top)):
            return False
        if not cut or not re.search(r"·\s*\d+ shells? still running\b", " ".join(rows[turn:top])):
            return False
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    key = rows[min(turn, max(0, top - 8)):top]  # the turn's own row too, however long a notice under it
    return now_ms - _shells_first_seen("\n".join(key), now_ms) < BG_SHELLS_MAX_H * 3_600_000


def agy_bg_tasks(lines, now_ms=None):
    """agy ended its turn at an idle `>` prompt, but its background-task or subagent strip below the input divider
    still shows an active row (`● [HH:MM:SS] ... running`, `● Agent(...) · Generating/Working`, or a narrow-pane clipped
    row without a completed status). Only inspects rows below the bottom input divider so transcript text never matches."""
    raw = [p.rstrip() for x in lines if (p := plain(str(x))).strip()]
    rows = [t.strip() for t in raw]
    rules = [i for i, t in enumerate(rows) if re.fullmatch(r"[─━═╭╮╰╯]{3,}", re.sub(r"\s", "", t))]
    if not rules:
        return False
    # agy may draw a third rule below the background-task strip (above the status bar).
    # Walk from the bottom to find the divider directly beneath the idle `>` prompt box.
    r_idx = None
    for idx in range(len(rules) - 1, -1, -1):
        bottom = rules[idx]
        if len(rows) - bottom > 12:
            break
        top = rules[idx - 1] if idx > 0 else max(0, bottom - 3)
        if any(_empty_prompt(t) for t in rows[top:bottom]):
            r_idx = idx
            break
    if r_idx is None:
        return False
    bottom = rules[r_idx]
    top = rules[r_idx - 1] if r_idx > 0 else max(0, bottom - 3)
    if spinner_above(raw[:top]):
        return False
    end = rules[r_idx + 1] if r_idx + 1 < len(rules) else len(rows)
    foot, width = rows[bottom + 1:end], len(rows[bottom])
    running = any(
        not _AGY_TASK_DONE_RE.search(e)
        and (_AGY_TASK_ACTIVE_RE.search(e) or e.endswith(("…", "...")) or len(e) >= max(16, width - 4))
        for e in _agy_task_entries(foot)
    )
    if not running:
        return False
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    key = rows[max(0, top - 8):top] or rows[:bottom]
    return now_ms - _shells_first_seen("agy\n" + "\n".join(key), now_ms) < BG_SHELLS_MAX_H * 3_600_000


def agent_state(lines, agent="", *, live_shells=None):
    """The agent's state from its terminal's last ~60 lines, any harness: one System One choice over STATES
    ({state, prob, probs, provider}; `draft` too when it's unsent_draft). With no model set up (provider local), the patterns decide."""
    import decide  # here, not at the top: decide's haiku path imports harness → greenlight → the adapters → us
    ls = _trim_tail(lines)
    h = screen_state(ls)
    if ls and h["state"] not in ("unsent_draft", "waiting_for_user", "working", "logged_out", "rate_limited", "stuck_looping"):  # observable gates cannot be released by a model
        r = decide.choice("\n".join(ls), QUESTION, STATES, context=f"The agent is {agent}." if agent else "")
        invented = (r["choice"] == "unsent_draft" and not draft(ls)  # nor imposed: a draft the box doesn't show (a dim hint) parks no one
                    # nor work on an idle box: agy's status bar row ("… 🚀 136.3 tok/s") read as working (#567)
                    or r["choice"] == "working" and h.get("idle"))
        if r["provider"] != "local" and r["confidence"] >= 0.7 and not invented:
            h = {"state": r["choice"], "prob": r["confidence"], "probs": r["probs"], "provider": r["provider"]}
    # its turn ended, its background shells/tasks didn't: still at it. After the model, so a question it ended on reaches you
    if h["state"] == "finished" and (((not agent or "claude" in agent.lower()) and bg_shells(ls, live_shells=live_shells))
                                     or ((not agent or "agy" in agent.lower()) and agy_bg_tasks(ls))):
        h = _state_result("working", HEURISTIC_P)
    if h["state"] == "unsent_draft":
        h["draft"] = draft(ls)
    return h


def _goals_raw():
    try:
        g = json.loads(_goals().read_text())
    except (OSError, ValueError):
        return {}
    return g if isinstance(g, dict) else {}


def goals():
    return {path: goal for path, goal in _goals_raw().items() if isinstance(goal, str)}


@contextlib.contextmanager
def locked(f):
    """An exclusive lock beside f (f.lock) for one read-modify-write: two processes never drop each other's change."""
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f.with_name(f.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def set_goal(path, goal):
    gf = _goals()
    with locked(gf):
        g = _goals_raw()
        state_io.set_aside(gf)  # one it can't read holds the other workspaces' goals: never replaced
        g.pop(path, None) if not goal else g.update({path: goal})
        tmp = gf.with_name(f".{gf.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(g, indent=1))
        os.replace(tmp, gf)


def repo_list(worktrees):
    """Orca's `repo list` shape: one entry per repo, named by its folder, keyed by its remote (dash.py task repos, for Settings)."""
    out = {}
    for w in worktrees:
        if w["repoId"] and w["repoId"] not in out:
            out[w["repoId"]] = {"id": w["repoId"], "path": w["repoId"], "displayName": repo_config.repo_name(w["repoId"]),
                                "gitRemoteIdentity": {"canonicalKey": (w.get("projectId") or "").removeprefix("git:")}}
    return {"repos": list(out.values())}
