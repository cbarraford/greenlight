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
import contextlib
from dataclasses import dataclass, field
import fnmatch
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
        if not any(w == "--recursive" or re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", w) for w in words):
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
SHELL_PREFIX_WORDS = frozenset({"if", "then", "do", "else", "elif", "while", "until", "!", "{"})
BLOCK_OPEN_WORDS = frozenset({"if", "while", "until", "for", "case", "{"})
BLOCK_CLOSE_WORDS = frozenset({"fi", "done", "esac", "}"})
BARE_TEMP_ROOTS = frozenset({"/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp"})  # noqa: S108 - denylist of shared temp roots refused for recursive rm
HEREDOC_DELIM_RE = re.compile(r"(-?)\s*(?:(['\"])([A-Za-z_][A-Za-z0-9_]*)\2|\\([A-Za-z_][A-Za-z0-9_]*)|([A-Za-z_][A-Za-z0-9_]*))")
SHELL_OPT_VAL_FLAGS = frozenset({"-o", "+o", "-O", "+O"})
MAX_RM_CHECK_DEPTH = 6
MAX_TEMP_SCRIPT_BYTES = 65536


class _Word(NamedTuple):
    raw: str
    text: str


class _Redir(NamedTuple):
    op: str
    target: str
    heredoc: tuple[str, bool] | None = None  # (body, quoted_delim)


class _Cmd(NamedTuple):
    words: list[_Word]
    redirs: list[_Redir]


@dataclass(frozen=True)
class _RmCtx:
    nounset: bool = False
    cur_dir: Path | None = None
    cd_unsafe: bool = False
    outer_expands: bool = False
    inline_scripts: dict[str, str] = field(default_factory=dict)
    depth: int = 0
    seen: frozenset[str] = frozenset()


def _index_lines(lines: list[str]) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """Build $O(N)$ lookup maps from line text (exact and tab-stripped) to sorted line indices."""
    exact: dict[str, list[int]] = {}
    notab: dict[str, list[int]] = {}
    for idx, line in enumerate(lines):
        exact.setdefault(line, []).append(idx)
        notab.setdefault(line.lstrip("\t"), []).append(idx)
    return exact, notab


def _find_delim_line(index: dict[str, list[int]], delim: str, start: int) -> int | None:
    hits = index.get(delim)
    if not hits:
        return None
    pos = bisect.bisect_left(hits, start)
    return hits[pos] if pos < len(hits) else None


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


def _match_heredoc_at(line: str, i: int) -> tuple[tuple[bool, bool, str] | None, int]:
    """Match a real `<<`/`<<-` redirect at `i` (never `<<<`), returning `(spec_or_None, next_i)`."""
    n = len(line)
    if (i > 0 and line[i - 1] == "<") or (i + 2 < n and line[i + 2] == "<"):
        while i < n and line[i] == "<":
            i += 1
        return None, i
    if m := HEREDOC_DELIM_RE.match(line, i + 2):
        return (bool(m[1]), bool(m[2] or m[4]), m[3] or m[4] or m[5]), m.end()
    return None, i + 2


def _scan_line_heredocs(line: str, state: list[Any]) -> list[tuple[bool, bool, str]]:
    """Scan `line` for real `<<`/`<<-` heredocs while preserving quote and `$(...)` state across lines."""
    found: list[tuple[bool, bool, str]] = []
    in_sq, in_dq, ansi_sq, arith, sub_q = state
    i, n = 0, len(line)
    while i < n:
        if adv := _advance_quote(line, i, in_sq, in_dq, ansi_sq):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        if not in_dq and line[i] == "#" and (i == 0 or line[i - 1] in " \t;|&("):
            break
        if line.startswith("$((", i) or (not in_dq and line.startswith("((", i)):
            arith += 1
            i += 3 if line[i] == "$" else 2
        elif arith and line.startswith("))", i):
            arith -= 1
            i += 2
        elif line.startswith("$(", i):
            sub_q.append((in_dq, arith))
            in_dq, arith = False, 0
            i += 2
        elif not in_dq and not arith and line[i] == ")" and sub_q:
            in_dq, arith = sub_q.pop()
            i += 1
        elif not in_dq and not arith and line.startswith("<<", i):
            spec, i = _match_heredoc_at(line, i)
            if spec:
                found.append(spec)
        else:
            i += 1
    state[:] = [in_sq, in_dq, ansi_sq, arith, sub_q]
    return found


def _extract_heredocs(script: str) -> tuple[str, dict[int, list[tuple[str, bool]]]]:
    """Strip closed heredoc bodies in $O(N \\log N)$ time, returning `(stripped, {out_line_idx: [(body, quoted), ...]})`."""
    lines = script.splitlines()
    exact_idx, notab_idx = _index_lines(lines)
    out: list[str] = []
    docs_by_line: dict[int, list[tuple[str, bool]]] = {}
    state: list[Any] = [False, False, False, 0, []]
    i = 0
    while i < len(lines):
        line = lines[i]
        out_idx = len(out)
        out.append(line)
        i += 1
        for strip_tabs, quoted, delim in _scan_line_heredocs(line, state):
            hit = _find_delim_line(notab_idx if strip_tabs else exact_idx, delim, i)
            if hit is not None:
                docs_by_line.setdefault(out_idx, []).append(("\n".join(lines[i:hit]), quoted))
                i = hit + 1
    return "\n".join(out), docs_by_line


def _read_paren_sub(script: str, start: int) -> tuple[str, int]:
    """Read balanced `$(...)` body starting right after `$(`."""
    i, n, depth = start, len(script), 1
    in_sq, in_dq, ansi_sq = False, False, False
    while i < n and depth > 0:
        ch = script[i]
        if in_sq:
            if ansi_sq and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_sq, ansi_sq = False, False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if not in_dq and script.startswith("$'", i):
            in_sq, ansi_sq = True, True
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        elif not in_dq and ch in "()":
            depth += 1 if ch == "(" else -1
            if depth == 0:
                return script[start:i], i + 1
        i += 1
    return script[start:i], i


def _extract_cmd_subs(script: str, *, ignore_single_quotes: bool = False) -> list[str]:
    """Extract `$(...)` and backtick command substitutions (respecting `$'...'`; `ignore_single_quotes` for unquoted heredocs)."""
    subs: list[str] = []
    i, n, in_sq, in_dq, ansi_sq = 0, len(script), False, False, False
    while i < n:
        if adv := _advance_quote(script, i, in_sq, in_dq, ansi_sq, skip_sq=ignore_single_quotes):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        ch = script[i]
        if not in_dq and ch == "#" and (i == 0 or script[i - 1] in " \t\n;&|("):
            nl = script.find("\n", i)
            i = n if nl < 0 else nl + 1
        elif script.startswith("$(", i) and not script.startswith("$((", i):
            inner, i = _read_paren_sub(script, i + 2)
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


def _read_shell_word(text: str, i: int) -> tuple[str, int, bool]:
    """Read one shell word preserving quotes, `$'...'`, escapes, `$(...)`, and backticks.

    Returns `(word, next_idx, unterminated_quote)`. Stops before redirection operators (`<`, `>`) outside quotes.
    """
    start, n, in_sq, in_dq, ansi_sq = i, len(text), False, False, False
    while i < n:
        ch = text[i]
        if in_sq:
            if ansi_sq and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_sq, ansi_sq = False, False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if not in_dq and text.startswith("$'", i):
            in_sq, ansi_sq = True, True
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        elif text.startswith("$(", i) and not text.startswith("$((", i):
            _, i = _read_paren_sub(text, i + 2)
            continue
        elif ch == "`":
            end = text.find("`", i + 1)
            i = n if end < 0 else end + 1
            continue
        elif not in_dq and ch in " \t\r\n;|&()<>":
            break
        i += 1
    return text[start:i], i, (in_sq or in_dq)


def _match_redir_op(text: str, i: int) -> tuple[str, int] | None:
    """Match a shell redirection operator at `i` (including optional fd prefix like `2>` or `&>`)."""
    if text[i : i + 3] in ("<<<", "<<-"):
        return text[i : i + 3], i + 3
    if text[i : i + 2] in (">>", "<<", ">&", "<&", "&>", "<>"):
        return text[i : i + 2], i + 2
    if text[i] in "<>":
        return text[i], i + 1
    return None


def _unquote_word(raw: str) -> str:
    """Remove shell quoting/escapes (including `$'...'`) from a single raw word."""
    out: list[str] = []
    i, n, in_sq, in_dq, ansi_sq = 0, len(raw), False, False, False
    while i < n:
        ch = raw[i]
        if in_sq:
            if ansi_sq and ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == "'":
                in_sq, ansi_sq = False, False
            else:
                out.append(ch)
        elif ch == "\\" and i + 1 < n and (not in_dq or raw[i + 1] in '"\\$`\n'):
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
    text: str, op: str, i: int, out: list[tuple[str, Any]], line_docs: list[tuple[str, bool]], hd_pos: int
) -> tuple[int, int, bool]:
    """Consume a redirection's target word and optional heredoc attachment; return `(next_i, next_hd_pos, bad)`."""
    if out and out[-1][0] == "WORD" and re.fullmatch(r"[0-9]+", out[-1][1].raw):
        out.pop()  # drop fd prefix before redirection (e.g. 2>/dev/null)
    while i < len(text) and text[i] in " \t":
        i += 1
    tword, i, bad = _read_shell_word(text, i)
    hd: tuple[str, bool] | None = None
    if op in ("<<", "<<-") and hd_pos < len(line_docs):
        hd = line_docs[hd_pos]
        hd_pos += 1
    out.append(("REDIR", _Redir(op, _unquote_word(tword), hd)))
    return i, hd_pos, bad


