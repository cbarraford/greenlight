#!/usr/bin/env python3
"""log_view: the agent log view's extras (All output, app/dashboard.html): what the sessions cost, and a log you can share.

    log_view.py usage PATH        one JSON line: tokens (and an estimated cost) of the agent sessions that ran in PATH
    log_view.py redact < text     one JSON line: {text, removed}: the text with private details replaced by placeholders

Usage reads the sessions' own transcripts: Claude Code's message usage (deduplicated by message id, since a streamed message
repeats it), Codex's last token_count per rollout, and Antigravity's planner steps. Cost is only for Claude models in PRICES, from list prices per million
tokens, so it is an estimate and is labelled one; Codex reports tokens only, and nothing is invented for it.
Redaction runs audit.py's secret and personal-data patterns, the owner's leak.re terms, this account's name, and paths,
hosts and URLs.
Stdlib only.
"""
from __future__ import annotations

import contextlib
import getpass
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit  # noqa: E402
import diag  # noqa: E402

# USD per million tokens: (input, output, cache read). A cache write is billed at 1.25x input (the 5-minute TTL Claude Code uses).
PRICES = (  # the first prefix that matches a model id wins: keep the longer ids first
    ("claude-fable-5-2", (8.0, 40.0, 0.20)),
    ("claude-mythos-5-2", (8.0, 40.0, 0.20)),
    ("claude-fable-5-1", (10.0, 50.0, 0.25)),
    ("claude-mythos-5-1", (10.0, 50.0, 0.25)),
    ("claude-fable-5", (10.0, 50.0, 1.00)),
    ("claude-mythos-5", (10.0, 50.0, 1.00)),
    ("claude-opus-5-6", (4.0, 20.0, 0.20)),
    ("claude-opus-5-5", (4.0, 20.0, 0.20)),
    ("claude-opus-5", (5.0, 25.0, 0.50)),
    ("claude-opus-4", (5.0, 25.0, 0.50)),
    ("claude-sonnet-5-6", (2.0, 10.0, 0.10)),
    ("claude-sonnet-5-5", (2.0, 10.0, 0.10)),
    ("claude-sonnet-5", (2.0, 10.0, 0.20)),
    ("claude-sonnet-4", (3.0, 15.0, 0.30)),
    ("claude-haiku-5-5", (0.10, 0.50, 0.01)),
    ("claude-haiku-4", (1.0, 5.0, 0.10)),
)
LONG_PROMPT = 100_000  # a Haiku 5.5 request with more prompt tokens than this (cache included) is billed at HAIKU_LONG
HAIKU_LONG = (0.50, 2.50, 0.05)
CACHE_WRITE = 1.25
CACHE_VERSION = 4  # request-blob lines no longer read as replies missing their usage
CACHE_DAYS = 14  # a transcript nobody polled this long leaves the usage cache
CACHE_TOUCH = 86400  # an unchanged entry's last-seen time is refreshed (and the cache rewritten) at most this often
TAIL = 512 << 20  # a first read of a transcript past this size starts this far from its end; later reads go on from there


def price(model: str, prompt: int = 0) -> tuple[float, float, float] | None:
    m = (model or "").lower()
    if prompt > LONG_PROMPT and m.startswith("claude-haiku-5-5"):
        return HAIKU_LONG
    return next((p for k, p in PRICES if m.startswith(k)), None)


