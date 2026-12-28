#!/usr/bin/env python3
"""Deterministic lifecycle hook runner for coding agents (Antigravity, Codex and Claude Code).

Modes:
  --agy-pre-tool     Antigravity PreToolUse (run_command): blocks `--no-verify` / `core.hooksPath` bypasses,
                     deleting the real ~/.greenlight, and unsafe recursive `rm`.
  --agy-guard-rm     Antigravity PreToolUse (run_command): blocks deleting the real ~/.greenlight and unsafe recursive `rm`.
  --agy-post-edit    Antigravity PostToolUse (write_file|edit_file).
  --codex-post-edit  Codex PostToolUse (apply_patch).
  --agy-stop         Antigravity Stop: if tracked edits exist and fast lint/safety fails,
                     asks the agent to fix them before stopping (never loops when continuationActive).
  --claude-pre-bash  Claude Code and Codex PreToolUse (Bash): the same blocks.
  --claude-guard-rm  Claude Code and Codex PreToolUse (Bash): blocks deleting the real ~/.greenlight and unsafe recursive `rm`.
  --claude-post-edit Claude Code PostToolUse (Edit|Write): fast lint/safety on the edited file.
  --claude-stop-ask  Claude Code Stop (greenlight's interactive launches, harness.interactive): a turn that ends on a
                     plain-text question is sent back once to ask it with AskUserQuestion, which the app answers. In
                     Full send it's sent back to take its own recommendation and go on.
"""
import argparse
import bisect
from collections.abc import Iterable, Sequence
import contextlib
from dataclasses import dataclass, field, replace
import fnmatch
from functools import cached_property
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hook_relay

ROOT = Path(__file__).resolve().parent.parent
GIT_GLOBAL_VAL_FLAGS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
GIT_SUB_VAL_FLAGS = {"-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message",
                     "--fixup", "--squash", "--author", "--date", "-t", "--template", "--trailer",
                     "-o", "--push-option", "--repo", "--receive-pack", "--exec"}
SHORT_VAL_CHARS = set("mFcCtuo")


def _split_shell_segments(cmd):
    """Split a shell command string into token lists per simple command (respecting quotes and continuations)."""
    cleaned = re.sub(r"\\\r?\n", " ", cmd or "")
    lex = shlex.shlex(cleaned, posix=True, punctuation_chars="|&;\n")
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        tokens = cleaned.split()
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in ("|", "||", "&", "&&", ";", "\n"):
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _strip_env_wrappers(seg):
    """Strip leading env assignments and wrapper commands (env, command, nohup, time) before checking for `git`."""
    i = 0
    while i < len(seg):
        tok = seg[i]
        if tok in ("env", "command", "nohup", "time"):
            i += 1
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok):
            i += 1
            continue
        break
    return seg[i:]


def _parse_git_segment(seg):
    """Return (subcommand, sub_args, bypass_reason) for a `git` segment, or (None, [], None)."""
    seg = _strip_env_wrappers(seg)
    if not seg or Path(seg[0]).name != "git":
        return None, [], None
    i = 1
    while i < len(seg):
        tok = seg[i]
        if tok == "-c" and i + 1 < len(seg):
            if seg[i + 1].lower().startswith("core.hookspath"):
                return None, [], "Never disable git hooks via `-c core.hooksPath=...`."
            i += 2
            continue
        if tok.startswith("-c") and tok[2:].lower().startswith("core.hookspath"):
            return None, [], "Never disable git hooks via `-c core.hooksPath=...`."
        if tok in GIT_GLOBAL_VAL_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, seg[i + 1:], None
    return None, [], None


def _short_flags_contain_n(tok):
    """True if a combined short option like `-n` or `-anm` includes `-n` before any value-taking flag."""
    for ch in tok[1:]:
        if ch == "n":
            return True
        if ch in SHORT_VAL_CHARS:
            return False
    return False


def detect_hook_bypass(cmd):
    """Return a denial reason if `cmd` attempts to bypass git hooks (`--no-verify`, `commit -n`, `core.hooksPath`)."""
    for seg in _split_shell_segments(cmd):
        sub, args, reason = _parse_git_segment(seg)
        if reason:
            return reason
        if sub not in ("commit", "push"):
            continue
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--":
                break
            if tok == "--no-verify":
                return "Never bypass git hooks with --no-verify; fix the failing check instead."
            if sub == "commit" and tok.startswith("-") and not tok.startswith("--") and _short_flags_contain_n(tok):
                return "Never bypass git hooks with `git commit -n` (--no-verify); fix the failing check instead."
            if tok in GIT_SUB_VAL_FLAGS:
                i += 2
                continue
            i += 1
    return None


RM_RE = re.compile(r"(?<![\w./$-])(?:/\S*/)?rm[ \t]+([^\n;&|]*)")
VAR_RE = re.compile(r"\$(?:\{(\w+)(?:[^{}]|\{[^{}]*\})*\}|(\w+))")


def _expand_tilde(path, home):
    if path == "~":
        return home or os.path.expanduser("~")
    if path.startswith("~/"):
        return (home or os.path.expanduser("~")).rstrip("/") + path[1:]
    if path.startswith("~"):
        return os.path.expanduser(path)
    return path


def _home_paths(path):
    real = os.path.realpath(path)
    stripped = path.rstrip("/") or "/"
    base = os.path.basename(stripped)
    if base in ("", ".", ".."):
        return {real}
    return {real, os.path.join(os.path.realpath(os.path.dirname(stripped)), base)}


def _split_rm_args(text):
    s = text.strip()
    for _ in range(4):
        try:
            return shlex.split(s)
        except ValueError:
            if s and s[-1] in "'\"`)":
                s = s[:-1]
            else:
                break
    return re.sub(r"[\"'\\]", "", text).split()


def _strip_trailing_glob(path: str) -> str:
    """Linear-time removal of trailing slashes and trailing `.` or wildcard-only segments (`*`, `**`, `***`, `.*`, `?`)."""
    s = path.rstrip("/")
    while s:
        head, sep, tail = s.rpartition("/")
        if tail == "." or (tail and any(c in tail for c in "*?") and set(tail) <= {".", "*", "?"}):
            s = head.rstrip("/") if sep else ""
        else:
            break
    return s or ("/" if path.startswith("/") else "")