def _lex_shell(script: str, docs_by_line: dict[int, list[tuple[str, bool]]]) -> tuple[list[tuple[str, Any]], bool]:
    """Lex shell script into `('OP', op)`, `('WORD', _Word)`, and `('REDIR', _Redir)` tokens."""
    text = re.sub(r"\\\r?\n", "", script or "")
    out: list[tuple[str, Any]] = []
    i, n, line_no, hd_pos, unterminated = 0, len(text), 0, 0, False
    while i < n:
        ch = text[i]
        if ch in " \t\r":
            i += 1
        elif ch == "#":
            nl = text.find("\n", i)
            if nl < 0:
                break
            out.append(("OP", "\n"))
            line_no, hd_pos, i = line_no + 1, 0, nl + 1
        elif ch == "\n":
            out.append(("OP", "\n"))
            line_no, hd_pos, i = line_no + 1, 0, i + 1
        elif text[i : i + 2] in ("&&", "||", ";;"):
            out.append(("OP", text[i : i + 2]))
            i += 2
        elif ch in ";|()":
            out.append(("OP", ch))
            i += 1
        elif (m := _match_redir_op(text, i)) is not None:
            i, hd_pos, bad = _read_redir_token(text, m[0], m[1], out, docs_by_line.get(line_no) or [], hd_pos)
            unterminated = unterminated or bad
        elif ch == "&":
            out.append(("OP", "&"))
            i += 1
        else:
            word, i, bad = _read_shell_word(text, i)
            unterminated = unterminated or bad
            if word:
                out.append(("WORD", _Word(word, _unquote_word(word))))
    return out, unterminated


