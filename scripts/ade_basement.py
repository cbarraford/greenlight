"""Native backend (GREENLIGHT_ADE=native; `basement` is its old name): greenlight's own engine, ade.py's contract.

No ADE app at all: worktrees are managed with Worktrunk, terminals are the Greenlight app's own tmux server (`tmux -L greenlight`), and an
agent is a pane whose title Claude sets (braille spinner = working, ✳ = idle). Repos are the main checkouts of every pane's
folder plus the ones listed in ~/.greenlight/repos.json (each worktree this makes adds its repo there). An agent some
other ADE or terminal runs in a worktree (external.py) is listed too, as `external`: working while its terminal prints,
done once it sits at its prompt. Never driven, and never deleted under while it's at work (#195 passive coexistence).
"""
import contextlib
import contextvars
import json
import re
import os
import secrets
import shlex
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property, wraps
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gl import state_io, tmux_screen
import external
import harness
import harnesses
import subscriptions
import last_agent
import osc
import trust
import ade
import ade_common
import bins
import diag
import worktrunk
from ade_common import MENU_ITEM_RE, agy_bg_tasks, bg_shells, codex_setup, draft, prompt_ask, git, git_info, goals, plain, repo_list, screen_line, screen_state
from harnesses.claude import claude_setup, claude_theme_footer

from _gl import paths as _paths
from _gl import repo_config as _repo_config


def _home() -> Path:
    return globals().get("HOME") or _paths.home()


def _repos() -> Path:
    return globals().get("REPOS") or (_home() / "repos.json")


def _briefs() -> Path:
    return globals().get("BRIEFS") or (_home() / "briefs")


def _starts() -> Path:
    return globals().get("STARTS") or (_home() / "work-starts.json")


def _run_starts() -> Path:
    return globals().get("RUN_STARTS") or (_home() / "run-starts.json")


_KIDS_SCOPE: contextvars.ContextVar[dict | None] = contextvars.ContextVar("basement_kids_scope", default=None)


@contextlib.contextmanager
def _kids_scope():
    """Bound process-table lookups (including failures) to one attempt across a scan's workers and live identification."""
    if (existing := _KIDS_SCOPE.get()) is not None:
        yield existing
        return
    box: dict = {"lock": threading.Lock(), "kids": None, "err": None}
    tok = _KIDS_SCOPE.set(box)
    try:
        yield box
    finally:
        _KIDS_SCOPE.reset(tok)


