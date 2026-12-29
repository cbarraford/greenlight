"""Work that began on a paired phone (phone_chief.py): what it may not do, wherever it ends up.

A phone's Chief turn runs with GREENLIGHT_FROM=phone, which its agent and every command that agent starts inherit. Two layers read it:
  held_command()   which commands the phone may approve at all. An allowlist, so one nobody thought of is held. This is the boundary:
                   Chief runs with no rules of the user's own (chat.py), so every other command that changes something comes here first.
  refuse()         inside the functions that merge, sign off, promote or accept a verdict: the backstop, for a way in that was missed.
tmux_server.py drops the variable from the panes it starts, so an agent put to work from the phone is an ordinary agent."""
from __future__ import annotations

import dataclasses
import os
import re
import shlex
import time
import unicodedata

ENV = "GREENLIGHT_FROM"
WHY = "This stays on your Mac: ask Chief there."
PROMPT = (" In this conversation the user is on their iPhone, away from the Mac: keep replies short, in plain words, with no tables, visuals or "
          "[hexes], [stage], [console] or [open] marks. From here nobody can merge, approve or sign off an MR, promote autonomy, accept a "
          "verifier's verdict, trust a folder, start full send or steward, or lift a hold, and Greenlight refuses it. Asked for one of those, "
          "say it stays on the Mac and they can ask you there; never look for another way to do it. Read GitHub and GitLab with one plain gh or "
          "glab command: numbers, --repo, --json, --search, --state and --limit work, --jq, --template, redirects and variables don't.")
ENGINES = ("claude", "codex")  # whose safe mode is known to hold: Claude runs with our rules only, Codex with no shell at all

# Our own scripts, by "<script> <subcommand>". Not dash.py answer or tree goal|hold|cfg|rm, ade terminal send, peers.py, audit.py,
# adopt.py, autonomy.py, decisions.py, fullsend.py or ws_state.py steward: each can merge, sign off, promote, or lift what stops a merge.
# `dash.py park` too, except to park: a parked goal isn't merged.
SCRIPTS = frozenset({
    "brief.py show", "chat_tabs.py add", "chat_tabs.py close", "chat_tabs.py list", "chat_tabs.py rename", "chat_tabs.py select",
    "ci_intel.py summary", "dash.py ask", "dash.py board", "dash.py forge",
    "dash.py run", "dash.py transcript", "dash.py trees", "diag.py bench", "diag.py doctor", "diag.py errors", "diag.py summary",
    "diag.py tail", "greenlight.py history", "greenlight.py note", "greenlight.py scan", "greenlight.py report", "peers.py boards",
    "peers.py locate", "placement.py list", "stacks.py list", "tasks.py add", "tasks.py close", "tasks.py drop", "tasks.py list",
    "tasks.py note", "tasks.py reopen", "tasks.py show", "ws_state.py brief", "ws_state.py show", "ws_state.py top",
})
SCRIPT_DEEPER = frozenset({  # "<script> <subcommand> <verb>", for the ones whose second word decides
    "dash.py tree diff", "dash.py tree info", "dash.py tree new", "greenlight.py ade terminal list", "greenlight.py ade terminal read",
    "greenlight.py ade worktree create", "greenlight.py ade worktree list", "greenlight.py ade worktree show",
})
FORGE = {
    "gh": {"pr": {"checks", "close", "comment", "create", "diff", "list", "reopen", "status", "view"},
           "issue": {"close", "comment", "create", "edit", "list", "reopen", "status", "view"},
           "run": {"cancel", "list", "rerun", "view"}, "repo": {"view"}},
    "glab": {"mr": {"close", "create", "diff", "list", "reopen", "view"},  # not note: GitLab does what a comment's /merge says
             "issue": {"close", "create", "list", "note", "reopen", "update", "view"}, "ci": {"list", "retry", "status", "view"}},
}
GIT = frozenset({"diff", "log", "rev-parse", "show", "status"})
# Only ones that can't write: not uniq (its second file), printf (-v sets a variable, and runs code) or date (-s). Nor jq and ps:
# both can print the environment
PLAIN = frozenset({"cat", "cut", "column", "df", "du", "echo", "egrep", "fgrep", "grep", "head", "ls", "pwd",
                   "stat", "tail", "tr", "uname", "wc", "whoami"})