def _tokenize_shell_units(script: str, docs_by_line: dict[int, list[tuple[str, bool]]]) -> tuple[list[tuple[str, Any]], bool]:
    """Group lexed tokens into `('OP', op)` markers and `('CMD', _Cmd)` commands."""
    tokens, unterminated = _lex_shell(script, docs_by_line)
    units: list[tuple[str, Any]] = []
    words: list[_Word] = []
    redirs: list[_Redir] = []
    for kind, val in tokens:
        if kind == "OP":
            if words or redirs:
                units.append(("CMD", _Cmd(words, redirs)))
                words, redirs = [], []
            units.append(("OP", val))
        elif kind == "REDIR":
            redirs.append(val)
        else:
            words.append(val)
    if words or redirs:
        units.append(("CMD", _Cmd(words, redirs)))
    return units, unterminated


def _strip_shell_prefixes(words: list[_Word]) -> tuple[list[_Word], int, int]:
    """Strip leading control keywords and trailing block closers; return `(words, opened_blocks, closed_blocks)`."""
    opened, closed = 0, 0
    i = 0
    if len(words) >= 1 and words[0].text == "function":
        opened += 1
        i += 1
        while i < len(words) and words[i].text != "{":
            i += 1
    elif len(words) >= 1 and words[0].text.endswith("()") and len(words[0].text) > 2:
        opened += 1
        i += 1
    while i < len(words) and words[i].text in SHELL_PREFIX_WORDS:
        if words[i].text in BLOCK_OPEN_WORDS:
            opened += 1
        i += 1
    end = len(words)
    while end > i and words[end - 1].text in BLOCK_CLOSE_WORDS:
        closed += 1
        end -= 1
    return words[i:end], opened, closed