def _num(x: Any) -> int:
    return int(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 else 0


def _read(path: Path, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """The usage-bearing JSON lines from byte `offset` on, and the offset after the last whole line (a line still being
    written is read next time). A first read of a huge file starts TAIL bytes from its end."""
    objs: list[dict[str, Any]] = []
    try:
        with path.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if offset == 0 and size > TAIL:
                fh.seek(size - TAIL)
                offset = size - TAIL + len(fh.readline())  # the cut first line
            else:
                fh.seek(offset)
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                if b'"assistant"' in raw or b'"usage"' in raw or b'"token_count"' in raw or b'"turn_context"' in raw or b'"PLANNER_RESPONSE"' in raw:
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(d, dict):
                        objs.append(d)
    except OSError:
        pass
    return objs, offset


def _contrib(model: str, u: dict[str, Any]) -> tuple[int, int, int, int, float | None]:
    i, o = _num(u.get("input_tokens")), _num(u.get("output_tokens"))
    cr, cw = _num(u.get("cache_read_input_tokens")), _num(u.get("cache_creation_input_tokens"))
    p = price(model, i + cr + cw)
    cost = None if p is None else (i * p[0] + cw * p[0] * CACHE_WRITE + cr * p[2] + o * p[1]) / 1e6 * 100
    return i + cr + cw, o, cr, cw, cost


def _tokens_known(row: Any) -> bool:
    return isinstance(row, dict) and all(type(row.get(k)) is int and row[k] >= 0 for k in ("input_tokens", "output_tokens"))


def agy_scan(path: Path, st: dict[str, Any] | None = None) -> dict[str, Any]:
    """Antigravity reports uncached input per planner step. A repeated step replaces its earlier reading."""
    st = st or {"offset": 0, "steps": {}}
    rows, st["offset"] = _read(path, st["offset"])
    steps = st["steps"]
    for row in rows:
        if row.get("type") != "PLANNER_RESPONSE":
            continue
        index = row.get("step_index")
        key = str(index) if type(index) is int else f"#{len(steps)}"
        if _tokens_known(row):
            cr = _num(row.get("cache_read_tokens"))
            steps[key] = [row["input_tokens"] + cr, row["output_tokens"], cr, str(row.get("model") or "")]
        else:
            steps.setdefault(key, None)
    return st


def _agy_out(st: dict[str, Any]) -> dict[str, Any]:
    steps = [v for v in st["steps"].values() if v]
    return {"in": sum(v[0] for v in steps), "out": sum(v[1] for v in steps), "cache_read": sum(v[2] for v in steps),
            "models": {v[3] for v in steps if v[3]}, "cost_cents": None, "known": bool(steps),
            "partial": len(steps) < len(st["steps"])}


def claude_scan(path: Path, st: dict[str, Any] | None = None) -> dict[str, Any]:
    """A Claude Code transcript's messages, {id: [model, in, out, cache read, cache write]}, carried on from `st` (what an
    earlier read left). A streamed message repeats its usage: the fullest copy counts."""
    st = st or {"offset": 0, "msgs": {}}
    objs, st["offset"] = _read(path, st["offset"])
    msgs = st["msgs"]
    missing = st.setdefault("missing", {})
    for d in objs:
        m = d.get("message")
        # A reply line, or one carrying usage. Other line types (Claude Code's api-request-blob) echo the assistant
        # role without usage: they aren't replies and never get a reading.
        if not isinstance(m, dict) or not ("usage" in m or d.get("type", m.get("role")) == "assistant"):
            continue
        ident = m.get("id") or d.get("uuid") or f"{path}#{len(msgs) + len(missing)}"
        mid = hashlib.sha256(str(ident).encode()).hexdigest()[:12]
        if not _tokens_known(m.get("usage")):
            if mid not in msgs:
                missing[mid] = True
            continue
        missing.pop(mid, None)
        tin, tout, cr, cw, _ = _contrib("", m["usage"])
        if mid not in msgs or tout >= msgs[mid][2]:
            msgs[mid] = [str(m.get("model") or ""), tin, tout, cr, cw]
    return st


def _claude_total(msgs: dict[str, list[Any]], seen: set[str] | None = None) -> dict[str, Any]:
    """Totals over messages not already counted in `seen` (a resumed session's file carries the earlier messages again)."""
    out: dict[str, Any] = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "cost_cents": 0.0, "models": set()}
    for mid, (model, tin, tout, cr, cw) in msgs.items():
        if seen is not None:
            if mid in seen:
                continue
            seen.add(mid)
        out["in"] += tin
        out["out"] += tout
        out["cache_read"] += cr
        out["cache_write"] += cw
        if model and not model.startswith("<"):
            out["models"].add(model)
        p = price(model, tin)
        if p is None:
            if tin or tout:
                out["cost_cents"] = None
        elif out["cost_cents"] is not None:
            i = tin - cr - cw
            out["cost_cents"] += (i * p[0] + cw * p[0] * CACHE_WRITE + cr * p[2] + tout * p[1]) / 1e6 * 100
    return out


def claude_usage(path: Path) -> dict[str, Any]:
    """One Claude Code transcript: {in, out, cache_read, cache_write, cost_cents|None, models}."""
    return _claude_total(claude_scan(path)["msgs"])


def codex_scan(path: Path, st: dict[str, Any] | None = None) -> dict[str, Any]:
    """A Codex rollout's last token_count running total (and model), carried on from `st`."""
    st = st or {"offset": 0, "last": None, "model": ""}
    objs, st["offset"] = _read(path, st["offset"])
    for d in objs:
        p = d.get("payload")
        if not isinstance(p, dict):
            continue
        if d.get("type") == "turn_context" and p.get("model"):
            st["model"] = str(p["model"])
        info = p.get("info") if p.get("type") == "token_count" else None
        if isinstance(info, dict):
            st["partial"] = not _tokens_known(info.get("total_token_usage"))
            if not st["partial"]:
                st["last"] = info["total_token_usage"]
    return st


def _codex_out(st: dict[str, Any]) -> dict[str, Any]:
    last, models = st["last"] or {}, {st["model"]} - {""}
    return {"in": _num(last.get("input_tokens")), "out": _num(last.get("output_tokens")),  # reasoning is part of output already
            "cache_read": _num(last.get("cached_input_tokens")), "cache_write": 0, "cost_cents": None, "models": models}


def codex_usage(path: Path) -> dict[str, Any]:
    """One Codex rollout: its last token_count's running total. Tokens only: no cost."""
    return _codex_out(codex_scan(path))


def _cache_file() -> Path:
    return diag.home() / "dash" / "usage-cache.json"


def _identity(f: Path) -> list[Any] | None:
    """What makes a transcript the same file next time: device, inode and its first line's hash (a file restored or
    replaced at the same path is read from the start)."""
    try:
        st = f.stat()
        with f.open("rb") as fh:
            head = fh.readline(4096)
    except OSError:
        return None
    return [st.st_dev, st.st_ino, hashlib.sha256(head).hexdigest()[:16]]


def _session_state(f: Path, kind: str, cache: dict[str, Any]) -> dict[str, Any] | None:
    """One session's scan state. The cache keeps how far each transcript was read: a live session's poll reads only its
    new lines; a file that shrank or isn't the same file any more is read again from the start."""
    ident = _identity(f)
    if ident is None:
        return None
    hit = cache.get(str(f))
    if not (isinstance(hit, dict) and hit.get("version") == CACHE_VERSION and hit.get("kind") == kind and hit.get("id") == ident):
        hit = None
    st = hit["st"] if hit and isinstance(hit.get("st"), dict) else None
    was = st.get("offset") if st else None  # before the scan moves it
    try:
        size = f.stat().st_size
    except OSError:
        return None
    if st is not None and (not isinstance(st.get("offset"), int) or st["offset"] > size):
        st = None
    truncated = st.get("truncated", False) if st else size > TAIL and kind != "codex"
    scan = {"agy": agy_scan, "claude": claude_scan, "codex": codex_scan}[kind]
    try:
        st = scan(f, st)
    except (KeyError, TypeError, AttributeError, ValueError):  # a cache from another shape: start over
        st = scan(f)
    st["truncated"] = truncated
    st["pending"] = st["offset"] < size
    cache[str(f)] = {"version": CACHE_VERSION, "kind": kind, "id": ident, "st": st, "at": int(time.time())}
    if not hit or was != st.get("offset"):
        cache["\0dirty"] = True
    elif time.time() - (hit.get("at") or 0) < CACHE_TOUCH:
        cache[str(f)]["at"] = hit.get("at")  # unchanged and recently seen: no write for it
    else:
        cache["\0dirty"] = True
    return st


def _load_cache() -> dict[str, Any]:
    try:
        with _cache_file().open() as fh:
            c = json.load(fh)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict[str, Any]) -> None:
    """Every workspace's entries, minus transcripts that are gone or unpolled for CACHE_DAYS; written whole and atomically
    (two polls may race), and only when something changed."""
    dirty, now = cache.pop("\0dirty", False), time.time()
    kept = {k: v for k, v in cache.items() if isinstance(v, dict) and now - (v.get("at") or 0) < CACHE_DAYS * 86400 and Path(k).exists()}
    if not dirty and len(kept) == len(cache):
        return
    cache = kept
    f, tmp = _cache_file(), ""
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=".usage-", suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(cache, fh, separators=(",", ":"))
        os.replace(tmp, f)
    except OSError:
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _session_total(kind: str, st: dict[str, Any], seen: set[str], known: set[str]) -> dict[str, Any]:
    if kind == "agy":
        return _agy_out(st)
    if kind == "codex":
        return {**_codex_out(st), "known": _tokens_known(st["last"]), "partial": st.get("partial", False)}
    missing = st["missing"].keys() - known
    return {**_claude_total(st["msgs"], seen), "known": bool(st["msgs"] or st["missing"].keys() & known), "partial": bool(missing)}