def _scoped_kids(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _kids_scope():
            return fn(*args, **kwargs)
    return wrapped


def _scoped_scan(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with external.snapshot_scope(), _kids_scope():
            return fn(*args, **kwargs)
    return wrapped


def __getattr__(name: str):
    if name == "HOME":
        return _paths.home()
    if name == "REPOS":
        return _paths.state_path("repos.json")
    if name == "BRIEFS":
        return _paths.state_path("briefs")
    if name == "STARTS":
        return _paths.state_path("work-starts.json")
    if name == "RUN_STARTS":
        return _paths.state_path("run-starts.json")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
RUN_IDLE_GRACE_MS = 30_000  # brief done flickers (< 30 s) keep the same run elapsed clock
FRESH_ACTIVITY_MS = 60_000  # ignore stale window_activity older than this when starting a new run
SEP = tmux_screen.SEP
EXTERNAL_BUSY_S = 30  # an outside agent whose terminal printed within this is at work: a spinner redraws every second (Linux
# keeps the time to 8 s). Short, so an idle session's occasional redraw shows as working no longer than this
NAME = "native"
CLAUDE_SESSIONS = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"  # Claude's own record per process: {sessionId, kind, tmux: "session:@w.%p", …}
LAUNCHED_RE = re.compile(r"mc-[0-9a-f]{8}")  # fullmatch: launch()'s own sessions (session_reaper's); a tab you open is mc-<base36>


TMUX_SOCKET = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"


READS = ("list-panes", "capture-pane", "display-message")
_NO_SERVER_MSGS = (
    "no server running",
    "error connecting",
    "server exited unexpectedly",  # a read racing its death
    "no current target",           # last session/pane exited mid-read before server shutdown
    "no sessions",
)
_TARGET_GONE_RE = re.compile(
    r"can't find (?:pane|session|window)\b|session not found\b|no current target\b|no sessions\b",
    re.I,
)


class TargetGone(RuntimeError):
    """Raised when a targeted tmux pane, window, or session closed before a read ran."""


def is_target_gone(exc):
    """True when exc is a tmux read failure for a pane, window, or session that vanished."""
    return isinstance(exc, TargetGone) or bool(_TARGET_GONE_RE.search(str(exc)))


def _is_untargeted_read(args):
    return bool(
        args
        and args[0] in ("list-panes", "display-message")
        and not any(a == "-t" or a.startswith("-t") for a in args[1:])
    )


def tmux_bin():
    return bins.find("tmux") or "tmux"  # config.json's bins.tmux, PATH, then ~/.local/bin and the like


def _tmux_env():
    """Child env for tmux without the caller's own run (tmux_server.RUN_ENV): a server it starts gives its env to every pane."""
    import tmux_server

    return tmux_server.clean_env()


def tmux(*args):
    exe = tmux_bin()
    if args and args[0] == "new-session":
        import tmux_server

        try:
            tmux_server.ensure(TMUX_SOCKET, exe)  # from launchd, out of any app's coalition (the Mac only)
        except tmux_server.Deaf as e:  # new-session would start a second server and orphan the live one
            raise RuntimeError(str(e)) from None
        except Exception:  # noqa: BLE001, S110 - anything else: start it here as before
            pass
    try:
        # -u: in a C locale tmux prints SEP as "_", and every session would be missing
        p = subprocess.run([exe, "-u", "-L", TMUX_SOCKET, *args], capture_output=True, text=True, timeout=20, env=_tmux_env())
    except FileNotFoundError:  # no tmux: nothing of ours runs (a listing goes on); starting an agent can't
        if bins.configured("tmux"):
            raise RuntimeError(f"tmux not found at {exe} (bins.tmux in config.json)") from None
        if args and args[0] in READS:
            return ""
        raise RuntimeError("tmux isn't installed: the native engine runs agents in `tmux -L greenlight`") from None
    except OSError as e:
        detail = f": {e.strerror}" if e.strerror else ""
        raise RuntimeError(f"tmux at {exe} can't run ({type(e).__name__}){detail}: check bins.tmux in config.json") from None
    if p.returncode:
        stderr_l = p.stderr.lower()
        no_server = any(g in stderr_l for g in _NO_SERVER_MSGS)
        if _is_untargeted_read(args) and no_server:
            return ""
        msg = f"tmux {args[0]}: {p.stderr.strip()[:300]}"
        if args and args[0] in READS and (no_server or _TARGET_GONE_RE.search(p.stderr)):
            raise TargetGone(msg)
        raise RuntimeError(msg)
    return p.stdout


_TMUX_FN = tmux
_TMUX_BATCH_MAX = 64
_SCOPED_SCREENS: contextvars.ContextVar[dict[str, list[str]] | None] = contextvars.ContextVar("_gl_tmux_screens", default=None)
_SCOPED_ENVS: contextvars.ContextVar[dict[str, dict[str, str]] | None] = contextvars.ContextVar("_gl_tmux_envs", default=None)


@contextlib.contextmanager
def _tmux_scan_scope(screens=None, envs=None):
    t_scr = _SCOPED_SCREENS.set(screens) if screens is not None else None
    t_env = _SCOPED_ENVS.set(envs) if envs is not None else None
    try:
        yield
    finally:
        if t_env is not None:
            _SCOPED_ENVS.reset(t_env)
        if t_scr is not None:
            _SCOPED_SCREENS.reset(t_scr)


def _parse_tmux_batch(stdout, chunk, prefix, suffix):
    lines = stdout.removesuffix("\n").split("\n") if stdout else []
    out: dict[str, list[str]] = {}
    expected = 0
    cur: int | None = None
    buf: list[str] = []
    last_idx = len(lines) - 1
    for line_idx, line in enumerate(lines):
        if line.startswith(prefix) and line.endswith(suffix):
            tag = line[len(prefix):-len(suffix)]
            if expected < len(chunk) and tag == str(expected):
                if cur is not None:
                    out[chunk[cur]] = buf
                cur, buf = expected, []
                expected += 1
            elif expected == len(chunk) and tag == "END" and line_idx == last_idx:
                if cur is not None:
                    out[chunk[cur]] = buf
                return out
            else:
                return {}
        elif cur is not None:
            buf.append(line)
        else:
            return {}
    return {}


def _tmux_batch_chunk(chunk, make_cmd):
    """Run one tmux command per item in a single `;`-separated invocation -> {item: output_lines}."""
    nonce = secrets.token_hex(8)
    prefix, suffix = f"__GL_BATCH_{nonce}:", "__"
    cmd: list[str] = []
    for idx, item in enumerate(chunk):
        if idx:
            cmd.append(";")
        cmd.extend(("display-message", "-p", f"{prefix}{idx}{suffix}", ";", *make_cmd(item)))
    cmd.extend((";", "display-message", "-p", f"{prefix}END{suffix}"))
    parsed = _parse_tmux_batch(tmux(*cmd), chunk, prefix, suffix)
    if len(parsed) != len(chunk):
        raise RuntimeError("tmux batch output incomplete")
    return parsed


def _parse_session_env(lines):
    env = {line[1:]: "" for line in lines if line.startswith("-")}
    env.update(line.split("=", 1) for line in lines if "=" in line)
    return env


def _parse_sh_quoted(text, start, name):
    """Parse `"..." ; export <name>;` starting after `name=` in `tmux show-environment -s` output."""
    n = len(text)
    if start >= n or text[start] != '"':
        raise ValueError("malformed assignment")
    j = start + 1
    chars: list[str] = []
    while j < n and text[j] != '"':
        if text[j] == "\\" and j + 1 < n:
            nxt = text[j + 1]
            chars.append(nxt if nxt in ('"', "\\", "`", "$") else f"\\{nxt}")
            j += 2
        else:
            chars.append(text[j])
            j += 1
    trailer = f'"; export {name};'
    if not text.startswith(trailer, j):
        raise ValueError("malformed export trailer")
    end = j + len(trailer)
    if end < n and text[end] != "\n":
        raise ValueError("trailing export text")
    return "".join(chars), end


def _parse_sh_session_env(text):
    """Parse `tmux show-environment -s` output into {var: value} (`unset VAR;` -> ""). Raises ValueError on malformed syntax."""
    env: dict[str, str] = {}
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] == "\n":
            i += 1
        if i >= n:
            break
        if text.startswith("unset ", i):
            end = text.find(";", i)
            name = text[i + 6:end] if end >= 0 else ""
            if not name or "\n" in name or "=" in name or (end + 1 < n and text[end + 1] != "\n"):
                raise ValueError("malformed unset")
            env[name] = ""
            i = end + 1
            continue
        eq = text.find("=", i)
        name = text[i:eq] if eq > i else ""
        if not name or "\n" in name:
            raise ValueError("malformed var name")
        env[name], i = _parse_sh_quoted(text, eq + 1, name)
    return env


def _scoped_env(session):
    if tmux is _TMUX_FN and (cached := _SCOPED_ENVS.get()) is not None:
        return cached.get(session)
    return None


def _batch_session_envs(sessions, *, fatal=None):
    if not sessions or tmux is not _TMUX_FN:
        return {}
    unique = list(dict.fromkeys(sessions))
    out: dict[str, dict[str, str]] = {}
    for i in range(0, len(unique), _TMUX_BATCH_MAX):
        chunk = unique[i:i + _TMUX_BATCH_MAX]
        try:
            raw = _tmux_batch_chunk(chunk, lambda s: ("show-environment", "-s", "-t", f"={s}"))
        except subprocess.TimeoutExpired:
            if fatal is not None:
                fatal.update(unique[i:])
            break
        except RuntimeError as exc:
            if any(g in str(exc).lower() for g in _NO_SERVER_MSGS):
                if fatal is not None:
                    fatal.update(unique[i:])
                break
            continue
        for s, lines in raw.items():
            with contextlib.suppress(ValueError):
                out[s] = _parse_sh_session_env("\n".join(lines))
    return out


def _batch_screens(handles):
    if not handles or tmux is not _TMUX_FN or screen is not _SCREEN_FN:
        return {}
    unique = list(dict.fromkeys(handles))
    out: dict[str, list[str]] = {}
    for i in range(0, len(unique), _TMUX_BATCH_MAX):
        chunk = unique[i:i + _TMUX_BATCH_MAX]
        try:
            out.update(_tmux_batch_chunk(chunk, lambda h: ("capture-pane", "-p", "-t", h)))
        except subprocess.TimeoutExpired:
            break
        except RuntimeError as exc:
            if any(g in str(exc).lower() for g in _NO_SERVER_MSGS):
                break
    return out


# A pane tmux is still starting has no current folder yet, or the tmux server's own (it runs as "tmux" until its exec, after
# its chdir): a scan then would miss an agent just launched or revived, so read the folder it was started in. Only then: a
# pane whose screen was written to is running a tmux command of its own, and a dead one (remain-on-exit) is nowhere.
_PANE_UNEXECED = "#{==:#{pane_current_command} #{cursor_x} #{cursor_y} #{alternate_on},tmux 0 0 0}"
_PANE_CWD = (f"#{{?#{{&&:#{{?pane_dead,0,1}},#{{||:#{{?pane_current_path,0,1}},{_PANE_UNEXECED}}}}},"
             "#{pane_start_path},#{pane_current_path}}")


def panes(cmd=False):
    """Every pane: handle (%id), session, folder, title, last activity (s; a redraw counts), cmd: also what runs in it
    (#{pane_current_command}), created: when its session started (s), the one thing a redraw can't move."""
    f = SEP.join(("#{pane_id}", "#{session_name}", _PANE_CWD, "#{pane_title}", "#{window_activity}",
                  "#{pane_current_command}", "#{session_created}", "#{pane_pid}"))
    out = []
    for l in tmux("list-panes", "-a", "-F", f).splitlines():
        parts = l.split(SEP)
        if len(parts) == 5 and not cmd:
            parts.append("")
        if len(parts) == 6:
            parts.append("")
        if len(parts) == 7:
            parts.append("")
        if len(parts) == 8 and not parts[1].startswith("gl-warm-"):
            out.append(dict(zip(("handle", "session", "cwd", "title", "at", "cmd", "created", "pid"), parts)))
    return out


SPIN = re.compile(r"^[^\w\s❯>] ?\S[^(]*…(?: \(\d+[smh]\b|$)")  # Claude's "✶ Skedaddling… (3s · …)" line: inside tmux it doesn't animate its title
_BOX_RULE_RE = re.compile(r"[─━═╭╮╰╯]{3,}")  # Claude's input box horizontal rules (top or bottom)
_WS_RE = re.compile(r"\s+")
_FOOTER_MAX = 10  # max wrapped footer rows beneath Claude's bottom rule (e.g. narrow 40-col panes)
_SCAN_TAIL = 60  # non-blank rows kept so tall multi-line drafts keep their top rule in view
_SPIN_WINDOW = 15  # rows inspected for active spinners / menu items
_MENU_WINDOW = 25  # rows under a Claude picker's highlighted first option: 4 options with 2-row descriptions, its footer
_INTERRUPT_RE = re.compile(r"esc to interrupt|esc interrupt|\(esc to cancel\b|ctrl\+c to (?:interrupt|stop|cancel)", re.I)
_OUTPUT_LEAD_RE = re.compile(r"^[⏺●✻⎿✔]")  # Claude agent response/tool/completion rows at column 0
_SUBAGENT_RE = re.compile(r"^◯\s+\S")  # Claude subagent tray row (e.g. "◯ general-purpose  waiting on 1 shell · …")
_CLAUDE_SPIN_GLYPH_RE = re.compile(r"^[·✢✳✶✻✽∗*⠀-⣿] ?[A-Za-z][A-Za-z -]*…(?:\s|$)")  # real Claude spinner at col 0
_CLAUDE_FOOTER_RE = re.compile(
    r"^(?:--\s*(?:INSERT|NORMAL|VISUAL(?:\s+(?:LINE|BLOCK))?|REPLACE)\s*--"
    r"|(?:⏵\ufe0f?){2}"
    r"|⏸\ufe0f?\s+plan\b"
    r"|\?\s+for\s+shor"
    r"|\[[^\]\n]{2,60}(?:\]\s*(?:[█▓▒░]|[^\w\s]|[^|\n]*\|)|…$)"
    r"|\|\s*(?:[🖥📁✏️🚀]|\+\d+\s+-\d+))"
)


def _is_box_rule(line):
    return bool(_BOX_RULE_RE.fullmatch(_WS_RE.sub("", line)))


def _is_empty_claude_prompt(line):
    if not line.startswith("❯"):
        return False
    rest = line[1:].strip()
    return not rest or bool(ade_common.PLACEHOLDER_RE.match(rest))


def _claude_line(line):
    """Plain text of a Claude screen row with dim ghost text dropped on input lines, preserving a dimmed ❯."""
    cleaned = screen_line(line).rstrip()
    raw = plain(line).rstrip()
    stripped = raw.lstrip()
    if stripped.startswith("❯") and not cleaned.lstrip().startswith("❯"):
        indent = raw[:len(raw) - len(stripped)]
        rest = cleaned.strip()
        return f"{indent}❯ {rest}" if rest else f"{indent}❯"
    return cleaned if cleaned.strip() else ""


def _is_known_footer(line):
    return bool(ade_common.STATUS_BAR_RE.match(line) or _CLAUDE_FOOTER_RE.match(line))


def _is_busy_line(line):
    if _INTERRUPT_RE.search(line):
        return True
    if _is_known_footer(line):
        return False
    return bool(ade_common.BUSY_RE.search(line))


def _is_valid_footer(raw_lines, *, require_known=False):
    if len(raw_lines) > _FOOTER_MAX:
        return False
    for raw in raw_lines:
        s = raw.strip()
        col0 = not raw[:1].isspace()
        if (
            (col0 and (raw.startswith("❯") or _OUTPUT_LEAD_RE.match(s) or ade_common.OUTPUT_RE.match(s) or _CLAUDE_SPIN_GLYPH_RE.match(s)))
            or _is_busy_line(s)
            or _SUBAGENT_RE.match(s)
        ):
            return False
        if require_known and not _is_known_footer(s):
            return False
    return True


def _is_valid_box_interior(raw_lines):
    for raw in raw_lines:
        if raw[:1].isspace():
            continue
        s = raw.strip()
        if (
            raw.startswith("❯")
            or _OUTPUT_LEAD_RE.match(s)
            or ade_common.OUTPUT_RE.match(s)
            or _SUBAGENT_RE.match(s)
            or _is_busy_line(s)
            or SPIN.match(s)
        ):
            return False
    return True


def _claude_prompt_index(raw_lines):
    """Index of Claude's bottom ❯ input box in non-blank raw tail lines, or -1 when absent."""
    for i in range(len(raw_lines) - 1, -1, -1):
        raw = raw_lines[i]
        if raw[:1].isspace() or not raw.startswith("❯"):
            continue
        s = raw.strip()
        if MENU_ITEM_RE.match(s):
            continue
        empty = _is_empty_claude_prompt(s)
        has_top_rule = i > 0 and _is_box_rule(raw_lines[i - 1])
        below = next((j for j in range(i + 1, len(raw_lines)) if _is_box_rule(raw_lines[j])), -1)
        if below >= 0:
            scrolled_draft = i == 0 and below >= 2 and all(x[:1].isspace() for x in raw_lines[1:below])
            if (has_top_rule or empty or scrolled_draft) and _is_valid_box_interior(raw_lines[i + 1:below]) and _is_valid_footer(raw_lines[below + 1:]):
                return i
        elif empty and _is_valid_footer(raw_lines[i + 1:], require_known=True):
            return i
    return -1


def _claude_menu_footer_index(raw_lines):
    """Index of the horizontal rule separating an active menu picker from its footer, or -1."""
    menu = max((i for i, raw in enumerate(raw_lines) if MENU_ITEM_RE.match(raw.strip())), default=-1)
    if menu < 0:
        return -1
    below = next((j for j in range(menu + 1, len(raw_lines)) if _is_box_rule(raw_lines[j])), -1)
    if below < 0:
        return -1
    if _is_valid_box_interior(raw_lines[menu + 1:below]) and _is_valid_footer(raw_lines[below + 1:]):
        return below
    return -1


def _claude_spin_lines(raw_lines):
    """Stripped rows above Claude's bottom composer/menu footer, for spinner matching."""
    cutoff = _claude_prompt_index(raw_lines)
    if cutoff < 0:
        cutoff = _claude_menu_footer_index(raw_lines)
    if cutoff >= 0:
        start = min(max(0, len(raw_lines) - _SPIN_WINDOW), max(0, cutoff - 5))
        above = raw_lines[start:cutoff]
    else:
        above = raw_lines[-_SPIN_WINDOW:]
    return [s for raw in above if not _is_known_footer(s := raw.strip())]


def agent_type(title, cmd=""):
    """Identify a Basement pane's agent (claude, codex, agy, gemini, opencode, pi) from its title glyph or tmux command, else None."""
    return harnesses.identify_agent(title, cmd)


def _claude_shells(lines, live_shells=None):
    """`live_shells()` (the pane's processes) decides when it can read them; None, or no way to look, falls back to the screen clock."""
    return bg_shells(lines, live_shells=live_shells() if live_shells else None)


def _gemini_title_state(title, seen):
    """Gemini CLI encodes Action Required (✋) and Working (✦/⏲) in its pane title."""
    if seen in ("rate_limited", "logged_out"):
        return None
    g = (title or "")[:1]
    if g == "✋":
        return "waiting"
    if g in ("✦", "⏲"):
        return "working"
    return None


def _state(title, tail=None, cmd="", _ask_checked=False, live_shells=None):
    """Return (state, shells) for an agent pane; shells is True when an ended turn still has live background shells/tasks."""
    kind = agent_type(title, cmd)
    if not kind:
        return None, False
    if not _ask_checked and tail and prompt_ask(tail):  # a known permission/trust/approval prompt (ade_common.PROMPTS): stopped on the user
        return "waiting", False
    if kind == "claude":
        g = (title or "")[:1]
        raw_lines = [s for x in (tail or []) if (s := _claude_line(x))][-_SCAN_TAIL:]
        if "⠀" <= g <= "⣿" or (g == "✳" and any(SPIN.match(x) for x in _claude_spin_lines(raw_lines))):
            return "working", False
        if g == "✳":
            picks = any(MENU_ITEM_RE.search(x.strip()) for x in raw_lines[-_MENU_WINDOW:])
            if picks and _claude_prompt_index(raw_lines) < 0:  # its input box shows: a "● 1." in its reply is no picker
                if screen_state(raw_lines, _ask_checked=True)["state"] in ("rate_limited", "logged_out"):
                    return "done", False
                return "waiting", False
            return ("working", True) if _claude_shells(raw_lines, live_shells) else ("done", False)  # an ended turn whose background shells still run
    seen = screen_state(tail or [], _ask_checked=True)["state"]
    if seen == "waiting_for_user":
        return "waiting", False
    if kind == "gemini" and (gst := _gemini_title_state(title, seen)):
        return gst, False
    if seen == "working":
        return "working", False
    if kind == "claude" and seen == "finished" and _claude_shells(tail or [], live_shells):
        return "working", True
    if kind == "claude" and seen == "unsent_draft" and live_shells and live_shells():  # no chip read under a draft: only the processes say
        return "working", True
    if kind == "agy" and seen == "finished" and agy_bg_tasks(tail or []):
        return "working", True
    return "done", False


def state(title, tail=None, cmd="", _ask_checked=False):
    """Agent title/command and screen → Orca's agent state; None when the pane isn't an agent."""
    return _state(title, tail, cmd, _ask_checked)[0]


def screen(handle):
    """Keep the blank row separating Codex's input from its footer. None if the pane vanished before capture."""
    if tmux is _TMUX_FN and (cached := _SCOPED_SCREENS.get()) is not None and handle in cached:
        return list(cached[handle])
    try:
        out = tmux("capture-pane", "-p", "-t", handle)
    except RuntimeError as e:
        if is_target_gone(e):
            return None
        raise
    return out.splitlines()


_SCREEN_FN = screen


def prompt_gone(handle, kind):
    """True when the pane, read twice, shows no prompt that stops kind's agent on you: a read that caught it mid-redraw, or a
    pane that went away, proves nothing."""
    def clear():
        tail = screen(handle)
        return bool(tail) and any(x.strip() for x in tail) and state("✳" if kind == "claude" else "", tail, kind) != "waiting"
    if not clear():
        return False
    time.sleep(0.25)
    return clear()


_STATE_PRIO = {"done": 0, "working": 1, "waiting": 2}
_TITLE_PREFIX = {"codex": "⌬ ", "agy": "◈ "}


def _osc_status_for(session, osc_states, *, cmd="", detected_agent=None):
    """Return (state, app, status_dict) when a non-shell pane session has a fresh, matching OSC 7501 status."""
    if cmd and osc.is_bare_shell(cmd):
        return None, None, None
    rec = (osc_states or {}).get(session)
    st = rec.get("status") if isinstance(rec, dict) else None
    if not isinstance(st, dict):
        return None, None, None
    osc_app = st.get("app")
    if detected_agent and osc_app and osc_app != detected_agent:
        return None, None, None
    mapped = osc.status_to_agent_state(st)
    return mapped, osc_app, st


def _osc_or_screen(osc_st, osc_raw, det_s):
    """The OSC 7501 state over the screen's, but an error report (Codex out of quota) asks nothing the screen doesn't
    show: over a finished screen it's done, and the scan reads which it is (rate_limited, logged_out)."""
    if osc_st == "done" and det_s == "waiting":
        return "waiting"  # a turn can finish on a question
    return "done" if (osc_raw or {}).get("state") == "error" and det_s == "done" else osc_st or det_s


def _pane_states_from(listing, recs, run_before, osc_states, now_ms, status_by_handle=None):
    """Build {session: {state, title, ...}} from a pane listing, reusing precomputed _pane_agent_status results."""
    out: dict[str, dict[str, str]] = {}
    rec_paths = _path_map(recs) if recs else None
    pre = status_by_handle or {}
    for p in listing:
        h = p["handle"]
        if h in pre:
            detected, det_s, _ask, shells, gone = pre[h]
        else:
            owner = _owner_of(p["cwd"], rec_paths) if rec_paths else None
            detected, det_s, _ask, shells, gone = _pane_agent_status(p, owner, recs, now_ms)
        if gone:
            continue
        osc_st, osc_app, osc_raw = _osc_status_for(p.get("session", ""), osc_states, cmd=p.get("cmd", ""), detected_agent=detected)
        kind = detected or osc_app
        s = _osc_or_screen(osc_st, osc_raw, det_s)
        if shells and s == "done":
            s = "working"
        key = f"{p.get('session')}:{p['handle']}"
        if _agy_grace_active(kind, s, key, run_before, now_ms, hard_stop=bool(p.get("_hard_stop")), osc_raw=osc_raw):
            s = "working"
        if not s or (not kind and not osc_st):
            continue
        pref = _TITLE_PREFIX.get(kind or "", "")
        title = p["title"] if not pref or p["title"].startswith(pref) else pref + p["title"]
        entry: dict[str, str] = {"state": s, "title": title}
        if osc_raw:
            if osc_app:
                entry["agent"] = str(osc_app)
            if osc_raw.get("kind"):
                entry["kind"] = str(osc_raw["kind"])
            if osc_raw.get("msg"):
                entry["msg"] = str(osc_raw["msg"])
        prev = out.get(p["session"])
        if prev is None or _STATE_PRIO[s] >= _STATE_PRIO[prev["state"]]:
            out[p["session"]] = entry
    return out


@_scoped_kids
def pane_states(listing=None):
    """Map Basement tmux session -> {state, title, ...} for every agent or OSC 7501 pane on TMUX_SOCKET."""
    recs, now_ms = _load_recs(), int(time.time() * 1000)
    run_before = _load_run_starts()
    osc_states = osc.load_all_states(_home())
    global _KIDS
    if external.TTL == 0:
        external.clear_ps_cache()
        with _KIDS_LOCK:
            _KIDS = _KIDS_INIT
    return _pane_states_from(panes() if listing is None else listing, recs, run_before, osc_states, now_ms)


def saved():
    try:
        got = json.loads(_repos().read_text())
    except (OSError, ValueError):
        return []
    return [r for r in got if isinstance(r, str)] if isinstance(got, list) else []


def _valid_start(v, at_ms=0):
    return type(v) is int and v > 0 and (at_ms <= 0 or v <= at_ms)


def _since(starts, kept, key, s, at_ms):
    """A pane agent's stateStartedAt. tmux knows only its window's last activity, which a working agent moves every second
    (the Agents card's clock fell back to 0:00): a working one keeps the start the last listing saw (starts; kept: this
    listing's). Others take the last activity: a new done or waiting turn must read newer (dash._turn_ended, the page's reply)."""
    if s != "working":
        return at_ms
    v = starts.get(key)
    start = v if _valid_start(v, at_ms) else at_ms
    if start > 0:
        kept[key] = start
    return start


def _load_json_dict(path):
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _load_starts():
    return _load_json_dict(_starts())


def _write_json_0600(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(data))
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _save_json_0600(path, data):
    with contextlib.suppress(OSError):  # a listing never fails over it: the clock just restarts
        _write_json_0600(path, data)


def _save_starts(starts):
    _save_json_0600(_starts(), starts)


def _valid_run_rec(v, now_ms=0):
    if not isinstance(v, dict):
        return False
    st, act, st_name = v.get("start"), v.get("active"), v.get("state")
    if type(st) is not int or type(act) is not int or st <= 0 or act < st:
        return False
    if st_name not in ("working", "waiting", "done"):
        return False
    return now_ms <= 0 or (st <= now_ms + 5_000 and act <= now_ms + 5_000)


def _new_run_start(at_ms, now_ms):
    if type(at_ms) is int and at_ms > 0 and 0 <= now_ms - at_ms <= FRESH_ACTIVITY_MS:
        return at_ms
    return now_ms


def _load_run_starts():
    return _load_json_dict(_run_starts())


def _note_run_start(key, at_ms):
    if not key or type(at_ms) is not int or at_ms <= 0:
        return
    with contextlib.suppress(OSError):
        rs = _run_starts()
        rs.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with ade_common.locked(rs):
            disk = _load_run_starts()
            disk[key] = {"start": at_ms, "active": at_ms, "state": "working"}
            _save_json_0600(_run_starts(), disk)


def _resolve_run_rec(k, disk, before, now_ms):
    d = disk.get(k)
    if _valid_run_rec(d, now_ms):
        return d
    b = before.get(k)
    if _valid_run_rec(b, now_ms) and now_ms - b["active"] < RUN_IDLE_GRACE_MS:
        return b
    return None


def _recent_active_at(key, run_before, now_ms):
    """Last active timestamp (ms) when `key` is still within RUN_IDLE_GRACE_MS, else None."""
    rec = (run_before or {}).get(key)
    if isinstance(rec, dict) and _valid_run_rec(rec, now_ms) and now_ms - rec["active"] < RUN_IDLE_GRACE_MS:
        return rec["active"]
    return None


def _agy_grace_active(kind, s, key, run_before, now_ms, *, hard_stop=False, osc_raw=None):
    """Keep a recently working agy pane in 'working' during RUN_IDLE_GRACE_MS so brief empty `>` frames
    between subagent/tool turns don't flicker to 'done'. Never masks hard stops (rate_limited/logged_out/draft/error)."""
    if kind != "agy" or s != "done" or hard_stop:
        return False
    if (osc_raw or {}).get("state") == "error":
        return False
    return _recent_active_at(key, run_before, now_ms) is not None


def _run_since(before, key, s, at_ms, now_ms):
    if s not in ("working", "waiting"):
        return None
    rec = before.get(key)
    if _valid_run_rec(rec, now_ms) and (rec["state"] in ("working", "waiting") or now_ms - rec["active"] < RUN_IDLE_GRACE_MS):
        return rec["start"]
    return _new_run_start(at_ms, now_ms)


def _sync_run_starts(before, seen, now_ms):
    """Persist per-pane run starts across working/waiting pauses and brief done flickers under a lock."""
    if not seen and not before:
        return
    with contextlib.suppress(OSError):
        rs = _run_starts()
        rs.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with ade_common.locked(rs):
            sync_now = max(now_ms, int(time.time() * 1000))
            disk = _load_run_starts()
            merged: dict[str, dict] = {
                k: v for k, v in disk.items()
                if k not in seen and _valid_run_rec(v, sync_now) and before.get(k) != v
            }
            for k, (s, at_ms, ags) in seen.items():
                rec = _resolve_run_rec(k, disk, before, sync_now)
                if s in ("working", "waiting"):
                    alive = rec is not None and (rec["state"] in ("working", "waiting") or sync_now - rec["active"] < RUN_IDLE_GRACE_MS)
                    start = rec["start"] if alive else _new_run_start(at_ms, sync_now)
                    merged[k] = {"start": start, "active": max(sync_now, start), "state": s}
                    for ag in ags:
                        ag["runStartedAt"] = start
                elif s == "settling":
                    if rec is not None and sync_now - rec["active"] < RUN_IDLE_GRACE_MS:
                        merged[k] = {"start": rec["start"], "active": rec["active"], "state": "done"}
                        for ag in ags:
                            ag["runStartedAt"] = rec["start"]
                elif (
                    (d := disk.get(k)) is not None
                    and _valid_run_rec(d, sync_now)
                    and before.get(k) != d
                    and d["state"] in ("working", "waiting")
                    and d["active"] > now_ms
                ):
                    merged[k] = d
                elif rec is not None and sync_now - rec["active"] < RUN_IDLE_GRACE_MS:
                    merged[k] = {"start": rec["start"], "active": rec["active"], "state": "done"}
            if merged != disk:
                _save_json_0600(_run_starts(), merged)


def _sync_starts(before, working):
    """Reconcile working pane starts against work-starts.json under a lock so concurrent polls never clobber each other."""
    if not working and not before:
        return
    with contextlib.suppress(OSError):  # a listing never fails over it: the clock just restarts
        st = _starts()
        st.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with ade_common.locked(st):
            disk = _load_starts()
            # Preserve entries concurrently added/restarted while this poll was in flight
            merged: dict[str, int] = {
                k: v for k, v in disk.items()
                if k not in working and _valid_start(v) and before.get(k) != v
            }
            for k, (at_ms, ags) in working.items():
                dv = disk.get(k)
                start = dv if _valid_start(dv, at_ms) else at_ms
                if start > 0:
                    merged[k] = start
                for ag in ags:
                    ag["stateStartedAt"] = start
            if merged != disk:
                _save_starts(merged)


def _save_repos(repos):
    state_io.set_aside(_repos(), lambda data: isinstance(data, list) and all(isinstance(r, str) for r in data))
    state_io.write_json_atomic(_repos(), repos, indent=1)


def remember(repo):
    with ade_common.locked(_repos()):
        if repo not in (have := saved()):
            _save_repos([*have, repo])


def forget(repo):
    with ade_common.locked(_repos()):
        if repo in (have := saved()):
            _save_repos([r for r in have if r != repo])


def main_checkout(path):
    """The main checkout of the git repo path is in (absolute), else None: what repos.json holds."""
    p = Path(path).expanduser()
    if not p.is_dir():
        return None
    info = git_info(str(p.resolve()))
    return info["repoId"] or None


def register(path):
    """Add the repo path is in to repos.json (its main checkout); the path stored. RuntimeError when it isn't a git repo."""
    repo = main_checkout(path)
    if not repo:
        raise RuntimeError(f"not a git checkout: {path}")
    remember(repo)
    return repo


def _forge_path(checkout):
    """org/repo from checkout's git remote when checkout exists on disk, else ''."""
    if not Path(checkout).is_dir():
        return ""
    _, url = ade_common.base_remote(checkout, git_fn=git, fallback_other=False)
    pid = (ade_common.project_id(url) or "").removeprefix("git:")
    _, _, fp = pid.partition("/")
    return fp


def _registered_by_forge(have, target, remotes):
    """Read each remote once in this batch. Keep duplicates so ambiguous lookups still fail."""
    cache = remotes if remotes is not None else {}
    missing = [r for r in have if r not in cache]
    cache.update(zip(missing, _map_bounded(_forge_path, missing), strict=True))
    return [r for r in have if cache[r] == target]


def resolve_saved(ref, forge_path=None, *, remotes=None):
    """Match ref (saved path, path inside a checkout, forge path org/repo, or unambiguous folder name) in repos.json."""
    raw = str(ref or "").strip()
    have = saved()
    if not raw or not have:
        return None
    if raw in have:
        return raw
    is_path = raw.startswith(("/", "~", "./", "../")) or raw in (".", "..") or Path(raw).exists()
    if is_path:
        main = main_checkout(raw)
        if main and main in have:
            return main
        expanded = Path(raw).expanduser()
        for cand in (str(expanded.resolve()), str(expanded)):
            if cand in have:
                return cand
        return None
    target_forge = str(forge_path or "").strip() or (raw if "/" in raw else "")
    if target_forge:
        by_forge = _registered_by_forge(have, target_forge, remotes)
        if len(by_forge) == 1:
            return by_forge[0]
        if len(by_forge) > 1:
            raise RuntimeError(f"repo {raw!r} matches {len(by_forge)} registered repos: pass its path")
    if "/" not in raw:
        by_name = [r for r in have if _repo_config.repo_name(r) == raw]
        if len(by_name) == 1:
            return by_name[0]
        if len(by_name) > 1:
            raise RuntimeError(f"repo {raw!r} names {len(by_name)} registered repos: pass its path")
    return None


def unregister(ref, forge_path=None):
    """Remove the registered repo matching ref (path, forge path, or unambiguous folder name) from repos.json."""
    repo = resolve_saved(ref, forge_path=forge_path)
    if not repo:
        raise RuntimeError(f"not registered: {ref}")
    forget(repo)
    return repo


# agy's /swarm workers and subagents, under its data folder: worktrees/<conversation>/swarm-<name>-<hex>, and where older
# versions put them. The conversation id must be there: a checkout you made in that folder under another name is yours
_CONVERSATION = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_AGY_WORKER = rf"/(?:worktrees/{_CONVERSATION}|brain/{_CONVERSATION}/\.system_generated/worktrees)/"
_AGY_WORKER_RE = re.compile(_AGY_WORKER)
_AGENT_WORKTREE_RE = re.compile(rf"/\.claude/worktrees/|/\.gemini/antigravity(?:-cli)?{_AGY_WORKER}")


def agent_worktree(path):
    """A checkout a harness made for one of its own subagents or swarm workers (Claude Code's
    `<repo>/.claude/worktrees/agent-…`, agy's): not a workspace, so no listing has it (board, sidebar, scan, dispatch,
    cleanup). Removing it is the harness's job; the swarm's own workspace stays listed."""
    path += "/"
    if "/worktrees/" not in path:  # most checkouts: a listing asks about every one, so skip the folder lookup below
        return False
    if _AGENT_WORKTREE_RE.search(path):
        return True
    home = str(harness.agy_home())  # AGY_HOME: either path may go through a symlink, so compare the real ones too
    return any(p.startswith(h + "/") and _AGY_WORKER_RE.match(p, len(h))
               for p, h in ((path, home), (os.path.realpath(path) + "/", os.path.realpath(home))))


class _WorktreePaths:
    """Try literal normalized paths first. Resolve symlinks only when a pane needs it."""

    def __init__(self, paths):
        self.paths = [(os.path.normpath(w), w) for w in dict.fromkeys(paths) if w]
        self.normal = tmux_screen.PathOwners(self.paths)

    @cached_property
    def real(self):
        # Match the old order when two aliases point to the same checkout.
        ordered = sorted(self.paths, key=lambda pair: -len(pair[0]))
        return tmux_screen.PathOwners((os.path.realpath(prefix), w) for prefix, w in ordered)


def _path_map(paths):
    return _WorktreePaths(paths)


def _owner_of(cwd, paths):
    """Return the longest worktree path in paths containing cwd, matching normpath first and realpath for symlinks. Linux
    reports an unlinked cwd as "<path> (deleted)": a removed subfolder still belongs to its worktree (as session_reaper's
    _clean_cwd_for_owner reads it); a trashed one belongs to none, never the main checkout above it."""
    cwd = (cwd or "").removesuffix(" (deleted)")
    if not cwd or tmux_screen.is_trashed_cwd(cwd):
        return None
    index = paths if isinstance(paths, _WorktreePaths) else _path_map(paths)
    ncwd = os.path.normpath(cwd)
    if (hit := index.normal.find(ncwd)) is not None:
        return hit
    return index.real.find(os.path.realpath(ncwd))


def _map_bounded(fn, items, max_workers=8):
    """Run fn over items in order, skipping ThreadPoolExecutor overhead for 0-1 items."""
    seq = list(items)
    if len(seq) <= 1:
        return [fn(x) for x in seq]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(seq))) as ex:
        return list(ex.map(fn, seq))