_WRAPPER_VAL_OPTS = {
    "env": frozenset({"-u", "-C", "-S"}),
    "sudo": frozenset({"-u", "-g", "-C"}),
    "nice": frozenset({"-n"}),
    "timeout": frozenset({"-k", "-s", "--kill-after", "--signal"}),
    "xargs": frozenset({
        "-a", "-d", "-E", "-e", "-I", "-J", "-L", "-l", "-n", "-P", "-s",
        "--arg-file", "--delimiter", "--eof", "--max-args", "--max-chars",
        "--max-lines", "--max-procs", "--process-slot-var",
    }),
}


def _skip_wrapper_opts(words: list[_Word], i: int, val_opts: frozenset[str]) -> int:
    while i < len(words) and words[i].text.startswith("-"):
        tok = words[i].text
        if tok == "--":
            return i + 1
        i += 2 if tok in val_opts and i + 1 < len(words) else 1
    return i


def _strip_rm_wrappers(words: list[_Word]) -> list[_Word]:
    """Strip env assignments and wrapper commands (including path-qualified wrappers) before `rm` or a shell."""
    i = 0
    while i < len(words):
        tok = words[i].text
        base = Path(tok).name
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
    nounset = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            return nounset, None, args[i + 1] if i + 1 < len(args) else None
        if tok in SHELL_OPT_VAL_FLAGS and i + 1 < len(args):
            if args[i + 1] == "nounset":
                nounset = tok == "-o"
            i += 2
            continue
        if tok.startswith("-") and len(tok) > 1 and not tok.startswith("--"):
            flags = tok[1:]
            nounset = nounset or ("u" in flags)
            if "c" in flags:
                return nounset, (i + 1 if i + 1 < len(args) else None), None
            if flags.endswith("o") and i + 1 < len(args):
                nounset = nounset or args[i + 1] == "nounset"
                i += 2
                continue
        elif tok.startswith("+") and len(tok) > 1:
            if "u" in tok[1:]:
                nounset = False
        elif not tok.startswith("--"):
            return nounset, None, tok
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