def usage(files: list[tuple[Path, str]]) -> dict[str, Any]:
    """Oldest first so resumed sessions count carried messages once. Empty placeholders aren't sessions."""
    tot: dict[str, Any] = {"in_tokens": 0, "out_tokens": 0, "cache_read": 0, "sessions": 0, "cost_cents": 0.0,
                           "models": set(), "breakdown": [], "missing": 0}
    cache, seen = _load_cache(), set[str]()
    # A resumed transcript can carry a message without its usage. Its complete copy can be in either file.
    states = []
    known: set[str] = set()
    for f, kind in sorted(files, key=lambda x: _mtime(x[0])):
        sub = kind == "claude-sub"
        kind = "claude" if sub else kind
        if not f.exists():
            continue
        st = _session_state(f, kind, cache) if kind in ("claude", "codex", "agy") else None
        if st is not None and not st["offset"] and not st["pending"]:
            continue
        states.append((kind, sub, st))
        if kind == "claude" and st:
            known.update(st["msgs"])
    for kind, sub, st in states:
        u = _session_total(kind, st, seen, known) if st else {"known": False}
        partial = not u["known"] or u.get("partial", False) or bool(st and (st["truncated"] or st["pending"]))
        if partial:
            tot["missing"] += 1
            tot["cost_cents"] = None
        tot["breakdown"].append({"harness": "claude-sub" if sub else kind, "in_tokens": u.get("in") if u["known"] else None,
                                 "out_tokens": u.get("out") if u["known"] else None, "partial": partial})
        if not u["known"]:
            continue
        tot["sessions"] += 0 if sub else 1
        tot["in_tokens"] += u["in"]
        tot["out_tokens"] += u["out"]
        tot["cache_read"] += u["cache_read"]
        tot["models"] |= u["models"]
        tot["cost_cents"] = None if tot["cost_cents"] is None or u["cost_cents"] is None else tot["cost_cents"] + u["cost_cents"]
    if tot["cost_cents"] is not None:
        tot["cost_cents"] = round(tot["cost_cents"], 2) if tot["sessions"] else None
    tot["models"] = sorted(tot["models"])[:6]
    tot["estimated"] = tot["cost_cents"] is not None
    if files:
        _save_cache(cache)
    return tot


