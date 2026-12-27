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
import contextlib
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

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
    """Linear-time removal of trailing slashes and trailing `/*`, `/.*`, `/**` globs (no regex backtracking)."""
    s = path.rstrip("/")
    while s.endswith(("/*", "/.*", "/**")):
        s = s.rsplit("/", 1)[0].rstrip("/")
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
            target = os.path.realpath(_strip_trailing_glob(path) or "/")
            if any(h == target or fnmatch.fnmatch(h, target) or h.startswith(target.rstrip("/") + "/") for h in homes):
                return ("This would delete the user's real Greenlight folder. GREENLIGHT_HOME points there in every new shell "
                        "(an export from an earlier call is gone). Delete a temp folder by its own path, not by that variable.")
    return None


SHELL_NAMES = frozenset({"sh", "bash", "dash", "ksh", "zsh"})
RM_WRAPPERS = frozenset({"env", "command", "nohup", "time", "nice", "sudo", "doas", "exec"})
SHELL_PREFIX_WORDS = frozenset({"if", "then", "do", "else", "elif", "while", "until", "!", "{"})
COND_PREFIX_WORDS = frozenset({"if", "elif", "while", "until"})
BARE_TEMP_ROOTS = frozenset({"/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp"})  # noqa: S108 - denylist of shared temp roots refused for recursive rm
HEREDOC_DELIM_RE = re.compile(r"(-?)\s*(?:(['\"])([A-Za-z_][A-Za-z0-9_]*)\2|\\([A-Za-z_][A-Za-z0-9_]*)|([A-Za-z_][A-Za-z0-9_]*))")
REDIR_FILE_RE = re.compile(r"(?:^|[\s;|&])(?:1?>>?\s*|\|\s*tee(?:\s+-[a-zA-Z]+)*\s+)([^\s;&|<>]+)")
SHELL_OPT_VAL_FLAGS = frozenset({"-o", "+o", "-O", "+O"})
MAX_RM_CHECK_DEPTH = 6
MAX_TEMP_SCRIPT_BYTES = 65536


def _scan_line_heredocs(line: str) -> list[tuple[bool, bool, str]]:
    """Find real `<<` / `<<-` heredoc redirects on `line`, ignoring quotes, comments, `<<<`, and `$((...))`."""
    found: list[tuple[bool, bool, str]] = []
    i, n, in_sq, in_dq, arith = 0, len(line), False, False, 0
    while i < n:
        ch = line[i]
        if ch == "\\" and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == "#" and (i == 0 or line[i - 1] in " \t;|&("):
                break
            if line.startswith("$((", i):
                arith += 1
                i += 3
                continue
            if arith and line.startswith("))", i):
                arith -= 1
                i += 2
                continue
            if not arith and line.startswith("<<", i):
                if (i > 0 and line[i - 1] == "<") or (i + 2 < n and line[i + 2] == "<"):
                    while i < n and line[i] == "<":
                        i += 1
                    continue
                if m := HEREDOC_DELIM_RE.match(line, i + 2):
                    strip_tabs = bool(m[1])
                    quoted = bool(m[2] or m[4])
                    delim = m[3] or m[4] or m[5]
                    found.append((strip_tabs, quoted, delim))
                    i = m.end()
                    continue
        i += 1
    return found