NO_FILES = frozenset({"df", "echo", "pwd", "tr", "uname", "whoami"})  # their arguments are never a file's name
GREPS = frozenset({"egrep", "fgrep", "grep"})
FORGE_VERBS = frozenset({"cancel", "close", "reopen", "rerun", "retry"})  # they take a number and a repository, nothing else
FORGE_DATA = frozenset({"--repo", "-R", "--json", "--limit", "-L", "--state", "--author", "--assignee", "--base", "--branch", "--head", "--label",
                        "--milestone", "--status", "--workflow"})
SLASH = re.compile(r"(?:^|=|^-\w|\\n)\s*/\w+(?:\s|\\n|$)")  # "/merge" on a line of a comment is an order to the forge
ORDERS = frozenset({"dash.py run", "dash.py ask", "dash.py tree new", "greenlight.py ade worktree create", "greenlight.py note",
                    "tasks.py add", "tasks.py note", "tasks.py close", "tasks.py reopen", "tasks.py drop"})  # their words reach an agent, or Chief
MERGES = re.compile(r"--?[\w-]*(?:merge|approve|admin|auto\b)", re.I)  # a forge flag that merges or approves
BOT = re.compile(r"(?:/|@[\w\[\]-]+\s.*?)\b(?:merge|approve|squash)\b", re.I)  # words a forge or its bots act on: "/merge", "@dependabot merge"
# The only flags for the verbs that write: others take words from a file, a template, a commit or an editor, which the phone doesn't show
WRITES = frozenset({"comment", "create", "edit", "note", "update"})
FLAGS = frozenset({"-a", "-B", "-b", "-d", "-H", "-l", "-m", "-R", "-r", "-s", "-t", "-y", "--add-label", "--assignee", "--base", "--body", "--description", "--draft",
                   "--head", "--label", "--message", "--milestone", "--remove-label", "--repo", "--reviewer", "--source-branch", "--target-branch", "--title", "--yes"})
# A command bash reads just as chief_perms._segments does: outside quotes nothing it would expand, escape or take for a comment, no
# expansion in double quotes, and no quoted text that is only an operator. Without this, what is checked isn't what runs.
LITERAL = re.compile(r"""(?:[^\s'"\\$`#{}*?\[\]~\x00-\x1f\x7f]|[ \t]|'(?![();<>&|]+')[^']*'|"(?![();<>&|]+")(?:[^"\\$`]|\\["\\])*")*""")
# Text a phone shows as nothing at all, which could split or hide a word: besides Unicode's format characters (Cf)
UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0e\uffa0\U000e0100-\U000e01ef]|(?<=\\w)\ufe0f")
# Chief's own shell is zsh, which reads two more things than bash outside quotes: =name as that program's file, and ^ in file names
ZSH = re.compile(r"\^|(?:^|[\s;&|'])=")
QUOTED = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*\"""")
# A redirect that writes and reads nothing, whole and outside quotes. Never across a newline: that would join two commands into one
QUIET = re.compile(rf"({QUOTED.pattern})|(?<![ \t])[ \t]+(?:2>&1|[12]?>[ \t]?/dev/null|0?<[ \t]?/dev/null)(?=[ \t\n;|&]|$)")
# Unquoted `~/` at the start of a word (never bare `~`, `~user`, `~+`, or mid-word `~`), matching bash and zsh tilde expansion
_TILDE = re.compile(rf"({QUOTED.pattern})|(^|[ \t;|&])~/")
GREP_BARE = re.compile(r"-[ivnclLoHhrwxEFqsa]+|-[ABCm]\d+|--(?:in|ex)clude(?:-dir)?=.*|--(?:ignore-case|line-number|recursive|word-regexp|fixed-strings)")  # none takes a file
_GREP_LINKS = re.compile(r"--de|--di|-[^-]*[RSd]")
_GREP_RECURSIVE = re.compile(r"--rec|-[^-]*r")
_GREP_FILE_FLAG = re.compile(r"-[^-e]*f|--(?:file?(?:=|$)|exclude-f)")
_DU_FILE_FLAG = re.compile(r"-[^-]*X|--exclude-")
_FILE_LIST_FLAG = re.compile(r"--files(?:0|-from)")
_FILE_LIST_PREFIXES = {
    "sort": ("--fil", "--files0-from"),  # --fi is ambiguous with --field-separator
    "wc": ("--f", "--files0-from"),
    "du": ("--f", "--files0-from"),
    "tar": ("--files", "--files-from"),
}
SHORT_FLAG_MAX = 64  # cap single-dash prefix scan before failing closed (guards against O(N^2) long-arg DoS)
HOOK_CMD_MAX = 16_384  # cap hook command length before failing closed
HOOK_WORDS_MAX = 256  # cap total argv words inspected per hook invocation
WALK_BUDGET = 5000  # max filesystem entries walked across an entire hook invocation
HOOK_DEADLINE_SECS = 3.0  # internal deadline well under Claude's 10 s PreToolUse hook timeout
PREFIX_WRAPPERS = frozenset({
    "xargs", "env", "nice", "nohup", "time", "timeout", "stdbuf", "command", "exec",
    "sudo", "doas", "builtin", "eval", "watch", "parallel",
    "noglob", "nocorrect", "repeat", "foreach", "function", "always", "-",
    "!", "if", "then", "elif", "else", "do", "while", "until", "for", "case", "select", "coproc",
})


def here() -> bool:
    return os.environ.get(ENV) == "phone"


def refuse() -> None:
    """Stop this process: for a CLI's own entry point."""
    if here():
        raise SystemExit(WHY)