def _mtime(f: Path) -> float:
    try:
        return f.stat().st_mtime
    except OSError:
        return 0.0


# ---------- sharing: a privacy-safe copy of the log ----------
URL_RE = re.compile(r"\b(?:https?|ssh|git|wss?|file|ftp)://[^\s'\"<>]+", re.I)
SCP_RE = re.compile(r"\b[\w.-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}:[\w./~-]+")  # git@host:owner/repo.git
USERHOST_RE = re.compile(r"\b[\w.-]{1,64}@[A-Za-z][\w-]{0,62}(?:\.[\w-]{1,63}){0,8}\b")  # alice@buildbox, a shell prompt's user@host
HOST_RE = re.compile(r"\b(?:[a-z0-9-]{1,63}\.){1,8}(?:local|lan|internal|corp|home|ts\.net)\b", re.I)
IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SEG = r"[^\s'\"`:,;)\]]"
_W = r"[^\s/'\"`:,;)\]]"  # a word of a spaced name: no slash
PATH_RE = re.compile(rf"(?<![\w.~/-])(?:~(?=/)(?:/{_SEG}*)?|/(?:home|Users|root|tmp|private|var|etc|opt|srv|mnt|Volumes|workspaces?)(?!{_SEG.replace('[^', '[^/')})(?:/{_SEG}*)?"
                     rf"|/(?!(?:usr|bin|sbin|lib|lib64|dev|proc|sys)(?![\w.@+-]))[\w.@+-]+/{_SEG}*)"
                     rf"(?: (?:{_W}+/{_SEG}*|[A-Z]{_W}*(?: [A-Z0-9]{_W}*){{0,7}}(?:/{_SEG}*|(?=['\"`;,)]|$))|{_W}+(?: {_W}+){{0,5}}(?=['\"`])))*", re.M)  # a home, a known root, or any path with a 2nd slash but the system's own; not
