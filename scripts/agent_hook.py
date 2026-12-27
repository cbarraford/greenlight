#!/usr/bin/env python3
"""Deterministic lifecycle hook runner for coding agents (Antigravity, Codex and Claude Code).

Modes:
  --agy-pre-tool     Antigravity PreToolUse (run_command): blocks `--no-verify` / `core.hooksPath` bypasses, and
                     deleting the real ~/.greenlight.
  --agy-post-edit    Antigravity PostToolUse (write_file|edit_file).
  --codex-post-edit  Codex PostToolUse (apply_patch).
  --agy-stop         Antigravity Stop: if tracked edits exist and fast lint/safety fails,
                     asks the agent to fix them before stopping (never loops when continuationActive).
  --claude-pre-bash  Claude Code and Codex PreToolUse (Bash): the same blocks.
  --claude-post-edit Claude Code PostToolUse (Edit|Write): fast lint/safety on the edited file.
  --claude-stop-ask  Claude Code Stop (greenlight's interactive launches, harness.interactive): a turn that ends on a
                     plain-text question is sent back once to ask it with AskUserQuestion, which the app answers. In
                     Full send it's sent back to take its own recommendation and go on.
"""
import argparse
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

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
            target = os.path.realpath(re.sub(r"/+(?:\.?\*+/*)?$", "", path) or "/")
            if any(h == target or fnmatch.fnmatch(h, target) or h.startswith(target.rstrip("/") + "/") for h in homes):
                return ("This would delete the user's real Greenlight folder. GREENLIGHT_HOME points there in every new shell "
                        "(an export from an earlier call is gone). Delete a temp folder by its own path, not by that variable.")
    return None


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


def handle_agy_pre_tool(payload):
    args = ((payload.get("toolCall") or {}).get("args")) or {}
    cmd = str(args.get("CommandLine") or "")
    reason = detect_hook_bypass(cmd) or detect_home_delete(cmd)
    if reason:
        return {"decision": "deny", "reason": reason}
    # Never auto-approve arbitrary commands; defer to permission prompts/cache.
    return {"decision": "ask"}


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
    reason = detect_hook_bypass(cmd) or detect_home_delete(cmd)
    if reason:
        return 2, f"Blocked: {reason}"
    return 0, ""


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


def main(argv=None):
    ap = argparse.ArgumentParser(description="Greenlight coding-agent lifecycle hook runner.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--agy-pre-tool", action="store_true")
    group.add_argument("--agy-post-edit", action="store_true")
    group.add_argument("--codex-post-edit", action="store_true")
    group.add_argument("--agy-stop", action="store_true")
    group.add_argument("--claude-pre-bash", action="store_true")
    group.add_argument("--claude-post-edit", action="store_true")
    group.add_argument("--claude-stop-ask", action="store_true")
    group.add_argument("--relay", choices=sorted(hook_relay.EVENTS))
    args = ap.parse_args(argv)
    if args.relay:
        # Relay hooks never inspect stdin: tool arguments, prompts and transcripts stay with the harness.
        hook_relay.send(args.relay)
        print("{}")  # Codex Stop requires a JSON object even when the hook has no decision.
        return 0
    payload = _read_payload()

    if args.agy_pre_tool:
        print(json.dumps(handle_agy_pre_tool(payload)))
        return 0
    if args.agy_stop:
        print(json.dumps(handle_agy_stop(payload)))
        return 0
    if args.claude_stop_ask:
        print(json.dumps(handle_claude_stop_ask(payload)))
        return 0
    if args.agy_post_edit:
        tool_args = (payload.get("toolCall") or {}).get("args") or {}
        _, msg = _check_edits([tool_args.get("Path")], payload.get("cwd") or ROOT, ROOT)
        # Newer CLIs can surface failures immediately. Never mask a failed edit.
        print(json.dumps({"overwriteResult": "Edit applied. Fix these checks:\n" + msg}
                         if msg and not payload.get("error") else {}))
        return 0
    elif args.codex_post_edit:
        code, msg = handle_codex_post_edit(payload)
    elif args.claude_pre_bash:
        code, msg = handle_claude_pre_bash(payload)
    else:
        code, msg = handle_claude_post_edit(payload)
    if msg:
        print(msg, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