def _secret_name(name: str) -> bool:
    import chief_perms  # noqa: PLC0415
    low = name.lower()
    return low in chief_perms.SECRET_NAMES or low.endswith(chief_perms.SECRET_EXTS)


def secret(path: str) -> bool:
    """Whether a file in the state folder holds a token or key (chief_perms._secret_rules says the same to Claude)."""
    import chief_perms  # noqa: PLC0415
    rel = os.path.relpath(os.path.realpath(path).lower(), os.path.realpath(chief_perms.home()).lower()).split(os.sep)  # macOS ignores case
    return rel[0] != ".." and (rel[0] in chief_perms.SECRET_DIRS or _secret_name(rel[-1]))


@dataclasses.dataclass
class _WalkLimits:
    """Shared path cache, entry budget, and monotonic deadline for one hook invocation."""
    cache: dict[str, bool] = dataclasses.field(default_factory=dict)
    remaining: int = WALK_BUDGET
    deadline: float = 0.0

    def expired(self) -> bool:
        return self.deadline > 0.0 and time.monotonic() >= self.deadline


def walk_limits() -> _WalkLimits:
    return _WalkLimits(remaining=WALK_BUDGET, deadline=time.monotonic() + HOOK_DEADLINE_SECS)


def _is_file_list_flag(cmd_name: str, arg: str) -> bool:
    """Whether `arg` is a file-list flag (or unambiguous GNU prefix abbreviation) that reads target paths from a file or stdin."""
    flag = arg.split("=", 1)[0]
    if _FILE_LIST_FLAG.match(flag):
        return True
    if spec := _FILE_LIST_PREFIXES.get(cmd_name):
        min_prefix, full_flag = spec
        return flag.startswith(min_prefix) and full_flag.startswith(flag)
    return False


def _walk_has_secret(real: str, limits: _WalkLimits) -> bool | None:
    """Return True/False when the subtree walk completes cleanly, or None when budget/deadline forced fail-closed."""
    stack = [real]
    try:
        while stack:
            if limits.expired():
                return None
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    if limits.expired():
                        return None
                    limits.remaining -= 1
                    if limits.remaining < 0:
                        return None
                    if entry.is_symlink():
                        if secret(entry.path):
                            return True
                    elif _secret_name(entry.name):
                        return True
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
    except OSError:
        return True  # fail closed on unreadable subtrees inside the state folder
    return False


