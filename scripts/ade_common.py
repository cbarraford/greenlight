"""Helpers the non-Orca backends share: git facts Orca reports itself, orca flag parsing, what an agent's terminal shows
(agent_state: one System One choice over its last lines, for any harness; draft: text typed but not sent), and goal
storage for ADEs with no comment/description field."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import unicodedata
import urllib.parse
from pathlib import Path

import bins
from _gl import paths as _paths


def _goals() -> Path:
    return globals().get("GOALS") or _paths.state_path("goals.json")


def __getattr__(name: str):
    if name == "GOALS":
        return _paths.state_path("goals.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
MENU_ITEM_RE = re.compile(r"[❯›●▸]\s*\d\.")  # a picker's highlighted row: Claude ❯, Codex ›, Gemini ●, agy ▸
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\r")
DIM_RE = re.compile(r"\x1b\[2m.*?(?=\x1b\[(?:0|22)?m|$)")  # dim text: Claude's prompt suggestion, not a draft


def default_agent():
    import greenlight  # here, not at the top: greenlight imports the adapters
    return greenlight.CONFIG["agents"][0]


def plain(line, ghost=True):
    return ANSI_RE.sub("", line if ghost else DIM_RE.sub("", line))


def screen_line(line):
    """A screen line as plain text, with the dim ghost text dropped from an input line (❯ › >): Claude's prompt suggestion
    and the placeholders are grey, so read with its colours (capture-pane -e) it isn't mistaken for an unsent draft."""
    t = plain(line)
    lead = t.lstrip()[:1]
    return plain(line, ghost=False) if lead and lead in "❯›>" else t


def git(path, *args):
    p = subprocess.run(bins.argv(["git", "-C", path, *args]), capture_output=True, text=True, timeout=30)
    return p.stdout.strip() if p.returncode == 0 else ""


SSH_HOST_ALIASES = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com"}


def parse_remote_url(remote):
    """Parse SSH/HTTPS/SCP git remote URL -> (host, path) or (None, None).
    Normalizes ssh.github.com / altssh.gitlab.com, strips userinfo, ports, and trailing .git/."""
    u = (remote or "").strip()
    if not u:
        return None, None
    if "://" in u:
        p = urllib.parse.urlparse(u)
        host = (p.hostname or "").lower()
        path = p.path.lstrip("/")
    else:
        m = re.fullmatch(r"(?:[A-Za-z0-9._-]+@)?([^:/]+):(.+)", u)
        if not m:
            return None, None
        host, path = m[1].lower(), m[2].lstrip("/")
    host = SSH_HOST_ALIASES.get(host, host)
    path = re.sub(r"\.git/?$", "", path).rstrip("/")
    return (host, path) if host and path else (None, None)


def project_id(remote):
    # git@gitlab.com:acme/widgets.git | https://gitlab.com/acme/widgets -> git:gitlab.com/acme/widgets
    host, path = parse_remote_url(remote)
    return f"git:{host}/{path}" if host and path else None


def _primary_remote_url(path):
    for name in ("origin", "upstream"):
        if url := git(path, "remote", "get-url", name):
            return url
    remotes = [r for r in git(path, "remote").splitlines() if r.strip()]
    return git(path, "remote", "get-url", remotes[0]) if len(remotes) == 1 else ""


def git_roots(path):
    """Return Git's common directory and main checkout, also for linked worktrees."""
    common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") if path else ""
    repo = str(Path(common).parent) if common.endswith("/.git") else common
    return common, repo


def git_info(path):
    """The Orca worktree fields that come from git."""
    common, repo = git_roots(path)
    return {"path": path, "branch": git(path, "symbolic-ref", "-q", "HEAD") if common else "",
            "isMainWorktree": bool(common) and git(path, "rev-parse", "--path-format=absolute", "--git-dir") == common,
            "repoId": repo, "repo": Path(repo).name if repo else "",
            "projectId": common and project_id(_primary_remote_url(path))}


SCRATCH_ROOTS = None  # tests: a tuple in place of scratch_roots()'s