def _repo_worktree_paths(repo):
    return [
        line[9:]
        for line in git(repo, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ") and not agent_worktree(line[9:])
    ]


def _shared_remote_config(repo):
    """Whether every worktree of `repo` sees the same effective Git remote config."""
    if "GIT_CONFIG" in os.environ:
        return False
    keys = git(repo, "config", "--includes", "--name-only", "--list").splitlines()
    if not keys or any(key.startswith("includeif.") and key.endswith(".path") for key in keys):
        return False
    return not ("extensions.worktreeconfig" in keys
                and git(repo, "config", "--local", "--no-includes", "--bool", "extensions.worktreeConfig") != "false")


def _worktree_listing(repo, *, only_main=False):
    """Git already gives branch and checkout identity in one call per repository.

    Only standard local checkouts use this shortcut. Anything ambiguous (bare repos,
    prunable/moved checkouts, crossed pointers, or GIT_DIR overrides) falls back to
    git_info below. Remote/projectId resolution is deferred to _attach_project_ids so
    display listings, terminals(), and scoped scans never touch unrelated repos' remotes.
    When `only_main` is True, only the main checkout's info is populated so scoped scans
    keep O(1) filesystem I/O without validating every sibling's Git pointers.
    """
    raw = git(repo, "worktree", "list", "--porcelain", "-z")
    if not raw.endswith("\0"):  # older Git or a failed read
        return _repo_worktree_paths(repo), {}
    entries = [rec.split("\0") for rec in raw.rstrip("\0").split("\0\0")]
    if not all(fields[0].startswith("worktree ") for fields in entries):
        return _repo_worktree_paths(repo), {}
    paths = [fields[0][9:] for fields in entries]
    visible = [p for p in paths if not agent_worktree(p)]
    main = paths[0]
    if ((main != repo and main != os.path.realpath(repo)) or not os.path.isdir(os.path.join(main, ".git"))
            or any(k in os.environ for k in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"))):
        return visible, {}
    infos = {}
    rname = _repo_config.repo_name(main)
    candidates = ((paths[0], entries[0]),) if only_main else zip(paths, entries, strict=True)
    for path, fields in candidates:
        if agent_worktree(path) or any(f.startswith(("prunable", "bare")) for f in fields):
            continue
        branch = next((f[7:] for f in fields if f.startswith("branch refs/heads/")), "")
        if not branch and "detached" not in fields:
            continue
        if path != main and not _linked_checkout(path, main):
            continue
        infos[path] = {"path": path, "branch": branch, "repoId": main, "repo": rname, "isMainWorktree": path == main}
    return visible, infos


def _display_listing(repo):
    return _worktree_listing(repo)


def _git_pointer(path: Path) -> str:
    """Read one short Git pointer without blocking on a replaced file."""
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            return ""
        raw = fh.read(4097)
    return os.fsdecode(raw.rstrip(b"\r\n")) if len(raw) <= 4096 else ""


def _linked_checkout(path, repo):
    """Require both Git pointers to agree. A moved checkout can have a new occupant, even from the same repo."""
    try:
        marker = Path(path) / ".git"
        line = _git_pointer(marker)
        if not line.startswith("gitdir: "):
            return False
        directory = Path(line[8:])
        if directory.parent != Path(repo) / ".git" / "worktrees" or directory.name == ".." or directory.is_symlink():
            return False
        return _git_pointer(directory / "gitdir") == str(marker)
    except (OSError, ValueError):
        return False


def _display_paths(cwds):
    """Reuse exact checkout matches. A pane below a checkout may belong to a nested, unsaved repo."""
    roots = dict.fromkeys(r for r in saved() if r)
    listings = _map_bounded(_display_listing, roots)
    known = {p for _, infos in listings for p in infos}
    unknown = [cwd for cwd in cwds if cwd not in known]
    extra = dict.fromkeys(repo for _, repo in _map_bounded(ade_common.git_roots, unknown) if repo and repo not in roots)
    listings.extend(_map_bounded(_display_listing, extra))
    paths = list(dict.fromkeys(p for group, _ in listings for p in group))
    return paths, {p: info for _, infos in listings for p, info in infos.items()}


def _pane_cwds(ps):
    return list(dict.fromkeys(p["cwd"] for p in ps if p.get("cwd")))


def _repo_sources(cwds):
    """Full metadata for the project picker, including effective per-worktree remotes."""
    infos = dict(zip(cwds, _map_bounded(git_info, cwds), strict=True))
    roots = dict.fromkeys([*saved(), *(info.get("repoId") for info in infos.values())])
    return [r for r in roots if r], infos


def _scan_repo_paths(cwds):
    """Worktree paths and checkout metadata for scans, deferring remote/projectId lookup until scope is known."""
    roots = dict.fromkeys(r for r in saved() if r)
    listings = _map_bounded(_display_listing, roots)
    known = {p for _, infos in listings for p in infos}
    unknown = [cwd for cwd in cwds if cwd not in known and os.path.realpath(cwd) not in known]
    cwd_infos = dict(zip(unknown, _map_bounded(git_info, unknown), strict=True))
    if cwd_infos:
        seen_roots = set(roots) | {os.path.realpath(r) for r in roots} | {
            info["repoId"] for _, infos in listings for info in infos.values() if info.get("repoId")
        }
        extra = dict.fromkeys(r for info in cwd_infos.values() if (r := info.get("repoId")) and r not in seen_roots)
        if extra:
            listings.extend(_map_bounded(_display_listing, extra))
    paths = list(dict.fromkeys(p for group, _ in listings for p in group))
    infos = {**cwd_infos, **{p: info for _, repo_infos in listings for p, info in repo_infos.items()}}
    return paths, infos


def _attach_project_ids(scan_paths, cwd_infos, shared_cache):
    """Populate projectId once per in-scope repo whose remotes are shared; drop non-shared repos for git_info fallback."""
    by_root: dict[str, list[str]] = {}
    for p in scan_paths:
        info = cwd_infos.get(p)
        if info and "projectId" not in info and (root := info.get("repoId")):
            by_root.setdefault(root, []).append(p)
    if not by_root:
        return

    def _resolve(item):
        root, group = item
        if any(p != root for p in group):
            shared = shared_cache[root] if root in shared_cache else _shared_remote_config(root)
            if not shared:
                return False, group, None
        return True, group, ade_common.project_id(ade_common.base_remote(root, git_fn=git)[1])

    for ok, group, pid in _map_bounded(_resolve, by_root.items()):
        if not ok:
            for p in group:
                cwd_infos.pop(p, None)
        else:
            for p in group:
                cwd_infos[p]["projectId"] = pid


def _collect_repo_paths(ps, *, display=False):
    cwds = _pane_cwds(ps)
    if display:
        return _display_paths(cwds)
    return _scan_repo_paths(cwds)


def _build_worktree_agents(path, mine, status_by_handle, osc_states, ext_list, before, run_before,
                           now_ms, kept, working, seen_runs, gone_handles, *, defer_agy_said=False):
    """Assemble agent dicts for one worktree from precomputed pane statuses and external agents."""
    live_mine, ags = [], []
    for p in mine:
        detected, det_s, ask, shells, gone = status_by_handle[p["handle"]]
        if gone:
            gone_handles.add(p["handle"])
            continue
        live_mine.append(p)
        osc_st, osc_app, osc_raw = _osc_status_for(p.get("session", ""), osc_states, cmd=p.get("cmd", ""), detected_agent=detected)
        # Never promote a bare interactive shell into worktrees()["agents"] via a stale/spoofed OSC 7501 sidecar
        kind = detected or (osc_app if osc_app in ("claude", "codex", "agy", "gemini", "opencode", "pi") else None)
        s = _osc_or_screen(osc_st, osc_raw, det_s)
        if shells and s == "done":
            s = "working"
        if kind and s:
            at_ms = int(p["at"] or 0) * 1000
            key = f"{p.get('session')}:{p['handle']}"
            settling = _agy_grace_active(kind, s, key, run_before, now_ms, hard_stop=bool(p.get("_hard_stop")), osc_raw=osc_raw)
            if settling:
                s = "working"
            recent_active = _recent_active_at(key, run_before, now_ms) if s == "done" else None
            ag = {"state": s, "agentType": kind, "updatedAt": at_ms, "createdAt": int(p.get("created") or 0) * 1000 or None,
                  "stateStartedAt": _since(before, kept, key, s, at_ms),
                  "runStartedAt": _run_since(run_before, key, s, at_ms, now_ms),
                  "handle": p["handle"], "session": p.get("session"), "paneKey": f"basement:{p['handle']}",
                  **({"asking": ask} if ask else {}), **({"shells": True} if shells else {}),
                  **({"shellsChecked": True} if p.get("_shells_checked") else {}),
                  **({"settling": True} if settling else {}),
                  **({"recentActiveAt": recent_active} if recent_active is not None else {})}
            if s == "waiting" and p.get("menu_h"):
                ag["menu_h"] = p["menu_h"]
            if kind in ("claude", "codex") and s in ("waiting", "done"):
                login = _claude_home(p.get("session")) if kind == "claude" else _agent_home(p.get("session"), kind)
                if said := ade_common.agent_said(kind, path, since_ms=ag["createdAt"], login=login):
                    ag["said"] = said[-4000:]
            ags.append(ag)
            seen_runs.setdefault(key, ("settling" if settling else s, at_ms, []))[2].append(ag)
            if s == "working":
                working.setdefault(key, (at_ms, []))[1].append(ag)
    for e in ext_list:
        ext_state = "done" if external.quiet(e, EXTERNAL_BUSY_S) else "working"
        ext_start = e["start"] * 1000 if e.get("start") else None
        ags.append({"state": ext_state, "agentType": e["agent"], "external": True, "pid": e["pid"], "updatedAt": 0,
                    "stateStartedAt": ext_start, "runStartedAt": ext_start if ext_state == "working" else None})
    if not defer_agy_said:
        _attach_agy_said({"path": path, "agents": ags})
    return ags, live_mine


class _WorktreeScan(NamedTuple):
    worktrees: list[dict[str, Any]]
    paths: list[str]
    remaining: list[dict[str, Any]]
    pane_states: dict[str, Any] | None
    scoped_target: str | None
    terminals: list[dict[str, Any]] | None = None


def _can_scope_repo(root, paths, *, shared_cache=None):
    """Whether a repo's worktrees share one effective remote/projectId (safe to scan only [root, target])."""
    if not root or root not in paths:
        return False
    shared = _shared_remote_config(root)
    if shared_cache is not None:
        shared_cache[root] = shared
    return shared


def _git_ceilings() -> set[str]:
    raw = os.environ.get("GIT_CEILING_DIRECTORIES", "")
    out: set[str] = set()
    for entry in raw.split(os.pathsep):
        if entry:
            norm = os.path.normpath(entry)
            out.add(norm)
            out.add(os.path.realpath(norm))
    return out


def _is_git_dir(gitdir: Path) -> bool:
    try:
        return (gitdir / "HEAD").is_file() and ((gitdir / "objects").is_dir() or (gitdir / "commondir").is_file())
    except (OSError, ValueError):
        return False


def _is_git_worktree_root(path: str) -> bool:
    dotgit = Path(path) / ".git"
    try:
        if dotgit.is_dir():
            return _is_git_dir(dotgit)
        line = _git_pointer(dotgit)
    except (OSError, ValueError):
        return False
    if not line.startswith("gitdir:"):
        return False
    raw_target = line[7:].strip()
    if not raw_target:
        return False
    target_dir = Path(raw_target)
    if not target_dir.is_absolute():
        target_dir = Path(path) / target_dir
    return _is_git_dir(target_dir)


def _nearest_existing_dir(path: str, ceilings: set[str] | None = None) -> str:
    cur = os.path.normpath(path)
    while cur and not os.path.isdir(cur):
        parent = os.path.dirname(cur)
        if parent == cur or (ceilings and (parent in ceilings or os.path.realpath(parent) in ceilings)):
            return ""
        cur = parent
    return cur


def _nested_pane_paths(repo_paths, scope, ps, root):
    """Discover unrelated nested git repos inside `scope` (from `saved()` and live panes) so target never hijacks them."""
    pm = _path_map(repo_paths)
    seen_repos: set[str] = {os.path.realpath(root)}
    extra: list[str] = []

    def _add_nested(candidate: str) -> None:
        if not candidate:
            return
        real_repo = os.path.realpath(candidate)
        if real_repo not in seen_repos:
            seen_repos.add(real_repo)
            extra.extend(_repo_worktree_paths(candidate))

    def _strictly_in_scope(path: str) -> str | None:
        owner = _owner_of(path, pm)
        if owner not in scope:
            return None
        if os.path.normpath(path) == os.path.normpath(owner) or os.path.realpath(path) == os.path.realpath(owner):
            return None
        return owner

    for reg in saved():
        if reg and _strictly_in_scope(reg):
            _add_nested(reg)

    checked: set[str] = set()
    for p in ps:
        cwd = (p.get("cwd") or "").removesuffix(" (deleted)")
        if not cwd or cwd in checked:
            continue
        checked.add(cwd)
        owner = _strictly_in_scope(cwd)
        if owner is None:
            continue
        probe = cwd if os.path.isdir(cwd) else _nearest_existing_dir(cwd)
        if not probe or _strictly_in_scope(probe) != owner:
            continue
        _, pane_repo = ade_common.git_roots(probe)
        if pane_repo:
            _add_nested(pane_repo)
    return list(dict.fromkeys([*repo_paths, *extra])) if extra else repo_paths


def _scoped_repo_paths(target, ps, *, shared_cache=None):
    """Resolve a single target worktree without scanning the fleet; None falls back to `_collect_repo_paths`."""
    if isinstance(target, os.PathLike):
        target = os.fspath(target)
    if not isinstance(target, str) or not target or (target != "." and os.sep not in target and not (os.altsep and os.altsep in target)):
        return None
    if not os.path.isdir(target):
        return None
    real_target = os.path.realpath(target)
    info = git_info(real_target)
    root = info.get("repoId")
    if not root:
        return None
    repo_paths, repo_infos = _worktree_listing(root, only_main=True)
    matches = [p for p in repo_paths if os.path.realpath(p) == real_target]
    if len(matches) != 1:
        return None
    path = matches[0]
    shared = _can_scope_repo(root, repo_paths, shared_cache=shared_cache)
    scan_paths = [p for p in repo_paths if p in (root, path)] if shared else repo_paths
    cwd_infos = (
        {**{p: dict(repo_infos[p]) for p in scan_paths if p in repo_infos}, path: {**info, "path": path}}
        if shared
        else {path: {**info, "path": path}}
    )
    paths = _nested_pane_paths(repo_paths, set(scan_paths), ps, root)
    return paths, cwd_infos, scan_paths, path


def _cwd_in_other_worktree(cwd, cache, ceilings):
    """Whether an unowned pane's cwd sits inside another repo's non-agent worktree (0 subprocesses in common case)."""
    clean = (cwd or "").removesuffix(" (deleted)")
    if not clean or tmux_screen.is_trashed_cwd(clean) or agent_worktree(clean):
        return False
    if clean in cache:
        return cache[clean]
    ok = False
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        probe = _nearest_existing_dir(clean)
        if probe:
            top = git(probe, "rev-parse", "--show-toplevel")
            ok = bool(top) and not agent_worktree(top)
    elif ".git" not in Path(clean).parts:
        probe = _nearest_existing_dir(clean, ceilings)
        cur = os.path.realpath(probe) if probe else ""
        if cur and ".git" not in Path(cur).parts:
            while cur:
                if _is_git_worktree_root(cur):
                    ok = not agent_worktree(cur)
                    break
                parent = os.path.dirname(cur)
                if parent == cur or parent in ceilings:
                    break
                cur = parent
    cache[clean] = ok
    return ok


def _partition_panes(ps, pm, scope, clock_keys, *, scoped=False, all_owned_out=None):
    owned: dict[str, list] = {}
    owned_panes: list[tuple[dict, str]] = []
    skipped_keys: set[str] = set()
    other_cache: dict[str, bool] = {}
    ceilings = _git_ceilings() if scoped else set()
    for p in ps:
        owner = _owner_of(p["cwd"], pm)
        if owner is None:
            if scoped:
                key = f"{p.get('session')}:{p['handle']}"
                if key in clock_keys and _cwd_in_other_worktree(p["cwd"], other_cache, ceilings):
                    skipped_keys.add(key)
            continue
        if all_owned_out is not None:
            all_owned_out.append((p, owner))
        if owner in scope:
            owned.setdefault(owner, []).append(p)
            owned_panes.append((p, owner))
        else:
            skipped_keys.add(f"{p.get('session')}:{p['handle']}")
    return owned, owned_panes, skipped_keys


class _LiveScope(NamedTuple):
    panes: list[dict[str, Any]]
    pm: _WorktreePaths
    scope: set[str] | None
    all_panes: list[dict[str, Any]] | None
    revive_before: dict[str, Any] | object | None
    clear_rebuild: bool = False
    pending_token: str | object | None = None


def _attach_live_sessions(
    out,
    start,
    live_scope: _LiveScope,
    recs,
    owned_panes,
    status_by_handle,
):
    """Attach live session IDs/cwds to worktree agent rows via _note_live (scoped merge when `live_scope.scope` is set)."""
    with contextlib.suppress(OSError, subscriptions.ConfigError):  # a config.json mistake: the last record stands until it's fixed
        for p, _ in owned_panes:
            if (status_by_handle[p["handle"]][2] or {}).get("kind") == "update":
                p["updating"] = True
        if live_scope.scope is not None:
            live = _note_live(
                start,
                live_scope.panes,
                live_scope.pm,
                recs,
                scope=live_scope.scope,
                all_panes=live_scope.all_panes,
                revive_before=live_scope.revive_before,
                clear_rebuild=live_scope.clear_rebuild,
                pending_token_before=live_scope.pending_token,
            ) or {}
        elif live_scope.pending_token is not None:
            live = _note_live(start, live_scope.panes, live_scope.pm, recs, pending_token_before=live_scope.pending_token) or {}
        else:
            live = _note_live(start, live_scope.panes, live_scope.pm, recs) or {}
        for row in out:
            for ag in row["agents"]:
                rec = live.get(ag.get("session"), {})
                if rec.get("sid") and rec["harness"] == ag["agentType"]:
                    ag["sessionId"] = rec["sid"]
                    ag["sessionCwd"] = rec["cwd"]


def _target_keys(worktree: str | None) -> set[str] | None:
    if worktree is None:
        return None
    norm_w = os.path.normpath(worktree)
    return {worktree, norm_w, os.path.realpath(norm_w)}


def _fetch_worktree_inputs(paths, cwd_infos, missing_git, owned_panes, all_owned, recs, now_ms):
    scoped_screens: dict[str, list[str]] | None = None
    scoped_envs: dict[str, dict[str, str]] | None = None
    if len(missing_git) + len(owned_panes) == 0:
        ext = external.by_worktree_safe(paths)
        _, env_sessions = _tmux_prefetch_targets(owned_panes, all_owned, recs, now_ms)
        if env_sessions:
            scoped_envs = _batch_session_envs(env_sessions)
        return ext, cwd_infos, {}, scoped_screens, scoped_envs
    with ThreadPoolExecutor(max_workers=8) as ex:
        ext_fut = ex.submit(contextvars.copy_context().run, external.by_worktree_safe, paths)
        git_futs = {p: ex.submit(git_info, p) for p in missing_git}
        screen_handles, env_sessions = _tmux_prefetch_targets(owned_panes, all_owned, recs, now_ms)
        scr_fut = ex.submit(_batch_screens, screen_handles) if screen_handles else None
        env_fut = ex.submit(_batch_session_envs, env_sessions) if env_sessions else None
        if scr_fut is not None:
            scoped_screens = scr_fut.result()
        if env_fut is not None:
            scoped_envs = env_fut.result()
        with _tmux_scan_scope(scoped_screens, scoped_envs):
            pane_futs = {
                p["handle"]: ex.submit(contextvars.copy_context().run, _pane_agent_status, p, owner, recs, now_ms)
                for p, owner in owned_panes
            }
            ext = ext_fut.result()
            infos = cwd_infos | {p: f.result() for p, f in git_futs.items()}
            status_by_handle = {h: f.result() for h, f in pane_futs.items()}
    return ext, infos, status_by_handle, scoped_screens, scoped_envs


def _extend_revive_pm(
    extra_panes: list[dict[str, Any]],
    paths: list[str],
    pm: _WorktreePaths,
) -> _WorktreePaths:
    extra_paths = _extra_revive_paths(extra_panes, paths, pm)
    return pm if extra_paths is paths else _path_map(extra_paths)


def _resolve_live_scope(
    scoped: bool,
    paths: list[str],
    pm: _WorktreePaths,
    scope: set[str],
    live_panes: list[dict[str, Any]],
    remaining: list[dict[str, Any]],
    *,
    server_changed: bool,
    pending: tuple[bool, dict[str, str], str | object | None],
    revive_before: dict[str, Any] | object | None,
) -> _LiveScope:
    """Expand scoped live tracking to rebuild siblings after a server change or while revived siblings are still booting."""
    pending_rebuild, pending_sessions, pending_token = pending
    if not scoped:
        return _LiveScope(remaining, pm, None, None, None, True, pending_token)
    if server_changed or pending_rebuild:
        live_pm = _extend_revive_pm(remaining, paths, pm)
        return _LiveScope(remaining, live_pm, scope, remaining, revive_before, True, pending_token)
    if pending_sessions:
        have = {p["handle"] for p in live_panes}
        pending_panes = [p for p in remaining if p.get("session") in pending_sessions and p["handle"] not in have]
        if pending_panes:
            live_pm = _extend_revive_pm(pending_panes, paths, pm)
            return _LiveScope([*live_panes, *pending_panes], live_pm, scope, remaining, revive_before, False, pending_token)
    return _LiveScope(live_panes, pm, scope, remaining, revive_before, False, pending_token)


def _worktrees(target=None, *, display=False, with_pane_states=False, with_terminals=False):
    import importers  # here: importers imports this module
    importers.first_run()  # the first listing on this install brings the other ADEs' repos and goals in (and retries a
    # source that wasn't up, a few times); a no-op after that
    want_scoped = target is not None and not display
    prev_server, prev_agents = _read_revive_snapshot() if want_scoped else (None, None)
    try:
        start = revive()  # first: an agent a dead server took is back before this scan decides anything
    except OSError:  # a read-only or full GREENLIGHT_HOME: a listing never fails over it
        start = None
    before, run_before = _load_starts(), _load_run_starts()
    pending = _load_revive_pending(start) if start is not None else (False, {}, None)
    if want_scoped:
        if start is None:
            revive_before: dict[str, Any] | object | None = None
        elif prev_server == start:
            revive_before = prev_agents
        else:
            revive_before = _load_revive_agents(start)
    else:
        revive_before = None
    ps, g = panes(), goals()
    shared_cache: dict[str, bool] = {}
    scoped_res = _scoped_repo_paths(target, ps, shared_cache=shared_cache) if want_scoped else None
    if scoped_res is not None:
        paths, cwd_infos, scan_paths, scoped_target = scoped_res
    else:
        paths, cwd_infos = _collect_repo_paths(ps, display=display)
        scan_paths = paths
        scoped_target = None
    if not display:
        _attach_project_ids(scan_paths, cwd_infos, shared_cache)
    scoped = scoped_target is not None
    scope = set(scan_paths)
    pm = _path_map(paths)
    all_owned: list[tuple[dict, str]] = []
    owned, owned_panes, skipped_keys = _partition_panes(
        ps, pm, scope, set(before) | set(run_before), scoped=scoped, all_owned_out=all_owned,
    )
    if skipped_keys:
        # The clock sync treats unobserved panes as gone. Preserve only the live siblings we skipped.
        before = {k: v for k, v in before.items() if k not in skipped_keys}
        run_before = {k: v for k, v in run_before.items() if k not in skipped_keys}
    global _KIDS
    if external.TTL == 0:
        external.clear_ps_cache()
        with _KIDS_LOCK:
            _KIDS = _KIDS_INIT
    recs, now_ms = _load_recs(), int(time.time() * 1000)
    osc_states = osc.load_all_states(_home())
    missing_git = [p for p in scan_paths if p not in cwd_infos]
    with external.snapshot_scope(), _kids_scope():
        ext, infos, status_by_handle, scoped_screens, scoped_envs = _fetch_worktree_inputs(
            paths, cwd_infos, missing_git, owned_panes, all_owned, recs, now_ms,
        )
        kept: dict = {}
        working: dict = {}
        seen_runs: dict = {}
        gone_handles: set = set()
        out = []
        with _tmux_scan_scope(scoped_screens, scoped_envs):
            for path in scan_paths:
                ags, live_mine = _build_worktree_agents(
                    path, owned.get(path, []), status_by_handle, osc_states, ext.get(path, []),
                    before, run_before, now_ms, kept, working, seen_runs, gone_handles, defer_agy_said=True,
                )
                out.append({**infos[path], "id": path, "worktreeId": path, "displayName": _repo_config.repo_name(path), "comment": g.get(path, ""),
                            "isPinned": False, "linkedGitLabMR": None, "agents": ags,
                            "lastOutputAt": max((int(p["at"] or 0) * 1000 for p in live_mine), default=None)})
            _sync_starts(before, working)
            _sync_run_starts(run_before, seen_runs, now_ms)
            remaining = [p for p in ps if p["handle"] not in gone_handles]
            live_panes = [p for p, _ in owned_panes if p["handle"] not in gone_handles] if scoped else remaining
            server_changed = start is not None and prev_server is not _REVIVE_UNAVAILABLE and prev_server != start
            live_scope = _resolve_live_scope(
                scoped, paths, pm, scope, live_panes, remaining,
                server_changed=server_changed, pending=pending, revive_before=revive_before,
            )
            _attach_live_sessions(out, start, live_scope, recs, owned_panes, status_by_handle)
            for row in out:
                _attach_agy_said(row)
                _attach_own_said(row)
            pstates = _pane_states_from(remaining, recs, run_before, osc_states, now_ms, status_by_handle) if with_pane_states else None
            terms = _terminals_from(remaining, pm, recs, now_ms, target_keys=_target_keys(scoped_target)) if with_terminals else None
            return _WorktreeScan(out, paths, remaining, pstates, scoped_target, terms)


def _attach_agy_said(row):
    """Populate `said` for waiting/done agy panes using per-pane session attribution so a sibling pane
    never inherits an active pane's transcript summary."""
    path = row.get("path")
    ags = row.get("agents") or []
    agy_ags = [a for a in ags if a.get("agentType") == "agy" and not a.get("external")]
    if not path or not agy_ags:
        return
    all_sids = {a["sessionId"] for a in agy_ags if a.get("sessionId")}
    for ag in agy_ags:
        if ag.get("state") not in ("waiting", "done"):
            continue
        sid = ag.get("sessionId")
        if sid:
            said = ade_common.agent_said("agy", path, since_ms=ag.get("createdAt"), session_id=sid)
        elif any(other is not ag and other.get("state") in ("working", "waiting") and not other.get("sessionId") for other in agy_ags):
            continue
        else:
            said = ade_common.agent_said("agy", path, since_ms=ag.get("createdAt"), exclude_sids=all_sids)
        if said:
            ag["said"] = said[-4000:]


def _attach_own_said(row):
    """Two agents of one kind in a worktree: `said` came from the newest transcript there, so give each its own session's."""
    ags = row.get("agents") or []
    for ag in ags:
        kind = ag.get("agentType")
        if (kind not in ("claude", "codex") or ag.get("external") or ag.get("state") not in ("waiting", "done")
                or sum(a.get("agentType") == kind for a in ags) < 2 or not (sid := ade_common.own_session(ag, ags))):
            continue
        ag.pop("said", None)
        login = _agent_home(ag.get("session"), kind)
        if said := ade_common.agent_said(kind, row["path"], since_ms=ag.get("createdAt"), login=login, session_id=sid):
            ag["said"] = said[-4000:]


def worktrees():
    return _worktrees()[0]


_WORKTREES_FN = worktrees


def worktree_paths(path=None):
    """Fast worktree path list (git worktree list only — no tmux/pane/external/revive scan)."""
    roots: list[str] = list(dict.fromkeys(r for r in saved() if r))
    if path:
        _, repo = ade_common.git_roots(path)
        if repo and repo not in roots:
            roots.append(repo)
    groups = _map_bounded(_repo_worktree_paths, roots)
    paths = list(dict.fromkeys(p for group in groups for p in group))
    if path and path not in paths:
        paths.append(path)
    return paths


def display_listing():
    """Dashboard inputs from the same observation. Actions still use the full worktree contract."""
    scan = _worktrees(display=True, with_pane_states=True)
    return {"worktrees": scan.worktrees, "panes": scan.remaining, "pane_states": scan.pane_states}


def scan_listing():
    """Full scan inputs from one observation: live worktrees and their terminals."""
    scan = _worktrees(with_terminals=True)
    return {"worktrees": scan.worktrees, "terminals": scan.terminals or []}


def scan_worktrees(target):
    """Scan one worktree and its main checkout, scoping repo discovery and terminals to target when matched."""
    scan = _worktrees(target, with_terminals=True)
    return scan.worktrees, scan.terminals or []


@_scoped_scan
def show(worktree_id):
    """Targeted live refresh for a single native worktree, avoiding a fleet-wide worktrees() scan."""
    if not worktree_id:
        return None
    info = git_info(worktree_id)
    repo_id = info.get("repoId")
    if not repo_id:
        return None
    repo_paths = _repo_worktree_paths(repo_id)
    norm_id = os.path.normpath(worktree_id)
    real_id = os.path.realpath(norm_id)
    target = next((p for p in repo_paths if p == worktree_id or os.path.normpath(p) == norm_id or os.path.realpath(p) == real_id), None)
    if target is None:
        return None
    ps, g = panes(), goals()
    pm = _path_map(repo_paths)
    mine = [p for p in ps if _owner_of(p["cwd"], pm) == target]
    global _KIDS
    if external.TTL == 0:
        external.clear_ps_cache()
        with _KIDS_LOCK:
            _KIDS = _KIDS_INIT
    recs, now_ms = _load_recs(), int(time.time() * 1000)
    osc_states = osc.load_all_states(_home())
    before, run_before = _load_starts(), _load_run_starts()
    if mine:
        with ThreadPoolExecutor(max_workers=min(8, len(mine) + 1)) as ex:
            ext_fut = ex.submit(contextvars.copy_context().run, external.by_worktree_safe, repo_paths)
            pane_futs = {
                p["handle"]: ex.submit(contextvars.copy_context().run, _pane_agent_status, p, target, recs, now_ms)
                for p in mine
            }
            ext = ext_fut.result()
            status_by_handle = {h: f.result() for h, f in pane_futs.items()}
    else:
        ext, status_by_handle = external.by_worktree_safe(repo_paths), {}
    kept: dict = {}
    working: dict = {}
    seen_runs: dict = {}
    gone_handles: set = set()
    ags, live_mine = _build_worktree_agents(
        target, mine, status_by_handle, osc_states, ext.get(target.rstrip("/"), []),
        before, run_before, now_ms, kept, working, seen_runs, gone_handles, defer_agy_said=True,
    )
    row = {**info, "path": target, "id": target, "worktreeId": target, "displayName": Path(target).name, "comment": g.get(target, ""),
           "isPinned": False, "linkedGitLabMR": None, "agents": ags,
           "lastOutputAt": max((int(p["at"] or 0) * 1000 for p in live_mine), default=None)}
    if len(ags) > 1 or any(a.get("agentType") == "agy" and not a.get("external") for a in ags):
        with contextlib.suppress(OSError, subscriptions.ConfigError):
            live = _live(live_mine, pm, recs) or {}
            for ag in ags:
                rec = live.get(ag.get("session"), {})
                if rec.get("sid") and rec["harness"] == ag["agentType"]:
                    ag["sessionId"] = rec["sid"]
                    ag["sessionCwd"] = rec["cwd"]
        _attach_agy_said(row)
        _attach_own_said(row)
    return row


def read(handle, limit, *, join=False):
    flags = ["-J"] if join else []  # Preserve soft-wrapped words for display, keep physical rows for prompt detection.
    capture = ("capture-pane", "-p", "-e", *flags, "-t", handle, "-S", f"-{int(limit)}")
    lines = tmux(*capture).splitlines()
    trimmed = False
    if not join and any(plain(x).strip().startswith("Welcome to Codex,") for x in lines):
        # one tmux sequence: nothing is typed or resized between the rows and the height
        *lines, height = tmux(*capture, ";", "display-message", "-p", "-t", handle, "#{pane_height}").splitlines()
        if codex_setup(shown := lines[-int(height):]):  # its menu has the whole screen: what's above is from before Codex started
            lines, trimmed = shown, True
    if not join and not trimmed and claude_theme_footer(lines) and not claude_setup(lines):
        # On alternate screen (e.g. tput smcup), -S -60 prepends primary scrollback that may hold earlier prompts.
        *lines, meta = tmux(*capture, ";", "display-message", "-p", "-t", handle, "#{alternate_on}:#{pane_height}").splitlines()
        alt, _, height = meta.partition(":")
        if alt == "1" and height.isdigit() and int(height) > 0 and claude_setup(shown := lines[-int(height):]):
            lines = shown
    return {"terminal": {"handle": handle, "tail": [screen_line(x) for x in lines], "draft": draft([plain(x, ghost=False) for x in lines], capture=lines)}}


def _leave_copy_mode(handle):
    # copy-mode's keys would eat the Enter or a menu pick: a selection the Basement keeps after a drag, or a wheel into the history.
    # One server-side `if`, so a pane that leaves copy-mode meanwhile can't fail the cancel; its command names the pane (%N), as a
    # command `if -t` runs goes to the server's current pane, another agent's
    pid = tmux("display-message", "-p", "-t", handle, "#{pane_id}").strip()
    if re.fullmatch(r"%\d+", pid):
        tmux("if", "-F", "-t", pid, "#{||:#{==:#{pane_mode},copy-mode},#{==:#{pane_mode},view-mode}}", f"send -X -t {pid} cancel")


def _typed(text):
    """`text` as a tmux argument: a `;` at an argument's end separates commands, so tmux drops it and runs what follows."""
    return text[:-1] + "\\;" if text.endswith(";") else text


def send_keys(handle, keys):
    _leave_copy_mode(handle)
    tmux("send-keys", "-t", handle, "--", *map(_typed, keys))


def send(handle, text, enter):
    if not text and not enter:
        return
    _leave_copy_mode(handle)
    if not enter:  # a menu pick
        tmux("send-keys", "-t", handle, "-l", "--", _typed(text))
        return
    if text:  # a bracketed paste keeps a multi-line brief one message; then Enter submits it
        buf, exe = f"gl-{secrets.token_hex(4)}", tmux_bin()
        try:
            try:
                subprocess.run([exe, "-L", TMUX_SOCKET, "load-buffer", "-b", buf, "-"],
                               input=text, capture_output=True, text=True, timeout=20, check=True)
            except FileNotFoundError:
                msg = (f"tmux not found at {exe} (bins.tmux in config.json)" if bins.configured("tmux")
                       else "tmux isn't installed: the native engine runs agents in `tmux -L greenlight`")
                raise RuntimeError(msg) from None
            except OSError as e:
                detail = f": {e.strerror}" if e.strerror else ""
                raise RuntimeError(f"tmux at {exe} can't run ({type(e).__name__}){detail}: check bins.tmux in config.json") from None
            tmux("paste-buffer", "-p", "-d", "-b", buf, "-t", handle)
        finally:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run([exe, "-L", TMUX_SOCKET, "delete-buffer", "-b", buf], capture_output=True, timeout=10)
        time.sleep(0.2)
    tmux("send-keys", "-t", handle, "Enter")


def _load_recs():
    try:
        raw = last_agent.load()
    except OSError:
        return {}
    out = {}
    for p, rec in raw.items():
        np = os.path.normpath(p)
        out[np] = rec
        rp = os.path.realpath(np)
        if rp != np:
            out.setdefault(rp, rec)
    return out


def _pane_rec(p, owner=None, recs=None):
    if not owner or not recs:
        return None
    norm = os.path.normpath(owner)
    raw = recs.get(norm) or recs.get(os.path.realpath(norm))
    return raw if isinstance(raw, dict) and raw.get("session") == p.get("session") else None


def _is_fresh_rec(rec, now_ms):
    return bool(rec and now_ms is not None and rec.get("used") and 0 <= now_ms - rec["used"] < 15_000)


def _pane_child_agent(p, rec=None):
    """Detect a live agent child under pane_pid when tmux's pane_current_command momentarily flickers away (e.g. agy)."""
    pid_s = str(p.get("pid") or "")
    if not pid_s.isdigit():
        return None
    title_low = (p.get("title") or "").strip().lower()
    if rec is None and not (title_low in ("agy", "antigravity") or title_low.startswith(("agy ", "agy\t", "antigravity "))):
        return None
    try:
        kids = _kids()
    except (OSError, subprocess.SubprocessError):
        return None
    seen: set[int] = set()
    stack = [int(pid_s)]
    while stack:
        cur = stack.pop()
        for cpid, _et, args in kids.get(cur, ()):
            if cpid in seen:
                continue
            seen.add(cpid)
            exe = args.split(None, 1)[0] if args else ""
            if kind := agent_type("", exe):
                return kind
            if len(seen) < 16:
                stack.append(cpid)
    return None


def _pane_rec_kind(p, rec, now_ms=None):
    if rec is not None and (last_agent.cmd(p) in last_agent.CMDS.get(rec["harness"], ()) or _is_fresh_rec(rec, now_ms)):
        return rec["harness"]
    return None


def _pane_kind(p, owner=None, recs=None, now_ms=None):
    """Identify a Basement pane's harness without capturing its screen (handles wrapped and freshly launched panes)."""
    if kind := agent_type(p["title"], p.get("cmd", "")):
        return kind
    rec = _pane_rec(p, owner, recs)
    return _pane_rec_kind(p, rec, now_ms) or _pane_child_agent(p, rec)


def _classify_pane(p, owner=None, recs=None, now_ms=None):
    """Return (kind, rec, fresh_rec, starting_rec, needs_tail) for a Basement tmux pane."""
    title, cmd = p["title"], p.get("cmd", "")
    direct = agent_type(title, cmd)
    rec = _pane_rec(p, owner, recs)
    fresh_rec = _is_fresh_rec(rec, now_ms)
    child = None if direct else _pane_child_agent(p, rec)
    kind = direct or child or _pane_rec_kind(p, rec, now_ms)
    if not kind:
        return None, rec, fresh_rec, False, False
    starting_rec = not direct and not child and rec is not None and last_agent.cmd(p) not in last_agent.CMDS.get(rec["harness"], ())
    needs_tail = not starting_rec and (kind != "claude" or not ("⠀" <= title[:1] <= "⣿"))
    return kind, rec, fresh_rec, starting_rec, needs_tail


def _pane_agent_status(p, owner=None, recs=None, now_ms=None):
    """Identify (kind, state, prompt, shells, gone) for a Basement tmux pane; gone is True when the pane closed mid-read."""
    title = p["title"]
    kind, rec, fresh_rec, starting_rec, needs_tail = _classify_pane(p, owner, recs, now_ms)
    if not kind:
        return None, None, None, False, False
    if starting_rec:
        return kind, "working", None, False, False
    tail = screen(p["handle"]) if needs_tail else None
    if needs_tail and tail is None:
        return None, None, None, False, True
    # tmux timestamps have one-second precision. The options can change while the agent stays waiting.
    rows = [line for line in tail or [] if line.strip()]
    options = (m.groups() for line in rows[-_MENU_WINDOW:] if (m := ade_common.OPTION_RE.match(line)))
    p["menu_h"] = ade_common.said_hash("\n".join(f"{k}. {v}" for k, v in options))
    if ask := prompt_ask(tail or []):  # the pane's own agent names it: Gemini 0.72's trust question is word for word Claude's
        return kind, "waiting", {**ask, "agent": kind}, False, False
    p.pop("_shells_checked", None)

    def _check_live():
        live = _live_shells(p["handle"], p.get("pid"))
        if live is not None:
            p["_shells_checked"] = True
        return live

    s, shells = _state(title, tail, kind, _ask_checked=True, live_shells=_check_live if kind == "claude" else None)
    hard_stop = False
    if s == "done" and (kind == "agy" or (fresh_rec and rec is not None)):
        seen_st = screen_state(tail or [], _ask_checked=True)["state"]
        hard_stop = seen_st in ("rate_limited", "logged_out", "unsent_draft")
        if kind == "agy" and hard_stop:
            p["_hard_stop"] = True
        if (fresh_rec and rec is not None and last_agent.cmd(p) in last_agent.CMDS.get(rec["harness"], ())
                and seen_st not in ("rate_limited", "logged_out")):
            s = "working"
    if s == "done" and kind == "claude" and not p.get("_shells_checked") and _check_live():  # a usage limit or a logged-out error on screen hid them from _state
        s, shells = "working", True
    if kind == "claude" and s == "waiting" and owner:  # an AskUserQuestion picker: its question, from the transcript
        return kind, s, ade_common.claude_ask(owner, tail or [], _claude_home(p.get("session"))), False, False
    return kind, s, None, shells, False


def _pane_agent(p, owner=None, recs=None, now_ms=None):
    """Identify (kind, state, prompt, shells) for a Basement tmux pane, falling back to last_agent for starting or wrapped
    harnesses; prompt: the known prompt it's stopped on (ade_common.prompt_ask), else None; shells: its turn ended and
    only its own background shells keep it working (quiet, so cleanup's busy-terminal check misses it)."""
    return _pane_agent_status(p, owner, recs, now_ms)[:4]


_PANE_AGENT_STATUS_FN = _pane_agent_status


def _needs_session_env(session, kind):
    if kind not in subscriptions.DIRECTORY:
        return False
    if LAUNCHED_RE.fullmatch(session):
        return True
    with contextlib.suppress(subscriptions.ConfigError):
        return len(subscriptions.directories(kind)) >= 2
    return False


def _tmux_prefetch_targets(owned_panes, all_owned, recs, now_ms):
    if tmux is not _TMUX_FN:
        return [], []
    can_batch_screens = _pane_agent_status is _PANE_AGENT_STATUS_FN and screen is _SCREEN_FN
    handles: list[str] = []
    classified: dict[str, str | None] = {}
    if can_batch_screens:
        for p, owner in owned_panes:
            kind, _, _, _, needs_tail = _classify_pane(p, owner, recs, now_ms)
            classified[p["handle"]] = kind
            if needs_tail:
                handles.append(p["handle"])
    sessions: list[str] = []
    for p, owner in all_owned:
        s = p.get("session") or ""
        if not last_agent.SESSION_RE.fullmatch(s):
            continue
        handle = p["handle"]
        kind = classified[handle] if handle in classified else _pane_kind(p, owner, recs, now_ms)
        if kind and _needs_session_env(s, kind):
            sessions.append(s)
    return handles, list(dict.fromkeys(sessions))


_SNAPSHOT_SHELL = "/shell-snapshots/snapshot-"  # Claude runs each Bash call as `zsh -c source ~/.claude/shell-snapshots/snapshot-… && eval '…'`


_KIDS_INIT: tuple[float, dict[int, list[tuple[int, str, str]]]] = (0.0, {})
_KIDS: tuple[float, dict[int, list[tuple[int, str, str]]]] = _KIDS_INIT
_KIDS_LOCK = threading.Lock()


def _read_kids(fresh=False):
    global _KIDS
    with _KIDS_LOCK:
        forced = fresh or external.TTL == 0 or (_KIDS is not _KIDS_INIT and _KIDS[0] == 0.0)
        if forced or _KIDS is _KIDS_INIT or time.monotonic() - _KIDS[0] > 2:
            kids = external.ps_kids(fresh=forced)
            _KIDS = (time.monotonic(), kids)
        return _KIDS[1]


def _kids(fresh=False):
    """pid -> [(child pid, etime, args)], sharing external's short-TTL ps snapshot so external._proc_mac and _kids
    never run duplicate `ps -axww` scans in the same second."""
    scope = None if fresh else _KIDS_SCOPE.get()
    if scope is not None:
        with scope["lock"]:
            if scope["err"] is not None:
                raise external.replay_ps_error(scope["err"])
            if scope["kids"] is not None:
                return scope["kids"]
            try:
                kids = _read_kids(fresh=False)
            except (OSError, subprocess.SubprocessError) as exc:
                scope["err"] = exc
                raise
            scope["kids"] = kids
            return kids
    return _read_kids(fresh=fresh)


def _live_shells(handle, pid=None):
    """Whether the pane's processes include a Claude Bash call's shell started under BG_SHELLS_MAX_H ago:
    True/False when the pane's process tree was read (they decide over the screen), or None when it could not be read
    (caller falls back to the screen clock)."""
    try:
        raw_pid = str(pid).strip() if pid is not None and str(pid).strip() else tmux("display-message", "-p", "-t", handle, "#{pane_pid}").strip()
        root, kids = int(raw_pid), _kids()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None
    if root <= 1 or not kids:
        return None
    todo, seen = [root], set()
    while todo:
        for child, up, args in kids.get(todo.pop(), []):
            if child in seen:
                continue
            seen.add(child)
            if _SNAPSHOT_SHELL in args and (external.etime_secs(up) or 0) < ade_common.BG_SHELLS_MAX_H * 3600:
                return True
            todo.append(child)
    return False


def outside(path, paths=None, idle_ok=False):
    """The agent another ADE or terminal runs in path (or a worktree nested in it), else None; a failed check says so.
    cleanup.outside_agent's answer, against every worktree (paths, else listed now). idle_ok (a removal): one quiet
    for cleanup's ACTIVE_MINUTES doesn't count."""
    import cleanup  # here: cleanup imports greenlight, which imports ade and so this module
    return cleanup.outside_agent(path, fresh=True, paths=[w["path"] for w in worktrees()] if paths is None else paths,
                                 quiet=cleanup.ACTIVE_MINUTES * 60 if idle_ok else None)


TRUST_STATUS = "sent, waiting on a trust prompt"
TRUST_WAIT = 4.0  # seconds to poll a newly launched pane when session trust args were not passed
TRUST_POLL = 0.15
_TRUST_AGENTS = frozenset(agent for agent, kind, _ in ade_common.PROMPTS if kind == "trust")


def _wait_trust_prompt(handle, agent, path):
    """After launching an agent, briefly check its pane for a folder-trust prompt so callers report it instead of ok."""
    canon = harness.canonical(agent)
    wait = TRUST_WAIT if canon in _TRUST_AGENTS and not harness.trust(canon, path) else 0.0
    step = max(0.01, float(TRUST_POLL))
    deadline = time.monotonic() + wait
    while True:
        try:
            lines = screen(handle)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None
        if lines is None:
            return None
        if ask := prompt_ask(lines):
            return {**ask, "agent": canon} if ask.get("kind") == "trust" else None
        if any(x.strip() for x in lines):  # blank until the agent draws its first screen
            seen = screen_state(lines, _ask_checked=True)["state"]
            if seen in ("working", "waiting_for_user", "logged_out", "rate_limited") or any(ade_common._empty_prompt(x) for x in lines):
                return None
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        time.sleep(min(step, rem))


def surface_trust_prompt(path, agent, ask, *, session=None, name=None, wid=None):
    """Surface a post-dispatch trust prompt at once on the board (live stream + board cache) and as a notification."""
    ws_id = wid or path
    try:
        import greenlight  # noqa: PLC0415 - avoids circular import at module load

        (greenlight.STATE / "dash" / "board-agents.json").unlink(missing_ok=True)
        names = greenlight.scanned_names()
        ws_label = name or names.get(ws_id) or Path(path).name
        key = f"@trust:{ws_id}"
        if key not in greenlight.pinged():
            text = (f"{ws_label}: {ask['text']}." if ask.get("text") in ade_common.SETUP_TEXTS
                    else f"{ws_label}: {agent} is waiting on a trust prompt — open its terminal to confirm or decline.")
            ws_arg = [ws_id] if ws_id in names else [ws_label]
            greenlight.ping(text, key=key, ws=ws_arg, kind="trust-prompt", ask=True, dedupe=False)  # a new prompt: banner again (#638)
    except Exception as e:  # noqa: BLE001 - surfacing never breaks launch()
        diag.event("trust_surface", op="ping", **diag.failure(e))
    if session and path:
        try:
            import hook_relay  # noqa: PLC0415

            hook_relay.poke(path, session, "start")
        except Exception as e:  # noqa: BLE001 - surfacing never breaks launch()
            diag.event("trust_surface", op="poke", **diag.failure(e))


_LAUNCH_GRACE_SECS = 60


def _launch_lock():
    """Single exclusive lock serializing launch's live-agent check and tmux spawn without leaking per-worktree lock files."""
    return ade_common.locked(_home() / "locks" / "launch")


def _session_launched(session):
    """True while a Greenlight-launched tmux session's agent command is still running (cleared on exit to fallback shell)."""
    if not session:
        return False
    try:
        out = tmux("show-environment", "-t", f"={session}", "GREENLIGHT_LAUNCH").strip()
    except Exception:  # noqa: BLE001 - session may have vanished or server unreachable
        return False
    return out == "GREENLIGHT_LAUNCH=1"


_START_SECS = 10


def _took_terminal(handle):
    """Whether the pane's own shell has handed its terminal to the agent's shell, and that one isn't stopped. None: can't tell."""
    try:
        tty, _, root = tmux("display-message", "-p", "-t", handle, "#{pane_tty} #{pane_pid}").strip().partition(" ")
        if not (tty.startswith("/dev/") and root.isdigit()):
            return None
        out = subprocess.run(["ps", "-t", tty.removeprefix("/dev/"), "-o", "pgid=,tpgid=,stat="], capture_output=True, text=True, timeout=5).stdout
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None
    rows = [r for r in map(str.split, out.splitlines()) if len(r) == 3]
    if not rows:
        return None
    return any(pgid == front != root and not stat.startswith("T") for pgid, front, stat in rows)


def _launch_stuck(session, handle):
    """True when the agent's shell is stopped or never ran, _START_SECS after its launch. One that ran and ended isn't stuck."""
    deadline = time.monotonic() + _START_SECS
    while True:
        late = time.monotonic() >= deadline  # read before the look: a slow tmux must not condemn an agent seen only at its start
        if _took_terminal(handle) is not False or not _session_launched(session):
            return False
        if late:
            return True
        time.sleep(0.1)


def _pane_working_or_starting(p, now):
    """Return (kind, handle) when pane `p` is actively working or still in its startup grace window."""
    cmd = p.get("cmd", "")
    created = int(p["created"]) if str(p.get("created") or "").isdigit() else 0
    in_grace = bool(LAUNCHED_RE.fullmatch(p.get("session") or "") and created and 0 <= now - created < _LAUNCH_GRACE_SECS)
    kind = None if (cmd and osc.is_bare_shell(cmd)) else agent_type(p.get("title"), cmd)
    if not kind:
        return ("agent", p["handle"]) if in_grace and _session_launched(p.get("session")) else None
    scr = screen(p["handle"])
    if scr is None:
        return None
    st, _ = _state(p.get("title"), scr, cmd, live_shells=lambda: _live_shells(p["handle"], p.get("pid")))  # as the scan reads it
    if st == "working":
        return kind, p["handle"]
    if st == "waiting":
        return None
    if in_grace and (agent_type("", cmd) or _session_launched(p.get("session"))):
        ss = screen_state(scr)
        if ss["state"] in ("rate_limited", "logged_out", "waiting_for_user"):
            return None
        if ss["state"] == "finished" and ss.get("idle"):
            return None
        return kind, p["handle"]
    return None


def _live_working_agent(path):
    """Return (kind, handle) if a Greenlight-managed tmux pane in `path` already has a working (or just-launched) agent."""
    try:
        ps = panes()
    except Exception:  # noqa: BLE001 - no tmux server yet or transient tmux error
        return None
    try:
        tree_paths = [w["path"] for w in worktrees() if w.get("path")]
    except Exception:  # noqa: BLE001 - fall back to checking only the target path
        tree_paths = []
    if path not in tree_paths:
        tree_paths.append(path)
    pm = _path_map(tree_paths)
    owner_target = _owner_of(path, pm) or path
    now = time.time()
    for p in ps:
        cwd = p.get("cwd") or ""
        if not cwd or _owner_of(cwd, pm) != owner_target:
            continue
        if active := _pane_working_or_starting(p, now):
            return active
    return None


def launch(path, agent, prompt, model=None, effort=None, subscription=None):
    """A detached tmux session in the worktree running the agent; the page attaches a tab to it (mc-… is the page's own naming).
    Never beside an agent another ADE or terminal runs there (a second agent would fight it). model: a routed model id
    (orchestrate's config `routing`, or a prompt's own pick) for the harness's --model/-m; None keeps harnesses.<agent>.model.
    effort: that pick's level (harness.model_args)."""
    import peers  # noqa: PLC0415 - here: it reads only its cache
    if not os.path.isdir(path):  # check before outside() and never let tmux -c fall back to $HOME
        raise RuntimeError(f"worktree not found: no native workspace at {path}{peers.hint(path)}")
    if out := outside(path):
        raise RuntimeError(f"{out} runs in {path} outside Greenlight: no second agent beside it")
    with _launch_lock():
        if active := _live_working_agent(path):
            raise RuntimeError(f"{active[0]} is already working in {path} ({active[1]}): no second agent beside it")
        if prompt and ("\n" in prompt or len(prompt.encode()) > 800):  # as herdr: a long brief goes by file
            br = _briefs()
            br.mkdir(mode=0o700, parents=True, exist_ok=True)
            brief = br / f"{Path(path).name}-{int(time.time())}-{secrets.token_hex(4)}.md"
            fd = os.open(str(brief), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as bf:
                bf.write(prompt)
            prompt = f"Your brief is in {brief}. Read it and follow it."
        s = f"mc-{secrets.token_hex(4)}"
        provider = harness.canonical(agent)
        chosen = subscription or subscriptions.for_harness(provider)[0]["id"]
        extra_env = {**subscriptions.environment(provider, chosen),
                     **({"GREENLIGHT_SUBSCRIPTION": chosen} if chosen != "default" else {})}
        argv = harness.interactive(agent, prompt, cwd=path, model=model, effort=effort)
        unset_env = subscriptions.unset(provider, chosen)
        try:
            _spawn(s, path, agent, argv, extra_env=extra_env, unset_env=unset_env)
        except subprocess.TimeoutExpired:
            # A timed-out client can leave a running agent. Match our exact session and its launch directory,
            # never a different worker in the same tree. Avoid putting TimeoutExpired's argv in the card.
            workspace = ""
            with contextlib.suppress(RuntimeError, subprocess.TimeoutExpired):
                workspace = tmux("show-environment", "-t", f"={s}", "GREENLIGHT_WORKSPACE").rstrip("\n")
            if workspace != f"GREENLIGHT_WORKSPACE={os.path.abspath(path)}":
                raise RuntimeError("tmux new-session timed out, launch unconfirmed") from None
    launch_ms = int(time.time() * 1000)
    handle = ""
    with contextlib.suppress(RuntimeError, subprocess.TimeoutExpired):  # attaching is optional, the session has started
        handle = tmux("display-message", "-p", "-t", f"={s}:", "#{pane_id}").strip()
    if handle and _launch_stuck(s, handle):
        with contextlib.suppress(RuntimeError, subprocess.TimeoutExpired):  # left there, it counts as an agent at work and blocks a retry
            tmux("kill-session", "-t", f"={s}")
        raise RuntimeError(f"{agent} didn't start in {path}: its shell was stopped or never ran, so its tab was closed")
    with contextlib.suppress(OSError):  # the workspace page's Basement button attaches to it (last_agent.py); panes can't tell codex apart
        last_agent.note({path: (agent, s, launch_ms)}, force=True)
    if handle:
        _note_run_start(f"{s}:{handle}", launch_ms)
    res: dict = {"terminal": {"handle": handle, "session": s}}
    if handle and (ask := _wait_trust_prompt(handle, agent, path)):
        surface_trust_prompt(path, ask["agent"], ask, session=s, wid=path)
        res.update(status=TRUST_STATUS, waiting="trust", asking=ask)
    return res


def _pane_argv(agent, argv):
    """Keep Codex's writer in the pane. A shared daemon can hold several unrelated rollouts."""
    if agent == "codex":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            help_text = subprocess.run([argv[0], "--help"], capture_output=True, timeout=4).stdout
            if b"--no-daemon" in help_text.split():
                return [argv[0], "--no-daemon", *argv[1:]]
    return argv


def _spawn(s, path, agent, argv, respawn=False, env_path=None, extra_env=None, unset_env=()):
    """Run argv (an agent's command line) in path as tmux session s: a new detached one, or respawn: in place of the bare
    shell s runs now (a tab the app reopened after a reboot, `new-session -A`). env_path: the worktree whose isolation env
    (ios, macos_app, web_env) it gets, when path is a folder inside it. unset_env: variables the agent must not inherit from
    tmux or your shell's startup files (subscriptions.unset), removed in the session too so a respawn or a scan agrees."""
    # -i: the agent's PATH (~/.local/bin for claude) is set in .zshrc/.bashrc, which a bare `sh -c` from tmux never reads
    # cd guard: if the worktree vanishes between check and tmux spawn, fail instead of launching in $HOME
    abs_path = os.path.abspath(path)
    start_dir = str(path).replace("#", "##")  # tmux expands a -c folder as a format: a "#(…)" in its name would run
    unset_vars = [var for var in unset_env if re.fullmatch(r"[A-Z_][A-Z0-9_]*", var)]
    env_unsets = "".join(f" -u {var}" for var in unset_vars)
    unsets = "".join(f"unset {var}; " for var in unset_vars)
    inner_cmd = f"{unsets}cd -- {shlex.quote(abs_path)} || exit 1; " + shlex.join(_pane_argv(agent, argv))
    clear_launch = f"{shlex.quote(tmux_bin())} -L {shlex.quote(TMUX_SOCKET)} set-environment -t {shlex.quote('=' + s)} -u GREENLIGHT_LAUNCH 2>/dev/null || true"
    non_posix = Path(os.environ.get("SHELL") or "").name.lower() in {"", "fish", "csh", "tcsh", "nu", "xonsh"}
    runner = "/bin/sh -lc" if non_posix else "$SHELL -lic"
    tail_shell = "${SHELL:-/bin/sh}" if non_posix else "$SHELL"
    # set -m: a plain zsh execs the agent in its own place, so nobody gives the terminal back when it quits and the shell
    # after it dies, taking the tab and the agent's last words (why it couldn't start) with it. Only ever under /bin/sh: a
    # `zsh -c` with set -m never gives its child the terminal, so the child's -i stops it (state T) before the agent runs
    # DISABLE_AUTO_UPDATE: with an update due, oh-my-zsh asks "Would you like to update? [Y/n]" before the agent can start
    shell_cmd = (f"set -m; DISABLE_AUTO_UPDATE=true env -u GREENLIGHT_RUN{env_unsets} {runner} {shlex.quote(inner_cmd)}; "
                 f"{clear_launch}; exec env -u GREENLIGHT_RUN {tail_shell} -l")
    spawn_cmd = ["/bin/sh", "-c", shell_cmd]
    env_flags: list[str] = []
    env_map: dict[str, str] = {"GREENLIGHT_SESSION": s, "GREENLIGHT_TMUX_SOCKET": TMUX_SOCKET,
                               "GREENLIGHT_HOME": str(_home()),
                               "GREENLIGHT_WORKSPACE": os.path.abspath(env_path or path),
                               "GREENLIGHT_LAUNCH": "1"}
    env_map.update(extra_env or {})
    with contextlib.suppress(Exception):
        import ios

        env_map.update(ios.workspace_env(env_path or path))
    with contextlib.suppress(Exception):
        import macos_app

        env_map.update(macos_app.workspace_env(env_path or path))
    with contextlib.suppress(Exception):
        import web_env

        env_map.update(web_env.workspace_env(env_path or path))
    for k, v in sorted(env_map.items()):
        env_flags.extend(["-e", f"{k}={v}"])
    if respawn:  # the tab's pane_log pipe and hooks stay on the pane
        # respawn-pane -e changes only the child. Later scans read the session environment.
        marker = (extra_env or {}).get("GREENLIGHT_SUBSCRIPTION")
        existing = session_subscription(s, strict=True)
        if existing and existing != marker:
            raise RuntimeError("Cannot revive a tab belonging to another subscription")
        persist = [a for k, v in (extra_env or {}).items() for a in (";", "set-environment", "-t", f"={s}", k, v)] if marker else []
        persist += [";", "set-environment", "-t", f"={s}", "GREENLIGHT_LAUNCH", "1"]
        persist += [a for var in unset_env for a in (";", "set-environment", "-r", "-t", f"={s}", var)]
        persist += [";", "set-environment", "-u", "-t", f"={s}", "GREENLIGHT_RUN"]
        tmux("respawn-pane", "-k", "-t", f"={s}:", "-c", start_dir, *env_flags, *spawn_cmd, *persist)
        return
    tmux_args = ["new-session", "-d", "-s", s, "-c", start_dir, *env_flags, *spawn_cmd,
                 *[a for var in unset_env for a in (";", "set-environment", "-r", "-t", f"={s}", var)],
                 ";", "set-environment", "-u", "-t", f"={s}", "GREENLIGHT_RUN"]
    try:
        import pane_log

        pipe_cmd = pane_log.pipe_command(
            str(Path(__file__).resolve().parent.parent), str(_home()), TMUX_SOCKET,
            session=s, cwd=path, agent=agent, python=sys.executable,
        )
        tmux_args.extend([";", "if", "-F", "-t", f"={s}:", "#{pane_pipe}", "", f"pipe-pane -O -t ={s}: " + pane_log.tmux_quote(pipe_cmd)])
    except Exception:
        pass
    tmux(*tmux_args)


def _revive_file():
    """{"server": the tmux server's start (s), "agents": {session: {path, cwd, harness[, sid]}}} (revive()), one per socket: a
    scan of another server (a test's, --uitest's) never records over, or revives, this one's."""
    return _home() / f"revive.{TMUX_SOCKET}.json"


def _server_start():
    """When the tmux server started (s), or None: none runs. A new value means the agents of the last one are gone."""
    out = tmux("display-message", "-p", "#{start_time}").strip()
    return int(out) if out.isdigit() else None


def _revive_lock():
    return ade_common.locked(_revive_file())  # one per socket, like the record


def _claude_sids(session_subs=None):
    """{our tmux session: the session id of the interactive Claude in it}, from Claude's own per-process records: what
    `claude --resume` takes, where `--continue` could pick a headless audit run in the same folder."""
    session_subs = session_subs or {}
    roots = {None: CLAUDE_SESSIONS}
    active = set(session_subs.values())
    for profile in subscriptions.for_harness("claude"):
        if profile["id"] in active and "config_dir" in profile:
            roots[profile["id"]] = Path(os.path.expanduser(profile["config_dir"])) / "sessions"
    best: dict[str, tuple[int, str]] = {}
    for sub, root in roots.items():
        for at, s, sid in _claude_records(root):
            if session_subs.get(s) == sub and at >= best.get(s, (-1, ""))[0]:
                best[s] = (at, sid)
    return {s: sid for s, (_, sid) in best.items()}


def _claude_records(root):
    """(updated ms, our tmux session, session id) of each interactive Claude a login's `sessions` folder records."""
    for f in root.glob("*.json"):
        with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
            d = json.loads(f.read_text())
            s, sid, at = str(d.get("tmux") or "").split(":", 1)[0], d.get("sessionId"), int(d.get("updatedAt") or 0)
            if (d.get("kind") == "interactive" and last_agent.SESSION_RE.fullmatch(s) and isinstance(sid, str)
                    and harness.SESSION_ID_RE.fullmatch(sid)):
                yield at, s, sid


def _session_var(session, var, strict):
    """A tmux session's own environment variable: None when unset (or, unless strict, when tmux didn't answer); "" when the
    session removes it ("-VAR", _spawn's unset_env: a login at the CLI's own default directory)."""
    if (env := _scoped_env(session)) is not None:
        return env.get(var)
    try:
        line = tmux("show-environment", "-t", session, var).strip()
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        if strict and f"unknown variable: {var}" not in str(exc):
            raise
        return None
    if line == f"-{var}":
        return ""
    return line.removeprefix(f"{var}=") if line.startswith(f"{var}=") else None


def session_subscription(session, name=None, *, strict=False):
    """The credential profile a live tmux session was launched with, if any. With `name`, only for that harness: the
    marker names none, so it counts only where the session holds that harness's own directory variable (as session_home)."""
    if not isinstance(session, str) or not LAUNCHED_RE.fullmatch(session):
        return None
    if name is not None and name not in subscriptions.DIRECTORY:
        return None
    value = _session_var(session, "GREENLIGHT_SUBSCRIPTION", strict) or ""
    if not subscriptions.ID_RE.fullmatch(value):
        return None
    if name is not None and _session_var(session, subscriptions.DIRECTORY[name][1], strict) is None:
        return None
    return value


def _consume_line_end(raw: str, pos: int) -> int | None:
    """Advance past an optional trailing newline, or return None if extra non-newline chars follow."""
    if pos == len(raw):
        return pos
    return pos + 1 if raw[pos] == "\n" else None


def _read_shell_quoted(raw: str, pos: int) -> tuple[str | None, int]:
    """Read a `tmux show-environment -s` double-quoted value starting after the opening quote."""
    n = len(raw)
    buf: list[str] = []
    while pos < n:
        ch = raw[pos]
        if ch == "\\" and pos + 1 < n:
            nxt = raw[pos + 1]
            buf.append(nxt if nxt in ('"', "\\") else f"\\{nxt}")
            pos += 2
        elif ch == '"':
            return "".join(buf), pos + 1
        else:
            buf.append(ch)
            pos += 1
    return None, pos


def _parse_shell_env_block(raw: str, pos: int, stop: str | None) -> tuple[dict[str, str] | None, int]:
    """Parse one session's `tmux show-environment -s` output starting at `pos` until `stop` or EOF."""
    env: dict[str, str] = {}
    while pos < len(raw):
        if stop is not None and raw.startswith(stop, pos):
            return env, pos
        if raw.startswith("unset ", pos):
            end = raw.find(";", pos + 6)
            name = raw[pos + 6:end] if end > pos + 6 else ""
            next_pos = _consume_line_end(raw, end + 1) if name and "\n" not in name else None
            if next_pos is None:
                return None, pos
            env[name], pos = "", next_pos
            continue
        eq = raw.find('="', pos)
        name = raw[pos:eq] if eq > pos else ""
        if not name or "\n" in name:
            return None, pos
        val, i = _read_shell_quoted(raw, eq + 2)
        tail = f"; export {name};"
        if val is None or not raw.startswith(tail, i):
            return None, pos
        next_pos = _consume_line_end(raw, i + len(tail))
        if next_pos is None:
            return None, pos
        env[name], pos = val, next_pos
    return (None, pos) if stop is not None else (env, pos)


def _sub_from_env(env, name):
    """Extract a validated subscription id from a parsed tmux session environment."""
    value = env.get("GREENLIGHT_SUBSCRIPTION") or ""
    if not subscriptions.ID_RE.fullmatch(value):
        return None
    if name is not None and (name not in subscriptions.DIRECTORY or subscriptions.DIRECTORY[name][1] not in env):
        return None
    return value


def _fetch_session_env_chunk(chunk):
    """Fetch tmux session environments for `chunk` in one IPC round-trip; {} if any session vanished or output didn't match."""
    marker = f"__GL_ENV_{secrets.token_hex(16)}__"
    args: list[str] = []
    for s in chunk:
        if args:
            args.append(";")
        args.extend(["display-message", "-p", "-t", f"={s}", f"{marker}{s}", ";", "show-environment", "-s", "-t", f"={s}"])
    try:
        raw = tmux(*args)
    except (RuntimeError, subprocess.TimeoutExpired):
        return {}
    out: dict[str, dict[str, str]] = {}
    pos = 0
    for idx, s in enumerate(chunk):
        hdr = f"{marker}{s}"
        next_pos = _consume_line_end(raw, pos + len(hdr)) if raw.startswith(hdr, pos) else None
        if next_pos is None:
            return {}
        stop = f"{marker}{chunk[idx + 1]}" if idx + 1 < len(chunk) else None
        env, pos = _parse_shell_env_block(raw, next_pos, stop)
        if env is None:
            return {}
        out[s] = env
    return out if pos == len(raw) else {}


def _batch_session_subscriptions(pairs):
    """Resolve {(session, kind): subscription_or_None} via scoped/batched tmux show-environment with per-session fallback."""
    out: dict[tuple[str, str | None], str | None] = {}
    candidates: list[tuple[str, str]] = []
    for pair in dict.fromkeys(pairs):
        session, kind = pair
        if isinstance(session, str) and LAUNCHED_RE.fullmatch(session) and kind in subscriptions.DIRECTORY:
            candidates.append((session, kind))
        else:
            out[pair] = None
    if not candidates:
        return out
    envs: dict[str, dict[str, str]] = {}
    uncached: list[str] = []
    for session in dict.fromkeys(s for s, _ in candidates):
        if (cached := _scoped_env(session)) is not None:
            envs[session] = cached
        else:
            uncached.append(session)
    for i in range(0, len(uncached), 64):
        envs.update(_fetch_session_env_chunk(uncached[i:i + 64]))
    for session, kind in candidates:
        out[session, kind] = _sub_from_env(envs[session], kind) if session in envs else session_subscription(session, kind)
    return out


def session_home(session, name):
    """The directory of the login a session's agent runs under. A launched session: the login it was launched with, for good. A tab
    of yours may have run several since, so there Claude's own newest record of the session says, else the directory the
    session names (terminal.html's inLogin, revive). None: there is one login, or nothing tells. Raises as tmux() does."""
    if not session or name not in subscriptions.DIRECTORY or len(logins := subscriptions.directories(name)) < 2:
        return None
    # "-VAR": removed for the session (_spawn's unset_env), a login at the CLI's own default directory: the same as empty
    if (env := _scoped_env(session)) is None:
        env = _parse_session_env(tmux("show-environment", "-t", session).splitlines())
    if LAUNCHED_RE.fullmatch(session) and subscriptions.DIRECTORY[name][1] in env:  # launched as this harness: the marker names no harness
        with contextlib.suppress(ValueError):  # a login since removed: its directory is still in the session
            if sub := env.get("GREENLIGHT_SUBSCRIPTION"):
                return subscriptions.directory(name, sub)
    elif name == "claude" and (seen := [(at, str(d)) for d in logins for at, s, _ in _claude_records(d / "sessions") if s == session]):
        return max(seen)[1]
    if (location := env.get(subscriptions.DIRECTORY[name][1])) is not None:
        return location or str(Path.home() / f".{name}")
    return None


def _agent_home(session, kind):
    """session_home for a reader of replies; "" (no transcript at all) when tmux didn't answer, so no other login speaks for it."""
    try:
        return session_home(session, kind)
    except (RuntimeError, subprocess.TimeoutExpired):
        return ""


def _claude_home(session):
    """session_home for a reader of replies; "" (no transcript at all) when tmux didn't answer, so no other login speaks for it."""
    return _agent_home(session, "claude")


def _lsof_writers(lines):
    pid, writable = None, False
    for line in lines:
        if line.startswith("p") and line[1:].isdigit():
            pid, writable = int(line[1:]), False
        elif line.startswith("f"):
            writable = False
        elif line.startswith("a"):
            writable = line[1:] in ("w", "u")
        elif pid and writable and line.startswith("n/"):
            yield pid, Path(line[1:])


def _writers(pids):
    """Writable descriptors on the tmux host. Reading another conversation does not own it."""
    if sys.platform.startswith("linux"):
        for pid in pids:
            try:
                for fd in Path(f"/proc/{pid}/fd").iterdir():
                    with contextlib.suppress(FileNotFoundError):  # descriptor closed during the listing
                        path = fd.readlink()
                        if path.suffix in (".jsonl", ".lock") and fd.lstat().st_mode & stat.S_IWUSR:
                            yield pid, path
            except OSError:
                yield pid, None
    elif pids:
        args = ["/usr/sbin/lsof", "-b", "-w", "-Fpfan", "-p", ",".join(map(str, pids))]
        files = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=3)
        if files.returncode and not files.stdout:
            raise OSError("lsof failed")
        yield from _lsof_writers(files.stdout.splitlines())


def _pane_pids(root, kind, kids):
    """Follow the pane shell and CLI wrappers, stopping before a nested agent in a tool shell."""
    todo, seen = [root], set()
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        for child, _, args in kids.get(pid, []):
            if external.agent_of(args.split()) == kind or (pid == root and osc.is_bare_shell(args.split()[0])):
                todo.append(child)
    return seen


def _file_sid(f, kind):
    """None for unrelated files, empty string for an invalid interactive ID."""
    if kind == "agy" and f.parent.name == "presence" and f.suffix == ".lock":
        return f.stem if _valid_sid(f.stem) else ""
    if kind == "codex" and f.match("rollout-*.jsonl") and stat.S_ISREG(f.stat().st_mode):
        # One CLI can also have its subagents' rollouts open.
        with contextlib.suppress(ValueError, AttributeError):
            with f.open("rb") as fh:
                meta = json.loads(fh.readline(1 << 20)).get("payload") or {}
            sid = meta.get("id") or meta.get("session_id")
            interactive = meta.get("source") == "cli" or (meta.get("source") == "vscode" and meta.get("originator") == "codex-tui")
            if interactive:
                return sid if _valid_sid(sid) else ""
    return None


def _updating_sid(pids, kids):
    """Codex can stop for an update before opening its rollout. Only trust resume argv at that gate."""
    pattern = r"^(?:\S*/)?codex(?: --no-daemon)? resume (\S+)(?: |$)"
    ids = {m[1] for children in kids.values() for pid, _, args in children
           if pid in pids and (m := re.match(pattern, args))}
    sid = ids.pop() if len(ids) == 1 else None
    return sid if _valid_sid(sid) else None


def _writer_match(a, f):
    if f is None:
        a["lookup_failed"] = True
        return None
    if a["harness"] == "codex" and f.match("rollout-*.jsonl"):
        # A read failure can hide a second writer or a switch in the same process.
        a.setdefault("rollouts", []).append(str(f))
    try:
        return _file_sid(f, a["harness"])
    except OSError:
        a["lookup_failed"] = True
        return None


def _identify_writers(agents, roots):
    """One process snapshot and one descriptor listing for the whole scan."""
    kids = None
    try:
        kids = _kids()
        owners = {}
        matches: dict[str, set[str]] = {}
        for s, root in roots.items():
            a = agents[s]
            a["pids"] = sorted(_pane_pids(root, a["harness"], kids))
            owners.update(dict.fromkeys(a["pids"], s))
        for pid, f in _writers(owners):
            s = owners[pid]
            if (sid := _writer_match(agents[s], f)) is not None:
                matches.setdefault(s, set()).add(sid)
        for s, ids in matches.items():
            if not agents[s].get("lookup_failed"):
                agents[s]["sid"] = (ids.pop() or None) if len(ids) == 1 else None
    except (OSError, subprocess.SubprocessError):
        for s in roots:
            agents[s]["lookup_failed"] = True
    return kids


def _retain_sids(agents, previous):
    """A transient lsof failure must not erase an ID. A new process in the same shell cannot inherit it."""
    for s, a in agents.items():
        old = previous.get(s)
        if "rollouts" in a:
            a["rollouts"] = sorted(set(a["rollouts"]))
        if "sid" in a or not a.get("pids"):
            continue
        same = isinstance(old, dict) and all(old.get(k) == a[k] for k in ("pids", "cwd", "harness", "path"))
        if a.get("lookup_failed") and (same or a.get("rollouts")):
            # A completely unavailable listing supplies no new evidence. A different
            # set of files, even one unreadable file, rules out reusing the old ID.
            if same and "rollouts" not in a and "rollouts" in old:
                a["rollouts"] = old["rollouts"]
            a["sid"] = old.get("sid") if same and old.get("rollouts") == a.get("rollouts") else None
        elif same and "sid" in old:
            a["sid"] = None  # successful scan with no writer during a switch


@_scoped_kids
def _live(ps, pm, recs):
    """{session: {path, harness[, sid]}}: our sessions whose pane runs an agent now, by what runs (a quit Claude leaves its title)."""
    out, roots, candidates = {}, {}, []
    for p in ps:
        s, owner = p.get("session") or "", _owner_of(p["cwd"], pm)
        kind = owner and last_agent.SESSION_RE.fullmatch(s) and _pane_kind(p, owner, recs)
        if not kind or last_agent.cmd(p) not in last_agent.CMDS[kind]:
            continue
        subscriptions.for_harness(kind)  # a broken list says nothing of whose login this is: raises, so _note_live keeps its record
        candidates.append((p, s, owner, kind))
    batch_envs = None
    fatal_sessions: set[str] = set()
    if _SCOPED_ENVS.get() is None and candidates:
        need = [s for _, s, _, kind in candidates if _needs_session_env(s, kind)]
        if need:
            batch_envs = _batch_session_envs(need, fatal=fatal_sessions)
    with _tmux_scan_scope(envs=batch_envs):
        for p, s, owner, kind in candidates:
            if s in fatal_sessions:
                out[s] = {"path": owner, "harness": kind, "unreadable": True}
                continue
            try:
                sub = session_subscription(s, kind, strict=True)
                if not sub and (home := session_home(s, kind)):
                    sub = subscriptions.legacy_subscription(kind, home)
            except (RuntimeError, subprocess.TimeoutExpired):
                out[s] = {"path": owner, "harness": kind, "unreadable": True}
                continue
            if kind in ("codex", "agy") and str(p.get("pid")).isdigit():
                roots[s] = int(p["pid"])
            out[s] = {"path": owner, "cwd": p["cwd"], "harness": kind, **({"subscription": sub} if sub else {})}  # cwd: where its session is kept
    claude = {s: a.get("subscription") for s, a in out.items() if a["harness"] == "claude" and not a.get("unreadable")}
    if claude:
        sids = _claude_sids(claude)
        for s in claude.keys() & sids.keys():
            out[s]["sid"] = sids[s]
    if roots:
        kids = _identify_writers(out, roots)
        if kids is not None:
            for p in ps:
                a = out.get(p.get("session"), {})
                if p.get("updating") and a.get("harness") == "codex" and "sid" not in a and a.get("pids"):
                    a["sid"] = _updating_sid(a["pids"], kids)
    return out


def _merge_previous_live(agents, previous):
    for session, info in list(agents.items()):
        if info.get("unreadable"):
            old = previous.get(session)
            if isinstance(old, dict) and old.get("path") == info["path"] and old.get("harness") == info["harness"]:
                agents[session] = old
            else:
                del agents[session]
    _retain_sids(agents, previous)


_REVIVE_UNAVAILABLE = object()


def _revive_pending_file() -> Path:
    return _home() / f".revive-pending.{TMUX_SOCKET}.json"


def _read_revive_snapshot() -> tuple[int | object | None, dict[str, Any] | object]:
    """Read (server, agents) from revive.<socket>.json once; returns (_REVIVE_UNAVAILABLE, _REVIVE_UNAVAILABLE) on error."""
    try:
        raw = json.loads(_revive_file().read_text())
    except FileNotFoundError:
        return None, {}
    except (OSError, ValueError):
        return _REVIVE_UNAVAILABLE, _REVIVE_UNAVAILABLE
    if not isinstance(raw, dict):
        return _REVIVE_UNAVAILABLE, _REVIVE_UNAVAILABLE
    srv = raw.get("server")
    server = srv if isinstance(srv, int) and not isinstance(srv, bool) else None
    agents = raw.get("agents")
    return server, (dict(agents) if isinstance(agents, dict) else _REVIVE_UNAVAILABLE)


def _read_revive_pending(start: int | None) -> tuple[bool, dict[str, str], str] | object | None:
    """Read validated (rebuild, {session: path}, token) for `start` from .revive-pending.<socket>.json.
    Returns None if absent/corrupt/superseded by another server, or _REVIVE_UNAVAILABLE on transient OSError."""
    if start is None:
        return None
    try:
        raw = json.loads(_revive_pending_file().read_text())
    except FileNotFoundError:
        return None
    except OSError:
        return _REVIVE_UNAVAILABLE
    except ValueError:
        return None
    if not isinstance(raw, dict) or raw.get("server") != start:
        return None
    raw_sess = raw.get("sessions")
    sessions = (
        {s: p for s, p in raw_sess.items() if isinstance(s, str) and isinstance(p, str) and p}
        if isinstance(raw_sess, dict)
        else {}
    )
    tok = raw.get("token")
    return bool(raw.get("rebuild")), sessions, (tok if isinstance(tok, str) else "")


def _load_revive_pending(start: int | None) -> tuple[bool, dict[str, str], str | object | None]:
    """Return (needs_full_rebuild, {session: path}, token) for agents revived on `start` before panes()."""
    parsed = _read_revive_pending(start)
    if parsed is _REVIVE_UNAVAILABLE:
        return False, {}, _REVIVE_UNAVAILABLE
    if isinstance(parsed, tuple):
        return parsed
    return False, {}, None


def _save_revive_pending(start: int, sessions: dict[str, str], *, rebuild: bool, token: str | None = None) -> None:
    """Persist pending post-revive rebuild state (best-effort, caller holds _revive_lock)."""
    pf = _revive_pending_file()
    with contextlib.suppress(OSError):
        if not rebuild and not sessions:
            pf.unlink(missing_ok=True)
            return
        tok = f"{os.getpid()}:{time.time_ns()}" if token is None else token
        _write_json_0600(pf, {"server": start, "rebuild": rebuild, "sessions": sessions, "token": tok})


def _prune_revive_pending(
    start: int,
    recorded: dict[str, Any],
    panes_list: list[dict[str, Any]] | None,
    *,
    clear_rebuild: bool,
    pending_token_before: str | object | None = None,
) -> None:
    """Drop pending revived sessions once recorded, closed, or superseded by another server (caller holds _revive_lock)."""
    pf = _revive_pending_file()
    if not pf.exists():
        return
    parsed = _read_revive_pending(start)
    if parsed is _REVIVE_UNAVAILABLE:
        return  # transient read error: never delete pending state we could not read
    if not isinstance(parsed, tuple):
        with contextlib.suppress(OSError):
            pf.unlink(missing_ok=True)
        return
    was_rebuild, sessions, disk_token = parsed
    if pending_token_before is _REVIVE_UNAVAILABLE or disk_token != pending_token_before:
        return  # created or replaced after our panes() snapshot: never prune unseen revived sessions
    rebuild = False if clear_rebuild else was_rebuild
    live_sessions = (
        {p["session"] for p in panes_list if isinstance(p.get("session"), str)}
        if panes_list is not None
        else None
    )
    remaining_sess = {
        s: p for s, p in sessions.items()
        if s not in recorded and (live_sessions is None or s in live_sessions)
    }
    _save_revive_pending(start, remaining_sess, rebuild=rebuild, token=disk_token)


def _extra_revive_paths(
    extra_panes: list[dict[str, Any]],
    base_paths: list[str],
    base_pm: _WorktreePaths,
) -> list[str]:
    """Resolve worktree paths for out-of-scope agent panes not already owned (or inside a nested repo) in `base_pm`."""
    all_cmds = set().union(*last_agent.CMDS.values())
    ceilings = _git_ceilings()
    seen_cwds: set[str] = set()
    seen_repos: set[str] = set()
    extra: list[str] = []
    for p in extra_panes:
        s = p.get("session") or ""
        if not last_agent.SESSION_RE.fullmatch(s) or last_agent.cmd(p) not in all_cmds:
            continue
        cwd = (p.get("cwd") or "").removesuffix(" (deleted)")
        if not cwd or cwd in seen_cwds:
            continue
        seen_cwds.add(cwd)
        owner = _owner_of(cwd, base_pm)
        if owner is not None and not _has_nested_worktree_between(cwd, os.path.realpath(owner), ceilings):
            continue
        probe = cwd if os.path.isdir(cwd) else _nearest_existing_dir(cwd, ceilings)
        if not probe:
            continue
        _, pane_repo = ade_common.git_roots(probe)
        if not pane_repo:
            continue
        real_repo = os.path.realpath(pane_repo)
        if real_repo not in seen_repos:
            seen_repos.add(real_repo)
            extra.extend(_repo_worktree_paths(pane_repo))
    return list(dict.fromkeys([*base_paths, *extra])) if extra else base_paths


def _load_revive_agents(start: int | None) -> dict[str, Any] | object | None:
    """Snapshot recorded agents in revive.<socket>.json before panes(), for concurrent-write preservation."""
    if start is None:
        return None
    try:
        raw = json.loads(_revive_file().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return _REVIVE_UNAVAILABLE
    if not isinstance(raw, dict):
        return _REVIVE_UNAVAILABLE
    if raw.get("server") != start:
        return {}
    agents = raw.get("agents")
    return dict(agents) if isinstance(agents, dict) else _REVIVE_UNAVAILABLE


def _in_revive_scope(entry: Any, scope_keys: set[str]) -> bool:
    if not isinstance(entry, dict):
        return False
    path = entry.get("path")
    return isinstance(path, str) and (path in scope_keys or os.path.realpath(path) in scope_keys)


def _has_nested_worktree_between(cwd: str, real_path: str, ceilings: set[str]) -> bool:
    """Whether `cwd` sits inside a non-agent git worktree strictly beneath `real_path` (0 subprocesses in common case)."""
    clean = (cwd or "").removesuffix(" (deleted)")
    if not clean:
        return False
    prefix = real_path if real_path == os.sep else real_path + os.sep
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        probe = _nearest_existing_dir(clean)
        if probe:
            cand = git(probe, "rev-parse", "--show-toplevel") if os.environ.get("GIT_WORK_TREE") else ""
            if not cand:
                _, cand = ade_common.git_roots(probe)
            if cand and not agent_worktree(cand):
                real_cand = os.path.realpath(cand)
                if real_cand != real_path and real_cand.startswith(prefix):
                    return True
    probe = _nearest_existing_dir(clean, ceilings)
    cur = os.path.realpath(probe) if probe else ""
    while cur and cur != real_path and cur.startswith(prefix):
        if _is_git_worktree_root(cur) and not agent_worktree(cur):
            return True
        parent = os.path.dirname(cur)
        if parent == cur or parent in ceilings:
            break
        cur = parent
    return False


def _is_shared_cmd(cmd: str) -> bool:
    """Whether `cmd` is a generic runtime or shared across harnesses and therefore needs positive harness evidence."""
    if cmd in external.LAUNCHERS:
        return True
    return sum(cmd in cmds for cmds in last_agent.CMDS.values()) > 1


def _pane_has_agent(
    p: dict[str, Any],
    kind: str,
    kids: dict[int, list[tuple[int, str, str]]],
    by_pid: dict[int, str],
) -> bool:
    """Positive process-tree evidence that pane `p` runs harness `kind` (via external.agent_of)."""
    pid_s = str(p.get("pid") or "")
    if not pid_s.isdigit():
        return False
    root = int(pid_s)
    root_args = by_pid.get(root)
    if root_args and external.agent_of(root_args.split()) == kind:
        return True
    wrappers = (*external.LAUNCHERS, "npx", "pnpm", "yarn")
    todo, seen = [root], {root}
    while todo:
        cur = todo.pop()
        for child, _, args in kids.get(cur, ()):
            if child in seen:
                continue
            seen.add(child)
            argv = args.split()
            if not argv:
                continue
            if external.agent_of(argv) == kind:
                return True
            if len(seen) < 32 and (osc.is_bare_shell(argv[0]) or os.path.basename(argv[0]).lower() in wrappers):
                todo.append(child)
    return False


def _lazy_kids(cache: dict[str, Any]) -> tuple[dict[int, list[tuple[int, str, str]]], dict[int, str]] | None:
    """Read _kids() at most once per scoped merge; returns None on transient ps failure."""
    if not cache:
        try:
            kids = _kids()
            by_pid = {pid: args for children in kids.values() for pid, _, args in children}
            cache["val"] = (kids, by_pid)
        except (OSError, subprocess.SubprocessError):
            cache["val"] = None
    return cache["val"]


def _revive_entry_live(
    session: str,
    entry: Any,
    by_session: dict[str, list[dict[str, Any]]],
    pm: _WorktreePaths,
    ceilings: set[str],
    kids_cache: dict[str, Any] | None = None,
) -> bool:
    """Whether an out-of-scope revive entry still has a matching live agent pane in the fleet snapshot."""
    if not isinstance(session, str) or not last_agent.SESSION_RE.fullmatch(session) or not isinstance(entry, dict):
        return False
    path, kind = entry.get("path"), entry.get("harness")
    if not isinstance(path, str) or not path or not isinstance(kind, str) or kind not in last_agent.CMDS:
        return False
    sess_panes = by_session.get(session)
    if not sess_panes:
        return False
    allowed_cmds = last_agent.CMDS[kind]
    entry_pm = _path_map([path])
    real_path = os.path.realpath(path)
    for p in sess_panes:
        cmd = last_agent.cmd(p)
        if cmd not in allowed_cmds:
            continue
        detected = agent_type(p.get("title", ""), p.get("cmd", ""))
        if detected and detected != kind and cmd in last_agent.CMDS.get(detected, ()):
            continue
        cwd = p.get("cwd", "")
        if not _owner_of(cwd, entry_pm):
            continue
        owner = _owner_of(cwd, pm)
        if owner is not None and _owner_of(owner, entry_pm) and os.path.realpath(owner) != real_path:
            continue
        if _has_nested_worktree_between(cwd, real_path, ceilings):
            continue
        if _is_shared_cmd(cmd) and detected != kind:
            snap = _lazy_kids(kids_cache if kids_cache is not None else {})
            if snap is not None and not _pane_has_agent(p, kind, snap[0], snap[1]):
                continue
        return True
    return False


def _merge_scoped_revive(
    agents: dict[str, Any],
    previous: dict[str, Any],
    scope_keys: set[str],
    pm: _WorktreePaths,
    all_panes: list[dict[str, Any]] | None,
    revive_before: dict[str, Any] | object | None,
) -> dict[str, Any]:
    """Merge freshly scanned scoped agents with still-live (or concurrently added/replaced) out-of-scope entries."""
    by_session: dict[str, list[dict[str, Any]]] | None = None
    if all_panes is not None:
        by_session = {}
        for p in all_panes:
            sess = p.get("session")
            if isinstance(sess, str) and sess:
                by_session.setdefault(sess, []).append(p)
    ceilings = _git_ceilings() if by_session is not None else set()
    kids_cache: dict[str, Any] = {}
    concurrent: set[str] = set()
    merged: dict[str, Any] = {}
    for s, a in previous.items():
        if _in_revive_scope(a, scope_keys):
            continue
        if isinstance(revive_before, dict) and revive_before.get(s) != a:
            concurrent.add(s)
            merged[s] = a
        elif by_session is None or revive_before is _REVIVE_UNAVAILABLE or _revive_entry_live(s, a, by_session, pm, ceilings, kids_cache):
            merged[s] = a
    merged.update({s: a for s, a in agents.items() if s not in concurrent})
    return merged


def _note_live(
    start,
    ps,
    pm,
    recs,
    *,
    scope=None,
    all_panes=None,
    revive_before=None,
    clear_rebuild=False,
    pending_token_before=None,
):
    """Record which agents this server runs, for revive() once it's gone. Never over a newer server's record (a scan that
    listed the old server's panes and finished after the new one started), or once this server is gone.
    When `scope` is set, update entries under `scope` and retain only out-of-scope entries still live in `all_panes`."""
    if start is None:
        return
    agents = _live(ps, pm, recs)
    scope_keys = set(scope) | {os.path.realpath(p) for p in scope} if scope is not None else None
    with _revive_lock():
        cur = _load_json_dict(_revive_file())
        previous = cur.get("agents") if cur.get("server") == start else {}
        previous = previous if isinstance(previous, dict) else {}
        _merge_previous_live(agents, previous)
        if scope_keys is not None:
            merged = _merge_scoped_revive(agents, previous, scope_keys, pm, all_panes, revive_before)
        else:
            merged = agents
        new = {"server": start, "agents": merged}
        has_pending = _revive_pending_file().exists()
        if cur == new and not has_pending:
            return agents
        # server died or restarted mid-scan: keep the dead server's agents for revive(). Never compare starts by size: a
        # clock that went back across a reboot would stop this server's agents from ever being recorded
        if _server_start() != start:
            return
        if cur != new:
            _write_json_0600(_revive_file(), new)
        if has_pending:
            _prune_revive_pending(
                start,
                merged,
                all_panes if scope_keys is not None else ps,
                clear_rebuild=clear_rebuild or scope_keys is None,
                pending_token_before=pending_token_before,
            )
    return agents


def _revive_cwd(a):
    path, cwd = str(a.get("path") or ""), a.get("cwd")
    if path and isinstance(cwd, str) and os.path.isdir(cwd) and _owner_of(cwd, _path_map([path])):
        return cwd
    return path


def _valid_sid(sid):
    return isinstance(sid, str) and harness.SESSION_ID_RE.fullmatch(sid)


def _revive_one(s, a, ps):
    """Bring one agent back in session s; -> what it did (a diag token)."""
    path, kind = a.get("path"), a.get("harness")
    if kind not in last_agent.CMDS or not isinstance(path, str) or not os.path.isdir(path):
        return "gone"
    pm = _path_map([path])
    names = set().union(*last_agent.CMDS.values())
    inside = [p for p in ps if _owner_of(p["cwd"], pm)]
    if any(last_agent.cmd(p) in names for p in inside) or outside(path, paths=[path]):
        return "busy"  # never a second agent beside one at work there (a worker the tick sent, one you started)
    sid = a.get("sid")
    if "sid" in a and not _valid_sid(sid):
        return "invalid"
    cwd = _revive_cwd(a)
    # a tab you opened (mc-<base36>) gets the bare harness: never launch's permission args on an agent you started yourself
    argv = harness.revive(kind, cwd, sid, launched=bool(LAUNCHED_RE.fullmatch(s)))
    tab = _tab(s)  # now, not from ps: the app may have reopened it, or you started using it, during the checks above
    if tab == "busy":
        return "busy"  # you're using the tab the app reopened under that name
    sub = a.get("subscription") if isinstance(a.get("subscription"), str) else None
    extra_env = {**subscriptions.environment(kind, sub), "GREENLIGHT_SUBSCRIPTION": sub} if sub else None
    login = {"extra_env": extra_env, "unset_env": subscriptions.unset(kind, sub)} if extra_env else {}
    try:
        _spawn(s, cwd, kind, argv, respawn=tab == "shell", env_path=path, **login)
    except RuntimeError as e:  # the app's `new-session -A` won the race for the name: take its bare shell instead
        if tab or "duplicate session" not in str(e) or _tab(s) != "shell":
            raise
        tab = "shell"
        _spawn(s, cwd, kind, argv, respawn=True, env_path=path, **login)
    with contextlib.suppress(OSError):  # a fresh record: the scan counts it as working while it starts (_pane_kind)
        last_agent.note({path: (kind, s, int(time.time() * 1000))}, force=True)
    return "respawn" if tab else "start"


def _tab(s):
    """What tmux session s holds now: None (no such session), "shell" (one pane at a bare shell, which revive may replace)
    or "busy" (anything else: you're using it)."""
    here = [p for p in panes() if p.get("session") == s]
    if not here:
        return None
    return "shell" if len(here) == 1 and osc.is_bare_shell(here[0].get("cmd") or "") else "busy"


def _revive_order(agents):
    """Prefer exact conversations. Only continue once in a folder with no known conversation."""
    newest = {r.get("session") for r in last_agent.load().values()}
    items = sorted(agents.items(), key=lambda kv: kv[0] not in newest)  # stable: else the record's own order

    def folder(a):
        return os.path.realpath(_revive_cwd(a)), str(a.get("harness")), a.get("subscription")

    def malformed(a):  # a profile too: never revive under the default login
        return not isinstance(a, dict) or not isinstance(a.get("harness"), str) or "subscription" in a and (
            not isinstance(a["subscription"], str) or not subscriptions.ID_RE.fullmatch(a["subscription"]))

    taken = {folder(a) for _, a in items if not malformed(a) and _valid_sid(a.get("sid"))}
    out: list[tuple[str, dict | None]] = []
    exact = set()
    for s, a in items:
        if malformed(a):
            out.append((s, {}))
        elif "sid" in a:
            key = (a["harness"], str(a["sid"]))
            out.append((s, None if key in exact else a))
            exact.add(key)
        else:
            out.append((s, None if folder(a) in taken else a))
            taken.add(folder(a))
    return out


def revive():
    """Bring back the agents a dead tmux server took with it (a reboot, a crash): each session that ran an agent at the last
    scan of the old server comes back under its own name, so a tab the app reopens attaches to it, running its harness's
    resume (harness.revive). Once per new server, first thing in a scan, so the tick sees the agent before it dispatches a
    worker. -> the server's start (s), None when none runs. ponytail: idle at its prompt, never told to carry on; the tick's
    nudges and dispatches see it like any idle agent."""
    start = _server_start()
    rec = _load_json_dict(_revive_file())
    if not rec.get("agents") or rec.get("server") in (None, start):
        return start
    with _revive_lock():
        start = _server_start()
        rec = _load_json_dict(_revive_file())  # another scan may have done it while we waited
        if not isinstance(rec.get("agents"), dict) or not rec["agents"] or rec.get("server") in (None, start):
            return start
        _write_json_0600(_revive_file(), {"server": start, "agents": {}})  # once: before anything can fail and be retried each scan
        ps = panes()
        revived: dict[str, str] = {}
        for s, a in _revive_order(rec["agents"]):
            if a is None:
                diag.event("revive", did="dup", harness=rec["agents"][s].get("harness"))
                continue
            try:
                did = _revive_one(s, a, ps) if last_agent.SESSION_RE.fullmatch(s) and isinstance(a, dict) else "gone"
            except Exception:  # noqa: BLE001 - one agent's failure never stops the others or the scan
                did = "fail"
            if did in ("start", "respawn") and isinstance(a, dict) and isinstance(a.get("path"), str):
                revived[s] = a["path"]
            diag.event("revive", did=did, harness=a.get("harness") if isinstance(a, dict) else None)
        start = _server_start()  # again: the first _spawn may have started the server, a new start
        _write_json_0600(_revive_file(), {"server": start, "agents": {}})
        if start is not None:
            _save_revive_pending(start, revived, rebuild=True)
    return start


def _terminals_from(ps, pm, recs, now_ms, *, target_keys=None):
    rows = []
    pairs = []
    for p in ps:
        owner = _owner_of(p["cwd"], pm)
        if target_keys is not None and (
            not owner or not ({owner, os.path.normpath(owner), os.path.realpath(owner)} & target_keys)
        ):
            continue
        kind = _pane_kind(p, owner, recs, now_ms)
        session = p.get("session") or ""
        pairs.append((session, kind))
        rows.append((p, owner, kind, session))
    subs = _batch_session_subscriptions(pairs)
    return [
        {"handle": p["handle"], "title": p["title"], "lastOutputAt": int(p["at"] or 0) * 1000,
         "agentIdentity": kind, "worktreeId": owner, "tabId": "basement",
         "leafId": p["handle"], "session": p.get("session"),
         **({"subscription": sub} if (sub := subs.get((session, kind))) else {})}
        for p, owner, kind, session in rows
    ]


@_scoped_kids
def terminals(paths=None, *, worktree=None, ps=None):
    ps = panes() if ps is None else ps
    target_keys: set[str] | None = None
    if worktree is not None:
        if paths is None:
            repo_id = git_info(worktree).get("repoId")
            if repo_id:
                paths = _repo_worktree_paths(repo_id)
                if worktree not in paths:
                    paths = [*paths, worktree]
            else:
                paths, _ = _collect_repo_paths(ps)
        target_keys = _target_keys(worktree)
    elif paths is None:
        paths, _ = _collect_repo_paths(ps)
    return _terminals_from(ps, _path_map(paths), _load_recs(), int(time.time() * 1000), target_keys=target_keys)


def set_goal(worktree_id, goal):
    ade_common.set_goal(worktree_id, goal)


def _teardown(main, path):
    """The repo's trusted teardown in the worktree before it goes. Never stops the remove: a failure is a warning."""
    ran, err = trust.repo_hook("teardown", path, main)
    if err and err != "untrusted":
        print(f"native: the repo's teardown failed in {path} ({err}); removing it anyway", file=sys.stderr)
    return err if ran else None


ID_HELP = "`greenlight.py ade worktree list` shows each one's id"


def _runs_harness(pid, h):
    """Whether the process tree from a pane's pid down runs harness `h`, by a ps read now (`external.agent_of` on each argv, so a
    `node …/bin/codex` counts and `node --interactive` or a dev server under a `codex/` folder doesn't). A generic `node` or
    `bun` pane is its session's agent only on that proof; a failed ps proves nothing, so the pane runs on. ponytail: the
    whole tree, so a background `codex exec &` behind a foreground REPL counts; the foreground pgid if that ever bites."""
    try:
        root, kids = int(pid), _kids(fresh=True)
    except (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False
    args = [a for ks in kids.values() for k, _, a in ks if k == root]  # the root's own argv: _kids() maps children
    todo, seen = [root], {root}
    while todo:
        for k, _, a in kids.get(todo.pop(), []):
            if k not in seen:
                seen.add(k)
                args.append(a)
                todo.append(k)
    return any(external.agent_of(a.split()) == h for a in args)


def _worktree_pane_targets(path, all_panes, paths, agents):
    """{session: [(pane handle, what runs in it, its agent's harness or "")]} for the panes owned by `path` that run a bare shell, or one of its agents
    (`agents`: handle -> agentType) still running its own harness's command (an OSC sidecar is per session, so it can name
    an editor split beside the agent, or a REPL after the agent quit). Anything else (an editor with unsaved buffers, a
    REPL, a quiet server) runs on: _close_panes kills a node or bun one only when its process tree's argv names its harness."""
    pm = _path_map(paths)
    out: dict[str, list[tuple[str, str, str]]] = {}
    for p in all_panes:
        sess, handle, h = p.get("session") or "", p.get("handle") or "", ""
        if not (sess and handle.startswith("%") and _owner_of(p.get("cwd") or "", pm) == path):  # never `-t ''`: tmux's current pane
            continue
        if not osc.is_bare_shell(p.get("cmd") or ""):
            c, h = last_agent.cmd(p), last_agent.harness_of(agents.get(handle)) or ""
            if c not in last_agent.CMDS.get(h, ()):
                continue
        out.setdefault(sess, []).append((handle, p.get("cmd") or "", h))
    return out


def _close_panes(targets, path, paths):
    """Kill a removed worktree's panes, never a whole session: a pane the listing missed or one opened during the remove
    survives, and so does one that moved out of `path` or now runs something else, like an editor, or a node REPL or
    another agent after its Codex quit (re-listed first; a failed listing kills nothing). tmux ends a session with its last pane; then its OSC sidecar goes too."""
    pm = _path_map(paths)
    try:
        now = {p["handle"]: (p.get("cwd") or "", p.get("cmd") or "", p.get("pid")) for p in panes()}
    except Exception:  # noqa: BLE001 - can't tell where they are now: leave them
        return
    me = os.environ.get("TMUX_PANE")  # run from one of these panes, it's killed last: its kill ends this process
    for sess, handles in sorted(targets.items(), key=lambda t: any(t3[0] == me for t3 in t[1])):
        for handle, was, h in sorted(handles, key=lambda t3: t3[0] == me):
            cwd, cmd, pid = now.get(handle, ("", "", None))
            if not (_owner_of(cwd, pm) == path or tmux_screen.is_trashed_cwd(cwd)) or not (cmd == was or osc.is_bare_shell(cmd)):
                continue
            if last_agent.cmd({"cmd": cmd}) in ("node", "bun") and not _runs_harness(pid, h):
                continue  # not its agent, by a ps read now (one per such pane: a failed one kills nothing)
            if handle == me:  # its kill ends this process: when it's the session's last pane, its sidecar goes first
                with contextlib.suppress(Exception):  # ponytail: a failed kill after this leaves its live session without
                    if tmux("list-panes", "-s", "-t", f"={sess}", "-F", "#{pane_id}").split() == [me]:  # a sidecar until its next OSC
                        osc.remove_session_state(sess)
            with contextlib.suppress(Exception):  # already exited
                tmux("kill-pane", "-t", handle)
        try:
            tmux("has-session", "-t", f"={sess}")
        except Exception:  # noqa: BLE001 - gone
            osc.remove_session_state(sess)


def remove(worktree_id, force=False, hooks=True):
    """Delete a workspace's worktree (never its branch) and close its Basement tmux panes. hooks: the repo's
    .greenlight.json teardown runs first, only when trust.py says you approved it (adopt.py's and cleanup.py's removes come through here)."""
    if not worktree_id:
        raise RuntimeError(f"no workspace named: pass --worktree id:<its full path> ({ID_HELP})")
    trees = worktrees()
    ws = next((w for w in trees if w["id"] == worktree_id), None)
    if ws is None:
        import peers  # noqa: PLC0415 - here: it reads only its cache
        why = "" if os.path.isabs(worktree_id) else f"; a native id is the worktree's full path ({ID_HELP})"
        raise RuntimeError(f"no native workspace {worktree_id}{peers.hint(worktree_id)}{why}")
    if ws["isMainWorktree"]:
        raise RuntimeError(f"{worktree_id} is a repo's main checkout: it is never removed")
    tree_paths = [w["path"] for w in trees]
    if out := outside(ws["path"], tree_paths, idle_ok=True):
        raise RuntimeError(f"{out} runs in {worktree_id} outside Greenlight: it isn't removed under it")
    if not ws.get("repoId"):
        raise RuntimeError(f"cannot remove {worktree_id}: unknown repository path")
    harness.keep_untrusted_verdict(ws["path"])  # its branch stays: so does a goal- or scan-only verdict
    if hooks:
        _teardown(ws["repoId"], ws["path"])
    rm_snap = harness.worktree_snapshot(ws["path"])
    try:
        all_panes = panes()
    except Exception:  # noqa: BLE001 - a tmux hiccup never blocks removing the worktree
        all_panes = []
    targets = _worktree_pane_targets(ws["path"], all_panes, tree_paths, {a.get("handle"): a.get("agentType") for a in ws.get("agents") or []})
    worktrunk.remove(ws["repoId"], ws["path"], force=force)
    with contextlib.suppress(Exception):
        import greenlight  # noqa: PLC0415

        greenlight.merged_keep(ws["path"], ws.get("repo") or "")
    ade_common.set_goal(ws["path"], "")
    harness.unmark_own_worktree(ws["path"], snapshot=rm_snap)
    with contextlib.suppress(Exception):
        import ios

        ios.cleanup_workspace(ws["path"])
    with contextlib.suppress(Exception):
        import macos_app

        macos_app.cleanup_workspace(ws["path"])
    with contextlib.suppress(Exception):
        import web_env

        web_env.cleanup_workspace(ws["path"])
    _close_panes(targets, ws["path"], tree_paths)  # last: run from one of these panes, it dies here


def _resolve_create_main(repo):
    """Resolve a repo path or registered folder name to its main git checkout."""
    if not Path(repo).is_absolute():
        named = [r for r in saved() if _repo_config.repo_name(r) == repo]
        if len(named) != 1:  # never a folder relative to wherever this runs
            raise RuntimeError(f"repo {repo!r} names {len(named) or 'no'} registered repo{'s' * (len(named) != 1)}: pass its path"
                               + (" (greenlight.py repos add <path> registers one)" if not named else ""))
        repo = named[0]
    if not (main := main_checkout(repo)):
        raise RuntimeError(f"not a git checkout: {repo}")
    return main


def _launch_created(path, agent, prompt, model, effort, subscription, out):
    """Launch an agent in a newly created worktree, recording its terminal or error into out."""
    try:
        launch_kw = {k: v for k, v in (("model", model), ("effort", effort), ("subscription", subscription)) if v}
        launched = launch(path, agent, prompt, **launch_kw)
        out["terminal"] = launched["terminal"]
        if launched.get("waiting") == "trust":
            out.update(status=launched["status"], waiting="trust", asking=launched["asking"])
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:  # ValueError: a harness name harness.py lacks
        out["error"] = f"the workspace was made, but {agent} didn't start: {str(e)[:300]}"


def create(repo, name, base=None, comment="", agent=None, prompt="", hooks=True, model=None, effort=None, subscription=None):
    """A new worktree of repo (its path, or a known repo's folder name) on branch name; its goal; and, when agent is
    named (as Orca's `worktree create --agent`), that agent launched in it on prompt. A launch that fails leaves the
    workspace and its goal (greenlight dispatches to it later) and says why in `error`. hooks: the repo's
    .greenlight.json setup runs in it first, only when trust.py says you approved it; one that fails keeps the
    workspace, starts no agent and says why in `error` (an unapproved one is skipped, pinged, and noted in `warn`)."""
    main = _resolve_create_main(repo)
    # An untrusted verdict goes on the branch before it exists: a create that fails partway (Worktrunk under a held
    # .git/config.lock makes the branch, then can't write its upstream) leaves no unflagged branch to base a child on
    if ade_common.git(main, "rev-parse", "--verify", "-q", f"refs/heads/{name}"):  # wt's own error is a command line to type
        raise RuntimeError(f"{_repo_config.repo_name(main)} already has a branch named {name}: pick another name")
    start, warn = worktrunk.fork_base(main) if base is None else (base, "")
    pre = harness.is_untrusted_create(main, "", name=name, base=base, comment=comment)
    flagged = pre and harness.flag_untrusted_branch(main, name)
    try:
        path = worktrunk.create(main, name, start)
    except Exception as e:
        path = worktrunk.made_despite_hook(main, name, e)
        if not path:
            ref = f"refs/heads/{name}"
            if worktrunk.made_branch(e, name):
                gone = ade_common.git(main, "for-each-ref", "--format=%(worktreepath)", ref)
                if gone and not os.path.lexists(gone):  # the hook deleted the folder: git's record of it holds the name too
                    ade_common.git(main, "worktree", "remove", "--", gone)  # not one git is still making: that's locked
            # git made the branch, then lost the checkout: free its name, unless a worktree is on it. Only the ref: `branch -D`
            # drops its config too, an untrusted flag or an upstream that adopt.py's restored branch still needs. An untrusted
            # one stays, flagged, when git stopped at a held .git/config.lock: its flag can't be taken back either
            if (worktrunk.made_branch(e, name) and not (pre and "could not lock config file" in getattr(e, "said", ""))
                    and ade_common.git(main, "for-each-ref", "--format=%(refname)%(worktreepath)", ref) == ref):
                ade_common.git(main, "update-ref", "-d", ref)
            if flagged:
                harness.unflag_missing_branch(main, name)
            raise
        warn = (f"{warn}; " if warn else "") + f"The workspace was made, but the repo's post-checkout git hook {worktrunk.hook_said(e)}"
    remember(main)
    if harness.is_untrusted_create(main, path, name=name, base=base, comment=comment):
        try:
            harness.mark_untrusted_worktree(path)
        except Exception:  # fail closed: leave no unflagged branch a child could be based on and auto-trusted
            with contextlib.suppress(Exception):
                worktrunk.remove(main, path, force=True)
            ade_common.git(main, "update-ref", "-d", f"refs/heads/{name}")  # new from `wt switch --create`; no config needed
            raise
    else:
        harness.mark_own_worktree(path)
        with contextlib.suppress(Exception):  # never in others' code: xcodegen and tuist run commands the checkout names
            import ios

            if ios.is_ios_project(path):
                ios.bootstrap_worktree(path)
    ade_common.set_goal(path, comment)  # none too: a deleted workspace's goal may still be stored under this path
    out: dict = {"worktree": {"id": path, "path": path}}
    if warn:
        out["warn"] = warn
    ran, err = trust.repo_hook("setup", path, main) if hooks else (False, None)
    if not ran and err == "untrusted":
        out["warn"] = (f"{out['warn']}; " if "warn" in out else "") + "the repo's setup isn't approved (trust.py status), so it didn't run"
    elif err:
        out["error"] = f"the workspace was made, but the repo's setup failed ({err}): no agent started"
        return out
    if agent:
        _launch_created(path, agent, prompt, model, effort, subscription, out)
    return out


def repos():
    roots, infos = _repo_sources(_pane_cwds(panes()))
    missing = [r for r in roots if r not in infos]
    infos.update(zip(missing, _map_bounded(git_info, missing), strict=True))
    return repo_list([infos[r] for r in roots])


def call(*args):
    return ade.dispatch(sys.modules[__name__], *args)


if __name__ == "__main__":  # the parsers: python3 ade_basement.py
    assert state("⠋ Fixing tests") == "working" and state("✳ Done") == "done" and state("zsh") is None
    assert state("✳ Claude", ["  ❯ 1. Yes", "    2. No"]) == "waiting"
    assert state("✳ Smoke", ["✶ Skedaddling… (3s · thinking with high effort)", "❯ "]) == "working"
    assert state("✳ Smoke", ["✶ Skedaddling…", "❯ "]) == "working"  # its first second: no timer yet
    assert state("✳ Smoke", ["✻ Churned for 36s · done 12:52 PM", "❯ "]) == "done"
    print("ok")