def _has_secret(real: str, *, limits: _WalkLimits | None = None) -> bool:
    """Whether `real` is an ancestor of the state folder, `diag`, or a folder inside the state folder containing any secret."""
    if limits is not None and real in limits.cache:
        return limits.cache[real]
    if limits is not None and limits.expired():
        return True
    import chief_perms  # noqa: PLC0415
    home_real = os.path.realpath(chief_perms.home())
    low, home_low = real.lower(), home_real.lower()
    common = os.path.commonpath([low, home_low])
    if common == low or low == os.path.join(home_low, "diag"):
        res = True
    elif common != home_low:
        res = False
    elif secret(real):
        res = True
    elif not os.path.isdir(real):
        res = False
    else:
        walked = _walk_has_secret(real, limits if limits is not None else _WalkLimits(remaining=WALK_BUDGET))
        if walked is None:
            return True  # budget or deadline exhausted: fail closed without caching partial walk
        res = walked
    if limits is not None:
        limits.cache[real] = res
    return res


def in_reach(path: str, roots: list[str] | None = None) -> bool:
    """Whether this is inside one of Chief's own folders at all, a secret or not."""
    import chief_perms  # noqa: PLC0415 - it imports this module
    real = os.path.realpath(path)
    dirs = chief_perms.profile()["permissions"]["additionalDirectories"] if roots is None else roots
    return any(os.path.commonpath([real, r]) == r for r in map(os.path.realpath, dirs))


def readable(path: str, deep: bool = False, *, perms: dict[str, list[str]] | None = None,
             limits: _WalkLimits | None = None) -> bool:
    """Whether Chief may read this file or folder without asking: one of its own folders, and no secret or other window's workspace.
    Links are followed first. `deep`: everything below it too."""
    import chief_perms  # noqa: PLC0415 - it imports this module
    real = os.path.realpath(path)
    within = lambda p, r: os.path.commonpath([p, r]) == r
    perms = chief_perms.profile()["permissions"] if perms is None else perms
    kept_out = [os.path.realpath(r) for r in chief_perms.excluded_dirs(perms)]
    if deep and (any(within(r, real) for r in kept_out) or _has_secret(real, limits=limits)):
        return False
    return in_reach(real, perms["additionalDirectories"]) and not any(within(real, r) for r in kept_out) and not secret(real)


def _quotes_clean(cmd: str) -> bool:
    """Linear O(N) check that quotes are balanced and no unquoted backslash exists (guards against quadratic QUOTED backtracking)."""
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\":
            return False
        if c == "'":
            j = cmd.find("'", i + 1)
            if j == -1:
                return False
            i = j + 1
        elif c == '"':
            i += 1
            while i < n and cmd[i] != '"':
                i += 2 if cmd[i] == "\\" else 1
            if i >= n:
                return False
            i += 1
        else:
            i += 1
    return True


def _normalize_cmd(cmd: str) -> str | None:
    """Strip no-op /dev/null redirects and expand unquoted word-initial `~/` to $HOME/ (quoted so spaces stay one word)."""
    if not _quotes_clean(cmd):
        return None
    text = QUIET.sub(lambda m: m[1] if m[1] is not None else " ", cmd)
    if "~/" not in text:
        return text
    qhome: str | None = None
    bad = False

    def _sub(m: re.Match[str]) -> str:
        nonlocal qhome, bad
        if m[1] is not None:
            return m[1]
        if qhome is None:
            home_dir = os.path.expanduser("~")
            if not os.path.isabs(home_dir) or any(ord(c) < 0x20 or ord(c) == 0x7f for c in home_dir):
                bad = True
                return m[0]
            qhome = shlex.quote(home_dir)
        return f"{m[2]}{qhome}/"

    out = _TILDE.sub(_sub, text)
    return None if bad else out


def _plain_segments(text: str) -> tuple[list[tuple[list[str], bool]], list[str]] | None:
    import chief_perms  # noqa: PLC0415
    norm = _normalize_cmd(text)
    if norm is None or not LITERAL.fullmatch(norm) or ZSH.search(QUOTED.sub("'", norm)):
        return None
    return chief_perms._segments_with_ops(norm)