def scratch_roots():
    """Folders whose checkouts are an agent's or a tool's scratch, never the user's workspaces: the temp dirs (an agent's
    scratchpad under /tmp, macOS's /var/folders) and the caches (~/.cache, ~/Library/Caches)."""
    if SCRATCH_ROOTS is not None:
        return SCRATCH_ROOTS
    home = Path.home()  # S108: paths matched against, never written to
    roots = {tempfile.gettempdir(), "/tmp", "/var/tmp", "/var/folders", os.environ.get("XDG_CACHE_HOME") or "",  # noqa: S108
             str(home / ".cache"), str(home / "Library" / "Caches")}
    # a root holding your home (HOME=/tmp/x, TMPDIR=$HOME) would hide them all: check both spellings of home, as roots carry
    # both (macOS: /var/folders/… resolves to /private/var/folders/…)
    mine = {os.path.realpath(home).rstrip("/") + "/", os.path.normpath(home).rstrip("/") + "/"}
    return tuple(sorted(r for r in {os.path.realpath(r) for r in roots if r} | {os.path.normpath(r) for r in roots if r}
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


BOX_RE = re.compile(r"^[│┃|]\s?|\s?[│┃|]$")  # an input box's side borders (Gemini, opencode)
CLOSE_RE = re.compile(r"[─━═╰╯]{3,}")  # an input box's bottom rule
PLACEHOLDER_RE = re.compile(r'^(?:Type your message(?: or @path/to/file)?|Ask Codex to do anything|Ask anything|Send a message|Try "[^"]+"'
                            r'|[\w-]+ mode: [^()\n]+ \(shift\+tab to cycle\))$', re.I)  # exact known placeholders only; agy's mode hint is grey, not dim
CODEX_HINT_RE = re.compile(r"^\s*(?:[^\w\s] for agents|\? for shortcuts|esc again to edit previous message)(?:\s|$)")  # Codex's hint row under its box ("← for agents · ? for shortcuts", or after one Escape "esc again to edit previous message"): drawn only while the box is empty
CODEX_STATUS_RE = re.compile(r"\bcontext\s+\d+%\s+(?:left|used)\b|\b\d+%\s+context\s+(?:left|used)\b", re.I)  # Codex's status line ("Context 3% used" since 0.177), even wrapped on a narrow pane


def _codex_footer(rows, typed):
    """Where Codex's footer starts in the rows under its › row, len(rows) when none: the last block after a blank row,
    when it holds the hint row, or when text is typed above it and every row joins items with " · " (the status line) or,
    joined, the rows name its context left (the status line wrapped on a narrow pane, a row with no " · ").
    A bare › with text under it and no hint row (a draft begun with Ctrl+J) keeps every row. ponytail: with Codex's status
    line off, a typed last paragraph with a " · " in it (or naming "context 82% left") reads as footer; the draft still
    counts, minus that paragraph."""
    end = max((i for i, x in enumerate(rows) if x.strip()), default=-1)
    gap = max((i for i in range(end) if not rows[i].strip()), default=-1)
    block = rows[gap + 1:end + 1]
    status = CODEX_STATUS_RE.search(" ".join(x.strip() for x in block))
    if gap < 0 or (len(block) > 3 and not status):
        return len(rows)
    if any(CODEX_HINT_RE.search(x) for x in block):
        return gap
    return gap if (typed or any(x.strip() for x in rows[:gap])) and (status or all(" · " in x for x in block)) else len(rows)


CODEX_QUESTION_RE = re.compile(r"Question ([0-9]+)/([0-9]+) \([0-9]+ unanswered\)")


def _codex_question_menu(rows, capture):
    """A sent prompt can run straight into an indented request_user_input picker.
    Require its final controls as well as the cursor. A notes editor has different
    controls. capture-pane with dim text removed also drops the separators and keys.
    """
    cursor = max((i for i, x in enumerate(rows) if x.strip().startswith("›")), default=-1)
    if cursor < 0 or not MENU_ITEM_RE.match(rows[cursor].strip()):
        return False
    if capture is not None:
        # A pasted transcript has the same words but lacks the live reverse-video cursor.
        if not re.search(r"\x1b\[(?:1;)?7m›", capture[cursor - len(rows)]):
            return False
    elif not any(CODEX_QUESTION_RE.fullmatch(x.strip()) for x in rows[:cursor]):
        return False
    footer = " ".join(" ".join(rows[cursor + 1:]).split())
    return bool(re.search(r"\btab to add notes (?:\| enter )?to submit (?:answer|all) "
                          r"(?:(?:\| ←/→ )?to navigate questions )?(?:\| )?(?:esc )?to interrupt$", footer))


def draft(lines, *, capture=None):
    """Text in the agent's input box the user hasn't sent: Claude's ❯ box, Codex's ›, Gemini's │ > … │ (menu rows aren't).
    A plain-text read can't tell a dim placeholder from typed text: the known placeholders read as empty."""
    if q := agy_question(lines):
        return q["typed"]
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
    return _draft_text(parts, under, width)


def _draft_text(parts, under, width):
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
    return "" if PLACEHOLDER_RE.match(text) else text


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
BUSY_RE = re.compile(r"esc to interrupt|esc interrupt|\(esc to cancel\b|ctrl\+c to (?:interrupt|stop|cancel)|"
                     r"^\W{0,3}\S[^(]{0,40}…\s*\(\d+[smh]\b|^\s*[⠀-⣿]\s|\bWorking\s*\((?:\d+[hm] )*\d+[hms]", re.I | re.M)  # spinners and timers
STATUS_BAR_RE = re.compile(
    r"^\s*\[[^\]\n]{2,60}\]\s*(?:[█▓▒░]{2,}(?:\s*\d+%)?|\d+%\s*\||\S.*\s\|\s*(?:[🖥📁✏️🚀]|\+\d+\s+-\d+|\d+(?:\.\d+)?\s*tok/s))"
)  # agy/Claude/TUI bottom status bar
TIP_RE = re.compile(r"^\s*[└╰]\s*Tip:", re.I)  # single-line tip chrome beneath a spinner
BUSY_TAIL_RE = re.compile(r"^\s{2,}(?:⎿\s+)?[●○✓✔✗×⊘]\s+\S|^\s*●\s+(?:\[\d{2}:\d{2}:\d{2}\]\s+\S|Agent\s*\()")  # indented step list or agy task/subagent tray below spinner
ASK_RE = re.compile(r"^\s*(?:[❯›●▸]\s*\d\.\s+\S|Do you want to|Allow (?:execution|command|this)|"
                    r"Waiting for (?:your )?(?:approval|confirmation|input))|(?:\(y/n\)|\[Y/n\]|\[y/N\])\s*$", re.I | re.M)
HEURISTIC_P = 0.75  # a pattern hit: above the 0.7 that greenlight acts on, as the regexes it replaces were acted on
PROMPT_P = 0.9  # a known harness prompt with its options on the bottom rows: the agent is stopped until the user answers

# Every harness's known blocking prompt, in one place: (harness, kind, a line of the prompt). A prompt is live when one of
# these lines sits at most PROMPT_SPAN rows above the screen's last numbered option, and at most PROMPT_TAIL passive rows
# (key hints, a status bar) follow that option: no composer, no newer output, no auth/quota error.
PROMPTS = (
    ("codex", "command", r"Would you like to run the following command\?"),
    ("codex", "edit", r"Would you like to (?:make|apply) the following edits\?"),
    ("codex", "trust", r"Trust this folder\?"),
    ("codex", "approval", r"Press enter to confirm or esc to cancel"),
    ("codex", "update", r"Update available(?:!|\s+·)(?:\s+\S+\s*(?:->|→)\s*\S+|\s*$)"),
    ("codex", "hooks", r"Hooks need review"),
    ("codex", "model_switch", r"Switch to [a-z0-9._-]+ for lower credit usage[?]"),
    ("agy", "trust", r"Do you trust the contents of this (?:project|folder|workspace|directory)\?"),
    ("agy", "command", r"Requesting permission for:?"),
    ("agy", "command", r"Run this command\?"),
    ("claude", "trust", r"Do you trust the files in this folder\?"),
    ("claude", "trust", r"(?:Quick safety check:\s*)?Is this a project you created or one you trust\?"),
    # the one-time bypass-mode warning (Enter picks "No, exit"): answered in the terminal like a trust prompt
    ("claude", "trust", r"WARNING:\s*Claude Code running in Bypass Permissions mode"),
    ("claude", "permission", r"Do you want to (?:proceed|make this edit|create|allow|run)\b.*\?"),
    ("claude", "plan", r"(?:Claude has written up a plan\b.*)?Would you like to proceed\?"),  # ExitPlanMode's approval
    ("gemini", "trust", r"Do you trust this folder\?"),
    ("gemini", "command", r"Allow execution of\b.*\?"),
    ("gemini", "edit", r"Apply this change\?"),
)
PROMPT_RES = [(h, k, re.compile(r"^\s*(?:[^\w\s]{1,3}\s*)?" + rx, re.I)) for h, k, rx in PROMPTS]
PROMPT_SPAN, PROMPT_TAIL = 21, 5
OPTION_RE = re.compile(r"^\s*(?:[❯›●▸>]\s*)?(\d+)\.\s+(\S.*)")
_TRUST_OPT_BODY = (
    r"(?:Yes(?:,\s*(?:I\s+accept|I\s+trust(?:\s+this)?\s+(?:folder|project|workspace|directory)(?:\s+and\s+its\s+repository)?"  # a linked worktree's
    r"|trust(?:\s+this)?\s+(?:folder|project|workspace|directory)|proceed))?"
    r"|No(?:,\s*(?:exit|don't trust(?:\s+(?:this\s+)?(?:folder|project|workspace|directory))?|do not trust|cancel|quit))?"
    r"|Trust(?:\s+(?:this|parent))?\s+(?:folder|project|workspace|directory|and continue)"
    r"|(?:Don't|Do not)\s+trust(?:\s+(?:this\s+)?(?:folder|project|workspace|directory))?"
    r"|Exit)"
)
_UNNUM_TRUST_OPT_RE = re.compile(r"^\s*(?:[❯›●▸>]\s*)?" + _TRUST_OPT_BODY + r"\s*$", re.I)
_CURSOR_TRUST_OPT_RE = re.compile(r"^\s*[❯›●▸>]\s*" + _TRUST_OPT_BODY + r"\s*$", re.I)
# output that only comes after a prompt was answered (a tool ran, an approval was noted); not a dialog's own `• Edited …`
OUTPUT_RE = re.compile(r"^\s*(?:[•●⏺]\s+(?:Ran|Running|Read|Explored|Called)\b|⏺\s+\w+\(|✔\s+You approved)")
ANSWERED_RE = re.compile(r"User selected|Command allowed|Approval granted|\bDone\.|Task completed", re.I)
CMD_RE = re.compile(r"^\s*\$\s+(\S.*)$|^\s*(?:Bash|Shell|Run)\((.+)\)\s*$")
RULE_RE = re.compile(r"[\s╌┄┈─━═\-]+")
CMD_HEAD_RE = re.compile(r"^\s*(?:Requesting permission for:?|Bash command|Command)\s*$", re.I)
_BOX_UNI_RE = re.compile(r"^[│┃]\s*|\s*[│┃]$")
_CTRL_RE = re.compile(r"\x1b(?:P.*?\x1b\\|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)|[\x00-\x1f\x7f-\x9f]")
_NO_CMD_KINDS = frozenset({"edit", "trust", "update", "plan", "hooks"})
HOOK_COUNT_RE = re.compile(r"^(\d+) hooks?\b", re.I)  # the rest of the sentence may wrap in a narrow pane
HOOK_OPTIONS = ("Review hooks", "Trust all and continue", "Continue without trusting (hooks won't run)")
_CLAUDE_NO_CMD_RE = re.compile(r"Do you want to (?:make this edit|create)\b", re.I)
_GEMINI_CMD_RE = re.compile(r"Allow execution of:?\s*(.+?)\??$", re.I)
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


def _is_limit_menu(nonblank, limited, passive, *, stripped=False):
    """True when lines after `limited` are a harness usage-limit menu rather than a genuine question or approval."""
    if limited < 0 or limited < len(nonblank) - 18:
        return False
    tail = [x for x in nonblank[limited + 1:] if not passive(x)]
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


def clean_prompt_str(s):
    """Sanitize untrusted terminal prompt text/cmd: strip ANSI/control chars, collapse whitespace, redact secrets."""
    if s is None or isinstance(s, bool):
        return ""
    t = " ".join(_CTRL_RE.sub(" ", str(s)).split())
    if not t:
        return ""
    import audit  # here: stdlib-only secret scrubber; keeps ade_common lightweight at import time
    return audit.redact_secrets(t)


def code_span(s):
    """Wrap s in a CommonMark code span that backticks inside s cannot break out of."""
    ticks = "`" * (max((len(m[0]) for m in re.finditer(r"`+", s)), default=0) + 1)
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{ticks}{pad}{s}{pad}{ticks}"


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


def _prompt_rows(lines):
    """Screen rows as prompt_ask reads them: plain, box sides stripped, blank and ─ rules gone; opencode's ┃ is its composer."""
    out = []
    for x in lines:
        t = " ".join(_CTRL_RE.sub(" ", plain(str(x))).split())
        if not t:
            continue
        if t == "┃" or (t.startswith("┃") and not t.endswith("┃")):
            out.append("›")
            continue
        if t.startswith("|") and t.endswith("|") and len(t) >= 2:
            t = t[1:-1].strip()
        else:
            t = _BOX_UNI_RE.sub("", t).strip()
        if t and not re.fullmatch(r"[\s─━═\-–—╭╮╰╯]+", t):
            out.append(t)
    return out[-60:]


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


def _menu_restarts(rows, start, end):
    """True when rows[start:end + 1] starts a second numbered list (option number repeats or drops)."""
    prev = 0
    for x in rows[start:end + 1]:
        if m := OPTION_RE.match(x):
            n = int(m[1])
            if n <= prev:
                return True
            prev = n
    return False


def _hook_menu(rows, start):
    """Numbered hook choices, joining only continuation rows that complete a known choice."""
    numbered = []
    for i in range(start, len(rows)):
        if not (m := OPTION_RE.match(rows[i])):
            continue
        number, label = int(m[1]), m[2].strip()
        expected = HOOK_OPTIONS[number - 1] if 1 <= number <= len(HOOK_OPTIONS) else ""
        j = i + 1
        while expected.startswith(label) and label != expected and j < len(rows) and not OPTION_RE.match(rows[j]):
            joined = next((candidate for candidate in (f"{label} {rows[j]}", f"{label}{rows[j]}")
                           if expected.startswith(candidate)), "")
            if not joined:
                break
            label, j = joined, j + 1
        numbered.append((number, label))
    return numbered


def _prompt_cmd(rows, top, i, last, agent, kind="", text=""):
    """The command the prompt at rows[i] (its dialog from rows[top]) asks to run: in the dialog before its first option
    (codex `$ …`, the row after agy's header), else the row after the header above it (Claude's `Bash command`, past its
    description and ╌ rule; agy's `Command`), stopping at older options or output."""
    if kind in _NO_CMD_KINDS or (agent == "claude" and _CLAUDE_NO_CMD_RE.search(text)):
        return ""
    if agent == "gemini":
        m = _GEMINI_CMD_RE.search(text)
        return m[1].strip() if m else ""
    first_opt = next((j for j in range(top, last + 1) if OPTION_RE.match(rows[j])), last)
    for j in range(top, first_opt):
        if m := CMD_RE.match(rows[j]):
            return (m[1] or m[2]).strip()
    if agent != "codex":
        for j in range(top, first_opt):
            if CMD_HEAD_RE.match(rows[j]) and j + 1 < first_opt and not any(rx.search(rows[j + 1]) for _, _, rx in PROMPT_RES):
                return rows[j + 1].strip()
    head = {"claude": r"\s*Bash command\s*", "agy": r"\s*(?:Command|Requesting permission for:?)\s*"}.get(agent)
    if not head:
        return ""
    for j in range(i - 1, max(-1, i - 35), -1):
        if OPTION_RE.match(rows[j]) or OUTPUT_RE.match(rows[j]):
            return ""  # an older dialog's options, or output: its command isn't this one's
        if re.fullmatch(head, rows[j], re.I):
            k = next((k + 1 for k in range(j + 1, min(j + 4, i)) if RULE_RE.fullmatch(rows[k])), j + 1)
            return rows[k].strip() if k < i else ""
    return ""


AGY_HEAD_RE = re.compile(r"Question (\d+)/(\d+):(?: (\S.*))?")
AGY_OPTION_RE = re.compile(r"([> ]) (\d+)\.(?: \[([ x])\])?(?: (.*))?")
AGY_FOOT_RE = re.compile(r"\s+(?:↑/↓ Nav|enter Submit)")  # cut short by a narrow pane; its permission prompts' starts the same


def agy_question(lines):
    """Antigravity's ask_question picker, when it's the last thing on screen, else None:
    {index, total, question, options: [(digit, label)], checked: digits or None when only one can be picked, write: the digit
    of Write-in, the last row only this picker has, cursor: the highlighted digit, writing: the Write-in box is open, typed:
    the text in it}. Its rows wrap to the left edge, and a pane too short for it scrolls its question off (question "")."""
    rows = [t for x in lines if (t := plain(str(x)).rstrip())]
    feet = [i for i, x in enumerate(rows) if AGY_FOOT_RE.match(x)]
    foot = feet[-1] if feet else -1
    if foot < 0 or len(rows) - 1 - foot > PROMPT_TAIL or any(x.lstrip()[0] in "❯›>─●" for x in rows[foot + 1:]):
        return None  # back at its composer, or at work
    old = feet[-2] if len(feet) > 1 else -1  # an earlier picker's footer: what's above it isn't this one's
    head = max((i for i in range(old + 1, foot) if AGY_HEAD_RE.fullmatch(rows[i])), default=-1)
    start = max(old, head) + 1
    box = next((i for i in range(start, foot) if rows[i].strip() == "Your answer:"), None)
    m = AGY_HEAD_RE.fullmatch(rows[head]) if head >= 0 else None
    body = rows[start:foot if box is None else box]
    first = max((i for i, x in enumerate(body) if (o := AGY_OPTION_RE.fullmatch(x)) and o[2] == "1"), default=0)  # the question may hold a list too
    question = " ".join([m[3] or "", *map(str.strip, body[:first])]).strip() if m else ""
    opts: list[tuple[str, str]] = []
    marks: list[str | None] = []
    cursor: list[str] = []
    for x in body[first:]:
        o = AGY_OPTION_RE.fullmatch(x)
        if o and opts and int(o[2]) != int(opts[-1][0]) + 1:
            opts, marks, cursor = [], [], []  # option 1 scrolled off: a list in the reply above it
        if o:
            opts.append((o[2], o[4] or ""))
            marks.append(o[3])
            cursor += [o[2]] if o[1] == ">" else []
        elif opts:
            opts[-1] = (opts[-1][0], f"{opts[-1][1]} {x.strip()}".strip())
    if len(cursor) != 1 or not re.fullmatch(r"Write-in(?:\.{3}|…)", opts[-1][1]):
        return None
    write = opts.pop()[0]
    return {"index": int(m[1]) if m else 0, "total": int(m[2]) if m else 0, "question": question, "options": opts, "write": write,
            "checked": {k for (k, _), c in zip(opts, marks, strict=False) if c == "x"} if opts and all(marks[:-1]) else None,
            "cursor": cursor[0], "writing": box is not None, "typed": "" if box is None else " ".join(x.strip() for x in rows[box + 1:foot])}


def prompt_ask(lines):
    """The known prompt (PROMPTS) the agent is stopped on at the bottom of its screen, else None:
    {agent, kind, text (its question), cmd (the command it asks to run, when it shows one)}."""
    if q := agy_question(lines):
        return {"agent": "agy", "kind": "question", "text": clean_prompt_str(q["question"])[:200], "cmd": ""}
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


TABS_RE = re.compile(r"^\s*←.*(?:☐|☒)")  # Claude Code's picker for several questions: "←  ☒ Repo  ☐ Mechanism  ✔ Submit  →"
TURN_TAIL = 256 << 10  # bytes of a Claude transcript read for its turn's end: a pending question and the last reply sit there
_TURNS: dict = {}  # (transcript, mtime, size) -> claude_scan's answer: one read per transcript change, however many panes ask


def claude_scan(lines):
    """(the unanswered AskUserQuestion tool_use block or None, the last reply's text) in Claude transcript lines (JSON).
    A prompt you typed after the reply starts a new turn: its text is no reply to show."""
    pend, said = None, ""
    for line in lines:
        try:
            d = json.loads(line)
            content = (d.get("message") or {}).get("content") if isinstance(d, dict) else None
        except (ValueError, AttributeError):
            continue
        if content is None:
            continue
        if d.get("type") == "user" and not d.get("isMeta") and (isinstance(content, str) or any(isinstance(b, dict) and b.get("type") == "text" for b in content or [])):
            said = ""
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                pend = b
            elif b.get("type") == "tool_result" and pend and b.get("tool_use_id") == pend.get("id"):
                pend = None
            elif b.get("type") == "text" and d.get("type") == "assistant" and str(b.get("text") or "").strip():
                said = str(b["text"]).strip()
    return pend, said


def claude_projects():
    """Where Claude keeps transcripts: one folder per login (subscriptions.py)."""
    import subscriptions  # noqa: PLC0415 - it imports greenlight, which imports this module

    return subscriptions.transcripts("claude")


def claude_transcripts(path, login=None):
    """The Claude transcripts of sessions in path: every login's, only one's (its directory), or none's ("")."""
    if login == "":
        return []
    folder = re.sub(r"[^A-Za-z0-9]", "-", path)
    return [f for root in ([Path(login) / "projects"] if login else claude_projects()) for f in (root / folder).glob("*.jsonl")]


def _scan_turn_file(f, st, kind, scanner):
    key = (kind, str(f), st.st_mtime, st.st_size)
    if key not in _TURNS:
        with f.open("rb") as fh:
            fh.seek(max(0, st.st_size - TURN_TAIL))
            lines = fh.read().split(b"\n")[1 if st.st_size > TURN_TAIL else 0:]  # a line cut by the seek is dropped
        if len(_TURNS) >= 128:
            _TURNS.clear()
        _TURNS[key] = scanner(x.decode("utf-8", "replace") for x in lines if x.strip())
    return _TURNS[key]


def claude_turn(path, since_ms=None, login=None):
    """claude_scan of the newest Claude transcript of a session in path: (pending AskUserQuestion block, last reply).
    since_ms: one written before then is another session's (the pane's own has said nothing yet). login: the directory of the
    login the pane runs under, where known: another login's agent in the same worktree never speaks for it."""
    try:
        f = max(claude_transcripts(path, login), key=lambda f: f.stat().st_mtime)
        st = f.stat()
        if since_ms and st.st_mtime * 1000 < since_ms:
            return None, ""
        return _scan_turn_file(f, st, "claude", claude_scan)
    except (OSError, ValueError):  # no transcript (max of nothing), or it went away
        return None, ""


def agy_scan(lines):
    """The last assistant reply in Antigravity transcript.jsonl lines. A USER_INPUT resets it for the new turn."""
    said = ""
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        kind = d.get("type")
        if kind == "USER_INPUT":
            said = ""
        elif kind == "PLANNER_RESPONSE" and (text := str(d.get("content") or "").strip()):
            said = text
    return said


def codex_scan(lines):
    """The last assistant reply in Codex rollout JSONL lines. A user turn resets it so an earlier reply is never reused."""
    said = ""
    for line in lines:
        try:
            d = json.loads(line)
            p = (d.get("payload") or {}) if isinstance(d, dict) else {}
        except (ValueError, AttributeError):
            continue
        if not isinstance(p, dict):
            continue
        ptype = p.get("type")
        if ptype == "user_message":
            said = ""
        elif ptype == "agent_message" and (msg := str(p.get("message") or "").strip()):
            said = msg
        elif ptype == "message" and p.get("role") in ("user", "assistant"):
            parts = [t for b in (p.get("content") or []) if isinstance(b, dict)
                     and (t := str(b.get("text") or "").strip()) and not t.startswith("<")]
            if parts:
                said = "" if p["role"] == "user" else "\n\n".join(parts)
    return said


def _agy_turn_by_sid(root, session_id, since_ms):
    tr = root / "brain" / str(session_id) / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        st = tr.stat()
    except OSError:
        return ""
    if st.st_size <= 0 or (since_ms and st.st_mtime * 1000 < since_ms):
        return ""
    try:
        return _scan_turn_file(tr, st, "agy", agy_scan)
    except OSError:
        return ""


def agy_turn(path, since_ms=None, *, session_id=None, exclude_sids=None):
    """The latest assistant reply from Antigravity's transcript.jsonl for `path`, scoped to `since_ms` and optional `session_id`."""
    root = Path(os.environ.get("AGY_HOME") or Path.home() / ".gemini/antigravity-cli")
    if session_id:
        return _agy_turn_by_sid(root, session_id, since_ms)
    import agent_sessions  # noqa: PLC0415 - imports greenlight, which imports this module

    db_path = root / "conversation_summaries.db"
    try:
        if not path or not db_path.is_file():
            return ""
    except OSError:
        return ""
    uri_map = agent_sessions._agy_uri_map({path})
    excluded = set(exclude_sids) if exclude_sids else set()
    best = None
    for sid, keys, _ in agent_sessions._load_agy_rows(db_path):
        if sid in excluded or not any(k in uri_map for k in keys):
            continue
        tr = root / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            st = tr.stat()
        except OSError:
            continue
        if st.st_size <= 0 or (since_ms and st.st_mtime * 1000 < since_ms):
            continue
        if best is None or st.st_mtime > best[0]:
            best = (st.st_mtime, tr, st)
    if not best:
        return ""
    try:
        return _scan_turn_file(best[1], best[2], "agy", agy_scan)
    except OSError:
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


def codex_turn(path, since_ms=None, login=None):
    """The latest assistant reply from Codex's newest rollout for `path`, scoped to `since_ms` and `login`."""
    if not path or login == "":
        return ""
    import agent_sessions  # noqa: PLC0415 - imports greenlight, which imports this module
    import subscriptions  # noqa: PLC0415 - imports greenlight, which imports this module

    roots = [Path(login) / "sessions"] if login else subscriptions.transcripts("codex")
    cutoff = max(0.0, since_ms / 1000.0 - 1.0) if since_ms else (time.time() - 30 * 86400)
    want = agent_sessions._path_alias_map({path})
    best = None
    for ent in _iter_codex_rollouts(roots, cutoff):
        try:
            st = ent.stat()
        except OSError:
            continue
        if st.st_size <= 0 or (since_ms and st.st_mtime * 1000 < since_ms) or (best and st.st_mtime <= best[0]):
            continue
        ep = Path(ent.path)
        cwd, real_cwd, _ = agent_sessions._codex_rollout_head(ep, st.st_ino, st.st_size)
        if cwd in want or (real_cwd and real_cwd in want):
            best = (st.st_mtime, ep, st)
    if not best:
        return ""
    try:
        return _scan_turn_file(best[1], best[2], "codex", codex_scan)
    except OSError:
        return ""


def agent_said(kind, path, since_ms=None, login=None, *, session_id=None, exclude_sids=None):
    """Latest assistant reply from the transcript for Claude, Antigravity, or Codex, scoped to `since_ms`."""
    if kind == "claude":
        return claude_turn(path, since_ms=since_ms, login=login)[1]
    if kind == "agy":
        return agy_turn(path, since_ms=since_ms, session_id=session_id, exclude_sids=exclude_sids)
    if kind == "codex":
        return codex_turn(path, since_ms=since_ms, login=login)
    return ""


SAID_H_TAIL = 2000  # chars of a reply its hash covers: under every copy's cut (the scan row keeps 3000, the live listing 4000)


def said_hash(said):
    """A reply's identity: the same text is the same turn, so a reply ask found by one scan holds until the agent says more.
    Only its last SAID_H_TAIL chars count, so the scan row's shorter copy and the live listing's longer one hash the same."""
    s = str(said or "").rstrip()[-SAID_H_TAIL:].strip()
    return hashlib.sha1(s.encode()).hexdigest()[:12] if s else ""


def on_screen(questions, tail):
    """Whether these (transcript) questions are the picker on screen: its tab bar, or one question's own words, show.
    A stale question from a session that died waiting must never stand in for a permission prompt."""
    if not questions:
        return False
    if any(TABS_RE.match(str(x)) for x in tail):
        return True
    screen = "".join("".join(str(x).lstrip("│ ") for x in tail).split())  # without spaces: a row can break at a hyphen
    return any((w := "".join(" ".join(str(q.get("question") or "").split())[:40].split())) and w in screen for q in questions if isinstance(q, dict))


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


FOOTER_MAX = 6  # rows a harness draws under its input box's bottom rule (Claude: a status line, its mode line)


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


CLAUDE_SPIN_RE = re.compile(r"^[·✢✳✶✻✽*]\s\S.*…\s*\(\d+[hms]\b")  # its status text may hold a ( before the …
TRAY_RE = re.compile(r"^[●◯]\s+(?:\[\d{2}:\d{2}:\d{2}\]|Agent\s*\(|\d+\s+(?:background\s+)?(?:tasks?|subagents?|agents?)\b)")  # agy's background-task / subagent row: under its spinner or divider, not its output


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


def _empty_prompt(x):
    t = x.strip()
    if t in ("┃", "│", "|"):
        return True
    if t[:1] in "❯›>" and (not t[1:].strip() or PLACEHOLDER_RE.match(t[1:].strip())):
        return True
    inner = BOX_RE.sub("", t).strip() if BOX_RE.search(t) else ""
    return bool(inner.startswith(">") and (not inner[1:].strip() or PLACEHOLDER_RE.match(inner[1:].strip())))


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


def _find_ask(nonblank, passive, ask):
    for i, line in enumerate(nonblank[:-2]):
        if (re.match(r"^\s*(?:Choose|Select|Pick)\b[^:]*:\s*$", line, re.I)
                and re.match(r"^\s*1\.\s+\S", nonblank[i + 1])
                and re.match(r"^\s*2\.\s+\S", nonblank[i + 2])
                and all(passive(x) for x in nonblank[i + 3:])):
            ask = max(ask, i)
    return ask


def _cells(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pane_width(rows):
    """The widest row, which is the pane's width when one fills it (a wrapped row does, so does Codex's box). ponytail: one
    less when a space was cut off the end of every full row, so a joined line can miss that space."""
    return max((_cells(x) for x in rows), default=0)


def wrapped_rest(prev, row, width):
    """What row adds when the pane split prev's line into it (a space cut off at the edge comes back), else ""."""
    if not row.strip() or re.match(r"^\s*[•◦›❯└─]", row) or _cells(prev) < width - 1:
        return ""
    return row if _cells(prev) >= width else " " + row


# Codex's timer row without its spaces: a pane narrower than the row wraps it anywhere, dropping a space at the edge.
CODEX_TIMER_RE = re.compile(r"[◦•][^()]{1,80}\((?:\d+[hms])+•esctointerrupt\)(?:·\d+backgroundterminals?running(?:·/pstoview)?(?:·/stoptoclose)?)?")
CODEX_WAIT_RE = re.compile(r"^[◦•] Waiting for background terminal \(\d+[hms]\b.*esc to interrupt\)")
WRAPPED_MAX = 6  # rows one wrapped timer or command may take


def _join_codex_timer(rows):
    """The last Codex timer on one row again when the pane wrapped it. Only its own text joins: any other row stays."""
    i = next((i for i in range(len(rows) - 1, -1, -1) if re.match(r"^[◦•] [^()]{1,80}\(\d", rows[i])), -1)
    if i < 0:
        return rows
    for n in range(min(WRAPPED_MAX, len(rows) - i), 1, -1):
        if CODEX_TIMER_RE.fullmatch("".join("".join(rows[i:i + n]).split())):
            label, _, rest = "".join(rows[i:i + n]).partition("(")
            clock = " ".join(re.findall(r"\d+[hms]", rest.partition("•")[0]))
            return [*rows[:i], f"{label.rstrip()} ({clock} • esc to interrupt)", *rows[i + n:]]
    return rows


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
    # A loop is current only if the repeated output is the latest substantive output.
    footer = lambda x: x.strip().lower() == "? for shortcuts" or bool(STATUS_BAR_RE.match(x)) or bool(TIP_RE.match(x))
    output = [x.strip() for x in nonblank if not _empty_prompt(x) and not footer(x)
              and not re.search(r"\S+://\S+", x)
              and not re.fullmatch(r"[│┃|\s─━═\-–—╭╮╰╯]+", x.strip())]
    repeated = [width for width in range(1, min(4, len(output) // 5) + 1)
                if output[-width * 5:] == output[-width:] * 5 and len("".join(output[-width:])) >= 20]

    border = lambda x: bool(re.fullmatch(r"[│┃|\s─━═\-–—╭╮╰╯]+", x.strip()))
    passive = lambda x: _empty_prompt(x) or border(x) or footer(x)
    busy_tail = lambda x: passive(x) or bool(BUSY_TAIL_RE.match(x))
    prompt = max((i for i, x in enumerate(nonblank) if _empty_prompt(x)), default=-1)
    idle = prompt >= 0 and prompt >= len(nonblank) - 3 and all(border(x) or footer(x) for x in nonblank[prompt + 1:])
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
    error_live = lambda i: i >= 0 and (i >= len(nonblank) - 8 or all(diagnostic(x) for x in nonblank[i + 1:] if not passive(x)))
    typed = draft(ls)
    ask = _find_ask(nonblank, passive, at(ASK_RE))
    if idle and not typed and _ends_in_question(ls, nonblank[prompt], passive):
        ask = prompt  # the final question follows even a "Done." on the same row
    answered = at(ANSWERED_RE)
    typed_at = max((i for i, x in enumerate(nonblank) if typed and
                    (x.strip()[:1] in "❯›>" or (BOX_RE.search(x.strip()) and BOX_RE.sub("", x.strip()).strip().startswith(">")))), default=-1)
    menu_tail = lambda x: bool(passive(x) or re.match(r"^\s*\d+\.\s+\S", x) or re.fullmatch(r"Esc to cancel", x.strip(), re.I))
    ask_live = ask >= 0 and ask > answered and ask >= len(nonblank) - 15 and all(menu_tail(x) for x in nonblank[ask + 1:])
    limit_menu = _is_limit_menu(nonblank, limited, passive)
    if busy >= 0 and all(busy_tail(x) for x in nonblank[_busy_tail_start(nonblank, busy, pane_width(ls)):]) and busy > max(dead, limited):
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


def bg_shells(lines, now_ms=None):
    """Claude ended its turn but its own background shells still run: the mode line under the input box shows "· 2 shells"
    only while they do, or the start of it ("· 1 shel") where a narrow pane cuts the line mid-chip. It can cut the chip
    whole, so when it's cut (an ellipsis, or within 12 columns of the rule's width) the turn's own "✻ … · 2 shells still
    running" row above the box decides, its wrapped rows joined: once they end, Claude posts the shell's notice and a new
    turn row without the suffix. A whole mode line with no chip is no shells.
    It counts for BG_SHELLS_MAX_H from the first time this turn was seen with shells (_shells_first_seen), so a dev
    server left running doesn't read as work forever. ponytail: the turn's rows rewrap on a resize, which restarts it."""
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


def _agy_task_entries(foot):
    """Join each `● [HH:MM:SS] ...` row in an agy footer with any wrapped continuation rows beneath it."""
    entries: list[str] = []
    active = False
    for t in foot:
        if TRAY_RE.match(t):
            entries.append(t)
            active = True
        elif active and not (STATUS_BAR_RE.match(t) or TIP_RE.match(t) or t.lower() == "? for shortcuts"
                             or re.fullmatch(r"[─━═╭╮╰╯]{3,}", re.sub(r"\s", "", t))):
            entries[-1] = f"{entries[-1]} {t}"
        else:
            active = False
    return entries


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


def agent_state(lines, agent=""):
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
    if h["state"] == "finished" and (((not agent or "claude" in agent.lower()) and bg_shells(ls))
                                     or ((not agent or "agy" in agent.lower()) and agy_bg_tasks(ls))):
        h = _state_result("working", HEURISTIC_P)
    if h["state"] == "unsent_draft":
        h["draft"] = draft(ls)
    return h


def goals():
    try:
        return json.loads(_goals().read_text())
    except (OSError, ValueError):
        return {}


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
        g = goals()
        g.pop(path, None) if not goal else g.update({path: goal})
        tmp = gf.with_name(f".{gf.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(g, indent=1))
        os.replace(tmp, gf)


def repo_list(worktrees):
    """Orca's `repo list` shape: one entry per repo, named by its folder, keyed by its remote (dash.py task repos, for Settings)."""
    out = {}
    for w in worktrees:
        if w["repoId"] and w["repoId"] not in out:
            out[w["repoId"]] = {"id": w["repoId"], "path": w["repoId"], "displayName": Path(w["repoId"]).name,
                                "gitRemoteIdentity": {"canonicalKey": (w.get("projectId") or "").removeprefix("git:")}}
    return {"repos": list(out.values())}
