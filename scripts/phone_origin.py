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
SCRIPTS = frozenset({
    "brief.py show", "campaigns.py status", "ci_intel.py summary", "dash.py ask", "dash.py board", "dash.py forge", "dash.py park",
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
    "glab": {"mr": {"close", "create", "diff", "list", "note", "reopen", "view"},
             "issue": {"close", "create", "list", "note", "reopen", "update", "view"}, "ci": {"list", "retry", "status", "view"}},
}
GIT = frozenset({"diff", "log", "rev-parse", "show", "status"})
PLAIN = frozenset({"cat", "cut", "column", "date", "df", "du", "echo", "egrep", "fgrep", "grep", "head", "jq", "ls", "printf", "ps", "pwd",
                   "stat", "tail", "tr", "uname", "wc", "whoami"})
SLASH = re.compile(r"(?:^|=|^-\w|\\n)\s*/\w+(?:\s|\\n|$)")  # "/merge" on a line of a comment is an order to the forge
QUOTED = re.compile(r"\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"", re.S)
ORDERS = frozenset({"dash.py run", "dash.py ask", "dash.py tree new", "greenlight.py ade worktree create", "greenlight.py note",
                    "tasks.py add", "tasks.py note", "tasks.py close", "tasks.py reopen", "tasks.py drop"})  # their words reach an agent, or Chief
MERGES = re.compile(r"--?[\w-]*(?:merge|approve|admin|auto\b)", re.I)  # a forge flag that merges or approves


def here() -> bool:
    return os.environ.get(ENV) == "phone"


def refuse() -> None:
    """Stop this process: for a CLI's own entry point."""
    if here():
        raise SystemExit(WHY)


def _names(argv: list[str]) -> set[str]:
    """What a call of one of our scripts may be listed as: "dash.py tree", "dash.py tree new"…"""
    return {" ".join([os.path.basename(argv[1]), *argv[2:n]]) for n in range(3, 6)} if argv[0] == "python3" and len(argv) > 1 else set()


def _quoted(m: re.Match[str]) -> str:
    """A quoted stretch of a command, down to what the shell still expands in it."""
    if m[0][0] != '"':
        return "." if m[0][0] == "\\" else "''"
    return '""$x' if re.search(r"(?<!\\)\$[\w{@*!#?$-]", m[0]) else '""'


def _part_ok(argv: list[str], scripts_dir: str) -> bool:
    head, rest = argv[0], argv[1:]
    if head in PLAIN:
        return head != "printf" or bool(rest and re.match(r"[\w%/ ]", rest[0]))  # printf -v sets a variable, PATH too
    if head in FORGE and len(rest) > 1:
        return rest[1] in FORGE[head].get(rest[0], ()) and not any(MERGES.match(a) for a in rest[2:])
    if head == "git" and len(rest) > 2 and rest[0] == "-C":
        if rest[2] == "fetch":  # a remote and branches; no refspec, transport or --upload-pack
            return all(re.fullmatch(r"[\w./-]+", a) and (not a.startswith("-") or a in ("--prune", "--all", "--tags")) for a in rest[3:])
        return rest[2] in GIT and not any(a.startswith(("--o", "--e", "--te")) for a in rest[3:])  # git takes shortened flags
    if head == "python3" and rest and os.path.dirname(rest[0]) == scripts_dir:
        return bool(_names(argv) & (SCRIPTS | SCRIPT_DEEPER))
    return False


def held_command(cmd: str) -> str | None:
    """Why the phone may not approve this command, or None. Every part must be one it may."""
    import asks  # noqa: PLC0415 - these import this module
    import chief_perms  # noqa: PLC0415
    import phone_answers  # noqa: PLC0415
    parts = chief_perms._segments(cmd)
    if parts is None or not all(_part_ok(argv, chief_perms.SCRIPTS) for argv, _ in parts):
        return WHY
    if any(argv[0] in FORGE and (piped or any(SLASH.search(a) for a in argv)) for argv, piped in parts):
        return WHY  # what a pipe brings can't be read here: printf can spell anything
    if any(argv[0] not in PLAIN for argv, _ in parts) and re.search(r"\$[\w{'\"@*!#?$-]|(?<!@)\{", QUOTED.sub(_quoted, cmd)):
        return WHY  # $'\x2fmerge', ${x:---output=f}, {,/merge}: the shell spells out what can't be read here. HEAD@{1} is only a name
    if any(_names(argv) & ORDERS for argv, _ in parts) and asks.risky_say(" ".join(a for argv, _ in parts for a in argv), pattern=phone_answers.MAC_TOLD):
        return WHY
    return None


def held_run(cmd: list[str]) -> bool:
    """Whether one of our own forge calls merges or approves (greenlight.run)."""
    return here() and [os.path.basename(cmd[0]) if cmd else "", *cmd[1:3]] in (
        ["gh", "pr", "merge"], ["gh", "pr", "review"], ["glab", "mr", "merge"], ["glab", "mr", "approve"])
