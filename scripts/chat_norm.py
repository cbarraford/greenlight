"""Stream-event normalization for headless coding-agent harnesses (extracted from chat.py).

Translates Claude Code, Codex, OpenCode, Gemini CLI, Antigravity (agy), and Pi
JSON event streams into Greenlight's unified chat event stream.
"""
import contextlib
import glob
import json
import math
import os
import random
import re
import shlex
import sys
import time
from typing import Any

from chat_core.runner import reason_text, said_text

CODEX_SESSIONS = os.path.join(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"), "sessions")

THINKING = (
    "Doodling…", "Scribbling…", "Sketching…", "Tinkering…", "Whittling…", "Knitting…", "Mulling…", "Musing…",
    "Pondering…", "Ruminating…", "Chewing on it…", "Stewing…", "Marinating…", "Daydreaming…", "Woolgathering…",
    "Simmering…", "Steeping…", "Brewing…", "Kneading…", "Whisking…", "Stirring the pot…", "Sprouting…",
    "Blossoming…", "Cloud-watching…", "Stargazing…", "Twiddling…", "Fidgeting…", "Humming…", "Whistling…",
    "Tapping toes…", "Wiggling…", "Juggling…", "Bamboozling…", "Galumphing…", "Lollygagging…", "Dillydallying…",
    "Zigzagging…", "Puzzling…", "Jigsawing…", "Untangling…", "Connecting dots…", "Hopscotching…", "Twinkling…",
    "Shimmering…", "Orbiting…", "Moonwalking…", "Yellow-lighting…", "Mug-warming…", "Blanket-forting…", "Purring…",
)
THINK_STATUS = {"Thinking", "Reasoning"}

GEMINI_TOOLS = {
    "run_shell_command": "Bash", "read_file": "Read", "read_many_files": "Read", "write_file": "Write", "replace": "Edit",
    "glob": "Glob", "grep_search": "Grep", "web_fetch": "WebFetch", "google_web_search": "WebSearch", "invoke_agent": "Agent",
}

RUNNERS = {"python", "python3", "node", "uv", "npx", "env", "sudo", "time", "nice", "nohup", "exec", "timeout", "command"}
SHELLS = {"sh", "bash", "zsh"}
SUBCOMMANDS = {"gh", "glab", "git", "orca", "tmux", "docker", "kubectl", "npm", "make", "codex", "claude", "agy"}
NOUN_VERB = {"gh", "glab", "orca"}
WRAPPER_VERBS = {"run", "compose", "stash", "worktree", "remote"}
VALUED = {"-C", "-L", "-S", "-R", "-t", "-F", "-n", "--repo", "--namespace", "--prefix"}
AGENT_SUBS = {
    "exec", "review", "mcp", "resume", "login", "apply", "doctor", "update", "config",
    "plugin", "plugins", "models", "agent", "agents", "changelog", "acp",
}
RUNNER_VALUED = {
    "sudo": {"-u", "-g", "-C", "-h", "-p"}, "env": {"-u", "-C", "-S"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"}, "nice": {"-n"},
    "uv": {"--with", "--python", "--from", "-p", "--project", "--directory"}, "npx": {"-p", "--package"},
}


def _codex_sessions_dir() -> str:
    chat_mod = sys.modules.get("chat")
    val = getattr(chat_mod, "CODEX_SESSIONS", None) if chat_mod is not None else None
    return val if isinstance(val, str) and val else CODEX_SESSIONS


def _codex_rollout(thread):
    """The thread's newest rollout file under any login's sessions."""
    import subscriptions  # noqa: PLC0415 - most callers never read a rollout

    roots = [_codex_sessions_dir(), *map(str, subscriptions.transcripts("codex"))]
    return max((f for root in dict.fromkeys(roots)
                for f in glob.glob(os.path.join(glob.escape(root), "*", "*", "*", f"rollout-*-{glob.escape(thread)}.jsonl"))), key=os.path.getmtime)


def short(s, n=160):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _step_id(value: Any) -> str | int | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return str(value)


def _output_text(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value) if isinstance(value, dict | list) else str(value)


def _blocks_text(blocks: Any, sep: str = " ") -> str:
    """Join string `text` fields from a list of content blocks, skipping null/non-dict items."""
    return sep.join(t for x in _as_list(blocks) if isinstance(x, dict) and (t := _as_str(x.get("text"))))


def _opencode_error(d: dict[str, Any]) -> str:
    err = d.get("error")
    ed = _as_dict(err)
    return (
        said_text(_as_dict(ed.get("data")).get("message"))
        or said_text(ed.get("message"))
        or _as_str(ed.get("name"))
        or said_text(err)
        or said_text(d.get("message"))
        or "OpenCode failed"
    )


def _strip_runners(w):
    while len(w) > 1 and os.path.basename(w[0]) in RUNNERS:
        if w[1] in ("-c", "-e", "-"):
            return w[:1]
        i, valued = 1, RUNNER_VALUED.get(os.path.basename(w[0]), ())
        while i < len(w) and (w[i].startswith("-") or w[i] == "run" or re.match(r"^\d+[smh]?$", w[i])):
            if w[i] == "-m" and i + 1 < len(w):
                i += 1
                break
            i += 2 if w[i] in valued else 1
        w = w[i:] or w[:1]
    return w


def _extract_sub(prog, w):
    sub: list[str] = []
    if not (prog in SUBCOMMANDS or re.search(r"\.(py|sh|js|cjs|mjs)$", prog)):
        return sub
    i = 1
    while i < len(w) and len(sub) < (2 if prog in NOUN_VERB or sub[:1] and sub[0] in WRAPPER_VERBS else 1):
        if w[i].startswith("-"):
            if sub and not (prog in NOUN_VERB and w[i] in VALUED):
                break
            i += 2 if w[i] in VALUED else 1
            continue
        if not re.match(r"^[a-z][a-z0-9_-]*$", w[i]):
            break
        sub.append(w[i])
        i += 1
    return sub


_SKIP_WORDS = frozenset({
    "cd", "export", "set", "source", ".", "true", ":", "echo", "printf", "sleep", "[", "test",
    "if", "fi", "done", "for", "while", "until", "case", "esac", "EOF",
})


def cmd_title(cmd, _depth=0):
    """A shell command as what it ran, not 'Ran a shell command'."""
    cmd = str(cmd or "")
    masked = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", lambda m: "x" * len(m.group()), cmd)
    cuts = [0] + [x for m in re.finditer(r"&&|\|\||;|\||\n", masked) for x in m.span()] + [len(cmd)]
    for seg, bare in ((cmd[cuts[i]:cuts[i + 1]], masked[cuts[i]:cuts[i + 1]]) for i in range(0, len(cuts), 2)):
        w = [x.strip("'\"()") for x in seg.split()]
        w = [x for x in w if x and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=|^\d?[<>]", x)]
        while w and w[0] in ("do", "then", "else", "!"):
            w = w[1:]
        if not w or w[0] in _SKIP_WORDS or w[:2] in (["command", "-v"], ["command", "-V"]):
            continue
        if _depth < 8 and os.path.basename(w[0]) in SHELLS and len(w) > 2 and w[1] in ("-c", "-lc"):
            return cmd_title(" ".join(w[2:]), _depth + 1)
        w = _strip_runners(w)
        prog = os.path.basename(w[0])
        if prog in ("claude", "codex", "agy"):
            m = re.search(r"(?:^|[\s/])" + prog + r"\s+(" + "|".join(sorted(AGENT_SUBS)) + r")(?=\s|$)", bare)
            return "Ran " + prog + (" " + m.group(1) if m else "")
        return short(" ".join(["Ran", prog] + _extract_sub(prog, w)), 60)
    return "Ran a shell command"


def step_title(name, inp):
    """A tool call as the one-line step the activity list shows: (title, detail)."""
    name = _as_str(name) or "tool"
    inp = _as_dict(inp)
    p = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
    if name in ("Bash", "bash"):
        return inp.get("description") or cmd_title(inp.get("command", "")), inp.get("command", "")
    if name.lower() in ("todowrite", "update_plan"):
        return "Updated the plan", ""
    if name == "ToolSearch":
        return "Looked up tools", inp.get("query", "")
    if name == "Read":
        return f"Read {os.path.basename(p)}", p
    if name in ("Edit", "Write", "NotebookEdit"):
        return f"Edited {os.path.basename(p)}", p
    if name == "Skill":
        return "Loaded skill", inp.get("skill", "")
    if name in ("Task", "Agent"):
        return "Started an agent", inp.get("description", "")
    if name in ("Grep", "Glob"):
        return "Searched files", inp.get("pattern", "")
    if name in ("WebFetch", "WebSearch"):
        return "Searched the web" if name == "WebSearch" else "Fetched a page", inp.get("query") or inp.get("url", "")
    first = next((v for v in inp.values() if isinstance(v, str)), "")
    return name.split("__")[-1].replace("_", " "), first


def clip(s, n=4000, tail=False):
    """Verbose activity's text: newlines kept, capped to head or tail."""
    s = str(s or "").strip("\n")
    if len(s) <= n:
        return s
    return "…" + s[-(n - 1):] if tail else s[: n - 1] + "…"


SCREEN_TALK = {"grep", "rg", "git", "gh", "glab", "sed", "awk", "echo", "printf", "cat", "head", "tail", "ls", "find"}  # these only name a call
HEREDOC = re.compile(r"(<<-?[ \t]*(['\"]?)(\w+)\2[^\n]*)(\n.*?)^[ \t]*\3[ \t]*$", re.S | re.M)
COMMENT = re.compile(r"""('[^']*'|"(?:\\.|[^"\\])*"|\\.)|(?:^|(?<=\s))#[^\n]*""", re.S | re.M)
JSON_ROW = re.compile(r'\A\s*\{\s*"error": |^[ \t]*"(?:terminal|handle|pane_id|tail|draft)": |^[ \t]*"text": ".*"\s*\}\s*\Z', re.M)  # a cut read's JSON, or its error
RUN_BY_SHELL = re.compile(  # what comes before a heredoc of commands
    r"""(?:^|[\s/'"])(?:sh|bash|zsh)(?:\s+-\S+)*['"]?\s*$|^\s*ssh(?:\s+-(?:[opilJF]\s*)?\S+)*\s+[^\s'"-]\S*\s*$""")
JSON_START = re.compile(r"^[ \t]*(?=\{)", re.M)
SCREEN_ID = re.compile(r"(?<![\w/])mc-\w+(?:-\w+)*(?!\w|\.[a-z])|(?<![\w%])%\d+\b")
SCREEN_RULE = re.compile(r"[\s─━═╭╮╰╯│┃|]*(?:[❯›>][\s─━═╭╮╰╯│┃|]*)?")  # a box's edge, or an empty input row
SCREENS_MAX, SCREEN_ROWS, SCREEN_COLS, SCREEN_TAIL = 6, 12, 200, 200


def _heredoc(m):
    """A heredoc without its body, unless a shell runs it."""
    return m[1] + (m[4] if RUN_BY_SHELL.search(re.split(r"[;|&(]", m.string[:m.start()].rsplit("\n", 1)[-1])[-1]) else "")


def _shell_text(cmd):
    """A shell command without its comments and the heredocs it only passes on."""
    return COMMENT.sub(lambda m: m[1] or "", HEREDOC.sub(_heredoc, cmd).replace("\\\n", " "))


def _screen_calls(cmd):
    """The calls in a shell command that read an agent's screen, each as its words. Quoted text and a heredoc only name one, except
    what ssh or `bash -c` runs."""
    lex = shlex.shlex(_shell_text(cmd), posix=True, punctuation_chars=";|&()\n")
    lex.whitespace, lex.commenters, lex.whitespace_split = " \t\r", "", True
    calls: list[list[str]] = [[]]
    try:
        for word in lex:
            if word.strip(";|&()\n") and word not in ("do", "then", "else"):
                calls[-1].append(word)
            else:
                calls.append([])
    except ValueError:  # an open quote: not a command to read anything into
        return []
    found: list[list[str]] = []
    shown = False
    for words in filter(None, calls):
        names, had = [os.path.basename(w) for w in words], len(found)
        if names[0] in SHELLS | {"ssh"}:
            found += _screen_calls(words[-1] if " " in words[-1] else " ".join(words[1:]))  # ssh joins its words too
        elif names[0] not in SCREEN_TALK and ("capture-pane" in names and "tmux" in names or "capture" in names and {"pane.py", "pane"} & set(names)
                                              or " ade terminal read " in f" {' '.join(words)} "):
            found.append(words)
        shown = shown or len(found) > had and not any(w.startswith((">", "1>")) for w in words)
    return found if shown else []  # all sent to a file: what the command printed is something else


def _screen_id(row):
    ids = SCREEN_ID.findall(row)
    return next((i for i in ids if i.startswith("mc-")), ids[0] if ids else "")


def _json_screens(out):
    """The screens in what `ade terminal read` and `pane.py capture --json` print, one JSON object each, whatever is printed around them."""
    found, at, dec = [], 0, json.JSONDecoder()
    while m := JSON_START.search(out, at):
        try:
            d, at = dec.raw_decode(out, m.end())
        except ValueError:
            at = m.end() + 1
            continue
        t = d["terminal"] if isinstance(d.get("terminal"), dict) else d
        rows = t.get("tail") if t is not d else t.get("text")
        sid = _screen_id(f"{t.get('session') or ''} {t.get('pane_id') or t.get('handle') or ''}")
        if sid and isinstance(rows, (str, list)):
            found.append((sid, rows.split("\n") if isinstance(rows, str) else [str(r) for r in rows]))
    return found


def _split_screens(cmd, out):
    """What a call printed, as (session, rows) per screen: one screen when the command names one session, else a loop's
    screens, each under the header it echoes (`== mc-1a2b3c4d`). A screen nothing names is left out."""
    calls = _screen_calls(cmd)
    as_json = {"capture-pane" not in c and ("read" in c or "--json" in c) for c in calls}
    if as_json == {True, False}:
        return []  # a plain screen may show such JSON itself: nothing says which is which
    if as_json == {True} and ((found := _json_screens(out)) or JSON_ROW.search(out)):
        return found  # none in what head or tail cut; jq may print its rows alone, though
    if not calls:
        return []
    named = [SCREEN_ID.findall(" ".join(c)) for c in calls]
    ids = {i for n in named for i in n} if all(named) else set(SCREEN_ID.findall(_shell_text(cmd)))  # those it reads, and a loop's list
    rows = out.split("\n")
    if len(ids) == 1:
        return [(ids.pop(), rows)]
    parts: list[tuple[str, list[str]]] = []
    for row in rows:
        sid = _screen_id(row) if row[:1] in ("=", "-", "#", "*", "[", ">") and len(row) <= 120 else ""
        if sid and (not ids or sid in ids):
            parts.append((sid, []))
        elif parts and not parts[-1][1] and (sid := _screen_id(row)).startswith("mc-") and row.strip() == sid:
            parts[-1] = (sid, [])  # `== %176`, then its session's name
        elif parts:
            parts[-1][1].append(row)
    return parts


def screens_read(cmd, out):
    """The agents' screens a call read, for the app's windows (RunLooks.swift): [{id, text: its last rows, ask: what it asks the user}].
    ponytail: only what the call itself printed; a screen it cut with grep or head may show no question."""
    import ade_common  # noqa: PLC0415 - only a turn that reads a screen pays for the prompt parsers
    seen: dict[str, dict[str, str]] = {}
    for sid, raw in _split_screens(cmd, out):
        # a capture with colours: a dim suggestion in the input box isn't typed text, so screen_line drops it
        rows = [clip(ade_common.screen_line(r).rstrip(), SCREEN_COLS) for r in "\n".join(raw).rstrip().split("\n")[-SCREEN_TAIL:]]
        state: dict[str, Any] = {}
        with contextlib.suppress(Exception):  # another CLI's screen, cut anywhere: a window is never worth the turn
            state = ade_common.screen_state(rows)
        full = [r for r in rows if r.strip()]
        body = [r for r in full[:ade_common.footer_start(full)] if not SCREEN_RULE.fullmatch(r)][-SCREEN_ROWS:]
        if not body:
            continue
        ask = ""
        if state.get("state") == "waiting_for_user":
            ask = (state.get("ask") or {}).get("text") or next((r.strip(" ⏺●•│") for r in reversed(body) if r.rstrip(" │").endswith("?")), "") or "Waiting for an answer"
        seen[sid] = {"id": sid, "text": "\n".join(body), "ask": short(ask, 200)}
    kept = sorted(seen, key=lambda k: bool(seen[k]["ask"]))[-SCREENS_MAX:]  # over the limit, one that asks stays before a newer one that doesn't
    return [s for k, s in seen.items() if k in kept]


def shell_command(name, inp):
    """The command a shell tool's call runs; "" for every other tool."""
    return inp["command"] if name in ("Bash", "bash") and isinstance(inp, dict) and isinstance(inp.get("command"), str) else ""


def full_input(name, inp):
    """A tool call's whole input for verbose activity."""
    if cmd := shell_command(name, inp):
        return clip(cmd)
    return clip(json.dumps(inp, ensure_ascii=False)) if inp else ""


def call(name, inp):
    """A tool call the way Claude Code prints it: Bash(git status), Read(scripts/chat.py)."""
    name = _as_str(name) or "tool"
    inp = _as_dict(inp)
    a = (
        inp.get("command") or inp.get("file_path") or inp.get("path") or inp.get("pattern")
        or inp.get("query") or inp.get("url") or inp.get("skill") or inp.get("description")
        or next((v for v in inp.values() if isinstance(v, str)), "")
    )
    return f"{name.split('__')[-1]}({short(a, 100)})"


def codex_base(thread):
    """The thread's (input, output) token totals so far, from its rollout's last token_count; None if unread."""
    try:
        f = _codex_rollout(thread)
        with open(f, "rb") as fh:
            fh.seek(max(0, os.path.getsize(f) - (1 << 20)))
            for line in reversed(fh.read().splitlines()):
                if b'"token_count"' in line:
                    with contextlib.suppress(ValueError):
                        t = ((json.loads(line).get("payload") or {}).get("info") or {}).get("total_token_usage") or {}
                        if isinstance(t.get("input_tokens"), int):
                            return t["input_tokens"], t.get("output_tokens") or 0
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None


def codex_usage(thread, total=None):
    """(context, window) from the thread's rollout log, else (None, None)."""
    if not thread:
        return None, None
    try:
        f = _codex_rollout(thread)
        with open(f, "rb") as fh:
            fh.seek(max(0, os.path.getsize(f) - (1 << 20)))
            lines = fh.read().splitlines()
        for line in reversed(lines):
            if b'"token_count"' not in line:
                continue
            try:
                p = json.loads(line).get("payload") or {}
            except ValueError:
                continue
            info = p.get("info") if p.get("type") == "token_count" else None
            if info and (info.get("last_token_usage") or {}).get("total_tokens"):
                if total is not None and (info.get("total_token_usage") or {}).get("input_tokens") != total:
                    return None, None
                w = info.get("model_context_window")
                return info["last_token_usage"]["total_tokens"], w if isinstance(w, int) and w > 0 else None
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None, None


class Norm:
    """Each harness's JSON lines -> the app's events."""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.images: list[str] = []
        self.stored: list[dict[str, Any]] = []  # the files this message attached, its images among them
        self.unfinished = False  # an image turn's CLI exited cleanly with no final event
        self.plain_exit = False  # ended with no result, in a way that is no lost session unless the CLI's words say so
        self.acted = False  # emitted assistant text, tool steps, plan, or background shells
        self.pending_done: dict[str, Any] | None = None
        self.last_failure = ""  # its last failed event's words: Codex can send two, and `pending_done` keeps the first
        self.last_error = ""  # structured error detail for the most recent failed `done` event
        self.image_marker = ""
        self.image_refused = False  # the reply held the marker, in any of its messages
        self.image_partial = ""
        self.msg_t = None
        self.chars = 0
        self.out, self.msg_out = 0, 0
        self.last_tps = 0.0
        self.context = 0
        self.window = None
        self.tin = self.tout = 0
        self.cost = None
        self.base = (0, 0)
        self.thread = None
        self.text = ""
        self.reply = None
        self.cmds: dict[Any, str] = {}
        self.reads: dict[Any, str] = {}  # the steps going now that read agents' screens: id -> the command
        self.shells: dict[str, dict[str, Any]] = {}
        self.running: list[tuple[Any, str]] = []
        self.musing = None
        self.mused = None
        self.plan_t0 = self.plan_last = None
        self.plan_k = self.plan_base = self.plan_obs = 0
        self.plan_keys = None
        self.gem_open = False
        self.denials: list = []
        self.agy_commands: dict[int, dict] = {}
        self.agy_empty_failures: set[int] = set()
        self.agy_finished: set[int] = set()
        self.agy_ambiguous = False
        self.error: Any = None
        self.saw_stdout = False  # anything on stdout in any run of this attempt: it may have done work
        self.never_ran_rc: int | None = None
        self.resumed = ""  # the session this run was asked to resume
        self.notice = ""  # agy's last error event: it may go on after one, so only a run that ends with no reply and no work done failed by it

    def note_error(self, detail: str) -> None:
        """Append a structured error detail to `self.error` without clobbering earlier fallback signals."""
        if not detail:
            return
        prev = str(self.error or "")
        if not prev:
            self.error = detail
        elif detail not in prev:
            self.error = f"{prev}\n{detail}"

    def more(self, e, shell="", **kw):
        """A step's event, with the agents' screens it read (`shell`: the command it runs), and verbose activity's `input` or `full`."""
        key = _step_id(e.get("id"))
        if "id" in e:
            e["id"] = key
        if isinstance(shell, str) and _screen_calls(shell):
            self.reads[key] = shell
        elif "full" in kw:
            cmd, out = self.reads.pop(key, ""), str(kw["full"] or "")
            if cmd and e["ok"] and (screens := screens_read(cmd, out)):
                e["screens"] = screens
            kw["full"] = clip(out, tail=True)
        if self.verbose:
            e.update({k: v for k, v in kw.items() if v})
        return e

    def plan(self, items):
        n, k, t, keys = len(items), sum(1 for _, st, _ in items if st == "completed"), time.time(), [x for x, _, _ in items]
        if self.plan_t0 is None or k < self.plan_k or keys != self.plan_keys:
            self.plan_t0, self.plan_base, self.plan_last, self.plan_obs, self.plan_keys = t, k, None, 0, keys
        elif k > self.plan_k:
            self.plan_last, self.plan_obs = t, self.plan_obs + 1
        self.plan_k = k
        on = next((now or x for x, st, now in items if st == "in_progress"), None) or next((x for x, st, _ in items if st != "completed"), "")
        eta = None
        if self.plan_obs >= 2 and k < n and self.plan_last is not None and self.plan_t0 is not None:
            eta = round((self.plan_last - self.plan_t0) / (k - self.plan_base) * (n - k) - (t - self.plan_last))
            eta = eta if eta > 0 else None
        return [{"e": "plan", "done": k, "total": n, "title": short(on, 80), "eta": eta}]

    def todos(self, todos):
        return self.plan([(_as_str(x.get("content")), _as_str(x.get("status")), _as_str(x.get("activeForm")) or None)
                          for x in _as_list(todos) if isinstance(x, dict) and x.get("status") != "cancelled"])

    def think(self, s):
        return [{"e": "think", "delta": s}] if self.verbose and s else []

    def phrase(self, evs):
        for e in evs:
            if e["e"] == "status" and e["text"] in THINK_STATUS:
                if self.musing is None:
                    self.musing = random.choice([p for p in THINKING if p != self.mused])
                    self.mused = self.musing
                e["text"], e["thinking"] = self.musing, True
            elif e["e"] in ("status", "step", "text", "text_reset", "done"):
                self.musing = None
        return evs

    def track(self, evs):
        out = []
        for e in evs:
            out.append(e)
            if e["e"] in ("step", "step_done", "text", "bg", "plan"):
                self.acted = True
            if e["e"] == "step":
                self.running.append((e["id"], e["title"]))
            elif e["e"] == "step_done":
                self.running = [s for s in self.running if s[0] != e["id"]]
                out.append({"e": "status", "text": self.running[-1][1] if self.running else "Thinking"})
            elif e["e"] == "text_reset":
                out.append({"e": "status", "text": "Writing a reply"})
            elif e["e"] == "done":
                self.running = []
        return out

    @staticmethod
    def whole(text):
        return [{"e": "text_reset"}, {"e": "text", "delta": text, "whole": True}]

    def usage(self, u):
        if not isinstance(u, dict):
            return 0
        return _as_int(u.get("input_tokens")) + _as_int(u.get("cache_read_input_tokens")) + _as_int(u.get("cache_creation_input_tokens"))

    def _claude_system(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        sub = d.get("subtype")
        if sub == "status" and d.get("status"):
            return [{"e": "status", "text": str(d["status"]).capitalize()}]
        if sub == "task_started" and d.get("is_backgrounded") and isinstance(tid := d.get("task_id"), str) and tid:
            tuid = _step_id(d.get("tool_use_id"))
            self.shells[tid] = {
                "id": tid, "title": _as_str(d.get("description")) or "Background shell",
                "cmd": self.cmds.get(tuid if tuid is not None else "", ""), "started": time.time(),
            }
            return [{"e": "bg", "shells": list(self.shells.values())}]
        if sub == "background_tasks_changed":
            live = {x["task_id"] for x in _as_list(d.get("tasks")) if isinstance(x, dict) and isinstance(x.get("task_id"), str)}
            self.shells = {k: v for k, v in self.shells.items() if k in live}
            return [{"e": "bg", "shells": list(self.shells.values())}]
        if sub == "compact_boundary":
            self.context = _as_int(_as_dict(d.get("compact_metadata")).get("post_tokens"))
            return [{"e": "usage", "context": self.context}]
        return []

    def _claude_stream(self, ev: dict[str, Any]) -> list[dict[str, Any]]:
        et = ev.get("type")
        out: list[dict[str, Any]] = []
        if et == "message_start":
            self.msg_t, self.chars = time.time(), 0
            self.out, self.msg_out = self.out + self.msg_out, 0
            self.context = self.usage(_as_dict(ev.get("message")).get("usage")) or self.context
            out.append({"e": "usage", "context": self.context})
        elif et == "content_block_start" and _as_dict(ev.get("content_block")).get("type") == "text":
            out.append({"e": "text_reset"})
        elif et == "content_block_delta" and isinstance(ev.get("delta"), dict):
            dl = ev["delta"]
            s = _as_str(dl.get("text")) or _as_str(dl.get("thinking")) or _as_str(dl.get("partial_json"))
            self.chars += len(s)
            if dl.get("type") == "text_delta":
                out.append({"e": "text", "delta": s})
            elif dl.get("type") == "thinking_delta":
                out.append({"e": "status", "text": "Thinking"})
                out += self.think(s)
            if self.msg_t and time.time() - self.last_tps > 0.5:
                self.last_tps = time.time()
                out.append({"e": "usage", "tps": round(self.chars / 4 / max(time.time() - self.msg_t, 0.2), 1),
                            "out": self.out + max(self.msg_out, self.chars // 4)})
        elif et == "message_delta" and self.msg_t:
            n = self.msg_out = _as_int(_as_dict(ev.get("usage")).get("output_tokens"))
            out.append({"e": "usage", "tps": round(n / max(time.time() - self.msg_t, 0.2), 1), "out": self.out + n})
        return out

    def _claude_assistant(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for c in _as_list(_as_dict(d.get("message")).get("content")):
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                inp = _as_dict(c.get("input"))
                raw_cid = _step_id(c.get("id"))
                cid: str | int = "" if raw_cid is None else raw_cid
                cname = _as_str(c.get("name")) or "tool"
                self.cmds[cid] = _as_str(inp.get("command"))
                title, detail = step_title(cname, inp)
                out.append(self.more({"e": "step", "id": cid, "title": short(title, 80), "detail": short(detail), "call": call(cname, inp)},
                                     shell=shell_command(cname, inp), input=full_input(cname, inp)))
                if cname == "TodoWrite" and not d.get("parent_tool_use_id"):
                    out += self.todos(inp.get("todos"))
            elif c.get("type") == "text":
                self.text = _as_str(c.get("text"))
        return out

    def _claude_result(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        mu = _as_dict(next(iter(_as_dict(d.get("modelUsage")).values()), None))
        self.window = _as_int(mu.get("contextWindow")) or self.window
        u = _as_dict(d.get("usage"))
        self.tin = self.tin + self.usage(u)
        self.tout = self.tout + _as_int(u.get("output_tokens"))
        if isinstance(d.get("total_cost_usd"), int | float) and not isinstance(d.get("total_cost_usd"), bool):
            self.cost = (self.cost or 0) + d["total_cost_usd"]
        raw_denials = d.get("permission_denials")
        self.denials = raw_denials if isinstance(raw_denials, list) else []
        errors = d.get("errors") if d.get("is_error") else None  # one that never started has no result, only these
        said = ("\n".join(s for x in errors if (s := said_text(x).strip())) if isinstance(errors, list) else said_text(errors))
        return [{"e": "done", "ok": not d.get("is_error"), "text": said_text(d.get("result")) or said or self.text,
                 "context": self.context, "window": self.window, "ms": d.get("duration_ms")}]

    def claude(self, d):
        t = d.get("type")
        if t == "system":
            return self._claude_system(d)
        if t == "stream_event" and isinstance(d.get("event"), dict):
            return self._claude_stream(d["event"])
        if t == "assistant":
            return self._claude_assistant(d)
        if t == "user" and isinstance(content := _as_dict(d.get("message")).get("content"), list):
            out: list[dict[str, Any]] = []
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    res = c.get("content")
                    if isinstance(res, list):
                        res = _blocks_text(res)
                    out.append(self.more({"e": "step_done", "id": c.get("tool_use_id"), "ok": not c.get("is_error"), "out": short(res or "", 120)}, full=res))
            return out
        if t == "result":
            return self._claude_result(d)
        return []

    def _codex_denial(self, item):
        kind = item.get("type")
        if kind == "mcp_tool_call" and item.get("server") == "chief" and item.get("tool") == "chief_read":
            result = item.get("result")
            if isinstance(result, dict) and result.get("structured_content") == {"approval_required": True}:
                self.denials.append({"tool_name": "Bash", "tool_input": item.get("arguments")})
        elif kind == "command_execution" and item.get("status") == "denied":
            self.denials.append({"tool_name": "Bash", "tool_input": {"command": item.get("command")}})
        elif kind == "file_change" and item.get("status") == "denied":
            self.denials.append({"tool_name": "Edit", "tool_input": {"changes": item.get("changes")}})

    def _codex_item(self, t: str, it: dict[str, Any]) -> list[dict[str, Any]]:
        itype = it.get("type")
        if t == "item.started" and itype == "command_execution":
            if not it.get("command") or it.get("id") is None:
                return []
            cmd = str(it["command"]).split(" -lc ", 1)[-1].strip("'")
            return [self.more({"e": "step", "id": it["id"], "title": cmd_title(cmd), "detail": short(cmd), "call": f"Bash({short(cmd, 100)})"}, shell=str(it["command"]), input=clip(cmd))]
        if t == "item.completed" and itype == "command_execution":
            return [self.more({"e": "step_done", "id": it.get("id"), "ok": it.get("exit_code") == 0, "out": short(it.get("aggregated_output") or "", 120)},
                              full=it.get("aggregated_output"))]
        if t == "item.completed" and itype == "reasoning":
            return self.think(_as_str(it.get("text")))
        if t == "item.completed" and itype == "agent_message":
            self.text = _as_str(it.get("text"))
            return self.whole(self.text)
        if itype == "todo_list" and t in ("item.started", "item.updated", "item.completed"):
            return self.plan([(_as_str(x.get("text")), "completed" if x.get("completed") else "", None) for x in _as_list(it.get("items")) if isinstance(x, dict)])
        if itype in ("mcp_tool_call", "web_search") and t in ("item.started", "item.completed"):
            mcp = itype == "mcp_tool_call"
            title, detail = ((_as_str(it.get("tool")) or "tool").replace("_", " "), _as_str(it.get("server"))) if mcp else ("Searched the web", _as_str(it.get("query")))
            if t == "item.started":
                return [{"e": "step", "id": _step_id(it.get("id")), "title": short(title, 80), "detail": short(detail)}]
            res = it.get("error") or it.get("result") or ""
            return [{"e": "step_done", "id": _step_id(it.get("id")), "ok": it.get("status") != "failed" and not it.get("error"),
                     "out": short(res if isinstance(res, str) else json.dumps(res), 120)}]
        if t == "item.completed" and itype == "file_change":
            names = [os.path.basename(p) for c in _as_list(it.get("changes")) if isinstance(c, dict) and (p := _as_str(c.get("path")))]
            fid = _step_id(it.get("id"))
            return [{"e": "step", "id": fid, "title": short("Edited " + (", ".join(names) or "files"), 80), "detail": ""},
                    {"e": "step_done", "id": fid, "ok": it.get("status") != "failed", "out": ""}]
        if t == "item.started":
            return [{"e": "status", "text": str(itype or "working").replace("_", " ").capitalize()}]
        return []

    def codex(self, d):
        t = d.get("type")
        it = _as_dict(d.get("item"))
        if t == "thread.started":
            self.thread = _as_str(d.get("thread_id")) or self.thread
            return []
        if t in ("item.started", "item.updated", "item.completed"):
            if t == "item.completed" and it.get("status") in ("failed", "denied"):
                self._codex_denial(it)
            return self._codex_item(t, it)
        if t == "error" and str(d.get("message") or "").startswith("Reconnecting"):
            return [{"e": "status", "text": short(d["message"], 80)}]
        if t == "turn.completed":
            u = _as_dict(d.get("usage"))
            raw_total = u.get("input_tokens")
            total = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else None
            if self.base is not None and total and total >= self.base[0]:
                raw_out = u.get("output_tokens")
                out_tok = raw_out if isinstance(raw_out, int) and not isinstance(raw_out, bool) else None
                self.tin = total - self.base[0]
                if out_tok is not None and out_tok >= self.base[1]:
                    self.tout = out_tok - self.base[1]
            ctx, self.window = codex_usage(self.thread, total)
            if ctx is None and self.thread:
                time.sleep(0.1)
                ctx, self.window = codex_usage(self.thread, total)
            self.context = ctx or 0
            return [{"e": "done", "ok": True, "text": self.text, "context": self.context, "window": self.window, "ms": None}]
        if t in ("turn.failed", "error"):
            raw_err = d.get("error") or d.get("message")
            detail = reason_text(raw_err) if isinstance(raw_err, dict | list) else ""
            self.last_error = detail
            self.note_error(detail)
            text = said_text(d.get("error")) or said_text(d.get("message")) or "Codex failed"
            return [{"e": "done", "ok": False, "text": text, "context": self.context, "window": self.window, "ms": None}]
        return []

    def opencode(self, d):
        t, pt, out = d.get("type"), _as_dict(d.get("part")), []
        if t == "tool_use":
            st = _as_dict(pt.get("state"))
            tool, inp = _as_str(pt.get("tool")) or "tool", _as_dict(st.get("input"))
            title, detail = step_title(tool.capitalize(), inp)
            res = _output_text(st.get("output")) or said_text(st.get("error"))
            out += [self.more({"e": "step", "id": pt.get("id"), "title": short(st.get("title") or title, 80), "detail": short(detail)},
                              shell=shell_command(tool, inp), input=full_input(tool, inp)),
                    self.more({"e": "step_done", "id": pt.get("id"), "ok": st.get("status") == "completed", "out": short(res, 120)}, full=res)]
            if tool == "todowrite":
                out += self.todos(inp.get("todos"))
        elif t == "text":
            self.text = _as_str(pt.get("text"))
            out += self.whole(self.text)
        elif t == "reasoning":
            out.append({"e": "status", "text": "Thinking"})
            out += self.think(_as_str(pt.get("text")))
        elif t == "step_finish":
            tk = _as_dict(pt.get("tokens"))
            cache = _as_dict(tk.get("cache"))
            read = _as_int(tk.get("input")) + _as_int(cache.get("read")) + _as_int(cache.get("write"))
            self.context = read or self.context
            self.tin, self.tout = self.tin + read, self.tout + _as_int(tk.get("output"))
            out.append({"e": "usage", "context": self.context})
        elif t == "error":
            out.append({"e": "done", "ok": False, "text": _opencode_error(d), "context": self.context, "window": None, "ms": None})
        return out

    def gemini(self, d):
        t = d.get("type")
        out: list[dict[str, Any]] = []
        if t == "init":
            self.gem_open = False
        elif t == "message" and d.get("role") == "assistant":
            s = _as_str(d.get("content"))
            if not d.get("delta") or not self.gem_open:
                self.text, self.gem_open = "", True
                out.append({"e": "text_reset"})
            self.text += s
            out.append({"e": "text", "delta": s})
        elif t == "tool_use":
            self.gem_open = False
            name, inp = _as_str(d.get("tool_name")) or "tool", _as_dict(d.get("parameters"))
            if isinstance(inp.get("include"), list):
                inp = {**inp, "path": " ".join(map(str, inp["include"]))}
            name = GEMINI_TOOLS.get(name, name)
            title, detail = step_title(name, inp)
            out.append(self.more({"e": "step", "id": d.get("tool_id"), "title": short(title, 80), "detail": short(detail), "call": call(name, inp)},
                                 shell=shell_command(name, inp), input=full_input(name, inp)))
        elif t == "tool_result":
            r = _output_text(d.get("output")) or said_text(d.get("error"))
            out.append(self.more({"e": "step_done", "id": d.get("tool_id"), "ok": d.get("status") == "success", "out": short(r, 120)}, full=r))
        elif t == "error" and d.get("severity") != "error":
            out.append({"e": "status", "text": short(said_text(d.get("message")) or said_text(d.get("error")), 80)})
        elif t == "error":
            self.error = said_text(d.get("message")) or said_text(d.get("error")) or None
        elif t == "result":
            st = _as_dict(d.get("stats"))
            self.tin, self.tout = self.tin + _as_int(st.get("input_tokens")), self.tout + _as_int(st.get("output_tokens"))
            ok = d.get("status") == "success"
            text = self.text if ok else said_text(d.get("error")) or said_text(getattr(self, "error", None)) or self.text or "Gemini CLI failed"
            out.append({"e": "done", "ok": ok, "text": text, "context": self.context, "window": None, "ms": st.get("duration_ms")})
        return out

    def _agy_denied(self, action):
        name = action.get("action")
        params = action.get("parameters")
        cmd = action.get("command") or (params.get("CommandLine") if isinstance(params, dict) else None)
        # Approved shell calls run in the chat directory. Never silently change the requested cwd.
        cwd = action.get("cwd") or action.get("Cwd") or (params.get("Cwd") if isinstance(params, dict) else None)
        if not cwd and name in ("command", "run_command") and isinstance(cmd, str):
            self.denials.append({"tool_name": "Bash", "tool_input": {"command": cmd}})
        else:
            self.denials.append({"tool_name": name or "tool", "tool_input": action})

    def _agy_command_step(self, step, args, info):
        """Keep raw inputs, never the clipped display string. A summary may omit the entire command."""
        index = step.get("step_index")
        if type(index) is not int:
            self.agy_ambiguous = True
            return args if index is None else None
        previous = self.agy_commands.get(index, {})
        if index in self.agy_finished or any(k in previous and previous[k] != v for k, v in args.items()):
            self.agy_ambiguous = True
            self.agy_finished.add(index)
            return None
        params = self.agy_commands[index] = {**previous, **args}
        # agy also reports a denied command as ACTIVE → DONE with identical inputs
        # and no output field. Only a single final command denial can confirm that case.
        state = step.get("state")
        if state in ("DONE", "ERROR"):
            self.agy_finished.add(index)
        if info.get("output") or info.get("error"):
            self.agy_ambiguous = True
        elif state == "ERROR" or (state == "DONE" and "output" not in info and previous and previous == args):
            self.agy_empty_failures.add(index)
        elif state != "ACTIVE" or previous:
            self.agy_ambiguous = True
        return params

    def _agy_match(self, action, single):
        params = action.get("parameters") or {}
        if single and not self.agy_ambiguous and len(self.agy_commands) == 1 and self.agy_empty_failures and isinstance(params, dict):
            step = next(iter(self.agy_commands.values()))
            cmd = step.get("CommandLine")
            if (cmd and action.get("command", cmd) == cmd and params.get("CommandLine", cmd) == cmd
                    and not (step.get("Cwd") and "Cwd" in params and step["Cwd"] != params["Cwd"])):
                return {**action, "parameters": {**step, **params}}
        self.denials.append({"tool_name": "run_command", "tool_input": action})
        return None

    def _agy_summary(self, denied):
        # An explicit permission error has richer details (including cwd) than the summary.
        commands = ("command", "run_command")
        recorded = {"Bash" if d["tool_name"] in commands else d["tool_name"] for d in self.denials}
        single = sum(a.get("action") in commands for a in denied) == 1
        for action in denied:
            name = action.get("action")
            tool = "Bash" if name in commands else str(name)
            if name in commands:
                params = action.get("parameters") or {}
                cwd = action.get("cwd") or action.get("Cwd") or (isinstance(params, dict) and params.get("Cwd"))
                if "Bash" in recorded:
                    if cwd:  # A summary can add a directory missing from the permission error.
                        for item in self.denials:
                            if item["tool_name"] == "Bash":
                                item.update(tool_name="run_command", tool_input={**item["tool_input"], "Cwd": cwd})
                    continue
                if self.agy_commands:
                    action = self._agy_match(action, single)
                    if action is None:
                        continue
            elif tool in recorded:
                continue
            self._agy_denied(action)

    def _agy_tool(self, step: dict[str, Any]) -> list[dict[str, Any]]:
        self.gem_open = False
        info = _as_dict(step.get("tool_info"))
        name, args = _as_str(step.get("tool_name")) or _as_str(info.get("name")) or "tool", _as_dict(info.get("parameters"))
        inputs = self._agy_command_step(step, args, info) if name == "run_command" else args
        error = info.get("error")
        if (step.get("state") == "ERROR" and isinstance(error, dict)
                and str(error.get("message")).startswith("permission check failed for ")):
            if inputs is None:
                self.denials.append({"tool_name": name, "tool_input": args})
            else:
                self._agy_denied({"action": name, "parameters": inputs})
        args = {"command": args.get("CommandLine", "")} if name == "run_command" else args
        title, detail = step_title("Bash" if name == "run_command" else name, args)
        ident = f"agy-{step.get('step_index')}"
        if step.get("state") == "ACTIVE":
            return [self.more({"e": "step", "id": ident, "title": short(title, 80), "detail": short(detail or json.dumps(args)),
                               "call": call("Bash" if name == "run_command" else name, args)},
                              shell=str(args.get("command") or "") if name == "run_command" else "", input=clip(json.dumps(args)))]
        if step.get("state") in ("DONE", "ERROR"):
            result = _output_text(info.get("output")) or said_text(info.get("error"))
            ok = step.get("state") == "DONE" and not info.get("error") and (name != "run_command" or "exited with code 0" in result.lower())
            return [self.more({"e": "step_done", "id": ident, "ok": ok, "out": short(result, 120)}, full=result)]
        return []

    def agy(self, d):
        event = d.get("event")
        out: list[dict[str, Any]] = []
        step = _as_dict(d.get("step_update"))
        if event == "init":
            self.gem_open = False
            self.agy_commands.clear()
            self.agy_empty_failures.clear()
            self.agy_finished.clear()
            self.agy_ambiguous = False
        elif event == "step_update" and step.get("step_type") == "agent_response":
            delta = _as_str(step.get("text_delta"))
            if delta:
                if not self.gem_open:
                    self.text, self.gem_open = "", True
                    out.append({"e": "text_reset"})
                self.text += delta
                out.append({"e": "text", "delta": delta})
            usage = _as_dict(step.get("usage"))
            if usage:
                read, wrote = _as_int(usage.get("input_tokens")) + _as_int(usage.get("cache_read_tokens")), _as_int(usage.get("output_tokens"))
                self.context, self.tin, self.tout = read or self.context, self.tin + read, self.tout + wrote
                out.append({"e": "usage", "context": self.context})
        elif event == "step_update" and step.get("step_type") == "tool":
            return self._agy_tool(step)
        elif event == "result":
            res = _as_dict(d.get("result"))
            raw = res.get("denied_actions")
            denied = [a if isinstance(a, dict) else {"action": "unknown"} for a in raw] if isinstance(raw, list) else []
            self._agy_summary(denied)
            resp = res.get("response")
            reply = resp if (isinstance(resp, str) and resp.strip()) else (self.text or resp or "")
            has_reply = bool(reply.strip()) if isinstance(reply, str) else bool(reply)
            ok = res.get("status") == "SUCCESS" and (has_reply or not denied)  # a denied call has its card: never hide the reply
            duration = res.get("duration_seconds")
            raw_err = res.get("error")
            detail = reason_text(raw_err) if not ok and isinstance(raw_err, dict | list) else ""
            self.last_error = detail
            self.note_error(detail)
            reason = said_text(raw_err) or ("agy was denied permission for " + ", ".join(str(x.get("action") or "a tool") for x in denied) if denied else "")
            ms = round(duration * 1000) if isinstance(duration, int | float) and not isinstance(duration, bool) and math.isfinite(duration * 1000) else None
            out.append({"e": "done", "ok": ok, "text": reply if ok else reason or reply or "agy failed",
                        "context": self.context, "window": None, "ms": ms})
        elif event == "error":
            said = next(filter(None, (said_text(d.get(k)).strip() for k in ("message", "error"))), "")
            self.notice = said or self.notice
            out.append({"e": "status", "text": short(said or "agy error", 80)})
        return out

    def pi(self, d):
        t = d.get("type")
        out: list[dict[str, Any]] = []
        m, ev = _as_dict(d.get("message")), _as_dict(d.get("assistantMessageEvent"))
        if t == "message_update" and ev.get("type") == "text_start":
            out.append({"e": "text_reset"})
        elif t == "message_update" and ev.get("type") == "text_delta":
            out.append({"e": "text", "delta": _as_str(ev.get("delta"))})
        elif t == "message_update" and ev.get("type") == "thinking_delta":
            out.append({"e": "status", "text": "Thinking"})
            out += self.think(_as_str(ev.get("delta")))
        elif t == "message_end" and m.get("role") == "assistant":
            u = _as_dict(m.get("usage"))
            read = _as_int(u.get("input")) + _as_int(u.get("cacheRead")) + _as_int(u.get("cacheWrite"))
            self.context = read or self.context
            self.tin, self.tout = self.tin + read, self.tout + _as_int(u.get("output"))
            self.text = "".join(_as_str(c.get("text")) for c in _as_list(m.get("content")) if isinstance(c, dict) and c.get("type") == "text") or self.text
            if m.get("stopReason") in ("error", "aborted"):
                self.error = said_text(m.get("errorMessage")) or _as_str(m.get("stopReason"))
            out.append({"e": "usage", "context": self.context})
        elif t == "tool_execution_start":
            tool, args = _as_str(d.get("toolName")) or "tool", _as_dict(d.get("args"))
            title, detail = step_title(tool.capitalize(), args)
            out.append(self.more({"e": "step", "id": d.get("toolCallId"), "title": short(title, 80), "detail": short(detail)},
                                 shell=shell_command(tool, args), input=full_input(tool, args)))
        elif t == "tool_execution_end":
            r = d.get("result")
            r = _blocks_text(r.get("content")) if isinstance(r, dict) else str(r or "")
            out.append(self.more({"e": "step_done", "id": d.get("toolCallId"), "ok": not d.get("isError"), "out": short(r, 120)}, full=r))
        elif t == "agent_end":
            err = getattr(self, "error", None)
            out.append({"e": "done", "ok": not err, "text": err or self.text, "context": self.context, "window": None, "ms": None})
        return out