def _may_consume_dashes(head: str, prev: str) -> bool:
    """Whether `prev` immediately before `--` could consume `--` as its own option-argument."""
    if not prev.startswith("-") or prev == "-" or "=" in prev:
        return False
    return head != "cat" and not (head in GREPS and GREP_BARE.fullmatch(prev))


def _split_plain_args(head: str, rest: list[str]) -> tuple[list[str], list[str]] | None:
    """Split argv after the command into option flags (before `--`) and positional arguments (including anything after `--`).
    Returns None (fail closed) when `--` could be consumed as an option-argument and another flag-like token follows."""
    has_dd = "--" in rest
    if has_dd:
        i = rest.index("--")
        before, after = rest[:i], rest[i + 1:]
    else:
        before, after = rest, []
    if head in GREPS:  # "-A 3" is "-A3" (only before `--`)
        before = [a + nxt if re.fullmatch("-[ABCm]", a) and nxt.isdecimal() else a
                  for prev, a, nxt in zip(["", *before], before, [*before[1:], ""], strict=False)
                  if not (a.isdecimal() and re.fullmatch("-[ABCm]", prev))]
    if has_dd and before and any(a.startswith("-") and a != "-" for a in after) and _may_consume_dashes(head, before[-1]):
        return None
    flags = [a for a in before if a.startswith("-") and a != "-"]
    pos = [a for a in before if not a.startswith("-") or a == "-"] + after
    return flags, pos


def _grep_operands(flags: list[str], pos: list[str]) -> tuple[bool, list[str], bool]:
    """For grep-family commands: `(bare, file_pos, searches_cwd)` after dropping the pattern when flags are all bare."""
    bare = all(GREP_BARE.fullmatch(a) for a in flags)
    recursive = any(_GREP_RECURSIVE.match(a) for a in flags)
    file_pos = pos[1:] if pos and bare else list(pos)
    return bare, file_pos, recursive and (not file_pos or not bare)


def _word_touches_secret(cmd_name: str, word: str, cwd: str, limits: _WalkLimits | None) -> bool:
    """Whether `word` (or any attached flag value inside it) names or walks into a state-folder secret."""
    if limits is not None and limits.expired():
        return True
    paths = _word_paths(word)
    if paths is None:
        return True
    for name in paths:
        real = os.path.realpath(os.path.join(cwd, name))
        if secret(real) or cmd_name not in ("ls", "du", "stat") and _has_secret(real, limits=limits):
            return True
    return False


def _flag_has_secret(head: str, flags: list[str], cwd: str, limits: _WalkLimits | None) -> bool:
    """Whether any flag carries a path traversal, overlong cluster, or attached/inline secret path."""
    return any("/" in a or ".." in a or _word_touches_secret(head, a, cwd, limits) for a in flags)


def _plain_ok(argv: list[str], cwd: str, *, perms: dict[str, list[str]] | None = None,
              limits: _WalkLimits | None = None) -> bool:
    """A command that only prints. The files it names must be ones Chief may read."""
    head, rest = argv[0], argv[1:]
    if head in NO_FILES:
        return True
    split = _split_plain_args(head, rest)
    if split is None:
        return False
    flags, pos = split
    if any(_is_file_list_flag(head, a) for a in flags):
        return False
    if head == "du" and any(_DU_FILE_FLAG.match(a) for a in flags):
        return False
    if head not in ("cut", "column") and _flag_has_secret(head, flags, cwd, limits):
        return False
    if head in GREPS:
        if any(_GREP_LINKS.match(a) or _GREP_FILE_FLAG.match(a) for a in flags):  # follows links or reads patterns from a file
            return False
        _, file_pos, searches_cwd = _grep_operands(flags, pos)
        files = [a for a in file_pos if a != "-"]
        if searches_cwd:
            files.append(cwd)
    else:
        files = [a for a in pos if a != "-"]
    return all(
        ".." not in a.split("/") and readable(os.path.join(cwd, a), deep=head in GREPS, perms=perms, limits=limits)
        for a in files
    )