def _is_recursive_flag(tok: str) -> bool:
    """True for `-r`, `-R`, `-rf`, `--recursive`, and the shortened forms GNU rm accepts (`--r` ... `--recursiv`)."""
    return bool(re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", tok)) or (tok.startswith("--r") and "--recursive".startswith(tok))


def detect_home_delete(cmd, environ=None):
    """Return a denial reason if `cmd` recursively removes Greenlight's own folder, all of its contents, or a folder above it.

    Every agent session has GREENLIGHT_HOME set to the real folder, and an `export` doesn't outlive its own tool call: a
    test's cleanup, `rm -rf "$GREENLIGHT_HOME"`, erased a live install that way (2026-12-23). An assignment earlier in the
    command is no excuse: it may sit in a subshell or a heredoc, or keep the old value.
    ponytail: reads the text, so quoting such a command is blocked too, while `cd ~/.greenlight && rm -rf *`,
    `find -delete` and a script's own rm get past it. Read-only mounts or a sandbox if that's ever not enough."""
    env = dict(os.environ if environ is None else environ)
    home_dir = env.get("HOME") or os.path.expanduser("~")
    default = os.path.join(home_dir, ".greenlight")
    env["GREENLIGHT_HOME"] = env.get("GREENLIGHT_HOME") or default
    homes = _home_paths(default) | _home_paths(_expand_tilde(env["GREENLIGHT_HOME"], home_dir))
    for m in RM_RE.finditer(re.sub(r"\\\r?\n", "", cmd or "")):
        words = _split_rm_args(m[1])
        if not any(_is_recursive_flag(w) for w in words):
            continue
        for word in words:
            # an unknown variable stays as it is, so its word is no absolute path and is skipped
            path = _expand_tilde(VAR_RE.sub(lambda v: env.get(v[1] or v[2]) or v[0], word.rstrip(")`")), home_dir)
            if not os.path.isabs(path) or "$" in path or path == "/":  # rm itself refuses a bare /
                continue
            target = os.path.realpath(_strip_trailing_glob(path))
            if any(h == target or fnmatch.fnmatch(h, target) or h.startswith(target.rstrip("/") + "/") for h in homes):
                return ("This would delete the user's real Greenlight folder. GREENLIGHT_HOME points there in every new shell "
                        "(an export from an earlier call is gone). Delete a temp folder by its own path, not by that variable.")
    return None


SHELL_NAMES = frozenset({"sh", "bash", "dash", "ksh", "zsh"})
RM_WRAPPERS = frozenset({"env", "command", "nohup", "time", "nice", "sudo", "doas", "exec"})
SHELL_PREFIX_WORDS = frozenset({"if", "then", "do", "else", "elif", "while", "until", "for", "case", "!", "{"})
BLOCK_OPEN_WORDS = frozenset({"if", "while", "until", "for", "case", "{"})
BLOCK_CLOSE_WORDS = frozenset({"fi", "done", "esac", "}"})
BARE_TEMP_ROOTS = frozenset({"/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp"})  # noqa: S108 - denylist of shared temp roots refused for recursive rm
HEREDOC_DELIM_RE = re.compile(r"(-?)\s*(?:(['\"])([A-Za-z_][A-Za-z0-9_]*)\2|\\([A-Za-z_][A-Za-z0-9_]*)|([A-Za-z_][A-Za-z0-9_]*))")
SHELL_OPT_VAL_FLAGS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
MAX_RM_CHECK_DEPTH = 6
TOO_DEEP = "Refusing deeply nested shell command (cannot verify recursive rm safety past nesting limit)."
MAX_TEMP_SCRIPT_BYTES = 65536
MAX_JOINED_BYTES = MAX_TEMP_SCRIPT_BYTES
MAX_POSSIBLE_DIRS = 32
PASS_THROUGH_CMDS = frozenset({"cat", "head", "tail", "tac", "sed", "grep"})  # print (part of) the files they're given
QUIET_CMDS = frozenset({":", "true", "false", "set", "cd", "export", "read", "test", "[", "[[", "mkdir", "touch", "sleep", "exit"})
SILENT_FLAGS = {  # options that keep the matched text itself out of the output
    "grep": r"-[A-Za-z]*[qclL][A-Za-z]*|--(quiet|silent|count|files-with(out)?-match(es)?)",
    "sed": r"-[nErsz]*i.*|--in-place.*",
}
STDOUT_WRITES = frozenset({">", ">>", ">|", "&>", "&>>"})
PROCSUB_DIR = "/dev/fd/procsub-"
_STDIN_SCRIPTS = frozenset({"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0", "/proc/thread-self/fd/0"})


class _Word(NamedTuple):
    raw: str
    text: str


class _Redir(NamedTuple):
    op: str
    target: _Word
    heredoc: tuple[str, bool] | None = None  # (body, quoted_delim)
    fd: str = ""  # the number before the operator, as in `2>`
    inner: list[tuple[str, Any]] | None = None  # the commands of `<(...)` or `>(...)`

    @property
    def is_stdin(self) -> bool:
        """True when it feeds the command's stdin. A `<(...)` argument (op `<(`) doesn't: it's a file of its own."""
        return self.op in ("<", "<>", "<<", "<<-", "<<<") and self.fd in ("", "0")

    @property
    def is_stdout(self) -> bool:
        """True when it sends stdout somewhere else (`2>&1` and `>&1` don't)."""
        if self.fd not in ("", "1") or self.target.text in ("/dev/stdout", "/dev/fd/1"):
            return False
        return self.op in STDOUT_WRITES or (self.op == ">&" and self.target.text != "1")

    @property
    def saves_to(self) -> str:
        """The file stdout is saved in, or "" (`>&2` and `>&-` name no file)."""
        if not self.is_stdout or (self.op == ">&" and re.fullmatch(r"[0-9]*-?", self.target.text)):
            return ""
        return self.target.text


class _Cmd(NamedTuple):
    words: list[_Word]
    redirs: list[_Redir]
    opens: list[list[_Redir]] = []  # for each block it opens, the redirections after that block's end


class _Body(NamedTuple):
    """Shell text known before it runs: a heredoc, here-string, `echo`/`printf` output, or a scratch file."""

    text: str
    quoted: bool  # False when the outer shell expands `$` in it first
    key: str = ""  # names a scratch file, so a script that runs itself is read once
    inline: bool = False  # a file this command itself wrote
    no_newline: bool = False  # `echo -n` or `printf 'a'`: what comes next goes on the same line


@dataclass(frozen=True)
class _RmCtx:
    """Evaluation context for `detect_unsafe_rm` (`inline_scripts` is shared mutable state across one call)."""

    nounset: bool = False
    possible_dirs: tuple[Path, ...] = ()
    cd_unsafe: bool = False
    outer_expands: bool = False
    inline_scripts: dict[str, _Body] = field(default_factory=dict)
    depth: int = 0
    seen: frozenset[str] = frozenset()
    may_skip: bool = False  # this text may never run, so what it writes may not happen
    stdin: tuple[_Body, ...] = ()  # what is piped into the text being checked, as in `cat file | bash -c '...'`

    def child(self, **changes: Any) -> "_RmCtx":
        return replace(self, **{"outer_expands": False, "stdin": (), "depth": self.depth + 1, **changes})


def _advance_quote(
    text: str, i: int, in_sq: bool, in_dq: bool, ansi_sq: bool, *, skip_sq: bool = False
) -> tuple[int, bool, bool, bool] | None:
    """Advance past one escape or quote delimiter if present at `i`, else return None."""
    n = len(text)
    ch = text[i]
    if in_sq and not skip_sq:
        if ansi_sq and ch == "\\" and i + 1 < n:
            return i + 2, True, in_dq, True
        return i + 1, ch != "'", in_dq, ansi_sq and ch != "'"
    if ch == "\\" and i + 1 < n:
        return i + 2, in_sq, in_dq, ansi_sq
    if not skip_sq and not in_dq and text.startswith("$'", i):
        return i + 2, True, False, True
    if not skip_sq and ch == "'" and not in_dq:
        return i + 1, True, False, False
    if ch == '"':
        return i + 1, in_sq, not in_dq, ansi_sq
    return None


def _skip_arith(text: str, start: int, last_dclose: int) -> int | None:
    """Return index past closing `))` of arithmetic starting at `start`, or None if `((` opens nested subshells."""
    if start >= last_dclose:
        return None
    i, n, inner = start, len(text), 0
    in_sq, in_dq, ansi_sq = False, False, False
    while i < n:
        if adv := _advance_quote(text, i, in_sq, in_dq, ansi_sq):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        ch = text[i]
        if not in_dq and ch == "(":
            inner += 1
            if inner > 64:
                return None  # bound adversarial nested `(((` to O(N) and fail closed by lexing as subshells
            i += 1
        elif not in_dq and ch == ")":
            if inner > 0:
                inner -= 1
                i += 1
            elif i + 1 < n and text[i + 1] == ")":
                return i + 2
            else:
                return None  # single `)` closed the first `(` -> nested subshell `((cmd); ...)`
        else:
            i += 1
    return None


@dataclass
class _HeredocIndex:
    """Lazy O(N) line-offset index so unclosed heredocs resolve in O(log N) instead of rescanning to EOF."""

    starts: list[int]
    ends: list[int]
    exact: dict[str, list[int]]
    stripped: dict[str, list[int]]


@dataclass
class _LexText:
    """Per-script cached metadata (`last_dclose`, `heredoc_index`) shared across lexing and `$(...)` scans."""

    text: str

    @cached_property
    def last_dclose(self) -> int:
        return self.text.rfind("))")

    @cached_property
    def heredoc_index(self) -> _HeredocIndex:
        return _build_heredoc_index(self.text)


def _build_heredoc_index(text: str) -> _HeredocIndex:
    starts: list[int] = []
    ends: list[int] = []
    exact: dict[str, list[int]] = {}
    stripped: dict[str, list[int]] = {}
    pos, n, lineno = 0, len(text), 0
    while pos < n:
        nl = text.find("\n", pos)
        line = text[pos:] if nl < 0 else text[pos:nl]
        nxt = n if nl < 0 else nl + 1
        starts.append(pos)
        ends.append(nxt)
        exact.setdefault(line, []).append(lineno)
        stripped.setdefault(line.lstrip("\t"), []).append(lineno)
        pos, lineno = nxt, lineno + 1
    return _HeredocIndex(starts, ends, exact, stripped)


def _consume_heredoc_bodies(
    lex: _LexText, i: int, pending: list[tuple[bool, bool, str]]
) -> tuple[list[tuple[str, bool] | None], int]:
    """Read queued heredoc bodies starting right after a newline at `i`; leave unclosed bodies unconsumed."""
    idx = lex.heredoc_index
    text = lex.text
    bodies: list[tuple[str, bool] | None] = []
    for strip_tabs, quoted, delim in pending:
        start_line = bisect.bisect_left(idx.starts, i)
        hits = (idx.stripped if strip_tabs else idx.exact).get(delim)
        hit_pos = bisect.bisect_left(hits, start_line) if hits else -1
        if hits and hit_pos < len(hits):
            hit_line = hits[hit_pos]
            end_off = idx.starts[hit_line]
            body = "" if end_off <= i else text[i : end_off - 1]
            bodies.append((body, quoted))
            i = idx.ends[hit_line]
        else:
            bodies.append(None)
    return bodies, i


def _read_paren_sub(lex: _LexText, start: int) -> tuple[str, int]:
    """Read balanced `$(...)` body starting right after `$(`, skipping inner heredoc bodies so quotes inside don't leak."""
    script = lex.text
    i, n, depth = start, len(script), 1
    in_sq, in_dq, ansi_sq = False, False, False
    pending: list[tuple[bool, bool, str]] = []
    while i < n and depth > 0:
        if adv := _advance_quote(script, i, in_sq, in_dq, ansi_sq):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        ch = script[i]
        if not in_dq and script.startswith("((", i) and (end := _skip_arith(script, i + 2, lex.last_dclose)) is not None:
            i = end
        elif not in_dq and script.startswith("<<<", i):
            i += 3
        elif not in_dq and script.startswith("<<", i):
            if m := HEREDOC_DELIM_RE.match(script, i + 2):
                pending.append((bool(m[1]), bool(m[2] or m[4]), m[3] or m[4] or m[5]))
                i = m.end()
            else:
                i += 2
        elif ch == "\n" and pending:
            _, i = _consume_heredoc_bodies(lex, i + 1, pending)
            pending.clear()
        elif not in_dq and ch in "()":
            depth += 1 if ch == "(" else -1
            if depth == 0:
                return script[start:i], i + 1
            i += 1
        else:
            i += 1
    return script[start:i], i


def _extract_cmd_subs(script: str, *, ignore_single_quotes: bool = False, hash_is_literal: bool = False) -> list[str]:
    """Extract `$(...)` and backtick command substitutions (respecting `$'...'` and unquoted heredoc expansion rules)."""
    subs: list[str] = []
    lex = _LexText(script)
    i, n, in_sq, in_dq, ansi_sq = 0, len(script), False, False, False
    while i < n:
        if adv := _advance_quote(script, i, in_sq, in_dq, ansi_sq, skip_sq=ignore_single_quotes):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        ch = script[i]
        if not hash_is_literal and not in_dq and ch == "#" and (i == 0 or script[i - 1] in " \t\n;&|("):
            nl = script.find("\n", i)
            i = n if nl < 0 else nl + 1
        elif script.startswith("$((", i) and _skip_arith(script, i + 3, lex.last_dclose) is not None:
            i += 3  # step into arithmetic body so nested `$(...)` and backticks are still extracted
        elif script.startswith("$(", i):
            inner, i = _read_paren_sub(lex, i + 2)
            if inner:
                subs.append(inner)
        elif ch == "`":
            end = script.find("`", i + 1)
            if end < 0:
                break
            subs.append(script[i + 1 : end])
            i = end + 1
        else:
            i += 1
    return subs


def _read_shell_word(lex: _LexText, i: int) -> tuple[str, int, bool]:
    """Read one shell word preserving quotes, `$'...'`, escapes, `$((...))`, `$(...)`, and backticks.

    Returns `(word, next_idx, unterminated_quote)`. Stops before redirection operators (`<`, `>`) outside quotes.
    """
    text = lex.text
    start, n, in_sq, in_dq, ansi_sq = i, len(text), False, False, False
    while i < n:
        if adv := _advance_quote(text, i, in_sq, in_dq, ansi_sq):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        ch = text[i]
        if text.startswith("$((", i) and (end := _skip_arith(text, i + 3, lex.last_dclose)) is not None:
            i = end
        elif text.startswith("$(", i):
            _, i = _read_paren_sub(lex, i + 2)
        elif ch == "`":
            end = text.find("`", i + 1)
            i = n if end < 0 else end + 1
        elif not in_dq and ch in " \t\r\n;|&()<>":
            break
        else:
            i += 1
    return text[start:i], i, (in_sq or in_dq)


def _match_redir_op(text: str, i: int) -> tuple[str, int] | None:
    """Match a shell redirection operator at `i` (`<<<`, `<<-`, `&>>`, `>>`, `>|`, `<<`, `>&`, `<&`, `&>`, `<>`, `<`, `>`)."""
    if text[i : i + 3] in ("<<<", "<<-", "&>>"):
        return text[i : i + 3], i + 3
    if text[i : i + 2] in (">>", ">|", "<<", ">&", "<&", "&>", "<>"):
        return text[i : i + 2], i + 2
    if text[i] in "<>":
        return text[i], i + 1
    return None


def _unquote_word(raw: str) -> str:
    """Remove shell quoting/escapes (including `$'...'` basic escapes) from a single raw word."""
    out: list[str] = []
    i, n, in_sq, in_dq, ansi_sq = 0, len(raw), False, False, False
    ansi_map = {"n": "\n", "t": "\t", "r": "\r"}
    while i < n:
        ch = raw[i]
        if in_sq:
            if ansi_sq and ch == "\\" and i + 1 < n:
                out.append(ansi_map.get(raw[i + 1], raw[i + 1]))
                i += 2
                continue
            if ch == "'":
                in_sq, ansi_sq = False, False
            else:
                out.append(ch)
        elif ch == "\\" and i + 1 < n and (not in_dq or raw[i + 1] in '"\\$`\n'):
            if raw[i + 1] != "\n":
                out.append(raw[i + 1])
            i += 1
        elif not in_dq and raw.startswith("$'", i):
            in_sq, ansi_sq = True, True
            i += 2
            continue
        elif ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _read_redir_token(
    lex: _LexText,
    op: str,
    op_start: int,
    i: int,
    out: list[tuple[str, Any]],
    last_word_end: int,
    pending_hd: list[tuple[int, bool, bool, str]],
) -> tuple[int, bool]:
    """Consume a redirection's target word and queue any heredoc delimiter for newline consumption."""
    text = lex.text
    fd = ""
    if last_word_end == op_start and out and out[-1][0] == "WORD" and re.fullmatch(r"[0-9]+", out[-1][1].raw):
        fd = out.pop()[1].raw  # take adjacent fd prefix (e.g. 2>/dev/null, never `rm -rf 1 > log`)
    while i < len(text) and text[i] in " \t":
        i += 1
    tword, i, bad = _read_shell_word(lex, i)
    target = _Word(tword, _unquote_word(tword))
    if op in ("<<", "<<-") and target.text:
        quoted = ("'" in tword) or ('"' in tword) or ("\\" in tword)
        pending_hd.append((len(out), op == "<<-", quoted, target.text))
    out.append(("REDIR", _Redir(op, target, None, fd)))
    return i, bad


def _attach_pending_heredocs(
    lex: _LexText,
    i: int,
    out: list[tuple[str, Any]],
    pending_hd: list[tuple[int, bool, bool, str]],
) -> int:
    """Read queued heredoc bodies starting at `i` (right after a newline) and attach them to their `_Redir` tokens."""
    specs = [(st, q, d) for _, st, q, d in pending_hd]
    bodies, next_i = _consume_heredoc_bodies(lex, i, specs)
    for (idx, _, _, _), body in zip(pending_hd, bodies, strict=True):
        if body is not None:
            r = out[idx][1]
            out[idx] = ("REDIR", r._replace(heredoc=body))
    pending_hd.clear()
    return next_i


def _opens_procsub(out: list[tuple[str, Any]]) -> bool:
    """True right after the `<` of `<(...)` (or `>`), where `((` is two groups, not arithmetic."""
    return bool(out) and out[-1][0] == "REDIR" and out[-1][1].op in ("<", ">") and not out[-1][1].target.text


def _lex_shell(script: str) -> tuple[list[tuple[str, Any]], bool]:
    """Single-pass shell lexer emitting `('OP', op)`, `('WORD', _Word)`, and `('REDIR', _Redir)` with inline heredocs."""
    text = script or ""
    lex = _LexText(text)
    out: list[tuple[str, Any]] = []
    pending_hd: list[tuple[int, bool, bool, str]] = []
    i, n, last_word_end, unterminated = 0, len(text), -1, False
    while i < n:
        ch = text[i]
        if ch in " \t\r":
            i += 1
        elif ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
        elif ch == "#":
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
        elif ch == "\n":
            out.append(("OP", "\n"))
            i = _attach_pending_heredocs(lex, i + 1, out, pending_hd) if pending_hd else i + 1
        elif text.startswith("((", i) and not _opens_procsub(out) and (end := _skip_arith(text, i + 2, lex.last_dclose)) is not None:
            raw = text[i:end]
            out.append(("WORD", _Word(raw, raw)))
            last_word_end, i = end, end
        elif text[i : i + 2] in ("&&", "||", ";;", "|&"):
            out.append(("OP", text[i : i + 2]))
            i += 2
        elif ch in ";|()":
            out.append(("OP", ch))
            i += 1
        elif (m := _match_redir_op(text, i)) is not None:
            i, bad = _read_redir_token(lex, m[0], i, m[1], out, last_word_end, pending_hd)
            unterminated = unterminated or bad
        elif ch == "&":
            out.append(("OP", "&"))
            i += 1
        else:
            word, i, bad = _read_shell_word(lex, i)
            unterminated = unterminated or bad
            if word:
                out.append(("WORD", _Word(word, _unquote_word(word))))
                last_word_end = i
    return out, unterminated


class _UnitParser:
    """Group lexed tokens into units: `('CMD', _Cmd)`, `('OP', op)`, and `('(', redirs)` for a subshell's start.

    A group's redirections come after its end (`{ cat | bash; } < file`), but feed it from the start, so each opener
    holds the list its closer fills."""

    def __init__(self) -> None:
        self.units: list[tuple[str, Any]] = []
        self.words: list[_Word] = []
        self.redirs: list[_Redir] = []
        self.open: list[tuple[str, Any]] = []  # innermost last: `(`, `<(`, or a block word, with what its end completes
        self.closed: list[_Redir] | None = None  # redirections of a group that ended just now
        self.procsubs = 0

    def flush(self) -> None:
        """End the current command."""
        if not (self.words or self.redirs):
            return
        rest, opened, closed = _strip_shell_prefixes(self.words)
        prefix = [w.text for w in self.words[: len(self.words) - len(rest)] if w.text in BLOCK_OPEN_WORDS]
        for _ in range(closed):
            if self.open and self.open[-1][0] in BLOCK_OPEN_WORDS:
                self.closed = self.open.pop()[1]
        if self.closed is not None and not rest:
            self.closed.extend(self.redirs)
        opens: list[list[_Redir]] = [[] for _ in range(opened)]
        self.open.extend(zip(prefix[-opened:] if opened else [], opens, strict=False))
        self.units.append(("CMD", _Cmd(self.words, self.redirs, opens)))
        self.words, self.redirs, self.closed = [], [], None

    def open_paren(self, *, procsub: bool) -> None:
        if procsub:
            self.open.append(("<(", (self.units, self.words, self.redirs, self.closed)))
            self.units, self.words, self.redirs, self.closed = [], [], [], None
            return
        self.flush()
        feed: list[_Redir] = []
        self.open.append(("(", feed))
        self.units.append(("(", feed))

    def close_paren(self) -> None:
        self.flush()
        if self.open and self.open[-1][0] == "case":  # `pattern)`
            self.units.append(("OP", ";;"))
            return
        while self.open and self.open[-1][0] in BLOCK_OPEN_WORDS and any(k in ("(", "<(") for k, _ in self.open):
            self.open.pop()
        held: Any
        kind, held = self.open.pop() if self.open and self.open[-1][0] in ("(", "<(") else ("", None)
        if kind == "<(":
            inner = self.units
            self.units, self.words, self.redirs, self.closed = held
            last = self.redirs.pop()
            if self.redirs and self.redirs[-1].op == last.op and not self.redirs[-1].target.text and not self.redirs[-1].inner:
                self.redirs[-1] = self.redirs[-1]._replace(inner=inner)  # `< <(...)`
            else:
                self.procsubs += 1  # as in bash, the argument is the name of a file
                name = _Word(*[f"{PROCSUB_DIR}{self.procsubs}"] * 2)
                self.words.append(name)
                self.redirs.append(last._replace(op=f"{last.op}(", target=name, inner=inner))
            return
        self.units.append(("OP", ")"))
        self.closed = held

    def finish(self) -> list[tuple[str, Any]]:
        self.flush()
        while any(k == "<(" for k, _ in self.open):  # unclosed
            while self.open[-1][0] in BLOCK_OPEN_WORDS:
                self.open.pop()
            self.close_paren()
        self.flush()
        return self.units


def _tokenize_shell_units(script: str) -> tuple[list[tuple[str, Any]], bool]:
    """Lex and group `script`; return `(units, unterminated_quote)`."""
    tokens, unterminated = _lex_shell(script)
    parser = _UnitParser()
    for i, (kind, val) in enumerate(tokens):
        if kind == "REDIR":
            parser.redirs.append(val)
        elif kind == "WORD":
            parser.words.append(val)
        elif val == "(":
            parser.open_paren(procsub=_opens_procsub(tokens[max(0, i - 1) : i]))
        elif val == ")":
            parser.close_paren()
        else:
            parser.flush()
            parser.closed = None
            parser.units.append(("OP", val))
    return parser.finish(), unterminated


def _strip_shell_prefixes(words: list[_Word]) -> tuple[list[_Word], int, int]:
    """Strip leading control keywords and standalone block closers; return `(words, opened_blocks, closed_blocks)`."""
    opened, closed, i = 0, 0, 0
    if words and words[0].text == "function":
        i += 1
        while i < len(words) and words[i].text != "{":
            i += 1
    while i < len(words) and words[i].text in BLOCK_CLOSE_WORDS:
        closed += 1
        i += 1
    while i < len(words) and words[i].text in SHELL_PREFIX_WORDS:
        if words[i].text in BLOCK_OPEN_WORDS:
            opened += 1
        i += 1
    return words[i:], opened, closed


_WRAPPER_VAL_OPTS = {
    "env": frozenset({"-u", "-C", "-S"}),
    "sudo": frozenset({"-u", "-g", "-C"}),
    "nice": frozenset({"-n"}),
    "timeout": frozenset({"-k", "-s", "--kill-after", "--signal"}),
    "xargs": frozenset({
        "-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-S", "-s",
        "--arg-file", "--delimiter", "--max-args", "--max-chars",
        "--max-procs", "--process-slot-var",
    }),
}


def _skip_wrapper_opts(words: list[_Word], i: int, val_opts: frozenset[str]) -> int:
    while i < len(words) and words[i].text.startswith("-"):
        tok = words[i].text
        if tok == "--":
            return i + 1
        if tok.startswith("--"):
            i += 2 if tok in val_opts and i + 1 < len(words) else 1
            continue
        consume_next = False
        for j, ch in enumerate(tok[1:]):
            if f"-{ch}" in val_opts:
                consume_next = j == len(tok) - 2 and i + 1 < len(words)
                break  # remaining characters in tok are this option's attached operand
        i += 2 if consume_next else 1
    return i


def _strip_builtin_prefixes(words: list[_Word]) -> list[_Word]:
    """Strip leading variable assignments and `builtin`/`command`/`time` (never external `env`/`sudo`) before `set`/`cd`."""
    i = 0
    while i < len(words):
        tok = words[i].text
        if tok in ("builtin", "command", "time"):
            i = _skip_wrapper_opts(words, i + 1, frozenset())
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok):
            i += 1
        else:
            break
    return words[i:]