def _classify_dollar(raw: str, i: int, in_dq: bool, outer_expands: bool) -> tuple[bool, bool, bool, int]:
    """Classify a `$` at `i` (not `$(`): return `(is_var, guarded, quoted, next_i)`."""
    n = len(raw)
    if i + 1 >= n:
        return False, True, True, i + 1
    nxt = raw[i + 1]
    if nxt == "{":
        close = _find_matching_brace(raw, i + 2)
        ok = close >= 0 and bool(re.match(r"^(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+):\?", raw[i + 2 : close]))
        return True, ok, (in_dq or outer_expands), (n if close < 0 else close + 1)
    if nxt.isalnum() or nxt in "_@*#?-!$":
        return True, False, False, i + 2
    return False, True, True, i + 1


def _classify_word(raw: str, *, outer_expands: bool = False) -> str:
    """Classify a raw shell word: `'sub'`, `'unguarded'`, `'guarded'`, or `'literal'`."""
    has_var, all_guarded, all_quoted = False, True, True
    i, n, in_sq, in_dq, ansi_sq = 0, len(raw), False, False, False
    while i < n:
        if adv := _advance_quote(raw, i, in_sq, in_dq, ansi_sq, skip_sq=outer_expands):
            i, in_sq, in_dq, ansi_sq = adv
            continue
        if raw[i] == "`" or (raw.startswith("$(", i) and not raw.startswith("$((", i)):
            return "sub"
        if raw[i] == "$":
            is_v, ok_g, ok_q, i = _classify_dollar(raw, i, in_dq, outer_expands)
            if is_v:
                has_var, all_guarded, all_quoted = True, all_guarded and ok_g, all_quoted and ok_q
        else:
            i += 1
    if not has_var:
        return "literal"
    return "guarded" if (all_guarded and all_quoted) else "unguarded"


def _check_literal_rm_path(word: str, cur_dir: Path | None) -> str | None:
    """Reject literal root, top-level, or shared-temp paths (joining with `cur_dir` before stripping trailing globs)."""
    if not word.startswith("/"):
        if cur_dir is None:
            return None
        full = os.path.join(str(cur_dir), word)
    else:
        full = word
    norm = os.path.normpath(_strip_trailing_glob(full))
    parts = [p for p in norm.split("/") if p]
    if len(parts) <= 1:
        return (f"Refusing recursive rm on root or top-level path {word!r}. "
                "Put test rigs inside a fresh 'mktemp -d' directory and delete only that subdirectory.")
    if norm in BARE_TEMP_ROOTS:
        return f"Refusing recursive rm on shared temp root {word!r}. Delete only your own 'mktemp -d' subdirectory."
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
    if ctx.cd_unsafe and not word.text.startswith("/"):
        return ("Refusing relative recursive rm after `cd` into an unguarded variable path: "
                "guard the directory with 'set -u' and '\"${VAR:?}\"' inside a fresh 'mktemp -d' directory.")
    return _check_literal_rm_path(word.text, ctx.cur_dir)


def _parse_rm(words: list[_Word]) -> tuple[bool, bool, list[_Word]]:
    """Return `(is_rm, is_recursive, targets)` for a wrapper-stripped command."""
    if not words or Path(words[0].text).name != "rm":
        return False, False, []
    recursive, after_dd = False, False
    targets: list[_Word] = []
    for w in words[1:]:
        if not after_dd and w.text == "--":
            after_dd = True
        elif not after_dd and w.text.startswith("-"):
            if w.text == "--recursive" or re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", w.text):
                recursive = True
        else:
            targets.append(w)
    return True, recursive, targets