def forge_read(argv: list[str]) -> bool:
    """A gh or glab command that only reads, with nothing but data after it: no --jq or --template (both read the environment), no
    browser, plugin or file. What Chief may run without asking, from the phone and in Codex (chief_read.py)."""
    import chief_perms  # noqa: PLC0415
    if tuple(argv[:3]) not in {(cli, group, verb) for cli, group, verbs in chief_perms.FORGE_READS for verb in verbs}:
        return False
    rest = iter(argv[3:])
    named = 0
    for word in rest:
        flag, eq, value = word.partition("=") if word.startswith("--") else (word, "", "")
        if flag in FORGE_DATA or flag == "--search":
            value = value if eq else next(rest, "")
            repo = flag in ("--repo", "-R")
            if not re.fullmatch(r"[\w@][\w.,/@-]*" if repo else r"[^\s-].*", value) or repo and argv[0] == "gh" and value.count("/") > 1:  # a/b/c names another host
                return False
        elif not word.startswith("-"):  # a number, a branch or a repository; never a link, which can name another host
            named += 1
            if named > 1 or not re.fullmatch(r"\w[\w./-]*", word) or argv[1] == "repo" and word.count("/") > 1:
                return False
        elif word not in ("--comments", "--name-only", "--patch", "--log", "--log-failed"):
            return False
    return True


def free(cmd: object, cwd: str, *, limits: _WalkLimits | None = None) -> bool:
    """Whether the phone's Chief may run this without a tap (chief_perms.hook): forge reads, and what only prints them."""
    import chief_perms  # noqa: PLC0415
    if not isinstance(cmd, str) or len(cmd) > HOOK_CMD_MAX:
        return False
    parsed = _plain_segments(cmd)
    if not parsed:
        return False
    parts, _ = parsed
    if sum(len(argv) for argv, _ in parts) > HOOK_WORDS_MAX or not any(argv[0] in FORGE for argv, _ in parts):
        return False
    if any(_is_file_list_flag(os.path.basename(argv[0]), a) for argv, _ in parts for a in argv[1:]):
        return False
    perms = chief_perms.profile()["permissions"]
    lim = walk_limits() if limits is None else limits
    return all(
        forge_read(argv) or argv[0] in PLAIN and _plain_ok(argv, cwd, perms=perms, limits=lim)
        for argv, _ in parts
    )


def _word_paths(word: str) -> list[str] | None:
    """Candidate file paths inside a command argument, including attached flag values like -f../x, -bfsecrets/x or --file=x.
    None means a single-dash flag cluster exceeded SHORT_FLAG_MAX and callers should fail closed."""
    if not word:
        return []
    if word.startswith("--"):
        if "=" in word:
            val = word.split("=", 1)[1]
            return [val] if val else []
        return [word]
    if word.startswith("-") and len(word) > 2:
        slash = word.find("/", 2)
        end = slash + 1 if slash != -1 else len(word)
        if end > SHORT_FLAG_MAX:
            return None
        vals = [word[i:] for i in range(2, end)]
        if "=" in word:
            vals.append(word.split("=", 1)[1])
        return list(dict.fromkeys(v for v in vals if v))
    return [word]


def _follows_links(cmd_name: str, args: list[str], cwd: str) -> bool:
    if cmd_name == "diff":
        if any(re.match(r"--rec|-[^-]*r|--(?:fr|to)", a) for a in args):
            return True
        return any(os.path.isdir(os.path.join(cwd, p)) for a in args for p in (_word_paths(a) or ()))
    return (cmd_name == "rg" and any(a == "--follow" or re.match(r"-[^-]*L", a) for a in args)
            or cmd_name in GREPS and any(_GREP_LINKS.match(a) for a in args)
            or cmd_name == "find" and any(a in ("-L", "-follow") for a in args))


def _cd_unsafe(parts: list[tuple[list[str], bool]], ops: list[str]) -> bool:
    """True when `cd` could fail or run in a pipeline subshell without updating cwd for later commands.
    Only a single leading `cd <dir> && ...` with no `;` or `||` guarantees later segments run in `<dir>`."""
    moves = [argv for argv, _ in parts if argv[0] == "cd"]
    if not moves:
        return False
    if len(moves) > 1 or any(len(argv) != 2 or argv[1].startswith("-") for argv in moves):
        return True
    return len(parts) > 1 and (parts[0][0][0] != "cd" or ops[0] != "&&" or any(op in (";", "||") for op in ops))