def _extract_heredocs(script: str) -> tuple[str, list[tuple[str, str, bool]]]:
    """Strip closed heredoc bodies from `script`; return `(stripped, [(header, body, quoted), ...])`.

    Unclosed heredocs (no matching delimiter line) are left intact in `stripped` so no line can swallow commands.
    """
    lines = script.splitlines()
    out: list[str] = []
    docs: list[tuple[str, str, bool]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for strip_tabs, quoted, delim in _scan_line_heredocs(line):
            j = i
            while j < len(lines):
                cand = lines[j].lstrip("\t") if strip_tabs else lines[j]
                if cand == delim:
                    docs.append((line, "\n".join(lines[i:j]), quoted))
                    i = j + 1
                    break
                j += 1
    return "\n".join(out), docs


def _read_paren_sub(script: str, start: int) -> tuple[str, int]:
    """Read balanced `$(...)` body starting right after `$(`."""
    i, n, depth = start, len(script), 1
    in_sq, in_dq = False, False
    while i < n and depth > 0:
        ch = script[i]
        if ch == "\\" and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq and ch in "()":
            depth += 1 if ch == "(" else -1
            if depth == 0:
                return script[start:i], i + 1
        i += 1
    return script[start:i], i


def _extract_cmd_subs(script: str) -> list[str]:
    """Extract `$(...)` and backtick command substitutions outside single-quoted strings."""
    subs: list[str] = []
    i, n, in_sq, in_dq = 0, len(script), False, False
    while i < n:
        ch = script[i]
        if ch == "\\" and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq and ch == "#" and (i == 0 or script[i - 1] in " \t\n;&|("):
            nl = script.find("\n", i)
            i = n if nl < 0 else nl + 1
            continue
        elif not in_sq and script.startswith("$(", i) and not script.startswith("$((", i):
            inner, i = _read_paren_sub(script, i + 2)
            if inner:
                subs.append(inner)
            continue
        elif not in_sq and ch == "`":
            end = script.find("`", i + 1)
            if end < 0:
                break
            subs.append(script[i + 1 : end])
            i = end + 1
            continue
        i += 1
    return subs


def _read_shell_word(text: str, i: int) -> tuple[str, int]:
    """Read one shell word preserving quotes, escapes, `$(...)`, and backticks."""
    start, n, in_sq, in_dq = i, len(text), False, False
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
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
        elif not in_dq and ch in " \t\r\n;|&()":
            break
        i += 1
    return text[start:i], i


def _lex_shell(script: str) -> list[tuple[str, str]]:
    """Lex shell script into `('OP', op)` and `('WORD', raw)` tokens, keeping quotes, `$(...)`, and comment newlines."""
    text = re.sub(r"\\\r?\n", "", script or "")
    out: list[tuple[str, str]] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "#":
            nl = text.find("\n", i)
            if nl < 0:
                break
            out.append(("OP", "\n"))
            i = nl + 1
            continue
        if text[i : i + 2] in ("&&", "||", ";;"):
            out.append(("OP", text[i : i + 2]))
            i += 2
            continue
        if ch in ";|&()\n":
            out.append(("OP", ch))
            i += 1
            continue
        word, i = _read_shell_word(text, i)
        if word:
            out.append(("WORD", word))
    return out


def _unquote_word(raw: str) -> str:
    """Remove shell quoting/escapes from a single raw word (outside `$(...)`)."""
    out: list[str] = []
    i, n, in_sq, in_dq = 0, len(raw), False, False
    while i < n:
        ch = raw[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                out.append(ch)
        elif ch == "\\" and i + 1 < n and (not in_dq or raw[i + 1] in '"\\$`\n'):
            out.append(raw[i + 1])
            i += 1
        elif ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _tokenize_shell_units(script: str) -> list[tuple[str, Any]]:
    """Split shell script into `('OP', op)` markers and `('CMD', [(raw, unquoted), ...])` commands."""
    units: list[tuple[str, Any]] = []
    cur: list[tuple[str, str]] = []
    for kind, val in _lex_shell(script):
        if kind == "OP":
            if cur:
                units.append(("CMD", cur))
                cur = []
            units.append(("OP", val))
        else:
            cur.append((val, _unquote_word(val)))
    if cur:
        units.append(("CMD", cur))
    return units


def _strip_shell_prefixes(seg: list[tuple[str, str]]) -> tuple[list[tuple[str, str]], bool]:
    """Strip leading control keywords and trailing block closers; return `(seg, is_conditional_clause)`."""
    i, cond = 0, False
    while i < len(seg) and seg[i][1] in SHELL_PREFIX_WORDS:
        if seg[i][1] in COND_PREFIX_WORDS:
            cond = True
        i += 1
    end = len(seg)
    while end > i and seg[end - 1][1] in ("}", "done", "fi"):
        end -= 1
    return seg[i:end], cond


_WRAPPER_VAL_OPTS = {
    "env": frozenset({"-u", "-C", "-S"}),
    "sudo": frozenset({"-u", "-g", "-C"}),
    "nice": frozenset({"-n"}),
    "timeout": frozenset({"-k", "-s", "--kill-after", "--signal"}),
}


def _skip_wrapper_opts(seg: list[tuple[str, str]], i: int, val_opts: frozenset[str]) -> int:
    while i < len(seg) and seg[i][1].startswith("-"):
        i += 2 if seg[i][1] in val_opts and i + 1 < len(seg) else 1
    return i


def _strip_rm_wrappers(seg: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Strip env assignments and wrapper commands (including path-qualified wrappers) before `rm` or a shell."""
    i = 0
    while i < len(seg):
        tok = seg[i][1]
        base = Path(tok).name
        if base in RM_WRAPPERS:
            i = _skip_wrapper_opts(seg, i + 1, _WRAPPER_VAL_OPTS.get(base, frozenset()))
            continue
        if base == "timeout" and i + 1 < len(seg):
            i = _skip_wrapper_opts(seg, i + 1, _WRAPPER_VAL_OPTS["timeout"])
            i += int(i < len(seg))  # duration
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok):
            i += 1
            continue
        break
    return seg[i:]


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


def _shell_flags(args: list[str]) -> tuple[bool, str | None, str | None]:
    """Parse shell invocation args into `(has_nounset, inline_c_script, script_file)`."""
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
                return nounset, args[i + 1] if i + 1 < len(args) else None, None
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


def _inspect_rm_raw_word(raw: str) -> tuple[bool, bool, bool, bool]:
    """Inspect a raw shell word for `$(...)`/backticks, variables, `${VAR:?}` guarding, and double-quoting.

    Returns `(has_cmd_sub, has_var, all_vars_guarded, all_vars_quoted)`.
    """
    has_sub, has_var, all_guarded, all_quoted = False, False, True, True
    i, n, in_sq, in_dq = 0, len(raw), False, False
    while i < n:
        ch = raw[i]
        if in_sq:
            in_sq = ch != "'"
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        elif raw.startswith("$(", i) and not raw.startswith("$((", i):
            has_sub = True
            _, i = _read_paren_sub(raw, i + 2)
            continue
        elif ch == "`":
            has_sub = True
            end = raw.find("`", i + 1)
            i = n if end < 0 else end + 1
            continue
        elif ch == "$" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "{":
                has_var = True
                all_quoted = all_quoted and in_dq
                close = _find_matching_brace(raw, i + 2)
                if close < 0 or not re.match(r"^(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+):\?", raw[i + 2 : close]):
                    all_guarded = False
                i = n if close < 0 else close + 1
                continue
            if nxt.isalnum() or nxt in "_@*#?-!$":
                has_var, all_guarded, all_quoted = True, False, all_quoted and in_dq
        i += 1
    return has_sub, has_var, has_var and all_guarded, has_var and all_quoted


def _check_literal_rm_path(word: str, cur_dir: Path | None) -> str | None:
    """Reject literal root, top-level, or shared-temp paths (also resolving relative targets when `cur_dir` is known)."""
    if not word.startswith("/"):
        if cur_dir is None:
            return None
        joined = os.path.normpath(os.path.join(str(cur_dir), _strip_trailing_glob(word) or "."))
        word_for_check = joined
    else:
        word_for_check = os.path.normpath(_strip_trailing_glob(word) or "/")
    parts = [p for p in word_for_check.split("/") if p]
    if len(parts) <= 1:
        return (f"Refusing recursive rm on root or top-level path {word!r}. "
                "Put test rigs inside a fresh 'mktemp -d' directory and delete only that subdirectory.")
    if word_for_check in BARE_TEMP_ROOTS:
        return f"Refusing recursive rm on shared temp root {word!r}. Delete only your own 'mktemp -d' subdirectory."
    return None


def _check_rm_target(raw: str, unquoted: str, nounset: bool, cur_dir: Path | None = None, cd_unsafe: bool = False) -> str | None:
    """Check one target path argument to recursive `rm`."""
    has_sub, has_var, all_guarded, all_quoted = _inspect_rm_raw_word(raw)
    if has_sub:
        return ("Never run recursive rm on a command-substituted path ($(...) or backticks): "
                "assign it to a variable under 'set -u' and guard it with '\"${VAR:?}\"'.")
    if has_var:
        if not all_guarded or not all_quoted:
            return ("Never run recursive rm on a variable-built path without 'set -u' and double-quoted '${VAR:?}' on every "
                    "variable (e.g. 'set -euo pipefail; rm -rf \"${DIR:?}/sub\"'). Build test rigs inside a fresh 'mktemp -d' directory.")
        if not nounset:
            return ("Recursive rm on a variable-built path requires an unconditional 'set -u' (or 'set -o nounset') before rm "
                    "in addition to '\"${VAR:?}\"', so earlier unset variables cannot produce a partial root path.")
        return None
    if cd_unsafe and not unquoted.startswith("/"):
        return ("Refusing relative recursive rm after `cd` into an unguarded variable path: "
                "guard the directory with 'set -u' and '\"${VAR:?}\"' inside a fresh 'mktemp -d' directory.")
    return _check_literal_rm_path(unquoted, cur_dir)


def _rm_is_recursive(seg: list[tuple[str, str]]) -> tuple[bool, list[tuple[str, str]]]:
    """If `seg` (wrappers stripped) invokes `rm`, return `(is_recursive, target_pairs)`."""
    if not seg or Path(seg[0][1]).name != "rm":
        return False, []
    recursive, after_dd = False, False
    targets: list[tuple[str, str]] = []
    for raw, unq in seg[1:]:
        if not after_dd and unq == "--":
            after_dd = True
        elif not after_dd and unq.startswith("-"):
            if unq == "--recursive" or re.fullmatch(r"-[A-Za-z]*[rR][A-Za-z]*", unq):
                recursive = True
        else:
            targets.append((raw, unq))
    return recursive, targets


def _check_rm_segment(seg: list[tuple[str, str]], nounset: bool, cur_dir: Path | None = None, cd_unsafe: bool = False) -> str | None:
    """Return a denial reason if `seg` is a recursive `rm` with an unsafe target, else None."""
    recursive, targets = _rm_is_recursive(_strip_rm_wrappers(seg))
    if not recursive:
        return None
    for raw, unq in targets:
        if reason := _check_rm_target(raw, unq, nounset, cur_dir=cur_dir, cd_unsafe=cd_unsafe):
            return reason
    return None


def _find_roots(seg: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return the starting path arguments of a `find` command (before the first predicate/expression)."""
    roots: list[tuple[str, str]] = []
    i = 1
    while i < len(seg) and seg[i][1] in ("-H", "-L", "-P", "-D", "-O"):
        i += 2 if seg[i][1] == "-D" and i + 1 < len(seg) else 1
    while i < len(seg):
        unq = seg[i][1]
        if unq.startswith("-") or unq in ("!", "(", ")"):
            break
        roots.append(seg[i])
        i += 1
    return roots


def _xargs_child_seg(seg: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return the wrapped command slice invoked by `xargs`."""
    i = 1
    val_opts = frozenset({"-I", "-L", "-n", "-P", "-s", "-d", "-E", "-a", "--max-args", "--max-procs", "--replace", "--delimiter"})
    while i < len(seg) and seg[i][1].startswith("-"):
        tok = seg[i][1]
        if tok == "--":
            i += 1
            break
        i += 2 if tok in val_opts and i + 1 < len(seg) else 1
    return seg[i:]


def _check_find_or_xargs_rm(
    seg: list[tuple[str, str]],
    *,
    nounset: bool,
    cur_dir: Path | None,
    cd_unsafe: bool,
    inline_scripts: dict[str, str],
    depth: int,
    seen: frozenset[str],
) -> str | None:
    """Check `find ... -exec/-delete` and `xargs ...` for recursive `rm` or nested shells."""
    seg = _strip_rm_wrappers(seg)
    if not seg:
        return None
    head = Path(seg[0][1]).name
    if head == "find":
        destructive = any(u == "-delete" for _, u in seg[1:])
        for i, (_, tok) in enumerate(seg[1:], 1):
            if tok in ("-exec", "-execdir") and i + 1 < len(seg):
                end = next((j for j in range(i + 1, len(seg)) if seg[j][1] in ("+", ";")), len(seg))
                sub = seg[i + 1 : end]
                if _rm_is_recursive(_strip_rm_wrappers(sub))[0]:
                    destructive = True
                if reason := _check_rm_segment(sub, nounset, cur_dir, cd_unsafe) or _check_shell_invocation(
                    _strip_rm_wrappers(sub), nounset=nounset, cur_dir=cur_dir, inline_scripts=inline_scripts, depth=depth, seen=seen
                ):
                    return reason
        if destructive:
            for raw, unq in _find_roots(seg):
                if reason := _check_rm_target(raw, unq, nounset, cur_dir=cur_dir, cd_unsafe=cd_unsafe):
                    return reason
    elif head == "xargs":
        sub = _strip_rm_wrappers(_xargs_child_seg(seg))
        if _rm_is_recursive(sub)[0]:
            return ("Never pipe paths into `xargs rm -rf`: empty or whitespace input can target unexpected paths. "
                    "Delete a specific `mktemp -d` path with `set -u` and '\"${VAR:?}\"' instead.")
        if sub:
            return _check_shell_invocation(
                sub, nounset=nounset, cur_dir=cur_dir, inline_scripts=inline_scripts, depth=depth, seen=seen
            )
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


def _heredoc_shell_checks(
    docs: list[tuple[str, str, bool]], cur_dir: Path | None, nounset: bool, depth: int, seen: frozenset[str]
) -> tuple[str | None, dict[str, str]]:
    """Inspect heredocs fed to shells, command substitutions in unquoted heredocs, and redirected file bodies."""
    inline_scripts: dict[str, str] = {}
    for header, body, quoted in docs:
        if not quoted:
            for sub in _extract_cmd_subs(body):
                if reason := detect_unsafe_rm(sub, cwd=cur_dir, nounset=nounset, _depth=depth + 1, _seen=seen):
                    return reason, inline_scripts
        if m := REDIR_FILE_RE.search(header):
            target = m[1].strip("'\"")
            inline_scripts[target] = body
            if cur_dir is not None and not os.path.isabs(target):
                inline_scripts[str((cur_dir / target).resolve())] = body
        for kind, val in _tokenize_shell_units(header):
            if kind != "CMD":
                continue
            seg, _ = _strip_shell_prefixes(val)
            seg = _strip_rm_wrappers(seg)
            if seg and Path(seg[0][1]).name in SHELL_NAMES:
                child_u, inline_c, _ = _shell_flags([u for _, u in seg[1:]])
                if inline_c is None and (
                    reason := detect_unsafe_rm(body, cwd=cur_dir, nounset=child_u, _depth=depth + 1, _seen=seen)
                ):
                    return reason, inline_scripts
    return None, inline_scripts


def _check_script_ref(
    script_file: str,
    child_u: bool,
    cur_dir: Path | None,
    inline_scripts: dict[str, str],
    depth: int,
    seen: frozenset[str],
) -> str | None:
    """Inspect a script invoked via `bash file` / `source file` (shebang flags are ignored by explicit shells)."""
    keys = [script_file]
    if cur_dir is not None and not os.path.isabs(script_file):
        keys.append(str((cur_dir / script_file).resolve()))
    for key in keys:
        if key in inline_scripts:
            return detect_unsafe_rm(inline_scripts[key], cwd=cur_dir, nounset=child_u, _depth=depth + 1, _seen=seen)
    if loaded := _read_temp_script(script_file, cur_dir):
        rpath, text = loaded
        if rpath not in seen:
            return detect_unsafe_rm(text, cwd=cur_dir, nounset=child_u, _depth=depth + 1, _seen=seen | {rpath})
    return None


def _trap_action(args: list[str]) -> str | None:
    """Extract the command body from `trap [opts] <action> <sig...>`, or None for queries/resets."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        if args[i] == "--":
            i += 1
            break
        if any(ch in args[i][1:] for ch in ("l", "p")):
            return None
        i += 1
    if i + 1 >= len(args):
        return None
    action = args[i]
    return None if action in ("", "-") else action


def _check_shell_invocation(
    seg: list[tuple[str, str]],
    *,
    nounset: bool,
    cur_dir: Path | None,
    inline_scripts: dict[str, str],
    depth: int,
    seen: frozenset[str],
) -> str | None:
    """Check nested shells (`bash -c`, `sh /tmp/...`, `source`, `eval`, `trap`, or direct `/tmp/...` script execution)."""
    if not seg:
        return None
    words = [u for _, u in seg]
    head = Path(words[0]).name
    if head in SHELL_NAMES:
        child_u, inline_c, script_file = _shell_flags(words[1:])
        if inline_c is not None:
            return detect_unsafe_rm(inline_c, cwd=cur_dir, nounset=child_u, _depth=depth + 1, _seen=seen)
        return _check_script_ref(script_file, child_u, cur_dir, inline_scripts, depth, seen) if script_file else None
    if head in ("source", ".") and len(words) >= 2:
        return _check_script_ref(words[1], nounset, cur_dir, inline_scripts, depth, seen)
    if head == "eval" and len(words) >= 2:
        return detect_unsafe_rm(" ".join(words[1:]), cwd=cur_dir, nounset=nounset, _depth=depth + 1, _seen=seen)
    if head == "trap" and (action := _trap_action(words[1:])):
        return detect_unsafe_rm(action, cwd=cur_dir, nounset=nounset, _depth=depth + 1, _seen=seen)
    if "/" in words[0]:
        if words[0] in inline_scripts:
            _, sb_u = _shebang_nounset(inline_scripts[words[0]])
            return detect_unsafe_rm(inline_scripts[words[0]], cwd=cur_dir, nounset=sb_u, _depth=depth + 1, _seen=seen)
        if loaded := _read_temp_script(words[0], cur_dir):
            rpath, text = loaded
            is_sh, sb_u = _shebang_nounset(text)
            if rpath not in seen and (is_sh or rpath.endswith(".sh")):
                return detect_unsafe_rm(text, cwd=cur_dir, nounset=sb_u, _depth=depth + 1, _seen=seen | {rpath})
    return None


def _resolve_cd(seg: list[tuple[str, str]], cur_dir: Path | None, nounset: bool) -> tuple[Path | None, bool]:
    """Track `cd` target path and whether `cd` used an unguarded variable path."""
    i = 1
    while i < len(seg) and seg[i][1] in ("-L", "-P", "-e", "--"):
        if seg[i][1] == "--":
            i += 1
            break
        i += 1
    if i >= len(seg):
        return Path(os.path.expanduser("~")), False
    raw, unq = seg[i]
    if unq == "-":
        return None, False
    has_sub, has_var, all_guarded, all_quoted = _inspect_rm_raw_word(raw)
    if has_sub or (has_var and not (nounset and all_guarded and all_quoted)):
        return None, True
    if has_var:
        return None, False
    cand = Path(os.path.expanduser(unq))
    resolved = Path(os.path.normpath(str(cand if cand.is_absolute() else (cur_dir / cand if cur_dir else cand))))
    return (resolved if cand.is_absolute() or cur_dir is not None else None), False


def _check_cmd_subs_in_seg(
    seg: list[tuple[str, str]], cur_u: bool, cur_dir: Path | None, depth: int, seen: frozenset[str]
) -> str | None:
    """Check command substitutions inside a command's words using the `cur_u` and `cur_dir` active at that point."""
    for raw, _ in seg:
        for sub in _extract_cmd_subs(raw):
            if reason := detect_unsafe_rm(sub, cwd=cur_dir, nounset=cur_u, _depth=depth + 1, _seen=seen):
                return reason
    return None


def _check_shell_units(
    units: list[tuple[str, Any]],
    *,
    nounset: bool,
    cur_dir: Path | None,
    inline_scripts: dict[str, str],
    depth: int,
    seen: frozenset[str],
) -> str | None:
    """Walk tokenized shell units tracking subshell-scoped `set -u`, `cd`, and conditional operators."""
    scope: list[tuple[bool, Path | None, bool]] = []
    cur_u, cd_unsafe, prev_op = nounset, False, ""
    for kind, val in units:
        if kind == "OP":
            if val == "(":
                scope.append((cur_u, cur_dir, cd_unsafe))
            elif val == ")" and scope:
                cur_u, cur_dir, cd_unsafe = scope.pop()
            prev_op = val
            continue
        seg, is_cond = _strip_shell_prefixes(val)
        if not seg:
            continue
        if reason := _check_cmd_subs_in_seg(seg, cur_u, cur_dir, depth, seen):
            return reason
        unconditional = not is_cond and prev_op in ("", ";", "\n", "(")
        if (delta := _set_nounset_delta([u for _, u in seg])) is not None:
            if delta is False or unconditional:
                cur_u = delta
        elif seg[0][1] == "cd":
            cur_dir, cd_unsafe = _resolve_cd(seg, cur_dir, cur_u)
        elif reason := (
            _check_rm_segment(seg, cur_u, cur_dir=cur_dir, cd_unsafe=cd_unsafe)
            or _check_find_or_xargs_rm(
                seg, nounset=cur_u, cur_dir=cur_dir, cd_unsafe=cd_unsafe,
                inline_scripts=inline_scripts, depth=depth, seen=seen,
            )
            or _check_shell_invocation(
                _strip_rm_wrappers(seg), nounset=cur_u, cur_dir=cur_dir,
                inline_scripts=inline_scripts, depth=depth, seen=seen,
            )
        ):
            return reason
    return None


def detect_unsafe_rm(
    cmd: str,
    *,
    cwd: str | Path | None = None,
    nounset: bool = False,
    _depth: int = 0,
    _seen: frozenset[str] = frozenset(),
) -> str | None:
    """Return a denial reason if `cmd` runs recursive `rm` on an unguarded variable-built path or root/top-level path.

    On 2026-12-27 a verifier ran `rm -rf $E/srv ...` with `E` empty, expanding to `rm -rf /srv /main /wt /gl` and
    deleting user data under `/srv/data`. This blocks:
      - recursive `rm` on any variable-built path unless unconditional `set -u` (`set -o nounset`) is active and every
        variable in the path is double-quoted with `${VAR:?}` (catching unset, empty, and whitespace-splitting values);
      - recursive `rm` on command-substituted paths (`$(...)` or backticks) or piped via `xargs`;
      - recursive `rm` on root, top-level paths (`/srv`, `/main`, `/tmp`, ...), or shared temp roots (`/tmp/*`, `/var/tmp/*`);
      - the same inside `bash -c`/`sh -c`, `trap`, `eval`, `find -exec`/`-delete`, shell heredocs, `$(...)`, and `/tmp` scripts.
    """
    if not cmd:
        return None
    if _depth >= MAX_RM_CHECK_DEPTH:
        return "Refusing deeply nested shell command (cannot verify recursive rm safety past nesting limit)."
    cur_dir = Path(cwd).resolve() if cwd else None
    stripped, docs = _extract_heredocs(cmd)
    reason, inline_scripts = _heredoc_shell_checks(docs, cur_dir, nounset, _depth, _seen)
    if reason:
        return reason
    return _check_shell_units(
        _tokenize_shell_units(stripped),
        nounset=nounset, cur_dir=cur_dir, inline_scripts=inline_scripts, depth=_depth, seen=_seen,
    )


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


def _rm_guard_reason(cmd: str, cwd: str | Path | None = None, *, check_git_hooks: bool = False) -> str | None:
    return (detect_hook_bypass(cmd) if check_git_hooks else None) or detect_home_delete(cmd) or detect_unsafe_rm(cmd, cwd=cwd)


def handle_agy_pre_tool(payload):
    args = ((payload.get("toolCall") or {}).get("args")) or {}
    reason = _rm_guard_reason(str(args.get("CommandLine") or ""), payload.get("cwd"), check_git_hooks=True)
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
    reason = _rm_guard_reason(cmd, payload.get("cwd"), check_git_hooks=True)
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