def _check_rm_segment(words: list[_Word], ctx: _RmCtx, *, ignore_braces: bool = False) -> str | None:
    """Return a denial reason if `words` is a recursive `rm` with an unsafe target, else None."""
    _, recursive, targets = _parse_rm(_strip_rm_wrappers(words))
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
    words = _strip_rm_wrappers(words)
    if not words:
        return None
    head = Path(words[0].text).name
    if head == "find":
        destructive = any(w.text == "-delete" for w in words[1:])
        for i, w in enumerate(words[1:], 1):
            if w.text in ("-exec", "-execdir") and i + 1 < len(words):
                end = next((j for j in range(i + 1, len(words)) if words[j].text in ("+", ";")), len(words))
                sub = _strip_rm_wrappers(words[i + 1 : end])
                is_rm, _, _ = _parse_rm(sub)
                destructive = destructive or is_rm
                if reason := _check_rm_segment(sub, ctx, ignore_braces=True) or _check_shell_invocation(sub, ctx):
                    return reason
        if destructive:
            for root in _find_roots(words):
                if reason := _check_rm_target(root, ctx):
                    return reason
    elif head == "xargs":
        idx = _skip_wrapper_opts(words, 1, _WRAPPER_VAL_OPTS["xargs"])
        sub = _strip_rm_wrappers(words[idx:])
        if _parse_rm(sub)[1] or any(
            Path(words[j].text).name == "rm" and _parse_rm(words[j:])[1] for j in range(1, len(words))
        ):
            return ("Never pipe paths into `xargs rm -rf`: empty or whitespace input can target unexpected paths. "
                    "Delete a specific `mktemp -d` path with `set -u` and '\"${VAR:?}\"' instead.")
        if sub:
            return _check_shell_invocation(sub, ctx)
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


def _read_temp_script(raw_path: str, cur_dir: Path | None) -> tuple[str, str] | None:
    """If `raw_path` resolves to a small readable file inside a temp root, return `(real_path, text)`."""
    if not raw_path or "$" in raw_path or raw_path.startswith("-"):
        return None
    p = Path(os.path.expanduser(raw_path))
    if not p.is_absolute():
        if cur_dir is None:
            return None
        p = cur_dir / p
    try:
        rp = p.resolve()
        if not rp.is_file() or rp.stat().st_size > MAX_TEMP_SCRIPT_BYTES:
            return None
        if not any(rp.is_relative_to(root) for root in _temp_roots()):
            return None
        return str(rp), rp.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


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


def _check_script_ref(script_file: str, child_u: bool, ctx: _RmCtx) -> str | None:
    """Inspect a script invoked via `bash file` / `source file` (shebang flags are ignored by explicit shells)."""
    keys = [script_file]
    if ctx.cur_dir is not None and not os.path.isabs(script_file):
        keys.append(str((ctx.cur_dir / script_file).resolve()))
    for key in keys:
        if key in ctx.inline_scripts:
            return _detect_unsafe_rm_ctx(ctx.inline_scripts[key], _RmCtx(
                nounset=child_u, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
                inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
            ))
    if loaded := _read_temp_script(script_file, ctx.cur_dir):
        rpath, text = loaded
        if rpath not in ctx.seen:
            return _detect_unsafe_rm_ctx(text, _RmCtx(
                nounset=child_u, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
                inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen | {rpath},
            ))
    return None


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


def _check_shell_invocation(words: list[_Word], ctx: _RmCtx, redirs: list[_Redir] = ()) -> str | None:  # type: ignore[assignment]
    """Check nested shells (`bash -c`, `sh /tmp/...`, `bash <<EOF`, `source`, `eval`, `trap`, or `/tmp/...` scripts)."""
    if not words:
        return None
    texts = [w.text for w in words]
    head = Path(texts[0]).name
    if head in SHELL_NAMES:
        child_u, c_idx, script_file = _shell_flags(texts[1:])
        if c_idx is not None:
            w = words[1 + c_idx]
            return _detect_unsafe_rm_ctx(w.text, _RmCtx(
                nounset=child_u, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
                outer_expands=_arg_expands_outer(w.raw),
                inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
            ))
        if script_file:
            return _check_script_ref(script_file, child_u, ctx)
        for r in redirs:
            if r.heredoc is not None:
                body, quoted = r.heredoc
                if reason := _detect_unsafe_rm_ctx(body, _RmCtx(
                    nounset=child_u, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
                    outer_expands=not quoted,
                    inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
                )):
                    return reason
        return None
    if head in ("source", ".") and len(texts) >= 2:
        return _check_script_ref(texts[1], ctx.nounset, ctx)
    if head == "eval" and len(words) >= 2:
        outer = any(_arg_expands_outer(w.raw) for w in words[1:])
        return _detect_unsafe_rm_ctx(" ".join(texts[1:]), _RmCtx(
            nounset=ctx.nounset, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe, outer_expands=outer,
            inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
        ))
    if head == "trap" and (action := _trap_action_word(words[1:])):
        return _detect_unsafe_rm_ctx(action.text, _RmCtx(
            nounset=ctx.nounset, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
            outer_expands=_arg_expands_outer(action.raw),
            inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
        ))
    if "/" in texts[0]:
        return _check_direct_script(texts[0], ctx)
    return None