def _base(cmd: str) -> str:
    """Return a command's name without its folder; `.` stays itself."""
    return cmd.rstrip("/").rpartition("/")[2]


def _head(words: list[_Word]) -> str:
    return _base(words[0].text) if words else ""


def _strip_rm_wrappers(words: list[_Word]) -> list[_Word]:
    """Strip env assignments and wrapper commands (including path-qualified wrappers) before `rm` or a shell."""
    i = 0
    while i < len(words):
        tok = words[i].text
        base = _base(tok)
        if base in RM_WRAPPERS:
            i = _skip_wrapper_opts(words, i + 1, _WRAPPER_VAL_OPTS.get(base, frozenset()))
            continue
        if base == "timeout" and i + 1 < len(words):
            i = _skip_wrapper_opts(words, i + 1, _WRAPPER_VAL_OPTS["timeout"])
            i += int(i < len(words))  # duration
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok):
            i += 1
            continue
        break
    return words[i:]


def _set_nounset_delta(words: list[str]) -> bool | None:
    """Return True if `set` enables nounset (`-u`/`-o nounset`), False if disabled (`+u`/`+o nounset`), else None."""
    if not words or words[0] != "set":
        return None
    state: bool | None = None
    i = 1
    while i < len(words) and words[i] != "--":
        tok = words[i]
        on = tok.startswith("-") and not tok.startswith("--")
        off = tok.startswith("+")
        if (on or off) and len(tok) > 1:
            if "u" in tok[1:]:
                state = on
            if tok.endswith("o") and i + 1 < len(words):
                if words[i + 1] == "nounset":
                    state = on
                i += 2
                continue
        i += 1
    return state


def _shell_flags(args: list[str]) -> tuple[bool, int | None, str | None]:
    """Parse shell invocation args into `(has_nounset, inline_c_arg_index, script_file)`."""
    nounset, reads_stdin, i = False, False, 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            return nounset, None, (None if reads_stdin else (args[i + 1] if i + 1 < len(args) else None))
        if tok in SHELL_OPT_VAL_FLAGS and i + 1 < len(args):
            if tok in ("-o", "+o") and args[i + 1] == "nounset":
                nounset = tok == "-o"
            i += 2
            continue
        if tok.startswith("-") and len(tok) > 1 and not tok.startswith("--"):
            flags = tok[1:]
            nounset = nounset or ("u" in flags)
            reads_stdin = reads_stdin or ("s" in flags)
            if "c" in flags:
                return nounset, (i + 1 if i + 1 < len(args) else None), None
            if flags[-1] in ("o", "O") and i + 1 < len(args):
                nounset = nounset or (flags[-1] == "o" and args[i + 1] == "nounset")
                i += 2
                continue
        elif tok.startswith("+") and len(tok) > 1:
            if "u" in tok[1:]:
                nounset = False
            if tok[-1] in ("o", "O") and i + 1 < len(args):
                if tok[-1] == "o" and args[i + 1] == "nounset":
                    nounset = False
                i += 2
                continue
        elif not tok.startswith("--"):
            return nounset, None, (None if reads_stdin else tok)
        i += 1
    return nounset, None, None


def _find_matching_brace(text: str, start: int) -> int:
    """Return index of `}` closing `${` started at `start`, or -1."""
    depth, i, n = 1, start, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in "{}":
            depth += 1 if ch == "{" else -1
            if depth == 0:
                return i
        i += 1
    return -1


def _classify_dollar(raw: str, i: int, in_dq: bool) -> tuple[bool, bool, bool, int]:
    """Classify a `$` at `i` (not `$(`): return `(is_var, guarded, quoted, next_i)`."""
    n = len(raw)
    if i + 1 >= n:
        return False, True, True, i + 1
    nxt = raw[i + 1]
    if nxt == "{":
        close = _find_matching_brace(raw, i + 2)
        ok = close >= 0 and bool(re.match(r"^(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+):\?", raw[i + 2 : close]))
        return True, ok, in_dq, (n if close < 0 else close + 1)
    if nxt.isalnum() or nxt in "_@*#?-!$":
        return True, False, False, i + 2
    return False, True, True, i + 1