# /goal; a spaced part goes with it ("my project/plan.pdf", "Jane Doe"): a relative path after it goes too (privacy first)
# NAME=value / NAME: value where the name says it's a credential, whatever the value looks like
ASSIGN_RE = re.compile(r"(?i)([\"']?)(?<![A-Z0-9_.-])([A-Z0-9_.-]{0,64}(?:PASSWORD|PASSWD|PASSPHRASE|SECRET|TOKEN|[_-]KEY|API[_-]?KEY|"
                       r"CREDENTIALS?|AUTH)[A-Z0-9_.-]{0,64})\1([ \t]*+[=:][ \t]*+(?:\r?\n[ \t]*+(?=[^\s-])(?![\w.\"'-]+[ \t]*[=:]|\$ ))?[ \t]*+)(?:\"[^\"\n]*\"|'[^'\n]*'|(?!\s|\[(?:secret|path|url|email|token|host|ip|repo|user|user@host|phone|private|workspace)\])(?:\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\][^\s,;}]*|[^\n,;}]+))")  # a list, nested once, and what's stuck to it  # the whole value: quoted, or to the line's end
_CRED = r"[\w.-]{0,64}(?:password|passwd|passphrase|secret|token|[_-]keys?|api[_-]?keys?|auth|credentials?)[\w.-]{0,64}"
# The key's own indent (after a diff's +/-) is \2: list items sit at it or deeper, a block's lines and comments deeper
YAML_LIST_RE = re.compile(rf"(?im)^([+ -])?([ \t]*)((?P<item>-[ \t]+)?{_CRED}:[ \t]*)\r?\n(?:(?(1)[+ -])\2(?(item)[ \t]+)(?:[ \t]*-|[ \t]+#)[^\n]*(?:\n|$))+")  # password:\n  - a\n  - b
YAML_BLOCK_RE = re.compile(rf"(?im)^([+ -])?([ \t]*)((?P<item>-[ \t]+)?{_CRED}:[ \t]*)(?:(?:[!&]\S*+[ \t]*+)+(?:[|>][-+0-9]*)?|[|>][-+0-9]*)[ \t]*(?:#[^\n]*)?\r?\n"
                           r"(?:(?:(?(1)(?:[+ -][ \t]*)?|[ \t]*)\r?\n)*(?(1)[+ -])\2[ \t]+\S[^\n]*(?:\n|$))+")  # password: |\n  value
# Reject names longer than 64 + len("passphrase") + 64 before backtracking over repeated --api-key fragments.
FLAG_RE = re.compile(r"(?i)(--?(?=[\w-]{1,138}+[ \t])[\w-]{0,64}(?:password|passwd|passphrase|secret|token|api[_-]?key|auth)[\w-]{0,64})([ \t]+)(?!-)\S+")
EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]{1,64}@[A-Z0-9-]{1,63}(?:\.[A-Z0-9-]{1,63}){0,8}\.[A-Z]{2,24}\b", re.I)  # audit's, bounded
KEY_BLOCK_RE = re.compile(r"-----BEGIN (?P<label>(?:[A-Z ]+ )?PRIVATE KEY)-----(?:(?!-----BEGIN ).)*?-----END (?P=label)-----", re.S)
JWT_RE = re.compile(r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{8,2048}+\.eyJ[A-Za-z0-9_-]{8,}+\.[A-Za-z0-9_-]{8,}+")
BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic|Token)[ \t]+[\w.~+/=-]{8,}")
TOKENISH_RE = re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|glpat|xox[abpr]|AKIA)[-_A-Za-z0-9]{12,}\b")