def _check_direct_script(script_path: str, ctx: _RmCtx) -> str | None:
    if script_path in ctx.inline_scripts:
        body = ctx.inline_scripts[script_path]
        _, sb_u = _shebang_nounset(body)
        return _detect_unsafe_rm_ctx(body, _RmCtx(
            nounset=sb_u, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
            inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
        ))
    if loaded := _read_temp_script(script_path, ctx.cur_dir):
        rpath, text = loaded
        is_sh, sb_u = _shebang_nounset(text)
        if rpath not in ctx.seen and (is_sh or rpath.endswith(".sh")):
            return _detect_unsafe_rm_ctx(text, _RmCtx(
                nounset=sb_u, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
                inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen | {rpath},
            ))
    return None


def _resolve_cd(words: list[_Word], ctx: _RmCtx, *, unconditional: bool) -> tuple[Path | None, bool]:
    """Update `(cur_dir, cd_unsafe)` for `cd` / `pushd`, never clearing `cd_unsafe` conditionally or on relative `cd`."""
    i = 1
    while i < len(words) and words[i].text in ("-L", "-P", "-e", "-n", "--"):
        if words[i].text == "--":
            i += 1
            break
        i += 1
    if i >= len(words):
        return (Path(os.path.expanduser("~")), False) if unconditional else (ctx.cur_dir, ctx.cd_unsafe)
    w = words[i]
    if w.text == "-":
        return None, ctx.cd_unsafe
    kind = _classify_word(w.raw, outer_expands=ctx.outer_expands)
    if kind == "sub" or kind == "unguarded" or (kind == "guarded" and not ctx.nounset):
        return None, True
    if kind == "guarded":
        return None, (False if unconditional else ctx.cd_unsafe)
    cand = Path(os.path.expanduser(w.text))
    if cand.is_absolute():
        norm = Path(os.path.normpath(str(cand)))
        return (norm, False) if unconditional else (ctx.cur_dir, ctx.cd_unsafe)
    if ctx.cd_unsafe or ctx.cur_dir is None:
        return None, ctx.cd_unsafe
    norm = Path(os.path.normpath(str(ctx.cur_dir / cand)))
    return (norm, False) if unconditional else (ctx.cur_dir, ctx.cd_unsafe)


def _record_heredoc_writes(cmd: _Cmd, ctx: _RmCtx) -> str | None:
    """Check unquoted heredoc `$(...)` expansions and record `>`/`>>` heredoc script writes."""
    bodies = [r.heredoc for r in cmd.redirs if r.heredoc is not None]
    if not bodies:
        return None
    for body, quoted in bodies:
        if not quoted:
            for sub in _extract_cmd_subs(body, ignore_single_quotes=True):
                if reason := _detect_unsafe_rm_ctx(sub, _RmCtx(
                    nounset=ctx.nounset, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
                    inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
                )):
                    return reason
    joined = "\n".join(b for b, _ in bodies)
    for r in cmd.redirs:
        if r.op in (">", ">>") and r.target:
            keys = [r.target]
            if ctx.cur_dir is not None and not os.path.isabs(r.target):
                keys.append(str((ctx.cur_dir / r.target).resolve()))
            for key in keys:
                if r.op == ">>":
                    prev = ctx.inline_scripts.get(key)
                    if prev is None and (loaded := _read_temp_script(r.target, ctx.cur_dir)):
                        prev = loaded[1]
                    ctx.inline_scripts[key] = f"{prev}\n{joined}" if prev else joined
                else:
                    ctx.inline_scripts[key] = joined
    return None