def _classify_word(raw: str, *, outer_expands: bool = False) -> str:
    """Classify a raw shell word: `'sub'`, `'unguarded'`, `'guarded'`, or `'literal'`."""
    has_var, all_guarded, all_quoted = False, True, True
    i, n, in_sq, in_dq, ansi_sq = 0, len(raw), False, False, False
    last_dclose = raw.rfind("))")
    while i < n:
        if adv := _advance_quote(raw, i, in_sq, in_dq, ansi_sq, skip_sq=outer_expands):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        if raw.startswith("$((", i) and _skip_arith(raw, i + 3, last_dclose) is not None:
            i += 3  # step into arithmetic body so nested `$(...)`, backticks, and `$VAR` are classified
            continue
        if raw[i] == "`" or raw.startswith("$(", i):
            return "sub"
        if raw[i] == "$":
            is_v, ok_g, ok_q, i = _classify_dollar(raw, i, in_dq)
            if is_v:
                has_var, all_guarded, all_quoted = True, all_guarded and ok_g, all_quoted and ok_q
        else:
            i += 1
    if not has_var:
        return "literal"
    return "guarded" if (all_guarded and all_quoted) else "unguarded"


def _check_literal_rm_path(word: _Word, possible_dirs: tuple[Path, ...]) -> str | None:
    """Reject literal root, top-level, home, or shared-temp paths against every possible current directory."""
    text = os.path.expanduser(word.text) if word.raw.startswith("~") else word.text
    home_norm = os.path.normpath(os.path.expanduser("~"))
    candidates = [text] if text.startswith("/") else [os.path.join(str(d), text) for d in possible_dirs]
    for full in candidates:
        norm = os.path.normpath(_strip_trailing_glob(full))
        parts = [p for p in norm.split("/") if p]
        if len(parts) <= 1 or norm == home_norm:
            return (f"Refusing recursive rm on root, home, or top-level path {word.text!r}. "
                    "Put test rigs inside a fresh 'mktemp -d' directory and delete only that subdirectory.")
        if norm in BARE_TEMP_ROOTS:
            return f"Refusing recursive rm on shared temp root {word.text!r}. Delete only your own 'mktemp -d' subdirectory."
    return None


def _check_rm_target(word: _Word, ctx: _RmCtx, *, ignore_braces: bool = False) -> str | None:
    """Check one target path argument to recursive `rm` (or `find -delete` / `find -exec rm`)."""
    if ignore_braces and word.text == "{}":
        return None
    kind = _classify_word(word.raw, outer_expands=ctx.outer_expands)
    if kind == "sub":
        return ("Never run recursive rm on a command-substituted path ($(...) or backticks): "
                "assign it to a variable under 'set -u' and guard it with '\"${VAR:?}\"'.")
    if kind == "unguarded":
        return ("Never run recursive rm on a variable-built path without 'set -u' and double-quoted '${VAR:?}' on every "
                "variable (e.g. 'set -euo pipefail; rm -rf \"${DIR:?}/sub\"'). Build test rigs inside a fresh 'mktemp -d' directory.")
    if kind == "guarded":
        if not ctx.nounset:
            return ("Recursive rm on a variable-built path requires an unconditional 'set -u' (or 'set -o nounset') before rm "
                    "in addition to '\"${VAR:?}\"', so earlier unset variables cannot produce a partial root path.")
        return None
    if ctx.cd_unsafe and not word.text.startswith("/") and not word.raw.startswith("~"):
        return ("Refusing relative recursive rm after `cd` into an unguarded variable path: "
                "guard the directory with 'set -u' and '\"${VAR:?}\"' inside a fresh 'mktemp -d' directory.")
    return _check_literal_rm_path(word, ctx.possible_dirs)


def _parse_rm(words: list[_Word]) -> tuple[bool, bool, list[_Word]]:
    """Return `(is_rm, is_recursive, targets)` for a wrapper-stripped command."""
    if not words or _base(words[0].text) != "rm":
        return False, False, []
    recursive, after_dd = False, False
    targets: list[_Word] = []
    for w in words[1:]:
        if not after_dd and w.text == "--":
            after_dd = True
        elif not after_dd and w.text.startswith("-"):
            recursive = recursive or _is_recursive_flag(w.text)
        else:
            targets.append(w)
    return True, recursive, targets


def _check_rm_segment(words: list[_Word], ctx: _RmCtx, *, ignore_braces: bool = False) -> str | None:
    """Return a denial reason if `words` is a recursive `rm` with an unsafe target, else None."""
    _, recursive, targets = _parse_rm(words)
    if not recursive:
        return None
    for target in targets:
        if reason := _check_rm_target(target, ctx, ignore_braces=ignore_braces):
            return reason
    return None


def _find_roots(words: list[_Word]) -> list[_Word]:
    """Return the starting path arguments of `find`, defaulting to `.` when omitted (GNU find behavior)."""
    roots: list[_Word] = []
    i = 1
    while i < len(words):
        t = words[i].text
        if t in ("-H", "-L", "-P") or re.fullmatch(r"-O[0-9]*", t):
            i += 1
        elif t == "-D" and i + 1 < len(words):
            i += 2
        else:
            break
    while i < len(words):
        t = words[i].text
        if t.startswith("-") or t in ("!", "(", ")"):
            break
        roots.append(words[i])
        i += 1
    return roots or [_Word(".", ".")]


def _check_find_or_xargs(words: list[_Word], ctx: _RmCtx) -> str | None:
    """Check `find ... -exec/-delete` and `xargs ...` for recursive/destructive `rm` or nested shells."""
    if not words:
        return None
    head = _base(words[0].text)
    if head == "find":
        destructive = any(w.text == "-delete" for w in words[1:])
        for i, w in enumerate(words[1:], 1):
            if w.text in ("-exec", "-execdir") and i + 1 < len(words):
                end = next((j for j in range(i + 1, len(words)) if words[j].text in ("+", ";")), len(words))
                sub = _strip_rm_wrappers(words[i + 1 : end])
                destructive = destructive or _parse_rm(sub)[0]
                if reason := _check_rm_segment(sub, ctx, ignore_braces=True) or _check_shell_invocation(sub, replace(ctx, may_skip=True)):
                    return reason
        if destructive:
            for root in _find_roots(words):
                if reason := _check_rm_target(root, ctx):
                    return reason
    elif head == "xargs":
        idx = _skip_wrapper_opts(words, 1, _WRAPPER_VAL_OPTS["xargs"])
        sub = _strip_rm_wrappers(words[idx:])
        if _parse_rm(sub)[1]:
            return ("Never pipe paths into `xargs rm -rf`: empty or whitespace input can target unexpected paths. "
                    "Delete a specific `mktemp -d` path with `set -u` and '\"${VAR:?}\"' instead.")
        if sub:
            return _check_shell_invocation(sub, replace(ctx, may_skip=True))  # `-r` runs nothing on empty input
    return None


def _temp_roots() -> tuple[Path, ...]:
    candidates = [*BARE_TEMP_ROOTS]
    if tmpdir := os.environ.get("TMPDIR"):
        candidates.append(tmpdir)
    out: list[Path] = []
    for p in candidates:
        with contextlib.suppress(OSError):
            rp = Path(p).resolve()
            if rp not in out:
                out.append(rp)
    return tuple(out)


