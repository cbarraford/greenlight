"""Work that began on a paired phone (phone_chief.py): what it may not do, wherever it ends up.

A phone's Chief turn runs with GREENLIGHT_FROM=phone, which its agent and every command that agent starts inherit. Two layers read it:
  held_command()   which commands the phone may approve at all. An allowlist, so one nobody thought of is held. This is the boundary:
                   Chief runs with no rules of the user's own (chat.py), so every other command that changes something comes here first.
  refuse()         inside the functions that merge, sign off, promote or accept a verdict: the backstop, for a way in that was missed.
tmux_server.py drops the variable from the panes it starts, so an agent put to work from the phone is an ordinary agent."""
from __future__ import annotations

import os
import re

ENV = "GREENLIGHT_FROM"
WHY = "This stays on your Mac: ask Chief there."
PROMPT = (" In this conversation the user is on their iPhone, away from the Mac: keep replies short, in plain words, with no tables, visuals or "
          "[hexes], [stage], [console] or [open] marks. From here nobody can merge, approve or sign off an MR, promote autonomy, accept a "
          "verifier's verdict, trust a folder, start full send or steward, or lift a hold, and Greenlight refuses it. Asked for one of those, "
          "say it stays on the Mac and they can ask you there; never look for another way to do it.")
ENGINES = ("claude", "codex")  # whose safe mode is known to hold: Claude runs with our rules only, Codex with no shell at all

# Our own scripts, by "<script> <subcommand>". Not dash.py answer or tree goal|hold|cfg|rm, ade terminal send, peers.py, audit.py,
# adopt.py, autonomy.py, decisions.py, fullsend.py or ws_state.py steward: each can merge, sign off, promote, or lift what stops a merge.
# `dash.py park` too, except to park: a parked goal isn't merged.
SCRIPTS = frozenset({
    "brief.py show", "campaigns.py status", "ci_intel.py summary", "dash.py ask", "dash.py board", "dash.py forge",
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
# Only ones that can't write: not uniq (its second file), printf (-v sets a variable, and runs code) or date (-s)
PLAIN = frozenset({"cat", "cut", "column", "df", "du", "echo", "egrep", "fgrep", "grep", "head", "jq", "ls", "ps", "pwd",
                   "stat", "tail", "tr", "uname", "wc", "whoami"})
SLASH = re.compile(r"(?:^|=|^-\w)\s*/\w+(?:\s|$)")  # "/merge" in a comment is an order to the forge
MERGES = re.compile(r"--?[\w-]*(?:merge|approve|admin|auto\b)", re.I)  # a forge flag that merges or approves
BOT = re.compile(r"(?:/|@[\w\[\]-]+\s.*?)\b(?:merge|approve|squash)\b", re.I)  # words a forge or its bots act on: "/merge", "@dependabot merge"
# The only flags for the verbs that write: others take words from a file, a template, a commit or an editor, which the phone doesn't show
WRITES = frozenset({"comment", "create", "edit", "note", "update"})
FLAGS = frozenset({"-a", "-B", "-b", "-d", "-H", "-l", "-m", "-R", "-r", "-s", "-t", "-y", "--add-label", "--assignee", "--base", "--body", "--description", "--draft",
                   "--head", "--label", "--message", "--milestone", "--remove-label", "--repo", "--reviewer", "--source-branch", "--target-branch", "--title", "--yes"})
# A command bash reads just as chief_perms._segments does: outside quotes nothing it would expand, escape or take for a comment, no
# expansion in double quotes, and no quoted text that is only an operator. Without this, what is checked isn't what runs.
LITERAL = re.compile(r"""(?:[^\s'"\\$`#{}*?\[\]~\x00-\x1f\x7f]|[ \t]|'(?![();<>&|]+')[^']*'|"(?![();<>&|]+")(?:[^"\\$`]|\\["\\])*")*""")


def here() -> bool:
    return os.environ.get(ENV) == "phone"


def refuse() -> None:
    """Stop this process: for a CLI's own entry point."""
    if here():
        raise SystemExit(WHY)


def _says_all(verb: str, args: list[str]) -> bool:
    """Whether a forge command that writes has all its words in it. "-" and a comment without any ask for them in an editor."""
    if any(re.fullmatch(r"(?:--?[\w-]+=)?-", a) or re.match(r"-[^\s]", a) and a.split("=")[0] not in FLAGS for a in args):
        return False
    words = [v if eq else after for a, after in zip(args, [*args, ""][1:], strict=True) for f, eq, v in [a.partition("=")] if f in ("-b", "--body", "-m", "--message")]
    return verb not in ("comment", "note") or bool(words) and all(w.strip() for w in words)


def _part_ok(argv: list[str], scripts_dir: str) -> bool:
    head, rest = argv[0], argv[1:]
    if head in PLAIN:
        return True
    if head in FORGE and len(rest) > 1:
        if rest[1] in WRITES and not _says_all(rest[1], rest[2:]):
            return False
        return rest[1] in FORGE[head].get(rest[0], ()) and not any(MERGES.match(a) or BOT.search(a) for a in rest[2:])
    if head == "git" and len(rest) > 2 and rest[0] == "-C":
        if rest[2] == "fetch":  # a remote and branches; no refspec, transport or --upload-pack
            return all(re.fullmatch(r"[\w./-]+", a) and (not a.startswith("-") or a in ("--prune", "--all", "--tags")) for a in rest[3:])
        return rest[2] in GIT and not any(a.startswith(("--o", "--e", "--te")) and a != "--oneline" for a in rest[3:])  # git takes shortened flags
    if head == "python3" and rest and os.path.dirname(rest[0]) == scripts_dir:
        mine = [os.path.basename(rest[0]), *rest[1:]]
        if mine[:2] == ["dash.py", "park"]:
            return mine[3:] == ["on"]
        return any(" ".join(mine[:n]) in known for n, known in ((2, SCRIPTS), (3, SCRIPT_DEEPER), (4, SCRIPT_DEEPER)))
    return False


def held_command(cmd: str) -> str | None:
    """Why the phone may not approve this command, or None. Every part must be one it may."""
    import asks  # noqa: PLC0415 - these import this module
    import chief_perms  # noqa: PLC0415
    import phone_answers  # noqa: PLC0415
    parts = chief_perms._segments(cmd) if LITERAL.fullmatch(cmd) else None
    if parts is None or not all(_part_ok(argv, chief_perms.SCRIPTS) for argv, _ in parts):
        return WHY
    words = [a for argv, _ in parts for a in argv]
    if any(argv[0] in FORGE for argv, _ in parts) and any(SLASH.search(a) for a in words):
        return WHY
    if any(argv[0] == "python3" for argv, _ in parts) and asks.risky_say(" ".join(words), pattern=phone_answers.MAC_TOLD):
        return WHY  # what an agent it starts would be told
    return None


def held_run(cmd: list[str]) -> bool:
    """Whether one of our own forge calls merges or approves (greenlight.run)."""
    return here() and [os.path.basename(cmd[0]) if cmd else "", *cmd[1:3]] in (
        ["gh", "pr", "merge"], ["gh", "pr", "review"], ["glab", "mr", "merge"], ["glab", "mr", "approve"])