def _check_cmd_subs_in_words(words: list[_Word], ctx: _RmCtx) -> str | None:
    for w in words:
        for sub in _extract_cmd_subs(w.raw, ignore_single_quotes=ctx.outer_expands):
            if reason := _detect_unsafe_rm_ctx(sub, _RmCtx(
                nounset=ctx.nounset, cur_dir=ctx.cur_dir, cd_unsafe=ctx.cd_unsafe,
                inline_scripts=ctx.inline_scripts, depth=ctx.depth + 1, seen=ctx.seen,
            )):
                return reason
    return None


def _check_shell_units(units: list[tuple[str, Any]], ctx: _RmCtx) -> str | None:
    """Walk tokenized commands tracking subshell scope, block depth, `set -u`, `cd`, and heredocs."""
    scope: list[tuple[bool, Path | None, bool, int]] = []
    cur_u, cur_dir, cd_unsafe = ctx.nounset, ctx.cur_dir, ctx.cd_unsafe
    block_depth, prev_op = 0, ""
    for kind, val in units:
        if kind == "OP":
            if val == "(":
                scope.append((cur_u, cur_dir, cd_unsafe, block_depth))
                block_depth = 0
            elif val == ")" and scope:
                cur_u, cur_dir, cd_unsafe, block_depth = scope.pop()
            if not (val == "\n" and prev_op in ("&&", "||", "|")):
                prev_op = val
            continue
        words, opened, closed = _strip_shell_prefixes(val.words)
        block_depth = max(0, block_depth + opened)
        live = _RmCtx(
            nounset=cur_u, cur_dir=cur_dir, cd_unsafe=cd_unsafe, outer_expands=ctx.outer_expands,
            inline_scripts=ctx.inline_scripts, depth=ctx.depth, seen=ctx.seen,
        )
        if reason := _record_heredoc_writes(val, live) or _check_cmd_subs_in_words(words, live):
            return reason
        wrapped = _strip_rm_wrappers(words)
        unconditional = block_depth == 0 and prev_op in ("", ";", "\n", "(")
        if wrapped and (delta := _set_nounset_delta([w.text for w in wrapped])) is not None:
            if delta is False or unconditional:
                cur_u = delta
        elif wrapped and wrapped[0].text in ("cd", "pushd"):
            cur_dir, cd_unsafe = _resolve_cd(wrapped, live, unconditional=unconditional)
        elif wrapped and (reason := (
            _check_rm_segment(wrapped, live)
            or _check_find_or_xargs(wrapped, live)
            or _check_shell_invocation(wrapped, live, val.redirs)
        )):
            return reason
        block_depth = max(0, block_depth - closed)
    return None


def _detect_unsafe_rm_ctx(cmd: str, ctx: _RmCtx) -> str | None:
    if not cmd:
        return None
    if ctx.depth >= MAX_RM_CHECK_DEPTH:
        return "Refusing deeply nested shell command (cannot verify recursive rm safety past nesting limit)."
    stripped, docs_by_line = _extract_heredocs(cmd)
    units, unterminated = _tokenize_shell_units(stripped, docs_by_line)
    if reason := _check_shell_units(units, ctx):
        return reason
    if unterminated and RM_RE.search(stripped):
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
    """
    cur_dir = Path(cwd).resolve() if cwd else None
    return _detect_unsafe_rm_ctx(cmd, _RmCtx(nounset=nounset, cur_dir=cur_dir))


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