def _user() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return ""


def _hosts() -> list[str]:
    try:
        full = socket.gethostname()
    except OSError:
        return []
    return sorted({full, full.split(".")[0]} - {"", "localhost"}, key=len, reverse=True)


def _url(m: re.Match[str]) -> str:
    """[url], keeping only the punctuation after it that isn't the URL's: a closing bracket it never opened, a full stop."""
    u = m.group(0)
    pairs = {")": "(", "]": "[", "}": "{"}
    extra = {c: u.count(c) - u.count(o) for c, o in pairs.items()}  # counted once: closers it never opened
    end = len(u)
    while end and (u[end - 1] in ".,;:!?" or u[end - 1] in pairs and extra[u[end - 1]] > 0):
        if u[end - 1] in pairs:
            extra[u[end - 1]] -= 1
        end -= 1
    return "[url]" + u[end:]


def redact(text: str, terms: tuple[str, ...] = ()) -> tuple[str, int]:
    """(text, how many things were replaced). Order matters: secrets before URLs, URLs before paths and hosts."""
    n = 0

    def sub(rx: re.Pattern[str], repl: str, s: str) -> str:
        nonlocal n
        s, k = rx.subn(repl, s)
        n += k
        return s

    # audit.redact_secrets' patterns, with its two slow ones swapped for bounded copies: a key block stops at the next
    # BEGIN, and a JWT starts only where a token does
    text = sub(KEY_BLOCK_RE, "[private key redacted]", text)
    text = sub(audit.PRIVATE_KEY_OPEN_RE, "[private key redacted]", text)
    for rx, what in audit.SECRET_RES:
        text, k = (JWT_RE if what == "a JWT credential" else rx).subn(lambda m: m[0][:4] + "…" if len(m[0]) > 8 else "…", text)
        n += k
    text = sub(TOKENISH_RE, "[token]", text)
    text = sub(BEARER_RE, r"\1 [secret]", text)
    text = sub(FLAG_RE, r"\1\2[secret]", text)
    text, k = URL_RE.subn(_url, text)
    n += k
    text = sub(SCP_RE, "[repo]", text)
    text = sub(EMAIL_RE, "[email]", text)
    text = sub(USERHOST_RE, "[user@host]", text)
    text = sub(PATH_RE, "[path]", text)
    text = sub(audit.HOME_RE, "[path]", text)  # a Windows home, or one PATH_RE's lookbehind left
    text = sub(IP_RE, "[ip]", text)
    text = sub(HOST_RE, "[host]", text)
    text = sub(audit.PHONE_RE, "[phone]", text)
    for rx in (YAML_LIST_RE, YAML_BLOCK_RE):  # a diff's marker (+, - or a context line's space) leads every line of it
        text, k = rx.subn(lambda m: (m.group(1) or "") + m.group(2) + m.group(3) + "[secret]\n", text)
        n += k
    text = sub(ASSIGN_RE, r"\1\2\1\3[secret]", text)  # after URLs: a query's token= is the URL's
    for term in sorted({t for t in terms if t and len(t) >= 3}, key=len, reverse=True):  # the workspace's own name and path
        text = sub(re.compile(re.escape(term), re.I), "[workspace]", text)
    for name, mark in ((_user(), "[user]"), *((h, "[host]") for h in _hosts())):
        if len(name) >= 3:  # this account's and this machine's names outside a path too: a branch, a prompt, a ssh line
            text = sub(re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.I), mark, text)  # alice-fix, -home-alice-x too
    if (rx := diag.leak(strict=True)) is not None:
        text = sub(rx, "[private]", text)
    return text, n


def main() -> None:
    a = sys.argv[1:]
    if a[:1] == ["usage"] and len(a) == 2:
        import dash  # noqa: PLC0415 (heavy: only for the CLI)
        print(json.dumps(usage(dash.transcript_files(a[1]))))
    elif a == ["redact"]:
        text, n = redact(sys.stdin.read(4 << 20))
        print(json.dumps({"text": text, "removed": n}))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    diag.install("log_view")
    main()