def _read_temp_scripts(raw_path: str, possible_dirs: tuple[Path, ...]) -> list[tuple[str, str]]:
    """Return every distinct `(real_path, text)` matching `raw_path` inside a temp root across `possible_dirs`."""
    if not raw_path or "$" in raw_path or "\0" in raw_path or raw_path.startswith("-"):
        return []
    p = Path(os.path.expanduser(raw_path))
    candidates = [p] if p.is_absolute() else [d / p for d in possible_dirs]
    found: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for cand in candidates:
        try:
            rp = cand.resolve()
            rstr = str(rp)
            if rstr in seen_paths or not rp.is_file() or rp.stat().st_size > MAX_TEMP_SCRIPT_BYTES:
                continue
            if any(rp.is_relative_to(root) for root in _temp_roots()):
                seen_paths.add(rstr)
                found.append((rstr, rp.read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            continue
    return found


def _shebang_nounset(text: str) -> tuple[bool, bool]:
    """Return `(is_shell_script, has_nounset)` from a script's `#!` line."""
    first = text.splitlines()[0].strip() if text else ""
    if not first.startswith("#!"):
        return False, False
    parts = first[2:].strip().split()
    if parts and Path(parts[0]).name == "env":
        parts = [p for p in parts[1:] if not p.startswith("-")]
    if not parts or Path(parts[0]).name not in SHELL_NAMES:
        return False, False
    return True, _shell_flags(parts[1:])[0]


def _arg_expands_outer(raw: str) -> bool:
    """True when a shell argument (`bash -c "..."`, `eval "..."`, `trap "..."`) allows outer `$` expansion."""
    return not (len(raw) >= 2 and raw.startswith("'") and raw.endswith("'") and "'" not in raw[1:-1])


def _is_stdin_script(script_file: str, possible_dirs: tuple[Path, ...]) -> bool:
    """True when `script_file` names stdin (`-`, `/dev/stdin`, `/dev/./stdin`, `/proc/self/fd/0`, etc.)."""
    if script_file == "-":
        return True
    if os.path.normpath(script_file) in _STDIN_SCRIPTS:
        return True
    if not os.path.isabs(script_file):
        return any(os.path.normpath(str(d / script_file)) in _STDIN_SCRIPTS for d in possible_dirs)
    return False


def _script_lookup_keys(script_path: str, possible_dirs: tuple[Path, ...]) -> list[str]:
    """Return each file `script_path` may name, one per possible folder; a name that can't be resolved stands for itself."""
    if re.search(r"[$`\0]", script_path) or script_path.startswith(PROCSUB_DIR):
        return [script_path]
    expanded = os.path.expanduser(script_path)
    paths = [Path(expanded)] if os.path.isabs(expanded) else [d / script_path for d in possible_dirs]
    keys: list[str] = []
    for p in paths:
        with contextlib.suppress(OSError):
            keys.append(str(p.resolve()))
    return list(dict.fromkeys(keys)) or [script_path]


def _last_write_key(path: str, ctx: _RmCtx) -> tuple[str, str]:
    """Return `(key, tag)` of the last write to a file of this name. Where a `cd` may have failed, the same name in the
    same possible folders (the tag) is that very file, though which folder it's in isn't known."""
    return f"\0{os.path.basename(path)}", repr((ctx.possible_dirs, path))


def _join_bodies(bodies: Iterable[_Body]) -> _Body:
    """Join text that one shell reads, or one file holds. A scratch file counts once, and past
    `MAX_JOINED_BYTES` further long parts are left out, so `cat f >> f` can't double without end."""
    parts: list[_Body] = []
    seen: set[str] = set()
    size = 0
    for b in bodies:
        if (b.key and b.key in seen) or (size > MAX_JOINED_BYTES and len(b.text) > 4096):
            continue
        seen.add(b.key)
        size += len(b.text)
        parts.append(b)
    text = "".join(b.text + ("" if b.no_newline or i == len(parts) else "\n") for i, b in enumerate(parts, 1))
    # Text the outer shell expanded differs from quoted text only inside single quotes.
    return _Body(text, all(b.quoted or "'" not in b.text for b in parts), no_newline=bool(parts) and parts[-1].no_newline)


def _file_bodies(path: str, ctx: _RmCtx) -> list[_Body]:
    """Return each text `path` may hold: written earlier in this command, else the scratch files on disk."""
    key, tag = _last_write_key(path, ctx)
    if (last := ctx.inline_scripts.get(key)) and last.key == tag:
        return [last._replace(key=last.text, inline=True)]
    inline = [ctx.inline_scripts[k] for k in _script_lookup_keys(path, ctx.possible_dirs) if k in ctx.inline_scripts]
    if not inline and path in ctx.inline_scripts:  # written where the folder wasn't known
        inline = [ctx.inline_scripts[path]]
    bodies = [b._replace(key=b.text, inline=True) for b in dict.fromkeys(inline)]
    bodies += [_Body(t, True, rp) for rp, t in _read_temp_scripts(path, ctx.possible_dirs) if rp not in ctx.inline_scripts]
    return bodies


def _read_file(path: str, ctx: _RmCtx) -> list[_Body]:
    """Return what reading `path` gives. It's one of several texts when a `cd` may have failed: each stays apart."""
    bodies = _file_bodies(path, ctx)
    return bodies if len(bodies) < 2 else [_apart(b) for b in bodies]


def _apart(body: _Body) -> _Body:
    """Wrap text in a subshell, so its `set -u` and `cd` don't vouch for the text after it."""
    return body._replace(text=f"(\n{body.text}\n)", no_newline=False)


def _check_bodies(bodies: Iterable[_Body], child_u: bool, ctx: _RmCtx, stdin: Sequence[_Body] = ()) -> str | None:
    """Check the text one shell is about to run, joined, since a `cd` or `set -u` in one part holds for the next."""
    parts = [b for b in bodies if not b.key or b.key not in ctx.seen]
    if not parts:
        return None
    seen = ctx.seen | {b.key for b in parts if b.key}
    joined = _join_bodies(parts)
    child = ctx.child(nounset=child_u, outer_expands=not joined.quoted, seen=seen, stdin=tuple(stdin))
    return _detect_unsafe_rm_ctx(joined.text, child)


def _expand_known(text: str, raw: str, ctx: _RmCtx, *, heredoc: bool = False) -> _Body:
    """Fill the `$(...)` of a word (or unquoted heredoc) whose output is known, as in `bash -c "$(cat file)"`."""
    if not re.search(r"[$`]", raw) or not (heredoc or _arg_expands_outer(raw)):
        return _Body(text, True)
    if ctx.depth >= MAX_RM_CHECK_DEPTH:  # the walk refuses nesting this deep
        return _Body(text, False)
    filled = False
    for sub in _extract_cmd_subs(raw, ignore_single_quotes=heredoc, hash_is_literal=heredoc):
        known = _static_output(_tokenize_shell_units(sub)[0], ctx)
        if not known or (len(text) > MAX_JOINED_BYTES and len(known) > 4096):  # the same bound as `_join_bodies`
            continue
        filled = True
        raw = raw.replace(f"$({sub})", "", 1).replace(f"`{sub}`", "", 1)
        forms = [f for w in (sub, _unquote_word(sub)) for f in (f"$({w})", f"`{w}`") if f in text]
        text = text.replace(forms[0], known, 1) if forms else f"{text}\n{known}"
    if not filled:
        return _Body(text, not re.search(r"[$`]", raw))
    # The filled-in text is final, so `quoted` is about what's left: does the outer shell expand anything between '...'?
    spans = [part for t in (raw, *raw.split("\n")) for part in t.split("'")[1::2]]
    return _Body(text, not any(re.search(r"[$`]", part) for part in spans))


def _static_output(units: list[tuple[str, Any]], ctx: _RmCtx) -> str:
    """Return what a `$(...)` or `<(...)` prints, as far as it's known before running ("" when it isn't)."""
    if ctx.depth >= MAX_RM_CHECK_DEPTH:  # the walk refuses nesting this deep
        return ""
    inner = ctx.child(inline_scripts=dict(ctx.inline_scripts), stdin=ctx.stdin)
    st = _new_walk(inner)
    if any(_step(st, unit, inner) for unit in units):
        return ""  # unsafe itself, and refused where the walk meets it
    return _join_bodies([*st.groups[0].out, *st.last_out]).text.rstrip("\n")


def _stdin_bodies(redirs: Sequence[_Redir], ctx: _RmCtx) -> list[_Body]:
    """Return the text a command's own redirections feed it: `<<EOF`, `<<< text`, and `< file`."""
    out: list[_Body] = []
    for r in redirs:
        if not r.is_stdin:
            continue
        if r.heredoc is not None:
            body, quoted = r.heredoc
            out.append(_Body(body, True) if quoted else _expand_known(body, body, ctx, heredoc=True))
        elif r.op == "<<<":
            out.append(_expand_known(r.target.text, r.target.raw, ctx))
        elif r.inner is not None:
            out.append(_Body(_static_output(r.inner, ctx), True))
        elif r.op in ("<", "<>") and r.target.text:
            out += _read_file(r.target.text, ctx)
    return out


def _unescape(m: re.Match[str]) -> str:
    return {"n": "\n", "t": "\t", "r": "\r"}.get(m[1], m[1])


def _printf_text(args: list[str]) -> str:
    """Render `printf` arguments: decode escapes, fill `%` conversions, and reuse the format while arguments remain."""
    if args[:1] == ["--"]:
        args = args[1:]
    if not args or args[0] == "-v":
        return ""
    rest = iter(args[1:])
    left = len(args) - 1

    def fill(m: re.Match[str]) -> str:
        nonlocal left
        if m[1]:
            return _unescape(m)
        if m[2] == "%":
            return "%"
        left -= 1
        arg = next(rest, "")
        return re.sub(r"\\([ntr])", _unescape, arg) if m[2] == "b" else arg

    out: list[str] = []
    while True:
        before = left
        out.append(re.sub(r"\\(.)|%(%|[^A-Za-z%]*[A-Za-z])", fill, args[0]))
        if left <= 0 or left == before:
            return "".join(out)


def _echo_body(head: str, args: list[_Word], ctx: _RmCtx) -> _Body:
    """Return what `echo` or `printf` prints."""
    known = [_expand_known(w.text, w.raw, ctx) for w in args]
    texts = [b.text for b in known]
    no_newline = False
    if head == "printf":
        text = _printf_text(texts)
        no_newline = not text.endswith("\n")
    else:
        while texts and re.fullmatch(r"-[neE]+", texts[0]):
            no_newline = "n" in texts.pop(0) or no_newline
        # sh and zsh decode these without -e; reading bash's literal `\\n` as a newline is harmless
        text = re.sub(r"\\([ntr])", _unescape, " ".join(texts))
    return _Body(text, all(b.quoted for b in known), no_newline=no_newline)


def _check_script_ref(script_file: str, child_u: bool, ctx: _RmCtx, stdin: Sequence[_Body]) -> str | None:
    """Inspect every matching inline or temp script invoked via `bash file` / `source file`."""
    return next(filter(None, (_check_bodies([b], child_u, ctx, stdin) for b in _file_bodies(script_file, ctx))), None)


def _trap_action_word(words: list[_Word]) -> _Word | None:
    """Extract the action `_Word` from `trap [opts] <action> <sig...>`, or None for queries/resets."""
    i = 0
    while i < len(words) and words[i].text.startswith("-") and words[i].text != "-":
        if words[i].text == "--":
            i += 1
            break
        if any(ch in words[i].text[1:] for ch in ("l", "p")):
            return None
        i += 1
    if i + 1 >= len(words):
        return None
    action = words[i]
    return None if action.text in ("", "-") else action


def _syntax_only(args: list[str]) -> bool:
    """True for `bash -n`, which reads a script without running it (an interactive shell ignores `-n`)."""
    noexec, i = False, 0
    while i < len(args) and args[i][:1] in ("-", "+") and args[i] not in ("-", "--"):
        tok = args[i]
        short = "" if tok.startswith("--") else tok
        takes_value = tok in SHELL_OPT_VAL_FLAGS or short[-1:] in ("o", "O")
        if "n" in short or (short[-1:] == "o" and args[i + 1 : i + 2] == ["noexec"]):
            noexec = tok[0] == "-"
        if "i" in short:
            return False
        if "c" in short:
            break
        i += 2 if takes_value else 1
    return noexec


def _check_shell_invocation(words: list[_Word], ctx: _RmCtx, stdin: Sequence[_Body] = ()) -> str | None:
    """Check nested shells (`bash -c`, `sh /tmp/...`, `bash <<EOF`, `source`, `eval`, `trap`, or `/tmp/...` scripts)."""
    if not words:
        return None
    texts = [w.text for w in words]
    head = _head(words)
    if head in SHELL_NAMES:
        if _syntax_only(texts[1:]):
            return None
        child_u, c_idx, script_file = _shell_flags(texts[1:])
        if c_idx is not None:
            w = words[1 + c_idx]
            return _check_bodies([_expand_known(w.text, w.raw, replace(ctx, stdin=tuple(stdin)))], child_u, ctx, stdin)
        if script_file and not _is_stdin_script(script_file, ctx.possible_dirs):
            return _check_script_ref(script_file, child_u, ctx, stdin)
        return _check_bodies(stdin, child_u, ctx)
    if head in ("source", "."):
        if len(texts) < 2:
            return None
        if _is_stdin_script(texts[1], ctx.possible_dirs):
            return _check_bodies(stdin, ctx.nounset, ctx)
        return _check_script_ref(texts[1], ctx.nounset, ctx, stdin)
    if head == "eval" and len(words) >= 2:
        known = [_expand_known(w.text, w.raw, replace(ctx, stdin=tuple(stdin))) for w in words[1:]]
        return _check_bodies([_Body(" ".join(b.text for b in known), all(b.quoted for b in known))], ctx.nounset, ctx, stdin)
    if head == "trap" and (action := _trap_action_word(words[1:])):
        return _detect_unsafe_rm_ctx(action.text, ctx.child(outer_expands=_arg_expands_outer(action.raw), may_skip=True))
    if "/" in texts[0]:
        return _check_direct_script(texts[0], ctx, stdin)
    return None


def _check_direct_script(script_path: str, ctx: _RmCtx, stdin: Sequence[_Body]) -> str | None:
    for b in _file_bodies(script_path, ctx):
        is_sh, sb_u = _shebang_nounset(b.text)
        if is_sh or b.inline or b.key.endswith(".sh"):
            if reason := _check_bodies([b], sb_u, ctx, stdin):
                return reason
    return None


_DirStackEntry = tuple[tuple[Path, ...], bool, bool]  # (possible_dirs, cd_unsafe, pushed_unconditional)


def _merge_dirs(base: tuple[Path, ...], added: tuple[Path, ...], *, replace_dirs: bool) -> tuple[tuple[Path, ...], bool]:
    """Combine candidate directories in O(N), capping growth at `MAX_POSSIBLE_DIRS` and flagging overflow."""
    merged = tuple(dict.fromkeys(added if replace_dirs else (*base, *added)))
    if len(merged) > MAX_POSSIBLE_DIRS:
        return merged[:MAX_POSSIBLE_DIRS], True
    return merged, False


def _merge_state_dirs(
    base: tuple[Path, ...], base_unsafe: bool, added: tuple[Path, ...], added_unsafe: bool, *, replace_dirs: bool
) -> tuple[tuple[Path, ...], bool]:
    merged, overflow = _merge_dirs(base, added, replace_dirs=replace_dirs)
    return merged, (added_unsafe if replace_dirs else (base_unsafe or added_unsafe)) or overflow


@dataclass
class _Group:
    """The data flow of one open `(...)`, `{...}`, `if`, or loop (or the whole command)."""

    stdin: list[_Body] = field(default_factory=list)  # what it reads
    out: list[_Body] = field(default_factory=list)  # what its finished commands print
    may_skip: bool = False  # it may not run at all
    chain: str = ""  # the `&&` or `||` it follows


@dataclass(frozen=True)
class _ScopeSnap:
    cur_u: bool
    possible_dirs: tuple[Path, ...]
    cd_unsafe: bool
    old_dirs: tuple[Path, ...]
    old_unsafe: bool
    old_valid: bool
    pwd_tainted: bool
    pending_cd_fail: tuple[tuple[Path, ...], bool] | None
    block_depth: int
    dir_stack: tuple[_DirStackEntry, ...]
    group_depth: int


@dataclass
class _WalkState:
    cur_u: bool
    possible_dirs: tuple[Path, ...]
    cd_unsafe: bool
    old_dirs: tuple[Path, ...]
    old_unsafe: bool
    dir_stack: list[_DirStackEntry]
    scope: list[_ScopeSnap]
    groups: list[_Group] = field(default_factory=lambda: [_Group()])  # the innermost open group is last
    pipe: list[_Body] | None = None  # what the previous command of this pipeline prints; None when there is none
    last_out: list[_Body] = field(default_factory=list)  # what the command just walked prints
    fn_parens: str = ""  # "()" after `f()` or `function f` and any newlines: the group that opens next is a function
    chain: str = ""  # the `&&` or `||` before this pipeline
    heredoc_piped: bool = False  # a heredoc feeds this pipeline
    old_valid: bool = False
    pwd_tainted: bool = False
    pending_cd_fail: tuple[tuple[Path, ...], bool] | None = None
    block_depth: int = 0
    prev_op: str = ""
    awaiting_rhs: bool = False


def _popd_operand(words: list[_Word]) -> tuple[bool, str | None]:
    """Return `(no_cd, index_token)` for `popd [-n] [+N|-N]`."""
    no_cd, arg = False, None
    after_dd = False
    for w in words[1:]:
        if not after_dd and w.text == "--":
            after_dd = True
        elif not after_dd and w.text == "-n":
            no_cd = True
        elif arg is None:
            arg = w.text
    return no_cd, arg


def _popd_indexed_remove(arg: str, st: _WalkState, *, unconditional: bool) -> bool:
    """Handle `popd +N` / `-N`; return True if handled without popping current dir, False to pop top."""
    if not re.fullmatch(r"[+-][0-9]+", arg):
        return True  # variable or unknown popd operand: conservatively retain current dirs
    digits = arg[1:].lstrip("0") or "0"
    if arg[0] == "+" and digits == "0":
        return False
    if len(digits) > 9:
        return True  # strictly larger than any stack size; avoid Python int_max_str_digits ValueError
    n = int(digits)
    if arg[0] == "+":
        if unconditional and n <= len(st.dir_stack):
            st.dir_stack.pop(-n)
        return True
    if n < len(st.dir_stack):
        if unconditional:
            st.dir_stack.pop(n)
        return True
    return n != len(st.dir_stack)


def _apply_popd(words: list[_Word], st: _WalkState, *, unconditional: bool) -> None:
    no_cd, arg = _popd_operand(words)
    if not st.dir_stack:
        return
    if arg is not None and _popd_indexed_remove(arg, st, unconditional=unconditional):
        return
    pdirs, punsafe, was_uncond = st.dir_stack.pop()
    if no_cd:
        return
    prev = (st.possible_dirs, st.cd_unsafe)
    replace_now = unconditional and was_uncond
    st.possible_dirs, st.cd_unsafe = _merge_state_dirs(st.possible_dirs, st.cd_unsafe, pdirs, punsafe, replace_dirs=replace_now)
    st.old_dirs, st.old_unsafe = _merge_state_dirs(st.old_dirs, st.old_unsafe, prev[0], prev[1], replace_dirs=replace_now)
    if replace_now:
        st.old_valid = not st.pwd_tainted
        st.pending_cd_fail = None


def _resolve_cd_target(w: _Word, ctx: _RmCtx) -> tuple[tuple[Path, ...], bool, bool]:
    """Resolve one `cd`/`pushd` target word into `(target_dirs, target_unsafe, replace_unsafe)`."""
    kind = _classify_word(w.raw, outer_expands=ctx.outer_expands)
    if kind in ("sub", "unguarded") or (kind == "guarded" and not ctx.nounset):
        return ctx.possible_dirs, True, False
    if kind == "guarded":
        return (), False, True
    cand = Path(os.path.expanduser(w.text))
    if cand.is_absolute():
        return (Path(os.path.normpath(str(cand))),), False, True
    resolved, overflow = _merge_dirs(
        (), tuple(Path(os.path.normpath(str(d / cand))) for d in ctx.possible_dirs), replace_dirs=True
    )
    return resolved, ctx.cd_unsafe or overflow, False


def _record_cd_fail(st: _WalkState, prev_dirs: tuple[Path, ...], prev_unsafe: bool) -> None:
    if st.pending_cd_fail is None:
        st.pending_cd_fail = (prev_dirs, prev_unsafe)
    else:
        st.pending_cd_fail = _merge_state_dirs(
            st.pending_cd_fail[0], st.pending_cd_fail[1], prev_dirs, prev_unsafe, replace_dirs=False
        )


def _apply_pushd(opts: list[_Word], idx: int, st: _WalkState, ctx: _RmCtx, *, unconditional: bool) -> None:
    no_cd = any(w.text == "-n" for w in opts[:idx])
    if idx >= len(opts):
        if not st.dir_stack:
            return
        pdirs, punsafe, was_uncond = st.dir_stack.pop()
        prev_dirs, prev_unsafe = st.possible_dirs, st.cd_unsafe
        st.dir_stack.append((prev_dirs, prev_unsafe, unconditional))
        if not no_cd:
            replace_now = unconditional and was_uncond
            st.possible_dirs, st.cd_unsafe = _merge_state_dirs(
                prev_dirs, prev_unsafe, pdirs, punsafe, replace_dirs=replace_now
            )
            st.old_dirs, st.old_unsafe = _merge_state_dirs(
                st.old_dirs, st.old_unsafe, prev_dirs, prev_unsafe, replace_dirs=replace_now
            )
            if replace_now:
                st.old_valid = not st.pwd_tainted
        return
    tdirs, tunsafe, replace_unsafe = _resolve_cd_target(opts[idx], ctx)
    if no_cd:
        st.dir_stack.append((tdirs, tunsafe, False))  # `pushd -n` stores an unverified path; later `popd` may fail
        return
    prev_dirs, prev_unsafe = st.possible_dirs, st.cd_unsafe
    st.dir_stack.append((prev_dirs, prev_unsafe, unconditional))
    _record_cd_fail(st, prev_dirs, prev_unsafe)
    st.old_dirs, st.old_unsafe = _merge_state_dirs(st.old_dirs, st.old_unsafe, prev_dirs, prev_unsafe, replace_dirs=unconditional)
    if unconditional:
        st.old_valid = not st.pwd_tainted
    new_unsafe = (tunsafe if replace_unsafe else (prev_unsafe or tunsafe)) if unconditional else (prev_unsafe or tunsafe)
    merged, overflow = _merge_dirs(prev_dirs, tdirs, replace_dirs=unconditional)
    st.possible_dirs, st.cd_unsafe = merged, new_unsafe or overflow


def _apply_cd(opts: list[_Word], idx: int, st: _WalkState, ctx: _RmCtx, *, unconditional: bool) -> None:
    prev_dirs, prev_unsafe = st.possible_dirs, st.cd_unsafe
    if idx < len(opts) and opts[idx].text == "-":
        replace_now = unconditional and st.old_valid
        if not replace_now:
            _record_cd_fail(st, prev_dirs, prev_unsafe)
        st.possible_dirs, st.cd_unsafe = _merge_state_dirs(
            prev_dirs, prev_unsafe, st.old_dirs, st.old_unsafe, replace_dirs=replace_now
        )
        st.old_dirs, st.old_unsafe = _merge_state_dirs(
            st.old_dirs, st.old_unsafe, prev_dirs, prev_unsafe, replace_dirs=replace_now
        )
        if replace_now:
            st.pending_cd_fail = None
        return
    tdirs: tuple[Path, ...]
    if idx >= len(opts):
        tdirs, tunsafe, replace_unsafe = (Path(os.path.expanduser("~")),), False, True
    else:
        tdirs, tunsafe, replace_unsafe = _resolve_cd_target(opts[idx], ctx)
    _record_cd_fail(st, prev_dirs, prev_unsafe)
    st.old_dirs, st.old_unsafe = _merge_state_dirs(st.old_dirs, st.old_unsafe, prev_dirs, prev_unsafe, replace_dirs=unconditional)
    if unconditional:
        st.old_valid = not st.pwd_tainted
    new_unsafe = (tunsafe if replace_unsafe else (prev_unsafe or tunsafe)) if unconditional else (prev_unsafe or tunsafe)
    merged, overflow = _merge_dirs(prev_dirs, tdirs, replace_dirs=unconditional)
    st.possible_dirs, st.cd_unsafe = merged, new_unsafe or overflow


def _track_dir_var_mutations(words: list[_Word], builtin_words: list[_Word], st: _WalkState) -> None:
    """Invalidate `old_valid` (and mark `pwd_tainted`) when `OLDPWD` or `PWD` is assigned or unset."""
    for w in words:
        if w.text.startswith("OLDPWD="):
            st.old_valid, st.old_unsafe = False, True
        elif w.text.startswith("PWD="):
            st.pwd_tainted, st.old_valid = True, False
        elif not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", w.text):
            break
    if not builtin_words:
        return
    head = builtin_words[0].text
    args = [w.text for w in builtin_words[1:]]
    if head in ("unset", "read") or (head == "printf" and "-v" in args):
        if "OLDPWD" in args:
            st.old_valid = False
            st.old_unsafe = st.old_unsafe or head != "unset"
        if "PWD" in args:
            st.pwd_tainted, st.old_valid = True, False
    elif head in ("export", "declare", "local", "typeset", "readonly"):
        for arg in args:
            if arg.startswith("OLDPWD="):
                st.old_valid, st.old_unsafe = False, True
            elif arg.startswith("PWD="):
                st.pwd_tainted, st.old_valid = True, False


def _apply_dir_change(words: list[_Word], st: _WalkState, ctx: _RmCtx, *, unconditional: bool) -> None:
    """Update directory tracking state for `cd`, `pushd`, and `popd`."""
    head = words[0].text
    if head == "popd":
        _apply_popd(words, st, unconditional=unconditional)
        return
    opts = words[1:]
    idx = 0
    while idx < len(opts) and opts[idx].text in ("-L", "-P", "-e", "-n", "--"):
        end = opts[idx].text == "--"
        idx += 1
        if end:
            break
    if head == "pushd":
        _apply_pushd(opts, idx, st, ctx, unconditional=unconditional)
    else:
        _apply_cd(opts, idx, st, ctx, unconditional=unconditional)


def _record_script_write(target: str, body: _Body | None, ctx: _RmCtx, *, append: bool, certain: bool) -> None:
    """Remember what this command writes to `target`; None is an overwrite whose text isn't known. A write that may not
    happen (`certain` is False) keeps the old text too."""
    if target in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"):
        return
    keys = _script_lookup_keys(target, ctx.possible_dirs)
    name, tag = _last_write_key(target, ctx)
    last = ctx.inline_scripts.pop(name, None)
    overwrites = certain and not append
    for key in keys:
        if overwrites and len(keys) == 1:
            ctx.inline_scripts.pop(key, None)
            if body is not None:
                ctx.inline_scripts[key] = body
        elif body is not None:
            prev = ctx.inline_scripts.get(key)
            if prev is None and (loaded := _read_temp_scripts(key, ctx.possible_dirs)):
                prev = _Body(loaded[0][1], True)
            ctx.inline_scripts[key] = _add_text(prev, body, append=append)
    if len(keys) == 1 or body is None:
        return
    if overwrites:
        ctx.inline_scripts[name] = body._replace(key=tag)
    elif last and last.key == tag:
        ctx.inline_scripts[name] = _add_text(last, body, append=append)._replace(key=tag)


def _add_text(prev: _Body | None, body: _Body, *, append: bool) -> _Body:
    """Return a file's text after a write that keeps the old text: an append, or an overwrite that may not have happened."""
    if prev is None:
        return body
    # Without `append` the file holds one text or the other, so the old `set -u` and `cd` stay its own.
    return _join_bodies([prev if append else _apart(prev), body])


def _check_heredoc_subs(cmd: _Cmd, ctx: _RmCtx) -> str | None:
    """Check the `$(...)` an unquoted heredoc expands."""
    for r in cmd.redirs:
        if r.heredoc is not None and not r.heredoc[1]:
            for sub in _extract_cmd_subs(r.heredoc[0], ignore_single_quotes=True, hash_is_literal=True):
                if reason := _detect_unsafe_rm_ctx(sub, ctx.child(stdin=ctx.stdin)):
                    return reason
    return None


def _record_writes(cmd: _Cmd, wrapped: list[_Word], output: list[_Body], ctx: _RmCtx, *, certain: bool, closes: bool) -> None:
    """Record text saved with `>`/`>>`/`tee`."""
    if not cmd.redirs and _head(wrapped) != "tee":
        return
    body: _Body | None = None
    if output or (not closes and _head(wrapped) in ("", ":", "true")):  # `: > file` empties it
        body = _join_bodies(output)
    writes = [(r.saves_to, r.op.endswith(">>")) for r in cmd.redirs if r.saves_to]
    if _head(wrapped) == "tee":
        append = any(re.fullmatch(r"-[a-z]*a[a-z]*|--a[a-z]*", w.text) for w in wrapped[1:])
        writes += [(w.text, append) for w in wrapped[1:] if not w.text.startswith("-")]
    for target, append in writes:
        if body or (certain and not append):
            _record_script_write(target, body, ctx, append=append, certain=certain)


def _check_cmd_subs_in_cmd(cmd: _Cmd, ctx: _RmCtx) -> str | None:
    targets = [*cmd.words, *(r.target for r in cmd.redirs)]
    for w in targets:
        for sub in _extract_cmd_subs(w.raw, ignore_single_quotes=ctx.outer_expands):
            if reason := _detect_unsafe_rm_ctx(sub, ctx.child(stdin=ctx.stdin)):
                return reason
    return None


def _live(st: _WalkState, ctx: _RmCtx) -> _RmCtx:
    """Return the context the next command runs in."""
    group = st.groups[-1]
    return replace(
        ctx, nounset=st.cur_u, possible_dirs=st.possible_dirs, cd_unsafe=st.cd_unsafe,
        may_skip=group.may_skip or bool(st.chain), stdin=tuple(group.stdin if st.pipe is None else st.pipe),
    )


def _open_group(st: _WalkState, ctx: _RmCtx, feed: list[_Redir], *, may_skip: bool) -> None:
    outer = st.groups[-1]
    if any(r.is_stdin for r in feed):
        stdin = _stdin_bodies(feed, _live(st, ctx))
    else:
        stdin = outer.stdin if st.pipe is None else st.pipe
    st.groups.append(_Group(stdin, [], outer.may_skip or may_skip, st.chain))
    st.pipe, st.last_out, st.chain = None, [], ""


def _close_group(st: _WalkState) -> None:
    """Close the innermost group: what it printed becomes the output of the command it stands for."""
    group = st.groups.pop()
    st.last_out = [*group.out, *st.last_out]
    st.pipe, st.chain = None, group.chain


def _step_pipeline_op(st: _WalkState, op: str) -> None:
    """Hand the last command's output to the next pipeline stage, or to the open group when the pipeline ends."""
    if op == "\n" and st.awaiting_rhs:
        return
    if op in ("|", "|&"):
        st.pipe = st.last_out if len(st.last_out) <= 64 else [_join_bodies(st.last_out)]
    else:
        st.groups[-1].out += st.last_out
        st.pipe, st.heredoc_piped = None, False
        st.chain = op if op in ("&&", "||") else ""
    st.last_out = []


def _step(st: _WalkState, unit: tuple[str, Any], ctx: _RmCtx) -> str | None:
    """Walk one unit from `_tokenize_shell_units`; return a denial reason if it's unsafe."""
    kind, val = unit
    if kind == "CMD":
        return _step_cmd(st, val, ctx)
    _step_op(st, val if kind == "OP" else "(", ctx, val if kind == "(" else [])
    return None


def _step_op(st: _WalkState, op: str, ctx: _RmCtx, feed: list[_Redir]) -> None:
    is_fn = st.fn_parens == "()"
    st.fn_parens = "(" if op == "(" else "()" if (op == ")" and st.fn_parens) or (op == "\n" and is_fn) else ""
    if op == "(":
        st.scope.append(_ScopeSnap(
            st.cur_u, st.possible_dirs, st.cd_unsafe, st.old_dirs, st.old_unsafe, st.old_valid, st.pwd_tainted,
            st.pending_cd_fail, st.block_depth, tuple(st.dir_stack), len(st.groups),
        ))
        st.block_depth = 0
        _open_group(st, ctx, feed, may_skip=bool(st.chain) or is_fn)
    elif op == ")" and st.scope:
        snap = st.scope.pop()
        while len(st.groups) > snap.group_depth:
            _close_group(st)
        st.cur_u, st.possible_dirs, st.cd_unsafe = snap.cur_u, snap.possible_dirs, snap.cd_unsafe
        st.old_dirs, st.old_unsafe, st.old_valid, st.pwd_tainted = snap.old_dirs, snap.old_unsafe, snap.old_valid, snap.pwd_tainted
        st.pending_cd_fail, st.block_depth, st.dir_stack = snap.pending_cd_fail, snap.block_depth, list(snap.dir_stack)
    if st.pending_cd_fail is not None and op not in ("&&", "(") and not (op == "\n" and st.awaiting_rhs):
        st.possible_dirs, st.cd_unsafe = _merge_state_dirs(
            st.possible_dirs, st.cd_unsafe, st.pending_cd_fail[0], st.pending_cd_fail[1], replace_dirs=False
        )
        st.pending_cd_fail = None
    if op not in ("(", ")"):
        _step_pipeline_op(st, op)
    if op in ("&&", "||", "|", "|&"):
        st.prev_op, st.awaiting_rhs = op, True
    elif not (op == "\n" and st.awaiting_rhs):
        st.prev_op, st.awaiting_rhs = op, False


def _runs_stdin(wrapped: list[_Word], st: _WalkState) -> bool:
    """True for `bash`, `bash -s`, and `source /dev/stdin`."""
    head, args = _head(wrapped), [w.text for w in wrapped[1:]]
    if head in SHELL_NAMES and not _syntax_only(args):
        _, c_idx, script_file = _shell_flags(args)
        return c_idx is None and (script_file is None or _is_stdin_script(script_file, st.possible_dirs))
    return head in ("source", ".") and bool(args) and _is_stdin_script(args[0], st.possible_dirs)


def _cmd_output(wrapped: list[_Word], stdin: list[_Body], st: _WalkState, ctx: _RmCtx) -> list[_Body]:
    """Return what a command may print, as far as it's known before running."""
    head = _head(wrapped)
    if head in ("echo", "printf"):
        return [_echo_body(head, wrapped[1:], ctx)]
    if head in PASS_THROUGH_CMDS:
        if (silent := SILENT_FLAGS.get(head)) and any(re.fullmatch(silent, w.text) for w in wrapped[1:]):
            return []
        if head == "tee":
            return stdin
        out: list[_Body] = []
        names = [w.text for w in wrapped[1:]]
        for name in names:
            out += stdin if _is_stdin_script(name, ctx.possible_dirs) else _read_file(name, ctx)
        named = any(_is_stdin_script(name, ctx.possible_dirs) for name in names)
        return out if named else [*out, *stdin]
    # Any other command may be a filter that passes on what it reads; a shell runs it instead.
    if head in QUIET_CMDS or _runs_stdin(wrapped, st) or (head in SHELL_NAMES and _syntax_only([w.text for w in wrapped[1:]])):
        return []
    return stdin


def _track_output(
    st: _WalkState, cmd: _Cmd, wrapped: list[_Word], ctx: _RmCtx, *, closes: bool
) -> tuple[list[_Body], str | None]:
    """Follow what `cmd` prints into the next pipe, group, or saved file. Return `(what it reads, denial reason)`."""
    if any(r.is_stdin for r in cmd.redirs) and not closes:
        stdin = _stdin_bodies(cmd.redirs, ctx)
    else:
        stdin = list(ctx.stdin)
    for r in cmd.redirs:
        if r.op == "<(" and r.inner is not None:
            ctx.inline_scripts[r.target.text] = _Body(_static_output(r.inner, ctx), True)
    st.heredoc_piped = st.heredoc_piped or any(r.heredoc is not None for r in cmd.redirs)
    if wrapped:
        output = _cmd_output(wrapped, stdin, st, ctx)
    else:  # `(...) > file` saves what the group printed; `$(< file)` prints the file
        output = st.last_out if closes else stdin if cmd.redirs else []
    certain = not st.groups[-1].may_skip and (not st.chain or (st.chain == "&&" and st.heredoc_piped))
    _record_writes(cmd, wrapped, output, ctx, certain=certain, closes=closes)
    st.last_out = [] if any(r.is_stdout for r in cmd.redirs) else output
    for r in cmd.redirs:
        if r.inner is not None:  # `<(...)` runs beside the command, and `>(...)` reads what it prints
            fed = tuple(output) if r.op.startswith(">") else ()
            if ctx.depth + 1 >= MAX_RM_CHECK_DEPTH:
                return stdin, TOO_DEEP
            if reason := _check_shell_units(r.inner, ctx.child(stdin=fed)):
                return stdin, reason
    return stdin, None


def _close_blocks(st: _WalkState, closed: int) -> None:
    """Close `closed` blocks (`}`, `fi`, `done`)."""
    base = st.scope[-1].group_depth + 1 if st.scope else 1
    for _ in range(closed):
        if len(st.groups) > base:
            _close_group(st)
    st.block_depth = max(0, st.block_depth - closed)


def _open_blocks(st: _WalkState, cmd: _Cmd, ctx: _RmCtx) -> None:
    first = cmd.words[0].text if cmd.words else ""
    # A branch, a loop body, or a function (`f() {`) may never run.
    may_skip = bool(st.chain) or st.fn_parens == "()" or first != "{"
    st.block_depth += len(cmd.opens)
    for feed in cmd.opens:
        _open_group(st, ctx, feed, may_skip=may_skip)


def _step_cmd(st: _WalkState, cmd: _Cmd, ctx: _RmCtx) -> str | None:
    st.awaiting_rhs = False
    words, _, closed = _strip_shell_prefixes(cmd.words)
    closes = not words and (closed > 0 or st.prev_op == ")")  # only a group's end, with its redirections
    _close_blocks(st, closed)
    _open_blocks(st, cmd, ctx)
    live = _live(st, ctx)
    if reason := _check_heredoc_subs(cmd, live) or _check_cmd_subs_in_cmd(cmd, live):
        return reason
    st.fn_parens = "()" if cmd.words and cmd.words[0].text == "function" and not cmd.opens else ""
    unconditional = st.block_depth == 0 and st.prev_op in ("", ";", "\n", "(")
    wrapped = _strip_rm_wrappers(words)
    stdin, inner_reason = _track_output(st, cmd, wrapped, live, closes=closes)
    if inner_reason:
        return inner_reason
    builtin_words = _strip_builtin_prefixes(words)
    _track_dir_var_mutations(words, builtin_words, st)
    if builtin_words and (delta := _set_nounset_delta([w.text for w in builtin_words])) is not None:
        if delta is False or unconditional:
            st.cur_u = delta
        return None
    if builtin_words and builtin_words[0].text in ("cd", "pushd", "popd"):
        _apply_dir_change(builtin_words, st, live, unconditional=unconditional)
        return None
    if not wrapped:
        return None
    return (
        _check_rm_segment(wrapped, live)
        or _check_find_or_xargs(wrapped, live)
        or _check_shell_invocation(wrapped, live, stdin)
    )


def _new_walk(ctx: _RmCtx) -> _WalkState:
    st = _WalkState(ctx.nounset, ctx.possible_dirs, ctx.cd_unsafe, ctx.possible_dirs, ctx.cd_unsafe, [], [])
    st.groups[0] = _Group(list(ctx.stdin), may_skip=ctx.may_skip)
    return st


def _check_shell_units(units: list[tuple[str, Any]], ctx: _RmCtx) -> str | None:
    """Walk tokenized commands tracking subshell scope, block depth, `set -u`, `cd`/`pushd`/`popd`, and pipelines."""
    st = _new_walk(ctx)
    return next(filter(None, (_step(st, unit, ctx) for unit in units)), None)


def _detect_unsafe_rm_ctx(cmd: str, ctx: _RmCtx) -> str | None:
    if not cmd:
        return None
    if ctx.depth >= MAX_RM_CHECK_DEPTH:
        return TOO_DEEP
    units, unterminated = _tokenize_shell_units(cmd)
    if reason := _check_shell_units(units, ctx):
        return reason
    if unterminated and RM_RE.search(cmd):
        return "Refusing shell command with unterminated quote alongside recursive rm."
    return None


def detect_unsafe_rm(cmd: str, *, cwd: str | Path | None = None, nounset: bool = False) -> str | None:
    """Return a denial reason if `cmd` runs recursive `rm` on an unguarded variable-built path or root/top-level path.

    On 2026-12-27 a verifier ran `rm -rf $E/srv ...` with `E` empty, expanding to `rm -rf /srv /main /wt /gl` and
    deleting user data under `/srv/data`. This blocks:
      - recursive `rm` on any variable-built path unless unconditional `set -u` (`set -o nounset`) is active and every
        variable in the path is double-quoted with `${VAR:?}` (catching unset, empty, and whitespace-splitting values);
      - recursive `rm` on command-substituted paths (`$(...)` or backticks) or piped via `xargs`;
      - recursive `rm` on root, top-level paths (`/srv`, `/main`, `/tmp`, ...), or shared temp roots (`/tmp/*`, `/var/tmp/*`);
      - the same inside `bash -c`/`sh -c`, `trap`, `eval`, `find -exec`/`-delete`, shell heredocs, `$(...)`, and `/tmp` scripts.
        Those count however a shell gets them: named, or on stdin through `<`, a pipe from `cat`/`echo`/`printf`, or `<(...)`.
    """
    dirs = (Path(cwd).resolve(),) if cwd else ()
    return _detect_unsafe_rm_ctx(cmd, _RmCtx(nounset=nounset, possible_dirs=dirs))


def _read_payload():
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _run_cmd(cmd, cwd, timeout=25):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        combined = "\n".join(part for part in (p.stdout.strip(), p.stderr.strip()) if part)
        return p.returncode, combined
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"{type(e).__name__}: {e}"


def _has_dirty_tracked(cwd):
    code, out = _run_cmd(["git", "status", "--porcelain", "-uno"], cwd, timeout=10)
    return code == 0 and bool(out.strip())


def _fast_lint(cwd):
    errs = []
    cwd = Path(cwd)
    if shutil.which("ruff"):
        targets = [t for t in ("scripts/", "tests/", "app/kokoro.py") if (cwd / t).exists()]
        if targets:
            code, out = _run_cmd(["ruff", "check", *targets], cwd)
            if code != 0:
                errs.append(f"ruff failed:\n{out[:600]}")
    safety = cwd / "scripts" / "check_safety.py"
    if safety.is_file():
        code, out = _run_cmd([sys.executable, str(safety)], cwd)
        if code != 0:
            errs.append(f"check_safety failed:\n{out[:600]}")
    if shutil.which("shellcheck"):
        sh_candidates = [*sorted((cwd / "app").glob("*.sh")), *sorted((cwd / "scripts").glob("*.sh")),
                         cwd / ".githooks" / "pre-commit", cwd / ".githooks" / "pre-push"]
        sh_files = [str(p) for p in sh_candidates if p.is_file()]
        if sh_files:
            code, out = _run_cmd(["shellcheck", "-S", "warning", *sh_files], cwd)
            if code != 0:
                errs.append(f"shellcheck failed:\n{out[:600]}")
    return errs


def _rm_guard_reason(cmd: str, cwd: str | Path | None = None) -> str | None:
    return detect_home_delete(cmd) or detect_unsafe_rm(cmd, cwd=cwd)


def handle_agy_pre_tool(payload):
    args = ((payload.get("toolCall") or {}).get("args")) or {}
    cmd = str(args.get("CommandLine") or "")
    reason = detect_hook_bypass(cmd) or _rm_guard_reason(cmd, payload.get("cwd"))
    return {"decision": "deny", "reason": reason} if reason else {"decision": "ask"}


def handle_agy_guard_rm(payload):
    args = ((payload.get("toolCall") or {}).get("args")) or {}
    reason = _rm_guard_reason(str(args.get("CommandLine") or ""), payload.get("cwd"))
    # Never return {} (which defaults to auto-approve "allow"); "ask" defers to normal permissions / bypass mode.
    return {"decision": "deny", "reason": reason} if reason else {"decision": "ask"}


def _workspace_is_merged(cwd):
    """True when `$GREENLIGHT_HOME/last.json` already records `cwd`'s MR/PR as merged or closed (fast local check)."""
    home = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
    last = home / "last.json"
    try:
        data = json.loads(last.read_text())
        target = os.path.normpath(os.path.realpath(str(cwd)))
        for row in data.get("rows") or ():
            rpath = row.get("path")
            if not rpath:
                continue
            if os.path.normpath(os.path.realpath(rpath)) == target:
                return str((row.get("mr") or {}).get("state") or "").lower() in ("merged", "closed")
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return False


def handle_agy_stop(payload, root=ROOT):
    if payload.get("continuationActive"):
        return {}
    if payload.get("terminationReason") not in (None, "", "NO_TOOL_CALL"):
        return {}
    cwd = Path(payload.get("cwd") or root)
    if _workspace_is_merged(cwd):
        return {}
    if not (cwd / "scripts" / "check_safety.py").is_file() or not _has_dirty_tracked(cwd):
        return {}
    errs = _fast_lint(cwd)
    if errs:
        return {
            "decision": "continue",
            "reason": "Local lint/safety checks failed after workspace edits. Fix them before finishing:\n\n" + "\n\n".join(errs),
        }
    return {}


# ponytail: last paragraph asks (a "?" no query string follows, "let me know", "your call"), or the one before ends on an
# ask (a short note often follows it); a false hit costs one turn, stop_hook_active stops loops (but is also set when another
# Stop hook blocked). Misses a question followed by its options as separate paragraphs (0 of 3,119 real turns did that).
ASK_RE = re.compile(r"\?(?![A-Za-z0-9=&%/#-])|\blet me know\b|\byour call\b", re.I)  # "pr?id=3" isn't a question; "pull/5?" is
ASK_END = re.compile(r"(?:\?|\blet me know|\byour call)[*_)\s.!]*$", re.I)  # the paragraph before the last ends on an ask
ASK_NOISE = re.compile(r"```.*?```|`[^`\n]*`|^[ \t]*#{1,6}[ \t][^\n]*", re.S | re.M)  # code, and headings ("## Why?" + its answer)
ASK_REASON = ("You ended your turn on a question to me in plain text, which I can only answer from the terminal. "
              "If you can't go on without my answer, ask it with the AskUserQuestion tool (2-4 options, your recommendation "
              "first) so I can answer from the app. If you don't need an answer, end your turn without the question.")


def _full_send_reason(cwd):
    """What a Full send worker is told instead of ASK_REASON, or "" when the workspace isn't in Full send (or can't be read)."""
    try:
        import fullsend  # noqa: PLC0415 - only a turn that ended on a question pays for the import
        from orch.briefs import FULL_SEND_STOPS  # noqa: PLC0415
        joined = fullsend.members()
        here = Path(cwd)
        root = next((d for d in (here, *here.parents) if (d / ".git").exists()), here)  # the agent may have cd'd; its own checkout only
        if not any(fullsend.member(path=p, snapshot=joined) for p in {root, root.resolve()}):
            return ""
    except Exception:  # noqa: BLE001 - a hook never breaks the turn: the plain reason still holds
        return ""
    if fullsend.is_yolo():
        import yolo  # noqa: PLC0415
        return f"You ended your turn on a question to me. {yolo.SAY}"
    return ("You ended your turn on a question to me, and Full send is on: don't ask. Take your own recommendation, keep going, and "
            "list the choice under \"Decisions I made\" in the PR description (in your last message if you can't edit it). If it only "
            "asks whether to push or run a lifecycle step your brief leaves to Greenlight, end your turn without the question. "
            f"Stop only for {FULL_SEND_STOPS}: then ask with the AskUserQuestion tool (2-4 options, your recommendation first).")


def handle_claude_stop_ask(payload):
    """Claude Stop: {"decision": "block", "reason"} when the turn ends on a question to me, else {}."""
    if payload.get("stop_hook_active"):
        return {}
    if payload.get("cwd") and _workspace_is_merged(payload["cwd"]):
        return {}
    text = ASK_NOISE.sub("", str(payload.get("last_assistant_message") or "")).strip()
    paras = re.split(r"\n\s*\n", text)
    asks = ASK_RE.search(paras[-1]) or (len(paras) > 1 and ASK_END.search(paras[-2]))
    if not asks:
        return {}
    return {"decision": "block", "reason": (payload.get("cwd") and _full_send_reason(payload["cwd"])) or ASK_REASON}


def handle_claude_pre_bash(payload):
    cmd = str(((payload.get("tool_input") or {}).get("command")) or "")
    reason = detect_hook_bypass(cmd) or _rm_guard_reason(cmd, payload.get("cwd"))
    return (2, f"Blocked: {reason}") if reason else (0, "")


def handle_claude_guard_rm(payload):
    cmd = str(((payload.get("tool_input") or {}).get("command")) or "")
    reason = _rm_guard_reason(cmd, payload.get("cwd"))
    return (2, f"Blocked: {reason}") if reason else (0, "")


def handle_claude_post_edit(payload, root=ROOT):
    fpath = str(((payload.get("tool_input") or {}).get("file_path")) or "")
    return _check_edits([fpath], payload.get("cwd") or root, root)


def _check_edits(paths, cwd, root):
    """Resolve relative paths at the tool cwd, but run safety once at the checkout root."""
    root = Path(root).resolve()
    files = {(Path(cwd) / path).resolve() for path in paths if path}
    files = {p for p in files if p.is_relative_to(root) and p.is_file()}
    errs = []
    for tool, flags, targets in (
        ("ruff", ["check"], [p for p in files if p.suffix == ".py"]),
        ("shellcheck", ["-S", "warning"], [p for p in files if p.suffix == ".sh" or p.parent.name == ".githooks"]),
    ):
        if targets and shutil.which(tool):
            code, out = _run_cmd([tool, *flags, *sorted(map(str, targets))], root)
            if code != 0:
                errs.append(out[:600])
    safety = root / "scripts" / "check_safety.py"
    if any(p.suffix in (".py", ".swift", ".html", ".cjs", ".js") for p in files) and safety.is_file():
        code, out = _run_cmd([sys.executable, str(safety)], root)
        if code != 0:
            errs.append(out[:600])
    return (2, "\n".join(errs)) if errs else (0, "")


def handle_codex_post_edit(payload, root=ROOT):
    patch = (payload.get("tool_input") or {}).get("command") or ""
    paths = re.findall(r"^\*\*\* (?:Add File|Update File|Move to): (.+)$", patch.replace("\r\n", "\n"), re.M)
    return _check_edits(paths, payload.get("cwd") or root, root)


def _run_hook_mode(args: argparse.Namespace, payload: dict) -> int:
    """Dispatch non-relay hook modes."""
    json_handlers = (
        (args.agy_pre_tool, handle_agy_pre_tool),
        (args.agy_guard_rm, handle_agy_guard_rm),
        (args.agy_stop, handle_agy_stop),
        (args.claude_stop_ask, handle_claude_stop_ask),
    )
    for enabled, handler in json_handlers:
        if enabled:
            print(json.dumps(handler(payload)))
            return 0
    if args.agy_post_edit:
        tool_args = (payload.get("toolCall") or {}).get("args") or {}
        _, msg = _check_edits([tool_args.get("Path")], payload.get("cwd") or ROOT, ROOT)
        # Newer CLIs can surface failures immediately. Never mask a failed edit.
        print(json.dumps({"overwriteResult": "Edit applied. Fix these checks:\n" + msg}
                         if msg and not payload.get("error") else {}))
        return 0
    exit_handlers = (
        (args.codex_post_edit, handle_codex_post_edit),
        (args.claude_pre_bash, handle_claude_pre_bash),
        (args.claude_guard_rm, handle_claude_guard_rm),
    )
    handler = next((fn for enabled, fn in exit_handlers if enabled), handle_claude_post_edit)
    code, msg = handler(payload)
    if msg:
        print(msg, file=sys.stderr)
    return code


def main(argv=None):
    ap = argparse.ArgumentParser(description="Greenlight coding-agent lifecycle hook runner.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--agy-pre-tool", action="store_true")
    group.add_argument("--agy-guard-rm", action="store_true")
    group.add_argument("--agy-post-edit", action="store_true")
    group.add_argument("--codex-post-edit", action="store_true")
    group.add_argument("--agy-stop", action="store_true")
    group.add_argument("--claude-pre-bash", action="store_true")
    group.add_argument("--claude-guard-rm", action="store_true")
    group.add_argument("--claude-post-edit", action="store_true")
    group.add_argument("--claude-stop-ask", action="store_true")
    group.add_argument("--relay", choices=sorted(hook_relay.EVENTS))
    args = ap.parse_args(argv)
    if args.relay:
        # Relay hooks never inspect stdin: tool arguments, prompts and transcripts stay with the harness.
        hook_relay.send(args.relay)
        print("{}")  # Codex Stop requires a JSON object even when the hook has no decision.
        return 0
    return _run_hook_mode(args, _read_payload())


if __name__ == "__main__":
    sys.exit(main())