def _may_tell_words(argv: list[str], cmd_name: str) -> list[str] | None:
    """Words of `argv` that could name or walk a filesystem path; None means ambiguous `--` (fail closed)."""
    if forge_read(argv) or cmd_name in NO_FILES:
        return []
    if cmd_name in ("cut", "column"):
        split = _split_plain_args(cmd_name, argv[1:])
        return None if split is None else split[1]
    if cmd_name in GREPS:
        split = _split_plain_args(cmd_name, argv[1:])
        if split is None:
            return None
        flags, pos = split
        bare, file_pos, searches_cwd = _grep_operands(flags, pos)
        base = [*flags, *file_pos] if bare else list(argv[1:])
        return [*base, *(["."] if searches_cwd else [])]
    return [*argv[1:], *(["."] if cmd_name == "rg" else [])]


def may_tell(cmd: object, cwd: str, *, limits: _WalkLimits | None = None) -> bool:
    """Whether a command could print a secret from the state folder. Claude runs what only reads without asking, and its rules see a file's
    name but not a search of the folder it's in. One we can't read plainly might."""
    import chief_perms  # noqa: PLC0415
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    if len(cmd) > HOOK_CMD_MAX:
        return True
    parsed = _plain_segments(cmd)
    if parsed is None:
        return True
    parts, ops = parsed
    if sum(len(argv) for argv, _ in parts) > HOOK_WORDS_MAX or _cd_unsafe(parts, ops):
        return True
    lim = walk_limits() if limits is None else limits
    for argv, _ in parts:
        cmd_name = os.path.basename(argv[0])
        if ("=" in argv[0] or cmd_name in PREFIX_WRAPPERS
                or cmd_name in chief_perms.WRAPPERS and any(os.path.basename(a) == "xargs" for a in argv[1:])):
            return True  # env assignments, shell keywords, wrappers and stdin-built commands can hide what is read
        if any(_is_file_list_flag(cmd_name, a) for a in argv[1:]) or _follows_links(cmd_name, argv[1:], cwd):
            return True  # file-list indirection and link-following can reach secrets from any workspace
        words = _may_tell_words(argv, cmd_name)
        if words is None or any(_word_touches_secret(cmd_name, word, cwd, lim) for word in words):
            return True
        if argv[0] == "cd":
            cwd = os.path.realpath(os.path.join(cwd, argv[1]))
    return False


def _forge_ok(argv: list[str]) -> bool:
    cli, group, verb, args = argv[0], argv[1], argv[2], argv[3:]
    if verb not in FORGE[cli].get(group, ()):
        return False
    if verb in WRITES:
        return _says_all(verb, args) and not any(MERGES.match(a) or BOT.search(a) for a in args)
    if verb in FORGE_VERBS:
        repo = [i for i, a in enumerate(args) if a in ("-R", "--repo")]
        words = [a for i, a in enumerate(args) if i not in repo and i - 1 not in repo]
        return all(re.fullmatch(r"[\w][\w./-]*", args[i + 1]) if i + 1 < len(args) else False for i in repo) and \
            all(w.isdecimal() or w == "--failed" and verb == "rerun" for w in words)
    return forge_read(argv)


def _git_ok(argv: list[str]) -> bool:
    """git -C <a workspace> <verb> …. Only a workspace itself: any other folder's git config can name a program for git to run."""
    import chief_perms  # noqa: PLC0415
    if len(argv) < 4 or argv[1] != "-C" or argv[2] not in chief_perms.worktrees():
        return False
    verb, args = argv[3], argv[4:]
    if verb == "fetch":  # a remote's name and branches; no refspec, path, transport or --upload-pack
        names = [a for a in args if not a.startswith("-")]
        return all(re.fullmatch(r"[\w./-]+", a) and (not a.startswith("-") or a in ("--prune", "--all", "--tags")) for a in args) \
            and not any("/" in a or a.startswith(".") for a in names[:1])
    # git takes shortened flags, and compares any two files when one is outside the workspace or --no-index says so
    return verb in GIT and not any(a.startswith(("--o", "--e", "--te", "--no-i", "-O", "/")) and a != "--oneline" or ".." in a.split("/") for a in args)


def _says_all(verb: str, args: list[str]) -> bool:
    """Whether a forge command that writes has all its words in it. "-" and a comment without any ask for them in an editor."""
    if any(re.fullmatch(r"(?:--?[\w-]+=)?-", a) or re.match(r"-[^\s]", a) and a.split("=")[0] not in FLAGS for a in args):
        return False
    words = [v if eq else after for a, after in zip(args, [*args, ""][1:], strict=True) for f, eq, v in [a.partition("=")] if f in ("-b", "--body", "-m", "--message")]
    return verb not in ("comment", "note") or bool(words) and all(w.strip() for w in words)


def _names(argv: list[str]) -> set[str]:
    """What a call of one of our scripts may be listed as: "dash.py tree", "dash.py tree new"…"""
    return {" ".join([os.path.basename(argv[1]), *argv[2:n]]) for n in range(3, 6)} if argv[0] == "python3" and len(argv) > 1 else set()


def _is_our_script(path: str, scripts_dir: str) -> bool:
    if not os.path.isabs(path) or ".." in path.split("/"):
        return False
    canon = os.path.realpath(scripts_dir)
    allowed = {scripts_dir, canon}
    skill_exp = os.path.expanduser("~/.claude/skills/greenlight/scripts")
    if os.path.realpath(skill_exp) == canon:
        allowed.add(skill_exp)
    return os.path.dirname(path) in allowed and os.path.realpath(path) == os.path.join(canon, os.path.basename(path))


def _part_ok(argv: list[str], scripts_dir: str) -> bool:
    head, rest = argv[0], argv[1:]
    if head in PLAIN:
        import chief_perms  # noqa: PLC0415
        return _plain_ok(argv, chief_perms.home())  # chat.py runs it in a folder of its own in there
    if head in FORGE and len(rest) > 1:
        return _forge_ok(argv)
    if head == "git":
        return _git_ok(argv)
    if head == "python3" and rest and _is_our_script(rest[0], scripts_dir):
        if (mine := [os.path.basename(rest[0]), *rest[1:]])[:2] == ["dash.py", "park"]:
            return mine[3:] == ["on"]
        return bool(_names(argv) & (SCRIPTS | SCRIPT_DEEPER))
    return False


def held_command(cmd: str) -> str | None:
    """Why the phone may not approve this command, or None. Every part must be one it may."""
    import chief_perms  # noqa: PLC0415 - these import this module
    import phone_answers  # noqa: PLC0415
    if UNSEEN.search(cmd) or any(unicodedata.category(c) == "Cf" for c in cmd):
        return WHY  # what the phone shows isn't all there is
    text = _normalize_cmd(cmd)
    parts = chief_perms._segments(text) if text is not None and LITERAL.fullmatch(text) else None
    if parts is None or not all(_part_ok(argv, chief_perms.SCRIPTS) for argv, _ in parts):
        return WHY
    if any(piped and argv[0] == "python3" and before[0] != "echo" for (before, _), (argv, piped) in zip(parts, parts[1:], strict=False)):
        return WHY  # a script of ours would act on words the phone doesn't show
    if any(argv[0] in FORGE and (piped or any(SLASH.search(a) for a in argv)) for argv, piped in parts):
        return WHY  # what a pipe brings can't be read here
    if any(_names(argv) & ORDERS for argv, _ in parts) and phone_answers.told(" ".join(a for argv, _ in parts for a in argv)):
        return WHY
    return None


def held_run(cmd: list[str]) -> bool:
    """Whether one of our own forge calls merges or approves (greenlight.run)."""
    return here() and [os.path.basename(cmd[0]) if cmd else "", *cmd[1:3]] in (
        ["gh", "pr", "merge"], ["gh", "pr", "review"], ["glab", "mr", "merge"], ["glab", "mr", "approve"])
